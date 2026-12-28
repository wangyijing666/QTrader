"""系统健康检查（spec 53）— 一屏看清各组件状态

参考项目契约：`GET /health → [{item, value, status}]`（status ∈ OK/WARN/ERROR）。
本模块落同一契约，并补体检结论**写日志**（`[HEALTH]` 前缀）。
启动体检不自动推送告警；手动体检仍可经 spec 50 告警路由推送。

设计要点：
  - **每个探测点独立兜底**：抛异常只影响该项（error + detail），整体不抛；
  - 探测表可注入（`probes`），便于单测覆盖三态而无需真实依赖；
  - 所有依赖**函数内延迟 import**，避免启动期循环依赖；
  - 复用既有能力而不是重造：数据新鲜度用 spec 47 `build_inventory`、
    告警积压用 spec 50 `get_stats`。

用法:
    from client.services.system_health import check_health, startup_health_report
    check_health()["overall"]        # ok | warn | error | unknown
    startup_health_report()          # server.py main() 启动时调用
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

STATUS_RANK = {"ok": 0, "unknown": 1, "warn": 2, "error": 3}
_LABELS = {
    "mysql": "MySQL 连接",
    "qmt": "QMT 共享内存通道",
    "datasource": "数据源",
    "scheduler": "定时调度",
    "data": "采集数据新鲜度",
    "alerts": "告警积压",
    "llm": "LLM 通道",
    "logs": "日志落盘",
    "ws": "行情 WS",
}
# 日志体积达到上限的该比例时给 warn
LOG_WARN_RATIO = 0.8


def _ok(value: Any, detail: Optional[str] = None) -> dict[str, Any]:
    return {"status": "ok", "value": value, "detail": detail}


def _warn(value: Any, detail: Optional[str] = None) -> dict[str, Any]:
    return {"status": "warn", "value": value, "detail": detail}


def _error(value: Any, detail: Optional[str] = None) -> dict[str, Any]:
    return {"status": "error", "value": value, "detail": detail}


def _worst(statuses: list[str]) -> str:
    """最差等级（error > warn > unknown > ok）"""
    if not statuses:
        return "unknown"
    return max(statuses, key=lambda s: STATUS_RANK.get(s, 0))


# ── 内置探测点 ─────────────────────────────────────────────────────


def _probe_mysql() -> dict[str, Any]:
    import time

    from client.services.db_pool import execute_query

    t0 = time.monotonic()
    rows = execute_query("SELECT 1 AS ok")
    ms = (time.monotonic() - t0) * 1000
    if not rows:
        return _error("无返回", "SELECT 1 未返回结果")
    return _ok(f"{ms:.0f}ms", None if ms < 1000 else f"查询偏慢 {ms:.0f}ms")


def _probe_qmt() -> dict[str, Any]:
    import time

    import client.services.qmt_shared_source  # noqa: F401 — 注册数据源
    from client.services.data_source import DataSourceManager, _load_config

    cfg = (_load_config() or {}).get("qmt_shared") or {}
    if cfg.get("enabled", True) is False:
        return _warn("已手动停用", "QMT 数据源已停用；不会发起探测")
    t0 = time.monotonic()
    ok = DataSourceManager().get_active().check_connection()
    ms = (time.monotonic() - t0) * 1000
    if ok:
        return _ok(f"已连接 {ms:.0f}ms")
    return _error("未连接", "QMT 共享服务不可达（确认 QMT 已挂载 qmt_shared_loader.py）")


def _probe_datasource() -> dict[str, Any]:
    import client.services.qmt_shared_source  # noqa: F401 — 注册数据源
    from client.services.data_source import DataSourceManager

    name = DataSourceManager().active
    if not name or "stub" in str(name).lower():
        return _error(str(name), "当前为占位数据源（未注册真实数据源）")
    return _ok(str(name))


def _probe_scheduler() -> dict[str, Any]:
    from client.services.task_scheduler import get_scheduler

    sched = get_scheduler()
    if sched is None or not getattr(sched, "running", False):
        return _error("未启动", "APScheduler 未运行 —— 定时采集/计划监控不会执行")
    jobs = list(getattr(sched, "get_jobs", lambda: [])() or [])
    nxt = min((str(j.next_run_time) for j in jobs if getattr(j, "next_run_time", None)),
              default="-")
    return _ok(f"{len(jobs)} 个任务", f"下次触发: {nxt}")


def _probe_data() -> dict[str, Any]:
    """复用 spec 47 数据完整性看板"""
    from client.services.data_inventory import build_inventory

    inv = build_inventory()
    summary = inv.get("summary") or {}
    stale, warnn = int(summary.get("stale") or 0), int(summary.get("warn") or 0)
    value = f"应采集至 {inv.get('expected_date')}"
    if stale:
        bad = [t["task_key"] for t in inv.get("tasks", []) if t.get("fresh") == "stale"]
        return _error(value, f"{stale} 项停滞: {', '.join(bad)}")
    if warnn:
        lag = [t["task_key"] for t in inv.get("tasks", []) if t.get("fresh") == "warn"]
        return _warn(value, f"{warnn} 项滞后: {', '.join(lag)}")
    return _ok(value, f"{summary.get('fresh', 0)} 项正常")


def _probe_alerts() -> dict[str, Any]:
    """复用 spec 50 告警统计"""
    from client.services.alert_router import get_stats

    st = get_stats()
    counters = st.get("counters") or {}
    # `failed` = 当前积压（重推成功会回补）；`failed_total` = 累计失败次数（审计）
    failed = int(counters.get("failed") or 0)
    failed_total = int(counters.get("failed_total") or 0)
    pending = st.get("pending") or []
    if failed:
        return _error(f"失败 {failed}", f"有 {failed} 条告警投递失败未重推成功"
                                        f"（累计失败 {failed_total} 次）"
                                        + (f"，{len(pending)} 条待重推" if pending else ""))
    if pending:
        return _warn(f"待重推 {len(pending)}", "外部渠道未就绪或投递失败，已入待重推队列")
    return _ok("无积压", f"已处理 {counters.get('sent', 0)} / 抑制 "
                         f"{counters.get('suppressed', 0)} / 累计失败 {failed_total}")


def _probe_llm() -> dict[str, Any]:
    """LLM 就绪探测 —— **纯观察，不触发初始化**

    实测教训：直接调用 `is_agent_ready()` 会 import `client.app.agent` 并**触发 Agently
    初始化**（实测 14.4s），体检接口因此从毫秒级变成十几秒，而且产生了副作用。
    健康探测只应观察现状：模块没加载就报"未加载"，由调用方自己去启动。
    """
    import sys

    mod = sys.modules.get("client.app.agent")
    if mod is None:
        return _warn("未加载", "Agent 模块尚未初始化（体检不会主动触发 LLM 初始化）")
    ready = bool(getattr(mod, "is_agent_ready", lambda: False)())
    if ready:
        return _ok("就绪")
    return _warn("未就绪", "Agent 模块已加载但不可用（可能未配置 API Key）")


def _probe_logs() -> dict[str, Any]:
    from client.app.logging_setup import get_log_path

    try:
        path = get_log_path()
    except Exception:
        # 尚未 setup_logging（如脚本/测试进程）→ 回落到配置里的默认路径
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent.parent
        path = root / "client" / "logs" / "app.log"
    if not path.exists():
        return _warn("尚无日志文件", f"路径 {path}")
    size = path.stat().st_size
    # 上限取自 settings/默认 10MB（轮转由 RotatingFileHandler 负责）
    limit = 10 * 1024 * 1024
    try:
        from client.app.logging_setup import _load_yaml_config

        limit = int((_load_yaml_config() or {}).get("max_bytes", limit))
    except Exception:  # noqa: BLE001 — 取不到配置就用默认上限
        pass
    mb = size / 1024 / 1024
    if size >= limit * LOG_WARN_RATIO:
        return _warn(f"{mb:.1f}MB", f"接近轮转上限 {limit / 1024 / 1024:.0f}MB")
    return _ok(f"{mb:.1f}MB")


def _probe_ws() -> dict[str, Any]:
    from client.services import market_ws

    if getattr(market_ws, "_WS_REGISTERED", False):
        return _ok("已注册")
    return _warn("未注册", "/ws/market 尚未挂载（需在 create_app 后调用 register_ws）")


def _guarded(fn: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    """把探测点包成"永不抛"：异常 → error + detail

    这样每个 `PROBES[...]` 都自带三态语义；`check_health` 里的 try/except 作为第二层保险。
    """
    def _wrapped() -> dict[str, Any]:
        try:
            return fn() or _warn("无返回")
        except Exception as e:  # noqa: BLE001 — 单点故障不影响体检整体
            return _error(type(e).__name__, str(e)[:200])
    return _wrapped


PROBES: dict[str, Callable[[], dict[str, Any]]] = {
    name: _guarded(fn) for name, fn in {
        "mysql": _probe_mysql,
        "qmt": _probe_qmt,
        "datasource": _probe_datasource,
        "scheduler": _probe_scheduler,
        "data": _probe_data,
        "alerts": _probe_alerts,
        "llm": _probe_llm,
        "logs": _probe_logs,
        "ws": _probe_ws,
    }.items()
}


# ── 体检主入口 ─────────────────────────────────────────────────────


def check_health(probes: Optional[dict[str, Callable[[], dict[str, Any]]]] = None,
                 now: Optional[datetime] = None) -> dict[str, Any]:
    """执行体检（逐项兜底，整体不抛）

    Args:
        probes: 自定义探测表（缺省用 PROBES；注入时按注入的键执行）
        now: 可注入当前时间（测试用）

    Returns:
        见 spec 53 §2.1
    """
    table = PROBES if probes is None else probes
    now = now or datetime.now()
    items: list[dict[str, Any]] = []
    for name, fn in table.items():
        base = {"item": name, "label": _LABELS.get(name, name)}
        try:
            res = fn() or {}
            status = str(res.get("status") or "unknown")
            if status not in STATUS_RANK:
                status = "unknown"
            items.append({**base, "status": status,
                          "value": res.get("value"), "detail": res.get("detail")})
        except Exception as e:  # noqa: BLE001 — 单项失败不影响其它项
            logger.warning("[HEALTH] 探测 %s 异常: %s", name, e)
            items.append({**base, "status": "error",
                          "value": f"{type(e).__name__}", "detail": str(e)[:200]})

    summary = {k: 0 for k in ("ok", "warn", "error", "unknown")}
    for it in items:
        summary[it["status"]] = summary.get(it["status"], 0) + 1
    overall = _worst([it["status"] for it in items])

    return {
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "overall": overall,
        "summary": summary,
        "items": items,
    }


def emit_health_report(report: dict[str, Any]) -> None:
    """把体检结论写日志（逐项 + 摘要），error 项额外以 WARNING 强调"""
    items = report.get("items") or []
    logger.info("[HEALTH] 总体=%s (%s)", report.get("overall"),
                " ".join(f"{k}={v}" for k, v in (report.get("summary") or {}).items()))
    for it in items:
        line = f"[HEALTH] {it['item']}({it['label']}): {it['status']} | {it.get('value')}"
        if it.get("detail"):
            line += f" | {it['detail']}"
        if it["status"] == "error":
            logger.error(line)
        elif it["status"] == "warn":
            logger.warning(line)
        else:
            logger.info(line)


def startup_health_report(probes: Optional[dict[str, Callable[[], dict[str, Any]]]] = None
                          ) -> dict[str, Any]:
    """启动期体检：只写日志并返回结果，不推送告警。**永不抛异常**"""
    try:
        report = check_health(probes=probes)
    except Exception as e:  # noqa: BLE001 — 双保险
        logger.warning("[HEALTH] 体检异常（忽略）: %s", e)
        return {"overall": "unknown", "items": [], "summary": {}, "error": str(e)}

    try:
        emit_health_report(report)
    except Exception as e:  # noqa: BLE001
        logger.warning("[HEALTH] 体检日志输出失败（忽略）: %s", e)

    return report


def notify_health_errors(report: dict[str, Any]) -> list[str]:
    """把报告中的 error 项经告警路由推送，返回异常项名称。"""
    bad = [it for it in report.get("items", []) if it.get("status") == "error"]
    if not bad:
        return []

    from client.services.alert_router import AlertLevel, alert

    detail = "\n".join(f"- {it['label']}: {it.get('value')} {it.get('detail') or ''}".strip()
                       for it in bad)
    alert(AlertLevel.CRITICAL, "系统体检异常",
          f"总体={report['overall']}，异常项 {len(bad)}：\n{detail}",
          source="system_health",
          key="health:" + ",".join(sorted(it["item"] for it in bad)))
    return [it["item"] for it in bad]
