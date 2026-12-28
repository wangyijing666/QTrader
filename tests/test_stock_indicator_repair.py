"""用 Spec 123 固定的真实行情验收末笔快照、缺日周期与本地前复权。"""
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from client.services import stock_indicators as indicators
from client.services.qmt_utils import _build_quote_from_tick
from client.services.report_dates import BEIJING

SAVED = json.loads((Path(__file__).parent / "eval/snapshots/stock_indicator_123.json").read_text(
    encoding="utf-8"))["repair_inputs"]
DAY = "2026-12-04"


@pytest.mark.parametrize("symbol,expected", [("600519.SH", (1485, 28, 1.89, 3.08)), ("920319.BJ", (71.97, -7.97, -11.07, 11.12))])
def test_dated_snapshot_replays_original_tick(symbol: str, expected: tuple[float, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    """同笔原始字段按交易日可查，晚于截止的观测不可用。"""
    from client.services import readonly_quotes
    tick = SAVED["qmt_full_tick"]["rows"][symbol]
    quote = {**_build_quote_from_tick(symbol, tick, "贵州茅台" if symbol == "600519.SH" else ""),
             "source": "qmt_shared", "trade_date": DAY, "status": "market_closed", "market_open": False,
             "checked_at": "2026-12-07T01:00:00+08:00"}
    monkeypatch.setattr(readonly_quotes.quote_reader, "read", lambda *_: {"data": {symbol: quote}})
    group = {"symbols": [symbol], "metrics": ["reference_close", "change", "change_pct", "amplitude_pct"],
             "time": {"mode": "on_date", "date": DAY}}
    get = indicators.fin_base_stock_indicator_query

    rows = get([group], snapshot_only=True)["results"]

    assert [round(r["value"], 2) if r["value"] is not None else None for r in rows] == list(expected)
    assert all(r["as_of"] == quote["as_of"] and r["status"] == "ok" for r in rows)
    assert all(r["value"] is None for r in get([{**group, "known_at": DAY + "T15:00:00+08:00"}], snapshot_only=True)["results"])


@pytest.mark.parametrize("window", [
    {"mode": "last_n_bars", "period": "D", "n": 5},
    {"mode": "last_n_bars", "period": "W", "n": 1, "allow_missing_sessions": True},
    {"mode": "last_n_bars", "period": "W", "n": 1},
])
def test_sparse_bars_use_saved_trade_dates(window: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """真实缺日按根、按交易日和按周三种口径保留不同的结果。"""
    raw = SAVED["sparse_daily"]
    monkeypatch.setattr(indicators, "raw_bars", lambda _s, a, b: ("通达信测试存证", {
        k: v for k, v in raw["raw_bars"].items() if str(a) <= k <= str(b)}))
    group = {"symbols": [raw["symbol"]], "metrics": ["close"], "time": {**window, "end": DAY}}

    result = indicators.fin_base_stock_indicator_query([group])

    assert result["results"], result
    row = result["results"][0]
    if window["period"] == "D":
        assert [(p["trade_date"], p["value"]) for p in row["value"]] == [(d, float(v)) for d, v in raw["observed_closes"].items()]
    elif window.get("allow_missing_sessions"):
        point, = row["value"]
        assert point["value"] == 3.8 and point["status"] == "partial" and point["period_complete"] is True
        assert point["coverage"] == {"expected": 5, "available": 4, "missing": ["2026-12-02"]}
    else:
        assert row["value"] is None
    assert "2026-12-02" in row["coverage"]["missing"]


def test_local_five_days_use_known_snapshot_and_raw_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """通过正常通达信导入重放两组真实样本，检查同批价格、跨除权日和历史可见性。"""
    from struct import Struct
    from client.services import tdx_import_service as tdx
    from client.services.db_pool import execute_write

    s, cross = SAVED["local_daily"], SAVED["cross_ex_date"]
    original = s["rows"]
    raw = {**cross["raw_bars"], **{r["date"]: [*[float(r[k]) for k in indicators.BAR_KEYS[:4]],
           r["volume_shares"], float(r["amount"])] for r in original}}
    path = tmp_path / "vipdoc/sh/lday/sh600519.day"
    path.parent.mkdir(parents=True)
    record = Struct("<IIIIIfII")
    path.write_bytes(b"".join(record.pack(int(d.replace("-", "")), *[round(p * 100) for p in v[:4]],
                                         v[5], v[4], 0) for d, v in sorted(raw.items())))
    service = tdx.TdxImportService(tdx.TdxImportConfig(tdx_path=str(tmp_path)), query_fn=lambda *_: [],
                                   write_daily_fn=len, xdxr_fetcher=lambda *_: cross["xdxr"])
    previous = datetime.now(BEIJING)
    stats = service.import_daily(inventory={"daily": {}}, codes=[s["symbol"]], end_date=date.fromisoformat(DAY),
                                 report_days=tuple(date.fromisoformat(d) for d in raw))
    assert stats["proof_codes"] == 1
    monkeypatch.setattr(indicators, "tdx_root", lambda: tmp_path)
    g = {"symbols": [s["symbol"]], "metrics": list(indicators.BAR_KEYS), "price_basis": "forward_adjusted",
         "time": {"mode": "last_n_sessions", "n": 5, "end": DAY}}

    try:
        result = indicators.fin_base_stock_indicator_query([g], local_only=True)
        for r in result["results"]:
            key = "volume_shares" if r["metric"] == "volume" else r["metric"]
            assert r["status"] == "ok" and r["adjustment_date"] == DAY, r
            assert [p["value"] for p in r["value"]] == [float(v[key]) for v in original]

        crossed = indicators.fin_base_stock_indicator_query([{**g, "time": {"mode": "range", "start": "2026-06-25",
                                                                           "end": "2026-06-26"}}], local_only=True)
        assert [r["value"][0]["value"] for r in crossed["results"]] == [1178.98, 1198.98, 1171.98, 1184.08, 4844649, 5860481536]
        early = indicators.fin_base_stock_indicator_query([{**g, "time": {"mode": "on_date", "date": DAY},
                                                           "known_at": DAY + "T15:00:00+08:00"}], local_only=True)
        assert all(r["value"] is None for r in early["results"])
    finally:
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s AND adjustment_date=%s AND read_at>=%s",
                      (s["symbol"], DAY, previous.replace(tzinfo=None)))


def test_archive_keeps_last_observation_and_native_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """按乱序重放两笔，校验历史快照的交易时间、幂等写入和量额精度。"""
    from datetime import timedelta
    from client.services import readonly_quotes
    from client.services.db_pool import execute_write
    from client.services.stock_quote_archive import archived_quotes, save_market_ticks
    from client.services.market_quote_time import quote_timestamp

    symbol = "920319.BJ"
    tick = SAVED["qmt_full_tick"]["rows"][symbol]
    last = quote_timestamp(_build_quote_from_tick(symbol, tick)["as_of"])
    before = {**tick, "time": tick["time"] - 60000}
    observed = last + timedelta(minutes=2)
    key = (symbol, last.date())
    execute_write("DELETE FROM stock_daily_quote_snapshot WHERE stock_code=%s AND trade_date=%s", key)
    try:
        save_market_ticks({symbol: before}, observed)
        save_market_ticks({symbol: tick}, observed)
        save_market_ticks({symbol: before}, observed + timedelta(seconds=1))
        save_market_ticks({symbol: tick}, observed + timedelta(seconds=2))
        saved = archived_quotes([symbol], last.date(), observed)[symbol]
        assert quote_timestamp(saved["as_of"]) == last
        assert quote_timestamp(saved["checked_at"]) == observed
        assert saved["observed_volume_hands"] == tick["volume"] == 36875
        assert archived_quotes([symbol], last.date(), last - timedelta(seconds=1)) == {}
        monkeypatch.setattr(readonly_quotes.quote_reader, "read", lambda *_: {"data": {}})
        group = {"symbols": [symbol], "metrics": ["volume", "amount"], "time": {"mode": "last_snapshot", "date": DAY}}
        result = indicators.fin_base_stock_indicator_query([group])["results"]
        assert [(r["value"], r["unit"]) for r in result] == [(36875, "手"), (tick["amount"], "元")]
        assert indicators.fin_base_stock_indicator_query([{**group, "metrics": ["volume"], "display_unit": "股"}])["results"][0]["value"] is None
    finally:
        execute_write("DELETE FROM stock_daily_quote_snapshot WHERE stock_code=%s AND trade_date=%s", key)


def test_sparse_view_and_analysis_keep_period_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """取图和分析沿用周线的覆盖状态，并保留本地六列显式单位。"""
    from client.services import chat_analysis
    from client.services.stock_indicator_views import view

    sample = SAVED["sparse_daily"]
    monkeypatch.setattr(indicators, "raw_bars", lambda *_: ("通达信测试存证", sample["raw_bars"]))
    group = {"symbols": [sample["symbol"]], "metrics": list(indicators.BAR_KEYS),
             "time": {"mode": "last_n_bars", "period": "W", "n": 1, "end": DAY, "allow_missing_sessions": True}}
    result = indicators.fin_base_stock_indicator_query([group])
    daily = view("kline", sample["symbol"], result, "1w")["data"]
    _, facts = chat_analysis._kline(daily, date.fromisoformat(DAY), None, 1)
    assert facts["period_coverage"][DAY] == {"expected": 5, "available": 4, "missing": ["2026-12-02"]}
    assert facts["last_close"] == 3.8 and facts["partial_dates"] == ["2026-12-02"]

    bar = SAVED["local_daily"]["rows"][-1]
    local = {"code": "600519.SH", "dates": [DAY], "close": [float(bar["close"])], "volume": [bar["volume_shares"]],
             "volume_unit": "股", "source": "mysql", "data_source": "tdx", "adjustment_date": DAY}
    _, known = chat_analysis._kline(local, date.fromisoformat(DAY), None, 1)
    assert known["volume_unit"] == "股" and known["last_bars"][0]["volume"] == 5751546 and known["adjustment_date"] == DAY


def test_empty_week_and_short_daily_window_keep_actual_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """全周无记录即使放宽也不给价格，根数不足只交付库存。"""
    sample = SAVED["sparse_daily"]
    bars = {"2026-11-27": sample["raw_bars"]["2026-11-27"]}
    monkeypatch.setattr(indicators, "raw_bars", lambda *_: ("通达信测试存证", bars))
    base = {"symbols": [sample["symbol"]], "metrics": ["close"]}
    windows = [{"mode": "last_n_bars", "period": "W", "n": 1, "end": DAY, "allow_missing_sessions": True},
               {"mode": "last_n_bars", "period": "D", "n": 5, "end": DAY}]
    weekly, daily = indicators.fin_base_stock_indicator_query([{**base, "time": w} for w in windows])["results"]
    assert weekly["value"] is None and weekly["period_coverage"][0]["coverage"]["available"] == 0
    assert daily["status"] == "partial" and daily["coverage"]["available"] == 1 and daily["coverage"]["expected"] == 5


def test_unified_local_history_keeps_every_visible_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一查询覆盖收盘凭据、库内四价及完整凭据，按日去重并保留实际可见时间。"""
    import os
    from decimal import Decimal
    from struct import Struct
    from client.services import report_evidence
    from client.services.report_analysis import PriceProof
    from client.services.chat_stock_indicators import indicator_text

    first, middle, last = (date(2026, 11, n) for n in (25, 26, 27))
    stamp = datetime(2026, 11, 27, 22, 56, 23, 930399, tzinfo=BEIJING)
    seen = datetime(2026, 12, 7, 2, 9, tzinfo=BEIJING)
    symbol = "600519.SH"
    path = tmp_path / "vipdoc/sh/lday/sh600519.day"
    path.parent.mkdir(parents=True)
    path.write_bytes(Struct("<IIIIIfII").pack(20261126, 147000, 147300, 145600, 146900, 4747727360, 3240848, 0))
    os.utime(path, (stamp.timestamp(), stamp.timestamp()))
    monkeypatch.setattr(indicators, "tdx_root", lambda: tmp_path)
    older = PriceProof(stamp, {first: Decimal("1474.84"), middle: Decimal("1469"), last: Decimal("1472.36")})
    complete = PriceProof(seen, {last: Decimal("1472.36")}, {last: [1469.99, 1481.41, 1452.99, 1472.36, 3980835, 5849112576]}, date(2026, 12, 4))
    monkeypatch.setattr(report_evidence, "load_proofs", lambda *a, **kw: {symbol: [complete, older]})
    from client.services import db_pool
    from unittest.mock import patch
    original = db_pool.execute_query
    stored = {"trade_date": middle, "open_price": Decimal("1470"), "high_price": Decimal("1473"),
              "low_price": Decimal("1456"), "close_price": Decimal("1469"), "volume": 32408,
              "amount": Decimal("4747727360"), "available_at": stamp.replace(tzinfo=None)}
    def query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "FROM trade_stock_daily" in sql:
            return [stored] if stored["available_at"] <= params[-1] else []
        return original(sql, params)

    group = {"symbols": [symbol], "metrics": list(indicators.BAR_KEYS), "price_basis": "forward_adjusted",
             "time": {"mode": "range", "start": str(first), "end": str(last)}}
    with patch.object(db_pool, "execute_query", query):
        rows = indicators.fin_base_stock_indicator_query([group], local_only=True)["results"]
        before = indicators.fin_base_stock_indicator_query([{**group, "known_at": "2026-12-04T22:30:00+08:00"}], local_only=True)["results"]

    by_metric = {r["metric"]: r for r in rows}
    assert [p["value"] for p in by_metric["close"]["value"]] == [1474.84, 1469, 1472.36]
    assert [p["value"] for p in by_metric["open"]["value"]] == [None, 1470, 1469.99]
    assert [p["value"] for p in by_metric["volume"]["value"]] == [None, 3240848, 3980835]
    assert [p["adjustment_date"] for p in by_metric["close"]["value"]] == [None, None, DAY]
    assert by_metric["close"]["adjustment_date"] is None
    assert by_metric["open"]["value"][1]["data_version"] == stamp.isoformat()
    assert by_metric["close"]["value"][2]["data_version"] == seen.isoformat()
    assert before[0]["value"][-1]["value"] is None and before[3]["value"][-1]["value"] == 1472.36
    answer = indicator_text(rows)
    assert answer.count("| 2026-11-26 |") == 1 and "None" not in answer and "基准日" in answer
    from client.services.stock_indicator_views import view
    data = view("kline", symbol, {"results": rows})["data"]
    assert data["open"] == [None, 1470, 1469.99] and data["volume"] == [None, 3240848, 3980835]


def test_sparse_receipts_with_equal_bounds_and_later_correction(tmp_path: Path) -> None:
    """同一起止日内一次缺中间日期，后来修订收盘时不能借用修订前的四价。"""
    from datetime import timedelta
    from client.services.db_pool import execute_write
    from client.services.report_evidence import save_proofs
    from client.services.stock_indicator_history import local_history
    from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar

    code = "688996.SH"
    source = SAVED["local_daily"]["rows"][:3]
    days = [date.fromisoformat(row["date"]) for row in source]
    bars = {d: DailyBar(d, *[float(row[k]) for k in indicators.BAR_KEYS[:4]], round(row["volume_shares"] / 100),
                        float(row["amount"]), row["volume_shares"]) for d, row in zip(days, source)}
    stamp = datetime(2026, 12, 5, 3, tzinfo=BEIJING)
    sparse = stamp + timedelta(seconds=1)
    corrected = sparse + timedelta(seconds=1)
    anchor = date.fromisoformat(DAY)
    try:
        save_proofs({code: AdjustedDailySeries(anchor, bars)}, stamp)
        save_proofs({code: AdjustedDailySeries(anchor, {d: bars[d] for d in (days[0], days[-1])})}, sparse)
        # 直接重放只有收盘投影的历史格式，覆盖不同基准且发生修订的观测。
        execute_write("INSERT INTO report_price_evidence(stock_code,read_at,start_date,end_date,closes_json,data_source) "
                      "VALUES (%s,%s,%s,%s,%s,'tdx')",
                      (code, corrected.replace(tzinfo=None), days[1], days[1], json.dumps({str(days[1]): "1482.00"})))

        def visible(cutoff: datetime) -> tuple[dict, dict]:
            _, rows, proof = local_history(code, days[0], days[-1], cutoff, tmp_path / "missing.day", historical_cutoff=True)
            return rows, proof["daily_evidence"]

        original, detail = visible(sparse)
        updated, amended = visible(corrected)
        assert original[str(days[1])][3] == float(source[1]["close"]) and len(original) == 3
        assert detail[str(days[1])]["data_version"] == stamp.isoformat()
        assert updated[str(days[1])] == [None, None, None, 1482.0, None, None]
        assert amended[str(days[1])]["data_version"] == corrected.isoformat()
    finally:
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s AND read_at BETWEEN %s AND %s",
                      (code, stamp.replace(tzinfo=None), corrected.replace(tzinfo=None)))


def test_partial_adjustment_evidence_limits_only_price_comparisons() -> None:
    """不同复权口径的数值可以逐日读出，只有取得共同证据的序列才计算收益。"""
    from client.services.chat_analysis import _kline

    sample = SAVED["local_daily"]["rows"][-2:]
    days = [row["date"] for row in sample]
    data = {"dates": days, "period": "1d", "adjustment_dates": {days[0]: None, days[1]: DAY},
            **{k: [float(row[k]) for row in sample] for k in ["open", "high", "low", "close"]},
            "volume": [row["volume_shares"] for row in sample]}
    _, points = _kline(data, None, None, 2, keep_close_series=True)
    _, checked = _kline({**data, "close_series_evidence_ref": "收盘窗口存证"}, None, None, 2, keep_close_series=True)
    assert points["last_close"] == 1513 and points["close_change_pct"] is None and points["highest"] is None
    assert points["volume_range"]["max"] == 5751546 and "daily_closes" not in points
    assert checked["daily_closes"][-1]["close"] == 1513 and checked["close_change_pct"] > 0 and checked["highest"] is None


def test_one_capture_combines_dates_and_rejects_conflicting_retry() -> None:
    """同一次真实观测的分段及重试只落一行；冲突应显式回滚。"""
    from dataclasses import replace
    from client.services.db_pool import execute_query, execute_write
    from client.services.report_evidence import save_proofs
    from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar

    samples = SAVED["local_daily"]["rows"][-2:]
    bars = [DailyBar(date.fromisoformat(r["date"]), *[float(r[k]) for k in indicators.BAR_KEYS[:4]],
                     round(r["volume_shares"] / 100), float(r["amount"]), r["volume_shares"]) for r in samples]
    code = "688995.SH"
    anchor = bars[-1].trade_date
    stamp = datetime(2026, 12, 5, 3, 15, tzinfo=BEIJING)
    key = code, stamp.replace(tzinfo=None)

    def save(records: list[DailyBar]) -> int:
        return save_proofs({code: AdjustedDailySeries(anchor, {b.trade_date: b for b in records})}, stamp)

    try:
        save([replace(bars[0], volume_shares=None)])
        save(bars)
        save([bars[-1]])
        with pytest.raises(ValueError, match="字段冲突"):
            save([replace(bars[-1], high_price=bars[-1].high_price + 1)])
        stored, = execute_query("SELECT closes_json,bars_json FROM report_price_evidence WHERE stock_code=%s AND read_at=%s", key)
        actual = json.loads(stored["bars_json"])
        assert len(actual) == 2 and actual[str(bars[0].trade_date)][4] == bars[0].volume_shares
        assert actual[str(anchor)] == [*bars[-1].stored_prices(), 5751546, bars[-1].amount]
        assert set(json.loads(stored["closes_json"])) == set(actual)
    finally:
        execute_write("DELETE FROM report_price_evidence WHERE stock_code=%s AND read_at=%s", key)


def test_unversioned_prices_and_exact_shares_obey_visibility(tmp_path: Path) -> None:
    """现存无版本行只能按当前观察交付，整手与文件不符时只缺股数。"""
    import os
    from struct import Struct
    from client.services.db_pool import execute_write
    from client.services.stock_indicator_history import local_history

    code, day = "688994.SH", date(2026, 11, 26)
    cutoff = datetime(2026, 12, 5, 3, tzinfo=BEIJING)
    path = tmp_path / "same-stock.day"
    path.write_bytes(Struct("<IIIIIfII").pack(20261126, 147000, 147300, 145600, 146900, 4747727360, 3240848, 0))
    os.utime(path, (cutoff.timestamp() - 60, cutoff.timestamp() - 60))
    key = code, day
    try:
        execute_write("INSERT INTO trade_stock_daily(stock_code,trade_date,open_price,high_price,low_price,close_price,"
                      "volume,amount,data_source,available_at) VALUES (%s,%s,1470,1473,1456,1469,32408,4747727360,'tdx',NULL)", key)
        _, current, proof = local_history(code, day, day, cutoff, path, historical_cutoff=False)
        _, previous, _ = local_history(code, day, day, cutoff, path, historical_cutoff=True)
        assert current[str(day)] == [1470, 1473, 1456, 1469, 3240848, 4747727360] and previous == {}
        assert proof["daily_evidence"][str(day)]["data_version"] is None
        execute_write("UPDATE trade_stock_daily SET volume=32407,available_at=%s WHERE stock_code=%s AND trade_date=%s",
                      (cutoff.replace(tzinfo=None), *key))
        _, mismatched, _ = local_history(code, day, day, cutoff, path, historical_cutoff=True)
        assert mismatched[str(day)] == [1470, 1473, 1456, 1469, None, 4747727360]
        execute_write("UPDATE trade_stock_daily SET volume=32408 WHERE stock_code=%s AND trade_date=%s", key)
        os.utime(path, (cutoff.timestamp() + 60, cutoff.timestamp() + 60))
        _, late_file, _ = local_history(code, day, day, cutoff, path, historical_cutoff=True)
        assert late_file[str(day)] == mismatched[str(day)]
    finally:
        execute_write("DELETE FROM trade_stock_daily WHERE stock_code=%s AND trade_date=%s", key)
