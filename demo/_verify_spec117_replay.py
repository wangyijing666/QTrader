"""按真实可见的日终版本回查轮动信号，比较后续收益和留榜率。"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, datetime, time
from statistics import fmean
from typing import Any

from client.services import sector_rotation as prices
from client.services.report_dates import BEIJING
from client.services.sector_rotation_changes import ROTATION_SIGNALS, query_sector_rotation_changes
from client.services.trading_calendar import get_calendar


def measure(boards: dict[str, Any], selected: set[str], leaders: set[str], horizon: int,
            threshold: int) -> dict[str, float | int] | None:
    """收益要求正式窗口；留榜的分母为信号日原本就在前列且评分日有正式名次的板块。"""
    returns = []
    retained = 0
    for ident in sorted(selected):
        windows = boards.get(ident, {}).get("windows", {})
        after = windows.get(str(horizon), {})
        rank = windows.get("5", {}).get("rank")
        if after.get("rank") is None or after.get("excess_pp") is None or rank is None:
            return None
        returns.append(after["excess_pp"])
        retained += ident in leaders and rank <= threshold
    return {"boards": len(returns), "mean_excess_pp": fmean(returns), "retained": retained,
            "initial_leaders": len(leaders & selected)} if returns else None


def replay(start: date, end: date, *, min_sessions: int, known_at: datetime) -> dict[str, Any]:
    """以信号日下一开市日 09:25 为选样截止；两组只比较同一批可完整评分日期。"""
    if known_at.utcoffset() is None or min_sessions < 1 or end < start:
        raise ValueError("需要带时区的核验时间、有序的日期范围和正数样本日门槛")
    local = known_at.astimezone(BEIJING)
    sessions = get_calendar().verified_days().days
    if not sessions or start < sessions[0] or end > sessions[-1] or end > local.date():
        raise ValueError("核验区间须在可信日历覆盖和可观察的日期范围内")
    closed = [day for day in sessions if day <= end and (day < local.date() or local.time() >= time(15))]
    result: dict[str, Any] = {"start": str(start), "end": str(end), "known_at": local.isoformat(),
                              "min_sessions": min_sessions, "groups": {}}
    for group, threshold in (("industry", 10), ("concept", 3)):
        expected = defaultdict(int)
        visible = defaultdict(int)
        paired: dict[tuple[int, str], list[tuple[dict, dict]]] = defaultdict(list)
        missing: dict[tuple[int, str], int] = defaultdict(int)
        versions = []
        price_cache: dict[date, tuple[dict, dict] | None] = {}
        for i, day in enumerate(closed):
            horizons = [n for n in (1, 3, 5) if i + n < len(closed)]
            if day < start or not horizons:
                continue
            for n in horizons:
                expected[n] += 1
            cutoff = datetime.combine(closed[i + 1], time(9, 25), BEIJING)
            record = prices._read_snapshot(day, "", "", group, cutoff=cutoff)
            if not record:
                continue
            before = json.loads(record["summary_json"])
            leaders = {ident for ident, row in before["boards"].items()
                       if (rank := row["windows"].get("5", {}).get("rank")) is not None and rank <= threshold}
            version = prices._version(record)
            changes = query_sector_rotation_changes(trade_date=str(day), group=group, version=version, cutoff=cutoff)
            cohorts = {signal: {row["board_id"] for row in changes["rows"] if signal in row["signals"]}
                       for signal in ROTATION_SIGNALS}
            versions.append({"date": str(day), "cutoff": cutoff.isoformat(), "version": version,
                             "fund_version": changes.get("fund_version"), "outcome_versions": {}})
            for n in horizons:
                visible[n] += 1
                future = closed[i + n]
                if future not in price_cache:
                    later = prices._read_snapshot(future, "", "", group, cutoff=local)
                    price_cache[future] = (later, json.loads(later["summary_json"])) if later else None
                outcome = price_cache[future]
                boards = {}
                if outcome:
                    later, after = outcome
                    versions[-1]["outcome_versions"][n] = prices._version(later)
                    if (record["rule_version"] == later["rule_version"] and before["boards"].keys() == after["boards"].keys()
                            and all(before["benchmark"].get(k) == after["benchmark"].get(k) for k in ("code", "source"))):
                        boards = after["boards"]
                base = measure(boards, leaders, leaders, n, threshold)
                for signal, identifiers in cohorts.items():
                    if not identifiers:
                        continue
                    values = measure(boards, identifiers, leaders, n, threshold)
                    if values and base:
                        paired[n, signal].append((values, base))
                    else:
                        missing[n, signal] += 1
        table = []
        for n in (1, 3, 5):
            signals = {}
            for signal in ROTATION_SIGNALS:
                pairs = paired[n, signal]
                scope: dict[str, Any] = {"paired_days": len(pairs), "incomplete_days": missing[n, signal]}
                if len(pairs) >= min_sessions and not missing[n, signal]:
                    for key, observations in zip(("signal", "return_leaders"), zip(*pairs), strict=True):
                        initial = sum(row["initial_leaders"] for row in observations)
                        scope[key] = {"mean_daily_excess_pp": fmean(row["mean_excess_pp"] for row in observations),
                                      "initial_leaders": initial, "retention_pct": (
                                          100 * sum(row["retained"] for row in observations) / initial if initial else None)}
                signals[signal] = scope
            table.append({"horizon": n, "candidate_days": expected[n], "visible_signal_days": visible[n], "signals": signals})
        result["groups"][group] = {"horizons": table, "versions": versions}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--min-sessions", required=True, type=int, help="输出比较数值所需的最少配对交易日数")
    args = parser.parse_args()
    print(json.dumps(replay(args.start, args.end, min_sessions=args.min_sessions, known_at=datetime.now(BEIJING)),
                     ensure_ascii=False, indent=2))
