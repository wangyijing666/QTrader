"""127 号工具的批次复用、范围限制和分项交付契约。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd
import pytest

from client.services import market_indicators as query


def request_for(*metrics: str, period: str = "30m", code: str = "300750.SZ") -> dict[str, Any]:
    """构造截至已核验交易日收盘的独立请求。"""
    return {"target": {"type": "stock", "code": code}, "period": period,
            "time": {"mode": "at", "at": "2026-12-07T15:00:00+08:00"},
            "metrics": [{"name": name} for name in metrics]}


def test_duplicate_groups_share_one_read_and_keep_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一证券周期只读一次，两个请求仍保留各自的指标和时点。"""
    calls = []
    stamp = pd.DatetimeIndex(["2026-12-07 14:30", "2026-12-07 15:00"])
    frame = pd.DataFrame({"open": [205., 206.], "high": [207., 207.], "low": [203., 204.],
                          "close": [206., 205.8], "volume": [1200, 2100], "amount": [247000., 432000.]}, index=stamp)

    def read(*args: Any, **kwargs: Any) -> tuple[pd.DataFrame, dict[str, Any]]:
        calls.append((args, kwargs))
        return frame, {"source": "单元测试行情", "volume_unit": "股"}

    monkeypatch.setattr(query, "read_bars", read)
    groups = [request_for("close"), request_for("high", "不存在的字段")]
    result = query.fin_base_market_indicator_query(groups, local_only=True)

    assert result["status"] == "partial"
    assert len(calls) == 1 and calls[0][1]["local_only"]
    assert [(r["request_index"], r["status"]) for r in result["results"]] == [(0, "ok"), (1, "ok"), (1, "unsupported")]
    assert [r["points"][0]["value"] for r in result["results"][:2]] == [205.8, 207.]


def test_validation_preserves_other_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法时点和不支持周期不能引起数据源访问。"""
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("不能为无效输入读取行情")

    monkeypatch.setattr(query, "read_bars", forbidden)
    invalid = request_for("macd_dif")
    invalid["time"] = {"mode": "at", "at": "2026-12-07T10:30:00"}
    result = query.fin_base_market_indicator_query([invalid, request_for("macd_dea", period="2m")])

    assert [r["status"] for r in result["results"]] == ["invalid_request", "unsupported"]
    assert query.fin_base_market_indicator_query([])["status"] == "invalid_request"


def test_snapshot_uses_only_requested_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    """快照与指标读取互相独立，结果给出真实快照的时间和原价。"""
    calls = []
    def quote(target: dict[str, str], end: datetime, **kwargs: Any) -> tuple[dict, dict]:
        calls.append(target["code"])
        return {"last_price": 205.8, "prev_close": 205.02, "as_of": "2026-12-07T15:00:00+08:00"}, {"source": "QMT"}

    monkeypatch.setattr(query, "read_snapshot", quote)
    monkeypatch.setattr(query, "read_bars", lambda *a, **k: pytest.fail("现价不读取分钟线"))
    result = query.fin_base_market_indicator_query([request_for("last_price", "change_pct", period="snapshot")])

    assert calls == ["300750.SZ"]
    assert result["status"] == "ok"
    assert result["results"][0]["points"][0]["value"] == 205.8
    assert result["results"][1]["points"][0]["value"] == pytest.approx((205.8/205.02-1)*100)


def test_same_target_separate_source_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    """同证券同周期的在线读取不能泄入另一个仅本地组。"""
    calls: list[bool] = []

    def quote(target: dict[str, str], end: datetime, *, local_only: bool, **kwargs: Any) -> tuple[dict, dict]:
        calls.append(local_only)
        if local_only:
            raise ValueError("本地无快照")
        return {"last_price": 205.8, "as_of": "2026-12-07T15:00:00+08:00"}, {"source": "行情测试"}

    monkeypatch.setattr(query, "read_snapshot", quote)
    g = request_for("last_price", period="snapshot")
    result = query.fin_base_market_indicator_query([g, g, g], local_only_groups=[1])
    assert calls == [False, True]
    assert [r["status"] for r in result["results"]] == ["ok", "unavailable", "ok"]


def test_boll_accepts_its_published_parameters() -> None:
    """显式传入固定布林口径和省略参数应相同，其他口径不能冒充该指标。"""
    from client.services.market_indicator_contract import MarketGroup, MarketMetric

    group = MarketGroup.model_validate(request_for("boll_upper"))
    assert query._invalid_metric(group, MarketMetric(name="boll_upper", params={"n": 20, "stddev": 2})) is None
    invalid = query._invalid_metric(group, MarketMetric(name="boll_upper", params={"n": 10}))
    assert invalid and invalid["status"] == "invalid_request"


def test_market_chat_binds_period_and_historical_industry(monkeypatch: pytest.MonkeyPatch) -> None:
    """只换分钟周期时剔除快照，所问股票的行业按该股票反查历史名册。"""
    from datetime import date
    from client.services import chat_market_indicators as chat

    symbols = {"贵州茅台": "600519.SH"}
    selected = [request_for("last_price", period="snapshot", code="600519.SH"),
                request_for("macd_dif", period="15m", code="600519.SH")]
    monkeypatch.setattr(chat, "optional_arguments", lambda *a, **kw: {"requests": selected})
    args, _, _ = chat.market_arguments("只把周期换成15分钟。", "贵州茅台", [], symbols, date(2026, 12, 8), "")
    assert [g["period"] for g in args["requests"]] == ["15m"]
    selected[:] = [{"target": {"type": "industry", "code": "食品饮料", "catalog": "industry_archive"},
                    "metrics": [{"name": "financing_balance"}]}]
    args, _, _ = chat.market_arguments("贵州茅台所属行业的融资余额合计？", "", [], symbols, date(2026, 12, 8), "")
    assert args["requests"][0]["target"] == {"type": "industry", "code": "600519.SH", "catalog": "industry_archive"}


def test_chat_batches_market_items_and_local_boundaries() -> None:
    """同轮的相对收益与日终资金只派一次，个别标的的来源许可绑定到本组。"""
    from client.services.chat_market_indicators import local_group_indexes
    from client.services.chat_subtasks import TurnPlan

    q = "查储能上周跑赢沪深300几个百分点，再查它的日终资金。"
    plan = TurnPlan.model_validate({"tasks": [{"kind": "market_indicator", "question": "查相对强弱"},
                                              {"kind": "market_indicator", "question": "查日终资金"}]},
                                   context={"route_proposal": True, "user_message": q})
    assert len(plan.tasks) == 1 and plan.tasks[0].question == q
    groups = [request_for("close", code="000300.SH"), request_for("close")]
    labels = {"000300.SH": "沪深300", "300750.SZ": "宁德时代"}
    assert local_group_indexes("沪深300只用本地；宁德时代允许联网", groups, labels) == [0]


def test_unspecified_membership_uses_named_archive_without_changing_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """同名板块的技术线读发布方，行业参与面读当日冻结名册；显式 BK 名册保持独立。"""
    from datetime import date
    from client.services import chat_market_indicators as chat

    def args(*values: Any, **kwargs: Any) -> dict[str, Any]:
        return {"requests": [{"target": {"type": "concept", "catalog": "eastmoney_board", "code": "BK1036"},
                              "metrics": [{"name": "macd_dif"}, {"name": "advancers"}, {"name": "above_ma_ratio"}]}]}

    monkeypatch.setattr(chat, "optional_arguments", args)
    monkeypatch.setattr(chat, "_board_names", lambda kind, known: {"BK1036": "半导体"} if kind == "industry" else {})
    resolved, _, missing = chat.market_arguments("半导体行业的DIF、上涨家数和均线覆盖", "", [], {}, date(2026, 12, 8), "")
    assert not missing
    assert [(g["target"]["catalog"], [m["name"] for m in g["metrics"]]) for g in resolved["requests"]] == [
        ("eastmoney_board", ["macd_dif"]), ("industry_archive", ["advancers", "above_ma_ratio"])]
    explicit, _, _ = chat.market_arguments("东方财富BK1036的DIF、上涨家数和均线覆盖", "", [], {}, date(2026, 12, 8), "")
    assert [g["target"]["catalog"] for g in explicit["requests"]] == ["eastmoney_board"]
