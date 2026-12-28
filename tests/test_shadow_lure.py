# -*- coding: utf-8 -*-
"""上下引捉妖法（shadow-lure）单元测试

来源：B站《上下引捉妖法》BV1KFMQ6CE8B（UP：澜庭观盘，与黄金坑同一 UP 主），
契约见 `spec/planned (待实现)/02-21-上下引捉妖法策略SPEC.md`。

覆盖：
- 前提过滤纯函数：流通市值反推（换手率口径）/ 涨停回看 / 缩量调整
- 影线几何：长上影 / 长下影判定与边界
- 放量门槛：无量上影必须被剔除
- 买卖点：买点一（上引回踩）/ 买点二（下引震仓）/ 卖出纪律（含"带量大阴带长下影不卖"）
- 策略注册与 BacktraderEngine 端到端回测
"""
from __future__ import annotations

import numpy as np
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies.indicators import sma
from client.domain.strategies import shadow_lure
from client.domain.strategies.shadow_lure import (
    evaluate_bar, find_last_limit_up, find_volume_upper_shadow, float_cap_yi,
    is_big_yin_long_lower, is_long_lower_shadow, is_long_upper_shadow,
    is_quiet_adjustment, is_shrink_small_yin, scan_recent_buy,
)

# 主板代码（涨停幅度 10%）
MAIN_CODE = "600001.SH"


# ── 数据构造 ──

def _bars(close, *, high=None, low=None, open_=None, volume=None) -> dict:
    """由收盘价构造 OHLCV（默认开=收、高低=收、常量量；需要影线时显式传入）"""
    close = np.asarray(close, dtype=float)
    n = len(close)
    return {
        "open": np.asarray(open_ if open_ is not None else close, dtype=float),
        "high": np.asarray(high if high is not None else close, dtype=float),
        "low": np.asarray(low if low is not None else close, dtype=float),
        "close": close,
        "volume": np.asarray(volume if volume is not None else np.full(n, 10000.0),
                             dtype=float),
    }


def make_shadow_series(buy_kind: str = "up", *, with_limit_up: bool = True,
                       with_shadow: bool = True, with_quiet: bool = True,
                       with_volume: bool = True):
    """构造含「涨停 → 缩量调整 → 放量长上影 → 触发」的日线序列

    结构：平淡(30) → 涨停(1) → 缩量调整(15) → 放量长上影(1) → 触发段(6)

    Args:
        buy_kind: "up"=末根回踩长上影低点（买点一）；"down"=末根带量长下影（买点二）
        with_*: 关闭某一要素用于反向用例
    """
    limit_up_idx = 30
    adjust_days = 25          # 调整期须 ≥ limit_up_recent_days(20)，否则涨停"太近"被前提过滤排除
    flat = np.linspace(8.0, 8.3, limit_up_idx)             # 平淡段（低价区）
    limit_up = float(flat[-1]) * (1.10 if with_limit_up else 1.02)
    # 缩量调整：小幅回落/横盘，量能萎缩
    adjust = np.linspace(limit_up * 0.98, limit_up * 0.95, adjust_days)
    close = np.concatenate([flat, [limit_up], adjust])

    shadow_close = float(close[-1])
    shadow_idx = len(close)
    close = np.append(close, shadow_close)

    # 放量长上影日：收盘持平、上影冲到 +8%（通过 high 表达）
    high = np.copy(close)
    if with_shadow:
        high[shadow_idx] = shadow_close * 1.08
    low = np.copy(close)
    # 其余日不给影线（避免"每天都是长影线"的失真构造）

    n = len(close)
    vol = np.full(n, 10000.0)
    vol[limit_up_idx] = 15000.0                             # 涨停日量
    vol[limit_up_idx + 1:shadow_idx] = 2500.0 if with_quiet else 12000.0
    vol[shadow_idx] = 8000.0 if with_volume else 1500.0     # 上影日放量（≈调整期 3 倍）

    # 触发段
    pregain = np.linspace(shadow_close * 0.99, shadow_close * 1.02, 6)
    close = np.concatenate([close, pregain])
    high = np.concatenate([high, pregain])
    low = np.concatenate([low, pregain])
    vol = np.concatenate([vol, np.full(6, 2500.0)])

    trigger = len(close) - 1
    shadow_low = float(low[shadow_idx])
    if buy_kind == "up":
        # 买点一：末根下探到长上影低点附近（容差内）并收回
        low[trigger] = shadow_low * 1.005
        close[trigger] = shadow_low * 1.05
        high[trigger] = close[trigger] * 1.01
    else:
        # 买点二：末根带量长下影（下探 8% 后收回）
        close[trigger] = float(close[trigger - 1])
        low[trigger] = close[trigger] * 0.92
        high[trigger] = close[trigger] * 1.005
        vol[trigger] = 2500.0 * 3.0

    bars = _bars(close, high=high, low=low, open_=np.concatenate([[close[0]], close[:-1]]),
                 volume=vol)
    bars["dates"] = [f"2026{(i // 28 + 1):02d}{(i % 28 + 1):02d}"
                     for i in range(len(close))]
    bars["_shadow_idx"] = shadow_idx
    bars["_limit_up_idx"] = limit_up_idx
    return bars


def default_params(**over) -> dict:
    """取策略默认参数（以 STRATEGY_META 为准，与注册表一致），可用关键字覆盖"""
    p = dict(shadow_lure.STRATEGY_META.get("params") or {})
    p.update(over)
    return p


# ── 流通市值反推 ──

class TestFloatCapYI:
    """流通市值 = amount × 100 / turnover_rate（元）→ 亿元"""

    def test_normal_conversion(self):
        """成交额 1 亿、换手率 5% → 流通市值 20 亿"""
        # Arrange / Act
        cap = float_cap_yi(1e8, 5.0)
        # Assert
        assert cap == pytest.approx(20.0)

    def test_low_turnover_means_big_cap(self):
        """换手率越低，同样的成交额对应越大的流通市值"""
        assert float_cap_yi(1e8, 0.5) == pytest.approx(200.0)

    @pytest.mark.parametrize("amount,turnover", [
        (1e8, 0.0), (1e8, None), (0.0, 5.0), (-1e8, 5.0), (1e8, -1.0),
    ])
    def test_invalid_inputs_return_none(self, amount, turnover):
        """换手率为 0/None/负、成交额非正 → 不可判定，返回 None"""
        assert float_cap_yi(amount, turnover) is None

    def test_out_of_range_guard(self):
        """越界结果视为无效数据（护栏，防脏数据算出荒谬市值）"""
        # 成交额 1 元、换手率 1e-12 → 市值 1e6 亿，超上限
        assert float_cap_yi(1.0, 1e-12) is None


# ── 涨停回看 ──

class TestFindLastLimitUp:
    """前提条件：前期有涨停（距今 ~1 个月到 4~5 个月）"""

    @pytest.mark.parametrize("code", ["302132.SZ", "309799.SZ"])
    def test_创业板扩展代码使用创业板参数(self, code: str) -> None:
        """不得把前期仅上涨一成的创业板股票误选为有涨停历史。"""
        bars = make_shadow_series()
        index = bars["_shadow_idx"]
        close = bars["close"]

        assert find_last_limit_up(close, index, params=default_params(), code=code) is None
        assert shadow_lure.limit_up_pct_for(code, {"limit_up_pct_creat": 0.19}) == 0.19
        close[bars["_limit_up_idx"]] *= 1.2 / 1.1
        assert find_last_limit_up(close, index, params=default_params(), code=code) == bars["_limit_up_idx"]

    def test_finds_limit_up(self):
        """构造序列里的涨停日被找到"""
        b = make_shadow_series()
        p = default_params()
        k = find_last_limit_up(b["close"], b["_shadow_idx"], params=p, code=MAIN_CODE)
        assert k == b["_limit_up_idx"]

    def test_no_limit_up_returns_none(self):
        """无涨停 → None"""
        b = make_shadow_series(with_limit_up=False)
        p = default_params()
        assert find_last_limit_up(b["close"], b["_shadow_idx"], params=p,
                                  code=MAIN_CODE) is None

    def test_too_recent_not_counted(self):
        """涨停距当根太近（短于 limit_up_recent_days）→ 不算"""
        b = make_shadow_series()
        p = default_params()
        # 把当根设在涨停后 2 根处（recent_days=20 排除掉）
        assert find_last_limit_up(b["close"], b["_limit_up_idx"] + 2, params=p,
                                  code=MAIN_CODE) is None


# ── 影线几何 ──

class TestShadowGeometry:
    """长上影 / 长下影判定"""

    def test_long_upper_shadow(self):
        """上影远长于实体且占振幅够大 → True"""
        # 开=收（实体≈0），high 冲高 10%
        c = np.array([10.0])
        o = np.array([10.0])
        h = np.array([11.0])
        l = np.array([10.0])
        assert is_long_upper_shadow(o, h, l, c, 0, body_ratio=2.0, range_pct=0.30) is True

    def test_short_upper_shadow_rejected(self):
        """影线很短 → False"""
        c = np.array([10.0])
        o = np.array([9.5])
        h = np.array([10.05])
        l = np.array([9.4])
        assert is_long_upper_shadow(o, h, l, c, 0, body_ratio=2.0, range_pct=0.30) is False

    def test_long_lower_shadow(self):
        """下影远长于实体 → True"""
        c = np.array([10.0])
        o = np.array([10.0])
        h = np.array([10.0])
        l = np.array([9.0])
        assert is_long_lower_shadow(o, h, l, c, 0, body_ratio=2.0, range_pct=0.30) is True

    def test_zero_range_rejected(self):
        """当日无振幅（一字线）→ 不判为长影线"""
        c = np.array([10.0])
        o = np.array([10.0])
        h = np.array([10.0])
        l = np.array([10.0])
        assert is_long_upper_shadow(o, h, l, c, 0, body_ratio=2.0, range_pct=0.30) is False
        assert is_long_lower_shadow(o, h, l, c, 0, body_ratio=2.0, range_pct=0.30) is False


# ── 缩量调整 ──

class TestQuietAdjustment:
    """涨停后到上影日之间的「缩量调整」"""

    def test_quiet_ok(self):
        """量能萎缩到 30% 且天数足够 → True"""
        vol = np.concatenate([np.full(5, 10000.0), np.full(15, 2500.0)])
        assert is_quiet_adjustment(vol, 4, 20, quiet_ratio=0.70, min_days=10) is True

    def test_not_quiet_when_volume_expands(self):
        """调整期量能未萎缩 → False"""
        vol = np.concatenate([np.full(5, 10000.0), np.full(15, 9000.0)])
        assert is_quiet_adjustment(vol, 4, 20, quiet_ratio=0.70, min_days=10) is False

    def test_too_short_adjustment(self):
        """调整天数不足 → False"""
        vol = np.concatenate([np.full(5, 10000.0), np.full(3, 2500.0)])
        assert is_quiet_adjustment(vol, 4, 7, quiet_ratio=0.70, min_days=10) is False


# ── 放量长上影 ──

class TestVolumeUpperShadow:
    """放量长上影：无量上影必须被剔除（视频明确要求）"""

    def test_finds_volume_shadow(self):
        """调整期后的放量长上影被找到"""
        b = make_shadow_series()
        p = default_params()
        k = find_volume_upper_shadow(b["open"], b["high"], b["low"], b["close"],
                                     b["volume"], b["_shadow_idx"], t0=b["_limit_up_idx"],
                                     params=p)
        assert k == b["_shadow_idx"]

    def test_no_volume_shadow_rejected(self):
        """同样的上影但没有放量 → 找不到（这是战法的硬门槛）"""
        b = make_shadow_series(with_volume=False)
        p = default_params()
        k = find_volume_upper_shadow(b["open"], b["high"], b["low"], b["close"],
                                     b["volume"], b["_shadow_idx"], t0=b["_limit_up_idx"],
                                     params=p)
        assert k is None


# ── 买卖点 ──

def _eval_at_trigger(b: dict, **over):
    """在触发根上跑 evaluate_bar，返回结果"""
    p = default_params(**over)
    close = b["close"]
    ma = sma(close, int(p["ma_period"]))
    i = len(close) - 1
    return evaluate_bar(b["open"], b["high"], b["low"], close, b["volume"], ma, i,
                        params=p, code=MAIN_CODE)


class TestBuyPoints:
    """买点一（上引回踩）与买点二（下引震仓）"""

    def test_buy_point_one_pullback(self):
        """回踩到放量长上影低点 → buy，且标记为买点一"""
        b = make_shadow_series(buy_kind="up")
        r = _eval_at_trigger(b)
        assert r["signal"] == "buy"
        assert "回踩" in r["reason"]
        assert (r.get("pattern") or {}).get("buy_kind") == "up"

    def test_buy_point_two_wash(self):
        """带量长下影（震仓）→ buy，且标记为买点二"""
        b = make_shadow_series(buy_kind="down")
        r = _eval_at_trigger(b)
        assert r["signal"] == "buy"
        assert (r.get("pattern") or {}).get("buy_kind") == "down"

    def test_no_buy_without_shadow_event(self):
        """无前置放量长上影 → 不产生买点"""
        b = make_shadow_series(buy_kind="up", with_shadow=False)
        r = _eval_at_trigger(b)
        assert r["signal"] == "hold"

    def test_no_buy_when_market_cap_exceeded(self):
        """流通市值超上限（选股路径传入）→ 不买"""
        b = make_shadow_series(buy_kind="up")
        r = _eval_at_trigger(b, max_market_cap=80.0)
        # 触发根市值给到 200 亿
        p = default_params(max_market_cap=80.0)
        close = b["close"]
        ma = sma(close, int(p["ma_period"]))
        r2 = evaluate_bar(b["open"], b["high"], b["low"], close, b["volume"], ma,
                          len(close) - 1, params=p, code=MAIN_CODE,
                          market_cap=200.0)
        assert r2["signal"] == "hold"


class TestSellRules:
    """卖出纪律：缩量小阴卖、带量大阴带长下影不卖"""

    def test_shrink_small_yin_detected(self):
        """缩量小阴线被判定"""
        o = np.array([10.0, 10.0])
        c = np.array([10.0, 9.95])
        v = np.array([10000.0, 5000.0])
        assert is_shrink_small_yin(o, c, v, 1, params=default_params()) is True

    def test_volume_small_yin_not_shrink(self):
        """放量小阴不算缩量小阴"""
        o = np.array([10.0, 10.0])
        c = np.array([10.0, 9.95])
        v = np.array([10000.0, 12000.0])
        assert is_shrink_small_yin(o, c, v, 1, params=default_params()) is False

    def test_big_yin_long_lower_detected(self):
        """带量大阴 + 长下影被识别（这是「不卖」条件）"""
        o = np.array([10.0, 10.0])
        h = np.array([10.0, 10.05])
        l = np.array([10.0, 8.7])
        c = np.array([10.0, 9.6])
        v = np.array([10000.0, 15000.0])
        assert is_big_yin_long_lower(o, h, l, c, v, 1, params=default_params()) is True

    def test_break_ma20_sells(self):
        """收盘跌破 MA20 → sell"""
        b = make_shadow_series(buy_kind="up")
        p = default_params()
        close = np.copy(b["close"])
        # 把末根砸到均线下方
        close[-1] = close[-1] * 0.80
        ma = sma(close, int(p["ma_period"]))
        r = evaluate_bar(b["open"], b["high"], b["low"], close, b["volume"], ma,
                         len(close) - 1, params=p, code=MAIN_CODE)
        assert r["signal"] == "sell"


# ── 图表形态标注 ──

class TestPatternMarks:
    """回测图表标注要能核对「涨停 → 缩量调整 → 放量长上影 → 触发」整条链"""

    def test_marks_expose_limit_up_and_shadow_dates(self):
        from client.domain.strategies.shadow_lure import calc_pattern_marks
        b = make_shadow_series(buy_kind="up")
        p = default_params(min_bars=30)
        kline = {
            "code": MAIN_CODE, "dates": b["dates"],
            "open": b["open"], "high": b["high"], "low": b["low"],
            "close": b["close"], "volume": b["volume"],
        }
        signals = [{"date": b["dates"][-1], "signal": "buy"}]

        marks = calc_pattern_marks(kline, p, signals)

        assert len(marks) == 1
        assert marks[0]["buy_date"] == b["dates"][-1]
        # 前提条件里的涨停日必须带出来（否则图上无法核对整条链）
        assert marks[0]["limit_up_date"] == b["dates"][b["_limit_up_idx"]]
        assert marks[0]["shadow_date"] == b["dates"][b["_shadow_idx"]]
        assert marks[0]["buy_kind"] == "up"


# ── 选股扫描 ──

class TestScanRecentBuy:
    """扫描末 N 根内的买点"""

    def test_scan_finds_buy(self):
        b = make_shadow_series(buy_kind="up")
        p = default_params(min_bars=30)
        hits = scan_recent_buy(b["open"], b["high"], b["low"], b["close"], b["volume"],
                               b["dates"], params=p, code=MAIN_CODE, lookback_days=3)
        assert len(hits) >= 1
        assert hits[-1]["signal"] == "buy"

    def test_scan_empty_when_no_pattern(self):
        b = make_shadow_series(with_shadow=False)
        p = default_params(min_bars=30)
        hits = scan_recent_buy(b["open"], b["high"], b["low"], b["close"], b["volume"],
                               b["dates"], params=p, code=MAIN_CODE, lookback_days=3)
        assert hits == []


# ── 注册 ──

class TestRegistration:
    """策略注册与选股通道"""

    def test_registered_in_loader(self):
        from client.services.strategy_loader import get_strategy_loader
        loader = get_strategy_loader()
        assert loader.is_builtin("shadow-lure")
        meta = loader.get_meta("shadow-lure")
        assert meta is not None
        assert int(meta.default_params["ma_period"]) == 20

    def test_registered_for_scan(self):
        from client.services.strategy_scanner import supported_strategies
        assert "shadow-lure" in supported_strategies()

    def test_scanner_min_bar_days(self):
        """选股窗口下限：涨停回看 110 交易日需要比默认 150 天更长的窗口"""
        from client.services import strategy_scanner
        assert strategy_scanner._SCANNER_MIN_BAR_DAYS.get("shadow-lure", 0) >= 250

    def test_load_daily_exposes_amount_and_turnover(self):
        """_load_daily 需暴露 amount/turnover_rate（市值过滤依赖这两列）"""
        import inspect

        from client.services import strategy_scanner as sc
        src = inspect.getsource(sc._load_daily)
        assert "amount" in src
        assert "turnover_rate" in src


# ── 端到端回测 ──

class TestBacktraderEngine:
    """BacktraderEngine 端到端：信号与形态标注"""

    def test_backtest_produces_signals(self):
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        loader = get_strategy_loader()
        b = make_shadow_series(buy_kind="up")
        kline = {
            "code": MAIN_CODE, "name": "测试股",
            "dates": b["dates"], "open": b["open"].tolist(),
            "high": b["high"].tolist(), "low": b["low"].tolist(),
            "close": b["close"].tolist(), "volume": b["volume"].tolist(),
        }
        result = BacktraderEngine().run(
            "shadow-lure", MAIN_CODE,
            kline=kline,
            strategy_cls=loader.get_strategy("shadow-lure"),
            meta=loader.get_meta("shadow-lure"),
            params={"min_bars": 30},
        )
        assert result["strategy_key"] == "shadow-lure"
        assert any(s["signal"] == "buy" for s in result["signals"])
