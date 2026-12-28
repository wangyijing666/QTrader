"""通知中心 API — /api/local/notifications/*（站内铃铛）"""
from flask import Blueprint, Response, jsonify, request

notifications_bp = Blueprint("notifications", __name__,
                             url_prefix="/api/local/notifications")


@notifications_bp.route("", methods=["GET"])
def list_notifications() -> Response:
    """通知列表 GET /api/local/notifications?limit=20&unread=1"""
    from client.services.notification import list_notifications as _list
    try:
        limit = int(request.args.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    unread = request.args.get("unread") in ("1", "true", "yes")
    return jsonify({"code": 200,
                    "data": {"notifications": _list(limit=limit, unread_only=unread)}})


@notifications_bp.route("/unread-count", methods=["GET"])
def unread_count() -> Response:
    """未读数 GET /api/local/notifications/unread-count"""
    from client.services.notification import unread_count as _c
    return jsonify({"code": 200, "data": {"count": _c()}})


@notifications_bp.route("/<int:notif_id>/read", methods=["POST"])
def mark_read(notif_id: int) -> Response:
    """标记单条已读 POST /api/local/notifications/<id>/read"""
    from client.services.notification import mark_read as _m
    ok = _m(notif_id)
    return (jsonify({"code": 200, "data": {"id": notif_id}}) if ok
            else (jsonify({"code": 404, "msg": "通知不存在"}), 404))


@notifications_bp.route("/read-all", methods=["POST"])
def mark_all_read() -> Response:
    """全部已读 POST /api/local/notifications/read-all"""
    from client.services.notification import mark_all_read as _m
    return jsonify({"code": 200, "data": {"updated": _m()}})
