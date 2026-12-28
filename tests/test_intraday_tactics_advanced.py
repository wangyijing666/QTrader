"""分时做T高级层测试（spec 63 Phase 1-3）。"""
import numpy as np
import pytest

from client.services import intraday_tactics_advanced as adv

pytestmark = pytest.mark.unit


def _metrics(**overrides):
    base = {
        "bars": 100, "pre_close": 10.0, "open": 10.0, "close": 10.0,
        "high": 10.0, "low": 10.0, "open_chg": 0.0,
        "high_chg": 0.0, "low_chg": 0.0, "hi_frac": 0.5, "lo_frac": 0.5,
        "drawdown": 0.0, "rebound": 0.0, "amplitude": 0.2,
        "close_vs_vwap": 0.0, "tail_dir": 0.0, "tail_amt_ratio": 0.0,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(("metrics", "expected"), [
    ({"close": 9.8, "close_below": True, "hi_frac": 0.1, "rebound": 0.1}, "单边下跌"),
    ({"close": 10.2, "lo_frac": 0.1, "drawdown": 0.1}, "单边上扬"),
    ({"high_chg": 2.0, "hi_frac": 0.2, "drawdown": 1.2}, "冲高回落"),
    ({"low_chg": -2.0, "lo_frac": 0.2, "rebound": 1.2}, "探底回升"),
    ({"open_chg": 1.2, "open": 10.12, "close": 10.05, "tail_dir": -0.5}, "高开低走"),
    ({"open_chg": -1.2, "open": 9.88, "close": 9.95, "close_vs_vwap": 0.8}, "低开高走"),
    ({"tail_dir": 1.0, "tail_amt_ratio": 0.2, "amplitude": 2.0}, "尾盘异动"),
    ({"amplitude": 0.5}, "横盘震荡"),
    ({"amplitude": 1.5}, "平开震荡"),
])
def test_recognize_style_all_labels(monkeypatch, metrics, expected):
    monkeypatch.setattr(adv, "intraday_metrics", lambda _: _metrics(**metrics))
    r = adv.recognize_style({"prices": [1]})
    assert r["style"] == expected
    assert 0 <= r["confidence"] <= 1


def test_style_boundaries(monkeypatch):
    assert adv.recognize_style(None)["style"] == "数据不足"
    monkeypatch.setattr(adv, "intraday_metrics", lambda _: _metrics(bars=1))
    assert adv.recognize_style({"prices": [10]})["style"].startswith("平开")


def test_texture_classes():
    linear = {"prices": list(np.linspace(10, 11, 100))}
    pulse = {"prices": [10.0] * 50 + list(np.linspace(10, 11, 20)) + [11.0] * 30}
    choppy = {"prices": [10 + (0.05 if i % 2 else -0.05) for i in range(100)]}
    assert adv.assess_texture(linear)["texture"] == "匀速型"
    assert adv.assess_texture(pulse)["texture"] == "脉冲型"
    assert adv.assess_texture(choppy)["texture"] == "震荡型"


def test_linkage_and_target_screen():
    stock = {"prices": [10, 10.1, 10.2, 10.15, 10.25, 10.3]}
    index = {"prices": [100, 100.5, 101, 100.8, 101.2, 101.4]}
    link = adv.assess_linkage(stock, index)
    assert link["sync_corr"] > 0.8

    daily = {"close": [10, 10.1], "high": [10.2, 10.5], "low": [9.9, 9.8],
             "amount": [2e8] * 20, "turnover_rate": [2.0] * 20}
    target = adv.screen_target(daily)
    assert target["eligible"] is True


def test_regime_confirmation(monkeypatch):
    adv._REGIME_STATE.clear()
    daily = {"high": list(np.linspace(11, 15, 60)), "low": list(np.linspace(10, 14, 60)),
             "close": list(np.linspace(10.5, 14.5, 60))}
    r1 = adv.classify_regime(daily, state_key="x")
    r2 = adv.classify_regime(daily, state_key="x")
    assert r1["candidate"] == "trend"
    assert r2["regime"] == "trend"


def test_build_advice_limits_to_30pct_of_base_position():
    advice = adv.build_advice(
        {"bias": "strong", "agree": 3}, {"style": "低开高走"},
        {"texture": "匀速型"}, {"sync_corr": 0.2},
        {"regime": "trend"}, {"eligible": True, "reasons": []},
        position={"can_use_volume": 1000}, profile={"profile_text": "画像"},
    )
    assert advice["action"] == "buy_t"
    assert advice["quantity"] == 300
    assert advice["cost_pass"] is True


def test_build_profile_summary():
    days = [{"prices": [10 + i * 0.01 for i in range(80)]} for _ in range(3)]
    profile = adv.build_profile("600000.SH", days, daily_returns=[0.5, -0.2, 0.3])
    assert profile["sample_days"] == 3
    assert profile["profile_text"]
    assert profile["style_counts"]
