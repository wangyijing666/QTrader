"""kb_api 契约测试（spec 89 §2.7）

三个端点都用 Flask 测试客户端打**真实路由**（L2：进程内 app），
服务层用 monkeypatch 注入假实现 —— 不打网络、不依赖 torch。
"""
from __future__ import annotations

import pytest
from flask.testing import FlaskClient

pytestmark = pytest.mark.unit


@pytest.fixture()
def client():
    from flask import Flask

    from client.app.kb_api import kb_bp

    app = Flask(__name__)
    app.register_blueprint(kb_bp)
    app.config["TESTING"] = True
    return app.test_client()


# ══ /search ══════════════════════════════════════════════════════════

class TestSearchEndpoint:
    def test_empty_query_returns_400(self, client):
        for body in ({}, {"query": ""}, {"query": "   "}, {"query": None}):
            r = client.post("/api/local/kb/search", json=body)
            assert r.status_code == 400, body
            assert r.get_json()["code"] == 400
            assert r.get_json()["msg"] == "query 不能为空"

    def test_normal_returns_contract(self, client, monkeypatch):
        from client.services.rag import retriever

        captured: dict = {}

        def fake_search(query, top_k=5, stock_code="", date_from="", **kw):
            captured.update(query=query, top_k=top_k, stock_code=stock_code,
                            date_from=date_from)
            return {"ok": True, "verdict": "answer",
                    "items": [{"chunk_id": 1, "text": "片段", "score": 0.03,
                               "rerank_score": 0.03, "breadcrumb": "B",
                               "source": {"type": "report", "stock_code": "600519.SH",
                                          "title": "T", "url": "u", "published_at": "2026-08-28"}}],
                    "trace": {"bm25_n": 50, "vector_n": 50, "fused_n": 80, "reranked_n": 1,
                              "provider": "dashscope", "reranker": "dashscope",
                              "bm25_mode": "fulltext", "embedding_degraded": False}}

        monkeypatch.setattr(retriever, "search_research_kb", fake_search)
        r = client.post("/api/local/kb/search",
                        json={"query": "茅台营收", "top_k": 3,
                              "stock_code": "600519.SH", "date_from": "2026-01-01"})
        assert r.status_code == 200
        payload = r.get_json()
        assert payload["code"] == 200
        data = payload["data"]
        assert data["ok"] is True and data["trace"]["reranked_n"] == 1
        assert captured == {"query": "茅台营收", "top_k": 3,
                            "stock_code": "600519.SH", "date_from": "2026-01-01"}

    def test_bad_top_k_falls_back_to_5(self, client, monkeypatch):
        from client.services.rag import retriever

        seen: dict = {}
        monkeypatch.setattr(retriever, "search_research_kb",
                            lambda q, top_k=5, **kw: (seen.update(top_k=top_k)
                                                      or {"ok": True, "verdict": "abstain",
                                                          "items": [], "trace": {}}))
        client.post("/api/local/kb/search", json={"query": "x", "top_k": "abc"})
        assert seen["top_k"] == 5

    def test_abstain_still_200(self, client, monkeypatch):
        """拒答**不是错误**（spec 90 §2.6）：HTTP 200 + `ok=true` + `verdict=abstain`"""
        from client.services.rag import retriever

        monkeypatch.setattr(retriever, "search_research_kb",
                            lambda *a, **k: {"ok": True, "verdict": "abstain",
                                             "items": [], "note": "未找到足够依据，拒绝作答",
                                             "reason": "empty_results", "best_score": None,
                                             "relaxed": True, "trace": {}})
        r = client.post("/api/local/kb/search", json={"query": "无依据的问题"})
        assert r.status_code == 200
        data = r.get_json()["data"]
        assert data["ok"] is True and data["verdict"] == "abstain"
        assert data["items"] == [] and data["note"] == "未找到足够依据，拒绝作答"
        assert data["reason"] == "empty_results" and data["relaxed"] is True

    def test_failure_is_ok_false_not_abstain(self, client, monkeypatch):
        """链路故障与拒答在 API 层必须可区分（前端据此走错误态而非"未找到依据"）"""
        from client.services.rag import retriever

        monkeypatch.setattr(retriever, "search_research_kb",
                            lambda *a, **k: {"ok": False, "error": "embedding 不可用",
                                             "items": [], "trace": {}})
        r = client.post("/api/local/kb/search", json={"query": "茅台营收"})
        assert r.status_code == 200
        data = r.get_json()["data"]
        assert data["ok"] is False and "error" in data and "verdict" not in data


# ══ /reindex ═════════════════════════════════════════════════════════

class TestReindexEndpoint:
    def test_returns_run_id_immediately_without_blocking(self, client, monkeypatch):
        """请求线程必须**立即**返回 run_id，真正的索引在后台线程里跑"""
        import time

        from client.services.rag import indexer

        ran: list[int] = []
        started = []

        def fake_index_all(**kw):
            started.append(kw)
            time.sleep(1.5)                 # 模拟慢索引
            ran.append(kw.get("run_id"))

        monkeypatch.setattr(indexer, "last_run", lambda db=None: None)
        monkeypatch.setattr(indexer, "begin_run", lambda db=None: 4242)
        monkeypatch.setattr(indexer, "index_all", fake_index_all)

        t0 = time.time()
        r = client.post("/api/local/kb/reindex", json={"source_types": ["report"]})
        elapsed = time.time() - t0
        assert r.status_code == 200
        assert r.get_json()["data"]["run_id"] == 4242
        assert elapsed < 1.0, f"请求线程不应等索引跑完（耗时 {elapsed:.2f}s）"

        for _ in range(50):                 # 后台线程应真的被启动了
            if started:
                break
            time.sleep(0.05)
        assert started and started[0]["run_id"] == 4242
        assert started[0]["source_types"] == ["report"]

    def test_conflict_when_already_running(self, client, monkeypatch):
        from client.services.rag import indexer

        monkeypatch.setattr(indexer, "last_run",
                            lambda db=None: {"run_id": 7, "status": "running"})
        monkeypatch.setattr(indexer, "begin_run",
                            lambda db=None: pytest.fail("不该再起一个索引任务"))
        r = client.post("/api/local/kb/reindex", json={})
        assert r.status_code == 409
        assert r.get_json()["data"]["run_id"] == 7

    def test_since_passed_through(self, client, monkeypatch):
        from client.services.rag import indexer

        seen: dict = {}
        monkeypatch.setattr(indexer, "last_run", lambda db=None: None)
        monkeypatch.setattr(indexer, "begin_run", lambda db=None: 1)
        monkeypatch.setattr(indexer, "index_all", lambda **kw: seen.update(kw))
        client.post("/api/local/kb/reindex", json={"since": "2026-08-01"})
        for _ in range(20):
            if seen:
                break
            import time

            time.sleep(0.05)
        assert seen.get("since") == "2026-08-01"
        assert seen.get("source_types") is None

    def test_background_index_has_its_own_run_and_origin(self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """正式索引端点返回业务 ID，独立线程提交可回读的来源与终态。"""
        from threading import Event
        from typing import Any

        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage
        from client.services.local_db import get_db
        from client.services.rag import embedding, indexer

        done = Event()
        original = indexer.index_all

        def observed_job(**kwargs: Any) -> None:
            try:
                original(**kwargs)
            finally:
                done.set()

        monkeypatch.setattr(embedding, "get_embedding_provider", embedding.FakeEmbedding)
        monkeypatch.setattr(indexer, "index_all", observed_job)
        response = client.post("/api/local/kb/reindex", json={"source_types": ["无匹配验收语料"]})
        assert response.status_code == 200
        identifier = response.headers["X-QTrader-Trace-Id"]
        run_id = response.json["data"]["run_id"]
        origin = None
        try:
            assert done.wait(5), "后台运行未在时限内结清"
            principal = evidence.default_principal()
            run = storage.read_trace(principal, identifier)
            origin = run["origin_trace_id"]
            assert run["entrypoint"] == "rag.index" and run["index_run_id"] == run_id
            assert run["status"] == "succeeded" and run["outcome"] == "no_data"
            admission = storage.read_trace(principal, origin)
            assert admission["entrypoint"] == "rag.index.request" and admission["index_run_id"] == run_id
            job = get_db("live").execute("SELECT status FROM kb_index_run WHERE id=%s", (run_id,))
            assert job == [{"status": "finished"}]
        finally:
            db = get_db("live")
            db.execute_update("DELETE FROM agent_trace_run WHERE trace_id IN (%s,%s)", (identifier, origin))
            db.execute_update("DELETE FROM kb_index_run WHERE id=%s", (run_id,))


# ══ /stats ═══════════════════════════════════════════════════════════

class TestStatsEndpoint:
    def test_shape_with_no_run(self, client, monkeypatch):
        from client.services.rag import indexer

        monkeypatch.setattr(indexer, "stats",
                            lambda db=None: {"docs": 0, "chunks": 0, "embedded": 0,
                                             "last_run": None})
        r = client.get("/api/local/kb/stats")
        assert r.status_code == 200
        data = r.get_json()["data"]
        assert set(data) == {"docs", "chunks", "embedded", "last_run"}
        assert data["last_run"] is None

    def test_shape_with_run(self, client, monkeypatch):
        from client.services.rag import indexer

        run = {"run_id": 3, "status": "finished", "started_at": "2026-10-17 12:00:00",
               "finished_at": "2026-10-17 12:01:00", "docs": 10, "chunks": 20,
               "embedded": 20, "skipped": 0, "note": ""}
        monkeypatch.setattr(indexer, "stats",
                            lambda db=None: {"docs": 10, "chunks": 20, "embedded": 20,
                                             "last_run": run})
        data = client.get("/api/local/kb/stats").get_json()["data"]
        assert data["last_run"]["status"] == "finished"
        assert data["last_run"]["run_id"] == 3
