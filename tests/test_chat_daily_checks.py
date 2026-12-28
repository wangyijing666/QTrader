"""118、121：以封存日线检验逐日判断的交易日、字段、样本数与缺口。"""
import asyncio
from datetime import date, datetime
from typing import Any

import pytest

from client.services.chat_analysis import AnalysisAnswer, AnalysisAudit, AnalysisPlan, DailyCheck, collect_analysis, daily_check_results
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, TradingCalendar, VerifiedTradingDays

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("explicit_start", [False, True])
@pytest.mark.parametrize("omit", ["", "2026-11-16", "2026-11-25"])
def test_complete_volume_checks_use_preceding_session_outside_thirteen_days(
    monkeypatch: pytest.MonkeyPatch, explicit_start: bool, omit: str,
) -> None:
    """同一封存样本按起止日和最近根数查询都需 13 次比较，缺交易日不能跨日补算。"""
    # 来自 spec118/final/public-snapshot.json 的贵州茅台前复权行情，量的单位为手。
    days = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24",
            "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]
    closes = [1453.9, 1457.7, 1442.66, 1460.21, 1485.75, 1439.0, 1460.0, 1474.84, 1469.0, 1472.36,
              1465.5, 1481.06, 1481.78, 1485.0]
    volumes = [39967, 35116, 29847, 42692, 67229, 56976, 42924, 46674, 32408, 39808, 47754, 38560, 39828, 29834]
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(map(date.fromisoformat, days)))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _self: calendar)
    now = datetime(2026, 12, 3, 17, tzinfo=BEIJING)
    plan = AnalysisPlan(stocks=["600519.SH"], reads=[{"kind": "kline"}],
                        start_date=days[1] if explicit_start else None, count=None if explicit_start else 13,
                        date=days[-1], answer_points=["逐日成交量均高于前一交易日吗"],
                        daily_checks=[{"point": 1, "scope": "all", "include_first": True,
                                       "conditions": [{"field": "volume", "relation": "gt"}]}])
    windows = []

    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        """以真实指标接口的形状回放请求范围内有记录的日期。"""
        window = args["requests"][0]["time"]
        windows.append(window)
        selected = days[-window["n"]:] if window["mode"] == "last_n_bars" else [
            day for day in days if window["start"] <= day <= window["end"]]
        return {"results": [
            {"symbol": plan.stocks[0], "metric": metric, "unit": unit, "request_index": 0, "status": "ok",
             "source": "mysql", "basis": "forward_adjusted",
             "value": [{"trade_date": day, "value": price, "status": "ok"}
                       for day, price in zip(days, values, strict=True) if day in selected and day != omit]}
            for metric, unit, values in [("close", "元", closes), ("volume", "手", volumes)]]}

    evidence, gaps, _ = asyncio.run(collect_analysis(plan, plan.stocks, read, today=now.date(), period="1d",
                                                    count=plan.count, now=now))
    result, = daily_check_results(plan, evidence)

    assert len(windows) == 1
    if omit:
        assert gaps and result["result"] is None and not result["dates"]
        return
    assert not gaps
    assert result["result"] is False and result["evaluated_count"] == 13
    assert result["start_date"] == days[1] and result["end_date"] == days[-1]
    assert result["previous_session"] == days[0]
    assert result["dates"] == [days[i] for i in (3, 4, 7, 9, 10, 12)]
    assert result["failed_dates"] == [days[i] for i in (1, 2, 5, 6, 8, 11, 13)]

    from client.services.chat_analysis import daily_prompt_evidence

    prompt = daily_prompt_evidence(plan, evidence, [result])

    assert len(prompt[0]["facts"]["last_bars"]) == 12
    assert len(prompt[0]["facts"]["dated_close_changes_pct"]) == 12
    assert len(evidence[0]["facts"]["last_bars"]) == len(evidence[0]["facts"]["dated_close_changes_pct"]) == 13
    assert daily_check_results(plan, evidence) == [result]
    plan.answer_points.append("列出全部交易日收盘价")
    assert daily_prompt_evidence(plan, evidence, [result]) == evidence


def test_last_close_uses_all_closes_for_mean_and_excludes_outside_reference() -> None:
    """P11FC06 实际末收 55 元低于五日收盘均值 55.432 元，逐日比较以同字段为准。"""
    dates = ["2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]
    closes = [55.52, 55.13, 55.61, 55.9, 55.0]
    plan = AnalysisPlan(stocks=["601318.SH"], reads=[{"kind": "kline"}],
                        answer_points=["末日收盘价是否高于收盘均值", "哪几日收盘价低于均值"],
                        daily_checks=[{"point": 1, "scope": "last",
                                       "conditions": [{"field": "close", "relation": "gt", "against": "window_mean"}]},
                                      {"point": 2, "scope": "any",
                                       "conditions": [{"field": "close", "relation": "lt", "against": "window_mean"}]}])
    facts = {"period": "1d", "bars": 5, "close_change_pct": -0.936599, "last_bars": [
        {"date": day, "close": price} for day, price in zip(dates, closes, strict=True)]}
    evidence = [{"kind": "kline", "subject": plan.stocks[0], "id": "E1", "facts": facts}]

    last, any_day = daily_check_results(plan, evidence)

    assert last["result"] is False and last["evaluated_count"] == 1
    assert last["conditions"] == [{"field": "close", "relation": "gt", "against": "window_mean",
                                    "baseline": 55.432, "sample_count": 5, "observed": 55.0}]
    assert any_day["result"] is True and any_day["dates"] == [dates[1], dates[-1]]


def test_explicit_first_day_exclusion_overrides_proposal() -> None:
    """原话明确排除首日时，不能采用模型误填的窗口外前收。"""
    check = DailyCheck(point=1, scope="any", include_first=True, conditions=[{"field": "close", "relation": "gt"}])

    bound = check.bind(1, "逐日与上一交易日收盘比较，首日除外")

    assert not bound.include_first


def test_streak_longer_than_supported_must_not_be_silently_shortened() -> None:
    """连续天数超限时必须回到计划修订，不得用较短的窗口冒充原问。"""
    check = DailyCheck(point=1, scope="any", conditions=[{"field": "close", "relation": "gt"}])

    with pytest.raises(ValueError, match="连续"):
        check.bind(1, "连续六十一次上涨")


@pytest.mark.parametrize("include_first,provide_reference,expected", [
    (False, False, None), (True, False, None), (True, True, False),
])
def test_last_streak_insufficient_intervals_are_unknown(
    include_first: bool, provide_reference: bool, expected: bool | None,
) -> None:
    """三个收盘只能证明两次相邻变化，核验末三日连续变化还须取得前一交易日。"""
    plan = AnalysisPlan(stocks=["601318.SH"], reads=[{"kind": "kline"}], count=3,
                        answer_points=["截至末日连续上涨三次了吗"], daily_checks=[
                            {"point": 1, "scope": "last", "streak": 3, "include_first": include_first,
                             "conditions": [{"field": "close", "relation": "gt"}]}])
    facts = {"period": "1d", "bars": 3, "close_change_pct": 1.3967, "last_bars": [
        {"date": "2026-12-04", "close": 55.13}, {"date": "2026-12-07", "close": 55.61},
        {"date": "2026-12-08", "close": 55.9}]}
    if provide_reference:
        facts["previous_before_window"] = {"date": "2026-12-03", "close": 55.52}
    evidence = [{"kind": "kline", "subject": plan.stocks[0], "id": "E1", "facts": facts}]

    answer, = daily_check_results(plan, evidence)

    assert plan.first_day_change is include_first
    assert answer["result"] is expected
    if provide_reference:
        assert answer["evaluated_count"] == 3 and answer["previous_session"] == "2026-12-03"


@pytest.mark.parametrize("field,scope,against", [
    ("volume", "all", "previous"), ("close", "all", "previous"), ("close", "last", "window_mean"),
])
def test_user_visible_direction_is_derived_from_bound_values_even_after_double_model_error(
    field: str, scope: str, against: str,
) -> None:
    """草稿和审核都误判时，已绑定逐日条件的最终方向由程序实算给出，独立分析照常保留。"""
    plan = AnalysisPlan(stocks=["600519.SH"], reads=[{"kind": "kline"}], count=4,
                        answer_points=["核对逐日量价条件", "说明比较依据"], daily_checks=[
                            {"point": 1, "scope": scope, "conditions": [
                                {"field": field, "relation": "lt" if scope == "last" else "gt", "against": against}]}])
    facts = {"period": "1d", "bars": 4, "close_change_pct": 0.434, "volume_unit": "手", "last_bars": [
        {"date": "2026-11-16", "close": 1453.9, "volume": 39967}, {"date": "2026-11-17", "close": 1457.7, "volume": 35116},
        {"date": "2026-11-18", "close": 1442.66, "volume": 29847}, {"date": "2026-11-19", "close": 1460.21, "volume": 42692}]}
    evidence = [{"kind": "kline", "subject": plan.stocks[0], "id": "E1", "facts": facts}]
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "是，完全符合。", "evidence_ids": ["E1"], "answer_points": [1]},
        {"text": "本次只比较已收盘日线。", "evidence_ids": ["E1"], "answer_points": [2]},
    ]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}], "answered_points": [1, 2]})

    results = daily_check_results(plan, evidence)
    checked = audit.checked(draft, evidence, answer_points=plan.answer_points, daily_values=results)
    approved = checked.approved(draft, answer_points=plan.answer_points)

    assert results[0]["result"] is False
    assert "完全符合" not in approved.findings[0].text
    assert "2026-11-19" in approved.findings[0].text
    if scope == "all":
        assert "2026-11-18" in approved.findings[0].text and "未满足" in approved.findings[0].text
    else:
        assert "1460.21" in approved.findings[0].text and "高于" in approved.findings[0].text
    assert approved.findings[1] == draft.findings[1]


@pytest.mark.parametrize("point", ["区间出现过缩量吗", "逐日是否都上涨"])
def test_daily_check_binding_must_not_drop_or_merge_original_points(point: str) -> None:
    """模型提案若改写原问或把两项计算绑定到同一句，应先修订计划。"""
    from client.services.chat_subtasks import TurnPlan

    question = "贵州茅台逐日是否都上涨？"
    plan = {"tasks": [{"kind": "analysis", "question": question, "analysis": {
        "stocks": ["600519.SH"], "reads": [{"kind": "kline"}], "answer_points": ["逐日是否都上涨", point],
        "daily_checks": [
            {"point": 1, "scope": "all", "conditions": [{"field": "close", "relation": "gt"}]},
            {"point": 2, "scope": "any", "conditions": [{"field": "volume", "relation": "lt"}]},
        ]}}]}

    with pytest.raises(ValueError, match="逐日条件"):
        TurnPlan.model_validate(plan, context={"route_proposal": True, "user_message": question})


@pytest.mark.parametrize("bindings", [[], [1, 2]])
def test_checked_daily_facts_may_share_a_finding_but_cannot_lose_point_ids(bindings: list[int]) -> None:
    """两项同源实算允许合并表达。仅有逐日判断的草稿若漏报编号，不能放行无法核对的必答主张。"""
    plan = AnalysisPlan(stocks=["600519.SH"], reads=[{"kind": "kline"}], count=2,
                        answer_points=["末日量增吗", "末日价升吗"], daily_checks=[
                            {"point": index, "scope": "last", "conditions": [{"field": field, "relation": "gt"}]}
                            for index, field in enumerate(("volume", "close"), 1)])
    facts = {"period": "1d", "bars": 2, "close_change_pct": 0.2614, "volume_unit": "手", "last_bars": [
        {"date": "2026-11-16", "close": 1453.9, "volume": 39967}, {"date": "2026-11-17", "close": 1457.7, "volume": 35116}]}
    evidence = [{"kind": "kline", "subject": plan.stocks[0], "id": "E1", "facts": facts}]
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "量价齐升。", "evidence_ids": ["E1"], "answer_points": bindings}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}], "answered_points": [1, 2]})

    values = daily_check_results(plan, evidence)
    checked = audit.checked(draft, evidence, answer_points=plan.answer_points, daily_values=values)
    approved = checked.approved(draft, answer_points=plan.answer_points)

    assert "量价齐升" not in "".join(f.text for f in approved.findings)
    if bindings:
        assert not checked.needs_revision and approved.status == "answered"
        assert "成交量 35116 手，低于" in approved.findings[0].text
        assert "收盘价 1457.7 元，高于" in approved.findings[0].text
    else:
        assert checked.needs_revision and not approved.findings


@pytest.mark.parametrize("judgment", [None, False])
def test_daily_audit_blocks_unsupported_claim_even_when_model_approved(judgment: bool | None) -> None:
    """判定缺操作数或引用其他数据时，逐项审核不得把未经证实的条件放行。"""
    points = ["成交量每天都增加吗", "当日下跌家数"]
    evidence = [{"kind": "kline", "id": "E1", "subject": "600519.SH", "facts": {}},
                {"kind": "market", "id": "E2", "subject": "市场概况", "facts": {"stock_counts": {"down": 788}}}]
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "成交量逐日增加。", "evidence_ids": ["E1" if judgment is None else "E2"], "answer_points": [1]},
        {"text": "当日有 788 家下跌。", "evidence_ids": ["E2"], "answer_points": [2]},
    ]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}], "answered_points": [1, 2]})

    checked = audit.checked(draft, evidence, answer_points=points,
                            daily_values=[{"point": 1, "evidence": "E1", "result": judgment}])
    approved = checked.approved(draft, answer_points=points)

    assert not checked.checks[0].supported
    assert approved.status == "partial" and approved.findings == draft.findings[1:]
    assert approved.limitations


@pytest.mark.parametrize("same_anchor", [False, True])
@pytest.mark.parametrize("sessions", [1, 2])
def test_prior_close_requires_comparable_adjustment_basis(
    monkeypatch: pytest.MonkeyPatch, same_anchor: bool, sessions: int,
) -> None:
    """窗口内价格可比而首日前收使用其他复权基准时，阻止混用两种价格计算涨跌。"""
    dates = ["2026-11-16", "2026-11-17", "2026-11-18"][:sessions + 1]
    prices = [1453.9, 1457.7, 1442.66][:sessions + 1]
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(map(date.fromisoformat, dates)))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _self: calendar)
    now = datetime(2026, 11, 18, 17, tzinfo=BEIJING)
    plan = AnalysisPlan(stocks=["600519.SH"], reads=[{"kind": "kline"}], start_date=dates[1], date=dates[-1],
                        answer_points=["逐日都比前收高吗"], daily_checks=[
                            {"point": 1, "scope": "all", "include_first": True,
                             "conditions": [{"field": "close", "relation": "gt"}]}])

    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        """隔离复权基准元数据，验证极端情况。"""
        return {"results": [{"symbol": plan.stocks[0], "metric": "close", "request_index": 0, "status": "ok",
                             "source": "tdx", "data_source": "tdx", "basis": "forward_adjusted",
                             "value": [{"trade_date": day, "value": price, "status": "ok",
                                        "adjustment_date": dates[-1] if same_anchor or i else dates[0]}
                                       for i, (day, price) in enumerate(zip(dates, prices, strict=True))]}]}

    evidence, gaps, _ = asyncio.run(collect_analysis(plan, plan.stocks, read, today=now.date(),
                                                    period="1d", count=None, now=now))
    answer, = daily_check_results(plan, evidence)

    if same_anchor:
        assert not gaps and answer["result"] is (sessions == 1) and answer["dates"] == [dates[1]]
        assert len(evidence[0]["facts"]["dated_close_changes_pct"]) == sessions
    else:
        assert answer["result"] is None and any("复权" in gap for gap in gaps)
        assert "dated_close_changes_pct" not in evidence[0]["facts"]
