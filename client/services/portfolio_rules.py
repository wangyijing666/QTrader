"""组合级风控 — 大盘止损 / 总仓上限 / 日亏损熔断（spec 06-01 §2.5 / §2.6）

规则从 settings.yaml `risk` 节读取（缺省 `market_stoploss.enabled=false`，不改变现有行为）：

```yaml
risk:
  market_stoploss:
    enabled: false
    index_code: "000300.SH"
    lookback_days: 5
    threshold_pct: -8.0
  total_position_cap: 0.9
  daily_loss_circuit_pct: 0.05
```

- **大盘止损**：指数近 N 日累计涨跌幅 ≤ 阈值 → 触发，拦截所有买入。
- **总仓上限**：`(持仓市值 + 本笔买入) / 总资产 > cap` → 拒绝该笔买入。
- **日亏损熔断**：当日亏损比例 ≥ 阈值 → 当日禁止买入（次日自动解除）。
- **风险资本**：模拟盘无现金池，使用 risk.account_capital 作为单股/总仓比例的分母。
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_RULES: dict[str, Any] = {
    "account_capital": 100000.0,
    "market_stoploss": {
        "enabled": False, "index_code": "000300.SH",
        "lookback_days": 5, "threshold_pct": -8.0,
    },
    "total_position_cap": 0.9,
    "daily_loss_circuit_pct": 0.05,
}


def load_rules() -> dict[str, Any]:
    """从 settings.yaml `risk` 节加载规则（缺省用 DEFAULT_RULES，不启停现有行为）"""
    try:
        from client.services.app_config import section
        cfg = section("risk") or {}
    except Exception as e:  # noqa: BLE001 — 配置不可读时退回默认（不阻断）
        logger.warning("读取 risk 配置失败，使用默认: %s", e)
        cfg = {}
    rules = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_RULES.items()}
    for k, v in cfg.items():
        if v is None:
            continue
        if k == "market_stoploss" and isinstance(v, dict):
            rules["market_stoploss"].update(v)
        else:
            rules[k] = v
    return rules


def _decimal(value: Any, field: str) -> Decimal:
    """保留行情与配置中原有的十进制精度，拒绝布尔值、空值和非有限数。"""
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field}必须为有限数字") from exc
    if not number.is_finite():
        raise ValueError(f"{field}必须为有限数字")
    return number


def market_stoploss_triggered(rules: dict[str, Any], kline_fn: Callable[[str, int], list[Any] | None],
                              *, require_complete: bool = False) -> bool:
    """大盘止损判定。

    Args:
        rules: load_rules() 结果
        kline_fn: 由调用方核对真实交易日与可见时间，返回按日期升序的指数收盘点位。
        require_complete: 交易入口须启用完整窗口核查，缺少 N+1 个收盘点位或读取失败时抛出 ValueError。
            独立判断沿用原有接口，允许仅提供已核实的两个端点。未能读取时记录警告并返回 False。

    Returns:
        True = 触发（拦截买入）
    """
    ms = rules.get("market_stoploss", {})
    if not isinstance(ms, dict) or type(ms.get("enabled", False)) is not bool:
        raise ValueError("大盘止损启用开关必须为布尔值")
    if not ms.get("enabled"):
        return False
    idx = ms.get("index_code", "000300.SH")
    days = _decimal(ms.get("lookback_days", 5), "大盘止损回看天数")
    if days <= 0 or days != days.to_integral_value():
        raise ValueError("大盘止损回看天数必须为正整数")
    lookback = int(days)
    threshold = _decimal(ms.get("threshold_pct", -8.0), "大盘止损百分数")
    try:
        closes = kline_fn(idx, lookback)
    except Exception as exc:
        if require_complete:
            raise ValueError(f"大盘止损无法读取指数 {idx} 的收盘序列") from exc
        logger.warning("大盘止损未取得指数收盘序列，无法确认触发：%s", type(exc).__name__)
        return False
    if closes is not None and not isinstance(closes, (list, tuple)):
        raise ValueError("指数收盘点位必须为序列")
    if require_complete and (not closes or len(closes) != lookback + 1):
        raise ValueError(f"大盘止损需要指数 {idx} 的连续 {lookback + 1} 个交易日收盘点位")
    if not closes or len(closes) < 2:
        logger.warning("大盘止损缺少指数收盘端点，无法确认触发")
        return False
    points = [_decimal(value, "指数收盘点位") for value in closes]
    if any(point <= 0 for point in points):
        raise ValueError("指数收盘点位必须为正数")
    # threshold_pct 按百分数配置，-8 指累计下跌 8%。交叉相乘避免除法舍入越过边界。
    return (points[-1] - points[0]) * 100 <= points[0] * threshold


def check_buy(rules: dict[str, Any], *, position_value: float = 0.0,
              total_asset: float = 0.0, buy_amount: float = 0.0,
              market_blocked: bool = False,
              daily_loss_pct: float = 0.0) -> tuple[bool, str]:
    """买入准入检查 → (allowed, reason)。

    Args:
        position_value: 当前持仓市值
        total_asset: 总资产（用于总仓上限）
        buy_amount: 本笔买入金额
        market_blocked: 大盘止损是否已触发（由 market_stoploss_triggered 传入）
        daily_loss_pct: 当日亏损比例（正数，如 0.06 = 亏 6%）
    """
    if market_blocked:
        return False, "大盘止损触发，禁止买入"
    try:
        loss = _decimal(daily_loss_pct, "日亏损比例")
        circuit = _decimal(rules.get("daily_loss_circuit_pct", 0.05), "日亏损熔断比例")
        if loss < 0 or circuit < 0:
            return False, "日亏损和熔断比例不能为负，禁止买入"
        if loss >= circuit:
            return False, "当日亏损熔断，禁止买入"
        cap = _decimal(rules.get("total_position_cap", 0.9), "总仓上限")
        position = _decimal(position_value, "持仓市值")
        capital = _decimal(total_asset, "风险资本")
        amount = _decimal(buy_amount, "买入金额")
    except ValueError as exc:
        return False, f"{exc}，禁止买入"
    if capital <= 0 or min(position, amount, cap) < 0:
        return False, "风险资本须为正数，持仓市值、买入金额和风控比例不能为负，禁止买入"
    if position + amount > capital * cap:
        return False, "总仓位超上限"
    return True, ""
