"""Spec 119 选股目录、原始因子与等权合成契约。"""
from datetime import date, timedelta
from math import log, sqrt

import numpy as np
import pandas as pd
import pytest


def test_reference_preset_and_research_share_one_catalog() -> None:
    from client.services.factor_research import FACTOR_CATALOG
    from client.services.factor_selection import DEFAULT_SELECTION_KEYS, REFERENCE_SELECTION_KEYS, selection_catalog

    factors = selection_catalog()["factors"]
    keys = [factor["key"] for factor in factors]
    assert len(keys) == len(set(keys)) == 17
    assert [factor["key"] for factor in factors if factor["selection_default"]] == list(DEFAULT_SELECTION_KEYS)
    assert not DEFAULT_SELECTION_KEYS
    assert [factor["key"] for factor in factors if factor["reference_preset"]] == list(REFERENCE_SELECTION_KEYS)
    assert {factor["key"] for factor in factors if factor["research"]} == {item.key for item in FACTOR_CATALOG}


def test_reference_factors_use_the_requested_windows_and_directions() -> None:
    from client.services.factor_selection import REFERENCE_SELECTION_KEYS, screen_factor_values

    closes = 100 + np.arange(130) * 0.3 + np.sin(np.arange(130))
    amounts = np.linspace(10_000, 20_000, 130)
    volumes = np.linspace(100, 400, 130)
    values = screen_factor_values(REFERENCE_SELECTION_KEYS, closes, closes + 1, closes - 1, volumes, amounts)

    assert set(values) == set(REFERENCE_SELECTION_KEYS)
    assert values["momentum_63d"] == pytest.approx(closes[-1] / closes[-64] - 1)
    assert values["momentum_126d"] == pytest.approx(closes[-1] / closes[-127] - 1)
    assert values["reversal_5d"] == pytest.approx(1 - closes[-1] / closes[-6])
    assert values["low_annual_vol_60d"] == pytest.approx(-np.std(closes[-60:] / closes[-61:-1] - 1, ddof=1) * sqrt(250))
    assert values["low_log_amount_20d"] == pytest.approx(-log(np.mean(amounts[-20:])))
    assert values["low_volume_ratio_20_60d"] == pytest.approx(-np.mean(volumes[-20:]) / np.mean(volumes[-60:]))
    assert values["low_bias_20d"] == pytest.approx(1 - closes[-1] / np.mean(closes[-20:]))


def test_stock_scores_have_the_same_factors_and_zero_industry_mean() -> None:
    from client.services.factor_selection import equal_weight_scores

    raw = pd.DataFrame({"trend": [1., 2., 3., 11., 12., 13., 500.],
                        "risk": [3., 2., 1., 8., 7., 6., np.nan]})
    industries = pd.Series(["行业甲"] * 3 + ["行业乙"] * 4)
    contributions = equal_weight_scores(raw, industries)

    assert contributions.index.to_list() == [0, 1, 2, 3, 4, 5]
    assert np.allclose(contributions.groupby(industries).mean(), 0)
    assert np.allclose(contributions.sum(axis=1), 0)


def test_industry_strength_excludes_a_gap_inside_the_price_window() -> None:
    from client.services.impact_selection import _industry_strength

    days = tuple(date(2026, 7, 1) + timedelta(days=offset) for offset in range(91))
    members = {"甲": ["A1", "A2"], "乙": ["B1", "B2"], "丙": ["C1", "C2"]}
    rows = [
        (day, code, 10 + offset * 0.02 * index, 1000 + offset * index)
        for index, codes in enumerate(members.values(), 1)
        for offset, day in enumerate(days)
        for code in codes
        if (code, offset) != ("C1", 50)
    ]
    quotes = pd.DataFrame(rows, columns=["trade_date", "stock_code", "close_price", "amount"])
    ranked = _industry_strength(days, members, quotes)

    assert {row["name"] for row in ranked} == {"甲", "乙"}
    assert [row["rank"] for row in ranked] == [1, 2]
    assert ranked[0]["coverage"] == 1


def test_selection_rejects_invalid_limits_before_reading_market() -> None:
    from flask import Flask

    from client.app.market_api import market_bp

    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    response = app.test_client().get(
        "/api/local/market/impact-factors/selection/ranking?trade_date=2026-12-04&top_stocks=1000"
    )

    assert response.status_code == 400
    assert "展示" in response.get_json()["msg"]
