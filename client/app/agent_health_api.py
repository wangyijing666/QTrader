"""Agent 依赖健康检查（spec 39 P3）。"""
from __future__ import annotations

from flask import Blueprint, Response, jsonify

agent_health_bp = Blueprint("agent_health", __name__, url_prefix="/api/local/agent")


def _probe_llm() -> dict:
    from client.services.llm_client import _model_config
    from client.services.resilience import get_llm_breaker

    cfg = _model_config()
    configured = bool(cfg.get("api_key") and cfg.get("base_url") and cfg.get("model_name"))
    breaker = get_llm_breaker().snapshot()
    state = str(breaker.get("state") or "CLOSED")
    if not configured:
        status = "error"
    elif state == "OPEN":
        status = "degraded"
    else:
        status = "ok"
    return {"status": status, "configured": configured,
            "model": cfg.get("model_name", ""), "breaker": breaker}


def _probe_qmt() -> dict:
    try:
        from client.services.data_source import DataSourceManager
        source = DataSourceManager().get_active()
        connected = bool(source and source.check_connection())
        return {"status": "ok" if connected else "error", "connected": connected,
                "source": type(source).__name__ if source else ""}
    except Exception as e:  # noqa: BLE001 — 健康检查如实报错
        return {"status": "error", "connected": False, "error": str(e)}


def _probe_mysql() -> dict:
    try:
        from client.services.db_pool import get_connection
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            conn.close()
        return {"status": "ok", "connected": True}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "connected": False, "error": str(e)}


@agent_health_bp.route("/health", methods=["GET"])
def agent_health() -> Response:
    """GET /api/local/agent/health — LLM / QMT / MySQL 依赖健康。"""
    probes = {"llm": _probe_llm(), "qmt": _probe_qmt(), "mysql": _probe_mysql()}
    if any(p.get("status") == "error" for p in probes.values()):
        overall = "error"
    elif any(p.get("status") == "degraded" for p in probes.values()):
        overall = "degraded"
    else:
        overall = "ok"
    return jsonify({"code": 200, "status": overall, "data": {"probes": probes}})
