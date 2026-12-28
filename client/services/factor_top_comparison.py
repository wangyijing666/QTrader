"""Spec 119 在固定的全 A 候选池验证选股预设。"""
from __future__ import annotations

from datetime import date, timedelta
from statistics import fmean
from typing import Any

import pandas as pd

from client.services.factor_research import HOLDING_DAYS
from client.services.factor_selection import REFERENCE_SELECTION_KEYS, equal_weight_scores

REFERENCE_RECIPE = "reference_10_equal"
LOW_RANGE_RECIPE = "low_natr_14d"


def top_comparison_rules(keys: tuple[str, ...]) -> dict[str, Any] | None:
    """登记将进入冻结报告的候选、组合和收益覆盖规则。"""
    if not set(REFERENCE_SELECTION_KEYS).issubset(keys):
        return None
    recipes = {REFERENCE_RECIPE: {"name": "十因子等权", "factors": list(REFERENCE_SELECTION_KEYS)}}
    if LOW_RANGE_RECIPE in keys:
        recipes[LOW_RANGE_RECIPE] = {"name": "14 日低区间波动", "factors": [LOW_RANGE_RECIPE]}
    return {"rule": "all_a_top5_complete_v1", "scope": "all_a", "top_size": 5, "min_history_days": 250,
            "min_label_coverage": 0.90, "recipes": recipes, "industry_mode": "unverified",
            "pandas_version": pd.__version__,
            "limitations": ["历史行业成分缺证", "历史 ST／退市标记缺证"]}


def daily_top_comparison(
    raw_scores: dict[str, dict[str, float]], sources: dict[str, dict[str, Any]], signal: date,
    labels: dict[str, dict[str, float]], targets: dict[str, dict[str, Any]], rules: dict[str, Any],
) -> dict[str, Any]:
    """以同一个信号日候选池和固定股票名单对照各期限收益。"""
    recipes = rules["recipes"]
    keys = tuple(dict.fromkeys(key for recipe in recipes.values() for key in recipe["factors"]))
    oldest = str(signal - timedelta(days=rules["min_history_days"]))
    complete = set.intersection(*(set(raw_scores[key]) for key in keys))
    candidates = sorted(code for code in complete if sources[code]["first_bar"] and sources[code]["first_bar"] <= oldest)
    panel = pd.DataFrame({key: [raw_scores[key][code] for code in candidates] for key in keys}, index=candidates)
    picks: dict[str, list[dict[str, Any]]] = {}
    for key, recipe in recipes.items():
        score = equal_weight_scores(panel[recipe["factors"]]).sum(axis=1).round(12)
        top = sorted(score.index, key=lambda code: (-score[code], code))[:rules["top_size"]]
        picks[key] = [{"code": code, "score": float(score[code])} for code in top]

    windows = {}
    for horizon, paired in labels.items():
        benchmark = [paired[code] for code in candidates if code in paired]
        coverage = len(benchmark) / len(candidates) if candidates else 0.0
        pool_return = fmean(benchmark) if coverage >= rules["min_label_coverage"] else None
        by_recipe = {}
        for key, top in picks.items():
            returns = [paired.get(item["code"]) for item in top]
            valid = [value for value in returns if value is not None]
            mean = fmean(valid) if len(valid) == rules["top_size"] else None
            by_recipe[key] = {"valid_top": len(valid), "top_returns": returns, "top_mean": mean,
                              "excess": mean - pool_return if mean is not None and pool_return is not None else None}
        windows[horizon] = {"status": targets[horizon]["status"], "pool_labels": len(benchmark), "pool_return": pool_return,
                            "matched": all(item["excess"] is not None for item in by_recipe.values()), "recipes": by_recipe}
    return {"candidate_count": len(candidates), "picks": picks, "windows": windows}


def summarize_top_comparison(days: list[dict[str, Any]], rules: dict[str, Any]) -> dict[str, Any]:
    """只在各预设都具备标签的同一组日期等权比较。"""
    summaries = []
    for segment in ("early", "out_of_sample"):
        for holding in HOLDING_DAYS:
            horizon = str(holding)
            samples = [day for day in days if day["segment"] == segment and day["labels"][horizon]["status"] == "eligible"]
            matched = [day for day in samples if day["selection_comparison"]["windows"][horizon]["matched"]]
            for key in sorted(rules["recipes"], reverse=True):
                results = [day["selection_comparison"]["windows"][horizon]["recipes"][key] for day in matched]
                summaries.append({"recipe": key, "segment": segment, "holding_days": holding,
                                  "eligible_days": len(samples), "matched_days": len(matched),
                                  "top_mean": fmean(row["top_mean"] for row in results) if results else None,
                                  "pool_mean": fmean(day["selection_comparison"]["windows"][horizon]["pool_return"]
                                                     for day in matched) if matched else None,
                                  "excess_mean": fmean(row["excess"] for row in results) if results else None,
                                  "positive_days": sum(row["excess"] > 0 for row in results),
                                  "effective_dates": [day["signal_date"] for day in matched]})
    return {**rules, "summary": summaries}
