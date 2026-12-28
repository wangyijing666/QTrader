"""
ABaseStrategy ADX 环境门控单元测试

验证 adx_env 参数：趋势策略（adx_env="trend"）仅个股 ADX>=adx_high 时放行开仓，
均值回归策略（adx_env="range"）仅 ADX<=adx_low 时放行；adx_env="none" 不过滤。
用 signal_only 模式跑真实 bt 回测（start() 内创建 bt.indicators.ADX），
断言 latest_signal 是否被门控拦截。合成 K 线不依赖真实 QMT。
"""
import pytest
pytestmark = pytest.mark.unit

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import numpy as np

from client.domain.strategies.base import ABaseStrategy


def _make_kline(close_prices: list[float], code: str = "600519.SH") -> dict:
    """构造合成 K 线 dict（同 get_kline 返回格式）"""
    n = len(close_prices)
    base = datetime(2026, 1, 1)
    dates = [(base + timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]
    return {
        "code": code, "period": "1d", "name": "贵州茅台", "dates": dates,
        "close": [float(p) for p in close_prices],
        "open": [float(p) * 0.99 for p in close_prices],
        "high": [float(p) * 1.02 for p in close_prices],
        "low": [float(p) * 0.98 for p in close_prices],
        "volume": [10000.0] * n, "amount": [1000000.0] * n,
    }


class _AlwaysBuy(ABaseStrategy):
    """每根 bar 都尝试开仓买入（用于观察门控是否放行）"""

    def _next_logic(self):
        if len(self) < 30:  # 等 ADX 预热（约 28 根）
            return
        self._signal("buy", "测试买入")


def _trend_prices(n: int = 120) -> list[float]:
    """单边上涨（趋势行情 → ADX 高）"""
    return list(np.linspace(100, 160, n))


def _range_prices(n: int = 120) -> list[float]:
    """窄幅横盘（震荡行情 → ADX 低）"""
    rng = np.random.RandomState(42)
    return [100 + rng.uniform(-0.8, 0.8) for _ in range(n)]


def _run_signal(prices: list[float], adx_env: str, **extra) -> dict:
    """用 BacktraderEngine 跑 signal_only，返回 latest_signal"""
    from client.services.backtrader_engine import BacktraderEngine

    kline = _make_kline(prices)
    result = BacktraderEngine().run(
        "test", kline["code"], count=len(prices), cash=100000.0,
        kline=kline, strategy_cls=_AlwaysBuy,
        meta=MagicMock(default_params={}, timeframe="1d"),
        params={"adx_env": adx_env, **extra}, signal_only=True,
    )
    return result.get("latest_signal")


class TestAdxGate:
    """ADX 环境门控拦截/放行"""

    def test_trend_env_allows_trending_stock(self):
        """adx_env=trend：单边上涨（ADX 高）→ 放行开仓"""
        sig = _run_signal(_trend_prices(), "trend")
        assert sig is not None
        assert sig["signal"] == "buy"

    def test_trend_env_blocks_range_stock(self):
        """adx_env=trend：横盘震荡（ADX 低）→ 拦截信号"""
        sig = _run_signal(_range_prices(), "trend")
        assert sig is None

    def test_range_env_allows_range_stock(self):
        """adx_env=range：横盘震荡（ADX 低）→ 放行开仓"""
        sig = _run_signal(_range_prices(), "range")
        assert sig is not None

    def test_range_env_blocks_trending_stock(self):
        """adx_env=range：单边上涨（ADX 高）→ 拦截信号"""
        sig = _run_signal(_trend_prices(), "range")
        assert sig is None

    def test_none_env_always_allows(self):
        """adx_env=none（默认）：不做门控，趋势与横盘都放行"""
        assert _run_signal(_trend_prices(), "none") is not None
        assert _run_signal(_range_prices(), "none") is not None

    def test_custom_threshold(self):
        """adx_high 阈值可调：横盘数据把阈值降到足够低即放行"""
        sig = _run_signal(_range_prices(), "trend", adx_high=0.0)
        assert sig is not None
