"""
feature_extractor 因子快照测试：talib 全量因子 + 分位数（02-xx spec）

快照为确定性计算（无 LLM），测试聚焦：
- 返回结构完整（factors / percentiles / patterns / trend / change_pct）
- 关键因子数值与 talib 直接计算结果一致（上涨序列 rsi>50 / trend=up / sma20>sma60）
- 分位数窗口正确（持续上涨 → 关键因子处于高位分位）
- 数据不足抛 ValueError；volume 全 0 时量能因子容错为 None
"""
import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.integration
from unittest.mock import patch

from client.services.feature_extractor import (
    build_snapshot, _percentile, _load_kline,
)


# ── 构造辅助 ──

def _make_rows(n: int = 300, end_date="2026-08-11", up: bool = True,
               seed: float = 10.0, volume_scale: float = 1e6):
    """构造确定性 K 线 rows（mock execute_query 返回）

    Args:
        n: K 线根数
        up: True 趋势上涨（固定种子噪声 + 趋势项，RSI/MACD 有波动），
            False 趋势下跌
        volume_scale: 基准成交量；0 时全部为 0（验证量能因子容错）
    """
    step = 0.08 if up else -0.08
    rng = np.random.RandomState(42)
    noise = rng.normal(0, 0.5, n)
    base = seed + step * np.arange(n, dtype=float) + noise
    o = base.copy()
    c = base + 0.05 if up else base - 0.05
    h = np.maximum(o, c) + 0.3
    l = np.minimum(o, c) - 0.3
    vol = (1.0 + 0.01 * np.arange(n)) * volume_scale
    dates = pd.date_range(end=end_date, periods=n, freq="B")  # 工作日（交易日近似）
    rows = []
    for i in range(n):
        rows.append({
            "stock_code": "600519.SH",
            "trade_date": dates[i],
            "open_price": round(float(o[i]), 2),
            "high_price": round(float(h[i]), 2),
            "low_price": round(float(l[i]), 2),
            "close_price": round(float(c[i]), 2),
            "volume": int(vol[i]),
        })
    return rows


def _mock_db(rows):
    """patch feature_extractor.execute_query（不连真实 MySQL）"""
    return patch("client.services.feature_extractor.execute_query",
                 return_value=rows)


# ── 1. 分位数辅助 _percentile ──

class TestPercentile:
    def test_last_value_high_percentile(self):
        """持续上涨序列：末值位于序列高位分位（>80）"""
        series = np.arange(100, dtype=float)
        last = series[-1]
        pct = _percentile(series, last)
        assert 80 <= pct <= 100

    def test_lowest_value_zero(self):
        """末值=序列最小值 → 分位 0"""
        series = np.array([5.0, 3.0, 7.0, 2.0])
        assert _percentile(series, 2.0) == 0.0

    def test_value_outside_range(self):
        """末值大于序列最大值 → 分位 100"""
        series = np.array([1.0, 2.0, 3.0])
        assert _percentile(series, 9.0) == 100.0

    def test_returns_rounded_int(self):
        """返回 0~100 整数"""
        series = np.arange(50, dtype=float)
        pct = _percentile(series, 30.0)
        assert isinstance(pct, int) and 0 <= pct <= 100


# ── 2. _load_kline 数据读取 ──

class TestLoadKline:
    def test_parses_rows_into_df(self):
        """rows → DataFrame，列名 trade_date/open/high/low/close/volume，日期升序"""
        rows = _make_rows(n=60)
        with _mock_db(rows):
            df = _load_kline("600519.SH", "2026-08-11", bars=60)
        assert list(df.columns) == ["trade_date", "open", "high", "low", "close", "volume"]
        assert len(df) == 60
        assert df["trade_date"].is_monotonic_increasing

    def test_limits_to_bars(self):
        """bars 参数限制返回最近根数"""
        rows = _make_rows(n=120)
        with _mock_db(rows):
            df = _load_kline("600519.SH", "2026-08-11", bars=50)
        assert len(df) == 50

    def test_empty_raises(self):
        """无数据抛 ValueError"""
        with _mock_db([]):
            try:
                _load_kline("600519.SH", "2026-08-11", bars=50)
                assert False, "应抛 ValueError"
            except ValueError:
                pass


# ── 3. build_snapshot 因子快照 ──

class TestBuildSnapshot:
    @pytest.fixture(autouse=True)
    def _mock_market_env(self):
        """build_snapshot 单测隔离大盘环境计算（避免触发 market_env 全市场查询/慢）"""
        with patch("client.services.feature_extractor._get_market_env",
                   return_value=None):
            yield

    def test_structure(self):
        """返回结构完整（stock_code/date/close/change_pct/factors/percentiles/patterns/trend）"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        assert snap["stock_code"] == "600519.SH"
        assert snap["date"] == "2026-08-11"
        assert snap["close"] > 0
        assert "change_pct" in snap
        assert "factors" in snap and "percentiles" in snap
        assert "patterns" in snap and "trend" in snap

    def test_uptrend_factors(self):
        """上涨序列：trend=up，rsi>50，sma20>sma60，macd_hist 有值"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        f = snap["factors"]
        assert snap["trend"] == "up"
        assert f["rsi"] > 50
        assert f["sma20"] > f["sma60"]
        assert f["macd_hist"] is not None

    def test_downtrend_factors(self):
        """下跌序列：trend=down，rsi<50，sma20<sma60"""
        rows = _make_rows(n=300, up=False)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        f = snap["factors"]
        assert snap["trend"] == "down"
        assert f["rsi"] < 50
        assert f["sma20"] < f["sma60"]

    def test_change_pct(self):
        """change_pct 与构造一致（末两日涨跌幅）"""
        rows = _make_rows(n=100)
        c = [r["close_price"] for r in rows]
        expect = round((c[-1] / c[-2] - 1) * 100, 2)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        assert snap["change_pct"] == expect

    def test_percentiles_bounds(self):
        """percentiles 所有值在 0~100，且含关键因子（rsi/macd_hist/mfi）"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        p = snap["percentiles"]
        assert "rsi" in p and "macd_hist" in p and "mfi" in p
        for k, v in p.items():
            assert 0 <= v <= 100, f"{k}={v} 越界"

    def test_percentile_uptrend_high(self):
        """持续上涨：rsi/macd_hist 分位处于高位（>70）"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        p = snap["percentiles"]
        assert p["rsi"] > 70 and p["macd_hist"] > 70

    def test_patterns_cdl(self):
        """patterns 含 CDL 形态中文键，值为整数强度"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        for name, strength in snap["patterns"].items():
            assert isinstance(name, str) and isinstance(strength, int)

    def test_zero_volume_mfi_none(self):
        """volume 全 0：量能因子 mfi/obv 为 None 不崩溃"""
        rows = _make_rows(n=300, volume_scale=0.0)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        assert snap["factors"]["mfi"] is None

    def test_insufficient_data_raises(self):
        """数据不足（<30 根）抛 ValueError"""
        rows = _make_rows(n=10)
        with _mock_db(rows):
            try:
                build_snapshot("600519.SH", "2026-08-11")
                assert False, "应抛 ValueError"
            except ValueError:
                pass

    def test_date_none_uses_latest(self):
        """date=None 时用 trade_stock_daily 最新日期"""
        rows = _make_rows(n=300)
        with _mock_db(rows), \
             patch("client.services.feature_extractor._latest_date",
                   return_value="2026-08-11"):
            snap = build_snapshot("600519.SH")
        assert snap["date"] == "2026-08-11"

    def test_factors_are_rounded_floats(self):
        """factors 值为有限 float（无 NaN/Inf），NaN 转 None"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        for k, v in snap["factors"].items():
            if v is not None:
                assert np.isfinite(v), f"{k}={v} 非有限"

    def test_market_env_field(self):
        """market_env 字段：大盘趋势/震荡环境摘要（label/trending_ratio/avg_adx）"""
        rows = _make_rows(n=300)
        full_env = {"date": "2026-08-11", "stock_count": 100,
                    "trending_ratio": 0.7, "label": "趋势市", "avg_adx": 28.5,
                    "breakdown": {"trend": 70, "transition": 20, "range": 10}}
        with _mock_db(rows), \
             patch("client.services.feature_extractor._get_market_env",
                   return_value=full_env):
            snap = build_snapshot("600519.SH", "2026-08-11")
        assert snap["market_env"] == {
            "label": "趋势市", "trending_ratio": 0.7, "avg_adx": 28.5}

    def test_market_env_none_when_no_data(self):
        """大盘环境无数据 → market_env 为 None（快照仍正常）"""
        rows = _make_rows(n=300)
        with _mock_db(rows):
            snap = build_snapshot("600519.SH", "2026-08-11")
        assert snap["market_env"] is None
