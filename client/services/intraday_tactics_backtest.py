"""分时做T战术层离线验证（spec 63 §12）。

输出风格/质地分组收益、信号命中率、成本后 edge，并做带 purge+embargo 的
train/test 对照。只读研究，不交易。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

import numpy as np

from client.services.intraday_tactics import tactical_signal
from client.services.intraday_tactics_advanced import (
    assess_texture, recognize_style,
)

logger = logging.getLogger(__name__)
COST_PCT = 0.12


def _group_stats(rows: list[dict], field: str) -> dict[str, dict]:
    groups: dict[str, list[float]] = {}
    for row in rows:
        value = row.get(field) or "未知"
        groups.setdefault(str(value), []).append(float(row.get("next_return_pct") or 0))
    return {k: {"count": len(v), "avg_next_return_pct": round(float(np.mean(v)), 4)}
            for k, v in sorted(groups.items())}


def evaluate_cases(cases: list[dict], purge: int = 2, train_ratio: float = 0.7) -> dict[str, Any]:
    """cases: [{date,intra,next_return_pct}]，按日期升序。"""
    rows = []
    for case in cases:
        intra = case.get("intra")
        sig = tactical_signal(intra)
        style = recognize_style(intra).get("style", "数据不足")
        texture = assess_texture(intra).get("texture", "数据不足")
        nxt = float(case.get("next_return_pct") or 0)
        raw = nxt if sig.get("bias") == "strong" else (-nxt if sig.get("bias") == "weak" else 0.0)
        net = raw - COST_PCT if sig.get("bias") in ("strong", "weak") else 0.0
        rows.append({"date": str(case.get("date") or ""), "bias": sig.get("bias"),
                     "style": style, "texture": texture,
                     "next_return_pct": nxt, "raw_edge_pct": round(raw, 4),
                     "net_edge_pct": round(net, 4)})

    split = max(1, int(len(rows) * train_ratio))
    train_end = max(0, split - max(0, purge))
    test_start = min(len(rows), split + max(0, purge))
    train = rows[:train_end]
    test = rows[test_start:]
    traded_train = [r for r in train if r["bias"] in ("strong", "weak")]
    traded_test = [r for r in test if r["bias"] in ("strong", "weak")]

    def _summary(items: list[dict]) -> dict[str, Any]:
        if not items:
            return {"count": 0, "hit_rate": None, "avg_net_edge_pct": None}
        nets = [r["net_edge_pct"] for r in items]
        return {"count": len(items),
                "hit_rate": round(sum(1 for x in nets if x > 0) / len(nets), 4),
                "avg_net_edge_pct": round(float(np.mean(nets)), 4)}

    train_sum = _summary(traded_train)
    test_sum = _summary(traded_test)
    sign_same = (train_sum["avg_net_edge_pct"] is not None
                 and test_sum["avg_net_edge_pct"] is not None
                 and np.sign(train_sum["avg_net_edge_pct"]) == np.sign(test_sum["avg_net_edge_pct"]))
    passed = bool(sign_same and test_sum["avg_net_edge_pct"] is not None
                  and test_sum["avg_net_edge_pct"] > 0)
    return {
        "days": len(rows), "purge_days": purge, "train_days": len(train),
        "test_days": len(test), "traded_days": len(traded_train) + len(traded_test),
        "style_stats": _group_stats(rows, "style"),
        "texture_stats": _group_stats(rows, "texture"),
        "train": train_sum, "test": test_sum, "sign_same": sign_same,
        "passed": passed,
    }


def run_backtest(code: str, days: int = 60, source=None) -> dict[str, Any]:
    """从 MySQL 日K与分时历史构造 cases 并评估。"""
    if source is None:
        from client.services.data_source import DataSourceManager
        source = DataSourceManager().get_active()
    from client.services.db_pool import execute_query
    rows = execute_query(
        "SELECT trade_date, close_price FROM trade_stock_daily "
        "WHERE stock_code=%s ORDER BY trade_date DESC LIMIT %s",
        (code, max(10, min(int(days), 250))))
    rows = sorted(rows, key=lambda r: r["trade_date"])
    cases = []
    for i in range(len(rows) - 1):
        day = rows[i]["trade_date"]
        try:
            intra = source.get_intraday_by_date(code, day)
        except Exception as e:  # noqa: BLE001
            logger.debug("跳过 %s/%s: %s", code, day, e)
            continue
        if not intra:
            continue
        prev = float(rows[i]["close_price"] or 0)
        nxt = float(rows[i + 1]["close_price"] or 0)
        cases.append({"date": str(day), "intra": intra,
                      "next_return_pct": ((nxt / prev - 1) * 100) if prev > 0 else 0})
    return {"code": code, **evaluate_cases(cases)}


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="分时做T战术层回测")
    parser.add_argument("--code", required=True)
    parser.add_argument("--days", type=int, default=60)
    args = parser.parse_args()
    print(json.dumps(run_backtest(args.code, args.days), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
