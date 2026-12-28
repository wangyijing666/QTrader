"""延迟分位查询（spec 92 §2.2 / §2.3）

动机：`client/infra/metrics.py` 早已把 Agent 端到端 / LLM / 工具三类延迟采集为
Prometheus **Histogram + buckets**，但 `/metrics`（`client/app/server.py:160`）只吐
原始文本，**没有任何分位查询能力** —— 所以「P95 是多少」这个问题此前无法回答。

本模块补齐这一层，**纯 Python 实现，不依赖 Prometheus Server / Grafana**：

    histogram_quantile(q, buckets)   →  与 Prometheus histogram_quantile 同口径的线性插值
    read_histogram(metric_name, ...) →  从 REGISTRY 读出桶累积计数（可按标签分组）
    quantiles(metric, window="all")  →  spec 92 §2.4 的 data 载荷

**窗口语义（重要，不许含糊）**：进程内 Histogram 是**自指标创建起累计**，没有时间维度。
`window` 本期只接受 `"all"`，其余一律 `ValueError`（由 API 层转 400）——**禁止静默降级为
累计数**，那会让前端把「进程启动至今」当成「最近 N 分钟」，属可信度事故。

**桶边界不硬编码**：一律从 REGISTRY 的 `le` 读出。带标签的 Histogram 在**零观测**时
在 REGISTRY 里完全不可见（实测 `collect()` 返回空 samples），此时回退读指标对象自身的
`_upper_bounds` —— 与 `metrics.py` 构造 Histogram 时传的 `buckets=` 是同一份来源，
改 buckets 接口自动跟随，不会漂移。

**任何异常不得冒泡**（对齐 `client/services/llm_client.py` 与 `client/app/chat_budget.py`
的「失败即降级」立场）：REGISTRY 读取异常 → 返回空态载荷，不抛、不 500。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

INF = float("inf")

#: 对外暴露的三个可查询指标：短名 → Prometheus 指标名
SUPPORTED_METRICS: dict[str, str] = {
    "agent": "qtrader_agent_request_duration_seconds",
    "llm": "qtrader_llm_latency_seconds",
    "tool": "qtrader_tool_execution_duration_seconds",
}

#: 分组标签：agent 无标签维度（None），llm 按 model，tool 按 tool_name
GROUP_BY_LABEL: dict[str, Optional[str]] = {"agent": None, "llm": "model", "tool": "tool_name"}

#: 各分位的建议样本下限（供前端提示「样本够不够」）
MIN_SAMPLES_RECOMMENDED: dict[str, int] = {"p50": 5, "p90": 20, "p95": 20, "p99": 100}

#: 低于该样本数即标 `low_sample`
LOW_SAMPLE_THRESHOLD: int = 20

#: 指标名 → `client/infra/metrics.py` 里的 Histogram 对象属性名（零观测时读桶边界用）
_METRIC_OBJECT_ATTR: dict[str, str] = {
    "qtrader_agent_request_duration_seconds": "_AGENT_DURATION",
    "qtrader_llm_latency_seconds": "_LLM_LATENCY",
    "qtrader_tool_execution_duration_seconds": "_TOOL_DURATION",
}

NO_SAMPLE_NOTE = "无样本"

# 指标注册表：模块级名字，测试可 monkeypatch 成独立 CollectorRegistry（避免全局单例污染）
from prometheus_client import REGISTRY  # noqa: E402  （放在常量后，便于读者先看到契约）


# ── 分位计算（纯函数） ──

def histogram_quantile(q: float, buckets: Sequence[tuple[float, float]]) -> Optional[float]:
    """与 Prometheus `histogram_quantile` 同口径的线性插值分位。

    Args:
        q: 分位，取值 (0, 1]
        buckets: `[(le, cumulative_count), ...]`，按 `le` 升序、累积计数单调不减，
            末位约定为 `le = float("inf")`。中间缺失 `+Inf` 桶时按「无上界信息」处理。

    Returns:
        分位值；桶为空 / 总计数为 0 → `None`。

    注意：观测全部落在最大桶之外时返回**最后一个有限桶上界** —— 这是**下界而非真值**，
    调用方必须同时看 `capped` 标记（见 `quantiles`）。
    """
    if not buckets:
        return None

    total = buckets[-1][1]
    if total <= 0:
        return None

    rank = q * total

    # 只在有限桶里找（末位 +Inf 桶不参与插值）
    b: Optional[int] = None
    for i in range(len(buckets) - 1):
        if buckets[i][1] >= rank:
            b = i
            break

    if b is None:
        # rank 落在 +Inf 桶区间 → 回退到最后一个有限桶的上界（下界语义）
        if len(buckets) >= 2:
            return float(buckets[-2][0])
        return None

    if b == 0 and buckets[0][0] <= 0:
        return float(buckets[0][0])

    bucket_start = float(buckets[b - 1][0]) if b > 0 else 0.0
    bucket_end = float(buckets[b][0])
    prev_cum = buckets[b - 1][1] if b > 0 else 0.0
    count_in_bucket = buckets[b][1] - prev_cum
    rank_in_bucket = rank - prev_cum
    if count_in_bucket <= 0:
        return bucket_end
    return bucket_start + (bucket_end - bucket_start) * rank_in_bucket / count_in_bucket


#: 别名（方案 Phase 2 以 `quantile()` 表述）
quantile = histogram_quantile


def _falls_in_overflow(q_value: float, buckets: Sequence[tuple[float, float]]) -> bool:
    """`histogram_quantile` 是否走了 +Inf 回退分支（即 `capped` 的定义）"""
    if not buckets:
        return False
    total = buckets[-1][1]
    if total <= 0:
        return False
    rank = q_value * total
    for i in range(len(buckets) - 1):
        if buckets[i][1] >= rank:
            return False
    return True


# ── REGISTRY 读取 ──

def _bounds_from_object(metric_name: str) -> list[float]:
    """零观测时从 Histogram 对象自身取有限桶上界（与 `buckets=` 同源，非硬编码）"""
    try:
        from client.infra import metrics as metrics_mod

        obj = getattr(metrics_mod, _METRIC_OBJECT_ATTR.get(metric_name, ""), None)
        raw = getattr(obj, "_upper_bounds", None) or []
        return [float(b) for b in raw if float(b) != INF]
    except Exception as e:  # noqa: BLE001 — 桶边界拿不到不应影响主流程
        logger.warning("[QUANTILE] 读取桶边界失败(%s): %s", metric_name, e)
        return []


def _parse_le(raw: Any) -> Optional[float]:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _iter_samples(metric_name: str):
    """遍历 REGISTRY 里属于该指标的 sample（`_bucket` / `_count` / `_sum`）"""
    prefix = metric_name + "_"
    for metric in REGISTRY.collect():
        for sample in getattr(metric, "samples", ()) or ():
            if getattr(sample, "name", "").startswith(prefix):
                yield sample


def _ordered_buckets(bmap: dict[float, float], finite_bounds: list[float]) -> list[tuple[float, float]]:
    """把 {le: cum} 整理成升序 `[(le, cum), ...]`（含 +Inf）；无观测时用 0 累积占位"""
    if not bmap:
        return [(le, 0.0) for le in finite_bounds] + [(INF, 0.0)]
    return [(le, bmap[le]) for le in sorted(bmap.keys())]


def read_histogram(metric_name: str, group_by: Optional[str] = None) -> dict:
    """从 REGISTRY 读出某指标的桶累积计数。

    Args:
        metric_name: Prometheus 指标名（见 `SUPPORTED_METRICS`）
        group_by: 分组标签名；`None` 表示只给总量（不产出 `groups`）

    Returns:
        `{"metric_name", "buckets": [(le, cum), ...], "count": int, "sum": float,
          "samples": int, "groups": [{"group_key", "buckets", "count", "sum", "samples"}, ...]}`

        多标签维度时 `buckets` / `count` / `sum` 是**跨标签求和后的聚合直方图**
        （对 Histogram 而言，逐 `le` 累加累积计数即为聚合）。

    Raises:
        Exception: REGISTRY 读取异常会向上抛（由 `quantiles` 统一降级，便于区分故障）
    """
    finite_bounds = _bounds_from_object(metric_name)

    agg_map: dict[float, float] = {}
    agg_count = 0.0
    agg_sum = 0.0
    per_group: dict[str, dict[str, Any]] = {}

    for sample in _iter_samples(metric_name):
        labels = dict(getattr(sample, "labels", None) or {})
        key = str(labels.get(group_by, "")) if group_by else ""
        slot = per_group.setdefault(key, {"buckets": {}, "count": 0.0, "sum": 0.0})
        value = float(sample.value)

        if sample.name == metric_name + "_bucket":
            le = _parse_le(labels.get("le"))
            if le is None:
                continue
            slot["buckets"][le] = slot["buckets"].get(le, 0.0) + value
            agg_map[le] = agg_map.get(le, 0.0) + value
        elif sample.name == metric_name + "_count":
            slot["count"] += value
            agg_count += value
        elif sample.name == metric_name + "_sum":
            slot["sum"] += value
            agg_sum += value

    groups: list[dict[str, Any]] = []
    if group_by:
        for key, slot in per_group.items():
            groups.append({
                "group_key": key,
                "buckets": _ordered_buckets(slot["buckets"], finite_bounds),
                "count": int(slot["count"]),
                "sum": slot["sum"],
                "samples": int(slot["count"]),
            })
        # 排序写死：samples 降序 → group_key 字典序升序（避免前端顺序抖动）
        groups.sort(key=lambda g: (-g["samples"], g["group_key"]))

    return {
        "metric_name": metric_name,
        "buckets": _ordered_buckets(agg_map, finite_bounds),
        "count": int(agg_count),
        "sum": agg_sum,
        "samples": int(agg_count),
        "groups": groups,
    }


# ── 对外载荷 ──

def _start_ts() -> Optional[float]:
    try:
        from client.infra import metrics as metrics_mod

        ts = getattr(metrics_mod, "METRICS_START_TS", None)
        return float(ts) if ts else None
    except Exception:  # noqa: BLE001
        return None


def started_at() -> tuple[Optional[str], Optional[float]]:
    """指标累计起点 `(since, since_ts)` —— 分位与成本两个载荷共用，避免两处口径漂移。

    `METRICS_START_TS` 为 `None`（指标从未初始化）→ `(None, None)`，**不编造时间**。
    """
    ts = _start_ts()
    if ts is None:
        return None, None
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"), ts


def _window_payload(metric: str, window: str) -> dict:
    """窗口载荷（spec 92）：从 MySQL 明细表按窗口聚合，不走累计直方图"""
    from client.infra.metrics_window import store
    from client.services.agent_call_storage import MetricReadError

    metric_name = SUPPORTED_METRICS[metric]
    group_by = GROUP_BY_LABEL[metric]
    try:
        payload = store.query(metric, window, group_by=group_by)
    except (ValueError, MetricReadError):
        raise  # 非法窗口与明细读取失败分别由接口返回 400 和 500。
    except Exception as e:  # noqa: BLE001 — 查询失败降级空态，不冒泡
        logger.warning("[QUANTILE] 窗口查询失败(%s/%s)，降级空态: %s",
                       metric, window, e)
        payload = {
            "metric": metric, "metric_name": metric_name, "window": window,
            "window_semantics": ("rolling_window" if window != "all"
                                 else "cumulative_all_time"),
            "since": None, "since_ts": None, "unit": "seconds",
            "samples": 0, "count": 0, "sum": 0.0,
            "p50": None, "p90": None, "p95": None, "p99": None,
            "groups_by": group_by, "group_label": group_by, "groups": [],
            "capped": False, "low_sample": True, "truncated": False,
            "note": NO_SAMPLE_NOTE,
        }
    payload["metric_name"] = metric_name
    payload["unit"] = "seconds"
    payload["buckets"] = [
        le for le, _cum in _ordered_buckets({}, _bounds_from_object(metric_name))
        if le != INF
    ]
    payload["min_samples_recommended"] = dict(MIN_SAMPLES_RECOMMENDED)
    payload["group_label"] = group_by
    payload["groups_by"] = group_by
    payload["note"] = None if payload.get("count") else NO_SAMPLE_NOTE
    for group in payload.get("groups", []):
        group.setdefault("metric", metric)
        group.setdefault("group_label", group_by)
        group.setdefault("low_sample",
                         int(group.get("samples", 0)) < LOW_SAMPLE_THRESHOLD)
        group.setdefault("note", None if group.get("samples") else NO_SAMPLE_NOTE)
    return payload


def quantiles(metric: str, *, window: str = "all") -> dict:
    """返回指定指标的分位载荷（spec 92 §2.4 的 `data` 字段）。

    Args:
        metric: `agent` | `llm` | `tool`
        window: `all`（库内全部历史）或 `5m` / `1h` / `24h` / `7d`

    数据源统一为 MySQL 明细表（`agent_llm_call` / `agent_tool_call` /
    `agent_conversation`），分位用原始样本 nearest-rank 精确计算；
    Prometheus 累计直方图仍供 `/metrics` 文本端点使用，不再参与看板查询。

    Raises:
        ValueError: 非法 `metric` 或 `window`（文案写死，由 API 层转 400）
    """
    if metric not in SUPPORTED_METRICS:
        raise ValueError("metric 必须是 agent|llm|tool")
    return _window_payload(metric, window)


def snapshot(window: str = "all") -> dict:
    """三个指标一次取全（看板首屏用，省三次往返；语义同 `quantiles`）"""
    return {m: quantiles(m, window=window) for m in SUPPORTED_METRICS}


__all__ = [
    "SUPPORTED_METRICS",
    "GROUP_BY_LABEL",
    "MIN_SAMPLES_RECOMMENDED",
    "LOW_SAMPLE_THRESHOLD",
    "histogram_quantile",
    "quantile",
    "read_histogram",
    "quantiles",
    "snapshot",
]
