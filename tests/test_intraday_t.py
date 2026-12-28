"""分时做T策略核心信号测试（intraday_t._core_signal）

回归背景（2026-10-08 实测）：模拟盘出现"买入:无"仍然成交的流水，理由串里
只有 `+放量2.62x|=中性|+N字上涨(强度0.2)` —— 一个具名买入信号都没通过
`min_signal_strength`，却凑够了 2 票（vol_price + pattern）。

根因：三个维度的投票来源不一致。
  - macd 维度：统计**过滤后**的 buy_signals/sell_signals（正确）
  - pattern 维度：用**过滤前**的 `n_shape["found"]`（漏网关）
  - vol_price 维度：用放量/量价背离的原始判定（其 strength 恒 >= 0.6，
    被 min_signal_strength 过滤与否结果相同，故不构成漏网）
所以 weak N 字（强度低于门槛）照样投买票，与"放量"凑成 2/3 票 → 买入。

本文件锁住"投票只来自通过强度门槛的信号"这一不变量。
"""
import numpy as np

import client.domain.strategies.intraday_t as m


def _series(n: int = 60) -> tuple:
    """等长 OHLCV + trade_date 序列（判定全部由桩函数决定，价格只需非 NaN）"""
    close = np.linspace(10.0, 10.5, n)
    vol = np.full(n, 1000.0)
    td = np.array([f"20261008{900 + i:04d}00" for i in range(n)])
    return close, close.copy(), close.copy(), vol, td, n - 1


PARAMS = {"min_signal_strength": 0.3, "min_bars": 30, "debounce_bars": 15,
          "macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "position_pct": 0.1}

# 各判定函数的"全中性"基线（桩值），逐个覆盖即得场景
_NEUTRAL = {
    "_check_should_green_not_green": {"found": False, "strength": 0.0},
    "_check_should_red_not_red": {"found": False, "strength": 0.0},
    "_check_golden_cross": False,
    "_check_death_cross": False,
    "_is_above_zero": False,
    "_is_below_zero": False,
    "_check_top_divergence": {"found": False, "strength": 0.0},
    "_check_bottom_divergence": {"found": False, "strength": 0.0},
    "_check_volume_confirmation": {"confirmed": False, "ratio": 0.0},
    "_check_vol_price_divergence": {"found": False, "strength": 0.0},
    "_check_deviation": {"found": False, "deviation_pct": 0.0,
                         "volume_shrinking": False},
    "_check_n_shape_rise": {"found": False, "strength": 0.0},
}


def _stub(monkeypatch, **overrides) -> None:
    """把 intraday_t 模块内的各判定函数替换为固定返回值"""
    stubs = dict(_NEUTRAL)
    stubs.update(overrides)
    for name, value in stubs.items():
        monkeypatch.setattr(m, name, (lambda v: (lambda *a, **k: v))(value))


# ── 投票门槛 ──

def test_weak_n_shape_does_not_vote(monkeypatch):
    """N 字强度低于门槛时不参与投票：只有"放量"一票，不足以买入"""
    # Arrange：放量成立 + N 字形态成立但强度 0.2（< 0.3 门槛）
    _stub(monkeypatch,
          _check_volume_confirmation={"confirmed": True, "ratio": 2.62},
          _check_n_shape_rise={"found": True, "strength": 0.2})
    close, high, low, vol, td, i = _series()

    # Act
    result, _, _ = m._core_signal(close, high, low, vol, None, td, i, PARAMS,
                                  None, None)

    # Assert：不得买入（修复前此处返回 buy）
    assert result["signal"] == "hold"
    assert result["signals_detail"]["buy_votes"] == 1


def test_weak_n_shape_not_listed_in_detail(monkeypatch):
    """被门槛过滤的弱信号不应出现在维度明细里（reason 串不再自相矛盾）"""
    # Arrange
    _stub(monkeypatch,
          _check_volume_confirmation={"confirmed": True, "ratio": 2.62},
          _check_n_shape_rise={"found": True, "strength": 0.2})
    close, high, low, vol, td, i = _series()

    # Act
    result, _, _ = m._core_signal(close, high, low, vol, None, td, i, PARAMS,
                                  None, None)

    # Assert
    detail = result["signals_detail"]
    assert detail["dimensions"]["pattern"]["verdict"] == "neutral"
    assert detail["dimensions"]["pattern"]["detail"] == "中性"


def test_strong_n_shape_still_buys(monkeypatch):
    """N 字强度达门槛时照常买入（放量 + 形态 2 票），不因门槛修复而失效"""
    # Arrange：强度 0.5 >= 0.3
    _stub(monkeypatch,
          _check_volume_confirmation={"confirmed": True, "ratio": 2.0},
          _check_n_shape_rise={"found": True, "strength": 0.5})
    close, high, low, vol, td, i = _series()

    # Act
    result, new_buy, _ = m._core_signal(close, high, low, vol, None, td, i,
                                        PARAMS, None, None)

    # Assert
    assert result["signal"] == "buy"
    assert result["signals_detail"]["buy_votes"] == 2
    assert new_buy == str(td[-1])


def test_only_volume_confirmed_does_not_buy(monkeypatch):
    """只有放量（量价维度 1 票）不足以买入——三重验证要求至少 2 个维度"""
    # Arrange
    _stub(monkeypatch,
          _check_volume_confirmation={"confirmed": True, "ratio": 3.0})
    close, high, low, vol, td, i = _series()

    # Act
    result, _, _ = m._core_signal(close, high, low, vol, None, td, i, PARAMS,
                                  None, None)

    # Assert
    assert result["signal"] == "hold"


def test_sell_needs_two_dimensions(monkeypatch):
    """卖出侧同一不变量：量价背离 1 票不足以卖出，且弱顶背离不得补票"""
    # Arrange：量价背离（强度 0.6 过门槛）+ 顶背离（强度 0.1 被门槛拦下）
    _stub(monkeypatch,
          _check_vol_price_divergence={"found": True, "strength": 0.6},
          _check_top_divergence={"found": True, "strength": 0.1})
    close, high, low, vol, td, i = _series()

    # Act
    result, _, _ = m._core_signal(close, high, low, vol, None, td, i, PARAMS,
                                  None, None)

    # Assert：只剩量价背离一票 → 不卖
    assert result["signal"] == "hold"
    assert result["signals_detail"]["sell_votes"] == 1
    assert result["signals_detail"]["dimensions"]["vol_price"]["verdict"] == "sell"
