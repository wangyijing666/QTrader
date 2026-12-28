"""按 Spec 127 的真实收盘样本和可手算窗口核对指标、事件及缺口。"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from client.services.market_indicator_math import compute_metric


# 2026-12-07 盘后由 AkShare 新浪接口取得的宁德时代最近 150 根不复权半小时收盘价。
_NINGDE_CLOSES = """
247.04 248.07 246.02 247.82 246.98 246.66 241.93 241.97 242.90 243.37
242.08 240.34 240.80 240.00 240.55 240.75 240.85 240.29 237.85 237.19
237.57 237.70 238.24 241.37 241.18 240.40 241.09 240.00 240.36 240.50
238.78 240.68 239.93 239.47 238.57 237.99 237.60 238.50 239.02 239.70
239.12 238.75 240.30 240.51 240.55 241.01 235.22 235.50 236.56 236.82
235.08 234.83 233.56 234.58 229.43 230.01 225.92 226.86 227.21 227.33
228.04 227.78 224.85 224.79 225.96 226.75 228.09 229.01 228.26 227.39
228.27 231.18 230.78 228.72 228.28 228.55 228.82 227.37 219.71 219.40
217.63 216.50 212.69 211.40 210.48 208.42 203.81 204.78 203.41 203.45
204.78 203.60 203.65 204.22 202.62 201.05 201.88 203.98 212.89 216.06
214.99 215.89 212.61 210.22 210.89 214.89 214.27 215.95 218.07 218.80
219.50 219.17 220.19 219.51 218.97 220.48 220.59 220.00 215.99 212.62
207.76 209.18 211.07 211.42 212.56 212.80 213.61 212.35 213.24 213.54
212.83 212.54 211.82 211.65 211.39 210.64 208.16 207.35 205.68 205.14
205.37 205.02 205.14 205.80 206.35 205.82 204.20 203.60 205.03 205.80
"""


def daily(closes: list[float] | np.ndarray) -> pd.DataFrame:
    """按输入收盘价生成便于手算的连续交易日窗口。"""
    prices = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {"open": prices, "close": prices, "high": prices + 1, "low": prices - 1},
        index=pd.bdate_range("2026-03-02 15:00", periods=len(prices), normalize=False),
    )


def calc(name: str, frame: pd.DataFrame, positions: list[int] | None = None,
         *, params: dict[str, Any] | None = None, period: str = "1d", output: str = "value",
         limit: int | None = None, benchmark: pd.DataFrame | None = None,
         forming_at: pd.Timestamp | None = None) -> dict[str, Any]:
    return compute_metric(name, params or {}, frame,
                          positions=positions if positions is not None else [len(frame) - 1],
                          period=period, output=output, limit=limit, benchmark=benchmark,
                          forming_at=forming_at)


@pytest.mark.parametrize(("name", "expected"), [
    ("macd_dif", -2.0958), ("macd_dea", -2.1246), ("macd_hist", 0.0577),
])
def test_real_closed_ningde_macd(name: str, expected: float) -> None:
    days = pd.bdate_range("2026-11-11", "2026-12-07")
    ends = ["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00"]
    index = pd.DatetimeIndex([f"{day.date()} {clock}" for day in days for clock in ends][2:])
    frame = pd.DataFrame({"close": np.fromstring(_NINGDE_CLOSES, sep=" ")}, index=index)
    earlier = pd.DataFrame({"close": [10000.0]}, index=[index[0] - pd.Timedelta(minutes=30)])

    point = calc(name, frame, period="30m")
    series = calc(name, pd.concat([earlier, frame]), [147, 148, 149, 150],
                  period="30m", output="series", limit=2)

    assert point["status"] == "ok"
    assert point["points"][0]["value"] == pytest.approx(expected, abs=0.00005)
    assert point["points"][0]["bar_end"] == "2026-12-07T15:00:00+08:00"
    assert series["points"][-1] == point["points"][0]
    assert len(series["points"]) == 2


def test_macd_warmup_and_missing_bar() -> None:
    frame = daily(np.arange(80, dtype=float) + 100)
    frame.loc[frame.index[40], "close"] = np.nan

    result = calc("macd_dif", frame, [32, 33, 40, 73, 74], output="series")

    assert result["status"] == "partial"
    assert [p["value"] is None for p in result["points"]] == [True, False, True, True, False]
    assert result["points"][-1]["actual_samples"] == 34


def test_cross_filters_before_limit_and_does_not_claim_missing_interval() -> None:
    frame = daily([100.0] * 45 + [110.0] * 6 + [88.0] * 10)

    golden = calc("macd_cross", frame, list(range(37, 61)), output="events",
                  params={"direction": "golden"}, limit=1)
    empty = calc("macd_cross", frame, [38, 39, 40], output="events")
    frame.loc[frame.index[60], "close"] = np.nan
    gap = calc("macd_cross", frame, list(range(37, 61)), output="events",
               params={"direction": "golden"}, limit=1)
    no_proof = calc("macd_cross", frame, [60], output="events")

    assert golden["status"] == "ok" and len(golden["points"]) == 1
    assert golden["points"][0]["direction"] == "golden"
    assert golden["points"][0]["bar_end"].startswith(str(frame.index[45].date()))
    assert empty["status"] == "ok" and empty["points"] == []
    assert gap["status"] == "partial"
    assert no_proof["status"] == "unavailable"


def test_forming_bar_is_observed_but_never_a_confirmed_cross() -> None:
    frame = daily([100.0] * 45 + [120.0])
    observed = frame.index[-1] - pd.Timedelta(minutes=5)

    result = calc("macd_dif", frame, forming_at=observed)
    events = calc("macd_cross", frame, [43, 44, 45], output="events", forming_at=observed)

    assert result["points"][0]["bar_state"] == "forming"
    assert result["points"][0]["as_of"] == observed.tz_localize("Asia/Shanghai").isoformat()
    assert result["points"][0]["bar_end"].startswith(str(frame.index[-1].date()))
    assert events["status"] == "ok" and events["points"] == []


def test_kdj_initial_smoothing_and_zero_range() -> None:
    frame = daily([10.0] * 10)
    frame["high"], frame["low"] = 11.0, 1.0

    k = calc("kdj_k", frame, [8])
    d = calc("kdj_d", frame, [8])
    j = calc("kdj_j", frame, [8])
    frame["high"] = frame["low"] = 10.0
    flat = calc("kdj_k", frame)

    assert k["points"][0]["value"] == pytest.approx(190 / 3, abs=0.00005)
    assert d["points"][0]["value"] == pytest.approx(490 / 9, abs=0.00005)
    assert j["points"][0]["value"] == pytest.approx(730 / 9, abs=0.00005)
    assert flat["status"] == "unavailable" and "零" in flat["reason"]


def test_drawdown_requires_full_range_but_return_only_uses_two_aligned_ends() -> None:
    frame = daily([100.0, 125.0, 100.0, 112.5])
    bench = daily([100.0, 101.0, 102.0, 105.0])

    drawdown = calc("max_drawdown_pct", frame, list(range(4)))
    frame.loc[frame.index[1], "close"] = np.nan
    missing = calc("max_drawdown_pct", frame, list(range(4)))
    excess = calc("excess_return_pp", frame, list(range(4)), benchmark=bench)
    wrong_date = calc("excess_return_pp", frame, list(range(4)), benchmark=bench.iloc[1:])

    assert drawdown["points"][0]["value"] == 20
    assert drawdown["points"][0]["peak_at"].startswith(str(frame.index[1].date()))
    assert drawdown["points"][0]["trough_at"].startswith(str(frame.index[2].date()))
    assert missing["status"] == wrong_date["status"] == "unavailable"
    assert excess["points"][0]["value"] == pytest.approx(7.5)


def test_same_time_window_is_independent_of_daily_vwap() -> None:
    days = ["2026-12-03", "2026-12-04", "2026-12-07"]
    index = pd.DatetimeIndex([f"{day} {clock}" for day in days for clock in ("09:35", "09:40", "09:45")])
    frame = pd.DataFrame({"amount": [10, 10, 10, 20, 20, 20, 30, 30, 30],
                          "volume": [1] * 9, "close": [30.0] * 9}, index=index)

    ratio = calc("same_time_amount_ratio", frame, params={"n": 2}, period="5m")
    frame["amount"] = frame.amount.astype(float)
    frame.loc[index[4], "amount"] = np.nan
    missing = calc("same_time_amount_ratio", frame, params={"n": 2}, period="5m")
    vwap = calc("vwap", frame, period="5m")

    assert ratio["points"][0]["value"] == 2
    assert missing["status"] == "unavailable" and "2026-12-04" in str(missing)
    assert vwap["points"][0]["value"] == 30


@pytest.mark.parametrize(("name", "expected"), [
    ("ma", 35), ("ema", 35), ("rsi", 100), ("atr", 2), ("adx", 100),
    ("plus_di", 50), ("minus_di", 0), ("boll_mid", 29.5),
])
def test_independent_indicator_formulas(name: str, expected: float) -> None:
    frame = daily(np.arange(10, 40))
    params = {"n": 9} if name in {"ma", "ema"} else {}

    result = calc(name, frame, params=params)

    assert result["status"] == "ok" and result["points"][0]["value"] == pytest.approx(expected)
