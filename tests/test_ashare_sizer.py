"""
A 股仓位管理（AShareSizer）单元测试

按 qty_pct 比例（默认全仓）计算买入股数，向下取整到 100 股整手；
卖出清仓。
"""
import pytest
pytestmark = pytest.mark.integration

import pandas as pd
import backtrader as bt

from client.services.backtrader.sizer import AShareSizer
from client.services.backtrader.broker import AShareBroker


def _make_df(prices: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(prices))
    return pd.DataFrame({
        "open": prices,
        "high": [p * 1.01 for p in prices],
        "low": [p * 0.99 for p in prices],
        "close": prices,
        "volume": [10000.0] * len(prices),
    }, index=idx)


def _run_buy_sizer(cash: float, qty_pct: float, price: float = 12.34,
                   cash_buffer: float = 0.0, slip: float = 0.0) -> bt.Order:
    """跑一个首根 bar 买入的 probe，返回买入订单

    默认 `cash_buffer=0` / `slip=0`：本类测的是**仓位公式**，
    缓冲与滑点由 TestCashBuffer / TestSlippage 单独覆盖。
    """
    cerebro = bt.Cerebro()
    cerebro.broker = AShareBroker(slip=slip)
    cerebro.broker.setcash(cash)
    df = _make_df([price, price])
    cerebro.adddata(bt.feeds.PandasData(dataname=df, name="000001.SZ"))
    cerebro.addsizer(AShareSizer, qty_pct=qty_pct, cash_buffer=cash_buffer)

    class _Probe(bt.Strategy):
        def __init__(self):
            self.order = None

        def next(self):
            if len(self) == 1:
                self.order = self.buy()

    cerebro.addstrategy(_Probe)
    strat = cerebro.run(runonce=False)[0]
    return strat.order


class TestAShareSizer:
    def test_full_position_round_down_to_lot(self):
        """全仓：现金 10 万 / 价 12.34 → 整手向下取整 8100 股"""
        order = _run_buy_sizer(100000, 100)
        assert order.size == int(100000 / 12.34 / 100) * 100

    def test_half_position(self):
        """50% 仓位：现金 10 万 × 50% / 12.34 → 整手 4000 股"""
        order = _run_buy_sizer(100000, 50)
        assert order.size == int(50000 / 12.34 / 100) * 100

    def test_cash_buffer_reduces_size(self):
        """现金缓冲按比例下调目标金额（六轮 P2-2 附带修复）"""
        no_buffer = _run_buy_sizer(100000, 100, cash_buffer=0.0)
        with_buffer = _run_buy_sizer(100000, 100, cash_buffer=0.02)
        assert with_buffer.size < no_buffer.size
        assert with_buffer.size == int(100000 * 0.98 / 12.34 / 100) * 100

    def test_default_buffer_prevents_margin_rejection_on_gap_up(self):
        """默认 2% 缓冲：次日高开 + 滑点时不再因资金不足被 Margin 拒单"""
        cerebro = bt.Cerebro()
        cerebro.broker = AShareBroker(slip=0.0005)
        cerebro.broker.setcash(100000)
        # day2 开盘较 day1 收盘高 1.5%（叠加滑点后必然超过"满仓"预算）
        df = pd.DataFrame({
            "open": [12.34, 12.34 * 1.015],
            "high": [12.34 * 1.02, 12.34 * 1.03],
            "low": [12.34 * 0.99, 12.34 * 1.01],
            "close": [12.34, 12.34 * 1.015],
            "volume": [10000.0, 10000.0],
        }, index=pd.date_range("2024-01-01", periods=2))
        cerebro.adddata(bt.feeds.PandasData(dataname=df, name="000001.SZ"))
        cerebro.addsizer(AShareSizer, qty_pct=100)   # 默认 cash_buffer=0.02

        class _Probe(bt.Strategy):
            def __init__(self):
                self.filled = 0

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.filled = order.executed.size

            def next(self):
                if len(self) == 1:
                    self.buy()

        cerebro.addstrategy(_Probe)
        strat = cerebro.run(runonce=False)[0]
        assert strat.filled > 0, "满仓下单被 Margin 拒单（缓冲不足）"

    def test_lot_multiple(self):
        """股数为 100 的整数倍"""
        order = _run_buy_sizer(100000, 100)
        assert order.size % 100 == 0

    def test_sell_liquidates_position(self):
        """卖出分支清仓：返回当前持仓数量"""
        cerebro = bt.Cerebro()
        cerebro.broker = AShareBroker()
        cerebro.broker.setcash(100000)
        df = _make_df([12.34, 12.34])
        cerebro.adddata(bt.feeds.PandasData(dataname=df, name="000001.SZ"))
        cerebro.addsizer(AShareSizer, qty_pct=100)

        class _BuySell(bt.Strategy):
            def __init__(self):
                self.buy_order = None
                self.close_order = None

            def next(self):
                if len(self) == 1:
                    self.buy_order = self.buy()
                elif len(self) == 2:
                    self.close_order = self.close()

        cerebro.addstrategy(_BuySell)
        strat = cerebro.run(runonce=False)[0]
        # 卖出量 = 持仓量（清仓；bt 卖单 size 为负号）
        assert abs(strat.close_order.size) == strat.buy_order.executed.size
