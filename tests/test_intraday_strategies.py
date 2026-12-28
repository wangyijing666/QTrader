"""日内分时策略测试（spec 66）

覆盖 5 个新增分时(1m)策略：opening-range / dual-thrust / vwap-breakout /
vwap-reversion / intraday-momentum。

每个策略验证：
- STRATEGY_META 元数据齐全（timeframe == "1m"）
- 构造单日 240 根 1m K 线（明确走势）产出行情方向信号
- 多日相同走势下，信号覆盖两天 → 当日状态（开盘价/日内区间/累计 VWAP）正确重置
"""
import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from client.services.backtrader_engine import BacktraderEngine
from client.services.strategy_loader import get_strategy_loader, _BUILTIN_MODULE_MAP

INTRADAY_KEYS = ["opening-range", "dual-thrust", "vwap-breakout",
                 "vwap-reversion", "intraday-momentum"]


def make_intraday(days: list[list[float]]) -> dict:
    """days: 每天的 1m 收盘价序列 → kline dict（dates 14 位带时分）"""
    dates, prices = [], []
    base = pd.Timestamp("2024-01-01 09:30:00")
    for di, day in enumerate(days):
        start = base + pd.Timedelta(days=di)
        for mi, p in enumerate(day):
            dates.append((start + pd.Timedelta(minutes=mi)).strftime("%Y%m%d%H%M%S"))
            prices.append(float(p))
    n = len(prices)
    return {
        "dates": dates,
        "open": prices,
        "high": [p * 1.005 for p in prices],
        "low": [p * 0.995 for p in prices],
        "close": prices,
        "volume": [10000.0] * n,
    }


def _flat_then_rise(base: float = 100.0, flat: int = 40, rise_to: float = 106.0,
                    rise_bars: int = 40, tail: int = 160) -> list[float]:
    """横盘后单边上涨（触发突破/动量类买点）"""
    return ([base] * flat
            + list(np.linspace(base, rise_to, rise_bars))
            + [rise_to] * tail)


def _fall_then_recover(hi: float = 100.0, lo: float = 97.0,
                       down_bars: int = 40, up_to: float = 103.0,
                       up_bars: int = 50, tail: int = 120) -> list[float]:
    """先跌（建 VWAP）后回升上穿（触发 VWAP 突破买点）"""
    return ([hi] * 30
            + list(np.linspace(hi, lo, down_bars))
            + list(np.linspace(lo, up_to, up_bars))
            + [up_to] * tail)


def _range_day(hi: float = 100.0, lo: float = 96.0,
               down_bars: int = 120, up_bars: int = 120) -> list[float]:
    """建区间的一天（供 dual-thrust 用前一日 H-L 计算 Range）"""
    return list(np.linspace(hi, lo, down_bars)) + list(np.linspace(lo, hi - 3, up_bars))


# 每个策略的触发序列（单日或多日）→ 期望出现 buy 信号
SIGNAL_CASES = {
    "opening-range": [_flat_then_rise()],
    "dual-thrust": [_range_day(), _flat_then_rise(base=96.0, rise_to=104.0)],
    "vwap-breakout": [_fall_then_recover()],
    "vwap-reversion": [_flat_then_rise(base=100.0, flat=30, rise_to=96.0,
                                       rise_bars=30, tail=180)],
    "intraday-momentum": [_flat_then_rise(rise_to=105.0, tail=170)],
}


def run_backtest(key: str, kline: dict) -> dict:
    loader = get_strategy_loader()
    return BacktraderEngine().run(
        key, "000001.SZ", count=len(kline["close"]), kline=kline,
        strategy_cls=loader.get_strategy(key),
        meta=loader.get_meta(key),
    )


@pytest.mark.parametrize("key", INTRADAY_KEYS)
def test_meta_registered_and_intraday(key):
    """5 个策略已注册，timeframe 为 1m，META 字段齐全"""
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    assert meta is not None, f"{key} 未注册"
    assert meta.timeframe == "1m"
    assert loader.get_strategy(key) is not None

    import importlib
    sm = importlib.import_module(_BUILTIN_MODULE_MAP[key]).STRATEGY_META
    for field in ("name", "category", "timeframe", "params", "params_desc", "logic"):
        assert field in sm, f"{key} STRATEGY_META 缺 {field}"
    assert sm["timeframe"] == "1m"
    assert sm["params"].get("min_bars", 0) > 0


@pytest.mark.parametrize("key", INTRADAY_KEYS)
def test_backtest_emits_signal(key):
    """明确走势序列上产出行情方向（buy）信号，结构完整"""
    kline = make_intraday(SIGNAL_CASES[key])
    result = run_backtest(key, kline)
    assert "error" not in result, f"{key} 回测报错: {result.get('error')}"
    assert any(s["signal"] == "buy" for s in result["signals"]), \
        f"{key} 未产出 buy 信号，实际: {result['signals']}"
    assert len(result["nav"]) == len(kline["close"])
    assert "total_return" in result["metrics"]


def test_opening_range_resets_across_days():
    """两日相同走势：状态重置后每日都能触发买点（信号覆盖两个不同日期）"""
    day = _flat_then_rise()
    result = run_backtest("opening-range", make_intraday([day, day]))
    assert "error" not in result
    buy_dates = {s["date"] for s in result["signals"] if s["signal"] == "buy"}
    assert len(buy_dates) >= 2, f"当日状态未重置，买点仅覆盖 {buy_dates}"


@pytest.mark.parametrize(("first_open", "side"), [(10.0, "buy"), (10.2, "sell")])
def test_dual_thrust_uses_first_open_and_previous_range(first_open: float, side: str) -> None:
    """首根分钟收盘和开盘不同，应围绕真实开盘价建轨道，首个交易日没有信号。"""
    today = [10.10] * 40 + [10.16 if side == "buy" else 10.04] * 40
    bars = make_intraday([[10.0] * 80, today])
    bars["open"] = bars["open"].copy()
    bars["open"][80] = first_open
    bars["high"][80], bars["low"][80] = 10.3, 9.9
    bars["high"][0], bars["low"][0] = 10.15, 9.85

    result = run_backtest("dual-thrust", bars)

    assert [(s["date"], s["signal"]) for s in result["signals"]] == [("20240102", side)]


def test_vwap_reversion_needs_deviation():
    """VWAP 均值回归：横盘无偏离 → 不产生信号（对比急跌序列产生 buy）"""
    flat = [100.0] * 240
    result = run_backtest("vwap-reversion", make_intraday([flat]))
    assert "error" not in result
    assert result["signals"] == [], f"无偏离不应有信号: {result['signals']}"
