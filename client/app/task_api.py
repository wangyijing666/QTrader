"""定时任务中心 API — 任务清单查询 + 手动触发/中断 + 进度日志 + 执行历史

对应 spec/implemented (已实现)/17-定时任务中心SPEC.md §2.2：
- GET  /api/local/tasks               全部定时任务清单（含实时状态与最近日志）
- GET  /api/local/tasks/history       任务执行历史（含开始/结束时间与状态）
- POST /api/local/tasks/<key>/trigger 手动触发某任务（后台执行，立即返回）
- POST /api/local/tasks/<key>/stop    请求停止正在运行的任务

数据补充告警（spec 46）：
- GET  /api/local/tasks/gaps          数据缺口自检报告（启动告知 + 前端弹窗）
"""
import logging

from flask import Blueprint, Response, jsonify, request

from client.services.sector_rotation_jobs import ROTATION_BACKFILL, ROTATION_DAILY
from client.services.task_registry import FACTOR_RESEARCH, INDUSTRY_REPLAY, get_task, list_tasks, stop_task, trigger_task

logger = logging.getLogger(__name__)

task_bp = Blueprint("task", __name__)


@task_bp.route("/tasks", methods=["GET"])
def tasks_list() -> Response:
    """全部定时任务清单（含实时状态与最近日志）"""
    return jsonify({"code": 200, "data": {"tasks": list_tasks()}})


@task_bp.get("/tasks/<key>")
def task_status(key: str) -> Response | tuple[Response, int]:
    """读取指定任务的实时状态与当前进度。"""
    task = get_task(key)
    if task is None:
        return jsonify({"code": 404, "msg": f"未知任务: {key}"}), 404
    return jsonify({"code": 200, "data": task})


@task_bp.route("/tasks/history", methods=["GET"])
def tasks_history() -> Response:
    """任务执行历史（按 id 倒序，可按任务过滤）GET /api/local/tasks/history?key=tdx_import&limit=50"""
    from client.services.task_history_storage import query_history
    key = request.args.get("key") or None
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    include_retired = str(request.args.get("include_retired", "")).lower() in ("1", "true", "yes")
    rows = query_history(task_key=key, limit=limit, include_retired=include_retired)
    return jsonify({"code": 200, "data": {"history": rows}})


@task_bp.route("/tasks/gaps", methods=["GET"])
def tasks_gaps() -> Response:
    """数据缺口自检报告（spec 46）— 软件重启后告知用户手动补充采集数据

    只读检测：日K 看库内最新交易日，其它任务看 task_run_history 最近一次成功采集。
    DB 不可用时返回 has_gap=false + error，不影响页面。
    """
    from client.services.data_gap_alert import detect_data_gaps
    return jsonify({"code": 200, "data": detect_data_gaps()})


@task_bp.route("/tasks/inventory", methods=["GET"])
def tasks_inventory() -> Response:
    """数据完整性看板（spec 47）— 7 张采集表的清单与新鲜度矩阵

    元数据驱动：每表给出行数（information_schema 估算）、覆盖标的数、数据日期区间、
    最近成功采集时间与 fresh/warn/stale/idle/unknown 判定。只读，单表失败不影响整体。
    """
    from client.services.data_inventory import build_inventory
    return jsonify({"code": 200, "data": build_inventory()})


@task_bp.get("/tasks/collection-status")
def tasks_collection_status() -> Response | tuple[Response, int]:
    """读取数据中心各项采集的实时状态与最近一次已结束的尝试。"""
    from client.services.data_inventory import read_collection_status

    try:
        return jsonify({"code": 200, "data": {"tasks": read_collection_status()}})
    except Exception:
        logger.exception("读取采集状态失败")
        return jsonify({"code": 503, "msg": "无法读取采集状态，请稍后刷新"}), 503


@task_bp.route("/tasks/<key>/trigger", methods=["POST"])
def tasks_trigger(key: str) -> Response:
    """手动触发指定任务（未知 key 404；同 key 运行中返回 triggered=false）

    日线用 gap_month 补齐指定月或用 target_date 导入指定交易日，盘后分钟用 start_date 指定交易日。
    """
    if get_task(key) is None:
        return jsonify({"code": 404, "msg": f"未知任务: {key}"}), 404
    body = request.get_json(silent=True)
    if key == "news" and body is None and request.get_data().strip():
        return jsonify({"code": 400, "msg": "新闻补采参数必须是有效的 JSON 对象"}), 400
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "任务参数必须是 JSON 对象"}), 400
    if key in ("news", ROTATION_DAILY, ROTATION_BACKFILL, FACTOR_RESEARCH, INDUSTRY_REPLAY):
        try:
            result = trigger_task(key, manual=True, params=body or None)
        except ValueError as exc:
            return jsonify({"code": 400, "msg": str(exc)}), 400
        return jsonify({"code": 200, "data": result})
    params: dict = {}
    if body.get("mode"):
        mode = str(body["mode"]).lower()
        if mode not in ("inventory", "daily", "minute", "all"):
            return jsonify({"code": 400, "msg": f"不支持的 mode: {mode}"}), 400
        params["mode"] = mode
    if "codes" in body:
        codes = body.get("codes")
        if not isinstance(codes, list):
            return jsonify({"code": 400, "msg": "codes 必须是数组"}), 400
        params["codes"] = [str(code) for code in codes if str(code).strip()]
    for field in ("start_date", "end_date"):
        if body.get(field):
            params[field] = str(body[field])
    if key in ("tdx_import", "tdx_file_check") and "target_date" in body:
        params["target_date"] = body["target_date"]
    if key == "tdx_import" and "gap_month" in body:
        params["gap_month"] = body["gap_month"]
    if body.get("force"):
        params["force"] = True
    if "scope" in body:
        if len(body) != 1:
            return jsonify({"code": 400, "msg": "采集范围不能与其他任务参数同时传入"}), 400
        params["scope"] = body["scope"]
    try:
        result = trigger_task(key, manual=True, params=params or None)
    except KeyError:
        return jsonify({"code": 404, "msg": f"未知任务: {key}"}), 404
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    logger.info("[task] 手动触发 %s: %s", key, result)
    return jsonify({"code": 200, "data": result})


@task_bp.route("/tasks/<key>/stop", methods=["POST"])
def tasks_stop(key) -> Response:
    """请求停止正在运行的任务（未知 key 404；未运行返回 stopped=false）"""
    if get_task(key) is None:
        return jsonify({"code": 404, "msg": f"未知任务: {key}"}), 404
    try:
        result = stop_task(key)
    except KeyError:
        return jsonify({"code": 404, "msg": f"未知任务: {key}"}), 404
    logger.info("[task] 请求停止 %s: %s", key, result)
    return jsonify({"code": 200, "data": result})
