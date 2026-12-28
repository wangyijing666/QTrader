"""实盘/回测净值快照 API（spec 60）

- GET  /api/local/performance/snapshots?source=&days=   净值序列
- GET  /api/local/performance/compare?days=             实盘 vs 回测对比
- POST /api/local/performance/snapshot                  立即记一条（可带策略/标的以同时记回测）
"""
import logging

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

performance_bp = Blueprint("performance", __name__)


def _days(default: int = 30) -> int:
    try:
        return max(int(request.args.get("days", default)), 1)
    except ValueError:
        return default


@performance_bp.route("/snapshots", methods=["GET"])
def performance_snapshots() -> Response:
    """净值曲线（source=real|backtest）"""
    from client.services.pnl_snapshot import series

    source = (request.args.get("source") or "real").strip()
    return jsonify({"code": 200, "data": series(
        source=source, days=_days(),
        strategy_key=(request.args.get("strategy_key") or "").strip(),
        stock_code=(request.args.get("stock_code") or "").strip())})


@performance_bp.route("/compare", methods=["GET"])
def performance_compare() -> Response:
    """实盘 vs 回测：只对齐共同日期的区间收益"""
    from client.services.pnl_snapshot import compare

    return jsonify({"code": 200, "data": compare(
        days=_days(),
        strategy_key=(request.args.get("strategy_key") or "").strip(),
        stock_code=(request.args.get("stock_code") or "").strip())})


@performance_bp.route("/snapshot", methods=["POST"])
def performance_snapshot() -> Response | tuple[Response, int]:
    """立即记净值快照（实盘 + 可选回测）"""
    from client.services.pnl_snapshot import run_daily, snapshot_real, snapshot_run

    body = request.get_json(silent=True) or {}
    if "run_id" in body:
        run_id = body["run_id"]
        if type(run_id) is not int or run_id <= 0:
            return jsonify({"code": 400, "error": "run_id 须为正整数"}), 400
        try:
            backtest = snapshot_run(run_id)
        except LookupError as exc:
            return jsonify({"code": 404, "error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"code": 409, "error": str(exc)}), 409
        except RuntimeError as exc:
            return jsonify({"code": 503, "error": str(exc)}), 503
        real = snapshot_real()
        return jsonify({"code": 200, "data": {"backtest": backtest, "real": real,
                        "saved": backtest["saved"] + int(real.get("saved") or 0)}})
    data = run_daily(
        strategy_key=(body.get("strategy_key") or "").strip() or None,
        stock_code=(body.get("stock_code") or "").strip() or None,
        count=int(body.get("count") or 250),
        cash=float(body.get("cash") or 100000.0), params=body.get("params"))
    logger.info("[perf] 快照写入 %s 条", data.get("saved"))
    return jsonify({"code": 200, "data": data})
