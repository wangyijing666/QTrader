"""Spec 106、118：只按核准的交易日和样本口径交付市场广度。"""
import asyncio
from copy import deepcopy
from datetime import date
from typing import Any

import pytest

from client.app.chat_progress import market_tool_progress
from client.services import market_cache
from client.services.chat_analysis import AnalysisAnswer, AnalysisAudit, _evidence
from client.services.chat_fact_summary import market_details, market_reading
from client.services.market_aggregate import build_breadth
from client.tools import manager, market_tools
from tests.test_chat_daily_calculations import _indices, _stock
from tests.test_chat_subtasks import _run

pytestmark = pytest.mark.unit
DAY = "2026-11-13"
WARNING = "历史快照统计口径未核实，涨跌家数不可直接比较。"


def _overview(version: str) -> dict[str, Any]:
    """取封存的沪深 300 与单只浦发银行组成测试样本，量额来自 sh600000.day 同日原始记录。"""
    index = _indices()[0]["facts"]["last_bars"]
    stock = _stock()["facts"]["last_bars"]
    ticks = {"600000.SH": {"lastPrice": stock[-1]["close"], "lastClose": stock[-2]["close"],
                           "volume": 76157312, "amount": 786507840.0}}
    snapshot = {"as_of": DAY, "date_basis": "tick_trade_date",
                "indices": [{"name": "沪深300", "code": "000300.SH", "last_price": index[-1]["close"],
                             "change_pct": (index[-1]["close"] / index[-2]["close"] - 1) * 100}],
                "breadth": build_breadth(list(ticks), ticks)}
    if version == "archive":
        return {**snapshot, "source": "通达信日线归档", "date_basis": "交易日历核对的收盘",
                "breadth_basis": "有有效前收的成交样本", "sh_sz_amount_cny": 786507840.0}
    result = {"source": "mysql", "stale": True, "as_of": "2026-11-14", "date_basis": "snapshot_saved",
              "sample_version": version, "breadth": snapshot["breadth"], "indices": snapshot["indices"],
              "dated": snapshot}
    if version == "legacy":
        result["sample_warning"] = WARNING
    return result


def _market(overview: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """执行独立分析的日期与事实投影，不接触行情源。"""
    return _evidence("market", "", {"data": {"overview": overview}}, target=date.fromisoformat(DAY),
                     start=None, today=date(2026, 12, 18), count=1)


def test_market_progress_distinguishes_trade_day_from_snapshot_date() -> None:
    """进度保留可核实的交易日，不把保存日期或未核实的时点作为行情截止日。"""
    overview = _overview("legacy")
    result = {"data": {"overview": overview}}

    verified = market_tool_progress("get_market_overview", result)
    del overview["dated"]
    saved = market_tool_progress("get_market_overview", result)
    overview.update(date_basis="tick_trade_date", trade_date_warning="行情日未核实")
    unverified = market_tool_progress("get_market_overview", result)

    assert verified == f"市场快照截至 {DAY}。"
    assert saved == "仅有快照保存日期，行情交易日未核实。"
    assert unverified == "市场行情交易日未核实。"


def test_role_market_tool_projects_only_verified_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """原始工具与网页共用历史原件，原生角色不能从兼容字段或同日子项读回旧涨跌桶。"""
    raw = {"data": {"overview": _overview("legacy")}}
    original = deepcopy(raw)

    class Unavailable:
        @staticmethod
        def get_market_overview() -> None:
            return None

    monkeypatch.setattr(market_tools, "_get_source", Unavailable)
    monkeypatch.setattr(market_cache, "read_overview_history", lambda _: raw)

    result = asyncio.run(manager.get_turn_action_func("get_market_overview")(trade_date=DAY))

    assert raw == original and market_tools.get_market_overview(trade_date=DAY) == original
    assert result["freshness"]["status"] == "historical" and result["freshness"]["as_of"] == DAY
    actual = result["data"]["overview"]
    assert actual["sample_warning"] == WARNING and actual["dated"]["indices"][0]["last_price"] == 4016.29
    assert "breadth" not in actual and "breadth" not in actual["dated"]


@pytest.mark.parametrize("focus,expected", [
    ("breadth", "no_data"), ("indices", "completed"), ("divergence", "partial"), (None, "partial")])
def test_market_delivery_does_not_count_legacy_buckets(
    monkeypatch: pytest.MonkeyPatch, focus: str | None, expected: str,
) -> None:
    """仅问指数仍可完整返回。仅问家数不返回方向，综合概览须揭示缺口。"""
    task = {"kind": "market", "question": "核查大盘快照", "market_focus": focus, "market_date": DAY}
    source = {"get_market_overview": {"data": {"overview": _overview("legacy")}}}

    result, calls, _ = _run(monkeypatch, [task], source, message="核查2026年11月13日大盘快照")

    assert calls == ["get_market_overview"] and result["outcomes"][0]["status"] == expected
    answer = result["final_text"]
    assert "涨多跌少" not in answer and "100.00%" not in answer and "1 家上涨" not in answer
    if focus != "indices":
        assert "统计口径未核实" in answer
    if focus in (None, "indices"):
        assert DAY in answer and "4016.29" in answer


def test_analysis_disallows_legacy_breadth_claim_and_keeps_index() -> None:
    """同日已核对的点位仍可引用，审核误放行的旧口径方向不能交付。"""
    overview = _overview("legacy")
    overview["dated"].update(sh_sz_amount_cny=786507840.0, breadth_basis="旧汇总")
    item, error = _market(overview)
    assert item and not error and item["as_of"] == DAY
    facts = item["facts"]
    item["id"] = "E1"
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "沪深300收于4016.29点。", "claim_type": "price", "evidence_ids": ["E1"]},
        {"text": "A股涨多跌少。", "evidence_ids": ["E1"]}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}] * 2})

    answer = audit.checked(draft, [item]).approved(draft)

    assert not facts.get("breadth") and not set(facts) & {
        "stock_counts", "stock_rising_pct", "stock_falling_pct", "sh_sz_amount_cny", "breadth_basis"}
    assert facts["sample_warning"] == WARNING
    assert answer.status == "partial" and [f.text for f in answer.findings] == ["沪深300收于4016.29点。"]
    overview["dated"]["indices"] = []
    empty, reason = _market(overview)
    assert empty is None and "统计口径" in reason


@pytest.mark.parametrize("version", ["traded_v1", "archive"])
def test_verified_dated_or_archive_breadth_remains_usable(version: str) -> None:
    """有效名录的同日数据和有独立依据的历史收盘归档均能交付。"""
    overview = _overview(version)

    item, error = _market(overview)
    text = market_details({"overview": overview}, focus="breadth")

    assert item and not error and item["facts"]["stock_counts"] == {"up": 1, "down": 0, "flat": 0}
    assert "1 家上涨" in text and "100.00%" in text and DAY in text
    assert "快照" not in text and "有有效前收" not in text
    if version == "archive":
        assert item["facts"]["sh_sz_amount_cny"] == 786507840.0


def test_current_sample_without_verified_trade_date_cannot_support_same_day_reading() -> None:
    """新版本未取得有效时点时，根部兼容汇总不能补为同日统计。"""
    overview = _overview("traded_v1")
    overview.pop("dated")
    overview["trade_date_warning"] = "没有交易日历可核验的行情时点，不能确认同日涨跌分布。"
    data = {"overview": overview}

    text = market_reading(data) + market_details(data, focus="breadth")

    assert "不能确认同日涨跌分布" in text and "1 家上涨" not in text and "涨多跌少" not in text


def test_only_saved_date_is_not_a_partially_verified_breadth_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅有保存日且未查询其他资料时，时效说明不能把无数据改成部分完成。"""
    overview = _overview("traded_v1")
    overview.pop("dated")
    task = {"kind": "market", "question": "查询快照中的涨跌家数", "market_focus": "breadth"}
    raw = {"data": {"overview": overview}, "freshness": {"status": "unverified"}}

    result, _, _ = _run(monkeypatch, [task], {"get_market_overview": raw}, message=task["question"])

    assert result["outcomes"][0]["status"] == "no_data"
    assert "保存日期" in result["final_text"] and "100.00%" not in result["final_text"]


def test_legacy_snapshot_does_not_obscure_verified_close_archive() -> None:
    """同日引用旧概览和独立收盘归档时，仍要用后者核对明确的方向。"""
    evidence = []
    for version in ("legacy", "archive"):
        item, reason = _market(_overview(version))
        assert item and not reason
        evidence.append({**item, "id": version})
    draft = AnalysisAnswer.model_validate({"status": "answered", "findings": [
        {"text": "2026年11月13日A股跌多涨少。", "evidence_ids": ["legacy", "archive"]},
        {"text": "2026年11月13日A股涨多跌少。", "evidence_ids": ["legacy", "archive"]}]})
    audit = AnalysisAudit.model_validate({"checks": [{"supported": True}] * 2})

    result = audit.checked(draft, evidence)

    assert [check.supported for check in result.checks] == [False, True]


@pytest.mark.parametrize("state", ["date_mismatch", "date_unverified"])
def test_limit_date_gap_is_reported_without_internal_reason(state: str) -> None:
    """概览有效、涨跌停档案不是同日时，只告知数据暂不可用，内部原因留在后台。"""
    data = {"overview": _overview("traded_v1"), "limit_status": state}

    text = market_details(data)

    assert "涨跌停数据暂不可用" in text and "4016.29" in text
    assert "交易日不一致" not in text and "交易日未核实" not in text


def test_progress_entry_keeps_source_and_freshness_for_turn_process() -> None:
    """查看本轮过程保留数据来源与时效字段，正文不再显示这些证据。"""
    from client.app.chat_progress import ChatProgress

    progress = ChatProgress()
    entry = progress.tool("get_market_overview", "市场概览", "result", {
        "kwargs": {"trade_date": "2026-12-22"}, "ok": True, "public_summary": "市场快照截至 2026-12-22。",
        "freshness_status": "reference", "freshness_as_of": "2026-12-22", "data_source": "qmt_shared",
        "duration_ms": 12.5,
    })

    assert entry["tool"]["data_source"] == "qmt_shared"
    assert entry["tool"]["freshness_status"] == "reference"
    assert entry["tool"]["freshness_as_of"] == "2026-12-22"
    assert entry["summary"] == "市场快照截至 2026-12-22。"
