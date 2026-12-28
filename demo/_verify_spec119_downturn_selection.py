"""从冻结的沪深 300 原始文件、交易日历和既有报告编号独立重演下跌样本选段。"""
from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from client.services.db_pool import execute_query
from client.services.impact_storage import digest
from client.services.tdx_file_parser import parse_day_file
from client.services.trading_calendar import get_calendar


def verify_selection(plan: dict[str, Any], path: Path) -> dict[str, Any]:
    """只访问指数、日历与旧报告日期，不读股票未来收益，核对全体候选及入选顺序。"""
    assert plan["selection_id"] == digest({k: v for k, v in plan.items() if k != "selection_id"})
    assert sha256(path.read_bytes()).hexdigest() == plan["index_sha256"]
    calendar = get_calendar().verified_days()
    assert calendar.source == plan["calendar_source"]
    days = calendar.days
    index = {d: i for i, d in enumerate(days)}
    prior = tuple(plan["prior_runs"])
    marks = ",".join(["%s"] * len(prior))
    source = execute_query(f"SELECT params_json,archived_at FROM impact_factor_run WHERE run_id IN ({marks})", prior)
    assert len(source) == len(prior)
    blocked = set()
    for row in source:
        assert row["archived_at"] < datetime.fromisoformat(plan["preregistered_at"]).replace(tzinfo=None)
        p = json.loads(row["params_json"])
        blocked.add((days[index[date.fromisoformat(p["start_date"])] + 1],
                     days[index[date.fromisoformat(p["end_date"])] + 11]))
    assert sorted(blocked) == [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in plan["blocked_windows"]]
    bars = parse_day_file(path, "sh")
    closes = {b.trade_date: round(100 * b.close_price) for b in bars if b.volume_hand > 0 and b.amount > 0
              and 0 < b.low_price <= min(b.close_price, b.open_price) <= max(b.close_price, b.open_price) <= b.high_price}
    buckets = {}
    for d, close in closes.items():
        previous = closes.get(days[index[d] - 20])
        if previous:
            buckets[d] = "down" if close * 100 <= previous * 97 else "up" if close * 100 >= previous * 103 else "flat"
    candidates = []
    for i in range(index[min(closes)] + 129, index[max(closes)] - 53):
        sample = days[i + 22:i + 44]
        entry, exit_day = days[i + 1], days[i + 54]
        if days[i].year != exit_day.year or any(a <= exit_day and b >= entry for a, b in blocked):
            continue
        if not all(d in buckets for d in sample):
            continue
        count = {key: sum(buckets[d] == key for d in sample) for key in ("down", "up", "flat")}
        candidates.append({"start_date": str(days[i]), "out_of_sample_start": str(sample[0]), "end_date": str(sample[-1]),
                           "entry": str(entry), "exit": str(exit_day), **count})
    assert candidates == plan["candidates"] and len(candidates) == plan["candidate_count"]
    eligible = [c for c in candidates if c["down"] >= 12]
    assert len(eligible) == plan["qualifying_count"]
    selected, years = [], set()
    for _ in range(4):
        first = min(eligible, key=lambda c: (c["start_date"][:4] in years, -c["down"], c["start_date"]))
        years.add(first["start_date"][:4])
        selected.append(first)
        eligible = [c for c in eligible if c["entry"] > first["exit"] or c["exit"] < first["entry"]]
    assert [c["start_date"] for c in selected] == plan["selection_order"]
    assert sorted(selected, key=lambda c: c["entry"]) == plan["segments"]
    return {"selection_id": plan["selection_id"], "candidates": len(candidates), "eligible": plan["qualifying_count"],
            "previous_windows": len(blocked), "selected": len(selected), "down_days": sum(c["down"] for c in selected)}
