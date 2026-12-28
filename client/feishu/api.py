"""飞书旧客户端的停用回执。"""
from flask import Blueprint, Response, jsonify

from . import RETIRED_REASON

feishu_bp = Blueprint("feishu", __name__, url_prefix="/api/local/feishu")


@feishu_bp.get("/status")
def get_status() -> Response:
    """报告渠道已弃用。查询不读取凭据、订阅或 SDK。"""
    return jsonify(code=200, data={"status": "retired", "started": False}, message=RETIRED_REASON)


@feishu_bp.post("/start")
@feishu_bp.post("/stop")
@feishu_bp.get("/notify")
@feishu_bp.post("/notify/<chat_id>")
def retired(chat_id: str | None = None) -> tuple[Response, int]:
    """旧管理操作返回 HTTP 410，保留已有订阅数据。"""
    return jsonify(code=410, message=RETIRED_REASON), 410
