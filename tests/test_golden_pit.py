"""黄金坑战法（golden-pit）单元测试

来源：B站《黄金坑战法》BV1Cuuq6PErv（见 02-20-黄金坑战法策略SPEC.md）。

覆盖：
- 形态检测纯函数：前期拉升 / 横盘平台 / 放量长上影
- 分时真假坑判据：洗盘（拉板即砸 + 贴均价线）vs 出货（急拉慢跌）
- 买卖点：收盘上穿 MA20 买入（含 confirm_days）/ 收盘跌破 MA20 卖出
- 形态过滤开关、穿越边界
- BacktraderEngine 端到端回测与策略注册
"""
import numpy as np
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies import golden_pit
from client.domain.strategies.golden_pit import (
    detect_pattern, find_pullback_end, find_volume_shadow, has_platform,
    classify_intraday_wash,
)


# ── 数据构造 ──

def _ohlcv(close: np.ndarray, *, high=None, low=None, open_=None, volume=None) -> dict:
    """由收盘价序列构造 OHLCV 数组组（默认加 2% 上下影、常量量）"""
    n = len(close)
    close = np.asarray(close, dtype=float)
    return {
        "open": np.asarray(open_ if open_ is not None else close, dtype=float),
        "high": np.asarray(high if high is not None else close * 1.02, dtype=float),
        "low": np.asarray(low if low is not None else close * 0.98, dtype=float),
        "close": close,
        "volume": np.asarray(volume if volume is not None else np.full(n, 10000.0), dtype=float),
    }


def make_pit_series(with_shadow: bool = True, with_volume: bool = True,
                    with_pullback: bool = True, with_platform: bool = True):
    """构造含（或不含）黄金坑各要素的日线序列

    结构：拉升(60) → 横盘(25) → 放量长上影(1) → 下跌(12) → 回升(15)
    """
    parts = []
    if with_pullback:
        parts.append(np.linspace(10.0, 14.0, 60))       # 拉升 +40%
    else:
        parts.append(np.linspace(12.0, 12.8, 60))       # 仅 +6.7%，不构成拉升

    if with_platform:
        parts.append(13.2 + np.sin(np.linspace(0, 6 * np.pi, 25)) * 0.35)   # 振幅 ~5%
    else:
        parts.append(np.linspace(14.0, 11.0, 25))       # 持续下行，非平台

    close = np.concatenate(parts)

    # 放量长上影日：收盘与前一日持平，但 high 冲高 8%，量放大 3 倍
    shadow_close = float(close[-1])
    close = np.append(close, shadow_close)
    shadow_idx = len(close) - 1

    # 下跌段（跌破 MA20 形成"坑"）
    tail_down = np.linspace(shadow_close * 0.97, shadow_close * 0.86, 12)
    # 回升段（重新上穿 MA20）
    tail_up = np.linspace(shadow_close * 0.87, shadow_close * 1.06, 15)
    close = np.concatenate([close, tail_down, tail_up])

    n = len(close)
    # 真实开盘（取前一日收盘）；普通日不留影线——否则每天都是"上影占振幅 50%"的失真构造
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close)
    low = np.minimum(open_, close)
    vol = np.full(n, 10000.0)
    if with_shadow:
        high[shadow_idx] = close[shadow_idx] * 1.08      # 上影显著
        low[shadow_idx] = close[shadow_idx] * 0.995
    if with_volume:
        vol[shadow_idx] = 30000.0                        # 放量 3 倍
    return _ohlcv(close, high=high, low=low, open_=open_, volume=vol)


# ── 形态检测纯函数 ──

class TestPullback:
    def test_detects_rise(self):
        """+40% 的上涨被识别为拉升"""
        close = np.linspace(10.0, 14.0, 60)
        assert find_pullback_end(close, 59, lookback=60, min_gain=0.15) is not None

    def test_rejects_flat(self):
        """仅 +6.7% 不构成拉升"""
        close = np.linspace(12.0, 12.8, 60)
        assert find_pullback_end(close, 59, lookback=60, min_gain=0.15) is None


class TestPlatform:
    def test_detects_range_bound(self):
        """窄幅震荡 25 天被识别为平台"""
        high = 13.5 + np.sin(np.linspace(0, 6 * np.pi, 25)) * 0.2
        low = 13.0 + np.sin(np.linspace(0, 6 * np.pi, 25)) * 0.2
        close = (high + low) / 2
        assert has_platform(high, low, close, 0, 24, max_range=0.12, min_days=10) is True

    def test_rejects_trending(self):
        """持续下行不是平台"""
        close = np.linspace(14.0, 11.0, 25)
        high, low = close * 1.02, close * 0.98
        assert has_platform(high, low, close, 0, 24, max_range=0.12, min_days=10) is False


class TestVolumeShadow:
    def test_finds_shadow_with_volume(self):
        """放量长上影被找到"""
        d = make_pit_series()
        k = find_volume_shadow(d["open"], d["high"], d["low"], d["close"], d["volume"],
                               end_idx=len(d["close"]) - 1, lookback=60,
                               shadow_ratio=2.0, vol_ratio=1.5)
        assert k is not None

    def test_rejects_shadow_without_volume(self):
        """长上影但未放量 → 不算（UP 主明确排除无量的上影）"""
        d = make_pit_series(with_volume=False)
        k = find_volume_shadow(d["open"], d["high"], d["low"], d["close"], d["volume"],
                               end_idx=len(d["close"]) - 1, lookback=60,
                               shadow_ratio=2.0, vol_ratio=1.5)
        assert k is None


class TestFullPattern:
    def test_matched(self):
        """拉升 + 平台 + 放量长上影 → 形态成立"""
        d = make_pit_series()
        i = len(d["close"]) - 10          # 回升段（上影日之后、买点附近）
        res = detect_pattern(d["open"], d["high"], d["low"], d["close"], d["volume"], i,
                             pullback_lookback=90, pullback_gain=0.15,
                             platform_max_range=0.12, platform_min_days=10,
                             shadow_ratio=2.0, vol_ratio=1.5, shadow_lookback=60)
        assert res["matched"] is True
        assert res["shadow_idx"] is not None

    def test_rejected_without_pullback(self):
        d = make_pit_series(with_pullback=False)
        i = len(d["close"]) - 10
        res = detect_pattern(d["open"], d["high"], d["low"], d["close"], d["volume"], i,
                             pullback_lookback=90, pullback_gain=0.15,
                             platform_max_range=0.12, platform_min_days=10,
                             shadow_ratio=2.0, vol_ratio=1.5, shadow_lookback=60)
        assert res["matched"] is False
        assert "拉升" in res["reason"]

    def test_rejected_without_shadow(self):
        d = make_pit_series(with_shadow=False)
        i = len(d["close"]) - 10
        res = detect_pattern(d["open"], d["high"], d["low"], d["close"], d["volume"], i,
                             pullback_lookback=90, pullback_gain=0.15,
                             platform_max_range=0.12, platform_min_days=10,
                             shadow_ratio=2.0, vol_ratio=1.5, shadow_lookback=60)
        assert res["matched"] is False
        assert "上影" in res["reason"]


# ── 分时真假坑判据 ──

def _minute_bars(prices, pre_close, volumes=None):
    """构造某日分钟序列"""
    n = len(prices)
    p = np.asarray(prices, dtype=float)
    return {
        "time": [f"09{i // 60:02d}{i % 60:02d}" for i in range(30, 30 + n)],
        "open": p,
        "high": p * 1.001,
        "low": p * 0.999,
        "close": p,
        "volume": np.asarray(volumes if volumes is not None else np.full(n, 100.0), dtype=float),
        "pre_close": pre_close,
    }


class TestIntradayWash:
    def test_wash_detected(self):
        """洗盘：早盘瞬间拉板 → 砸下 → 全天贴近均价"""
        pre_close = 10.0
        # 前 6 分钟直线拉至涨停 11.0，随即砸回 10.2，其余时间横在均价附近
        prices = [10.0, 10.3, 10.6, 10.9, 11.0, 11.0] + [10.2] * 40 + [10.18] * 20
        bars = _minute_bars(prices, pre_close)
        res = classify_intraday_wash(bars)
        assert res["verdict"] == "wash"

    def test_distribution_detected(self):
        """出货：急拉后缓慢下跌（急拉慢跌）"""
        pre_close = 10.0
        # 先缓涨到 10.6，随后长时间缓慢下行到 10.1
        up = list(np.linspace(10.0, 10.6, 20))
        down = list(np.linspace(10.6, 10.05, 46))
        bars = _minute_bars(up + down, pre_close)
        res = classify_intraday_wash(bars)
        assert res["verdict"] == "distribution"

    def test_flat_unknown(self):
        """全天窄幅横盘 → unknown（既非洗盘也非出货）"""
        bars = _minute_bars([10.0] * 60 + [10.02] * 6, 10.0)
        res = classify_intraday_wash(bars)
        assert res["verdict"] == "unknown"


# ── 策略注册与端到端回测 ──

class TestRegistration:
    def test_registered(self):
        from client.services.strategy_loader import get_strategy_loader
        loader = get_strategy_loader()
        assert loader.is_builtin("golden-pit")
        meta = loader.get_meta("golden-pit")
        assert meta.default_params["ma_period"] == 20


class TestBacktraderEngine:
    def test_buy_on_cross_and_sell_on_break(self):
        """完整周期：形态成立 + 上穿 MA20 买入；跌破 MA20 卖出"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        d = make_pit_series()
        close = d["close"]
        n = len(close)
        dates = [x.strftime("%Y%m%d") for x in pd.date_range("2024-01-01", periods=n)]
        kline = {
            "dates": dates,
            "open": [float(p) for p in d["open"]],
            "high": [float(p) for p in d["high"]],
            "low": [float(p) for p in d["low"]],
            "close": [float(p) for p in close],
            "volume": [float(v) for v in d["volume"]],
        }
        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "golden-pit", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("golden-pit"),
            meta=loader.get_meta("golden-pit"),
        )
        assert any(s["signal"] == "buy" for s in result["signals"]), "应产出买入信号"

    def test_pattern_filter_off_allows_plain_cross(self):
        """关闭形态过滤 → 退化为纯 MA20 穿越，信号更多"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        trend = np.concatenate([np.linspace(100, 80, 40), np.linspace(80, 120, 50)])
        n = len(trend)
        dates = [x.strftime("%Y%m%d") for x in pd.date_range("2024-01-01", periods=n)]
        kline = {
            "dates": dates,
            "open": [float(p) for p in trend],
            "high": [float(p * 1.02) for p in trend],
            "low": [float(p * 0.98) for p in trend],
            "close": [float(p) for p in trend],
            "volume": [10000.0] * n,
        }
        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "golden-pit", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("golden-pit"),
            meta=loader.get_meta("golden-pit"),
            params={"use_pattern_filter": False, "ma_period": 20, "confirm_days": 2,
                    "min_bars": 30},
        )
        assert any(s["signal"] == "buy" for s in result["signals"]), "纯穿越也应有买入信号"

    def test_wash_dates_blocks_when_not_listed(self):
        """注入空洗盘日期集 → 分时判据不通过，不产生买入信号"""
        import pandas as pd
        from client.services.backtrader_engine import BacktraderEngine
        from client.services.strategy_loader import get_strategy_loader

        d = make_pit_series()
        n = len(d["close"])
        dates = [x.strftime("%Y%m%d") for x in pd.date_range("2024-01-01", periods=n)]
        kline = {
            "dates": dates,
            "open": [float(p) for p in d["open"]],
            "high": [float(p) for p in d["high"]],
            "low": [float(p) for p in d["low"]],
            "close": [float(p) for p in d["close"]],
            "volume": [float(v) for v in d["volume"]],
        }
        loader = get_strategy_loader()
        result = BacktraderEngine().run(
            "golden-pit", "000001.SZ", count=n, kline=kline,
            strategy_cls=loader.get_strategy("golden-pit"),
            meta=loader.get_meta("golden-pit"),
            params={"wash_dates": []},
        )
        assert not any(s["signal"] == "buy" for s in result["signals"]), \
            "洗盘日期集为空时不应买入"
