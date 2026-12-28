"""策略条件清单服务测试（spec 68）

覆盖：指标纯函数补充（cci/kdj/williams_r）、条件声明完整性、条件求值
（cross_above/below、gt/lt、标量 b、param 引用）、实时价拼当前 bar、
evaluate 结构 / 未知策略 / 数据不足。不连真实行情与 MySQL。
"""
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies import indicators
from client.services import strategy_conditions as sc
from client.services.market_quote_time import BEIJING


def make_kline(closes, dates=None):
    n = len(closes)
    if dates is None:
        dates = [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)]
    return {"dates": list(dates),
            "open": [float(c) for c in closes],
            "high": [float(c) * 1.02 for c in closes],
            "low": [float(c) * 0.98 for c in closes],
            "close": [float(c) for c in closes],
            "volume": [10000.0] * n}


# ── 指标纯函数补充 ──

def test_cci_positive_on_uptrend():
    closes = list(np.linspace(10, 20, 30))
    cci = indicators.cci([c * 1.02 for c in closes], [c * 0.98 for c in closes], closes, 14)
    assert len(cci) == 30
    assert not np.isnan(cci[-1])
    assert cci[-1] > 0   # 单边上行 → CCI 为正


def test_williams_r_in_range():
    closes = list(np.linspace(10, 20, 30))
    wr = indicators.williams_r([c * 1.02 for c in closes], [c * 0.98 for c in closes], closes, 14)
    assert -100.0 <= wr[-1] <= 0.0


def test_kdj_kd_range():
    closes = list(np.linspace(10, 20, 30))
    k, d = indicators.kdj([c * 1.02 for c in closes], [c * 0.98 for c in closes], closes, 9, 3)
    assert 0.0 <= k[-1] <= 100.0
    assert 0.0 <= d[-1] <= 100.0


# ── 条件声明 ──

def test_eleven_indicator_strategies_have_conditions():
    assert set(sc._CONDITIONS) == {
        "macd-cross", "ma-crossover", "rsi-14", "boll-band", "bias", "momentum",
        "kdj", "cci", "williams-r", "donchian-channel", "keltner-channel"}


def test_condition_declarations_valid():
    """每条条件的 side/type 合法，指标名都在 _INDICATORS 注册表内"""
    from client.services.strategy_loader import get_strategy_loader
    keys = {m.key for m in get_strategy_loader().list_strategies()}
    for sk, conds in sc._CONDITIONS.items():
        assert sk in keys, f"{sk} 不在策略库"
        assert conds, f"{sk} 无条件"
        for c in conds:
            assert c["side"] in ("buy", "sell")
            assert c["type"] in ("cross_above", "cross_below", "gt", "lt")
            a = c.get("a")
            assert isinstance(a, str) and a in sc._INDICATORS, f"{sk}: 未注册指标 {a}"
            b = c.get("b")
            if isinstance(b, str):
                assert b in sc._INDICATORS, f"{sk}: 未注册指标 {b}"


# ── 条件求值 ──

@pytest.mark.parametrize(("first_open", "signal"), [(10.0, "buy"), (10.2, "sell"), (None, None), (0.0, None)])
def test_dual_thrust_condition_requires_open_and_two_same_day_closes(
    first_open: float | None, signal: str | None,
) -> None:
    dates = [d.strftime("%Y%m%d%H%M%S") for d in pd.date_range("2024-01-02 09:31", periods=40, freq="min")]
    final = 10.25 if signal != "sell" else 9.95
    bars = make_kline([10.0] * 40 + [10.10, final], dates + ["20240103093100", "20240103093200"])
    bars["open"][40] = first_open

    conditions = sc._ev_dual_thrust(bars, {})

    assert [c["side"] for c in conditions if c["side"] != "other" and c["satisfied"]] == ([signal] if signal else [])


def test_dual_thrust_no_first_minute_cross() -> None:
    dates = [d.strftime("%Y%m%d%H%M%S") for d in pd.date_range("2024-01-02 09:31", periods=40, freq="min")]
    bars = make_kline([10.0] * 40 + [10.25], dates + ["20240103093100"])
    bars["open"][-1] = 10.0

    conditions = sc._ev_dual_thrust(bars, {})

    assert not any(c["satisfied"] for c in conditions if c["side"] in ("buy", "sell"))


def _cond(**kw):
    return {"label": "x", "side": "buy", **kw}


def test_eval_cross_above_true():
    values = {"a": np.array([1.0, 1.5, 2.0]), "b": np.array([1.6, 1.6, 1.6])}
    r = sc._eval_condition(_cond(type="cross_above", a="a", b="b"), values, {})
    assert r["satisfied"] is True   # 1.5<=1.6 且 2.0>1.6


def test_eval_cross_above_false():
    values = {"a": np.array([1.0, 1.7, 2.0]), "b": np.array([1.6, 1.6, 1.6])}
    r = sc._eval_condition(_cond(type="cross_above", a="a", b="b"), values, {})
    assert r["satisfied"] is False  # 前一根已在 b 上方 → 非上穿


def test_eval_cross_below_scalar():
    values = {"rsi": np.array([35.0, 32.0, 28.0])}
    r = sc._eval_condition(_cond(type="cross_below", a="rsi", b=30), values, {})
    assert r["satisfied"] is True   # 32 -> 28 下穿 30


def test_eval_param_ref():
    values = {"rsi": np.array([35.0, 32.0, 28.0])}
    r = sc._eval_condition(
        {"label": "x", "side": "buy", "type": "cross_below", "a": "rsi", "b_param": "oversold"},
        values, {"oversold": 30})
    assert r["satisfied"] is True


def test_eval_gt_lt():
    values = {"d": np.array([1.0, 2.0, 25.0])}
    assert sc._eval_condition(_cond(type="lt", a="d", b=20), values, {})["satisfied"] is False
    assert sc._eval_condition(_cond(type="gt", a="d", b=20), values, {})["satisfied"] is True


def test_eval_detail_contains_values():
    values = {"a": np.array([1.0, 1.5, 2.0]), "b": np.array([1.6, 1.6, 1.6])}
    r = sc._eval_condition(_cond(type="cross_above", a="a", b="b"), values, {})
    assert isinstance(r["detail"], str) and "=" in r["detail"]


@pytest.mark.parametrize("invalid", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_indicators_never_report_ready(invalid: float) -> None:
    for a, b in (([1, invalid], [1, 2]), ([1, 2], [1, invalid]), ([invalid, 3], [1, 2])):
        result = sc._eval_condition(_cond(type="cross_above", a="a", b="b"),
                                    {"a": np.array(a), "b": np.array(b)}, {})
        assert not result["satisfied"] and "不足" in result["detail"]


def test_missing_threshold_is_not_zero() -> None:
    with pytest.raises(ValueError):
        sc._eval_condition(_cond(type="gt", a="a", b_param="missing"), {"a": np.array([5.0])}, {})


@pytest.mark.parametrize(("close", "expected"), [(10.5, "buy"), (9.5, "sell"), (10.2, None), (9.8, None)])
def test_donchian_conditions_use_prior_boundaries(
    close: float, expected: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """与真实策略独立对照，突破当日的高低价不应进入昨日通道。"""
    from client.services.backtrader_engine import BacktraderEngine

    bars = make_kline([10.0] * 35 + [close])
    monkeypatch.setattr(sc, "_load_kline", lambda *args: bars)
    monkeypatch.setattr(sc, "_realtime_price", lambda code: None)

    result = sc.evaluate("donchian-channel", "600519.SH")
    strategy = BacktraderEngine().run("donchian-channel", "600519.SH", kline=bars, signal_only=True)

    assert (strategy.get("latest_signal") or {}).get("signal") == expected
    assert result["buy_ready"] is (expected == "buy")
    assert result["sell_ready"] is (expected == "sell")


# ── 实时价拼当前 bar ──

_NOW = datetime(2026, 11, 10, 9, 45, 10, tzinfo=BEIJING)


def _quote(**changes: Any) -> dict:
    return {"code": "600519.SH", "source": "qmt_shared", "as_of": _NOW.isoformat(),
            "last_price": 10.50, "last_close": 10.0, "open": 10.1, "high": 10.6, "low": 9.90,
            "observed_volume_hands": 700, "observed_amount": 715000, **changes}


@pytest.mark.parametrize("bad", [
    {"as_of": (_NOW - timedelta(seconds=31)).isoformat()}, {"as_of": (_NOW + timedelta(seconds=1)).isoformat()},
    {"source": "mysql"}, {"code": "000001.SZ"}, {"high": 10}, {"low": None}, {"open": 0},
    {"observed_volume_hands": None}, {"observed_volume_hands": float("inf")}, {"as_of": None},
])
def test_preview_rejects_bad_daily_quotes(bad: dict) -> None:
    assert sc._daily_observation("600519.SH", _quote(**bad), _NOW) is None


def test_snapshot_volume_is_normalized_to_daily_units() -> None:
    quote = _quote(observed_volume_hands=None, observed_volume_shares=75200)

    real = sc._daily_observation("600519.SH", quote, _NOW)

    assert real and real["volume"] == 752.0 and real["as_of"] == "20261110094510"


def test_item_list_reads_single_batch_for_daily_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"position_key": "k", "stock_code": "600519.SH", "strategies": [
            {"key": "macd-cross", "timeframe": "1d"}, {"key": "ma-crossover", "timeframe": "1d"}]},
        {"position_key": "j", "stock_code": "000001.SZ", "strategies": [{"key": "rsi-14", "timeframe": "1d"}]},
        {"position_key": "m", "stock_code": "000002.SZ", "strategies": [{"key": "intraday-t", "timeframe": "1m"}]},
    ]
    calls: list[list[str]] = []

    def observe(codes: list[str]) -> dict:
        calls.append(codes)
        return {}

    monkeypatch.setattr("client.services.sim_engine.get_engine", lambda: SimpleNamespace(list_routes=lambda: rows))
    monkeypatch.setattr(sc, "_daily_observations", observe, raising=False)
    monkeypatch.setattr(sc, "_load_kline", lambda *args: None)

    items = sc.evaluate_items()

    assert len(items) == 3 and calls == [["600519.SH", "000001.SZ"]]


@pytest.mark.parametrize("period", ["1d", "1m"])
def test_condition_preview_never_changes_runner_cache(period: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import data_source, signal_runner

    code, key, count = ("600519.SH", "donchian-channel", 120) if period == "1d" else ("600519.SH", "dual-thrust", 480)
    original = make_kline([10.0] * 36) if period == "1d" else make_intraday([[10.0] * 240, [10.1] * 45])
    if period == "1d":
        original["dates"] = [d.strftime("%Y%m%d") for d in pd.bdate_range(end="2026-11-09", periods=36)]
    source = SimpleNamespace(get_kline=lambda *args, **kwargs: deepcopy(original))
    monkeypatch.setattr(data_source, "_manager_instance", SimpleNamespace(get_active=lambda: source))
    monkeypatch.setattr(signal_runner, "_kline_cache", {})
    if period == "1d":
        monkeypatch.setattr(sc, "_realtime_price", lambda c: sc._daily_observation(c, _quote(), _NOW))
    else:
        monkeypatch.setattr(sc, "_realtime_price", lambda c: pytest.fail("分钟线不能注入日快照"))

    result = sc.evaluate(key, code)
    reread = signal_runner._get_cached_kline(source, code, period, count)

    assert reread == original
    assert result["as_of"] == ("20261110094510" if period == "1d" else original["dates"][-1])
    assert result["realtime_preview"] is (period == "1d")
    if period == "1d":
        assert result["buy_ready"]

def test_inject_realtime_overwrite_last_bar() -> None:
    kl = make_kline([10, 11, 12], dates=["20240101", "20240102", "20240103"])
    kl = sc._inject_realtime(kl, {"as_of": "20240103094500", "close": 13.0, "open": 13.0,
                                  "high": 13.0, "low": 13.0, "volume": 110.0})
    assert kl["close"][-1] == 13.0
    assert kl["high"][-1] == 13.0
    assert kl["low"][-1] == 13.0
    assert len(kl["close"]) == 3


def test_inject_realtime_append_new_day() -> None:
    kl = make_kline([10, 11, 12], dates=["20240101", "20240102", "20240103"])
    kl = sc._inject_realtime(kl, {"as_of": "20240104094500", "close": 13.0, "open": 13.0,
                                  "high": 13.1, "low": 12.9, "volume": 110.0})
    assert len(kl["close"]) == 4
    assert kl["close"][-1] == 13.0
    assert kl["dates"][-1] == "20240104"
    assert kl["open"][-1] == 13.0
    assert kl["high"][-1] == 13.1 and kl["low"][-1] == 12.9 and kl["volume"][-1] == 110.0


# ── evaluate ──

def test_evaluate_structure(monkeypatch):
    kl = make_kline(list(np.linspace(10, 20, 60)))
    monkeypatch.setattr(sc, "_load_kline", lambda code, period, count: kl)
    monkeypatch.setattr(sc, "_realtime_price", lambda code: None)
    r = sc.evaluate("macd-cross", "600519.SH")
    assert r["strategy_key"] == "macd-cross"
    assert r["conditions"]
    for c in r["conditions"]:
        assert {"label", "side", "satisfied", "detail"} <= set(c)
        assert isinstance(c["satisfied"], bool)
    assert "buy_ready" in r and "sell_ready" in r


def test_evaluate_unknown_strategy():
    r = sc.evaluate("no-such-strategy", "600519.SH")
    assert r.get("error")


def test_evaluate_data_insufficient(monkeypatch):
    monkeypatch.setattr(sc, "_load_kline", lambda code, period, count: None)
    r = sc.evaluate("macd-cross", "600519.SH")
    assert r.get("error")


def test_load_kline_falls_back_to_db_for_daily(monkeypatch):
    """行情取空 → 日K 回落本地 MySQL"""
    monkeypatch.setattr("client.services.signal_runner._get_cached_kline",
                        lambda *a, **k: None)
    monkeypatch.setattr(sc, "_load_kline_from_db",
                        lambda code, count: {"close": [1.0, 2.0], "dates": ["20260101", "20260102"]})
    kl = sc._load_kline("000850.SZ", "1d", 120)
    assert kl and kl["close"] == [1.0, 2.0]


def test_load_kline_intraday_no_db_fallback(monkeypatch):
    """分时(1m) 无本地兜底（行情取空即返回 None）"""
    monkeypatch.setattr("client.services.signal_runner._get_cached_kline",
                        lambda *a, **k: None)
    called = {}
    monkeypatch.setattr(sc, "_load_kline_from_db",
                        lambda code, count: called.setdefault("hit", True))
    kl = sc._load_kline("000850.SZ", "1m", 480)
    assert kl is None and "hit" not in called


# ── 形态/分时条件求值器（spec 68 扩充）──


def make_intraday(days):
    """days: 每天的 1m 收盘价序列 → 分钟级 kline dict（14 位带时分 dates）"""
    dates, prices = [], []
    base = pd.Timestamp("2024-01-01 09:30:00")
    for di, day in enumerate(days):
        start = base + pd.Timedelta(days=di)
        for mi, p in enumerate(day):
            dates.append((start + pd.Timedelta(minutes=mi)).strftime("%Y%m%d%H%M%S"))
            prices.append(float(p))
    n = len(prices)
    return {"dates": dates, "open": prices,
            "high": [p * 1.005 for p in prices], "low": [p * 0.995 for p in prices],
            "close": prices, "volume": [10000.0] * n}


def test_all_strategies_covered():
    """声明式(_CONDITIONS) + 函数式(_EVALUATORS) 覆盖策略库全部内置策略

    回归背景（2026-10-08）：spec 79 新增 4 个策略时漏登记条件清单，模拟盘
    展开「条件」直接显示「无该策略的条件清单」。原测试用硬编码的 22 键与注册
    表互比——两边同时停在 22，缺登记被完全掩盖。现改为**以策略库为真源反查**，
    策略库再增长时该测试会自动失败。
    """
    from client.services.strategy_loader import get_strategy_loader
    keys = {m.key for m in get_strategy_loader().list_strategies()}
    covered = set(sc._CONDITIONS) | set(sc._EVALUATORS)
    assert covered == keys, (f"缺条件清单: {sorted(keys - covered)}"
                             f"；策略库中不存在: {sorted(covered - keys)}")


def test_evaluators_return_valid_structure():
    """所有求值器返回 [{label,side,satisfied,detail}]，不抛异常"""
    from client.services.strategy_loader import get_strategy_loader
    loader = get_strategy_loader()
    kl = make_kline(list(np.linspace(10, 20, 150)))
    assert sc._EVALUATORS, "求值器注册表为空"
    for key, fn in sc._EVALUATORS.items():
        meta = loader.get_meta(key)
        assert meta is not None, key
        conds = fn(kl, dict(meta.default_params or {}))
        assert isinstance(conds, list) and conds, key
        for c in conds:
            assert {"label", "side", "satisfied", "detail"} <= set(c), key
            assert c["side"] in ("buy", "sell", "other"), key
            assert isinstance(c["satisfied"], bool), key


@pytest.mark.parametrize(("bars", "mirror", "interval", "buy", "sell", "detail"), [
    (60, False, 10, False, False, "61 根"),
    (61, False, 10, False, False, "DIF"),
    (77, False, 10, True, False, "价格新低"),
    (77, True, 10, False, True, "价格新高"),
    (78, False, 10, False, False, "间隔"),
    (78, False, 1, True, False, "价格新低"),
])
def test_macd_divergence_conditions(monkeypatch: pytest.MonkeyPatch, bars: int, mirror: bool,
                                    interval: int, buy: bool, sell: bool, detail: str) -> None:
    """从模拟盘条件入口验证背离、预热和相邻信号的去抖。"""
    prices = np.concatenate([np.linspace(120, 80, 40), np.linspace(80, 100, 15),
                             np.linspace(100, 72, 30)])[:bars]
    kl = make_kline(200 - prices if mirror else prices)
    monkeypatch.setattr(sc, "_load_kline", lambda *args: kl)
    monkeypatch.setattr(sc, "_realtime_price", lambda code: None)

    result = sc.evaluate("macd-divergence", "000001.SZ", {"debounce_bars": interval})

    assert "error" not in result
    assert (result["buy_ready"], result["sell_ready"]) == (buy, sell)
    assert any(detail in item["detail"] for item in result["conditions"])


def test_nine_turn_evaluator_counts():
    """九转：单边下跌序列 → 出现「下跌 Setup 计数」条件且计数随序列增长"""
    closes = list(np.linspace(20, 10, 25))
    kl = make_kline(closes)
    conds = sc._EVALUATORS["nine-turn"](
        kl, {"compare_period": 4, "turn_count": 9, "mode": "simplified"})
    labels = " ".join(c["label"] for c in conds)
    assert "下跌" in labels
    assert any("计数" in c["label"] for c in conds)


def test_opening_range_evaluator():
    """开盘区间突破：区间形成后末根上破高点 → 其他侧(区间形成)与买侧(上破)均 satisfied"""
    day = [100.0] * 39 + [108.0]
    kl = make_intraday([day])
    conds = sc._EVALUATORS["opening-range"](kl, {"or_minutes": 30})
    assert any(c["side"] == "other" and c["satisfied"] for c in conds)   # 开盘区间形成
    assert any(c["side"] == "buy" and c["satisfied"] for c in conds)     # 上破区间高点


def test_golden_pit_evaluator_has_pattern_condition():
    """黄金坑：条件清单含「黄金坑形态」阶段条件"""
    kl = make_kline(list(np.linspace(10, 20, 100)))
    conds = sc._EVALUATORS["golden-pit"](kl, {"ma_period": 20, "confirm_days": 2,
                                              "min_bars": 90})
    assert any("形态" in c["label"] for c in conds)
    assert any("MA20" in c["label"] for c in conds)


# ── spec 79 移植策略条件清单（2026-10-08 补登记）──


def test_adaptive_ma_evaluator():
    """动态自适应双均线：输出金叉/死叉条件，并给出选中的自适应慢线周期"""
    kl = make_kline(list(np.linspace(10, 30, 150)))
    conds = sc._EVALUATORS["adaptive-ma-cross"](kl, {"fast": 5, "resample_min": 10,
                                                    "resample_max": 100,
                                                    "change_threshold": 0.12,
                                                    "resample_days": 20,
                                                    "min_bars": 110})
    labels = " ".join(c["label"] for c in conds)
    assert "金叉" in labels and "死叉" in labels
    assert {"buy", "sell"} <= {c["side"] for c in conds}


def test_weekday_effect_evaluator():
    """周几效应：买侧含「昨跌 / 今开低」前提，卖侧为「跌破前N日最低」"""
    kl = make_kline(list(np.linspace(10, 30, 150)))
    conds = sc._EVALUATORS["weekday-effect"](kl, {"weeks": 8, "recalc_days": 20,
                                                  "min_prob": 0.5, "hold_n": 10,
                                                  "min_bars": 60})
    assert len([c for c in conds if c["side"] == "buy"]) >= 2
    assert any("跌破" in c["label"] for c in conds if c["side"] == "sell")


def test_trend_dip_evaluator():
    """长线趋势短线回调低吸：陡峭上涨序列 → 长线角度条件成立"""
    kl = make_kline(list(np.linspace(10, 30, 150)))
    conds = sc._EVALUATORS["trend-dip"](kl, {"trend_n": 60, "dip_n": 10,
                                             "angle_threshold": 15.0, "min_bars": 70})
    angle = [c for c in conds if "角度" in c["label"] and c["side"] == "buy"]
    assert angle and angle[0]["satisfied"] is True


def test_golden_split_evaluator():
    """黄金分割回调：条件含分割位回踩确认，趋势破坏为卖侧"""
    kl = make_kline(list(np.linspace(10, 30, 150)))
    conds = sc._EVALUATORS["golden-split"](kl, {"trend_n": 60, "angle_threshold": 15.0,
                                                "low_level": 0.382, "min_bars": 70})
    assert any("分割位" in c["label"] for c in conds)
    assert any(c["side"] == "sell" for c in conds)


def test_spec79_evaluators_insufficient_data():
    """spec 79 四策略在 K 线不足时返回「数据不足」而非抛异常"""
    kl = make_kline([10.0] * 20)
    for key, mn in (("adaptive-ma-cross", 110), ("weekday-effect", 60),
                    ("trend-dip", 70), ("golden-split", 70)):
        conds = sc._EVALUATORS[key](kl, {"min_bars": mn})
        assert conds, key
        assert conds[0]["label"] == "数据不足", key
