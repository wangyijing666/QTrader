"""系统健康检查 API（spec 53）

- GET  /api/local/system/health        组件体检（{item,value,status} 逐项）
- POST /api/local/system/health/notify 立即体检并把 error 项经告警路由推送
"""
import logging

from flask import Blueprint, Response, jsonify

logger = logging.getLogger(__name__)

system_bp = Blueprint("system", __name__)


@system_bp.route("/health", methods=["GET"])
def system_health() -> Response:
    """组件体检 — MySQL/QMT/数据源/调度器/数据新鲜度/告警/LLM/日志/WS"""
    from client.services.system_health import check_health
    return jsonify({"code": 200, "data": check_health()})


@system_bp.route("/health/notify", methods=["POST"])
def system_health_notify() -> Response:
    """体检并把异常项经告警路由推送（无异常时不推送）"""
    from client.services.system_health import notify_health_errors, startup_health_report

    report = startup_health_report()
    bad = notify_health_errors(report)
    logger.info("[system] 手动体检: overall=%s 异常项=%s", report.get("overall"), bad)
    return jsonify({"code": 200, "data": {
        "checked": len(report.get("items", [])),
        "overall": report.get("overall"),
        "notified": bool(bad),
        "error_items": bad,
    }})
