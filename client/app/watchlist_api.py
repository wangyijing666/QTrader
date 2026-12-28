"""自选股 API — /api/local/watchlist

自选股从浏览器 localStorage 迁移到 MySQL `trade_watchlist`（跨地址/跨浏览器
共享、不再随"换端口访问"而丢）。接口极简：查/增/删/批量导入（迁移用），
全部返回最新全量 codes 供前端直接替换本地状态。
"""
from flask import Blueprint, Response, jsonify, request

watchlist_bp = Blueprint("watchlist", __name__)


def _clean(code: object) -> str:
    """代码清洗：去空白 + 统一大写 + 截断（不强制后缀格式，与旧前端行为一致）"""
    return str(code or "").strip().upper()[:20]


def _all_codes() -> list[str]:
    from client.services.local_db import get_db
    rows = get_db("live").execute(
        "SELECT stock_code FROM trade_watchlist ORDER BY id")
    return [r["stock_code"] for r in rows]


@watchlist_bp.route("/api/local/watchlist", methods=["GET"])
def list_codes() -> Response:
    """自选股列表 GET /api/local/watchlist → {codes: [...]}（按加入顺序）"""
    return jsonify({"code": 200, "data": {"codes": _all_codes()}})


@watchlist_bp.route("/api/local/watchlist", methods=["POST"])
def add_code() -> Response:
    """加入自选 POST /api/local/watchlist {stock_code}（重复加入幂等）"""
    from client.services.local_db import get_db
    body = request.get_json(silent=True) or {}
    code = _clean(body.get("stock_code", ""))
    if not code:
        return jsonify({"code": 400, "msg": "stock_code 不能为空"}), 400
    get_db("live").execute_insert(
        "INSERT IGNORE INTO trade_watchlist (stock_code) VALUES (%s)", (code,))
    return jsonify({"code": 200, "data": {"codes": _all_codes()}})


@watchlist_bp.route("/api/local/watchlist/import", methods=["POST"])
def import_codes() -> Response:
    """批量合并导入 POST /api/local/watchlist/import {codes: [...]}

    浏览器 localStorage 一次性迁移用：去重合并，幂等可重放。
    """
    from client.services.local_db import get_db
    body = request.get_json(silent=True) or {}
    items = [c for c in (_clean(x) for x in (body.get("codes") or [])) if c]
    if items:
        get_db("live").execute_many(
            "INSERT IGNORE INTO trade_watchlist (stock_code) VALUES (%s)",
            [(c,) for c in items])
    return jsonify({"code": 200, "data": {"codes": _all_codes()}})


@watchlist_bp.route("/api/local/watchlist", methods=["DELETE"])
def remove_code() -> Response:
    """移除自选 DELETE /api/local/watchlist?stock_code=XXX（不存在时幂等成功）"""
    from client.services.local_db import get_db
    code = _clean(request.args.get("stock_code", ""))
    if code:
        get_db("live").execute_update(
            "DELETE FROM trade_watchlist WHERE stock_code=%s", (code,))
    return jsonify({"code": 200, "data": {"codes": _all_codes()}})
