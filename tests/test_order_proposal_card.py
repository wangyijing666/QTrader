"""交易告警卡载荷测试 — spec 04 §3.2.1"""
import json
import re

import pytest

from client.app import chat_api


PENDING_RESULT = json.dumps({
    "data": {
        "proposal_id": 12, "status": "pending", "stock_code": "600519.SH",
        "stock_name": "贵州茅台", "side": "buy", "qty": 100, "price": 0,
    },
    "note": "历史 pending 提案仅保留兼容展示",
}, ensure_ascii=False)

ALERT_ORDER_RESULT = json.dumps({
    "data": {
        "alert_type": "order", "status": "alert_only", "stock_code": "600519.SH",
        "stock_name": "贵州茅台", "side": "buy", "qty": 100, "price": 0,
    },
    "note": "当前系统未接入实盘交易，不会提交订单",
}, ensure_ascii=False)

ALERT_CANCEL_RESULT = json.dumps({
    "data": {"alert_type": "cancel", "status": "alert_only", "order_id": "12345"},
    "note": "当前系统未接入实盘交易，不会提交撤单",
}, ensure_ascii=False)


class TestExtractOrderProposal:
    def test_pending_proposal(self):
        p = chat_api._extract_order_proposal(PENDING_RESULT)
        assert p == {
            "alert_type": "order", "proposal_id": 12,
            "stock_code": "600519.SH", "stock_name": "贵州茅台",
            "side": "buy", "qty": 100, "price": 0.0, "status": "pending",
        }

    def test_non_pending_status_returns_none(self):
        text = json.dumps({"data": {"proposal_id": 12, "status": "confirmed"}})
        assert chat_api._extract_order_proposal(text) is None

    def test_alert_only_order(self):
        p = chat_api._extract_order_proposal(ALERT_ORDER_RESULT, "place_order")
        assert p == {
            "alert_type": "order", "stock_code": "600519.SH", "stock_name": "贵州茅台",
            "side": "buy", "qty": 100, "price": 0.0, "status": "alert_only",
        }

    def test_alert_only_cancel(self):
        p = chat_api._extract_order_proposal(ALERT_CANCEL_RESULT, "cancel_order")
        assert p == {
            "alert_type": "cancel", "order_id": "12345", "status": "alert_only",
        }

    def test_missing_proposal_id_returns_none(self):
        """普通成交结果不带 proposal_id，也不应生成交易告警卡"""
        text = json.dumps({"data": {"order_id": "abc", "status": "filled"}})
        assert chat_api._extract_order_proposal(text) is None

    def test_invalid_json_returns_none(self):
        assert chat_api._extract_order_proposal("not json") is None
        assert chat_api._extract_order_proposal("") is None

    def test_error_payload_returns_none(self):
        assert chat_api._extract_order_proposal(json.dumps({"error": "资金不足"})) is None


def _run_supervisor_with(events: list[dict], monkeypatch):
    """让 run_supervisor 回放给定事件，再收集 SSE 输出"""
    async def fake_run(message, on_event=None, **kwargs):
        for e in events:
            on_event(e)
        return {"final_text": "交易告警已生成", "results": [], "requires_confirmation": False}

    monkeypatch.setattr("client.app.supervisor.run_supervisor", fake_run)

    out = "".join(chat_api._generate_supervisor(
        "", {}, "", "买入100股茅台", True))
    return [json.loads(m) for m in re.findall(r"data: (.+)", out)]


@pytest.fixture(autouse=True)
def no_mentions(monkeypatch):
    monkeypatch.setattr("client.services.stock_mention.parse_stock_mentions", lambda m: [])


def test_tool_result_carries_order_proposal(monkeypatch):
    payloads = _run_supervisor_with([{
        "type": "tool_result",
        "data": {"tool": "place_order", "ok": True, "summary": "已生成提案",
                 "result_text": PENDING_RESULT},
    }], monkeypatch)

    card = [p for p in payloads if p.get("order_proposal")]
    assert len(card) == 1
    assert card[0]["order_proposal"]["proposal_id"] == 12
    assert card[0]["order_proposal"]["side"] == "buy"


def test_non_place_order_tool_does_not_carry_proposal(monkeypatch):
    payloads = _run_supervisor_with([{
        "type": "tool_result",
        "data": {"tool": "get_market_quote", "ok": True, "summary": "行情",
                 "result_text": PENDING_RESULT},  # 即使返回体同形也不应弹卡
    }], monkeypatch)

    assert not [p for p in payloads if p.get("order_proposal")]


def test_cancel_order_carries_alert_card(monkeypatch):
    payloads = _run_supervisor_with([{
        "type": "tool_result",
        "data": {"tool": "cancel_order", "ok": True, "summary": "撤单告警",
                 "result_text": ALERT_CANCEL_RESULT},
    }], monkeypatch)

    card = [p for p in payloads if p.get("order_proposal")]
    assert len(card) == 1
    assert card[0]["order_proposal"]["alert_type"] == "cancel"
    assert card[0]["order_proposal"]["order_id"] == "12345"


def test_failed_place_order_does_not_carry_proposal(monkeypatch):
    payloads = _run_supervisor_with([{
        "type": "tool_result",
        "data": {"tool": "place_order", "ok": False, "summary": "资金不足",
                 "result_text": json.dumps({"error": "资金不足"})},
    }], monkeypatch)

    assert not [p for p in payloads if p.get("order_proposal")]
