"""LLM Token 成本计量（spec 92 §2.6 / §2.7）

动机：`client/infra/metrics.py` 已经在记 `qtrader_llm_token_usage_total{model,direction}`，
但**没有任何成本口径** —— 「Token 成本下降 xx%」这句话此前无法回答。

本模块只做一件事：把 token 计数换算成金额。**关键的诚实约束**：

    未配置单价的模型 → 返回 `None` 并标注 `pricing_missing`；
    **绝不返回 0.0、绝不用任何默认价、绝不用其他模型的价**。

宁可说「没配价」，也不要编一个数字 —— 成本数字一旦失真，整条改造收益的论证就失信了。

单价表外置在 `client/settings.yaml` 的 `model.pricing`（纯新增键，既有键语义不变），
**必须由人工按供应商公开价目表填入**，并在基线文档记录来源与取值日期。
`pricing` 段缺失或为 `{}` 是**合法初始状态**：所有模型一律 `pricing_missing`。

本模块**只读**：只读 `settings.yaml` 与 REGISTRY，不写文件、不写库、不改配置。
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "settings.yaml"

#: 未配置单价的标记（前端/报告据此显示「单价未配置」而不是 0 元）
PRICING_MISSING = "pricing_missing"

#: 已知的 token 方向（`qtrader_llm_token_usage_total` 的 `direction` 标签）
_KNOWN_DIRECTIONS = ("input", "output")

#: 默认币种（`model.pricing_currency` 缺失时回落）
DEFAULT_CURRENCY = "CNY"

#: 默认时区（峰谷计费）
DEFAULT_TIMEZONE = "Asia/Shanghai"

#: 默认高峰日：周一至周五（0=周一）
DEFAULT_PEAK_DAYS = (0, 1, 2, 3, 4)

#: 成本精度
COST_ROUND = 6

# 指标注册表：模块级名字，测试可 monkeypatch（与 client/infra/quantile.py 同一手法）
from prometheus_client import REGISTRY  # noqa: E402

_TOKEN_METRIC = "qtrader_llm_token_usage_total"


# ── settings 读取 ──

def _load_settings_model() -> dict:
    """读取 `client/settings.yaml` 的 `model` 段（**测试注入点**）。

    任何异常 → 返回 `{}`（等同于「没配价」，而不是崩掉看板）。
    """
    try:
        import yaml  # type: ignore[import-untyped]  # 项目未装 types-PyYAML（既有模块同此）

        if not SETTINGS_PATH.exists():
            return {}
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return cfg.get("model", {}) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[LLM_COST] 读取 settings.yaml 失败: %s", e)
        return {}


def _parse_price(raw: Any) -> Optional[float]:
    """单价护栏：缺失 / 非数值 / NaN / 负数 / 布尔 → None（该模型视为未配置）"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(value) or math.isinf(value) or value < 0:
        return None
    return value


def _price_per_1m(entry: dict, *keys: str) -> Optional[float]:
    """按 key 顺序取 per_1m 单价；旧 per_1k 键兼容换算"""
    for key in keys:
        value = _parse_price(entry.get(key))
        if value is not None:
            return value
    return None


def _price_block(entry: dict) -> dict:
    """统一价 / 峰谷价块 → 三项 per_1m 单价（缺失为 None）"""
    block = {
        "cache_hit": _price_per_1m(entry, "input_cache_hit_per_1m", "cache_hit_per_1m"),
        "cache_miss": _price_per_1m(entry, "input_cache_miss_per_1m",
                                    "input_per_1m", "cache_miss_per_1m"),
        "output": _price_per_1m(entry, "output_per_1m"),
    }
    # 旧格式：input_per_1k / output_per_1k（没有缓存命中价）
    if block["cache_miss"] is None:
        legacy_in = _parse_price(entry.get("input_per_1k"))
        block["cache_miss"] = None if legacy_in is None else legacy_in * 1000.0
    if block["output"] is None:
        legacy_out = _parse_price(entry.get("output_per_1k"))
        block["output"] = None if legacy_out is None else legacy_out * 1000.0
    return block


def _parse_clock(raw: Any) -> Optional[dt_time]:
    """`"09:00"` → `datetime.time`；非法返回 None"""
    try:
        hour, minute = str(raw).strip().split(":")[:2]
        return datetime.strptime(f"{int(hour):02d}:{int(minute):02d}", "%H:%M").time()
    except Exception:
        return None


def _parse_periods(raw: Any) -> list[dict]:
    """解析高峰时段列表；缺省用DeepSeek 官方 `09:00-12:00` / `14:00-18:00`"""
    default = [{"start": "09:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}]
    items = raw if isinstance(raw, list) and raw else default
    periods: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _parse_clock(item.get("start"))
        end = _parse_clock(item.get("end"))
        if start is None or end is None:
            continue
        periods.append({
            "start": start,
            "end": end,
            "name": str(item.get("name") or ""),
        })
    return periods


def load_pricing() -> dict:
    """读出并归一化单价表（支持统一价 / 峰谷价 / 旧 per_1k 格式）。

    Returns:
        `{"currency": str, "pricing": {model: {
            "kind": "peak_offpeak" | "uniform",
            "currency": str, "timezone": str,
            "peak_days": list[int], "peak_periods": list[dict], "holidays": list[str],
            "peak": {"cache_hit", "cache_miss", "output"} | None,
            "off_peak": {...} | None,
            "uniform": {...} | None,
        }}}`

        缺失的价格字段为 `None`，调用方据此判 `pricing_missing`。
    """
    model_cfg = _load_settings_model()
    currency = str(model_cfg.get("pricing_currency") or DEFAULT_CURRENCY)
    raw_pricing = model_cfg.get("pricing") or {}
    if not isinstance(raw_pricing, dict):
        logger.warning("[LLM_COST] model.pricing 不是映射，按未配置处理")
        raw_pricing = {}

    pricing: dict[str, dict] = {}
    for name, entry in raw_pricing.items():
        if not isinstance(entry, dict):
            logger.warning("[LLM_COST] model.pricing.%s 不是映射，忽略", name)
            continue

        peak_raw = entry.get("peak")
        off_peak_raw = entry.get("off_peak")
        kind = "peak_offpeak" if isinstance(peak_raw, dict) or isinstance(off_peak_raw, dict) else "uniform"

        peak_days_raw = entry.get("peak_days")
        peak_days: list[int] = []
        if isinstance(peak_days_raw, list):
            for day in peak_days_raw:
                try:
                    value = int(day)
                except (TypeError, ValueError):
                    continue
                if 0 <= value <= 6:
                    peak_days.append(value)
        if not peak_days:
            peak_days = list(DEFAULT_PEAK_DAYS)

        pricing[str(name)] = {
            "kind": kind,
            "currency": str(entry.get("currency") or currency),
            "timezone": str(entry.get("timezone") or DEFAULT_TIMEZONE),
            "peak_days": peak_days,
            "peak_periods": _parse_periods(entry.get("peak_periods")),
            "holidays": [str(item) for item in (entry.get("holidays") or [])],
            "peak": _price_block(peak_raw) if isinstance(peak_raw, dict) else None,
            "off_peak": _price_block(off_peak_raw) if isinstance(off_peak_raw, dict) else None,
            "uniform": _price_block(entry) if kind == "uniform" else None,
        }
    return {"currency": currency, "pricing": pricing}


def _normalize_tokens(raw: Any) -> int:
    """token 归一：`max(0, int(x))`；负数 / 小数 / 非数值一律按 0，不抛"""
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return 0


# ── 成本计算 ──

def _is_peak(at: float | None, entry: dict) -> tuple[bool, datetime, bool]:
    """判断调用时刻是否高峰；返回 `(是否高峰, 本地时间, 日历是否降级)`"""
    from zoneinfo import ZoneInfo

    timezone = ZoneInfo(entry["timezone"])
    local = datetime.fromtimestamp(time.time() if at is None else float(at), timezone)

    if local.weekday() not in entry["peak_days"]:
        return False, local, False
    if local.date().isoformat() in entry["holidays"]:
        return False, local, False

    degraded = False
    try:
        from client.services.trading_calendar import is_degraded, is_trading_day

        # 工作日但休市 = 法定节假日，按空闲时段
        if not is_trading_day(local.date()):
            return False, local, False
        degraded = is_degraded(local.date())
    except Exception:
        # 日历不可用：仍按工作日判断，但必须标注降级
        degraded = True

    current = local.time()
    for period in entry["peak_periods"]:
        start, end = period["start"], period["end"]
        hit = (start <= current < end) if start <= end else (
            current >= start or current < end)
        if hit:
            return True, local, degraded
    return False, local, degraded


def estimate_cost_detail(
    model: Any,
    input_tokens: Any,
    output_tokens: Any,
    cached_tokens: Any = 0,
    at: float | None = None,
) -> dict:
    """单模型成本明细；支持峰谷价与缓存命中拆分。

    - 输入拆分：`input - cached` 按缓存未命中价，`cached` 按缓存命中价；
    - 峰谷：按 `at`（调用发生时间）匹配时段，**不是按当前时间统一乘**；
    - 缺价 / 时段未命中 / 有缓存但缺缓存单价 → `status=PRICING_MISSING`，
      四个价格/成本字段全为 `None`，**不是 0**。
    """
    key = str(model if model is not None else "").strip()
    in_tok = _normalize_tokens(input_tokens)
    out_tok = _normalize_tokens(output_tokens)
    cached_tok = min(_normalize_tokens(cached_tokens), in_tok)
    miss_tok = in_tok - cached_tok

    table = load_pricing()
    entry = table["pricing"].get(key) if key else None
    currency = entry.get("currency") if entry else table["currency"]

    base = {
        "model": key,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cached_tokens": cached_tok,
        "cache_miss_tokens": miss_tok,
        "input_per_1k": None,
        "output_per_1k": None,
        "cache_hit_per_1k": None,
        "input_cost": None,
        "output_cost": None,
        "total_cost": None,
        "currency": currency,
        "status": PRICING_MISSING,
        "pricing_source": "settings.yaml:model.pricing",
        "period": "uniform",
        "timezone": DEFAULT_TIMEZONE,
        "calendar_degraded": False,
    }

    if entry is None:
        return base

    if entry["kind"] == "peak_offpeak":
        peak, _local, degraded = _is_peak(at, entry)
        block = entry["peak"] if peak else entry["off_peak"]
        base["period"] = "peak" if peak else "off_peak"
        base["timezone"] = entry["timezone"]
        base["calendar_degraded"] = degraded
    else:
        block = entry["uniform"]

    if not block:
        return base

    miss_price = block["cache_miss"]
    hit_price = block["cache_hit"]
    out_price = block["output"]
    base["input_per_1k"] = None if miss_price is None else miss_price / 1000.0
    base["output_per_1k"] = None if out_price is None else out_price / 1000.0
    base["cache_hit_per_1k"] = None if hit_price is None else hit_price / 1000.0

    if miss_price is None or out_price is None:
        return base
    if cached_tok > 0 and hit_price is None:
        # 有缓存 token 但没有缓存单价 → 不能用未命中价替代（会高估）
        return base

    input_cost = round(
        miss_tok / 1_000_000 * miss_price
        + cached_tok / 1_000_000 * (hit_price or 0.0),
        COST_ROUND,
    )
    output_cost = round(out_tok / 1_000_000 * out_price, COST_ROUND)
    base["input_cost"] = input_cost
    base["output_cost"] = output_cost
    base["total_cost"] = round(input_cost + output_cost, COST_ROUND)
    base["status"] = "ok"
    return base


def estimate_cost(
    model: Any,
    input_tokens: Any,
    output_tokens: Any,
    cached_tokens: Any = 0,
    at: float | None = None,
) -> Optional[float]:
    """单模型估算成本；**未配置单价 → `None`**（不是 0.0）"""
    return estimate_cost_detail(
        model, input_tokens, output_tokens, cached_tokens, at)["total_cost"]


# ── Token 用量读取 ──

def read_token_usage() -> dict:
    """从 REGISTRY 读 `qtrader_llm_token_usage_total`，按模型汇总。

    Returns:
        `{model: {"input_tokens": int, "output_tokens": int}}`

    未知 `direction` 标签值（异常数据）忽略并打 warning，不猜语义。
    """
    usage: dict[str, dict[str, int]] = {}
    unknown: set[str] = set()

    try:
        for metric in REGISTRY.collect():
            for sample in getattr(metric, "samples", ()) or ():
                if getattr(sample, "name", "") != _TOKEN_METRIC:
                    continue
                labels = dict(getattr(sample, "labels", None) or {})
                model = str(labels.get("model", ""))
                direction = str(labels.get("direction", ""))
                if direction not in _KNOWN_DIRECTIONS:
                    unknown.add(direction)
                    continue
                slot = usage.setdefault(model, {"input_tokens": 0, "output_tokens": 0})
                slot[f"{direction}_tokens"] += _normalize_tokens(sample.value)
    except Exception as e:  # noqa: BLE001 — 读取异常降级空态，不冒泡
        logger.warning("[LLM_COST] 读取 token 用量失败，降级空态: %s", e)
        return {}

    if unknown:
        logger.warning("[LLM_COST] 忽略未知 direction 标签值: %s", sorted(unknown))
    return usage


def _assemble_report(
    usage: dict[str, dict[str, int]],
    *,
    window: str,
    window_semantics: str,
    since: str | None,
    since_ts: float | None,
    extra_tokens: dict[str, dict[str, int]] | None = None,
) -> dict:
    """把 `{model: {input_tokens, output_tokens}}` 组装成看板载荷。

    关键规则：未配单价的模型**其 token 照常计入 `total_tokens`，但成本不计入
    `total_cost`**，并列入 `pricing_missing_models` —— 数字不完整必须自己说出来。

    `extra_tokens` 仅窗口口径使用，补充缓存/推理 token（累计口径没有这两个字段，
    保持原契约不变）。
    """
    table = load_pricing()

    input_tokens = sum(v["input_tokens"] for v in usage.values())
    output_tokens = sum(v["output_tokens"] for v in usage.values())
    total_tokens = input_tokens + output_tokens

    models: list[dict] = []
    total_cost = 0.0
    missing: list[str] = []
    currencies: list[str] = []

    for model, counts in usage.items():
        detail = estimate_cost_detail(model, counts["input_tokens"], counts["output_tokens"])
        total = counts["input_tokens"] + counts["output_tokens"]
        row = {
            "model": model,
            "input_tokens": detail["input_tokens"],
            "output_tokens": detail["output_tokens"],
            "total_tokens": total,
            "input_per_1k": detail["input_per_1k"],
            "output_per_1k": detail["output_per_1k"],
            "input_cost": detail["input_cost"],
            "output_cost": detail["output_cost"],
            "total_cost": detail["total_cost"],
            "status": detail["status"],
        }
        if extra_tokens is not None:
            extra = extra_tokens.get(model, {})
            row["cached_tokens"] = int(extra.get("cached_tokens") or 0)
            row["reasoning_tokens"] = int(extra.get("reasoning_tokens") or 0)
        models.append(row)
        if detail["status"] == "ok" and detail["total_cost"] is not None:
            total_cost += detail["total_cost"]
            if detail["currency"] not in currencies:
                currencies.append(detail["currency"])
        else:
            missing.append(model)

    # 排序写死：total_tokens 降序 → model 字典序升序
    models.sort(key=lambda m: (-m["total_tokens"], m["model"]))

    notes: list[str] = []
    if not models:
        notes.append("无样本")
    if missing:
        notes.append("部分模型单价未配置：" + "、".join(sorted(missing)))
    if len(currencies) > 1:
        notes.append("混币种求和：" + "、".join(currencies))

    totals: dict = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "total_cost": round(total_cost, COST_ROUND),
        "pricing_missing_models": sorted(missing),
    }
    if extra_tokens is not None:
        totals["cached_tokens"] = sum(
            int(v.get("cached_tokens") or 0) for v in extra_tokens.values())
        totals["reasoning_tokens"] = sum(
            int(v.get("reasoning_tokens") or 0) for v in extra_tokens.values())

    return {
        "window": window,
        "window_semantics": window_semantics,
        "cost_source": "prometheus_counter",
        "cost_semantics": "approximate",
        "pricing_basis": "current_or_uniform",
        "calendar_degraded": False,
        "peak_tokens": None,
        "off_peak_tokens": None,
        "since": since,
        "since_ts": since_ts,
        "currency": table["currency"],
        "totals": totals,
        "models": models,
        "note": "；".join(notes) if notes else None,
    }


def build_cost_report() -> dict:
    """构造 §2.7 的 `data` 载荷（进程启动至今累计）。"""
    from client.infra.quantile import started_at

    since, since_ts = started_at()
    return _assemble_report(
        read_token_usage(),
        window="all",
        window_semantics="cumulative_since_start",
        since=since,
        since_ts=since_ts,
    )


def build_cost_report_from_summary(summary: dict) -> dict:
    """滚动窗口口径：从 `metrics_window.store.token_summary()` 组装成本报告"""
    usage = {
        row["model"]: {
            "input_tokens": int(row.get("input_tokens") or 0),
            "output_tokens": int(row.get("output_tokens") or 0),
        }
        for row in summary.get("models", [])
    }
    extra_tokens = {
        row["model"]: {
            "cached_tokens": int(row.get("cached_tokens") or 0),
            "reasoning_tokens": int(row.get("reasoning_tokens") or 0),
        }
        for row in summary.get("models", [])
    }
    return _assemble_report(
        usage,
        window=str(summary.get("window") or "all"),
        window_semantics=str(summary.get("window_semantics") or "rolling_window"),
        since=summary.get("since"),
        since_ts=summary.get("since_ts"),
        extra_tokens=extra_tokens,
    )


def _sample_cost(sample: dict, now: float) -> dict:
    """单条窗口样本的成本口径

    **优先用落库时冻结的成本**（`pricing_status` 为 `ok` / `pricing_missing`）——
    调价只影响新调用，不回写历史。只有 `pending`（旧数据或计价未完成）才按当前
    单价补算一次。
    """
    model = str(sample.get("model") or "unknown")
    input_tokens = _normalize_tokens(sample.get("input_tokens"))
    output_tokens = _normalize_tokens(sample.get("output_tokens"))
    cached_tokens = min(_normalize_tokens(sample.get("cached_tokens")), input_tokens)
    status = str(sample.get("pricing_status") or "")
    if status in ("ok", PRICING_MISSING):
        return {
            "status": status,
            "period": str(sample.get("period") or ""),
            "input_cost": float(sample.get("input_cost") or 0.0) if status == "ok" else None,
            "output_cost": float(sample.get("output_cost") or 0.0) if status == "ok" else None,
            "total_cost": float(sample.get("total_cost") or 0.0) if status == "ok" else None,
            "calendar_degraded": False,
        }
    return estimate_cost_detail(
        model, input_tokens, output_tokens, cached_tokens,
        at=float(sample.get("ts") or now),
    )


def build_cost_report_from_window(window: str = "all") -> dict:
    """窗口口径成本：逐次调用按发生时段计价（峰谷 / 缓存命中拆分）

    **为什么不能用总 token × 当前单价**：跨高峰/空闲的调用会算错。
    数据源是 `metrics_window.store.token_samples(window)`，每条样本带 `ts` 与 `model`。
    """
    from client.infra.metrics_window import WINDOWS, store
    from client.services.agent_call_storage import dashboard_since, query_time

    samples = store.token_samples(window)
    seconds = WINDOWS.get(window, 0)
    now = query_time()
    since_ts = now - seconds if seconds else (
        float(samples[0]["ts"]) if samples else now)
    dashboard_start = dashboard_since.get()
    if dashboard_start is not None:
        cutoff = dashboard_start.timestamp()
        since_ts = max(cutoff, now - seconds) if seconds else cutoff
    since = datetime.fromtimestamp(since_ts).strftime("%Y-%m-%d %H:%M:%S")

    table = load_pricing()
    by_model: dict[str, dict] = {}
    peak_tokens = {"input": 0, "cached": 0, "output": 0}
    off_peak_tokens = {"input": 0, "cached": 0, "output": 0}
    missing: set[str] = set()
    degraded = False

    for sample in samples:
        model = str(sample.get("model") or "unknown")
        input_tokens = _normalize_tokens(sample.get("input_tokens"))
        output_tokens = _normalize_tokens(sample.get("output_tokens"))
        cached_tokens = min(_normalize_tokens(sample.get("cached_tokens")), input_tokens)
        detail = _sample_cost(sample, now)

        slot = by_model.setdefault(model, {
            "model": model,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "input_cost": 0.0,
            "output_cost": 0.0,
            "total_cost": 0.0,
            "ok": True,
        })
        slot["input_tokens"] += input_tokens
        slot["output_tokens"] += output_tokens
        slot["cached_tokens"] += cached_tokens
        slot["reasoning_tokens"] += _normalize_tokens(sample.get("reasoning_tokens"))

        bucket = peak_tokens if detail.get("period") == "peak" else off_peak_tokens
        bucket["input"] += input_tokens
        bucket["cached"] += cached_tokens
        bucket["output"] += output_tokens

        if detail["status"] == "ok":
            slot["input_cost"] += detail["input_cost"] or 0.0
            slot["output_cost"] += detail["output_cost"] or 0.0
            slot["total_cost"] += detail["total_cost"] or 0.0
        else:
            slot["ok"] = False
            missing.add(model)
        if detail.get("calendar_degraded"):
            degraded = True

    models: list[dict] = []
    total_cost = 0.0
    for model in sorted(by_model):
        slot = by_model[model]
        row = {
            "model": model,
            "input_tokens": slot["input_tokens"],
            "output_tokens": slot["output_tokens"],
            "cached_tokens": slot["cached_tokens"],
            "reasoning_tokens": slot["reasoning_tokens"],
            "total_tokens": slot["input_tokens"] + slot["output_tokens"],
            # 跨时段时单一 per_1k 没有意义，明确置 None
            "input_per_1k": None,
            "output_per_1k": None,
            "cache_hit_per_1k": None,
            "input_cost": round(slot["input_cost"], COST_ROUND) if slot["ok"] else None,
            "output_cost": round(slot["output_cost"], COST_ROUND) if slot["ok"] else None,
            "total_cost": round(slot["total_cost"], COST_ROUND) if slot["ok"] else None,
            "status": "ok" if slot["ok"] else PRICING_MISSING,
        }
        models.append(row)
        if slot["ok"]:
            total_cost += slot["total_cost"]

    input_tokens = sum(row["input_tokens"] for row in models)
    output_tokens = sum(row["output_tokens"] for row in models)
    cached_tokens = sum(row["cached_tokens"] for row in models)
    reasoning_tokens = sum(row["reasoning_tokens"] for row in models)

    kinds = {entry["kind"] for entry in table["pricing"].values()}
    if kinds == {"peak_offpeak"}:
        pricing_basis = "peak_offpeak"
    elif "peak_offpeak" in kinds:
        pricing_basis = "mixed"
    else:
        pricing_basis = "uniform"

    notes: list[str] = []
    if not models:
        notes.append("无样本")
    if missing:
        notes.append("部分模型单价或时段未配置：" + "、".join(sorted(missing)))
    if degraded:
        notes.append("交易日历不可用，高峰判定按工作日回退")

    return {
        "window": window,
        "window_semantics": "rolling_window" if seconds else "cumulative_all_time",
        "cost_source": "window_samples",
        "cost_semantics": "exact_by_call",
        "pricing_basis": pricing_basis,
        "calendar_degraded": degraded,
        "since": since,
        "since_ts": since_ts,
        "currency": table["currency"],
        "totals": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "reasoning_tokens": reasoning_tokens,
            "total_tokens": input_tokens + output_tokens,
            "total_cost": round(total_cost, COST_ROUND),
            "pricing_missing_models": sorted(missing),
            "cached_unknown_models": [],
        },
        "peak_tokens": peak_tokens,
        "off_peak_tokens": off_peak_tokens,
        "models": models,
        "note": "；".join(notes) if notes else None,
    }


__all__ = [
    "PRICING_MISSING",
    "DEFAULT_CURRENCY",
    "load_pricing",
    "estimate_cost",
    "estimate_cost_detail",
    "read_token_usage",
    "build_cost_report",
    "build_cost_report_from_summary",
    "build_cost_report_from_window",
]
