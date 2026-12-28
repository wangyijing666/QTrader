"""模型清单与价格自动获取（spec 102）

设置页「当前模型」的模型名改为下拉选择，价格可选自动填充。两条数据通道职责不同：

- **上游 `/models`**（OpenAI 兼容）：只给模型 id，是「一键获取模型列表」的唯一真源。
  拿当前 Base URL + API Key 去问，因此天然支持用户换任何兼容网关。
- **models.dev**：第三方 registry，给 id **和价格**，但价格单位是**美元/百万 tokens**。
  项目价格体系固定 CNY，故换算后写入。

数据源分开是刻意的：上游不提供价格，registry 不保证与用户网关的可用性一致
（`deepseek-v4.1-flash-free` 在 registry 里有价、在上游却是 unavailable）。
两件事不要混为一谈——列表以**上游**为准，价格只是参考。

不变量：

1. **拿不到就不给价**：任何一条缺字段/非法值都跳过，绝不填 0 冒充「免费」；
2. 网络异常、超时、JSON 坏数据一律降级为空结果 + `reason`，**不抛**给调用方；
3. 汇率为正有限数才参与换算，否则回落默认值。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: models.dev 的完整 registry（约 6MB，含全部 provider）
REGISTRY_URL = "https://models.dev/api.json"
#: registry 里对应 opencode 网关的 provider 键
REGISTRY_PROVIDER = "opencode"
#: 网络超时：registry 有 6MB，给宽一点；上游 /models 很小
UPSTREAM_TIMEOUT = 15.0
REGISTRY_TIMEOUT = 30.0
#: USD→CNY 默认汇率；registry 给的是美元价，项目价格体系是人民币
DEFAULT_USD_CNY_RATE = 7.2


def _http_get_json(url: str, *, headers: Optional[dict] = None,
                   timeout: float = 30.0) -> Any:
    """GET 一个 JSON（**测试注入点**：单测 monkeypatch 本函数，不打真实网络）"""
    import httpx

    resp = httpx.get(url, headers=headers or {}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


@dataclass
class ModelList:
    """上游模型列表结果"""

    ok: bool = False
    models: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class RegistryPrices:
    """registry 价格结果；`models` 值是美元/百万 tokens"""

    ok: bool = False
    models: dict[str, dict[str, float]] = field(default_factory=dict)
    reason: str = ""


def list_upstream_models(base_url: str, api_key: str) -> ModelList:
    """向上游 `/models` 要可用模型 id 列表。

    Args:
        base_url: 形如 `https://opencode.ai/zen/go/v1`（末尾斜杠可容忍）
        api_key: 用于鉴权；为空也照样发（部分自建网关不校验）

    Returns:
        排序去重后的 `ModelList`；任何异常 → `ok=False` 且 `models=[]`
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ModelList(ok=False, reason="base_url 为空，无法获取模型列表")

    headers = {"Accept": "application/json"}
    key = str(api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"

    try:
        payload = _http_get_json(f"{base}/models", headers=headers,
                                 timeout=UPSTREAM_TIMEOUT)
    except Exception as e:  # noqa: BLE001 — 网络/鉴权失败一律降级，不抛给设置页
        logger.warning("[MODEL_CATALOG] 获取上游模型列表失败(%s): %s", base, e)
        return ModelList(ok=False, reason=f"获取模型列表失败：{type(e).__name__}: {e}")

    if not isinstance(payload, dict):
        return ModelList(ok=False, reason="上游返回格式异常（不是 JSON 对象）")

    raw_items = payload.get("data")
    if not isinstance(raw_items, list):
        return ModelList(ok=False, reason="上游返回缺少 data 数组")

    ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if model_id:
            ids.add(model_id)
    return ModelList(ok=True, models=sorted(ids))


def _positive_number(raw: Any) -> Optional[float]:
    """价格护栏：缺失 / 布尔 / 非数值 / NaN / 负数 → None（**0 是有效值**）"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value < 0:  # NaN 或负数
        return None
    return value


def fetch_registry_prices(provider: str = REGISTRY_PROVIDER,
                          url: str = REGISTRY_URL) -> RegistryPrices:
    """从 models.dev 取某个 provider 下**全部模型的价格**（美元/百万 tokens）。

    只收录三项都齐全的条目：缺 `input` 或 `output` 说明数据不完整，宁可不用；
    `cache_read` 允许缺失（部分模型无缓存价）。
    """
    try:
        payload = _http_get_json(url, timeout=REGISTRY_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        logger.warning("[MODEL_CATALOG] 获取价格 registry 失败: %s", e)
        return RegistryPrices(ok=False, reason=f"获取价格失败：{type(e).__name__}: {e}")

    if not isinstance(payload, dict):
        return RegistryPrices(ok=False, reason="价格 registry 返回格式异常")

    entry = payload.get(provider)
    if not isinstance(entry, dict):
        return RegistryPrices(ok=False, reason=f"价格 registry 中没有 provider：{provider}")

    raw_models = entry.get("models")
    if not isinstance(raw_models, dict):
        return RegistryPrices(ok=False, reason=f"provider {provider} 下没有 models")

    out: dict[str, dict[str, float]] = {}
    for name, item in raw_models.items():
        if not isinstance(item, dict):
            continue
        cost = item.get("cost")
        if not isinstance(cost, dict):
            continue
        inp = _positive_number(cost.get("input"))
        out_p = _positive_number(cost.get("output"))
        if inp is None or out_p is None:
            continue
        price: dict[str, float] = {
            "input": inp, "output": out_p, "currency": "USD",
        }
        cache_read = _positive_number(cost.get("cache_read"))
        if cache_read is not None:
            price["cache_read"] = cache_read
        out[str(name)] = price

    return RegistryPrices(ok=True, models=out)


def usd_to_cny(amount: Any, rate: Any = DEFAULT_USD_CNY_RATE) -> Optional[float]:
    """美元金额 → 人民币。

    - `amount` 非法（None / 负数 / 非数值）→ None，调用方据此**不写该字段**；
    - `rate` 非法（≤0 / NaN / 非数值）→ 回落 `DEFAULT_USD_CNY_RATE`，绝不产生负价。
    """
    value = _positive_number(amount)
    if value is None:
        return None
    effective_rate = _positive_number(rate)
    if effective_rate is None or effective_rate == 0:
        effective_rate = DEFAULT_USD_CNY_RATE
    return value * effective_rate


def build_pricing_entry(usd_price: dict[str, Any],
                        rate: Any = DEFAULT_USD_CNY_RATE) -> dict[str, float]:
    """registry 的美元价格 → 项目 `pricing` 里的**统一价**条目（CNY）。

    字段映射：
    - `input`       → `input_cache_miss_per_1m`（未命中缓存的输入价）
    - `cache_read`  → `input_cache_hit_per_1m`（命中缓存）
    - `output`      → `output_per_1m`

    `cache_read` 缺失时**不写该键**（前端留空），而不是填 0——否则看板会把
    「不知道」当成「免费」。
    """
    entry: dict[str, float] = {}
    miss = usd_to_cny(usd_price.get("input"), rate)
    if miss is not None:
        entry["input_cache_miss_per_1m"] = miss
    hit = usd_to_cny(usd_price.get("cache_read"), rate)
    if hit is not None:
        entry["input_cache_hit_per_1m"] = hit
    output = usd_to_cny(usd_price.get("output"), rate)
    if output is not None:
        entry["output_per_1m"] = output
    return entry
