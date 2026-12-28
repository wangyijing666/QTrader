"""新闻事件抽取与情绪聚合 API（spec 56）

- GET /api/local/news/sentiment?code=&days=  个股情绪聚合（无 code → 400）
- GET /api/local/news/events?code=&days=     个股事件列表
- GET /api/local/news/ranking?days=&top_n=   情绪榜单（多/空两侧）

与既有 GET /api/local/market/news（新闻列表）不冲突：本组是聚合/结构化视角。
"""
import logging

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

news_event_bp = Blueprint("news_event", __name__)


def _days(default: int = 7) -> int:
    try:
        return max(int(request.args.get("days", default)), 1)
    except ValueError:
        return default


@news_event_bp.route("/sentiment", methods=["GET"])
def news_sentiment() -> Response:
    """个股情绪聚合（含事件计数、LLM 覆盖率、判定依据）"""
    from client.services.news_events import stock_sentiment

    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "error": "code 必填（如需榜单请用 /ranking）"}), 400
    return jsonify({"code": 200, "data": stock_sentiment(code, days=_days())})


@news_event_bp.route("/events", methods=["GET"])
def news_events() -> Response:
    """个股结构化事件（规则抽取，evidence 可核对）"""
    from client.services.news_events import stock_events

    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "error": "code 必填"}), 400
    return jsonify({"code": 200, "data": stock_events(code, days=_days())})


@news_event_bp.route("/ranking", methods=["GET"])
def news_ranking() -> Response:
    """情绪榜单（多/空两侧，带 min_news 门槛）"""
    from client.services.news_events import sentiment_ranking

    try:
        top_n = int(request.args.get("top_n", 10))
    except ValueError:
        top_n = 10
    try:
        min_news = int(request.args.get("min_news", 3))
    except ValueError:
        min_news = 3
    return jsonify({"code": 200,
                    "data": sentiment_ranking(days=_days(), top_n=top_n, min_news=min_news)})
