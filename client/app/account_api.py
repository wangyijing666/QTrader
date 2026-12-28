"""
账户 API — /api/local/account/*

只在同一数据源和有效期内复用账户查询。过期或手动刷新同步核实，
同一接口同时触发的查询共享结果。配置重载前失效缓存，旧请求不得带出旧账户。
"""
import secrets
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Dict, Literal, Optional, Tuple

from flask import Blueprint, Response, g, jsonify, request

from client.services.app_config import mask_secret

account_bp = Blueprint("account", __name__)

# ── 账户查询缓存 ──
_ACCOUNT_TTL = 5.0                       # 缓存有效期（秒）
_ACCOUNT_CACHE: Dict[str, Tuple[float, Any]] = {}   # key -> (expire_monotonic, value)
_ACCOUNT_READS: dict[tuple[str, str | None], Future[tuple[bool, Any, str]]] = {}
_ACCOUNT_LOCK = threading.Lock()
_ACCOUNT_REVISION = 0  # 缓存失效也会递增，不能用于页面之间判断账户归属。
_ACCOUNT_SOURCE_REVISION = secrets.token_hex(16)
_ACCOUNT_RELOADING = False


class _TradeDateUnavailable(ValueError):
    """组合查询跨开盘或收益交易日不一致。"""


def invalidate_cache(key: Optional[str] = None) -> None:
    """失效账户缓存（写操作后调用；key=None 清空全部）"""
    global _ACCOUNT_REVISION
    with _ACCOUNT_LOCK:
        _ACCOUNT_REVISION += 1
        _ACCOUNT_READS.clear()
        if key is None:
            _ACCOUNT_CACHE.clear()
        else:
            _ACCOUNT_CACHE.pop(key, None)


def account_source_revision() -> str | None:
    """本次账户源实例的不透明版本，重建期间及失败后不允许拼接任何读取结果。"""
    with _ACCOUNT_LOCK:
        return None if _ACCOUNT_RELOADING else _ACCOUNT_SOURCE_REVISION


@contextmanager
def reloading_account_source() -> Iterator[None]:
    """设置保存期间暂停账户读取。重建失败时保持不可用，直到下一次成功重建。"""
    global _ACCOUNT_RELOADING, _ACCOUNT_SOURCE_REVISION
    with _ACCOUNT_LOCK:
        _ACCOUNT_RELOADING = True
        _ACCOUNT_SOURCE_REVISION = secrets.token_hex(16)
    invalidate_cache()
    yield
    with _ACCOUNT_LOCK:
        _ACCOUNT_RELOADING = False


def _source_changed() -> Response:
    """丢弃跨数据源的响应，避免返回任何前一账户的数据。"""
    return jsonify({"code": 503, "msg": "账户数据源已切换或正在更新，请重新刷新。", "data": None})


@account_bp.before_request
def _start_account_read() -> Response | None:
    """将委托和成交等不缓存的请求也绑定到发起时的数据源。"""
    if request.method in ("GET", "HEAD"):
        with _ACCOUNT_LOCK:
            if _ACCOUNT_RELOADING:
                return _source_changed()
            g.account_revision = _ACCOUNT_REVISION
            g.account_source_revision = _ACCOUNT_SOURCE_REVISION
    return None


@account_bp.after_request
def _finish_account_read(response: Response) -> Response:
    """离开本地服务前再次核实账户，并禁止浏览器复用账户响应。"""
    if request.method in ("GET", "HEAD"):
        with _ACCOUNT_LOCK:
            if hasattr(g, "account_revision") and (_ACCOUNT_RELOADING or g.account_revision != _ACCOUNT_REVISION):
                response = _source_changed()
        response.headers["Cache-Control"] = "no-store"
    return response


def _load_trade(func: Callable[[Any], Any]) -> Tuple[bool, Any, str]:
    """执行交易服务查询 → (ok, data 或错误消息, 错误类别)"""
    try:
        from client.services.data_source import DataSourceManager
        src = DataSourceManager().get_active()
        result = func(src)
        if result is None:
            return False, "数据源未就绪（请检查连接状态）", "null"
        return True, result, ""
    except _TradeDateUnavailable as e:
        return False, str(e), "trade_date"
    except ImportError as e:
        return False, f"依赖缺失: {e}", "import"
    except AttributeError as e:
        return False, f"接口异常: {e}", "attr"
    except Exception as e:
        return False, f"交易服务异常: {e}", "other"


def _with_trade(func: Callable[[Any], Any]) -> Response:
    """包装交易服务调用，统一异常处理（不带缓存，供写操作/调试接口用）"""
    ok, payload, _kind = _load_trade(func)
    if ok:
        return jsonify({"code": 200, "data": payload})
    return jsonify({"code": 500, "msg": payload, "data": None})


def _with_trade_cached(
    key: str, func: Callable[[Any], Any], *, trade_date: str | None = None,
) -> Response:
    """合并同一账户、同一交易日的在途读取，失败时不复用旧值。"""
    force = (request.args.get("refresh") or "").lower() in ("1", "true", "yes")
    identity = (key, trade_date)
    with _ACCOUNT_LOCK:
        if _ACCOUNT_RELOADING or g.account_revision != _ACCOUNT_REVISION:
            return _source_changed()
        item = _ACCOUNT_CACHE.get(key)
        if (not force and item is not None and time.monotonic() < item[0]
                and (trade_date is None or item[1].get("trade_date") == trade_date)):
            return jsonify({"code": 200, "data": item[1], "cached": True,
                            "account_revision": g.account_source_revision})
        pending = _ACCOUNT_READS.get(identity)
        owner = pending is None
        if pending is None:
            _ACCOUNT_CACHE.pop(key, None)
            pending = _ACCOUNT_READS[identity] = Future()
    if owner:
        result = _load_trade(func)
        with _ACCOUNT_LOCK:
            if _ACCOUNT_READS.get(identity) is pending:
                del _ACCOUNT_READS[identity]
                if result[0] and not _ACCOUNT_RELOADING and g.account_revision == _ACCOUNT_REVISION:
                    _ACCOUNT_CACHE[key] = (time.monotonic() + _ACCOUNT_TTL, result[1])
        pending.set_result(result)
    ok, payload, kind = pending.result()
    if not ok:
        return jsonify({"code": 503 if kind == "trade_date" else 500, "msg": payload, "data": None})
    return jsonify({"code": 200, "data": payload, "cached": False,
                    "account_revision": g.account_source_revision})


@account_bp.get("/health")
def account_health() -> Response:
    """只报告当前数据源的连接和脱敏账号，沿用账户请求切换保护。"""
    from client.services.data_source import DataSourceManager, _load_config

    try:
        shared_cfg = _load_config().get("qmt_shared") or {}
        enabled = shared_cfg.get("enabled", True) is not False
        src = DataSourceManager().get_active()
        connected = bool(src.check_connection()) if enabled else False
    except Exception:
        return jsonify({"code": 503, "msg": "账户连接状态读取失败，请检查数据源配置与连接。", "data": None})
    return jsonify({"code": 200, "data": {
        "connected": connected,
        "disabled": not enabled,
        "source": "qmt_shared",
        "last_check": time.strftime("%H:%M:%S"),
        "error": "" if connected else (
            "qmt_shared 已手动停用" if not enabled else "QMT 共享服务未就绪"),
        "account_id": mask_secret(getattr(src, "_account_id", "")),
    }})


@account_bp.route("/asset")
def get_asset() -> Response:
    """账户资产 GET /api/local/account/asset"""
    def query(svc: Any) -> Any:
        asset = svc.get_account_info()
        if isinstance(asset, dict) and "account_id" in asset:
            return {**asset, "account_id": mask_secret(asset["account_id"])}
        return asset
    return _with_trade_cached("asset", query)


@account_bp.route("/positions")
def get_positions() -> Response:
    """持仓列表 GET /api/local/account/positions"""
    def query(svc: Any) -> Any:
        return svc.get_positions()
    return _with_trade_cached("positions", query)


@account_bp.get("/risk/close-factors")
def get_close_factor_risk() -> Response | tuple[Response, int]:
    """以当前真实账户或指定盘后归档的 A 股市值读取因子风险。"""
    from client.services.close_applications import read_holding_risk

    try:
        result = read_holding_risk(request.args.get("date", ""), request.args.get("version", ""))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    except LookupError as error:
        return jsonify({"code": 404, "msg": str(error)}), 404
    except ConnectionError as error:
        return jsonify({"code": 503, "msg": str(error)}), 503
    return jsonify({"code": 200, "data": result})


@account_bp.route("/portfolio/summary")
def get_portfolio_summary() -> Response:
    """组合摘要 GET /api/local/account/portfolio/summary"""
    from client.services.qmt_shared_source import QmtSharedSource
    from client.services.report_dates import BEIJING, resolve_account_trade_date

    try:
        trade_date = resolve_account_trade_date(datetime.now(BEIJING)).isoformat()
    except ValueError as exc:
        return jsonify({"code": 503, "msg": str(exc), "data": None})

    def query(svc: Any) -> Any:
        if isinstance(svc, QmtSharedSource):
            summary = svc.get_portfolio_summary(include_settlement=True)
        else:
            summary = svc.get_portfolio_summary()
        if summary is None:
            return None
        try:
            current = resolve_account_trade_date(datetime.now(BEIJING)).isoformat()
        except ValueError as exc:
            raise _TradeDateUnavailable(str(exc)) from exc
        if current != trade_date or ("trade_date" in summary or isinstance(svc, QmtSharedSource)) and (
                summary.get("trade_date") != trade_date):
            raise _TradeDateUnavailable("组合摘要收益交易日不一致，请重新刷新。")
        return summary
    return _with_trade_cached("summary", query, trade_date=trade_date)


@account_bp.route("/connect", methods=["POST"])
def manual_connect() -> Response:
    """手动连接数据源 POST /api/local/account/connect"""
    try:
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        src = mgr.get_active()
        ok = src.ensure_connected()
        invalidate_cache()
        if ok:
            return jsonify({"code": 200, "msg": f"数据源 [{mgr.active}] 连接成功", "data": {"connected": True, "source": mgr.active}})
        else:
            return jsonify({"code": 500, "msg": f"数据源 [{mgr.active}] 连接失败", "data": {"connected": False, "source": mgr.active}})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"连接异常: {e}", "data": {"connected": False}})


@account_bp.route("/orders")
def get_today_orders() -> Response:
    """今日委托 GET /api/local/account/orders"""
    return _today_activity("order")


@account_bp.route("/deals")
def get_today_deals() -> Response:
    """今日成交 GET /api/local/account/deals。"""
    return _today_activity("deal")


def _today_activity(kind: Literal["order", "deal"]) -> Response:
    """保留列表响应形状，附带日期和来源，不复用过期的交易记录。"""
    from client.services.data_source import DataSourceManager

    label = "委托" if kind == "order" else "成交"
    try:
        result = DataSourceManager().get_active().get_trade_activity(kind)
    except (ConnectionError, NotImplementedError, ValueError) as exc:
        return jsonify({"code": 503, "msg": str(exc) or f"今日{label}记录不可用，请检查 QMT 账户和连接。", "data": None})
    return jsonify({"code": 200, "data": result["rows"], "source": result["source"],
                    "account_revision": g.account_source_revision,
                    "trade_date": result["trade_date"], "read_at": result["read_at"]})


@account_bp.route("/orders/debug")
def debug_orders() -> Response:
    """今日委托调试 GET /api/local/account/orders/debug"""
    try:
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        src = mgr.get_active()

        # 检查数据源类型
        source_type = type(src).__name__

        # 调试信息
        debug_info: Dict[str, Any] = {
            "source_type": source_type,
            "active_name": mgr._active,
            "has_api_post": hasattr(src, '_api_post'),
        }

        # 检查连接状态
        connected = src.check_connection()
        debug_info["connected"] = connected

        if not connected:
            # 注（spec 95）：原先此处再调 `ensure_connected()`，对当前共享内存源
            # 它与 `check_connection()` 是同一实现，属纯重复探测。保留
            # `connected_after_try` 字段以不破坏前端已消费的响应形状，但不再重复探测。
            debug_info["connected_after_try"] = connected

        if not connected:
            return jsonify({
                "code": 500,
                "msg": "连接失败",
                "debug": debug_info,
            })

        # 获取今日委托
        orders = src.get_today_orders()

        # 唯一数据源（QMT HTTP 桥接）：从 HTTP API 获取原始委托数据（含方向字段）
        orders_info: list[Dict[str, Any]] = []
        try:
            ret = src._api_post("/api/order/status")
            if ret and "orders" in ret:
                for o in ret["orders"]:
                    if not isinstance(o, dict):
                        continue
                    raw_code = str(o.get("m_strInstrumentID", "") or "")
                    if raw_code:
                        exchange = str(o.get("m_strExchangeID", "") or "")
                        full_code = f"{raw_code}.{exchange}" if exchange else raw_code
                        direction = src._i(o.get("m_nDirection"))
                        # QMT方向：48=买入，49=卖出
                        if direction == 48:
                            side = "买入"
                        elif direction == 49:
                            side = "卖出"
                        else:
                            side = f"未知({direction})"
                        stock_name = str(o.get("m_strInstrumentName", "") or "")
                        price = round(src._f(o.get("m_dPrice")), 3)
                        status = src._i(o.get("m_nOrderStatus"))
                        volume = max(src._i(o.get("m_nVolumeTotal")),
                                     src._i(o.get("m_nVolumeTraded")))
                        volume_traded = abs(src._i(o.get("m_nVolumeTraded", 0)))

                        orders_info.append({
                            "stock_code": full_code,
                            "stock_name": stock_name,
                            "direction": direction,
                            "side": side,
                            "price": price,
                            "volume": volume,
                            "traded": volume_traded,
                            "status": status,
                            "order_id": str(o.get("m_strOrderSysID", "")),
                        })
        except Exception as e:
            orders_info.append({"error": f"获取原始数据失败: {e}"})

        return jsonify({
            "code": 200,
            "connected": True,
            "source_type": source_type,
            "orders_count": len(orders),
            "orders_info": orders_info,
            "debug": debug_info,
        })
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


# ── AI 下单提案（人工确认） ────────────────────────────────


@account_bp.route("/order-proposals")
def list_order_proposals() -> Response:
    """列出 AI 下单提案 GET /api/local/account/order-proposals?status=pending"""
    from client.services.order_proposal import list_proposals
    status = (request.args.get("status") or "").strip()
    return jsonify({"code": 200, "data": list_proposals(status)})


@account_bp.route("/order-proposals", methods=["POST"])
def create_order_proposal() -> Response:
    """创建下单提案 POST /api/local/account/order-proposals

    Body: {"code": "600519.SH", "side": "buy", "qty": 100, "price": 0,
           "stock_name": "", "reason": ""}
    """
    from client.services.order_proposal import create_proposal
    body = request.get_json(silent=True) or {}
    code = body.get("code") or ""
    side = body.get("side") or ""
    qty = body.get("qty", 0)
    price = body.get("price", 0) or 0
    # 六轮 P0-3：校验统一收敛到 order_validation（与 AI 工具路径同一入口），
    # 此处不再自行重复判断，避免两条路径规则漂移。
    try:
        pid = create_proposal(code, side, qty, float(price),
                              stock_name=(body.get("stock_name") or "").strip(),
                              reason=(body.get("reason") or "").strip())
    except (ValueError, TypeError) as e:
        return jsonify({"code": 400, "msg": str(e)})
    return jsonify({"code": 200, "data": {"proposal_id": pid, "status": "pending"}})


@account_bp.route("/order-proposals/<int:proposal_id>/confirm", methods=["POST"])
def confirm_order_proposal(proposal_id: int) -> Response:
    """确认提案并执行下单 POST /api/local/account/order-proposals/<id>/confirm"""
    from client.services.order_proposal import confirm_proposal
    result = confirm_proposal(proposal_id)
    # 下单成功后账户/持仓/委托立即可见（不等 TTL）
    invalidate_cache()
    if not result["ok"]:
        return jsonify({"code": 400, "msg": result["msg"], "data": result}), 400
    return jsonify({"code": 200, "data": result, "msg": result["msg"]})


@account_bp.route("/order-proposals/<int:proposal_id>/cancel", methods=["POST"])
def cancel_order_proposal(proposal_id: int) -> Response:
    """撤销提案 POST /api/local/account/order-proposals/<id>/cancel"""
    from client.services.order_proposal import cancel_proposal
    ok = cancel_proposal(proposal_id)
    if ok:
        invalidate_cache()
    if not ok:
        return jsonify({"code": 400, "msg": "提案不存在或已处理"}), 400
    return jsonify({"code": 200, "data": {"proposal_id": proposal_id, "status": "canceled"}})
