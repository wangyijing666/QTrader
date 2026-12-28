"""
交易计划 API — /api/local/plans/*
"""
from datetime import datetime, timedelta

from flask import Blueprint, request, jsonify, Response
from typing import Any, Dict, List, Optional, Tuple

from client.services.trade_plan import PlanAccountBusy, PlanAccountCheckUnavailable, using_plan_account

plans_bp = Blueprint("plans", __name__, url_prefix="/api/local/plans")


@plans_bp.route("", methods=["GET"])
def get_plans() -> Response | tuple[Response, int]:
    """查询交易计划 GET /api/local/plans?plan_date=YYYY-MM-DD&status=&limit=50

    缺省返回当前生效且未到期的计划；plan_date 按生成日期过滤；
    status 支持 active/executed/cancelled/expired/all。
    """
    from client.app.account_api import account_source_revision
    from client.services.trade_plan import query_plans
    from client.services.market_env import get_market_env
    plan_date = request.args.get("plan_date") or None
    status = request.args.get("status") or None
    if status is not None and status not in ("active", "executed", "cancelled", "expired", "all"):
        return jsonify({"code": 400,
                        "msg": "status 必须为 active/executed/cancelled/expired/all"}), 400
    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    revision = account_source_revision()
    if revision is None:
        raise PlanAccountCheckUnavailable("账户数据源未就绪，请重新应用数据源设置后再读取计划。")
    rows = query_plans(plan_date=plan_date, limit=limit, status=status)
    env = get_market_env()
    if revision != account_source_revision():
        raise PlanAccountCheckUnavailable("账户数据源已切换或正在更新，请重新刷新计划。")
    response = jsonify({"code": 200, "data": {"plans": rows, "market_env": env},
                        "account_revision": revision})
    response.cache_control.no_store = True
    return response


@plans_bp.route("/<code>/status", methods=["POST"])
@using_plan_account()
def set_plan_status_endpoint(code: str) -> Response | tuple[Response, int]:
    """流转计划状态 POST /api/local/plans/<stock_code>/status

    需携带页面所见 plan_version_id；仅历史空版本可配合 plan_id 使用。
    仅 active 可流转，无生效计划返回 404，凭据缺失或已被替换返回 409。
    """
    from client.services.trade_plan import PlanVersionConflict, set_plan_status
    stock_code = (code or "").strip()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("status"), str):
        return jsonify({"code": 400, "msg": "请提供交易计划状态。"}), 400
    status = body["status"].strip()
    if status not in ("executed", "cancelled"):
        return jsonify({"code": 400, "msg": "status 必须为 executed 或 cancelled。"}), 400
    try:
        if "plan_version_id" not in body:
            raise PlanVersionConflict("缺少交易计划版本，请刷新后重新选择。")
        ok = set_plan_status(stock_code, status, plan_version_id=body["plan_version_id"],
                             plan_id=body.get("plan_id"))
    except PlanVersionConflict as e:
        return jsonify({"code": 409, "msg": str(e),
                        "data": {"reason_code": "plan_version_conflict"}}), 409
    except ValueError as e:
        return jsonify({"code": 400, "msg": str(e)}), 400
    if not ok:
        return jsonify({"code": 404,
                        "msg": f"{stock_code} 无生效中的交易计划"}), 404
    return jsonify({"code": 200,
                    "data": {"stock_code": stock_code, "status": status}})


@plans_bp.errorhandler(PlanAccountBusy)
@plans_bp.errorhandler(PlanAccountCheckUnavailable)
def _plan_account_error(error: Exception) -> tuple[Response, int]:
    """账户正切换或无法核实时，不能把旧提醒作为新账户记录返回。"""
    status = 409 if isinstance(error, PlanAccountBusy) else 503
    response = jsonify({"code": status, "msg": str(error), "data": None})
    response.cache_control.no_store = True
    return response, status


def _alert_bounds() -> tuple[str, tuple[datetime, datetime, int]]:
    """列表和已读共用北京时间当日范围，并隔离切换前已记录的提醒。"""
    from client.app.settings_api import _load_config
    from client.services.trade_plan import plan_now

    start = plan_now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    day = start.date().isoformat()
    try:
        source = _load_config().get("data_source", {})
        if "plan_alert_boundary" not in source:
            return day, (start, end, 0)
        boundary = source["plan_alert_boundary"]
        switched = datetime.strptime(boundary["at"], "%Y-%m-%dT%H:%M:%S")
        last_id = boundary["last_id"]
        if type(last_id) is not int or last_id < 0:
            raise ValueError("提醒记录序号无效")
        return day, (max(start, switched), end, last_id)
    except Exception as exc:
        raise PlanAccountCheckUnavailable("无法核实当前账户的提醒范围，请检查数据源设置。") from exc


@plans_bp.route("/alerts", methods=["GET"])
@using_plan_account()
def get_plan_alerts() -> Response | tuple[Response, int]:
    """当日提醒默认倒序。仅未读时先筛选再按时间正序，已读后重取下一批。"""
    from client.app.account_api import account_source_revision
    from client.services.db_pool import execute_query
    from client.services.plan_monitor import ensure_alert_schema
    try:
        limit = min(max(int(request.args.get("limit", 20)), 1), 100)
    except (TypeError, ValueError):
        limit = 20
    status = request.args.get("status", "")
    if status not in ("", "fired"):
        return jsonify({"code": 400, "msg": "提醒状态只能为 fired 或留空。"}), 400
    unread = status == "fired"
    revision = account_source_revision()
    if revision is None:
        raise PlanAccountCheckUnavailable("账户数据源未就绪，请重新应用数据源设置后再读取提醒。")
    day, bounds = _alert_bounds()
    ensure_alert_schema()
    order = (" AND status='fired' ORDER BY fired_at ASC, id ASC" if unread
             else " ORDER BY fired_at DESC, id DESC")
    rows = execute_query(
        "SELECT id, alert_id, stock_code, stock_name, trigger_type, trigger_text,"
        " trigger_price, last_price, plan_action, fired_at, status,"
        " plan_version_id, condition_id, quote_evidence"
        " FROM plan_alert_log WHERE fired_at >= %s AND fired_at < %s AND id > %s"
        f"{order} LIMIT %s", (*bounds, limit + 1 if unread else limit))
    data: dict[str, Any] = {"alerts": rows}
    if unread:
        data = {"alert_date": day, "has_more": len(rows) > limit, "alerts": [
            {**row, "fired_at": row["fired_at"].isoformat(timespec="seconds")} for row in rows[:limit]
        ]}
    if revision != account_source_revision():
        raise PlanAccountCheckUnavailable("账户数据源已切换或正在更新，请重新刷新提醒。")
    response = jsonify({"code": 200, "data": data, "account_revision": revision})
    response.cache_control.no_store = True
    return response


@plans_bp.route("/alerts/<alert_id>", methods=["POST"])
@using_plan_account()
def ack_plan_alert(alert_id: str) -> tuple[Response, int]:
    """标记告警已读 POST /api/local/plans/alerts/<alert_id>（29-SPEC 补弹闭环）

    前端「知道了」时调用：status fired → acked，刷新/补弹不再重复显示。
    """
    from client.services.db_pool import get_connection
    if not alert_id:
        return jsonify({"code": 400, "error": "alert_id 必填"}), 400
    day, bounds = _alert_bounds()
    where = "alert_id=%s AND fired_at >= %s AND fired_at < %s AND id > %s"
    params = (alert_id, *bounds)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE plan_alert_log SET status='acked' WHERE {where} AND status='fired'", params)
            if cur.rowcount == 0:
                # 重复确认仍算成功，仅核对当前范围内同一条已读记录。
                cur.execute(f"SELECT 1 FROM plan_alert_log WHERE {where} AND status='acked' LIMIT 1", params)
            updated = cur.rowcount > 0
        conn.commit()
    finally:
        conn.close()
    if not updated:
        return jsonify({"code": 404, "error": "提醒不存在或已不在当前账户的当日范围。",
                        "data": {"reason_code": "alert_out_of_scope", "alert_date": day}}), 404
    return jsonify({"code": 200, "message": "已标记已读"})


@plans_bp.route("/monitor/stats", methods=["GET"])
def get_plan_monitor_stats() -> Response:
    """交易计划监控统计 GET /api/local/plans/monitor/stats（已监控/跳过/最近触发/错误）"""
    from client.services.plan_monitor import get_monitor
    m = get_monitor()
    return jsonify({"code": 200, "data": m.stats()})


@plans_bp.route("/monitor/tick", methods=["POST"])
def tick_plan_monitor() -> Response:
    """手动触发一轮监控检查 POST /api/local/plans/monitor/tick（29-SPEC）

    沿用交易时段和有效行情的限制；返回本轮触发的告警列表与统计。
    """
    from client.services.plan_monitor import get_monitor
    fired = get_monitor().check(force_trading=True)
    return jsonify({"code": 200,
                    "data": {"fired": fired, "stats": get_monitor().stats()}})


@plans_bp.route("/stock-plan", methods=["GET"])
def get_stock_plan() -> Response:
    """读取单只股票的交易计划.md内容 GET /api/local/plans/stock-plan?code=600519.SH"""
    from client.tools.stock_file_tools import _resolve_stock_dir
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    stock_dir = _resolve_stock_dir(code)
    if not stock_dir:
        return jsonify({"code": 200, "data": {"exists": False, "content": ""}})
    plan_file = stock_dir / "交易计划.md"
    if not plan_file.exists():
        return jsonify({"code": 200, "data": {"exists": False, "content": ""}})
    content = plan_file.read_text(encoding="utf-8")
    return jsonify({"code": 200, "data": {"exists": True, "content": content,
                                         "path": str(plan_file)}})


@plans_bp.route("/stock-plan/delete", methods=["POST"])
def delete_stock_plan() -> Response:
    """删除单只股票的交易计划.md文件 POST /api/local/plans/stock-plan/delete
    Body: {"code": "600519.SH"}
    """
    from client.tools.stock_file_tools import _resolve_stock_dir
    body = request.get_json(silent=True) or {}
    code = (body.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    stock_dir = _resolve_stock_dir(code)
    if not stock_dir:
        return jsonify({"code": 200, "data": {"deleted": False, "msg": "个股目录不存在"}})
    plan_file = stock_dir / "交易计划.md"
    if not plan_file.exists():
        return jsonify({"code": 200, "data": {"deleted": False, "msg": "交易计划文件不存在"}})
    plan_file.unlink()
    return jsonify({"code": 200, "data": {"deleted": True, "msg": "已删除交易计划"}})


@plans_bp.route("/generate", methods=["POST"])
def generate_plans() -> Response:
    """退役的无确认生成入口（spec 23 D6）。

    交易计划必须走 TriggerFlow 的预览与三态确认门；保留该路径仅用于明确
    告知旧调用方迁移，不再直接落库。
    """
    return jsonify({
        "code": 410,
        "msg": "该入口已退役：交易计划必须走 TriggerFlow 预览与人工确认",
        "data": {"flow_endpoint": "/api/agent/trade-plan/flow"},
    }), 410
