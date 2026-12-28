"""EmbeddingProvider：文本向量化（spec 89 §2.4.1）

三个实现（写死在契约里）：

| 实现 | `name` | `dim` | 用途 |
|---|---|---|---|
| `GatewayEmbedding` | `gateway` / `dashscope` / `siliconflow` | 配置项 | POST `{base_url}/embeddings`（OpenAI 兼容）。**百炼与硅基流动走的都是这个类**，只是 base_url/密钥/模型换成独立配置 |
| `LocalBGEEmbedding` | `local_bge` | 1024 | BGE-M3 本地推理，**可选安装**（依赖 torch），import 失败即不可用 |
| `FakeEmbedding` | `fake` | 64 | 确定性哈希向量，**测试专用** |

**关键不可用语义**（spec 写死）：
- 网关非 200 / 超时 / **维度与配置不符** / 本地依赖缺失 → 抛 `EmbeddingUnavailable`
- 调用方按 `rag.on_embedding_unavailable`（默认 `keywords`）降级为纯关键词检索
- **任何路径都不返回零向量、不返回全同向量**

**两个实测得出的硬约束**（`demo/_probe_rag_embedding_batch.py`，2026-10-17）：
1. 百炼 `qwen3.7-text-embedding-flash` 的**批量硬上限是 20**（>20 直接
   `400 batch size is invalid, it should not be larger than 20.`）→ 配置大于 20
   时**自动切分成 ≤20 的小批**并 warning，绝不整批发出去；
2. 对话网关（`model.base_url`）**没有任何 embedding 模型**（`/embeddings` 404），
   所以 embedding 必须有自己的 `base_url`/`api_key`，不能复用 `model` 段。
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from typing import Any, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

# 实测硬上限：百炼 >20 直接 400（见模块 docstring）
MAX_BATCH = 20
DEFAULT_TIMEOUT = 30.0
FAKE_DIM = 64
LOCAL_BGE_DIM = 1024
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class EmbeddingUnavailable(RuntimeError):
    """该 provider 当前不可用（网关非 200 / 超时 / 维度不符 / 本地依赖缺失）"""


@runtime_checkable
class EmbeddingProvider(Protocol):
    name: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


# ══ 配置读取 ═════════════════════════════════════════════════════════

def _expand_env(value: Any) -> Any:
    """展开 `${VAR}`（缺失 → 空串，由调用方判定不可用）

    约定与 spec 88 的 `mcp_client._expand_str` 一致：只读 `os.environ`，
    不自行加载 `.env`；**日志里绝不打印展开后的值**。
    """
    import os

    if not isinstance(value, str):
        return value
    return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)


def load_rag_config() -> dict:
    """读 `settings.yaml` 的 `rag` 段（缺失/异常 → 空 dict，不抛）"""
    try:
        from client.services.app_config import section

        return section("rag")
    except Exception as e:  # noqa: BLE001
        logger.warning("[RAG] 读取配置失败，按未配置处理: %s", e)
        return {}


def embedding_config() -> dict:
    """`rag.embedding` 归一化：展开 `${VAR}`、收敛 batch、判 dim"""
    raw = load_rag_config().get("embedding")
    raw = raw if isinstance(raw, dict) else {}
    batch = raw.get("batch", MAX_BATCH)
    try:
        batch = int(batch)
    except (TypeError, ValueError):
        batch = MAX_BATCH
    if batch <= 0 or batch > MAX_BATCH:
        logger.warning("[RAG] rag.embedding.batch=%s 超出实测硬上限（1~%d），"
                       "已自动按 %d 分批（百炼 >20 会直接 400）",
                       raw.get("batch"), MAX_BATCH, MAX_BATCH)
        batch = MAX_BATCH
    dim = raw.get("dim", LOCAL_BGE_DIM)
    try:
        dim = int(dim)
    except (TypeError, ValueError):
        dim = LOCAL_BGE_DIM
    return {
        "provider": str(raw.get("provider") or "fake"),
        "base_url": str(_expand_env(raw.get("base_url") or "")).rstrip("/"),
        "api_key": str(_expand_env(raw.get("api_key") or "")),
        "model": str(raw.get("model") or ""),
        "dim": dim,
        "batch": batch,
        "timeout": float(raw.get("timeout") or DEFAULT_TIMEOUT),
        "concurrency": int(raw.get("concurrency") or 4),
    }


# ══ FakeEmbedding（测试专用，规则写死在 spec）══════════════════════════

class FakeEmbedding:
    """确定性哈希向量，**测试专用**

    生成规则（spec 89 §2.4.1 写死）：`digest = sha256(text).digest()`；
    第 `i` 维取 `digest[i % 32]`，映射 `(b/255.0)*2-1`；最后 L2 归一化。
    同文本同向量、不同文本向量不同（不保证语义相似——它只验通路，不出数）。
    """

    name = "fake"
    dim = FAKE_DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            digest = hashlib.sha256(str(text).encode("utf-8")).digest()
            vec = [(digest[i % 32] / 255.0) * 2.0 - 1.0 for i in range(self.dim)]
            out.append(_l2_normalize(vec))
        return out


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        # 全零只有在输入恒定时才可能出现；给一个确定性的非零向量，
        # 以满足「任何路径都不返回零向量」的硬约束
        logger.warning("[RAG] 归一化遇到零范数，改用确定性兜底向量")
        return [1.0 / math.sqrt(len(vec))] * len(vec)
    return [v / norm for v in vec]


# ══ GatewayEmbedding（OpenAI 兼容：gateway / dashscope 共用）════════════

class GatewayEmbedding:
    """走 OpenAI 兼容的 `/embeddings` 端点

    `provider` 取 `dashscope` 或 `gateway` 时都用这个类，区别只在配置
    （百炼的兼容模式：`https://dashscope.aliyuncs.com/compatible-mode/v1`）。
    """

    def __init__(self, *, name: str = "gateway", base_url: str = "",
                 api_key: str = "", model: str = "", dim: int = LOCAL_BGE_DIM,
                 batch: int = MAX_BATCH, timeout: float = DEFAULT_TIMEOUT,
                 concurrency: int = 1) -> None:
        self.name = name
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.batch = min(batch, MAX_BATCH) if batch > 0 else MAX_BATCH
        self.timeout = timeout
        # indexer 读这个值决定并发切片数（实测 4 并发 ≈45 条/秒 vs 串行 6.7 条/秒）
        self.concurrency = max(1, int(concurrency or 1))

    # ── 内部：单批请求 ──
    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        from client.infra.execution_evidence import EvidenceError
        from client.infra.model_evidence import post_provider_json

        if not self.base_url or not self.api_key:
            raise EmbeddingUnavailable(
                f"[{self.name}] 缺少 base_url 或 api_key（rag.embedding 未配置齐全）")
        url = f"{self.base_url}/embeddings"
        # **不发 `dimensions`**：它是 OpenAI text-embedding-3 系列特有的裁剪参数，
        # 跨 provider 不通用 —— 硅基流动的 bge-m3 收到它会直接 400
        # （code 20015「参数非法」，2026-10-18 真机复现）。`dim` 只用于**本地校验**
        # 返回向量长度（见下），不参与请求；于是"配置 dim 与模型不符"由本地报错，
        # 而不是让服务端悄悄裁剪。
        body: dict[str, Any] = {"model": self.model, "input": list(texts)}
        try:
            resp = post_provider_json(
                url, headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                body=body, timeout=self.timeout, name=self.name, kind="embedding",
            )
        except EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 网络异常一律视为不可用
            raise EmbeddingUnavailable(f"[{self.name}] 请求失败: {type(e).__name__}: {e}") from e
        if resp.status_code != 200:
            raise EmbeddingUnavailable(
                f"[{self.name}] /embeddings 返回 {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
        except Exception as e:  # noqa: BLE001
            raise EmbeddingUnavailable(f"[{self.name}] 响应不是 JSON: {e}") from e
        items = payload.get("data") or []
        if len(items) != len(texts):
            raise EmbeddingUnavailable(
                f"[{self.name}] 返回条数不符：期望 {len(texts)}，实际 {len(items)}")
        vectors: list[list[float]] = []
        for item in items:
            vec = item.get("embedding") or []
            if len(vec) != self.dim:
                raise EmbeddingUnavailable(
                    f"[{self.name}] 维度不符：配置 dim={self.dim}，实际 {len(vec)}"
                    "（检查 rag.embedding.dim 与模型是否匹配）")
            vectors.append([float(x) for x in vec])
        return vectors

    def embed(self, texts: list[str]) -> list[list[float]]:
        """按 `batch`（≤20）分批请求；任一批失败即抛 `EmbeddingUnavailable`"""
        if not texts:
            return []
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            out.extend(self._embed_batch(list(texts[i:i + self.batch])))
        return out


# ══ LocalBGEEmbedding（可选安装）══════════════════════════════════════

class LocalBGEEmbedding:
    """BGE-M3 本地推理（依赖 torch / FlagEmbedding，**可选安装**）

    未安装时构造即抛 `EmbeddingUnavailable` —— 绝不静默返回零向量。
    本机实测只剩 2.1 GB 可用内存，故**不是主力**（见 spec §2.1.1 被否选项）。
    """

    name = "local_bge"
    dim = LOCAL_BGE_DIM

    def __init__(self, *, model_path: str = "BAAI/bge-m3") -> None:
        try:
            from FlagEmbedding import BGEM3FlagModel  # type: ignore[import-not-found]
        except Exception as e:  # noqa: BLE001
            raise EmbeddingUnavailable(
                f"[local_bge] 缺少依赖（pip install FlagEmbedding torch）: "
                f"{type(e).__name__}: {e}") from e
        self._model = BGEM3FlagModel(model_path, use_fp16=True)

    def embed(self, texts: list[str]) -> list[list[float]]:
        res = self._model.encode(list(texts), batch_size=8, max_length=8192)
        dense = res["dense_vecs"]
        return [[float(x) for x in row] for row in dense]


# ══ 工厂 ═════════════════════════════════════════════════════════════

_PROVIDERS = ("fake", "gateway", "dashscope", "siliconflow", "local_bge")


def get_embedding_provider(name: str | None = None) -> EmbeddingProvider:
    """按配置或显式 `name` 构造 provider

    `name` 省略时读 `settings.yaml` 的 `rag.embedding.provider`（缺失 → `fake`）。
    **不可用时抛 `EmbeddingUnavailable`**（不返回零向量、不静默降级）。
    """
    cfg = embedding_config()
    chosen = (name or cfg["provider"] or "fake").strip().lower()
    if chosen not in _PROVIDERS:
        raise EmbeddingUnavailable(f"未知 embedding provider: {chosen!r}（可选 {_PROVIDERS}）")
    if chosen == "fake":
        return FakeEmbedding()
    if chosen == "local_bge":
        return LocalBGEEmbedding()
    # gateway / dashscope 共用同一个类
    return GatewayEmbedding(name=chosen, base_url=cfg["base_url"], api_key=cfg["api_key"],
                            model=cfg["model"], dim=cfg["dim"], batch=cfg["batch"],
                            timeout=cfg["timeout"], concurrency=cfg["concurrency"])
