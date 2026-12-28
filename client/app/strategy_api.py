"""
策略 API — /api/local/strategy/*

提供内置策略列表查询、元数据查看、代码只读展示、选股扫描与回测接口。
策略系统仅含内置策略（用户策略导入功能已移除）。
"""
from pathlib import Path

from flask import Blueprint, jsonify, request, Response
from client.services.strategy_loader import get_strategy_loader
from client.domain.models import StrategyMeta
from typing import Any, Dict, List, Optional, Tuple

strategy_bp = Blueprint("strategy", __name__)


# ── 策略元数据查询 ──

@strategy_bp.route("/list")
def list_strategies() -> Response:
    """获取所有已注册策略的元数据"""
    loader = get_strategy_loader()
    metas = loader.list_strategies()
    data = []
    for m in metas:
        data.append({
            "key": m.key,
            "name": m.name,
            "description": m.description,
            "version": m.version,
            "timeframe": m.timeframe,
            "kind": m.kind,
            "default_params": m.default_params,
            "builtin": loader.is_builtin(m.key),
        })
    return jsonify({"code": 200, "data": data})


@strategy_bp.route("/<key>")
def get_strategy(key: str) -> Response:
    """获取单个策略元数据和默认参数"""
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    if meta is None:
        return jsonify({"code": 404, "error": f"策略 {key} 不存在"}), 404
    return jsonify({
        "code": 200,
        "data": {
            "key": meta.key,
            "name": meta.name,
            "description": meta.description,
            "version": meta.version,
            "timeframe": meta.timeframe,
            "kind": meta.kind,
            "default_params": meta.default_params,
            "builtin": loader.is_builtin(key),
        }
    })


@strategy_bp.route("/counts")
def strategy_counts() -> Response:
    """策略数量统计"""
    loader = get_strategy_loader()
    metas = loader.list_strategies()
    builtin_count = sum(1 for m in metas if loader.is_builtin(m.key))
    user_count = len(metas) - builtin_count
    kinds: dict[str, int] = {}
    for m in metas:
        kinds[m.kind] = kinds.get(m.kind, 0) + 1
    return jsonify({
        "code": 200,
        "data": {
            "total": len(metas),
            "builtin": builtin_count,
            "user": user_count,
            "by_kind": kinds,
        }
    })


# ── 策略代码只读展示 ──

def _get_strategy_code_path(key: str) -> Path:
    """获取内置策略代码文件路径（client/domain/strategies/<模块名>.py）"""
    from client.services.strategy_loader import _BUILTIN_MODULE_MAP
    mod_path = _BUILTIN_MODULE_MAP.get(key)
    # mod_path 如 "client.domain.strategies.rsi" → 取最后一段
    file_name = mod_path.rsplit(".", 1)[-1] + ".py"
    import client.domain.strategies.macd_box as _ref
    return Path(_ref.__file__).parent / file_name


@strategy_bp.route("/<key>/code", methods=["GET"])
def get_strategy_code(key: str) -> Response:
    """获取策略代码文本（内置策略只读）"""
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    if meta is None:
        return jsonify({"code": 404, "error": f"策略 {key} 不存在"}), 404

    py_path = _get_strategy_code_path(key)
    if not py_path.exists():
        return jsonify({"code": 404, "error": "策略文件不存在"}), 404

    source = py_path.read_text(encoding="utf-8")
    return jsonify({"code": 200, "data": {"key": key, "source": source, "builtin": loader.is_builtin(key)}})


# ── 策略元数据编辑 ──

@strategy_bp.route("/<key>/meta", methods=["GET"])
def get_strategy_meta(key: str) -> Response:
    """获取策略元数据（内置策略元数据在内存中，无独立 meta.json）"""
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    if meta is None:
        return jsonify({"code": 404, "error": f"策略 {key} 不存在"}), 404

    result = {
        "key": meta.key,
        "name": meta.name,
        "description": meta.description,
        "logic_summary": getattr(meta, "logic_summary", ""),
        "version": meta.version,
        "timeframe": meta.timeframe,
        "kind": meta.kind,
        "default_params": meta.default_params,
        "builtin": loader.is_builtin(key),
    }
    return jsonify({"code": 200, "data": result})


@strategy_bp.route("/<key>/meta", methods=["PUT"])
def update_strategy_meta(key: str) -> Response:
    """更新策略说明和参数

    请求: {"name": "...", "description": "...", "default_params": {...}, ...}
    未传的字段保持原值，更新后写回 meta.json 并刷新内存缓存。
    """
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    if meta is None:
        return jsonify({"code": 404, "error": f"策略 {key} 不存在"}), 404

    body = request.get_json(silent=True) or {}

    # 从内存 meta 构造当前值（内置策略无独立 meta.json 文件，只刷内存）
    current = {
        "name": meta.name,
        "description": meta.description,
        "version": meta.version,
        "timeframe": meta.timeframe,
        "kind": meta.kind,
        "default_params": dict(meta.default_params),
    }

    # 合并更新
    for field in ("name", "description", "logic_summary", "timeframe", "kind"):
        if field in body:
            current[field] = body[field]

    if "default_params" in body:
        current["default_params"] = body["default_params"]

    # 刷新内存缓存
    updated_meta = StrategyMeta(
        key=key,
        name=current.get("name", meta.name),
        description=current.get("description", meta.description),
        version=current.get("version", meta.version),
        timeframe=current.get("timeframe", meta.timeframe),
        kind=current.get("kind", meta.kind),
        default_params=current.get("default_params", meta.default_params),
    )
    loader._metas[key] = updated_meta

    return jsonify({"code": 200, "data": {"key": key}})


# ── 策略回测 ──

@strategy_bp.route("/backtest", methods=["POST"])
def strategy_backtest() -> Response:
    """执行策略回测

    请求:
        {"strategy_key": "macd-box", "stock_code": "600519.SH",
         "count": 240, "cash": 100000, "params": {...}}
    """
    body = request.get_json(silent=True) or {}
    strategy_key = body.get("strategy_key", "")
    stock_code = body.get("stock_code", "")
    count = body.get("count", 240)
    cash = body.get("cash", 100000.0)
    params = body.get("params")

    if not strategy_key:
        return jsonify({"code": 400, "error": "strategy_key 必填"}), 400
    if not stock_code:
        return jsonify({"code": 400, "error": "stock_code 必填"}), 400

    try:
        from client.services.backtester import Backtester
        bt = Backtester()
        result = bt.run(
            strategy_key=strategy_key,
            stock_code=stock_code,
            count=count,
            cash=cash,
            params=params,
        )
        if "error" in result:
            return jsonify({"code": 400, "error": result["error"]}), 400
        # 73-SPEC 回测订单特征落库（失败不阻断回测，run_id 供前端/追踪）
        from client.services.backtest_order_store import save_backtest
        run_id = save_backtest(result)
        if run_id is None:
            result = {**result, "storage_error": "本次回测归档失败，无法记录净值快照，请重试回测"}
        return jsonify({"code": 200, "data": {**result, "run_id": run_id}})
    except ValueError as e:
        return jsonify({"code": 400, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"code": 500, "error": f"回测失败: {e}"}), 500


# ── 策略选股（全市场扫描）──

@strategy_bp.route("/scan/supported", methods=["GET"])
def strategy_scan_supported() -> Response:
    """支持选股的策略 key 列表（前端据此决定「策略选股」tab 是否可用）"""
    from client.services.strategy_scanner import supported_strategies
    return jsonify({"code": 200, "data": supported_strategies()})


@strategy_bp.route("/scan", methods=["POST"])
def strategy_scan() -> Response:
    """全市场选股扫描（同步；全市场约 15-20 秒）

    请求:
        {"strategy_key": "golden-pit", "lookback_days": 5,
         "bar_days": 150, "params": {...}, "codes": ["600519.SH"]}
    """
    body = request.get_json(silent=True) or {}
    strategy_key = body.get("strategy_key", "")
    if not strategy_key:
        return jsonify({"code": 400, "error": "strategy_key 必填"}), 400

    try:
        from client.services.strategy_scanner import scan_market
        result = scan_market(
            strategy_key,
            lookback_days=int(body.get("lookback_days", 5)),
            bar_days=int(body.get("bar_days", 150)),
            params=body.get("params"),
            codes=body.get("codes"),
        )
        if "error" in result:
            return jsonify({"code": 400, "error": result["error"],
                            "supported": result.get("supported", [])}), 400
        return jsonify({"code": 200, "data": result})
    except Exception as e:
        return jsonify({"code": 500, "error": f"选股失败: {e}"}), 500
