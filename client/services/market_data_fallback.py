# -*- coding: utf-8 -*-
"""行情库内读取（与具体 QMT 通道解耦）

职责单一：当某个 QMT 通道不可用或取数为空时，从 MySQL / TDX 的真实历史
数据取数。这里不判断“该不该兜底”（那是各 DataSource 的职责），也不明白
QMT 通道怎么连——只负责“库内有什么真实数据可返回”。

- 取不到就返回 None / 空，**绝不伪造**；
- 股票和指数日线取通达信入库记录，分时读取 TDX 分钟表和分时缓存；
- 返回结构附加 `source` / `as_of` / `stale`，供上层如实提示时效。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from client.services.qmt_fallback import (
    intraday_from_cache,
    kline_from_mysql,
    stock_codes_from_mysql,
    stock_names_from_mysql,
)

logger = logging.getLogger(__name__)


def kline(code: str, period: str = "1d", count: int = 100,
          dividend_type: str = "front", *, tdx_only: bool = False) -> Optional[dict[str, Any]]:
    """读取库内前复权日 K，长周期按自然周期合成。"""
    if dividend_type != "front":
        from client.services.market_review import INDEX_CODES

        if not (tdx_only and dividend_type == "none" and any(code == symbol for symbol, _ in INDEX_CODES)):
            return None
    if period in {"1w", "1M", "1Q", "1Y"}:
        from client.services.qmt_fallback import aggregate_mysql_kline
        result = aggregate_mysql_kline(code, period, count, tdx_only=tdx_only)
        if result and tdx_only:
            result["dividend_type"] = dividend_type
        return result
    fallback = kline_from_mysql(code, period, count, tdx_only=tdx_only)
    if fallback is None:
        logger.warning("[行情库] %s %s 未找到%s记录", code, period, "通达信" if tdx_only else "入库")
        return None
    logger.debug("[行情库] %s K线来自 MySQL，as_of=%s", code, fallback["as_of"])
    if tdx_only:
        fallback["dividend_type"] = dividend_type
    return fallback


def stock_codes() -> list[str]:
    """全市场代码（`trade_stock_daily` 出现过的代码）。"""
    codes = stock_codes_from_mysql()
    logger.debug("[兜底] 全市场代码来自 MySQL，共 %d 只", len(codes))
    return codes


def stock_names(codes: list[str]) -> dict[str, str]:
    """批量股票名称（取不到的 code 不编造）。"""
    return stock_names_from_mysql(codes)


def intraday(code: str, use_db_cache: bool = True) -> Optional[dict[str, Any]]:
    """今日分时：TDX 分钟表 → 分时缓存。"""
    from client.services.tdx_import_service import ensure_latest_tdx_intraday

    data = ensure_latest_tdx_intraday(code)
    if data is not None:
        return data
    if use_db_cache:
        today = datetime.now().strftime("%Y%m%d")
        cached = intraday_from_cache(code, today)
        if cached and cached.get("times"):
            return cached
    logger.debug("[兜底] %s TDX 分钟表未命中", code)
    return None


def five_day_intraday(code: str) -> Optional[dict[str, Any]]:
    """5 日分时：TDX 分钟表。"""
    from client.services.tdx_import_service import read_tdx_5day_intraday

    return read_tdx_5day_intraday(code)


def intraday_batch(codes: list[str], use_db_cache: bool = True,
                   date: str = "") -> dict[str, dict[str, Any]]:
    """批量分时：TDX 分钟表 → 分时缓存。"""
    from client.services.tdx_import_service import (
        read_latest_tdx_intraday,
        read_tdx_intraday,
    )

    requested_date = str(date).replace("-", "").strip()
    today = datetime.now().strftime("%Y%m%d")
    out: dict[str, dict[str, Any]] = {}
    for code in codes:
        data = (
            read_tdx_intraday(code, requested_date)
            if requested_date else read_latest_tdx_intraday(code)
        )
        if data is None and use_db_cache and not requested_date:
            data = intraday_from_cache(code, today)
        if data is not None:
            out[code] = data
    return out


def intraday_by_date(code: str, date: str) -> Optional[dict[str, Any]]:
    """指定交易日的分时：TDX 分钟表。"""
    from client.services.tdx_import_service import read_tdx_intraday

    return read_tdx_intraday(code, date)
