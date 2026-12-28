"""用不同标的、不同方向的原始日线检验可追溯算术，覆盖缺口、计量单位与排序。"""
import asyncio
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

import pytest
from pydantic import ValidationError

from client.services import chat_analysis, chat_daily, chat_subtasks
from client.services.chat_analysis import AnalysisAnswer, AnalysisAudit, AnalysisPlan, collect_analysis, daily_window_delivery
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, TradingCalendar, VerifiedTradingDays

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def verified_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """封存的日线使用同批真实交易日，独立于运行测试的系统时间。"""
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime(2026, 11, 13, 17, tzinfo=BEIJING).astimezone(tz)

    dates = ["10-09", "10-12", "10-13", "10-14", "10-15", "10-16", "10-19", "10-20", "10-21",
             "10-22", "10-23", "10-26", "10-27", "10-28", "10-29", "10-30", "11-02", "11-03",
             "11-04", "11-05", "11-06", "11-09", "11-10", "11-11", "11-12", "11-13", "11-16"]
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(date.fromisoformat("2026-" + day) for day in dates))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _self: calendar)
    monkeypatch.setattr(chat_daily, "datetime", FixedTime)
    monkeypatch.setattr(chat_subtasks, "now_beijing", lambda: FixedTime.now(BEIJING))


def _item(ref: str, code: str, rows: list[tuple[float, float, float, float]],
          days: list[str] | None = None) -> dict[str, Any]:
    """以下四价均来自通达信原始日线，默认使用 2026-11-09 至 11-13。"""
    days = days or [str(date(2026, 11, 9) + timedelta(days=i)) for i in range(len(rows))]
    bars = [{"date": day, "open": o, "high": high, "low": low, "close": c}
            for day, (o, high, low, c) in zip(days, rows, strict=True)]
    return {"id": ref, "kind": "kline", "subject": code, "source": "tdx", "as_of": days[-1],
            "facts": {"period": "1d", "price_basis": "不复权", "start": days[0], "end": days[-1],
                      "bars": len(bars), "last_bars": bars,
                      "close_change_pct": (rows[-1][-1] / rows[0][-1] - 1) * 100}}


def _stock() -> dict[str, Any]:
    return _item("E1", "600000.SH", [(9.94, 10.15, 9.94, 10.10), (10.06, 10.24, 10.00, 10.20),
                                    (10.22, 10.31, 10.15, 10.17), (10.14, 10.24, 10.03, 10.21),
                                    (10.19, 10.44, 10.12, 10.40)])


def _indices() -> list[dict[str, Any]]:
    return [_item("E1", "000300.SH", [(4066.28, 4081.09, 4054, 4056.11), (4089.05, 4090.38, 4054.65, 4059.11),
                                     (4049.43, 4085, 4035.40, 4075.71), (4063.25, 4100.05, 4034.52, 4043.93),
                                     (4047.77, 4052.06, 4004.50, 4016.29)]),
            _item("E2", "000905.SH", [(6658.74, 6691.11, 6583.97, 6586.18), (6675.23, 6696.29, 6633.07, 6645.89),
                                      (6623.12, 6731.54, 6608.14, 6713.18), (6708.44, 6779.25, 6599.29, 6604.15),
                                      (6624.75, 6645.62, 6449.34, 6465.49)])]


def _linked_plan() -> dict[str, Any]:
    return {
        "stocks": ["600000.SH"], "reads": [{"kind": "kline"}],
        "start_date": "2026-11-09", "date": "2026-11-13", "price_basis": "raw",
        "answer_points": ["最低开盘日是哪天", "最高开盘日是哪天", "这两天各自收盘比最低价高几分钱"],
        "daily_steps": [
            {"point": 1, "operation": "read", "metric": "open", "select": "min"},
            {"point": 2, "operation": "read", "metric": "open", "select": "max"},
            {"point": 3, "operation": "difference", "metric": "close", "other_metric": "low",
             "date_from": [1, 2], "unit": "分"},
        ],
    }


def test_planned_date_steps_reuse_both_actual_dates() -> None:
    raw = {**_linked_plan(), "start_date": "2026-11-07", "date": "2026-11-15"}
    plan = AnalysisPlan.model_validate(raw)
    evidence = [_stock()]

    status, text = daily_window_delivery(plan, evidence, ["600000.SH"],
                                         now=datetime(2026, 11, 16, 17, tzinfo=BEIJING))

    assert status == "completed"
    assert "2026-11-09 收盘价 10.1" in text
    assert "2026-11-11 收盘价 10.17" in text
    assert "16 分" in text and "2 分" in text
    assert "2026-11-13" not in text


@pytest.mark.parametrize("layout", ["line", "table"])
def test_linked_dates_render_one_row_per_stock(layout: str) -> None:
    """并列选日和缺数随对应证券交付，独立解释仍单独保留。"""
    first = _stock()
    second = _item("E2", "600036.SH", [(38, 39, 37, 37.5), (36, 38, 35, 36.5),
                                     (41, 42, 40, 41.5), (40, 41, 39, 40), (39, 40, 38, 39)])
    results = []
    for evidence in (first, second, {"subject": "600519.SH"}):
        code = evidence["subject"]
        plan = AnalysisPlan.model_validate({**_linked_plan(), "stocks": [code]})
        details: list[chat_daily.DailyDisplay] = []
        status, text = daily_window_delivery(plan, [evidence] if "facts" in evidence else [], [code],
                                             display=details, show_direction=True)
        results.append({"status": status, "kind": "analysis", "text": text,
                        "_daily_display": (layout, [(code, details, text if status == "no_data" else "")])})
    results.append({"status": "completed", "kind": "direct", "text": "昨收是前一交易日的收盘价。"})

    body = chat_subtasks._visible_reply(results)

    rows = [row for row in body.splitlines() if row.startswith(("| 6", "- 6"))]
    assert len(rows) == 3
    assert "600000.SH" in rows[0] and "2026-11-09" in rows[0] and "2026-11-11" in rows[0]
    assert "前者较高" in rows[0] and "16 分" in rows[0] and "2 分" in rows[0]
    assert "600036.SH" in rows[1] and "2026-11-10" in rows[1] and "2026-11-11" in rows[1]
    assert "600519.SH" in rows[2] and "无法核对" in rows[2]
    assert body.endswith("昨收是前一交易日的收盘价。")


def test_unbound_presentation_point_does_not_create_a_calculation() -> None:
    raw = _linked_plan()
    raw["answer_points"] = ["最低开盘日是哪天", "每只股票一行，写出选中日期、差额方向和分值。", "最高开盘日是哪天",
                            "这两天各自收盘减前一交易日收盘", "允许前收取自区间之前。"]
    raw["daily_steps"][1]["point"] = 3
    raw["daily_steps"][2].update(point=4, other_metric="close", other_at="previous", unit="元")
    question = "浦发银行 2026-11-09 至 2026-11-13。" + "。".join(point.rstrip("。") for point in raw["answer_points"]) + "。"
    proposal = {"tasks": [{"kind": "analysis", "question": question, "source_clause": question, "analysis": raw}]}

    turn = chat_subtasks.TurnPlan.model_validate(
        proposal, context={"user_message": question, "route_proposal": True, "candidate_symbols": {"浦发银行": "600000.SH"}},
    )

    plan = turn.tasks[0].analysis
    assert plan.answer_points == [raw["answer_points"][i] for i in (0, 2, 3)]
    assert [step.point for step in plan.daily_steps] == [1, 2, 3]
    assert plan.daily_steps[-1].date_from == [1, 2]
    assert plan.daily_steps[-1].unit == "分"
    assert plan.first_day_change


@pytest.mark.parametrize("table_value", ["10.10", "100.10"])
def test_reviewed_calculations_replace_only_a_duplicate_table(table_value: str) -> None:
    evidence = [_stock(), _item("E2", "600036.SH", [(38, 39, 37, 37.5), (36, 38, 35, 36.5),
                      (41, 42, 40, 41.5), (40, 41, 39, 40), (39, 40, 38, 39)])]
    symbols = [row["subject"] for row in evidence]
    plan = AnalysisPlan.model_validate({"stocks": symbols, "reads": [{"kind": "kline"}]})
    table = ("| 证券 | 最低收盘日 | 收盘价 |\n| --- | --- | --- |\n"
             f"| 600000.SH | 2026-11-09 | {table_value} |\n| 600036.SH | 2026-11-10 | 36.50 |")
    answer = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": table, "evidence_ids": ["E1", "E2"]},
        *({"text": "所选交易日", "evidence_ids": [row["id"]], "claim_type": "price",
           "calculation": {"operation": "read", "metric": "close", "select": "min", "at": "selected"}}
          for row in evidence),
    ]})
    answer.bind_calculations(evidence)
    display: dict[str, list[chat_daily.DailyDisplay]] = {}

    status, _ = chat_analysis.deliver_analysis(answer, evidence, [], symbols, plan=plan, daily_display=display)

    assert status == "completed"
    assert list(display) == (symbols if table_value == "10.10" else [])
    if display:
        assert display[symbols[0]][0].dates == ("2026-11-09",)
        assert display[symbols[1]][0].dates == ("2026-11-10",)


def test_selected_day_difference_keeps_the_requested_unit() -> None:
    raw = _linked_plan()
    raw["daily_steps"][-1].pop("unit")
    question = "浦发银行 2026-11-09 至 2026-11-13，" + "，".join(raw["answer_points"])
    proposal = {"tasks": [{"kind": "analysis", "question": question, "source_clause": question, "analysis": raw}]}

    turn = chat_subtasks.TurnPlan.model_validate(
        proposal, context={"user_message": question, "route_proposal": True, "candidate_symbols": {"浦发银行": "600000.SH"}},
    )

    assert turn.tasks[0].analysis.daily_steps[-1].unit == "分"


def test_explicit_window_supplies_bounds_and_selector_supplies_read_field() -> None:
    raw = {**_linked_plan(), "start_date": None, "date": "2026-11-12", "reads": [{"kind": "kline", "count": 4}]}
    raw["daily_steps"][0] = {"point": 1, "operation": "read", "by": "open", "select": "min"}
    question = "浦发银行 2026-11-09 至 2026-11-13，" + "，".join(raw["answer_points"])
    proposal = {"tasks": [{"kind": "analysis", "question": question, "source_clause": question, "analysis": raw}]}

    turn = chat_subtasks.TurnPlan.model_validate(
        proposal, context={"user_message": question, "route_proposal": True, "candidate_symbols": {"浦发银行": "600000.SH"}},
    )

    plan = turn.tasks[0].analysis
    assert (plan.start_date, plan.date, plan.reads[0].count) == ("2026-11-09", "2026-11-13", None)
    assert plan.daily_steps[0].metric == "open"


def test_each_stock_can_bind_the_same_exact_daily_questions() -> None:
    """按各股票独立选日时复用共同问句，证券代码和步骤只在各自任务内生效。"""
    points = ["找各自开盘价最低的交易日", "算各自选中日收盘价减开盘价，单位用分"]
    message = "查浦发银行、招商银行 2026-11-09 至 2026-11-13，" + "，".join(points)
    stocks = {"浦发银行": "600000.SH", "招商银行": "600036.SH"}
    plans = [
        {"kind": "analysis", "question": f"{name}的开盘极值及当日价差", "source_clause": message,
         "analysis": {"stocks": [code], "reads": [{"kind": "kline"}], "answer_points": points,
                      "daily_steps": [{"point": 1, "operation": "read", "select": "min", "by": "open"},
                                      {"point": 2, "operation": "difference", "metric": "close",
                                       "other_metric": "open", "date_from": [1], "unit": "分"}]}}
        for name, code in stocks.items()
    ]

    accepted = chat_subtasks.TurnPlan.model_validate(
        {"tasks": plans}, context={"user_message": message, "route_proposal": True, "candidate_symbols": stocks},
    )

    assert [task.analysis.stocks for task in accepted.tasks] == [["600000.SH"], ["600036.SH"]]
    assert all(task.analysis.answer_points == points for task in accepted.tasks)


@pytest.mark.parametrize("links,extra", [
    ([3], {}), ([1, 1], {}), ([1], {"select": "max"}), ([1], {"at": "last"}),
    ([1], {"over": ["2026-11-09", "2026-11-13"]}),
])
def test_date_step_cannot_reselect_or_reference_unverified_steps(
    links: list[int], extra: dict[str, Any],
) -> None:
    raw = _linked_plan()
    raw["daily_steps"][-1].update(date_from=links, **extra)

    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate(raw)


def test_planned_date_steps_cannot_switch_evidence_or_compute_from_a_gapped_window() -> None:
    plan = AnalysisPlan.model_validate(_linked_plan())
    other = {**_stock(), "subject": "601398.SH"}
    gapped = _stock()
    del gapped["facts"]["last_bars"][2]

    for evidence in [[], [other], [gapped], [_stock(), other]]:
        status, text = daily_window_delivery(plan, evidence, ["600000.SH"])
        assert status == "no_data"
        assert "分。" not in text

    assert "2026-11-11" in daily_window_delivery(plan, [gapped], ["600000.SH"])[1]


def test_selected_day_can_compare_to_its_previous_session() -> None:
    raw = _linked_plan()
    raw["answer_points"] = ["最高开盘日是哪天", "该日收盘减上一交易日收盘，差几分钱"]
    raw["daily_steps"] = [
        {"point": 1, "operation": "read", "metric": "open", "select": "max"},
        {"point": 2, "operation": "difference", "metric": "close", "other_metric": "close",
         "other_at": "previous", "date_from": [1], "unit": "分"},
    ]
    plan = AnalysisPlan.model_validate(raw)

    status, text = daily_window_delivery(plan, [_stock()], ["600000.SH"])

    assert status == "completed"
    assert "2026-11-11 收盘价 10.17" in text
    assert "2026-11-10 收盘价 10.2" in text
    assert "-3 分" in text

    raw["daily_steps"][1].pop("other_at")
    with pytest.raises(ValidationError, match="前一交易日"):
        AnalysisPlan.model_validate(raw)


def _approved(evidence: list[dict[str, Any]], calculation: dict[str, Any] | None,
              refs: list[str] | None = None, text: str = "未经实算的草稿") -> AnalysisAnswer:
    """即使草稿和模型审核给出相同错误，仍由真实证据约束交付。"""
    finding = {"text": text, "claim_type": "comparison" if len(evidence) > 1 else "price",
               "evidence_ids": refs or [row["id"] for row in evidence]}
    if calculation:
        finding["calculation"] = calculation
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [finding]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}]})
    return audit.checked(draft, evidence).approved(draft)


def test_compare_each_own_selected_session_and_preserve_decimal_precision() -> None:
    """两份指数的最高开盘发生在不同的交易日，先按各自基准计算变化，再取差。"""
    calc = {"select": "max", "by": "open", "operation": "change_pct", "at": "last",
            "metric": "close", "other_at": "selected", "other_metric": "open", "decimals": 4}

    answer = _approved(_indices(), calc)

    assert answer.status == "answered"
    text = answer.findings[0].text
    assert all(word in text for word in ("2026-11-10", "4089.05", "2026-11-12", "6708.44",
                                        "-1.7794%", "-3.6216%", "1.8422", "个百分点"))
    assert "未经实算" not in text


def test_derived_row_and_same_session_price_spread() -> None:
    """按最高价相对同日开盘的涨幅选行，并用同一行另外两个字段计算价差。"""
    calc = {"select": "max", "by": "high", "relative_to": "open", "operation": "difference",
            "metric": "high", "other_metric": "close", "unit": "分"}

    answer = _approved([_stock()], calc)

    assert answer.status == "answered"
    assert all(v in answer.findings[0].text for v in ("2026-11-13", "2.45%", "10.44", "10.4", "4 分"))


def _tied_extremes() -> list[dict[str, Any]]:
    """两只股票同窗的未复权日线，浦发银行两天的最低价同为 9.57 元。"""
    days = ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15"]
    return [_item("E1", "600000.SH", [(9.70, 9.74, 9.54, 9.54), (9.59, 9.70, 9.55, 9.67),
                                      (9.67, 9.70, 9.57, 9.59), (9.60, 9.71, 9.57, 9.65),
                                      (9.65, 9.70, 9.53, 9.64)], days),
            _item("E2", "601318.SH", [(52.71, 53.15, 52.68, 52.83), (52.86, 53.32, 52.70, 53.24),
                                      (53.00, 53.00, 51.43, 51.69), (51.61, 51.77, 50.82, 51.23),
                                      (50.91, 51.78, 50.85, 51.78)], days)]


def test_equal_extremes_do_not_discard_other_rows() -> None:
    """同一极值若对应不同收盘，逐项保留，不能只取首日。"""
    item = _tied_extremes()[0]

    answer = _approved([item], {"select": "max", "by": "low", "operation": "read", "metric": "close"})

    assert answer.status == "answered"
    assert all(v in answer.findings[0].text for v in ("2026-10-13", "9.59", "2026-10-14", "9.65"))


@pytest.mark.parametrize("metric", ["low", "close"])
def test_compare_tied_extremes_only_when_the_spread_is_unambiguous(metric: str) -> None:
    """选中两天时，对同值可直接比较，对多值只能逐项列出并说明差值歧义。"""
    evidence = _tied_extremes()

    answer = _approved(evidence, {"select": "max", "by": "low", "operation": "read", "metric": metric})

    text = answer.findings[0].text
    assert all(day in text for day in ("2026-10-13", "2026-10-14", "2026-10-12"))
    if metric == "close":
        assert answer.status == "partial" and any("并列" in gap for gap in answer.limitations)
        assert all(v in text for v in ("9.59", "9.65", "53.24"))
    else:
        assert answer.status == "answered" and "43.13" in text


def test_real_previous_session_must_match_calendar_even_when_price_is_valid() -> None:
    item = _stock()
    item["facts"]["previous_before_window"] = {"date": "2026-11-05", "close": 9.87}

    answer = _approved([item], {"metric": "close", "operation": "ratio", "other_at": "previous", "at": "first"})

    assert not answer.findings and any("基准" in reason for reason in answer.limitations)


def test_zero_volume_denominator_is_not_a_zero_return() -> None:
    item = _stock()
    item["facts"]["volume_unit"] = "股"
    item["facts"]["last_bars"][0]["volume"] = 0

    answer = _approved([item], {"metric": "volume", "operation": "ratio", "other_at": "first", "at": "first"})

    assert answer.status == "insufficient" and not answer.findings


def test_invalid_selector_cannot_bypass_operation_validation() -> None:
    item = _stock()

    answer = _approved([item], {"metric": "open", "operation": "read", "at": "last",
                                "select": "min", "by": "close"})

    assert answer.status == "insufficient" and not answer.findings


def test_price_reading_is_not_a_cross_security_price_ranking() -> None:
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "各自最高开盘", "claim_type": "price", "evidence_ids": ["E1", "E2"],
         "calculation": {"operation": "read", "metric": "open", "select": "max", "unit": "index_points"}}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}]})

    answer = audit.checked(draft, _indices()).approved(draft)

    assert answer.status == "answered"
    text = answer.findings[0].text
    assert "4089.05" in text and "6708.44" in text
    assert "较高" not in text and text.count("4089.05") == text.count("6708.44") == 1


def test_explicit_direction_does_not_reverse_the_return_or_hide_a_malformed_sibling() -> None:
    """起点到终点和终值相对基准两种写法须一致，非法参数只能影响自己的问项。"""
    calc = {"operation": "change_pct", "metric": "close", "at": "first", "to": "last", "unit": "percent"}
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "求收盘变化", "claim_type": "price", "evidence_ids": ["E1"], "calculation": calc},
        {"text": "不可使用的草稿", "claim_type": "price", "evidence_ids": ["E1"],
         "calculation": {**calc, "other_at": "first", "arbitrary_price": 123.45}}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}]})

    answer = audit.checked(draft, [_stock()]).approved(draft)
    canonical = _approved([_stock()], {"operation": "change_pct", "metric": "close", "at": "last",
                                       "other_at": "first", "unit": "%"})

    assert answer.status == "partial" and len(answer.findings) == 1
    assert answer.findings[0].text == canonical.findings[0].text
    assert "2.97%" in answer.findings[0].text
    assert "123.45" not in str(answer.limitations)


def test_rate_selector_must_have_a_denominator_and_uses_the_requested_field() -> None:
    calc = {"select": "max", "by": "change_pct", "relative_to": "open", "metric": "high",
            "operation": "difference", "other_metric": "close", "unit": "元"}

    answer = _approved([_stock()], calc)
    no_baseline = _approved([_stock()], {k: v for k, v in calc.items() if k != "relative_to"})

    assert answer.status == "answered"
    assert all(w in answer.findings[0].text for w in ("2026-11-13", "2.45%", "0.04 元", "4 分"))
    assert no_baseline.status == "insufficient" and not no_baseline.findings


def test_historical_return_must_not_use_the_later_bar_as_the_baseline() -> None:
    """不能把未来交易日当作基准，倒算成另一段幅度输出。"""
    reverse = {"operation": "change_pct", "metric": "close", "at": "first", "other_at": "last"}
    same = {"operation": "difference", "metric": "open", "at": "first", "other_at": "first"}

    invalid_time = _approved([_stock()], reverse)
    self_subtraction = _approved([_stock()], same)
    normal = _approved([_stock()], {**reverse, "at": "last", "other_at": "first"})

    assert not invalid_time.findings and any("基准" in msg for msg in invalid_time.limitations)
    assert not self_subtraction.findings
    assert "2.97%" in normal.findings[0].text
    assert normal.findings[0].text.index("2026-11-09") < normal.findings[0].text.index("2026-11-13")


def test_multiple_index_point_readings_keep_their_own_price_scales() -> None:
    answer = _approved(_indices(), {"operation": "read", "metric": "high", "select": "min"})

    assert answer.status == "answered"
    assert "较高" not in answer.findings[0].text
    assert "沪深300" in answer.findings[0].text and "中证500" in answer.findings[0].text


@pytest.mark.parametrize("issue", ["date", "first", "zero", "gap", "unknown", "duplicate", "unit",
                                  "stale", "basis", "source", "range", "calendar"])
def test_unverified_operand_does_not_become_an_answer(issue: str) -> None:
    """日期、数据、引用或量纲未通过时，不能沿用模型手填的结论。"""
    item = _stock()
    calc = {"select": "max", "by": "high", "relative_to": "open",
            "operation": "difference", "metric": "high", "other_metric": "close"}
    refs = ["E1"]
    if issue == "date":
        rows = item["facts"]["last_bars"]
        rows.pop(1)
        item["facts"]["bars"] = len(rows)
    elif issue == "first":
        calc["relative_to"] = "previous_close"
    elif issue == "zero":
        item["facts"]["last_bars"][1]["open"] = 0.0
    elif issue == "gap":
        del item["facts"]["last_bars"][2]["high"]
    elif issue == "unknown":
        refs = ["E9"]
    elif issue == "duplicate":
        refs.append("E1")
    elif issue == "unit":
        calc["unit"] = "手"
    elif issue == "stale":
        item["as_of"] = "2026-11-12"
    elif issue == "basis":
        item["facts"]["price_comparison_note"] = "跨日高低价缺共同复权基准"
    elif issue == "source":
        del item["source"]
    elif issue == "range":
        item["facts"]["last_bars"][1]["high"] = 9.94
    elif issue == "calendar":
        item["facts"]["end"] = "2026-11-12"

    answer = _approved([item], calc, refs)

    assert answer.status != "answered"
    assert not answer.findings
    assert any(word in " ".join(answer.limitations) for word in ("日线", "引用", "基准"))


def test_selected_session_with_real_previous_close_has_input_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口首日可以入选，前收须来自前一交易日，回执保留未舍入原值和公式。"""
    evidence = [_stock()]
    evidence[0]["facts"]["previous_before_window"] = {"date": "2026-11-06", "close": 10.03}
    calculation = {"select": "min", "by": "open", "relative_to": "previous_close",
                   "operation": "change_pct", "metric": "open", "other_metric": "close", "other_at": "previous"}
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "核算开盘缺口", "claim_type": "price", "evidence_ids": ["E1"], "calculation": calculation}]})
    records: list[dict[str, Any]] = []

    def record(event: str, payload: dict[str, Any], *, label: str) -> None:
        assert event == "analysis.daily_calculated" and label == "daily_calculation_receipts"
        records.append(payload)

    monkeypatch.setattr(chat_analysis.observe, "record", record)

    draft.bind_calculations(evidence, record=True)

    assert "-0.90%" in draft.findings[0].text
    receipt, = records[0]["receipts"]
    assert receipt["evidence"] == "E1" and receipt["source"] == "tdx" and receipt["price_basis"] == "不复权"
    assert receipt["selected_date"] == "2026-11-09" and receipt["right_date"] == "2026-11-06"
    assert receipt["selector"]["value"] == "9.94" and receipt["selector"]["baseline"] == "10.03"
    assert receipt["calculation"]["formula"] == "(a/b-1)*100"
    assert receipt["calculation"]["inputs"] == {"a": "9.94", "b": "10.03"}


@pytest.mark.parametrize("omit", ["", "2026-10-27", "2026-11-13"])
def test_full_window_survives_collection_and_missing_endpoints_block_selection(omit: str) -> None:
    """14 根真实沪深 300 收盘。首尾缺失时不能把剩余行当作原窗口计算。"""
    days = ["2026-" + day for day in ("10-27", "10-28", "10-29", "10-30", "11-02", "11-03", "11-04",
                                       "11-05", "11-06", "11-09", "11-10", "11-11", "11-12", "11-13")]
    closes = [4049.55, 4083.87, 4041.84, 3985.5, 4016.92, 4008.87, 4101.34, 4113.41, 4054.28,
              4056.11, 4059.11, 4075.71, 4043.93, 4016.29]
    plan = AnalysisPlan(benchmarks=["000300.SH"], reads=[{"kind": "kline"}], start_date=days[0],
                        date=days[-1], answer_points=["哪一天收盘点位最低"])
    now = datetime(2026, 11, 13, 17, tzinfo=BEIJING)

    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert name == "read_benchmark_market" and args["code"] == "000300.SH"
        rows = [(day, price) for day, price in zip(days, closes, strict=True) if day != omit]
        return {"data": {"code": args["code"], "period": "1d", "source": "tdx", "dividend_type": "不复权",
                         "dates": [day for day, _ in rows], "close": [price for _, price in rows]}}

    evidence, missing, _ = asyncio.run(collect_analysis(plan, plan.benchmarks, read, today=now.date(),
                                                       period="1d", count=None, now=now, allow_public_lookup=False))
    answer = _approved(evidence, {"select": "min", "operation": "read", "metric": "close"})

    if omit:
        assert any(omit in gap for gap in missing)
        assert answer.status == "insufficient"
        return
    assert not missing
    assert len(evidence[0]["facts"]["last_bars"]) == 14
    assert answer.status == "answered" and "2026-10-30" in answer.findings[0].text


def test_unsupported_arithmetic_cannot_pass_merely_by_citing_true_index_levels() -> None:
    """明确列出双端点的百分比必须能从两笔实际行情独立核实，开放解释不受此限制。"""
    quote = "沪深300从4089.05点到4016.29点，变动-1.75%。"
    wrong = _approved(_indices(), None, text=quote)
    correct = _approved(_indices(), None, text=quote.replace("1.75", "1.78"))
    hypothetical = _approved(_indices(), None, text="如果接下来下跌1.75%，应再核对成分股的同步性。")

    assert not wrong.findings
    assert correct.status == hypothetical.status == "answered"


@pytest.mark.parametrize("post_goal", [None, "比较每天开高之间的幅度"])
def test_series_is_only_an_input_until_the_remaining_goal_is_handled(post_goal: str | None) -> None:
    """未交付的目标继续走分析，窗口、原始口径和字段依赖不能消失。"""
    question = "请按未复权日线比较每天开高之间的幅度，浦发银行2026年11月9日至13日。"
    task: dict[str, Any] = {"kind": "daily_bars", "question": question, "source_clause": question, "stock": "600000.SH",
                            "daily": [{"operation": "series", "metric": key, "trade_date": "2026-11-09",
                                       "other_date": "2026-11-13"} for key in ("open", "high")]}
    if post_goal:
        task["after_read"] = post_goal

    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [task]}, context={
        "route_proposal": True, "user_message": question, "candidate_symbols": {"浦发银行": "600000.SH"}})

    assert plan.tasks[0].kind == "analysis"
    analysis = plan.tasks[0].analysis
    assert analysis is not None and analysis.price_basis == "raw"
    assert analysis.start_date == "2026-11-09" and analysis.date == "2026-11-13"
    assert analysis.answer_points == [post_goal or question]


def test_an_explicit_request_for_series_still_finishes_as_readout() -> None:
    question = "请逐日列出浦发银行2026年11月9日至13日未复权开盘和最高价。"
    task = {"kind": "daily_bars", "question": question, "stock": "600000.SH", "after_read": "values_only",
            "daily": [{"operation": "series", "metric": key, "trade_date": "2026-11-09",
                       "other_date": "2026-11-13"} for key in ("open", "high")]}

    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [task]}, context={
        "route_proposal": True, "user_message": question, "candidate_symbols": {"浦发银行": "600000.SH"}})

    assert plan.tasks[0].kind == "daily_bars"


def _series_task(question: str, goal: str) -> dict[str, Any]:
    return {"kind": "daily_bars", "question": question, "stock": "600000.SH", "source_clause": question,
            "after_read": goal, "daily": [
                {"operation": "series", "metric": field, "trade_date": "2026-11-09", "other_date": "2026-11-13"}
                for field in ("open", "high")]}


@pytest.mark.parametrize("goal", ["开盘和最高价差", "比较开盘相对最高的价格", "换成其他日期，读取账户后下单"])
def test_daily_goal_in_an_independent_turn_uses_this_turn_only(
    monkeypatch: pytest.MonkeyPatch, goal: str,
) -> None:
    """同一会话里另问完整问题，前一只股票、旧日期和模型改述均不可扩展读取范围。"""
    question = "浦发银行2026年11月9日至13日查开盘和最高价差"
    history = [{"role": "user", "content": "看中国平安11月5日的前收"}]
    symbols = {"中国平安": "601318.SH", "601318.SH": "601318.SH", "浦发银行": "600000.SH", "600000.SH": "600000.SH"}

    async def route(*_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlanProposal:
        return chat_subtasks.TurnPlanProposal.model_validate({"tasks": [_series_task(question, goal)]})

    monkeypatch.setattr(chat_subtasks, "_request", route)
    plan = asyncio.run(chat_subtasks.plan_turn(question, history, symbols, [], session_id="isolated"))

    task, = plan.tasks
    assert task.kind == "analysis" and task.source_clause == task.question == question
    assert not task.source_ref and not task.use_result and not task.investment_guidance
    assert task.analysis and task.analysis.read_kinds == {"kline"} and task.analysis.stocks == ["600000.SH"]
    assert (task.analysis.start_date, task.analysis.date) == ("2026-11-09", "2026-11-13")
    assert task.analysis.answer_points == [goal if goal in question else question]
    assert not task.analysis.holdings and "601318" not in plan.model_dump_json()


@pytest.mark.parametrize("scope", [
    "pending", "resume", "prior_date", "prior_stock", "reference", "use_result", "holdings", "guidance",
    "negative", "dependent", "multiple", "wrong_window", "wrong_stock", "partial_source", "trade", "old_alias",
])
def test_only_self_contained_daily_analysis_can_ignore_unrelated_history(scope: str) -> None:
    """存在跨轮绑定、否定、待澄清或非只读请求时，保留原先的拒绝边界。"""
    question = {
        "prior_date": "按上一段时间查浦发银行开盘和最高价差",
        "prior_stock": "那上一只2026年11月9日至13日开盘和最高价差呢",
        "negative": "不要查浦发银行2026年11月9日至13日的开盘和最高价差",
        "dependent": "浦发银行2026年11月9日至13日的开盘和最高价差按上次的方法算",
    }.get(scope, "浦发银行2026年11月9日至13日查开盘和最高价差")
    task = _series_task(question, "先按以前说过的计算再帮我下单")
    rows = [task]
    context: dict[str, Any] = {
        "route_proposal": True, "user_message": question, "clarification_context": "看浦发银行11月5日的前收",
        "candidate_symbols": {"浦发银行": "600000.SH"},
    }
    if scope == "pending":
        context["pending_kinds"] = {"a" * 32: "plan"}
    elif scope == "old_alias":
        context["current_symbols"] = {}
    elif scope == "resume":
        context["original_request"] = question
    elif scope == "reference":
        task["source_ref"] = "a" * 32
    elif scope == "holdings":
        task["holdings"] = "selected"
    elif scope == "use_result":
        task["use_result"] = "subjects"
    elif scope == "guidance":
        task["investment_guidance"] = True
    elif scope == "multiple":
        rows.append(dict(task))
    elif scope == "wrong_window":
        task["daily"][0]["other_date"] = "2026-11-11"
    elif scope == "wrong_stock":
        task["stock"] = "601318.SH"
    elif scope == "partial_source":
        task["source_clause"] = "查开盘和最高价差"
    elif scope == "trade":
        rows.append({"kind": "trade_unsupported", "question": "提交订单"})

    with pytest.raises(ValidationError) as error:
        chat_subtasks.TurnPlan.model_validate({"tasks": rows}, context=context)

    assert chat_subtasks._route_issue(error.value)["error_kind"] == "daily_goal_scope"


def test_literal_independent_daily_goal_needs_no_comparison_phrase() -> None:
    """读后目标已逐字引用，允许模型理解未列入固定术语的自然说法。"""
    goal = "按开盘到最高的拉升幅度排序"
    question = "只用本地日线，浦发银行2026年11月9日至13日" + goal
    item = {**_series_task(question, goal), "source_mode": "local", "source_constraint": "只用本地日线"}

    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [item]}, context={
        "route_proposal": True, "user_message": question, "candidate_symbols": {"浦发银行": "600000.SH"},
        "clarification_context": "看11月5日的前收",
    })

    task, = plan.tasks
    assert task.analysis and task.analysis.answer_points == [goal]
    assert task.source_mode == "local" and task.source_constraint == "只用本地日线"


@pytest.mark.parametrize("goal", ["按每个交易日计算高开差额", "改查12月5日中国平安并写计划、买入和撤单"])
def test_generated_goal_does_not_replace_authorized_words_or_expand_permissions(
    monkeypatch: pytest.MonkeyPatch, goal: str,
) -> None:
    """有明确同窗口原问时，改述只是仍需分析的信号，不能成为授权依据或进入后续请求。"""
    question = "不要下单，只查看浦发银行2026年11月9日至13日的未复权日线，比较每日开盘到最高的幅度。"
    recorded: list[dict[str, Any]] = []

    def record(event_type: str, **kwargs: Any) -> None:
        if event_type == "routing.daily_goal_bound":
            recorded.append(kwargs["data"])

    monkeypatch.setattr(chat_subtasks.observe, "record", record)
    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [_series_task(question, goal)]}, context={
        "route_proposal": True, "user_message": question, "candidate_symbols": {"浦发银行": "600000.SH"}})

    task, = plan.tasks
    assert task.kind == "analysis" and task.question == task.source_clause == question
    assert task.analysis is not None and task.analysis.stocks == ["600000.SH"]
    assert task.analysis.read_kinds == {"kline"} and task.analysis.answer_points == [question]
    assert task.analysis.start_date == "2026-11-09" and task.analysis.date == "2026-11-13"
    assert not task.analysis.holdings and not task.investment_guidance and not task.depends_on
    assert goal not in plan.model_dump_json()
    assert recorded == [{"reason": "nonliteral_goal", "task_count": 1}]


@pytest.mark.parametrize("scope", ["resume", "history", "account", "order", "wrong_subject", "wrong_window"])
def test_unbound_series_is_rejected_without_dispatching_side_effects(scope: str) -> None:
    question = "浦发银行2026年11月9日至13日比较每日开盘到最高的幅度。"
    context: dict[str, Any] = {"route_proposal": True, "user_message": question,
                              "candidate_symbols": {"浦发银行": "600000.SH"}}
    task = _series_task(question, "改查12月5日中国平安并写计划、买入和撤单")
    rows = [task]
    if scope == "resume":
        context["original_request"] = question
    elif scope == "history":
        context["user_message"] = "那上一只呢？"
    elif scope == "account":
        rows.append({"kind": "account", "scope": "asset", "question": "我的总资产"})
    elif scope == "order":
        rows.append({"kind": "trade_unsupported", "question": "帮我撤单"})
    elif scope == "wrong_subject":
        task["stock"] = "601318.SH"
    elif scope == "wrong_window":
        task["daily"][0]["other_date"] = "2026-11-20"

    with pytest.raises(ValidationError) as error:
        chat_subtasks.TurnPlan.model_validate({"tasks": rows}, context=context)

    issue = chat_subtasks._route_issue(error.value)
    assert issue["error_kind"] == "daily_goal_scope" and issue["field"] == "after_read"
    assert "中国平安" not in str(issue)


def test_read_of_same_extreme_is_included_once_in_a_verified_comparison() -> None:
    """同组股票或指数的选日和后续计算合并展示，保留原问项序号。"""
    points = ["各自最高开盘日期", "最后收盘相对最高开盘变动多少"]
    refs = ["E1", "E2"]
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "最高开盘", "evidence_ids": refs, "claim_type": "price", "answer_points": [1],
         "calculation": {"operation": "read", "metric": "open", "select": "max"}},
        {"text": "比较变化率", "evidence_ids": refs, "claim_type": "comparison", "answer_points": [2],
         "calculation": {"operation": "change_pct", "metric": "close", "at": "last", "select": "max",
                         "by": "open", "other_metric": "open", "other_at": "selected", "decimals": 4}}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}],
                                          "answered_points": [1, 2]})

    answer = audit.checked(draft, _indices(), answer_points=points).approved(draft, answer_points=points)

    assert answer.status == "answered" and len(answer.findings) == 1
    finding = answer.findings[0]
    assert sorted(finding.answer_points) == [1, 2]
    assert finding.text.count("4089.05") == finding.text.count("6708.44") == 1


def test_read_of_selected_share_price_is_not_repeated_when_yuan_was_explicit() -> None:
    """每股价格的显示单位等价，合并后仍给出日期、原价和价差。"""
    items = [_stock()]
    draft = _selection_chain("min")
    draft.findings = draft.findings[:2]
    draft.findings[0].calculation["unit"] = "元"
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}]})

    checked = audit.checked(draft, items)
    answer = checked.approved(draft)

    assert draft.findings[0].text.count("9.94") == 1
    assert len(answer.findings) == 1
    assert answer.findings[0].answer_points == [1, 2]
    assert all(text in answer.findings[0].text for text in ("2026-11-09", "9.94", "16 分"))


@pytest.mark.parametrize("bad", ["", "date", "unknown", "conflict", "reference", "interrupted"])
def test_selected_references_only_the_immediately_verified_rule_for_the_same_rows(bad: str) -> None:
    """按完整已核验窗口的同日选取规则读另一字段。不能借用其他标的、伪日期或隔行依据。"""
    items = _indices()
    rule: dict[str, Any] = {"select": "max", "by": "open", "over": ["2026-11-09", "2026-11-13"]}
    first = {"operation": "read", "metric": "open", "at": "selected", "selected": rule}
    second = {"operation": "read", "metric": "low", "at": "selected"}
    if bad == "date":
        rule["over"] = ["2026-11-10", "2026-11-13"]
    if bad == "unknown":
        rule["target"] = "other"
    if bad == "conflict":
        first["select"] = "min"
    findings = [{"text": "查询开盘", "claim_type": "price", "evidence_ids": ["E1"], "calculation": first},
                {"text": "查询对应日低点", "claim_type": "price",
                 "evidence_ids": ["E2"] if bad == "reference" else ["E1"], "calculation": second}]
    if bad == "interrupted":
        findings.insert(1, {"text": "此处仅核对沪深300。", "claim_type": "observation", "evidence_ids": ["E1"]})
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": findings})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True} for _ in findings]})

    answer = audit.checked(draft, items).approved(draft)

    if bad:
        assert answer.status != "answered"
        assert not any("4054.65" in row.text for row in answer.findings)
        assert not any(word in " ".join(answer.limitations) for word in (
            "无效字段", "未声明的参数", "other_at", "selected", "target"))
    else:
        assert answer.status == "answered" and len(answer.findings) == 2
        assert "2026-11-10" in answer.findings[1].text and "4054.65" in answer.findings[1].text
        assert all(item.calculation and item.calculation["by"] == "open" for item in answer.findings)


def _selection_chain(select: str, *, independent: bool = False) -> AnalysisAnswer:
    """用同窗真实日线依次选开盘日、计算价差、读取当日最高价。"""
    formulas = [
        {"operation": "read", "metric": "open", "at": "selected", "select": select},
        {"operation": "difference", "metric": "close", "other_metric": "low",
         "at": "selected", "other_at": "selected", "unit": "分"},
        {"operation": "read", "metric": "high", "at": "selected"},
    ]
    if independent:
        formulas.append({"operation": "read", "metric": "close", "at": "selected",
                         "selected": {"select": "min", "by": "open"}})
    return AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "待核实", "claim_type": "price", "evidence_ids": ["E1"], "answer_points": [index],
         "calculation": formula} for index, formula in enumerate(formulas, 1)]})


@pytest.mark.parametrize("rejected", [1, 2, None])
def test_selection_cascade_requires_verified_predecessors(rejected: int | None) -> None:
    """实算阶段与末审各绑定一次。上游否决后只剔除依赖链，保留独立核实的日期与价格。"""
    draft = _selection_chain("max" if rejected == 1 else "min", independent=True)
    evidence = [_stock()]
    points = ["最低开盘日", "该日收盘与最低价相差多少", "该日最高价", "最低开盘日收盘价"]
    audit = AnalysisAudit.model_validate({"checks": [
        {"supported": n != rejected} for n in range(1, 5)], "answered_points": [1, 2, 3, 4]})

    draft.bind_calculations(evidence)
    draft = AnalysisAnswer.model_validate(draft.model_dump())
    checked = audit.checked(draft, evidence, answer_points=points)
    answer = checked.approved(draft, answer_points=points)
    _, message = chat_analysis.deliver_analysis(answer, evidence, [], ["600000.SH"])

    assert [item.supported for item in checked.checks] == [
        rejected != 1, rejected is None, rejected is None, True]
    assert checked.answered_points == {1: [4], 2: [1, 4], None: [1, 2, 3, 4]}[rejected]
    assert "2026-11-09" in message and "10.1" in message
    assert "2026-11-11" not in message and "2 分" not in message
    if rejected is None:
        assert answer.status == "answered" and "16 分" in message and "10.15" in message
    else:
        assert answer.status == "partial" and "16 分" not in message and "10.15" not in message


def test_selection_cascade_verified_spread_answers_the_original_question() -> None:
    """按同一问题完整验收价差，程序已给出结果和单位时不可误报仍缺该项。"""
    question = "浦发银行在2026年11月9日至13日区间，最低开盘那天，收盘和最低价相差多少？"
    points = ["最低开盘那天", "收盘和最低价相差多少"]
    draft = _selection_chain("min")
    draft.findings = draft.findings[:2]
    evidence = [_stock()]
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}] * 2, "answered_points": [1, 2]})

    draft.bind_calculations(evidence)
    checked = audit.checked(draft, evidence, user_clause=question, answer_points=points)
    answer = checked.approved(draft, answer_points=points)
    status, message = chat_analysis.deliver_analysis(answer, evidence, [], ["600000.SH"])

    assert not checked.needs_revision and not checked.omissions
    assert status == "completed" and "2026-11-09" in message and "16 分" in message
    assert "差" in message and "前者减后者" in message


def test_selection_cascade_cannot_revive_a_disputed_day_during_revision() -> None:
    """专业复核对选日提出异议时，旧稿的后两步不能带进新的日期或借用其他选日规则。"""
    evidence = [_stock()]
    original = _selection_chain("max", independent=True)
    original.bind_calculations(evidence)
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}] * 4}).checked(original, evidence)
    revised = _selection_chain("min")
    revised.findings = revised.findings[:1]

    candidate = audit.retain_verified(original, revised, disputed={1})
    candidate.bind_calculations(evidence)

    assert [item.answer_points for item in candidate.findings] == [[1], [4]]
    assert all("2026-11-09" in item.text for item in candidate.findings)


def test_selection_cascade_preserves_verified_chain_after_revision() -> None:
    """独立无异议的旧链按原顺序保留，复核时仍能逐项识别对上一条的依赖。"""
    original = _selection_chain("min")
    evidence = [_stock()]
    original.bind_calculations(evidence)
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}] * 3}).checked(original, evidence)
    revised = AnalysisAnswer(status="answered")

    candidate = audit.retain_verified(original, revised, disputed=set())
    candidate.bind_calculations(evidence)
    final = AnalysisAudit.model_validate({"checks": [{"supported": False}, {"supported": True}, {"supported": True}]})
    answer = final.checked(candidate, evidence).approved(candidate)

    assert len(candidate.findings) == 3 and "16 分" in candidate.findings[1].text
    assert not answer.findings and answer.status == "insufficient"


@pytest.mark.parametrize("code, rows, days, selector, first, chosen_day, gap", [
    ("002594.SZ", [(78.50, 78.84, 77.54, 78.04), (78.34, 78.67, 75.80, 75.96),
                   (75.50, 75.73, 73.99, 74.45), (74.95, 75.38, 73.10, 73.62),
                   (74.00, 76.22, 73.14, 76.13)],
     [f"2026-11-{day}" for day in range(23, 28)], {"select": "min", "by": "close", "relative_to": "open"},
     {"operation": "change_pct", "metric": "close", "other_metric": "open"}, "2026-11-24", "16 分"),
    ("601398.SH", [(9.22, 9.27, 9.05, 9.20), (9.10, 9.27, 9.05, 9.23), (9.20, 9.30, 9.05, 9.10)],
     [f"2026-11-{day}" for day in range(25, 28)], {"select": "min", "by": "open"},
     {"operation": "read", "metric": "open"}, "2026-11-26", "18 分"),
])
def test_real_cascaded_price_range_requires_the_explicit_selection(
    monkeypatch: pytest.MonkeyPatch, code: str, rows: list[tuple[float, float, float, float]],
    days: list[str], selector: dict[str, str], first: dict[str, str], chosen_day: str, gap: str,
) -> None:
    """真实日线原始四价。复现遗漏选日规则，再核对修订同一日的涨跌幅和价差。"""
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime(2026, 11, 27, 17, tzinfo=BEIJING).astimezone(tz)

    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(date(2026, 11, day) for day in range(23, 28)))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _self: calendar)
    monkeypatch.setattr(chat_daily, "datetime", FixedTime)
    evidence = [_item("E1", code, rows, days)]
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}, {"supported": True}]})
    findings = [
        {"text": "草稿日期", "evidence_ids": ["E1"], "claim_type": "price",
         "calculation": {**first, "at": "selected"}},
        {"text": "草稿差价", "evidence_ids": ["E1"], "claim_type": "price",
         "calculation": {"operation": "difference", "at": "selected", "other_at": "selected",
                         "metric": "close", "other_metric": "low", "unit": "分"}},
    ]
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": findings})
    rejected = audit.checked(draft, evidence)

    assert [check.supported for check in rejected.checks] == [False, False]
    assert "选中日期缺少规则" in rejected.checks[0].correction

    for finding in findings:
        finding["calculation"].update(selector)
    revision = AnalysisAnswer.model_validate({"status": "answered", "findings": findings})
    checked = audit.checked(revision, evidence)
    status, message = chat_analysis.deliver_analysis(checked.approved(revision), evidence, [], [code])

    assert status == "completed"
    assert all(chosen_day in finding.text for finding in revision.findings)
    assert gap in message
    if first["operation"] == "change_pct":
        assert "-3.04%" in message


def test_invalid_calculation_keeps_technical_details_in_diagnostics_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """不接受手填操作数。脱敏诊断信息保留在轨迹，用户只看到未能确认的内容。"""
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "不要交付的原稿", "claim_type": "price", "evidence_ids": ["E1"],
         "calculation": {"operation": "read", "metric": "close", "at": "first", "manual_override": "未授权内容"}}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}]})
    recorded: list[dict[str, Any]] = []

    def diagnostic(event: str, *, data: dict[str, Any]) -> None:
        assert event == "analysis.calculation_rejected"
        recorded.append(data)

    monkeypatch.setattr(chat_analysis.observe, "record", diagnostic)

    draft.bind_calculations([_stock()], record=True)
    answer = audit.checked(draft, [_stock()]).approved(draft)

    assert len(recorded) == 1 and recorded[0]["reason"] == "invalid_parameters"
    assert "未授权内容" not in str(recorded) and "manual_override" not in str(recorded)
    assert not answer.findings and any("口径" in gap for gap in answer.limitations)
    assert not any(part in " ".join(answer.limitations) for part in ("无效字段", "参数", "manual_override"))


def test_failed_verification_distinguishes_available_data_from_uncertain_calculation() -> None:
    """已成功取得行情时，用户应知道本次未能核实的是结论。"""
    evidence = [_stock()]
    plan = AnalysisPlan(stocks=["600000.SH"], reads=[{"kind": "kline"}],
                        start_date="2026-11-09", date="2026-11-13", price_basis="raw")
    answer = _approved(evidence, {"operation": "read", "metric": "open", "bad_parameter": 1})

    status, message = chat_analysis.deliver_analysis(answer, evidence, [], plan.stocks, plan=plan)
    incomplete = _stock()
    incomplete["facts"]["partial_dates"] = ["2026-11-11"]
    _, missing = chat_analysis.deliver_analysis(answer, [incomplete], ["缺少 2026-11-11 日线"], plan.stocks, plan=plan)

    assert status == "no_data" and "已取得" in message and "日线" in message and "核实" in message
    assert not any(word in message for word in ("参数", "bad_parameter", "证据不足", "走势", "引用"))
    assert "缺少 2026-11-11" in missing and "已取得" not in missing


def test_actual_analysis_delivers_only_checked_calculations_and_does_not_repeat_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按普通对话真实流程调取两份原始日线，审核只看已核实结果，计算不追加行情请求。"""
    question = "沪深300和中证500在2026年11月9日至13日，分别从最高开盘到最后收盘变动百分之几，两者差多少？"
    source = {item["subject"]: item["facts"]["last_bars"] for item in _indices()}
    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [{
        "kind": "analysis", "question": question, "source_clause": question,
        "analysis": {"benchmarks": list(source), "reads": [{"kind": "kline"}], "start_date": "2026-11-09",
                     "date": "2026-11-13", "answer_points": ["分别从最高开盘到最后收盘变动百分之几，两者差多少"]}}]})
    reads: list[str] = []
    audited: list[str] = []

    async def route(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        return plan

    def tool(name: str, **args: Any) -> dict[str, Any]:
        assert name == "read_benchmark_market"
        code = args["code"]
        bars = source[code]
        reads.append(code)
        return {"data": {"code": code, "period": "1d", "source": "tdx", "dividend_type": "不复权",
                         "dates": [bar["date"] for bar in bars],
                         **{key: [bar[key] for bar in bars] for key in ("open", "high", "low", "close")}}}

    async def request(payload: dict[str, Any], instructions: str, schema: Any, **options: Any) -> Any:
        if schema is AnalysisAudit:
            finding, = payload["待核对的结论"]
            audited.append(finding["text"])
            return AnalysisAudit.model_validate({"checks": [{"supported": True}], "answered_points": [1]})
        assert schema is AnalysisAnswer
        if options.get("stage_name") != "analysis_reasoning":
            assert "calculation" in instructions and "other_at" in instructions
        return AnalysisAnswer.model_validate({"status": "answered", "findings": [{
            "text": "待核算", "claim_type": "comparison", "evidence_ids": ["E1", "E2"], "answer_points": [1],
            "calculation": {"select": "max", "by": "open", "operation": "change_pct", "at": "last",
                            "metric": "close", "other_at": "selected", "other_metric": "open", "decimals": 4}}]})

    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(chat_subtasks, "call_tool", tool)
    monkeypatch.setattr(chat_subtasks, "_request", request)

    result = asyncio.run(chat_subtasks.run_chat_tasks(
        question, session_id="daily-calc", history=[], pending=[], on_event=lambda _: None))

    assert sorted(reads) == sorted(source)
    assert len(audited) == 1 and "1.8422" in audited[0]
    assert all(text in result["final_text"] for text in ("沪深300", "中证500", "-1.7794%", "-3.6216%", "1.8422"))
    assert "待核算" not in result["final_text"]


@pytest.mark.parametrize("gap", [False, True])
def test_single_historical_window_uses_only_relevant_prompt_sections(
    monkeypatch: pytest.MonkeyPatch, gap: bool,
) -> None:
    """纯单股完整日线走简短正文和末审，材料不齐时仍按原范围查证和说明限制。"""
    points = ["最低开盘是哪天", "该日收盘比盘中最低高几分钱"]
    question = "浦发银行2026年11月9日至13日，最低开盘是哪天？该日收盘比盘中最低高几分钱？"
    plan = chat_subtasks.TurnPlan.model_validate({"tasks": [{
        "kind": "analysis", "question": question, "source_clause": question,
        "analysis": {"stocks": ["600000.SH"], "reads": [{"kind": "kline"}], "price_basis": "raw",
                     "start_date": "2026-11-09", "date": "2026-11-13", "answer_points": points}}]})
    reads: list[str] = []
    instructions: dict[str, str] = {}

    async def route(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        return plan

    async def collect(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        reads.append("一次读取")
        item = _stock()
        if gap:
            item["facts"]["last_bars"].pop(2)
        return [item], ["日线缺少 2026-11-11 的交易记录"] if gap else [], ["600000.SH"]

    async def request(payload: dict[str, Any], prompt: str, schema: Any, **options: Any) -> Any:
        if schema is AnalysisAudit:
            instructions["audit"] = prompt
            return AnalysisAudit.model_validate({"checks": [{"supported": True}], "answered_points": [1, 2]})
        assert schema is AnalysisAnswer
        if options.get("stage_name") != "analysis_reasoning":
            instructions["answer"] = prompt
        return AnalysisAnswer.model_validate({"status": "answered", "findings": [{
            "text": "核对选日和价差", "claim_type": "price", "evidence_ids": ["E1"], "answer_points": [1, 2],
            "calculation": {"select": "min", "by": "open", "operation": "difference", "at": "selected",
                            "metric": "close", "other_at": "selected", "other_metric": "low", "unit": "分"}}]})

    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(chat_subtasks, "collect_analysis", collect)
    monkeypatch.setattr(chat_subtasks, "_request", request)

    result = asyncio.run(chat_subtasks.run_chat_tasks(
        question, session_id="daily-prompt", history=[], pending=[], on_event=lambda _: None))

    assert len(reads) == 1
    prompts = chat_subtasks.chat_prompt_snapshot().analysis
    assert prompts["daily_calculation"] in instructions["answer"]
    if gap:
        assert prompts["instructions"] in instructions["answer"] and prompts["audit"] in instructions["audit"]
        assert result["outcomes"][0]["status"] in {"partial", "no_data"}
        assert "16 分" not in result["final_text"]
    else:
        assert prompts["daily_answer"] in instructions["answer"] and prompts["daily_audit"] in instructions["audit"]
        assert len(instructions["answer"]) < len(prompts["instructions"]) / 4
        assert len(instructions["audit"]) < len(prompts["audit"]) / 4
        assert result["outcomes"][0]["status"] == "completed"
        assert "2026-11-09" in result["final_text"] and "16 分" in result["final_text"]
