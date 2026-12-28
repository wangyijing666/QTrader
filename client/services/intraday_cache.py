"""
分时图缓存服务 — MySQL 持久化存储分时图数据

缓存策略（优化后）：
- 分时图按实际交易日期（trade_date）存储，同一天数据不变
- 无过期时间，只判断是否为最新交易日
- 开盘阶段：定期更新（sparkline轮询自动触发）
- 收盘后：检查updated_at是否在15:00后，如果不是则重新获取

查询顺序：内存缓存 → 数据库缓存 → QMT HTTP API

契约见 spec/implemented (已实现)/23-分时图缓存SPEC.md
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from typing import Any, Optional

from client.services.db_pool import get_conn

logger = logging.getLogger(__name__)

# 内存缓存（热数据，避免频繁查询数据库）
# key = "stock_code:trade_date"
_memory_cache: dict[str, tuple[float, dict]] = {}
_MEMORY_CACHE_TTL = 30  # 秒


def _extract_trade_date(timestamps: list) -> str:
    """从时间戳列表中提取实际交易日期

    Args:
        timestamps: 时间戳列表（如 ['202608280930', '202608280931', ...]）

    Returns:
        实际交易日期（如 '20260828'）
    """
    if not timestamps:
        return datetime.now().strftime("%Y%m%d")

    # 取最后一个时间戳的日期部分
    last_ts = str(timestamps[-1])
    if len(last_ts) >= 8:
        return last_ts[:8]  # YYYYMMDD

    return datetime.now().strftime("%Y%m%d")


def _is_data_complete(stock_code: str, trade_date: str) -> bool:
    """判断收盘后数据是否完整

    逻辑：
    - 开盘阶段（15:00前）：不检查，直接认为完整
    - 收盘后（15:00后）：检查updated_at是否在15:00后
        - 如果在15:00后：认为完整
        - 如果在15:00前：认为不完整，需要重新获取

    Args:
        stock_code: 股票代码
        trade_date: 交易日期（YYYYMMDD格式）

    Returns:
        True=完整，False=不完整
    """
    now = datetime.now()

    # 开盘阶段不检查（15:00前）
    if now.hour < 15:
        return True

    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT updated_at FROM intraday_cache
                    WHERE stock_code = %s AND trade_date = %s
                """, (stock_code, trade_date))
                row = cursor.fetchone()

                if not row:
                    return False  # 无缓存，需要获取

                updated_at = row[0]

                # 如果更新时间在15:00前，认为数据不完整
                if updated_at.hour < 15:
                    return False

                return True
        finally:
            conn.close()
    except Exception as e:
        logger.warning("查询分时图缓存失败: %s", e)
        return False


def valid_minute_text(value: object) -> bool:
    """分钟须为有效的四位 HHMM，不按固定间隔补齐竞价或休市空档。"""
    return (isinstance(value, str) and len(value) == 4 and value.isascii() and value.isdigit()
            and value[:2] < "24" and value[2:] < "60")


def valid_intraday_values(values: object, *, allow_zero: bool = False) -> bool:
    """价格须为有限正数，成交量额和开盘尚无成交时的均价允许为零。"""
    return isinstance(values, list) and all(
        type(value) in (int, float) and math.isfinite(value) and (value >= 0 if allow_zero else value > 0)
        for value in values
    )


def is_placeholder_volume(volumes: list) -> bool:
    """成交量序列是否为占位数据（全 0）

    QMT 的 get_market_data_ex 只读本地缓存，对无缓存的日期/股票返回占位行：
    价格全 0、或用昨收价填满，**量额一律全 0**（2026-09-24 实测 002348.SZ
    全 0、159241.SZ 全为昨收）。

    不能用"价格全等"判定——一字板股票全天价格相同（= 昨收 × 涨跌停幅度），
    是合法数据，其成交量 > 0。故以成交量为准。

    Args:
        volumes: 成交量序列

    Returns:
        True 表示占位/无成交
    """
    if not volumes:
        return True
    return all(float(v) == 0 for v in volumes)


def is_placeholder_prices(prices: list, pre_close: Optional[float] = None) -> bool:
    """价格序列是否为占位数据（DB 缓存读取用——表内只有 prices/pre_close）

    判据：所有价格相同，且该值等于 0 或等于昨收价。一字板的全天价 = 昨收 ×
    涨跌停幅度，不等于昨收，故不会被误判。

    Args:
        prices: 价格序列
        pre_close: 昨收价（可选）

    Returns:
        True 表示占位
    """
    if not prices:
        return True
    if len(set(prices)) > 1:
        return False
    v = float(prices[0])
    if v == 0:
        return True
    return pre_close is not None and abs(v - float(pre_close)) < 1e-6


def get_cached_intraday(code: str, trade_date: str) -> Optional[dict[str, Any]]:
    """按实际交易日读取单只缩略分时，沿用同一套批量缓存规则。"""
    return get_cached_intraday_batch([code], trade_date).get(code)


def get_cached_intraday_batch(codes: list[str], trade_date: str) -> dict[str, dict[str, Any]]:
    """先查内存，再用一次参数化查询读取同一交易日未命中的缩略分时。"""
    import time

    day = trade_date.replace("-", "")
    now = time.time()
    result: dict[str, dict[str, Any]] = {}
    missing = []
    for code in dict.fromkeys(codes):
        cached = _memory_cache.get(f"{code}:{day}")
        if cached and now - cached[0] < _MEMORY_CACHE_TTL:
            result[code] = cached[1]
        else:
            missing.append(code)
    if not missing:
        return result

    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                marks = ",".join(["%s"] * len(missing))
                cursor.execute(
                    "SELECT stock_code, prices, pre_close, trade_date FROM intraday_cache "
                    f"WHERE trade_date=%s AND stock_code IN ({marks})", (day, *missing),
                )
                rows = cursor.fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("查询分时图缓存失败: %s", exc)
        return result

    for code, raw, previous, actual_day in rows:
        if not raw:
            continue
        try:
            prices = json.loads(raw)
            pre_close = float(previous) if previous is not None else 0.0
            if is_placeholder_prices(prices, pre_close):
                continue
        except (TypeError, ValueError) as exc:
            logger.warning("分时图缓存格式异常，股票 %s，日期 %s: %s", code, day, exc)
            continue
        item = {"prices": prices, "pre_close": pre_close, "trade_date": str(actual_day)}
        _memory_cache[f"{code}:{day}"] = (now, item)
        result[code] = item
    return result


def set_cached_intraday(code: str, trade_date: str, data: dict[str, Any]) -> bool:
    """缓存分时图数据（按实际交易日期）

    Args:
        code: 股票代码
        trade_date: 实际交易日期（YYYYMMDD格式）
        data: {prices: [...], pre_close: float, trade_date: str}

    Returns:
        True=成功，False=失败
    """
    if not data or not data.get("prices"):
        return False
    # 占位数据不入库（2026-09-24）：否则会被单只路径读缓存直接返回，
    # 让详情页/完整分时图也显示平线
    if is_placeholder_prices(data["prices"], data.get("pre_close")):
        logger.debug("[数据流] 拒绝缓存占位数据: %s (trade_date=%s)", code, trade_date)
        return False

    try:
        conn: Any = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO intraday_cache
                    (stock_code, trade_date, prices, pre_close, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON DUPLICATE KEY UPDATE
                    prices = VALUES(prices),
                    pre_close = VALUES(pre_close),
                    updated_at = NOW()
                """, (
                    code,
                    trade_date,
                    json.dumps(data["prices"], ensure_ascii=False),
                    data.get("pre_close", 0),
                ))
                conn.commit()
                _memory_cache.pop(f"{code}:{trade_date.replace('-', '')}", None)
                logger.debug("[数据流] 分时缓存写入: %s (trade_date=%s)", code, trade_date)
                return True
        finally:
            conn.close()
    except Exception as e:
        logger.warning("写入分时图缓存失败: %s", e)
        return False


def get_cached_intraday_by_date(code: str, date_str: str) -> Optional[dict[str, Any]]:
    """获取指定日期的分时图数据（兼容旧接口）

    Args:
        code: 股票代码
        date_str: 日期字符串（YYYY-MM-DD 或 YYYYMMDD 格式）

    Returns:
        缓存数据或None
    """
    # 转换为YYYYMMDD格式
    trade_date = date_str.replace("-", "")
    return get_cached_intraday(code, trade_date)


# 分时缓存保留天数（历史分时查询接口可回溯，故不立即删当日之前的数据）
_CACHE_RETENTION_DAYS = 30


def cleanup_expired_cache(retention_days: int = _CACHE_RETENTION_DAYS) -> int:
    """清理过期的分时图缓存（返回删除行数）

    六轮 P1-1：`client/app/server.py` 的启动维护流程一直会 import 本函数，
    但本模块**从未定义过它** → 每次都走 except 分支静默失败，过期缓存从未被
    清理。此处补齐实现。

    注意：本表**没有** `expires_at` 列（`Mysql/QTrader.sql` 中的该列声明与
    实际库结构不一致，见 45-spec 附录 B），因此按 `updated_at` 的保留窗口清理。
    """
    try:
        conn: Any = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM intraday_cache "
                    "WHERE updated_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (int(retention_days),),
                )
                deleted = cursor.rowcount
            conn.commit()
            if deleted > 0:
                logger.info("已清理 %d 条过期的分时图缓存（保留 %d 天）",
                            deleted, retention_days)
            return deleted
        finally:
            conn.close()
    except Exception as e:
        logger.warning("清理分时图缓存失败: %s", e)
        return 0
