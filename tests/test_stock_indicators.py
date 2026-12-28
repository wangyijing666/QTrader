"""个股指标工具的公开契约、真实价格口径与旧入口退役。"""
from datetime import date, datetime
from pathlib import Path
import struct
from typing import Any

import pytest

from client.services import stock_indicators as indicators


def test_historical_close_matches_raw_day_and_keeps_missing_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """核对指定日原价、多股顺序及部分缺数。"""
    path = tmp_path / "vipdoc/sh/lday/sh600519.day"
    path.parent.mkdir(parents=True)
    path.write_bytes(struct.pack("<IIIIIfII", 20261204, 120, 160, 110, 155, 3100.0, 2000, 0))
    monkeypatch.setattr(indicators, "tdx_root", lambda: tmp_path)
    args = [{"symbols": ["600519.SH", "000858.SZ"], "metrics": ["close"], "time": {"mode": "on_date", "date": "2026-12-04"}}]

    result = indicators.fin_base_stock_indicator_query(args)

    first, second = result["results"]
    assert result["status"] == "partial"
    assert (first["value"], first["trade_date"], first["basis"], first["unit"]) == (1.55, "2026-12-04", "raw", "元/股")
    assert first["source"] and first["evidence_ref"]
    assert second["symbol"] == "000858.SZ" and second["value"] is None


def test_invalid_groups_and_unknown_metric() -> None:
    """非法请求和目录外字段分别给出具体状态。"""
    assert indicators.fin_base_stock_indicator_query([])["status"] == "invalid_request"
    assert indicators.fin_base_stock_indicator_query([{"symbols": ["../600519.SH"], "metrics": ["close"]}])["status"] == "invalid_request"
    result = indicators.fin_base_stock_indicator_query([{"symbols":["600519.SH"], "metrics":["未来预测PE"]}])
    assert result["results"][0]["status"] == "unsupported"


@pytest.mark.parametrize("old", ["get_market_quote", "get_kline_data", "get_financial_data"])
def test_retired_actions_are_unregistered(old: str) -> None:
    """所有旧名退出全局执行注册。"""
    from client.tools import manager
    assert manager.has("fin_base_stock_indicator_query")
    assert not manager.has(old)
    from client.tools import market_tools

    assert not hasattr(market_tools, old)
    for lookup in (manager.call, manager.call_for_agent, manager.get_info, manager.get_action_func, manager.get_turn_action_func):
        with pytest.raises(KeyError):
            lookup(old)


def test_model_accepts_only_the_public_grouped_requests() -> None:
    """角色框架签名、网关函数声明和实际调用共用分组请求契约。"""
    import asyncio
    import inspect
    from client.app.agent import _prompt_tools_to_openai
    from client.tools import manager

    tool = manager.get_turn_action_func(indicators.TOOL)
    [declaration] = _prompt_tools_to_openai([{"name": indicators.TOOL}])
    assert list(inspect.signature(tool).parameters) == ["requests"]
    assert list(declaration["function"]["parameters"]["properties"]) == ["requests"]
    with pytest.raises(ValueError, match="仅接受 requests"):
        asyncio.run(tool(requests=[], local_only=True))


def test_group_order_units_and_market_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """分组交付保序，成交金额保留原值；港股单项缺口不会影响沪股。"""
    root = tmp_path / "vipdoc/sh/lday"
    root.mkdir(parents=True)
    (root / "sh600519.day").write_bytes(struct.pack("<IIIIIfII", 20261204, 101, 122, 98, 120, 25000, 20000, 0))
    monkeypatch.setattr(indicators, "tdx_root", lambda: tmp_path)
    day = {"mode":"on_date", "date":"2026-12-04"}
    result = indicators.fin_base_stock_indicator_query([
        {"symbols":["600519.SH"], "metrics":["amount"], "time":day, "display_unit":"万元"},
        {"symbols":["00700.HK"], "metrics":["close"], "time":day},
        {"symbols":["600519.SH"], "metrics":["volume", "close"], "time":day}])

    assert result["status"] == "partial"
    rows = result["results"]
    assert [(r["request_index"],r["metric"]) for r in rows] == [(0,"amount"),(1,"close"),(2,"volume"),(2,"close")]
    assert rows[0]["value"] == 2.5 and rows[0]["unit_conversion"]["source_value"] == 25000
    assert rows[1]["status"] == "unsupported" and rows[1]["currency"] is None
    assert rows[2]["value"] == 20000 and rows[2]["unit"] == "股"


def test_snapshot_constraint_rejects_financial_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """只用行情快照时不会读取财报或日线。"""
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("来源限制被越过")

    monkeypatch.setattr(indicators, "raw_bars", forbidden)
    monkeypatch.setattr("client.services.stock_indicator_filings.financial_fields", forbidden)
    group = {"symbols": ["600519.SH"], "metrics": ["revenue","close"], "time":{"mode":"on_date","date":"2026-12-04"}}
    result = indicators.fin_base_stock_indicator_query([group], snapshot_only=True)
    assert [r["reason_code"] for r in result["results"]] == ["source_restricted", "source_restricted"]


def test_report_quarter_must_match_period() -> None:
    """模型明确给的季别须与期末日一致。"""
    from pydantic import ValidationError

    assert indicators.QueryTime(mode="report_period", end_date="2025-12-31", report_type="Q4").end_date == "2025-12-31"
    with pytest.raises(ValidationError):
        indicators.QueryTime(mode="report_period", end_date="2025-12-31", report_type="Q1")


def test_book_levels_limits_and_verified_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一笔快照核对完整盘口、单档手数和实际限价，收盘核价不能代替盘口。"""
    from client.services import readonly_quotes
    from client.services.chat_stock_indicators import indicator_text
    from client.services.qmt_utils import _build_quote_from_tick

    stamp = "2026-12-04T10:30:00+08:00"
    tick = {"time": int(datetime.fromisoformat(stamp).timestamp() * 1000), "lastPrice": 10,
            "lastClose": 10, "askPrice": [10.01, 10.02, 0], "askVol": [1, 17, 0],
            "bidPrice": [9.99, 9.98], "bidVol": [22], "up_stop": 11, "down_stop": 9}
    code = "600519.SH"
    quote = {**_build_quote_from_tick(code, tick), "source": "qmt_shared", "trade_date": stamp[:10], "status": "live"}
    monkeypatch.setattr(readonly_quotes.quote_reader, "read", lambda *_: {"data": {code: quote}})
    args = {"symbols": [code], "metrics": ["order_book"], "known_at": stamp}
    groups = [args, {**args, "book_side": "ask", "book_level": 2, "display_unit": "手"},
              {**args, "metrics": ["limit_up_price", "limit_down_price"]}, {**args, "book_side": "ask", "book_level": 7}]

    full, ask, upper, lower, missing = indicators.fin_base_stock_indicator_query(groups)["results"]

    assert full["status"] == "partial" and len(full["value"]["ask"]) == 3
    assert full["value"]["ask"][2]["status"] == "empty"
    assert full["value"]["bid"][1]["quantity"] is None
    assert ask["status"] == "ok" and ask["value"]["ask"] == [
        {"level": 2, "price": 10.02, "quantity": 17, "quantity_unit": "手", "status": "ok"}]
    assert "17 手" in indicator_text([ask]) and upper["value"] == 11 and lower["value"] == 9
    assert missing["status"] == "unavailable"
    quote.update(status="verified_close", close_verification={"trade_date": stamp[:10]})
    assert all(row["value"] is None for row in indicators.fin_base_stock_indicator_query([args])["results"])


def test_month_to_date_and_completed_month_use_different_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """取同一截止日的月内数据、完整月线和含缺日的月线。"""
    from client.services import trading_calendar
    from client.services.chat_stock_indicators import indicator_text
    from client.services.stock_indicator_views import view

    dates = [date.fromisoformat(day) for day in ("2026-10-30", "2026-11-02", "2026-11-30", "2026-12-01",
                                                  "2026-12-04", "2026-12-07", "2027-01-04")]
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, tuple(dates))
    monkeypatch.setattr(trading_calendar.TradingCalendar, "verified_days", lambda self: verified)
    path = tmp_path / "vipdoc/sh/lday/sh600519.day"
    path.parent.mkdir(parents=True)
    bars = [struct.pack("<IIIIIfII", int(day.strftime("%Y%m%d")), 100, 200, 90, 120 + i, 2000.0, 100, 0)
            for i, day in enumerate(dates)]
    path.write_bytes(b"".join(bars))
    monkeypatch.setattr(indicators, "tdx_root", lambda: tmp_path)
    args = {"symbols": ["600519.SH"], "metrics": ["close", "volume"]}
    window = {"mode": "last_n_bars", "n": 1, "end": "2026-12-04", "period": "M"}

    current = indicators.fin_base_stock_indicator_query([{**args, "time": window}])
    complete = indicators.fin_base_stock_indicator_query([{**args, "time": {**window, "include_partial": False}}])
    path.write_bytes(b"".join(bars[:3] + bars[4:]))
    missing = indicators.fin_base_stock_indicator_query([{**args, "time": window}])

    dec, nov = [r["results"][0]["value"][0] for r in (current, complete)]
    assert (dec["start"], dec["end"], dec["period_complete"], dec["value"]) == ("2026-12-01", "2026-12-04", False, 1.24)
    assert (nov["end"], nov["period_complete"]) == ("2026-11-30", True)
    assert current["results"][1]["value"][0]["value"] == 200
    assert "未收完" in indicator_text(current["results"])
    assert view("kline", "600519.SH", current, "M")["data"]["partial_dates"] == ["2026-12-04"]
    assert missing["results"][0]["status"] == "unavailable"


def test_financial_source_records_are_distinguished_from_verified_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一报告期分别查库存原值、严格口径和采集之前的时点。"""
    from client.services import stock_indicator_filings as filings
    from client.services.chat_stock_indicators import indicator_text

    code, period = "600519.SH", "2025-12-31"
    row = {"stock_code": code, "report_date": period, "report_type": "Q4", "data_source": "qmt_shared",
           "fetched_at": "2026-04-19T08:00:00", "net_profit": 25, "roe": 11, "roa": 5,
           "net_margin": 20, "total_equity": 80}
    def financial(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"items": [row]}

    monkeypatch.setattr(filings, "query_stock_financial", financial)
    monkeypatch.setattr(filings, "lookup_disclosure_index", lambda *_a, **_k: {"data": {"items": [
        {"title": "2025年年度报告", "date": "2026-04-17", "report_period": period, "url": "https://example.test/report"}]}})
    group = {"symbols": [code], "metrics": ["net_profit", "roe", "roa", "net_margin", "total_equity"],
             "time": {"mode": "report_period", "end_date": period}}
    raw = {**group, "financial_basis": "source_record"}

    rows = indicators.fin_base_stock_indicator_query([raw])["results"]
    strict = indicators.fin_base_stock_indicator_query([group])["results"]
    prior = indicators.fin_base_stock_indicator_query([{**raw, "known_at": "2026-04-18"}])["results"]

    assert [r["value"] for r in rows] == [25, 11, 5, 20, 80]
    assert all(r["financial_basis"] == "source_record" and r["source_field"] and r["data_version"] for r in rows)
    assert "财务库原值" in indicator_text(rows) and "报告原文" not in indicator_text(rows)
    assert all(r["value"] is None for r in strict + prior)
    assert indicators.fin_base_stock_indicator_query([{**raw, "report_scope": "母公司"}])["status"] != "ok"


def test_limits_use_contract_day_and_respect_snapshot_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """同批限价只查一次，拒绝另一交易日的数据，快照限定不得读合约资料。"""
    from client.services import readonly_quotes
    from client.tools import deps

    codes = ["600519.SH", "000858.SZ"]
    reads = []
    class Source:
        def read_instrument_limits(self, symbols: list[str]) -> dict[str, Any]:
            reads.append(symbols)
            return {code: {"TradingDay": day, "UpStopPrice": 11, "DownStopPrice": 9}
                    for code, day in zip(codes, [20261204, 20261203], strict=True)}

    monkeypatch.setattr(deps, "_get_source", Source)
    group = {"symbols": codes, "metrics": ["limit_up_price", "limit_down_price"],
             "time": {"mode": "on_date", "date": "2026-12-04"}}
    rows = indicators.fin_base_stock_indicator_query([group])["results"]
    monkeypatch.setattr(readonly_quotes.quote_reader, "read", lambda *args: {
        "data": {}, "missing_reasons": {}, "checked_at": None, "market_open": False})
    restricted = indicators.fin_base_stock_indicator_query([group], snapshot_only=True)

    assert reads == [codes] and [r["value"] for r in rows] == [11, 9, None, None]
    assert rows[0]["source_field"] == "UpStopPrice" and rows[0]["trade_date"] == "2026-12-04"
    assert all(r["value"] is None for r in restricted["results"])


def test_raw_multiperiods_do_not_depend_on_filing_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """库存原值可以按季回看，记录采集时间；严格指标仍走独立披露证明。"""
    from client.services import stock_indicator_filings as filings
    from client.services.chat_stock_indicators import indicator_text

    def records(code: str, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["report_type"] == "Q4" and kwargs["recorded_by"].year == 2026
        return {"items": [{"stock_code": code, "report_date": f"{year}-12-31", "report_type": "Q4",
                           "roe": value, "fetched_at": "2026-05-01T10:00:00", "data_source": "qmt_shared"}
                          for year, value in [(2025, 0.0), (2024, 16.5)]]}

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("读取财务库原值不需要对外查询公告")

    monkeypatch.setattr(filings, "query_stock_financial", records)
    monkeypatch.setattr(filings, "lookup_disclosure_index", unexpected)
    group = {"symbols": ["600519.SH"], "metrics": ["roe"], "known_at": "2026-06-01",
             "financial_basis": "source_record", "time": {"mode": "last_n_reports", "n": 2, "report_type": "Q4"}}
    row, = indicators.fin_base_stock_indicator_query([group])["results"]

    assert row["status"] == "ok" and [p["value"] for p in row["value"]] == [0.0, 16.5]
    assert all(p["published_at"] is None for p in row["value"])
    assert "2025-12-31" in indicator_text([row]) and "2024-12-31" in indicator_text([row])
