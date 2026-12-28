"""统一撮合口径 — 单一真源（spec 65）

让**回测、模拟盘实时、模拟盘历史回放**共用同一套撮合规则：
- 费用：`calc_fees`（佣金最低 5 元 + 双向过户费 + 卖出印花税，费率取自 settings.yaml `trade` 节）
- 涨跌停：`limit_prices`（前收 × 板块阈值，四舍五入到分）
- 停牌：`is_suspended`（成交量 ≤ 0）
- T+1：`sellable_qty`（持仓 − 当日买入，允许有底仓做 T）
- 数量：`resolve_qty`（比例 qty_pct / 固定金额 amount 两种策略）
- 取价：`pick_price`（买用卖一、卖用买一，无盘口回退最新价）

各处只在"数量策略 / 取价策略"上按场景插拔，费用与 T+1 / 涨跌停 / 停牌口径统一。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
from typing import Any, Optional

# ── 数量策略常量 ──

QTY_MODE_PCT = "qty_pct"       # 按现金比例买入（回测默认）
QTY_MODE_AMOUNT = "amount"     # 按固定金额买入（模拟盘默认，约 1 万元/笔）
QTY_MODE_KELLY = "kelly"       # 75-SPEC：凯利仓位（按胜率/盈亏比，半凯利折算）
QTY_MODE_PT = "pt"             # 75-SPEC：价格位置仓位（越贴一年低点越重）
# 注（75-SPEC 盘点）：abu 式"波动反比 atr_position"未再加——既有 AShareSizer
# mode="atr"（海龟单位 = 价值×risk_pct/ATR）已覆盖该语义且更成熟。

# ── 取价策略常量 ──

PRICE_NEXT_OPEN = "next_open"  # 回测：信号 bar 收盘 → 次 bar 开盘成交
PRICE_ORDERBOOK = "orderbook"  # 模拟实时：买一/卖一
PRICE_LAST = "last"            # 回退：最新价/收盘价


# ── 费用 ──

def _rates() -> dict[str, float]:
    """从 settings.yaml 的 trade 节解析费率（缺失/非法 → 内置默认）"""
    from client.services.app_config import trade_config
    cfg = trade_config()

    def _num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "commission": _num("commission_rate", 0.00028),
        "stamp_duty": _num("stamp_tax_rate", 0.0005),
        "transfer_fee": _num("transfer_fee_rate", 1e-5),
        "min_commission": _num("min_commission", 5.0),
    }


def calc_fees(price: float, qty: int, is_sell: bool, *,
              commission_rate: Optional[float] = None,
              stamp_duty: Optional[float] = None,
              transfer_fee: Optional[float] = None,
              min_commission: Optional[float] = None) -> float:
    """一笔委托的 A 股费用（保留 2 位小数）。

    买入 = max(额 × 佣金率, 最低佣金) + 额 × 过户费率
    卖出 = 上述 + 额 × 印花税率

    费率默认取 settings.yaml `trade` 节；显式参数可覆盖（供回测"交易成本"下拉按笔指定）。

    Args:
        price: 成交价
        qty: 成交股数
        is_sell: 是否卖出（卖出加印花税）
    """
    r = _rates()
    comm_rate = r["commission"] if commission_rate is None else float(commission_rate)
    stamp_rate = r["stamp_duty"] if stamp_duty is None else float(stamp_duty)
    transfer_rate = r["transfer_fee"] if transfer_fee is None else float(transfer_fee)
    min_comm = r["min_commission"] if min_commission is None else float(min_commission)
    amount = abs(float(price) * float(qty))
    commission = max(amount * comm_rate, min_comm)
    transfer = amount * transfer_rate
    stamp = amount * stamp_rate if is_sell else 0.0
    return round(commission + transfer + stamp, 2)


# ── 涨跌停 / 停牌 ──

def limit_prices(pre_close: float, code: str) -> tuple[float, float]:
    """(涨停价, 跌停价)：前收 × (1 ± 板块阈值)，四舍五入到分。

    板块阈值复用 `market_service.limit_pct`（主板 10% / 创业板·科创板 20% / 北交所 30%）。
    """
    from client.services.market_service import limit_pct
    pre = float(pre_close)
    if not isfinite(pre) or pre <= 0:
        return 0.0, 0.0
    pct = limit_pct(code or "")
    # 普通 A 股以分为单位做整数运算，避免二进制浮点把半分钱舍错方向。
    cents = round(pre * 100)
    if cents / 100 == pre:
        up = (cents * (100 + pct) + 50) // 100
        down = (cents * (100 - pct) + 50) // 100
    else:
        # 复权等场景可能存在分以下精度，先计算涨跌幅再取整。
        exact = Decimal(str(pre))
        up = int((exact * (100 + pct)).to_integral_value(rounding=ROUND_HALF_UP))
        down = int((exact * (100 - pct)).to_integral_value(rounding=ROUND_HALF_UP))
    # 限价与前收至少相差一档，跌停价不低于一档。
    return max(up, cents + 1) / 100, max(1, min(down, cents - 1)) / 100


def quote_limit_prices(code: str, pre_close: Optional[float], up_stop: Any, down_stop: Any) -> tuple[float, float]:
    """盘口有完整有效的涨跌停价时优先使用，否则只有前收可支持常规板块计算。"""
    if up_stop and down_stop:
        upper, lower = float(up_stop), float(down_stop)
        if isfinite(upper) and 0 < lower < upper:
            return upper, lower
    return limit_prices(pre_close, code) if pre_close else (0.0, 0.0)


def is_suspended(volume: Any) -> bool:
    """停牌判定：成交量 ≤ 0（无法解析视为未停牌）"""
    try:
        return float(volume) <= 0
    except (TypeError, ValueError):
        return False


# ── T+1 ──

def sellable_qty(position_qty: int, today_bought: int) -> int:
    """T+1 可卖量 = max(0, 持仓 − 当日买入)，允许"有底仓做 T"。"""
    return max(0, int(position_qty) - int(today_bought))


# ── 数量策略 ──

def kelly_pct(win_rate: Any, profit_ratio: Any, scale: float = 0.5,
              min_pct: float = 5.0, pos_max: float = 75.0) -> float:
    """凯利仓位百分比：f = p − (1−p)/b（胜率 p、盈亏比 b），按 scale 折算（默认半凯利）

    输入非法（胜率∉(0,1) / 盈亏比 ≤0）或 f ≤ 0（无正期望）→ min_pct 保底；
    结果 clamp 到 [min_pct, pos_max]。
    """
    try:
        p = float(win_rate) / 100.0
        b = float(profit_ratio)
    except (TypeError, ValueError):
        return min_pct
    if not (0.0 < p < 1.0) or b <= 0:
        return min_pct
    f = p - (1.0 - p) / b
    if f <= 0:
        return min_pct
    return min(max(f * 100.0 * scale, min_pct), pos_max)


def pt_pct(price: Any, year_high: Any, year_low: Any,
           min_pct: float = 5.0, pos_max: float = 75.0) -> float:
    """价格位置仓位：现价越贴近一年低点仓位越高（线性插值）

    pos = (year_high − price) / (year_high − year_low) ∈ [0,1]
    （1 = 贴一年低点）；pct = min_pct + (pos_max − min_pct) × pos。
    区间非法（hi ≤ lo）/ 价格非法 → min_pct 保底。
    """
    try:
        hi, lo, p = float(year_high), float(year_low), float(price)
    except (TypeError, ValueError):
        return min_pct
    if hi <= lo or p <= 0:
        return min_pct
    pos = min(max((hi - p) / (hi - lo), 0.0), 1.0)
    return round(min_pct + (pos_max - min_pct) * pos, 4)


def resolve_qty(mode: str, price: float, *, cash: float = 0.0,
                qty_pct: Optional[float] = None,
                amount: Optional[float] = None,
                win_rate: Optional[float] = None,
                profit_ratio: Optional[float] = None,
                kelly_scale: float = 0.5,
                year_high: Optional[float] = None,
                year_low: Optional[float] = None,
                min_pct: float = 5.0,
                pos_max: float = 75.0) -> int:
    """买入数量（整手 100 股，向下取整）；价 ≤ 0 返回 0。

    mode='qty_pct'：floor(cash × qty_pct% / 价 / 100) × 100
    mode='amount' ：floor(amount / 价 / 100) × 100
    mode='kelly'  ：凯利仓位（win_rate/profit_ratio → kelly_pct）按 cash 比例
    mode='pt'     ：价格位置仓位（year_high/year_low → pt_pct）按 cash 比例
    """
    if price <= 0:
        return 0
    if mode == QTY_MODE_AMOUNT:
        budget = Decimal(str(amount or 0))
    else:
        if mode == QTY_MODE_KELLY:
            pct = kelly_pct(win_rate, profit_ratio, kelly_scale, min_pct, pos_max)
        elif mode == QTY_MODE_PT:
            pct = pt_pct(price, year_high, year_low, min_pct, pos_max)
        else:
            pct = qty_pct or 0.0
        budget = Decimal(str(cash)) * Decimal(str(pct)) / 100
    # 先按十进制算一手成本，再整除。浮点连除会把刚好够一手的 109 / 1.09 算成 99.999… 股。
    return int(budget // (Decimal(str(price)) * 100)) * 100


# ── 取价 ──

def pick_price(side: str, price_map: Optional[dict], fallback: float) -> float:
    """按盘口取成交价：买用卖一、卖用买一；无盘口 / 值 ≤ 0 回退 fallback。

    price_map 形如 {"buy": 卖一, "sell": 买一, "last": 最新}。
    """
    pm = price_map or {}
    key = "buy" if side == "buy" else "sell"
    p = pm.get(key)
    try:
        if p is not None and float(p) > 0:
            return float(p)
    except (TypeError, ValueError):
        pass
    try:
        return float(fallback or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ── 价格合法化 / 订单键（80-SPEC）──

def round_to_tick(price: Any, tick: float = 0.01, *, direction: str = "round") -> float:
    """按最小变动价位取整（Decimal 量化，规避浮点误差；vnpy round_to 契约）

    direction: "round" 四舍五入 / "floor" 向下 / "ceil" 向上。
    价格 ≤ 0 或不可解析返回 0.0。A 股默认 tick=0.01。
    """
    from decimal import ROUND_CEILING, ROUND_FLOOR
    try:
        p = Decimal(str(float(price)))
    except (TypeError, ValueError):
        return 0.0
    if p <= 0:
        return 0.0
    t = Decimal(str(tick))
    rounding = {"floor": ROUND_FLOOR, "ceil": ROUND_CEILING}.get(direction, ROUND_HALF_UP)
    return float((p / t).to_integral_value(rounding=rounding) * t)


def order_key(gateway: str, orderid: Any) -> str:
    """订单复合唯一键 "{gateway}.{orderid}"（vnpy vt_orderid 同构）

    来源命名空间 + 本地 ID：多通道（qmt/模拟盘/未来实盘）订单 ID 不冲突。
    """
    return f"{(gateway or '').strip()}.{orderid}"
