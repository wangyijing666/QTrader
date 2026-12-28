"""
数据源依赖统一管理

提供进程级缓存的 _get_source() 函数，避免各模块重复定义。
"""
from __future__ import annotations

import re
from typing import Any


def normalize_kline_period(period: str) -> str | None:
    """统一工具执行与复用键使用的 K 线周期契约。"""
    periods = {
        "1d": "1d", "D": "1d", "d": "1d", "day": "1d", "daily": "1d",
        "日线": "1d", "日": "1d", "daily_kline": "1d",
        "W": "1w", "1w": "1w", "week": "1w", "weekly": "1w", "周线": "1w", "周": "1w",
        "M": "1M", "1M": "1M", "month": "1M", "monthly": "1M", "月线": "1M", "月": "1M",
        "Q": "1Q", "1Q": "1Q", "quarter": "1Q", "quarterly": "1Q", "季线": "1Q", "季": "1Q",
        "Y": "1Y", "1Y": "1Y", "year": "1Y", "yearly": "1Y", "年线": "1Y", "年": "1Y",
    }
    return periods.get(period) or periods.get(period.strip().lower())


def _get_source() -> Any:
    """读取单例管理器当前实例，配置重建后不保留旧连接。"""
    from client.services.data_source import DataSourceManager

    return DataSourceManager().get_active()


# ── 工具参数归一化（六轮 P2-6：消除各工具重复且不一致的入参处理）──

def as_str(value: Any) -> str:
    """转成去空白的字符串；None → 空串

    修复动机：各工具普遍写 `x = x.strip()`，而 LLM 会显式传 `null`
    （JSON null → Python None）→ `None.strip()` 抛 AttributeError。
    实测 `get_5day_intraday(code=None)` 直接崩，等价于「参数缺失」却被
    报成「工具执行异常」，模型无从纠正。
    """
    return str(value).strip() if value is not None else ""


def as_int(value: Any, default: int = 0,
           lo: int | None = None, hi: int | None = None) -> int:
    """安全转 int + 可选上下界 clamp（字符串数字、None、非法值都不崩）"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def normalize_code(raw: Any) -> str:
    """股票代码归一：6 位补后缀 / 已带后缀转大写 / 无法识别返回空串

    统一入口，避免「同一项目里一部分工具规范化、另一部分不规范化」——
    不规范化时 `600519` 查不到库里的 `600519.SH`，工具会静默返回空，
    模型据此得出「该公司无数据」的错误结论。
    """
    from client.services.data_source import normalize_stock_code
    return normalize_stock_code(as_str(raw))


def normalize_code_or_raw(raw: Any) -> str:
    """代码归一，识别失败时**保留原值**（去空白）

    与 `normalize_code` 的区别：后者无法识别时返回空串，适合「识别不了就当
    参数缺失」的场景；本函数适合「可能传入非标代码（如已带后缀的自定义标的、
    外部格式），识别失败也应按原样交给下游」的场景。两者都不会返回 `xxx.SH`
    这类猜测性后缀 —— 猜错市场比直接报错更难排查。

    **指数补后缀**：`data_source.normalize_stock_code` 是严格口径，只认股票/
    ETF/转债，深证指数（399xxx）并非其目标，会返回空串（80-SPEC 评估结论，
    不得改动）。但工具层查行情时指数是合法标的，故在此补 399 → .SZ ——
    否则 `399006` 会落到"猜 .SH"的老路，报文「未找到 399006.SH 的行情数据」。
    """
    text = as_str(raw)
    normalized = normalize_code(text)
    if normalized:
        return normalized
    if re.fullmatch(r"399\d{3}", text):
        return f"{text}.SZ"
    return text
