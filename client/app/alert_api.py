"""分级告警 API（spec 50）

- GET  /api/local/alerts/stats   各级别计数 + INFO 缓冲 + 指纹摘要
- GET  /api/local/alerts/recent  最近告警（倒序）
- POST /api/local/alerts/flush   立即聚合推送 INFO 缓冲
"""
import logging

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

alert_bp = Blueprint("alerts", __name__)


@alert_bp.route("/alerts/stats", methods=["GET"])
def alerts_stats() -> Response:
    """告警统计（发送/抑制/失败计数 + 各级别 + INFO 缓冲长度）"""
    from client.services.alert_router import get_stats
    return jsonify({"code": 200, "data": get_stats()})


@alert_bp.route("/alerts/recent", methods=["GET"])
def alerts_recent() -> Response:
    """最近告警（倒序）GET /api/local/alerts/recent?limit=50"""
    from client.services.alert_router import recent
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    return jsonify({"code": 200, "data": {"alerts": recent(limit=limit)}})


@alert_bp.route("/alerts/flush", methods=["POST"])
def alerts_flush() -> Response:
    """立即把 INFO 缓冲聚合成一条推送（无内容时不推）"""
    from client.services.alert_router import flush_info
    result = flush_info()
    logger.info("[alert] 手动 flush INFO: %s", result)
    return jsonify({"code": 200, "data": result})


@alert_bp.route("/alerts/retry", methods=["POST"])
def alerts_retry() -> Response:
    """重推此前外部渠道投递失败的告警（启动早期通道未就绪的情形）"""
    from client.services.alert_router import retry_pending
    result = retry_pending()
    logger.info("[alert] 手动重推待发告警: %s", result)
    return jsonify({"code": 200, "data": result})
