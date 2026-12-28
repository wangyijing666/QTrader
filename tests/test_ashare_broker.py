"""
A 股撮合 Broker（AShareBroker）集成测试

在真实 bt Cerebro 上验证：
- T+1：可卖 = 持仓 − 当日买入（底仓可卖、当日买入不可卖）
- 涨跌停：按**执行 bar 的开盘价**与真实涨跌停价比较（一字停板不成交）
- 停牌：执行 bar 成交量为 0 时不成交
- 成交时点：市价单在信号 bar 的**下一根 bar 开盘价**成交（bt 默认 coo/coc=False）
"""
import pytest
pytestmark = pytest.mark.e2e

import pandas as pd
import backtrader as bt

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


def _run(strategy_cls, prices: list[float], code: str = "000001.SZ",
         cash: float = 100000, slip: float = 0.0):
    """跑撮合用例。默认 slip=0（本文件测的是 bar 时序/涨跌停/T+1 语义，
    滑点由 TestSlippage 单独覆盖，避免相互干扰）。"""
    cerebro = bt.Cerebro()
    cerebro.broker = AShareBroker(slip=slip)
    cerebro.broker.setcash(cash)
    df = _make_df(prices)
    cerebro.adddata(bt.feeds.PandasData(dataname=df, name=code))
    cerebro.addstrategy(strategy_cls)
    return cerebro.run(runonce=False)[0]


def _make_df_ohlc(rows: list[tuple[float, float, float, float]],
                  volumes: list[float] | None = None) -> pd.DataFrame:
    """rows: [(open, high, low, close), ...]；用于构造 open≠close 的 bar"""
    idx = pd.date_range("2024-01-01", periods=len(rows))
    return pd.DataFrame({
        "open": [r[0] for r in rows],
        "high": [r[1] for r in rows],
        "low": [r[2] for r in rows],
        "close": [r[3] for r in rows],
        "volume": volumes if volumes is not None else [10000.0] * len(rows),
    }, index=idx)


def _run_df(strategy_cls, df: pd.DataFrame, code: str = "000001.SZ",
            cash: float = 100000.0, broker_kwargs: dict | None = None):
    """broker_kwargs 默认 slip=0（bar 时序用例不受滑点干扰）"""
    kwargs = {"slip": 0.0}
    kwargs.update(broker_kwargs or {})
    cerebro = bt.Cerebro()
    cerebro.broker = AShareBroker(**kwargs)
    cerebro.broker.setcash(cash)
    cerebro.adddata(bt.feeds.PandasData(dataname=df, name=code))
    cerebro.addstrategy(strategy_cls)
    return cerebro.run(runonce=False)[0]


def _dt_str(order, strat) -> str:
    """订单成交日期转 %Y%m%d 字符串"""
    return strat.data.num2date(order.executed.dt).strftime("%Y%m%d")


class TestT1:
    def test_base_position_sellable_same_day_as_new_buy(self):
        """T+1：可卖＝昨仓。当日加仓不影响卖出「底仓」

        A 股规则：当日买入部分不可卖，但当日开盘时已持有的仓位可卖。
        本例 day2 创建加仓买单 + close() 卖单，两者都在 day3 处理：
        此时持仓 = 昨仓 Q1 + 今日买入 Q2，可卖 = Q1，故卖单在 day3 成交。
        （旧实现「当日买过就一律禁卖」会把它错误推迟到 day4 —— 六轮 P0-5）
        """
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_sell_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and not order.isbuy():
                    self.completed_sell_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()          # day1 下单，day2 成交 → 建立底仓
                elif len(self) == 2:
                    self.buy()          # day2 加仓，day3 成交（当日买入）
                    self.close()        # day2 下卖单，day3 处理：可卖=底仓 → 成交

        strat = _run(_Probe, [10.0, 10.0, 10.0, 10.0])
        assert strat.completed_sell_dates == ["20240103"]

    def test_shares_bought_today_not_sellable(self):
        """T+1：无底仓时，当日买入的股份当日不可卖（挂到次日成交）

        day2 同时下单「买入 100 + 卖出 100」，day3 先成交买入
        （当日买入 = 100），随后处理卖单时可用＝持仓 100 − 当日买入 100 = 0
        → 卖单被拒，day4 才成交。
        """
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_sell_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and not order.isbuy():
                    self.completed_sell_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 2:
                    self.buy(size=100)
                    self.sell(size=100)

        strat = _run(_Probe, [10.0, 10.0, 10.0, 10.0])
        assert strat.completed_sell_dates == ["20240104"]


class TestLimitUpDown:
    def test_limit_up_rejects_buy(self):
        """涨停（主板 +10%）买单不成交（数据仅 2 根，挂单无次日可成交）"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.completed_buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        strat = _run(_Probe, [10.0, 11.0])  # day2 +10% 涨停
        assert strat.completed_buy_dates == []

    def test_limit_down_rejects_sell(self):
        """跌停（主板 -10%）卖单不成交，挂单次日（非跌停）成交"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_sell_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and not order.isbuy():
                    self.completed_sell_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()
                elif len(self) == 2:
                    self.close()

        strat = _run(_Probe, [10.0, 9.0, 9.2])  # day2 -10% 跌停拒卖，day3 非跌停成交
        assert strat.completed_sell_dates == ["20240103"]

    def test_chiNext_15pct_not_limit_buy_executes(self):
        """创业板 +15%（未达 20% 涨停阈值）买单正常成交"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.completed_buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        strat = _run(_Probe, [10.0, 11.5], code="300001.SZ")  # day2 +15%
        assert strat.completed_buy_dates == ["20240102"]

    def test_main_board_15pct_limit_rejects_buy(self):
        """主板 +15%（超 10% 涨停阈值）买单被拒"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.completed_buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.completed_buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        strat = _run(_Probe, [10.0, 11.5], code="000001.SZ")
        assert strat.completed_buy_dates == []


class TestCloseExecution:
    def test_market_order_executes_next_bar_open(self):
        """市价单下一 bar 开盘价成交（bt 默认语义，天然满足卖出次日执行）"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.exec_price = None

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.exec_price = order.executed.price

            def next(self):
                if len(self) == 1:
                    self.buy()

        strat = _run(_Probe, [10.0, 10.5])
        assert strat.exec_price == 10.5  # day2 开盘价成交


class TestLimitBarConsistency:
    """涨跌停必须以「执行 bar 的开盘价」判定（六轮 P1-2 回归）

    旧实现 `_is_limit_up` 读 `data.close[0]`（成交 bar 收盘），而成交价用
    `popen`（开盘）→ 两个方向都会失真。
    """

    def test_one_word_limit_up_open_rejects_buy(self):
        """一字涨停开盘（open=涨停价、收盘仅 +2%）买单必须被拒

        旧实现按收盘价判(+2% 非涨停) → 以涨停价 11.0 成交（虚增收益）。
        """
        class _Probe(bt.Strategy):
            def __init__(self):
                self.buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        # day1 收 10.0；day2 开 11.0(=+10% 涨停) 收 10.2(+2%)
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0), (11.0, 11.0, 11.0, 10.2)])
        strat = _run_df(_Probe, df)
        assert strat.buy_dates == []

    def test_tradable_open_even_if_close_limit_up(self):
        """开盘可买（+2%）但收盘涨停 → 买单必须成交（旧实现按收盘价会错杀）"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        # day2 开 10.2(+2%) 收 11.0(+10% 涨停)
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0), (10.2, 11.0, 10.2, 11.0)])
        strat = _run_df(_Probe, df)
        assert strat.buy_dates == ["20240102"]

    def test_one_word_limit_down_open_rejects_sell(self):
        """一字跌停开盘（open=跌停价）卖单必须被拒"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.sell_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and not order.isbuy():
                    self.sell_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()
                elif len(self) == 2:
                    self.close()

        # day2 收 10.0；day3 开 9.0(=跌停) 收 9.8
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0),
                            (10.0, 10.0, 10.0, 10.0),
                            (9.0, 9.8, 9.0, 9.8)])
        strat = _run_df(_Probe, df)
        assert strat.sell_dates == []

    def test_suspended_bar_no_fill(self):
        """执行 bar 成交量为 0（停牌）不成交，复牌后成交"""
        class _Probe(bt.Strategy):
            def __init__(self):
                self.buy_dates = []

            def notify_order(self, order):
                if order.status == order.Completed and order.isbuy():
                    self.buy_dates.append(_dt_str(order, self))

            def next(self):
                if len(self) == 1:
                    self.buy()

        # day2 停牌（volume=0）→ 不成交；day3 复牌 → 成交
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0),
                            (10.0, 10.0, 10.0, 10.0),
                            (10.0, 10.0, 10.0, 10.0)],
                           volumes=[10000.0, 0.0, 10000.0])
        strat = _run_df(_Probe, df)
        assert strat.buy_dates == ["20240103"]


class TestSlippage:
    """滑点（六轮 P2-2）

    关键坑：bt 的 `_try_exec_market` 以 `doslip=self.p.slip_open` 调 `_slip_up`
    —— **只设 slip_perc 而不设 slip_open 时滑点完全不生效**（配置形同虚设）。
    本引擎全部是「信号 bar 收盘下单 → 次 bar 开盘成交」的市价单，因此必须
    同时打开 slip_open。
    """

    @staticmethod
    def _probe(capture_sell: bool = False):
        class _Probe(bt.Strategy):
            def __init__(self):
                self.price = None

            def notify_order(self, order):
                if order.status == order.Completed and (not order.isbuy()) == capture_sell:
                    self.price = order.executed.price

            def next(self):
                if len(self) == 1:
                    self.buy()
                elif capture_sell and len(self) == 2:
                    self.close()

        return _Probe

    def test_no_slippage_fills_at_open(self):
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0), (10.0, 10.2, 9.9, 10.1)])
        strat = _run_df(self._probe(), df, broker_kwargs={"slip": 0.0})
        assert strat.price == pytest.approx(10.0)

    def test_slippage_raises_buy_fill_price(self):
        """开启滑点后买入成交价高于开盘价（且不超过当根 high）"""
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0), (10.0, 10.2, 9.9, 10.1)])
        strat = _run_df(self._probe(), df, broker_kwargs={"slip": 0.001})
        assert strat.price > 10.0, "滑点未生效（slip_open 未随 slip_perc 打开）"
        assert strat.price <= 10.2 + 1e-9

    def test_slippage_lowers_sell_fill_price(self):
        df = _make_df_ohlc([(10.0, 10.0, 10.0, 10.0),
                            (10.0, 10.1, 9.95, 10.0),
                            (10.0, 10.1, 9.4, 9.8)])
        strat = _run_df(self._probe(capture_sell=True), df,
                        broker_kwargs={"slip": 0.002})
        assert strat.price < 10.0
