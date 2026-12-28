"""Agent 记忆知识库 API — /api/local/memory/*（spec 43）"""
from typing import Any

from flask import Blueprint, Response, jsonify, request

from client.infra import execution_evidence as observe

memory_bp = Blueprint("memory", __name__, url_prefix="/api/local/memory")


def _result(run: observe.Execution, body: dict[str, Any], status: int = 200) -> Response:
    """沿用原响应结构，通过响应头关联执行证据。"""
    response = jsonify(body)
    response.status_code = status
    response.headers["X-QTrader-Trace-Id"] = run.trace_id
    return response


@memory_bp.errorhandler(observe.EvidenceError)
def _capture_failed(error: observe.EvidenceError) -> tuple[Response, int]:
    """证据失败时返回可确认的业务效果，避免把已提交的写入误报为回滚。"""
    body = {"code": 503, "msg": "记忆操作证据保存失败", "error_code": observe.PERSIST_FAILURE}
    response = jsonify({**body, "effects": error.effects} if error.effects else body)
    if error.trace_id:
        response.headers["X-QTrader-Trace-Id"] = error.trace_id
    return response, 503


@memory_bp.route("", methods=["GET"])
def list_memory() -> Response:
    """知识列表 GET /api/local/memory?kind=&stock_code=&page=1&page_size=20"""
    from client.services.agent_memory import list_knowledge
    try:
        page = int(request.args.get("page", 1))
        page_size = int(request.args.get("page_size", 20))
    except (TypeError, ValueError):
        page, page_size = 1, 20
    data = list_knowledge(kind=request.args.get("kind", ""),
                          stock_code=request.args.get("stock_code", ""),
                          page=page, page_size=page_size)
    return jsonify({"code": 200, "data": data})


@memory_bp.route("", methods=["POST"])
def add_memory() -> Response:
    """新增知识 POST /api/local/memory {kind, content, stock_code?, tags?}"""
    from client.services.agent_memory import save_knowledge_with_vector
    body = request.get_json(silent=True) or {}
    with observe.execution("memory.save") as run:
        try:
            kid = save_knowledge_with_vector(body.get("kind", "summary"), body.get("content", ""),
                                             body.get("stock_code", ""), body.get("tags", ""),
                                             source="manual",
                                             fact_scope=body.get("fact_scope", "") or "")
        except ValueError as e:
            run.finish(status="failed", outcome="failed", error_code="invalid_memory")
            return _result(run, {"code": 400, "msg": str(e)}, 400)
        return _result(run, {"code": 200, "data": {"id": kid}})


@memory_bp.route("/search", methods=["GET"])
def search_memory() -> Response:
    """知识检索 GET /api/local/memory/search?q=&top_k=5&stock_code="""
    from client.services.agent_memory import search_knowledge
    try:
        top_k = int(request.args.get("top_k", 5))
    except (TypeError, ValueError):
        top_k = 5
    with observe.execution("memory.search") as run:
        items = search_knowledge(request.args.get("q", ""), top_k=top_k,
                                 stock_code=request.args.get("stock_code", ""))
        run.finish(outcome="completed" if items else "no_data")
        return _result(run, {"code": 200, "data": {"items": items}})


@memory_bp.route("/<int:knowledge_id>", methods=["DELETE"])
def delete_memory(knowledge_id: int) -> Response:
    """删除知识 DELETE /api/local/memory/<id>（spec 43 §3.6）"""
    from client.services.agent_memory import delete_knowledge

    with observe.execution("memory.delete") as run:
        if not delete_knowledge(knowledge_id):
            run.finish(outcome="no_data")
            return _result(run, {"code": 404, "msg": "知识不存在"}, 404)
        return _result(run, {"code": 200, "data": {"id": knowledge_id}})


@memory_bp.route("/stats", methods=["GET"])
def memory_stats() -> Response:
    """归档统计 GET /api/local/memory/stats?hours=24（spec 136）"""
    from client.services.agent_memory import archive_stats
    try:
        hours = int(request.args.get("hours", 24))
    except (TypeError, ValueError):
        hours = 24
    return jsonify({"code": 200, "data": archive_stats(hours)})


@memory_bp.route("/<int:knowledge_id>/restore", methods=["POST"])
def restore_memory(knowledge_id: int) -> Response:
    """恢复回收站中的知识 POST /api/local/memory/<id>/restore（spec 135）"""
    from client.services.agent_memory import restore_knowledge

    with observe.execution("memory.restore") as run:
        if not restore_knowledge(knowledge_id):
            run.finish(outcome="no_data")
            return _result(run, {"code": 404, "msg": "可恢复的知识不存在"}, 404)
        return _result(run, {"code": 200, "data": {"id": knowledge_id}})


@memory_bp.route("/archive", methods=["POST"])
def run_archive() -> Response:
    """手动触发归档判官 POST /api/local/memory/archive?limit=1（spec 43 §3.6）"""
    from client.services.agent_memory import (
        archive_sessions,
        embed_pending_knowledge,
        purge_expired_knowledge,
    )
    try:
        limit = int(request.args.get("limit", 1))
    except (TypeError, ValueError):
        limit = 1
    limit = max(1, min(10, limit))
    with observe.execution("memory.archive.manual") as run:
        archived = archive_sessions(limit=limit)
        embedded = embed_pending_knowledge() if archived else 0
        purged = purge_expired_knowledge()
        counts = {"archived": archived, "embedded": embedded, "purged": purged}
        observe.record("memory.archive.completed", data=counts)
        return _result(run, {"code": 200, "data": counts})
