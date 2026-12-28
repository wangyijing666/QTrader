"""VectorStore：向量存取（spec 89 §2.4.2）

| 实现 | 用途 |
|---|---|
| `MySQLVectorStore`（**默认**） | `filters` 先 SQL 裁剪候选 → `np.frombuffer(blob, float32)` 读向量 → 归一化矩阵乘求余弦 → 降序取 top_k。万条级够用，**不依赖 Docker** |
| `InMemoryVectorStore`（**测试专用**） | 纯 numpy 内存实现，无 IO |
| `MilvusVectorStore` | Phase 10（spec 94）再接，同契约 |

**契约偏差（已回填 spec §2.4.2 的更正）**：spec 原文的
`upsert(chunks, vectors)` **缺 `doc_id`** —— 而 `kb_chunk.doc_id` 是 `NOT NULL`，
不传就写不进去。故实现取 `upsert(doc_id, chunks, vectors, *, model, dim)`。

**不变量**：`upsert` 返回实际写入/更新的行数（`(doc_id, seq)` 唯一 → 重复索引幂等覆盖）；
`search` 返回按 `score` 降序、`score ∈ [-1, 1]`（余弦）；空库返回 `[]` 不抛异常。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Hit:
    """一条检索命中（字段集与 spec §2.4.2 一致；`rerank_score` 为重排后回填）"""

    chunk_id: int
    doc_id: int
    text: str
    score: float
    breadcrumb: str = ""
    source: dict[str, Any] = field(default_factory=dict)
    rerank_score: float = 0.0


@runtime_checkable
class VectorStore(Protocol):
    def upsert(self, doc_id: int, chunks: Sequence[Any], vectors: Sequence[Sequence[float]],
               *, model: str = "", dim: int | None = None) -> int: ...

    def search(self, vector: Sequence[float], top_k: int = 50,
               filters: dict | None = None) -> list[Hit]: ...

    def stats(self) -> dict: ...


# ══ 向量数学（两个实现共用）══════════════════════════════════════════

def _normalize_rows(mat: Any) -> Any:
    import numpy as np

    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0        # 防除零；零向量不该入库，但防御性处理
    return mat / norms


def _normalize_vec(vec: Sequence[float]) -> Any:
    import numpy as np

    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return arr / (norm if norm else 1.0)


# ══ 全库向量矩阵缓存（MySQLVectorStore 专用）══════════════════════════
#
# 为什么需要（2026-10-17 分段实测）：
#   原实现**每次查询**都 `SELECT` 全部 20093 行（embedding 82MB + text/title/url…），
#   一次搜索 **2.91s**，其中 SQL 取数 **2.767s（95%）**、逐行 frombuffer 0.012s、
#   归一化 + 矩阵乘 **0.128s**（矩阵乘本身只要 **5ms**）。
#   瓶颈**全在数据搬运**，而向量是静态的（只在索引时变）→ 按签名缓存后每查询约 0.13s。
#
# 只缓存 `id` 与向量（约 82MB）；top-k 的文本字段回查那一小撮行，避免 2 万行 text 常驻。
#
# ⚠️ **缓存键必须稳定**：最初用 `id(db)` 当键 → `LocalDB` 是短命对象（`get_db()` 每次新建），
# 对象回收后 `id` 会被复用，新对象读到**旧对象的维度**（测试 8 维 vs 语料 1024 维）
# → 维度过滤把所有行剔空 → 检索返回 0 条。2026-10-17 实测就是这么挂掉两个测试的。
# 现在键 = `(数据库名, 查询维度)`：库名跨对象稳定；维度直接取自查询向量，
# 于是「换 provider 后的旧维度数据」会被自动忽略，无需另存维度元数据。
_MATRIX_CACHE: dict[tuple[str, int], tuple[tuple[int, int, str | None], Any, Any]] = {}
_MATRIX_LOCK: Any = None


def _matrix_lock() -> Any:
    global _MATRIX_LOCK
    if _MATRIX_LOCK is None:
        import threading

        _MATRIX_LOCK = threading.Lock()
    return _MATRIX_LOCK


def clear_matrix_cache() -> None:
    """清空向量矩阵缓存（测试用；索引签名变化会自动失效，生产无需手动清）"""
    _MATRIX_CACHE.clear()


# ══ InMemoryVectorStore（测试专用）════════════════════════════════════

class InMemoryVectorStore:
    """纯内存向量库：无 IO，供 pytest 使用"""

    def __init__(self, *, dim: int | None = None) -> None:
        self._dim = dim
        self._rows: list[dict[str, Any]] = []
        self._next_id = 1

    def upsert(self, doc_id: int, chunks: Sequence[Any], vectors: Sequence[Sequence[float]],
               *, model: str = "", dim: int | None = None) -> int:
        if len(chunks) != len(vectors):
            raise ValueError(f"chunks({len(chunks)}) 与 vectors({len(vectors)}) 数量不符")
        if self._dim is None and vectors:
            self._dim = len(vectors[0])
        written = 0
        for chunk, vec in zip(chunks, vectors):
            if self._dim is not None and len(vec) != self._dim:
                raise ValueError(f"维度不符：期望 {self._dim}，实际 {len(vec)}")
            existing = next((r for r in self._rows
                             if r["doc_id"] == doc_id and r["seq"] == chunk.seq), None)
            payload = {
                "doc_id": doc_id, "seq": chunk.seq, "text": chunk.text,
                "breadcrumb": getattr(chunk, "breadcrumb", ""),
                "vector": [float(x) for x in vec], "model": model,
                "source": getattr(chunk, "source", {}) or {},
            }
            if existing is not None:
                existing.update(payload)
            else:
                payload["chunk_id"] = self._next_id
                self._next_id += 1
                self._rows.append(payload)
            written += 1
        return written

    def search(self, vector: Sequence[float], top_k: int = 50,
               filters: dict | None = None) -> list[Hit]:
        import numpy as np

        if not self._rows:
            return []
        q = _normalize_vec(vector)
        rows = self._filtered(filters)
        if not rows:
            return []
        mat = _normalize_rows(np.asarray([r["vector"] for r in rows], dtype=np.float32))
        scores = mat @ q
        order = np.argsort(-scores)[:max(1, int(top_k))]
        return [Hit(chunk_id=rows[i]["chunk_id"], doc_id=rows[i]["doc_id"],
                    text=rows[i]["text"], score=float(scores[i]),
                    breadcrumb=rows[i].get("breadcrumb", ""),
                    source=dict(rows[i].get("source") or {}))
                for i in order]

    def _filtered(self, filters: dict | None) -> list[dict[str, Any]]:
        if not filters:
            return list(self._rows)
        out = []
        for r in self._rows:
            src = r.get("source") or {}
            if "doc_id" in filters and r["doc_id"] != filters["doc_id"]:
                continue
            if "stock_code" in filters and src.get("stock_code") != filters["stock_code"]:
                continue
            if "source_type" in filters and src.get("source_type") != filters["source_type"]:
                continue
            out.append(r)
        return out

    def stats(self) -> dict:
        return {"backend": "memory", "chunks": len(self._rows), "dim": self._dim}


# ══ MySQLVectorStore（默认实现）══════════════════════════════════════

class MySQLVectorStore:
    """MySQL 实现：`kb_chunk.embedding` 存 float32 打包的 MEDIUMBLOB

    检索流程：SQL 裁剪候选（`stock_code` / `source_type` / `published_at >=`）
    → 逐行 `np.frombuffer` → 归一化矩阵乘 → 降序取 top_k。
    """

    def __init__(self, db: Any = None) -> None:
        self._db = db

    # ── 惰性拿连接（便于测试注入）──
    @property
    def db(self) -> Any:
        if self._db is None:
            from client.services.local_db import get_db

            self._db = get_db("live")
        return self._db

    def upsert(self, doc_id: int, chunks: Sequence[Any], vectors: Sequence[Sequence[float]],
               *, model: str = "", dim: int | None = None) -> int:
        """按文档和序号写入向量，在索引作用域内回读本次事务产生的片段 ID。"""
        import numpy as np

        from client.infra import execution_evidence as observe
        from client.services.db_pool import rows_as_dicts

        if len(chunks) != len(vectors):
            raise ValueError(f"chunks({len(chunks)}) 与 vectors({len(vectors)}) 数量不符")
        if not chunks:
            return 0
        # **批量写入**：早先逐条 INSERT 时 227 条要 227 次往返，实测拖到 20 条/秒；
        # 攒成一次 executemany 后嵌入速率才追平探针口径（约 40 条/秒）。
        params = [
            (doc_id, chunk.seq, chunk.text,
             getattr(chunk, "char_len", len(chunk.text)),
             getattr(chunk, "breadcrumb", ""), model, int(dim or len(vec)),
             np.asarray(vec, dtype=np.float32).tobytes(),
             getattr(chunk, "indexed_document_hash", None), getattr(chunk, "char_start", None),
             getattr(chunk, "char_end", None), getattr(chunk, "document_chunk_count", None),
             getattr(chunk, "index_run_id", None))
            for chunk, vec in zip(chunks, vectors)]
        sql = (
            "INSERT INTO kb_chunk (doc_id, seq, text, char_len, breadcrumb, "
            "embedding_model, embedding_dim, embedding, indexed_document_hash, char_start, "
            "char_end, document_chunk_count, index_run_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE text=VALUES(text), char_len=VALUES(char_len), "
            "breadcrumb=VALUES(breadcrumb), embedding_model=VALUES(embedding_model), "
            "embedding_dim=VALUES(embedding_dim), embedding=VALUES(embedding), "
            "indexed_document_hash=VALUES(indexed_document_hash), char_start=VALUES(char_start), "
            "char_end=VALUES(char_end), document_chunk_count=VALUES(document_chunk_count), index_run_id=VALUES(index_run_id)"
        )
        node = observe.current_span()
        if node is None:
            self.db.execute_many(sql, params)
            return len(params)

        sequences = tuple(item.seq for item in chunks)
        placeholders = ", ".join(["%s"] * len(sequences))
        conn = self.db.get_conn()
        try:
            with conn.cursor() as cur:
                cur.executemany(sql, params)
                cur.execute(
                    "SELECT id AS chunk_id, doc_id, seq, indexed_document_hash, char_start, char_end, "
                    "embedding_model, embedding_dim, index_run_id, SHA2(text,256) AS text_sha256, "
                    "SHA2(embedding,256) AS embedding_sha256 FROM kb_chunk "
                    f"WHERE doc_id=%s AND seq IN ({placeholders}) ORDER BY seq", (doc_id, *sequences),
                )
                rows = rows_as_dicts(cur)
                if len(rows) != len(sequences):
                    raise RuntimeError("向量写入事务中找不到全部切片")
            try:
                conn.commit()
            except Exception:
                node.note_effect(status="unknown", operation="rag.index.write", doc_id=doc_id)
                raise
        finally:
            conn.close()
        try:
            node.record("rag.index.write.receipt", rows, label="indexed_chunk_receipts",
                        data={"effect_status": "committed", "store": "mysql", "written": len(rows)}, settle=True)
        except observe.EvidenceError as error:
            node.note_effect(status="committed", operation="rag.index.write", doc_id=doc_id, written_count=len(rows))
            error.effects = ({"operation": "rag.index.write", "written_count": len(rows), "effect_status": "committed"},)
            raise
        return len(params)

    # ── 全库向量矩阵缓存（无过滤时走这条快路径）──
    @property
    def _db_key(self) -> str:
        """稳定缓存键 = **数据库名**（不是 `id(db)` —— 那是短命且会被复用的）"""
        if getattr(self, "_db_key_cache", None) is None:
            try:
                row = self.db.execute("SELECT DATABASE() AS d")[0]
                self._db_key_cache = str(row.get("d") or "unknown")
            except Exception:  # noqa: BLE001
                self._db_key_cache = "unknown"
        return self._db_key_cache

    def _cache_signature(self) -> tuple[int, int, str | None]:
        """通过行数、最大 ID 和更新时间检测新增及覆盖写入。

        更新时间来自库中的行，独立索引进程写入后也能使服务进程重载。
        """
        row = self.db.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m, MAX(updated_at) AS revision FROM kb_chunk")[0]
        revision = row["revision"]
        return int(row["n"]), int(row["m"]), revision.isoformat() if revision is not None else None

    def _load_matrix(self, want_dim: int) -> tuple[Any, Any]:
        """把全库向量读成 `(chunk_ids, 已归一化矩阵)`，按 `(库名, 维度)` + 签名缓存

        **只取与 `want_dim` 一致的向量**：换过 embedding provider 后旧维度数据会被自动忽略，
        且避免了 `np.vstack` 遇到混合维度而炸掉。
        """
        import numpy as np
        from client.infra import execution_evidence as observe

        key = (self._db_key, int(want_dim))
        with _matrix_lock():
            sig = self._cache_signature()
            cached = _MATRIX_CACHE.get(key)
            if cached is not None and cached[0] == sig:
                observe.record("rag.vector.cache_hit", data={"signature": sig, "dimension": want_dim})
                return cached[1], cached[2]
            rows = self.db.execute(
                "SELECT c.id AS chunk_id, c.embedding FROM kb_chunk c "
                "WHERE c.embedding IS NOT NULL")
            ids: list[int] = []
            mats: list[Any] = []
            for r in rows:
                blob = r.get("embedding")
                if not blob:
                    continue
                arr = np.frombuffer(blob, dtype=np.float32)
                if arr.size != int(want_dim):
                    continue        # 维度不符（换过 provider 的旧数据）直接忽略
                ids.append(int(r["chunk_id"]))
                mats.append(arr)
            if not mats:
                empty = (np.zeros(0, dtype=np.int64),
                         np.zeros((0, 0), dtype=np.float32))
                _MATRIX_CACHE[key] = (sig, empty[0], empty[1])
                observe.record("rag.vector.cache_loaded", data={"signature": sig, "dimension": want_dim, "valid": 0})
                return empty
            mat = _normalize_rows(np.vstack(mats))
            id_arr = np.asarray(ids, dtype=np.int64)
            _MATRIX_CACHE[key] = (sig, id_arr, mat)
            observe.record("rag.vector.cache_loaded", data={"signature": sig, "dimension": want_dim, "valid": len(ids)})
            logger.info("[RAG] 向量矩阵已缓存：%d 条 × %d 维（%.0f MB, db=%s）",
                        mat.shape[0], mat.shape[1], mat.nbytes / 1e6, self._db_key)
            return id_arr, mat

    def _fetch_rows(self, chunk_ids: Sequence[int]) -> list[dict[str, Any]]:
        """按 id 回查少量行的文本字段（只回查 top-k，不把 2 万行 text 常驻内存）"""
        if not chunk_ids:
            return []
        ph = ", ".join(["%s"] * len(chunk_ids))
        rows = self.db.execute(
            "SELECT c.id AS chunk_id, c.doc_id, c.text, c.breadcrumb, c.seq, c.embedding_model, "
            "c.indexed_document_hash, c.char_start, c.char_end, c.index_run_id, "
            "d.source_type, d.source_id, d.content_hash AS document_hash, d.stock_code, d.title, d.url, d.published_at, "
            "JSON_UNQUOTE(JSON_EXTRACT(d.meta_json, '$.broker')) AS broker "
            "FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id "
            f"WHERE c.id IN ({ph})", tuple(int(i) for i in chunk_ids))
        order = {int(cid): i for i, cid in enumerate(chunk_ids)}
        rows.sort(key=lambda r: order.get(int(r["chunk_id"]), 1 << 30))
        return rows

    @staticmethod
    def _hit(r: dict[str, Any], score: float) -> Hit:
        return Hit(
            chunk_id=int(r["chunk_id"]), doc_id=int(r["doc_id"]), text=r["text"],
            score=float(score), breadcrumb=r.get("breadcrumb") or "",
            source={"source_type": r.get("source_type"),
                    "source_id": r.get("source_id"), "document_hash": r.get("document_hash"),
                    "chunk_sequence": r.get("seq"), "embedding_model": r.get("embedding_model"),
                    "indexed_document_hash": r.get("indexed_document_hash"), "index_run_id": r.get("index_run_id"),
                    "char_start": r.get("char_start"), "char_end": r.get("char_end"),
                    "stock_code": r.get("stock_code"),
                    "title": r.get("title"), "url": r.get("url"),
                    "published_at": r.get("published_at"), "broker": r.get("broker")})

    def search(self, vector: Sequence[float], top_k: int = 50,
               filters: dict | None = None) -> list[Hit]:
        import numpy as np

        f = filters or {}
        if f:
            # 带过滤退回 SQL 路径：过滤条件作用在 kb_document 上，用缓存矩阵还需另存
            # 文档元数据才能做掩码，复杂度不值得（生产链路与评测都不带过滤）。
            return self._search_filtered(vector, top_k, f)

        ids, mat = self._load_matrix(len(vector))
        if ids.size == 0:
            return []
        q = _normalize_vec(vector)
        if mat.shape[1] != len(q):
            raise ValueError(f"查询维度 {len(q)} 与语料 {mat.shape[1]} 不符")
        scores = mat @ q
        k = max(1, int(top_k))
        top = np.argsort(-scores)[:k]
        picked = [int(ids[int(i)]) for i in top]
        score_map = {int(ids[int(i)]): float(scores[int(i)]) for i in top}
        return [self._hit(r, score_map.get(int(r["chunk_id"]), 0.0))
                for r in self._fetch_rows(picked)]

    def _search_filtered(self, vector: Sequence[float], top_k: int,
                         f: dict) -> list[Hit]:
        where = ["c.embedding IS NOT NULL"]
        params: list[Any] = []
        if f.get("stock_code"):
            where.append("d.stock_code = %s")
            params.append(f["stock_code"])
        if f.get("source_type"):
            where.append("d.source_type = %s")
            params.append(f["source_type"])
        if f.get("published_at_gte"):
            where.append("d.published_at >= %s")
            params.append(f["published_at_gte"])
        sql = ("SELECT c.id AS chunk_id, c.doc_id, c.text, c.breadcrumb, c.seq, c.embedding, c.embedding_model, "
               "c.indexed_document_hash, c.char_start, c.char_end, c.index_run_id, "
               "d.source_type, d.source_id, d.content_hash AS document_hash, d.stock_code, d.title, d.url, d.published_at, "
               "JSON_UNQUOTE(JSON_EXTRACT(d.meta_json, '$.broker')) AS broker "
               "FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id "
               f"WHERE {' AND '.join(where)}")
        rows = self.db.execute(sql, tuple(params))
        return self._rank_rows(rows, vector, top_k)

    def _rank_rows(self, rows: list[dict[str, Any]], vector: Sequence[float],
                   top_k: int) -> list[Hit]:
        import numpy as np

        if not rows:
            return []
        q = _normalize_vec(vector)
        kept: list[dict[str, Any]] = []
        mats: list[Any] = []
        for r in rows:
            blob = r.get("embedding")
            if not blob:
                continue
            arr = np.frombuffer(blob, dtype=np.float32)
            if arr.size != len(vector):
                logger.warning("[RAG] chunk %s 维度不符(%d != %d)，已跳过",
                               r.get("chunk_id"), arr.size, len(vector))
                continue
            kept.append(r)
            mats.append(arr)
        if not mats:
            return []
        mat = _normalize_rows(np.vstack(mats))
        scores = mat @ q
        order = np.argsort(-scores)[:max(1, int(top_k))]
        return [self._hit(kept[int(i)], float(scores[int(i)])) for i in order]

    def stats(self) -> dict:
        row = self.db.execute(
            "SELECT COUNT(*) AS chunks, COUNT(embedding) AS embedded, "
            "MAX(embedding_dim) AS dim FROM kb_chunk")[0]
        docs = self.db.execute("SELECT COUNT(*) AS n FROM kb_document")[0]["n"]
        return {"backend": "mysql", "documents": int(docs),
                "chunks": int(row["chunks"] or 0), "embedded": int(row["embedded"] or 0),
                "dim": row["dim"]}


# ══ 工厂 ═════════════════════════════════════════════════════════════

def get_vector_store(provider: str | None = None, **kwargs: Any) -> VectorStore:
    """按配置或显式 `provider` 构造（`mysql` 默认 / `memory` / `milvus` 待 Phase 10）"""
    if provider is None:
        raw = load_rag_config().get("vector_store")
        provider = (raw or {}).get("provider") if isinstance(raw, dict) else None
    chosen = (provider or "mysql").strip().lower()
    if chosen == "memory":
        return InMemoryVectorStore(**kwargs)
    if chosen == "mysql":
        return MySQLVectorStore(**kwargs)
    if chosen == "milvus":
        raise NotImplementedError("Milvus 后端属 Phase 10（spec 94），当前请用 mysql/memory")
    raise ValueError(f"未知 vector_store provider: {chosen!r}")


def load_rag_config() -> dict:
    """复用 embedding 侧的配置读取（避免两处解析漂移）"""
    from client.services.rag.embedding import load_rag_config as _load

    return _load()
