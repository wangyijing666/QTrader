"""数据中心只读查询：日 K 与盘后分钟覆盖、导入记录、新闻和报表月历。"""
from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from threading import Event
from typing import Any, Callable

from client.services.collection_schedule import TASK_SCHEDULE
from client.services.db_pool import execute_query
from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.kline_quality import REAL_BAR_SQL
from client.services.report_dates import BEIJING, POSTCLOSE_START, PREOPEN_END, closed_trade_window, session_coverage
from client.services.trading_calendar import VerifiedTradingDays, get_calendar

_TDX_CUTOFF = TASK_SCHEDULE["tdx_import"][0]


def read_news_calendar(month: date | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """按北京时间自然日统计原文和去重关联标的，不用交易日判断新闻缺口。"""
    today = (now.astimezone(BEIJING) if now is not None else datetime.now(BEIJING)).date()
    first = (month or today).replace(day=1)
    n_days = monthrange(first.year, first.month)[1]
    counts: dict[date, tuple[int, int]] = {}
    if first <= today:
        end = min(first.replace(day=n_days), today) + timedelta(days=1)
        rows = execute_query(
            """WITH daily_news AS (
                 SELECT id, DATE(published_at) AS day, stock_code
                 FROM trade_stock_news WHERE published_at >= %s AND published_at < %s
               )
               SELECT day, COUNT(DISTINCT id) AS articles,
                      COUNT(DISTINCT NULLIF(stock_code, '')) AS stocks
               FROM (
                 SELECT id, day, stock_code FROM daily_news
                 UNION ALL
                 SELECT n.id, n.day, l.stock_code FROM daily_news n
                 JOIN trade_stock_news_link l ON l.news_id = n.id
               ) AS assignments GROUP BY day""",
            (first, end),
        )
        counts = {row["day"]: (int(row["articles"]), int(row["stocks"])) for row in rows}
    days = []
    for number in range(1, n_days + 1):
        day = first.replace(day=number)
        articles, stocks = counts.get(day, (0, 0)) if day <= today else (None, None)
        days.append({"date": day.isoformat(), "article_count": articles, "stock_count": stocks})
    return {"month": first.isoformat()[:7], "today": today.isoformat(), "days": days}


def _verified_days() -> VerifiedTradingDays | None:
    """没有可信交易日历时，仅显示实际数据，不推测开市日。"""
    try:
        return get_calendar().verified_days()
    except ValueError:
        return None


def _report_runs(task: str, start: date, end: date) -> dict[date, dict[str, Any]]:
    """读取期间每个执行日的最近尝试，优先保留已有生成证据的晨报。"""
    rows = execute_query(
        "SELECT status, started_at, finished_at, error, IF(JSON_VALID(result), result, '{}') AS result "
        "FROM task_run_history WHERE task_key = %s AND started_at >= %s AND started_at < %s "
        "ORDER BY started_at DESC, id DESC",
        (task, start, end),
    )
    runs: dict[date, dict[str, Any]] = {}
    priority = {"generated": 2, "legacy": 1}
    for row in rows:
        day = row["started_at"].date()
        result = json.loads(row["result"])
        if not isinstance(result, dict):
            result = {}
        status = row["status"]
        reason = row["error"] or result.get("reason")
        market_as_of = None
        if status == "completed":
            reported = result.get("date")
            if task == "morning_brief" and reported == str(day):
                status, market_as_of = "generated", result.get("market_as_of")
            elif (task == "morning_brief" and isinstance(reported, str) and reported < str(day)
                  and {"advancers", "decliners", "picks", "pushed", "suspicious"} <= result.keys()):
                # 旧版任务成功结果中的 date 是行情截止日。运行日来自 started_at。
                status, market_as_of = "legacy", reported
            else:
                status = "missing"
                reason = reason or ("任务已结束，未记录该日晨报生成结果" if task == "morning_brief"
                                    else "任务已结束，尚未找到该日复盘归档")
        if day in runs and priority.get(status, 0) <= priority.get(runs[day]["status"], 0):
            continue
        runs[day] = {
            "status": status, "reason": reason, "market_as_of": market_as_of,
            "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
        }
    return runs


def read_report_calendar(kind: str, month: date | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """按可信日历标出每个交易日的晨报或盘后复盘状态，以正式记录确认是否完成。"""
    local = now.astimezone(BEIJING) if now is not None else datetime.now(BEIJING)
    today = local.date()
    first = (month or today).replace(day=1)
    last = first.replace(day=monthrange(first.year, first.month)[1])
    return {"month": first.isoformat()[:7], "today": str(today),
            "days": read_report_days(kind, first, last, now=local, calendar=_verified_days())}


def read_report_days(kind: str, first: date, last: date, *, now: datetime,
                     calendar: VerifiedTradingDays | None) -> list[dict[str, Any]]:
    """按闭区间读取报表状态，月历与滚动补全共用同一套缺口判断。"""
    from client.services.report_brief_archive import brief_archive_dates_in_range, formal_briefs_in_range
    from client.services.report_review_archive import review_dates_in_range

    local = now.astimezone(BEIJING)
    today = local.date()
    sessions = calendar.days if calendar else ()
    open_dates = set(sessions)
    is_brief = kind == "brief"
    cutoff = PREOPEN_END if is_brief else POSTCLOSE_START
    archives: dict[date, str] = {}
    brief_archives: dict[date, str] = {}
    formal: dict[date, dict[str, Any]] = {}
    runs: dict[date, dict[str, Any]] = {}
    if first <= today:
        end = min(last, today) + timedelta(days=1)
        runs = _report_runs("morning_brief", first, end) if is_brief else {}
        if is_brief:
            brief_archives = brief_archive_dates_in_range(first, end)
            formal = formal_briefs_in_range(first, end, local)
        else:
            archives = review_dates_in_range(first, end)

    days: list[dict[str, Any]] = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        attempt = formal.get(day) or runs.get(day, {})
        verified = bool(sessions and sessions[0] <= day <= sessions[-1])
        pending = day == today and local.time() < cutoff
        if verified and day not in open_dates:
            status = "closed"
        elif day > today:
            status = "future"
        elif day in archives:
            status = archives[day]
        elif attempt.get("status") in {"generated", "legacy"}:
            status = attempt["status"]
        elif day in brief_archives:
            status = "backfilled"
        elif not verified:
            status = "unverified"
        elif attempt:
            status = attempt["status"]
        else:
            status = "pending" if pending else "missing"
        detail = attempt if status == attempt.get("status") else {}
        missing_report = status in {"missing", "failed", "postponed", "skipped", "cancelled"}
        if is_brief:
            # 正式任务和旧版任务保存的是运行摘要，回看需要独立的行情快照。
            can_backfill = verified and not pending and day not in brief_archives and day not in formal and (
                missing_report or status in {"generated", "legacy"}
            )
        else:
            can_backfill = not pending and missing_report
        days.append({
            "date": str(day), "status": status, "reason": detail.get("reason"),
            "market_as_of": brief_archives[day] if status == "backfilled" else detail.get("market_as_of"),
            "finished_at": detail.get("finished_at"), "can_run": not is_brief and can_backfill,
            "can_backfill": can_backfill,
        })
    return days


def read_kline_calendar(month: date | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """按自然月查询有效标的；用此前五个开市日的覆盖峰值作基准。"""
    local = now.astimezone(BEIJING) if now is not None else datetime.now(BEIJING)
    today = local.date()
    first = (month or today).replace(day=1)
    n_days = monthrange(first.year, first.month)[1]
    calendar = _verified_days()
    sessions = calendar.days if calendar else ()
    latest_trade = None
    if sessions and sessions[0] <= today <= sessions[-1]:
        latest_trade = sessions[bisect_right(sessions, today) - 1]
    start = first
    first_index = bisect_left(sessions, first)
    if first_index and first <= sessions[-1]:
        start = sessions[max(0, first_index - 5)]

    counts: dict[date, int] = {}
    if first <= today:
        end = min(first.replace(day=n_days), today) + timedelta(days=1)
        rows = execute_query(
            "SELECT trade_date, COUNT(DISTINCT stock_code) AS n FROM trade_stock_daily "
            "WHERE trade_date >= %s AND trade_date < %s AND " + REAL_BAR_SQL + " GROUP BY trade_date",
            (start, end),
        )
        counts = {row["trade_date"]: int(row["n"]) for row in rows}

    days: list[dict[str, Any]] = []
    open_dates = set(sessions)
    before_cutoff = local.time() < time.fromisoformat(_TDX_CUTOFF)
    closed_through = today - timedelta(days=int(local.time() < POSTCLOSE_START))
    for day_number in range(1, n_days + 1):
        day = first.replace(day=day_number)
        count = counts.get(day, 0)
        baseline: int | None = None
        ratio: float | None = None
        reason: str | None = None
        if day > today:
            status, valid_count = "future", None
        elif not sessions or not sessions[0] <= day <= sessions[-1]:
            status, valid_count, reason = "unknown", count, "calendar_unverified"
        elif day not in open_dates:
            status, valid_count = "closed", None
        else:
            valid_count = count
            coverage = session_coverage(sessions, day, counts)
            if bisect_left(sessions, day) >= 5 and coverage.baseline:
                baseline, ratio = coverage.baseline, coverage.ratio
            if coverage.ready:
                status = "ready"
            elif day == today and before_cutoff:
                status = "pending"
            elif not count:
                status = "missing"
            elif baseline is None:
                status, reason = "unknown", "missing_baseline"
            else:
                status = "partial"
        days.append({
            "date": day.isoformat(), "status": status, "valid_count": valid_count,
            "baseline_count": baseline, "coverage_ratio": ratio, "reason": reason,
            "can_import": day <= closed_through and day in open_dates,
        })

    return {
        "month": first.isoformat()[:7], "today": today.isoformat(),
        "latest_trade_date": latest_trade.isoformat() if latest_trade else None,
        "checked_at": local.isoformat(timespec="seconds"),
        "scheduled_at": _TDX_CUTOFF, "coverage_threshold": COVERAGE_MIN_RATIO,
        "days": days,
    }


def read_kline_minute_coverage(*, now: datetime | None = None) -> dict[str, Any]:
    """按盘后任务当前自选范围核对最近五个已收盘交易日的实际入库缺口。"""
    from client.services.tdx_import_service import TdxImportService, validate_post_close_minute_readiness

    local = now.astimezone(BEIJING) if now is not None else datetime.now(BEIJING)
    calendar = get_calendar().verified_days()
    sessions = closed_trade_window(local.date(), 5, now=local, calendar=calendar)
    service = TdxImportService()
    codes = service.post_close_watchlist()
    days = []
    for day in reversed(sessions):
        gaps = service.post_close_minute_gaps(day, codes)
        reason = None
        if gaps.missing:
            if not service.config.enabled:
                reason = "通达信导入未启用"
            elif gaps.missing.keys() <= gaps.conflicts.keys():
                reason = "待补标的存在其他来源占用，请核对分钟归档"
            else:
                try:
                    validate_post_close_minute_readiness(day, calendar, local)
                except ValueError as exc:
                    reason = str(exc)
        days.append({
            "date": day.isoformat(),
            "missing_1m": sum(len(periods.get("1m", ())) for periods in gaps.missing.values()),
            "missing_5m": sum(len(periods.get("5m", ())) for periods in gaps.missing.values()),
            "conflict_codes": sorted(gaps.conflicts),
            "can_backfill": bool(gaps.missing) and reason is None,
            "blocked_reason": reason,
        })
    return {"codes": codes, "days": days}


def read_kline_files(day: date, *, cancel: Event | None = None,
                     file_progress_cb: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """返回所选日的本机通达信文件状态和核验计数。"""
    from client.services.tdx_import_service import check_tdx_daily_files, load_tdx_config

    daily = check_tdx_daily_files(load_tdx_config(), day, cancel=cancel, file_progress_cb=file_progress_cb)
    return {
        "date": day.isoformat(), "status": daily["file_status"], "valid_count": daily["target_files"],
        "reference_count": daily["reference_files"], "latest_date": daily["latest_date"],
        "checked_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
    }


# 旧记录的范围来自批次最早/最晚写入日期；区间内不一定每天都有写入。
# 同时纳入执行日在所查日期的记录，供无目标日期或未写入的任务判定。
_IMPORT_HISTORY_SQL = """
SELECT id, status, started_at, finished_at, result, error
FROM (
    SELECT id, status, started_at, finished_at, result, error,
           IF(JSON_VALID(result), result, '{}') AS meta
    FROM task_run_history WHERE task_key = 'tdx_import'
) AS history
WHERE (started_at >= %s AND started_at < %s)
   OR JSON_UNQUOTE(JSON_EXTRACT(meta, '$.target_date')) = %s
   OR %s BETWEEN JSON_UNQUOTE(COALESCE(JSON_EXTRACT(meta, '$.daily.min_date'), JSON_EXTRACT(meta, '$.min_date')))
             AND JSON_UNQUOTE(COALESCE(JSON_EXTRACT(meta, '$.daily.max_date'), JSON_EXTRACT(meta, '$.max_date')))
   OR JSON_CONTAINS_PATH(meta, 'one', %s)
ORDER BY started_at DESC, id DESC
"""


def _daily_import_result(row: dict[str, Any], target: str) -> dict[str, Any] | None:
    """按目标日、写入批次或执行日关联；排除盘点及单独分钟线任务。"""
    try:
        result = json.loads(row["result"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    mode = result.get("mode")
    legacy_daily_wait = (mode is None and result.get("skipped") is True
                         and result.get("reason") == "等待通达信日线下载完成")
    if mode not in ("daily", "all") and not legacy_daily_wait:
        return None

    status = "postponed" if legacy_daily_wait else row["status"]
    daily = result
    error = row["error"]
    gap_import = "gap_month" in result
    if gap_import:
        daily = (result.get("day_results") or {}).get(target)
        if not daily:
            return None
        status, error = daily["status"], None
    elif mode == "all" and isinstance(result.get("daily"), dict):
        daily = result["daily"]
        # 组合任务的分钟线失败不应标成日线导入失败。
        if daily.get("cancelled"):
            status = "cancelled"
        elif daily.get("skipped"):
            status = ("postponed" if daily.get("reason") == "等待通达信日线下载完成" else "skipped")
        else:
            status = "failed" if daily.get("failed_codes") else "completed"
        error = None
    elif status == "completed" and daily.get("skipped") is True:
        status = "skipped"

    start, end = daily.get("min_date"), daily.get("max_date")
    checked = str(row["started_at"])
    if gap_import or result.get("target_date") == target:
        matched_by = "target"
    elif isinstance(start, str) and isinstance(end, str) and start <= target <= end:
        matched_by = "batch"
    elif not start and not end and not result.get("target_date") and checked[:10] == target:
        matched_by = "run_day"
    else:
        return None

    return {
        "id": row["id"], "status": status, "trigger": result.get("trigger"),
        "started_at": checked, "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
        "matched_by": matched_by, "min_date": start, "max_date": end,
        "rows_inserted": daily.get("rows_inserted"), "failed_codes": daily.get("failed_codes"),
        "reason": daily.get("reason") or error,
    }


def read_kline_imports(day: date) -> list[dict[str, Any]]:
    """读取可归属该日期的通达信日线记录；覆盖率不从这里推算。"""
    if day > datetime.now(BEIJING).date():
        return []
    target = day.isoformat()
    rows = execute_query(_IMPORT_HISTORY_SQL, (day, day + timedelta(days=1), target, target, f'$.day_results."{target}"'))
    return [entry for row in rows if (entry := _daily_import_result(row, target)) is not None]
