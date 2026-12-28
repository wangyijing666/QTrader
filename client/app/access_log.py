"""
请求访问日志与异常兜底（25-日志系统SPEC 阶段二）

Flask 请求级访问日志（[API] 标签）+ 全局 errorhandler（未处理异常落盘堆栈）+
daemon 线程异常兜底（threading.excepthook）。
契约见 spec/planned (待实现)/25-日志系统SPEC.md §2.3
"""
import logging
import sys
import threading
import time
import traceback

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException

logger = logging.getLogger(__name__)

# ── API 耗时统计（进程内轻量监控，spec 27 §6 后续项） ──
# after_request 累计各端点 count/total/max/slow，GET /api/local/logs/perf 读取；
# 内存态（重启清零），为定位慢接口提供定量依据，不落盘避免 IO 放大。
_PERF_LOCK = threading.Lock()
_PERF: dict[str, dict] = {}
_SLOW_THRESHOLD_MS = 1000.0
_MAX_PERF_PATHS = 200


def record_perf(path: str, ms: float) -> None:
    """累计单次请求耗时（线程安全；超路径数上限时淘汰最早条目）"""
    if ms < 0:
        return
    with _PERF_LOCK:
        st = _PERF.get(path)
        if st is None:
            if len(_PERF) >= _MAX_PERF_PATHS:
                _PERF.pop(next(iter(_PERF)))
            st = {"count": 0, "total": 0.0, "max": 0.0, "slow": 0}
            _PERF[path] = st
        st["count"] += 1
        st["total"] += ms
        if ms > st["max"]:
            st["max"] = ms
        if ms >= _SLOW_THRESHOLD_MS:
            st["slow"] += 1


def perf_summary() -> list[dict]:
    """各端点耗时汇总（按平均耗时降序）：path/count/avg_ms/max_ms/slow_count"""
    with _PERF_LOCK:
        items = []
        for path, st in _PERF.items():
            items.append({
                "path": path,
                "count": st["count"],
                "avg_ms": round(st["total"] / st["count"], 1) if st["count"] else 0.0,
                "max_ms": round(st["max"], 1),
                "slow_count": st["slow"],
            })
        items.sort(key=lambda x: -x["avg_ms"])
        return items


def reset_perf() -> None:
    """清空耗时统计（运维用）"""
    with _PERF_LOCK:
        _PERF.clear()


def register_access_log(app: Flask) -> None:
    """注册访问日志中间件：before_request 记录起点，after_request 输出 [API]；
    errorhandler(Exception) 捕获未处理异常记录堆栈并返回统一 500；
    HTTPException 保持原响应。同时设置 threading.excepthook 兜底 daemon 线程裸崩。"""

    @app.before_request
    def _log_start() -> Response:
        g._req_start = time.perf_counter()

    @app.after_request
    def _log_access(response) -> Response:
        # 跳过静态资源和日志查询 API（防止前端轮询产生自指循环）
        path = request.path
        if path.startswith("/assets/") or path.endswith((".js", ".css", ".png", ".jpg", ".ico", ".svg")):
            return response
        if path == "/api/local/logs":
            return response
        start = getattr(g, "_req_start", None)
        ms = (time.perf_counter() - start) * 1000 if start else 0
        logger.info("[接口] %s %s %d %.1fms", request.method, path, response.status_code, ms)
        record_perf(path, ms)
        return response

    @app.errorhandler(Exception)
    def _log_exception(e) -> Response:
        if isinstance(e, HTTPException):
            return e
        logger.exception("[接口] %s %s -> 500", request.method, request.path)
        return jsonify({"code": 500, "msg": "服务器内部错误"}), 500

    # daemon 线程异常兜底
    _install_thread_excepthook()

    # 压制 werkzeug 默认访问日志（我们用自己的 [API] 格式，避免双行）
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def _install_thread_excepthook() -> None:
    """设置进程级 threading.excepthook，兜底 daemon 线程裸崩时日志落盘"""
    _original_hook = sys.excepthook

    def _thread_excepthook(args) -> Response:
        thread_name = args.thread.name if args.thread else "unknown"
        logger.error("[线程] %s: %s\n%s",
                     thread_name, args.exc_value,
                     "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
        # 保留原有行为（如未设置则写 stderr）
        _original_hook(args)

    threading.excepthook = _thread_excepthook
