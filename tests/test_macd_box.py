"""
MACD 品字形箱体策略单元测试（品柱判定严格化）

覆盖 2026-08-07 品柱判定增强（02-01 spec 变更记录）：
- 方案 A：min_strength 品字形最小强度门槛（弱峰不识别）
- 方案 C：右侧下降趋势严格化（right_down >= 2×right_up，滤除右侧回升的伪峰）

直接构造 hist/high/low 序列测 _find_price_box 纯函数与右侧趋势判定，
不依赖真实 QMT。
"""
import pytest
pytestmark = pytest.mark.unit

import numpy as np

from client.domain.strategies.macd_box import (
    _find_price_box, _is_valid_right_trend, _recent_crossed,
    _strength_percentile, STRATEGY_META, Strategy, detect_pin_bars,
    scan_recent_buy,
)


def _box(hist: list[float], min_strength: float = 0.7,
         expiry: int = 15, vol: list[float] | None = None,
         min_volume_ratio: float = 0.0) -> dict:
    """对给定红柱 hist 序列跑 _find_price_box（high/low 固定，不影响形态判定）

    默认 min_strength/expiry 是本文件的固定构造口径，**与策略当前默认值无关**
    （策略默认值随时可变，用例需要的是显式可见的构造参数）。
    """
    high = np.asarray([10.0] * len(hist))
    low = np.asarray([9.0] * len(hist))
    return _find_price_box(high, low, np.asarray(hist, dtype=float),
                           check_red=True, expiry=expiry,
                           min_strength=min_strength,
                           vol=None if vol is None else np.asarray(vol, dtype=float),
                           min_volume_ratio=min_volume_ratio)


class TestStrengthPercentile:
    """min_strength 新口径（2026-09-24）：峰值 |hist| 在近 N 日分布中的分位

    旧口径 `(mid - 两侧均值) / 两侧均值` 是**相对比例**，会系统性偏向矮柱：
    矮柱的小波动相对幅度大、高柱的宽顶相对幅度小，导致顶部宽顶的高柱峰
    被拒、几乎看不见的矮柱峰反而通过。改为**绝对高度分位**后方向翻转。
    """

    def test_high_bar_scores_high(self):
        """背景矮平 + 突兀高柱 → 分位 1.0"""
        abs_hist = np.asarray([0.2] * 10 + [1.0, 1.06, 1.0] + [0.2] * 10)
        assert _strength_percentile(abs_hist, 11, window=60) == 1.0

    def test_low_bar_in_high_background_scores_low(self):
        """整体高柱背景下的矮峰 → 分位低（旧口径下这类反而通过）"""
        abs_hist = np.asarray([3.0] * 15 + [0.1] * 10
                              + [0.09, 0.12, 0.09] + [0.1] * 5)
        assert _strength_percentile(abs_hist, 26, window=60) < 0.7


class TestPinDetection:
    """端到端：高柱宽顶入选、矮峰不入选（2026-09-24 强度口径变更）"""

    def test_wide_top_high_bar_passes(self):
        """高柱宽顶（旧口径强度仅 0.06，会被拒）→ 新口径入选"""
        hist = [0.2] * 10 + [1.0, 1.06, 1.0] + [0.2] * 10
        assert _box(hist)["found"] is True

    def test_short_peak_in_high_background_rejected(self):
        """高柱背景下的矮峰（旧口径强度 0.11，会通过）→ 新口径拒绝"""
        hist = [1.5] * 12 + [0.4, 0.5, 0.4] + [1.5] * 12
        assert _box(hist)["found"] is False


class TestVolumeGate:
    """顶部（红柱）品柱量能门槛：低量能的顶部峰不进入品柱计算

    只作用于**红柱（顶部）**——实测底部绿柱品柱 77.9% 天然缩量（中位量比
    0.75，顶部红柱为 1.40），对绿柱加门槛会把买入端基本砍光（门槛 1.0 时
    绿柱保留仅 22.1%）。故绿柱不受此门槛约束。
    """

    # 高柱宽顶：center=26 是唯一局部峰，形态与分位强度均可通过
    RED_HIST = [0.2] * 25 + [1.0, 1.06, 1.0] + [0.2] * 10

    @staticmethod
    def _vol(n: int, ratio: float) -> list[float]:
        """量序列：常态 100，品柱当日 = 100 × ratio"""
        v = [100.0] * n
        v[26] = 100.0 * ratio
        return v

    def test_low_volume_red_pin_rejected(self):
        """顶部品柱当日缩量（量比 0.5 < 1.0）→ 不进入品柱"""
        hist = self.RED_HIST
        assert _box(hist, vol=self._vol(len(hist), 0.5),
                    min_volume_ratio=1.0)["found"] is False

    def test_high_volume_red_pin_passes(self):
        """顶部品柱当日放量（量比 1.5 ≥ 1.0）→ 进入品柱"""
        hist = self.RED_HIST
        assert _box(hist, vol=self._vol(len(hist), 1.5),
                    min_volume_ratio=1.0)["found"] is True

    def test_gate_disabled_when_ratio_zero(self):
        """min_volume_ratio=0 → 门槛关闭，缩量顶部峰也能入选"""
        hist = self.RED_HIST
        assert _box(hist, vol=self._vol(len(hist), 0.5),
                    min_volume_ratio=0.0)["found"] is True

    def test_green_pin_not_gated(self):
        """绿柱（底部）不受量能门槛约束——底部缩量是常态，不是缺陷"""
        hist = [-0.2] * 25 + [-1.0, -1.06, -1.0] + [-0.2] * 10
        vol = [100.0] * len(hist)
        vol[26] = 50.0                      # 量比 0.5，若加门槛会被拒
        high = np.asarray([10.0] * len(hist))
        low = np.asarray([9.0] * len(hist))
        res = _find_price_box(high, low, np.asarray(hist, dtype=float),
                              check_red=False, min_strength=0.7,
                              vol=np.asarray(vol, dtype=float),
                              min_volume_ratio=1.0)
        assert res["found"] is True


class TestRightTrend:
    """右侧下降趋势一致性（2026-09-24 放宽为 降 > 升）"""

    def test_monotonic_descending_passes(self):
        """右侧单调下降 → 通过"""
        assert _is_valid_right_trend(0, 1) is True
        assert _is_valid_right_trend(0, 5) is True

    def test_balanced_rejected(self):
        """右侧升降平衡 → 拒绝"""
        assert _is_valid_right_trend(1, 1) is False
        assert _is_valid_right_trend(2, 2) is False

    def test_descending_two_to_one_passes(self):
        """2 降 1 升 → 通过（降 > 升）"""
        assert _is_valid_right_trend(1, 2) is True

    def test_descending_three_to_two_passes(self):
        """3 降 2 升 → 通过（2026-09-24 放宽回旧口径，明确接受右侧仍有回升的峰）"""
        assert _is_valid_right_trend(2, 3) is True

    def test_descending_four_to_two_passes(self):
        """4 降 2 升 → 通过"""
        assert _is_valid_right_trend(2, 4) is True

    def test_single_step_up_rejected(self):
        """右侧仅 1 步且为上升 → 拒绝（降 0 / 升 1，不满足降多于升）"""
        assert _is_valid_right_trend(1, 0) is False


class TestRecentCrossed:
    """RH3：evaluate_signal 去抖 helper——近 debounce 根内已穿越则不重复报信号"""

    def test_up_crossed_within_debounce(self):
        """近 debounce 根内已上穿 level → True（应去抖）"""
        close = np.asarray([9.0, 9.2, 10.8, 11.0, 11.2])  # 第3根上穿 10.0
        assert _recent_crossed(close, 10.0, "up", debounce=8) is True

    def test_up_not_crossed_recently(self):
        """近 debounce 根内未上穿 → False（应报信号）"""
        close = np.asarray([9.0, 9.1, 9.3, 9.5, 10.2])  # 仅当前根上穿
        assert _recent_crossed(close, 10.0, "up", debounce=8) is False

    def test_up_crossed_then_fell_back(self):
        """曾上穿但回落较多，当前根再次上穿 → 窗口内仍算已穿越（与回测 debounce 一致）"""
        close = np.asarray([10.8, 9.4, 9.6, 9.8, 10.2])
        assert _recent_crossed(close, 10.0, "up", debounce=8) is True

    def test_down_crossed_within_debounce(self):
        """近 debounce 根内已下穿 level → True"""
        close = np.asarray([11.0, 10.8, 9.9, 9.7, 9.5])  # 第3根下穿 10.0
        assert _recent_crossed(close, 10.0, "down", debounce=8) is True

    def test_down_not_crossed_recently(self):
        """近 debounce 根内未下穿 → False"""
        close = np.asarray([11.0, 10.8, 10.6, 10.4, 9.8])  # 仅当前根下穿
        assert _recent_crossed(close, 10.0, "down", debounce=8) is False

    def test_zero_debounce_disables(self):
        """debounce<=0 → 不去抖恒 False"""
        close = np.asarray([9.0, 9.2, 10.8, 11.0, 11.2])
        assert _recent_crossed(close, 10.0, "up", debounce=0) is False

    def test_current_root_cross_only(self):
        """仅当前根穿越、窗口内无穿越 → False（当前根不算）"""
        close = np.asarray([9.0, 9.1, 9.2, 9.3, 10.5])
        assert _recent_crossed(close, 10.0, "up", debounce=3) is False


class TestBoxExpiry:
    """箱体时效窗口（2026-09-24 放宽 7 → 15 个交易日）"""

    @staticmethod
    def _seq(tail: int) -> list[float]:
        """构造唯一品柱在 index 2 的红柱序列，其后接 tail 根单调下降的红柱

        尾巴单调下降不会产生新的局部峰，故 index 2（3.0 高于两侧 2.0）
        是唯一品柱；品柱距末尾的距离 = tail + 2。
        """
        return [1.0, 2.0, 3.0, 2.0, 1.5] + [1.5 - 0.05 * (k + 1)
                                            for k in range(tail)]

    def test_beyond_old_window_missed_with_expiry_7(self):
        """品柱距末尾 14 根：旧窗口（7）失效，新窗口（15）仍有效"""
        hist = self._seq(12)
        assert _box(hist, expiry=7)["found"] is False
        assert _box(hist, expiry=15)["found"] is True

    def test_within_old_window_found_by_both(self):
        """品柱距末尾 7 根：新旧窗口都能找到（对照，确认放宽不改变窗口内行为）"""
        hist = self._seq(5)
        assert _box(hist, expiry=7)["found"] is True
        assert _box(hist, expiry=15)["found"] is True


class TestDefaultsContract:
    """默认参数契约：代码默认值与元数据两份拷贝保持一致（2026-09-29 全市场寻优）"""

    def test_strategy_meta_params(self):
        """STRATEGY_META 默认值：box_expiry=12 / min_strength=0.6 / debounce_bars=12

        2026-09-29 由全市场 4149 只参数寻优确定（demo/macd_box_opt/），
        详见 spec 02-01 §8 变更记录。
        """
        assert STRATEGY_META["params"]["box_expiry"] == 12
        assert STRATEGY_META["params"]["min_strength"] == 0.6
        assert STRATEGY_META["params"]["debounce_bars"] == 12
        assert STRATEGY_META["params"]["min_volume_ratio"] == 1.0

    def test_strategy_class_params_defaults(self):
        """Strategy.params 类默认值与 STRATEGY_META 一致"""
        assert Strategy.params.box_expiry == 12
        assert Strategy.params.min_strength == 0.6
        assert Strategy.params.debounce_bars == 12
        assert Strategy.params.min_volume_ratio == 1.0

    def test_loader_default_params_match_strategy_meta(self):
        """strategy_loader 的 _BUILTIN_METAS 拷贝与 STRATEGY_META 逐项一致（防漂移）"""
        from client.services.strategy_loader import _BUILTIN_META_MAP

        dp = _BUILTIN_META_MAP["macd-box"].default_params
        for key, value in STRATEGY_META["params"].items():
            assert dp.get(key) == value, f"{key} 两份拷贝不一致"


class TestOptimizedDefaults:
    """2026-09-29 全市场寻优后的默认值：四个入口间不得漂移（spec 02-01 §8）

    默认值在代码里有四份拷贝（STRATEGY_META / Strategy.params / 两个纯函数签名 /
    scan_recent_buy 的 dict.get 兜底），漏改任何一份都会造成「同一策略两种口径」。
    """

    def test_pure_function_defaults_match_meta(self):
        """_find_price_box / detect_pin_bars 的签名默认值 == STRATEGY_META"""
        import inspect

        meta = STRATEGY_META["params"]
        for fn in (_find_price_box, detect_pin_bars):
            sig = inspect.signature(fn)
            for arg, key in (("expiry", "box_expiry"),
                             ("min_strength", "min_strength"),
                             ("min_volume_ratio", "min_volume_ratio")):
                assert sig.parameters[arg].default == meta[key], \
                    f"{fn.__name__}.{arg} 与 STRATEGY_META 漂移"

    def test_strategy_params_all_keys_match_meta(self):
        """Strategy.params 全项 == STRATEGY_META（既有用例只比 4 个关键项）"""
        for key, value in STRATEGY_META["params"].items():
            assert getattr(Strategy.params, key) == value, f"{key} 两份拷贝不一致"

    def test_scan_recent_buy_uses_meta_defaults(self, monkeypatch):
        """scan_recent_buy 省略参数时，下传给 evaluate_bar 的 kw == 元数据默认值"""
        import client.domain.strategies.macd_box as mb

        seen: list[dict] = []
        real = mb.evaluate_bar

        def spy(high, low, close, vol, hist, i, **kw):
            seen.append(kw)
            return real(high, low, close, vol, hist, i, **kw)

        monkeypatch.setattr(mb, "evaluate_bar", spy)
        n = 300
        t = np.arange(n, dtype=float)
        close = 10.0 + np.sin(t / 7.0) * 1.5
        mb.scan_recent_buy(np.full(n, 11.0), np.full(n, 9.0), close,
                           np.full(n, 10000.0),
                           [f"2020{(i // 28) + 1:02d}{(i % 28) + 1:02d}"
                            for i in range(n)],
                           params={"min_bars": 30}, lookback_days=5)

        assert seen, "测试数据未进入 evaluate_bar（需先能产出非 nan hist）"
        meta = STRATEGY_META["params"]
        for kw in seen:
            assert kw["box_expiry"] == meta["box_expiry"]
            assert kw["min_strength"] == meta["min_strength"]
            assert kw["min_volume_ratio"] == meta["min_volume_ratio"]


class TestScanRecentBuy:
    """全市场选股入口（2026-09-25）：与回测共用 evaluate_bar 同一判定源

    精确命中的端到端验证依赖真实行情（实测：全市场 6910 只 / 命中 742 / 18.6s），
    此处锁定契约面——数据不足不误报、无异动形态不误报、命中结构完整。
    """

    @staticmethod
    def _flat(n: int, base: float = 10.0):
        close = np.asarray([base] * n, dtype=float)
        return close * 1.02, close * 0.98, close, np.ones(n) * 10000.0

    @staticmethod
    def _dates(n: int) -> list:
        return [f"2026{i:04d}" for i in range(n)]

    def test_insufficient_bars_returns_empty(self):
        """K 线不足 min_bars → 空（不误报）"""
        high, low, close, vol = self._flat(10)
        assert scan_recent_buy(high, low, close, vol, self._dates(10),
                               params={"min_bars": 30}, lookback_days=5) == []

    def test_flat_series_no_hit(self):
        """纯横盘（MACD 无柱体品字形）→ 无命中"""
        high, low, close, vol = self._flat(120)
        assert scan_recent_buy(high, low, close, vol, self._dates(120),
                               params={"min_bars": 30}, lookback_days=5) == []

    def test_monotonic_rise_has_no_buy(self):
        """单调上涨只产生红柱，不存在「底部承接箱体」（绿柱）→ 不产生买入"""
        close = np.linspace(10.0, 20.0, 120)
        high, low = close * 1.02, close * 0.98
        vol = np.ones(120) * 10000.0
        assert scan_recent_buy(high, low, close, vol, self._dates(120),
                               params={"min_bars": 30}, lookback_days=5) == []

    def test_hits_have_full_structure(self):
        """若命中，字段齐全、方向为 buy、价格为正（结构契约）"""
        # 尖底反转：先跌出绿柱箱体，再放量上突破
        close = np.concatenate([np.linspace(20.0, 10.0, 80),
                                np.linspace(10.0, 16.0, 40)])
        n = len(close)
        high, low = close * 1.02, close * 0.98
        vol = np.ones(n) * 10000.0
        vol[-35:] = 30000.0                      # 突破段放量
        hits = scan_recent_buy(high, low, close, vol, self._dates(n),
                               params={"min_bars": 30}, lookback_days=5)
        for h in hits:
            assert set(h) == {"date", "signal", "reason", "price"}
            assert h["signal"] == "buy"
            assert h["price"] > 0
            assert h["reason"]

    def test_lookback_zero_returns_empty(self):
        """lookback_days=0（不回看）→ 空"""
        close = np.concatenate([np.linspace(20.0, 10.0, 80),
                                np.linspace(10.0, 16.0, 40)])
        n = len(close)
        high, low = close * 1.02, close * 0.98
        vol = np.ones(n) * 10000.0
        assert scan_recent_buy(high, low, close, vol, self._dates(n),
                               params={"min_bars": 30}, lookback_days=0) == []
