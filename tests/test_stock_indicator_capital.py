"""用保存的合约、股本变动披露和未复权日线验证同日股本指标。"""
import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from client.services import stock_indicators as indicators
from client.services.report_dates import BEIJING

INPUTS = json.loads((Path(__file__).parent / "eval/snapshots/stock_indicator_123.json").read_text(
    encoding="utf-8"))["capital_inputs"]
SAMPLES = INPUTS["stocks"]
FIELDS = ["total_shares", "float_shares", "turnover_rate", "market_cap", "float_cap"]
DAY = "2026-12-04"


def query(symbol: str, metrics: list[str], **options: Any) -> list[dict[str, Any]]:
    """通过与普通聊天相同的公开业务工具查询。"""
    group = {"symbols": [symbol], "metrics": metrics, "time": {"mode": "on_date", "date": DAY}, **options}
    return indicators.fin_base_stock_indicator_query([group])["results"]


@pytest.fixture
def saved_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """重放真实原始输入，隔离线上记录随日期滚动的影响。"""
    from client.services import stock_indicator_capital as capital

    monkeypatch.setattr(capital, "equity_history", lambda code, *_: SAMPLES[code]["equity_changes"])
    monkeypatch.setattr(capital, "save_observations", lambda *_: None)
    monkeypatch.setattr(indicators, "raw_bars", lambda code, *_: (SAMPLES[code]["daily_path"], SAMPLES[code]["raw_daily"]))


def test_five_same_day_values_and_receipts(saved_sources: None) -> None:
    """两类股本不同，三张回执各自使用当日原价或精确股数。"""
    rows = query("000858.SZ", FIELDS)
    assert [r["status"] for r in rows] == ["ok"] * 5
    assert [r["value"] for r in rows[:2]] == [3881608005, 3881513391]
    assert all(isinstance(r["value"], (int, float)) for r in rows)
    assert [Decimal(r["calculation"]["result"]) for r in rows[2:]] == [
        Decimal("0.8011197918858345631300695930"), Decimal("289024532052.30"), Decimal("289017487093.86")]
    for row in rows[2:]:
        inputs = row["calculation"]["inputs"]
        assert all(x["trade_date"] == DAY and x["symbol"] == "000858.SZ" and x["evidence_ref"] for x in inputs.values())
    assert rows[2]["calculation"]["inputs"]["volume"]["value"] == 31095572
    assert rows[0]["effective_date"] == "2025-12-31" and rows[0]["published_at"] == "2026-04-30"
    converted = query("000858.SZ", ["float_cap", "float_shares"], display_unit="亿元")
    assert Decimal(str(converted[0]["value"])) == Decimal("2890.1748709386")
    assert converted[1]["unit"] == "股"


def test_share_classes_and_missing_day(saved_sources: None) -> None:
    """跨市场总市值需要各股类定价，A股换手率和流通市值可独立核实。"""
    rows = query("300750.SZ", FIELDS)
    assert [r["status"] for r in rows] == ["ok", "ok", "ok", "unavailable", "ok"]
    assert rows[0]["value"] == 4627249686 and rows[1]["value"] == 4260617083
    assert "H 股" in rows[3]["reason"] and Decimal(str(rows[4]["value"])) == Decimal("873511714356.66")
    a_cap, = query("300750.SZ", ["market_cap"], capital_scope="a_share")
    assert Decimal(str(a_cap["value"])) == Decimal("4408949386") * Decimal("205.02")
    weekend = query("000858.SZ", FIELDS, time={"mode": "on_date", "date": "2026-12-05"})
    assert all(r["value"] is None and "交易日" in r["reason"] for r in weekend)


def test_capital_visibility_and_raw_price(saved_sources: None) -> None:
    """尚未公开的变更、未来交易日与要求按复权价计算的市值分别留下缺口。"""
    from client.services.stock_indicator_capital import select_disclosure

    change = SAMPLES["300750.SZ"]["equity_changes"][0]
    day = date(2026, 9, 24)
    assert select_disclosure([change], day, datetime(2026, 9, 24, 10, tzinfo=BEIJING)) is None
    assert select_disclosure([change], day, datetime(2026, 9, 25, 10, tzinfo=BEIJING)) == change
    rows = query("000858.SZ", FIELDS, known_at="2026-12-03T20:00:00+08:00")
    assert all(r["value"] is None for r in rows)
    shares, cap = query("000858.SZ", ["total_shares", "market_cap"], price_basis="forward_adjusted")
    assert shares["status"] == "ok" and cap["value"] is None and "未复权" in cap["reason"]


def test_effective_change_and_missing_volume_are_independent(saved_sources: None) -> None:
    """天广实的解禁前后按实际变动日切换分母，缺失日量不影响股本。"""
    shares, turnover = query("920319.BJ", ["float_shares", "turnover_rate"],
                             time={"mode": "range", "start": "2026-12-02", "end": DAY})
    assert [(v["trade_date"], v["value"]) for v in shares["value"]] == [
        ("2026-12-02", 7692993), ("2026-12-03", 10986598), (DAY, 10986598)]
    assert turnover["status"] == "partial" and turnover["coverage"]["missing"] == ["2026-12-02", "2026-12-03"]
    assert Decimal(turnover["value"][2]["calculation"]["result"]).quantize(Decimal(".000001")) == Decimal("33.563174")


def test_day_identity_conflict_and_disclosure_at_close(saved_sources: None) -> None:
    """跨日合约没有当日证明力。冲突的合约字段只阻断其依赖项。"""
    from client.services.stock_indicator_capital import share_inputs

    code = "300750.SZ"
    record = SAMPLES[code]["equity_changes"][0]
    contract = SAMPLES[code]["qmt_contract"]
    original = share_inputs(code, date(2026, 12, 7), contract, record)
    assert all(original[k]["contract_ref"] for k in ("total_shares", "float_shares"))
    wrong_day = share_inputs(code, date.fromisoformat(DAY), contract, None)
    assert all(v["value"] is None for v in wrong_day.values())
    conflicted = {**contract, "FloatVolumn": SAMPLES[code]["equity_changes"][1]["LISTED_A_SHARES"]}
    facts = share_inputs(code, date(2026, 12, 7), conflicted, record)
    assert facts["float_shares"]["value"] is None and facts["total_shares"]["value"] == record["TOTAL_SHARES"]
    zero = share_inputs(code, date(2026, 12, 7), {}, {**record, "LISTED_A_SHARES": 0})
    assert zero["float_shares"]["value"] is None
    shares, cap = query(code, ["float_shares", "float_cap"], time={"mode": "on_date", "date": "2026-09-24"})
    assert shares["value"] == record["LISTED_A_SHARES"]
    assert cap["value"] is None and "可见" in cap["reason"]


def test_archive_visibility_is_observation_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一证券目标日分别按采集前后重放，限定本地时不能调用公开源。"""
    from client.services import db_pool, stock_indicator_capital as capital

    code = "600519.SH"
    day = date.fromisoformat(DAY)
    observed = datetime.fromisoformat(INPUTS["observed_at"])
    record = SAMPLES[code]["equity_changes"][0]
    group = {"symbols": [code], "metrics": ["float_shares"], "time": {"mode": "on_date", "date": DAY}}
    monkeypatch.setattr(capital, "equity_history", lambda *_: pytest.fail("仅本地查询访问了公开源"))
    try:
        capital.save_observations(code, observed, [(day, "f10", {"records": [record]})])
        before, after = [indicators.fin_base_stock_indicator_query([{**group, "known_at": cutoff.isoformat()}],
                         local_only=True)["results"][0] for cutoff in (observed - timedelta(microseconds=1), observed)]
        assert before["value"] is None
        assert after["value"] == 1250081601 and after["disclosure_captured_at"] == observed.isoformat()
    finally:
        db_pool.execute_write("DELETE FROM stock_share_capital_evidence WHERE stock_code=%s AND trade_date=%s "
                              "AND source='f10' AND captured_at=%s", (code, day, observed.replace(tzinfo=None)))


def test_role_cannot_publish_rejected_company_valuation() -> None:
    """重放真实角色工具回包，正文不得将被拒绝的跨股类市值作为估算值交付。"""
    from client.app.supervisor import _consume_role
    from tests.test_supervisor import FakeAgent, _tool_start_event, _tool_result_event

    raw = INPUTS["observed_role_conflict"]["tool_result"]
    agent = FakeAgent(text="公司总市值约 9,486.79 亿元。", stream_events=[
        _tool_start_event(indicators.TOOL), _tool_result_event(indicators.TOOL, result=raw)])
    answer = asyncio.run(_consume_role(agent, "宁德时代公司总市值是多少亿元？", role="charles-data", max_rounds=2))
    assert "缺少同日对应股类价格" in answer and "9,486.79" not in answer


@pytest.mark.parametrize("case", ["company_role", "capital_analysis"])
def test_existing_plans_deliver_only_requested_capital(case: str, saved_sources: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """保留真实模型原有的角色或分析计划，用用户原问执行一次已确认证券的业务工具。"""
    from client.services import chat_subtasks as tasks

    sample = INPUTS["observed_plans"][case]
    question = sample["question"]
    code, metrics = ("300750.SZ", ["market_cap"]) if case == "company_role" else ("000858.SZ", FIELDS)
    calls = []

    async def recorded_plan(*args: Any, **kwargs: Any) -> tasks.TurnPlan:
        return tasks.TurnPlan.model_validate(sample["plan"])

    def arguments(text: str, symbols: list[str], today: str, session_id: str) -> dict[str, Any]:
        assert text == question and symbols == [code]
        return {"requests": [{"symbols": symbols, "metrics": metrics, "time": {"mode": "on_date", "date": DAY}}]}

    def read(name: str, **args: Any) -> dict[str, Any]:
        calls.append(name)
        return indicators.fin_base_stock_indicator_query(**args)

    monkeypatch.setattr(tasks, "plan_turn", recorded_plan)
    monkeypatch.setattr(tasks, "call_tool", read)
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", arguments)
    result = asyncio.run(tasks.run_chat_tasks(question, session_id="capital-proof", history=[], pending=[], on_event=lambda _: None))
    assert calls == [indicators.TOOL] and result["outcomes"][0]["kind"] == sample["plan"]["tasks"][0]["kind"]
    assert ("缺少同日对应股类价格" if case == "company_role" else "289017487093.86") in result["final_text"]
