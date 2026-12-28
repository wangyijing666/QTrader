"""Spec 117 重点概念池的东方财富指数日线、日终排名和取证。"""

from __future__ import annotations

import logging
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cache
from hashlib import sha256
from json import dumps
from typing import Any

from client.services.market_concepts import ConceptSector, fetch_concept_history, read_concept_close_members
from client.services.market_read_budget import MarketReadError
from client.services.report_analysis import BENCHMARK, INDEX_SOURCE, Bar
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.report_market_data import load_index_bars
from client.services.sector_rotation_analysis import (
    HISTORY_COUNT, RANK_WINDOW, REASONS, RULE_VERSION, WINDOWS, rotation_market_sessions,
)
from client.services.sector_rotation_pool import pools_for_days
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

logger = logging.getLogger(__name__)
CONCEPT_SOURCE = "东方财富板块指数 · DeepSeek 官方 Fetch"
CONCEPT_REASONS = {
    **REASONS,
    "concept_prices_missing": "部分重点概念缺少同窗收盘价，已保留可核实的行情",
    "concept_partial_coverage": "部分概念行情或基准窗口未齐，已保留可核实的数据",
    "concept_source_unavailable": "未取得该日期的概念指数收盘日线",
    "concept_members_unverified": "没有完整的当日收盘成分证据，广度和集中度待核验",
    "concept_window_members_unverified": "缺少同窗成分日线，区间广度待核验",
}


@dataclass(frozen=True)
class ConceptHistory:
    """同一稳定代码返回的收盘价、成交额及读取缺口。"""

    closes: dict[date, Decimal]
    amounts: dict[date, Decimal]
    source_reason: str | None


@dataclass(frozen=True)
class ConceptRotationSources:
    """单次后台批次共享的行情窗口，逐日计算不再访问外部源。"""

    days: tuple[date, ...]
    pool: tuple[ConceptSector, ...]
    histories: dict[str, ConceptHistory]
    benchmark: dict[date, Bar]
    benchmark_reason: str | None
    close_members: dict[str, dict[str, Any]]
    pool_history: Mapping[date, tuple[ConceptSector, ...]] | None = None


def _complete_members(candidate: dict[str, Any], day: date) -> dict[str, Any]:
    """只接受目标日、数量相符且可回读全部成员的归档快照。"""
    count = candidate.get("member_count")
    members = candidate.get("close_members")
    if (candidate.get("member_quote_date") == str(day) and type(count) is int and count > 0
            and isinstance(members, list) and len(members) == candidate.get("dated_member_count") == count):
        return candidate
    return {}


def prepare_concept_rotation(start: date, end: date, calendar: VerifiedTradingDays, *, now: datetime,
                             pool: tuple[ConceptSector, ...] | None = None,
                             windows: tuple[int, ...] = WINDOWS) -> ConceptRotationSources:
    """一次读取批次起止日和所需前置窗口。每个已核验代码发起一项历史日线请求。"""
    if now.tzinfo is None:
        raise ValueError("概念轮动取证时间需要带时区")
    local = now.astimezone(BEIJING)
    closed = local.date() - timedelta(days=int(local.time() < POSTCLOSE_START))
    if (not calendar.days or calendar.source != VERIFIED_SOURCE
            or not calendar.days[0] <= start <= end <= min(closed, calendar.days[-1])):
        raise ValueError("概念日终日期不在可信交易日历的已收盘范围内")
    first, last = bisect_left(calendar.days, start), bisect_right(calendar.days, end)
    days = calendar.days[max(0, first + 1 - rotation_market_sessions(windows)):last]
    history = pools_for_days(days) if pool is None else None
    if history is not None:
        pool = tuple({board.code: board for members in history.values() for board in members}.values())
    if not pool or len({board.code for board in pool}) != len(pool) or first >= last:
        raise ValueError("概念池需要非空且代码唯一，查询范围需包含已收盘的交易日")
    allowed = frozenset(days)

    def fetch(board: ConceptSector) -> tuple[str, ConceptHistory, dict[str, Any]]:
        for attempt in range(2):
            result = fetch_concept_history(code=board.code, board_name=board.name, start_date=str(days[0]),
                                           end_date=str(days[-1]), count=len(days), now=local)
            if result.get("reason_code") not in {"source_timeout", "source_unavailable"}:
                break
        closes, amounts = {}, {}
        for row in result.get("data", {}).get("daily", []):
            day = date.fromisoformat(row["date"])
            if day in allowed:
                closes[day], amounts[day] = Decimal(str(row["close"])), Decimal(str(row["amount"]))
        members: dict[str, Any] = {}
        if 1 in windows and days[-1] == local.date() and days[-1] in closes:
            try:
                members = read_concept_close_members(board, local.date(), now=local)
            except MarketReadError as exc:
                members = {"source_reason": exc.reason}
        return board.code, ConceptHistory(closes, amounts, result.get("reason_code")), members

    with ThreadPoolExecutor(max_workers=min(3, len(pool)), thread_name_prefix="concept-daily") as workers:
        read = list(workers.map(fetch, pool))
    benchmark_reason = None
    try:
        benchmark = load_index_bars(days, known_by=local)
    except Exception as exc:
        logger.warning("概念轮动读取通达信沪深 300 失败：%s", exc)
        benchmark, benchmark_reason = {}, "benchmark_unavailable"
    return ConceptRotationSources(days, pool, {code: history for code, history, _ in read}, benchmark,
                                  benchmark_reason, {code: members for code, _, members in read if members}, history)


def build_concept_rotation(day: date, calendar: VerifiedTradingDays, *, now: datetime,
                           pool: tuple[ConceptSector, ...] | None = None,
                           sources: ConceptRotationSources | None = None,
                           pool_history: Mapping[date, tuple[ConceptSector, ...]] | None = None,
                           frozen_members: Mapping[str, dict[str, Any]] | None = None,
                           windows: tuple[int, ...] = WINDOWS,
                           ) -> tuple[dict[str, Any], dict[str, Any], str]:
    """按概念指数收盘点计算独立的轮动排行，成分缺口不降低价格排行的覆盖。"""
    if now.tzinfo is None or calendar.source != VERIFIED_SOURCE:
        raise ValueError("概念日终需要可信交易日历和带时区的取证时间")
    all_days = calendar.through(day)
    days = all_days[-rotation_market_sessions(windows):]
    if sources is None:
        sources = prepare_concept_rotation(day, day, calendar, now=now, pool=pool, windows=windows)
    if pool_history is None:
        pool_history = sources.pool_history
    if pool is None:
        pool = pool_history[day] if pool_history is not None else sources.pool
    if day not in sources.days or not set(pool) <= set(sources.pool) or not pool:
        raise ValueError("批次行情未覆盖所选交易日或当日概念池")
    timeline = days[-HISTORY_COUNT:]
    boards = {f"concept-{board.code}": board for board in pool}
    benchmark = {d: bar.close for d, bar in sources.benchmark.items() if bar.close is not None}

    def dates_for(end: date, window: int) -> tuple[date, ...]:
        index = days.index(end)
        return days[max(0, index - window):index + 1]

    def change(closes: Mapping[date, Decimal], selected: tuple[date, ...], window: int) -> Decimal | None:
        if len(selected) != window + 1 or any(d not in closes for d in selected):
            return None
        return (closes[selected[-1]] / closes[selected[0]] - 1) * 100

    def number(value: Decimal | None) -> float | None:
        return float(value) if value is not None else None

    @cache
    def samples(code: str, end: date, window: int) -> tuple[Decimal | None, Decimal | None, str | None]:
        selected = dates_for(end, window)
        returns = change(sources.histories[code].closes, selected, window)
        reference = change(benchmark, selected, window)
        if len(selected) != window + 1:
            return None, None, "calendar_unverified"
        if returns is None:
            return None, None, "missing_dates"
        if reference is None:
            return returns, None, "benchmark_unavailable"
        return returns, returns - reference, None

    @cache
    def ranks_for(end: date, window: int) -> dict[str, int]:
        expected = pool if end == day or pool_history is None else pool_history.get(end, ())
        if not set(expected) <= set(sources.pool):
            return {}
        ranked = [(f"concept-{board.code}", value) for board in expected
                  if (value := samples(board.code, end, window)[1]) is not None]
        selected = sorted(ranked, key=lambda item: (-item[1], item[0]))
        ranks: dict[str, int] = {}
        previous: Decimal | None = None
        rank = 0
        for position, (board_id, value) in enumerate(selected, 1):
            if value != previous:
                rank, previous = position, value
            ranks[board_id] = rank
        return ranks

    board_payload: dict[str, Any] = {}
    board_evidence: dict[str, Any] = {}
    for board_id, board in sorted(boards.items()):
        history = sources.histories[board.code]
        captured = sources.close_members.get(board.code, {})
        snapshot = _complete_members(captured, day) or _complete_members((frozen_members or {}).get(board.code, {}), day)
        members_result = snapshot or (captured if day == now.astimezone(BEIJING).date() and day == sources.days[-1] else {})
        members = snapshot.get("close_members", [])
        up = sum(row["change_pct"] > 0 for row in members)
        down = sum(row["change_pct"] < 0 for row in members)
        amounts = sorted((row["amount"] for row in members if row["amount"] is not None), reverse=True)
        total = sum(amounts)
        concentration = sum(amounts[:3]) * 100 / total if members and len(amounts) == len(members) and total > 0 else None
        metrics, window_evidence = {}, {}
        for window in windows:
            selected = dates_for(day, window)
            value, excess, reason = samples(board.code, day, window)
            valid = bool(members and window == 1)
            breadth_reason = None if valid else "concept_window_members_unverified" if members else "concept_members_unverified"
            metrics[str(window)] = {
                "rank": ranks_for(day, window).get(board_id), "return_pct": number(value), "excess_pp": number(excess),
                "breadth_pct": up * 100 / len(members) if valid else None,
                "valid_count": len(members) if valid else None, "candidate_count": members_result.get("member_count") if window == 1 else None,
                "up_count": up if valid else None, "down_count": down if valid else None,
                "flat_count": len(members) - up - down if valid else None,
                "reason_code": reason, "reason": CONCEPT_REASONS.get(reason or ""),
                "breadth_reason_code": breadth_reason, "breadth_reason": CONCEPT_REASONS.get(breadth_reason or ""),
                "valid_bar_count": sum(d in history.closes for d in selected), "candidate_bar_count": window + 1,
            }
            window_evidence[str(window)] = {
                "dates": [str(d) for d in selected], "missing_dates": [str(d) for d in selected if d not in history.closes],
                "index_closes": {str(d): str(history.closes[d]) for d in selected if d in history.closes},
                "benchmark_closes": {str(d): str(benchmark[d]) for d in selected if d in benchmark},
                "benchmark_return_pct": number(change(benchmark, selected, window)),
                "members": [{**row, "return_pct": row["change_pct"], "contribution_pp": None} for row in members] if valid else [],
                "valid_members": [row["code"] for row in members] if valid else [],
                "candidate_members": [row["code"] for row in members] if valid else [],
            }
        rank_history: list[dict[str, Any]] = []
        for index, end in enumerate(timeline):
            current = ranks_for(end, RANK_WINDOW)
            previous = ranks_for(timeline[index - 1], RANK_WINDOW) if index else {}
            rank = current.get(board_id)
            comparable = rank is not None and current.keys() == previous.keys()
            rank_history.append({"trade_date": str(end), "rank": rank, "ranked_count": len(current),
                                 "excess_pp": number(samples(board.code, end, RANK_WINDOW)[1]), "comparable": comparable,
                                 "rank_change": previous[board_id] - rank if comparable and rank is not None else None,
                                 "reason_code": None if comparable else "ranking_pool_changed"})
        rolling = [samples(board.code, end, RANK_WINDOW)[1] for end in timeline[-3:]]
        latest = samples(board.code, day, 1)[1]
        state, label = "unverified", "不可比／待核验"
        if len(rolling) >= 2 and latest is not None and rolling[-2] is not None and rolling[-1] is not None:
            before, after = rolling[-2], rolling[-1]
            if before <= 0 < after and latest > 0:
                state, label = "strengthening", "转强／接棒候选"
            elif before > 0 >= after or (rolling[0] is not None and rolling[0] > before > after and latest < 0):
                state, label = "cooling", "开始降温"
            elif before > 0 and after > 0 and latest > 0:
                state, label = "continuing", "强势延续"
            elif before * latest < 0:
                state, label = "opposite", "单日反向"
            elif after == 0:
                state, label = "neutral", "暂无明确切换"
            else:
                state, label = ("strong", "当前偏强") if after > 0 else ("weak", "当前偏弱")
        amount_days = dates_for(day, 5)
        amount = history.amounts.get(day)
        baseline = sum((history.amounts[d] for d in amount_days[:-1] if d in history.amounts), Decimal(0))
        amount_change = ((amount * 5 / baseline - 1) * 100 if amount is not None and len(amount_days) == 6
                         and baseline > 0 and all(d in history.amounts for d in amount_days[:-1]) else None)
        previous_rank, current_rank = (row["rank"] for row in rank_history[-2:]) if len(rank_history) > 1 else (None, None)
        top_quartile = (len(ranks_for(day, RANK_WINDOW)) + 3) // 4
        rank_jump = (state == "strengthening" and rank_history[-1]["comparable"] and current_rank is not None
                     and previous_rank is not None and current_rank <= top_quartile < previous_rank)
        board_payload[board_id] = {
            "board_id": board_id, "code": board.code, "name": board.name, "group": "concept", "windows": metrics,
            "amount": number(amount), "amount_vs_avg5_pct": number(amount_change),
            "amount_share_pct": None, "amount_share_change_pp": None, "concentration_pct": concentration,
            "amount_reason_code": "amount_coverage" if amount_change is None else None,
            "mapped_count": members_result.get("member_count"), "state": state, "state_label": label,
            "rank_jump": rank_jump, "rank_history": rank_history, "rank_history_window": RANK_WINDOW,
            "dispersion": {"state": "unverified", "reason_code": "concept_window_members_unverified"},
        }
        board_evidence[board_id] = {
            "source": CONCEPT_SOURCE, "source_reason": history.source_reason, "board_code": board.code,
            "mapped_members": [row["code"] for row in members], "windows": window_evidence, "rank_history": rank_history,
            "turnover": {"day_amounts": {str(d): number(history.amounts.get(d)) for d in amount_days}},
            "members_reason": members_result.get("source_reason") or members_result.get("member_gap"),
        }
        if snapshot:
            board_evidence[board_id]["member_snapshot"] = {
                key: snapshot[key] for key in ("member_quote_date", "member_count", "dated_member_count", "close_members")
            }

    ranked_counts: dict[str, int] = {}
    window_status: dict[str, Any] = {}
    fetched_days = frozenset(sources.days)
    earliest_close = {board.code: min(sources.histories[board.code].closes, default=None) for board in pool}
    concept_names = {board.code: board.name for board in pool}
    source_failures = sorted(f"{board.code}:{result.source_reason}" for board in pool
                             if (result := sources.histories[board.code]).source_reason)
    for window in windows:
        key = str(window)
        ranked_counts[key] = count = len(ranks_for(day, window))
        has_returns = any(item["windows"][key]["return_pct"] is not None for item in board_payload.values())
        selected = dates_for(day, window)
        reason = (None if count == len(boards) else "calendar_unverified" if len(selected) != window + 1 else
                  "concept_source_unavailable" if not has_returns else "benchmark_unavailable" if change(benchmark, selected, window) is None
                  else "concept_prices_missing")
        missing_by_code: dict[str, list[str]] = {}
        leading_history: dict[str, str] = {}
        benchmark_missing = {d for d in selected if d not in benchmark}
        all_missing = set(benchmark_missing)
        retryable = bool(benchmark_missing or sources.benchmark_reason)
        for board in pool:
            history = sources.histories[board.code]
            gaps = {d for d in selected if d not in history.closes}
            if not gaps:
                continue
            missing_by_code[board.code] = sorted(map(str, gaps))
            all_missing.update(gaps)
            initial = earliest_close[board.code]
            if initial is not None and history.source_reason is None:
                # 只记录本次范围内数据源返回的首日，不推断板块指数成立日。
                older = {d for d in gaps if d in fetched_days and d < initial}
                if older:
                    leading_history[board.code] = str(initial)
                    gaps -= older
            if gaps and history.source_reason != "sector_no_quotes":
                retryable = True
        reason_counts = Counter(code for board in board_payload.values() if (code := board["windows"][key]["reason_code"]))
        diagnostics = {
            "retryable": len(selected) == window + 1 and retryable, "missing_dates": sorted(map(str, all_missing)),
            "missing_benchmark_dates": sorted(map(str, benchmark_missing)), "missing_concept_dates": missing_by_code,
            "concept_names": concept_names, "source_history_start": leading_history,
            "reason_counts": dict(reason_counts), "source_failures": source_failures,
        }
        window_status[key] = {"status": "ready" if reason is None else "partial" if has_returns else "unavailable",
                              "reason_code": reason, "reason": CONCEPT_REASONS.get(reason or ""), "diagnostics": diagnostics}
    status = ("ready" if all(item["status"] == "ready" for item in window_status.values()) else
              "partial" if any(item["status"] != "unavailable" for item in window_status.values()) else "unavailable")
    reasons = {item["reason_code"] for item in window_status.values() if item["reason_code"]}
    reason = next(iter(reasons)) if len(reasons) == 1 else "concept_partial_coverage" if reasons else None
    missing_dates = {d for board in pool for d in days if d not in sources.histories[board.code].closes or d not in benchmark}
    failed = set(source_failures)
    if sources.benchmark_reason:
        failed.add(sources.benchmark_reason)
    payload = {
        "trade_date": str(day), "status": status, "reason_code": reason, "reason": CONCEPT_REASONS.get(reason or ""),
        "benchmark": {"code": BENCHMARK, "name": "沪深 300", "source": INDEX_SOURCE,
                      "windows": {str(w): number(change(benchmark, dates_for(day, w), w)) for w in windows}},
        "calendar_source": calendar.source, "rule_version": RULE_VERSION, "window_status": window_status,
        "rank_pool": {str(d): list(ranks_for(d, RANK_WINDOW)) for d in timeline},
        "coverage": {"source": CONCEPT_SOURCE, "classification_mode": "concept_pool", "scope": "重点概念池",
                     "market_ready": bool(ranks_for(day, RANK_WINDOW)), "ranked_count": len(ranks_for(day, RANK_WINDOW)),
                     "board_count": len(boards),
                     "window_counts": ranked_counts, "pool_codes": sorted(board.code for board in pool),
                     "missing_dates": [str(d) for d in sorted(missing_dates)], "failed_sources": sorted(failed),
                     "member_snapshot_count": sum(bool(spec["mapped_members"]) for spec in board_evidence.values())},
        "boards": board_payload,
    }
    fingerprint = sha256(dumps((payload, board_evidence), ensure_ascii=False, sort_keys=True,
                               allow_nan=False).encode("utf-8")).hexdigest()
    return payload, board_evidence, fingerprint
