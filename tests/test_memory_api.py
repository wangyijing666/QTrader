"""记忆 API 端点测试 — spec 43 §3.6"""
import json
from typing import Any

from flask.testing import FlaskClient
import pytest

from client.infra import execution_evidence as evidence
from client.services import execution_evidence_storage as storage
from client.services.db_pool import execute_write
from client.services.local_db import get_db


@pytest.fixture
def client():
    from client.app.server import create_app

    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")


def test_delete_existing_knowledge(client):
    from client.services.agent_memory import save_knowledge, list_knowledge

    kid = save_knowledge("rule", "不追高")
    r = client.delete(f"/api/local/memory/{kid}")
    assert r.status_code == 200
    assert r.get_json()["data"]["id"] == kid
    assert list_knowledge()["total"] == 0


def test_delete_missing_knowledge_returns_404(client):
    r = client.delete("/api/local/memory/99999999")
    assert r.status_code == 404
    assert r.get_json()["msg"] == "知识不存在"


def test_archive_endpoint_returns_counts(client, monkeypatch):
    monkeypatch.setattr("client.services.agent_memory.archive_sessions",
                        lambda limit=1: 2)
    monkeypatch.setattr("client.services.agent_memory.embed_pending_knowledge",
                        lambda limit=50: 2)
    monkeypatch.setattr("client.services.agent_memory.purge_expired_knowledge",
                        lambda: 1)
    r = client.post("/api/local/memory/archive?limit=3")
    body = r.get_json()
    assert r.status_code == 200
    assert body["data"] == {"archived": 2, "embedded": 2, "purged": 1}


def test_stats_endpoint(client, monkeypatch):
    from client.services import agent_memory

    monkeypatch.setattr(agent_memory, "archive_stats", lambda hours=24: {
        "calls": 3, "sessions": {"archived": 1}, "window_hours": hours})
    body = client.get("/api/local/memory/stats?hours=6").get_json()
    assert body["data"] == {"calls": 3, "sessions": {"archived": 1}, "window_hours": 6}


def test_restore_endpoint(client, monkeypatch):
    from client.services import agent_memory

    monkeypatch.setattr(agent_memory, "restore_knowledge", lambda kid: kid == 7)
    ok = client.post("/api/local/memory/7/restore")
    assert ok.status_code == 200 and ok.get_json()["data"]["id"] == 7
    missing = client.post("/api/local/memory/8/restore")
    assert missing.status_code == 404


def test_archive_endpoint_clamps_limit(client, monkeypatch):
    seen = {}

    def _archive(limit=1):
        seen["limit"] = limit
        return 0

    monkeypatch.setattr("client.services.agent_memory.archive_sessions", _archive)
    client.post("/api/local/memory/archive?limit=999")
    assert seen["limit"] == 10


def test_archive_endpoint_skips_embed_without_new_items(client, monkeypatch):
    calls = []
    monkeypatch.setattr("client.services.agent_memory.archive_sessions",
                        lambda limit=1: 0)
    monkeypatch.setattr("client.services.agent_memory.embed_pending_knowledge",
                        lambda limit=50: calls.append(1) or 0)
    monkeypatch.setattr("client.services.agent_memory.purge_expired_knowledge",
                        lambda: 0)
    body = client.post("/api/local/memory/archive").get_json()
    assert body["data"] == {"archived": 0, "embedded": 0, "purged": 0}
    assert calls == []


def test_memory_evidence_keeps_versions_when_knowledge_is_deleted(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """正常保存、检索和删除后，旧版本的历史证据仍能按 Trace 读取。"""
    from client.services.rag import embedding

    class Provider:
        name = "memory-proof"
        model = "memory-proof"

        def embed(self, texts: list[str]) -> list[list[float]]:
            assert texts in (["仓位规则：单只不超过 20%"], ["仓位规则"])
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedding, "get_embedding_provider", Provider)
    principal = evidence.default_principal()
    traces: list[str] = []
    try:
        saved = client.post("/api/local/memory", json={"kind": "rule", "content": " 仓位规则：单只不超过 20% "})
        traces.append(saved.headers["X-QTrader-Trace-Id"])
        assert saved.status_code == 200
        kid = saved.json["data"]["id"]
        found = client.get("/api/local/memory/search", query_string={"q": "仓位规则"})
        traces.append(found.headers["X-QTrader-Trace-Id"])
        assert [item["id"] for item in found.json["data"]["items"]] == [kid]
        deleted = client.delete(f"/api/local/memory/{kid}")
        traces.append(deleted.headers["X-QTrader-Trace-Id"])
        assert deleted.status_code == 200
        assert not get_db("live").execute("SELECT id FROM agent_knowledge WHERE id=%s", (kid,))

        def payload(trace_id: str, label: str) -> Any:
            """用归档的分块接口读取对应阶段正文。"""
            [event] = [row for row in storage.event_page(principal, trace_id, limit=100, after_seq=0)
                       if row["payload_label"] == label]
            return json.loads(storage.read_chunk(principal, trace_id, event["payload_id"], 0)["text"])

        proposed = payload(traces[0], "proposed_memory")
        inserted = payload(traces[0], "memory_insert_receipt")
        [candidate] = payload(traces[1], "memory_keyword_candidates")
        [ranked] = payload(traces[1], "memory_vector_ranking")
        removed = payload(traces[2], "memory_delete_receipt")
        assert proposed["content"] == " 仓位规则：单只不超过 20% "
        assert inserted["before"] is None and inserted["after"]["memory"]["embedding_dim"] is None
        assert removed["after"] is None and removed["before"]["memory"]["content"] == proposed["content"].strip()
        assert removed["before"]["snapshot_sha256"] == candidate["snapshot_sha256"]
        assert candidate["snapshot_sha256"] != inserted["after"]["snapshot_sha256"]
        assert candidate["memory"]["embedding_model"] == "memory-proof"
        assert ranked["memory_id"] == kid and ranked["cosine_similarity"] == 1.0
    finally:
        for trace_id in traces:
            execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (trace_id,))


def test_failed_capture_reports_committed_memory_without_repeating_write(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """业务写入已提交但证据确认失败时，保留实际回执并停止向量化。"""
    from client.services.rag import embedding

    def no_embedding() -> None:
        pytest.fail("核心证据故障后不应派发向量化")

    monkeypatch.setattr(embedding, "get_embedding_provider", no_embedding)
    original = storage.write_event

    def fail_receipt(*args: Any, **kwargs: Any) -> storage.Receipt:
        if getattr(kwargs.get("payload"), "label", None) == "memory_insert_receipt":
            raise OSError("测试归档输出中断")
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "write_event", fail_receipt)
    response = client.post("/api/local/memory", json={"content": "已提交的规则"})
    trace_id = response.headers["X-QTrader-Trace-Id"]
    try:
        assert response.status_code == 503 and response.json["error_code"] == evidence.PERSIST_FAILURE
        [effect] = response.json["effects"]
        assert effect["operation"] == "memory.save" and effect["effect_status"] == "committed"
        rows = get_db("live").execute("SELECT id, embedding FROM agent_knowledge WHERE content=%s", ("已提交的规则",))
        assert rows == [{"id": effect["memory_id"], "embedding": None}]
        principal = evidence.default_principal()
        root = storage.read_trace(principal, trace_id)
        assert root["evidence_state"] == "failed" and root["outcome"] == "partial"
        terminal = storage.event_page(principal, trace_id, limit=100, after_seq=0)[-1]
        assert terminal["data"]["business_effects"] == [effect]
    finally:
        execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (trace_id,))
