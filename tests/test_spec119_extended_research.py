"""Spec 119 长窗口、原报告版本和组合选股的固定复算契约。"""
from datetime import date, timedelta

import numpy as np
import pytest


def test_history_freezes_only_the_window_the_factor_needs() -> None:
    from client.services.factor_research import FACTOR_CATALOG, normalize_factor_keys
    from client.services.factor_research_inputs import StudyWindow
    from client.services.trading_calendar import VERIFIED_SOURCE

    dates = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(160))
    legacy = StudyWindow(dates, 129, 133, dates[132], dates[-1], VERIFIED_SOURCE, ("low_natr_14d",))
    extended_keys = normalize_factor_keys([factor.key for factor in reversed(FACTOR_CATALOG)])
    extended = StudyWindow(dates, 129, 133, dates[132], dates[-1], VERIFIED_SOURCE, extended_keys)

    assert legacy.parameters()["formula_version"] == "factor_selection_v2"
    assert legacy.input_start == dates[109]
    assert len(extended_keys) == 17
    assert extended.parameters()["formula_version"] == "factor_selection_v3"
    assert extended.parameters()["factor_lookbacks"]["momentum_126d"] == 130
    assert extended.input_start == dates[0]


def test_missing_early_bar_blocks_126d_but_keeps_short_factors() -> None:
    from client.services.factor_selection import screen_factor_values

    closes = np.array([10 + i / 100 for i in range(64)], dtype=float)
    keys = ("momentum_20d", "momentum_21d", "momentum_63d", "momentum_126d")
    values = screen_factor_values(keys, closes, closes + 0.5, closes - 0.5, closes * 100, closes * 10_000)

    assert set(values) == set(keys[:-1])
    assert values["momentum_63d"] == pytest.approx(closes[-1] / closes[0] - 1)


def test_extended_rank_correlation_keeps_average_ties_and_intersection() -> None:
    from client.services.factor_research import compare_factors

    codes = list("abcdefghi")
    first = dict(zip(codes, [1., 5., 3., 1., 7., 5., 8., 4., 2.]))
    second = dict(zip(reversed(codes), [9., 3., 3., 3., 2., 9., 0., 2., 7.]))
    del second["h"]
    sections = {key: {code: {"z_score": value} for code, value in values.items()}
                for key, values in {"left": first, "right": second}.items()}

    assert compare_factors(sections, fast=True) == compare_factors(sections)


def test_replaying_price_history_uses_only_effective_adjustments() -> None:
    from client.services.factor_research_inputs import ExtendedPriceHistory

    days = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(24))
    names = tuple(map(str, days))
    bars = {name: [10., 11., 9., 10., 1000, 10000.] for name in names}
    event = {"year": 2024, "month": 1, "day": 23, "category": 1,
             "fenhong": 10., "peigu": 0., "peigujia": 0., "songzhuangu": 0.}
    history = ExtendedPriceHistory({"bars": bars, "actions": [event]})

    before = history.at(names[:22], days[21])
    after = history.at(names[:23], days[22])

    assert before[:, 3].tolist() == [10.] * 22
    assert after[:, 3].tolist() == [9.] * 22 + [10.]


def test_top_five_fixed_before_labels_and_missing_stock_is_not_replaced() -> None:
    from client.services.factor_selection import REFERENCE_SELECTION_KEYS
    from client.services.factor_top_comparison import LOW_RANGE_RECIPE, REFERENCE_RECIPE, daily_top_comparison, top_comparison_rules

    keys = (*REFERENCE_SELECTION_KEYS, LOW_RANGE_RECIPE)
    codes = [f"{index:06d}.SZ" for index in range(12)]
    raw = {key: {code: float(index if key != LOW_RANGE_RECIPE else -index)
                 for index, code in enumerate(codes)} for key in keys}
    sources = {code: {"first_bar": "2020-01-01"} for code in codes}
    targets = {"1": {"status": "eligible"}}
    labels = {"1": {code: 0.01 for code in codes if code != codes[-1]}}
    rules = top_comparison_rules(keys)
    assert rules is not None

    comparison = daily_top_comparison(raw, sources, date(2024, 3, 1), labels, targets, rules)

    assert comparison["candidate_count"] == 12
    assert comparison["picks"][REFERENCE_RECIPE][0]["code"] == codes[-1]
    window = comparison["windows"]["1"]
    assert window["pool_labels"] == 11
    assert window["recipes"][REFERENCE_RECIPE]["valid_top"] == 4
    assert window["recipes"][LOW_RANGE_RECIPE]["valid_top"] == 5
    assert not window["matched"]
