"""Spec 106：区间排名必须有同一复权口径的完整收盘序列。"""
import json
from pathlib import Path
from typing import Any

import pytest

from client.services.chat_analysis import AnalysisPlan, _kline, rank_returns
from client.services.stock_indicator_views import group_arguments
from tests import stock_indicator_fixtures
from tests.test_chat_subtasks import _run

pytestmark = pytest.mark.unit

_SAMPLE = json.loads((Path(__file__).parent / "eval/snapshots/stock_indicator_123.json").read_text(
    encoding="utf-8"))["repair_inputs"]
_EX = _SAMPLE["cross_ex_date"]
_DAYS = sorted(_EX["raw_bars"])
_SYMBOL = _EX["symbol"]


def _rank(data: dict[str, Any], count: int = 1) -> tuple[str, str, list[str]]:
    """通过真实日线投影与区间排名入口核对收盘凭据。"""
    plan = AnalysisPlan(stocks=[_SYMBOL], count=count, rank_by="highest_return", reads=[{"kind": "kline"}])
    _, facts = _kline({"period": "1d", "dividend_type": "前复权", **data}, None, None, count + 1)
    evidence = [{"subject": _SYMBOL, "source": "tdx", "kind": "kline", "facts": facts}]
    return rank_returns(plan, evidence, [_SYMBOL], [])


def test_rank_rejects_mixed_anchors_and_stops_downstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """6 月 26 日除息，分日取当日基准的收盘不能用于跨日收益或下游证券筛选。"""
    # 五粮液两笔原价取自通达信 sz000858.day 2026-06-25、26，仅作分日取证对照。
    series = {_SYMBOL: [_EX["raw_bars"][day][3] for day in _DAYS], "000858.SZ": [75.0, 73.17]}
    plan = [
        {"kind": "analysis", "question": "比较区间收益", "analysis": {
            "stocks": list(series), "rank_by": "highest_return", "date": _DAYS[-1],
            "period": "1d", "count": 1, "reads": [{"kind": "kline"}]}},
        {"kind": "analysis", "question": "核对排名首位的报价", "depends_on": [1], "use_result": "subjects",
         "analysis": {"reads": [{"kind": "quote"}]}},
    ]

    def bars(code: str, **kwargs: Any) -> dict[str, Any]:
        group = group_arguments("kline", code, count=kwargs["count"])["requests"][0]
        source = {"data": {"code": code, "dates": _DAYS, "close": series[code], "dividend_type": "前复权",
                           "source": "mysql", "data_source": "tdx"}}
        raw = stock_indicator_fixtures.result("kline", group, source)
        for item in raw["results"]:
            if item["metric"] == "close":
                for point in item["value"]:
                    point["adjustment_date"] = point["trade_date"]
        return raw

    async def unexpected_request(*args: Any, **kwargs: Any) -> None:
        pytest.fail("排名与缺口说明应由宿主直接交付")

    monkeypatch.setattr("client.services.chat_subtasks._request", unexpected_request)
    result, calls, _ = _run(monkeypatch, plan, {"kline": bars}, message="比较600519.SH和000858.SZ，查看第一名的报价")

    first, second = result["outcomes"]
    assert first["status"] == "partial" and "复权基准" in first["text"], (first["text"], calls)
    assert second["reason_code"] == "dependency_unavailable" and not result["references"]
    assert calls == ["fin_base_stock_indicator_query"] * 2
    assert "-3.59%" not in result["final_text"] and "收益最高的是" not in result["final_text"]


@pytest.mark.parametrize("shared", [False, True])
def test_rank_accepts_common_anchor_or_verified_close_receipt(shared: bool) -> None:
    """6 月 25 日前复权收盘为 1184.08 元。存在同批收盘凭据时无需高低价也能核算收益。"""
    closes = [float(row["close_price"]) for row in _EX["stored_rows"]]
    data: dict[str, Any] = {"dates": _DAYS, "close": closes,
                            "adjustment_dates": dict.fromkeys(_DAYS, _DAYS[-1])}
    if shared:
        data["adjustment_dates"][_DAYS[0]] = None
        data["close_series_evidence_ref"] = "stock_indicator_123/cross_ex_date/stored_rows"

    status, message, selected = _rank(data)

    assert status == "completed" and selected == [_SYMBOL]
    assert "-1.30%" in message and "-3.59%" not in message


@pytest.mark.parametrize("gap", ["partial_dates", "period_coverage"])
def test_rank_rejects_missing_trade_day_despite_matching_count(gap: str) -> None:
    """缺中间交易日时，取够根数仍无法证明计算了指定数量的交易日收益。"""
    rows = _SAMPLE["local_daily"]["rows"]
    days = [row["date"] for row in rows[:3]]
    data = {"dates": [days[0], days[2]], "close": [float(rows[i]["close"]) for i in (0, 2)],
            gap: [days[1]] if gap == "partial_dates" else {days[2]: {"missing": [days[1]]}}}

    status, message, selected = _rank(data)

    assert status == "partial" and not selected and "完整" in message
    assert "收益最高的是" not in message
