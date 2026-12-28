"""
TA-Lib 技术指标库接入测试（02-13 spec 验收）

覆盖 spec §3 验收标准：
- 安装验证：import talib / 函数数量 / CDL 形态类别
- 数组级数值一致性：talib.SMA/RSI 与 indicators 纯函数一致；MACD 预热段 NaN、
  收敛后 DIF/DEA 一致、柱状图 A 股 2 倍口径
- K 线形态 CDL_*：看涨/看跌吞没返回值 + 61 种形态函数齐全
- 输入规范：非 float64 自动转换 / 等长返回 / 预热段 NaN
- bt.talib 集成：SMA 与 bt.indicators.SMA 一致、MACD 多输出 line 命名锁定、
  macdhist 与 talib hist 一致（DIF-DEA 口径）

实证结论（探测验证）：
- talib.SMA / talib.EMA / talib.RSI 与 indicators 纯函数完全一致（1e-13 级）
- talib.MACD 内部 EMA 用首值种子（TA_INT_EMA），与独立 EMA 的 SMA 种子不同，
  DIF/DEA 初期存在指数衰减差异，约 100 根内收敛到 0（n=500 skip=100 时 5e-7）
- talib.MACD 预热 lookback = slowperiod + signalperiod - 2（0.7.1 实测 12/26/9 为 33）
- talib.MACD hist = DIF-DEA；indicators.macd hist = 2*(DIF-DEA)（A 股同花顺口径）
- talib 0.7 输入**必须 float64 ndarray**（Python list / float32 / int64 抛异常，无自动转换）
- 0.7.1 的 CDL 形态函数需足够上下文长度才触发（吞没 ≥3 根、十字星 ≥11 根），
  测试构造必须给足前置 K 线
"""
import numpy as np
import talib
import backtrader as bt
import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies import indicators

MACD_WARMUP = 33  # slowperiod + signalperiod - 2 = 26 + 9 - 2
CONVERGE_SKIP = 150  # EMA 种子差异收敛后开始断言 MACD 一致性


def _ohlc(rng: np.random.Generator, n: int):
    """构造随机 OHLCV 序列（float64）"""
    close = np.cumsum(rng.normal(0, 1, n)) + 100.0
    high = close + rng.uniform(0.1, 1.0, n)
    low = close - rng.uniform(0.1, 1.0, n)
    open_ = np.concatenate([[close[0]], (close[:-1] + close[1:]) / 2])
    volume = rng.uniform(1e6, 1e7, n)
    return open_, high, low, close, volume


def _run_bt(strategy_class, open_, high, low, close, volume):
    """构造 Cerebro 跑单数据回测，返回首策略实例"""
    idx = pd.date_range("2024-01-01", periods=len(close), freq="D")
    df = pd.DataFrame({"open": open_, "high": high, "low": low,
                       "close": close, "volume": volume}, index=idx)
    cerebro = bt.Cerebro()
    cerebro.addstrategy(strategy_class)
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    return cerebro.run()[0]


def _engulfing_series(bullish: bool = True, n: int = 8):
    """构造 n 根序列：前段普通阳线，倒数第 2 根为反向实体，末尾 K 线吞没它

    bullish=True 看涨吞没（prev 阴线 / curr 大阳包住）；False 看跌吞没。
    0.7.1 的 CDL 需要足够上下文长度，故给足前置 K 线。
    """
    base = 10.0 + np.arange(n, dtype=float) * 0.1
    o = base.copy()
    c = base.copy() + 0.05
    if bullish:
        o[-2], c[-2] = c[-2] + 0.15, c[-2]        # 倒数第 2 根：阴线（open>close）
        o[-1], c[-1] = c[-2] - 0.2, o[-2] + 0.2   # 末尾：大阳实体包住 prev 实体
    else:
        o[-2], c[-2] = c[-2], c[-2] + 0.15        # 倒数第 2 根：阳线（open<close）
        o[-1], c[-1] = o[-2] + 0.2, c[-2] - 0.2   # 末尾：大阴实体包住 prev 实体
    h = np.maximum(o, c) + 0.3
    l = np.minimum(o, c) - 0.3
    return o, h, l, c


# ── 1. 安装验证 ──

class TestInstall:
    def test_talib_importable(self):
        """talib 可导入且版本存在"""
        assert hasattr(talib, "__version__")
        assert talib.__version__

    def test_function_count(self):
        """函数数量 >= 158（0.7.x 实测 161），含 61 种 K 线形态"""
        funcs = talib.get_functions()
        assert len(funcs) >= 158
        cdl = [f for f in funcs if f.startswith("CDL")]
        assert len(cdl) >= 61

    def test_function_groups_has_pattern(self):
        """get_function_groups 含形态识别类别"""
        groups = talib.get_function_groups()
        assert any("Pattern" in g for g in groups)


# ── 2. 数组级数值一致性（与 indicators 纯函数） ──

class TestArrayConsistency:
    def test_sma_matches_indicators(self):
        """talib.SMA 与 indicators.sma 预热段后完全一致"""
        _, _, _, close, _ = _ohlc(np.random.default_rng(42), 200)
        t = talib.SMA(close, timeperiod=20)
        i = indicators.sma(close, 20)
        valid = ~np.isnan(t)
        assert np.max(np.abs(t[valid] - i[valid])) < 1e-8

    def test_rsi_matches_indicators(self):
        """talib.RSI 与 indicators.rsi 完全一致"""
        _, _, _, close, _ = _ohlc(np.random.default_rng(42), 200)
        t = talib.RSI(close, timeperiod=14)
        i = indicators.rsi(close, 14)
        valid = ~np.isnan(t)
        assert np.max(np.abs(t[valid] - i[valid])) < 1e-6

    def test_macd_warmup_nan(self):
        """MACD 预热段 NaN、等长返回、首有效值于 MACD_WARMUP"""
        _, _, _, close, _ = _ohlc(np.random.default_rng(42), 200)
        macd, signal, hist = talib.MACD(close, 12, 26, 9)
        assert len(macd) == len(close)
        assert np.isnan(macd[:MACD_WARMUP]).all()
        assert not np.isnan(macd[MACD_WARMUP])

    def test_macd_converges_after_warmup(self):
        """MACD DIF/DEA 收敛后与 indicators.macd 一致（跳过 EMA 种子差异）"""
        _, _, _, close, _ = _ohlc(np.random.default_rng(42), 300)
        t_macd, t_sig, _ = talib.MACD(close, 12, 26, 9)
        i_dif, i_dea, _ = indicators.macd(close, 12, 26, 9)
        assert np.max(np.abs(t_macd[CONVERGE_SKIP:] - i_dif[CONVERGE_SKIP:])) < 1e-4
        assert np.max(np.abs(t_sig[CONVERGE_SKIP:] - i_dea[CONVERGE_SKIP:])) < 1e-4

    def test_macd_hist_a_share_double(self):
        """MACD 柱状图 A 股口径：talib_hist * 2 ≈ indicators_hist（收敛后）"""
        _, _, _, close, _ = _ohlc(np.random.default_rng(42), 300)
        _, _, t_hist = talib.MACD(close, 12, 26, 9)
        _, _, i_hist = indicators.macd(close, 12, 26, 9)
        assert np.max(np.abs(t_hist[CONVERGE_SKIP:] * 2 - i_hist[CONVERGE_SKIP:])) < 1e-3

    def test_input_must_be_float64(self):
        """talib 0.7 要求 float64 ndarray：list/float32/int64 抛异常，显式转换后正常"""
        values = np.arange(1, 60, dtype=float)
        with pytest.raises(Exception):
            talib.SMA(list(values), timeperiod=5)
        with pytest.raises(Exception):
            talib.SMA(values.astype(np.float32), timeperiod=5)
        with pytest.raises(Exception):
            talib.SMA(values.astype(np.int64), timeperiod=5)
        t = talib.SMA(values, timeperiod=5)
        i = indicators.sma(values, 5)
        assert np.max(np.abs(t[4:] - i[4:])) < 1e-12


# ── 3. K 线形态识别 CDL_* ──

class TestCandlePatterns:
    def test_bullish_engulfing(self):
        """末尾大阳包住前阴 → 看涨吞没返回值 > 0"""
        o, h, l, c = _engulfing_series(bullish=True)
        out = talib.CDLENGULFING(o, h, l, c)
        assert out[-1] > 0

    def test_bearish_engulfing(self):
        """末尾大阴包住前阳 → 看跌吞没返回值 < 0"""
        o, h, l, c = _engulfing_series(bullish=False)
        out = talib.CDLENGULFING(o, h, l, c)
        assert out[-1] < 0

    def test_no_pattern_returns_zero(self):
        """连续普通阳线无吞没形态 → 全 0"""
        o = np.arange(10.0, 20.0, dtype=float)
        c = o + 0.5
        h = c + 0.2
        l = o - 0.2
        out = talib.CDLENGULFING(o, h, l, c)
        assert np.all(out == 0)


# ── 4. bt.talib 集成（Backtrader 原生 Indicator 包装） ──

class _SmaCompare(bt.Strategy):
    """记录 bt.talib.SMA 与 bt.indicators.SMA 的末根值"""

    def __init__(self):
        self.a = bt.talib.SMA(self.data.close, timeperiod=20)
        self.b = bt.indicators.SMA(self.data.close, period=20)
        self.diff = None

    def next(self):
        if len(self) == 60:
            self.diff = abs(float(self.a[0]) - float(self.b[0]))


class _MacdProbe(bt.Strategy):
    """记录 bt.talib.MACD 的 line 别名与末根 hist"""

    def __init__(self):
        self.m = bt.talib.MACD(self.data.close, fastperiod=12, slowperiod=26,
                               signalperiod=9)
        self.aliases = None
        self.hist_last = None

    def next(self):
        if self.aliases is None:
            self.aliases = tuple(self.m.lines.getlinealiases())
        if len(self) == 60:
            self.hist_last = float(self.m.macdhist[0])


class TestBtTalib:
    def test_bt_talib_modules_present(self):
        """bt.talib 暴露常用指标与 K 线形态函数"""
        for name in ("SMA", "EMA", "RSI", "MACD", "ADX", "CDLHAMMER", "CDLENGULFING"):
            assert hasattr(bt.talib, name), f"bt.talib 缺 {name}"

    def test_sma_matches_bt_indicators(self):
        """bt.talib.SMA 与 bt.indicators.SMA 数值一致"""
        o, h, l, c, v = _ohlc(np.random.default_rng(1), 100)
        strat = _run_bt(_SmaCompare, o, h, l, c, v)
        assert strat.diff is not None and strat.diff < 1e-8

    def test_macd_line_names_locked(self):
        """bt.talib.MACD 多输出 line 命名锁定为 (macd, macdsignal, macdhist)"""
        o, h, l, c, v = _ohlc(np.random.default_rng(1), 100)
        strat = _run_bt(_MacdProbe, o, h, l, c, v)
        assert strat.aliases == ("macd", "macdsignal", "macdhist")

    def test_macdhist_is_talib_hist(self):
        """bt.talib.MACD.macdhist 与 talib hist（DIF-DEA）一致，非 A 股 2 倍口径"""
        o, h, l, c, v = _ohlc(np.random.default_rng(1), 100)
        strat = _run_bt(_MacdProbe, o, h, l, c, v)
        _, _, t_hist = talib.MACD(c, 12, 26, 9)
        assert abs(strat.hist_last - t_hist[59]) < 1e-8
