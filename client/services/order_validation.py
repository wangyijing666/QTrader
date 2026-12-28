"""下单参数校验与规范化（六轮 P0-3）

**背景**：`client/tools/trade_tools.py` 的 `place_order` 工具描述曾向模型承诺
「股票代码支持 6 位自动识别」与「qty 必须是 100 的整数倍」，但实现只做了
`strip()` 和 `qty > 0` —— 既无代码规范化、也无整手校验、也无金额上限与资金
校验。在 `trade.ai_order_mode=direct` 下，模型一次误判即可直接成交。

本模块把校验收敛到**单一入口**，供两条下单路径共用，避免只堵住 AI 工具而
漏掉 REST 提案入口：

- AI 工具路径：`client/tools/trade_tools.py::place_order`
- REST 提案路径：`client/services/order_proposal.py::create_proposal`

校验分两层：
1. `validate_order` —— 纯静态校验（代码/方向/数量/整手/限额），不依赖外部资源，
   可单测、可离线跑。
2. `check_order_feasibility` —— 尽力而为的资金/持仓校验。**能确定不足则拦截；
   数据源不可用时不拦截**（外部通道最终仍会拒绝，此处是纵深防御而非唯一防线）。
"""
from __future__ import annotations

import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

# ── 硬上限默认值（可被 settings.yaml 的 trade.* 覆盖）──
DEFAULT_MAX_ORDER_QTY = 100_000         # 单笔最大股数（1000 手）
DEFAULT_MAX_ORDER_AMOUNT = 1_000_000.0  # 单笔最大金额（元）
MAX_PRICE = 100_000.0                   # 价格合理性上限（元/股）

# A 股一手 = 100 股（与 AShareSizer 一致）
LOT_SIZE = 100


def _trade_cfg() -> dict[str, Any]:
    """读取 settings.yaml 的 trade 节（统一走 client/services/app_config）"""
    from client.services.app_config import trade_config
    return trade_config()


def order_limits() -> tuple[int, float]:
    """(max_qty, max_amount) —— 配置缺失时用默认值"""
    cfg = _trade_cfg()
    try:
        max_qty = int(cfg.get("max_order_qty", DEFAULT_MAX_ORDER_QTY))
    except (TypeError, ValueError):
        max_qty = DEFAULT_MAX_ORDER_QTY
    try:
        max_amount = float(cfg.get("max_order_amount", DEFAULT_MAX_ORDER_AMOUNT))
    except (TypeError, ValueError):
        max_amount = DEFAULT_MAX_ORDER_AMOUNT
    return max(max_qty, 0), max(max_amount, 0.0)


def limits_config_error() -> str:
    """限额配置被写成 0/负数/非数字时的错误说明（fail-closed）

    原实现的判定是 `if max_qty and qty > max_qty` —— 配置值 0 会让整条上限
    被**静默跳过**，等于把"配置写错"翻译成"关闭风控"。风控开关不应该由一次
    手滑的 0 决定，故显式报错并拒绝下单。
    """
    cfg = _trade_cfg()
    for key, default in (("max_order_qty", DEFAULT_MAX_ORDER_QTY),
                         ("max_order_amount", DEFAULT_MAX_ORDER_AMOUNT)):
        if key not in cfg or cfg.get(key) is None:
            continue
        try:
            val = float(cfg[key])
        except (TypeError, ValueError):
            return (f"settings.yaml 的 trade.{key}={cfg[key]!r} 不是数字，"
                    f"为避免风控被静默关闭，本次下单被拒绝")
        if not math.isfinite(val) or val <= 0:
            return (f"settings.yaml 的 trade.{key}={cfg[key]!r} 非法（必须为 > 0 的"
                    f"有限数字），为避免风控被静默关闭，本次下单被拒绝")
    return ""


def validate_order(stock_code: Any, side: Any, qty: Any,
                   price: Any = 0.0) -> dict[str, Any]:
    """静态校验并规范化下单参数

    Returns:
        成功：`{"ok": True, "stock_code": str, "side": str, "qty": int, "price": float}`
        失败：`{"ok": False, "error": str}`（error 为模型可读中文，含修正提示）
    """
    from client.services.data_source import normalize_stock_code

    # ── 股票代码：6 位自动补后缀（描述承诺的行为，此前未实现）──
    raw_code = str(stock_code or "").strip()
    if not raw_code:
        return {"ok": False, "error": "缺少参数: stock_code"}
    code = normalize_stock_code(raw_code)
    if not code:
        return {"ok": False,
                "error": f"无法识别股票代码: {raw_code}。请传 6 位代码"
                         f"（如 600519）或带市场后缀（如 600519.SH）"}

    # ── 买卖方向 ──
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("buy", "sell"):
        return {"ok": False,
                "error": f"side 必须为 buy 或 sell，收到: {side!r}"}

    # ── 数量：整数 + 100 股整数倍 + 上限 ──
    # NaN/Infinity 防护：float("nan") 与任何比较都返回 False，会一路绕过
    # `qty > 0` / `price < 0` / `amount > max_amount` 三道闸门；`int(nan)` 会抛
    # ValueError 被拦，但 `float("nan")` 作为 price（模型输出 `"price": "nan"`）
    # 会静默通过并把 NaN 传到下单接口。统一用 isfinite 显式拒绝。
    try:
        qty_f = float(qty)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"qty 必须为整数，收到: {qty!r}"}
    if not math.isfinite(qty_f) or qty_f != int(qty_f):
        return {"ok": False, "error": f"qty 必须为整数，收到: {qty!r}"}
    qty_int = int(qty_f)
    if qty_int <= 0:
        return {"ok": False, "error": f"qty 必须大于 0，收到: {qty_int}"}
    if qty_int % LOT_SIZE != 0:
        return {"ok": False,
                "error": f"qty 必须是 {LOT_SIZE} 的整数倍（A 股一手 = "
                         f"{LOT_SIZE} 股），收到: {qty_int}"}

    max_qty, max_amount = order_limits()
    # 配置写错（0/负数/非数字）→ 拒绝，而不是"静默关闭风控"（见 limits_config_error）
    cfg_err = limits_config_error()
    if cfg_err:
        return {"ok": False, "error": cfg_err}
    if max_qty and qty_int > max_qty:
        return {"ok": False,
                "error": f"qty 超过单笔上限 {max_qty} 股，收到: {qty_int}"
                         f"（如需调整请改 settings.yaml 的 trade.max_order_qty）"}

    # ── 价格：先转换再比较（原实现先比较后转换，合法字符串价格被误判）──
    try:
        price_f = float(price) if price not in (None, "") else 0.0
    except (TypeError, ValueError):
        return {"ok": False, "error": f"price 必须为数字，收到: {price!r}"}
    if not math.isfinite(price_f):
        return {"ok": False, "error": f"price 必须为有限数字，收到: {price!r}"}
    if price_f < 0:
        return {"ok": False, "error": f"price 不能为负，收到: {price_f}"}
    if price_f >= MAX_PRICE:
        return {"ok": False, "error": f"price 超出合理范围: {price_f}"}

    # ── 单笔金额上限（仅当为限价单时可知金额）──
    if price_f > 0 and max_amount:
        amount = price_f * qty_int
        if amount > max_amount:
            return {"ok": False,
                    "error": f"单笔金额 {amount:.2f} 元超过上限 {max_amount:.2f} 元"
                             f"（如需调整请改 settings.yaml 的 trade.max_order_amount）"}

    return {"ok": True, "stock_code": code, "side": side_norm,
            "qty": qty_int, "price": price_f}


def check_order_feasibility(src: Any, stock_code: str, side: str, qty: int,
                            price: float = 0.0) -> dict[str, Any]:
    """尽力而为的资金/持仓校验（数据源不可用时不拦截）

    Returns:
        `{"ok": True}` 或 `{"ok": False, "error": str}`
    """
    if src is None:
        return {"ok": True}
    try:
        if side == "buy":
            return _check_buy(src, stock_code, qty, price)
        return _check_sell(src, stock_code, qty)
    except Exception as e:  # noqa: BLE001 — 查不到可用资金/持仓时不拦截，
        # 由券商侧最终裁决；此处记录以便排查「为什么没拦住」。
        logger.warning("[下单校验] 资金/持仓校验跳过（数据源异常）: %s", e)
        return {"ok": True}


def _is_number(v: Any) -> bool:
    """真实数值（排除 bool 与 MagicMock 之类的伪数值对象）

    这是「尽力而为」校验的关键前提：只有数据源返回**结构良好**的数值时才
    据此拦截。若上游返回 mock/异常对象，宁可放行交由券商裁决，也不能因为
    一个假数值把合法下单拦掉。
    """
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_buy(src: Any, stock_code: str, qty: int,
               price: float) -> dict[str, Any]:
    """买单：可用资金是否足够（限价单按 price，市价单按现价估算）"""
    if qty <= 0:
        return {"ok": False, "error": "qty 必须大于 0"}

    est_price = price
    if not _is_number(est_price) or est_price <= 0:
        # 市价单：取现价估算
        quote = src.get_realtime_quote(stock_code)
        if not isinstance(quote, dict):
            return {"ok": True}      # 结构不可用 → 不拦截
        last = quote.get("last_price")
        if not _is_number(last) or float(last) <= 0:
            return {"ok": True}
        est_price = float(last)
    if est_price <= 0:
        return {"ok": True}          # 无法估值 → 不拦截

    asset = src.get_account_info()
    if not isinstance(asset, dict):
        return {"ok": True}          # 结构不可用 → 不拦截
    available = asset.get("cash")
    if available is None:
        available = asset.get("available_cash")
    if not _is_number(available):
        return {"ok": True}          # 数据源未提供可用资金 → 不拦截

    available_f = float(available)
    need = est_price * qty
    if need > available_f:
        return {"ok": False,
                "error": f"可用资金不足：需要约 {need:.2f} 元"
                         f"（{est_price:.2f} × {qty} 股），可用 {available_f:.2f} 元"}
    return {"ok": True}


def _check_sell(src: Any, stock_code: str, qty: int) -> dict[str, Any]:
    """卖单：可卖数量是否足够（T+1 约束下的可用持仓）"""
    positions = src.get_positions()
    if not isinstance(positions, list):
        return {"ok": True}          # 结构不可用 → 不拦截
    for p in positions:
        if not isinstance(p, dict):
            continue
        code = str(p.get("stock_code") or "")
        if code.split(".")[0] != stock_code.split(".")[0]:
            continue
        # 数据源 get_positions() 的可用数量字段为 "can_use_volume"
        raw = p.get("can_use_volume")
        if raw is None:
            raw = p.get("available")
        if raw is None:
            raw = p.get("volume")
        if not _is_number(raw):
            return {"ok": True}      # 字段不可用 → 不拦截
        can_use = int(float(raw))
        if qty > can_use:
            return {"ok": False,
                    "error": f"可卖数量不足：{stock_code} 可卖 {can_use} 股，"
                             f"委托 {qty} 股（T+1：当日买入部分不可卖）"}
        return {"ok": True}
    return {"ok": False,
            "error": f"未持有 {stock_code}，无法卖出 {qty} 股"}
