"""普通对话在真实派发边界的主体隔离、次数和并发金额预算。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any
from uuid import uuid4

from flask import Blueprint, Flask, jsonify
import pytest
import httpx
from werkzeug.security import generate_password_hash

from client.app import chat_access
from client.services import chat_limits
from client.services.local_db import get_db


def test_concurrent_analysis_preserves_each_tasks_final_review() -> None:
    """第一项的研究读取和重试不能花掉另一项正文与末审的额度。"""
    limits = chat_limits.ChatLimits("user", uuid4().hex, {"model_attempts": 4})
    with limits.analysis_task(1):
        with limits.analysis_task(2):
            assert not limits.research_available()
            with pytest.raises(chat_limits.ChatLimitError):
                limits.reserve(uuid4().hex, {})
            for phase in ("analysis_answer", "analysis_audit"):
                with limits.model_phase(phase):
                    limits.reserve(uuid4().hex, {})
        for phase in ("analysis_answer", "analysis_audit"):
            with limits.model_phase(phase):
                limits.reserve(uuid4().hex, {})
    assert limits.remaining == 0


def test_professional_review_reserves_a_new_answer_and_audit_after_a_draft() -> None:
    """草稿发现分歧后，专业节点和重新综合都不能抢占独立末审的额度。"""
    limits = chat_limits.ChatLimits("user", uuid4().hex, {"model_attempts": 4})
    with limits.analysis_task(1):
        with limits.model_phase("analysis_answer"):
            limits.reserve(uuid4().hex, {})
        assert not limits.research_available(reserve_completion=True, extra_requests=2)
        assert limits.research_available(reserve_completion=True, extra_requests=1)
        with limits.model_phase("analysis_specialist"):
            limits.reserve(uuid4().hex, {})
            with pytest.raises(chat_limits.ChatLimitError, match="预留"):
                limits.reserve(uuid4().hex, {})
        for phase in ("analysis_answer", "analysis_audit"):
            with limits.model_phase(phase):
                limits.reserve(uuid4().hex, {})
        assert limits.remaining == 0


def test_two_concurrent_attempts_cannot_spend_last_reservation_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    principal, trace = uuid4().hex, uuid4().hex
    monkeypatch.setattr(chat_limits, "load_pricing", lambda: {"pricing": {"fixture": {
        "currency": "CNY", "kind": "uniform", "uniform": {"cache_miss": 10, "output": 20}}}})
    monkeypatch.setattr(chat_limits, "estimate_cost_detail", lambda *a, **k: {
        "status": "ok", "input_per_1k": .01, "output_per_1k": .02, "cache_hit_per_1k": None})
    cfg = {"daily_cny": .015, "billing_context_tokens": {"fixture": 1000}, "max_output_tokens": 100}
    body = {"model": "fixture", "messages": [], "max_tokens": 100}

    def reserve(_: int) -> chat_limits.BudgetCharge | None:
        try:
            return chat_limits.ChatLimits(principal, trace, cfg).reserve(uuid4().hex, body)
        except chat_limits.ChatLimitError:
            return None

    try:
        with ThreadPoolExecutor(2) as workers:
            accepted = [charge for charge in workers.map(reserve, range(2)) if charge]
        assert len(accepted) == 1
        [charge] = accepted
        charge.settle({})
        assert reserve(2) is None
        charge.settle({"prompt_tokens": 100, "completion_tokens": 50})
        charge.settle({"prompt_tokens": 100, "completion_tokens": 50})
        [day] = get_db().execute("SELECT committed FROM agent_budget_day WHERE principal=%s", (principal,))
        assert day["committed"] == Decimal(".002")
        assert reserve(3) is not None
    finally:
        get_db().execute_tx([(f"DELETE FROM {table} WHERE principal=%s", (principal,))
                             for table in ("agent_budget_attempt", "agent_budget_day")])


def test_transport_round_cap_and_deadline() -> None:
    limits = chat_limits.ChatLimits("user", uuid4().hex, {"model_attempts": 1, "max_output_tokens": 80})
    body = chat_limits.limit_body({"messages": [], "max_tokens": 100}, limits)
    assert body["max_tokens"] == 80
    limits.reserve("first", body)
    with pytest.raises(chat_limits.ChatLimitError, match="次数"):
        limits.reserve("retry", body)
    limits.deadline = 0
    with pytest.raises(chat_limits.ChatLimitError, match="截止"):
        limits.reserve("late", body)


def test_http_dispatch_stops_before_second_send(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.infra import execution_evidence as evidence
    from client.infra.model_evidence import direct_chat_json
    from client.services.execution_evidence_storage import read_trace

    monkeypatch.setattr(chat_limits, "section", lambda name: {"model_attempts": 1, "max_output_tokens": 100})
    received: list[bytes] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "已收到"}, "finish_reason": "stop"}]})

    args = {"body": {"messages": [{"role": "user", "content": "测试"}], "model": "fixture"},
            "headers": {}, "name": "quota-regression"}
    with evidence.execution("chat.web") as run, httpx.Client(transport=httpx.MockTransport(gateway)) as client:
        with direct_chat_json(client, "https://gateway.invalid/chat/completions", **args):
            pass
        with pytest.raises(chat_limits.ChatLimitError, match="次数"), direct_chat_json(
            client, "https://gateway.invalid/chat/completions", **args
        ):
            pytest.fail("超过派发上限的请求不应进入业务解析")
    calls = read_trace(run.principal, run.trace_id)["calls"]
    assert len(received) == calls["model_attempts"] == 1
    assert calls["model_attempts_unconfirmed"] == 0


def test_batched_embedding_reserves_each_input_and_settles_real_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = uuid4().hex
    monkeypatch.setattr(chat_limits, "load_pricing", lambda: {"pricing": {"embed": {
        "currency": "CNY", "kind": "uniform", "uniform": {"cache_miss": 10, "output": 0}}}})
    monkeypatch.setattr(chat_limits, "estimate_cost_detail", lambda *a, **k: {
        "status": "ok", "input_per_1k": .01, "output_per_1k": 0, "cache_hit_per_1k": None})
    limits = chat_limits.ChatLimits(principal, uuid4().hex, {"daily_cny": .015, "billing_context_tokens": {"embed": 1000}})
    try:
        with pytest.raises(chat_limits.ChatLimitError, match="预算不足"):
            limits.reserve(uuid4().hex, {"model": "embed", "input": ["甲", "乙"]}, kind="embedding")
        charge = limits.reserve(uuid4().hex, {"model": "embed", "input": ["甲"]}, kind="embedding")
        assert charge is not None
        charge.settle({"total_tokens": 100})
        [day] = get_db().execute("SELECT committed FROM agent_budget_day WHERE principal=%s", (principal,))
        assert day["committed"] == Decimal(".001")
    finally:
        get_db().execute_tx([(f"DELETE FROM {table} WHERE principal=%s", (principal,))
                             for table in ("agent_budget_attempt", "agent_budget_day")])


def test_retry_is_scoped_to_identity_and_immutable_message() -> None:
    key = uuid4().hex
    who = chat_access.Identity(uuid4().hex, False, False)
    another = chat_access.Identity(uuid4().hex, False, False)
    body = {"message": "查行情"}
    trace = uuid4().hex
    token = chat_access.active.set(who)
    try:
        assert chat_access.claim_turn(key, body, "session-a", trace) is None
        old = chat_access.claim_turn(key, body, "session-b", uuid4().hex)
        assert old and (old["trace_id"], old["session_id"]) == (trace, "session-a")
        with pytest.raises(ValueError, match="不同消息"):
            chat_access.claim_turn(key, {"message": "查账户"}, "session-a", uuid4().hex)
        chat_access.active.set(another)
        assert chat_access.claim_turn(key, body, "other", uuid4().hex) is None
    finally:
        chat_access.active.reset(token)
        get_db().execute_update("DELETE FROM agent_chat_request WHERE request_id=%s AND principal IN (%s,%s)",
                                (key, who.key, another.key))


def test_authenticated_web_users_and_retired_feishu_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QTRADER_TEST_HASH", generate_password_hash("test-password"))
    cfg = {"web_users": {name: {"password_hash_env": "QTRADER_TEST_HASH", "account_read": name == "alice"}
                         for name in ("alice", "bob")}, "feishu_users": {"app/user": {"account_read": True}}}
    monkeypatch.setattr(chat_access, "section", lambda name: cfg)
    app = Flask(__name__)
    chat_access.install(app)
    bp = Blueprint("chat", __name__)

    @bp.post("/api/agent/chat-stream")
    def chat_stream() -> Any:
        who = chat_access.active.get()
        return jsonify({"principal": who.key, "account": who.account, "approval": chat_access.approval_session("same")})

    app.register_blueprint(bp)
    client = app.test_client()
    url = "/api/agent/chat-stream"
    assert client.post(url, json={}).status_code == 401
    alice, bob = [client.post(url, json={}, auth=(name, "test-password")).json for name in ("alice", "bob")]
    assert alice["approval"] != bob["approval"] and alice["account"] and not bob["account"]
    body = {"surface": "feishu", "message": "查询账户", "session_id": ""}
    assert client.post(url, json=body).status_code == 410
    for private in (False, True):
        headers = {"X-QTrader-Feishu": chat_access.sign_feishu(body, "app", "user", private)}
        response = client.post(url, json=body, headers=headers)
        assert response.status_code == 410 and "弃用" in response.json["error"]
        assert client.post(url, json={}, headers=headers).status_code == 410
    assert chat_access.active.get() == chat_access.LOCAL
