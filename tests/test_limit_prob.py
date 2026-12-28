"""76-SPEC 涨停概率成交测试（AShareBroker 可选第二档）

默认 `limit_up/down_chance=None` → 硬拦截（行为不变，回归锁定）；
显式概率 [0,1) → 封板按二项分布抽成交（seed 可复现、统计近似）；
chance=1.0 → 封板必成交；chance=0 → 必拒。
被拒订单会**挂起次日重试**（既有语义），故断言聚焦"封板日（day4）当天
是否成交"，而非全程是否有成交。
"""
import backtrader as bt
import pytest

pytestmark = pytest.mark.e2e

from client.services.backtrader.broker import AShareBroker, _chance


def _seal_df():
    """「横盘 → 一字涨停开盘」：主板 10%，day3 前收 100 → day4 涨停价 110"""
    import pandas as pd
    idx = pd.date_range("2024-01-01", periods=6)
    return pd.DataFrame({
        "open": [100.0, 100.0, 100.0, 110.0, 110.0, 110.0],
        "high": [101.0, 101.0, 101.0, 110.0, 110.0, 110.0],
        "low": [99.0, 99.0, 99.0, 110.0, 110.0, 110.0],
        "close": [100.0, 100.0, 100.0, 110.0, 110.0, 110.0],
        "volume": [10000.0] * 6,
    }, index=idx)


class _BuyOnce(bt.Strategy):
    """第 3 根 bar 提交买单 → 第 4 根（封板日）撮合"""

    def __init__(self):
        self.submitted = False

    def next(self):
        if self.submitted or len(self) < 3:
            return
        self.buy(size=100)
        self.submitted = True


def _run_broker(kwargs: dict):
    """返回成交记录 [(date_str, price), ...]（仅买单）"""
    cerebro = bt.Cerebro()
    cerebro.broker = AShareBroker(slip=0.0, **kwargs)
    cerebro.broker.setcash(100000.0)
    cerebro.adddata(bt.feeds.PandasData(dataname=_seal_df(), name="000001.SZ"))
    cerebro.addstrategy(_BuyOnce)
    strat = cerebro.run(runonce=False)[0]
    fills = [o for o in strat.broker.orders if o.status == o.Completed and o.isbuy()]
    return [(strat.data.num2date(o.executed.dt).strftime("%Y%m%d"),
             o.executed.price) for o in fills]


SEAL_DAY = "20240104"  # 一字涨停日（open=110，前收 100 → 涨停价 110）


class TestLimitProbFill:
    def test_default_hard_reject_unchanged(self):
        """默认 None：封板日硬拦截（该日不成交；挂起次日重试为既有语义）"""
        fills = _run_broker({})
        assert all(d != SEAL_DAY for d, _ in fills), fills

    def test_chance_one_always_fills(self):
        """chance=1.0：封板日必成交（按涨停开盘价 110）"""
        fills = _run_broker({"limit_up_chance": 1.0})
        assert (SEAL_DAY, pytest.approx(110.0)) in [(d, pytest.approx(p)) for d, p in fills]

    def test_chance_zero_never_fills(self):
        """chance=0：封板日必拒（等价硬拦截）"""
        fills = _run_broker({"limit_up_chance": 0.0})
        assert all(d != SEAL_DAY for d, _ in fills), fills

    def test_seed_reproducible(self):
        """同 seed 同结果（回测可复现）"""
        a = _run_broker({"limit_up_chance": 0.5, "random_seed": 7})
        b = _run_broker({"limit_up_chance": 0.5, "random_seed": 7})
        assert a == b

    def test_statistical_approximation(self):
        """统计近似：chance=0.3 重复 30 次封板日成交率 ∈ [0.1, 0.55]（宽区间防抖动）"""
        rates = []
        for seed in range(30):
            fills = _run_broker({"limit_up_chance": 0.3, "random_seed": seed})
            rates.append(1 if any(d == SEAL_DAY for d, _ in fills) else 0)
        assert 0.1 <= sum(rates) / 30 <= 0.55

    def test_chance_config_fallback(self):
        """settings.yaml `trade.limit_up_deal_chance` 兜底（显式值优先）"""
        from unittest.mock import patch
        with patch("client.services.app_config.trade_config",
                   return_value={"limit_up_deal_chance": 1.0}):
            assert _chance(None, "limit_up_deal_chance") == 1.0
            assert _chance(0.5, "limit_up_deal_chance") == 0.5  # 显式优先
        assert _chance(None, "limit_up_deal_chance") is None  # 无配置 → 硬拦截
        assert _chance(2.0, "limit_up_deal_chance") == 1.0    # 钳 [0,1]


class TestLimitDownProbFill:
    def _run_sell(self, broker_kwargs: dict):
        """买入后在一字跌停日（day4）平仓：返回卖单成交 [(date, price)]"""
        import pandas as pd
        idx = pd.date_range("2024-01-01", periods=6)
        df = pd.DataFrame({
            "open": [100.0, 100.0, 100.0, 90.0, 90.0, 90.0],
            "high": [101.0, 101.0, 101.0, 90.0, 90.0, 90.0],
            "low": [99.0, 99.0, 99.0, 90.0, 90.0, 90.0],
            "close": [100.0, 100.0, 100.0, 90.0, 90.0, 90.0],
            "volume": [10000.0] * 6,
        }, index=idx)

        class _BuyThenSell(bt.Strategy):
            def __init__(self):
                self.done = False

            def next(self):
                if len(self) < 2 and not self.position:
                    self.buy(size=100)
                elif len(self) == 3 and not self.done:  # day3 提交 → day4（跌停日）撮合
                    self.close()
                    self.done = True

        cerebro = bt.Cerebro()
        cerebro.broker = AShareBroker(slip=0.0, **broker_kwargs)
        cerebro.broker.setcash(100000.0)
        cerebro.adddata(bt.feeds.PandasData(dataname=df, name="000001.SZ"))
        cerebro.addstrategy(_BuyThenSell)
        strat = cerebro.run(runonce=False)[0]
        sells = [o for o in strat.broker.orders if o.status == o.Completed and not o.isbuy()]
        return [(strat.data.num2date(o.executed.dt).strftime("%Y%m%d"),
                 o.executed.price) for o in sells]

    def test_default_hard_reject_unchanged(self):
        """跌停：默认硬拦截——封板日（20240104，跌停价 90）不成交"""
        fills = self._run_sell({})
        assert all(d != "20240104" for d, _ in fills), fills

    def test_chance_one_fills_on_seal_day(self):
        """跌停 chance=1.0：封板日必成交（按跌停开盘价 90）"""
        fills = self._run_sell({"limit_down_chance": 1.0})
        assert ("20240104", pytest.approx(90.0)) in [(d, pytest.approx(p)) for d, p in fills]
