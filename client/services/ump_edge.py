"""Ump 边裁 — 相似订单检索投票（74-SPEC）

abu `ABuUmpEdgeBase` 契约的 QTrader 融合版：
- 不训练模型——用当前交易特征在**历史带特征回测订单库**（73-SPEC
  `trade_backtest_order`）中检索相似交易，按盈亏分 TOP_WIN/TOP_LOSS
  两端，相似票投票给出风险/利好倾向；
- **只做证据，不做拦截**：评审决策权仍在 LLM（02-15 范式）——产出注入
  signal_reviewer 证据链 + 独立 AI 工具 `get_similar_trades`；
- 主裁（GMM 败因聚类）不在本模块：等订单库积累（≥2000 笔）后另立 spec。

相似度口径：**标准化欧氏距离**——dist = sqrt(mean((z_row − z_cur)² 有效维)),
similarity = 1/(1+dist) ∈ (0,1]（0=同点、→0=越远）。abu 用相关系数，但其
约 10 维向量的相关在低有效维度下会退化为 ±1（方向度量无梯度），距离度量
对特征向量更稳（78-SPEC 的 K 线**形状**相似仍用相关系数，两者各得其所）。
`min_count` 样本不足时**中性返回**（不下结论）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np

from client.services.db_pool import execute_query
from client.services.similarity_utils import align_vectors, flatten_features


@dataclass(frozen=True)
class EdgeConfig:
    """边裁判据（abu ABuUmpEdgeBase 参数同构，均可配）"""
    min_count: int = 10        # 相似订单少于该数 → neutral（样本不足不下结论）
    top_ratio: float = 0.236   # TOP_WIN / TOP_LOSS 切片比例（abu 0.236）
    agree_ratio: float = 0.618  # 两端赞同比阈值（abu 0.618：max 端相似度占比超它才表态）
    max_rows: int = 5000       # 历史订单库扫描上限（防全表拖垮）


def _load_history_rows(cfg: EdgeConfig) -> list[dict[str, Any]]:
    """读取带特征的历史回测订单（按 id 倒序截断）"""
    try:
        return execute_query(
            "SELECT id, stock_code, entry_date, pnl_pct, features_json "
            "FROM trade_backtest_order WHERE features_json IS NOT NULL "
            f"ORDER BY id DESC LIMIT {int(cfg.max_rows)}")
    except Exception:
        return []  # 表不存在/DB 不可用 → 空库（上层 neutral）


def search_similar_orders(features: dict[str, Any], top_n: int = 20,
                          cfg: EdgeConfig | None = None) -> list[dict[str, Any]]:
    """在历史回测订单库中检索与当前特征最相似的交易

    Args:
        features: feature_extractor.build_snapshot 的特征快照（factors/annual 组）
        top_n: 返回条数上限
        cfg: 边裁配置（None 用默认）

    Returns:
        [{order_id, stock_code, entry_date, pnl_pct, similarity}] 按相似度降序；
        库空/特征为空返回 []。
    """
    cfg = cfg or EdgeConfig()
    cur_vec_raw = flatten_features(features)
    rows = _load_history_rows(cfg)
    if not cur_vec_raw or not rows:
        return []

    hist_vecs: list[dict[str, float]] = []
    meta: list[dict[str, Any]] = []
    for r in rows:
        try:
            feat = json.loads(r.get("features_json") or "{}")
        except (TypeError, ValueError):
            continue
        vec = flatten_features(feat)
        if not vec:
            continue
        hist_vecs.append(vec)
        meta.append({
            "order_id": r.get("id"), "stock_code": r.get("stock_code"),
            "entry_date": str(r.get("entry_date") or ""),
            "pnl_pct": float(r.get("pnl_pct") or 0.0),
        })
    if not hist_vecs:
        return []

    # 键取并集；用**同一份** μ/σ 标准化历史矩阵与当前向量（NaN 维 pearson 式剔除：
    # 任一方缺失的距离项跳过、有效维 < 2 的行丢弃）
    keys = sorted({k for v in hist_vecs for k in v} & set(cur_vec_raw))
    if not keys:
        return []
    raw = align_vectors(keys, hist_vecs)
    mu = np.nanmean(raw, axis=0) if raw.size else np.zeros(len(keys))
    sd = np.nanstd(raw, axis=0) if raw.size else np.zeros(len(keys))
    sd = np.where((sd == 0) | np.isnan(sd), np.nan, sd)
    with np.errstate(invalid="ignore"):
        matrix = (raw - mu) / sd
        cur = np.array([cur_vec_raw.get(k, np.nan) for k in keys], dtype=float)
        cur_z = (cur - mu) / sd
        diff = matrix - cur_z  # 广播：每行与当前向量的标准化差

    out: list[dict[str, Any]] = []
    for i, row_meta in enumerate(meta):
        d = diff[i]
        valid = d[np.isfinite(d)]
        if len(valid) < 2:
            continue  # 有效维度不足（大量缺失）→ 跳过
        dist = float(np.sqrt(np.mean(valid ** 2)))
        out.append({**row_meta, "similarity": round(1.0 / (1.0 + dist), 4)})
    out.sort(key=lambda x: x["similarity"], reverse=True)
    return out[:top_n]


def edge_vote(features: dict[str, Any], cfg: EdgeConfig | None = None) -> dict[str, Any]:
    """边裁投票：相似订单按盈亏分两端，比较"最像的亏损单/盈利单"的贴近度

    Returns:
        {similar_count, win_rate, top_win_sim, top_loss_sim, vote, evidence}
        vote ∈ risk（最像的亏损单更贴近且整体胜率<50%）/ favor（反向）/ neutral
        （样本不足或不显著——不下结论）。
    """
    cfg = cfg or EdgeConfig()
    matches = search_similar_orders(features, top_n=100, cfg=cfg)
    base = {"similar_count": len(matches), "win_rate": None,
            "top_win_sim": None, "top_loss_sim": None,
            "vote": "neutral", "evidence": []}
    if len(matches) < cfg.min_count:
        base["evidence"] = [f"相似订单仅 {len(matches)} 笔（下限 {cfg.min_count}），样本不足不下结论"]
        return base

    wins = [m for m in matches if m["pnl_pct"] > 0]
    losses = [m for m in matches if m["pnl_pct"] <= 0]
    win_rate = round(len(wins) / len(matches) * 100, 2)
    k = max(1, int(len(matches) * cfg.top_ratio))
    # 相似度降序的 matches 里，TOP_WIN = 盈利单中最相似的 k 笔；TOP_LOSS 同理
    top_win_sim = float(np.mean([m["similarity"] for m in wins[:k]])) if wins else 0.0
    top_loss_sim = float(np.mean([m["similarity"] for m in losses[:k]])) if losses else 0.0

    vote = "neutral"
    total_sim = top_win_sim + top_loss_sim
    if total_sim > 0:
        agree = max(top_win_sim, top_loss_sim) / total_sim
        if agree > cfg.agree_ratio:
            vote = "risk" if top_loss_sim > top_win_sim else "favor"
    evidence = [
        f"相似特征历史交易 {len(matches)} 笔，整体胜率 {win_rate}%",
        f"最像的盈利单（{len(wins[:k])} 笔）平均相似度 {top_win_sim:.2f}",
        f"最像的亏损单（{len(losses[:k])} 笔）平均相似度 {top_loss_sim:.2f}",
    ]
    return {
        "similar_count": len(matches), "win_rate": win_rate,
        "top_win_sim": round(top_win_sim, 4), "top_loss_sim": round(top_loss_sim, 4),
        "vote": vote, "evidence": evidence,
    }
