"""
行情快照缓存服务 — MySQL 持久化存储行情统计数据

缓存策略：
- 交易时段：按数据类型 30-300 秒 TTL（涨跌停 30秒、情绪 30秒、环境 5分钟、板块 60秒）
- 收盘后：当天有效（数据不再变化）
- 存储开销：每天每种数据类型 1 条记录，极小

查询顺序：内存缓存 → 数据库缓存 → 扫描计算

契约见 spec/implemented (已实现)/24-行情快照缓存SPEC.md
"""
from __future__ import annotations

import json
import logging
from bisect import bisect_right
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any, Optional

from client.services.db_pool import get_conn

logger = logging.getLogger(__name__)

# 内存缓存（热数据，避免频繁查询数据库）
_memory_cache: dict[str, tuple[float, Any]] = {}

# 各数据类型的 TTL（秒）— QMT HTTP 桥接优化：适当放宽减少重算频率
_SNAPSHOT_TTL = {
    "limit_up_down": 45,          # 涨跌停统计：45秒（原30s）
    "market_sentiment": 90,       # 市场情绪：90秒（原30s，变化慢）
    "market_env": 300,            # 市场环境：5分钟
    "sector_rankings": 60,        # 板块排名：60秒
    "market_overview": 30,        # 市场概览：30秒
    "calendar_events": 86400,     # 财经日历：当天有效
}

# 默认 TTL（未指定的数据类型）
_DEFAULT_TTL = 60

# 历史快照保留窗口（自然日）：cleanup_expired_snapshots 只清早于该窗口的行，
# 当日与近期行永不被删（涨跌停/板块的日期回溯依赖它们）
SNAPSHOT_KEEP_DAYS = 30


def _is_trading_time() -> bool:
    """判断当前是否为交易时段"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    hour = now.hour
    minute = now.minute
    time_val = hour * 60 + minute
    morning_start = 9 * 60 + 30
    morning_end = 11 * 60 + 30
    afternoon_start = 13 * 60
    afternoon_end = 15 * 60
    return (morning_start <= time_val <= morning_end or
            afternoon_start <= time_val <= afternoon_end)


def _is_market_closed() -> bool:
    """判断市场是否已收盘"""
    now = datetime.now()
    # 周末
    if now.weekday() >= 5:
        return True
    hour = now.hour
    minute = now.minute
    time_val = hour * 60 + minute
    # 早于 9:30 或晚于 15:00
    if time_val < 9 * 60 + 30 or time_val > 15 * 60:
        return True
    # 午休（11:30-13:00）
    if 11 * 60 + 30 < time_val < 13 * 60:
        return True
    return False


def _calc_expires_at(cache_key: str) -> datetime:
    """计算缓存过期时间"""
    now = datetime.now()
    if _is_trading_time():
        # 交易时段：3分钟有效期
        return now + timedelta(minutes=3)
    else:
        # 收盘后：当天有效
        return now.replace(hour=23, minute=59, second=59, microsecond=0)


def _is_cache_valid(expires_at: Optional[datetime]) -> bool:
    """判断缓存是否有效（未过期）"""
    if expires_at is None:
        return False
    return expires_at > datetime.now()


def get_cached_snapshot(cache_key: str) -> Optional[Any]:
    """获取缓存的行情快照数据

    Args:
        cache_key: 缓存键（如 limit_up_down, market_sentiment）

    Returns:
        缓存的数据（dict/list），未命中返回 None
    """
    import time
    now = time.time()
    today_str = datetime.now().strftime("%Y-%m-%d")

    # 1. 检查内存缓存
    if cache_key in _memory_cache:
        cached_time, cached_data = _memory_cache[cache_key]
        ttl = _SNAPSHOT_TTL.get(cache_key, _DEFAULT_TTL)
        if now - cached_time < ttl:
            logger.debug("[数据流] 快照缓存命中[内存]: %s", cache_key)
            return cached_data

    # 2. 检查数据库缓存
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT data_json, expires_at
                    FROM market_snapshot_cache
                    WHERE cache_key = %s AND trade_date = %s
                """, (cache_key, today_str))
                row = cursor.fetchone()

                if row:
                    expires_at = row[1]
                    if expires_at and expires_at > datetime.now():
                        data = json.loads(row[0])
                        _memory_cache[cache_key] = (now, data)
                        logger.debug("[数据流] 快照缓存命中[DB]: %s", cache_key)
                        return data
                    else:
                        logger.info("[数据流] 快照缓存已过期: %s", cache_key)
        finally:
            conn.close()
    except Exception as e:
        logger.warning("查询行情快照缓存失败: %s", e)

    return None


def set_cached_snapshot(cache_key: str, data: Any) -> bool:
    """缓存行情快照数据

    Args:
        cache_key: 缓存键（如 limit_up_down, market_sentiment）
        data: 要缓存的数据（dict/list，会被 JSON 序列化）

    Returns:
        True=成功，False=失败
    """
    if data is None:
        return False

    today_str = datetime.now().strftime("%Y-%m-%d")
    expires_at = _calc_expires_at(cache_key)

    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO market_snapshot_cache
                    (cache_key, trade_date, data_json, expires_at)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                    data_json = VALUES(data_json),
                    expires_at = VALUES(expires_at),
                    updated_at = CURRENT_TIMESTAMP
                """, (
                    cache_key,
                    today_str,
                    json.dumps(data, ensure_ascii=False),
                    expires_at,
                ))
            conn.commit()

            # 更新内存缓存
            import time
            _memory_cache[cache_key] = (time.time(), data)
            logger.debug("行情快照缓存已写入: %s, 过期时间: %s", cache_key, expires_at)
            return True
        finally:
            conn.close()
    except Exception as e:
        logger.warning("写入行情快照缓存失败: %s", e)
        return False


def cleanup_expired_snapshots() -> int:
    """清理过期的行情快照缓存（**保留近 N 天历史行**供日期回溯）

    原实现是 `DELETE ... WHERE expires_at < NOW()`，在启动时执行一次。而涨跌停
    历史快照（trade_date 为过去的行）同样是"expires_at 已过"→ **被整体删除**，
    于是 /limit-up-down?date= 的日期回溯永久查不到数据（实测 /dates 返回 []、
    表内 0 行，而 intraday_cache 里同期还有 13 个日期）。

    快照缓存是"按 trade_date 存的历史资产"，不是纯 TTL 缓存。删除规则：
      - 当日过期行：删（本次会话会重算，get_cached_snapshot 也已按 expires_at 判失效）
      - 保留窗口内（近 SNAPSHOT_KEEP_DAYS 天）的历史行：**保留**，供日期回溯
      - 超出窗口的历史行 / trade_date 为 NULL 的行：删（避免无界增长）

    Returns:
        清理的记录数
    """
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    DELETE FROM market_snapshot_cache
                    WHERE expires_at < NOW()
                      AND (trade_date IS NULL
                           OR trade_date = CURDATE()
                           OR trade_date < DATE_SUB(CURDATE(), INTERVAL %s DAY))
                """, (SNAPSHOT_KEEP_DAYS,))
                deleted = cursor.rowcount
            conn.commit()
            if deleted > 0:
                logger.info("已清理 %d 条过期的行情快照缓存（保留近 %d 天历史行）",
                            deleted, SNAPSHOT_KEEP_DAYS)
            return deleted
        finally:
            conn.close()
    except Exception as e:
        logger.warning("清理行情快照缓存失败: %s", e)
        return 0


def get_snapshot_cache_stats() -> dict[str, Any]:
    """获取行情快照缓存统计信息"""
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                # 总数
                cursor.execute("SELECT COUNT(*) FROM market_snapshot_cache")
                total = cursor.fetchone()[0]

                # 有效数
                cursor.execute("""
                    SELECT COUNT(*) FROM market_snapshot_cache
                    WHERE expires_at > NOW()
                """)
                valid = cursor.fetchone()[0]

                # 今日数据数
                today_str = datetime.now().strftime("%Y-%m-%d")
                cursor.execute("""
                    SELECT COUNT(*) FROM market_snapshot_cache
                    WHERE trade_date = %s
                """, (today_str,))
                today_count = cursor.fetchone()[0]

                # 按缓存键统计
                cursor.execute("""
                    SELECT cache_key, COUNT(*)
                    FROM market_snapshot_cache
                    WHERE trade_date = %s
                    GROUP BY cache_key
                """, (today_str,))
                by_key = {row[0]: row[1] for row in cursor.fetchall()}

                return {
                    "total": total,
                    "valid": valid,
                    "expired": total - valid,
                    "today": today_count,
                    "by_key": by_key,
                    "memory_cache_size": len(_memory_cache),
                }
        finally:
            conn.close()
    except Exception as e:
        logger.warning("获取行情快照缓存统计失败: %s", e)
        return {"error": str(e)}


def get_market_status() -> dict[str, Any]:
    """获取市场状态（供前端判断是否需要刷新）

    Returns:
        {
            "is_trading": bool,      # 是否在交易时段
            "is_closed": bool,       # 是否已收盘
            "next_update_at": str,   # 下次应该更新的时间（ISO格式）
            "cache_expired": bool,   # 缓存是否已过期
        }
    """
    now = datetime.now()
    is_trading = _is_trading_time()
    is_closed = _is_market_closed()

    if is_trading:
        # 交易时段：3分钟有效期
        next_update = now + timedelta(minutes=3)
        cache_expired = True  # 需要检查具体缓存
    else:
        # 收盘后：当天有效
        next_update = now.replace(hour=23, minute=59, second=59, microsecond=0)
        cache_expired = False  # 收盘后缓存当天有效

    return {
        "is_trading": is_trading,
        "is_closed": is_closed,
        "next_update_at": next_update.isoformat(),
        "cache_expired": cache_expired,
        "current_time": now.isoformat(),
    }


# ── 历史日期查询（涨停榜日期切换功能） ──


def get_latest_cached_snapshot(cache_key: str, *, strict: bool = False) -> Optional[tuple[Any, str]]:
    """读取指定缓存键最近一条历史快照及其保存日。

    与 `get_cached_snapshot()` 不同，本函数忽略 `expires_at`：QMT 不可用时，
    过期快照可作为历史数据，调用方应标注历史状态和日期口径。
    """
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT data_json, trade_date
                    FROM market_snapshot_cache
                    WHERE cache_key = %s
                    ORDER BY trade_date DESC, updated_at DESC
                    LIMIT 1
                """, (cache_key,))
                row = cursor.fetchone()
                if not row:
                    return None
                trade_date = row[1]
                date_str = (trade_date.strftime("%Y-%m-%d")
                            if hasattr(trade_date, "strftime") else str(trade_date))
                return json.loads(row[0]), date_str
        finally:
            conn.close()
    except Exception as e:
        if strict:
            raise
        logger.warning("查询最近行情快照失败: %s", cache_key)
        logger.debug("最近行情快照异常详情: %s", e)
        return None


def get_cached_snapshot_by_date(cache_key: str, date_str: str, *, strict: bool = False) -> Optional[Any]:
    """按指定日期查询行情快照缓存（历史回溯）

    Args:
        cache_key: 缓存键（如 limit_up_down）
        date_str: 日期字符串 YYYY-MM-DD

    Returns:
        缓存的数据（dict/list），未命中返回 None
    """
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT data_json
                    FROM market_snapshot_cache
                    WHERE cache_key = %s AND trade_date = %s
                """, (cache_key, date_str))
                row = cursor.fetchone()
                if row:
                    return json.loads(row[0])
        finally:
            conn.close()
    except Exception as e:
        if strict:
            raise
        logger.warning("查询历史快照缓存失败: %s %s", cache_key, date_str)
    return None


def mark_saved_snapshot(data: dict[str, Any], saved_date: str) -> dict[str, Any]:
    """在 MySQL 历史快照中标明保存日及其日期口径。"""
    return {**data, "source": "mysql", "as_of": saved_date, "stale": True, "date_basis": "snapshot_saved"}


def _valid_overview_part(data: Any, *, dated: bool = False) -> bool:
    """核对概览根部与页面优先展示的同日子集，允许同日仅有指数点位。"""
    if not isinstance(data, dict) or not isinstance(data.get("indices"), list):
        return False
    indices = data["indices"]
    if any(not isinstance(index, dict) or any(
        type(index.get(key)) not in (int, float) or not isfinite(index[key])
        for key in ("last_price", "change", "change_pct")
    ) for index in indices):
        return False
    breadth = data.get("breadth")
    if dated and breadth is None:
        return bool(indices)
    if not isinstance(breadth, dict) or any(not isinstance(breadth.get(key), dict) for key in ("stocks", "etfs")):
        return False
    return bool(indices or breadth.get("total_stocks") or breadth.get("total_etfs"))


def reusable_overview(data: Any, *, now: datetime | None = None) -> bool:
    """概览缓存只在同一核验口径、行情日和市场时段内复用。"""
    from client.services.market_aggregate import OPEN_MATCH, OVERVIEW_SAMPLE_VERSION, OVERVIEW_UNIVERSE
    from client.services.market_quote_time import BEIJING, TRADING_SESSIONS, quote_timestamp, trading_segment
    from client.services.trading_calendar import get_calendar

    if (not isinstance(data, dict) or data.get("sample_version") != OVERVIEW_SAMPLE_VERSION
            or data.get("universe") != OVERVIEW_UNIVERSE or data.get("stale")):
        return False
    current = now.astimezone(BEIJING) if now else datetime.now(BEIJING)
    checked = quote_timestamp(data.get("checked_at"))
    dated = data.get("dated")
    if (checked is None or checked > current or checked.date() != current.date()
            or not isinstance(dated, dict) or dated.get("date_basis") != "tick_trade_date"
            or not _valid_overview_part(data) or not _valid_overview_part(dated, dated=True)):
        return False
    days = get_calendar().verified_days().days
    today = current.date()
    if not days or not days[0] <= today <= days[-1]:
        return False
    # 09:25 起可能已有真实撮合，盘前和休市日仍应复用最近已开市日。
    cutoff = today if current.time() >= OPEN_MATCH else today - timedelta(days=1)
    pos = bisect_right(days, cutoff)
    if not pos or dated.get("as_of") != days[pos - 1].isoformat():
        return False
    if days[pos - 1] != today:
        return True
    boundaries = (OPEN_MATCH, *TRADING_SESSIONS[0], *TRADING_SESSIONS[1])
    if bisect_right(boundaries, checked.time()) != bisect_right(boundaries, current.time()):
        return False
    if current.time() < TRADING_SESSIONS[0][0] or trading_segment(current):
        return (current - checked).total_seconds() < _SNAPSHOT_TTL["market_overview"]
    return True


def read_overview_history(trade_date: str = "") -> dict[str, Any]:
    """读取历史概览和同日涨跌停，指定日期时只查该日快照。"""
    from client.services.market_aggregate import OVERVIEW_SAMPLE_VERSION

    try:
        if trade_date:
            overview = get_cached_snapshot_by_date("market_overview", trade_date, strict=True)
            hit = (overview, trade_date) if overview is not None else None
        else:
            hit = get_latest_cached_snapshot("market_overview", strict=True)
        if hit is None:
            message = f"未取得 {trade_date} 的大盘概览" if trade_date else "数据源未就绪且无历史大盘概览数据"
            return {"error": message, "reason_code": "market_overview_unavailable"}
        overview, saved_date = hit
        saved_day = date.fromisoformat(saved_date)
        if not _valid_overview_part(overview):
            raise ValueError("概览快照格式错误")
        dated = overview.get("dated") or {}
        if not isinstance(dated, dict):
            raise ValueError("概览同日快照格式错误")
        actual = dated.get("as_of")
        if not actual and overview.get("date_basis") != "snapshot_saved":
            actual = overview.get("as_of")
        if actual and (not isinstance(actual, str) or date.fromisoformat(actual) > saved_day):
            raise ValueError("概览行情日不能晚于保存日")
        if trade_date and actual and actual != trade_date:
            return {"error": f"{trade_date} 的概览快照实际数据日期为 {actual}",
                    "reason_code": "market_overview_unavailable"}
        if overview.get("dated") is not None and not _valid_overview_part(dated, dated=True):
            raise ValueError("概览同日快照格式错误")
    except ValueError:
        return {"error": "历史大盘概览快照格式错误", "reason_code": "market_snapshot_invalid"}
    except Exception:
        logger.exception("历史大盘概览数据库读取失败")
        return {"error": "历史大盘概览数据库读取失败", "reason_code": "market_snapshot_read_failed"}

    saved = mark_saved_snapshot(overview, saved_date)
    # 旧汇总缺少逐股量额及竞价状态，名录和排除数均不足以证明采用了当前口径。
    if saved.get("sample_version") != OVERVIEW_SAMPLE_VERSION:
        saved.update(sample_version="legacy", sample_warning="历史快照统计口径未核实，涨跌家数不可直接比较。")
    result: dict[str, Any] = {"overview": saved, "limit_up_down": None}
    try:
        limits = get_cached_snapshot_by_date("limit_up_down", saved_date, strict=True)
        if isinstance(limits, dict) and all(
            isinstance(limits.get(key), dict) and type(limits[key].get("count")) is int
            for key in ("limit_up", "limit_down")
        ):
            limit_day = limits.get("trade_date")
            if actual and limit_day != actual:
                result["limit_status"] = "date_mismatch" if limit_day else "date_unverified"
            else:
                result["limit_up_down"] = mark_saved_snapshot(limits, saved_date)
        else:
            result["limit_status"] = "missing" if limits is None else "invalid"
    except ValueError:
        result["limit_status"] = "invalid"
    except Exception:
        logger.exception("历史涨跌停数据库读取失败")
        result["limit_status"] = "read_failed"
    return {"data": result}


def list_available_dates(cache_key: str, limit: int = 30) -> list[str]:
    """列出指定缓存键的所有可用日期（倒序，最近优先）

    Args:
        cache_key: 缓存键（如 limit_up_down）
        limit: 返回的最大日期数

    Returns:
        日期列表 ["2026-08-22", "2026-08-21", ...]
    """
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT DISTINCT trade_date
                    FROM market_snapshot_cache
                    WHERE cache_key = %s
                    ORDER BY trade_date DESC
                    LIMIT %s
                """, (cache_key, limit))
                return [str(row[0]) for row in cursor.fetchall()]
        finally:
            conn.close()
    except Exception as e:
        logger.warning("查询可用日期列表失败: %s", cache_key)
        return []
