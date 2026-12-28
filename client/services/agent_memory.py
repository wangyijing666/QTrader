"""Agent 记忆与 RAG 知识库（spec 43）

- `save_knowledge` / `list_knowledge`：记忆知识库（表 `agent_knowledge`）读写。
- `search_knowledge`：查询相关历史知识（**关键词检索**；LLM 提供 `/embeddings` 时
  可升级为向量混合检索，当前项目 llm_client 无 embeddings 端点 → 关键词 fallback）。
- `archive_sessions`：归档判官——从会话提取可沉淀知识（依赖 LLM，extractor 可注入）。
"""
from __future__ import annotations

import json
import logging
import time
from contextvars import copy_context
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe
from client.services.db_pool import get_conn, rows_as_dicts
from client.services.local_db import get_db

logger = logging.getLogger(__name__)

KINDS = ("insight", "rule", "lesson", "summary")

#: 会随时间失效的知识类型：观点与结论默认 30 天后过期；规则/教训属于长期纪律，永久保留。
DEFAULT_MEMORY_TTL_DAYS = 30
_TIME_BOUND_KINDS = ("insight", "summary")

#: 依赖外部事实、事实变化即过期的域。目前只覆盖持仓/仓位类结论。
FACT_SCOPE_PORTFOLIO = "portfolio"


def memory_ttl_days() -> int:
    """观点/结论的有效天数（`memory.ttl_days`，默认 30）。"""
    try:
        from client.services.app_config import section

        value = int((section("memory") or {}).get("ttl_days", DEFAULT_MEMORY_TTL_DAYS))
        return max(1, min(value, 3650))
    except Exception as e:  # noqa: BLE001 — 配置不可读时用默认值
        logger.debug("读取 memory.ttl_days 失败: %s", e)
        return DEFAULT_MEMORY_TTL_DAYS


def _expiry_for(kind: str) -> datetime | None:
    """规则/教训返回 None（永久），其余按 TTL 计算过期时间。"""
    if kind not in _TIME_BOUND_KINDS:
        return None
    return datetime.now() + timedelta(days=memory_ttl_days())


def memory_recycle_days() -> int:
    """软删除保留天数（`memory.recycle_days`，默认 7）。"""
    try:
        from client.services.app_config import section

        value = int((section("memory") or {}).get("recycle_days", 7))
        return max(0, min(value, 90))
    except Exception as e:  # noqa: BLE001
        logger.debug("读取 memory.recycle_days 失败: %s", e)
        return 7


def _fact_cache_seconds() -> int:
    try:
        from client.services.app_config import section

        value = int((section("memory") or {}).get("fact_cache_seconds", 30))
        return max(0, min(value, 600))
    except Exception:  # noqa: BLE001
        return 30


_ARCHIVE_DEFAULTS = {
    "min_user_turns": 1,
    "min_chars": 80,
    "max_items_per_session": 10,
    "min_confidence": 40,
    "hourly_budget": 30,
    "daily_budget": 200,
}


def archive_limits() -> dict[str, int]:
    """自动归档的价值门槛、预算与质量阈值（`memory.archive`，带默认值）。"""
    try:
        from client.services.app_config import section

        raw = (section("memory") or {}).get("archive")
        raw = raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        raw = {}
    limits = dict(_ARCHIVE_DEFAULTS)
    for key in limits:
        try:
            if key in raw:
                limits[key] = max(0, int(raw[key]))
        except (TypeError, ValueError):
            pass
    return limits


def content_key(text: str) -> str:
    """归一化内容哈希：折叠空白后取 SHA-256，用于跨会话精确去重。"""
    normalized = " ".join((text or "").split())
    return sha256(normalized.encode("utf-8")).hexdigest()


#: 持仓指纹缓存：`(monotonic_ts, {stock_code: hash, "": account_hash})`
_FP_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def _hash_rows(rows: list[list[Any]]) -> str:
    rows.sort()
    return sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def _portfolio_fingerprints() -> dict[str, str] | None:
    """当前持仓指纹映射：`{"": 账户级, "600519.SH": 个股级}`。

    数据源不可用返回 None——调用方不得把「查不到」当成「空仓」，否则一次
    QMT 断连就会清掉全部持仓类记忆。结果按 `memory.fact_cache_seconds` 缓存。
    """
    ttl = _fact_cache_seconds()
    now = time.monotonic()
    cached = _FP_CACHE.get("value")
    if cached is not None and ttl > 0 and now - float(_FP_CACHE["at"]) < ttl:
        return cached
    try:
        from client.services.data_source import DataSourceManager

        source = DataSourceManager().get_active()
        if source is None or type(source).__name__ == "_StubSource" or not source.check_connection():
            return cached
        positions = source.get_positions()
    except Exception as e:  # noqa: BLE001 — 行情/账户不可用不应影响记忆读写
        logger.debug("读取持仓指纹失败: %s", e)
        return cached
    if positions is None:
        return cached
    account_rows: list[list[Any]] = []
    per_code: dict[str, list[list[Any]]] = {}
    for item in positions:
        code = str(item.get("stock_code") or item.get("code") or "")
        volume = int(float(item.get("volume") or 0))
        cost = round(float(item.get("avg_price") or item.get("cost") or 0.0), 4)
        if not code or not volume:
            continue
        row = [code, volume, cost]
        account_rows.append(row)
        per_code.setdefault(code, []).append([volume, cost])
    value = {"": _hash_rows(account_rows)}
    value.update({code: _hash_rows(rows) for code, rows in per_code.items()})
    _FP_CACHE["at"] = now
    _FP_CACHE["value"] = value
    return value


#: 测试/调用方显式覆盖事实指纹时使用（生产为空，走 `_portfolio_fingerprints`）。
_FACT_FINGERPRINTS: dict[str, Callable[[], str | None]] = {}


def _fact_hash_for(scope: str, stock_code: str = "") -> str | None:
    if not scope:
        return None
    override = _FACT_FINGERPRINTS.get(scope)
    if override is not None:
        return override()
    if scope == FACT_SCOPE_PORTFOLIO:
        fingerprints = _portfolio_fingerprints()
        if fingerprints is None:
            return None
        return fingerprints.get(stock_code or "")
    return None


def clear_fact_fingerprint_cache() -> None:
    """清空持仓指纹缓存（测试或持仓变更后需要立即判定时调用）。"""
    _FP_CACHE["at"] = 0.0
    _FP_CACHE["value"] = None


#: 描述「此刻账户状态」的措辞；规则/纪律通常不会同时出现时间限定词。
_PRESENT_WORDS = ("当前", "目前", "现在")
_PORTFOLIO_WORDS = ("持仓", "仓位", "账户", "浮亏", "浮盈", "成本价")


def _infer_fact_scope(kind: str, content: str) -> str:
    """提取器没给 fact_scope 时，对时点性观点/结论做保守推断。

    只在「时间限定词 + 账户状态词」同时出现时推断为 portfolio；规则/教训
    即使提到仓位也不推断（它们是长期纪律，不应随持仓变化失效）。
    """
    if kind not in _TIME_BOUND_KINDS:
        return ""
    if any(word in content for word in _PRESENT_WORDS) and any(
            word in content for word in _PORTFOLIO_WORDS):
        return FACT_SCOPE_PORTFOLIO
    return ""


def _refresh_fact_expiry() -> int:
    """把事实已变化的记忆标记为过期（返回标记条数）。

    按行判定：有 `stock_code` 的用个股指纹，否则用账户级指纹。指纹不可用
    （数据源离线且无缓存）时跳过，不做任何标记。
    """
    try:
        rows = get_db("live").execute(
            "SELECT id, fact_scope, stock_code, fact_hash FROM agent_knowledge "
            "WHERE fact_scope<>'' AND fact_hash IS NOT NULL AND deleted_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > NOW())")
    except Exception as e:  # noqa: BLE001
        logger.warning("检查事实型记忆失败: %s", e)
        return 0
    marked = 0
    for row in rows:
        current = _fact_hash_for(str(row["fact_scope"]), str(row["stock_code"] or ""))
        if current is None or current == row["fact_hash"]:
            continue
        try:
            marked += get_db("live").execute_update(
                "UPDATE agent_knowledge SET expires_at=NOW(), expire_reason='fact_changed' "
                "WHERE id=%s AND (expires_at IS NULL OR expires_at > NOW())", (row["id"],))
        except Exception as e:  # noqa: BLE001
            logger.warning("标记事实过期失败(id=%s): %s", row["id"], e)
    if marked:
        clear_matrix_cache()
        observe.record("memory.expiry.fact_changed", data={"marked": marked})
    return marked


def purge_expired_knowledge() -> int:
    """把已过期知识移入回收站（软删除），返回本次移入条数。"""
    _refresh_fact_expiry()
    try:
        deleted = get_db("live").execute_update(
            "UPDATE agent_knowledge SET deleted_at=NOW(), "
            "expire_reason=COALESCE(expire_reason, 'ttl') "
            "WHERE expires_at IS NOT NULL AND expires_at <= NOW() AND deleted_at IS NULL")
    except Exception as e:  # noqa: BLE001
        logger.warning("清理过期知识失败: %s", e)
        return 0
    if deleted:
        clear_matrix_cache()
        observe.record("memory.expiry.purged", data={"soft_deleted": deleted})
    return deleted


def memory_maintenance() -> dict[str, int]:
    """定时维护：软删除过期条目 + 硬删超过回收期的条目。"""
    purged = purge_expired_knowledge()
    try:
        removed = get_db("live").execute_update(
            "DELETE FROM agent_knowledge WHERE deleted_at IS NOT NULL "
            "AND deleted_at <= NOW() - INTERVAL %s DAY", (memory_recycle_days(),))
    except Exception as e:  # noqa: BLE001
        logger.warning("硬删回收站知识失败: %s", e)
        removed = 0
    if removed:
        observe.record("memory.expiry.hard_deleted", data={"deleted": removed})
    try:
        get_db("live").execute_update(
            "DELETE FROM agent_memory_archive_call WHERE called_at < NOW() - INTERVAL 30 DAY")
    except Exception as e:  # noqa: BLE001
        logger.warning("清理归档调用记录失败: %s", e)
    return {"purged": purged, "hard_deleted": removed}


def _archive_call_count(interval: str) -> int:
    try:
        row = get_db("live").execute(
            f"SELECT COUNT(*) AS n FROM agent_memory_archive_call "
            f"WHERE called_at >= NOW() - INTERVAL {interval}")[0]
        return int(row["n"])
    except Exception as e:  # noqa: BLE001 — 调用表不可用时不阻断归档
        logger.warning("读取归档调用数失败: %s", e)
        return 0


def archive_budget_available() -> bool:
    """自动归档是否仍有小时/日 LLM 调用预算。"""
    limits = archive_limits()
    return (_archive_call_count("1 HOUR") < limits["hourly_budget"]
            and _archive_call_count("1 DAY") < limits["daily_budget"])


def record_archive_call(session_id: str) -> None:
    """记录一次归档 LLM 调用（预算与统计口径）。"""
    try:
        get_db("live").execute_update(
            "INSERT INTO agent_memory_archive_call (session_id) VALUES (%s)", (session_id or "",))
    except Exception as e:  # noqa: BLE001
        logger.warning("写入归档调用记录失败: %s", e)


def next_retry_window() -> datetime:
    """预算耗尽后的下一次尝试：当前小时结束。"""
    return datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def archive_stats(hours: int = 24) -> dict[str, Any]:
    """近 N 小时的归档调用数与结果分布（spec 136）。"""
    hours = max(1, min(int(hours or 24), 24 * 30))
    try:
        calls = get_db("live").execute(
            "SELECT COUNT(*) AS n FROM agent_memory_archive_call "
            "WHERE called_at >= NOW() - INTERVAL %s HOUR", (hours,))[0]["n"]
        rows = get_db("live").execute(
            "SELECT outcome, COUNT(*) AS n FROM agent_memory_archive_log "
            "WHERE updated_at >= NOW() - INTERVAL %s HOUR GROUP BY outcome", (hours,))
    except Exception as e:  # noqa: BLE001
        logger.warning("读取归档统计失败: %s", e)
        calls = 0
        rows = []
    outcomes = {"archived": 0, "empty": 0, "empty_source": 0, "skipped_low_value": 0,
                "deferred": 0, "failed": 0}
    for row in rows:
        outcomes[str(row["outcome"])] = int(row["n"])
    return {"calls": int(calls), "sessions": outcomes, "window_hours": hours}


def restore_knowledge(knowledge_id: int) -> bool:
    """恢复回收站中的知识；恢复后改为按 TTL 过期，不再绑定旧事实指纹。"""
    try:
        kid = int(knowledge_id)
        n = get_db("live").execute_update(
            "UPDATE agent_knowledge SET deleted_at=NULL, expire_reason=NULL, "
            "fact_scope='', fact_hash=NULL, "
            "expires_at=CASE WHEN kind IN ('insight','summary') THEN DATE_ADD(NOW(), INTERVAL %s DAY) "
            "ELSE NULL END WHERE id=%s AND deleted_at IS NOT NULL",
            (memory_ttl_days(), kid))
    except Exception as e:  # noqa: BLE001
        logger.warning("恢复知识失败(id=%s): %s", knowledge_id, e)
        return False
    if n:
        clear_matrix_cache()
    return bool(n)


def save_knowledge(kind: str, content: str, stock_code: str = "",
                   tags: str = "", source_session: str = "",
                   source: str = "manual", fact_scope: str = "") -> int:
    """落库一条知识，返回 id。kind 非法归 'summary'。

    Args:
        fact_scope: 依赖的外部事实域（如 `portfolio`）。设置后保存当前事实指纹，
                    持仓变化时自动过期；指纹拿不到则退化为纯时间过期。
    Raises:
        ValueError: content 为空
    """
    observe.record("memory.save.proposed", {
        "kind": kind, "content": content, "stock_code": stock_code, "tags": tags,
        "source_session": source_session, "source": source, "fact_scope": fact_scope,
    }, label="proposed_memory")
    text = (content or "").strip()
    if not text:
        observe.record("memory.save.rejected", data={"reason": "empty_content"})
        raise ValueError("知识内容不能为空")
    normalized_kind = kind if kind in KINDS else "summary"
    scope = fact_scope or _infer_fact_scope(normalized_kind, text)
    # 事实指纹拿不到时放弃 scope，避免「未记录基线」的行永远无法判定变化。
    stock = (stock_code or "").strip()
    fact_hash = _fact_hash_for(scope, stock) if scope else None
    fields = {
        "kind": normalized_kind, "content": text,
        "stock_code": (stock_code or "").strip() or None, "tags": (tags or "").strip(),
        "source_session": source_session or "", "source": source or "manual",
        "expires_at": _expiry_for(normalized_kind),
        "fact_scope": scope if fact_hash else "",
        "fact_hash": fact_hash,
        "content_key": content_key(text),
    }
    sql = ("INSERT INTO agent_knowledge "
           "(kind, content, stock_code, tags, source_session, source, expires_at, fact_scope, fact_hash, content_key) "
           "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)")
    db = get_db("live")
    with observe.span("memory_effect", "save_knowledge", inputs=fields, label="actual_memory_insert") as write:
        if write is None:
            return db.execute_insert(sql, tuple(fields.values()))
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(fields.values()))
                kid = int(cur.lastrowid)
                cur.execute("SELECT * FROM agent_knowledge WHERE id=%s", (kid,))
                saved = rows_as_dicts(cur)[0]
            try:
                conn.commit()
            except Exception:
                write.note_effect(status="unknown", operation="memory.save", memory_id=kid)
                raise
            write.note_effect(status="committed", operation="memory.save", memory_id=kid)
        finally:
            conn.close()
        write.finish({"before": None, "after": _snapshot(saved)}, label="memory_insert_receipt",
                     data={"effect_status": "committed", "memory_id": kid})
        return kid


def list_knowledge(kind: str = "", stock_code: str = "", page: int = 1,
                   page_size: int = 20) -> dict[str, Any]:
    """分页查询知识 → {total, page, page_size, items}"""
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 20), 1), 100)
    _refresh_fact_expiry()
    where: list[str] = ["deleted_at IS NULL", "(expires_at IS NULL OR expires_at > NOW())"]
    params: list[Any] = []
    if kind:
        where.append("kind=%s")
        params.append(kind)
    if stock_code:
        where.append("stock_code=%s")
        params.append(stock_code)
    w = "WHERE " + " AND ".join(where)
    db = get_db("live")
    total = db.execute(f"SELECT COUNT(*) AS n FROM agent_knowledge {w}",
                       tuple(params))[0]["n"]
    rows = db.execute(
        f"SELECT * FROM agent_knowledge {w} ORDER BY id DESC LIMIT %s OFFSET %s",
        tuple(params) + (page_size, (page - 1) * page_size))
    return {"total": int(total), "page": page, "page_size": page_size,
            "items": [_row(r) for r in rows]}


#: 向量重排的最低余弦相似度（spec 43 §3.3 方案 A）
VECTOR_MIN_SIMILARITY = 0.6


def _unpack_embedding(blob: Any) -> Any:
    """把 MEDIUMBLOB 还原成 float32 向量（与写入时的 tobytes 对称）"""
    import numpy as np

    return np.frombuffer(blob, dtype=np.float32)


def _cosine(a: Any, b: Any) -> float:
    """余弦相似度；任一向量为零向量时返回 0（不让 NaN 进入排序）"""
    import numpy as np

    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(va @ vb / (na * nb))


def embed_pending_knowledge(limit: int = 50) -> int:
    """为尚无向量的知识补算 embedding，返回成功条数。

    **批量**而非逐条：一次 provider 调用处理至多 `limit` 条，避免归档时逐条打
    HTTP。embedding 不可用 → 返回 0 并打 warning，知识本身仍可被关键词检索。
    """
    limit = max(1, min(int(limit or 50), 500))
    try:
        rows = get_db("live").execute(
            "SELECT * FROM agent_knowledge "
            "WHERE embedding IS NULL AND deleted_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > NOW()) "
            "ORDER BY id DESC LIMIT %s", (limit,))
    except Exception as e:  # noqa: BLE001
        logger.warning("查询待向量化知识失败: %s", e)
        observe.record("memory.embedding.pending_failed", data={"error_kind": type(e).__name__})
        return 0
    if not rows:
        observe.record("memory.embedding.no_pending", data={"limit": limit})
        return 0

    import numpy as np

    from client.services.rag.embedding import get_embedding_provider

    texts = [str(row["content"]) for row in rows]
    memory_ids = [row["id"] for row in rows]
    with observe.span("memory_stage", "pending_embeddings", inputs={"texts": texts, "memory_ids": memory_ids},
                      label="actual_embedding_batch", data={"limit": limit}) as batch:
        try:
            provider = get_embedding_provider()
            model = str(getattr(provider, "model", "") or getattr(provider, "name", ""))
            observe.record("memory.embedding.batch.provider", data={"provider": getattr(provider, "name", None), "model": model})
            vectors = provider.embed(texts)
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 嵌入不可用不得影响知识本身
            logger.warning("知识向量化跳过（embedding 不可用）: %s", e)
            if batch is not None:
                batch.finish(status="failed", error_code=type(e).__name__)
            return 0

        vector_ref = observe.record("memory.embedding.batch.result", vectors, label="actual_embedding_vectors",
                                    data={"model": model, "count": len(vectors), "memory_ids": memory_ids})
        written = 0
        for row, vec in zip(rows, vectors):
            try:
                blob = np.asarray(vec, dtype=np.float32).tobytes()
                n = get_db("live").execute_update(
                    "UPDATE agent_knowledge SET embedding=%s, embedding_model=%s, "
                    "embedding_dim=%s WHERE id=%s AND embedding IS NULL",
                    (blob, model, len(vec), row["id"]))
            except Exception as e:  # noqa: BLE001 — 单条失败不影响其余
                logger.warning("知识向量化写入失败(id=%s): %s", row["id"], e)
                observe.record("memory.embedding.write_failed", data={
                    "memory_id": row["id"], "effect_status": "unknown", "error_kind": type(e).__name__,
                })
                continue
            if n:
                written += n
                if batch is not None:
                    batch.note_effect(status="committed", operation="memory.embedding", written_count=written)
            observe.record("memory.embedding.write", data={
                "memory_id": row["id"], "effect_status": "committed" if n else "row_changed_or_deleted",
                "payload_id": vector_ref, "model": model, "dimension": len(vec),
                "embedding_sha256": sha256(blob).hexdigest(),
            })
        if batch is not None:
            batch.finish(data={"written": written, "candidates": len(rows), "returned_vectors": len(vectors),
                               "unreturned_memory_ids": memory_ids[len(vectors):]})
        return written


def _vector_rerank(query: str, scored: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
    """对关键词召回结果做向量重排；embedding 不可用时原样返回

    规则：
    - 有向量且维度与 query 一致的候选按余弦降序；
    - 无向量 / 维度不一致的候选保留在末尾（关键词命中本身有价值，不能因缺向量丢掉）；
    - 相似度低于 `VECTOR_MIN_SIMILARITY` 的候选剔除；若全部被剔除则回落到关键词顺序。
    """
    try:
        from client.services.rag.embedding import get_embedding_provider

        provider = get_embedding_provider()
        observe.record("memory.search.embedding.provider", data={
            "provider": getattr(provider, "name", None), "model": getattr(provider, "model", None),
        })
        query_vec = provider.embed([query])[0]
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("query 向量化失败，回落关键词排序: %s", e)
        observe.record("memory.search.ranking", data={"ranker": "keyword", "reason": "embedding_failed",
                                                     "error_kind": type(e).__name__})
        return scored

    qdim = len(query_vec)
    vector_ref = observe.record("memory.search.embedding.vector", query_vec, label="actual_query_vector",
                                data={"dimension": qdim})
    enriched: list[tuple[float, dict, float | None, str]] = []
    for keyword_score, row in scored:
        blob = row.get("embedding")
        dim = row.get("embedding_dim")
        if not blob or not dim:
            enriched.append((keyword_score, row, None, "missing_embedding"))
            continue
        if int(dim) != qdim:
            enriched.append((keyword_score, row, None, "dimension_mismatch"))
            continue
        try:
            enriched.append((keyword_score, row, _cosine(query_vec, _unpack_embedding(blob)), "scored"))
        except Exception:  # noqa: BLE001 — 坏向量按"无向量"处理
            enriched.append((keyword_score, row, None, "invalid_embedding"))

    # 有向量的按余弦降序，无向量的排在后面；同分时保持原关键词顺序（sort 稳定）
    enriched.sort(key=lambda x: (x[2] is None, -(x[2] or 0.0)))
    kept = [(score, row) for score, row, cos, _ in enriched
            if cos is None or cos >= VECTOR_MIN_SIMILARITY]
    if observe.current_run() is not None:
        has_scores = any(item[2] is not None for item in enriched)
        reason = "threshold_filtered_all" if not kept else ("no_compatible_vector" if not has_scores else "scored")
        observe.record("memory.search.ranking", [
            {"memory_id": row["id"], "keyword_score": score, "cosine_similarity": cos, "reason": basis,
             "passed_threshold": cos is None or cos >= VECTOR_MIN_SIMILARITY}
            for score, row, cos, basis in enriched
        ], label="memory_vector_ranking", data={
            "query_vector_payload_id": vector_ref, "min_similarity": VECTOR_MIN_SIMILARITY,
            "ranker": "cosine" if kept and has_scores else "keyword", "reason": reason,
        })
    return kept or scored


#: 知识类型 → 注入文本里的中文标签
KIND_LABELS: dict[str, str] = {
    "insight": "观点", "rule": "规则", "lesson": "教训", "summary": "结论",
}

#: 每轮对话自动注入的默认参数（spec 43 §3.7）
MEMORY_INJECT_TOP_K = 3
MEMORY_MIN_SIMILARITY = 0.45
#: 向量注入的等待上限：超过就不注入（宁可少一段上下文，也不拖慢对话）
MEMORY_INJECT_TIMEOUT = 1.5

#: 全库向量矩阵缓存：`{(库名, 维度): (签名, (metas, 归一化矩阵))}`
_MATRIX_CACHE: dict[tuple[str, int], tuple[tuple[int, int], tuple[list[dict], Any]]] = {}
_MATRIX_LOCK: Any = None

#: 嵌入调用跑在这里，便于加外层超时（httpx 自身超时是 30s，对话等不起）
_EMBED_POOL: Any = None


def _matrix_lock() -> Any:
    global _MATRIX_LOCK
    if _MATRIX_LOCK is None:
        import threading

        _MATRIX_LOCK = threading.Lock()
    return _MATRIX_LOCK


def _embed_pool() -> Any:
    global _EMBED_POOL
    if _EMBED_POOL is None:
        import threading
        from concurrent.futures import ThreadPoolExecutor

        _EMBED_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mem-embed")
        _EMBED_POOL._lock = threading.Lock()  # noqa: SLF001 — 仅用于避免重复创建
    return _EMBED_POOL


def clear_matrix_cache() -> None:
    """清空向量矩阵缓存（写入/删除知识后由调用方或测试调用）"""
    _MATRIX_CACHE.clear()


def _embed_query(query: str) -> list[float] | None:
    """把查询向量化；嵌入不可用或超时 → None（调用方据此跳过注入）"""
    from concurrent.futures import TimeoutError as FuturesTimeout

    def _call() -> list[float]:
        from client.services.rag.embedding import get_embedding_provider

        provider = get_embedding_provider()
        observe.record("memory.embedding.provider", data={
            "provider": getattr(provider, "name", None), "model": getattr(provider, "model", None),
        })
        return provider.embed([query])[0]

    with observe.span("memory_stage", "query_embedding", inputs={"query": query},
                      label="actual_embedding_input", data={"timeout_seconds": MEMORY_INJECT_TIMEOUT}) as embedding:
        context = copy_context()
        future = None
        try:
            future = _embed_pool().submit(context.run, _call)
            vector = future.result(timeout=MEMORY_INJECT_TIMEOUT)
        except observe.EvidenceError:
            raise
        except FuturesTimeout:
            logger.warning("[MEMORY] 向量化超时（>%.1fs），跳过本次记忆检索", MEMORY_INJECT_TIMEOUT)
            if embedding is not None:
                embedding.finish(status="failed", error_code="embedding_timeout",
                                 data={"worker_in_flight": future is not None and not future.done()})
            return None
        except Exception as e:  # noqa: BLE001 — 嵌入不可用不得影响对话
            logger.warning("[MEMORY] 向量化失败，跳过本次记忆检索: %s", e)
            if embedding is not None:
                embedding.finish(status="failed", error_code=type(e).__name__)
            return None
        if embedding is not None:
            embedding.finish(vector, label="actual_query_vector", data={"dimension": len(vector)})
        return vector


def _load_matrix(dim: int) -> tuple[list[dict], Any] | None:
    """把全库指定维度的向量读成 `(metas, 已归一化矩阵)`，按 `(库名, 签名)` 缓存

    签名 = `(有向量行数, 最大 id)`，新增 / 删除会改变签名，写入入口同时清理缓存。
    维度不一致的旧向量（换过 embedding 模型）直接跳过，不参与计算。
    """
    import numpy as np

    db = get_db("live")
    try:
        key_row = db.execute("SELECT DATABASE() AS d")[0]
        key = (str(key_row["d"]), dim)
        sig_row = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m FROM agent_knowledge "
            "WHERE embedding IS NOT NULL AND embedding_dim=%s AND deleted_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > NOW())", (dim,))[0]
        sig = (int(sig_row["n"]), int(sig_row["m"]))
    except Exception as e:  # noqa: BLE001
        logger.warning("[MEMORY] 读取向量签名失败: %s", e)
        observe.record("memory.matrix.failure", data={"error_kind": type(e).__name__, "stage": "cache_signature"})
        return None

    with _matrix_lock():
        cached = _MATRIX_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            observe.record("memory.matrix.cache_hit", data={"dimension": dim, "row_count": sig[0], "max_id": sig[1]})
            return cached[1]

        try:
            rows = db.execute(
                "SELECT * FROM agent_knowledge WHERE embedding IS NOT NULL AND embedding_dim=%s "
                "AND deleted_at IS NULL AND (expires_at IS NULL OR expires_at > NOW()) "
                "ORDER BY id DESC", (dim,))
        except Exception as e:  # noqa: BLE001
            observe.record("memory.matrix.failure", data={"error_kind": type(e).__name__, "stage": "read_vectors"})
            raise
        metas: list[dict] = []
        vecs: list[Any] = []
        rejected: list[int] = []
        for r in rows:
            try:
                vec = np.frombuffer(r["embedding"], dtype=np.float32)
            except Exception:  # noqa: BLE001 — 坏 blob 跳过
                rejected.append(r["id"])
                continue
            if vec.shape[0] != dim:
                rejected.append(r["id"])
                continue
            metas.append(_snapshot(r))
            vecs.append(vec)

        matrix = np.vstack(vecs) if vecs else np.empty((0, dim), dtype=np.float32)
        if vecs:
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            matrix = matrix / norms
        entry = (metas, matrix)
        _MATRIX_CACHE[key] = (sig, entry)
        observe.record("memory.matrix.loaded", data={
            "dimension": dim, "rows_read": len(rows), "valid_vectors": len(metas), "max_id": sig[1],
            "invalid_vector_ids": rejected,
        })
        return entry


def retrieve_memories(query: str, top_k: int = MEMORY_INJECT_TOP_K,
                      min_similarity: float = MEMORY_MIN_SIMILARITY) -> list[dict[str, Any]]:
    """**纯向量**语义检索：全库扫描 → 余弦排序 → 阈值过滤 → top_k

    与 `search_knowledge` 的区别：不做关键词召回，**语义相近但用词不同也能命中**。
    记忆库是用户自己的结论，量级几百到几千条，全量矩阵乘在毫秒级，无需向量索引。

    无向量 / 维度不符的条目被跳过；嵌入不可用或超时 → 返回 `[]`（调用方据此不注入）。
    """
    q = (query or "").strip()
    if not q:
        observe.record("memory.retrieval.empty", data={"reason": "empty_query"})
        return []

    _refresh_fact_expiry()
    qvec = _embed_query(q)
    if qvec is None:
        observe.record("memory.retrieval.unavailable", data={"reason": "embedding_unavailable"})
        return []

    loaded = _load_matrix(len(qvec))
    if loaded is None:
        observe.record("memory.retrieval.stopped", data={"reason": "matrix_without_result"})
        return []
    metas, matrix = loaded
    if not metas:
        observe.record("memory.retrieval.empty", data={"reason": "no_memory_vectors"})
        return []

    import numpy as np

    qv = np.asarray(qvec, dtype=np.float32)
    norm = float(np.linalg.norm(qv))
    if norm == 0.0:
        observe.record("memory.retrieval.unavailable", data={"reason": "zero_norm"})
        return []
    sims = matrix @ (qv / norm)

    out: list[dict[str, Any]] = []
    rank_order = np.argsort(-sims)
    for idx in rank_order:
        score = float(sims[idx])
        if score < min_similarity:
            break
        item = {key: value for key, value in metas[int(idx)]["memory"].items()
                if key not in {"embedding_model", "embedding_dim", "source_session", "embedding_sha256"}}
        item["score"] = round(score, 4)
        out.append(item)
        if len(out) >= top_k:
            break
    if observe.current_run() is not None:
        for start in range(0, len(rank_order), 64):
            candidates = []
            for rank, idx in enumerate(rank_order[start:start + 64], start=start + 1):
                score = float(sims[idx])
                candidates.append({
                    **metas[int(idx)], "rank": rank, "cosine_similarity": score,
                    "decision": "adopted" if rank <= len(out) else ("threshold" if score < min_similarity else "top_k"),
                })
            observe.record("memory.retrieval.candidates", candidates, label="ranked_memory_snapshots", data={
                "ranking": "cosine", "min_similarity": min_similarity, "top_k": top_k,
                "candidate_count": len(metas), "adopted_count": len(out), "batch_start": start + 1,
            })
        observe.record("memory.retrieval.selected", out, label="adopted_memories", data={
            "outcome": "selected" if out else "threshold_filtered",
        })
    return out


def build_memory_context(query: str, top_k: int = MEMORY_INJECT_TOP_K,
                         min_similarity: float = MEMORY_MIN_SIMILARITY) -> str:
    """构造注入对话上下文的记忆文本；无命中或不可用 → 空串（不占 token）"""
    items = retrieve_memories(query, top_k=top_k, min_similarity=min_similarity)
    if not items:
        return ""

    lines = ["[相关记忆（用户过往的结论与规则，仅供参考）]"]
    for it in items:
        label = KIND_LABELS.get(str(it.get("kind") or ""), str(it.get("kind") or ""))
        code = f" [{it['stock_code']}]" if it.get("stock_code") else ""
        lines.append(f"- ({label}) {it.get('content') or ''}{code}")
    lines.append("与当前问题无关则忽略；引用时自然融入回答，不要照抄原文。")
    context = "\n".join(lines)
    observe.record("memory.context.built", context, label="memory_injection_text",
                   data={"memory_ids": [item["id"] for item in items]})
    return context


def save_knowledge_with_vector(kind: str, content: str, stock_code: str = "",
                               tags: str = "", source_session: str = "",
                               source: str = "manual", fact_scope: str = "") -> int:
    """保存并**立即**向量化（手动保存路径用）

    `save_knowledge` 本身不算向量，归档路径由 `embed_pending_knowledge` 批量补。
    手动保存如果等下次归档，这条知识在补向量前无法被语义检索命中，所以这里补一次。
    嵌入失败不影响保存本身。
    """
    kid = save_knowledge(kind, content, stock_code, tags, source_session, source, fact_scope)
    clear_matrix_cache()
    try:
        embed_pending_knowledge(limit=1)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 向量化失败不阻断保存
        logger.warning("[MEMORY] 保存后向量化失败(id=%s): %s", kid, e)
    return kid


def delete_knowledge(knowledge_id: int) -> bool:
    """删除一条知识，返回是否命中（spec 43 §3.6）"""
    try:
        kid = int(knowledge_id)
        db = get_db("live")
        sql = "DELETE FROM agent_knowledge WHERE id=%s"
        with observe.span("memory_effect", "delete_knowledge", inputs={"memory_id": kid}) as write:
            if write is None:
                n = db.execute_update(sql, (kid,))
                if n > 0:
                    clear_matrix_cache()
                return n > 0
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM agent_knowledge WHERE id=%s FOR UPDATE", (kid,))
                    before = rows_as_dicts(cur)
                    n = cur.execute(sql, (kid,))
                try:
                    conn.commit()
                except Exception:
                    write.note_effect(status="unknown", operation="memory.delete", memory_id=kid)
                    raise
                if n > 0:
                    write.note_effect(status="committed", operation="memory.delete", memory_id=kid)
            finally:
                conn.close()
            if not n:
                write.finish(data={"effect_status": "not_found", "memory_id": kid})
                return False
            clear_matrix_cache()
            write.finish({"before": _snapshot(before[0]), "after": None}, label="memory_delete_receipt",
                         data={"effect_status": "committed", "memory_id": kid})
            return True
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("删除知识失败(id=%s): %s", knowledge_id, e)
        return False


def search_knowledge(query: str, top_k: int = 5, stock_code: str = "") -> list[dict[str, Any]]:
    """检索相关知识：关键词召回 → 向量重排（embedding 不可用时纯关键词）。

    Args:
        query: 查询串（空格分词）
        top_k: 返回条数（1~50）
        stock_code: 可选，命中该股的知识加权

    Returns:
        [{id, kind, content, stock_code, tags, created_at}, ...]，按相关度降序
    """
    q = (query or "").strip()
    with observe.span("memory_retrieval", "active_search", inputs={"query": q, "top_k": top_k, "stock_code": stock_code},
                      label="actual_memory_query") as search:
        terms = [t for t in q.replace(",", " ").replace("，", " ").split() if t]
        if not terms:
            if search is not None:
                search.finish(data={"reason": "empty_query" if not q else "no_terms"})
            return []
        top_k = min(max(int(top_k or 5), 1), 50)
        like_clauses = ["(content LIKE %s OR tags LIKE %s)" for _ in terms]
        params = [param for term in terms for param in (f"%{term}%", f"%{term}%")]
        _refresh_fact_expiry()
        where = ["(" + " OR ".join(like_clauses) + ")", "deleted_at IS NULL",
                 "(expires_at IS NULL OR expires_at > NOW())"]
        if stock_code:
            where.append("stock_code=%s")
            params.append(stock_code)
        observe.record("memory.search.keyword.input", {"terms": terms, "where": where, "params": params},
                       label="actual_memory_keyword_query", data={"limit": 100})
        rows = get_db("live").execute(
            f"SELECT * FROM agent_knowledge WHERE {' AND '.join(where)} "
            f"ORDER BY id DESC LIMIT 100", tuple(params))
        scored: list[tuple[float, dict]] = []
        for row in rows:
            text = (row["content"] or "") + " " + (row["tags"] or "")
            score = float(sum(1 for term in terms if term in text))
            if stock_code and row["stock_code"] == stock_code:
                score += 0.5
            scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        if search is not None:
            search.record("memory.search.keyword.result", [
                {**_snapshot(row), "keyword_score": score, "rank": rank, "eligible": score > 0}
                for rank, (score, row) in enumerate(scored, start=1)
            ], label="memory_keyword_candidates")
        eligible = [item for item in scored if item[0] > 0]
        if not eligible:
            if search is not None:
                search.finish([], label="selected_memory_items", data={"reason": "no_keyword_match", "top_k": top_k})
            return []
        ranked = _vector_rerank(q, eligible)
        items = [_row(row) for _, row in ranked[:top_k]]
        if search is not None:
            search.finish(items, label="selected_memory_items", data={
                "top_k": top_k, "selected_memory_ids": [item["id"] for item in items],
                "excluded_by_limit": [row["id"] for _, row in ranked[top_k:]],
            })
        return items


def _session_value(sess: dict, *, private: set[int] | None = None) -> tuple[int, int]:
    """统计可以归档的用户轮次和文本长度，不计入失败与私人资料回合。"""
    from client.app.chat_evidence import private_history_scope

    messages = sess.get("messages") or sess.get("history") or []
    if private is None:
        private, _ = private_history_scope(messages)
    turns = 0
    chars = 0
    for index, message in enumerate(messages):
        if index in private or message.get("execution_error"):
            continue
        content = str(message.get("routing_text", message.get("content")) or "")
        chars += len(content)
        if message.get("role") == "user" and content.strip():
            turns += 1
    return turns, chars


#: 短会话里出现这些词时仍视为有价值（明确的规则/偏好/教训），不按长度丢弃。
_VALUE_KEYWORDS = ("记住", "以后", "规则", "纪律", "教训", "必须", "不要",
                   "止损", "仓位", "偏好", "复盘", "结论")


def _meets_value_gate(turns: int, chars: int, text: str, limits: dict[str, int]) -> bool:
    if turns < limits["min_user_turns"]:
        return False
    if chars >= limits["min_chars"]:
        return True
    return any(keyword in text for keyword in _VALUE_KEYWORDS)


def archive_sessions(limit: int = 5,
                     extractor: Optional[Callable[[str], list[dict]]] = None,
                     *, mode: str = "manual") -> int:
    """归档判官：处理未归档或源文件已变化的会话，返回新增条数。

    Args:
        limit: 本次最多处理的会话数
        extractor: 注入的知识提取器 `(session_text) -> [{kind, content, stock_code, tags}]`；
                   None 时用默认 LLM 提取器（依赖 llm_client）。
        mode: `auto` 应用价值门槛与预算；`manual`（默认）始终处理，仅受质量门禁约束。
    """
    from client.app.chat_evidence import link_session_replies, private_history_scope

    limit = max(int(limit or 0), 1)
    limits = archive_limits()
    sessions = _recent_sessions(limit, include_skipped=mode != "auto")
    observe.record("memory.archive.selected_sessions", data={
        "limit": limit, "session_ids": [str(session.get("id", "")) for session in sessions],
    })
    if not sessions:
        return 0
    extract = extractor or _llm_extract
    n = 0
    for sess in sessions:
        sid = str(sess.get("id", "") or "")
        mtime = sess.get("_source_mtime")
        size = sess.get("_source_size")
        rows = sess.get("messages") or sess.get("history") or []
        private, _ = private_history_scope(rows)
        text = _session_text(sess, private=private)
        if mode == "auto":
            turns, chars = _session_value(sess, private=private)
            if not _meets_value_gate(turns, chars, text, limits):
                _log_archive(sid, "skipped_low_value", 0, mtime=mtime, size=size)
                observe.record("memory.archive.skipped", data={
                    "session_id": sid, "reason": "low_value",
                    "turns": turns, "chars": chars, "min_turns": limits["min_user_turns"],
                    "min_chars": limits["min_chars"]})
                continue
            if not archive_budget_available():
                _log_archive(sid, "deferred", 0, mtime=mtime, size=size,
                             error="budget_exhausted", retry_at=next_retry_window())
                observe.record("memory.archive.budget_deferred", data={"session_id": sid})
                break
        snapshot = sess
        if private:
            # 保留原始消息下标与追踪关系，私有回合只记录排除原因，不复制原文或附件。
            snapshot = {key: value for key, value in sess.items() if key not in {"messages", "history"}}
            snapshot["messages"] = [
                {"role": row.get("role"), "trace_id": row.get("trace_id"), "excluded": "private_tool_turn"}
                if index in private else row for index, row in enumerate(rows)
            ]
        with observe.span("memory_archive", "archive_session", inputs=snapshot, label="source_session_snapshot",
                          data={"session_id": sid}) as archive:
            if not text.strip():
                _log_archive(sid, "empty_source", 0, mtime=mtime, size=size)
                if archive is not None:
                    archive.finish(data={"reason": "empty_source", "written": 0})
                continue
            link_session_replies(sid, (row for index, row in enumerate(rows) if index not in private
                                       and row.get("routing_text", row.get("content", "")) and not row.get("execution_error")))
            record_archive_call(sid)
            try:
                items = extract(text) or []
            except observe.EvidenceError:
                raise
            except Exception as e:  # noqa: BLE001 — 单个会话提取失败不影响其余；记失败并退避
                logger.warning("归档会话失败: %s", e)
                _log_archive(sid, "failed", 0, mtime=mtime, size=size, error=str(e)[:255])
                if archive is not None:
                    archive.finish(status="failed", error_code=type(e).__name__, data={"stage": "extraction"})
                continue
            observe.record("memory.archive.proposals", items, label="extracted_memory_proposals")
            saved_ids: list[int] = []
            saved_keys: set[str] = set()
            for position, item in enumerate(items):
                if len(saved_ids) >= limits["max_items_per_session"]:
                    observe.record("memory.archive.item_skipped", data={"index": position, "reason": "over_limit"})
                    continue
                raw_content = item.get("content")
                if not raw_content:
                    observe.record("memory.archive.item_skipped", data={"index": position, "reason": "empty_content"})
                    continue
                try:
                    confidence = int(item.get("confidence", 100))
                except (TypeError, ValueError):
                    confidence = 100
                if confidence < limits["min_confidence"]:
                    observe.record("memory.archive.item_skipped", data={
                        "index": position, "reason": "low_confidence", "confidence": confidence})
                    continue
                key = content_key(str(raw_content))
                if key in saved_keys:
                    observe.record("memory.archive.item_skipped", data={"index": position, "reason": "duplicate_content"})
                    continue
                try:
                    duplicated = get_db("live").execute(
                        "SELECT id FROM agent_knowledge WHERE deleted_at IS NULL "
                        "AND (content_key=%s OR content=%s) LIMIT 1",
                        (key, str(raw_content).strip()))
                except Exception:  # noqa: BLE001 — 查重失败不阻断归档
                    duplicated = []
                if duplicated:
                    observe.record("memory.archive.item_skipped", data={
                        "index": position, "reason": "duplicate_content",
                        "existing_memory_id": duplicated[0]["id"]})
                    continue
                try:
                    kid = save_knowledge(item.get("kind", "summary"), raw_content,
                                         item.get("stock_code", ""), item.get("tags", ""),
                                         source_session=str(sess.get("id", "")), source="archivist",
                                         fact_scope=item.get("fact_scope", "") or "")
                except ValueError:
                    observe.record("memory.archive.item_skipped", data={"index": position, "reason": "invalid_content"})
                    continue
                saved_ids.append(kid)
                saved_keys.add(key)
                observe.record("memory.archive.item_saved", data={"index": position, "memory_id": kid})
            n += len(saved_ids)
            _log_archive(sid, "archived" if saved_ids else "empty", len(saved_ids),
                         mtime=mtime, size=size)
            if archive is not None:
                archive.finish(data={"written": len(saved_ids), "memory_ids": saved_ids, "proposals": len(items)})
    return n


def _recent_sessions(limit: int, *, include_skipped: bool = False) -> list[dict]:
    """按修改时间倒序取至多 `limit` 个「未归档或已变化」的会话（含正文）。

    对话会话以 JSONL 存储（`chat_api._SESSION_DIR`）：首行是 meta，其后每行是
    一条消息。**必须走 `_load_session_messages` 读正文** —— 不能调
    `chat_api.list_sessions()`：那是 Flask 视图函数，返回 `Response` 而非
    `list[dict]`，且其载荷只有会话摘要（key/title/msg_count），不含消息。

    先按目录元数据与归档日志过滤，再加载正文，避免为了找一条未归档会话
    读取全部文件；也不设固定候选窗口，旧会话不会饿死。
    """
    try:
        from client.app.chat_api import _SESSION_DIR, _load_session_messages
    except Exception as e:  # noqa: BLE001 — 会话模块不可用不应让归档崩掉
        logger.debug("读取会话模块失败: %s", e)
        observe.record("memory.archive.read_failed", data={"stage": "session_module", "error_kind": type(e).__name__})
        return []

    try:
        if not _SESSION_DIR.is_dir():
            observe.record("memory.archive.no_session_directory")
            return []
        files = sorted(_SESSION_DIR.glob("*.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError as e:
        logger.debug("扫描会话目录失败: %s", e)
        observe.record("memory.archive.read_failed", data={"stage": "session_listing", "error_kind": type(e).__name__})
        return []

    state = _archive_state()
    archived = _archived_session_index()
    sessions: list[dict] = []
    for fpath in files:
        if len(sessions) >= limit:
            break
        try:
            stat = fpath.stat()
        except OSError:
            continue
        sid = fpath.stem
        if not _session_needs_archive(sid, stat.st_mtime_ns, stat.st_size, state, archived,
                                      include_skipped=include_skipped):
            continue
        try:
            meta, msgs = _load_session_messages(sid)
            from client.app.chat_access import LOCAL
            if (meta or {}).get("principal", LOCAL.key) != LOCAL.key:
                continue
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 单个坏文件不影响其余；记失败退避
            logger.warning("读取会话失败(%s): %s", fpath.name, e)
            _log_archive(sid, "failed", 0, mtime=stat.st_mtime_ns, size=stat.st_size,
                         error=str(e)[:255])
            observe.record("memory.archive.read_failed", data={"session_id": sid, "error_kind": type(e).__name__})
            continue
        if not msgs:
            _log_archive(sid, "empty_source", 0, mtime=stat.st_mtime_ns, size=stat.st_size)
            observe.record("memory.archive.session_skipped", data={"session_id": sid, "reason": "no_readable_messages"})
            continue
        for msg in msgs:
            msg.pop("agent_reasoning", None)
        sessions.append({
            "id": str((meta or {}).get("key") or sid),
            "messages": msgs,
            "_source_mtime": stat.st_mtime_ns,
            "_source_size": stat.st_size,
        })
    observe.record("memory.archive.session_candidates", data={
        "scanned": len(files),
        "session_ids": [str(session.get("id", "")) for session in sessions],
    })
    return sessions



def _session_text(sess: dict, *, private: set[int] | None = None) -> str:
    """使用对话提供给模型的文本，避免把仅供用户阅读的外部内容送入归档模型。"""
    from client.app.chat_evidence import private_history_scope

    msgs = sess.get("messages") or sess.get("history") or []
    if private is None:
        private, _ = private_history_scope(msgs)
    parts = []
    selected = []
    skipped = []
    for index, m in enumerate(msgs):
        if index in private:
            skipped.append({"index": index, "reason": "private_tool_turn"})
            continue
        if m.get("execution_error"):
            skipped.append({"index": index, "reason": "execution_error"})
            continue
        role = m.get("role", "")
        content = m.get("routing_text", m.get("content", ""))
        if content:
            parts.append(f"[{role}] {content}")
            selected.append({"index": index, "field": "routing_text" if "routing_text" in m else "content"})
        else:
            skipped.append({"index": index, "reason": "empty_content"})
    text = "\n".join(parts)
    observe.record("memory.archive.source_context", text, label="assembled_archive_source",
                   data={"selected": selected, "skipped": skipped})
    return text


_EXTRACT_SYSTEM = (
    "你是投研知识抽取器。从用户与助手的对话中提取**可长期沉淀**的内容："
    "用户自己的观点与偏好、明确的交易规则、复盘教训、已确认的结论。"
    "忽略寒暄、重复提问、工具返回的原始行情数据。"
    "只返回 JSON 数组，每项形如 "
    '{"kind": "insight|rule|lesson|summary", "content": "...", '
    '"stock_code": "600519.SH 或空", "tags": "逗号分隔", '
    '"fact_scope": "portfolio|none", "confidence": 0-100 的整数}。'
    "fact_scope 只在内容描述**当前持仓/仓位/账户盈亏等会随交易变化的事实**时填 portfolio，"
    "规则、教训、偏好等长期有效内容填 none。"
    "没有可沉淀内容时返回 []，不要输出任何解释文字。"
)


def _llm_extract(text: str) -> list[dict]:
    """默认提取器：调 LLM 从会话文本抽取知识 JSON（spec 43 §3.2）"""
    from client.services.llm_client import call_llm

    prompt = text[:6000]
    with observe.span("memory_stage", "archive_extract", inputs={"system": _EXTRACT_SYSTEM, "user": prompt},
                      label="actual_archive_prompt", data={"input_chars": len(text), "delivered_chars": len(prompt),
                                                           "max_input_chars": 6000}) as stage:
        raw = call_llm(_EXTRACT_SYSTEM, prompt, max_tokens=1024)
        items = _parse_knowledge_json(raw)
        if stage is not None:
            stage.finish(data={"parsed_items": len(items)})
        return items


def _archive_state() -> dict[str, dict]:
    """读取归档日志索引：session_id → 状态行。"""
    try:
        rows = get_db("live").execute(
            "SELECT session_id, outcome, source_mtime, source_size, attempts, next_retry_at "
            "FROM agent_memory_archive_log")
    except Exception as e:  # noqa: BLE001 — 日志表不可用时按未处理处理
        logger.warning("读取归档日志失败: %s", e)
        return {}
    return {str(row["session_id"]): dict(row) for row in rows}


def _archived_session_index() -> dict[str, int]:
    """历史上已产出知识、但日志表上线前没有记录来源的会话 → 最近记忆 id。"""
    try:
        rows = get_db("live").execute(
            "SELECT source_session, MAX(id) AS memory_id FROM agent_knowledge "
            "WHERE source_session<>'' GROUP BY source_session")
    except Exception as e:  # noqa: BLE001
        logger.warning("读取已归档会话失败: %s", e)
        return {}
    return {str(row["source_session"]): int(row["memory_id"]) for row in rows}


def _session_needs_archive(session_id: str, mtime_ns: int, size: int,
                           state: dict[str, dict], archived: dict[str, int],
                           *, include_skipped: bool = False) -> bool:
    """会话是否需要归档：未处理、文件已变化，或失败/延后到期。

    `include_skipped=True`（手动归档）时，价值门槛跳过的会话也允许强制再处理。
    """
    record = state.get(session_id)
    if record is not None and record.get("outcome") == "skipped_low_value" and include_skipped:
        return True
    if record is None:
        if session_id in archived:
            observe.record("memory.archive.dedupe", data={
                "session_id": session_id, "outcome": "legacy_archived",
                "memory_id": archived.get(session_id)})
            return False
        return True
    if record.get("outcome") in ("failed", "deferred"):
        retry_at = record.get("next_retry_at")
        if retry_at is not None and retry_at > datetime.now():
            observe.record("memory.archive.dedupe", data={
                "session_id": session_id, "outcome": "retry_backoff"})
            return False
        return True
    unchanged = (record.get("source_mtime") == mtime_ns
                 and record.get("source_size") == size)
    if unchanged:
        observe.record("memory.archive.dedupe", data={
            "session_id": session_id,
            "outcome": "hit" if session_id in archived else "unchanged",
            "memory_id": archived.get(session_id),
        })
        return False
    return True


def _log_archive(session_id: str, outcome: str, item_count: int, *,
                 mtime: int | None = None, size: int | None = None,
                 error: str | None = None, retry_at: datetime | None = None) -> None:
    """记录会话处理结果；失败按 60s×2^(attempts-1) 退避，上限 24h。"""
    if not session_id:
        return
    attempts = 0
    next_retry = None
    if outcome == "failed":
        try:
            rows = get_db("live").execute(
                "SELECT attempts FROM agent_memory_archive_log WHERE session_id=%s", (session_id,))
            attempts = (int(rows[0]["attempts"]) if rows else 0) + 1
        except Exception:  # noqa: BLE001 — 读不到就按首次失败处理
            attempts = 1
        delay = min(60 * (2 ** min(attempts - 1, 16)), 86400)
        next_retry = datetime.now() + timedelta(seconds=delay)
    elif outcome == "deferred":
        try:
            rows = get_db("live").execute(
                "SELECT attempts FROM agent_memory_archive_log WHERE session_id=%s", (session_id,))
            attempts = int(rows[0]["attempts"]) if rows else 0
        except Exception:  # noqa: BLE001
            attempts = 0
        next_retry = retry_at or next_retry_window()
    try:
        get_db("live").execute_update(
            "INSERT INTO agent_memory_archive_log "
            "(session_id, outcome, item_count, source_mtime, source_size, attempts, next_retry_at, last_error) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE outcome=VALUES(outcome), item_count=VALUES(item_count), "
            "source_mtime=VALUES(source_mtime), source_size=VALUES(source_size), "
            "attempts=VALUES(attempts), next_retry_at=VALUES(next_retry_at), "
            "last_error=VALUES(last_error)",
            (session_id, outcome, int(item_count), mtime, size, attempts, next_retry,
             (error or None)))
    except Exception as e:  # noqa: BLE001
        logger.warning("写入归档日志失败(%s): %s", session_id, e)


def _parse_knowledge_json(raw: str) -> list[dict]:
    """从 LLM 输出解析知识 JSON 数组（容错：截取首个 [...]）"""
    if not raw:
        observe.record("memory.archive.parse_failed", data={"reason": "empty_response"})
        return []
    s = raw.strip()
    if "```" in s:
        s = s.split("```")[1].replace("json", "", 1).strip() if "```" in s else s
    start, end = s.find("["), s.rfind("]")
    if start < 0 or end <= start:
        observe.record("memory.archive.parse_failed", data={"reason": "no_json_array"})
        return []
    try:
        data = json.loads(s[start:end + 1])
    except (ValueError, TypeError) as e:
        observe.record("memory.archive.parse_failed", data={"reason": "invalid_json", "error_kind": type(e).__name__})
        return []
    items = [item for item in data if isinstance(item, dict)]
    observe.record("memory.archive.parsed", data, label="archive_json_array", data={"retained_count": len(items)})
    return items


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    # 向量是内部字段：MEDIUMBLOB 既不可 JSON 序列化，也不该出现在 API 载荷里
    d.pop("embedding", None)
    d.pop("fact_hash", None)  # 事实指纹是实现细节，不对外暴露
    for key in ("created_at", "expires_at", "deleted_at"):
        if d.get(key) is not None:
            d[key] = str(d[key])
    return d


def _snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """保存这次实际读到的记忆版本及向量指纹。"""
    memory = _row(row)
    blob = row.get("embedding")
    if blob is not None:
        memory["embedding_sha256"] = sha256(blob).hexdigest()
    content = json.dumps(memory, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {"memory": memory, "snapshot_sha256": sha256(content).hexdigest()}
