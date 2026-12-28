"""板块日终资金净流入的按缺口补全与月历覆盖。"""
from __future__ import annotations

from bisect import bisect_left
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from client.services.collection_progress import publish_collection_progress
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING
from client.services.sector_rotation_analysis import WINDOWS
from client.services.sector_rotation_fund_source import FUND_READY_AT, FUND_SOURCE, FundAmounts
from client.services.trading_calendar import get_calendar

if TYPE_CHECKING:
    from client.services.task_registry import TaskContext

FUND_ROTATION_DAILY = "sector_rotation_fund_daily"
FUND_SCOPES = {"industry": "东方财富行业板块", "concept": "重点概念池（东方财富）"}
_MAX_SOURCE_SESSIONS = 120


def _closed_date(now: datetime) -> date:
    return now.date() - timedelta(days=int(now.time() < FUND_READY_AT))


def read_fund_calendar(month: date | None = None, *, group: str = "industry",
                       now: datetime | None = None) -> dict[str, Any]:
    """按收益窗长度核对已落库的主力净额，避免取数动作堵塞月历。"""
    from client.services.sector_rotation_fund_archive import read_fund_days
    from client.services.sector_rotation_jobs import rotation_group

    rotation_group(group)
    local = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    closed = _closed_date(local)
    first = (month or local.date()).replace(day=1)
    end = first + timedelta(days=monthrange(first.year, first.month)[1])
    try:
        sessions = get_calendar().verified_days().days
    except ValueError:
        sessions = ()
    left = max(0, bisect_left(sessions, first) - max(WINDOWS) + 1)
    right = bisect_left(sessions, min(end, closed + timedelta(days=1)))
    records = read_fund_days(sessions[left:right], group)
    indices = {day: index for index, day in enumerate(sessions)}
    result = []

    for offset in range((end - first).days):
        day = first + timedelta(days=offset)
        windows = []
        record = records.get(day)
        code: str | None = None
        reason: str | None = None
        can_backfill = False
        if day > local.date():
            status, code, reason = "pending", "future_date", "所选日期尚未到达"
        elif not sessions or not sessions[0] <= day <= sessions[-1]:
            status, code, reason = "blocked", "calendar_unverified", "交易日历尚未核验"
        elif day not in indices:
            status, code, reason = "non_trading", "not_trading_day", "非交易日"
        elif day > closed:
            status, code, reason = "pending", "fund_history_not_ready", "等待东方财富发布当日最终净额"
        elif record is None:
            status, code, reason = "missing", "fund_archive_missing", "尚无已核验的日终主力资金归档"
            can_backfill = True
        else:
            board_ids = set(record["boards"])
            day_index = indices[day]
            for window in WINDOWS:
                dates = sessions[max(0, day_index - window + 1):day_index + 1]
                known = set(board_ids) if len(dates) == window else set()
                missing_dates = []
                for selected in dates:
                    source = records.get(selected)
                    if source is None or (source["source"], source["scope"]) != (record["source"], record["scope"]):
                        known.clear()
                        missing_dates.append(selected.isoformat())
                        continue
                    covered = {key for key, item in source["boards"].items() if key in board_ids
                               and item["code"] == record["boards"][key]["code"] and item["net_inflow_cny"] is not None}
                    if covered != board_ids:
                        missing_dates.append(selected.isoformat())
                    known.intersection_update(covered)
                window_status = "ready" if known and known == board_ids else "partial" if known else "unavailable"
                windows.append({"window": window, "status": window_status, "ranked_count": len(known),
                                "board_count": len(board_ids), "reason": None if window_status == "ready" else
                                "缺少同一来源的完整日终主力净额",
                                "diagnostics": {"retryable": window_status != "ready", "missing_dates": missing_dates}})
            can_backfill = any(window["status"] != "ready" for window in windows)
            status = "partial" if can_backfill else "ready"
            if can_backfill:
                code, reason = "fund_window_incomplete", "部分窗口缺少同一来源的日终主力净额"
        result.append({"date": day.isoformat(), "status": status, "can_backfill": can_backfill,
                       "version": record["version"] if record else None, "reason_code": code, "reason": reason, "windows": windows})
    return {"month": first.isoformat()[:7], "today": local.date().isoformat(), "group": group, "metric": "fund_flow", "days": result}


def run_fund_rotation_job(ctx: TaskContext, *, recovery: bool, now: datetime | None = None) -> dict[str, Any]:
    """按板块及交易日缺项取数。区间榜使用逐日的日终原始金额。"""
    from client.services.sector_rotation_fund_archive import publish_fund_day, read_fund_days
    from client.services.sector_rotation_fund_source import fetch_board_fund_breakdown, fund_boards
    from client.services.sector_rotation_jobs import (
        rotation_group, rotation_month, rotation_refresh_issue, rotation_target_date, rotation_waiting,
    )

    local = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    closed = _closed_date(local)
    target = rotation_target_date(ctx.params["target_date"]) if "target_date" in ctx.params else None
    if target is not None:
        start = end = target
    elif selected_month := ctx.params.get("month"):
        start = rotation_month(selected_month)
        end = min(closed, start.replace(day=monthrange(start.year, start.month)[1]))
    else:
        start = local.date() - timedelta(days=6 if recovery else 29)
        end = closed
    kinds = (rotation_group(ctx.params["group"]),) if "group" in ctx.params else tuple(FUND_SCOPES) if recovery else ("industry",)
    summary: dict[str, Any] = {"metric": "fund_flow", "group": kinds[0] if len(kinds) == 1 else "all",
                               "total": 0, "done": 0, "filled": 0, "partial": 0, "skipped": 0,
                               "failed": 0, "blocked": 0, "day_results": {}, "source_results": {}}
    if target is not None:
        summary["target_date"] = str(target)
    try:
        calendar = get_calendar().verified_days()
    except ValueError as exc:
        return {**summary, **rotation_waiting("calendar_unverified", str(exc), target)}
    if target is not None and (issue := rotation_refresh_issue(target, calendar.days, today=local.date(), closed=closed,
                                                              fund_flow=True)):
        return {**summary, **rotation_waiting(*issue, target)}
    closed_sessions = calendar.days[:bisect_left(calendar.days, closed + timedelta(days=1))]
    if not closed_sessions or start < calendar.days[0] or end > calendar.days[-1]:
        return {**summary, **rotation_waiting("calendar_unverified", "交易日历未覆盖所选资金补全范围", target)}
    anchors = [day for day in closed_sessions if start <= day <= end]
    if not anchors:
        return summary
    first, last = bisect_left(closed_sessions, anchors[0]), bisect_left(closed_sessions, anchors[-1])
    source_start = max(0, len(closed_sessions) - _MAX_SOURCE_SESSIONS)
    days = (target,) if target is not None else closed_sessions[max(source_start, first - max(WINDOWS) + 1):last + 1]
    if not days:
        return {**summary, "postponed": True, "reason_code": "fund_history_out_of_range",
                "reason": "所选日期超出资金源可回查范围"}
    limit = min(_MAX_SOURCE_SESSIONS, len(closed_sessions) - bisect_left(closed_sessions, days[0]) + 1)

    for group in kinds:
        if ctx.check_cancel():
            break
        label = FUND_SCOPES[group]
        batch = str(target) if target is not None else f"{days[0]} 至 {days[-1]}"
        publish_collection_progress(ctx.set_collection_progress, "核对资金缺口", "项", batch=batch)
        records = read_fund_days(days, group)
        if target is not None and first < source_start and (target not in records or any(
                board["net_inflow_cny"] is None for board in records[target]["boards"].values())):
            return {**summary, **rotation_waiting("fund_history_out_of_range", "所选日期超出资金源可回查范围", target)}
        catalogue = {}
        concept_lists = {}
        if len(records) < len(days):
            try:
                if group == "concept":
                    from client.services.sector_rotation_pool import pools_for_days

                    concept_lists = {day: fund_boards(group, pool=pool) for day, pool in
                                     pools_for_days(tuple(day for day in days if day not in records)).items()}
                else:
                    catalogue = fund_boards(group)
            except MarketReadError as exc:
                ctx.log(f"{label}目录未取得：{exc.reason}")
                summary["source_results"][group] = {"reason_code": exc.reason}
                summary["failed"] += 1
                if target is not None:
                    summary["day_results"][str(target)] = {"status": "failed", "reason_code": exc.reason,
                                                          "reason": f"未取得{label}目录"}
                continue
        expected = {day: records[day]["boards"] if day in records else concept_lists.get(day, catalogue) for day in days}
        known = {day: {key for key, board in record["boards"].items() if board["net_inflow_cny"] is not None}
                 for day, record in records.items()}
        complete_breakdowns = {
            day: {key for key, board in record["boards"].items()
                  if all(board.get(field) is not None for field in
                         ("net_inflow_cny", "large_net_inflow_cny", "super_large_net_inflow_cny"))}
            for day, record in records.items()
        }
        targets: dict[tuple[str, str], list[date]] = {}
        names = {}
        for day, boards in expected.items():
            for key, board in boards.items():
                if key not in complete_breakdowns.get(day, ()) and day >= closed_sessions[source_start]:
                    identity = (key, board["code"])
                    targets.setdefault(identity, []).append(day)
                    names[identity] = board["name"]
        planned_days = sorted({day for missing in targets.values() for day in missing})
        summary["skipped"] += len(days) - len(planned_days)
        summary["total"] += len(planned_days)
        additions: dict[date, dict[str, FundAmounts]] = {}
        counts: dict[str, int] = {}

        def fetch(identity: tuple[str, str]) -> tuple[tuple[str, str], dict[date, FundAmounts], str | None]:
            selected = targets[identity]
            try:
                values = fetch_board_fund_breakdown(identity[1], names[identity], selected[0], selected[-1],
                                                    limit=limit, calendar=calendar, now=local)
                return identity, values, None
            except MarketReadError as exc:
                return identity, {}, exc.reason

        if targets:
            with ThreadPoolExecutor(max_workers=min(5, len(targets)), thread_name_prefix="rotation-fund") as executor:
                calls = [executor.submit(fetch, key) for key in targets]
                for finished, future in enumerate(as_completed(calls), 1):
                    if ctx.check_cancel():
                        for call in calls:
                            call.cancel()
                        break
                    identity, daily_amounts, reason = future.result()
                    if reason:
                        counts[reason] = counts.get(reason, 0) + 1
                    else:
                        for day in targets[identity]:
                            if day in daily_amounts:
                                additions.setdefault(day, {})[identity[0]] = daily_amounts[day]
                    publish_collection_progress(ctx.set_collection_progress, f"读取{label}资金日线", "项",
                                                done=finished, total=len(targets), current=names[identity], batch=batch)
        day_results: dict[str, Any] = {}
        if target is not None and not planned_days:
            day_results[str(target)] = {"status": "ready", "archived": False,
                                        "version": records[target]["version"], "reason": "该日日终主力净额已齐"}
        summary["source_results"][group] = {"board_count": len(expected[days[-1]]), "source_errors": counts}
        for day in planned_days:
            if ctx.check_cancel():
                break
            publish_collection_progress(ctx.set_collection_progress, f"归档{label}资金", "天", done=summary["done"],
                                        total=summary["total"], current=day.isoformat(), batch=batch)
            values = additions.get(day, {})
            covered = set(values) | known.get(day, set())
            boards = expected[day]
            complete = boards.keys() <= covered
            archived = False
            if values:
                record = records.get(day, {})
                archived = publish_fund_day(
                    day, group, {"source": record.get("source", FUND_SOURCE), "scope": record.get("scope", label),
                                 "boards": {key: {"board_id": key, "code": board["code"], "name": board["name"],
                                                  **values[key]} if key in values else
                                            {"board_id": key, "code": board["code"], "name": board["name"],
                                             "net_inflow_cny": None}
                                            for key, board in boards.items()}, "reason": None}, now=local)
            status = "ready" if complete else "partial" if covered else "unavailable"
            reason = None if complete else "部分板块缺少已核验的日终主力净流入" if covered else "未取得该交易日的主力净流入"
            day_results[day.isoformat()] = {"status": status, "reason": reason, "archived": archived,
                                            "covered_count": len(covered)}
            summary["done"] += 1
            if complete:
                summary["filled"] += 1
            elif covered:
                summary["partial"] += 1
            else:
                summary["blocked"] += 1
        summary["source_results"][group]["day_results"] = day_results
        if len(kinds) == 1:
            summary["day_results"] = day_results
        if counts:
            ctx.log(f"{label}资金来源有缺项：" + "、".join(f"{reason} {count} 个板块" for reason, count in sorted(counts.items())))
    summary["cancelled"] = ctx.check_cancel()
    if summary["blocked"] and not (summary["filled"] or summary["partial"]):
        summary.update(postponed=True, reason="资金源暂未提供所需的日终主力净额")
    publish_collection_progress(ctx.set_collection_progress, "已停止" if summary["cancelled"] else "核对结束", "天",
                                done=summary["done"], total=summary["total"], metrics={"跳过完整日线": (summary["skipped"], "天")})
    return summary
