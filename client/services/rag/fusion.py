"""多路检索结果融合（spec 89 §2.5）

- **`rrf`（默认）**：`score(d) = Σ_i 1 / (k + rank_i(d))`，`rank` 从 **1** 起；
  未出现在某一路的文档**不计该路贡献**（不是记 0 分再平均，那样会稀释）
- **`weighted`**（保留供消融对比）：各路线性 min-max 归一化后加权，
  `alpha` = BM25 权重，向量权重 = `1 - alpha`
- **`fuse`**：按配置选模式并对 `fused_limit` 截断的统一入口

RRF 的好处是**不需要两路分数可比**（BM25 分与余弦分量纲不同），
只用排名，因此在「关键词 + 向量」这种混合场景比加权和稳。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Sequence

RRF_K = 60
WEIGHTED_ALPHA = 0.5
DEFAULT_LIMIT = 80


def rrf(lists: Sequence[Sequence[Any]], k: int = RRF_K,
        limit: int | None = DEFAULT_LIMIT) -> list[Any]:
    """Reciprocal Rank Fusion：只用排名，不用原始分数

    `k` 越大越平滑（弱化头部名次差异）；spec 写死默认 `k=60`。
    """
    if k <= 0:
        raise ValueError("k 必须为正整数")
    scores: dict[int, float] = {}
    first: dict[int, Any] = {}
    for hits in lists:
        for rank, hit in enumerate(hits, start=1):
            cid = int(hit.chunk_id)
            if cid not in first:
                first[cid] = hit
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    out = [replace(first[cid], score=float(sc)) for cid, sc in ordered]
    return out[:limit] if limit else out


def _minmax(values: list[float]) -> list[float]:
    """min-max 归一化到 [0, 1]；全同分时**在列者一律记 1.0**（出现即最优）"""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-12:
        return [1.0] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def weighted(lists: Sequence[Sequence[Any]], alpha: float = WEIGHTED_ALPHA,
             limit: int | None = DEFAULT_LIMIT) -> list[Any]:
    """各路 min-max 归一化后加权求和：`alpha * bm25 + (1-alpha) * vector`

    `lists[0]` 视为 BM25 路、`lists[1]` 视为向量路（多于两路时按顺序交替缺省为
    等权，实际只会用到两路）。**只出现在一路的文档**，另一路贡献为 0。
    """
    if not 0.0 <= alpha <= 1.0:
        raise ValueError("alpha 必须在 [0, 1] 内")
    scores: dict[int, float] = {}
    first: dict[int, Any] = {}
    for idx, hits in enumerate(lists):
        if not hits:
            continue
        norm = _minmax([float(h.score) for h in hits])
        weight = alpha if idx == 0 else (1.0 - alpha)
        for hit, nv in zip(hits, norm):
            cid = int(hit.chunk_id)
            if cid not in first:
                first[cid] = hit
            scores[cid] = scores.get(cid, 0.0) + weight * nv
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    out = [replace(first[cid], score=float(sc)) for cid, sc in ordered]
    return out[:limit] if limit else out


def fuse(lists: Sequence[Sequence[Any]], *, mode: str = "rrf", rrf_k: int = RRF_K,
         alpha: float = WEIGHTED_ALPHA, limit: int | None = DEFAULT_LIMIT) -> list[Any]:
    """按 `rag.retrieval.fusion` 选模式；未知模式抛 `ValueError`（不静默兜底）"""
    chosen = (mode or "rrf").strip().lower()
    if chosen == "rrf":
        return rrf(lists, k=rrf_k, limit=limit)
    if chosen == "weighted":
        return weighted(lists, alpha=alpha, limit=limit)
    raise ValueError(f"未知 fusion 模式: {mode!r}（可选 rrf / weighted）")
