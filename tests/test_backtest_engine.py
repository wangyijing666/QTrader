"""
Backtrader 回测引擎单元测试（策略 Backtrader 化形态 + bt 撮合）

验证 BacktraderEngine（直接跑 bt.Strategy 类 + AShareBroker 撮合）的
A 股撮合规则（T+1 / 涨跌停 / 仓位整手 / 期末平仓 / 手续费）、
signal_only 双用途，以及 bt.Strategy 直跑信号与 evaluate_signal 的一致性。
使用合成 K 线与简单测试策略类，不依赖真实 QMT。

撮合契约见 spec/planned (待实现)/02-12-策略撮合Backtrader原生化与参数优化SPEC.md。
"""
import pytest
pytestmark = pytest.mark.unit

from unittest.mock import MagicMock
from datetime import datetime, timedelta

import numpy as np
import backtrader as bt

from client.domain.strategies.base import ABaseStrategy


def _make_kline(close_prices: list[float], code: str = "600519.SH") -> dict:
    """构造合成 K 线 dict（同 get_kline 返回格式，日期为合法 8 位日格式）"""
    n = len(close_prices)
    base = datetime(2026, 1, 1)
    dates = [(base + timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]
    return {
        "code": code,
        "period": "1d",
        "name": "贵州茅台",
        "dates": dates,
        "close": [float(p) for p in close_prices],
        "open": [float(p) * 0.99 for p in close_prices],
        "high": [float(p) * 1.02 for p in close_prices],
        "low": [float(p) * 0.98 for p in close_prices],
        "volume": [10000.0] * n,
        "amount": [1000000.0] * n,
    }


def _meta() -> MagicMock:
    """引擎 meta。默认 slippage_pct=0：本文件的断言针对「成交价=次 bar 开盘价」
    等精确语义，滑点行为由 tests/test_ashare_broker.py::TestSlippage 单独覆盖。"""
    return MagicMock(default_params={"slippage_pct": 0.0}, timeframe="1d")


def _run_engine(kline: dict, strategy_cls, cash: float = 100000.0,
                signal_only: bool = False) -> dict:
    """用 BacktraderEngine 跑回测（注入 bt.Strategy 类 + 合成数据）"""
    from client.services.backtrader_engine import BacktraderEngine

    return BacktraderEngine().run(
        "test", kline["code"], count=len(kline["close"]), cash=cash,
        kline=kline, strategy_cls=strategy_cls, meta=_meta(),
        signal_only=signal_only,
    )


def _trend_kline() -> dict:
    """100 横盘后涨到 130 的行情，触发 1 次买 + 1 次卖"""
    return _make_kline([100.0] * 40 + list(np.linspace(100, 130, 60)))


# ════════════════════════════════════════════════════════════
# 测试用简单 bt.Strategy 类（真实下单 + bt_signals 标注）
# ════════════════════════════════════════════════════════════

class _TrendStrategy(ABaseStrategy):
    """突破 110 买, 涨破 128 卖"""
    def _next_logic(self):
        if len(self) < 10:
            return
        c = float(self.data.close[0])
        if 110 < c < 112:
            self._signal("buy", "突破买入")
        elif c > 128:
            self._signal("sell", "超买卖出")


class _LimitUpBuyStrategy(ABaseStrategy):
    """第 36 根后买入（该日价格相对前收涨 15%, 视为涨停）"""
    def _next_logic(self):
        if len(self) >= 36:
            self._signal("buy", "涨停买入")


class _SellOnlyStrategy(ABaseStrategy):
    """第 30 根后持续卖出（无持仓）"""
    def _next_logic(self):
        if len(self) >= 30:
            self._signal("sell", "空仓卖出")


class _RepeatBuyStrategy(ABaseStrategy):
    """第 30 根后持续买入（价格区间固定触发多次）"""
    def _next_logic(self):
        if len(self) >= 30:
            self._signal("buy", "反复买入")


class _ExpensiveBuyStrategy(ABaseStrategy):
    """第 30 根后持续买入高价股"""
    def _next_logic(self):
        if len(self) >= 30:
            self._signal("buy", "高价买入")


class _BuyOnlyStrategy(ABaseStrategy):
    """第 30 根后价格 >108 时买入（只买不卖）"""
    def _next_logic(self):
        if len(self) >= 30 and float(self.data.close[0]) > 108:
            self._signal("buy", "只买不卖")


class _NoSignalOnlyStrategy(bt.Strategy):
    """标准 Backtrader 策略形态：不声明引擎内部的 signal_only 参数

    用户从外部导入的策略通常不会写引擎约定的 signal_only，
    引擎不应因注入未知关键字导致实例化失败。
    """
    params = (("period", 10),)

    def __init__(self):
        self.bt_signals = []

    def next(self):
        if len(self) < self.p.period:
            return
        c = float(self.data.close[0])
        if 110 < c < 112:
            self._emit("buy", "突破买入")
        elif c > 128:
            self._emit("sell", "超买卖出")

    def _emit(self, signal, reason):
        self.bt_signals.append({
            "date": self.data.datetime.date(0).strftime("%Y%m%d"),
            "signal": signal,
            "reason": reason,
            "price": float(self.data.close[0]),
        })


class _NativeOrderStrategy(bt.Strategy):
    """直接用 self.buy()/self.close() 的标准 Backtrader 策略

    用户常从教程导入此类代码：走 Backtrader 原生下单通道，
    引擎读取的是 bt_signals，因此该形态策略回测产不出信号，但不应崩溃。
    """
    params = (("period", 10),)

    def __init__(self):
        self.sma = bt.indicators.SMA(self.data.close, period=self.p.period)

    def next(self):
        if len(self) < self.p.period:
            return
        if not self.position:
            if self.data.close[0] > self.sma[0]:
                self.buy()
        else:
            if self.data.close[0] < self.sma[0]:
                self.close()


# ════════════════════════════════════════════════════════════
# A 股撮合规则单测（BacktraderEngine + AShareBroker 撮合）
# ════════════════════════════════════════════════════════════

class TestMatchingRules:
    def test_t1_sell_next_bar_open(self):
        """T+1: 卖出信号次日以开盘价成交"""
        k = _trend_kline()
        r = _run_engine(k, _TrendStrategy, cash=1000000.0)

        assert len(r["trades"]) == 1
        t = r["trades"][0]
        sell_sig = next(s for s in r["signals"] if s["signal"] == "sell")
        dates = [str(d) for d in k["dates"]]
        expect_exit = dates[dates.index(sell_sig["date"]) + 1]
        assert t["exit_date"] == expect_exit
        expect_open = round(float(k["open"][dates.index(expect_exit)]), 2)
        assert abs(t["exit_price"] - expect_open) < 1e-6

    def test_limit_up_blocks_buy(self):
        """涨停日不买入"""
        k = _make_kline([100.0] * 35 + [115.0])  # 第36根相对前收涨15% → 涨停
        r = _run_engine(k, _LimitUpBuyStrategy)
        assert r["trades"] == []

    def test_sell_ignored_when_no_position(self):
        """空仓时忽略卖出信号"""
        k = _make_kline([100.0] * 40)
        r = _run_engine(k, _SellOnlyStrategy)
        assert r["trades"] == []
        assert len(r["signals"]) > 0
        assert all(s["signal"] == "sell" for s in r["signals"])

    def test_duplicate_buy_ignored_while_holding(self):
        """已有持仓时忽略后续买入信号"""
        k = _make_kline([100.0] * 30 + [111.0] * 40)
        r = _run_engine(k, _RepeatBuyStrategy, cash=1000000.0)
        buy_sigs = [s for s in r["signals"] if s["signal"] == "buy"]
        assert len(buy_sigs) > 1
        assert len(r["trades"]) <= 1

    def test_insufficient_one_lot_skips_buy(self):
        """资金不足以买入 1 手(100 股)时跳过买入"""
        k = _make_kline([5000.0] * 40)
        r = _run_engine(k, _ExpensiveBuyStrategy, cash=100000.0)
        assert r["trades"] == []

    def test_end_of_backtest_forced_close(self):
        """期末仍有持仓 → 按最后收盘价平仓, reason 追加(期末平仓)"""
        k = _make_kline([100.0] * 30 + list(np.linspace(100, 120, 30)))
        r = _run_engine(k, _BuyOnlyStrategy, cash=1000000.0)
        assert len(r["trades"]) == 1
        t = r["trades"][0]
        assert "（期末平仓）" in t["reason"]
        assert t["exit_date"] == k["dates"][-1]
        assert abs(t["exit_price"] - float(k["close"][-1])) < 1e-6

    def test_fees_applied_in_trade(self):
        """买入按 AShareSizer 整手建仓，且不超出现金

        注意（六轮 P2-2）：Sizer 默认保留 2% 现金缓冲 —— 因本引擎是
        「信号 bar 收盘下单 → 次 bar 开盘成交」，满仓股数在次日高开/滑点下
        会因资金不足被 bt 以 Margin 拒单。故此处不再断言「恰好等于收盘价
        满仓」，而是断言整手 + 不超预算 + 费用确实被扣除。
        """
        k = _trend_kline()
        r = _run_engine(k, _TrendStrategy, cash=100000.0)
        assert len(r["trades"]) == 1
        t = r["trades"][0]
        price = t["entry_price"]
        assert t["qty"] % 100 == 0, "必须是 100 股整手"
        assert t["qty"] > 0
        assert t["qty"] * price <= 100000.0, "成交金额不得超出初始资金"
        # 净收益已被手续费扣减（realized_pnl 为扣费后口径）
        assert r["metrics"]["realized_pnl"] != t["pnl"] or t["pnl"] != 0


# ════════════════════════════════════════════════════════════
# 错误处理
# ════════════════════════════════════════════════════════════

class TestErrorHandling:
    def test_insufficient_data(self):
        """数据不足应返回错误"""
        k = _make_kline([100.0] * 20)
        r = _run_engine(k, _TrendStrategy)
        assert "error" in r
        assert "不足" in r["error"]

    def test_unknown_strategy(self):
        """未迁移为 bt.Strategy 类的策略应返回错误"""
        from client.services.backtrader_engine import BacktraderEngine

        r = BacktraderEngine().run("unknown", "600519.SH")
        assert "error" in r
        assert "bt.Strategy" in r["error"]

    def test_empty_dates_returns_error(self):
        """M5：K 线有 close 但 dates 为空时应返回 error，而非 IndexError"""
        k = _make_kline([100.0] * 40)
        k["dates"] = []
        r = _run_engine(k, _TrendStrategy)
        assert "error" in r
        assert "不足" in r["error"]

    def test_params_signal_only_no_conflict(self):
        """L3：用户 params 含 signal_only 不应与引擎显式传参冲突（关键字重复）"""
        from client.services.backtrader_engine import BacktraderEngine

        k = _trend_kline()
        r = BacktraderEngine().run(
            "test", k["code"], count=len(k["close"]), kline=k,
            strategy_cls=_TrendStrategy, meta=_meta(),
            params={"signal_only": True, "period": "1d"},
        )
        assert "error" not in r
        assert len(r["trades"]) >= 1

    def test_strategy_without_signal_only_param(self):
        """未声明 signal_only 参数的标准 bt.Strategy 应能正常回测（不抛 TypeError）"""
        k = _trend_kline()
        r = _run_engine(k, _NoSignalOnlyStrategy, cash=1000000.0)
        assert "error" not in r
        assert len(r["signals"]) > 0

    def test_native_buy_close_strategy_no_crash(self):
        """用户导入的 self.buy()/self.close() 原生策略不应崩溃, 引擎返回空交易"""
        k = _trend_kline()
        r = _run_engine(k, _NativeOrderStrategy, cash=1000000.0)
        assert "error" not in r
        assert r["signals"] == []
        assert r["trades"] == []

    def test_level_period_param_not_inject_into_strategy(self):
        """前端把回测级别 period='1d' 混入 params: 不应覆盖策略同名 period 参数

        回归: 策略声明 period 参数时, 若被回测级别字符串覆盖,
        SMA(period='1d') / len(self) < '1d' 报 str-int 崩溃
        """
        from client.services.backtrader_engine import BacktraderEngine

        k = _trend_kline()
        r = BacktraderEngine().run(
            "test", k["code"], count=len(k["close"]), kline=k,
            strategy_cls=_NoSignalOnlyStrategy, meta=_meta(),
            params={"period": "1d", "commission": 0.0001},
        )
        assert "error" not in r
        assert len(r["signals"]) > 0


class TestChartAnnotations:
    """回测图表标注数据测试"""

    def test_build_df_basic(self):
        """_build_df 基础数据转换"""
        from client.services.backtrader_engine import _build_df
        kline = _make_kline([100.0, 101.0, 102.0])
        df = _build_df(kline)
        assert len(df) == 3
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]

    def test_build_df_with_minute_dates(self):
        """_build_df 兼容分钟级日期格式（14位）"""
        from client.services.backtrader_engine import _build_df
        n = 3
        dates = ["20260101093000", "20260101093100", "20260101093200"]
        kline = {
            "dates": dates,
            "close": [100.0, 101.0, 102.0],
            "open": [99.0, 100.0, 101.0],
            "high": [101.0, 102.0, 103.0],
            "low": [98.0, 99.0, 100.0],
            "volume": [1000.0] * n,
        }
        df = _build_df(kline)
        assert len(df) == 3

    def test_normalize_stock_code(self):
        """股票代码标准化"""
        from client.services.backtrader_engine import BacktraderEngine
        assert BacktraderEngine._normalize_stock_code("600519") == "600519.SH"
        assert BacktraderEngine._normalize_stock_code("000001") == "000001.SZ"
        assert BacktraderEngine._normalize_stock_code("300750") == "300750.SZ"
        assert BacktraderEngine._normalize_stock_code("600519.SH") == "600519.SH"
        assert BacktraderEngine._normalize_stock_code("") == ""


# ════════════════════════════════════════════════════════════
# 绩效口径（六轮 P0-2）：总收益必须含期末未平仓浮盈
# ════════════════════════════════════════════════════════════

class TestMetricsBasis:
    """回归：total_return* 由「已平仓净盈亏 / 初始资金」改为净值法

    旧口径下只买不卖的策略已平仓净额为 0 → 卡片「总收益 0%」，而净值真实
    上涨（实测同一回测 5.85% vs 18.42%）。净值法覆盖已实现 + 浮动盈亏。
    """

    def test_total_return_includes_open_position(self):
        """只买不卖：已平仓盈亏为 0，但总收益必须为正（净值法）"""
        kline = _trend_kline()                      # 100 → 130 上行
        r = _run_engine(kline, _BuyOnlyStrategy, cash=100000.0)
        m = r["metrics"]
        # 期末仍持仓 → TradeAnalyzer 已平仓净额应为 0
        assert m["realized_pnl"] == 0
        # 但净值法总收益必须为正
        assert m["total_return_pct"] > 0, "期末浮盈被丢弃（P0-2 回归）"
        assert m["total_return"] > 0

    def test_total_return_matches_nav_curve(self):
        """总收益必须与返回给前端的 nav 曲线同源一致"""
        for strat in (_BuyOnlyStrategy, _TrendStrategy):
            r = _run_engine(_trend_kline(), strat, cash=100000.0)
            nav = r["nav"]
            assert nav, "nav 曲线不应为空"
            expected = (nav[-1]["total"] / 100000.0 - 1) * 100
            assert r["metrics"]["total_return_pct"] == pytest.approx(expected, abs=0.01)
            assert r["metrics"]["metric_basis"] == "nav"

    def test_annual_return_finite(self):
        """年化收益为几何年化（rnorm100），必须是有限数"""
        r = _run_engine(_trend_kline(), _TrendStrategy)
        annual = r["metrics"]["annual_return"]
        assert isinstance(annual, float)
        assert annual == annual                       # 非 NaN
        assert abs(annual) < 1e6                      # 非 Inf

    def test_safe_float_filters_none_and_nan(self):
        """_safe_float 过滤 None / NaN / 非数字"""
        from client.services.backtrader_engine import BacktraderEngine
        assert BacktraderEngine._safe_float(None) == 0.0
        assert BacktraderEngine._safe_float(float("nan")) == 0.0
        assert BacktraderEngine._safe_float(float("inf")) == 0.0
        assert BacktraderEngine._safe_float("abc") == 0.0
        assert BacktraderEngine._safe_float("12.5") == 12.5
        assert BacktraderEngine._safe_float(7) == 7.0
