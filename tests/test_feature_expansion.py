"""73-SPEC 交易特征工程扩充测试（feature_extractor annual 组）

覆盖 _calc_annual 五族年度特征（abu AbuMLFeature 移植）：
- _regress_deg：线性回归角度（价格尺度不变式 / 窗口不足 / 数据不足）
- _price_rank：价格位置分位（上下界 / 同价不产假值）
- _wave_cv：三段波动变异系数
- _jump_features：跳空能量与距今天数
- build_snapshot 集成：annual 键存在、既有键不变（盘点纪律：atr_std 不新增）
"""
import math
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.integration

from client.services.feature_extractor import (
    _calc_annual, _jump_features, _price_rank, _regress_deg, _wave_cv,
)


def _df(closes: list[float], opens: list[float] | None = None) -> pd.DataFrame:
    n = len(closes)
    opens = opens or closes
    return pd.DataFrame({
        "trade_date": pd.date_range("2026-01-01", periods=n, freq="B"),
        "open": [float(o) for o in opens],
        "high": [max(float(o), float(c)) * 1.01 for o, c in zip(opens, closes)],
        "low": [min(float(o), float(c)) * 0.99 for o, c in zip(opens, closes)],
        "close": [float(c) for c in closes],
        "volume": [10000.0] * n,
    })


class TestRegressDeg:
    def test_linear_up_angle_45(self):
        """窗口内每天涨 1%（首价 100 + 日增 1 元，归一后斜率≈1）→ 角度≈45°"""
        closes = [100.0 + i for i in range(42)]  # 恰好一个窗口：c[0]=100
        deg = _regress_deg(np.array(closes), 42)
        assert deg == pytest.approx(45.0, abs=1.0)

    def test_flat_angle_zero(self):
        """横盘 → 角度≈0"""
        deg = _regress_deg(np.full(60, 100.0), 42)
        assert deg == pytest.approx(0.0, abs=0.5)

    def test_price_scale_invariant(self):
        """价格尺度不变式：10 元股与 1000 元股同形态角度一致（abu 原版做不到）"""
        base = [100.0 * (1.005 ** i) for i in range(60)]
        lo = [b / 100.0 for b in base]      # 1 元级
        hi = [b * 10.0 for b in base]       # 1000 元级
        assert _regress_deg(np.array(lo), 60) == pytest.approx(
            _regress_deg(np.array(hi), 60), abs=0.01)

    def test_insufficient_window_none(self):
        """数据不足 n → None（不产假值）"""
        assert _regress_deg(np.array([100.0, 101.0]), 42) is None


class TestPriceRank:
    def test_rank_bounds(self):
        """历史最低点 → 0；最高点 → 1"""
        closes = list(np.linspace(50, 150, 120))
        assert _price_rank(np.array(closes), 120) == pytest.approx(1.0)
        assert _price_rank(np.array(list(reversed(closes))), 120) == pytest.approx(0.0)

    def test_flat_series_none(self):
        """全程同价（长期停牌）→ None 不产假值"""
        assert _price_rank(np.full(120, 88.0), 120) is None

    def test_mid_rank(self):
        closes = list(np.linspace(50, 150, 101))
        assert _price_rank(np.array(closes + [100.0]), 101) == pytest.approx(0.5, abs=0.02)


class TestWaveCv:
    def test_amplitude_semantics(self):
        """CV 度量窗口内价格波动幅度（abu wave 语义）：振幅大 → cv 高"""
        calm = np.linspace(100, 103, 42)                    # 低振幅
        wild = 100 + np.sin(np.linspace(0, 12 * 3.14, 42)) * 8  # 高振幅震荡
        assert _wave_cv(wild, 42) > _wave_cv(calm, 42) * 3

    def test_short_data_none(self):
        assert _wave_cv(np.array([100.0] * 10), 42) is None


class TestJumpFeatures:
    def test_up_and_down_gap_detected(self):
        """向上/向下跳空各记录距离与能量"""
        n = 20
        closes = [100.0] * n
        opens = [100.0] * n
        opens[10] = 103.0  # 上跳 3%（昨收 100）
        closes[14] = 100.0
        opens[15] = 96.0   # 下跳 4%（昨收 100）
        out = _jump_features(_df(closes, opens))
        assert out["jump_up_days"] == n - 1 - 10
        assert out["jump_up_energy"] == pytest.approx(3.0, abs=0.01)
        assert out["jump_down_days"] == n - 1 - 15
        assert out["jump_down_energy"] == pytest.approx(-4.0, abs=0.01)

    def test_no_gap_none(self):
        """无跳空（连续小波动）→ 全 None"""
        closes = [100.0 + 0.01 * i for i in range(20)]
        out = _jump_features(_df(closes))
        assert out["jump_up_days"] is None and out["jump_down_days"] is None

    def test_finds_most_recent_first(self):
        """多跳空取最近一次"""
        n = 20
        closes = [100.0] * n
        opens = [100.0] * n
        opens[5] = 104.0    # 早跳 4%
        opens[15] = 102.0   # 近跳 2%
        out = _jump_features(_df(closes, opens))
        assert out["jump_up_days"] == n - 1 - 15
        assert out["jump_up_energy"] == pytest.approx(2.0, abs=0.01)


class TestCalcAnnual:
    def test_structure_and_none_semantics(self):
        """annual 键结构完整；数据不足的键为 None"""
        out = _calc_annual(_df(list(np.linspace(100, 120, 60))))
        for k in ("deg_21", "deg_42", "deg_60", "deg_252",
                  "price_rank_60", "price_rank_90", "price_rank_120", "price_rank_252",
                  "wave_w1", "wave_w2", "wave_w3",
                  "jump_up_days", "jump_up_energy",
                  "jump_down_days", "jump_down_energy"):
            assert k in out, f"缺 {k}"
        assert out["deg_252"] is None   # 60 根数据产不出 252 日特征
        assert out["deg_21"] is not None

    def test_no_duplicate_atr_std(self):
        """盘点纪律：atr_std 与现有 factors.atr_pct 同义 → 不新增（沿用现键）"""
        out = _calc_annual(_df(list(np.linspace(100, 120, 60))))
        assert "atr_std" not in out


class TestBuildSnapshotAnnual:
    def test_build_snapshot_contains_annual(self):
        """build_snapshot 集成：annual 键存在且既有结构不变（mock DB）"""
        from client.services.feature_extractor import build_snapshot
        rows = []
        n = 260
        rng = np.random.RandomState(42)
        base = 100 + np.cumsum(rng.normal(0.05, 0.5, n))
        dates = pd.date_range(end="2026-08-11", periods=n, freq="B")
        for i in range(n):
            rows.append({
                "stock_code": "600519.SH", "trade_date": dates[i],
                "open_price": round(float(base[i]), 2),
                "high_price": round(float(base[i]) * 1.01, 2),
                "low_price": round(float(base[i]) * 0.99, 2),
                "close_price": round(float(base[i]), 2),
                "volume": int(1e6),
            })

        def fake_query(sql, params=None):
            if "MAX(trade_date)" in sql:
                return [{"latest": dates[-1]}]
            return rows

        with patch("client.services.feature_extractor.execute_query",
                   side_effect=fake_query), \
             patch("client.services.feature_extractor._get_market_env", return_value=None):
            snap = build_snapshot("600519.SH")
        assert "annual" in snap
        assert snap["annual"]["deg_21"] is not None
        # 既有键不变
        for key in ("stock_code", "date", "close", "change_pct", "trend",
                    "factors", "percentiles", "patterns"):
            assert key in snap
