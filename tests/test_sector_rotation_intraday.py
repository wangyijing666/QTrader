"""轮动观察点、固定时点回查和次日生效概念池的契约。"""
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import sector_rotation_intraday as intraday
from client.services import sector_rotation_pool as pools
from client.services.market_concepts import ConceptSector
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


DAY = date(2026, 12, 2)
AT = datetime(2026, 12, 2, 9, 35, tzinfo=BEIJING)


def tick(change: float, *, age: int = 0, amount: float = 100.0) -> dict[str, Any]:
    return {"lastPrice": 100 + change, "lastClose": 100, "amount": amount,
            "time": int((AT - timedelta(seconds=age)).timestamp() * 1000)}


def test_market_and_industry_treat_qmt_binary_price_noise_as_flat() -> None:
    """实际同价报价的一位浮点尾差计平盘，真实变动及缺口继续各自计数。"""
    codes = ["600001.SH", "000001.SZ", "920001.BJ", "600002.SH", "600003.SH", "600004.SH"]
    ticks = {code: {**tick(0), "lastPrice": value, "lastClose": 4.77, "volume": 3}
             for code, value in zip(codes, (4.7700000000000005, 4.78, 4.76, 4.77, 4.77, 4.77))}
    ticks[codes[3]]["suspended"] = True
    ticks[codes[4]]["volume"] = 0
    ticks[codes[5]]["lastClose"] = 0
    sample = intraday.industry_sample(AT, codes, ticks, dict.fromkeys(codes[:3], "行业甲"))
    breadth = sample["coverage"]["impact_market"]
    assert [breadth[key] for key in ("up_count", "down_count", "flat_count")] == [1, 1, 1]
    assert [breadth[key] for key in ("zero_trade_count", "no_base_count", "amount_valid_count")] == [2, 1, 4]
    board = next(iter(sample["boards"].values()))
    assert [board[key] for key in ("up_count", "down_count", "flat_count")] == [1, 1, 1]


def test_slots_and_rank_coverage() -> None:
    codes = [f"600{i:03d}.SH" for i in range(10)]
    ticks = {code: tick(2, age=120) for code in codes}
    ticks["000300.SH"] = tick(1)
    ticks[codes[0]] = tick(2, age=121)
    mapping = dict.fromkeys(codes, "行业甲")

    sample = intraday.industry_sample(AT, codes, ticks, mapping)
    row = next(iter(sample["boards"].values()))
    assert len(intraday.SLOTS) == 48 and "11:30" in intraday.SLOTS and "15:00" in intraday.SLOTS
    assert "13:00" not in intraday.SLOTS and "09:30" not in intraday.SLOTS
    assert (row["valid_count"], row["rank"], row["breadth_pct"]) == (9, 1, 100)
    assert row["excess_pp"] == pytest.approx(1)
    ticks[codes[1]] = tick(2, age=-1)
    partial = intraday.industry_sample(AT, codes, ticks, mapping)
    row = next(iter(partial["boards"].values()))
    assert row["rank"] is None and row["return_pct"] == pytest.approx(2)
    assert partial["coverage"]["market_valid"] == 8


def test_pool_effective_days_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    friday, monday = date(2026, 12, 4), date(2026, 12, 7)
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (DAY, friday, monday))
    monkeypatch.setattr(pools, "_pool_records", lambda day: [
        {"effective_date": monday, "revision": 2, "boards": (ConceptSector("BK1128", "CPO概念"),)}
    ] if day >= monday else [])
    dates = pools.pools_for_days((DAY, friday, monday))
    assert dates[DAY] == dates[friday] == pools.DEFAULT_CONCEPT_POOL
    assert [item.code for item in dates[monday]] == ["BK1128"]
    settings = pools.pool_settings(friday, calendar)
    assert settings["effective_date"] == str(monday) and settings["revision"] == 2
    assert len(settings["current"]) == 10 and len(settings["scheduled"]) == 1


def test_explicit_gap_never_uses_a_different_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = intraday.industry_sample(AT, ["600000.SH"], {"600000.SH": tick(3), "000300.SH": tick(1)},
                                      {"600000.SH": "行业甲"})
    monkeypatch.setattr(intraday, "_read_slots", lambda *args: {
        "09:35": {**sample, "published_at": (AT + timedelta(seconds=2)).isoformat()}})
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (DAY,))
    result = intraday.read_intraday(DAY, "industry", "09:40", "", 8, now=AT + timedelta(minutes=6), calendar=calendar)
    assert result["slot"] == "09:40" and result["rows"] == [] and result["previous_valid_slot"] == "09:35"
    board = next(iter(sample["boards"]))
    found = intraday.read_intraday(DAY, "industry", "09:35", board, 8, now=AT + timedelta(minutes=6), calendar=calendar)
    assert found["rows"][0]["rank"] == 1 and "slot=09%3A35" in found["rows"][0]["evidence_link"]
    assert found["trajectory"][0]["slot"] == "09:35"


def test_concepts_rank_ties_and_independent_member_coverage() -> None:
    pool = pools.DEFAULT_CONCEPT_POOL
    quotes = {board.code: {"f14": board.name, "f2": 102, "f18": 100, "f6": 0, "f124": AT.timestamp(),
                           "f104": 6, "f105": 3, "f106": 1} for board in pool}
    totals = {board.code: 10 for board in pool}
    totals[pool[1].code] = 11
    quotes[pool[-1].code]["f124"] -= 121
    benchmark = intraday.slot_benchmark(AT, {"000300.SH": tick(1)})
    sample = intraday.concept_sample(AT, pool, quotes, totals, benchmark)
    rows = list(sample["boards"].values())
    assert sample["coverage"]["ranked_count"] == 9 and sample["status"] == "partial"
    assert rows[0]["amount"] == 0 and rows[0]["breadth_pct"] == 60
    assert rows[0]["rank"] == rows[1]["rank"] == 1 and rows[1]["breadth_pct"] is None
    assert rows[-1]["return_pct"] is None
    quotes[pool[-2].code]["f14"] = "其他名称"
    partial = intraday.concept_sample(AT, pool, quotes, totals, benchmark)
    assert partial["coverage"]["ranked_count"] == 0 and partial["coverage"]["observed_board_count"] == 8


def test_adjacent_rank_changes_and_midday_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = intraday.industry_sample(AT, ["600000.SH"], {"600000.SH": tick(3), "000300.SH": tick(1)},
                                      {"600000.SH": "行业甲"})
    day = VerifiedTradingDays(VERIFIED_SOURCE, (DAY,))
    record = {**sample, "published_at": AT.isoformat()}
    records = dict.fromkeys(("09:35", "09:40", "11:30", "13:05"), record)
    monkeypatch.setattr(intraday, "_read_slots", lambda *args: records)
    def read(slot: str) -> dict[str, Any]:
        return intraday.read_intraday(DAY, "industry", slot, "", 8, now=AT.replace(hour=15), calendar=day)
    assert read("09:40")["rows"][0]["rank_change"] == 0
    assert read("13:05")["rows"][0]["rank_change"] is None
    records.pop("09:35")
    assert read("09:40")["rows"][0]["rank_change"] is None
    with pytest.raises(ValueError):
        read("12:00")


def test_mysql_slot_is_immutable_and_not_visible_before_publication() -> None:
    from client.services.db_pool import DB_CONFIG, execute_write
    assert DB_CONFIG["database"] == "QTrader_test"
    day = date(2094, 3, 12)
    published = datetime.combine(day, AT.time(), BEIJING) + timedelta(seconds=4)
    sample = intraday.industry_sample(AT, ["600000.SH"], {"600000.SH": tick(3), "000300.SH": tick(1)},
                                      {"600000.SH": "行业甲"})
    execute_write(intraday.CREATE_INTRADAY)
    try:
        intraday.save_slot(day, "09:35", "industry", sample, published)
        intraday.save_slot(day, "09:35", "industry", {**sample, "boards": {}}, published + timedelta(seconds=1))
        assert not intraday._read_slots(day, "industry", published - timedelta(microseconds=1))
        saved = intraday._read_slots(day, "industry", published)
        assert list(saved) == ["09:35"] and saved["09:35"]["boards"] == sample["boards"]
    finally:
        execute_write("DELETE FROM sector_rotation_intraday WHERE trade_date=%s AND slot='09:35' AND board_group='industry'", (day,))


def test_saved_pool_uses_next_session_and_rejects_stale_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.db_pool import DB_CONFIG, execute_write
    assert DB_CONFIG["database"] == "QTrader_test"
    effective = date(2095, 1, 4)
    today = datetime.now(BEIJING).date()
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (today, effective))
    monkeypatch.setattr(pools, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    execute_write(pools.CREATE_POOL)
    try:
        state = pools.pool_settings(today, calendar)
        saved = pools.save_pool(["BK1128"], str(effective), state["revision"])
        assert pools.pools_for_days((today, effective))[effective] == (ConceptSector("BK1128", "CPO概念"),)
        assert saved["current"] == state["current"]
        with pytest.raises(pools.PoolConflict):
            pools.save_pool(["BK1166"], str(effective), state["revision"])
        assert pools.save_pool(["BK1128"], str(effective), saved["revision"])["revision"] == saved["revision"]
    finally:
        execute_write("DELETE FROM sector_rotation_concept_pool WHERE effective_date=%s", (effective,))


@pytest.mark.parametrize("include_concept", [True, False])
def test_scheduler_saves_requested_groups_and_skips_repeated_slots(monkeypatch: pytest.MonkeyPatch,
                                                                  include_concept: bool) -> None:
    """默认分别归档两类板块，仅核查 QMT 时不发起概念请求。"""
    from client.services import sector_rotation_sampler as sampler

    saved: dict[str, dict[str, Any]] = {}
    reads: list[datetime] = []
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (DAY,))
    monkeypatch.setattr(sampler, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    monkeypatch.setattr(sampler, "execute_write", lambda *args: None)
    monkeypatch.setattr(sampler, "execute_query", lambda sql, *args: (
        [{"board_group": key} for key in saved] if "SELECT board_group" in sql else
        [{"stock_code": "600000.SH", "industry": "银行"}]))
    monkeypatch.setattr(sampler, "pools_for_days", lambda days: {DAY: (pools.DEFAULT_CONCEPT_POOL[0],)})
    def concept_quotes(pool: tuple[pools.ConceptSector, ...]) -> tuple[dict[str, dict], list[str]]:
        assert include_concept
        return {}, ["source_timeout"]

    monkeypatch.setattr(sampler, "_concept_quotes", concept_quotes)

    def batch(slot: datetime, source: sampler.QmtSharedSource | None) -> tuple[list[str], dict[str, dict], None]:
        assert source is None
        reads.append(slot)
        return ["600000.SH"], {"600000.SH": tick(2), "000300.SH": tick(1)}, None

    monkeypatch.setattr(sampler, "_market_batch", batch)
    monkeypatch.setattr(sampler, "save_slot", lambda day, key, group, sample, published: saved.update({group: sample}))
    for at in (AT.replace(hour=12), AT + timedelta(seconds=16), AT + timedelta(days=3)):
        sampler.collect_rotation_slot(now=at)
    assert not reads and not saved
    sampler.collect_rotation_slot(now=AT, include_concept=include_concept)
    sampler.collect_rotation_slot(now=AT + timedelta(seconds=4), include_concept=include_concept)
    assert reads == [AT] and saved["industry"]["status"] == "ready"
    if include_concept:
        assert saved["concept"]["status"] == "unavailable"
        assert saved["concept"]["coverage"]["source_errors"] == ["source_timeout"]
    else:
        assert set(saved) == {"industry"}


def test_report_observations_and_named_query_preserve_board_gaps(monkeypatch: pytest.MonkeyPatch) -> None:
    """晨报和模型都按板块报告观察覆盖，空报价不会成为有效证据。"""
    import asyncio
    from client.services import chat_analysis, chat_subtasks, sector_rotation
    from client.tools.market_tools import get_sector_rotation

    board, gap = "600000.SH", "600001.SH"
    ticks = {board: tick(2), "000300.SH": tick(1)}
    sample = intraday.industry_sample(AT, [board, gap], ticks, {board: "银行", gap: "钢铁"})
    record = {**sample, "published_at": AT.isoformat()}
    monkeypatch.setattr(intraday, "_read_slots", lambda day, group, cutoff: {"09:35": record} if group == "industry" else {})
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, (DAY,))
    monkeypatch.setattr(sector_rotation, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: calendar))
    items = [{"group": "industry", "board_id": ident} for ident in sample["boards"]]
    status, _ = intraday.review_observations(DAY, AT + timedelta(minutes=5), items)
    assert status == "partial"
    actual, absent = sorted(items, key=lambda row: -row["intraday"]["observed"])
    assert actual["intraday"]["expected"] == 2 and actual["intraday"]["last_slot"] == "09:35"
    assert "slot=09%3A35" in actual["intraday_link"] and absent["intraday"] == {"observed": 0, "expected": 2}
    arguments = {"mode": "intraday", "group": "all", "trade_date": str(DAY), "slot": "09:35",
                 "board_names": ["银行", "钢铁"], "known_at": (AT + timedelta(minutes=5)).isoformat()}
    data = get_sector_rotation(**arguments)["data"]
    assert data["status"] == "partial" and data["unresolved"][0]["input"] == "钢铁"
    assert "同刻报价" in chat_subtasks._render_rotation(data, detail=True)

    async def read(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return get_sector_rotation(**args)
    evidence, gaps = asyncio.run(chat_analysis._collect_rotation(read, arguments, DAY))
    assert [entry["subject"] for entry in evidence] == ["银行"] and any("钢铁" in text for text in gaps)


def test_latency_replay_only_compares_the_same_route_in_trading_hours(tmp_path: Path) -> None:
    from demo._verify_spec117_latency import compare

    first = DAY + timedelta(days=1)
    rows = [(DAY, "10:00", "quote", 200, 100), (first, "10:00", "quote", 503, 110),
            (first, "12:00", "quote", 200, 900), (first, "10:00", "overview", 200, 4),
            (first + timedelta(days=2), "10:00", "quote", 200, 800)]
    path = tmp_path / "app.log"
    path.write_text("".join(f"{day} {clock}:00,123 | INFO | [接口] GET /api/local/market/{route} {code} {ms}ms\n"
                            for day, clock, route, code, ms in rows), encoding="utf-8")
    result = compare([path], {DAY, first}, DAY, first, first + timedelta(days=2))
    assert result["quote"]["increase_pct"] == 10
    assert result["quote"]["after"] == {"requests": 1, "days": [str(first)], "http_errors": 1, "p95_ms": 110}
    assert result["overview"]["increase_pct"] is None and result["intraday"]["before"]["p95_ms"] is None
