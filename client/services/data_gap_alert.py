"""数据补充告警 — 进程重启后检测采集数据缺口并提示手动补充（spec 46）

背景：采集类定时任务由 APScheduler 在工作日固定时刻驱动（spec 17/20），
**软件关闭期间这些时刻不会执行，且重启后不会追溯补跑**。用户只能靠肉眼发现
「日K 停在几天前」，才会去「数据中心」手动触发采集。

本模块只做 **发现 + 告知**，不自动补采（用户到「数据中心」按分类补采，
避免启动即跑全市场重任务）：

    detect_data_gaps()     纯检测：返回结构化缺口报告（只读，无副作用）
    startup_gap_report()   启动期入口：检测 + 日志 + 启动窗口打印，永不抛异常

检测口径：
  - tdx_import（日K）看 `trade_stock_daily.MAX(trade_date)` 是否达到应采集日
  - 其它任务     看 `task_run_history` 中最近一次 status='completed' 的 started_at
  - 每个任务的「应采集日」由它自己的调度时刻推导（未到点不算缺）
  - 仅手动触发的任务不设应采集日，不检查定时缺口
  - 从未采集过（MAX 为 NULL）不告警：新装环境/未启用任务不该被报成「缺全部历史」

用法:
    from client.services.data_gap_alert import detect_data_gaps, startup_gap_report
    startup_gap_report()          # server.py main() 启动时调用
    detect_data_gaps()["has_gap"] # 前端 GET /api/local/tasks/gaps 用
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from datetime import time as dtime
from datetime import timedelta
from typing import Any, Callable, Optional

from client.services.collection_schedule import TASK_SCHEDULE

logger = logging.getLogger(__name__)

# 回看窗口上限：停机很久时 missing_days 只列最近 N 天内的交易日，避免长列表
MAX_LOOKBACK_DAYS = 60

# 交易日回溯上限（防病态日历实现导致死循环）
_MAX_WALK_BACK = 30


def daily_publication_status(now: datetime) -> tuple[bool, bool]:
    """监控应到的日 K 和已就绪但缺归档的复盘，分别按导入和复盘时刻确定目标日。"""
    from client.services.report_dates import BEIJING, closed_trade_window
    from client.services.report_market_data import report_coverage
    from client.services.report_review_archive import has_review_archive
    from client.services.trading_calendar import get_calendar

    calendar = get_calendar().verified_days()
    today = now.astimezone(BEIJING).date()
    daily, = closed_trade_window(today, 1, now=now, calendar=calendar,
                                 ready_at=dtime.fromisoformat(TASK_SCHEDULE["tdx_import"][0]))
    review, = closed_trade_window(today, 1, now=now, calendar=calendar, ready_at=dtime(15, 50))
    coverage = report_coverage(daily, calendar)
    review_coverage = coverage if daily == review else report_coverage(review, calendar)
    if any(sample.reason in {"calendar_unverified", "missing_baseline"} for sample in (coverage, review_coverage)):
        raise ValueError("缺少可核验的日 K 覆盖基准")
    return coverage.ready, review_coverage.ready and not has_review_archive(review)


# ── 依赖注入点（默认实现；测试可覆盖） ──────────────────────────────


def _default_is_trading_day(d: date) -> bool:
    """缺省交易日判定（trading_calendar，懒加载避免模块级耦合）"""
    from client.services.trading_calendar import is_trading_day

    return is_trading_day(d)


def _query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """缺省 DB 查询（连接池，返回 dict 列表）"""
    from client.services.db_pool import execute_query

    return execute_query(sql, params)


def _task_name(key: str) -> str:
    """任务中文名（取 task_registry.TASKS，取不到时回落 key）"""
    try:
        from client.services.task_registry import TASKS

        for t in TASKS:
            if t.get("key") == key:
                return str(t.get("name") or key)
    except Exception:  # noqa: BLE001 — 名称只影响文案
        pass
    return key


# ── 日期工具 ────────────────────────────────────────────────────────


def _parse_hhmm(value: str) -> dtime:
    """'15:30' → time(15, 30)；非法值回落 15:30"""
    try:
        hh, mm = str(value).split(":")
        return dtime(int(hh), int(mm))
    except Exception:  # noqa: BLE001
        return dtime(15, 30)


def _latest_trading_day_on_or_before(d: date, is_td: Callable[[date], bool]) -> date:
    """≤ d 的最近交易日（回溯上限 _MAX_WALK_BACK，超限返回 d 本身）"""
    cur = d
    for _ in range(_MAX_WALK_BACK):
        if is_td(cur):
            return cur
        cur -= timedelta(days=1)
    return d


def _as_date(value: Any) -> Optional[date]:
    """DB 值 → date（支持 date/datetime/'YYYY-MM-DD'/'YYYY-MM-DD HH:MM:SS'）"""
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


def _trading_days_between(start_exclusive: date, end_inclusive: date,
                          is_td: Callable[[date], bool]) -> tuple[list[str], bool]:
    """(start, end] 区间内的交易日列表（ISO 字符串）+ 是否被回看窗口截断"""
    truncated = False
    cur = start_exclusive + timedelta(days=1)
    floor = end_inclusive - timedelta(days=MAX_LOOKBACK_DAYS)
    if cur < floor:
        cur = floor
        truncated = True
    days: list[str] = []
    while cur <= end_inclusive:
        if is_td(cur):
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days, truncated


def _expected_date_for(task_key: str, now: datetime,
                       is_td: Callable[[date], bool]) -> Optional[date]:
    """某任务的「应采集日」：由它自己的调度时刻推导

    - daily：当日已过调度时刻 → 当日（须为交易日，否则往前找最近交易日）；
      当日未到点 → 从昨天往前找最近交易日
    - weekly_mon：最近一个已到点的周一；该周一若非交易日（节假日，
      调度器会跳过）则返回 None（无应采集日，不判缺口）
    """
    schedule = TASK_SCHEDULE.get(task_key)
    if schedule is None:
        return None
    cutoff_str, freq = schedule
    cutoff = _parse_hhmm(cutoff_str)
    today = now.date()

    if freq == "weekly_mon":
        back = today.weekday() - 0          # 距最近周一的天数
        if back == 0 and now.time() < cutoff:
            back = 7                        # 本周一还没到点 → 上一个周一
        candidate = today - timedelta(days=back)
        return candidate if is_td(candidate) else None

    base = today if now.time() >= cutoff else today - timedelta(days=1)
    return _latest_trading_day_on_or_before(base, is_td)


# ── 缺口检测 ────────────────────────────────────────────────────────


def _gap_item(task_key: str, kind: str, last_d: date, expected: date,
              is_td: Callable[[date], bool]) -> Optional[dict[str, Any]]:
    """构造单条缺口（无缺口返回 None）"""
    name = _task_name(task_key)
    _, freq = TASK_SCHEDULE.get(task_key, ("15:30", "daily"))

    if freq == "weekly_mon":
        return {
            "task_key": task_key,
            "task_name": name,
            "kind": kind,
            "last_date": last_d.isoformat(),
            "expected_date": expected.isoformat(),
            "missing_days": [],
            "missing_count": 1,
            "truncated": False,
            "message": f"{name}最近一次成功采集 {last_d.isoformat()}，"
                       f"应采集日 {expected.isoformat()} 未执行",
            "suggest": ("到「数据中心 → 财务」从 QMT 缓存采集"
                        if task_key == "financial" else f"到「数据中心」触发「{name}」补齐"),
        }

    missing, truncated = _trading_days_between(last_d, expected, is_td)
    if not missing:
        return None

    window = "（最近 60 天内）" if truncated else ""
    if len(missing) == 1:
        span = missing[0]
    else:
        span = f"{missing[0]} ~ {missing[-1]}"
    return {
        "task_key": task_key,
        "task_name": name,
        "kind": kind,
        "last_date": last_d.isoformat(),
        "expected_date": expected.isoformat(),
        "missing_days": missing,
        "missing_count": len(missing),
        "truncated": truncated,
        "message": f"{_kind_label(task_key, kind)}缺 {len(missing)} 个交易日{window}"
                   f"（{span}），最后入库 {last_d.isoformat()}",
        "suggest": ("到「数据中心」导入本机通达信日线" if kind == "kline"
                    else "到「数据中心 → 宏观」采集最新指标" if task_key == "macro"
                    else "到「数据中心 → 研报」核对近 7 天有新研报的股票" if task_key == "report"
                    else "到「数据中心 → 财经日历」更新近期事件及已公布值" if task_key == "calendar"
                    else "到「数据中心 → 催化剂」核对未来已公布排期" if task_key == "catalyst"
                    else f"到「数据中心」触发「{name}」补齐"),
    }


def _kind_label(task_key: str, kind: str) -> str:
    """缺口文案前缀：日K 数据用「日K数据」，其它任务用任务名"""
    if kind == "kline":
        return "日K数据"
    return _task_name(task_key)


def _last_kline_date(query: Callable[..., list[dict[str, Any]]]) -> Optional[date]:
    """日K库内最新交易日（空库返回 None）"""
    rows = query("SELECT MAX(trade_date) AS d FROM trade_stock_daily", ())
    return _as_date(rows[0].get("d")) if rows else None


def _last_task_success(query: Callable[..., list[dict[str, Any]]],
                       task_key: str) -> Optional[date]:
    """任务最近一次成功采集日，排除旧记录中的跳过和失败。"""
    from client.services.task_history_storage import FULL_COLLECTION_SUCCESS_SQL

    rows = query(
        "SELECT MAX(started_at) AS t FROM task_run_history "
        f"WHERE task_key=%s AND {FULL_COLLECTION_SUCCESS_SQL}",
        (task_key,),
    )
    return _as_date(rows[0].get("t")) if rows else None


def detect_data_gaps(now: Optional[datetime] = None,
                     is_td: Optional[Callable[[date], bool]] = None,
                     query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                     ) -> dict[str, Any]:
    """检测采集数据缺口（**只读**，不写任何业务表）

    Args:
        now: 当前时间（可注入，便于测试）；缺省 datetime.now()
        is_td: 交易日判定 (date) -> bool；缺省 trading_calendar.is_trading_day
        query_fn: DB 查询 (sql, params) -> list[dict]；缺省连接池 execute_query

    Returns:
        缺口报告 dict（结构见 spec 46 §2.1）。DB 不可用时返回 has_gap=False +
        error 字段，**不抛异常**（启动自检不允许阻断服务）。
    """
    now = now or datetime.now()
    is_td = is_td or _default_is_trading_day
    query = query_fn or _query

    expected_kline = _expected_date_for("tdx_import", now, is_td)
    report: dict[str, Any] = {
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expected_date": expected_kline.isoformat() if expected_kline else None,
        "has_gap": False,
        "gap_count": 0,
        "gaps": [],
        "message": "数据完整",
    }

    gaps: list[dict[str, Any]] = []
    try:
        # ① 日K：看数据落库新鲜度（用户可能通过回补/其它途径补过，以数据为准）
        if expected_kline is not None:
            last = _last_kline_date(query)
            if last is not None and last < expected_kline:
                item = _gap_item("tdx_import", "kline", last, expected_kline, is_td)
                if item:
                    gaps.append(item)

        # ② 其它采集任务：看 task_run_history 最近一次成功完成
        for key in TASK_SCHEDULE:
            if key == "tdx_import":
                continue
            expected = _expected_date_for(key, now, is_td)
            if expected is None:
                continue
            last = _last_task_success(query, key)
            if last is None:          # 从未采集过 → 不告警
                continue
            if last >= expected:
                continue
            item = _gap_item(key, "task", last, expected, is_td)
            if item:
                gaps.append(item)
    except Exception as e:  # noqa: BLE001 — 自检失败不得阻断启动
        logger.warning("[ALERT] 数据完整性检查失败（不影响启动）: %s", e)
        report["error"] = str(e)
        return report

    report["gaps"] = gaps
    report["gap_count"] = len(gaps)
    report["has_gap"] = bool(gaps)
    if gaps:
        report["message"] = (
            f"检测到 {len(gaps)} 项数据待补充，"
            f"请按各项提示手动补充。"
        )
    return report


# ── 启动期告知 ──────────────────────────────────────────────────────


def emit_gap_report(report: dict[str, Any]) -> None:
    """把缺口报告写到日志 + 启动窗口（供启动自检与测试复用）

    启动自检只写日志和启动窗口，不自动推送飞书；前端仍通过缺口 API 提示用户。
    """
    if report.get("has_gap"):
        logger.warning("[ALERT] %s", report.get("message", "检测到数据缺口"))
        for g in report.get("gaps", []):
            logger.warning("[ALERT] %s | %s | %s",
                           g.get("task_name"), g.get("message"), g.get("suggest"))
        print(f"  [数据补充提醒] {report.get('message', '')}")
        for g in report.get("gaps", [])[:8]:
            print(f"    - {g.get('task_name')}: {g.get('message')}")
        print("    → 到「数据中心」对应分类手动补采")
    else:
        logger.info("[ALERT] 数据完整性检查通过（应采集至 %s）", report.get("expected_date"))
        print(f"  数据完整性检查通过（应采集至 {report.get('expected_date')}）")


def startup_gap_report(now: Optional[datetime] = None) -> dict[str, Any]:
    """启动期数据补充自检：检测 + 告知；**任何异常都不向外抛**

    Returns:
        缺口报告 dict；异常时返回 has_gap=False + error
    """
    try:
        report = detect_data_gaps(now=now)
    except Exception as e:  # noqa: BLE001 — 双保险（detect 内部已兜底）
        logger.warning("[ALERT] 数据补充自检异常（忽略）: %s", e)
        return {"has_gap": False, "gap_count": 0, "gaps": [],
                "error": str(e), "message": "数据补充自检异常"}
    try:
        emit_gap_report(report)
    except Exception as e:  # noqa: BLE001 — 打印/日志失败不影响启动
        logger.warning("[ALERT] 数据补充提醒输出失败（忽略）: %s", e)
    return report


# ── 公开别名（spec 47 数据完整性看板复用同一套日期口径）────────────
# 行为与原私有函数完全一致，仅为跨模块复用提供稳定名字；
# 私有名保留，spec 46 的既有测试与调用方不受影响。
default_is_trading_day = _default_is_trading_day
expected_date_for = _expected_date_for
trading_days_between = _trading_days_between
latest_trading_day_on_or_before = _latest_trading_day_on_or_before
task_name_of = _task_name
