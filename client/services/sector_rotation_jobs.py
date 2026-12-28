"""板块日终轮动的缺口发现、调度与任务进度。"""
from __future__ import annotations

import logging
from calendar import monthrange
from datetime import date, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

from client.infra import execution_evidence as observe
from client.services.collection_progress import CollectionUnit, publish_collection_progress
from client.services.data_center import read_kline_calendar
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.sector_rotation import ROTATION_GROUPS
from client.services.sector_rotation_analysis import INDUSTRY_REPAIR_RULE_VERSION, WINDOWS
from client.services.trading_calendar import get_calendar

if TYPE_CHECKING:
    from client.services.sector_rotation_concepts import ConceptRotationSources
    from client.services.task_registry import TaskContext

logger = logging.getLogger(__name__)
ROTATION_DAILY = "sector_rotation_daily"
ROTATION_BACKFILL = "sector_rotation_backfill"
ROTATION_SCHEDULE = "18:00、21:00"
_AUTO_LOOKBACK_DAYS = 7


def rotation_month(value: Any) -> date:
    """验证公开的 YYYY-MM 参数，避免相似日期字符串被隐式接受。"""
    try:
        first = date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise ValueError("月份须为有效的 YYYY-MM") from exc
    if value != first.isoformat()[:7]:
        raise ValueError("月份须为有效的 YYYY-MM")
    return first


def rotation_group(value: Any) -> str:
    """验证排行榜和补全任务使用的单一板块类型。"""
    if not isinstance(value, str) or value not in ROTATION_GROUPS:
        raise ValueError("板块类型须为 industry 或 concept")
    return value


def rotation_metric(value: Any) -> str:
    """校验独立的收益和资金归档口径。"""
    if value not in ("return", "fund_flow"):
        raise ValueError("排行指标须为 return 或 fund_flow")
    return str(value)


def rotation_target_date(value: Any) -> date:
    """校验单日刷新使用的交易日格式。"""
    if not isinstance(value, str):
        raise ValueError("刷新日期须为有效的 YYYY-MM-DD")
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("刷新日期须为有效的 YYYY-MM-DD") from exc
    if day.isoformat() != value:
        raise ValueError("刷新日期须为有效的 YYYY-MM-DD")
    return day


def rotation_refresh_issue(day: date, sessions: tuple[date, ...], *, today: date, closed: date,
                           fund_flow: bool = False) -> tuple[str, str] | None:
    """在查询或补算前检查目标日的交易日历与日终时点。"""
    if day > today:
        return "future_date", "所选日期尚未到达"
    if not sessions or not sessions[0] <= day <= sessions[-1]:
        return "calendar_unverified", "交易日历未覆盖所选日期"
    if day not in sessions:
        return "not_trading_day", "所选日期休市"
    if day > closed:
        if fund_flow:
            return "fund_history_not_ready", "等待东方财富发布当日最终净额"
        return "market_not_closed", "所选交易日尚未收盘"
    return None


def rotation_waiting(reason_code: str, reason: str, target: date | None) -> dict[str, Any]:
    """保留单日核验未能归档的具体原因。"""
    result: dict[str, Any] = {"postponed": True, "reason_code": reason_code, "reason": reason}
    if target is not None:
        result.update(blocked=1, day_results={str(target): {"status": "unavailable", "reason_code": reason_code,
                                                            "reason": reason}})
    return result


def _recent_attempts(group: str = "industry") -> dict[str, dict[str, Any]]:
    """查询日期最近一次已记录的轮动结果，供缺口详情使用。"""
    from client.services.task_history_storage import query_history

    runs = query_history(ROTATION_DAILY, limit=12) + query_history(ROTATION_BACKFILL, limit=12)
    attempts: dict[str, dict[str, Any]] = {}
    for run in sorted(runs, key=lambda row: row["id"], reverse=True):
        result = run.get("result")
        if isinstance(result, dict):
            if result.get("metric") == "fund_flow":
                continue
            if result.get("group") == "all":
                by_date = result.get("group_day_results", {}).get(group, {})
            elif result.get("group", "industry") == group:
                by_date = result.get("day_results", {})
            else:
                continue
            for key, outcome in by_date.items():
                attempts.setdefault(key, {**outcome, "run_id": run["id"]})
    return attempts


def _pending_imports() -> set[date]:
    """从最近导入记录恢复已验收但尚未尝试计算的日期。"""
    from client.services.task_history_storage import query_history

    attempts = _recent_attempts()
    pending: set[date] = set()
    for run in query_history("tdx_import", limit=20):
        result = run.get("result")
        if not isinstance(result, dict):
            continue
        for key in result.get("sector_rotation_dates", []):
            if attempts.get(key, {}).get("run_id", 0) >= run["id"]:
                continue
            pending.add(date.fromisoformat(key))
    return pending


def _needs_windows(archive: dict[str, Any]) -> bool:
    windows = archive.get("coverage", {}).get("window_counts")
    return windows is not None and any(str(window) not in windows for window in WINDOWS)


def _initial_market_gap(day: date) -> dict[str, str] | None:
    """自动恢复首次归档时，只在目标日通达信日线整日为空时延后逐股核验。"""
    from client.services.db_pool import execute_query

    try:
        if execute_query("SELECT 1 FROM trade_stock_daily WHERE data_source='tdx' AND trade_date=%s LIMIT 1", (day,)):
            return None
    except observe.EvidenceError:
        raise
    except Exception:
        logger.exception("行业轮动首次归档核对通达信日线失败 %s", day)
        return {"status": "failed", "reason_code": "source_failed",
                "reason": f"{day} 通达信日线查询失败，请检查数据源后重试"}
    return {"status": "unavailable", "reason_code": "market_coverage",
            "reason": f"{day} 通达信全市场日线尚无记录，待导入后再核验行业轮动"}


def _repair_windows(archive: dict[str, Any], *, check_trading_status: bool = False) -> tuple[int, ...]:
    """只挑缺失或仍能取证的未完成窗口。"""
    status = archive.get("window_status", {})
    if status:
        legacy = check_trading_status and str(archive.get("version", "")).startswith(("117.1-", "117.2-"))
        return tuple(window for window in WINDOWS if (item := status.get(str(window), {})).get("status") != "ready"
                     and (legacy or item.get("diagnostics", {}).get("retryable", True)))
    if archive.get("status") == "ready":
        counts = archive.get("coverage", {}).get("window_counts")
        return () if counts is None else tuple(window for window in WINDOWS if str(window) not in counts)
    return WINDOWS


def read_rotation_calendar(month: date | None = None, *, now: datetime | None = None,
                           group: str = "industry") -> dict[str, Any]:
    """对照现有日线覆盖和轮动归档，返回按日补全条件。"""
    from client.services.sector_rotation import list_sector_rotation_archives

    group = rotation_group(group)
    local = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    first = (month or local.date()).replace(day=1)
    end = first + timedelta(days=monthrange(first.year, first.month)[1])
    archives = list_sector_rotation_archives(first, end, group)
    attempts = _recent_attempts(group)
    if group == "industry":
        source_days = read_kline_calendar(first, now=local)["days"]
    else:
        try:
            sessions = get_calendar().verified_days().days
        except ValueError:
            sessions = ()
        session_days = set(sessions)
        source_days = []
        for offset in range((end - first).days):
            day = first + timedelta(days=offset)
            if day > local.date():
                status, day_reason = "future", None
            elif not sessions or not sessions[0] <= day <= sessions[-1]:
                status, day_reason = "pending", "calendar_unverified"
            else:
                status, day_reason = ("ready", None) if day in session_days else ("closed", None)
            source_days.append({"date": day.isoformat(), "status": status, "reason": day_reason,
                                "can_import": status == "ready"})
    days = []
    for day in source_days:
        key = day["date"]
        archive = archives.get(key, {})
        attempt = attempts.get(key, {})
        reason_code: str | None = None
        reason: str | None = None
        can_backfill = False
        if _needs_windows(archive):
            status, reason_code, reason = "partial", "window_not_archived", "旧版归档缺少 3 日或 10 日收益窗口"
            can_backfill = day["status"] == "ready" and day["can_import"]
        elif archive.get("status") == "ready":
            status = "ready"
        elif archive.get("status") == "partial":
            status = "partial"
            reason_code = archive.get("reason_code") or "partial_evidence"
            reason = archive.get("reason") or "部分指标缺少可核验的数据"
            can_backfill = day["status"] == "ready" and day["can_import"] and bool(
                _repair_windows(archive, check_trading_status=group == "industry"))
        elif day["status"] == "closed":
            status, reason_code, reason = "non_trading", "not_trading_day", "非交易日"
        elif day["status"] == "future":
            status, reason_code, reason = "pending", "future_date", "所选日期尚未到达"
        elif key == local.date().isoformat() and local.time() < POSTCLOSE_START:
            status, reason_code, reason = "pending", "session_not_closed", "尚未收盘"
        elif day["reason"] == "calendar_unverified":
            status, reason_code, reason = "blocked", "calendar_unverified", "交易日历尚未核验"
        elif day["status"] == "ready":
            status = "missing"
            reason_code = attempt.get("reason_code") or "archive_missing"
            reason = attempt.get("reason") or ("日 K 已就绪，尚无轮动归档" if group == "industry" else "尚无概念轮动归档")
            can_backfill = bool(day["can_import"])
        else:
            status = "pending" if day["status"] == "pending" else "blocked"
            reason_code = day["reason"] or "insufficient_coverage"
            reason = "等待通达信日 K 达标"
            if day["valid_count"] is not None:
                reason += f"（有效 {day['valid_count']} 只，参考 {day['baseline_count'] or '待核验'}）"
        archive_windows = archive.get("window_status", {})
        coverage = archive.get("coverage", {})
        windows = []
        if archive_windows:
            for window in WINDOWS:
                item = archive_windows.get(str(window), {})
                ranked_count = coverage.get("window_counts", {}).get(str(window))
                windows.append({"window": window, "ranked_count": ranked_count, "board_count": coverage.get("board_count"),
                                "status": item.get("status", "unavailable"),
                                "reason": item.get("reason") if item else "此归档版本缺少该收益窗口",
                                **({"diagnostics": item["diagnostics"]} if "diagnostics" in item else {})})
        days.append({"date": key, "status": status, "can_backfill": can_backfill,
                     "version": archive.get("version"), "reason_code": reason_code, "reason": reason,
                     "windows": windows})
    return {"month": first.isoformat()[:7], "today": local.date().isoformat(), "group": group, "days": days}


def run_rotation_job(ctx: TaskContext, *, recovery: bool, now: datetime | None = None,
                     group: str = "industry", repair_inputs: bool = False) -> dict[str, Any]:
    """按交易日和类型排查归档，跳过指标完整的结果。"""
    from client.services.sector_rotation import compute_sector_rotation, list_sector_rotation_archives

    if "group" in ctx.params:
        group = rotation_group(ctx.params["group"])
    kinds = tuple(ROTATION_GROUPS) if group == "all" else (rotation_group(group),)
    unit: CollectionUnit = "项" if len(kinds) > 1 else "天"
    local = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    closed = local.date() - timedelta(days=int(local.time() < POSTCLOSE_START))
    target = rotation_target_date(ctx.params["target_date"]) if "target_date" in ctx.params else None
    scope = {"target_date": str(target), "group": group} if target is not None else {}
    pending: set[date] = set()
    if target is not None:
        start = end = target
        requested = {target}
    elif dates := ctx.params.get("target_dates"):
        requested = {date.fromisoformat(value) for value in dates}
        start, end = min(requested), min(max(requested), closed)
    elif month := ctx.params.get("month"):
        requested = None
        start = rotation_month(month)
        end = min(closed, start.replace(day=monthrange(start.year, start.month)[1]))
    else:
        requested = None
        end = closed
        start = local.date() - timedelta(days=(_AUTO_LOOKBACK_DAYS if recovery else 30) - 1)
        if recovery:
            pending = _pending_imports()

    lower = min(start, min(pending)) if pending else start
    batch = f"{lower} 至 {end}" if lower < end else str(lower)
    publish_collection_progress(ctx.set_collection_progress, "核对日终轮动缺口", unit, batch=batch)
    try:
        calendar = get_calendar().verified_days()
    except ValueError as exc:
        ctx.log(str(exc))
        return {**scope, **rotation_waiting("calendar_unverified", str(exc), target)}
    if target is not None and (issue := rotation_refresh_issue(target, calendar.days, today=local.date(), closed=closed)):
        ctx.log(issue[1])
        return {**scope, **rotation_waiting(*issue, target)}
    if lower <= end and (not calendar.days or lower < calendar.days[0] or end > calendar.days[-1]):
        reason = "交易日历未覆盖本次范围"
        ctx.log(reason)
        return {"postponed": True, "reason_code": "calendar_unverified", "reason": reason}
    sessions = [day for day in calendar.days
                if lower <= day <= end and (day in pending or (day >= start and (requested is None or day in requested)))]
    if recovery:
        sessions.reverse()
    targets: list[tuple[date, str, tuple[int, ...]]] = []
    results: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in kinds}
    skipped_windows = 0
    skipped_limited = 0
    deferred: dict[date, dict[str, Any]] = {}
    automatic = recovery and repair_inputs and requested is None and not ctx.params.get("month")

    @cache
    def source_ready(session: date, *, benchmark: bool) -> bool | None:
        """同批次每个来源和日期只复核一次，查询失败单独记为未知，下批重新核对。"""
        from client.services.report_market_data import load_index_bars, report_coverage

        try:
            if not benchmark:
                return report_coverage(session, calendar).ready
            bar = load_index_bars((session,), known_by=local).get(session)
            return bar is not None and bar.traded
        except observe.EvidenceError:
            raise
        except Exception:
            logger.exception("日终轮动复核失败 %s %s", session, "沪深 300 基准" if benchmark else "通达信日线")
            return None

    def common_blocker(day: date, shortest: int, diagnostics: dict[str, Any]) -> dict[str, str] | None:
        """同一截止日的长窗口必然包含最短待补窗口，只检查其共同的必要条件。"""
        missing: list[str] = []
        reason_code = "benchmark_unavailable"
        for session in calendar.through(day)[-(shortest + 1):]:
            for field, label, benchmark in (("missing_market_dates", "通达信全市场日线", False),
                                            ("missing_benchmark_dates", "沪深 300 基准", True)):
                if str(session) not in diagnostics.get(field, ()):
                    continue
                ready = source_ready(session, benchmark=benchmark)
                if ready is None:
                    return {"status": "failed", "reason_code": "source_failed",
                            "reason": f"{session} {label}查询失败，已保留原归档，请检查数据源后重试"}
                if not ready:
                    missing.append(f"{session} {label}" + ("缺失" if benchmark else "未达标"))
                    if not benchmark:
                        reason_code = "market_coverage"
        if not missing:
            return None
        return {"status": "partial", "reason_code": reason_code,
                "reason": "、".join(missing) + "，保留部分归档，待补齐后重算"}

    for kind in kinds:
        archives = list_sector_rotation_archives(lower, end + timedelta(days=1), kind) if sessions else {}
        for day in sessions:
            archive = archives.get(day.isoformat(), {})
            by_window = archive.get("window_status", {})
            if by_window:
                skipped_windows += sum(window.get("status") == "ready" for window in by_window.values())
            elif archive.get("status") == "ready":
                skipped_windows += len(archive.get("coverage", {}).get("window_counts", WINDOWS))
            if windows := _repair_windows(archive, check_trading_status=repair_inputs and kind == "industry"):
                targets.append((day, kind, windows))
                if not automatic or kind != "industry" or day in pending or ctx.check_cancel():
                    continue
                if not archive:
                    if blocker := _initial_market_gap(day):
                        deferred[day] = {**blocker, "archived": False, "version": None}
                elif (archive.get("status") == "partial"
                      and str(archive.get("version", "")).startswith(f"{INDUSTRY_REPAIR_RULE_VERSION}-")):
                    shortest = min(windows)
                    gaps = by_window.get(str(shortest), {}).get("diagnostics", {})
                    if blocker := common_blocker(day, shortest, gaps):
                        deferred[day] = {**blocker, "archived": False, "version": archive["version"]}
            else:
                ready = archive.get("status") == "ready"
                skipped_limited += not ready
                if target is not None:
                    results[kind][str(day)] = {"status": "ready" if ready else "partial", "archived": False,
                                               "version": archive.get("version"), "reason": None if ready else
                                               archive.get("reason") or "现有来源暂无可补的收益窗口"}
    skipped = len(sessions) * len(kinds) - len(targets)
    filled = partial = failed = blocked = 0
    done = 0
    concept_days = sorted(day for day, kind, _ in targets if kind == "concept")
    concept_windows = tuple(sorted({window for _, kind, windows in targets if kind == "concept" for window in windows}))
    concept_sources: ConceptRotationSources | None = None
    proof_reviewed = proof_candidates = proof_saved = 0

    def progress(phase: str, current: str | None = None) -> None:
        """发布期望日期数、真实处理进度和已跳过归档。"""
        publish_collection_progress(
            ctx.set_collection_progress, phase, unit, done=done, total=len(targets),
            current=current, batch=batch,
            metrics={"已归档": (filled, unit), "已有完整归档": (skipped - skipped_limited, unit),
                     "部分归档": (partial, unit), "待就绪": (blocked, unit), "失败": (failed, unit),
                     "跳过完整窗口": (skipped_windows, "项"),
                     **({"跳过当前来源缺口": (skipped_limited, unit)} if skipped_limited else {}),
                     **({"已核对证券": (proof_reviewed, "只"), "尚待核对证券": (proof_candidates - proof_reviewed, "只"),
                         "已补凭据证券": (proof_saved, "只")} if proof_candidates else {})},
        )

    industry = {day: windows for day, kind, windows in targets if kind == "industry" and day not in deferred}
    proof_result: dict[str, Any] = {}
    if target is not None and target in industry and not ctx.check_cancel():
        from client.services.report_market_data import report_coverage

        progress("核对所选日的通达信日 K", str(target))
        coverage = report_coverage(target, calendar)
        if not coverage.ready:
            reason = f"等待通达信日 K 达标（有效 {coverage.count} 只，参考 {coverage.baseline or '待核验'}）"
            ctx.log(reason)
            return {**scope, **rotation_waiting("market_coverage", reason, target)}
    if industry and not ctx.check_cancel():
        from client.services.sector_rotation_tdx import repair_rotation_price_proofs

        def proof_progress(reviewed: int, candidates: int, saved: int) -> None:
            nonlocal proof_reviewed, proof_candidates, proof_saved
            proof_reviewed, proof_candidates, proof_saved = reviewed, candidates, saved
            progress("核对缺口窗口的通达信复权凭据")

        progress("核对缺口窗口的通达信复权凭据")
        proof_result = repair_rotation_price_proofs(industry, calendar, now=local, cancel=ctx.check_cancel, log=ctx.log,
                                                    progress=proof_progress)
        if now is None:
            local = max(local, datetime.now(BEIJING))

    repair = None
    if industry and repair_inputs and not ctx.check_cancel():
        from client.services.sector_rotation_input_repair import IndustryRotationRepair

        first = calendar.through(min(industry))[-(max(WINDOWS) + 1):][0]
        repair = IndustryRotationRepair(first, max(industry), cancel=ctx.check_cancel, log=ctx.log)

    for day, kind, windows in targets:
        if ctx.check_cancel():
            break
        key = day.isoformat()
        label = ROTATION_GROUPS[kind]
        window_label = "、".join(str(window) for window in windows)
        progress("复核行业收益窗口缺口" if kind == "industry" and day in deferred else f"补算{label}{window_label}日窗口", key)
        try:
            if kind == "industry" and day in deferred:
                result = deferred[day]
            elif kind == "concept":
                if concept_sources is None:
                    from client.services.sector_rotation_concepts import prepare_concept_rotation

                    progress("读取概念指数日线", key)
                    concept_sources = prepare_concept_rotation(concept_days[0], concept_days[-1], calendar, now=local,
                                                                windows=concept_windows)
                    if ctx.check_cancel():
                        break
                    progress("计算概念日终轮动", key)
                result = compute_sector_rotation(day, calendar, now=local, group=kind, sources=concept_sources,
                                                 windows=windows)
            else:
                if repair is None:
                    result = compute_sector_rotation(day, calendar, now=local, group=kind, windows=windows)
                else:
                    progress("核对交易状态及个股日线缺口", key)
                    result = compute_sector_rotation(day, calendar, now=local, group=kind, windows=windows, repair=repair)
            status = result["status"]
            outcome = {field: result.get(field) for field in ("status", "reason", "reason_code", "version", "archived")}
            if status == "ready":
                filled += bool(result.get("archived"))
                skipped += not result.get("archived")
            elif status == "partial":
                partial += 1
            elif status == "failed":
                failed += 1
            else:
                blocked += 1
        except observe.EvidenceError:
            raise
        except Exception as exc:
            logger.exception("%s日终轮动计算失败 %s", label, day)
            outcome = {"status": "failed", "reason_code": "calculation_failed",
                       "reason": str(exc)[:240] or "轮动计算失败"}
            failed += 1
        results[kind][key] = {**outcome, "windows": list(windows)}
        done += 1
        message = {"ready": "已归档" if outcome.get("archived") else "已有归档",
                   "partial": "部分归档", "unavailable": "所需证据未就绪"}.get(str(outcome["status"]), "计算失败")
        ctx.log(f"{label} · {key} · {window_label} 日窗口 · {outcome.get('reason') or message}")

    progress("已停止" if ctx.check_cancel() else "核对结束")
    waiting = blocked + sum(item["status"] == "partial" for item in deferred.values())
    postponed = bool(waiting) and not failed and not ctx.check_cancel()
    return {**scope, "start_date": str(lower), "end_date": str(end), "done": done, "total": len(targets), "group": group,
            "filled": filled, "skipped": skipped, "partial": partial, "blocked": blocked, "failed": failed,
            "skipped_windows": skipped_windows, "skipped_limited": skipped_limited, "price_proof_repair": proof_result,
            "cancelled": ctx.check_cancel(), "postponed": postponed, "day_results": results[kinds[0]],
            **({"group_day_results": results} if group == "all" else {}),
            "reason": f"{failed} {unit}计算失败" if failed else f"{waiting} {unit}所需证据未就绪" if postponed else None}
