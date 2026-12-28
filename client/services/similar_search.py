"""相似K线检索（78-SPEC）— 全市场历史相似走势段检索 + 后续收益分布

回答"现在这走势历史上像哪几段？后来都怎么走了？"：
- 模板 = 指定股票截至 end_date 的最近 window 根日K收盘（z-score 归一，消量纲）
- 候选 = 全市场（`pattern_scanner._load_all_arrays` 复用，不重复造轮子）滑窗
  （步长 window//2），段内 z-score 后**皮尔逊相关**——K线形状相似的正确度量；
  排除与模板时间段重叠的段（同股且区间相交）
- 相似 ≠ 预测：forward 统计（后 5/10/20 日收益与上涨概率）是**分布描述**，
  输出强制带免责措辞
- 缓存：MySQL `trade_similar_cache`，按模板、实际截止日、窗口、范围、自选成分和结果数量，当日有效
"""
from __future__ import annotations

import json
from hashlib import sha256
from datetime import datetime as _dt, timedelta as _td
from typing import Any, Optional

import numpy as np

from client.services.db_pool import execute_query, execute_write
from client.services.pattern_scanner import (  # noqa: E402  全市场日K加载（复用不重造）
    _latest_date, _load_all_arrays, _trading_dates_back,
)

FORWARD_HORIZONS = (5, 10, 20)   # 前向收益观察期（交易日）
_CACHE_KEEP_DAYS = 7             # 缓存保留天数（写时顺带清理）


def _norm_close(x: np.ndarray) -> Optional[np.ndarray]:
    """段内 z-score；退化（std=0 / 含 NaN / 长度不足）返回 None"""
    x = x[np.isfinite(x)]
    if len(x) < 2:
        return None
    sd = float(x.std())
    if sd <= 0:
        return None
    return (x - x.mean()) / sd


def _pearson_from_z(wz: np.ndarray, tz: np.ndarray) -> float:
    """两段 z-score 序列的皮尔逊相关（等长、无 NaN）：corr = dot / n"""
    n = len(wz)
    return float(np.dot(wz, tz) / n)


def _scope_codes(scope: str) -> frozenset[str] | None:
    """绑定搜索当时的候选池，全市场以 None 表示。"""
    if scope == "all":
        return None
    if scope == "watchlist":
        rows = execute_query("SELECT stock_code FROM trade_watchlist")
        return frozenset(row["stock_code"] for row in rows)
    raise ValueError("相似走势检索范围仅支持 all（全市场）和 watchlist（自选股）")


def _cache_get(key: str) -> Optional[dict]:
    try:
        rows = execute_query(
            "SELECT results_json FROM trade_similar_cache WHERE cache_key=%s AND created_at >= CURRENT_DATE()", (key,))
        if rows:
            return json.loads(rows[0]["results_json"])
    except Exception:
        pass
    return None


def _cache_put(key: str, payload: dict) -> None:
    try:
        execute_write(
            "REPLACE INTO trade_similar_cache (cache_key, results_json, created_at) "
            "VALUES (%s, %s, NOW())",
            (key, json.dumps(payload, ensure_ascii=False, default=str)))
        execute_write(
            "DELETE FROM trade_similar_cache WHERE created_at < NOW() - INTERVAL "
            f"{_CACHE_KEEP_DAYS} DAY")
    except Exception:
        pass  # 缓存写失败不影响结果


def find_similar(code: str, window: int = 60, top_n: int = 10,
                 end_date: Optional[str] = None, scope: str = "all",
                 use_cache: bool = True) -> dict:
    """全市场相似 K 线段检索

    Args:
        code: 模板股票代码（6 位或带后缀）
        window: 模板窗口长度（20~120 根）
        top_n: 返回相似段条数
        end_date: 模板截止日（YYYY-MM-DD，默认最新）
        scope: all / watchlist
        use_cache: False 跳过缓存读（刷新）

    Returns:
        {"template": {...}, "matches": [...], "stats": {...}, "note": 免责}
    """
    window = int(window)
    if not (20 <= window <= 120):
        raise ValueError(f"window 须在 20~120，收到 {window}")
    top_n = max(5, min(50, int(top_n)))

    from client.services.data_source import normalize_stock_code
    std = normalize_stock_code(code)
    if not std:
        raise ValueError(f"无法识别股票代码: {code!r}")

    scope_codes = _scope_codes(scope)
    target = end_date or _latest_date()
    if not target:
        raise ValueError("无法确定最近一个已归档的交易日")
    lookback = window + max(FORWARD_HORIZONS) + 40  # 模板窗 + 前向 + 缓冲
    cache_key = f"similar:{std}:{target}:{window}:{scope}:{top_n}"
    if scope_codes is not None:
        members = ",".join(sorted(scope_codes)).encode("utf-8")
        cache_key = f"{cache_key}:{sha256(members).hexdigest()}"
    if use_cache:
        hit = _cache_get(cache_key)
        if hit:
            return hit

    end, data = _load_all_arrays(target, lookback)
    if not data or std not in data:
        raise ValueError(f"无可用的全市场日K数据或模板股无数据: {std}")

    all_dates = _trading_dates_back(lookback, ref=end)
    if not all_dates:
        raise ValueError("交易日历不可用（trade_stock_daily 无数据？）")
    tpl_c = data[std][3]
    tpl_dates = all_dates[-len(tpl_c):]
    tpl_start_idx = len(tpl_c) - window
    if tpl_start_idx < 0:
        raise ValueError(f"模板股K线不足 {window} 根: {std}")
    tpl = _norm_close(tpl_c[tpl_start_idx:])
    if tpl is None:
        raise ValueError("模板段退化（同价/数据异常），无法检索")
    tpl_start_date, tpl_end_date = tpl_dates[tpl_start_idx], tpl_dates[-1]

    matches: list[dict] = []
    step = max(1, window // 2)
    for c, (o, h, l, cl) in data.items():
        if scope_codes is not None and c not in scope_codes:
            continue
        n = len(cl)
        if n < window + 1:
            continue
        stock_dates = all_dates[-n:]
        starts = range(0, n - window + 1, step)
        for i in starts:
            seg = _norm_close(cl[i:i + window])
            if seg is None:
                continue
            # 排除与模板时间窗重叠的段（同股且区间相交）
            if c == std and not (stock_dates[i + window - 1] < tpl_start_date
                                 or stock_dates[i] > tpl_end_date):
                continue
            sim = _pearson_from_z(seg, tpl)
            seg_end_close = float(cl[i + window - 1])
            fwd = {}
            for hz in FORWARD_HORIZONS:
                j = i + window - 1 + hz
                fwd[f"forward_pct_{hz}"] = round(
                    (float(cl[j]) / seg_end_close - 1) * 100, 2) if j < n else None
            matches.append({
                "stock_code": c,
                "start": stock_dates[i], "end": stock_dates[i + window - 1],
                "similarity": round(sim, 4), **fwd,
            })

    matches.sort(key=lambda m: m["similarity"], reverse=True)
    matches = matches[:top_n]

    fwd20 = [m["forward_pct_20"] for m in matches if m["forward_pct_20"] is not None]
    stats = {
        "sample_count": len(matches),
        "sufficient": len(matches) >= 5,
        "up_prob_20": round(sum(1 for p in fwd20 if p > 0) / len(fwd20), 4) if fwd20 else None,
        "median_pct_20": round(float(np.median(fwd20)), 2) if fwd20 else None,
    }
    result = {
        "template": {"stock_code": std, "start": tpl_start_date,
                     "end": tpl_end_date, "window": window, "scope": scope},
        "matches": matches, "stats": stats,
        "note": "历史相似 ≠ 未来重演；以上为分布描述，不构成买卖建议",
    }
    try:
        _cache_put(cache_key, result)  # best-effort：缓存失败不影响结果
    except Exception:
        pass
    return result
