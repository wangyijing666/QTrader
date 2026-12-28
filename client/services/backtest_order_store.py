"""回测订单特征落库（73-SPEC）— "回测即训练数据生产"

一次回测落两类行：
- `trade_backtest_run`：run 摘要（策略/参数/区间/metrics）
- `trade_backtest_order`：逐笔**已平仓**订单，附**入场日**特征快照
  （factors + annual，复用 feature_extractor 单一实现，切片到入场日
  为止——无前视），为 74-SPEC Ump 边裁/主裁提供可累积的训练集。

纪律（70-总纲）：本表只作 AI 评审/统计的训练数据，**不**作为"策略
可用性判定"依据。落库失败不抛出、不影响回测主流程（返回 None +
`[BT_STORE]` 日志）。落库用 db_pool 共享连接，摘要与全部订单在同一事务中提交。
"""
from __future__ import annotations

import json
from datetime import datetime as _dt
from typing import Any, Optional

from client.services.db_pool import transaction
from client.services.local_db import get_db
from client.services.feature_extractor import (
    ANNUAL_WINDOW, MIN_BARS, _calc_annual, _calc_factors, _load_kline,
)

# 特征预热：入场日之前要有 252 根 + 回测窗跨度缓冲（粗估 2 根/自然日）
_FEATURE_BARS = ANNUAL_WINDOW + 600
# 单次落库的订单特征计算上限（超过则只落订单不落特征，防长回测拖垮接口）
_MAX_FEATURE_TRADES = 200


def _norm_date(s: str) -> str:
    """YYYYMMDD → YYYY-MM-DD（已是 ISO 格式则原样返回）"""
    s = str(s)
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def _entry_features(stock_code: str, entry_dates: list[str]) -> dict[str, Optional[dict]]:
    """每个入场日的特征快照（factors + annual，切片到入场日为止防前视）

    单次载入全量日 K（至最新），逐入场日切片计算——复用 feature_extractor
    的 _calc_factors/_calc_annual（单一特征实现源，不复制公式）。
    计算异常的日期值为 None（不阻断其余订单落库）。
    """
    try:
        df = _load_kline(stock_code, None, _FEATURE_BARS)
    except Exception:
        return {d: None for d in entry_dates}
    df = df.sort_values("trade_date").reset_index(drop=True)
    out: dict[str, Optional[dict]] = {}
    for d in entry_dates:
        try:
            ts = _dt.strptime(_norm_date(d), "%Y-%m-%d")
            sub = df[df["trade_date"] <= ts].tail(ANNUAL_WINDOW)
            if len(sub) < MIN_BARS:
                out[d] = None
                continue
            out[d] = {
                "factors": _calc_factors(sub),
                "annual": _calc_annual(sub),
            }
        except Exception:
            out[d] = None
    return out


def save_backtest(result: dict, save: bool = True) -> Optional[int]:
    """落库一次回测（run 行 + 订单行）→ run_id；save=False 或失败返回 None

    Args:
        result: BacktraderEngine/Backtester 的回测结果（含 strategy_key/
            stock_code/params/period/metrics/trades）
        save: False 直接跳过（信号评估/内部试跑不落库）

    Returns:
        run_id（失败/跳过返回 None，不抛出）
    """
    if not save:
        return None
    try:
        return _save(result)
    except Exception as e:
        print(f"[BT_STORE] 回测订单落库失败（不影响回测结果）: {e}")
        return None


def _save(result: dict) -> Optional[int]:
    strategy_key = str(result.get("strategy_key", ""))
    stock_code = str(result.get("stock_code", ""))
    if not strategy_key or not stock_code:
        return None
    period = result.get("period") or {}
    params_json = json.dumps(result.get("params") or {}, ensure_ascii=False, default=str)
    metrics = dict(result.get("metrics") or {})
    nav = result.get("nav") or []
    if nav:
        metrics["snapshot"] = {"terminal_nav": nav[-1], "period": period}
    trades = result.get("trades") or []

    # 订单特征：截量计算（长回测只落订单不落特征），单事务批量插入
    dates = sorted({str(t["entry_date"]) for t in trades})
    feats = (_entry_features(stock_code, dates)
             if 0 < len(trades) <= _MAX_FEATURE_TRADES
             else {d: None for d in dates})
    values = []
    for t in trades:
        entry_date = _norm_date(t["entry_date"])
        feat = feats.get(str(t["entry_date"]))
        values.append((
            stock_code, entry_date, _norm_date(t["exit_date"]) if t.get("exit_date") else None,
            float(t.get("entry_price") or 0), float(t.get("exit_price") or 0),
            float(t.get("pnl_pct") or 0), int(t.get("hold_days") or 0),
            json.dumps(feat, ensure_ascii=False, default=str) if feat is not None else None,
        ))
    with transaction(get_db("live").get_conn()) as cur:
        cur.execute(
            "INSERT INTO trade_backtest_run "
            "(strategy_key,stock_code,params_json,start_date,end_date,metrics_json) VALUES (%s,%s,%s,%s,%s,%s)",
            (strategy_key, stock_code, params_json, _norm_date(period["start"]) if period.get("start") else None,
             _norm_date(period["end"]) if period.get("end") else None,
             json.dumps(metrics, ensure_ascii=False, allow_nan=False)),
        )
        run_id = int(cur.lastrowid)
        if values:
            cur.executemany(
                "INSERT INTO trade_backtest_order (run_id,stock_code,entry_date,exit_date,entry_price,exit_price,"
                "pnl_pct,hold_days,features_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [(run_id, *row) for row in values],
            )
    return run_id
