"""相似度计算工具（74-SPEC Ump 边裁 / 78-SPEC 相似K线检索 共享单一实现）

不重复造轮子：z-score 归一 + 相关系数只在此一份实现，两个消费方调用；
不引入 scipy——pearson 用 numpy、spearman 用秩变换后 pearson。
"""
from __future__ import annotations

from typing import Any

import numpy as np

# 平铺特征的两个来源组（feature_extractor.build_snapshot 的因子组键）
_FLATTEN_GROUPS = ("factors", "annual")


def flatten_features(feature: dict[str, Any]) -> dict[str, float]:
    """把特征快照 {factors: {...}, annual: {...}} 平铺成 {"组.键": 数值}

    只保留有限数值（None/NaN/inf/非数值丢弃）；前缀 "factors." / "annual."。
    """
    out: dict[str, float] = {}
    for group in _FLATTEN_GROUPS:
        for k, v in (feature.get(group) or {}).items():
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if np.isfinite(f):
                out[f"{group}.{k}"] = f
    return out


def align_vectors(keys: list[str], vectors: list[dict[str, float]]) -> np.ndarray:
    """按键序对齐向量矩阵（缺键填 NaN，后续列清洗处理）"""
    return np.array([[v.get(k, np.nan) for k in keys] for v in vectors],
                    dtype=float) if vectors else np.empty((0, len(keys)))


def zscore_cols(matrix: np.ndarray) -> np.ndarray:
    """列标准化（均值 0 方差 1）；方差为 0 / 全 NaN 的列保持 NaN（后续剔除）"""
    out = np.array(matrix, dtype=float)
    if out.size == 0:
        return out
    mu = np.nanmean(out, axis=0)
    sd = np.nanstd(out, axis=0)
    sd[sd == 0] = np.nan  # 常数列 → NaN（剔除）
    with np.errstate(invalid="ignore"):
        return (out - mu) / sd


def pearson(a: np.ndarray, b: np.ndarray) -> float:
    """皮尔逊相关（忽略任一方 NaN 的维度；有效维度 < 2 → NaN）"""
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    mask = np.isfinite(a) & np.isfinite(b)
    if int(mask.sum()) < 2:
        return float("nan")
    av, bv = a[mask], b[mask]
    sa, sb = av.std(), bv.std()
    if sa == 0 or sb == 0:
        return float("nan")  # 常数向量无相关意义
    return float(np.corrcoef(av, bv)[0, 1])


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    """斯皮尔曼相关 = 秩变换后皮尔逊（不引 scipy）"""
    return pearson(np.argsort(np.argsort(a)).astype(float),
                   np.argsort(np.argsort(b)).astype(float))
