"""indexer 契约测试（spec 89 §2.7）

**打通全链路**：`kb_document 正文 → chunk_text → FakeEmbedding → MySQLVectorStore`
→ `kb_chunk`（打真实测试库），并验证 `kb_index_run` 的状态机与增量跳过。

不依赖 torch / Docker / 外网：embedding 一律注入 `FakeEmbedding`。
"""
from __future__ import annotations

import json
import uuid
from hashlib import sha256
from typing import Any

import pytest

pytestmark = pytest.mark.unit

from client.services.rag import indexer as idx
from client.services.rag.embedding import EmbeddingUnavailable, FakeEmbedding
from client.services.rag.vector_store import MySQLVectorStore
from client.infra import execution_evidence as evidence
from client.services import execution_evidence_storage as storage

BODY = ("公司发布2026年半年度报告，报告期内实现营业收入同比增长，归母净利润同比提升，"
        "业绩符合我们此前预期。分产品看，高端产品收入占比提升。") * 12


class TestIndexAll:
    @pytest.fixture()
    def docs(self):
        """造 2 篇文档，用完清理（含 kb_chunk 与 kb_index_run）"""
        from client.services.local_db import get_db

        db = get_db("live")
        tag = uuid.uuid4().hex
        ids: list[int] = []
        for i in range(2):
            ids.append(db.execute_insert(
                "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
                "published_at, content_hash, char_len) "
                "VALUES ('report', %s, %s, %s, %s, %s, %s, %s)",
                (f"{tag}-{i}", "600519.SH", f"研报标题{i}", BODY + f"第{i}篇",
                 "2026-08-28", f"{tag}{i}", len(BODY) + 3)))
        before_run = db.execute("SELECT COALESCE(MAX(id), 0) AS m FROM kb_index_run")[0]["m"]
        yield db, ids, tag
        for doc_id in ids:
            db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
            db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_index_run WHERE id > %s", (before_run,))

    def _store(self, db):
        return MySQLVectorStore(db)

    def test_end_to_end_writes_chunks_and_run(self, docs):
        db, ids, _ = docs
        stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                              source_types=["report"], limit=2)
        assert stats["status"] == "finished"
        assert stats["docs"] == 2
        assert stats["chunks"] > 0
        assert stats["embedded"] == stats["chunks"]
        assert stats["run_id"] > 0

        rows = db.execute(
            "SELECT COUNT(*) AS n, COUNT(embedding) AS e, MAX(embedding_dim) AS dim "
            "FROM kb_chunk WHERE doc_id IN (%s, %s)", (ids[0], ids[1]))[0]
        assert int(rows["n"]) > 0
        assert int(rows["e"]) == int(rows["n"]), "每条 chunk 都必须有向量"
        assert int(rows["dim"]) == FakeEmbedding.dim

        run = db.execute("SELECT status, finished_at, docs, chunks FROM kb_index_run "
                         "WHERE id = %s", (stats["run_id"],))[0]
        assert run["status"] == "finished" and run["finished_at"] is not None
        assert int(run["docs"]) == 2

    def test_breadcrumb_prefix_is_document_title(self, docs):
        db, ids, _ = docs
        idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db), limit=2)
        rows = db.execute("SELECT breadcrumb FROM kb_chunk WHERE doc_id = %s", (ids[0],))
        assert rows
        assert all((r["breadcrumb"] or "").startswith("研报标题0") for r in rows)

    def test_second_run_is_incremental(self, docs):
        db, _, _ = docs
        first = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db), limit=2)
        second = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db), limit=2)
        assert first["docs"] == 2 and first["skipped"] == 0
        assert second["docs"] == 0 and second["skipped"] == 2
        assert second["status"] == "finished"

    def test_chunks_are_retrievable_by_exact_text(self, docs):
        """拿**库里真实存的某一篇 chunk 正文**去查，余弦应≈1（顺带验证 BLOB 往返）

        注意 `FakeEmbedding` 是**哈希**不是语义向量：只有逐字相同才余弦≈1，
        所以查询串必须取自实际 chunk，不能用原文档（原文档会被切成多片）。
        """
        db, ids, _ = docs
        idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db), limit=2)
        target = db.execute("SELECT id, doc_id, text FROM kb_chunk WHERE doc_id = %s "
                            "ORDER BY seq LIMIT 1", (ids[0],))[0]

        hits = self._store(db).search(FakeEmbedding().embed([target["text"]])[0], top_k=3,
                                      filters={"source_type": "report"})
        assert hits
        assert hits[0].chunk_id == int(target["id"])
        assert hits[0].score > 0.99, "同一文本的余弦应≈1"
        assert hits[0].source["title"] == "研报标题0"

    def test_source_type_filter_respected(self, docs):
        db, _, _ = docs
        stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                              source_types=["news"], limit=2)
        assert stats["docs"] == 0 and stats["skipped"] == 0

    def test_since_filter_excludes_older(self, docs):
        db, _, _ = docs
        stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                              since="2099-01-01", limit=2)
        assert stats["docs"] == 0
        assert stats["skipped"] == 0

    def test_since_keeps_documents_with_null_date(self, docs):
        """**有意行为**：`published_at IS NULL` 的文档不会被 `since` 排除

        宁可多索引也不要静默漏掉「日期未知」的文档；这一条写进 indexer 的 docstring。
        """
        db, _, tag = docs
        null_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "published_at, content_hash, char_len) "
            "VALUES ('report', %s, '600519.SH', '无日期', %s, NULL, %s, %s)",
            (f"{tag}-null", BODY, f"{tag}null", len(BODY)))
        try:
            stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                                  since="2099-01-01", limit=2)
            assert stats["docs"] == 1
        finally:
            db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (null_id,))
            db.execute_update("DELETE FROM kb_document WHERE id = %s", (null_id,))

    def test_embedding_failure_marks_run_failed(self, docs):
        db, _, _ = docs

        class Boom:
            name = "boom"
            dim = 8

            def embed(self, texts):
                raise EmbeddingUnavailable("端点 500")

        stats = idx.index_all(db=db, provider=Boom(), store=self._store(db), limit=2)
        assert stats["status"] == "failed"
        run = db.execute("SELECT status, note FROM kb_index_run WHERE id = %s",
                         (stats["run_id"],))[0]
        assert run["status"] == "failed"
        assert "EmbeddingUnavailable" in (run["note"] or "")

    def test_cancel_event_stops_early(self, docs):
        db, _, _ = docs

        class Cancelled:
            def is_set(self):
                return True

        stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                              limit=2, cancel_event=Cancelled())
        assert stats["docs"] == 0
        assert stats["status"] == "finished"

    def test_empty_document_text_is_skipped(self, docs):
        db, _, tag = docs
        empty_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "content_hash, char_len) VALUES ('report', %s, %s, %s, %s, %s, 0)",
            (f"{tag}-empty", "600519.SH", "空正文", "   ", f"{tag}empty"))
        try:
            stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                                  limit=3)
            assert stats["skipped"] >= 1
        finally:
            db.execute_update("DELETE FROM kb_document WHERE id = %s", (empty_id,))

    def test_committed_prefix_is_reused_and_older_snapshot_survives_document_update(self, docs: Any) -> None:
        """部分写入后续跑缺片，文档更新后仍可读取当时的快照、偏移和写入 ID。"""
        db, ids, _ = docs
        doc_id = ids[0]
        initial_text = db.execute("SELECT text FROM kb_document WHERE id=%s", (doc_id,))[0]["text"]
        version = sha256(initial_text.encode()).hexdigest()
        traces = [uuid.uuid4().hex for _ in range(3)]
        principal = evidence.default_principal()
        original_store = self._store(db)

        class PartialWrite(MySQLVectorStore):
            def upsert(self, doc_id: int, chunks: Any, vectors: Any, **kwargs: Any) -> int:
                if chunks[0].seq > 0:
                    raise RuntimeError("测试中第二次写入中断")
                return super().upsert(doc_id, chunks, vectors, **kwargs)

        class RecordingEmbedding(FakeEmbedding):
            def __init__(self) -> None:
                self.requests: list[str] = []

            def embed(self, texts: list[str]) -> list[list[float]]:
                self.requests.extend(texts)
                return super().embed(texts)

        def event(identifier: str, event_type: str) -> dict[str, Any]:
            return next(row for row in storage.event_page(principal, identifier, limit=150, after_seq=0)
                        if row["event_type"] == event_type)

        try:
            first = idx.index_all(db=db, provider=RecordingEmbedding(), store=PartialWrite(db),
                                  limit=1, batch=1, trace_id=traces[0])
            assert first["status"] == "failed" and first["embedded"] == 1
            root = storage.read_trace(principal, traces[0])
            assert root["index_run_id"] == first["run_id"] and root["outcome"] == "partial"
            failed = event(traces[0], "rag.index.failed")
            assert failed["data"]["unwritten_chunks"][0] == {"doc_id": doc_id, "sequence": 1}
            first_receipt = event(traces[0], "rag.index.write.receipt")
            [prefix] = json.loads(storage.read_chunk(principal, traces[0], first_receipt["payload_id"], 0)["text"])
            assert prefix["indexed_document_hash"] == version and prefix["seq"] == 0
            remaining_provider = RecordingEmbedding()
            resumed = idx.index_all(db=db, provider=remaining_provider, store=original_store,
                                    limit=1, batch=1, trace_id=traces[1])
            assert resumed["status"] == "finished" and resumed["embedded"] == first["chunks"] - 1
            assert remaining_provider.requests and initial_text[prefix["char_start"]:prefix["char_end"]] not in remaining_provider.requests
            reused = event(traces[1], "rag.index.reused_chunks")
            [old] = json.loads(storage.read_chunk(principal, traces[1], reused["payload_id"], 0)["text"])
            assert old["chunk_id"] == prefix["chunk_id"] and old["index_run_id"] == first["run_id"]
            manifest = event(traces[1], "rag.index.availability")
            assert manifest["data"]["complete_documents"] == 1
            changed = initial_text.replace("高端产品", "新型产品")
            changed_hash = sha256(changed.encode()).hexdigest()
            db.execute_update("UPDATE kb_document SET text=%s,content_hash=%s WHERE id=%s", (changed, changed_hash, doc_id))
            updated = idx.index_all(db=db, provider=RecordingEmbedding(), store=original_store,
                                    limit=1, batch=1, trace_id=traces[2])
            assert updated["status"] == "finished" and updated["skipped"] == 0
            early = event(traces[0], "rag.index.document")
            late = event(traces[2], "rag.index.document")
            assert early["data"]["document_hash"] == version and late["data"]["document_hash"] == changed_hash
            snapshot = storage.read_chunk(principal, traces[0], early["payload_id"], 0)
            assert json.loads(snapshot["text"])["text"] == initial_text
            rows = db.execute("SELECT seq, text, char_start, char_end, indexed_document_hash FROM kb_chunk "
                              "WHERE doc_id=%s ORDER BY seq", (doc_id,))
            assert {row["indexed_document_hash"] for row in rows} == {changed_hash}
            assert all(row["text"] == changed[row["char_start"]:row["char_end"]] for row in rows)
        finally:
            for identifier in traces:
                db.execute_update("DELETE FROM agent_trace_run WHERE trace_id=%s", (identifier,))

    def test_record_failure_after_write_keeps_actual_count(self, docs: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """写库提交后证据失败，保留真实切片计数并停止剩余写入。"""
        db, ids, _ = docs
        original = storage.write_event
        identifier = uuid.uuid4().hex

        def interrupt(*args: Any, **kwargs: Any) -> storage.Receipt:
            if len(args) >= 3 and args[2] == "rag.index.write.receipt":
                raise OSError("模拟归档写入中断")
            return original(*args, **kwargs)

        monkeypatch.setattr(storage, "write_event", interrupt)
        try:
            stats = idx.index_all(db=db, provider=FakeEmbedding(), store=self._store(db),
                                  limit=1, batch=1, trace_id=identifier)
            assert stats["status"] == "failed" and stats["error_code"] == evidence.PERSIST_FAILURE
            assert stats["embedded"] == 1
            assert len(db.execute("SELECT id FROM kb_chunk WHERE doc_id=%s", (ids[0],))) == 1
            row = db.execute("SELECT status, embedded, note FROM kb_index_run WHERE id=%s", (stats["run_id"],))[0]
            assert row["status"] == "failed" and row["embedded"] == 1 and row["note"] == evidence.PERSIST_FAILURE
            principal = evidence.default_principal()
            root = storage.read_trace(principal, identifier)
            assert root["outcome"] == "partial" and root["evidence_state"] == "failed"
            interrupted = next(row for row in storage.event_page(principal, identifier, limit=100, after_seq=0)
                               if row["event_type"] == "rag.index.interrupted")
            assert interrupted["data"]["unwritten_chunks"][0]["sequence"] == 1
        finally:
            db.execute_update("DELETE FROM agent_trace_run WHERE trace_id=%s", (identifier,))


class TestEmbeddingRetry:
    """L3 真机实测教训：一次瞬时 SSL 握手超时曾让整轮索引 failed —— 必须重试"""

    @pytest.fixture()
    def doc(self):
        from client.services.local_db import get_db

        db = get_db("live")
        tag = uuid.uuid4().hex
        doc_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "content_hash, char_len) VALUES ('report', %s, '600519.SH', '重试测试', %s, %s, %s)",
            (tag, BODY, tag, len(BODY)))
        yield db, doc_id
        db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))

    def test_transient_failures_are_retried(self, doc, monkeypatch):
        db, _ = doc
        monkeypatch.setattr(idx.time, "sleep", lambda *_: None)   # 别真等退避

        class Flaky:
            name = "flaky"
            dim = FakeEmbedding.dim

            def __init__(self):
                self.calls = 0

            def embed(self, texts):
                self.calls += 1
                if self.calls < 3:
                    raise EmbeddingUnavailable("ConnectTimeout: handshake timed out")
                return FakeEmbedding().embed(texts)

        provider = Flaky()
        stats = idx.index_all(db=db, provider=provider, store=MySQLVectorStore(db))
        assert stats["status"] == "finished", "瞬时失败重试后应成功"
        assert stats["embedded"] > 0
        assert provider.calls >= 3

    def test_persistent_failure_still_marks_run_failed(self, doc, monkeypatch):
        db, _ = doc
        monkeypatch.setattr(idx.time, "sleep", lambda *_: None)

        class Dead:
            name = "dead"
            dim = 8

            def embed(self, texts):
                raise EmbeddingUnavailable("端点 500")

        stats = idx.index_all(db=db, provider=Dead(), store=MySQLVectorStore(db), retries=2)
        assert stats["status"] == "failed"

    def test_failed_run_can_resume_incrementally(self, doc, monkeypatch):
        """失败后重跑必须**接着干**：已索引的文档不再重复嵌入

        构造方式（确定性优先）：先只放 doc1 并成功索引 → 再插 doc2 且让 provider
        必然失败（整轮 `failed`）→ 最后用正常 provider 重跑，断言 doc1 被 `skipped`。
        """
        db, doc1 = doc
        monkeypatch.setattr(idx.time, "sleep", lambda *_: None)
        store = MySQLVectorStore(db)

        # ① doc1 先成功索引
        ok1 = idx.index_all(db=db, provider=FakeEmbedding(), store=store)
        assert ok1["status"] == "finished" and ok1["docs"] >= 1

        # ② 加 doc2，并用必然失败的 provider 跑一轮
        tag = uuid.uuid4().hex
        doc2 = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "content_hash, char_len) VALUES ('report', %s, '000001.SZ', '第二篇', %s, %s, %s)",
            (tag, BODY + "第二篇", tag, len(BODY) + 3))

        class Dead:
            name = "dead"
            dim = 8

            def embed(self, texts):
                raise EmbeddingUnavailable("boom")

        try:
            bad = idx.index_all(db=db, provider=Dead(), store=store, retries=1)
            assert bad["status"] == "failed"

            # ③ 重跑：doc1 应被跳过，doc2 被补上
            again = idx.index_all(db=db, provider=FakeEmbedding(), store=store)
            assert again["status"] == "finished"
            assert again["skipped"] >= 1, "已索引文档必须被跳过（增量续跑）"
            assert again["docs"] >= 1, "doc2 应在本轮被索引"
        finally:
            db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc2,))
            db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc2,))


class TestHelpers:
    def test_ensure_kb_fts_true(self):
        from client.services.local_db import get_db

        assert idx._ensure_kb_fts(get_db("live")) is True

    def test_stats_and_last_run_shapes(self):
        from client.services.local_db import get_db

        db = get_db("live")
        st = idx.stats(db)
        assert {"docs", "chunks", "embedded", "last_run"} <= set(st)
        assert isinstance(st["docs"], int) and isinstance(st["chunks"], int)
        lr = idx.last_run(db)
        assert lr is None or {"run_id", "status", "started_at"} <= set(lr)

    def test_pending_count_is_int(self):
        from client.services.local_db import get_db

        assert isinstance(idx.pending_count(), int)
