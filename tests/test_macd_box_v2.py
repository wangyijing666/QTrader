"""macd-box-v2 单元测试：买点过滤（量能趋势 + 位置分位）与注册契约

v2 = v1 的全部逻辑 + **仅买点**追加两个过滤条件。依据
`docs/2026-09-29-macd-box买卖点质量研究.md`（全市场 4161 只 / 111,368 信号）：
基线买点前瞻10日 +1.107% / 胜率 49.1%，加本过滤后 +4.953% / 63.2%。

覆盖：
- `_buy_filter_ok` 边界（数据不足 / 量能 / 位置 / 两个开关）
- 选股契约面（数据不足与横盘不误报）—— 精确命中的端到端验证依赖真实行情
- 默认值防漂移（STRATEGY_META / Strategy.params / loader meta 三份拷贝）
- 注册契约（loader + 选股 scanner）
"""
import pytest
pytestmark = pytest.mark.unit

import numpy as np

from client.domain.strategies.macd_box_v2 import (
    DEFAULT_MAX_POS_60D,
    DEFAULT_MIN_VOL_TREND,
    STRATEGY_META,
    Strategy,
    _buy_filter_ok,
    detect_pin_bars,
    scan_recent_buy,
)

#: 两个条件的"关闭"取值（与实现约定一致）
_OFF_TREND = 0.0
_OFF_POS = 100.0


def _flat_seq(n: int, value: float = 10.0) -> np.ndarray:
    return np.full(n, value, dtype=float)


class TestBuyFilter:
    """`_buy_filter_ok`：两个条件各自可关闭，且数据不足时不放行"""

    def test_insufficient_bars_returns_false(self):
        """位置分位需要 60 根窗口 —— 不足时保守不发信号"""
        n = 59
        assert _buy_filter_ok(_flat_seq(n), _flat_seq(n, 100.0), n - 1,
                              _OFF_TREND, _OFF_POS) is False

    def test_both_disabled_passes_at_low(self):
        """两个条件都关闭 → 数据够就通过（退化为 v1 口径）"""
        n = 80
        close = np.linspace(10.0, 20.0, n)          # 位置在高位
        vol = np.concatenate([_flat_seq(n - 5, 300.0), _flat_seq(5, 50.0)])  # 且缩量
        assert _buy_filter_ok(close, vol, n - 1, _OFF_TREND, _OFF_POS) is True

    def test_volume_trend_shrink_rejected(self):
        """近5日均量 < 近20日均量×门槛 → 不通过（隔离位置条件）"""
        n = 80
        close = np.linspace(10.0, 20.0, n)
        vol = np.concatenate([_flat_seq(n - 5, 200.0), _flat_seq(5, 100.0)])
        assert _buy_filter_ok(close, vol, n - 1, DEFAULT_MIN_VOL_TREND, _OFF_POS) is False

    def test_volume_trend_expand_passes(self):
        """近5日均量 ≥ 近20日均量×门槛 → 通过（隔离位置条件）"""
        n = 80
        close = np.linspace(10.0, 20.0, n)
        vol = np.concatenate([_flat_seq(n - 5, 100.0), _flat_seq(5, 300.0)])
        assert _buy_filter_ok(close, vol, n - 1, DEFAULT_MIN_VOL_TREND, _OFF_POS) is True

    def test_position_high_rejected(self):
        """当前价在 60 日区间高位 → 不通过（隔离量能条件）"""
        n = 80
        close = np.concatenate([np.linspace(10.0, 20.0, n - 1), [20.0]])
        assert _buy_filter_ok(close, _flat_seq(n, 100.0), n - 1,
                              _OFF_TREND, DEFAULT_MAX_POS_60D) is False

    def test_position_low_passes(self):
        """当前价接近 60 日区间最低 → 通过（隔离量能条件）"""
        n = 80
        close = np.concatenate([np.linspace(20.0, 10.0, n - 1), [10.0]])
        assert _buy_filter_ok(close, _flat_seq(n, 100.0), n - 1,
                              _OFF_TREND, DEFAULT_MAX_POS_60D) is True

    def test_flat_price_range_rejected(self):
        """价格无振幅（区间上下沿相等）→ 分位不可判定，保守不通过"""
        n = 80
        assert _buy_filter_ok(_flat_seq(n), _flat_seq(n, 100.0), n - 1,
                              _OFF_TREND, DEFAULT_MAX_POS_60D) is False

    def test_both_conditions_must_hold(self):
        """量能满足但位置过高 → 仍不通过（两个条件是 AND）"""
        n = 80
        close = np.concatenate([np.linspace(10.0, 20.0, n - 1), [20.0]])   # 高位
        vol = np.concatenate([_flat_seq(n - 5, 100.0), _flat_seq(5, 300.0)])  # 放量
        assert _buy_filter_ok(close, vol, n - 1,
                              DEFAULT_MIN_VOL_TREND, DEFAULT_MAX_POS_60D) is False


class TestScanContract:
    """选股入口契约面：不误报（精确命中依赖真实行情，见 v1 同类测试的说明）"""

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
        """纯横盘（无柱体品字形）→ 无命中"""
        high, low, close, vol = self._flat(120)
        assert scan_recent_buy(high, low, close, vol, self._dates(120),
                               params={"min_bars": 30}, lookback_days=5) == []

    def test_filter_can_only_remove_not_add(self):
        """同一数据下，v2 的命中数 <= v1（过滤只减不增）"""
        from client.domain.strategies.macd_box import scan_recent_buy as v1_scan

        n = 300
        t = np.arange(n, dtype=float)
        close = 10.0 + np.sin(t / 7.0) * 1.5
        high, low = np.full(n, 11.5), np.full(n, 8.5)
        vol = np.ones(n) * 10000.0
        dates = self._dates(n)
        params = {"min_bars": 30, "box_expiry": 12, "min_strength": 0.6,
                  "min_volume_ratio": 1.0}

        n_v1 = len(v1_scan(high, low, close, vol, dates, params=params, lookback_days=60))
        n_v2 = len(scan_recent_buy(high, low, close, vol, dates,
                                   params=params, lookback_days=60))
        assert n_v2 <= n_v1


class TestDefaultsContract:
    """默认参数三份拷贝一致（照 v1 的防漂移守卫，spec 02-22）"""

    def test_v2_filter_defaults(self):
        """两个新过滤参数的默认值即为研究结论的"均衡档" """
        assert STRATEGY_META["params"]["min_vol_trend"] == 1.2
        assert STRATEGY_META["params"]["max_pos_60d"] == 30.0

    def test_strategy_params_match_meta(self):
        """Strategy.params 全项 == STRATEGY_META（防两份拷贝漂移）"""
        for key, value in STRATEGY_META["params"].items():
            assert getattr(Strategy.params, key) == value, f"{key} 两份拷贝不一致"

    def test_loader_meta_matches(self):
        """strategy_loader 的 _BUILTIN_METAS 拷贝与 STRATEGY_META 逐项一致"""
        from client.services.strategy_loader import _BUILTIN_META_MAP

        dp = _BUILTIN_META_MAP["macd-box-v2"].default_params
        for key, value in STRATEGY_META["params"].items():
            assert dp.get(key) == value, f"{key} 两份拷贝不一致"

    def test_shares_all_v1_params(self):
        """v2 必须继承 v1 的全部参数名（除两个新过滤项外逐项同名同默认）"""
        from client.domain.strategies.macd_box import STRATEGY_META as V1

        v2 = STRATEGY_META["params"]
        for key, value in V1["params"].items():
            assert v2.get(key) == value, f"v1 参数 {key} 在 v2 中缺失或默认值不同"

    def test_pure_function_signature_defaults(self):
        """detect_pin_bars / scan_recent_buy 的过滤参数默认值 == STRATEGY_META"""
        import inspect

        meta = STRATEGY_META["params"]
        sig = inspect.signature(detect_pin_bars)
        assert sig.parameters["min_vol_trend"].default == meta["min_vol_trend"]
        assert sig.parameters["max_pos_60d"].default == meta["max_pos_60d"]


class TestRegistration:
    """注册契约：loader 认得、选股器支持（照 test_shadow_lure 的注册守卫）"""

    def test_registered_in_loader(self):
        from client.services.strategy_loader import get_strategy_loader

        loader = get_strategy_loader()
        assert loader.is_builtin("macd-box-v2")
        meta = loader.get_meta("macd-box-v2")
        assert meta is not None
        assert meta.timeframe == "1d"

    def test_strategy_class_loadable(self):
        """loader 取到的类必须是 ABaseStrategy 子类（顶层名 Strategy 存在）"""
        import backtrader as bt

        from client.services.strategy_loader import get_strategy_loader

        cls = get_strategy_loader().get_strategy("macd-box-v2")
        assert cls is not None and issubclass(cls, bt.Strategy)

    def test_registered_for_scan(self):
        from client.services.strategy_scanner import supported_strategies

        assert "macd-box-v2" in supported_strategies()
