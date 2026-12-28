"""组合级风控（portfolio_rules）测试 — spec 06-01 §2.5/§2.6"""
from decimal import Decimal
from typing import Any

import pytest

from client.services.portfolio_rules import (
    check_buy, load_rules, market_stoploss_triggered, DEFAULT_RULES,
)


def _rules(**ms):
    r = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_RULES.items()}
    r["market_stoploss"].update(ms)
    return r


# ── 大盘止损 ──

def test_stoploss_disabled_by_default():
    """默认不启用 → 永不触发"""
    assert market_stoploss_triggered(_rules(enabled=False), lambda c, n: [100, 90]) is False


def test_stoploss_triggers_when_drop_exceeds():
    """近 N 日累计跌 8% → 触发"""
    r = _rules(enabled=True, threshold_pct=-8.0)
    assert market_stoploss_triggered(r, lambda c, n: [100.0, 91.0]) is True


def test_stoploss_not_triggered_small_drop():
    r = _rules(enabled=True, threshold_pct=-8.0)
    assert market_stoploss_triggered(r, lambda c, n: [100.0, 95.0]) is False


def test_stoploss_kline_failure_no_block():
    """取数失败不误拦"""
    r = _rules(enabled=True)

    def boom(c, n):
        raise RuntimeError("no data")
    assert market_stoploss_triggered(r, boom) is False


@pytest.mark.parametrize("end,expected", [
    (92.01, False), (92.0, True), (91.99, True),
])
def test_market_loss_exact_percentage_threshold(end: float, expected: bool) -> None:
    """指数阈值 -8 表示累计跌幅 8%，触及或跌破均拦截。"""
    rules = _rules(enabled=True, lookback_days=5, threshold_pct=-8.0)
    closes = [100.0, 97.2, 98.1, 94.6, 92.4, end]

    blocked = market_stoploss_triggered(rules, lambda code, days: closes)

    assert blocked is expected


@pytest.mark.parametrize("closes", [
    None, [], [100.0], [100.0, 92.0], [100.0, 99.0, 97.0, 95.0, 94.0, 92.0, 90.0],
    [100, 99, 98, 0, 93, 92], [0, 99, 98, 97, 93, 92], [100, 99, 98, 97, 93, -1],
    [100, 99, 98, 97, 93, float("nan")], [100, float("inf"), 98, 97, 93, 92],
    [100, True, 98, 97, 93, 92], [100, None, 98, 97, 93, 92],
])
def test_stoploss_rejects_unverified_close_window(closes: list[Any] | None) -> None:
    """要求完整回看时，缺日或坏值不能解释成大盘平稳。"""
    rules = _rules(enabled=True, lookback_days=5, threshold_pct=-8)

    with pytest.raises(ValueError, match="指数"):
        market_stoploss_triggered(rules, lambda code, days: closes, require_complete=True)


def test_stoploss_requires_real_read_and_preserves_disabled_behavior() -> None:
    """已启用的严格核查须暴露读取失败，停用时不访问指数。"""
    calls = []

    def read(code: str, lookback: int) -> list[float]:
        calls.append((code, lookback))
        raise TimeoutError("指数响应超时")

    disabled = market_stoploss_triggered(_rules(enabled=False), read, require_complete=True)
    with pytest.raises(ValueError, match="指数") as error:
        market_stoploss_triggered(_rules(enabled=True), read, require_complete=True)

    assert not disabled and calls == [("000300.SH", 5)]
    assert isinstance(error.value.__cause__, TimeoutError)


def test_stoploss_rejects_wrong_series_shape() -> None:
    """六位字符串长度恰好等于所需根数，也不能认作六个收盘价格。"""
    rules = _rules(enabled=True)

    with pytest.raises(ValueError, match="指数"):
        market_stoploss_triggered(rules, lambda code, days: "123456", require_complete=True)


def test_stoploss_comparison_retains_decimal_prices_in_strict_mode() -> None:
    """不先舍入指数点位或日收益，按回看首尾的原始精度比较。"""
    rules = _rules(enabled=True, lookback_days=1, threshold_pct=Decimal("-0.125"))
    prices = [Decimal("3200.000"), Decimal("3196.000")]

    blocked = market_stoploss_triggered(rules, lambda code, days: prices, require_complete=True)

    assert blocked


@pytest.mark.parametrize("setting", [
    {"threshold_pct": float("nan")}, {"threshold_pct": True}, {"lookback_days": False},
    {"lookback_days": -1}, {"lookback_days": 1.5}, {"enabled": "false"},
])
def test_stoploss_invalid_configuration_never_shortens_lookback(setting: dict[str, Any]) -> None:
    """回看长度和阈值在读取行情前核验，不能隐式截断非整数天数。"""
    rules = _rules(**{"enabled": True, **setting})

    with pytest.raises(ValueError, match="大盘止损"):
        market_stoploss_triggered(rules, lambda code, days: pytest.fail("配置无效时不能读行情"))


# ── 买入准入 ──

def test_check_buy_market_blocked():
    ok, reason = check_buy(_rules(), market_blocked=True)
    assert ok is False and "大盘止损" in reason


def test_check_buy_daily_circuit():
    ok, reason = check_buy(_rules(), daily_loss_pct=0.06)
    assert ok is False and "熔断" in reason


def test_check_buy_total_position_cap():
    ok, reason = check_buy(_rules(), position_value=850000, total_asset=1000000,
                           buy_amount=100000)   # (850k+100k)/1M = 95% > 90%
    assert ok is False and "总仓位" in reason


def test_check_buy_allowed():
    ok, reason = check_buy(_rules(), position_value=100000, total_asset=1000000,
                           buy_amount=10000)
    assert ok is True and reason == ""


@pytest.mark.parametrize("position,expected", [(80001.70, True), (80001.71, True), (80001.72, False)])
def test_total_cap_compares_exact_currency_without_rounding(position: float, expected: bool) -> None:
    """风险资本 100001.90 元的 90% 为 90001.71 元，等于上限允许，多一分拦截。"""
    rules = _rules()

    allowed, _ = check_buy(rules, position_value=position, total_asset=100001.90, buy_amount=10000)

    assert allowed is expected


@pytest.mark.parametrize("loss,expected", [(0.049999, True), (0.05, False), (0.050001, False)])
def test_daily_loss_uses_ratio_and_blocks_at_exact_limit(loss: float, expected: bool) -> None:
    """日亏损使用小数比例，触及配置即禁止新增买入。"""
    rules = {**_rules(), "daily_loss_circuit_pct": 0.05}

    allowed, _ = check_buy(rules, daily_loss_pct=loss, total_asset=100000, buy_amount=10000)

    assert allowed is expected


@pytest.mark.parametrize("invalid", [
    {"position_value": float("nan")}, {"total_asset": float("inf")}, {"total_asset": 0},
    {"buy_amount": -1}, {"buy_amount": True}, {"daily_loss_pct": float("nan")},
])
def test_non_finite_or_invalid_risk_amount_cannot_allow_buy(invalid: dict[str, Any]) -> None:
    """无法计算风险的金额或比例不能通过买入准入。"""
    operands = {"position_value": 1000, "total_asset": 100000, "buy_amount": 10000,
                "daily_loss_pct": 0.0, **invalid}

    allowed, reason = check_buy(_rules(), **operands)

    assert not allowed and reason


# ── 配置加载 ──

def test_load_rules_defaults():
    r = load_rules()
    assert r["market_stoploss"]["enabled"] is False
    assert r["total_position_cap"] == 0.9
