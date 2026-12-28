"""定时任务中心 — 统一任务注册表 + 手动触发/中断/进度日志

集中描述后端全部定时采集任务（日K/财务/新闻/宏观/研报/财经日历/催化剂），
提供任务清单查询、手动触发、**中断停止**与**进度日志**。

执行模型：
  - 每个任务一个 TaskContext：含 cancel 事件 + 进度日志列表
  - trigger_task 创建 ctx 并在后台线程执行 collect_fn(ctx)
  - collect_fn 在采集循环中通过 ctx.check_cancel() 响应中断、ctx.log(msg) 上报进度
  - stop_task 置位 cancel 事件，采集器在下一批/下一只提前退出

用法:
    from client.services.task_registry import list_tasks, trigger_task, stop_task
    trigger_task("tdx_import", manual=True)  # 手动触发通达信日线导入（后台）
    stop_task("tdx_import")               # 请求停止正在执行的日线导入
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, time as dt_time, timezone
from functools import partial
from typing import Any, Optional

from client.infra import execution_evidence as observe
from client.services.collection_progress import CollectionProgress, publish_collection_progress
from client.services.collection_schedule import TASK_SCHEDULE
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.sector_rotation_fund_jobs import FUND_ROTATION_DAILY
from client.services.sector_rotation_jobs import ROTATION_BACKFILL, ROTATION_DAILY, ROTATION_SCHEDULE

logger = logging.getLogger(__name__)
FACTOR_RESEARCH = "factor_research"
INDUSTRY_REPLAY = "industry_factor_replay"
CLOSE_FACTORS = "close_factors"


class TaskContext:
    """任务执行上下文：中断标志 + 进度日志

    由 task_registry 创建并注入 collect_fn；采集器在循环内
    用 check_cancel() 响应停止、log() 上报进度（线程安全）。
    """

    MAX_LOGS = 200

    def __init__(self, params: Optional[dict[str, Any]] = None, *,
                 scheduled_date: Optional[date] = None) -> None:
        self.cancel = threading.Event()
        self.params: dict[str, Any] = dict(params or {})
        self.scheduled_date = scheduled_date
        self.target_date: str | None = self.params.get("target_date")
        self.phase: str | None = None
        self._file_progress: dict[str, int] | None = None
        self._write_progress: dict[str, int] | None = None
        self._collection_progress: CollectionProgress | None = None
        self._stop_requested_at: datetime | None = None
        self.run_id: Optional[int] = None  # task_run_history 记录 id（持久化历史用）
        self._logs: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def check_cancel(self) -> bool:
        """是否收到停止请求"""
        return self.cancel.is_set()

    def request_stop(self) -> None:
        """记录真实停止时间并通知正在执行的工作。"""
        with self._lock:
            if self._stop_requested_at is None:
                self._stop_requested_at = datetime.now(timezone.utc)
            self.cancel.set()

    def stop_requested_at(self) -> datetime | None:
        """读取本次任务首次接受手动停止的时间。"""
        with self._lock:
            return self._stop_requested_at

    def log(self, msg: str) -> None:
        """追加一条进度日志（带时间戳，超量滚动丢弃最旧）"""
        with self._lock:
            self._logs.append({"ts": time.strftime("%H:%M:%S"), "msg": msg})
            if len(self._logs) > self.MAX_LOGS:
                del self._logs[:len(self._logs) - self.MAX_LOGS]

    def set_phase(self, phase: str) -> None:
        """更新供任务状态轮询读取的执行阶段。"""
        observe.record("task.phase.entered", data={"phase": phase})
        with self._lock:
            self.phase = phase
            self._file_progress = None
            self._write_progress = None

    def set_import_target(self, target_date: str) -> None:
        """切换批量补录的当前交易日，同时清除上一日的进度。"""
        with self._lock:
            self.target_date = target_date
            self.phase = "checking_mysql"
            self._file_progress = None
            self._write_progress = None

    def set_file_progress(self, processed: int, total: int) -> None:
        """保存当前阶段的文件处理进度。"""
        with self._lock:
            self._file_progress = {"processed": processed, "total": total}
            phase = self.phase
        observe.record("task.files.progress", data={"phase": phase, "processed": processed, "total": total})

    def set_write_progress(self, processed: int, total: int) -> None:
        """保存最后写入阶段已经提交的记录数。"""
        with self._lock:
            self._write_progress = {"processed": processed, "total": total}
            phase = self.phase
        observe.record("task.mysql.progress", data={"phase": phase, "processed": processed, "total": total})

    def progress_snapshot(self) -> tuple[str | None, dict[str, int] | None, dict[str, int] | None, str | None]:
        """同时读取当前日期、阶段和计数，保持轮询数据一致。"""
        with self._lock:
            return self.phase, self._file_progress, self._write_progress, self.target_date

    def set_collection_progress(self, progress: CollectionProgress) -> None:
        """记录当前采集步骤和确认为完成的数量，供页面轮询。"""
        with self._lock:
            self._collection_progress = progress

    def collection_progress_snapshot(self) -> CollectionProgress | None:
        """读取采集器发布的最新整帧进度。"""
        with self._lock:
            return self._collection_progress

    def snapshot(self) -> list[dict[str, str]]:
        """返回日志快照（副本）"""
        with self._lock:
            return list(self._logs)


# ── 任务 collect_fn（统一签名 fn(ctx: Optional[TaskContext])，延迟 import） ──


def _skip_if_qmt_disabled(ctx: Optional[TaskContext] = None) -> Optional[dict[str, Any]]:
    """QMT 手动停用时跳过强依赖任务，避免无意义的采集循环。"""
    from client.services.data_source import _load_config

    enabled = ((_load_config() or {}).get("qmt_shared") or {}).get(
        "enabled", True) is not False
    if enabled:
        return None
    reason = "QMT 已手动停用"
    if ctx:
        ctx.log(reason)
    return {"skipped": True, "reason": reason}


#: 当天日K就绪时间：15:30 前一律按“上一交易日”采集
KLINE_READY_TIME = dt_time(15, 30)


def _target_trade_date(now: Optional[datetime] = None) -> date:
    """当前应采集的交易日

    - 交易日 15:30 后 → 当天；
    - 交易日 15:30 前（含凌晨）→ 上一交易日；
    - 非交易日 → 最近一个已收盘的交易日。
    """
    from client.services.trading_calendar import is_trading_day, previous_trading_day

    current = now or datetime.now()
    today = current.date()
    if is_trading_day(today) and current.time() >= KLINE_READY_TIME:
        return today
    return previous_trading_day(today) or today


def _maybe_trigger_plan_review(ctx: Optional[TaskContext] = None,
                               *, coverage: dict[str, Any],
                               trading: bool = True,
                               now: Optional[datetime] = None) -> None:
    """当日日 K 达标后补跑独立计划核对。"""
    if not trading or (ctx and ctx.check_cancel()):
        return

    now = now or datetime.now()
    today = now.date().isoformat()
    if (now.time() < dt_time(15, 50) or coverage["today"] != today
            or not coverage["complete"] or not coverage["today_stocks"]):
        return
    try:
        from client.services.task_history_storage import query_history

        if any(run["status"] == "completed" and (run.get("result") or {}).get("date") == today
               for run in query_history(task_key="plan_review", limit=8)):
            return
        if ctx:
            ctx.log("日 K 采集完成，触发交易计划核对补跑")
        trigger_task("plan_review", manual=True)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 补跑失败不影响采集结果
        if ctx:
            ctx.log(f"复盘补跑触发失败（忽略）: {e}")


def _archive_imported_day(ctx: TaskContext, day: date) -> dict[str, str]:
    """日 K 或轮动归档完成后核对所选交易日的公开报告。"""
    from client.services.report_review import generate_review_report
    from client.services.report_review_archive import has_review_archive

    if ctx.check_cancel():
        return {"status": "cancelled"}
    try:
        if has_review_archive(day):
            return {"status": "already_archived"}
        result = generate_review_report(day, now=datetime.now(BEIJING), defer_on_rotation_gap=True)
        if result["status"] in {"archived", "preview"}:
            ctx.log(f"{day} 盘后复盘已归档")
            return {"status": "archived" if result["saved"] else "already_archived"}
        reason = str(result.get("report", {}).get("reason") or result["status"])
        if result["status"] == "waiting":
            ctx.log(f"{day} 公开复盘等待核心证据：{reason}")
            return {"status": "waiting", "reason": reason}
    except observe.EvidenceError:
        raise
    except Exception as exc:
        logger.exception("日线补录后复盘归档失败 %s", day)
        reason = str(exc)
    ctx.log(f"{day} 日 K 已就绪，复盘未归档：{reason}")
    return {"status": "failed", "reason": reason}


def _dispatch_sector_rotation(ctx: TaskContext, dates: list[str], rechecks: list[str]) -> None:
    """登记已验收的日线日期，轮动计算与导入任务分别执行。"""
    if not dates:
        return
    try:
        result = trigger_task(ROTATION_DAILY, params={"target_dates": dates, "recheck_dates": rechecks})
    except observe.EvidenceError:
        raise
    except Exception:
        logger.exception("登记行业轮动失败 %s", dates)
        ctx.log("行业轮动未启动，下一次定时扫描会核对缺口")
        return
    if not result["triggered"]:
        ctx.log("行业轮动正在计算，下一次定时扫描会核对剩余日期")


def _fn_tdx_import(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """执行通达信导入；顶部入口按月补录，定时及选日入口复核目标日。"""
    from client.services.tdx_import_service import TdxImportService

    scheduled_date = ctx.scheduled_date if ctx else None
    run_import = partial(
        TdxImportService().run,
        progress_cb=ctx.log if ctx else None,
        cancel_event=ctx.cancel if ctx else None,
        phase_cb=ctx.set_phase if ctx else None,
        file_progress_cb=ctx.set_file_progress if ctx else None,
        write_progress_cb=ctx.set_write_progress if ctx else None,
    )
    if scheduled_date is None and ctx and "gap_month" in ctx.params:
        return _repair_tdx_daily_gaps(ctx, run_import)

    target = scheduled_date
    if scheduled_date is None and ctx and "target_date" in ctx.params:
        target = date.fromisoformat(ctx.params["target_date"])
        ctx.log(f"正在检查 {target} 的通达信日线文件")
    result = run_import(ctx.params if ctx else {}, scheduled_date=scheduled_date)
    if (target is not None and not result.get("postponed") and not result.get("skipped")
            and ctx and not ctx.check_cancel()):
        from client.services.report_market_data import report_coverage
        from client.services.trading_calendar import get_calendar

        ctx.set_phase("verifying_mysql")
        with observe.span("tool", "tdx.mysql.verify_coverage", inputs={"target_date": target}) as verification:
            evidence = report_coverage(target, get_calendar().verified_days())
            coverage = {"today": str(target), "today_stocks": evidence.count, "prev_stocks": evidence.baseline,
                        "ratio": evidence.ratio, "complete": evidence.ready}
            if verification is not None:
                verification.finish(coverage, label="tdx_mysql_coverage")
        result["coverage"] = coverage
        result["target_date"] = target.isoformat()
        if scheduled_date is not None and not result.get("failed_codes") and not result.get("error"):
            _maybe_trigger_plan_review(ctx, coverage=coverage, now=datetime.now(BEIJING))
        if coverage["complete"] and not (result.get("failed_codes") or result.get("error")
                                         or result.get("cancelled") or ctx.check_cancel()):
            result["review_archive"] = _archive_imported_day(ctx, target)
            daily = result.get("daily", result)
            dates = [target.isoformat()]
            rechecks = dates if daily.get("rows_inserted") or daily.get("index_rows") else []
            result.update(sector_rotation_dates=dates, sector_rotation_recheck=rechecks)
            _dispatch_sector_rotation(ctx, dates, rechecks)
        if not coverage["complete"] or not coverage["today_stocks"]:
            result["incomplete"] = True
            result["reason"] = f"{target} 日K覆盖不足（有效 {coverage['today_stocks']} 只）"
    if result.get("mode") == "all":
        parts = [result["daily"], result["minute"]]
    else:
        parts = [result]
    failures = sum(int(part.get("failed_codes") or 0) for part in parts)
    if failures:
        return {**result, "failed": failures}
    for part in parts:
        reason = part.get("reason")
        if part.get("skipped") and reason in (
                "等待通达信日线下载完成", "等待通达信分钟线下载完成"):
            return {**result, "postponed": True, "reason": reason}
    return result


def _repair_tdx_daily_gaps(
    ctx: TaskContext, run_import: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """用日 K 月历找已收盘的缺口，逐日调用既有通达信下载和导入流程。"""
    from client.services.data_center import read_kline_calendar

    month: str = ctx.params["gap_month"]
    first = date.fromisoformat(f"{month}-01")
    checked_at = datetime.now(BEIJING)

    def read_days() -> dict[str, dict[str, Any]]:
        """沿用月历的有效日线和覆盖基准，固定本次任务的收盘时点。"""
        entries = read_kline_calendar(first, now=checked_at)["days"]
        days = {entry["date"]: entry for entry in entries if entry["can_import"]}
        if not days and any(entry["reason"] == "calendar_unverified" for entry in entries):
            raise ValueError(f"{month} 缺少已核验的交易日历，无法检查日 K 缺口")
        return days

    ctx.set_phase("checking_mysql")
    ctx.log(f"检查 {month} 已收盘交易日的 MySQL 日 K 覆盖")
    days = read_days()
    ordered = sorted(days)
    day_results: dict[str, dict[str, Any]] = {}
    review_results: dict[str, dict[str, str]] = {}
    rotation_dates: list[str] = []
    rotation_rechecks: list[str] = []
    for index, target in enumerate(ordered):
        if ctx.check_cancel():
            break
        entry = days[target]
        if entry["status"] == "ready":
            review_results[target] = _archive_imported_day(ctx, date.fromisoformat(target))
            rotation_dates.append(target)
            continue
        ctx.set_import_target(target)
        if entry["valid_count"] and entry["baseline_count"] is None:
            reason = "此前五个交易日缺少可用基准，无法判断日 K 覆盖"
            day_results[target] = {"status": "postponed", "reason": reason}
            ctx.log(f"{target} {reason}")
            continue

        ctx.log(f"{target} MySQL 有效日 K {entry['valid_count']} 只，检查通达信本机文件")
        params = {"target_date": target}
        for following in ordered[index + 1:]:
            next_day = days[following]
            if next_day["status"] == "ready" or (next_day["valid_count"] and next_day["baseline_count"] is None):
                break
            params["download_end"] = following
        result: dict[str, Any] = {}
        try:
            result = run_import(params)
            if ctx.check_cancel() or result.get("cancelled"):
                result["status"] = "cancelled"
            elif result.get("postponed") or result.get("skipped"):
                result["status"] = "postponed"
            else:
                ctx.set_phase("verifying_mysql")
                days = read_days()
                coverage = days[target]
                reason = result.get("error")
                if not reason and result.get("failed_codes"):
                    reason = f"{result['failed_codes']} 只标的导入失败"
                if not reason and coverage["status"] != "ready":
                    reason = f"MySQL 日 K 覆盖仍未达标（有效 {coverage['valid_count']} 只）"
                result.update(status="failed" if reason else "completed", reason=reason, coverage=coverage)
        except observe.EvidenceError:
            raise
        except Exception as exc:
            logger.exception("[通达信] %s 日 K 补录失败", target)
            result.update(status="failed", reason=str(exc) or type(exc).__name__)
        # 标的级错误已写入应用日志，避免逐日汇总超出任务历史的 TEXT 容量。
        result.pop("errors", None)
        day_results[target] = result
        if result["status"] == "completed":
            review_results[target] = _archive_imported_day(ctx, date.fromisoformat(target))
            rotation_dates.append(target)
            if result.get("rows_inserted") or result.get("index_rows"):
                rotation_rechecks.append(target)
        detail = result.get("reason") or ("日 K 覆盖达标" if result["status"] == "completed" else "导入已中断")
        ctx.log(f"{target} {detail}")

    _dispatch_sector_rotation(ctx, rotation_dates, rotation_rechecks)
    completed = sum(day["status"] == "completed" for day in day_results.values())
    failed = len(day_results) - completed
    summary = {
        "mode": "daily", "gap_month": month, "day_results": day_results,
        "review_archives": review_results,
        "sector_rotation_dates": rotation_dates, "sector_rotation_recheck": rotation_rechecks,
        "gap_days": len(day_results), "completed_days": completed,
        "rows_inserted": sum(int(day.get("rows_inserted") or 0) for day in day_results.values()),
    }
    if failed:
        summary.update(failed=failed, reason=f"{month} 已补齐 {completed} 天，{failed} 天未补齐。请查看逐日导入记录。")
    return summary


def _fn_tdx_file_check(ctx: TaskContext) -> dict[str, Any]:
    """在后台只读核验所选日线，手动停止时保留正常的中断终态。"""
    from client.services.data_center import read_kline_files

    target = date.fromisoformat(ctx.params["target_date"])
    ctx.set_phase("checking_files")
    try:
        return read_kline_files(target, cancel=ctx.cancel, file_progress_cb=ctx.set_file_progress)
    except InterruptedError:
        if not ctx.check_cancel():
            raise
        return {"date": target.isoformat(), "cancelled": True}


def _fn_tdx_minute(ctx: TaskContext) -> dict[str, Any]:
    """用日线验收传入的日期下载缺失的小批原始分钟文件并入库。"""
    from client.services.tdx_import_service import TdxImportService

    target = ctx.scheduled_date
    if target is None:
        raise ValueError("盘后分钟任务缺少日线验收日期")
    service = TdxImportService()
    codes = service.post_close_watchlist()
    backfill = bool(ctx.params.get("minute_backfill"))
    download_enabled = backfill or service.config.post_close_minute_download
    result: dict[str, Any] = {
        "target_date": target.isoformat(), "codes_requested": len(codes),
        "saved_codes": [], "already_complete": [], "no_trades": [], "blocked": {},
        "rows_1m": 0, "rows_5m": 0,
    }
    if not codes:
        return {**result, "postponed": True, "reason": "自选中没有可采集的 A 股标的"}
    ctx.log(f"{target} 核对自选 {len(codes)} 只的 MySQL 分钟数据覆盖")
    deadline = time.monotonic() + 30 * 60
    remaining = codes
    last_pending: dict[str, str] = {}
    last_download_busy = ""
    downloaded: set[tuple[str, str]] = set()
    while remaining and not ctx.check_cancel():
        ctx.set_phase("importing_mysql")
        with observe.span("tool", "tdx.minute.import_batch", inputs={
            "target_date": target, "stock_codes": remaining,
        }) as minute_import:
            batch = service.import_post_close_minutes(target, remaining, cancel=ctx.cancel)
            if minute_import is not None:
                minute_import.finish(batch, label="tdx_minute_batch_result")
        for field in ("saved_codes", "already_complete", "no_trades"):
            result[field].extend(batch[field])
        result["blocked"].update(batch["blocked"])
        result["rows_1m"] += batch["rows_1m"]
        result["rows_5m"] += batch["rows_5m"]
        pending = batch["pending"]
        result["pending"] = pending
        if batch["saved_codes"]:
            ctx.log("入库核验通过：" + "、".join(batch["saved_codes"]))
        if batch["already_complete"]:
            ctx.log("库内分钟数据齐全：" + "、".join(batch["already_complete"]))
        for code, reason in batch["blocked"].items():
            ctx.log(f"{code} 分钟线补齐受阻：{reason}")
        if pending and pending != last_pending:
            for code, reason in pending.items():
                ctx.log(f"{code} 等待通达信分钟文件：{reason}")
        last_pending = pending
        remaining = list(pending)
        wait = min(30.0, deadline - time.monotonic())
        if not remaining or wait <= 0 or not backfill and datetime.now(BEIJING).date() != target:
            break
        if download_enabled and not batch["waiting_for_write"]:
            from client.services.tdx_minute_download import download_minute_files, TdxDownloadBusy

            groups: dict[tuple[str, ...], list[str]] = {}
            for code, periods in batch["download_periods"].items():
                needed = tuple(period for period in periods if (code, period) not in downloaded)
                if needed:
                    groups.setdefault(needed, []).append(code)
            if not groups:
                break
            progressed = False
            for periods, symbols in groups.items():
                try:
                    ctx.set_phase("downloading")
                    with observe.span("tool", "tdx.download_minutes", inputs={
                        "target_date": target, "stock_codes": symbols, "periods": periods,
                    }):
                        download_minute_files(service.config.tdx_path, target, symbols,
                                              periods=periods, cancel=ctx.cancel, progress=ctx.log)
                except TdxDownloadBusy as exc:
                    if str(exc) != last_download_busy:
                        ctx.log(str(exc))
                        last_download_busy = str(exc)
                    break
                except InterruptedError:
                    if not ctx.check_cancel():
                        raise
                    break
                downloaded.update((code, period) for code in symbols for period in periods)
                result["download_completed"] = True
                ctx.log(f"{target} 通达信已报告 {len(symbols)} 只 {'、'.join(periods)} 下载结束")
                progressed = True
            if progressed:
                continue
        ctx.set_phase("waiting_for_files")
        ctx.cancel.wait(wait)
    if result["blocked"]:
        result.update(failed=len(result["blocked"]), reason=f"{target} 存量分钟线来源冲突")
    elif remaining and not ctx.check_cancel():
        result.update(postponed=True, reason=f"{target} 仍有 {len(remaining)} 只分钟文件未就绪")
    return result


def _maybe_start_tdx_minute(target: date, ctx: TaskContext) -> None:
    """只为通过日线验收的目标日登记一次分钟任务。"""
    from client.services.task_history_storage import query_history
    from client.services.tdx_import_service import load_tdx_config

    if not load_tdx_config().post_close_minute:
        return
    with _TDX_MINUTE_DISPATCH:
        recent = query_history(task_key="tdx_minute", limit=20)
        results = (row.get("result") or {} for row in recent)
        if any(result.get("target_date") == target.isoformat() and result.get("trigger") != "minute_backfill"
               for result in results):
            return
        outcome = trigger_task("tdx_minute", linked_date=target)
        if outcome.get("triggered"):
            ctx.log(f"{target} 日线验收完成，已启动独立的盘后分钟任务")


def _scope_options(key: str) -> list[dict[str, str]]:
    """列出任务支持的指标组或官方来源，供选择和校验共用。"""
    if key == "macro":
        from client.services.macro_collector import COLLECTION_LABELS
        return [{"value": value, "label": label} for value, label in COLLECTION_LABELS.items()]
    if key == "catalyst":
        from client.services.catalyst_collector import CATALYST_SOURCES
        return [{"value": value, "label": label} for label, value, _ in CATALYST_SOURCES]
    return []


def _validate_collection_scope(key: str, scope: Any) -> dict[str, str]:
    """校验并规范化单股、指标组、自然日区间或来源的手动采集范围。"""
    if key == "news" and isinstance(scope, dict) and "news_kind" in scope:
        kind = scope["news_kind"]
        if kind == "watch":
            fields = {"news_kind", "trade_date"}
        elif kind == "articles":
            fields = {"news_kind", "start_date", "end_date"}
            if "stock_code" in scope:
                fields.add("stock_code")
        else:
            raise ValueError("请选择个股文章或关注快讯")
    elif key in ("financial", "news", "report"):
        fields = {"stock_code"}
    elif key == "calendar":
        fields = {"start_date", "end_date"}
    elif key in ("macro", "catalyst"):
        fields = {"indicator" if key == "macro" else "source"}
    elif key == "report_backfill":
        fields = {"report_kind"}
    else:
        raise ValueError("该任务不支持此采集范围")
    if not isinstance(scope, dict) or scope.keys() != fields or not all(
        isinstance(value, str) and value.strip() for value in scope.values()
    ):
        raise ValueError("采集范围参数不完整或格式错误")

    if key == "report_backfill":
        if scope["report_kind"] not in {"brief", "review"}:
            raise ValueError("请选择盘前晨报或盘后复盘")
        return scope

    if "news_kind" in scope:
        dates = ("trade_date",) if kind == "watch" else ("start_date", "end_date")
        for field in dates:
            if not re.fullmatch(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}", scope[field]):
                raise ValueError("补采日期须为有效的 YYYY-MM-DD")
            try:
                day = date.fromisoformat(scope[field])
            except ValueError as exc:
                raise ValueError("补采日期无效") from exc
            if day > datetime.now(BEIJING).date():
                raise ValueError("补采日期不能晚于北京时间今天")
        if kind == "articles" and scope["start_date"] > scope["end_date"]:
            raise ValueError("开始日期不能晚于结束日期")
        if "stock_code" not in scope:
            return scope
    if "stock_code" in scope:
        from client.services.data_source import normalize_stock_code
        from client.services.tdx_file_parser import is_a_share
        code = normalize_stock_code(scope["stock_code"])
        if not code or not code[:6].isascii() or not is_a_share(code[:6], code[7:].lower()):
            raise ValueError("请输入有效的沪深北 A 股代码，例如 600519 或 000001.SZ")
        return {**scope, "stock_code": code}
    if key == "calendar":
        from client.services.calendar_collector import calendar_range_days
        if not all(re.fullmatch(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}", value) for value in scope.values()):
            raise ValueError("财经日历起止日期须为有效的 YYYY-MM-DD")
        try:
            start, end = date.fromisoformat(scope["start_date"]), date.fromisoformat(scope["end_date"])
        except ValueError as exc:
            raise ValueError("财经日历起止日期须为有效的 YYYY-MM-DD") from exc
        calendar_range_days(start, end)
        return scope
    field = next(iter(fields))
    if scope[field] not in {item["value"] for item in _scope_options(key)}:
        raise ValueError("请选择已接入的指标或发布机构")
    return scope


def _fn_financial(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """定时采集全市场财报，单股手动采集使用独立范围。"""
    if skipped := _skip_if_qmt_disabled(ctx):
        return skipped
    from client.services.data_source import DataSourceManager
    source = DataSourceManager().get_active()
    if ctx and (scope := ctx.params.get("scope")):
        code = scope["stock_code"]
        publish_collection_progress(ctx.set_collection_progress, "核对并写入 QMT 财务报告", "只", total=1, current=code)
        count = source.collect_financial(code, strict=True)
        publish_collection_progress(ctx.set_collection_progress, "财务报告核对结束", "只", done=1, total=1,
                                    metrics={"写入或更新报告期": (count, "期")})
        return {"collected": int(count > 0), "skipped": int(count == 0), "records_written": count}
    return source.collect_all_financial(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None)


def _fn_news(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """按所选范围补采个股文章或当日已确认关注范围的快讯。"""
    scope = ctx.params.get("scope", {}) if ctx else {}
    options: dict[str, Any] = {}
    if scope.get("news_kind") == "watch" and ctx:
        from client.services.fast_news import backfill_watch_day
        return backfill_watch_day(date.fromisoformat(scope["trade_date"]), ctx.cancel,
                                  progress_update=ctx.set_collection_progress)
    if scope.get("news_kind") == "articles":
        options["published_range"] = (date.fromisoformat(scope["start_date"]), date.fromisoformat(scope["end_date"]))
    if "stock_code" in scope and ctx:
        from client.services.news_storage import PartialNewsRefresh, fetch_and_store_stock_news
        code = scope["stock_code"]
        phase = "按发布日期核对个股文章" if options else "核对近期个股新闻"
        publish_collection_progress(ctx.set_collection_progress, phase, "只", total=1, current=code)
        try:
            saved = (fetch_and_store_stock_news(code, cancel=ctx.cancel, **options) if options
                     else fetch_and_store_stock_news(code, page_size=10, recent_overlap=True))
        except InterruptedError:
            if ctx.cancel.is_set():
                return {"cancelled": True}
            raise
        except PartialNewsRefresh as error:
            return {"saved": error.count, "failed": 1, "reason": str(error)}
        publish_collection_progress(ctx.set_collection_progress, "个股新闻核对结束", "只", done=1, total=1,
                                    metrics={"本轮新增": (saved, "篇")})
        return {"done": 1, "saved": saved}
    import client.services.news_collector as nc
    return nc._collect_round(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None, **options)


def _fn_macro(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    from client.services.macro_collector import MacroDataCollector
    return MacroDataCollector().collect_all(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None,
        **(ctx.params["scope"] if ctx and "scope" in ctx.params else {}))


def _fn_report(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """复用研报采集器的单股和全市场入口。"""
    from client.services.report_collector import ReportDataCollector
    collector = ReportDataCollector()
    if ctx and (scope := ctx.params.get("scope")):
        code = scope["stock_code"]
        publish_collection_progress(ctx.set_collection_progress, "核对个股评级和预测", "只", total=1, current=code)
        result = collector.collect_for_stock(code)
        publish_collection_progress(ctx.set_collection_progress, "个股研报核对结束", "只", done=1, total=1)
        return {"done": 1, **result}
    return collector.collect_all(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None)


def _fn_calendar(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """按明确日期区间或原有滚动窗口核对财经日历。"""
    from client.services.calendar_collector import CalendarCollector
    collector = CalendarCollector()
    if ctx and (scope := ctx.params.get("scope")):
        return collector.collect_range(
            date.fromisoformat(scope["start_date"]), date.fromisoformat(scope["end_date"]),
            cancel_event=ctx.cancel, progress_cb=ctx.log, progress_update=ctx.set_collection_progress)
    return collector.collect_all(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None)


def _fn_catalyst(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    from client.services.catalyst_collector import CatalystCollector
    scope = ctx.params.get("scope") if ctx else None
    return CatalystCollector().collect(
        cancel_event=ctx.cancel if ctx else None,
        progress_cb=ctx.log if ctx else None,
        progress_update=ctx.set_collection_progress if ctx else None,
        **({"source_key": scope["source"]} if scope else {}))


def _fn_plan_review(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """按核验的交易日执行独立的交易计划条件复盘。"""
    from client.services.report_dates import resolve_report_date
    from client.services.report_market_data import report_coverage
    from client.services.trading_calendar import get_calendar

    now = datetime.now(BEIJING)
    day = now.date()
    try:
        calendar = get_calendar().verified_days()
        resolve_report_date(day, "review", now, calendar)
    except ValueError as exc:
        return {"skipped": True, "reason": str(exc)}
    cov = report_coverage(day, calendar)
    if not cov.ready:
        msg = f"{day} 通达信日K未就绪（{cov.count}/{cov.baseline}），等待盘后导入"
        if ctx:
            ctx.log(msg)
        return {"postponed": True, "reason": msg,
                "coverage": {"today_stocks": cov.count, "prev_stocks": cov.baseline, "ratio": cov.ratio}}

    from client.services.plan_review import review_day
    from client.services.trade_plan import reconcile_plan_status

    rec = reconcile_plan_status()          # 持仓接口不可用时内部跳过，不会误作废
    if ctx:
        ctx.log(f"计划收敛：{rec['reason']}")
    if rec.get("cancelled_count"):
        for c in rec["cancelled"]:
            if ctx:
                ctx.log(f"  自动作废 {c['stock_code']} {c['stock_name']}：{c['why']}")

    r = review_day(str(day))
    if r.get("error"):
        return {"error": r["error"], "date": str(day)}
    if ctx:
        ctx.log(f"{r['date']} 核对计划 {r['reviewed']} 条：{r['by_verdict']}")

    # Reflexion（spec 44 §2.3）：有历史知识时才调用 LLM，失败不影响复盘主链路。
    reflexion_lessons = 0
    try:
        from client.services.review_worker import run_daily_review
        rx = run_daily_review(review_date=r["date"], positions=rec.get("holdings"))
        reflexion_lessons = int(rx.get("lessons_created") or 0)
        if ctx:
            ctx.log(f"Reflexion 新增教训 {reflexion_lessons} 条")
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001
        if ctx:
            ctx.log(f"Reflexion 失败（忽略）: {e}")

    # 顺手记当日净值快照（spec 60）：盘后复盘与"记净值"是同一件事的两面。
    # 失败**不影响复盘本身**（快照是附加收益，不是任务成败条件）。
    snap_saved = 0
    try:
        from client.services.pnl_snapshot import run_daily

        snap = run_daily()
        snap_saved = int(snap.get("saved") or 0)
        if ctx:
            ctx.log(f"净值快照写入 {snap_saved} 条")
    except Exception as e:  # noqa: BLE001
        if ctx:
            ctx.log(f"净值快照失败（忽略）: {e}")
    return {"date": r["date"], "reviewed": r["reviewed"], "saved": r["saved"],
            "by_verdict": r["by_verdict"], "snapshot_saved": snap_saved,
            "reflexion_lessons": reflexion_lessons,
            "plans_cancelled": rec.get("cancelled_count", 0)}


def _fn_morning_brief(ctx: Optional[TaskContext] = None) -> dict[str, Any]:
    """与盘前页面使用同一份公开市场和上一交易日的轮动归档。"""
    from client.services.report_brief import build_report_brief
    from client.services.report_brief_archive import publish_formal_brief
    from client.services.report_dates import BEIJING, PREOPEN_END

    try:
        brief = build_report_brief(include_picks=False)
    except ValueError as exc:
        return {"skipped": True, "reason": str(exc)}
    if brief["mode"] != "formal":
        return {"skipped": True, "reason": "已过盘前推送时段"}
    coverage = brief["coverage"]
    if brief["status"] == "unavailable":
        reason = f"晨报需要 {brief['market_as_of']} 的日线，当前覆盖 {coverage['count']}/{coverage['baseline']}"
        if ctx:
            ctx.log(reason)
        return {"postponed": True, "reason": reason, "coverage": coverage}
    finished = datetime.now(BEIJING)
    if str(finished.date()) != brief["trade_date"] or finished.time() >= PREOPEN_END:
        return {"skipped": True, "reason": "已过盘前出刊时段"}
    brief = publish_formal_brief(brief, finished)
    rotation = brief.get("rotation") or {}
    if ctx:
        ctx.log(f"{brief['trade_date']} 晨报行情日 {brief['market_as_of']}，正式稿已归档")
        if rotation:
            ctx.log(f"轮动证据日 {rotation['trade_date']}，证据截点 {rotation['known_at']}")
    return {"date": brief["trade_date"], "market_as_of": brief["market_as_of"], "archived": True}


# ── 任务注册表（key 稳定，供前后端共用） ─────────────────────────────

def _fn_report_backfill(ctx: TaskContext) -> dict[str, Any]:
    """手动补全由报表模块执行，复用任务中心的后台生命周期。"""
    from client.services.report_backfill import run_report_backfill

    return run_report_backfill(ctx)


def _fn_rotation_daily(ctx: TaskContext) -> dict[str, Any]:
    """计算已收盘的行业与概念轮动并补齐最近的漏跑日期。"""
    from client.services.sector_rotation_jobs import run_rotation_job

    return _review_after_rotation(ctx, run_rotation_job(ctx, recovery=True, group="all", repair_inputs=True))


def _fn_rotation_backfill(ctx: TaskContext) -> dict[str, Any]:
    """由数据中心刷新所选交易日或补全一段历史缺口。"""
    from client.services.sector_rotation_jobs import run_rotation_job

    if ctx.params.get("metric") == "fund_flow":
        from client.services.sector_rotation_fund_jobs import run_fund_rotation_job

        return _review_after_rotation(ctx, run_fund_rotation_job(ctx, recovery=False))
    return _review_after_rotation(ctx, run_rotation_job(ctx, recovery=False, repair_inputs=True))


def _fn_rotation_fund_daily(ctx: TaskContext) -> dict[str, Any]:
    """在收盘后核对最近行业和概念的独立资金归档。"""
    from client.services.sector_rotation_fund_jobs import run_fund_rotation_job

    return _review_after_rotation(ctx, run_fund_rotation_job(ctx, recovery=True))


def _review_after_rotation(ctx: TaskContext, result: dict[str, Any]) -> dict[str, Any]:
    """收益或资金写入后重查实际涉及的交易日，允许遗漏出稿恢复。"""
    outcomes = [result.get("day_results", {}), *result.get("group_day_results", {}).values(),
                *(scope.get("day_results", {}) for scope in result.get("source_results", {}).values())]
    days = sorted({day for rows in outcomes for day, item in rows.items() if item["status"] in {"ready", "partial"}})
    if days and not ctx.check_cancel():
        result["public_reviews"] = {day: _archive_imported_day(ctx, date.fromisoformat(day)) for day in days}
    return result


def _fn_factor_research(ctx: TaskContext) -> dict[str, Any]:
    """从影响因子页提交固定区间的离线检验。"""
    from client.services.factor_research_run import run_research

    return run_research(ctx)


def _fn_close_factors(ctx: TaskContext) -> dict[str, Any]:
    """发布供个股和自选共同读取的收盘因子快照。"""
    from client.services.close_factor_archive import build_close_snapshot

    return build_close_snapshot(ctx)


def _fn_industry_replay(ctx: TaskContext) -> dict[str, Any]:
    """用已归档的时点资料复算强势行业选股。"""
    from client.services.industry_replay import run_industry_replay

    return run_industry_replay(ctx)


TASKS: list[dict[str, Any]] = [
    {
        "key": "tdx_import",
        "name": "通达信文件导入",
        "desc": ("交易日 17:00 核对当日日线。本机文件覆盖不足时启动通达信下载，核验后增量写入 MySQL。"
                 "文件或客户端正忙时当晚补检一次。手动支持 inventory/daily/minute/all，默认 daily。"),
        "schedule": f"交易日 {TASK_SCHEDULE['tdx_import'][0]}",
        "source": "通达信日线，缺数自动下载",
        "collect_fn": _fn_tdx_import,
    },
    {
        "key": "tdx_file_check",
        "name": "通达信日线检测",
        "desc": "后台只读核验所选交易日的本机日线和写盘状态，可手动停止，不下载、不入库",
        "schedule": "仅手动触发",
        "maintenance_only": True,
        "source": "本地通达信 vipdoc 日线文件",
        "collect_fn": _fn_tdx_file_check,
    },
    {
        "key": "tdx_minute",
        "name": "通达信盘后分钟",
        "desc": "核验并导入自选试点标的目标日的 1 分钟和 5 分钟原始文件",
        "schedule": "当日日线验收通过后自动执行",
        "trigger_after": "tdx_import",
        "source": "本地通达信 vipdoc",
        "collect_fn": _fn_tdx_minute,
    },
    {
        "key": "financial",
        "name": "全市场财务采集",
        "desc": ("全市场季度财务数据批量拉取并幂等写入 trade_stock_financial；"
                 "依赖用户先在 QMT 手动更新财务缓存"),
        "schedule": "交易日周一 07:00",
        "source": "QMT 共享内存（qmt_shared 数据源）",
        "collect_fn": _fn_financial,
    },
    {
        "key": "news",
        "name": "新闻补采",
        "desc": "按股票和发布日期补采 A 股文章，或按交易日续补关注快讯缺口。",
        "schedule": "仅手动触发",
        "maintenance_only": True,
        "source": "东方财富个股资讯搜索、东方财富快讯",
        "collect_fn": _fn_news,
    },
    {
        "key": "macro",
        "name": "宏观经济数据采集",
        "desc": "9 项宏观指标（CPI/PPI/PMI/M2/社融/LPR/国债收益率）写 macro_indicators",
        "schedule": "交易日 18:30",
        "source": "中国人民银行（社融） · AkShare（其余指标）",
        "collect_fn": _fn_macro,
    },
    {
        "key": "report",
        "name": "全市场研报采集",
        "desc": "核对近 7 天有新研报的股票，更新评级变化与盈利预测",
        "schedule": "交易日 08:00",
        "source": "东方财富（研报、EPS） · 同花顺（净利润）",
        "collect_fn": _fn_report,
    },
    {
        "key": "calendar",
        "name": "财经日历采集",
        "desc": "核对过去 7 天、当天及未来 30 天的财经事件",
        "schedule": "交易日 09:00",
        "source": "百度财经日历",
        "collect_fn": _fn_calendar,
    },
    {
        "key": "catalyst",
        "name": "关键催化剂采集",
        "desc": "核对未来 180 天已接入的发布机构排期",
        "schedule": "交易日周一 09:10",
        "source": "美联储、bauma CHINA 与 SEMICON China 主办方",
        "collect_fn": _fn_catalyst,
    },
    {
        "key": "morning_brief",
        "name": "盘前晨报",
        "desc": "市场概览 + 行业强度 + 行业中性化多因子关注池 + 数据缺口，归档正式晨报",
        "schedule": "工作日 08:45",
        "source": "本地 MySQL（trade_stock_daily / trade_stock / trade_stock_financial）",
        "collect_fn": _fn_morning_brief,
    },
    {
        "key": "plan_review",
        "name": "交易计划核对",
        "desc": ("复盘当日交易计划是否触及止盈/止损位、是否偏离，结论入 plan_reviews；"
                 "当日日K未就绪时推迟，入库覆盖达标后自动补跑"),
        "schedule": "工作日 15:50（日K就绪后；未就绪由采集完成补跑）",
        "source": "本地 MySQL（trade_plan / trade_stock_daily）",
        "collect_fn": _fn_plan_review,
    },
    {
        "key": "report_backfill",
        "name": "报表缺口补全",
        "desc": "核对近 30 天已到期交易日，按需补齐晨报或复盘",
        "schedule": "仅手动触发",
        "maintenance_only": True,
        "source": "本地 MySQL（日 K 与同日归档证据）",
        "collect_fn": _fn_report_backfill,
    },
    {
        "key": ROTATION_DAILY,
        "name": "板块日终轮动",
        "desc": "计算行业和重点概念日终轮动，按定时计划和服务启动核对近 7 天缺口",
        "schedule": f"工作日 {ROTATION_SCHEDULE} · 日 K 就绪时触发",
        "source": "通达信日 K、沪深 300、东方财富行业分类与概念指数",
        "collect_fn": _fn_rotation_daily,
    },
    {
        "key": FUND_ROTATION_DAILY,
        "name": "板块日终主力资金",
        "desc": "核对最近的日终主力净额，按行业和重点概念的实际交易日补齐归档",
        "schedule": "工作日 18:15、21:15",
        "source": "东方财富板块资金流向",
        "collect_fn": _fn_rotation_fund_daily,
    },
    {
        "key": ROTATION_BACKFILL,
        "name": "板块轮动历史补全",
        "desc": "按板块类型刷新指定交易日，或补齐最近 30 天和指定自然月的日终缺口",
        "schedule": "仅手动触发",
        "maintenance_only": True,
        "source": "本地 MySQL（日 K 与复权凭据）和东方财富概念指数",
        "collect_fn": _fn_rotation_backfill,
    },
    {
        "key": FACTOR_RESEARCH,
        "name": "因子检验",
        "desc": "从影响因子页选择指标并提交日频因子检验",
        "schedule": "仅手动触发",
        "source": "通达信日线、除权记录和可信交易日历",
        "collect_fn": _fn_factor_research,
        "maintenance_only": True,
    },
    {
        "key": INDUSTRY_REPLAY,
        "name": "强势行业复验",
        "desc": "从 MySQL 冻结输入复算行业、逐股排名和收益",
        "schedule": "仅手动触发",
        "source": "冻结的通达信日线、申万行业及证券状态",
        "collect_fn": _fn_industry_replay,
        "maintenance_only": True,
    },
    {
        "key": CLOSE_FACTORS,
        "name": "个股与自选收盘因子",
        "desc": "归档最近收盘的 17 项原值和当日行业百分位，供个股诊断及自选股变化读取",
        "schedule": "交易日 18:45、21:45",
        "source": "通达信原始日线与除权、当日行业成分归档",
        "collect_fn": _fn_close_factors,
    },
]

# ── 状态表（进程内存，服务重启清空） ────────────────────────────────

_STATE: dict[str, dict[str, Any]] = {
    t["key"]: {
        "running": False, "last_started_at": None, "last_run_at": None,
        "last_result": None,
        "last_error": None, "cancel_requested": False, "cancelled": False,
        "log": [], "_ctx": None, "target_date": None, "gap_month": None,
        "phase": None, "file_progress": None, "write_progress": None, "scope": None,
    }
    for t in TASKS
}
_LOCK = threading.Lock()
_TDX_MINUTE_DISPATCH = threading.Lock()


def _public(task: dict[str, Any]) -> dict[str, Any]:
    """任务条目 → 对外结构（剥离 collect_fn/内部 ctx，附实时状态与最近日志）

    运行中日志从 TaskContext 实时读取（每批上报立即可见），
    任务结束后回退到状态表里保存的快照。
    """
    st = _STATE[task["key"]]
    ctx = st.get("_ctx")
    log = ctx.snapshot() if ctx else st["log"]
    phase, file_progress, write_progress, target_date = ctx.progress_snapshot() if ctx else (
        st.get("phase"), st.get("file_progress"), st.get("write_progress"), st.get("target_date"))
    return {
        "key": task["key"],
        "name": task["name"],
        "desc": task["desc"],
        "schedule": task["schedule"],
        "maintenance_only": task.get("maintenance_only", False),
        "source": task["source"],
        "running": st["running"],
        "phase": phase,
        "file_progress": file_progress,
        "write_progress": write_progress,
        "collection_progress": ctx.collection_progress_snapshot() if ctx else None,
        "target_date": target_date,
        "gap_month": st.get("gap_month"),
        "mode": ctx.params.get("mode", "daily") if ctx and task["key"] == "tdx_import" else None,
        "scope": st.get("scope"),
        "scope_options": _scope_options(task["key"]),
        "last_started_at": st["last_started_at"],
        "last_run_at": st["last_run_at"],
        "last_result": st["last_result"],
        "last_error": st["last_error"],
        "cancel_requested": st["cancel_requested"],
        "cancelled": st["cancelled"],
        "log": log[-50:],
        **({"archive_run_id": ctx.params["run_id"]} if task["key"] == INDUSTRY_REPLAY and ctx else {}),
    }


def list_tasks() -> list[dict[str, Any]]:
    """返回全部定时任务（含实时状态与最近日志），按注册表定义顺序"""
    return [_public(t) for t in TASKS]


def get_task(key: str) -> Optional[dict[str, Any]]:
    """按 key 查任务对外结构；未知返回 None"""
    for t in TASKS:
        if t["key"] == key:
            return _public(t)
    return None


def _tdx_schedule_skip_reason(target: date) -> Optional[str]:
    """定时导入只在已核验的开市日且导入开关启用时派发。"""
    from client.services.tdx_import_service import load_tdx_config
    from client.services.trading_calendar import get_calendar

    try:
        days = get_calendar().verified_days().days
        if not days or not days[0] <= target <= days[-1]:
            raise ValueError(f"交易日历未覆盖 {target}")
    except ValueError as exc:
        logger.warning("[通达信] 无法核验交易日: %s", exc)
        return "calendar_unverified"
    if target not in days:
        return "not_trading_day"
    return None if load_tdx_config().enabled else "tdx_disabled"


def _record_tdx_skip(task_name: str, checked_at: datetime, reason: str) -> None:
    """记录导入前的调度结果；休市本来没有采集安排，不记为跳过。"""
    logger.info("[任务] 通达信定时导入未启动: %s", reason)
    if reason == "not_trading_day":
        return
    from client.services.task_history_storage import record_skipped_run

    descriptions = {
        "tdx_disabled": "通达信文件导入已停用",
        "calendar_unverified": "交易日历未核验，未启动导入",
        "running": "已有通达信导入任务在运行，本次定时导入未启动",
    }
    record_skipped_run("tdx_import", task_name, checked_at, {
        "mode": "daily", "trigger": "scheduled", "target_date": checked_at.date().isoformat(),
        "reason_code": reason, "reason": descriptions[reason],
    })


def recheck_scheduled_tdx_import(now: datetime | None = None) -> None:
    """当日定时导入未就绪时复查一次，兼容旧版因客户端未运行而跳过的记录。"""
    from client.services.task_history_storage import query_history

    checked_at = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    day = checked_at.date().isoformat()
    if checked_at.strftime("%H:%M") <= TASK_SCHEDULE["tdx_import"][0]:
        return
    with _LOCK:
        if _STATE["tdx_import"]["running"]:
            return
    for entry in query_history("tdx_import", 20):
        result = entry.get("result") or {}
        if result.get("target_date") != day:
            continue
        if (result.get("trigger") == "scheduled" and not result.get("readiness_retry") and
                (entry["status"] == "postponed" or (entry["status"] == "skipped" and result.get("reason_code") == "tdx_not_running"))):
            trigger_task("tdx_import", readiness_retry=True)
        return


def _validate_manual_daily_target(params: dict[str, Any], *, action: str = "导入") -> None:
    """按日导入或检测全市场日线前核验请求范围及交易日收盘状态。"""
    from client.services.tdx_import_service import load_tdx_config
    from client.services.trading_calendar import get_calendar

    if params.get("mode", "daily") != "daily" or any(
        params.get(field) for field in ("codes", "start_date", "end_date", "force")
    ):
        raise ValueError(f"按日{action}仅支持单个交易日的全市场日线")
    value = params["target_date"]
    try:
        target = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("交易日须使用 YYYY-MM-DD 格式") from exc
    if value != target.isoformat():
        raise ValueError("交易日须使用 YYYY-MM-DD 格式")
    now = datetime.now(BEIJING)
    if target > now.date():
        raise ValueError(f"不能{action}未来日期的日线")
    get_calendar().verified_days().through(target)
    if target == now.date() and now.time() < POSTCLOSE_START:
        raise ValueError(f"{target} 尚未收盘，请在北京时间 15:00 后{action}")
    if not load_tdx_config().enabled:
        raise ValueError("通达信导入未启用")


def _validate_daily_gap_month(params: dict[str, Any]) -> None:
    """批量补录接受一个已到达的自然月及全市场日线。"""
    from client.services.tdx_import_service import load_tdx_config

    if params.get("mode", "daily") != "daily" or params.keys() - {"mode", "gap_month"}:
        raise ValueError("按月补齐仅支持一个自然月的全市场日线")
    value = params["gap_month"]
    try:
        first = date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise ValueError("补齐月份须使用 YYYY-MM 格式") from exc
    if value != first.isoformat()[:7]:
        raise ValueError("补齐月份须使用 YYYY-MM 格式")
    if first > datetime.now(BEIJING).date():
        raise ValueError("不能补齐未来月份的日线")
    if not load_tdx_config().enabled:
        raise ValueError("通达信导入未启用")


def _manual_minute_target(params: Optional[dict[str, Any]]) -> date:
    """核对手动补齐所选的单个交易日及其通达信日线覆盖。"""
    from client.services.tdx_import_service import load_tdx_config, validate_post_close_minute_readiness
    from client.services.trading_calendar import get_calendar

    options = params or {}
    value = options.get("start_date")
    if not value:
        raise ValueError("请选择要补齐的交易日")
    try:
        target = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("交易日须使用 YYYY-MM-DD 格式") from exc
    if value != target.isoformat():
        raise ValueError("交易日须使用 YYYY-MM-DD 格式")
    if options.get("end_date") not in (None, "", value):
        raise ValueError("盘后分钟每次只接受一个交易日")
    if not load_tdx_config().enabled:
        raise ValueError("通达信导入未启用")
    calendar = get_calendar().verified_days()
    validate_post_close_minute_readiness(target, calendar, datetime.now(BEIJING))
    return target


def trigger_task(key: str, manual: bool = False,
                 params: Optional[dict[str, Any]] = None, *,
                 linked_date: date | None = None, readiness_retry: bool = False) -> dict[str, Any]:
    """定时或手动触发指定任务（通过启动检查后交给后台线程）。

    Args:
        key: 任务 key
        manual: 是否手动触发（盘后分钟仍须校验所选交易日）
        params: 任务参数（如日K的 `{"date": "2026-10-19", "backfill": true}`）

    Returns:
        {"triggered": True, "key": key} 触发成功；
        {"triggered": False, "reason": "running"} 同 key 已在运行（防重入）；
        {"triggered": False, "reason": "maintenance_only"} 维护任务拒绝非手动触发；
        {"triggered": False, "reason": "not_trading_day"} 非交易日且非手动触发

    Raises:
        KeyError: 未知任务 key
    """
    task: Optional[dict[str, Any]] = next((t for t in TASKS if t["key"] == key), None)
    if task is None:
        raise KeyError(key)
    scope = None
    if key == "news" and params and set(params) != {"scope"}:
        raise ValueError("请在 scope 中指定新闻补采范围")
    if params is not None and "scope" in params:
        if not manual or set(params) != {"scope"}:
            raise ValueError("指定采集范围只接受单独的手动范围参数")
        scope = _validate_collection_scope(key, params["scope"])
        params = {"scope": scope}
    if task.get("maintenance_only") and not manual:
        return {"triggered": False, "reason": "maintenance_only"}
    if key == "report_backfill" and scope is None:
        raise ValueError("请选择要补全的报表")
    if key == ROTATION_BACKFILL and params:
        from client.services.sector_rotation_jobs import rotation_group, rotation_metric, rotation_month, rotation_target_date

        if set(params) - {"month", "target_date", "group", "metric"}:
            raise ValueError("板块轮动补全只接受月份、日期、板块类型和排行指标参数")
        if "target_date" in params:
            if "month" in params:
                raise ValueError("请选择单日刷新或按月补全")
            if rotation_target_date(params["target_date"]) > datetime.now(BEIJING).date():
                raise ValueError("不能刷新未来日期的板块轮动")
        if "group" in params:
            rotation_group(params["group"])
        if "metric" in params:
            rotation_metric(params["metric"])
        if "month" in params and rotation_month(params["month"]) > datetime.now(BEIJING).date():
            raise ValueError("不能补全未来月份的板块轮动")

    checked_at: Optional[datetime] = None
    scheduled_date: Optional[date] = None
    if task.get("trigger_after"):
        if manual and key == "tdx_minute":
            scheduled_date = _manual_minute_target(params)
            params = {"minute_backfill": True}
        elif linked_date is None:
            return {"triggered": False, "reason": "automatic_only"}
        else:
            scheduled_date = linked_date
    elif key == "tdx_import" and not manual:
        checked_at = datetime.now(BEIJING)
        scheduled_date = checked_at.date()
        if reason := _tdx_schedule_skip_reason(scheduled_date):
            if not readiness_retry:
                _record_tdx_skip(task["name"], checked_at, reason)
            return {"triggered": False, "reason": reason}
    elif key == "tdx_import" and params is not None and "gap_month" in params:
        _validate_daily_gap_month(params)
    elif key == "tdx_import" and params is not None and "target_date" in params:
        _validate_manual_daily_target(params)
    elif key == "tdx_file_check":
        if params is None or "target_date" not in params:
            raise ValueError("请选择要检测的交易日")
        _validate_manual_daily_target(params, action="检测")
    elif key in (ROTATION_DAILY, FUND_ROTATION_DAILY):
        # 真实交易日和收盘条件由计算任务判断，休市日补录历史也能触发。
        if manual and params:
            raise ValueError("指定月份请使用板块轮动历史补全")
    elif not manual:
        try:
            from client.services.trading_calendar import is_trading_day
            if not is_trading_day():
                logger.info("[任务] %s 跳过：非交易日", key)
                return {"triggered": False, "reason": "not_trading_day"}
        except Exception as e:
            logger.warning("[任务] 交易日检查失败，默认执行: %s", e)

    if key == FACTOR_RESEARCH:
        from client.services.factor_research_inputs import normalize_research_request

        params = normalize_research_request(params or {})
    elif key == INDUSTRY_REPLAY:
        from client.services.industry_replay import normalize_industry_replay

        params = normalize_industry_replay(params or {})
    ctx: TaskContext = TaskContext(params=params, scheduled_date=scheduled_date)
    parent = observe.current_run()
    if parent is not None:
        observe.record("task.spawn_requested", {"key": key, "manual": manual, "params": ctx.params,
                                                "scheduled_date": scheduled_date}, label="child_task_request")
    origin_trace_id = parent.trace_id if parent is not None else None
    ctx.log(f"任务已启动: {task['name']}")
    history_metadata: Optional[dict[str, Any]] = None
    if key == "tdx_minute" and scheduled_date is not None:
        history_metadata = {
            "target_date": scheduled_date.isoformat(),
            "trigger": "minute_backfill" if ctx.params.get("minute_backfill") else "daily_accepted",
        }
    elif key == "tdx_file_check":
        history_metadata = {"target_date": ctx.params["target_date"], "trigger": "manual"}
    elif key == "tdx_import":
        if scheduled_date is not None:
            history_metadata = {
                "mode": "daily", "trigger": "scheduled", "target_date": scheduled_date.isoformat(),
            }
            if readiness_retry:
                history_metadata["readiness_retry"] = True
        else:
            history_metadata = {"mode": str(ctx.params.get("mode") or "daily").lower(), "trigger": "manual"}
            if "target_date" in ctx.params:
                history_metadata["target_date"] = ctx.params["target_date"]
            if "gap_month" in ctx.params:
                history_metadata["gap_month"] = ctx.params["gap_month"]
    elif scope is not None:
        history_metadata = {"scope": scope, "trigger": "manual"}
    elif key in (ROTATION_DAILY, FUND_ROTATION_DAILY, ROTATION_BACKFILL):
        history_metadata = {**ctx.params, "trigger": "manual" if manual else "scheduled"}
    elif key == INDUSTRY_REPLAY:
        history_metadata = {**ctx.params, "trigger": "manual"}
    # 同一把锁内登记运行，防止并发请求给未真正执行的任务写入历史。
    with _LOCK:
        st: dict[str, Any] = _STATE[key]
        running = st["running"]
        if key == ROTATION_BACKFILL:
            running = running or _STATE[ROTATION_DAILY]["running"] or _STATE[FUND_ROTATION_DAILY]["running"]
        elif key in (ROTATION_DAILY, FUND_ROTATION_DAILY):
            running = running or _STATE[ROTATION_BACKFILL]["running"]
        if key == FACTOR_RESEARCH:
            from client.services.factor_research_run import reserve_run

            if running and (active := st["_ctx"]):
                active_params = {field: value for field, value in active.params.items() if field != "factor_run_id"}
                if active_params == ctx.params:
                    return {"triggered": False, "reused": True, "status": "running", "run_id": active.params["factor_run_id"]}
            if not running:
                factor_id, created = reserve_run(ctx.params)
                if not created:
                    return {"triggered": False, "reused": True, "status": "running", "run_id": factor_id}
                ctx.params["factor_run_id"] = factor_id
                history_metadata = {**ctx.params, "trigger": "manual"}
        if key == INDUSTRY_REPLAY and running and (active := st["_ctx"]) and active.params == ctx.params:
            return {"triggered": False, "reused": True, "status": "running", "run_id": ctx.params["run_id"]}
        if not running:
            st.update(running=True, last_started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                      last_error=None, cancel_requested=False, cancelled=False, log=[], _ctx=ctx,
                      target_date=ctx.target_date, gap_month=ctx.params.get("gap_month"),
                      scope=scope, phase=None, file_progress=None, write_progress=None)
            if key == "tdx_file_check":
                st["last_result"] = None
            elif key == ROTATION_BACKFILL and ctx.target_date:
                st["last_result"] = ctx.params.copy()
    if running:
        if checked_at is not None and not readiness_retry:
            _record_tdx_skip(task["name"], checked_at, "running")
        return {"triggered": False, "reason": "running"}
    try:
        from client.services.task_history_storage import start_run
        ctx.run_id = (start_run(key, task["name"], metadata=history_metadata)
                      if history_metadata is not None else start_run(key, task["name"]))
    except Exception as e:  # noqa: BLE001 — 历史记录失败不阻断采集
        logger.exception("任务历史记录启动失败 [%s]: %s", key, str(e))
        ctx.run_id = None
    def _publish_result(result: dict[str, Any], elapsed: float) -> tuple[str, bool]:
        """用原任务口径更新轮询状态与历史，返回实际写入确认。"""
        fields = result if isinstance(result, dict) else {}
        failed_count = int(fields.get("failed") or 0)
        if ctx.check_cancel():
            status = "cancelled"
        elif fields.get("rate_limited"):
            status = "failed"
        elif fields.get("postponed"):
            status = "postponed"
        elif failed_count:
            status = "failed"
        elif fields.get("skipped") is True:
            status = "skipped" if key == "financial" else "completed"
        else:
            status = "failed" if fields.get("reason") else "completed"
        logger.info("[任务] %s 完成(%.1fs): %s", key, elapsed, status)

        reason = fields.get("reason")
        if not reason and failed_count:
            reason = f"{failed_count} 只处理失败"
        with _LOCK:
            st: dict[str, Any] = _STATE[key]
            st["last_result"] = result
            st["cancelled"] = ctx.check_cancel()
            st["last_run_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            st["last_error"] = (reason or "限流/接口异常提前中止") if status in {"failed", "postponed"} else None
        if not ctx.run_id:
            return status, False
        history_result = {**history_metadata, **result} if history_metadata is not None else result
        if status == "failed":
            error_msg = reason or f"限流/接口异常提前中止：已处理 {fields.get('done')}/{fields.get('total')} 只"
        elif status == "postponed":
            error_msg = str(fields.get("reason") or "")
        else:
            error_msg = None
        return status, _finish_run(ctx.run_id, status, result=history_result, error=error_msg)

    def _run() -> None:
        t0: float = time.monotonic()
        elapsed: float = 0.0
        alert_err: Optional[BaseException] = None
        status: str | None = None
        logger.info("[任务] %s 启动", key)
        try:
            with observe.execution(f"task.{key}", task_run_id=ctx.run_id, origin_trace_id=origin_trace_id) as run:
                if not ctx.run_id:
                    run.mark_missing("task_history_start_unavailable")
                try:
                    with observe.span("background_task", key, inputs={
                        "task_key": key, "manual": manual, "params": ctx.params,
                        "scheduled_date": scheduled_date, "history_metadata": history_metadata,
                    }, label="actual_task_request") as job:
                        result: dict[str, Any] = (
                            {"cancelled": True} if scope is not None and ctx.check_cancel()
                            else task["collect_fn"](ctx)
                        )
                        assert job is not None
                        job.finish(result, label="task_collector_result")
                except observe.EvidenceError:
                    raise
                except Exception as error:
                    status = "failed"
                    committed = bool(ctx.run_id and _finish_run(ctx.run_id, status, result=history_metadata,
                                                               error=str(error)))
                    if ctx.run_id and not committed:
                        run.mark_missing("task_history_terminal_unavailable")
                    observe.record("task.history.terminal", data={
                        "task_run_id": ctx.run_id, "status": status, "committed": committed,
                    })
                    raise
                finally:
                    requested_at = ctx.stop_requested_at()
                    if requested_at is not None and not run.failed:
                        phase, files, writes, target_date = ctx.progress_snapshot()
                        observe.record("task.stop.observed", data={
                            "requested_at": requested_at, "phase": phase,
                            "file_progress": files, "write_progress": writes, "target_date": target_date,
                        })
                elapsed = time.monotonic() - t0
                status, history_committed = _publish_result(result, elapsed)
                if ctx.run_id and not history_committed:
                    run.mark_missing("task_history_terminal_unavailable")
                observe.record("task.history.terminal", data={
                    "task_run_id": ctx.run_id, "status": status, "committed": history_committed,
                })
                if (key == "tdx_import" and scheduled_date is not None and status == "completed"
                        and (result.get("coverage") or {}).get("complete") is True
                        and int(result["coverage"].get("today_stocks") or 0) > 0):
                    try:
                        _maybe_start_tdx_minute(scheduled_date, ctx)
                    except observe.EvidenceError:
                        raise
                    except Exception:
                        logger.exception("[通达信] %s 盘后分钟任务登记失败", scheduled_date)
                if status in {"failed", "cancelled"}:
                    run.finish(status=status, outcome="partial" if run.has_committed_effect() else "failed",
                               error_code="task_failed" if status == "failed" else None)
                elif status in {"postponed", "skipped"}:
                    run.finish(outcome="no_data")
                elif key == "tdx_file_check" and result.get("status") in {"writing", "missing", "partial"}:
                    run.finish(outcome="partial" if result["status"] == "partial" else "no_data")
        except observe.EvidenceError as error:
            ctx.log(f"执行证据保存失败，Trace {error.trace_id or '未建立'}")
            if status is None:
                with _LOCK:
                    st = _STATE[key]
                    st["last_error"] = observe.PERSIST_FAILURE
                    st["cancelled"] = ctx.check_cancel()
                    st["last_run_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if ctx.run_id:
                    _finish_run(ctx.run_id, "failed", result={
                        **(history_metadata or {}), "observability_trace_id": error.trace_id,
                        "business_effects": error.effects,
                    }, error=observe.PERSIST_FAILURE)
        except Exception as e:  # noqa: BLE001 — 任务级兜底，记录失败不中断
            elapsed = time.monotonic() - t0
            logger.error("[任务] %s 失败(%.1fs): %s", key, elapsed, e)
            with _LOCK:
                st = _STATE[key]
                st["last_error"] = str(e)
                st["cancelled"] = ctx.check_cancel()
                st["last_run_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            # 告警延后到状态翻转之后（见 finally）——原因见下方注释
            alert_err = e if key not in ("tdx_minute", "tdx_file_check", "report_backfill",
                                         ROTATION_DAILY, FUND_ROTATION_DAILY, ROTATION_BACKFILL, FACTOR_RESEARCH,
                                         INDUSTRY_REPLAY) else None
            if ctx.run_id and status is None:
                _finish_run(ctx.run_id, "failed", result=history_metadata, error=str(e))
        finally:
            with _LOCK:
                st = _STATE[key]
                st["running"] = False
                st["log"] = ctx.snapshot()
                st["phase"], st["file_progress"], st["write_progress"], st["target_date"] = ctx.progress_snapshot()
                st["_ctx"] = None
            # 采集失败经告警路由推送（spec 50）：指纹按 task_key 去重，避免连环刷屏。
            # **必须放在 running 翻转之后**：推送链路首次会 import 飞书 SDK（实测 ~12s），
            # 放在异常分支里会让后台线程迟迟不翻 running —— 前端一直显示"运行中"，
            # 依赖状态翻转的测试也会 3s 超时（实测踩到）。
            if alert_err is not None:
                try:
                    from client.services.alert_router import AlertLevel, alert

                    alert(AlertLevel.CRITICAL, f"采集任务失败：{task['name']}",
                          f"耗时 {elapsed:.1f}s\n错误：{alert_err}", source="task_registry",
                          key=f"task:{key}")
                except Exception:  # noqa: BLE001 — 告警失败不影响任务状态记录
                    pass

    threading.Thread(target=_run, daemon=True).start()
    if key == FACTOR_RESEARCH:
        return {"triggered": True, "key": key, "status": "running", "run_id": ctx.params["factor_run_id"]}
    if key == INDUSTRY_REPLAY:
        return {"triggered": True, "key": key, "status": "running", "run_id": ctx.params["run_id"]}
    return {"triggered": True, "key": key}


def _finish_run(run_id: int, status: str, result: Optional[dict[str, Any]] = None, error: Optional[str] = None) -> bool:
    """更新执行历史终态（异常吞掉，不阻塞任务主流程）"""
    try:
        from client.services.task_history_storage import finish_run
        finish_run(run_id, status, result=result, error=error)
        return True
    except Exception as e:  # noqa: BLE001 — 历史写入失败仅记录
        logger.exception("任务历史记录完成失败 [run_id=%d]: %s", run_id, str(e))
        return False


def stop_task(key: str) -> dict[str, Any]:
    """请求停止正在运行的任务

    置位任务的 cancel 事件；采集器在下一批/下一只检查到后提前退出，
    运行中标志在退出后复位。非运行中的任务返回未停止。

    Returns:
        {"stopped": True, "key": key} 已发出停止请求；
        {"stopped": False, "reason": "not_running"} 任务未在运行
    """
    with _LOCK:
        st: Optional[dict[str, Any]] = _STATE.get(key)
        if not st or not st["running"]:
            return {"stopped": False, "reason": "not_running"}
        ctx: Optional[TaskContext] = st.get("_ctx")
        if ctx is None:
            return {"stopped": False, "reason": "no_context"}
        ctx.request_stop()
        st["cancel_requested"] = True
    return {"stopped": True, "key": key}


# run_task = trigger_task：定时调度统一入口（spec 20），
# 手动触发与 APScheduler 定时触发共用同一执行路径（后台线程 + 防重入 + 历史记录）。
run_task = trigger_task
