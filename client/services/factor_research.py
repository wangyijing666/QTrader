"""Spec 119 因子目录、指标计算与固定口径的逐日检验。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import combinations, groupby
from math import ceil, isfinite
from statistics import fmean, median, pstdev, stdev
from typing import Any, Mapping, Sequence

import numpy as np
import talib
from numpy.typing import NDArray

FACTOR_KEYS = ("momentum_20d", "low_vol_20d")
DEFAULT_RESEARCH_SELECTION = ("low_natr_14d",)
HOLDING_DAYS = (1, 5, 10)
FORMULA_VERSION = "dual_factor_v1"
QFQ_VERSION = "tdx_apply_qfq_4dp_v1"
SELECTION_FORMULA_VERSION = "factor_selection_v2"
EXTENDED_FORMULA_VERSION = "factor_selection_v3"
TALIB_VERSION = talib.__version__


@dataclass(frozen=True)
class FactorDefinition:
    """供目录和报告冻结的指标身份、口径与原值单位。"""

    key: str
    name: str
    category: str
    formula: str
    unit: str
    recommended: bool = True  # v2 冻结报告保留原目录字段。当前勾选项由目录接口设置。


LEGACY_FACTOR_CATALOG = (
    FactorDefinition("momentum_20d", "20 日动量", "价格与趋势", "末日复权收盘价 ÷ 20 个交易日前复权收盘价 − 1", "ratio"),
    FactorDefinition("low_vol_20d", "20 日低波动", "波动", "20 个简单日收益的总体标准差取负值", "ratio"),
    FactorDefinition("reversal_5d", "5 日反转", "价格与趋势", "复权收盘价的 TA-Lib ROC(5) 除以 −100", "ratio"),
    FactorDefinition("amount_ratio_5_20d", "5/20 日均成交额比", "成交与流动性", "近 5 日日均成交额 ÷ 近 20 日日均成交额", "times"),
    FactorDefinition("average_amount_20d", "20 日日均成交额", "成交与流动性", "近 20 个交易日的实际成交额均值", "cny"),
    FactorDefinition("rsi_14d", "RSI(14)", "价格与趋势", "冻结 21 根复权收盘价的 TA-Lib RSI(14) 末值", "points", False),
    FactorDefinition("mfi_14d", "MFI(14)", "成交与流动性", "用同一窗口的复权高低收和原始成交股数计算 TA-Lib MFI(14)", "points", False),
    FactorDefinition("low_natr_14d", "14 日低区间波动", "波动", "冻结窗口复权高低收的 TA-Lib NATR(14) 除以 −100", "ratio", False),
)

EXTENDED_FACTOR_CATALOG = (
    FactorDefinition("momentum_21d", "21 日动量", "价格与趋势", "复权收盘价 ÷ 21 个交易日前复权收盘价 − 1", "ratio"),
    FactorDefinition("momentum_63d", "63 日动量", "价格与趋势", "复权收盘价 ÷ 63 个交易日前复权收盘价 − 1", "ratio"),
    FactorDefinition("momentum_126d", "126 日动量", "价格与趋势", "复权收盘价 ÷ 126 个交易日前复权收盘价 − 1", "ratio"),
    FactorDefinition("low_annual_vol_20d", "20 日年化低波动", "波动", "20 个日收益的样本标准差 × √250 后取负", "ratio"),
    FactorDefinition("low_annual_vol_60d", "60 日年化低波动", "波动", "60 个日收益的样本标准差 × √250 后取负", "ratio"),
    FactorDefinition("low_log_amount_20d", "20 日低成交额", "成交与流动性", "最近 20 日日均成交额的自然对数取负", "points"),
    FactorDefinition("low_volume_ratio_20_60d", "20／60 日低成交量比", "成交与流动性", "20 日日均成交量 ÷ 60 日日均成交量后取负", "times"),
    FactorDefinition("centered_rsi_14d", "14 日简均 RSI", "价格与趋势", "对 14 个涨跌额用简单均值计算 RSI 后减 50", "points"),
    FactorDefinition("low_bias_20d", "20 日低乖离率", "价格与趋势", "1 − 复权收盘价 ÷ 20 日平均复权收盘价", "ratio"),
)
FACTOR_CATALOG = (*LEGACY_FACTOR_CATALOG, *EXTENDED_FACTOR_CATALOG)
LEGACY_FACTOR_KEYS = frozenset(factor.key for factor in LEGACY_FACTOR_CATALOG)
FACTOR_LOOKBACKS = {
    **dict.fromkeys(LEGACY_FACTOR_KEYS, 21),
    "momentum_21d": 22, "momentum_63d": 64, "momentum_126d": 130,
    "low_annual_vol_20d": 21, "low_annual_vol_60d": 61, "low_log_amount_20d": 20,
    "low_volume_ratio_20_60d": 60, "centered_rsi_14d": 15, "low_bias_20d": 20,
}


def normalize_factor_keys(keys: object) -> tuple[str, ...]:
    """校验因子清单，统一按目录顺序进入任务参数和输入版本。"""
    if not isinstance(keys, list) or not keys or not all(isinstance(key, str) for key in keys):
        raise ValueError("请提交至少一个因子键")
    wanted = set(keys)
    ordered = tuple(factor.key for factor in FACTOR_CATALOG if factor.key in wanted)
    if len(ordered) != len(keys):
        raise ValueError("因子键须来自当前目录且不可重复")
    return ordered


def factor_definitions(keys: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """读取完整目录或本次报告使用的因子定义。"""
    return [asdict(factor) for factor in FACTOR_CATALOG if keys is None or factor.key in keys]


def factor_values(closes: Sequence[float]) -> tuple[float, float]:
    """计算二十日动量及二十个日收益的负总体标准差。"""
    if len(closes) != 21 or any(not isfinite(value) or value <= 0 for value in closes):
        raise ValueError("因子需要连续二十一个交易日的有效收盘价")
    returns = [current / previous - 1 for previous, current in zip(closes, closes[1:])]
    return closes[-1] / closes[0] - 1, -pstdev(returns)


def selected_factor_values(
    keys: Sequence[str], closes: Sequence[float], *,
    amounts: Sequence[float | None] = (), highs: Sequence[float] = (),
    lows: Sequence[float] = (), volumes: Sequence[float] = (),
) -> dict[str, float]:
    """在同一冻结窗口计算所选因子，字段缺证只影响使用它的指标。"""
    selected = set(keys)
    values: dict[str, float] = {}
    if selected.intersection(FACTOR_KEYS):
        values.update(zip(FACTOR_KEYS, factor_values(closes)))
    close = np.asarray(closes, dtype=np.float64)
    if "reversal_5d" in selected:
        values["reversal_5d"] = -float(talib.ROC(close, 5)[-1]) / 100
    if "rsi_14d" in selected:
        values["rsi_14d"] = float(talib.RSI(close, 14)[-1])
    if selected.intersection(("amount_ratio_5_20d", "average_amount_20d")) and len(amounts) >= 20:
        window = np.asarray(amounts[-20:], dtype=np.float64)
        if np.isfinite(window).all() and (window > 0).all():
            average = fmean(window)
            values["average_amount_20d"] = average
            values["amount_ratio_5_20d"] = fmean(window[-5:]) / average
    if selected.intersection(("mfi_14d", "low_natr_14d")) and len(highs) == len(lows) == len(closes):
        high, low = (np.asarray(prices, dtype=np.float64) for prices in (highs, lows))
        if (np.isfinite(high).all() and np.isfinite(low).all()
                and (low > 0).all() and (low <= close).all() and (close <= high).all()):
            if "low_natr_14d" in selected:
                values["low_natr_14d"] = -float(talib.NATR(high, low, close, 14)[-1]) / 100
            if ("mfi_14d" in selected and len(volumes) == len(closes)
                    and all(isfinite(volume) and volume > 0 for volume in volumes)):
                values["mfi_14d"] = float(talib.MFI(high, low, close, np.asarray(volumes, dtype=np.float64), 14)[-1])
    return {key: value for key, value in values.items() if key in selected and isfinite(value)}


def average_ranks(values: Mapping[str, float]) -> dict[str, float]:
    """升序排名，同值使用所占位置的平均名次。"""
    ranks: dict[str, float] = {}
    index = 1
    for _, group in groupby(sorted(values, key=values.__getitem__), key=values.__getitem__):
        tied = list(group)
        rank = index + (len(tied) - 1) / 2
        ranks.update(dict.fromkeys(tied, rank))
        index += len(tied)
    return ranks


def cross_section(values: Mapping[str, float]) -> dict[str, dict[str, float | int]]:
    """固定当日因子截面去极值、标准化和分组。"""
    if len(values) < 2 or any(not isfinite(value) for value in values.values()):
        return {}
    center = median(values.values())
    width = 3 * 1.4826 * median(abs(value - center) for value in values.values())
    if not width:
        return {}
    clipped = {code: max(center - width, min(center + width, value)) for code, value in values.items()}
    scale = pstdev(clipped.values())
    if not scale:
        return {}
    mean = fmean(clipped.values())
    ranks = average_ranks(clipped)
    return {
        code: {"raw": values[code], "winsorized": value, "z_score": (value - mean) / scale,
               "group": ceil(5 * (ranks[code] - 0.5) / len(clipped))}
        for code, value in clipped.items()
    }


def _centered_double_ranks(values: NDArray[np.float64]) -> NDArray[np.int64]:
    """以整数表示中心化的双倍名次，保留并列平均且避免浮点累加误差。"""
    order = np.argsort(values, kind="stable")
    ordered = values[order]
    n = len(ordered)
    boundaries = np.r_[0, np.flatnonzero(ordered[1:] != ordered[:-1]) + 1, n]
    centered = np.empty(n, dtype=np.int64)
    centered[order] = np.repeat(boundaries[:-1] + boundaries[1:] - n, np.diff(boundaries))
    return centered


def _rank_correlation(left: Mapping[str, float], right: Mapping[str, float], *, fast: bool = False) -> float | None:
    """在已对齐且顺序固定的配对上计算秩相关。"""
    if len(right) < 5:
        return None
    if fast:
        left_rank = _centered_double_ranks(np.fromiter((left[code] for code in right), dtype=np.float64))
        right_rank = _centered_double_ranks(np.fromiter(right.values(), dtype=np.float64))
        xx, yy = int(left_rank @ left_rank), int(right_rank @ right_rank)
        return int(left_rank @ right_rank) / (xx * yy) ** 0.5 if xx and yy else None
    left_rank, right_rank = average_ranks(left), average_ranks(right)
    middle = (len(right) + 1) / 2
    xx = sum((rank - middle) ** 2 for rank in left_rank.values())
    yy = sum((rank - middle) ** 2 for rank in right_rank.values())
    if not xx or not yy:
        return None
    return sum((left_rank[code] - middle) * (right_rank[code] - middle) for code in right) / (xx * yy) ** 0.5


def compare_factors(sections: Mapping[str, Mapping[str, Mapping[str, float | int]]], *,
                    fast: bool = False) -> list[dict[str, Any]]:
    """比较同日同证券的已预处理因子，保留每对实际覆盖。"""
    result = []
    for left_key, right_key in combinations(sections, 2):
        left_scores, right_scores = sections[left_key], sections[right_key]
        left = {code: float(row["z_score"]) for code, row in left_scores.items() if code in right_scores}
        right = {code: float(right_scores[code]["z_score"]) for code in left}
        result.append({"left": left_key, "right": right_key, "paired": len(left),
                       "rank_correlation": _rank_correlation(left, right, fast=fast)})
    return result


def evaluate_day(scores: Mapping[str, Mapping[str, float | int]],
                 labels: Mapping[str, float], *, fast: bool = False) -> dict[str, Any]:
    """在同一有效配对上算 Rank IC，分组沿用信号日已固定组别。"""
    paired = {code: labels[code] for code in scores if code in labels and isfinite(labels[code])}
    ic = _rank_correlation({code: float(scores[code]["z_score"]) for code in paired}, paired, fast=fast)
    grouped: list[list[float]] = [[] for _ in range(5)]
    for code, value in paired.items():
        grouped[int(scores[code]["group"]) - 1].append(value)
    groups = [{"group": i, "count": len(values), "return": fmean(values) if values else None}
              for i, values in enumerate(grouped, 1)]
    spread = fmean(grouped[4]) - fmean(grouped[0]) if grouped[0] and grouped[4] else None
    return {"paired": len(paired), "rank_ic": ic, "groups": groups, "spread": spread}


def summarize_days(days: list[dict[str, Any]]) -> dict[str, Any]:
    """各日等权汇总，显示可计算的实际观察数。"""
    ic = [row["rank_ic"] for row in days if row["rank_ic"] is not None]
    deviation = stdev(ic) if len(ic) >= 2 else None
    spread = [row["spread"] for row in days if row["spread"] is not None]
    groups = []
    for index in range(5):
        group = [row["groups"][index] for row in days if row["groups"][index]["count"]]
        groups.append({"group": index + 1, "days": len(group), "count": sum(row["count"] for row in group),
                       "return": fmean(row["return"] for row in group) if group else None})
    return {"signal_days": len(days), "paired": sum(row["paired"] for row in days),
            "ic_days": len(ic), "ic_mean": fmean(ic) if ic else None,
            "icir": fmean(ic) / deviation if deviation else None,
            "icir_reference_only": 2 <= len(ic) < 20,
            "groups": groups, "spread": fmean(spread) if spread else None, "spread_days": len(spread)}
