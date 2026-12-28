"""QMT 不可用时的 MySQL 兜底（09-03 spec）

设计前提：**只切换到 MySQL 里的真实历史数据**，不伪造、不填占位——与
CLAUDE.md「禁止 fallback / 禁止模拟数据兜底」并不冲突：这不是降级到假数据，
而是在实时源不可用时改用另一个**真实数据源**。

合规边界（见 spec §1）：
  1. 只读已有表，不补空值、不造占位行、不用前值填充
  2. 所有兜底结果带 `source`/`as_of`/`stale`，供路由层透传、前端如实提示
  3. 无来源的能力（实时行情 / 账户）**不在此提供假数据**，由调用方明确报错
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from math import isfinite
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ── 日K ──

_DAY_PERIODS = {"1d", "day", "daily"}


def _daily_table(code: str, tdx_only: bool) -> tuple[str, str, str]:
    """确定股票或指数的库内日线位置与来源条件。"""
    if tdx_only:
        from client.services.market_review import INDEX_CODES

        if any(code == symbol for symbol, _ in INDEX_CODES):
            return "review_index_daily", "index_code", " AND data_source='tdx'"
        return "trade_stock_daily", "stock_code", " AND data_source='tdx'"
    return "trade_stock_daily", "stock_code", ""


def _period_start(day: date, period: str) -> date:
    if period == "1w":
        return day - timedelta(days=day.weekday())
    months = {"1M": 1, "1Q": 3, "1Y": 12}[period]
    return date(day.year, (day.month - 1) // months * months + 1, 1)


def aggregate_mysql_kline(code: str, period: str, count: int, *, tdx_only: bool = False) -> Optional[dict[str, Any]]:
    """在日线库存内按自然周期取数，标出不能确认完整的首尾或缺数周期。"""
    from client.services.db_pool import execute_query
    from client.services.trading_calendar import is_degraded, is_trading_day

    if period not in {"1w", "1M", "1Q", "1Y"} or count <= 0:
        return None
    table, code_column, source_filter = _daily_table(code, tdx_only)
    bounds = execute_query("SELECT MIN(trade_date) AS first_day, MAX(trade_date) AS last_day "
                           f"FROM {table} WHERE {code_column}=%s{source_filter}", (code,))
    last = bounds[0]["last_day"] if bounds else None
    if last is None:
        return None
    earliest = bounds[0]["first_day"]
    start = _period_start(last, period)
    for _ in range(min(count, 1000) - 1):
        if start <= earliest:
            break
        start = _period_start(start - timedelta(days=1), period)
    rows = execute_query(
        "SELECT trade_date, open_price, high_price, low_price, close_price, volume, amount, data_source "
        f"FROM {table} WHERE {code_column}=%s AND trade_date BETWEEN %s AND %s{source_filter} ORDER BY trade_date",
        (code, start, last),
    )
    market_days = {r["trade_date"] for r in execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily WHERE trade_date BETWEEN %s AND %s",
        (start, last),
    )}
    groups: dict[date, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(_period_start(row["trade_date"], period), []).append(row)
    data: dict[str, Any] = {"code": code, "period": period, "dates": [], "open": [], "high": [], "low": [],
                            "close": [], "volume": [], "amount": [], "partial_dates": [],
                            "source": "mysql", "stale": True, "aggregation": "daily"}
    today = date.today()
    for first, group in groups.items():
        origins = {r["data_source"] for r in group}
        if origins not in ({"tdx"}, {"qmt_http"}, {"qmt_shared"}):
            continue
        days = {r["trade_date"] for r in group}
        fields = ("open_price", "high_price", "low_price", "close_price", "volume", "amount")
        if any(r[key] is None for r in group for key in fields):
            continue
        values = [tuple(float(r[key]) for key in fields) for r in group]
        if any(not all(isfinite(v) for v in row) or min(row[:4]) <= 0 or min(row[4:]) < 0
               or row[2] > min(row[0], row[3]) or row[1] < max(row[0], row[3]) for row in values):
            continue
        final_day = group[-1]["trade_date"].strftime("%Y%m%d")
        data["dates"].append(final_day)
        for key, value in zip(("open", "high", "low", "close", "volume", "amount"),
                              (values[0][0], max(v[1] for v in values), min(v[2] for v in values),
                               values[-1][3], sum(v[4] for v in values), sum(v[5] for v in values)), strict=True):
            data[key].append(value)
        day = first
        partial = False
        while _period_start(day, period) == first:
            if day not in days and (day in market_days or (
                is_trading_day(day) and (not is_degraded(day) or day > last or day < earliest)
            )):
                partial = True
                break
            if day > today and day.weekday() < 5:
                partial = True
                break
            day += timedelta(days=1)
        if partial:
            data["partial_dates"].append(final_day)
    if not data["dates"]:
        return None
    data["as_of"] = data["dates"][-1]
    if tdx_only:
        data["data_source"] = "tdx"
    return data


def kline_from_mysql(code: str, period: str = "1d",
                     count: int = 240,
                     end_date: Optional[str] = None, *, tdx_only: bool = False) -> Optional[dict[str, Any]]:
    """从 `trade_stock_daily` 读日K

    仅支持日线——分钟级行情没有库内来源（分时另走 `intraday_cache`），
    传非日线周期时返回 None，**由调用方报错而非伪造数据**。

    Args:
        end_date: 只取该日（含）之前的 K 线（YYYY-MM-DD 字符串或 date）；
                  None = 取最新 count 根（默认行为，供模拟盘历史重演截断到某日）

    Returns:
        kline dict（附 source/as_of/stale）；无数据或非日线返回 None
    """
    if period not in _DAY_PERIODS:
        return None

    from client.services.db_pool import get_conn

    table, code_column, source_filter = _daily_table(code, tdx_only)
    cutoff_filter = " AND trade_date<=%s" if end_date else ""
    amount_column = ", amount" if tdx_only else ""
    params = (code, end_date, int(count)) if end_date else (code, int(count))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT trade_date, open_price, high_price, low_price, close_price, volume{amount_column} FROM {table} "
                f"WHERE {code_column}=%s{cutoff_filter}{source_filter} ORDER BY trade_date DESC LIMIT %s",
                params,
            )
            rows = list(cur.fetchall())
    finally:
        conn.close()

    if not rows:
        return None

    rows = rows[::-1]
    dates = [r[0].strftime("%Y%m%d") for r in rows]
    result = {
        "code": code,
        "period": "1d",
        "dates": dates,
        "open": [float(r[1] or 0) for r in rows],
        "high": [float(r[2] or 0) for r in rows],
        "low": [float(r[3] or 0) for r in rows],
        "close": [float(r[4] or 0) for r in rows],
        "volume": [float(r[5] or 0) for r in rows],
        "source": "mysql",
        "as_of": dates[-1],
        "stale": True,
    }
    if tdx_only:
        result["data_source"] = "tdx"
        result["amount"] = [float(r[6]) if r[6] is not None else None for r in rows]
    return result


def get_archived_daily_prices(code: str, trade_date: str) -> dict[str, Any]:
    """精确读取股票的指定日 MySQL 归档，按库内十进制精度返回价格。"""
    from client.services.db_pool import execute_query
    from client.services.kline_quality import REAL_BAR_SQL

    rows = execute_query(
        "SELECT stock_code, trade_date, open_price, high_price, low_price, close_price, data_source "
        "FROM trade_stock_daily WHERE stock_code=%s AND trade_date=%s AND " + REAL_BAR_SQL,
        (code, trade_date),
    )
    if not rows:
        return {"data": {}}
    row = rows[0]
    prices = {field: format(value, "f") if (value := row[f"{field}_price"]) is not None and value > 0 else None
              for field in ("open", "high", "low", "close")}
    return {"data": {"code": row["stock_code"], "trade_date": row["trade_date"].isoformat(),
                     "source": "mysql", "data_source": row["data_source"], **prices}}


def archived_daily_closes(codes: list[str], trade_date: date) -> dict[str, Decimal]:
    """按指定交易日批量读取通达信归档收盘价，股票与登记指数各查对应表。"""
    from client.services.db_pool import execute_query
    from client.services.kline_quality import REAL_BAR_SQL

    groups: dict[tuple[str, str, str], list[str]] = {}
    for code in codes:
        groups.setdefault(_daily_table(code, tdx_only=True), []).append(code)
    closes = {}
    for (table, code_column, source_filter), symbols in groups.items():
        placeholders = ",".join(["%s"] * len(symbols))
        rows = execute_query(
            f"SELECT {code_column} AS code, close_price FROM {table} "
            f"WHERE trade_date=%s AND {code_column} IN ({placeholders}){source_filter} AND " + REAL_BAR_SQL,
            (trade_date, *symbols),
        )
        closes.update({row["code"]: row["close_price"] for row in rows})
    return closes


def stock_codes_from_mysql() -> list[str]:
    """全市场股票代码（`trade_stock_daily` 内出现过的代码，按代码排序）"""
    from client.services.db_pool import get_conn

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT stock_code FROM trade_stock_daily "
                        "ORDER BY stock_code")
            return [r[0] for r in cur.fetchall() if r[0]]
    finally:
        conn.close()


def stock_names_from_mysql(codes: list[str]) -> dict[str, str]:
    """股票名称（取自已有业务表的 `stock_name` 列）

    取不到的 code **不编造**，直接从结果里缺席（调用方按空名处理）。
    """
    if not codes:
        return {}

    from client.services.db_pool import get_conn

    out: dict[str, str] = {}
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(codes))
            for table in ("trade_stock_financial", "trade_report_consensus",
                          "trade_stock_news"):
                try:
                    cur.execute(
                        f"SELECT stock_code, stock_name FROM {table} "
                        f"WHERE stock_code IN ({placeholders}) AND stock_name <> ''",
                        tuple(codes),
                    )
                    for c, n in cur.fetchall():
                        out.setdefault(c, n)
                except Exception as e:
                    logger.debug("从 %s 取股票名称失败: %s", table, e)
    finally:
        conn.close()
    return out


def intraday_from_cache(code: str, trade_date: str) -> Optional[dict[str, Any]]:
    """分时兜底：命中 `intraday_cache` 则返回，否则 None

    分时没有全量库内来源（只缓存过当天访问过的标的），因此**命中率有限**；
    未命中返回 None 让前端走空态，**不伪造序列**。
    """
    from client.services.intraday_cache import get_cached_intraday

    try:
        cached = get_cached_intraday(code, trade_date)
    except Exception as e:
        logger.debug("读分时缓存失败 [%s]: %s", code, e)
        return None
    if not cached:
        return None
    return {**cached, "source": "mysql", "as_of": trade_date, "stale": True}
