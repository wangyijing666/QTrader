# -*- coding: utf-8 -*-
"""
信号评估器单元测试

测试 SignalRunner 类：
- 单条路由评估
- 批量评估
- 数据转换
"""
import pytest
import numpy as np
from unittest.mock import patch, MagicMock, PropertyMock
from datetime import datetime, timedelta

pytestmark = pytest.mark.unit

from client.domain.models import (
    Signal, SignalSide, StrategyMeta, Route, RouteMode,
)
from client.services.signal_runner import SignalRunner


class TestSignalRunner:
    """SignalRunner 核心功能测试"""

    def setup_method(self):
        """每个测试方法前重置"""
        self.mock_market = MagicMock()
        self.mock_loader = MagicMock()
        self.runner = SignalRunner(market_service=self.mock_market)
        self.runner._loader = self.mock_loader

    def test_init_default(self):
        """测试默认初始化"""
        runner = SignalRunner(market_service=self.mock_market)
        assert runner.market is self.mock_market

    def test_run_no_strategy(self):
        """测试策略不存在"""
        self.mock_loader.get_strategy.return_value = None

        route = Route(stock_code="000001.SZ", strategy_key="nonexistent")
        result = self.runner.run(route)

        assert result is None

    def test_run_no_kline(self):
        """测试K线数据不存在"""
        strategy_cls = MagicMock()
        strategy_cls.params._getkeys.return_value = []
        self.mock_loader.get_strategy.return_value = strategy_cls
        self.mock_loader.get_meta.return_value = None
        self.mock_market.get_kline.return_value = None

        route = Route(stock_code="000001.SZ", strategy_key="test")
        result = self.runner.run(route)

        assert result is None

    def test_run_batch_normal(self):
        """测试批量评估"""
        self.mock_loader.get_strategy.return_value = None

        routes = [
            Route(stock_code="000001.SZ", strategy_key="test1"),
            Route(stock_code="000002.SZ", strategy_key="test2"),
        ]
        signals = self.runner.run_batch(routes)

        assert len(signals) == 0

    def test_run_batch_empty_routes(self):
        """测试空路由列表"""
        signals = self.runner.run_batch([])
        assert signals == []


class TestSignalRunnerKlineConversion:
    """K线数据转换测试"""

    def test_kline_to_ndarray_normal(self):
        """测试正常K线转换"""
        kline = {
            "dates": ["20260101", "20260102", "20260103"],
            "close": [100.0, 101.0, 102.0],
            "open": [99.0, 100.0, 101.0],
            "high": [101.0, 102.0, 103.0],
            "low": [98.0, 99.0, 100.0],
            "volume": [1000.0, 2000.0, 3000.0],
            "amount": [100000.0, 200000.0, 300000.0],
        }

        result = SignalRunner._kline_to_ndarray(kline)

        assert isinstance(result["close"], np.ndarray)
        assert len(result["close"]) == 3
        assert result["close"][0] == 100.0
        assert result["trade_date"][0] == "20260101"

    def test_kline_to_ndarray_empty(self):
        """测试空K线转换"""
        kline = {}
        result = SignalRunner._kline_to_ndarray(kline)

        assert len(result["close"]) == 0
        assert len(result["trade_date"]) == 0

    def test_kline_to_ndarray_missing_fields(self):
        """测试缺少字段的K线"""
        kline = {"dates": ["20260101"], "close": [100.0]}
        result = SignalRunner._kline_to_ndarray(kline)

        assert len(result["close"]) == 1
        assert len(result["open"]) == 0
        assert len(result["volume"]) == 0

    def test_kline_to_ndarray_dtype(self):
        """测试转换后的数据类型"""
        kline = {
            "dates": ["20260101"],
            "close": [100],
            "open": [99],
            "high": [101],
            "low": [98],
            "volume": [1000],
            "amount": [100000],
        }
        result = SignalRunner._kline_to_ndarray(kline)

        assert result["close"].dtype == float
        assert result["trade_date"].dtype.kind in ("U", "S")  # 字符串类型


class TestSignalRunnerEdgeCases:
    """边界情况测试"""

    def setup_method(self):
        self.mock_market = MagicMock()
        self.runner = SignalRunner(market_service=self.mock_market)

    def test_run_batch_empty_routes(self):
        """测试空路由列表"""
        signals = self.runner.run_batch([])
        assert signals == []
