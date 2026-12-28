"""Spec 119 多因子选股目录和横截面合成。"""
from __future__ import annotations

from dataclasses import asdict
from math import isfinite, log, sqrt
from typing import Any, Sequence

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from client.services.factor_research import FACTOR_CATALOG, FACTOR_LOOKBACKS, LEGACY_FACTOR_KEYS, selected_factor_values

_DEFINITIONS = {factor.key: factor for factor in FACTOR_CATALOG}
REFERENCE_SELECTION_KEYS = (
    "momentum_21d", "momentum_63d", "momentum_126d", "reversal_5d",
    "low_annual_vol_20d", "low_annual_vol_60d", "low_log_amount_20d",
    "low_volume_ratio_20_60d", "centered_rsi_14d", "low_bias_20d",
)
DEFAULT_SELECTION_KEYS: tuple[str, ...] = ()
_CATALOG_ORDER = dict.fromkeys((*REFERENCE_SELECTION_KEYS, *_DEFINITIONS))


def selection_catalog() -> dict[str, Any]:
    """提供共用目录、选股预设和各因子的日线需求。"""
    factors = []
    for key in _CATALOG_ORDER:
        definition = asdict(_DEFINITIONS[key])
        del definition["recommended"]
        factors.append({**definition, "selection_default": key in DEFAULT_SELECTION_KEYS,
                        "reference_preset": key in REFERENCE_SELECTION_KEYS,
                        "research": True, "lookback": FACTOR_LOOKBACKS[key]})
    return {"factors": factors}


def normalize_selection_keys(keys: Sequence[str]) -> tuple[str, ...]:
    """按目录顺序规范同一因子组合。"""
    ordered = tuple(key for key in _CATALOG_ORDER if key in keys)
    if not keys or len(keys) != len(ordered):
        raise ValueError("请选择目录中的唯一因子")
    return ordered


def selection_price_days(keys: Sequence[str]) -> int:
    """按所选原始公式确定行情窗口长度。"""
    return max(FACTOR_LOOKBACKS[key] for key in keys)


def screen_factor_values(
    keys: Sequence[str], closes: NDArray[np.float64], highs: NDArray[np.float64],
    lows: NDArray[np.float64], volumes: NDArray[np.float64], amounts: NDArray[np.float64],
) -> dict[str, float]:
    """以当前已收盘日线计算所选原始因子，未核验的因子单独留缺。"""
    wanted = {key for key in keys if len(closes) >= FACTOR_LOOKBACKS[key]}
    research_keys = tuple(key for key in keys if key in wanted and key in LEGACY_FACTOR_KEYS)
    values = selected_factor_values(
        research_keys, closes[-21:], highs=highs[-21:], lows=lows[-21:],
        volumes=volumes[-21:], amounts=amounts[-21:],
    ) if research_keys else {}
    for span in (21, 63, 126):
        key = f"momentum_{span}d"
        if key in wanted:
            values[key] = float(closes[-1] / closes[-span - 1] - 1)
    for span in (20, 60):
        key = f"low_annual_vol_{span}d"
        if key in wanted:
            returns = closes[-span:] / closes[-span - 1:-1] - 1
            values[key] = -float(returns.std(ddof=1)) * sqrt(250)
    if "low_log_amount_20d" in wanted and np.isfinite(amounts[-20:]).all() and (amounts[-20:] > 0).all():
        values["low_log_amount_20d"] = -log(float(amounts[-20:].mean()))
    if "low_volume_ratio_20_60d" in wanted:
        values["low_volume_ratio_20_60d"] = -float(volumes[-20:].mean() / volumes[-60:].mean())
    if "centered_rsi_14d" in wanted:
        changes = np.diff(closes[-15:])
        gain, loss = float(np.maximum(changes, 0).mean()), float(np.maximum(-changes, 0).mean())
        if loss > 0:
            values["centered_rsi_14d"] = 50 - 100 / (1 + gain / loss)
    if "low_bias_20d" in wanted:
        values["low_bias_20d"] = float(1 - closes[-1] / closes[-20:].mean())
    return {key: value for key, value in values.items() if isfinite(value)}


def _standardize(values: pd.DataFrame) -> pd.DataFrame:
    """样本标准差为零的截面贡献为零。"""
    spread = values.std().where(lambda column: column > 0)
    return values.sub(values.mean()).div(spread).fillna(0)


def equal_weight_scores(raw: pd.DataFrame, industries: pd.Series | None = None) -> pd.DataFrame:
    """在同一完整截面去极值，按指定行业范围计算等权贡献。"""
    eligible = raw.dropna()
    if eligible.empty:
        return eligible
    median = eligible.median()
    width = eligible.sub(median).abs().median() * 1.4826 * 3
    # MAD 为零时沿用参考方案，保留原值。
    width = width.where(width > 0, np.inf)
    clipped = eligible.clip(lower=median - width, upper=median + width, axis="columns")
    scaled = _standardize(clipped)
    if industries is not None:
        groups = scaled.groupby(industries.loc[clipped.index], sort=False)
        neutral = scaled.sub(groups.transform("mean")).div(groups.transform("std").where(lambda col: col > 0)).fillna(0)
        scaled = _standardize(neutral)
    return scaled / len(scaled.columns)
