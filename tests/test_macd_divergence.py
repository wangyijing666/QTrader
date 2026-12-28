"""MACD 底/顶背离策略（macd-divergence）测试。"""
import numpy as np
import pandas as pd
import pytest

from client.domain.strategies.macd_divergence import detect_divergence
from client.services.backtrader_engine import BacktraderEngine
from client.services.strategy_loader import get_strategy_loader

pytestmark = pytest.mark.unit


def _kline(prices: np.ndarray) -> dict:
    n = len(prices)
    return {
        "dates": [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)],
        "open": [float(x) for x in prices],
        "high": [float(x * 1.01) for x in prices],
        "low": [float(x * 0.99) for x in prices],
        "close": [float(x) for x in prices],
        "volume": [10000.0] * n,
    }


def test_detects_bottom_divergence():
    close = np.array([100, 99, 98, 97, 96, 96, 95], dtype=float)
    dif = np.array([-20, -21, -22, -23, -24, -23, -15], dtype=float)
    r = detect_divergence(close, dif, 6, lookback=6, min_strength=0.02)
    assert r["kind"] == "bottom"
    assert r["strength"] > 0


def test_detects_top_divergence():
    close = np.array([100, 101, 102, 103, 104, 104, 105], dtype=float)
    dif = np.array([20, 21, 22, 23, 24, 23, 15], dtype=float)
    r = detect_divergence(close, dif, 6, lookback=6, min_strength=0.02)
    assert r["kind"] == "top"
    assert r["strength"] > 0


def test_requires_lookback_and_price_extreme():
    close = np.array([100, 101, 102, 101, 100, 99, 100], dtype=float)
    dif = np.array([1, 2, 3, 2, 1, 0, 5], dtype=float)
    assert detect_divergence(close, dif, 2, lookback=6)["kind"] is None
    assert detect_divergence(close, dif, 6, lookback=6)["kind"] is None


def test_strategy_registered():
    loader = get_strategy_loader()
    meta = loader.get_meta("macd-divergence")
    assert meta is not None
    assert meta.timeframe == "1d"
    assert loader.get_strategy("macd-divergence") is not None


def test_backtest_emits_buy_and_sell():
    prices = np.concatenate([
        np.linspace(120, 80, 40),
        np.linspace(80, 100, 15),
        np.linspace(100, 72, 30),
        np.linspace(72, 130, 35),
        np.linspace(130, 118, 12),
        np.linspace(118, 132, 18),
    ])
    loader = get_strategy_loader()
    result = BacktraderEngine().run(
        "macd-divergence", "000001.SZ", count=len(prices), kline=_kline(prices),
        strategy_cls=loader.get_strategy("macd-divergence"),
        meta=loader.get_meta("macd-divergence"),
    )
    sides = {s["signal"] for s in result["signals"]}
    assert sides == {"buy", "sell"}
    assert result["trades"]
    assert len(result["nav"]) == len(prices)
