"""盘前晨报 API（spec 112，保留 spec 54 的旧查询）

- GET  /api/local/brief/report?trade_date=YYYY-MM-DD  盘前观察或历史行情回算
- GET  /api/local/brief/report/dates                 可选择的报表交易日
- POST /api/local/brief/push                          飞书晨报推送已弃用（HTTP 410）
- GET  /api/local/brief/today 与 /dates               旧行情截止日查询
"""
from datetime import date, datetime
import logging

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

brief_bp = Blueprint("brief", __name__)


@brief_bp.route("/report", methods=["GET"])
def brief_report() -> Response:
    """读取盘前观察或明确日期的历史行情回算。"""
    from client.services.report_brief import build_report_brief

    selected = request.args.get("trade_date")
    try:
        day = date.fromisoformat(selected) if selected is not None else None
        if day is not None and str(day) != selected:
            raise ValueError("日期格式不正确")
    except ValueError:
        return jsonify({"code": 400, "msg": "报表日期应为 YYYY-MM-DD"})
    try:
        return jsonify({"code": 200, "data": build_report_brief(day)})
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)})


@brief_bp.route("/report/dates", methods=["GET"])
def brief_report_dates() -> Response:
    """返回可信日历覆盖的近日报表交易日。"""
    from client.services.report_dates import BEIJING
    from client.services.trading_calendar import get_calendar

    today = datetime.now(BEIJING).date()
    try:
        days = get_calendar().verified_days().days
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)})
    history = [str(day) for day in reversed(days) if day < today][:30]
    trading = today in days if days and days[0] <= today <= days[-1] else None
    return jsonify({"code": 200, "data": {"today": str(today), "trading": trading, "dates": history}})


@brief_bp.route("/today", methods=["GET"])
def brief_today() -> Response:
    """按行情截止日读取旧接口的公开市场概览、行业强度和研究候选。"""
    from client.services.morning_brief import build_brief

    day = (request.args.get("date") or "").strip() or None
    data = build_brief(day)
    if "error" in data:
        logger.info("[brief] 晨报未生成: %s", data["error"])
    return jsonify({"code": 200, "data": data})


@brief_bp.route("/dates", methods=["GET"])
def brief_dates() -> Response:
    """库内最近交易日（倒序）—— 晨报页面日期选择器（spec 54 §2.5）"""
    from client.services.morning_brief import recent_trade_dates

    try:
        limit = int(request.args.get("limit", 30))
    except ValueError:
        limit = 30
    return jsonify({"code": 200, "data": {"dates": recent_trade_dates(limit)}})


@brief_bp.route("/push", methods=["POST"])
def brief_push() -> tuple[Response, int]:
    """旧晨报推送请求仅返回渠道弃用说明。"""
    from client.feishu import RETIRED_REASON
    return jsonify(code=410, msg=RETIRED_REASON), 410
