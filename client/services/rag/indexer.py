"""索引服务：`index_all()` 增量索引（spec 89 §2.7）

契约：
- 返回 `{"run_id", "docs", "chunks", "embedded", "skipped", "status"}`
- 同步写 `kb_index_run`：开始 `running`、成功 `finished`、异常 `failed`（`note` 记错因）
- **增量去重**：同模型、同正文版本且完整写入的文档跳过。中断后按序号续写缺失的切片。
- **切分**：每文档调一次 `chunk_text`，`breadcrumb` 前缀传 `kb_document.title`
- `_ensure_kb_fts()`：`ft_kb_chunk` 缺失时补 `ALTER TABLE ... WITH PARSER ngram`，
  结果缓存；异常降级（BM25 路退化为 LIKE，由 retriever 负责）

**效率要点（实测驱动）**：百炼单次请求最多 20 条，**若按文档逐篇调用会多出 10 倍请求**
（12,476 篇 × 2 chunk → 1.2 万次请求，约 90 分钟；攒批后 → 1,250 次请求，约 9 分钟）。
故这里跨文档攒批到 `batch` 条再调一次 `embed`。
"""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from typing import Any, Callable, Sequence
from uuid import uuid4

from client.infra import execution_evidence as observe
from client.services.rag.chunker import DEFAULT_OVERLAP_RATIO, DEFAULT_TARGET, HARD_MAX, Chunk, chunk_text

logger = logging.getLogger(__name__)

DEFAULT_BATCH = 64
DEFAULT_RETRIES = 3
_FTS_READY: bool | None = None       # `_ensure_kb_fts` 结果缓存（进程级）


def _embed_with_retry(provider: Any, texts: list[str], attempts: int = DEFAULT_RETRIES,
                      base_delay: float = 1.0) -> Any:
    """嵌入一批文本，**瞬时失败按指数退避重试**

    实现期实测教训（2026-10-17，L3 真机）：一次
    `EmbeddingUnavailable: ConnectTimeout: The handshake operation timed out`
    就让整轮索引 `status='failed'`，已完成的部分虽保留，但 3 万 chunk 的长任务
    被一次网络抖动打断是不可接受的。故对**网络类瞬时失败**重试（1s/2s/4s 退避）。
    """
    logical_id = uuid4().hex
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            with observe.span("rag_embedding_attempt", "embed_index_batch", logical_request_id=logical_id,
                              attempt_index=i + 1, data={"count": len(texts), "provider": provider.name}):
                return provider.embed(texts)
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 重试耗尽才上抛
            last = e
            if i < attempts - 1:
                delay = base_delay * (2 ** i)
                observe.record("rag.index.embedding.retry", data={
                    "logical_request_id": logical_id, "failed_attempt": i + 1,
                    "delay_seconds": delay, "error_kind": type(e).__name__,
                })
                logger.warning("[RAG] 嵌入批次失败（第 %d/%d 次），%.1fs 后重试: %s",
                               i + 1, attempts, delay, type(e).__name__)
                time.sleep(delay)
    assert last is not None
    raise last


def _ensure_kb_fts(db: Any = None) -> bool:
    """确保 `kb_chunk.ft_kb_chunk`（ngram FULLTEXT）存在；异常一律降级返回 False

    语义与 `client/services/news_storage.py:297` 一致：查
    `information_schema.statistics` → 缺失则 `ALTER TABLE` → 异常吞掉并打 warning。
    """
    global _FTS_READY
    if _FTS_READY is not None:
        return _FTS_READY
    from client.services.local_db import get_db

    db = db or get_db("live")
    try:
        rows = db.execute(
            "SELECT INDEX_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'kb_chunk' "
            "AND INDEX_NAME = 'ft_kb_chunk'")
        if rows:
            _FTS_READY = True
            return True
        db.execute_update("ALTER TABLE kb_chunk ADD FULLTEXT INDEX ft_kb_chunk (text) "
                          "WITH PARSER ngram")
        _FTS_READY = True
        logger.info("[RAG] 已补建 ft_kb_chunk（ngram FULLTEXT）")
        return True
    except Exception as e:  # noqa: BLE001 — 降级而非中断索引
        logger.warning("[RAG] ft_kb_chunk 不可用，BM25 路将退化为 LIKE: %s: %s",
                       type(e).__name__, e)
        _FTS_READY = False
        return False


def begin_run(db: Any = None) -> int:
    """**先**建一条 `kb_index_run(status='running')` 并返回其 id

    给 `POST /api/local/kb/reindex` 用：那个接口要求**请求线程立即返回 `run_id`**，
    而 `index_all` 是在后台线程里跑的，等它返回就拿不到 id 了。所以由调用方先
    `begin_run()` 拿到 id、开线程时把 `run_id` 传回去（见 `index_all` 的 `run_id` 参数）。
    """
    from client.services.local_db import get_db

    return _start_run(db or get_db("live"))


def _start_run(db: Any) -> int:
    return db.execute_insert("INSERT INTO kb_index_run (status) VALUES ('running')")


def _finish_run(db: Any, run_id: int, status: str, stats: dict, note: str = "") -> None:
    db.execute_update(
        "UPDATE kb_index_run SET finished_at = NOW(), status = %s, docs = %s, chunks = %s, "
        "embedded = %s, skipped = %s, note = %s WHERE id = %s",
        (status, stats.get("docs", 0), stats.get("chunks", 0), stats.get("embedded", 0),
         stats.get("skipped", 0), note[:500], run_id))


def _index_coverage(db: Any, model: str, dimension: int) -> dict[int, list[dict[str, Any]]]:
    """一次读取同模型各版本的切片覆盖，旧数据用空版本表示。"""
    rows = db.execute(
        "SELECT doc_id, indexed_document_hash, COUNT(*) AS written, MIN(seq) AS first_sequence, "
        "MAX(seq) AS last_sequence, MIN(document_chunk_count) AS min_expected, "
        "MAX(document_chunk_count) AS expected FROM kb_chunk WHERE embedding IS NOT NULL "
        "AND embedding_model=%s AND embedding_dim=%s GROUP BY doc_id, indexed_document_hash",
        (model, dimension),
    )
    coverage: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        coverage.setdefault(int(row["doc_id"]), []).append(row)
    return coverage


def _complete_version(row: dict[str, Any], version: str) -> bool:
    return (row["indexed_document_hash"] == version and row["first_sequence"] == 0
            and row["expected"] == row["min_expected"] == row["written"] == row["last_sequence"] + 1)


def _indexed_by_sequence(db: Any, doc_id: int, version: str, model: str, dim: int) -> dict[int, dict[str, Any]]:
    rows = db.execute(
        "SELECT id AS chunk_id, seq, char_start, char_end, document_chunk_count, index_run_id, "
        "SHA2(text,256) AS text_sha256 FROM kb_chunk WHERE doc_id=%s AND indexed_document_hash=%s "
        "AND embedding_model=%s AND embedding_dim=%s AND embedding IS NOT NULL ORDER BY seq",
        (doc_id, version, model, dim),
    )
    return {int(row["seq"]): row for row in rows}


@dataclass(frozen=True, slots=True)
class _PendingChunk:
    """待写切片和切片时实际使用的文档快照。"""

    doc_id: int
    chunk: Chunk
    document_payload_id: str | None


@dataclass(slots=True)
class _IndexProgress:
    """用于业务运行状态和证据的实际计数及本轮未完成范围。"""

    stats: dict[str, Any]
    selected: int = 0
    scanned: int = 0
    cancelled: bool = False
    batch_number: int = 0
    pending: dict[tuple[int, int], _PendingChunk] = field(default_factory=dict)
    versions: dict[int, str] = field(default_factory=dict)

    def remaining(self) -> dict[str, Any]:
        """用真实候选序号和未确认写入的切片标识描述剩余工作。"""
        return {"unvisited_documents": self.selected - self.scanned,
                "unwritten_chunks": [{"doc_id": d, "sequence": s} for d, s in self.pending]}


def _document_snapshot(doc: dict[str, Any], version: str) -> str | None:
    """存实际切片输入，采集版本可用时追加受控出处引用。"""
    from client.services import execution_evidence_storage as storage

    run = observe.current_run()
    assert run is not None
    raw_meta = doc.get("meta_json")
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
    provenance = meta.get("capture_source") if isinstance(meta, dict) else None
    content_kind = "unknown"
    source_ref = None
    source_state = "unavailable"
    if isinstance(provenance, dict):
        same_text = provenance.get("document_hash") == version
        trace_id = provenance.get("trace_id")
        payload_id = provenance.get("payload_id")
        if same_text and provenance.get("content_kind") == "report_abstract":
            content_kind = "report_abstract"
        if same_text and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
                             for value in (trace_id, payload_id)):
            try:
                source_state = storage.payload_state(run.principal, trace_id, payload_id, "collected_report_document")
            except Exception as error:
                node = observe.current_span()
                run.reject_capture("rag.index.document.source", node.span_id if node else None, error)
            if source_state == "available":
                source_ref = run.reference_payload(trace_id, payload_id, "collected_document_source")
        elif not same_text:
            source_state = "document_changed"
    if content_kind == "unknown" and doc["source_type"] == "report" and not provenance:
        explicitly_eastmoney = (doc.get("url") or "").startswith(("https://data.eastmoney.com/", "http://data.eastmoney.com/"))
        if explicitly_eastmoney:
            content_kind = "report_abstract"
    return observe.record(
        "rag.index.document", {key: value for key, value in doc.items() if key != "meta_json"},
        label="actual_chunker_document", data={"doc_id": doc["id"], "document_hash": version,
                                                "content_kind": content_kind, "source_state": source_state,
                                                "source_payload_id": source_ref},
    )


def _embed_slice(provider: Any, items: list[_PendingChunk], retries: int, number: int) -> tuple[Any, str | None]:
    """以批次承载实际顺序和向量，重试只在原嵌入规则下发生。"""
    texts = [item.chunk.text for item in items]
    inputs = [{"doc_id": item.doc_id, "sequence": item.chunk.seq, "text": item.chunk.text,
               "document_payload_id": item.document_payload_id} for item in items]
    with observe.span("rag_index_batch", "embedding_batch", inputs=inputs, label="index_embedding_input",
                      data={"batch": number, "provider": provider.name, "model": getattr(provider, "model", None),
                            "dimension": provider.dim}) as stage:
        vectors = _embed_with_retry(provider, texts, retries)
        ref = observe.record("rag.index.embedding.output", vectors, label="index_embedding_output",
                             data={"batch": number, "returned": len(vectors), "requested": len(items)})
        if len(vectors) != len(items) or any(len(vector) != provider.dim for vector in vectors):
            raise ValueError("索引嵌入返回条数或向量维度不符")
        if stage is not None:
            stage.finish(data={"vectors_payload_id": ref})
        return vectors, ref


def _flush_pending(
    work: _IndexProgress, provider: Any, store: Any, model: str, batch: int, concurrency: int, retries: int,
) -> None:
    """按原并发批次嵌入和写库，逐次累计已提交的写入效果。"""
    if not work.pending:
        return
    queued = list(work.pending.values())
    slices = [queued[i:i + batch] for i in range(0, len(queued), batch)]
    numbers = range(work.batch_number + 1, work.batch_number + len(slices) + 1)
    work.batch_number += len(slices)
    started = time.monotonic()
    if concurrency > 1 and len(slices) > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(copy_context().run, _embed_slice, provider, subset, retries, number)
                       for subset, number in zip(slices, numbers)]
            results = [future.result() for future in futures]
    else:
        results = [_embed_slice(provider, subset, retries, number) for subset, number in zip(slices, numbers)]
    count = 0
    for subset, (vectors, payload_id) in zip(slices, results):
        grouped: dict[int, list[tuple[_PendingChunk, Any]]] = {}
        for item, vector in zip(subset, vectors, strict=True):
            grouped.setdefault(item.doc_id, []).append((item, vector))
        for doc_id, group in grouped.items():
            items = [item for item, _ in group]
            with observe.span("rag_index", "write_chunks", inputs={
                "doc_id": doc_id, "document_payload_id": items[0].document_payload_id,
                "vectors_payload_id": payload_id, "sequences": [item.chunk.seq for item in items],
                "indexed_document_hash": items[0].chunk.indexed_document_hash,
                "model": model, "dimension": provider.dim, "store": type(store).__name__,
            }, label="index_write_input") as write:
                try:
                    written = store.upsert(doc_id, [item.chunk for item in items], [vector for _, vector in group],
                                           model=model, dim=provider.dim)
                except observe.EvidenceError as error:
                    confirmed = next((fact["written_count"] for fact in error.effects
                                      if fact["operation"] == "rag.index.write"), 0)
                    if confirmed == len(items):
                        work.stats["embedded"] += confirmed
                        for item in items:
                            del work.pending[(doc_id, item.chunk.seq)]
                    raise
                if written != len(items):
                    raise RuntimeError("向量存储未确认整批写入")
                work.stats["embedded"] += written
                count += written
                for item in items:
                    del work.pending[(doc_id, item.chunk.seq)]
                if write is not None:
                    write.finish(data={"written": written, "effect_status": "committed"})
    elapsed = time.monotonic() - started
    logger.info("[RAG] 嵌入并写入 %d 条（%d 个批次，%.1fs）", count, len(slices), elapsed)


def index_all(source_types: list[str] | None = None, since: str | None = None,
              batch: int = DEFAULT_BATCH, *, db: Any = None, provider: Any = None,
              store: Any = None, limit: int | None = None, run_id: int | None = None,
              retries: int = DEFAULT_RETRIES,
              progress_cb: Callable[[dict], None] | None = None,
              cancel_event: Any = None, trace_id: str | None = None, origin_trace_id: str | None = None) -> dict:
    """把 `kb_document` 里的文档切分 + 向量化 + 写入 `kb_chunk`

    `provider` / `store` 不传则按 `settings.yaml` 构造（测试注入 fake 即可离线跑）。
    `run_id` 由调用方通过 `begin_run()` 预先创建时传入；不传则内部新建。
    `retries` 为**单个嵌入批次**的瞬时失败重试次数（指数退避）；见
    `_embed_with_retry` 的实现期实测教训。

    **失败可续跑**：只复用与当前正文版本、切片范围和向量模型一致的已写切片。

    **`since` 的边界（有意行为）**：`published_at IS NULL` 的文档**不会**被 `since`
    排除 —— 宁可多索引，也不要静默漏掉「日期未知」的文档（漏索引比多索引更难发现）。
    """
    from client.services.local_db import get_db
    from client.services.rag.embedding import get_embedding_provider
    from client.services.rag.vector_store import get_vector_store

    db = db or get_db("live")
    stats = {"docs": 0, "chunks": 0, "embedded": 0, "skipped": 0, "status": "running", "run_id": run_id}
    work = _IndexProgress(stats)
    try:
        with observe.execution("rag.index", trace_id=trace_id, origin_trace_id=origin_trace_id,
                               index_run_id=run_id) as run:
            observe.record("rag.index.request", {
                "source_types": source_types, "since": since, "limit": limit, "batch": batch,
                "retries": retries, "index_run_id": run_id,
            }, label="rag_index_start_input")
            if run_id is None:
                run_id = _start_run(db)
                stats["run_id"] = run_id
                run.link_index_run(run_id)
            if batch < 1:
                raise ValueError("索引批次大小必须为正数")
            provider = provider or get_embedding_provider()
            store = store or get_vector_store()
            model = f"{provider.name}:{getattr(provider, 'model', '') or provider.dim}"
            try:
                docs = _select_documents(db, source_types, since, limit)
                _index_documents(db, docs, provider, store, model, run_id, work, batch, retries, progress_cb, cancel_event)
            except observe.EvidenceError:
                stats["status"] = "failed"
                settled = fail_run(run_id, observe.PERSIST_FAILURE, db=db, stats=stats)
                try:
                    run.record_interruption("rag.index.interrupted", data={
                        **work.remaining(), **stats, "index_run_state": "failed" if settled else "unknown",
                    }, confirmed_work=bool(stats["embedded"]))
                except observe.EvidenceError:
                    # 留给根记录标记无法确认的终止范围，保留原始归档故障。
                    pass
                raise
            except Exception as error:
                _finish_run(db, run_id, "failed", stats, note=type(error).__name__)
                stats["status"] = "failed"
                observe.record("rag.index.failed", data={**work.remaining(), **stats, "error_kind": type(error).__name__})
                run.finish(status="failed", outcome="partial" if stats["embedded"] else "failed",
                           error_code=type(error).__name__)
                logger.warning("[RAG] 索引运行 %s 失败: %s", run_id, type(error).__name__)
                return stats
            _finish_run(db, run_id, "finished", stats, note="cancelled" if work.cancelled else "")
            stats["status"] = "finished"
            observe.record("rag.index.completed", data={**stats, **work.remaining(), "cancelled": work.cancelled})
            if work.cancelled:
                run.finish(status="cancelled", outcome="partial" if stats["embedded"] else "no_data")
            else:
                run.finish(outcome="completed" if work.selected else "no_data")
            logger.info("[RAG] 索引完成 %s", stats)
    except Exception as error:  # noqa: BLE001 — 任务入口负责结束业务运行记录
        code = observe.PERSIST_FAILURE if isinstance(error, observe.EvidenceError) else type(error).__name__
        if stats["status"] == "running":
            stats["status"] = "failed"
            if run_id is not None:
                fail_run(run_id, code, db=db, stats=stats)
        stats["error_code"] = code
        logger.warning("[RAG] 索引运行 %s 中止: %s", run_id, code)
    return stats


def fail_run(run_id: int, note: str, *, db: Any = None, stats: dict[str, Any] | None = None) -> bool:
    """结束一个未能进入正常终态的业务索引运行，保留已完成的计数。"""
    from client.services.local_db import get_db

    try:
        _finish_run(db or get_db("live"), run_id, "failed", stats or {}, note)
        return True
    except Exception as error:
        logger.warning("[RAG] 保存索引运行 %s 的失败状态出错: %s", run_id, type(error).__name__)
        return False


def _select_documents(
    db: Any, source_types: Sequence[str] | None, since: str | None, limit: int | None,
) -> list[dict[str, Any]]:
    where = ["text IS NOT NULL", "CHAR_LENGTH(text) > 0"]
    params: list[Any] = []
    if source_types:
        where.append(f"source_type IN ({', '.join(['%s'] * len(source_types))})")
        params.extend(source_types)
    if since:
        where.append("(published_at IS NULL OR published_at >= %s)")
        params.append(since)
    sql = ("SELECT id, source_type, source_id, stock_code, title, text, url, published_at, content_hash, meta_json "
           f"FROM kb_document WHERE {' AND '.join(where)} ORDER BY id")
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))
    return db.execute(sql, tuple(params))


def _index_documents(
    db: Any, docs: list[dict[str, Any]], provider: Any, store: Any, model: str, run_id: int,
    work: _IndexProgress, batch: int, retries: int, progress_cb: Callable[[dict], None] | None, cancel_event: Any,
) -> None:
    """记录实际切片、被复用的版本及本轮写入后的可检索覆盖。"""
    work.selected = len(docs)
    observe.record("rag.index.candidates", [doc["id"] for doc in docs], label="index_candidate_doc_ids",
                   data={"count": work.selected, "model": model, "dimension": provider.dim,
                         "fulltext_index_ready": _ensure_kb_fts(db)})
    prior = _index_coverage(db, model, provider.dim)
    concurrency = max(1, int(getattr(provider, "concurrency", 1) or 1))
    skips: list[dict[str, Any]] = []
    for pos, doc in enumerate(docs, 1):
        if cancel_event is not None and cancel_event.is_set():
            work.cancelled = True
            break
        doc_id = int(doc["id"])
        version = sha256(doc["text"].encode("utf-8")).hexdigest()
        rows = prior.get(doc_id, [])
        if any(_complete_version(row, version) for row in rows):
            skip_reason = "version_already_indexed"
        elif rows and all(row["indexed_document_hash"] is None for row in rows):
            skip_reason = "legacy_index_version_unavailable"
        else:
            skip_reason = None
        if skip_reason:
            work.stats["skipped"] += 1
            skips.append({"doc_id": doc_id, "document_hash": version, "reason": skip_reason, "coverage": rows})
            if len(skips) == 64:
                observe.record("rag.index.skipped", skips, label="index_skipped_documents")
                skips.clear()
        else:
            _prepare_document(db, doc, version, rows, model, provider.dim, run_id, work)
        work.scanned = pos
        if len(work.pending) >= batch * concurrency:
            _flush_pending(work, provider, store, model, batch, concurrency, retries)
        if progress_cb is not None and (pos % 20 == 0 or pos == len(docs)):
            progress_cb(dict(work.stats, done=pos, total=len(docs)))
    if skips:
        observe.record("rag.index.skipped", skips, label="index_skipped_documents")
    _flush_pending(work, provider, store, model, batch, concurrency, retries)
    current = _index_coverage(db, model, provider.dim) if work.versions else {}
    manifest = []
    for doc_id, version in work.versions.items():
        rows = current.get(doc_id, [])
        manifest.append({"doc_id": doc_id, "document_hash": version,
                         "complete": any(_complete_version(row, version) for row in rows), "coverage": rows})
    manifest_hash = sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    observe.record("rag.index.availability", manifest, label="index_version_manifest", data={
        "index_run_id": run_id, "manifest_sha256": manifest_hash, "store": type(store).__name__,
        "complete_documents": sum(bool(row["complete"]) for row in manifest),
    })


def _prepare_document(
    db: Any, doc: dict[str, Any], version: str, previous: list[dict[str, Any]],
    model: str, dimension: int, run_id: int, work: _IndexProgress,
) -> None:
    """记录切片版本和精确偏移，只提交需要追加或覆盖的切片。"""
    doc_id = int(doc["id"])
    doc_ref = _document_snapshot(doc, version)
    chunks = chunk_text(doc["text"], breadcrumb=doc.get("title") or "")
    observe.record("rag.index.chunks", [asdict(chunk) for chunk in chunks], label="actual_document_chunks", data={
        "doc_id": doc_id, "document_hash": version, "document_payload_id": doc_ref, "chunker": "report_text.v1",
        "target_chars": DEFAULT_TARGET, "overlap_ratio": DEFAULT_OVERLAP_RATIO, "hard_max_chars": HARD_MAX,
        "previous_coverage": previous,
    })
    if not chunks:
        work.stats["skipped"] += 1
        observe.record("rag.index.document.empty", data={"doc_id": doc_id})
        return
    work.stats["docs"] += 1
    work.versions[doc_id] = version
    known = _indexed_by_sequence(db, doc_id, version, model, dimension) if any(
        row["indexed_document_hash"] == version for row in previous
    ) else {}
    reused = []
    for chunk in chunks:
        before = known.get(chunk.seq)
        if (before and before["document_chunk_count"] == len(chunks) and before["char_start"] == chunk.char_start
                and before["char_end"] == chunk.char_end and before["text_sha256"] == sha256(chunk.text.encode()).hexdigest()):
            reused.append(before)
            continue
        scoped = replace(chunk, indexed_document_hash=version, document_chunk_count=len(chunks), index_run_id=run_id)
        work.pending[(doc_id, chunk.seq)] = _PendingChunk(doc_id, scoped, doc_ref)
        work.stats["chunks"] += 1
    if reused:
        observe.record("rag.index.reused_chunks", reused, label="index_reused_chunk_receipts",
                       data={"doc_id": doc_id, "indexed_document_hash": version})


def last_run(db: Any = None) -> dict | None:
    """最近一次索引运行（供 `GET /api/local/kb/stats` 的 `last_run`）"""
    from client.services.local_db import get_db

    db = db or get_db("live")
    rows = db.execute(
        "SELECT id AS run_id, status, started_at, finished_at, docs, chunks, embedded, "
        "skipped, note FROM kb_index_run ORDER BY id DESC LIMIT 1")
    return dict(rows[0]) if rows else None


def stats(db: Any = None) -> dict:
    """`docs` / `chunks` / `embedded` 汇总 + `last_run`"""
    from client.services.local_db import get_db

    db = db or get_db("live")
    doc = db.execute("SELECT COUNT(*) AS n FROM kb_document")[0]
    ch = db.execute("SELECT COUNT(*) AS n, COUNT(embedding) AS e FROM kb_chunk")[0]
    return {"docs": int(doc["n"] or 0), "chunks": int(ch["n"] or 0),
            "embedded": int(ch["e"] or 0), "last_run": last_run(db)}


def pending_count(source_types: Sequence[str] | None = None) -> int:
    """尚未索引的文档数（进度显示用）"""
    from client.services.local_db import get_db

    db = get_db("live")
    where, params = ["d.text IS NOT NULL", "CHAR_LENGTH(d.text) > 0"], []
    if source_types:
        where.append(f"d.source_type IN ({', '.join(['%s'] * len(source_types))})")
        params.extend(source_types)
    row = db.execute(
        "SELECT COUNT(*) AS n FROM kb_document d "
        f"WHERE {' AND '.join(where)} AND NOT EXISTS ("
        "SELECT 1 FROM kb_chunk c WHERE c.doc_id=d.id AND c.embedding IS NOT NULL AND c.embedding_dim IS NOT NULL "
        "GROUP BY c.embedding_model, c.embedding_dim, c.indexed_document_hash HAVING "
        "(c.indexed_document_hash=SHA2(d.text,256) AND MIN(c.seq)=0 "
        "AND MAX(c.seq)+1=COUNT(*) AND MIN(c.document_chunk_count)=COUNT(*) AND MAX(c.document_chunk_count)=COUNT(*)) "
        "OR (c.indexed_document_hash IS NULL AND NOT EXISTS (SELECT 1 FROM kb_chunk named "
        "WHERE named.doc_id=d.id AND named.indexed_document_hash IS NOT NULL)))",
        tuple(params),
    )[0]
    return int(row["n"] or 0)
