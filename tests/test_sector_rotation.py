"""板块轮动以相同交易日、同批凭据和历史版本形成可核验证据。"""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from client.services import sector_rotation as archive
from client.services import sector_rotation_fund_archive as funds
from client.services.report_analysis import AnalysisInput, Bar, PriceProof
from client.services.report_dates import BEIJING
from client.services.sector_rotation_analysis import build_sector_rotation
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


def test_price_matrix_adds_only_same_day_unique_funding_board(monkeypatch: pytest.MonkeyPatch) -> None:
    """收益排行匹配唯一的行业名称，保留原名次和缺项。"""
    latest, earlier = date(2026, 12, 1), date(2026, 11, 30)
    result = {"columns": [
        {"date": str(latest), "version": "117.2-r4", "rows": [
            {"board_id": "price-a", "name": "甲", "rank": 1, "return_pct": 5},
            {"board_id": "price-b", "name": "乙", "rank": 2, "return_pct": 4},
            {"board_id": "price-c", "name": "丙", "rank": 3, "return_pct": 3},
            {"board_id": "price-d", "name": "丁", "rank": 4, "return_pct": 2},
        ]},
        {"date": str(earlier), "version": "117.2-r3", "rows": [
            {"board_id": "price-a", "name": "甲", "rank": 1, "return_pct": 6},
        ]},
    ]}

    def read(days: tuple[date, ...], group: str, window: int, *, version: str) -> dict[date, dict]:
        assert (days, group, window, version) == ((earlier, latest), "industry", 3, "fund-r9")
        return {latest: {"version": version, "coverage": {"board_count": 5}, "rows": [
            {"board_id": "fund-a", "name": "甲", "net_inflow_cny": -12},
            {"board_id": "fund-b", "name": "乙", "net_inflow_cny": 0},
            {"board_id": "fund-c", "name": "丙", "net_inflow_cny": 50},
            {"board_id": "fund-c2", "name": "丙", "net_inflow_cny": 60},
        ]}}

    monkeypatch.setattr(funds, "read_fund_windows", read)

    archive.attach_rotation_comparison(result, group="industry", window=3, metric="return", version="fund-r9")

    column, older = result["columns"]
    assert (column["version"], column["comparison_version"]) == ("117.2-r4", "fund-r9")
    assert [(row["rank"], row["return_pct"], row["net_inflow_cny"], row.get("comparison_board_id"))
            for row in column["rows"]] == [(1, 5, -12, "fund-a"), (2, 4, 0, "fund-b"), (3, 3, None, None), (4, 2, None, None)]
    assert older["rows"][0]["net_inflow_cny"] is None


def test_fund_matrix_matches_concept_code_and_keeps_formal_returns_and_price_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    """概念即使有名录别名仍按代码配对，只展示正式收益，并保留涨跌延续。"""
    earlier, latest = date(2026, 11, 30), date(2026, 12, 1)
    a, b = "concept-BK0578", "concept-BK1117"

    def price(day: date, revision: int, first: float, second: float) -> dict:
        boards = {
            a: {"board_id": a, "name": "归档名称", "windows": {"1": {"return_pct": first, "rank": 1}}},
            b: {"board_id": b, "name": "另一板块", "windows": {"1": {"return_pct": second, "rank": None}}},
        }
        return {"trade_date": day, "rule_version": "117.2", "revision": revision,
                "summary_json": json.dumps({"boards": boards})}

    def read(day: date, version: str, board_id: str, group: str) -> dict:
        assert (day, version, board_id, group) == (latest, "117.2-r7", "", "concept")
        return price(day, 7, 0.8, 4)

    monkeypatch.setattr(archive, "_read_snapshot", read)
    monkeypatch.setattr(archive, "_read_matrix_history", lambda days, group: [price(earlier, 2, 2, 4)] if days == (earlier,) else [])
    monkeypatch.setattr(archive, "get_calendar", lambda: SimpleNamespace(
        verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, (earlier, latest))))
    monkeypatch.setattr(archive, "_read_daily_returns", lambda *_: {})
    result = {"columns": [
        {"date": str(latest), "version": "fund-r4", "rows": [{"board_id": a, "name": "资金别名", "rank": 1, "net_inflow_cny": -9},
                                                           {"board_id": b, "name": "另一板块", "rank": 2, "net_inflow_cny": -5}]},
        {"date": str(earlier), "version": "fund-r3", "rows": [{"board_id": a, "name": "资金别名", "rank": 1, "net_inflow_cny": -4}]},
    ]}

    archive.attach_rotation_comparison(result, group="concept", window=1, metric="fund_flow", version="117.2-r7")

    assert result["columns"][0]["comparison_version"] == "117.2-r7"
    first, other = result["columns"][0]["rows"]
    assert (first["rank"], first["net_inflow_cny"], first["return_pct"], first["rise_streak"]) == (1, -9, 0.8, 2)
    assert other["return_pct"] is None
    assert result["columns"][1]["rows"][0]["return_pct"] == 2


def _inputs(*, missing: tuple[int, int] | None = None, revised: bool = False,
            split: bool = False, market_gap: bool = False) -> AnalysisInput:
    days = tuple(d for i in range(50)
                 if (d := date(2026, 9, 14) + timedelta(days=i)).weekday() < 5)[-26:]
    stamp = datetime.combine(days[-1], datetime.min.time(), BEIJING)
    industry = {f"{i:06}.SZ": ("行业甲" if i <= 5 else "行业乙") for i in range(1, 11)}
    stocks = {}
    proofs = {}
    for i, code in enumerate(industry, 1):
        values = {d: Decimal(100 + n) for n, d in enumerate(days)}
        if revised and i == 1:
            values[days[-1]] += 5
        if missing and i == missing[0]:
            values.pop(days[missing[1]])
        stocks[code] = {d: Bar(value, 100, Decimal(1000)) for d, value in values.items()}
        if split and i == 1:
            proofs[code] = [PriceProof(stamp, {d: values[d] for d in days[:-1]}),
                            PriceProof(stamp, {d: values[d] for d in days[-5:]})]
        else:
            proofs[code] = [PriceProof(stamp, values)]
    index = {d: Bar(Decimal(100), 100, 1000) for d in days}
    counts = dict.fromkeys(days, 10)
    if market_gap:
        counts[days[-4]] = 9
    return AnalysisInput(days, stocks, index, industry, proofs, counts, known_by=stamp)


def test_rotation_uses_exact_windows_ties_and_turnover() -> None:
    inputs = _inputs()

    payload, evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)
    rows = list(payload["boards"].values())

    assert payload["status"] == "ready"
    assert [r["windows"]["5"]["rank"] for r in rows] == [1, 1]
    assert rows[0]["windows"]["1"]["return_pct"] == pytest.approx(100 / 124)
    assert rows[0]["windows"]["5"]["excess_pp"] == pytest.approx(500 / 120)
    assert rows[0]["windows"]["20"]["return_pct"] == pytest.approx(2000 / 105)
    assert rows[0]["windows"]["5"]["breadth_pct"] == 100
    assert rows[0]["amount_share_pct"] == 50
    assert rows[0]["amount_share_change_pp"] == 0
    assert rows[0]["concentration_pct"] == 60
    assert len(rows[0]["rank_history"]) == 5
    first = evidence[rows[0]["board_id"]]["windows"]["5"]
    assert first["dates"] == list(map(str, inputs.days[-6:]))
    assert len(first["valid_members"]) == 5
    assert first["members"][0]["proof_read_at"]


@pytest.mark.parametrize(("window", "opening_close"), ((3, 122), (10, 115)))
def test_rotation_archives_new_window_with_exact_returns_and_evidence(window: int, opening_close: int) -> None:
    inputs = _inputs()
    end = inputs.days[-1]
    inputs = replace(inputs, index={**inputs.index, end: Bar(Decimal(101), 100, 1000)})

    payload, evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)

    key = str(window)
    row = next(iter(payload["boards"].values()))
    values = row["windows"][key]
    row_evidence = evidence[row["board_id"]]["windows"][key]
    assert payload["rule_version"] == "117.2"
    assert payload["coverage"]["window_counts"][key] == 2
    assert payload["window_status"][key]["status"] == "ready"
    assert payload["benchmark"]["windows"][key] == 1
    assert values["return_pct"] == pytest.approx(window * 100 / opening_close)
    assert values["excess_pp"] == pytest.approx(window * 100 / opening_close - 1)
    assert row_evidence["dates"] == list(map(str, inputs.days[-(window + 1):]))
    assert len(row_evidence["members"][0]["close_points"]) == window + 1
    assert row["rank_history_window"] == 5


def test_confirmed_suspension_between_endpoints_uses_real_closes() -> None:
    """窗口中间确认全天停牌，在证据中保留空价格和交易状态。"""
    from client.services.sector_rotation_trade_status import TradeState

    inputs = _inputs(missing=(1, -3))
    halt = inputs.days[-3]
    states = {"000001.SZ": {halt: TradeState("suspended", halt, halt, "eastmoney")}}

    payload, evidence, _ = build_sector_rotation(inputs, VERIFIED_SOURCE, trade_states=states)

    row = next(r for r in payload["boards"].values() if r["name"] == "行业甲")
    assert row["windows"]["5"]["valid_count"] == 5
    details = payload["window_status"]["5"]["diagnostics"]
    assert details["confirmed_suspension_count"] == 1 and details["missing_daily_dates"] == []
    member = evidence[row["board_id"]]["windows"]["5"]["members"][0]
    assert member["trade_states"][str(halt)]["status"] == "suspended"
    assert member["close_points"][-3] is None


def test_delisted_and_suspended_endpoint_are_not_missing_candidates() -> None:
    """摘牌或端点无交易的证券明确排除，行业不足五只归为样本限制。"""
    from client.services.sector_rotation_trade_status import TradeState

    inputs = _inputs(missing=(1, -1))
    end = inputs.days[-1]
    states = {"000001.SZ": {end: TradeState("delisted", end, None, "szse")}}

    payload, evidence, _ = build_sector_rotation(inputs, VERIFIED_SOURCE, trade_states=states)

    row = next(r for r in payload["boards"].values() if r["name"] == "行业甲")
    assert payload["window_status"]["20"]["status"] == "ready"
    assert row["windows"]["20"]["candidate_count"] == 4
    assert evidence[row["board_id"]]["windows"]["20"]["members"][0]["reason_code"] == "confirmed_delisted"


def test_repair_checks_qmt_then_tencent_and_rebuilds_one_basis(monkeypatch: pytest.MonkeyPatch) -> None:
    """备源只进入缺日；窗口已有凭据、其他标的与原始输入保持独立。"""
    from client.services import sector_rotation_input_repair as repair
    from client.services.tdx_file_parser import DailyBar

    inputs = _inputs(missing=(1, -2))
    code_a, code_b = "000001.SZ", "000006.SZ"
    gap = inputs.days[-2]
    inputs.stocks[code_b].pop(gap)
    markets = [code_a, code_b]
    calls = []

    def original(day: date) -> DailyBar:
        value = float(100 + inputs.days.index(day))
        return DailyBar(day, value, value, value, value, 100, 1000)

    stock_prices = {day: original(day) for day in inputs.days if day != gap}
    observed = {**stock_prices, gap: original(gap)}
    tencent = {day: replace(bar, volume_hand=10_000) for day, bar in observed.items()}
    monkeypatch.setattr(repair, "read_trade_states", lambda *_args, **_kwargs: {})
    from types import SimpleNamespace

    monkeypatch.setattr(repair, "load_tdx_config", lambda: SimpleNamespace(enabled=True, online=True, fetch_xdxr_online=True))
    monkeypatch.setattr(repair, "_read_qmt", lambda codes, *_: calls.append(tuple(codes)) or {code_a: observed})
    monkeypatch.setattr(repair, "_read_tencent", lambda code, *_: calls.append(code) or tencent)
    monkeypatch.setattr(repair._XdxrSession, "read", lambda *_: [])
    batch = repair.IndustryRotationRepair(inputs.days[0], inputs.days[-1], cancel=lambda: False, log=[].append)
    batch.raw = dict.fromkeys(markets, stock_prices)

    patched, states, origins = batch.prepare(inputs, (5,))

    assert calls == [tuple(markets), code_b] and states == {}
    assert origins[code_a][gap] == "qmt_shared" and origins[code_b][gap] == "tencent"
    assert patched.stocks[code_b][gap].volume == 100
    assert all(patched.matching_proof(code, inputs.days[-6:]) for code in markets)
    assert all(gap not in inputs.stocks[code] for code in markets)
    assert repair.aligned_backup(stock_prices, {**observed, inputs.days[-1]: replace(observed[inputs.days[-1]], close_price=1)}) == {}


@pytest.mark.parametrize("fault", ["", "wrong_code", "adjusted", "repeat", "bool", "columns", "invalid_day", "nan"])
def test_repair_tencent_request_and_units(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """按缺口日期只请求原价日线。代码、日期、复权或量价异常均不能取得残缺结果。"""
    from client.services import sector_rotation_input_repair as repair

    day = date(2026, 12, 18)
    calls: list[str] = []
    row: list[Any] = [str(day), "1490", "1516.44", "1522", "1486.60", "33470", {}, "0.27", "504442.60"]
    data: dict[str, Any] = {"day": [["2026-12-17", *row[1:]], row], "qt": {"sh600519": ["1", "贵州茅台", "600519"]}}
    if fault == "wrong_code":
        data["qt"]["sh600519"][2] = "600000"
    elif fault == "adjusted":
        data["qfqday"] = data.pop("day")
    elif fault == "repeat":
        data["day"].append(row)
    elif fault == "bool":
        row[5] = True
    elif fault == "invalid_day":
        row[0] = "2026-12-18-error"
    elif fault == "nan":
        row[8] = "NaN"
    elif fault == "columns":
        row.pop()

    def read(url: str, timeout: float, *, upstream: str, params: dict[str, str]) -> SimpleNamespace:
        assert upstream == "tencent" and timeout <= 4 and "newfqkline" in url
        calls.append(params["param"])
        return SimpleNamespace(json=lambda: {"code": 0, "data": {"sh600519": data}})

    monkeypatch.setattr(repair, "public_response", read)
    monkeypatch.setattr(repair, "read_public_capability", lambda _upstream, _capability, fetch: fetch())
    if fault:
        with pytest.raises(repair.MarketReadError) as caught:
            repair._read_tencent("600519.SH", day, day)
        assert caught.value.reason == "source_payload_invalid"
    else:
        result = repair._read_tencent("600519.SH", day, day)
        assert list(result) == [day]
        bar = result[day]
        assert (bar.open_price, bar.high_price, bar.low_price, bar.close_price) == (1490, 1522, 1486.60, 1516.44)
        assert bar.amount == pytest.approx(5_044_426_000)
        assert repair.aligned_backup({day: replace(bar, volume_hand=33470)}, result)[day].volume_hand == 33470
    assert calls == ["sh600519,day,2026-12-18,2026-12-18,1,"]


def test_rotation_excludes_a_gap_in_the_ten_day_window_independently() -> None:
    inputs = _inputs(missing=(1, -11))

    payload, evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)

    row = next(row for row in payload["boards"].values() if row["name"] == "行业甲")
    assert row["windows"]["3"]["rank"] == 1
    assert row["windows"]["5"]["rank"] == 1
    assert row["windows"]["10"]["rank"] is None
    assert row["windows"]["10"]["valid_count"] == 4
    assert evidence[row["board_id"]]["windows"]["10"]["members"][0]["reason_code"] == "missing_dates"


def test_industry_repairs_only_requested_window_and_records_specific_bar_gap() -> None:
    inputs = _inputs(missing=(1, -11))
    full, full_evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)

    payload, evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE, windows=(10,))

    row = next(row for row in payload["boards"].values() if row["name"] == "行业甲")
    board_id = row["board_id"]
    diagnostics = payload["window_status"]["10"]["diagnostics"]
    assert set(payload["window_status"]) == set(payload["benchmark"]["windows"]) == {"10"}
    assert set(row["windows"]) == set(evidence[board_id]["windows"]) == {"10"}
    assert row["windows"]["10"] == full["boards"][board_id]["windows"]["10"]
    assert row["rank_history"] == full["boards"][board_id]["rank_history"]
    assert evidence[board_id]["windows"]["10"] == full_evidence[board_id]["windows"]["10"]
    assert diagnostics["retryable"] is True
    assert diagnostics["missing_daily_dates"] == [str(inputs.days[-11])]
    assert diagnostics["insufficient_sample_count"] == 1 and diagnostics["missing_proof_count"] == 0


def test_industry_distinguishes_small_samples_and_unverified_adjustment() -> None:
    inputs = _inputs(split=True)
    payload, _, _ = build_sector_rotation(inputs, VERIFIED_SOURCE, windows=(10,))
    diagnostics = payload["window_status"]["10"]["diagnostics"]

    assert diagnostics["retryable"] is True
    assert diagnostics["missing_proof_count"] == 1 and diagnostics["missing_daily_dates"] == []
    smaller = replace(inputs, industry={**inputs.industry, "000001.SZ": "行业丙"})
    payload, _, _ = build_sector_rotation(smaller, VERIFIED_SOURCE, windows=(10,))
    diagnostics = payload["window_status"]["10"]["diagnostics"]
    assert diagnostics["retryable"] is False
    assert diagnostics["insufficient_sample_count"] == 2 and diagnostics["missing_proof_count"] == 0


def test_rotation_keeps_short_windows_when_earlier_evidence_is_missing() -> None:
    inputs = _inputs(split=True)

    payload, unused_evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)
    row = next(r for r in payload["boards"].values() if r["name"] == "行业甲")

    assert payload["status"] == "partial"
    assert row["windows"]["1"]["rank"] is not None
    assert row["windows"]["5"]["rank"] is None
    assert row["windows"]["5"]["valid_count"] == 4
    assert row["state"] == "unverified"


def test_market_coverage_is_applied_independently_to_each_window() -> None:
    inputs = _inputs(market_gap=True)

    payload, unused_evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)

    assert payload["window_status"]["1"]["status"] == "ready"
    assert payload["window_status"]["5"]["reason_code"] == "market_coverage"
    assert all(r["windows"]["5"]["rank"] is None for r in payload["boards"].values())


def test_compute_does_not_publish_when_requested_day_lacks_market_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = _inputs()
    day = sample.days[-1]
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, sample.days)
    now = datetime(day.year, day.month, day.day, 16, 0, tzinfo=BEIJING)
    inputs = replace(sample, counts={**sample.counts, day: 0})
    monkeypatch.setattr(archive, "load_analysis_input", lambda *args, **kwargs: inputs)
    monkeypatch.setattr(archive, "_publish", lambda *args: pytest.fail("缺少行情覆盖时不应归档"))

    result = archive.compute_sector_rotation(day, calendar, now=now)
    before_close = archive.compute_sector_rotation(day, calendar, now=now.replace(hour=14))

    assert (result["status"], result["reason_code"], result["archived"]) == ("unavailable", "market_coverage", False)
    assert before_close["reason_code"] == "market_not_closed"


def test_rotation_rejects_equal_count_sample_change_at_95_percent_coverage() -> None:
    sample = _inputs()
    bars = sample.stocks["000001.SZ"]
    stocks = {f"{i:06}.SZ": dict(bars) for i in range(1, 21)}
    groups = dict.fromkeys(stocks, "行业甲")
    proofs = {code: sample.proofs["000001.SZ"] for code in stocks}
    stocks["000001.SZ"].pop(sample.days[-1])
    stocks["000002.SZ"].pop(sample.days[-7])
    inputs = replace(sample, stocks=stocks, industry=groups, proofs=proofs, counts=dict.fromkeys(sample.days, 20))

    payload, evidence, unused_fingerprint = build_sector_rotation(inputs, VERIFIED_SOURCE)
    row = next(iter(payload["boards"].values()))

    assert row["windows"]["5"]["rank"] == 1
    assert row["windows"]["5"]["valid_count"] == 19
    assert row["rank_history"][-2]["rank"] == 1
    assert row["rank_history"][-1]["reason_code"] == "ranking_pool_changed"
    assert evidence[row["board_id"]]["comparison"]["reason_code"] == "sample_changed"


def test_fingerprint_is_repeatable_and_sensitive_to_price_revisions() -> None:
    original = build_sector_rotation(_inputs(), VERIFIED_SOURCE)[2]

    assert build_sector_rotation(_inputs(), VERIFIED_SOURCE)[2] == original
    assert build_sector_rotation(_inputs(revised=True), VERIFIED_SOURCE)[2] != original


def test_archive_query_keeps_explicit_unavailable_date_and_partial_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "_read_snapshot", lambda *args: None)

    result = archive.query_sector_rotation(trade_date="2026-10-09", version="117.1-r4")
    assert result["status"] == "unavailable"
    assert result["trade_date"] == "2026-10-09"
    assert result["version"] == "117.1-r4"

    intraday = archive.query_sector_rotation(mode="intraday", trade_date="2026-10-09", slot="09:35")
    assert (intraday["status"], intraday["trade_date"], intraday["slot"]) == (
        "unavailable", "2026-10-09", "09:35",
    )


def _matrix_snapshot(day: date, revision: int, dates: tuple[date, ...]) -> dict:
    boards = {}
    for board_id, rank in (("b", 10), ("a", 10), ("c", 11), ("d", None)):
        boards[board_id] = {
            "board_id": board_id, "name": board_id, "state_label": "当前偏强",
            "windows": {
                "5": {"rank": 1, "return_pct": 5, "excess_pp": 3, "breadth_pct": 50},
                "20": {"rank": rank, "return_pct": 20, "excess_pp": 12, "breadth_pct": 70},
            },
        }
    return {
        "trade_date": day, "rule_version": "117.1", "revision": revision,
        "summary_json": json.dumps({
            "calendar_source": VERIFIED_SOURCE, "rank_pool": {str(d): [] for d in dates},
            "window_status": {str(w): {"status": "partial", "reason": "部分行业证据未齐"} for w in (5, 20)},
            "boards": boards,
        }),
    }


def test_matrix_uses_daily_archives_and_retains_equal_ranks(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = tuple(date.fromisoformat(d) for d in
                  ("2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01"))
    anchor = _matrix_snapshot(dates[-1], 4, dates)
    prior = _matrix_snapshot(dates[2], 3, ())

    def read_anchor(day: date | None, version: str, board_id: str, group: str) -> dict:
        assert (day, version, board_id, group) == (dates[-1], "117.1-r4", "", "industry")
        return anchor

    def read_earlier(sql: str, args: tuple) -> list[dict]:
        assert "evidence_json" not in sql
        assert args == ("industry", *dates[:-1])
        return [prior]

    monkeypatch.setattr(archive, "_read_snapshot", read_anchor)
    monkeypatch.setattr(archive, "_archive_read", read_earlier)

    columns = archive.query_sector_rotation_matrix(trade_date=str(dates[-1]), version="117.1-r4", window=20)["columns"]

    assert [c["date"] for c in columns] == list(map(str, reversed(dates)))
    assert [c["version"] for c in columns] == ["117.1-r4", None, "117.1-r3", None, None]
    assert columns[1]["status"] == "unavailable" and columns[1]["rows"] == []
    assert columns[0]["reason"] == "部分行业证据未齐"
    assert columns[0]["rows"] == [
        {"board_id": code, "name": code, "rank": 10, "return_pct": 20,
         "excess_pp": 12, "breadth_pct": 70, "state_label": "当前偏强"}
        for code in ("a", "b")
    ]


def test_matrix_keeps_missing_anchor_in_verified_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = tuple(date.fromisoformat(d) for d in
                  ("2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01"))
    monkeypatch.setattr(archive, "_read_snapshot", lambda *args: None)
    monkeypatch.setattr(archive, "_archive_read", lambda *args: [])
    monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days",
                        lambda self: VerifiedTradingDays(VERIFIED_SOURCE, dates))

    columns = archive.query_sector_rotation_matrix(trade_date=str(dates[-1]), version="117.1-r999")["columns"]

    assert [col["date"] for col in columns] == list(map(str, reversed(dates)))
    assert columns[0]["reason"] != columns[1]["reason"]
    assert all(col["rows"] == [] and col["version"] is None for col in columns)
    assert archive.query_sector_rotation_matrix()["columns"] == []


def test_matrix_down_ranks_formal_declines_by_absolute_return_and_retains_ties(monkeypatch: pytest.MonkeyPatch) -> None:
    day = date(2026, 12, 1)
    snapshot = _matrix_snapshot(day, 4, (day,))
    payload = json.loads(snapshot["summary_json"])
    boards = payload["boards"]
    boards.clear()
    losses = [(f"loss-{i}", -20 + i, 120 - i) for i in range(9)]
    metrics = [*losses, ("tie-z", -1, 15), ("tie-a", -1, 16), ("loss-cut", -.5, 13),
               ("flat", 0, 12), ("gain", 3, 11), ("unranked", -30, None)]
    for board_id, value, rank in metrics:
        boards[board_id] = {
            "board_id": board_id, "name": board_id, "state_label": "当前偏强",
            "windows": {"5": {"rank": rank, "return_pct": value, "excess_pp": -2 * value, "breadth_pct": 50}},
        }
    snapshot["summary_json"] = json.dumps(payload)
    monkeypatch.setattr(archive, "_read_snapshot", lambda *args: snapshot)

    result = archive.query_sector_rotation_matrix(trade_date=str(day), direction="down")

    rows = result["columns"][0]["rows"]
    assert [(row["board_id"], row["rank"]) for row in rows] == [
        *((board_id, i) for i, (board_id, _, _) in enumerate(losses, 1)), ("tie-a", 10), ("tie-z", 10),
    ]
    assert rows[0]["return_pct"] == -20 and rows[0]["excess_pp"] == 40


def test_matrix_down_retains_archive_for_no_declines_and_uses_original_unavailable_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    days = (date(2026, 11, 30), date(2026, 12, 1))
    anchor = _matrix_snapshot(days[-1], 4, days)
    prior = _matrix_snapshot(days[0], 3, ())
    payload = json.loads(prior["summary_json"])
    payload["window_status"]["5"] = {"status": "unavailable", "reason": "缺少可核验排名"}
    for board in payload["boards"].values():
        board["windows"]["5"]["rank"] = None
    prior["summary_json"] = json.dumps(payload)
    monkeypatch.setattr(archive, "_read_snapshot", lambda *args: anchor)
    monkeypatch.setattr(archive, "_read_matrix_history", lambda *args: [prior])

    columns = archive.query_sector_rotation_matrix(trade_date=str(days[-1]), direction="down")["columns"]

    assert [(col["status"], col["reason"], col["version"], col["rows"]) for col in columns] == [
        ("partial", "当日无下跌板块", "117.1-r4", []),
        ("unavailable", "缺少可核验排名", "117.1-r3", []),
    ]
    with pytest.raises(ValueError, match="方向"):
        archive.query_sector_rotation_matrix(direction="invalid")


@pytest.mark.parametrize("direction", (None, "down"))
def test_matrix_get_parses_query_and_envelopes_result(monkeypatch: pytest.MonkeyPatch, direction: str | None) -> None:
    from flask import Flask
    from client.app.market_api import market_bp

    expected_direction = direction or "up"

    def query(*, trade_date: str, version: str, window: int, group: str, direction: str) -> dict:
        assert (trade_date, version, window, group) == ("2026-12-01", "117.2-r4", 10, "concept")
        assert direction == expected_direction
        return {"columns": []}

    monkeypatch.setattr(archive, "query_sector_rotation_matrix", query)
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    url = "/api/local/market/sector-rotation/matrix"

    client = app.test_client()
    params = {"date": "2026-12-01", "version": "117.2-r4", "window": "10", "group": "concept"}
    if direction is not None:
        params["direction"] = direction
    response = client.get(url, query_string=params)

    assert response.status_code == 200 and response.json == {"code": 200, "data": {"columns": []}}
    assert client.get(url, query_string={"window": "invalid"}).status_code == 400


def test_matrix_rise_counts_only_time_aligned_daily_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """连涨与显示的区间收益独立，历史格子不会读取之后的涨幅。"""
    dates = tuple(date.fromisoformat(value) for value in
                  ("2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01"))
    anchor = _matrix_snapshot(dates[-1], 4, dates)
    snapshots = [_matrix_snapshot(day, idx + 1, ()) for idx, day in enumerate(dates[:-1])]
    for row, change in zip([*snapshots, anchor], (None, 1, 2, -1, 1)):
        payload = json.loads(row["summary_json"])
        payload["boards"]["a"]["windows"]["1"] = {"return_pct": change}
        row["summary_json"] = json.dumps(payload)
    monkeypatch.setattr(archive, "_read_snapshot", lambda *_: anchor)
    monkeypatch.setattr(archive, "_read_matrix_history", lambda *_: snapshots)

    result = archive.query_sector_rotation_matrix(trade_date=dates[-1].isoformat(), window=5)

    rows = [next(row for row in column["rows"] if row["board_id"] == "a") for column in result["columns"]]
    assert [(row.get("rise_streak"), row.get("rise_streak_is_lower_bound")) for row in rows] == [
        (1, False), (0, False), (2, True), (1, True), (None, None),
    ]
    assert rows[1]["fall_streak"] == 1 and rows[1]["fall_streak_is_lower_bound"] is False


def test_window_repair_preserves_complete_window_metrics_and_evidence() -> None:
    """补 20 日窗口时，完整 5 日榜、基准和成分凭据保持原内容。"""
    base, base_evidence, _ = build_sector_rotation(_inputs(), VERIFIED_SOURCE)
    candidate, evidence, _ = build_sector_rotation(_inputs(revised=True), VERIFIED_SOURCE, windows=(5, 20))
    board_id = next(iter(base["boards"]))
    base["window_status"]["20"]["status"] = "partial"
    base["coverage"]["window_counts"]["20"] = 0
    old_five = deepcopy(base["boards"][board_id]["windows"]["5"])
    old_five_evidence = deepcopy(base_evidence[board_id]["windows"]["5"])
    old_benchmark = base["benchmark"]["windows"]["5"]

    result = archive._merge_repaired_windows(base, base_evidence, candidate, evidence)

    assert result is not None
    changed, changed_evidence = result
    assert changed["boards"][board_id]["windows"]["5"] == old_five
    assert changed_evidence[board_id]["windows"]["5"] == old_five_evidence
    assert changed["benchmark"]["windows"]["5"] == old_benchmark
    assert changed["window_status"]["20"] == candidate["window_status"]["20"]
    assert changed_evidence[board_id]["windows"]["20"] == evidence[board_id]["windows"]["20"]


def test_window_repair_retains_existing_rank_when_fresh_coverage_replaces_its_board() -> None:
    """参评数相同但名录缩减时，不替换已核验的榜单。"""
    base, base_evidence, _ = build_sector_rotation(_inputs(), VERIFIED_SOURCE)
    candidate, evidence, _ = build_sector_rotation(_inputs(), VERIFIED_SOURCE, windows=(20,))
    first, second = list(base["boards"])
    base["window_status"]["20"]["status"] = "partial"
    base["coverage"]["window_counts"]["20"] = candidate["coverage"]["window_counts"]["20"] = 1
    base["boards"][first]["windows"]["20"]["rank"] = 1
    base["boards"][second]["windows"]["20"]["rank"] = None
    candidate["boards"][first]["windows"]["20"]["rank"] = None
    candidate["boards"][second]["windows"]["20"]["rank"] = 1
    original = deepcopy(base)

    result = archive._merge_repaired_windows(base, base_evidence, candidate, evidence)

    assert result is not None and result[0] == original


def test_old_revision_does_not_claim_new_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧修订缺少新增窗口时保留归档和交易日，并给出明确原因。"""
    trade_day = date(2026, 12, 1)
    snapshot = _matrix_snapshot(trade_day, 4, (trade_day,))
    monkeypatch.setattr(archive, "_read_snapshot", lambda *args: snapshot)

    result = archive.query_sector_rotation(group="industry", window=3, version="117.1-r4")
    column = archive.query_sector_rotation_matrix(window=3, version="117.1-r4")["columns"][0]

    assert (result["status"], result["reason_code"], result["trade_date"], result["version"]) == (
        "unavailable", "window_not_archived", "2026-12-01", "117.1-r4",
    )
    assert (column["status"], column["date"], column["version"], column["rows"]) == (
        "unavailable", "2026-12-01", "117.1-r4", [],
    )


@pytest.mark.integration
def test_archive_concurrent_idempotency_and_explicit_revision() -> None:
    from client.services.db_pool import DB_CONFIG, execute_write

    assert DB_CONFIG["database"] == "QTrader_test"
    day = date(2098, 9, 29)
    now = datetime(2098, 9, 29, 16, 0, tzinfo=BEIJING)
    inputs = _inputs()
    payload, evidence, input_hash = build_sector_rotation(inputs, VERIFIED_SOURCE)
    fingerprint = hashlib.sha256((input_hash + uuid4().hex).encode()).hexdigest()
    revised, revised_evidence, revised_hash = build_sector_rotation(_inputs(revised=True), VERIFIED_SOURCE)
    revision = hashlib.sha256((revised_hash + uuid4().hex).encode()).hexdigest()
    payload["trade_date"] = revised["trade_date"] = str(day)
    board_id = next(iter(evidence))
    # 模拟真实体量，使最新版本的选择不依赖对大 JSON 正文排序。
    payload["fixture_padding"] = revised["fixture_padding"] = "x" * (512 * 1024)

    try:
        execute_write(archive.CREATE_ARCHIVE)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(archive._publish, day, now, payload, evidence, fingerprint, "industry") for unused in range(2)]
            rows_and_flags = [future.result() for future in pending]
        changed, inserted = archive._publish(day, now + timedelta(minutes=1), revised, revised_evidence, revision, "industry")
        concept, concept_inserted = archive._publish(day, now, payload, evidence, fingerprint, "concept")
        original = archive.query_sector_rotation(group="industry", trade_date=str(day), board_id=board_id,
                                                 version=archive._version(rows_and_flags[0][0]))
        latest = archive.query_sector_rotation(group="all", trade_date=str(day), limit=None)

        assert sorted(flag for unused_row, flag in rows_and_flags) == [False, True]
        assert rows_and_flags[0][0]["revision"] == rows_and_flags[1][0]["revision"]
        assert inserted and latest["version"] == archive._version(changed)
        assert original["version"] != latest["version"]
        assert original["version"] in original["rows"][0]["evidence_link"]
        assert original["rows"][0]["evidence"]["windows"]["5"]["valid_members"]
        assert len(latest["rows"]) == 2 and concept_inserted
        assert latest["groups"]["concept"]["version"] == archive._version(concept)
        assert "group=concept" in latest["groups"]["concept"]["rows"][0]["evidence_link"]
        assert archive.list_sector_rotation_archives(day, day + timedelta(days=1))[str(day)]["version"] == latest["version"]
    finally:
        execute_write(
            "DELETE FROM sector_rotation_daily_archive WHERE trade_date=%s AND input_hash IN (%s,%s)",
            (day, fingerprint, revision),
        )


@pytest.mark.integration
def test_momentum_uses_pinned_trade_day_and_window_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    """锚定修订、旧版缺窗口和未来交易日均以归档实际证据计算。"""
    from client.services.db_pool import DB_CONFIG, execute_write

    assert DB_CONFIG["database"] == "QTrader_test"
    dates = tuple(date(2098, 9, start) for start in (21, 22, 23, 24))
    old_day, previous, anchor, future = dates
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, dates)
    monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days", lambda self: calendar)
    sample, evidence, _ = build_sector_rotation(_inputs(), VERIFIED_SOURCE)
    board_id = next(iter(sample["boards"]))
    writes = [(day, rank, uuid4().hex) for day, rank in (
        (old_day, None), (previous, 8), (anchor, 5), (anchor, 11), (future, 1),
    )]

    try:
        versions = []
        for sequence, (day, rank, fingerprint) in enumerate(writes):
            payload = deepcopy(sample)
            if day == old_day:
                del payload["window_status"]["3"]
                for board in payload["boards"].values():
                    del board["windows"]["3"]
            else:
                payload["boards"][board_id]["windows"]["3"]["rank"] = rank
            observed = datetime(day.year, day.month, day.day, 17, sequence, tzinfo=BEIJING)
            row, _ = archive._publish(day, observed, payload, evidence, fingerprint, "industry")
            versions.append(archive._version(row))
        pinned = archive.query_sector_rotation(trade_date=anchor.isoformat(), group="industry", window=3,
                                                version=versions[2], board_id=board_id)["rows"][0]
        latest = archive.query_sector_rotation(trade_date=anchor.isoformat(), group="industry", window=3,
                                                board_id=board_id)["rows"][0]

        assert pinned["momentum"] == {"consecutive_days": 2, "streak_is_lower_bound": True, "appearances": 2,
                                       "observed_sessions": 2, "lookback_sessions": 3, "rank_change": 3,
                                       "since": previous.isoformat(), "rank_threshold": 10}
        assert [point["status"] for point in pinned["momentum_history"]] == ["unavailable", "ranked", "ranked"]
        assert latest["momentum"]["consecutive_days"] == 0
        assert latest["momentum_history"][-1]["status"] == "outside"
        assert latest["momentum_history"][-1]["trade_date"] == anchor.isoformat()
    finally:
        marks = ",".join(["%s"] * len(writes))
        execute_write(f"DELETE FROM sector_rotation_daily_archive WHERE input_hash IN ({marks})",
                      tuple(fingerprint for _, _, fingerprint in writes))
