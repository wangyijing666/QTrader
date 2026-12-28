"""混合检索服务层（spec 89 §2.5 / §2.6）

```
query
 ├─ BM25 路  → kb_chunk.ft_kb_chunk（ngram FULLTEXT）        → bm25_top_k = 50
 ├─ 向量路   → embedding(query) → vector_store.search        → vector_top_k = 50
 ├─ 融合     → rrf(lists, k=60)（默认）| weighted(alpha)     → fused_n <= 80
 └─ Rerank   → reranker.rerank(query, fused, top_k=5)        → reranked_n <= 5
```

**降级语义（写死）**：
- embedding 不可用 → **整条向量路跳过**（`vector_n = 0`），
  按 `rag.on_embedding_unavailable`：`keywords`（默认）→ 继续跑 BM25 并把
  `trace.provider` 记 `keywords_fallback`、`embedding_degraded = True`；`error` → `ok=False`
- FULLTEXT 索引不可用 → BM25 路退化为 `text LIKE '%kw%'`，`trace.bm25_mode` 记 `like`
- reranker 不可用 → 回退 `NoOpReranker`，`trace.reranker` 记**实际生效者**
- **任何路径都不返回零向量、不静默吞掉降级**

`items` 只含 `kb_chunk` 原文，**不做 LLM 摘要改写** —— 引用溯源要求文本可回查。
"""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import date, datetime
from hashlib import sha256
from typing import Any, Sequence

from client.infra import execution_evidence as observe
from client.services.rag import abstention
from client.services.rag.embedding import EmbeddingUnavailable, get_embedding_provider
from client.services.rag.fusion import fuse
from client.services.rag.reranker import safe_rerank
from client.services.rag.vector_store import Hit, get_vector_store

logger = logging.getLogger(__name__)

BM25_TOP_K = 50
VECTOR_TOP_K = 50
RERANK_TOP_K = 5
FUSED_LIMIT = 80
RRF_K = 60
WEIGHTED_ALPHA = 0.5
LIKE_MAX_KEYWORDS = 6
# 「AND 零命中 → 放宽 OR」的 INFO 日志上限（超出后降 debug，避免刷屏）
_OR_FALLBACK_LOG_LIMIT = 3
_OR_FALLBACK_LOGGED = 0

# ── 泛词剔除（2026-10-17 实测定位的性能主因）────────────────────────────
# 占全库比例 ≥ 它的词视为**泛词**，不进检索表达式。
#
# 为什么必须剔（实测）：
#   OR 表达式带上 `投资`(占全库 63%)、`盈利`(49.6%)、`评级`(48.7%)、`预测`(33.8%)
#   这类词后，候选集被撑到 **17151 条（≈整个库）**，MySQL 要逐条算 MATCH 相关度再排序：
#     不剔：候选 17151，耗时 **1.53s**
#     剔除：候选  2286，耗时 **0.034s**（**45×**，同样取回 50 条）
#   而这些词对区分度**毫无贡献** —— 它们几乎在每篇研报里都出现。
# 判据是**语料实测 DF**（比手写词表可靠），且剔的是「表达式」不是「停用词」。
BM25_MAX_DF_RATIO = 0.20
_DF_CACHE: dict[int, dict[str, int]] = {}
_N_CHUNK_CACHE: dict[int, int] = {}

# spec §2.5 写死的停用词（内置，不外置文件）
# 2026-10-17 实测补充：`多少` 出现在 207/270 条自然语言问题里，而研报正文几乎不写它；
# 因 `+` 是 AND 语义，只要带一个正文里不存在的词就**零命中** —— 实测 92% 的问题因此
# 一条都没召回。故补齐疑问词/功能词（spec 的「等」允许扩充）。
STOPWORDS = {
    "的", "了", "是", "和", "在", "有", "我", "你", "他", "她", "它", "这", "那",
    "什么", "怎么", "如何", "请问", "一下", "以及", "关于", "但是", "而且", "因为",
    "所以", "如果", "已经", "可以", "一个", "我们", "他们", "自己", "没有", "就是",
    "还是", "或者", "并且", "对于", "由于", "然后", "现在", "目前", "哪些", "是否",
    # ── 疑问词 / 量词（正文里不会出现，带上就把整条查询打死）──
    "多少", "多大", "多久", "哪", "哪里", "哪家", "哪日", "哪个", "哪天", "几",
    "吗", "呢", "呗", "怎么样", "怎样", "请问", "请", "其", "及", "或", "与",
    "等", "等等", "该", "本", "此", "各", "每", "为", "为多少", "分别是",
}


def total_chunks(db: Any) -> int:
    """全库 chunk 数（缓存；用于算「词占全库比例」）"""
    key = id(db)
    if key not in _N_CHUNK_CACHE:
        try:
            _N_CHUNK_CACHE[key] = int(
                db.execute("SELECT COUNT(*) AS n FROM kb_chunk")[0]["n"])
        except Exception:  # noqa: BLE001
            _N_CHUNK_CACHE[key] = 0
    return _N_CHUNK_CACHE[key]


def term_df(db: Any, term: str) -> int:
    """含 `term` 的 chunk 数（缓存；失败回落 0 = 当作泛词，宁可不带它）"""
    cache = _DF_CACHE.setdefault(id(db), {})
    if len(cache) > 20000:
        cache.clear()
    if term in cache:
        return cache[term]
    try:
        n = int(db.execute(
            "SELECT COUNT(*) AS n FROM kb_chunk c "
            "WHERE MATCH(c.text) AGAINST(%s IN BOOLEAN MODE)", (f"+{term}",))[0]["n"])
    except Exception:  # noqa: BLE001
        n = 0
    cache[term] = n
    return n


def select_terms(db: Any, words: Sequence[str],
                 max_df_ratio: float = BM25_MAX_DF_RATIO) -> list[str]:
    """剔掉**泛词**（占全库比例 ≥ `max_df_ratio`），至少保留最稀有的 1 个

    保留「至少 1 个」是为了不把查询变成空表达式。
    `db is None` → 不剔除（便于纯单测）。
    """
    if db is None or not words:
        return list(words)
    n = total_chunks(db)
    if n <= 0:
        return list(words)
    scored = [(term_df(db, w), i, w) for i, w in enumerate(words)]
    kept = [w for df_, _, w in scored if df_ / n < max_df_ratio]
    if kept:
        return kept
    return [min(scored, key=lambda t: (t[0], t[1]))[2]]


def build_search_expr(db: Any, words: Sequence[str]) -> str:
    """构造 FULLTEXT 检索表达式：**剔泛词后 AND 优先**（= spec §2.5 的逐个 `+`）

    ## 三次迭代的实测记录（别再走回头路）

    spec §2.5 原文「逐个前缀 `+`」（全 AND）对自然语言问题与 Agent 生成的长查询**会零命中**：
    查询「东山精密 002384 机构 评级 投资 逻辑 盈利 预测」各词命中
    19/937/9/622/9783/12653/821/9973/6790，而**全 `+` = 0**；`多少` 这类疑问词更曾让
    92% 的评测问题召回为空。所以 `bm25_search` **先 AND，零命中再退化为 `build_or_expr`**。

    期间试过两种「只给部分词加 `+`」的启发式，**都被实测否掉**：
      - 按 DF 选最稀有的 3 个：把 `看待`(DF=5) 选成必须词，而它与 `东山` 从不共现
        （`+看待 +东山` = 0）→ 仍零命中，且它非主题词，首条命中变成**涛涛车业**；
      - 再叠加「标题里出现过优先」：`看待` 恰好在 1 个策略研报标题里出现
        （"如何看待…"）→ 排序退回按 DF，又选错；还把「华恒生物」那例首条弄成「梅花生物」。

    **纯 OR 也试过，同样更差**（`data_version=ae49c77ae146`，300 条）：
      纯 OR       `Recall@5` **0.4926** / `Recall@1` **0.1556** / `MRR@10` 0.2978
      AND+退化OR  `Recall@5` **0.6111** / `Recall@1` **0.3630** / `MRR@10` 0.4732
    纯 OR 的 `Recall@1` 掉一半 —— 常见词被反复提及的文档会盖过真正对题的那条
    （实测症状：问华恒生物，首条是「梅花生物」）。

    **结论：spec 原文的 AND 优先是对的**；要修的是另外两件事 ——
    ① 日志噪音（已限流）② **泛词把候选集撑到全库、排序慢 45×**（见 `select_terms`）。
    """
    return build_boolean_expr(select_terms(db, words))


def build_or_expr(db: Any, words: Sequence[str]) -> str:
    """纯 OR 表达式（AND 零命中时的**放宽路径**，不是默认路径）

    同样**先剔泛词** —— 否则放宽这一步会匹配近全库、排序 1.5s+（实测 17151 条 vs 2286 条）。
    """
    return " ".join(select_terms(db, words))


def retrieval_config() -> dict:
    """`rag.retrieval` + `rag.abstention` + `rag.on_embedding_unavailable` 归一化

    `abstention` 是 spec 90 的 `AbstentionConfig`（已过护栏）；另三个 `abstention_*` /
    `t_low` / `t_floor` 是**兼容旧键**（既有调用方与测试直接读它们）。
    """
    from client.services.rag.embedding import load_rag_config

    raw = load_rag_config()
    r_raw = raw.get("retrieval")
    r = r_raw if isinstance(r_raw, dict) else {}
    ab_raw = raw.get("abstention")
    ab = abstention.load_abstention_config(ab_raw if isinstance(ab_raw, dict) else {})
    return {
        "bm25_top_k": int(r.get("bm25_top_k") or BM25_TOP_K),
        "vector_top_k": int(r.get("vector_top_k") or VECTOR_TOP_K),
        "fusion": str(r.get("fusion") or "rrf"),
        "rrf_k": int(r.get("rrf_k") or RRF_K),
        "weighted_alpha": float(r.get("weighted_alpha") or WEIGHTED_ALPHA),
        "rerank_top_k": int(r.get("rerank_top_k") or RERANK_TOP_K),
        "fused_limit": int(r.get("fused_limit") or FUSED_LIMIT),
        "on_embedding_unavailable": str(raw.get("on_embedding_unavailable") or "keywords"),
        "abstention": ab,
        "abstention_enabled": ab.enabled,
        "t_low": ab.t_low,
        "t_floor": ab.t_floor,
    }


# ══ 查询预处理（spec 三步写死）════════════════════════════════════════

def tokenize(query: str) -> list[str]:
    """`jieba.cut_for_search` → 去停用词 → 保留 `len(word) >= 2`（**保序去重**）

    **额外做一次子词去重**：`cut_for_search` 会同时给出 `氨基`/`氨基酸`、`销售`/`销售量`、
    `第三`/`第三季度` 这类重叠子词。因 `+` 是 AND 语义，保留短的那个只会白白收紧条件
    （短词通常已被长词覆盖），故**若某个词是另一个更长词的子串，则丢弃它**。
    这能显著减少「碎片词把整条查询打死」的情况（实测 `年立`、`大中` 这类跨词边界碎片虽
    不在此列，但重叠子词占多数）。
    """
    if not query or not query.strip():
        return []
    import jieba

    raw_words: list[str] = []
    for raw in jieba.cut_for_search(query):
        word = raw.strip()
        if not word or word in STOPWORDS or len(word) < 2:
            continue
        if word not in raw_words:
            raw_words.append(word)

    # 子词去重：被同批里更长的词包含 → 丢弃
    out: list[str] = []
    for w in raw_words:
        if any(w != other and w in other for other in raw_words):
            continue
        out.append(w)
    return out


def build_boolean_expr(words: list[str]) -> str:
    """每个词前缀 `+` 空格连接（`+` = 必须出现，IN BOOLEAN MODE）"""
    return " ".join(f"+{w}" for w in words)


# ══ BM25 路 ══════════════════════════════════════════════════════════

def _ensure_fts(db: Any) -> bool:
    from client.services.rag.indexer import _ensure_kb_fts

    return _ensure_kb_fts(db)


def _bm25_filters(filters: dict) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if filters.get("stock_code"):
        where.append("d.stock_code = %s")
        params.append(filters["stock_code"])
    if filters.get("source_types"):
        types = list(filters["source_types"])
        where.append(f"d.source_type IN ({', '.join(['%s'] * len(types))})")
        params.extend(types)
    if filters.get("date_from"):
        where.append("(d.published_at IS NULL OR d.published_at >= %s)")
        params.append(filters["date_from"])
    return where, params


def bm25_search(db: Any, query: str, top_k: int, filters: dict | None = None) -> tuple[list[Hit], str]:
    """返回 `(hits, mode)`；`mode ∈ {"fulltext", "like"}`

    FULLTEXT 不可用时降级 `LIKE`（写法参照 `client/services/news_storage.py:339-362`）。
    """
    filters = filters or {}
    words = tokenize(query)
    observe.record("rag.keyword.tokens", {"query": query, "tokens": words, "filters": filters},
                   label="keyword_query_prepared", data={"tokenizer": "jieba_search.v1", "limit": top_k})
    if not words:
        observe.record("rag.keyword.skipped", data={"reason": "no_tokens"})
        return [], "fulltext"
    where, params = _bm25_filters(filters)
    tail = (" AND " + " AND ".join(where)) if where else ""
    select = ("SELECT c.id AS chunk_id, c.doc_id, c.text, c.breadcrumb, c.seq, "
              "c.indexed_document_hash, c.char_start, c.char_end, c.index_run_id, "
              "d.source_type, d.source_id, d.content_hash AS document_hash, d.stock_code, d.title, d.url, d.published_at, "
              "JSON_UNQUOTE(JSON_EXTRACT(d.meta_json, '$.broker')) AS broker ")

    if _ensure_fts(db):
        expr = build_search_expr(db, words)
        sql = (select + ", MATCH(c.text) AGAINST(%s IN BOOLEAN MODE) AS score "
               "FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id "
               "WHERE MATCH(c.text) AGAINST(%s IN BOOLEAN MODE)" + tail +
               " ORDER BY score DESC, c.id LIMIT %s")
        try:
            observe.record("rag.keyword.query", {"expression": expr, "filters": filters},
                           label="fulltext_query", data={"mode": "fulltext", "limit": top_k})
            rows = db.execute(sql, (expr, expr, *params, int(top_k)))
            if not rows and len(words) > 1:
                # AND 零命中 → 放宽为纯 OR。
                #
                # **这是正常路径**（Agent 生成的多词查询几乎必然走到这里），所以只在前
                # 3 次打 INFO 提示、之后降到 DEBUG —— 否则会像 2026-10-17 那样把用户
                # 的「日志」页刷屏（1.5 小时内 14 条）。
                #
                # ⚠️ **但不要因为"日志安静"就以为没退化**：我曾把它降成 DEBUG，紧接着
                # 就在验证里误判成「不再退化」。要看真实发生率请用探针统计（见
                # `docs/2026-10-17-RAG拒答实测报告.md` 同目录的实验记录），别靠日志。
                global _OR_FALLBACK_LOGGED
                or_expr = build_or_expr(db, words)
                if _OR_FALLBACK_LOGGED < _OR_FALLBACK_LOG_LIMIT:
                    _OR_FALLBACK_LOGGED += 1
                    logger.info("[RAG] AND 过严零命中，已放宽为 OR（正常降级，后续同类只记 "
                                "debug）: %s", or_expr[:70])
                else:
                    logger.debug("[RAG] AND 过严零命中，放宽为 OR: %s", or_expr[:70])
                observe.record("rag.keyword.query", {"expression": or_expr, "filters": filters},
                               label="fulltext_query", data={"mode": "fulltext_or", "trigger": "zero_rows", "limit": top_k})
                rows = db.execute(sql, (or_expr, or_expr, *params, int(top_k)))
            return [_row_to_hit(r) for r in rows], "fulltext"
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 索引/语法异常一律降级 LIKE
            logger.warning("[RAG] FULLTEXT 检索失败，降级 LIKE: %s: %s", type(e).__name__, e)
            observe.record("rag.keyword.fulltext_error", data={"error_kind": type(e).__name__})

    # ── 降级：LIKE 只保证「出现过」，不保证排序质量（RRF 只用名次，故可接受）──
    kw = words[:LIKE_MAX_KEYWORDS]
    like_where = "(" + " OR ".join(["c.text LIKE %s"] * len(kw)) + ")"
    sql = (select + ", 0 AS score FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id "
           "WHERE " + like_where + tail + " ORDER BY c.id LIMIT %s")
    observe.record("rag.keyword.query", {"keywords": kw, "filters": filters},
                   label="like_query", data={"mode": "like", "limit": top_k})
    rows = db.execute(sql, tuple(f"%{w}%" for w in kw) + tuple(params) + (int(top_k),))
    return [_row_to_hit(r) for r in rows], "like"


def _row_to_hit(r: dict) -> Hit:
    return Hit(chunk_id=int(r["chunk_id"]), doc_id=int(r["doc_id"]), text=r["text"],
               score=float(r.get("score") or 0.0), breadcrumb=r.get("breadcrumb") or "",
               source={"source_type": r.get("source_type"),
                       "source_id": r.get("source_id"), "document_hash": r.get("document_hash"),
                       "chunk_sequence": r.get("seq"),
                       "indexed_document_hash": r.get("indexed_document_hash"), "index_run_id": r.get("index_run_id"),
                       "char_start": r.get("char_start"), "char_end": r.get("char_end"),
                       "stock_code": r.get("stock_code"), "title": r.get("title"),
                       "url": r.get("url"), "published_at": r.get("published_at"), "broker": r.get("broker")})


# ══ 结果映射（§2.6 契约）══════════════════════════════════════════════

def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _to_item(h: Hit) -> dict:
    src = h.source or {}
    source = {
        "type": src.get("source_type"),
        "stock_code": src.get("stock_code"),
        "title": src.get("title"),
        "url": src.get("url"),
        "published_at": _iso(src.get("published_at")),
    }
    broker = src.get("broker")
    if source["type"] == "report" and isinstance(broker, str) and broker.strip() not in {"", "null"}:
        source["broker"] = broker.strip()
    return {
        "chunk_id": int(h.chunk_id),
        "text": h.text,
        "score": float(h.score),
        "rerank_score": float(getattr(h, "rerank_score", 0.0) or 0.0),
        "breadcrumb": h.breadcrumb or "",
        "source": source,
    }


def _blank_trace() -> dict:
    return {"bm25_n": 0, "vector_n": 0, "fused_n": 0, "reranked_n": 0,
            "provider": "", "reranker": "noop", "bm25_mode": "fulltext",
            "embedding_degraded": False}


def _failure(msg: str, trace: dict | None = None) -> dict:
    """**失败体**（spec 90 §2.5 / §2.7-4）：`{ok: False, error: ...}`

    ⚠️ 这不是拒答：拒答 = 「检索到了但没依据」（`ok=True`、`verdict=abstain`、`items=[]`）；
    失败 = 「检索链路坏了」（embedding 不可用且配置为 error、融合异常、空 query）。
    两者**语义不同、不许混淆** —— 把链路故障报成"没找到依据"会让模型以为语料里真的没有。
    """
    return {"ok": False, "error": msg, "items": [], "trace": trace or _blank_trace()}


def _record_ranking(event: str, hits: list[Hit], *, score_kind: str, data: dict[str, Any]) -> str | None:
    """保存本轮排位、原文快照及当时可取得的文档来源。"""
    if observe.current_run() is None:
        return None
    return observe.record(event, _ranked_snapshots(hits), label="ranked_document_chunks",
                          data={"score_kind": score_kind, **data})


def _ranked_snapshots(hits: list[Hit]) -> list[dict[str, Any]]:
    return [{**_to_item(hit), "rank": rank, "doc_id": hit.doc_id, "source_snapshot": hit.source,
             "text_sha256": sha256(hit.text.encode("utf-8")).hexdigest()}
            for rank, hit in enumerate(hits, 1)]


# ══ 一次完整检索（放宽重检复用它）══════════════════════════════════════

def _retrieve(query: str, *, cfg: dict, db: Any, provider: Any, store: Any, reranker: Any,
              top_k: int, stock_code: str = "", date_from: str = "",
              min_score: float | None = None, source_type: str = "") -> tuple[list[Hit], dict, str | None]:
    """跑一遍 BM25 + 向量 + 融合 + 重排；返回 `(ranked, trace, error)`

    `min_score`：本次检索的**接受门槛**（放宽重检用；首次检索传 `None` = 不过滤）。
    按 spec 90 §2.3 的 `lower_threshold` 语义，门槛只用于**筛掉低分候选**，
    因此它只会让 `top1` 变小（甚至为空），不会凭空造出分数。
    """
    trace = _blank_trace()
    filters: dict = {}
    if stock_code:
        filters["stock_code"] = stock_code
    if date_from:
        filters["date_from"] = date_from
    if source_type:
        filters["source_types"] = [source_type]

    keyword_failed = vector_failed = False
    # ── BM25 路 ──
    try:
        bm25_hits, trace["bm25_mode"] = bm25_search(db, query, cfg["bm25_top_k"], filters)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 单路失败不整体失败
        logger.warning("[RAG] BM25 路异常，按空处理: %s: %s", type(e).__name__, e)
        observe.record("rag.keyword.failure", data={"error_kind": type(e).__name__})
        keyword_failed = True
        bm25_hits = []
    trace["bm25_n"] = len(bm25_hits)
    bm25_id = _record_ranking("rag.keyword.candidates", bm25_hits,
                              score_kind="mysql_boolean_relevance" if trace["bm25_mode"] == "fulltext" else "like_order",
                              data={"mode": trace["bm25_mode"], "failed": keyword_failed})

    # ── 向量路 ──
    vector_hits: list[Hit] = []
    try:
        provider = provider or get_embedding_provider()
        store = store or get_vector_store()
        with observe.span("rag_stage", "query_embedding", inputs={"query": query}, label="embedding_input",
                          data={"provider": getattr(provider, "name", None), "model": getattr(provider, "model", None)}) as embed:
            vec = provider.embed([query])[0]
            vector_id = embed.finish(vec, label="retrieval_query_vector", data={"dimension": len(vec)}) if embed else None
        vfilters = {}
        if stock_code:
            vfilters["stock_code"] = stock_code
        if date_from:
            vfilters["published_at_gte"] = date_from
        if source_type or cfg.get("source_types"):
            vfilters["source_type"] = source_type or cfg["source_types"]
        with observe.span("rag_stage", "vector_search", inputs=vfilters, label="vector_filters", data={
            "storage": type(store).__name__, "query_vector_payload_id": vector_id, "limit": cfg["vector_top_k"],
        }):
            vector_hits = store.search(vec, top_k=cfg["vector_top_k"], filters=vfilters or None)
        trace["provider"] = getattr(provider, "name", "")
    except observe.EvidenceError:
        raise
    except EmbeddingUnavailable as e:
        vector_failed = True
        observe.record("rag.vector.failure", data={"error_kind": type(e).__name__, "stage": "embedding"})
        trace["embedding_degraded"] = True
        trace["provider"] = "keywords_fallback"
        if cfg["on_embedding_unavailable"] == "error":
            logger.warning("[RAG] embedding 不可用且配置为 error: %s", e)
            return [], trace, f"embedding 不可用: {e}"
        logger.warning("[RAG] embedding 不可用，降级为纯关键词检索: %s", e)
    except Exception as e:  # noqa: BLE001 — 向量路异常也降级
        vector_failed = True
        observe.record("rag.vector.failure", data={"error_kind": type(e).__name__})
        trace["embedding_degraded"] = True
        trace["provider"] = "keywords_fallback"
        logger.warning("[RAG] 向量路异常，降级为纯关键词检索: %s: %s", type(e).__name__, e)
    trace["vector_n"] = len(vector_hits)
    vector_results_id = _record_ranking("rag.vector.candidates", vector_hits, score_kind="cosine_similarity",
                                       data={"failed": vector_failed, "provider": trace["provider"]})
    if keyword_failed and vector_failed:
        return [], trace, "关键词和向量检索均失败"

    # ── 融合 ──
    lists = [h for h in (bm25_hits, vector_hits) if h]
    try:
        fused = fuse(lists, mode=cfg["fusion"], rrf_k=cfg["rrf_k"],
                     alpha=cfg["weighted_alpha"], limit=cfg["fused_limit"])
    except Exception as e:  # noqa: BLE001
        logger.warning("[RAG] 融合失败: %s: %s", type(e).__name__, e)
        return [], trace, f"融合失败: {e}"
    trace["fused_n"] = len(fused)
    fused_chunks = {h.chunk_id for h in fused}
    fused_id = _record_ranking("rag.fusion.ranked", fused, score_kind=cfg["fusion"], data={
        "input_payload_ids": [x for x in (bm25_id, vector_results_id) if x],
        "deduplicated_chunks": sorted({h.chunk_id for h in bm25_hits} & {h.chunk_id for h in vector_hits}),
        "ordered_inputs": [[h.chunk_id for h in hits] for hits in lists],
        "truncated_chunk_ids": sorted({h.chunk_id for hits in lists for h in hits} - fused_chunks),
        "rrf_k": cfg["rrf_k"], "alpha": cfg["weighted_alpha"], "limit": cfg["fused_limit"],
    })

    # ── 重排（失败自动回退 noop，并如实记录实际生效者）──
    ranked, used = safe_rerank(query, fused, top_k=top_k, reranker=reranker)
    trace["reranker"] = used
    rank_id = _record_ranking("rag.rerank.ranked", ranked, score_kind="fusion_order" if used == "noop" else "rerank_score",
                              data={"input_payload_id": fused_id, "actual_reranker": used, "limit": top_k})
    if not trace["provider"]:
        trace["provider"] = "keywords_fallback" if trace["embedding_degraded"] else "none"
    if min_score is not None:
        before = len(ranked)
        original_ids = [h.chunk_id for h in ranked]
        ranked = [h for h in ranked
                  if float(getattr(h, "rerank_score", 0.0) or 0.0) >= float(min_score)]
        trace["min_score"] = float(min_score)
        trace["dropped_by_min_score"] = before - len(ranked)
        kept = {h.chunk_id for h in ranked}
        observe.record("rag.rerank.threshold", data={
            "input_payload_id": rank_id, "threshold": float(min_score),
            "removed_chunk_ids": [cid for cid in original_ids if cid not in kept],
        })
    trace["reranked_n"] = len(ranked)
    return ranked, trace, None


# ══ 主入口 ═══════════════════════════════════════════════════════════

def search_research_kb(query: str, top_k: int = RERANK_TOP_K, stock_code: str = "",
                       date_from: str = "", *, source_type: str = "", db: Any = None, provider: Any = None,
                       store: Any = None, reranker: Any = None,
                       cfg: dict | None = None) -> dict:
    """保存研究知识库的实际查询和独立的证据决策。"""
    tool = observe.current_span()
    with observe.span("retrieval", "research_kb", inputs={
        "query": query, "top_k": top_k, "stock_code": stock_code, "date_from": date_from,
        **({"source_type": source_type} if source_type else {}),
    }, label="retrieval_request") as retrieval:
        result, adopted, attempt_payload_id = _search(query, top_k, stock_code, date_from, db=db, provider=provider,
                                                       store=store, reranker=reranker, cfg=cfg, source_type=source_type)
        if retrieval is not None:
            snapshots = _ranked_snapshots(adopted)
            accepted_id = retrieval.record("rag.decision.accepted", snapshots, label="accepted_research_chunks",
                                            data={"source_payload_id": attempt_payload_id, "verdict": result.get("verdict")})
            if tool is not None and accepted_id:
                retrieval.run.rag.accept(tool.span_id, accepted_id, snapshots)
            retrieval.finish(result, label="retrieval_evidence_decision",
                             status="succeeded" if result.get("ok") else "failed",
                             data={"verdict": result.get("verdict"), "reason": result.get("reason")})
        return result


def _search(
    query: str, top_k: int, stock_code: str, date_from: str, *,
    db: Any, provider: Any, store: Any, reranker: Any, cfg: dict | None, source_type: str = "",
) -> tuple[dict[str, Any], list[Hit], str | None]:
    """混合检索主入口，返回 §2.6 结果契约（**不抛**；链路异常记 `ok=False`）

    `provider` / `store` / `reranker` 可注入（测试用 fake，故 pytest 不打网络）。
    判定走 `abstention.decide`（spec 90 的**单一真源**：runner / 工具 / API 都复用它，
    不在这里另写一份阈值判断）；放宽重检通过注入的 `retry` 回调复用本函数内部的 `_retrieve`。
    """
    if not query or not query.strip():
        return _failure("query 不能为空"), [], None

    cfg = cfg or retrieval_config()
    if db is None:
        from client.services.local_db import get_db

        db = get_db("live")

    top_k = max(1, min(int(top_k), 20))          # spec §2.7：夹取 1~20
    stock_code = stock_code or ""
    date_from = date_from or ""

    def run_attempt(
        label: str, attempt_query: str, lower_date: str, min_score: float | None,
    ) -> tuple[list[Hit], dict, str | None, str | None]:
        with observe.span("retrieval_attempt", label, inputs={
            "query": attempt_query, "stock_code": stock_code, "date_from": lower_date, "min_score": min_score,
            "top_k": top_k, **({"source_type": source_type} if source_type else {}),
        }, label="effective_retrieval_parameters") as attempt:
            hits, facts, error = _retrieve(
                attempt_query, cfg=cfg, db=db, provider=provider, store=store, reranker=reranker,
                top_k=top_k, stock_code=stock_code, date_from=lower_date, min_score=min_score,
                **({"source_type": source_type} if source_type else {}),
            )
            receipt = attempt.finish(
                {"trace": facts, "returned_chunk_ids": [hit.chunk_id for hit in hits], "error": error},
                label="retrieval_attempt_result", status="failed" if error else "succeeded",
            ) if attempt is not None else None
            return hits, facts, error, receipt

    ranked, trace, err, initial_receipt = run_attempt("initial", query, date_from, None)
    if err:
        return _failure(err, trace), [], initial_receipt

    evidence = {"ok": True, "items": [_to_item(h) for h in ranked], "trace": trace}
    ab_cfg = cfg.get("abstention")
    if not isinstance(ab_cfg, abstention.AbstentionConfig):
        ab_cfg = abstention.load_abstention_config()
    observe.record("rag.decision.rules", asdict(ab_cfg), label="abstention_rules", data={"version": "spec90"})

    relaxed_rank: list[Hit] = []
    relaxed_receipt: str | None = None

    def _retry(attempt: dict) -> dict:
        nonlocal relaxed_rank, relaxed_receipt
        r2, t2, e2, relaxed_receipt = run_attempt("relaxed", attempt.get("query") or query,
                                                   attempt.get("date_from") or "", attempt.get("min_score"))
        relaxed_rank = r2
        if e2:
            return {"ok": False, "items": [], "trace": t2}
        return {"ok": True, "items": [_to_item(h) for h in r2], "trace": t2}

    result = abstention.decide(evidence, ab_cfg, query=query, stock_code=stock_code, date_from=date_from, retry=_retry)
    if result.get("verdict") != "answer":
        return result, [], relaxed_receipt or initial_receipt
    return (result, relaxed_rank, relaxed_receipt) if result.get("relaxed") else (result, ranked, initial_receipt)
