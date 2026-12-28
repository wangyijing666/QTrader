"""Spec 119 的信号日行情、分组观察数、样本边界与查询契约。"""
from __future__ import annotations

from typing import Any

import pytest

from client.services import factor_regimes as regimes


@pytest.mark.parametrize(("close", "bucket"), [(103, "up"), (102.99, "flat"), (97, "down"), (97.01, "flat")])
def test_regime_uses_only_signal_close_and_twentieth_session(close: float, bucket: str) -> None:
    prices = {day: {"close": price, "available_at": "2026-11-15T15:30:00+08:00"}
              for day, price in (("2024-02-01", 100), ("2024-03-08", close), ("2024-03-11", 200))}
    evidence = regimes.classify_signal("2024-03-08", "2024-02-01", prices)
    assert evidence["regime"] == bucket
    assert evidence["knowledge"] == "historical_reconstruction"
    assert evidence["return_20d"] == pytest.approx((close - 100) / 100)
    del prices["2024-02-01"]
    missing = regimes.classify_signal("2024-03-08", "2024-02-01", prices)
    assert missing["regime"] == "unknown" and missing["return_20d"] is None


def _metric(ic: float | None, first: float, last: float, count: int) -> dict[str, Any]:
    groups = [{"group": n, "assigned": count + 1, "count": count, "return": value}
              for n, value in ((1, first), (2, 0), (3, 0), (4, 0), (5, last))]
    return {"rank_ic": ic, "spread": last - first, "paired": 5 * count, "groups": groups}


def test_summary_keeps_daily_weights_and_separate_group_denominators() -> None:
    daily = [_metric(-0.5, 0.01, 0.00, 100), _metric(-0.1, 0.03, 0.01, 2)]
    result = regimes.summarize_bucket(daily)
    assert result["ic_mean"] == pytest.approx(-0.3) and result["spread"] == pytest.approx(-0.015)
    assert result["direction"] == "reverse" and result["ic_days"] == result["spread_days"] == 2
    assert result["paired"] == 510
    assert result["groups"][0] == {"group": 1, "days": 2, "count": 102, "assigned": 104, "return": 0.02}
    empty = regimes.summarize_bucket([])
    assert empty["direction"] == "unavailable" and empty["ic_mean"] is None and empty["groups"][0]["count"] == 0
    assert regimes.summarize_bucket([_metric(0.5, 0.01, 0.00, 7)])["direction"] == "mixed"
    assert regimes.summarize_bucket([_metric(0, 0.01, 0.01, 7)])["direction"] == "mixed"
    assert regimes.summarize_bucket([_metric(None, 0.01, 0.00, 7)])["direction"] == "unavailable"


def test_overlapping_return_endpoints_and_duplicate_reports_cannot_be_pooled() -> None:
    first = {"run_id": "a", "entry": "2024-01-02", "exit": "2024-01-30"}
    second = {"run_id": "b", "entry": "2024-01-30", "exit": "2024-02-22"}
    with pytest.raises(ValueError, match="重叠"):
        regimes.validate_segments([first, second])
    with pytest.raises(ValueError, match="重复"):
        regimes.validate_segments([first, first])
    regimes.validate_segments([first, {**second, "entry": "2024-01-31"}])


def test_unknown_regime_and_unmatured_labels_remain_visible_outside_metrics() -> None:
    metrics = {key: {"5": _metric(-0.1, 0.03, 0.01, 2)} for key in regimes.FOCUS}
    days = [{"signal_date": date, "base_date": "2024-01-02", "metrics": metrics, "eligible": eligible}
            for date, eligible in (("2024-01-30", ["5"]), ("2024-01-31", ["5"]), ("2024-02-01", []))]
    prices = {date: {"close": value, "available_at": date + "T15:00:00+08:00"}
              for date, value in (("2024-01-02", 100), ("2024-01-30", 105), ("2024-02-01", 110))}
    inputs = {"prices": prices, "rule_version": regimes.RULE_VERSION, "benchmark": "000300.SH", "index_source": "通达信",
              "segments": [{"run_id": "a", "days": days}], "rules": {"factor_keys": list(regimes.FOCUS), "factor_definitions": []}}
    result = regimes.regime_view(inputs, "a", 5)
    assert [row["regime"] for row in result["signals"]] == ["up", "unknown", "up"]
    assert result["signals"][0]["knowledge"] == "point_in_time"
    assert not result["signals"][2]["eligible"]
    rising = next(row for row in result["metrics"] if row["regime"] == "up")
    assert rising["signal_days"] == rising["ic_days"] == 1 and rising["paired"] == 10
    assert len(result["reversals"]) == 2
    assert all(row["first"] == row["last"] == "2024-01-30" for row in result["reversals"])
    assert all(row["ic_mean"] is None for row in result["metrics"] if row["regime"] != "up")
    with pytest.raises(ValueError, match="不属于"):
        regimes.regime_view(inputs, "another", 5)


def test_route_does_not_replace_a_missing_or_invalid_explicit_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask
    from client.app.market_api import market_bp

    monkeypatch.setattr(regimes, "execute_query", lambda *args: [])
    monkeypatch.setattr(regimes, "ensure_impact_storage", lambda: None)
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    url = "/api/local/market/impact-factors/research/regimes"
    client = app.test_client()
    assert client.get(url).get_json()["data"]["status"] == "no_report"
    assert client.get(url, query_string={"study_id": "a" * 64}).status_code == 404
    assert client.get(url, query_string={"study_id": "invalid"}).status_code == 400
    assert client.get(url, query_string={"holding_days": "20"}).status_code == 400


def test_downturn_extension_keeps_independent_cohorts_and_common_turnover_dates() -> None:
    def day(signal: str, reversal: float, five: float, ten: float | None, close: int = 90) -> dict[str, Any]:
        prices[signal] = {"close": close, "available_at": None}
        return {"signal_date": signal, "base_date": "2022-01-04", "eligible": ["1", "5", "10"],
                "metrics": {"reversal_5d": {h: _metric(reversal, 0, reversal, 10) for h in ("1", "5", "10")},
                            "average_amount_20d": {h: _metric(value, 0, value or 0, 3)
                                                   for h, value in (("1", five), ("5", five), ("10", ten))}}}

    prices = {"2022-01-04": {"close": 100, "available_at": None}}
    extremes = ["2024-02-01", "2024-02-02"]
    original = {"run_id": "old", "days": [day(extremes[0], -.5, .1, -.2), day(extremes[1], -.4, .2, -.1),
                                           day("2024-02-05", .1, .1, -.1)]}
    extra = {"run_id": "new", "days": [day("2022-04-20", .2, .1, -.2), day("2022-04-21", .3, -.9, None),
                                        day("2022-04-22", -.7, -.7, -.7, 110)]}
    inputs = {"prices": prices, "rule_version": regimes.RULE_VERSION, "benchmark": "000300.SH", "index_source": "通达信",
              "segments": [extra, original], "rules": {"factor_keys": list(regimes.FOCUS), "factor_definitions": []},
              "extension": {"baseline_runs": ["old"], "added_runs": ["new"],
                            "plan": {"baseline_study": "base", "selection_id": "plan", "excluded_signal_dates": extremes}}}
    comparison = regimes.downturn_comparison(inputs)
    rows = {row["scope"]: row for row in comparison["rows"]}
    assert rows["baseline"]["reversal"]["5"]["direction"] == "reverse"
    assert rows["baseline_without_extremes"]["reversal"]["5"]["direction"] == "positive"
    assert rows["extremes_only"]["down_days"] == 2
    assert rows["additional"]["down_days"] == 2 and rows["additional"]["common_days"] == 1
    assert rows["additional"]["amount"]["5"]["ic_mean"] == pytest.approx(.1)
    assert rows["additional"]["turnover_pattern"] == "reproduced"
    assert rows["combined_without_extremes"]["down_days"] == 3
    assert comparison["tested_segments"] == comparison["matching_segments"] == 1
    filtered = regimes.regime_view(inputs, "baseline_without_extremes", 5)
    assert [r["signal_date"] for r in filtered["signals"]] == ["2024-02-05"]
    all_new = regimes.regime_view(inputs, "additional", 5)
    assert len(all_new["signals"]) == 3
    turnover = next(r for r in all_new["metrics"] if r["regime"] == "down" and r["factor_key"] == "average_amount_20d")
    assert turnover["ic_mean"] == pytest.approx(-.4)
