"""按北京时间滚动窗口补齐已经到期的缺报交易日。"""
import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from client.infra import execution_evidence as observe
from client.services.collection_progress import publish_collection_progress
from client.services.data_center import read_report_days
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VerifiedTradingDays, get_calendar

if TYPE_CHECKING:
    from client.services.task_registry import TaskContext

logger = logging.getLogger(__name__)
_REASONS = {
    "missing_dates": "该交易日缺少有效日 K",
    "missing_previous": "缺少上一交易日行情",
    "missing_baseline": "前五个交易日缺少日 K 覆盖基数",
    "insufficient_coverage": "日 K 覆盖未达标",
    "read_failed": "行情读取失败",
    "calendar_unverified": "交易日历未核验",
}


def _unavailable(report: dict[str, Any]) -> dict[str, str]:
    """引用报告计算得到的原始缺数或读取故障。"""
    reason = str(report.get("reason") or "")
    message = _REASONS.get(reason, reason or "报表所需证据未就绪")
    if sources := report.get("failed_sources"):
        message = f"行情证据读取失败（{', '.join(sources)}）"
    if market_day := report.get("market_as_of"):
        message = f"行情截至 {market_day} · {message}"
    if coverage := report.get("coverage"):
        message = f"{message}（{coverage['count']} / {coverage['baseline']} 只）"
    return {"status": "unavailable", "reason": message}


def _fill_day(kind: str, day: date, now: datetime, calendar: VerifiedTradingDays) -> dict[str, str]:
    """再次检查已归档结果，复用各自的生成和首次落库路径。"""
    if kind == "brief":
        from client.services.report_brief import build_historical_brief
        from client.services.report_brief_archive import read_brief_archive, read_formal_brief, save_brief_archive

        if read_formal_brief(day, now) is not None or read_brief_archive(day) is not None:
            return {"status": "skipped"}
        result = build_historical_brief(day, now, calendar)
        if result["status"] != "available":
            return _unavailable(result)
        return {"status": "filled" if save_brief_archive(day, result) else "skipped"}

    from client.services.report_review import generate_review_report
    from client.services.report_review_archive import has_review_archive

    if has_review_archive(day):
        return {"status": "skipped"}
    result = generate_review_report(day, now=now, calendar=calendar)
    if result["status"] in {"waiting", "unavailable"}:
        return _unavailable(result["report"])
    return {"status": "filled" if result["saved"] else "skipped"}


def run_report_backfill(ctx: "TaskContext", *, now: datetime | None = None) -> dict[str, Any]:
    """只处理近三十个自然日内需补的交易日，逐日归档并支撑续跑。"""
    started = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    end = started.date()
    start = end - timedelta(days=29)
    kind = ctx.params["scope"]["report_kind"]
    date_range = f"{start} 至 {end}"
    publish_collection_progress(ctx.set_collection_progress, "核对近 30 天的交易日", "天", batch=date_range)
    calendar = get_calendar().verified_days()
    days = read_report_days(kind, start, end, now=started, calendar=calendar)
    targets = [entry["date"] for entry in days if entry["can_backfill"]]
    results: dict[str, dict[str, str]] = {}
    filled = skipped = failed = 0

    def progress(phase: str, current: str | None = None) -> None:
        """发布实际已处理日期和本次结果计数。"""
        publish_collection_progress(
            ctx.set_collection_progress, phase, "天", done=len(results), total=len(targets),
            current=current, batch=date_range,
            metrics={"已补全": (filled, "天"), "已有记录": (skipped, "天"), "待解决": (failed, "天")},
        )

    for target in targets:
        if ctx.check_cancel():
            break
        progress("补全缺少报表的交易日", target)
        try:
            outcome = _fill_day(kind, date.fromisoformat(target), started, calendar)
        except observe.EvidenceError:
            raise
        except Exception as error:
            logger.exception("补全报表失败 %s %s", kind, target)
            outcome = {"status": "failed", "reason": str(error)[:300] or type(error).__name__}
        results[target] = outcome
        filled += outcome["status"] == "filled"
        skipped += outcome["status"] == "skipped"
        failed += outcome["status"] in {"unavailable", "failed"}
        ctx.log(f"{target} · {outcome.get('reason') or ('已补全' if outcome['status'] == 'filled' else '已有记录')}")

    progress("已停止" if ctx.check_cancel() else "核对结束")
    unverified = sum(entry["status"] == "unverified" for entry in days)
    details = [f"{failed} 天未补全"] if failed else []
    if unverified:
        details.append(f"{unverified} 个日期的交易日历未核验")
    return {
        "start_date": str(start), "end_date": str(end), "done": len(results), "total": len(targets),
        "filled": filled, "skipped": skipped, "failed": failed, "day_results": results,
        "reason": "，".join(details) if details else None,
    }
