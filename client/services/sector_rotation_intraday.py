"""Spec 117 盘中轮动。观察点只使用同日、同交易段且不晚于截点的行情。"""
from __future__ import annotations

import json
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from math import ulp
from typing import Any
from unicodedata import normalize
from urllib.parse import urlencode

from client.services.db_pool import execute_write
from client.services.market_concepts import ConceptSector, _number
from client.services.qmt_utils import _tick_datetime
from client.services.report_analysis import BENCHMARK, security_kind
from client.services.report_dates import BEIJING
from client.services.sector_rotation import _archive_read, _json, _stamp
from client.services.sector_rotation_analysis import _board_id
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

SLOTS = tuple(f"{minute // 60:02}:{minute % 60:02}" for start, end in ((575, 690), (785, 900))
              for minute in range(start, end + 1, 5))
CREATE_INTRADAY = """
CREATE TABLE IF NOT EXISTS sector_rotation_intraday (
    trade_date DATE NOT NULL, slot CHAR(5) NOT NULL, board_group VARCHAR(16) NOT NULL,
    published_at DATETIME(6) NOT NULL, status VARCHAR(16) NOT NULL, payload_json JSON NOT NULL,
    PRIMARY KEY (trade_date,board_group,slot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


CREATE_SLOT_REVISION = """
CREATE TABLE IF NOT EXISTS sector_rotation_intraday_revision (
    trade_date DATE NOT NULL, slot CHAR(5) NOT NULL, board_group VARCHAR(16) NOT NULL,
    original_at DATETIME(6) NOT NULL, published_at DATETIME(6) NOT NULL,
    input_sha256 CHAR(64) NOT NULL, rule_version VARCHAR(40) NOT NULL, payload_json JSON NOT NULL,
    PRIMARY KEY (trade_date,board_group,slot,original_at,input_sha256,rule_version),
    KEY rotation_slot_revision_cutoff (trade_date,board_group,published_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def fresh(stamp: datetime | None, slot: datetime) -> bool:
    """包括 11:30 和 15:00 边界，拒绝未来、跨日和超过两分钟的行情。"""
    return stamp is not None and timedelta(0) <= slot - stamp <= timedelta(seconds=120)


def _rank(boards: dict[str, Any], eligible: set[str]) -> None:
    previous = None
    rank = 0
    for position, key in enumerate(sorted(eligible, key=lambda key: (-boards[key]["return_pct"], key)), 1):
        change = boards[key]["return_pct"]
        if previous != change:
            rank, previous = position, change
        boards[key]["rank"] = rank


def _sample(boards: dict[str, Any], eligible: set[str], benchmark: dict[str, Any] | None,
            coverage: dict[str, Any], reason: str) -> dict[str, Any]:
    _rank(boards, eligible)
    observed = sum(row["return_pct"] is not None for row in boards.values())
    status = "ready" if eligible and len(eligible) == len(boards) else "partial" if observed else "unavailable"
    return {"status": status, "reason": None if status == "ready" else reason, "benchmark": benchmark,
            "coverage": {**coverage, "board_count": len(boards), "ranked_count": len(eligible),
                         "observed_board_count": observed}, "boards": boards}


def _price_change(price: float, close: float) -> float:
    """同一市价的两种相邻浮点表示计为零，其余使用原始昨收算涨幅。"""
    if abs(price - close) <= max(ulp(price), ulp(close)):
        return 0.0
    return (price / close - 1) * 100


def _quote(tick: dict[str, Any], slot: datetime) -> tuple[float, float | None, str] | None:
    stamp = _tick_datetime(tick)
    price, close, amount = (_number(tick.get(key)) for key in ("lastPrice", "lastClose", "amount"))
    if (not fresh(stamp, slot) or stamp is None or tick.get("suspended") or
            price is None or close is None or not 0 < min(price, close) <= max(price, close) < 1e9):
        return None
    return _price_change(price, close), amount if amount is not None and amount >= 0 else None, stamp.isoformat()


def slot_benchmark(slot: datetime, ticks: dict[str, dict]) -> dict[str, Any] | None:
    value = _quote(ticks.get(BENCHMARK, {}), slot)
    return ({"code": BENCHMARK, "name": "沪深 300", "source": "国金 QMT", "return_pct": value[0],
             "as_of": value[2]} if value else None)


def _impact_market_metrics(slot: datetime, codes: set[str], ticks: dict[str, dict]) -> dict[str, Any]:
    """用实际成交单独计算全 A 股家数及截至该时点的累计金额。"""
    up = down = flat = no_trade = missing = no_base = amounts = 0
    amount = 0.0
    market_times = []
    for code in codes:
        tick = ticks.get(code, {})
        stamp = _tick_datetime(tick)
        volume = _number(tick.get("volume"))
        price = _number(tick.get("lastPrice"))
        if tick.get("suspended") or (fresh(stamp, slot) and volume == 0):
            no_trade += 1
        elif not fresh(stamp, slot) or volume is None or volume < 0 or price is None or price <= 0:
            missing += 1
        else:
            market_times.append(stamp)
            cumulative = _number(tick.get("amount"))
            if cumulative is not None and cumulative > 0:
                amount += cumulative
                amounts += 1
            close = _number(tick.get("lastClose"))
            if close is None or close <= 0:
                no_base += 1
            else:
                change = _price_change(price, close)
                up += change > 0
                down += change < 0
                flat += change == 0
    valid = up + down + flat
    return {"up_count": up if valid else None, "down_count": down if valid else None,
            "flat_count": flat if valid else None, "valid_count": valid, "candidate_count": len(codes),
            "zero_trade_count": no_trade, "no_base_count": no_base, "missing_count": missing,
            "amount_valid_count": amounts, "amount_cny": amount if amounts else None,
            "source_at": max(market_times).isoformat() if market_times else None, "calculation_version": "qmt_breadth_v2"}


def industry_sample(slot: datetime, codes: list[str], ticks: dict[str, dict],
                    mapping: dict[str, str]) -> dict[str, Any]:
    """以同批 A 股名录为分母。板块和市场各自达到 90% 才授予名次。"""
    universe = {code for code in codes if security_kind(code) == "a_share"}
    quotes = {code: value for code in universe if (value := _quote(ticks.get(code, {}), slot)) is not None}
    market_ready = bool(universe) and 10 * len(quotes) >= 9 * len(universe)
    market_amounts = [value[1] for value in quotes.values() if value[1] is not None]
    total_amount = sum(market_amounts) if market_ready and len(market_amounts) == len(quotes) else None
    benchmark = slot_benchmark(slot, ticks)
    groups: dict[str, list[str]] = defaultdict(list)
    for code in sorted(universe):
        if name := mapping.get(code):
            groups[normalize("NFC", name.strip())].append(code)
    boards = {}
    eligible = set()
    for name, members in groups.items():
        key = _board_id(name)
        valid = [code for code in members if code in quotes]
        count = len(valid)
        up = sum(quotes[code][0] > 0 for code in valid)
        down = sum(quotes[code][0] < 0 for code in valid)
        change = sum(quotes[code][0] for code in valid) / count if count else None
        amounts = [quotes[code][1] for code in valid if quotes[code][1] is not None]
        amount = sum(amounts) if count and len(amounts) == count else None
        times = [quotes[code][2] for code in valid]
        if benchmark and market_ready and count * 10 >= len(members) * 9:
            eligible.add(key)
        boards[key] = {"board_id": key, "name": name, "rank": None, "return_pct": change,
                       "excess_pp": change - benchmark["return_pct"] if change is not None and benchmark else None,
                       "amount": amount, "amount_share_pct": amount * 100 / total_amount if amount is not None and total_amount else None,
                       "valid_count": count, "candidate_count": len(members), "breadth_pct": up * 100 / count if count else None,
                       "up_count": up, "down_count": down, "flat_count": count - up - down,
                       "first_source_at": min(times, default=None), "as_of": max(times, default=None),
                       "sample_key": sha256(",".join(valid).encode()).hexdigest()}
    reason = ("缺少同批沪深 300 报价" if not benchmark else "当次 A 股有效覆盖低于 90%" if not market_ready
              else "未取得行业映射" if not groups else "部分行业有效覆盖低于 90%")
    return _sample(boards, eligible, benchmark, {"source": "国金 QMT 全市场同批报价", "market_count": len(universe),
                   "market_valid": len(quotes), "mapped_count": sum(map(len, groups.values())),
                   "impact_market": _impact_market_metrics(slot, universe, ticks)}, reason)


def concept_sample(slot: datetime, pool: tuple[ConceptSector, ...], quotes: dict[str, dict],
                   totals: dict[str, int], benchmark: dict[str, Any] | None) -> dict[str, Any]:
    """概念指数按昨收计算，三类涨跌家数之和须与该代码的完整成分目录数量一致。"""
    boards = {}
    eligible = set()
    for board in pool:
        key = f"concept-{board.code}"
        raw = quotes.get(board.code, {})
        price, close, amount, stamp = (_number(raw.get(field)) for field in ("f2", "f18", "f6", "f124"))
        as_of = datetime.fromtimestamp(stamp, BEIJING) if stamp is not None and 0 < stamp <= slot.timestamp() else None
        valid = raw.get("f14") == board.name and fresh(as_of, slot) and price is not None and close is not None and min(price, close) > 0
        change = (price / close - 1) * 100 if valid else None
        counts = [raw.get(field) for field in ("f104", "f105", "f106")]
        total = totals.get(board.code)
        breadth_ok = valid and total and all(type(value) is int and value >= 0 for value in counts) and sum(counts) == total
        boards[key] = {"board_id": key, "name": board.name, "rank": None, "return_pct": change,
                       "excess_pp": change - benchmark["return_pct"] if change is not None and benchmark else None,
                       "amount": amount if valid and amount is not None and amount >= 0 else None,
                       "candidate_count": total, "valid_count": total if breadth_ok else None,
                       "up_count": counts[0] if breadth_ok else None, "down_count": counts[1] if breadth_ok else None,
                       "flat_count": counts[2] if breadth_ok else None, "breadth_pct": counts[0] * 100 / total if breadth_ok else None,
                       "breadth_reason": None if breadth_ok else "成分总数与同刻涨跌家数尚未核齐",
                       "as_of": as_of.isoformat() if valid else None}
        if valid and benchmark:
            eligible.add(key)
    if len(eligible) * 10 < len(pool) * 9:
        eligible.clear()
    reason = "缺少同刻沪深 300 报价" if not benchmark else "重点概念报价缺失或未达到 90% 排名覆盖"
    return _sample(boards, eligible, benchmark, {"source": "东方财富概念指数快照"}, reason)


def _read_slots(day: date, group: str, cutoff: datetime) -> dict[str, Any]:
    rows = _archive_read("SELECT slot,published_at,payload_json FROM sector_rotation_intraday "
                         "WHERE trade_date=%s AND board_group=%s AND published_at<=%s ORDER BY slot",
                         (day, group, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
    records = {row["slot"]: {**json.loads(row["payload_json"]), "published_at": _stamp(row["published_at"])} for row in rows}
    if records and group == "industry":
        versions = _archive_read(
            "SELECT slot,original_at,published_at,payload_json,input_sha256,rule_version "
            "FROM sector_rotation_intraday_revision WHERE trade_date=%s AND board_group=%s AND published_at<=%s "
            "ORDER BY published_at,input_sha256,rule_version", (day, group, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
        originals = {row["slot"]: row["published_at"] for row in rows}
        for version in versions:
            key = version["slot"]
            if originals.get(key) == version["original_at"]:
                records[key] = {**json.loads(version["payload_json"]), "original_at": _stamp(version["original_at"]),
                                "published_at": _stamp(version["published_at"]), "input_sha256": version["input_sha256"],
                                "rule_version": version["rule_version"]}
    return records


def _due_slots(day: date, now: datetime) -> list[str]:
    return [key for key in SLOTS if day < now.date() or (day == now.date() and key <= now.strftime("%H:%M"))]


def read_intraday(day: date, group: str, slot: str, board: str, limit: int | None, *,
                  now: datetime, calendar: VerifiedTradingDays) -> dict[str, Any]:
    """只读到指定时点的观察。缺采和部分观测都保留原时刻与实际覆盖。"""
    if slot and slot not in SLOTS:
        raise ValueError("盘中观察点须为 09:35–11:30 或 13:05–15:00 的五分钟时点")
    due = _due_slots(day, now)
    key = slot or (due[-1] if due else "")
    result: dict[str, Any] = {"trade_date": str(day), "mode": "intraday", "group": group, "slot": key or None,
                              "window": None, "version": None, "as_of": None, "published_at": None, "benchmark": None,
                              "coverage": {}, "rows": [], "slots": [], "trajectory": [], "previous_valid_slot": None,
                              "status": "unavailable", "reason_code": "slot_missing", "reason": "该观察点没有采样归档"}
    if calendar.source != VERIFIED_SOURCE or not calendar.days or not calendar.days[0] <= day <= calendar.days[-1]:
        return {**result, "reason_code": "calendar_unverified", "reason": "交易日历未覆盖所选日期"}
    if day not in calendar.days:
        return {**result, "reason_code": "not_trading_day", "reason": "所选日期休市"}
    if day < now.date() - timedelta(days=29):
        return {**result, "reason_code": "outside_retention", "reason": "所选日期超出近 30 个自然日的盘中保留范围"}
    records = _read_slots(day, group, now)
    result["slots"] = [{"slot": point, "status": records[point]["status"] if point in records else "missing"}
                       for point in due]
    visible = {point: record for point, record in records.items() if point in due and point <= key}
    observed = [point for point, record in visible.items() if point < key and record["status"] != "unavailable"
                and (not board or (record["boards"].get(board) or {}).get("return_pct") is not None)]
    result["previous_valid_slot"] = max(observed, default=None)
    if board:
        result["trajectory"] = [{"slot": point, "return_pct": row["return_pct"], "rank": row["rank"],
                                 "excess_pp": row["excess_pp"], "as_of": row.get("as_of")}
                                for point, record in visible.items() if (row := record["boards"].get(board)) and row["return_pct"] is not None]
    if not key or key not in due:
        return {**result, "reason_code": "slot_pending", "reason": "所选观察时点尚未到达"}
    if key not in visible:
        return result
    record = visible[key]
    boards = record["boards"]
    result.update({k: record.get(k) for k in ("status", "reason", "benchmark", "coverage", "published_at")})
    result.update(reason_code=None if record["status"] == "ready" else "slot_coverage",
                  as_of=datetime.combine(day, time.fromisoformat(key), BEIJING).isoformat())
    if board and board not in boards:
        return {**result, "status": "unavailable", "reason_code": "board_missing", "reason": "该观察点没有此板块的记录"}
    previous = {} if key in ("09:35", "13:05") else visible.get(SLOTS[SLOTS.index(key) - 1], {}).get("boards", {})
    def ranked_samples(entries: dict[str, Any]) -> dict[str, str | None]:
        return {ident: item.get("sample_key") for ident, item in entries.items() if item["rank"] is not None}
    comparable = bool(previous) and ranked_samples(boards) == ranked_samples(previous)
    selected = [boards[board]] if board else sorted(boards.values(), key=lambda row: (
        row["rank"] is None, row["rank"] or 0, row["return_pct"] is None, -(row["return_pct"] or 0), row["board_id"]))[:limit]
    for row in selected:
        ident = row["board_id"]
        link = "/sector-rotation?" + urlencode({"mode": "intraday", "date": str(day), "group": group, "slot": key, "board_id": ident})
        result["rows"].append({**{k: v for k, v in row.items() if k != "sample_key"},
                               "rank_change": previous[ident]["rank"] - row["rank"] if comparable and row["rank"] is not None else None,
                               "evidence_link": link})
    if board and boards[board]["return_pct"] is None:
        result.update(status="unavailable", reason_code="board_quote_missing", reason="该板块缺少可核验的同刻报价")
    return result


def intraday_calendar(month: date | None, group: str, *, now: datetime) -> dict[str, Any]:
    """月历只聚合已发布的采样状态，不触发采行情。"""
    first = (month or now.date()).replace(day=1)
    end = first.replace(day=monthrange(first.year, first.month)[1])
    try:
        sessions = get_calendar().verified_days().days
    except ValueError:
        sessions = ()
    records = {row["trade_date"]: row for row in _archive_read(
        "SELECT trade_date,COUNT(*) AS captured,SUM(status!='unavailable') AS observed,SUM(status='ready') AS complete "
        "FROM sector_rotation_intraday "
        "WHERE board_group=%s AND trade_date BETWEEN %s AND %s AND published_at<=%s GROUP BY trade_date",
        (group, first, end, now.replace(tzinfo=None)))}
    days = []
    for number in range(1, end.day + 1):
        day = first.replace(day=number)
        entered = day in sessions
        expected = len(_due_slots(day, now)) if entered else 0
        row = records.get(day, {})
        count = int(row.get("observed", 0))
        if not sessions or not sessions[0] <= day <= sessions[-1]:
            status, reason = "blocked", "缺少可信交易日历"
        elif not entered or not expected:
            status, reason = ("pending", "等待采样时段") if entered else ("non_trading", "休市")
        elif day < now.date() - timedelta(days=29):
            status, reason = "blocked", "超出近 30 个自然日的保留范围"
        else:
            status = "ready" if int(row.get("complete", 0)) == expected else "partial" if count else "missing"
            reason = f"已到 {expected} 个观察点，留有可核验行情 {count} 个"
        days.append({"date": str(day), "status": status, "reason": reason, "expected_slots": expected,
                     "captured_slots": int(row.get("captured", 0)), "observed_slots": count,
                     "complete_slots": int(row.get("complete", 0)), "can_backfill": False})
    return {"month": str(first)[:7], "today": str(now.date()), "group": group, "metric": "intraday", "days": days}


def save_slot(day: date, slot: str, group: str, sample: dict[str, Any], published: datetime) -> None:
    """首次采样冻结，重复调度不能替换已有观察。"""
    execute_write("INSERT INTO sector_rotation_intraday (trade_date,slot,board_group,published_at,status,payload_json) "
                  "VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE slot=sector_rotation_intraday.slot",
                  (day, slot, group, published.astimezone(BEIJING).replace(tzinfo=None), sample["status"], _json(sample)))


def review_observations(day: date, cutoff: datetime, items: list[dict[str, Any]]) -> tuple[str, str | None]:
    """按晨报原板块累计已发布的盘中观察，冻结首末时点及最新可核验证据。"""
    expected = len(_due_slots(day, cutoff.astimezone(BEIJING)))
    counts = []
    for group in dict.fromkeys(item["group"] for item in items):
        records = _read_slots(day, group, cutoff)
        for item in (entry for entry in items if entry["group"] == group):
            ident = item["board_id"]
            points = [(key, row) for key, record in records.items() if
                      (row := record["boards"].get(ident)) and row["return_pct"] is not None]
            counts.append(len(points))
            item["intraday"] = {"observed": len(points), "expected": expected}
            if points:
                key, row = points[-1]
                item["intraday"].update(first_slot=points[0][0], last_slot=key, source_at=row["as_of"],
                                        return_pct=row["return_pct"], excess_pp=row["excess_pp"], rank=row["rank"])
                item["intraday_link"] = "/sector-rotation?" + urlencode(
                    {"mode": "intraday", "date": str(day), "group": group, "slot": key, "board_id": ident})
    if counts and expected and min(counts) == expected:
        return "ready", None
    if any(counts):
        return "partial", "部分观察点有可核验行情，逐板块列出实际覆盖"
    return "unavailable", "该日晨报观察暂无可核验的盘中轮动记录"
