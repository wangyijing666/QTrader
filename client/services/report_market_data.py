"""Spec 112：按已核验的日期装配数据库证据，历史行情读取不触发采集。"""
import logging
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from client.services.data_source import normalize_stock_code
from client.services.db_pool import execute_query
from client.services.kline_quality import REAL_BAR_SQL
from client.services.report_analysis import AnalysisInput, BENCHMARK, Bar, analyze, positive, security_kind
from client.services.report_dates import BEIJING, Coverage, resolve_report_date, session_coverage
from client.services.report_evidence import load_proofs
from client.services.trading_calendar import VerifiedTradingDays

logger = logging.getLogger(__name__)


def _marks(items: tuple) -> str:
    return ",".join(["%s"] * len(items))


def _tdx_counts(days: tuple[date, ...], known_by: datetime | None = None) -> dict[date, int]:
    time_filter = " AND COALESCE(available_at,created_at)<=%s" if known_by else ""
    params = (*days, known_by.astimezone(BEIJING).replace(tzinfo=None)) if known_by else days
    rows = execute_query(
        "SELECT trade_date, COUNT(DISTINCT stock_code) AS n FROM trade_stock_daily "
        f"WHERE data_source='tdx' AND trade_date IN ({_marks(days)}) AND {REAL_BAR_SQL}{time_filter} GROUP BY trade_date", params,
    )
    return {row["trade_date"]: row["n"] for row in rows}


def report_coverage(day: date, calendar: VerifiedTradingDays) -> Coverage:
    """按可信日历检查通达信当日及前五个开市日的有效行情。"""
    days = calendar.through(day)[-6:]
    return session_coverage(days, day, _tdx_counts(days))


def load_index_bars(days: tuple[date, ...], *, known_by: datetime | None = None) -> dict[date, Bar]:
    """读取指定交易日的通达信沪深 300 日线并验证量价。"""
    if not days:
        return {}
    sql = ("SELECT trade_date,open_price,high_price,low_price,close_price,volume,amount "
           "FROM review_index_daily WHERE index_code=%s AND data_source='tdx' "
           f"AND trade_date IN ({_marks(days)})")
    params: tuple[Any, ...] = (BENCHMARK, *days)
    if known_by is not None:
        sql += " AND available_at<=%s"
        params += (known_by.astimezone(BEIJING).replace(tzinfo=None),)
    result: dict[date, Bar] = {}
    for row in execute_query(sql, params):
        o, h, low, close = (row[key] for key in ("open_price", "high_price", "low_price", "close_price"))
        if all(map(positive, (o, h, low, close, row["volume"], row["amount"]))) and low <= min(o, close) <= max(o, close) <= h:
            result[row["trade_date"]] = Bar(close, row["volume"], row["amount"])
    return result


def load_analysis_input(days: tuple[date, ...], *, codes: tuple[str, ...] = (),
                        known_by: datetime | None = None, market_sessions: int = 7,
                        include_industry: bool = True) -> AnalysisInput:
    """默认按报表取七日；轮动按申明的全市场窗口和前置覆盖基数取证。"""
    if market_sessions < 2:
        raise ValueError("全市场行情窗口至少包含两个收盘日")
    days = days[-max(22, market_sessions + 5):]
    if not days:
        raise ValueError("没有已核验的行情日期")
    codes = tuple(sorted({normalize_stock_code(code) for code in codes} - {""}))
    market_days = days[-market_sessions:]
    extra_days = days[:-market_sessions]
    failures: set[str] = set()

    def read(task: str, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        try:
            return execute_query(sql, params)
        except Exception as exc:
            failures.add(task)
            logger.warning("共享分析取数失败 %s：%s", task, exc)
            return []

    stock_cols = ("SELECT stock_code,trade_date,close_price,volume,amount FROM trade_stock_daily "
                  "WHERE data_source='tdx' AND ")
    stock_params: tuple = ()
    if known_by is not None:
        stock_cols += "COALESCE(available_at,created_at)<=%s AND "
        stock_params = (known_by.astimezone(BEIJING).replace(tzinfo=None),)

    def stock_bars(rows: list[dict[str, Any]]) -> dict[str, dict[date, Bar]]:
        grouped: dict[str, dict[date, Bar]] = defaultdict(dict)
        for row in rows:
            code = row["stock_code"]
            if security_kind(code) == "a_share" or code in codes:
                grouped[code][row["trade_date"]] = Bar(row["close_price"], row["volume"], row["amount"])
        return dict(grouped)

    stocks = stock_bars(read("stocks", stock_cols + f"trade_date IN ({_marks(market_days)})", (*stock_params, *market_days)))
    if codes and extra_days:
        extra = stock_bars(read("stock_history", stock_cols +
                               f"trade_date IN ({_marks(extra_days)}) AND stock_code IN ({_marks(codes)})",
                               (*stock_params, *extra_days, *codes)))
        for code, rows in extra.items():
            stocks.setdefault(code, {}).update(rows)
    industry = {row["stock_code"]: row["industry"] for row in
                read("industry", "SELECT stock_code,industry FROM trade_stock WHERE industry IS NOT NULL")
                if row["industry"] and row["industry"].strip()} if include_industry else {}
    try:
        counts = _tdx_counts(days[-(market_sessions + 5):], known_by)
    except Exception as exc:
        counts = {}
        failures.add("counts")
        logger.warning("共享分析覆盖读取失败：%s", exc)
    try:
        proofs = load_proofs(market_days[0], market_days[-1], known_by=known_by)
    except Exception as exc:
        failures.add("proofs")
        logger.warning("共享分析价格凭据读取失败：%s", exc)
        proofs = {}

    try:
        index = load_index_bars(market_days, known_by=known_by)
    except Exception as exc:
        index = {}
        failures.add("index")
        logger.warning("共享分析取数失败 index：%s", exc)
    return AnalysisInput(days, stocks, index, industry, proofs, counts, frozenset(failures), known_by)


def recalculate_brief_market(day: date, now: datetime, calendar: VerifiedTradingDays) -> dict[str, Any]:
    """按报表交易日只读回算市场证据，不读取持仓、计划、候选池或运行时源。"""
    target = resolve_report_date(day, "brief", now, calendar)
    if target.mode != "market_recalculation":
        raise ValueError("正式晨报不能从历史回算入口生成")
    inputs = load_analysis_input(calendar.through(target.market_as_of))
    coverage = session_coverage(inputs.days, target.market_as_of, inputs.counts)
    reason = ("read_failed" if "counts" in inputs.failures else coverage.reason
              or ("missing_previous" if not inputs.counts.get(target.previous) else None))
    status = ("unavailable" if reason else "partial" if inputs.failures else "available")
    return {
        "trade_date": str(day), "market_as_of": str(target.market_as_of),
        "generated_at": datetime.now(BEIJING).isoformat(), "mode": target.mode,
        "status": status, "reason": reason, "failed_sources": sorted(inputs.failures),
        "coverage": asdict(coverage), "calendar_source": calendar.source,
        "analysis": analyze(inputs, target.market_as_of).public() if reason is None else None,
    }
