"""从 Flask 访问日志比较启用盘中采样前后的核心行情接口耗时。"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import date, datetime, time
from math import ceil
from pathlib import Path
from typing import Any, Iterable

from client.services.trading_calendar import get_calendar


ROUTES = ("overview", "quote", "quotes", "intraday")
ACCESS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ .*?\[接口\] GET /api/local/market/"
                    r"(overview|quotes?|intraday) (\d{3}) (\d+(?:\.\d+)?)ms\s*$")


def compare(logs: Iterable[Path], sessions: set[date], start: date, first_enabled: date, end: date) -> dict[str, Any]:
    """同一接口只纳入开市日连续竞价段的真实请求，分别报告样本、错误和最近秩 P95。"""
    if not start < first_enabled or start > end:
        raise ValueError("开始日期须早于启用日，结束日期须覆盖开始日期")
    samples: dict[tuple[str, str], list[float]] = defaultdict(list)
    days: dict[tuple[str, str], set[str]] = defaultdict(set)
    errors: dict[tuple[str, str], int] = defaultdict(int)
    for path in logs:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if "GET /api/local/market/" not in line or not (match := ACCESS.match(line)):
                    continue
                stamp = datetime.fromisoformat(match[1])
                day, clock = stamp.date(), stamp.time()
                if not (day in sessions and start <= day <= end and (
                        time(9, 30) <= clock <= time(11, 30) or time(13) <= clock <= time(15))):
                    continue
                key = (match[2], "before" if day < first_enabled else "after")
                samples[key].append(float(match[4]))
                days[key].add(day.isoformat())
                errors[key] += not 200 <= int(match[3]) < 300
    result: dict[str, Any] = {}
    for route in ROUTES:
        row: dict[str, Any] = {}
        for phase in ("before", "after"):
            key = (route, phase)
            ordered = sorted(samples[key])
            row[phase] = {"requests": len(ordered), "days": sorted(days[key]), "http_errors": errors[key],
                          "p95_ms": ordered[ceil(len(ordered) * 0.95) - 1] if ordered else None}
        before, after = row["before"]["p95_ms"], row["after"]["p95_ms"]
        row["increase_pct"] = round(100 * (after / before - 1), 2) if before and after is not None else None
        result[route] = row
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--first-enabled", type=date.fromisoformat, required=True, help="启用采样的首个完整交易日")
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--log-dir", type=Path, default=Path(__file__).resolve().parents[1] / "client" / "logs")
    args = parser.parse_args()
    files = sorted(path for path in args.log_dir.glob("app.log*") if re.fullmatch(r"app\.log(?:\.\d+)?", path.name))
    if not files:
        parser.error("指定目录没有可读取的 Flask 访问日志")
    report = compare(files, set(get_calendar().verified_days().days), args.start, args.first_enabled, args.end)
    print(json.dumps(report, ensure_ascii=False, indent=2))
