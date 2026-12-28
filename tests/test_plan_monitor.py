"""
交易计划实时监控（29-SPEC）— 触发条件解析器单测

parse_plan_triggers：plan_json 文本条件 → 结构化 Trigger（direction/price）。
仅价格触发可机检：指标型/无价格/含百分比的条件保守跳过。
"""
import pytest
pytestmark = pytest.mark.integration

import json


def _plan_json(blocks: dict) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def _parse(plan_json_text: str):
    from client.services.plan_monitor import parse_plan_triggers
    return parse_plan_triggers(plan_json_text)


class TestParseBasic:
    def test_take_profit_above(self):
        """'反弹至 17.20' → above / 17.2"""
        trs = _parse(_plan_json({"take_profit": [
            {"condition": "股价反弹至 17.20（成本价附近）→ 减仓 50%", "action": "减仓 50%"}]}))
        assert len(trs) == 1
        t = trs[0]
        assert t["type"] == "take_profit" and t["label"] == "止盈"
        assert t["direction"] == "above" and t["price"] == 17.20
        assert "17.20" in t["text"] and t["action"] == "减仓 50%"

    def test_stop_loss_below(self):
        """'跌破 46.00 元' → below / 46.0"""
        trs = _parse(_plan_json({"stop_loss": [
            {"condition": "若股价跌破 46.00 元 → 清仓止损", "action": "清仓止损"}]}))
        assert len(trs) == 1
        t = trs[0]
        assert t["type"] == "stop_loss" and t["label"] == "止损"
        assert t["direction"] == "below" and t["price"] == 46.0

    def test_add_plan(self):
        """加仓块同样解析"""
        trs = _parse(_plan_json({"add_plan": [
            {"type": "跌补", "condition": "回踩 40.50 附近且止跌 → 轻仓 5%", "action": "轻仓 5%"}]}))
        assert len(trs) == 1
        assert trs[0]["type"] == "add_plan" and trs[0]["label"] == "加仓"
        assert trs[0]["direction"] == "below" and trs[0]["price"] == 40.5

    def test_indicator_word_with_price_still_parsed(self):
        """'站稳 EMA12=49.44 且 MACD 金叉' 含指标词但方向词后无直接价…
        规则：EMA=49.44 不视为方向词价格（保守），但 '站稳 49.40' 形式可解析；
        此用例验证含指标词+独立价格（'若股价站稳 49.44 且 MACD 金叉'→ '站稳' 后价格）"""
        trs = _parse(_plan_json({"add_plan": [
            {"condition": "若股价站稳 49.44 且 MACD 金叉 → 加回 5%", "action": "加回 5%"}]}))
        assert len(trs) == 1
        assert trs[0]["direction"] == "above" and trs[0]["price"] == 49.44

    def test_multi_price_takes_direction_word_price(self):
        """多数字文本（'-10%（即 47.75 元）'）优先取方向词后的独立价"""
        trs = _parse(_plan_json({"stop_loss": [
            {"condition": "若股价跌破当前亏损 -10%（即 47.75 元）且无法收回 → 止损", "action": "止损"}]}))
        assert len(trs) == 1
        assert trs[0]["direction"] == "below" and trs[0]["price"] == 47.75


class TestParseStructuredField:
    def test_structured_price_direction_wins(self):
        """LLM 结构化字段（price/direction）优先，跳过文本解析"""
        trs = _parse(_plan_json({"take_profit": [
            {"condition": "股价反弹至成本价附近 → 减仓", "price": 53.05,
             "direction": "above", "action": "减仓"}]}))
        assert len(trs) == 1
        assert trs[0]["price"] == 53.05 and trs[0]["direction"] == "above"

    def test_structured_invalid_falls_back_to_text(self):
        """结构化字段非法（价格越界）→ 回退文本解析"""
        trs = _parse(_plan_json({"stop_loss": [
            {"condition": "跌破 46.00 元 → 清仓", "price": 99999, "direction": "below", "action": "清仓"}]}))
        assert len(trs) == 1
        assert trs[0]["price"] == 46.0


class TestParseSkip:
    def test_no_price(self):
        """无价格（'适时止盈'）→ 跳过"""
        trs = _parse(_plan_json({"take_profit": [
            {"condition": "适时止盈，不追高", "action": "止盈"}]}))
        assert trs == []

    def test_percent_only(self):
        """只含百分比（'跌幅超过 -8%'）→ 跳过（无绝对价格）"""
        trs = _parse(_plan_json({"stop_loss": [
            {"condition": "若跌幅超过 -8% → 止损", "action": "止损"}]}))
        assert trs == []

    def test_indicator_only(self):
        """只含指标（'MACD 金叉后介入'）→ 跳过"""
        trs = _parse(_plan_json({"add_plan": [
            {"condition": "MACD 金叉且放量 → 介入", "action": "介入"}]}))
        assert trs == []

    def test_invalid_json(self):
        assert _parse("{broken json") == []

    def test_empty_plan(self):
        assert _parse("") == []
        assert _parse(json.dumps({})) == []

    def test_absent_blocks(self):
        assert _parse(_plan_json({"take_profit": []})) == []

    def test_out_of_range_price(self):
        """方向词后价格越界 → 跳过"""
        trs = _parse(_plan_json({"take_profit": [
            {"condition": "股价突破 8888.00 元 → 减仓", "action": "减仓"}]}))
        assert trs == []

    def test_高价股触发条件不被过滤(self):
        """回归（55-SPEC 实测）：MAX_PRICE 原为 1000 → 贵州茅台（约 1500 元）的
        "跌破 1500 止损"被判为不合理数字而丢弃，价格触发监控对高价股实际是哑的。"""
        from client.services.plan_monitor import MAX_PRICE

        assert MAX_PRICE >= 3000, "A 股历史最高价约 2600 元，上限过低会吞掉高价股条件"
        trs = _parse(_plan_json({"stop_loss": [{"condition": "跌破 1500", "action": "清仓"}]}))
        assert len(trs) == 1
        assert trs[0]["price"] == 1500.0 and trs[0]["direction"] == "below"

    def test_含糊措辞不强解(self):
        """实测真实计划常用措辞：能解析的必须解析（否则监控与复盘都瞎）"""
        trs = _parse(_plan_json({
            "take_profit": [{"condition": "反抽至31.5-32.5", "action": "清仓"}],
            "stop_loss": [{"condition": "低开破30.3(跌停价下方)", "action": "市价清仓"}],
        }))
        got = {(t["direction"], t["price"]) for t in trs}
        assert ("above", 31.5) in got, "「反抽至」应识别为 above"
        assert ("below", 30.3) in got, "「低开破」应识别为 below"


# ── 已确认版本的盘中提醒 ──
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import Mock

from client.services.plan_monitor import PlanTriggerMonitor

CODE = "600000.SH"
NOW = datetime(2026, 11, 13, 10)
BEIJING = timezone(timedelta(hours=8))


def test_异排序规则仍按版本和股票双重匹配(monkeypatch: pytest.MonkeyPatch) -> None:
    """在同一隔离连接重现新旧表的排序规则冲突，错股和旧计划不能取得版本正文。"""
    from db_config import get_connection
    from client.services import plan_monitor
    from client.services.db_pool import rows_as_dicts

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        assert cur.fetchone()[0].lower() == "qtrader_test"
        cur.execute(
            "CREATE TEMPORARY TABLE trade_plan (stock_code VARCHAR(20), stock_name VARCHAR(32),"
            " plan_date DATE, volume INT, plan_version_id BIGINT, status VARCHAR(20), expires_at DATETIME)"
            " DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
        )
        cur.execute(
            "CREATE TEMPORARY TABLE trade_plan_version (id BIGINT PRIMARY KEY, stock_code VARCHAR(20),"
            " confirmed_at DATETIME, effective_until DATETIME, body JSON)"
            " DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
        )
        cur.executemany(
            "INSERT INTO trade_plan(stock_code,plan_version_id,status,expires_at) VALUES(%s,%s,'active',%s)",
            [(CODE, 7, NOW.replace(hour=15)), ("000001.SZ", 7, NOW.replace(hour=15)),
             ("600001.SH", None, NOW.replace(hour=15)), ("600002.SH", 8, NOW)],
        )
        cur.execute("INSERT INTO trade_plan_version(id,stock_code,body) VALUES(7,%s,%s)",
                    (CODE, json.dumps({"plan_json": {"conditions_version": 1}})))

        def query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
            """在临时表所属连接执行实际监控 SQL。"""
            cur.execute(sql, params)
            return rows_as_dicts(cur)

        monkeypatch.setattr(plan_monitor, "ensure_plan_schema", lambda: None)
        monkeypatch.setattr(plan_monitor, "execute_query", query)
        plans = PlanTriggerMonitor()._plans(NOW)

    assert {p["stock_code"]: p["plan_json"] for p in plans} == {
        CODE: {"conditions_version": 1}, "000001.SZ": None, "600001.SH": None,
    }


@pytest.fixture
def monitor_case(monkeypatch: pytest.MonkeyPatch) -> tuple[PlanTriggerMonitor, dict[str, Any], Mock, Mock]:
    state = {"now": NOW, "holdings": {CODE: 100}, "version": 7, "quote": {}, "calendar": True}
    state["plan"] = {"stock_code": CODE, "stock_name": "浦发银行", "plan_date": NOW.date(),
                     "confirmed_at": NOW - timedelta(hours=1), "effective_until": NOW.replace(hour=15),
                     "volume": 100, "plan_json": _plan_json({"conditions_version": 1, "take_profit": [
                         {"condition_id": "take_profit-1", "kind": "price_threshold",
                          "direction": "at_or_above", "price": "12.00", "condition": "价格达到 12.00",
                          "action": "减仓"}], "stop_loss": [{"condition_id": "stop_loss-1",
                          "kind": "manual_check", "condition": "收盘跌破 8 元且放量", "action": "复核"}],
                         "add_plan": []})}
    monkeypatch.setattr("client.services.plan_monitor.plan_now", lambda: state["now"])
    monkeypatch.setattr("client.services.plan_monitor._calendar_status",
                        lambda now: "trading" if state["calendar"] else "calendar_unavailable")
    monkeypatch.setattr(PlanTriggerMonitor, "_plans", lambda self, now: [
        dict(state["plan"], plan_version_id=state["version"])])
    source = Mock()
    source.get_position_volumes.side_effect = lambda: state["holdings"]
    source.get_realtime_quotes.side_effect = lambda codes: {CODE: state["quote"]}
    monkeypatch.setattr("client.services.plan_monitor.DataSourceManager", lambda: Mock(get_active=lambda: source))
    monkeypatch.setattr("client.services.plan_monitor.reconcile_plan_status", Mock())
    monitor = PlanTriggerMonitor()
    persisted, broadcast = Mock(return_value=True), Mock()
    monkeypatch.setattr(monitor, "_persist", persisted)
    monkeypatch.setattr(monitor, "_broadcast", broadcast)
    return monitor, state, persisted, broadcast


def _tick(state: dict[str, Any], second: int, *, price: str = "12.000", lag: int = 0,
          now: datetime = NOW, source: str = "qmt_shared", code: str = CODE) -> None:
    state["now"] = now + timedelta(seconds=second)
    stamp = state["now"] - timedelta(seconds=lag)
    state["quote"] = {"code": code, "source": source, "last_price": price,
                      "as_of": stamp.replace(tzinfo=BEIJING).isoformat()}


def test_首笔已命中_重复快照不累计_两笔新报价才落库和推送(
    monitor_case: tuple[PlanTriggerMonitor, dict[str, Any], Mock, Mock],
) -> None:
    monitor, state, persist, broadcast = monitor_case
    _tick(state, 0)
    assert monitor.check() == []
    _tick(state, 5, lag=5)
    assert monitor.check() == []
    _tick(state, 8, price="12.010")
    alerts = monitor.check()
    assert len(alerts) == 1 and alerts[0]["alert_id"] == "20261113:7:take_profit-1"
    assert [item["price"] for item in alerts[0]["quote_evidence"]] == ["12.000", "12.010"]
    _tick(state, 10)
    assert monitor.check() == []
    persist.assert_called_once()
    broadcast.assert_called_once_with(alerts[0])


@pytest.mark.parametrize("reason", ["stale", "future", "no_data", "reverse", "no_holdings",
                                    "holding_changed", "outside", "wrong_code", "wrong_source"])
def test_异常或回到阈值外会清掉待确认的首笔(
    monitor_case: tuple[PlanTriggerMonitor, dict[str, Any], Mock, Mock], reason: str,
) -> None:
    monitor, state, persist, broadcast = monitor_case
    _tick(state, 0)
    assert monitor.check() == []
    _tick(state, 10)
    if reason == "stale":
        _tick(state, 10, lag=31)
    elif reason == "future":
        _tick(state, 10, lag=-1)
    elif reason == "no_data":
        state["quote"] = {}
    elif reason == "reverse":
        _tick(state, 10, lag=11)
    elif reason == "no_holdings":
        state["holdings"] = None
    elif reason == "holding_changed":
        state["holdings"] = {CODE: 200}
    elif reason == "outside":
        _tick(state, 10, price="11.99")
    elif reason == "wrong_code":
        _tick(state, 10, code="000001.SZ")
    else:
        _tick(state, 10, source="unverified")
    assert monitor.check() == []
    state["holdings"] = {CODE: 100}
    _tick(state, 12)
    assert monitor.check() == []
    persist.assert_not_called()
    broadcast.assert_not_called()


@pytest.mark.parametrize("boundary", ["午休", "换版本", "确认前", "收盘", "旧计划", "没有可信日历"])
def test_时段和版本边界不共享两笔行情(
    monitor_case: tuple[PlanTriggerMonitor, dict[str, Any], Mock, Mock], boundary: str,
) -> None:
    monitor, state, persist, _ = monitor_case
    if boundary == "午休":
        _tick(state, 0, now=NOW.replace(hour=11, minute=29, second=55))
        assert monitor.check() == []
        _tick(state, 0, now=NOW.replace(hour=13))
    else:
        if boundary == "确认前":
            state["plan"]["confirmed_at"] = NOW + timedelta(seconds=1)
        if boundary == "旧计划":
            state["plan"]["plan_json"] = _plan_json({"take_profit": [{"condition": "达到 12"}]})
        _tick(state, 0)
        assert monitor.check() == []
        _tick(state, 5)
        if boundary == "换版本":
            state["version"] += 1
        if boundary == "收盘":
            _tick(state, 0, now=NOW.replace(hour=15))
        if boundary == "没有可信日历":
            state["calendar"] = False
    assert monitor.check(force_trading=True) == []
    persist.assert_not_called()


def test_未写入提醒不能推送(
    monitor_case: tuple[PlanTriggerMonitor, dict[str, Any], Mock, Mock],
) -> None:
    monitor, state, persist, broadcast = monitor_case
    persist.return_value = False
    _tick(state, 0)
    monitor.check()
    _tick(state, 5)
    assert monitor.check() == []
    persist.assert_called_once()
    broadcast.assert_not_called()
