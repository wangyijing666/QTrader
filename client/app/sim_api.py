"""模拟盘 API — /api/local/sim/*（spec 64）

清单 CRUD + 账户/持仓/流水/净值查询 + 手动 tick。
返回体统一 {"code": 200, "data": ...}。
"""
import logging
import re
from datetime import date

from flask import Blueprint, Response, jsonify, request

from client.services.sim_engine import SimConflictError

logger = logging.getLogger(__name__)

sim_bp = Blueprint("sim", __name__, url_prefix="/api/local/sim")

_DATE_RE = re.compile(r"^\d{8}$|^\d{4}-\d{2}-\d{2}$")


@sim_bp.errorhandler(SimConflictError)
def _mount_conflict(error: SimConflictError) -> tuple[Response, int]:
    """如实提示撮合并发冲突或组合持仓无法卸载，避免页面误报保存成功。"""
    return jsonify({"code": 409, "msg": str(error)}), 409


def _bad_date(v: object) -> bool:
    """只接受真实存在的 YYYYMMDD 或 YYYY-MM-DD 日期。"""
    if v is None:
        return False
    value = str(v).strip()
    if not _DATE_RE.fullmatch(value):
        return True
    try:
        date.fromisoformat(value)
    except ValueError:
        return True
    return False


@sim_bp.route("/snapshot", methods=["GET"])
def get_snapshot() -> Response:
    """一次读取同一版本的模拟账本。序列化放在账本锁释放后。"""
    from client.services.sim_engine import get_engine
    data = get_engine().ledger.snapshot_with_history()
    data["trades"] = _stringify(data["trades"])
    data["nav"] = _stringify(data["nav"])
    return jsonify({"code": 200, "data": data})


@sim_bp.route("/account", methods=["GET"])
def get_account() -> Response:
    """账户概览 GET /api/local/sim/account（无现金，只报盈亏口径）"""
    from client.services.sim_engine import get_engine
    snap = get_engine().ledger.snapshot()
    snap.pop("positions")
    return jsonify({"code": 200, "data": snap})


@sim_bp.route("/positions", methods=["GET"])
def get_positions() -> Response:
    """持仓明细 GET /api/local/sim/positions"""
    from client.services.sim_engine import get_engine
    return jsonify({"code": 200,
                    "data": {"positions": get_engine().ledger.snapshot()["positions"]}})


@sim_bp.route("/trades", methods=["GET"])
def get_trades() -> Response:
    """成交流水 GET /api/local/sim/trades?limit=50&stock_code=（倒序）

    stock_code 可选：只取该股成交（模拟盘成交图按股取用）。
    """
    from client.services.local_db import get_db
    from client.services.sim_ledger import trade_query
    try:
        limit = min(int(request.args.get("limit", 50)), 500)
    except (TypeError, ValueError):
        limit = 50
    stock_code = (request.args.get("stock_code") or "").strip().upper()
    rows = get_db("live").execute(*trade_query(limit, stock_code))
    return jsonify({"code": 200, "data": {"trades": _stringify(rows)}})


@sim_bp.route("/nav", methods=["GET"])
def get_nav() -> Response:
    """净值序列 GET /api/local/sim/nav?limit=60（倒序）"""
    from client.services.local_db import get_db
    from client.services.sim_ledger import NAV_QUERY
    try:
        limit = min(int(request.args.get("limit", 60)), 250)
    except (TypeError, ValueError):
        limit = 60
    rows = get_db("live").execute(NAV_QUERY, (limit,))
    return jsonify({"code": 200, "data": {"nav": _stringify(rows)}})


@sim_bp.route("/routes", methods=["GET"])
def list_routes() -> Response:
    """交易清单 GET /api/local/sim/routes"""
    from client.services.sim_engine import get_engine
    return jsonify({"code": 200, "data": {"routes": get_engine().list_routes()}})


@sim_bp.route("/routes", methods=["POST"])
def add_route() -> Response:
    """新增挂载项 POST /api/local/sim/routes

    Body 两种：
      {stock_code, strategy_key, stock_name?, priority?, max_position_pct?, stop_loss_pct?}
      {stock_code, strategies:[...], combine?, stock_name?, priority?, max_position_pct?, stop_loss_pct?}
    """
    from client.services.sim_engine import get_engine
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "请提供有效的挂载参数。"}), 400
    if not isinstance(body.get("stock_name", ""), str) or not isinstance(body.get("strategy_key", ""), str):
        return jsonify({"code": 400, "msg": "股票名称和策略编号必须是文本。"}), 400
    if "strategies" in body and (not isinstance(body["strategies"], list)
                                 or not all(isinstance(key, str) for key in body["strategies"])):
        return jsonify({"code": 400, "msg": "请提供正确的组合策略列表。"}), 400
    start_date = body.get("start_date")
    if _bad_date(start_date):
        return jsonify({"code": 400,
                        "msg": "起始日须为有效日期，格式为 YYYYMMDD 或 YYYY-MM-DD。"}), 400
    try:
        if "strategies" in body:
            row = get_engine().add_combo(
                body.get("stock_code", ""), body.get("strategies") or [],
                body.get("combine", "or"), body.get("stock_name", ""),
                start_date=start_date,
                priority=body.get("priority", 5),
                max_position_pct=body.get("max_position_pct", 0.15),
                stop_loss_pct=body.get("stop_loss_pct", 0.08), auto_replay=True)
        else:
            row = get_engine().add_route(
                body.get("stock_code", ""), body.get("strategy_key", ""),
                body.get("stock_name", ""), start_date=start_date,
                priority=body.get("priority", 5),
                max_position_pct=body.get("max_position_pct", 0.15),
                stop_loss_pct=body.get("stop_loss_pct", 0.08), auto_replay=True)
    except (ValueError, TypeError, OverflowError) as e:
        return jsonify({"code": 400, "msg": str(e)}), 400
    return jsonify({"code": 200, "data": row})


@sim_bp.route("/groups/<group_key>", methods=["PUT"])
def toggle_group(group_key: str) -> Response:
    """更新组合 PUT /api/local/sim/groups/<group_key>

    Body:
      {enabled}                    → 启停整组
      {strategies:[...], combine}  → 修改组合策略集合与合并方式
    """
    from client.services.sim_engine import get_engine
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "请提供有效的组合参数。"}), 400
    if "strategies" in body:
        if not isinstance(body["strategies"], list) or not all(isinstance(key, str) for key in body["strategies"]):
            return jsonify({"code": 400, "msg": "请提供正确的组合策略列表。"}), 400
        try:
            data = get_engine().update_combo(
                group_key, body.get("strategies") or [], body.get("combine", "or"))
        except LookupError as e:
            return jsonify({"code": 404, "msg": str(e)}), 404
        except ValueError as e:
            return jsonify({"code": 400, "msg": str(e)}), 400
        return jsonify({"code": 200, "data": data})
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"code": 400, "msg": "enabled 必须为布尔值。"}), 400
    if not get_engine().set_combo_enabled(group_key, enabled):
        return jsonify({"code": 404, "msg": "组合不存在"}), 404
    return jsonify({"code": 200, "data": {"group_key": group_key, "enabled": enabled}})


@sim_bp.route("/groups/<group_key>", methods=["DELETE"])
def remove_group(group_key: str) -> Response:
    """删除整个组合 DELETE /api/local/sim/groups/<group_key>"""
    from client.services.sim_engine import get_engine
    if not get_engine().remove_combo(group_key):
        return jsonify({"code": 404, "msg": "组合不存在"}), 404
    return jsonify({"code": 200, "data": {"group_key": group_key}})


@sim_bp.route("/routes/<int:route_id>", methods=["PUT"])
def toggle_route(route_id: int) -> Response:
    """更新清单条目 PUT /api/local/sim/routes/<id>

    Body:
      {enabled}       → 启停
      {strategy_key}  → 修改该独立项所用的策略
    """
    from client.services.sim_engine import get_engine
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("strategy_key", ""), str):
        return jsonify({"code": 400, "msg": "请提供有效的策略参数。"}), 400
    if "strategy_key" in body:
        try:
            data = get_engine().update_route(route_id, body.get("strategy_key", ""))
        except LookupError as e:
            return jsonify({"code": 404, "msg": str(e)}), 404
        except ValueError as e:
            return jsonify({"code": 400, "msg": str(e)}), 400
        return jsonify({"code": 200, "data": data})
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"code": 400, "msg": "enabled 必须为布尔值。"}), 400
    if not get_engine().set_route_enabled(route_id, enabled):
        return jsonify({"code": 404, "msg": "清单条目不存在"}), 404
    return jsonify({"code": 200, "data": {"id": route_id, "enabled": enabled}})


@sim_bp.route("/routes/<int:route_id>", methods=["DELETE"])
def remove_route(route_id: int) -> Response:
    """删除清单条目 DELETE /api/local/sim/routes/<id>"""
    from client.services.sim_engine import get_engine
    if not get_engine().remove_route(route_id):
        return jsonify({"code": 404, "msg": "清单条目不存在"}), 404
    return jsonify({"code": 200, "data": {"id": route_id}})


@sim_bp.route("/tick", methods=["POST"])
def trigger_tick() -> Response:
    """手动推进可跳过策略执行时段，仍核验交易日和实时行情。"""
    from client.services.sim_engine import get_engine
    body = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "手动触发参数必须是有效的 JSON 对象。"}), 400
    tf = body.get("timeframe", "1m")
    if tf not in ("1m", "1d"):
        return jsonify({"code": 400, "msg": "timeframe 必须为 1m/1d"}), 400
    res = get_engine().run_cycle(tf, force_window=True)
    return jsonify({"code": 200, "data": res})


@sim_bp.route("/replay", methods=["POST"])
def trigger_replay() -> Response:
    """历史重演（同步）POST /api/local/sim/replay {start_date?, end_date?}

    重置模拟盘账本，从各挂载项起始日逐交易日重放策略执行（类回测）。
    重演进行中再次触发 → 409（运行标志同步/异步共用，实时 tick 全程跳过）。
    """
    from client.services.sim_engine import ReplayBusyError, get_engine
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "重演请求必须是有效的 JSON 对象。"}), 400
    start_date = body.get("start_date")
    end_date = body.get("end_date")
    if _bad_date(start_date) or _bad_date(end_date):
        return jsonify({"code": 400,
                        "msg": "须填写有效日期，格式为 YYYYMMDD 或 YYYY-MM-DD。"}), 400
    if start_date and end_date and date.fromisoformat(str(start_date).strip()) > date.fromisoformat(str(end_date).strip()):
        return jsonify({"code": 400, "msg": "重演起始日不能晚于截止日。"}), 400
    try:
        res = get_engine().replay(start_date=start_date, end_date=end_date,
                                  reset=True)
    except ReplayBusyError as e:
        return jsonify({"code": 409, "msg": str(e)}), 409
    except Exception:
        logger.exception("历史重演失败")
        return jsonify({"code": 500, "msg": "重演未完成，请检查行情与模拟账本写入日志。"}), 500
    data = {"days": res["days"], "trades": len(res["trades"]), "reset": res["reset"],
            "errors": res["errors"], "started": res["started"], "ended": res["ended"]}
    if res.get("error"):
        return jsonify({"code": 422, "msg": res["error"], "data": data}), 422
    return jsonify({"code": 200, "data": data})


@sim_bp.route("/replay/status", methods=["GET"])
def replay_status() -> Response:
    """历史重演进度 GET /api/local/sim/replay/status（前端轮询）"""
    from client.services.sim_engine import get_engine
    return jsonify({"code": 200, "data": get_engine().replay_status()})


@sim_bp.route("/recommend", methods=["POST"])
def recommend() -> Response:
    """AI 策略推荐 POST /api/local/sim/recommend {stock_code}（spec 67，仅展示）

    对该股取因子快照 + 策略库清单，由 LLM 判别适配策略；不落库、不回填。
    """
    body = request.get_json(silent=True) or {}
    code = (body.get("stock_code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "缺少股票代码"}), 400
    from client.services.strategy_matcher import recommend_strategies
    try:
        data = recommend_strategies(code)
    except ValueError as e:
        return jsonify({"code": 400, "msg": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"code": 500, "msg": str(e)}), 500
    except Exception as e:  # noqa: BLE001 — LLM 网络异常等转 500 + 原因（边界兜底）
        return jsonify({"code": 500, "msg": f"推荐失败: {e}"}), 500
    return jsonify({"code": 200, "data": data})


@sim_bp.route("/conditions", methods=["GET"])
def list_conditions() -> Response:
    """策略条件清单 GET /api/local/sim/conditions（spec 68）

    按挂载项返回各 (股票×策略) 的条件清单 + 当前是否满足（实时价拼当前 bar）。
    """
    from client.services.strategy_conditions import evaluate_items
    try:
        items = evaluate_items()
    except Exception as e:  # noqa: BLE001 — 条件展示属只读派生，失败返回空而非 500
        return jsonify({"code": 200, "data": {"items": [], "error": str(e)}})
    return jsonify({"code": 200, "data": {"items": items}})


def _stringify(rows: list[dict]) -> list[dict]:
    """把 date/datetime 字段转为字符串（JSON 友好）"""
    out = []
    for r in rows:
        out.append({k: (v.isoformat() if hasattr(v, "isoformat") else v)
                    for k, v in r.items()})
    return out

# ── 条件触发单（spec 77） ──────────────────────────────────────────


@sim_bp.route("/condition-orders", methods=["GET"])
def list_condition_orders() -> Response:
    """条件单列表 GET /api/local/sim/condition-orders?status=&mount_id="""
    from client.services import sim_condition_orders as sco
    try:
        rows = sco.list_condition_orders(
            status=(request.args.get("status") or "").strip(),
            mount_id=request.args.get("mount_id", type=int))
        return jsonify({"code": 200, "data": {"orders": _stringify(rows)}})
    except Exception as e:  # noqa: BLE001
        return jsonify({"code": 500, "error": f"条件单查询失败: {e}"}), 500


@sim_bp.route("/condition-orders", methods=["POST"])
def add_condition_order() -> Response:
    """挂条件单 POST /api/local/sim/condition-orders

    请求二选一：
      {"stock_code": "600519.SH", "side": "sell", "cond_type": "stop_loss",
       "trigger_price": 12.5, "mount_id": 1, "qty_pct": 1.0}
      {"stock_code": "600519.SH", "text": "跌破 12.5 止损"}  ← 文本解析（29-SPEC 复用）
    """
    from client.services import sim_condition_orders as sco
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict):
            raise ValueError("条件单请求须为 JSON 对象")
        if isinstance(body.get("trigger_price"), bool) or isinstance(body.get("qty_pct"), bool):
            raise ValueError("触发价和下单比例不能是布尔值")
        code = str(body.get("stock_code", "")).strip()
        text = body.get("text", "")
        if not isinstance(text, str):
            raise ValueError("条件单文本须为字符串")
        if text.strip():
            if any(body.get(field) is not None for field in ("side", "cond_type", "trigger_price")):
                raise ValueError("条件单请在文本和结构化方向、类型、价格中选择一种方式提交")
            parsed = sco.from_text(text)
            if not parsed:
                raise ValueError("条件单请填写一个明确价格和一致的买卖方向，如“跌破 12.5 止损”或“升破 15 买入”。"
                                 "不支持百分比或价格区间，数量请用执行比例设置。")
            cond = parsed
        else:
            cond = {"side": body.get("side"), "cond_type": body.get("cond_type"),
                    "trigger_price": body.get("trigger_price")}
        mount_id = body.get("mount_id")
        if isinstance(mount_id, str) and mount_id.isascii() and mount_id.isdecimal():
            mount_id = int(mount_id)
        od = sco.add_condition_order(
            code, cond["side"], cond["cond_type"], float(cond["trigger_price"]),
            mount_id=mount_id,
            qty_pct=float(body["qty_pct"]) if body.get("qty_pct") is not None else None,
            source=str(body.get("source") or "manual"),
            expire_eod=body.get("expire_eod", False), request_id=body.get("request_id"))
        return jsonify({"code": 200, "data": od})
    except sco.ConditionOrderConflict as e:
        return jsonify({"code": 409, "error": str(e)}), 409
    except (TypeError, ValueError, OverflowError) as e:
        return jsonify({"code": 400, "error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"code": 500, "error": f"条件单挂载失败: {e}"}), 500


@sim_bp.route("/condition-orders/<int:order_id>", methods=["DELETE"])
def cancel_condition_order(order_id: int) -> Response:
    """撤销条件单 DELETE /api/local/sim/condition-orders/<id>（仅 pending 可撤）"""
    from client.services import sim_condition_orders as sco
    try:
        ok = sco.cancel_condition_order(order_id)
        if ok:
            return jsonify({"code": 200, "data": {"cancelled": True}})
        return jsonify({"code": 409, "error": "条件单不存在或已非 pending"}), 409
    except Exception as e:  # noqa: BLE001
        return jsonify({"code": 500, "error": f"撤销失败: {e}"}), 500
