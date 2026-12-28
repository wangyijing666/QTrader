"""Reranker：检索结果重排（spec 89 §2.4.3）

| 实现 | `name` | 说明 |
|---|---|---|
| `NoOpReranker`（**默认**） | `noop` | 按 `hit.score` 降序截断 `top_k`，置 `rerank_score = score`。**没有重排也能跑通混合检索** |
| `SiliconFlowReranker`（**已选主力**） | `siliconflow` | POST 硅基流动 `/v1/rerank`（**扁平** `query` / `documents` / `top_n` 形状，Jina/Cohere 风格），取 `results[].relevance_score` 回填 |
| `DashScopeReranker` | `dashscope` | POST 百炼**原生**重排端点（`input.query` / `input.documents` 形状，非扁平形状），取 `output.results[].relevance_score` 回填 |
| `LocalBGEReranker` | `local_bge` | `BAAI/bge-reranker-v2-m3`，依赖 torch，**可选安装** |

**不可用语义**：任一实现不可用 → 抛 `RerankerUnavailable`；调用方回退 `NoOpReranker`
并打 warning，`trace.reranker` 记**实际生效者**（不是配置里那个）。

**实测**：`qwen3.7-text-rerank`（`demo/_probe_rag_embedding_batch.py`）对 2/10/30/50 篇
均返回 200，50 篇 ≈ 1.2s，稳定返回 `relevance_score`。
`BAAI/bge-reranker-v2-m3`（硅基流动，2026-10-18 真机）同样返回 200，分数已归一化到
`[0, 1]`（命中 0.9999 / 弱相关 0.203 / 无关 1.6e-05），满足 spec 90 §2.4 的量纲契约。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:  # 仅为类型标注；运行时避免与 vector_store 循环导入
    from client.services.rag.vector_store import Hit

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0


class RerankerUnavailable(RuntimeError):
    """该 reranker 当前不可用（端点非 200 / 超时 / 本地依赖缺失）"""


@runtime_checkable
class Reranker(Protocol):
    name: str

    def rerank(self, query: str, hits: list[Any], top_k: int = 5) -> list[Any]: ...


# ══ NoOpReranker（默认）══════════════════════════════════════════════

class NoOpReranker:
    """不重排：按 `score` 降序截断，`rerank_score` 直接等于 `score`"""

    name = "noop"

    def rerank(self, query: str, hits: list[Any], top_k: int = 5) -> list[Any]:
        from dataclasses import replace

        ordered = sorted(hits, key=lambda h: h.score, reverse=True)
        return [replace(h, rerank_score=float(h.score)) for h in ordered[:max(1, top_k)]]


# ══ SiliconFlowReranker（硅基流动 / Jina 风格**扁平**端点）════════════

class SiliconFlowReranker:
    """硅基流动重排：body 是扁平 `{"model", "query", "documents", "top_n"}`

    与 `DashScopeReranker` 的**唯一实质差异**是请求体没有 `input` 嵌套层、
    响应走顶层 `results`（而不是 `output.results`）—— 两家的形状不通用，
    所以是独立实现而不是换配置项（2026-10-18 真机实测确认）。
    """

    name = "siliconflow"

    def __init__(self, *, base_url: str = "", api_key: str = "", model: str = "",
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url or ""
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def rerank(self, query: str, hits: list[Any], top_k: int = 5) -> list[Any]:
        from dataclasses import replace

        from client.infra.execution_evidence import EvidenceError
        from client.infra.model_evidence import post_provider_json

        if not hits:
            return []
        if not self.base_url or not self.api_key:
            raise RerankerUnavailable("缺少 base_url 或 api_key（rag.rerank 未配置齐全）")
        top_n = max(1, min(int(top_k), len(hits)))
        body = {"model": self.model, "query": query,
                "documents": [h.text for h in hits], "top_n": top_n}
        try:
            resp = post_provider_json(
                self.base_url, headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                body=body, timeout=self.timeout, name=self.name, kind="rerank",
            )
        except EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001
            raise RerankerUnavailable(f"重排请求失败: {type(e).__name__}: {e}") from e
        if resp.status_code != 200:
            raise RerankerUnavailable(
                f"重排端点返回 {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except Exception as e:  # noqa: BLE001
            raise RerankerUnavailable(f"重排响应不是 JSON: {e}") from e
        results = payload.get("results") or []
        if not results:
            raise RerankerUnavailable("重排返回空 results（疑似模型名不对）")

        out: list[Any] = []
        for item in results:
            idx = item.get("index")
            if not isinstance(idx, int) or not (0 <= idx < len(hits)):
                continue
            score = item.get("relevance_score")
            out.append(replace(hits[idx],
                               rerank_score=float(score) if score is not None else 0.0))
        if not out:
            raise RerankerUnavailable("重排结果无法与输入对齐（index 缺失或越界）")
        out.sort(key=lambda h: h.rerank_score, reverse=True)
        return out[:top_n]


# ══ DashScopeReranker（百炼原生重排）══════════════════════════════════

class DashScopeReranker:
    """百炼重排：body 是 `{"model", "input": {"query", "documents"}, "parameters": {...}}`"""

    name = "dashscope"

    def __init__(self, *, base_url: str = "", api_key: str = "", model: str = "",
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url or ""
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def rerank(self, query: str, hits: list[Any], top_k: int = 5) -> list[Any]:
        from dataclasses import replace

        from client.infra.execution_evidence import EvidenceError
        from client.infra.model_evidence import post_provider_json

        if not hits:
            return []
        if not self.base_url or not self.api_key:
            raise RerankerUnavailable("缺少 base_url 或 api_key（rag.rerank 未配置齐全）")
        top_n = max(1, min(int(top_k), len(hits)))
        body = {"model": self.model,
                "input": {"query": query, "documents": [h.text for h in hits]},
                "parameters": {"top_n": top_n, "return_documents": False}}
        try:
            resp = post_provider_json(
                self.base_url, headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                body=body, timeout=self.timeout, name=self.name, kind="rerank",
            )
        except EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001
            raise RerankerUnavailable(f"重排请求失败: {type(e).__name__}: {e}") from e
        if resp.status_code != 200:
            raise RerankerUnavailable(
                f"重排端点返回 {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except Exception as e:  # noqa: BLE001
            raise RerankerUnavailable(f"重排响应不是 JSON: {e}") from e
        results = (payload.get("output") or {}).get("results") or []
        if not results:
            raise RerankerUnavailable("重排返回空 results（疑似模型名不对）")

        out: list[Any] = []
        for item in results:
            idx = item.get("index")
            if not isinstance(idx, int) or not (0 <= idx < len(hits)):
                continue
            score = item.get("relevance_score")
            out.append(replace(hits[idx],
                               rerank_score=float(score) if score is not None else 0.0))
        if not out:
            raise RerankerUnavailable("重排结果无法与输入对齐（index 缺失或越界）")
        out.sort(key=lambda h: h.rerank_score, reverse=True)
        return out[:top_n]


# ══ LocalBGEReranker（可选安装）══════════════════════════════════════

class LocalBGEReranker:
    name = "local_bge"

    def __init__(self, *, model_path: str = "BAAI/bge-reranker-v2-m3") -> None:
        try:
            from FlagEmbedding import FlagReranker  # type: ignore[import-not-found]
        except Exception as e:  # noqa: BLE001
            raise RerankerUnavailable(
                f"[local_bge] 缺少依赖（pip install FlagEmbedding torch）: "
                f"{type(e).__name__}: {e}") from e
        self._model = FlagReranker(model_path, use_fp16=True)

    def rerank(self, query: str, hits: list[Any], top_k: int = 5) -> list[Any]:
        from dataclasses import replace

        if not hits:
            return []
        pairs = [[query, h.text] for h in hits]
        scores = self._model.compute_score(pairs, normalize=True)
        if isinstance(scores, float):
            scores = [scores]
        scored = [replace(h, rerank_score=float(s)) for h, s in zip(hits, scores)]
        scored.sort(key=lambda h: h.rerank_score, reverse=True)
        return scored[:max(1, top_k)]


# ══ 工厂 ═════════════════════════════════════════════════════════════

def rerank_config() -> dict:
    """`rag.rerank` 归一化（展开 `${VAR}`；缺失 → provider=noop）"""
    from client.services.rag.embedding import _expand_env, load_rag_config

    raw = load_rag_config().get("rerank")
    raw = raw if isinstance(raw, dict) else {}
    return {
        "provider": str(raw.get("provider") or "noop"),
        "base_url": str(_expand_env(raw.get("base_url") or "")),
        "api_key": str(_expand_env(raw.get("api_key") or "")),
        "model": str(raw.get("model") or ""),
        "local_model": str(raw.get("local_model") or "BAAI/bge-reranker-v2-m3"),
        "timeout": float(raw.get("timeout") or DEFAULT_TIMEOUT),
    }


def get_reranker(name: str | None = None) -> Reranker:
    """按配置或显式 `name` 构造；不可用时**由调用方**回退 `NoOpReranker`"""
    cfg = rerank_config()
    chosen = (name or cfg["provider"] or "noop").strip().lower()
    if chosen == "noop":
        return NoOpReranker()
    if chosen == "siliconflow":
        return SiliconFlowReranker(base_url=cfg["base_url"], api_key=cfg["api_key"],
                                   model=cfg["model"], timeout=cfg["timeout"])
    if chosen == "dashscope":
        return DashScopeReranker(base_url=cfg["base_url"], api_key=cfg["api_key"],
                                 model=cfg["model"], timeout=cfg["timeout"])
    if chosen == "local_bge":
        return LocalBGEReranker(model_path=cfg["local_model"])
    raise RerankerUnavailable(
        f"未知 rerank provider: {chosen!r}（可选 noop/siliconflow/dashscope/local_bge）")


def safe_rerank(query: str, hits: list[Any], top_k: int = 5,
                reranker: Reranker | None = None) -> tuple[list[Any], str]:
    """带降级的重排：失败自动回退 `NoOpReranker`

    返回 `(重排结果, 实际生效的 reranker 名)` —— 后者要写进
    `trace.reranker`，**记录实际生效者而不是配置里那个**（spec 写死）。
    """
    from client.infra import execution_evidence as observe

    rk = reranker
    if rk is None:
        try:
            rk = get_reranker()
        except RerankerUnavailable as e:
            logger.warning("[RAG] reranker 构造失败，回退 noop: %s", e)
            observe.record("rag.rerank.instantiation_failed", data={"error_kind": type(e).__name__})
            rk = NoOpReranker()
    try:
        observe.record("rag.rerank.selection", data={
            "provider": rk.name, "model": getattr(rk, "model", None),
            "candidate_count": len(hits), "will_call_reranker": bool(hits) and rk.name != NoOpReranker.name,
        })
        return rk.rerank(query, hits, top_k), rk.name
    except RerankerUnavailable as e:
        logger.warning("[RAG] reranker %s 不可用，回退 noop: %s", rk.name, e)
        observe.record("rag.rerank.failure", data={"provider": rk.name, "error_kind": type(e).__name__,
                                                 "actual_followup": NoOpReranker.name})
        return NoOpReranker().rerank(query, hits, top_k), NoOpReranker.name
