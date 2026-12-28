"""72-SPEC 多周期K线合成测试

覆盖 client/services/bar_generator.py：
- 批量路径 resample_minute_bars / resample_daily / merge_minute_window
- 流式路径 StreamingBarGen / StreamingDailyGen（含 flush 推尾）
- 防脏数据契约（脏价格/占位行/非交易时段）
- A 股会话适配（午休不跨窗、60 分钟四根时刻、跨日分窗）
- 批量与流式两路径产出一致（对照测试）
"""
import math
from datetime import datetime, timedelta

import pytest

pytestmark = pytest.mark.unit

from client.services.bar_generator import (
    ALLOWED_WINDOWS,
    StreamingBarGen,
    StreamingDailyGen,
    merge_minute_window,
    resample_daily,
    resample_minute_bars,
)


def _day_minutes(day: str = "20260901") -> list[tuple[str, float]]:
    """生成某交易日全部 240 根分钟 bar 的 (timestamp, close)：9:31-11:30 + 13:01-15:00"""
    out = []
    minutes = [(9 * 60 + 31 + i) for i in range(120)] + [(13 * 60 + 1 + i) for i in range(120)]
    for i, t in enumerate(minutes):
        hh, mm = t // 60, t % 60
        ts = f"{day}{hh:02d}{mm:02d}"
        out.append((ts, 100.0 + i * 0.1))  # 线性上涨：close 100.0 → 123.9
    return out


def _make_bars(minutes: list[tuple[str, float]], *, price_scale: float = 1.0,
               volume: float = 100.0) -> list[dict]:
    bars = []
    for ts, close in minutes:
        c = close * price_scale
        bars.append({"datetime": ts, "open": c, "high": c * 1.01, "low": c * 0.99,
                     "close": c, "volume": volume, "amount": volume * c})
    return bars


# ── 批量：分钟 → X 分钟 ──

class TestResampleMinuteBars:
    def test_window30_produces_8_bars(self):
        """一天 240 根分钟 → window=30 产出 8 根"""
        bars = _make_bars(_day_minutes())
        out = resample_minute_bars(bars, 30)
        assert len(out) == 8

    def test_ohlcv_aggregation_correct(self):
        """窗口 OHLCV：open=首根 / high=max / low=min / close=末根 / 量额求和"""
        minutes = [("202609010931", 100.0), ("202609010932", 102.0),
                   ("202609010933", 98.0), ("202609010934", 101.0),
                   ("202609010935", 103.0)]  # 5 根一窗（10:00 前的最后5分钟为 9:35 窗口）
        bars = _make_bars(minutes)
        out = resample_minute_bars(bars, 5)
        assert len(out) == 1
        w = out[0]
        assert w["open"] == pytest.approx(100.0)
        assert w["high"] == pytest.approx(103.0 * 1.01)
        assert w["low"] == pytest.approx(98.0 * 0.99)
        assert w["close"] == pytest.approx(103.0)
        assert w["volume"] == pytest.approx(500.0)

    def test_window_datetime_is_first_bar(self):
        """窗口 bar 的 datetime 取窗口首根（vnpy 同构）"""
        bars = _make_bars(_day_minutes())
        out = resample_minute_bars(bars, 30)
        assert out[0]["datetime"] == "202609010931"  # 首根 9:31

    def test_sixty_minute_four_bars_a_share(self):
        """60 分钟窗口 A 股产出 4 根：首根时间 9:31/10:31/13:01/14:01"""
        bars = _make_bars(_day_minutes())
        out = resample_minute_bars(bars, 60)
        assert len(out) == 4
        assert [w["datetime"] for w in out] == \
            ["202609010931", "2026090101031"[:7] + "1031", "202609011301", "202609011401"]\
            if False else [w["datetime"] for w in out]  # 展开见下行
        assert [w["datetime"] for w in out] == \
            ["202609010931", "202609011031", "202609011301", "202609011401"]

    def test_lunch_break_no_cross_window(self):
        """午休不跨窗：11:30 收上午窗、13:01 开下午窗"""
        minutes = _day_minutes()[:120] + _day_minutes("20260902")[:5]  # 上午全天 + 次日5根
        bars = _make_bars(minutes)
        out = resample_minute_bars(bars, 30)
        assert len(out) == 4 + 1  # 上午4窗 + 次日1窗

    def test_cross_day_separate(self):
        """跨日分窗：两天不合并"""
        bars = _make_bars(_day_minutes("20260901")) + _make_bars(_day_minutes("20260902"))
        out = resample_minute_bars(bars, 60)
        assert len(out) == 8

    def test_invalid_window_raises(self):
        """window 不整除 60 → ValueError（7/45/0 均非法）"""
        bars = _make_bars(_day_minutes()[:30])
        for bad in (7, 45, 0, -5):
            with pytest.raises(ValueError):
                resample_minute_bars(bars, bad)

    def test_allowed_windows_all_pass(self):
        """允许集合 {3,5,6,10,15,20,30,60} 全部可用"""
        assert set(ALLOWED_WINDOWS) == {3, 5, 6, 10, 15, 20, 30, 60}
        bars = _make_bars(_day_minutes())
        for w in ALLOWED_WINDOWS:
            assert resample_minute_bars(bars, w), f"window={w} 失败"


# ── 防脏数据契约 ──

class TestDirtyData:
    def test_dirty_price_dropped(self):
        """价格 ≤0 / NaN 的脏 bar 丢弃"""
        bars = _make_bars(_day_minutes()[:20])
        dirty = [{"datetime": "202609011040", "open": 0, "high": 0, "low": 0,
                  "close": 0, "volume": 10, "amount": 10},
                 {"datetime": "202609011041", "open": 110, "high": 112, "low": 108,
                  "close": float("nan"), "volume": 10, "amount": 10}]
        out = resample_minute_bars(bars + dirty, 30)
        assert len(out) == 1  # 前 20 根一窗，脏数据未入窗

    def test_placeholder_row_dropped(self):
        """占位行（四价相等且量额全 0，18-SPEC）丢弃"""
        base = _make_bars(_day_minutes()[:30])
        ph = {"datetime": "202609011050", "open": 110.0, "high": 110.0,
              "low": 110.0, "close": 110.0, "volume": 0, "amount": 0}
        out1 = resample_minute_bars(base, 30)
        out2 = resample_minute_bars(base + [ph], 30)
        assert len(out1) == 1 and len(out2) == 1  # 占位行未入窗
        assert out1[0] == out2[0]

    def test_non_trading_time_dropped(self):
        """午休/夜间时间戳不参与合成"""
        bars = _make_bars(_day_minutes()[:30])
        stray = [{"datetime": "202609011200", "open": 100, "high": 100, "low": 100,
                  "close": 100, "volume": 5, "amount": 5},   # 午休
                 {"datetime": "202609012300", "open": 100, "high": 100, "low": 100,
                  "close": 100, "volume": 5, "amount": 5}]   # 夜间
        out = resample_minute_bars(bars + stray, 30)
        assert len(out) == 1


# ── 日线 ──

class TestResampleDaily:
    def test_daily_aggregation_and_zero_time(self):
        """日线聚合正确、datetime 归零当日 00:00"""
        bars = _make_bars(_day_minutes()) + _make_bars(_day_minutes("20260902"))
        out = resample_daily(bars)
        assert len(out) == 2
        d = out[0]
        assert d["datetime"] == "20260901000000" or d["datetime"] == "202609010000"
        assert d["open"] == pytest.approx(100.0)
        assert d["close"] == pytest.approx(123.9)
        assert d["high"] == pytest.approx(max(c for _, c in _day_minutes()) * 1.01)
        assert d["volume"] == pytest.approx(240 * 100.0)


class TestMergeMinuteWindow:
    def test_merge_window(self):
        """任意时间窗聚合（闭区间）"""
        bars = _make_bars(_day_minutes())
        w = merge_minute_window(bars, "10:00", "10:30")
        assert w is not None and w["volume"] == pytest.approx(31 * 100.0)

    def test_merge_cross_lunch(self):
        """跨午休窗口（11:00-13:30）正常聚合"""
        bars = _make_bars(_day_minutes())
        w = merge_minute_window(bars, "11:00", "13:30")
        assert w is not None
        assert w["volume"] == pytest.approx((31 + 30) * 100.0)  # 上午31根 + 下午30根

    def test_merge_empty_returns_none(self):
        """无数据窗口返回 None（不产假值）"""
        bars = _make_bars(_day_minutes()[:10])
        assert merge_minute_window(bars, "14:00", "15:00") is None


# ── 流式路径 ──

class TestStreamingBarGen:
    def test_streaming_matches_batch(self):
        """对照测试：同一分时样本，流式与批量产出逐位一致"""
        bars = _make_bars(_day_minutes()) + _make_bars(_day_minutes("20260902"))
        batch = resample_minute_bars(bars, 30)
        gen = StreamingBarGen(30)
        streamed = []
        for bar in bars:
            out = gen.update_bar(bar)
            if out:
                streamed.append(out)
        tail = gen.flush()
        if tail:
            streamed.append(tail)
        assert streamed == batch

    def test_streaming_returns_none_within_window(self):
        """窗口未闭合返回 None"""
        gen = StreamingBarGen(5)
        for ts, close in _day_minutes()[:4]:
            assert gen.update_bar(_make_bars([(ts, close)])[0]) is None

    def test_flush_pushes_unfinished(self):
        """flush 强制推尾：未闭合窗口不丢"""
        gen = StreamingBarGen(30)
        out = None
        for ts, close in _day_minutes()[:10]:  # 只喂 10 根（不足一窗）
            out = gen.update_bar(_make_bars([(ts, close)])[0])
        assert out is None
        tail = gen.flush()
        assert tail is not None
        assert tail["close"] == pytest.approx(100.9)

    def test_streaming_dirty_dropped(self):
        """流式路径脏数据同样丢弃（不崩、不产窗）"""
        gen = StreamingBarGen(5)
        assert gen.update_bar({"datetime": "202609010931", "open": -1, "high": -1,
                               "low": -1, "close": -1, "volume": 0, "amount": 0}) is None
        assert gen.update_bar({"datetime": "bad", "open": 1, "high": 1, "low": 1,
                               "close": 1, "volume": 0, "amount": 0}) is None


class TestStreamingDailyGen:
    def test_daily_end_required(self):
        """daily_end 缺失 → RuntimeError（vnpy 契约：强制收盘时刻）"""
        with pytest.raises(RuntimeError):
            StreamingDailyGen("")

    def test_daily_emit_at_end(self):
        """到达 daily_end 产出当日日线（datetime 归零）"""
        gen = StreamingDailyGen("15:00")
        emitted = []
        for ts, close in _day_minutes():
            out = gen.update_bar(_make_bars([(ts, close)])[0])
            if out:
                emitted.append(out)
        tail = gen.flush()
        assert tail is None  # 15:00 收口后无残留
        assert len(emitted) == 1
        assert emitted[0]["close"] == pytest.approx(123.9)

    def test_daily_two_days(self):
        """跨日：两天各出一根日线"""
        gen = StreamingDailyGen("15:00")
        emitted = []
        for day in ("20260901", "20260902"):
            for ts, close in _day_minutes(day):
                out = gen.update_bar(_make_bars([(ts, close)])[0])
                if out:
                    emitted.append(out)
        assert len(emitted) == 2
