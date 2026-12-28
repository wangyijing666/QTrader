"""
交易类 Action 工具集

LLM 可通过这些工具查询账户资产/持仓，并为下单、撤单请求生成交易告警。
本模块不提交真实订单，也不执行真实撤单。
"""
from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal

from client.tools.deps import _get_source
from client.tools.deps import as_str, normalize_code_or_raw

logger = logging.getLogger(__name__)


def get_portfolio(
    scope: Annotated[str, "查询范围：asset/positions/summary/all(默认)"] = "all",
) -> dict:
    """查询账户资产、持仓、摘要

    适用：查询本人资金、持仓、盈亏，或用户明确要求按本人持仓评估风险与仓位。
    用户只要求实盘下单或撤单时，直接说明交易能力边界。
    只有明确返回空持仓列表才表示空仓；摘要或持仓不可读时返回查询失败。
    """
    scope = str(scope or "").strip().lower()
    # 六轮 P1-9：原先 scope 非法时所有分支都不命中，静默返回 {"data": {}} ——
    # 模型会把它解读为「账户无资金/无持仓」并据此下结论。改为显式报错。
    valid_scopes = ("asset", "positions", "summary", "all")
    if scope not in valid_scopes:
        return {"error": f"不支持的 scope: {scope!r}，"
                         f"支持: {', '.join(valid_scopes)}"}

    svc = _get_source()
    result = {}
    source_times: dict[str, str | None] = {}

    if scope in ("asset", "all"):
        info = svc.get_account_info()
        if info is None:
            return {"error": "未取得账户信息", "reason_code": "portfolio_asset_unavailable"}
        result["asset"] = info
        source_times["asset"] = info.get("source_read_at")

    if scope in ("positions", "all"):
        if hasattr(type(svc), "get_positions_with_time"):
            positions, source_times["positions"] = svc.get_positions_with_time()
        else:
            positions, source_times["positions"] = svc.get_positions(), None
        if positions is None:
            return {"error": "未取得持仓明细，无法判断是否持有", "reason_code": "portfolio_positions_unavailable"}
        result["positions"] = positions

    if scope in ("summary", "all"):
        summary = svc.get_portfolio_summary()
        if summary is None or summary.get("positions_ok") is False:
            return {"error": "未取得完整的组合摘要", "reason_code": "portfolio_summary_unavailable"}
        # 逐笔成交由专用查询工具读取，持仓摘要不透出页面展开明细。
        result["summary"] = {key: value for key, value in summary.items() if key != "holding_rows"}
        times = {"asset": None, "positions": None, **(summary.get("source_read_times") or {})}
        source_times.update({f"summary.{key}": value for key, value in times.items()})

    return {"data": result, "source_read_times": source_times}


def _today_activity(kind: Literal["order", "deal"]) -> dict[str, Any]:
    """调用已核验的账户数据层，保留成功空结果和读取失败的区别。"""
    label = "委托" if kind == "order" else "成交"
    try:
        return {"data": _get_source().get_trade_activity(kind)}
    except (ConnectionError, NotImplementedError):
        return {"error": f"今日{label}记录不可用，请检查 QMT 账户和连接。",
                "reason_code": f"qmt_{kind}_unavailable"}


def get_today_orders() -> dict[str, Any]:
    """只读查询配置账户在北京时间今天的委托、成交量及状态，不受理撤单。"""
    return _today_activity("order")


def get_today_deals() -> dict[str, Any]:
    """只读查询配置账户在北京时间今天已经发生的买卖成交，不包含委托。"""
    return _today_activity("deal")


def place_order(
    stock_code: Annotated[str, "股票代码，6位自动识别（600519）或带后缀（600519.SH）", "required"] = "",
    side: Annotated[str, "买卖方向：buy/sell", "required"] = "",
    qty: Annotated[int, "数量（股），必须是100的整数倍", "required"] = 0,
    price: Annotated[float, "限价价格，传0则用市价"] = 0.0,
    stock_name: Annotated[str, "股票名称（可选）"] = "",
) -> dict:
    """生成下单告警，不提交任何真实订单

    适用：用户要求买入、卖出、加仓、减仓时给出明确的人工处理提示
    约束：qty 必须是 100 的整数倍；受单笔数量/金额上限约束
    示例：买入100股茅台、卖出500股贵州茅台
    """
    stock_name = str(stock_name or "").strip()

    from client.services.order_validation import validate_order
    v = validate_order(stock_code, side, qty, price)
    if not v.get("ok"):
        return {"error": v["error"]}

    return {
        "data": {
            "alert_type": "order",
            "status": "alert_only",
            "stock_code": v["stock_code"],
            "stock_name": stock_name,
            "side": v["side"],
            "qty": v["qty"],
            "price": v["price"],
        },
        "note": "当前系统未接入实盘交易，已生成下单告警，不会提交订单；请在券商客户端手动处理",
    }


def cancel_order(
    order_id: Annotated[str, "订单 ID（可选）"] = "",
) -> dict:
    """生成撤单告警，不执行任何真实撤单"""
    return {
        "data": {
            "alert_type": "cancel",
            "status": "alert_only",
            "order_id": as_str(order_id),
        },
        "note": "当前系统未接入实盘交易，已生成撤单告警，不会提交撤单；请在券商客户端手动处理",
    }


# ── 交易计划生成/落库 ──


def _plan_row_to_dict(row: dict) -> dict:
    """把 `trade_plan` 表的一行转成模型可读结构

    `plan_json` 是生成时存的 JSON 字符串（目标仓位/止盈/止损/加仓），
    与前端确认卡同一份数据；解析失败时保留基本信息，不让整条记录消失。
    """
    plan: dict = {}
    raw = row.get("plan_json") or ""
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                plan = parsed
        except (ValueError, TypeError):
            logger.warning("[trade_tools] plan_json 解析失败: %r", str(raw)[:100])

    def _num(value: Any) -> Any:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "stock_code": row.get("stock_code", ""),
        "stock_name": row.get("stock_name", ""),
        "status": row.get("status", ""),
        "plan_date": str(row.get("plan_date") or ""),
        "expires_at": str(row.get("expires_at") or ""),
        "plan_version_id": row.get("plan_version_id"),
        "action": row.get("action", ""),
        "confidence": row.get("confidence"),
        "reason": row.get("reason", ""),
        "risk": row.get("risk", ""),
        "position_ratio": _num(row.get("position_ratio")),
        "profit_ratio": _num(row.get("profit_ratio")),
        "market_env_label": row.get("market_env_label", ""),
        "target_weight": plan.get("target_weight"),
        "take_profit": plan.get("take_profit") or [],
        "stop_loss": plan.get("stop_loss") or [],
        "add_plan": plan.get("add_plan") or [],
        "updated_at": str(row.get("updated_at") or ""),
    }


def get_trade_plan(
    code: Annotated[str, "股票代码，如 002409.SZ；留空返回全部生效计划"] = "",
) -> dict:
    """读取当前生效计划，或查询指定股票没有生效计划的原因。

    单股：plan_status 区分 active、not_found、expired、executed、cancelled。
    仅 active 返回计划正文；其他状态的 data 为 null，过期时提供 expires_at。
    留空只列生效计划；空结果正常。数据库读取异常返回 error。
    示例：我的交易计划是什么 / 002409 的计划有没有止盈止损
    """
    code = normalize_code_or_raw(code)

    from client.services.trade_plan import query_plans

    try:
        rows = query_plans(status="all", limit=1, stock_code=code) if code else (
            query_plans(status="active", limit=200)
        )
    except Exception:  # noqa: BLE001 — 不向用户暴露数据库内部细节
        logger.exception("[trade_tools] 读取交易计划失败")
        return {"error": "读取交易计划失败：数据库暂不可用或查询出错。", "error_code": "plan_db_read_failed"}

    if not code:
        return {"data": [_plan_row_to_dict(row) for row in rows]}
    if not rows:
        return {"data": None, "plan_status": "not_found", "note": f"{code} 未找到已保存的交易计划。"}
    row = rows[0]
    status = row["status"]
    if status == "active":
        if not row.get("expires_at"):
            return {"error": "读取交易计划失败：生效计划缺少到期时间。", "error_code": "plan_expiry_missing"}
        return {"data": _plan_row_to_dict(row), "plan_status": status}
    if status == "expired":
        if not row.get("expires_at"):
            return {"error": "读取交易计划失败：过期计划缺少到期时间。", "error_code": "plan_expiry_missing"}
        expires_at = str(row["expires_at"])
        return {"data": None, "plan_status": status, "expires_at": expires_at,
                "note": f"{code} 的交易计划已过期（截止 {expires_at}，北京时间）。"}
    labels = {"executed": "已标记执行", "cancelled": "已作废"}
    if status in labels:
        return {"data": None, "plan_status": status, "note": f"{code} 的最近一份交易计划{labels[status]}。"}
    return {"error": "读取交易计划失败：计划状态无效。", "error_code": "plan_status_invalid"}


def register(manager: Any) -> int:
    """将本模块的 Action 注册到 ActionManager"""
    manager.register(get_portfolio, category="account_plans", tags=["trading", "account", "positions"])
    manager.register(place_order, category="account_plans", tags=["trading", "order"])
    manager.register(cancel_order, category="account_plans", tags=["trading", "order"])
    manager.register(get_trade_plan, category="account_plans", tags=["trading", "plan"])
    manager.register(get_today_orders, category="account_plans", tags=["trading", "account"])
    manager.register(get_today_deals, category="account_plans", tags=["trading", "account"])
    return 6
