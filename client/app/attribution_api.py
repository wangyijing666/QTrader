"""Brinson 归因 API（spec 52）

- POST /api/local/attribution/brinson   三因子归因（纯函数口径 或 成交流水口径）
- GET  /api/local/attribution/benchmark 行业基准（全市场等权，含口径声明）

参数缺失 → 400；计算失败 → 200 + `data.error`（与 /optimize 风格一致）。
"""
import logging

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

attribution_bp = Blueprint("attribution", __name__)


def _as_pairs(raw) -> dict:
    """{行业: [权重, 收益]} → {行业: (权重, 收益)}（兼容 list/tuple/dict 三种写法）"""
    out = {}
    for ind, val in (raw or {}).items():
        if isinstance(val, dict):
            out[ind] = (val.get("weight", 0.0), val.get("return", 0.0))
        elif isinstance(val, (list, tuple)) and len(val) >= 2:
            out[ind] = (val[0], val[1])
    return out


@attribution_bp.route("/brinson", methods=["POST"])
def attribution_brinson() -> Response:
    """BHB 单期三因子归因

    body 二选一：
      - `{"trades": [...], "benchmark"?: {...}, "industry_of"?: {...}, "start"?, "end"?}` → 成交流水口径
      - `{"portfolio": {...}, "benchmark": {...}}` → 纯函数口径
    """
    from client.services.attribution import brinson_from_trades, compute_brinson

    data = request.get_json(silent=True) or {}
    trades = data.get("trades")
    portfolio = _as_pairs(data.get("portfolio"))
    benchmark = _as_pairs(data.get("benchmark"))

    if trades:
        result = brinson_from_trades(
            trades, start=data.get("start"), end=data.get("end"),
            benchmark=benchmark or None,
            industry_of=data.get("industry_of") or None,
            # 回测 trades 不含 stock_code（单标的隐含）→ 由调用方传入兜底代码
            default_stock_code=(data.get("stock_code") or "").strip() or None)
    elif portfolio:
        if not benchmark:
            return jsonify({"code": 400, "error": "portfolio 口径需同时提供 benchmark"}), 400
        result = compute_brinson(portfolio, benchmark)
    else:
        return jsonify({"code": 400,
                        "error": "需提供 trades（成交流水口径）或 portfolio+benchmark（纯函数口径）"}), 400

    if "error" in result:
        logger.info("[attribution] 归因未完成: %s", result["error"])
    return jsonify({"code": 200, "data": result})


@attribution_bp.route("/benchmark", methods=["GET"])
def attribution_benchmark() -> Response:
    """行业基准（全市场等权）GET /api/local/attribution/benchmark?start=YYYY-MM-DD&end=YYYY-MM-DD"""
    from client.services.attribution import industry_benchmark

    start = (request.args.get("start") or "").strip()
    end = (request.args.get("end") or "").strip()
    if not start or not end:
        return jsonify({"code": 400, "error": "start 与 end 必填（YYYY-MM-DD）"}), 400
    try:
        min_stocks = int(request.args.get("min_stocks", 5))
    except ValueError:
        min_stocks = 5

    result = industry_benchmark(start, end, min_stocks=min_stocks)
    return jsonify({"code": 200, "data": result})
