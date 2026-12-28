"""数据完整性看板 — 表元数据驱动的数据清单与新鲜度矩阵（spec 47）

spec 46 的「数据补充告警」回答的是布尔问题（某采集数据是否落后），本模块回答
**矩阵问题**：每张采集表当前有多少行、覆盖多少标的、数据到哪天、最近一次成功采集
是什么时候、处于 fresh/warn/stale/idle/unknown 哪一档。

设计要点（源自参考项目调研报告 §3，并修掉它的问题）：
  - **元数据驱动**：`TASK_DATA_META` 描述 table/date_field/entity_field/fresh_mode，
    判定逻辑与任务清单解耦；表名/字段名来自常量并经**标识符白名单校验**（不做 f-string 直拼外部输入）
  - **不跑全表 COUNT(*)**：5.6M 行表 COUNT(*) 实测 2.44s，会卡页面；改为
    `information_schema.TABLES` 批量估算（7 表 0.09s）并**显式标注 estimated**
  - **日期口径不能代表新鲜度的表一律走 `run`**：财务（季度）、宏观（月度）、
    日历/催化剂含未来事件。研报单独统计评级发布日期和预测年度。
  - **空空如也 ≠ 落后**：`row_count=0` 记 `idle`，与 `stale` 分开（spec 46 会静默漏报这种）

用法:
    from client.services.data_inventory import build_inventory
    build_inventory()          # 供 GET /api/local/tasks/inventory 与「定时任务」页看板使用
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime
from typing import Any, Callable, Optional

from client.services.data_gap_alert import (
    default_is_trading_day,
    expected_date_for,
    task_name_of,
    trading_days_between,
)

logger = logging.getLogger(__name__)

# ── 新鲜度阈值 ──────────────────────────────────────────────────────
# trade_day 口径按**缺失交易日数**（≈一周 = 5 个交易日）；run 口径按**日历天数**
WARN_LAG_TRADING_DAYS = 5
WARN_LAG_CALENDAR_DAYS = 7

# SQL 标识符白名单（表名/字段名只允许小写字母数字下划线，且不以数字开头）
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

# ── 表元数据（字段名已与真实库结构逐一核对）────────────────────────
# fresh_mode:
#   trade_day — 数据日期即新鲜度依据（日频网格数据），比较「最近交易日」
#   run       — 数据日期不能代表新鲜度（季度/月度/含未来日期），比较「最近成功采集」
# coverage:      True 时额外统计「最新日期的行数与标的数」（覆盖率，需走索引）
# entity_count:  是否统计「全表去重标的数」；大表上 `COUNT(DISTINCT)` 昂贵
#                （实测 trade_stock_daily 2.23s，是全表扫描），故按表开关
# ingest_field:  数据侧最近**写入**时间列，用于与「最近成功采集」对照，
#                暴露「任务自称成功但数据未更新」这类差异（spec 47 §7.1）。
#                **只在 fresh_mode="run" 的表上启用**：这些表的"任务成功 ≠ 数据更新"
#                风险最高，且表小（实测 ≤0.07s）；trade_day 表的数据日期本身即新鲜度依据，
#                而 trade_stock_daily.created_at / trade_stock_news.created_at **无索引**
#                （实测 MAX() 全扫 3.14s / 0.75s），故不查。
# 原始表库存按七类采集任务统计。报表补全与板块收益、资金归档由各自的月历按版本核对。
NON_COLLECTOR_TASKS: set[str] = {
    "morning_brief", "plan_review", "report_backfill", "tdx_file_check", "tdx_minute",
    "sector_rotation_daily", "sector_rotation_fund_daily", "sector_rotation_backfill",
    "close_factors",  # 从日线和行业归档生成收盘因子快照。
    "factor_research", "industry_factor_replay",  # 手动因子检验及冻结输入复验。
}

TASK_DATA_META: dict[str, dict[str, Any]] = {
    "tdx_import": {
        "table": "trade_stock_daily",
        "date_field": "trade_date",
        "entity_field": "stock_code",
        "fresh_mode": "trade_day",
        "coverage": True,
        "coverage_quality_field": "volume",  # 只把"有成交量"的标的算有效覆盖，
                                             # 否则 QMT 占位行（量额全 0）会让坏数据判「正常」
        "entity_count": False,       # 5.6M 行全表 COUNT(DISTINCT) 需 2.23s，用覆盖率替代
        "ingest_field": None,        # created_at 无索引，MAX() 全扫 3.14s
        "note": "覆盖标的 = 最新交易日有成交量的标的数 / 当日全部标的数（量额为 0 视为占位/停牌）",
    },
    "news": {
        "table": "trade_stock_news",
        "date_field": "published_at",
        "entity_field": "stock_code",
        "fresh_mode": "trade_day",
        "coverage": False,
        "entity_count": True,
        "ingest_field": None,        # created_at 无索引，MAX() 需 0.75s
        "note": "全市场补采仅检查来源近期搜索结果；有新闻的标的数和检查进度都不代表新闻完整率。",
    },
    "financial": {
        "table": "trade_stock_financial",
        "date_field": "report_date",
        "entity_field": "stock_code",
        "fresh_mode": "run",
        "coverage": False,
        "entity_count": True,
        "ingest_field": "fetched_at",
        "note": "财务为季度数据（report_date 为报告期），新鲜度按采集运行判定",
    },
    "macro": {
        "table": "macro_indicators",
        "date_field": None,          # 实测 published_at 全为 NULL
        "period_field": "period",    # 月度指标和国债观测日，仅作展示
        "entity_field": None,
        "fresh_mode": "run",
        "coverage": False,
        "entity_count": False,
        "ingest_field": "fetched_at",
        "note": "各指标按各自频率发布，最新一期见上表。",
    },
    "report": {
        "table": "trade_report_consensus",
        "date_field": "report_date",
        "entity_field": "stock_code",
        "fresh_mode": "run",
        "coverage": False,
        "entity_count": True,
        "ingest_field": "created_at",
        "note": "只收录机构首次评级和评级变化。无公开研报或预测的标的不计为缺口。",
    },
    "calendar": {
        "table": "trade_calendar_event",
        "date_field": "event_date",
        "entity_field": None,
        "fresh_mode": "run",
        "coverage": False,
        "entity_count": False,
        "ingest_field": "updated_at",
        "note": "库存包含已预排的未来事件；日期范围不代表逐日都有事件。未公布或来源未提供的数值留空。",
    },
    "catalyst": {
        "table": "trade_calendar_catalyst",
        "date_field": "event_date",
        "entity_field": None,
        "fresh_mode": "run",
        "coverage": False,
        "entity_count": False,
        "ingest_field": "fetched_at",
        "note": "只统计有发布机构原文且未撤回的排期。未公布的政策、解禁和 IPO 日期不推算。",
    },
}


# ── 依赖注入点 ──────────────────────────────────────────────────────


def _query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """缺省 DB 查询（连接池）"""
    from client.services.db_pool import execute_query

    return execute_query(sql, params)


def _identifier_guard(name: str) -> str:
    """SQL 标识符白名单校验：非法即抛（防注入，不做裸拼接）"""
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"非法 SQL 标识符: {name!r}")
    return name


def _as_date(value: Any) -> Optional[date]:
    """DB 值 → date（date/datetime/'YYYY-MM-DD[ HH:MM:SS]'）"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:19]).date()
    except Exception:  # noqa: BLE001
        try:
            return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
        except Exception:  # noqa: BLE001
            return None


# ── 取数 ────────────────────────────────────────────────────────────


def _estimated_rows(query: Callable[..., list[dict[str, Any]]],
                    tables: list[str]) -> dict[str, int]:
    """一批取回各表估算行数（information_schema，0.09s/7 表）

    InnoDB 的 TABLE_ROWS 是估算值（实测偏低 1%~14%），调用方须标注 estimated。
    """
    for t in tables:
        _identifier_guard(t)
    placeholders = ", ".join(["%s"] * len(tables))
    rows = query(
        "SELECT TABLE_NAME AS t, TABLE_ROWS AS n FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ({placeholders})",
        tuple(tables),
    )
    return {str(r.get("t")): int(r.get("n") or 0) for r in (rows or [])}


def _table_facts(query: Callable[..., list[dict[str, Any]]], meta: dict[str, Any]) -> dict[str, Any]:
    """每表 1 条查询取回：去重标的数 + 数据日期区间 + 最近写入时间

    `entity_count=False` 的表**不跑** `COUNT(DISTINCT)`（大表全扫描，实测 2.23s）。
    """
    table = _identifier_guard(meta["table"])
    selects: list[str] = []
    entity_field = meta.get("entity_field")
    date_field = meta.get("date_field")
    period_field = meta.get("period_field")
    if entity_field and meta.get("entity_count", True):
        selects.append(f"COUNT(DISTINCT {_identifier_guard(entity_field)}) AS n_entity")
    if date_field:
        guarded = _identifier_guard(date_field)
        if table == "trade_report_consensus":
            rating_date = f"CASE WHEN source_file='eastmoney' THEN {guarded} END"
            selects.extend([
                f"MIN({rating_date}) AS d_min", f"MAX({rating_date}) AS d_max",
                f"MAX(CASE WHEN source_file='ths_consensus' THEN YEAR({guarded}) END) AS forecast_year",
                "COUNT(DISTINCT CASE WHEN source_file='ths_consensus' THEN stock_code END) AS forecast_stocks",
                "COUNT(DISTINCT CASE WHEN source_file='ths_consensus' AND revenue_forecast IS NOT NULL "
                "THEN stock_code END) AS profit_stocks",
            ])
        else:
            selects.append(f"MIN({guarded}) AS d_min")
            selects.append(f"MAX({guarded}) AS d_max")
    if period_field:
        selects.append(f"MAX({_identifier_guard(period_field)}) AS p_max")
    if meta.get("ingest_field"):
        selects.append(f"MAX({_identifier_guard(meta['ingest_field'])}) AS i_max")
    if not selects:
        return {}
    where = ""
    if table == "trade_calendar_catalyst":
        from client.services.catalyst_storage import PUBLISHED_EVENT_FILTER
        selects.append("COUNT(*) AS published_count")
        where = f" WHERE {PUBLISHED_EVENT_FILTER}"
    rows = query(f"SELECT {', '.join(selects)} FROM {table}{where}", ())
    return rows[0] if rows else {}


def _coverage(query: Callable[..., list[dict[str, Any]]], meta: dict[str, Any]) -> dict[str, Any]:
    """最新日期的行数/标的数（覆盖率，仅 coverage=True 且走索引时调用）

    `coverage_quality_field`（仅日K表配置为 `volume`）：把"有成交量的标的数"作为
    **有效覆盖标的数**，而分母仍是当日全部标的数。原因：QMT 对无本地缓存的历史会
    写入"四价相等、量额全 0"的**占位行**（2026-09-24 实测 09-21/09-23 两天各 85%），
    按老口径 `COUNT(*)` 会把占位行算作覆盖，导致看板对两天坏数据判「正常」（假绿）。
    """
    if not meta.get("coverage") or not meta.get("date_field") or not meta.get("entity_field"):
        return {}
    table = _identifier_guard(meta["table"])
    date_field = _identifier_guard(meta["date_field"])
    entity_field = _identifier_guard(meta["entity_field"])
    quality_field = meta.get("coverage_quality_field")
    cond = f"AND {_identifier_guard(quality_field)} > 0" if quality_field else ""
    rows = query(
        f"SELECT COUNT(DISTINCT {entity_field}) AS n_stocks, "
        f"COUNT(DISTINCT CASE WHEN 1=1 {cond} THEN {entity_field} END) AS n_stocks_valid "
        f"FROM {table} WHERE {date_field} = (SELECT MAX({date_field}) FROM {table})",
        (),
    )
    if not rows:
        return {}
    r = rows[0]
    # latest_date_stocks=有效（有量）标的数；latest_date_rows=当日全部标的数（分母）
    valid = r.get("n_stocks_valid")
    total = r.get("n_stocks")
    if valid is None:            # 兼容旧口径/无质量字段的表
        valid = r.get("n_stocks")
    if total is None:
        total = r.get("n_rows")
    return {"n_stocks": valid, "n_rows": total}


def _last_success_map(query: Callable[..., list[dict[str, Any]]]) -> dict[str, tuple[str, str]]:
    """批量读取整轮成功的开始时间与完成时间。"""
    from client.services.task_history_storage import DAILY_IMPORT_HISTORY_SQL, FULL_COLLECTION_SUCCESS_SQL

    rows = query(
        "SELECT task_key AS k, MAX(started_at) AS t, MAX(finished_at) AS finished_at FROM task_run_history "
        f"WHERE {FULL_COLLECTION_SUCCESS_SQL} AND ({DAILY_IMPORT_HISTORY_SQL}) GROUP BY task_key",
        (),
    )
    return {str(row["k"]): (str(row["t"]), str(row["finished_at"])) for row in rows}


def read_collection_status() -> list[dict[str, Any]]:
    """总览轮询实时状态和最后一轮记录，独立于数据库存聚合。"""
    from client.services.task_history_storage import query_latest_collection_attempts
    from client.services.task_registry import list_tasks

    tasks = list_tasks()
    attempts = query_latest_collection_attempts(list(TASK_DATA_META))
    return [{
        "key": task["key"],
        "running": task["running"] and task.get("mode") not in ("minute", "inventory"),
        "cancel_requested": task["cancel_requested"],
        "scope": task["scope"],
        "scope_options": task["scope_options"],
        "collection_progress": task["collection_progress"],
        "last_attempt": attempts.get(task["key"]),
    } for task in tasks if task["key"] in TASK_DATA_META]


def _fast_news_facts(query: Callable[..., list[dict[str, Any]]]) -> dict[str, Any]:
    """只读关注快讯库存和最近一条扫描记录，不用空记录推断覆盖。"""
    stock = query("SELECT COUNT(*) AS total, MAX(published_at) AS latest FROM trade_fast_news", ())
    scans = query(
        "SELECT trade_date, JSON_LENGTH(pending) AS pending, "
        "JSON_LENGTH(latest_window, '$.codes') AS watched, "
        "JSON_UNQUOTE(JSON_EXTRACT(latest_window, '$.cutoff')) AS cutoff "
        "FROM trade_fast_news_progress ORDER BY trade_date DESC LIMIT 1", (),
    )
    row = stock[0]
    scan = scans[0] if scans else None
    cutoff = scan.get("cutoff") if scan else None
    return {
        "row_count": int(row["total"]),
        "latest_published_at": str(row["latest"]) if row.get("latest") else None,
        "scan_date": str(scan["trade_date"]) if scan else None,
        "last_cutoff_at": datetime.fromisoformat(cutoff).strftime("%Y-%m-%d %H:%M:%S") if cutoff else None,
        "pending_windows": scan["pending"] if scan else None,
        "watched_codes": scan["watched"] if scan else None,
    }


# ── 新鲜度判定 ──────────────────────────────────────────────────────


def _classify(fresh_mode: str, base: Optional[date], expected: Optional[date],
              is_td: Callable[[date], bool], row_count: int,
              error: Optional[str]) -> tuple[str, Optional[int]]:
    """(fresh 状态, lag_days)

    - 查询出错 → stale（原因由 error 字段承载）
    - 表为空 → idle（**与 stale 区分**：空空如也不是落后）
    - trade_day → 缺失**交易日数**：0 fresh / ≤5 warn / >5 stale
    - run       → 落后**日历天数**：≤0 fresh / ≤7 warn / >7 stale
    """
    if error:
        return "stale", None
    if int(row_count or 0) == 0:
        return "idle", None
    if expected is None or base is None:
        return "unknown", None

    if fresh_mode == "trade_day":
        if base >= expected:
            return "fresh", 0
        missing, _ = trading_days_between(base, expected, is_td)
        lag = len(missing)
        if lag == 0:
            return "fresh", 0
        return ("warn" if lag <= WARN_LAG_TRADING_DAYS else "stale"), lag

    lag = (expected - base).days
    if lag <= 0:
        return "fresh", 0
    return ("warn" if lag <= WARN_LAG_CALENDAR_DAYS else "stale"), lag


def build_inventory(now: Optional[datetime] = None,
                    is_td: Optional[Callable[[date], bool]] = None,
                    query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                    ) -> dict[str, Any]:
    """构建数据完整性矩阵（**只读**，不写任何业务表）

    Args:
        now: 当前时间（可注入，便于测试）
        is_td: 交易日判定；缺省 trading_calendar
        query_fn: DB 查询 (sql, params) -> list[dict]；缺省连接池

    Returns:
        {"checked_at", "expected_date", "summary": {...}, "tasks": [...]}，见 spec 47 §2.2。
        单表查询失败只影响该项（fresh=stale + error），**不抛异常**。
    """
    now = now or datetime.now()
    is_td = is_td or default_is_trading_day
    query = query_fn or _query

    tables = [meta["table"] for meta in TASK_DATA_META.values()]

    estimated: dict[str, int] = {}
    try:
        estimated = _estimated_rows(query, tables)
    except Exception as e:  # noqa: BLE001 — 估算失败不阻断（row_count 记 0 → idle 也可容忍）
        logger.warning("[INV] 估算行数失败（忽略）: %s", e)

    last_success: dict[str, tuple[str, str]] = {}
    try:
        last_success = _last_success_map(query)
    except Exception as e:  # noqa: BLE001
        logger.warning("[INV] 读取采集历史失败（忽略）: %s", e)

    tasks: list[dict[str, Any]] = []
    for task_key, meta in TASK_DATA_META.items():
        expected = expected_date_for(task_key, now, is_td)
        row_count = int(estimated.get(meta["table"]) or 0)

        error: Optional[str] = None
        facts: dict[str, Any] = {}
        coverage: dict[str, Any] = {}
        details: dict[str, Any] = {}
        try:
            facts = _table_facts(query, meta)
            if task_key == "macro":
                macro_rows = query(
                    "SELECT indicator, period, value, unit FROM macro_indicators "
                    "WHERE (indicator, period) IN "
                    "(SELECT indicator, MAX(period) FROM macro_indicators GROUP BY indicator)",
                    (),
                )
                details["macro_latest"] = [
                    {**item, "value": float(item["value"])} for item in macro_rows
                ]
            elif task_key == "report":
                details["report_summary"] = {
                    "forecast_year": facts.get("forecast_year"),
                    "forecast_stocks": int(facts.get("forecast_stocks") or 0),
                    "profit_stocks": int(facts.get("profit_stocks") or 0),
                }
            elif task_key == "catalyst":
                row_count = int(facts.get("published_count") or 0)
        except Exception as e:  # noqa: BLE001 — 单表失败不影响整块看板
            error = str(e)[:120]
        if task_key == "news":
            try:
                details["fast_news"] = _fast_news_facts(query)
            except Exception as e:  # noqa: BLE001 — 快讯库存失败不覆盖个股新闻状态
                logger.warning("[INV] 关注快讯库存读取失败: %s", e)
                details["fast_news"] = {"error": "无法读取关注快讯库存与补扫记录"}
        if not error:
            try:
                coverage = _coverage(query, meta)
            except Exception as e:  # noqa: BLE001
                error = str(e)[:120]

        # 只采纳该表元数据声明过的字段（未声明的列即使查出来也忽略）
        data_min = _as_date(facts.get("d_min")) if meta.get("date_field") else None
        data_max = _as_date(facts.get("d_max")) if meta.get("date_field") else None
        entity_count = (int(facts["n_entity"])
                        if meta.get("entity_field") and meta.get("entity_count", True)
                        and facts.get("n_entity") is not None
                        else None)
        period_max = (str(facts["p_max"])
                      if meta.get("period_field") and facts.get("p_max") else None)
        last_ingest_at = (str(facts["i_max"])
                          if meta.get("ingest_field") and facts.get("i_max") else None)
        started_at, last_success_at = last_success.get(task_key, (None, None))
        base = data_max if meta["fresh_mode"] == "trade_day" else _as_date(started_at)
        fresh, lag = _classify(meta["fresh_mode"], base, expected, is_td, row_count, error)

        tasks.append({
            "task_key": task_key,
            "task_name": task_name_of(task_key),
            "table": meta["table"],
            "date_field": meta.get("date_field"),
            "entity_field": meta.get("entity_field"),
            "fresh_mode": meta["fresh_mode"],
            "row_count": row_count,
            "row_count_estimated": task_key != "catalyst",
            "entity_count": entity_count,
            "latest_date_rows": (int(coverage["n_rows"]) if coverage.get("n_rows") is not None else None),
            "latest_date_stocks": (int(coverage["n_stocks"]) if coverage.get("n_stocks") is not None else None),
            "data_min_date": str(data_min) if data_min else None,
            "data_max_date": str(data_max) if data_max else None,
            "data_max_period": period_max,
            "last_ingest_at": last_ingest_at,
            "last_success_at": last_success_at,
            "expected_date": expected.isoformat() if expected else None,
            "fresh": fresh,
            "lag_days": lag,
            "note": meta.get("note"),
            "error": error,
            **details,
        })

    expected_kline = expected_date_for("tdx_import", now, is_td)
    summary = {"total": len(tasks), "fresh": 0, "warn": 0, "stale": 0, "idle": 0, "unknown": 0}
    for item in tasks:
        state = item["fresh"]
        if state in summary:
            summary[state] += 1

    return {
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expected_date": expected_kline.isoformat() if expected_kline else None,
        "summary": summary,
        "tasks": tasks,
    }
