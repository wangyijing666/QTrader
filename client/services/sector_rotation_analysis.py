"""Spec 117 行业日终轮动的纯计算和证据组装。"""
import hashlib
import json
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from typing import Any

from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.report_analysis import AnalysisInput, BENCHMARK, INDEX_SOURCE, MIN_PEERS, PriceProof, positive, security_kind
from client.services.report_dates import session_coverage
from client.services.sector_rotation_trade_status import TradeState

RULE_VERSION = "117.2"
INDUSTRY_REPAIR_RULE_VERSION = "117.3"
WINDOWS = (1, 3, 5, 10, 20)
RANK_WINDOW = 5
HISTORY_COUNT = 5
MIN_COVERAGE = Decimal(str(COVERAGE_MIN_RATIO))
REASONS = {
    "market_coverage": "通达信日线覆盖未通过 95% 校验",
    "calendar_unverified": "交易日历未覆盖所需收盘日期",
    "benchmark_unavailable": "缺少同窗沪深 300 通达信日线",
    "source_failed": "行业或日线证据源暂不可用",
    "no_ranked_boards": "该窗口暂无达到正式排行条件的行业",
    "partial_coverage": "部分行业、行情窗口或成交指标证据未齐",
    "insufficient_sample": "窗口有效成分不足 5 只",
    "low_coverage": "窗口有效成分低于行情候选的 95%",
    "missing_market_candidate": "该股在整个区间没有有效交易行情",
    "confirmed_suspension": "已有停牌证据，窗口首尾缺少必要成交价",
    "confirmed_delisted": "已摘牌，排除在所选交易日参评范围外",
    "missing_dates": "区间收盘点不完整",
    "price_unverified": "缺少覆盖整个区间且与入库价格一致的同批前复权凭据",
    "sample_changed": "比较使用的有效成分集合不同",
    "ranking_pool_changed": "参评行业或有效成分集合不同",
    "comparison_unavailable": "所比较窗口缺少正式取证结果",
    "amount_coverage": "成交额覆盖不足，无法核对比例",
}


def _number(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _ratio(numerator: int, denominator: int) -> bool:
    return bool(denominator) and numerator >= denominator * MIN_COVERAGE


def _board_id(name: str) -> str:
    return "industry-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class Sample:
    """固定行业与窗口内可参评的证券收益和缺口。"""

    dates: tuple[date, ...]
    candidates: tuple[str, ...]
    returns: dict[str, Decimal]
    missing: dict[str, str]
    average: Decimal | None
    excess: Decimal | None
    reason_code: str | None
    eligible_count: int

    @property
    def up(self) -> int:
        return sum(value > 0 for value in self.returns.values())

    @property
    def breadth(self) -> Decimal | None:
        return Decimal(self.up * 100) / len(self.returns) if self.returns else None


def rotation_market_sessions(windows: tuple[int, ...]) -> int:
    """所选收益和滚动五日排名轨迹共用的最小取证根数。"""
    if not windows or any(window not in WINDOWS for window in windows):
        raise ValueError("轮动计算至少需要一个受支持的收益窗口")
    return max(max(windows) + 1, RANK_WINDOW + HISTORY_COUNT)


def _fingerprint_value(value: Any) -> Any:
    """相同取证内容的再次读取时间不产生新修订。"""
    if isinstance(value, dict):
        return {key: _fingerprint_value(item) for key, item in value.items() if key != "proof_read_at"}
    if isinstance(value, list):
        return [_fingerprint_value(item) for item in value]
    return value


def rotation_fingerprint(payload: dict[str, Any], evidence: dict[str, Any]) -> str:
    """一致地标识收益归档所用的行情、交易状态及覆盖结果。"""
    stable = _fingerprint_value(evidence) if payload.get("rule_version") == INDUSTRY_REPAIR_RULE_VERSION else evidence
    digest = hashlib.sha256()
    for item in (payload, stable):
        digest.update(json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8"))
    return digest.hexdigest()


def build_sector_rotation(inputs: AnalysisInput, calendar_source: str, *, windows: tuple[int, ...] = WINDOWS,
                          trade_states: dict[str, dict[date, TradeState]] | None = None,
                          price_sources: dict[str, dict[date, str]] | None = None,
                          ) -> tuple[dict[str, Any], dict[str, Any], str]:
    """计算同一截止日的各收益窗口、近五日排行、行情与证据的输入指纹。"""
    day = inputs.days[-1]
    timeline = inputs.days[-HISTORY_COUNT:]
    market_days = inputs.days[-rotation_market_sessions(windows):]
    stocks = {code: bars for code, bars in inputs.stocks.items() if security_kind(code) == "a_share"}
    groups: defaultdict[str, list[str]] = defaultdict(list)
    for code, name in sorted(inputs.industry.items()):
        name = unicodedata.normalize("NFC", name.strip())
        if name and security_kind(code) == "a_share":
            groups[name].append(code)
    group_by_id = {_board_id(name): (name, tuple(codes)) for name, codes in groups.items()}
    daily_coverage = {d: session_coverage(inputs.days, d, inputs.counts) for d in market_days}
    traded = {d: {code for code, bars in stocks.items() if d in bars and bars[d].traded} for d in market_days}
    states = trade_states or {}
    origins = price_sources or {}
    version = RULE_VERSION if trade_states is None else INDUSTRY_REPAIR_RULE_VERSION

    def trade_state(code: str, at: date) -> TradeState | None:
        """已有实际成交的日期以行情为证。"""
        return states.get(code, {}).get(at) if code not in traded.get(at, ()) else None

    def endpoint_issue(code: str, dates: tuple[date, ...]) -> str | None:
        """有证据的端点无成交属于参评限制。"""
        for at in (dates[-1], dates[0]):
            if state := trade_state(code, at):
                return "confirmed_delisted" if state.kind == "delisted" else "confirmed_suspension"
        return None

    @cache
    def proof_for(code: str, dates: tuple[date, ...]) -> PriceProof | None:
        required = tuple(d for d in dates if not ((state := trade_state(code, d)) and state.kind == "suspended"))
        return inputs.matching_proof(code, required)

    @cache
    def dates_for(end: date, window: int) -> tuple[date, ...]:
        pos = inputs.days.index(end)
        return inputs.days[max(0, pos - window):pos + 1]

    @cache
    def benchmark_for(dates: tuple[date, ...], window: int) -> Decimal | None:
        if "index" in inputs.failures or len(dates) != window + 1:
            return None
        if any(d not in inputs.index or not inputs.index[d].traded for d in dates):
            return None
        first, last = (inputs.index[d].close for d in (dates[0], dates[-1]))
        assert first is not None and last is not None
        return (last / first - 1) * 100

    @cache
    def window_reason(end: date, window: int) -> str | None:
        dates = dates_for(end, window)
        if inputs.failures & {"stocks", "counts", "proofs", "industry", "index"}:
            return "source_failed"
        if len(dates) != window + 1:
            return "calendar_unverified"
        if any(not daily_coverage[d].ready for d in dates):
            return "market_coverage"
        if benchmark_for(dates, window) is None:
            return "benchmark_unavailable"
        return None

    @cache
    def sample_for(board_id: str, end: date, window: int) -> Sample:
        dates = dates_for(end, window)
        _, members = group_by_id[board_id]
        excluded = {code: why for code in members if (why := endpoint_issue(code, dates))}
        candidates = tuple(code for code in members if code not in excluded and any(code in traded[d] for d in dates))
        missing = {**dict.fromkeys(set(members) - set(candidates), "missing_market_candidate"), **excluded}
        returns: dict[str, Decimal] = {}
        for code in candidates:
            if len(dates) != window + 1 or any(code not in traded[d] and not trade_state(code, d) for d in dates):
                missing[code] = "missing_dates"
                continue
            if proof_for(code, dates) is None:
                missing[code] = "price_unverified"
                continue
            first, last = (stocks[code][d].close for d in (dates[0], dates[-1]))
            assert first is not None and last is not None
            returns[code] = (last / first - 1) * 100
        average = sum(returns.values(), Decimal(0)) / len(returns) if len(returns) >= MIN_PEERS else None
        benchmark = benchmark_for(dates, window)
        excess = average - benchmark if average is not None and benchmark is not None else None
        reason = window_reason(end, window)
        if reason is None:
            if average is None:
                reason = "insufficient_sample"
            elif not _ratio(len(returns), len(candidates)):
                reason = "low_coverage"
        return Sample(dates, candidates, returns, missing, average, excess, reason, len(members) - len(excluded))

    @cache
    def ranks_for(end: date, window: int) -> dict[str, int]:
        eligible = [(board_id, sample_for(board_id, end, window).excess) for board_id in group_by_id
                    if sample_for(board_id, end, window).reason_code is None]
        ordered = sorted(((board_id, val) for board_id, val in eligible if val is not None),
                         key=lambda item: (-item[1], item[0]))
        ranks: dict[str, int] = {}
        previous: Decimal | None = None
        rank = 0
        for position, (board_id, value) in enumerate(ordered, 1):
            if value != previous:
                rank = position
                previous = value
            ranks[board_id] = rank
        return ranks

    def compare(*samples: Sample) -> str | None:
        if any(s.reason_code is not None for s in samples):
            return "comparison_unavailable"
        codes = samples[0].returns.keys()
        if any(s.returns.keys() != codes for s in samples[1:]):
            return "sample_changed"
        dates = tuple(sorted({d for s in samples for d in s.dates}))
        if any(proof_for(code, dates) is None for code in sorted(codes)):
            return "price_unverified"
        return None

    @cache
    def rank_comparison(before: date, after: date) -> str | None:
        previous, current = ranks_for(before, RANK_WINDOW), ranks_for(after, RANK_WINDOW)
        if not previous or not current:
            return "comparison_unavailable"
        if previous.keys() != current.keys():
            return "ranking_pool_changed"
        for board_id in previous:
            gap = compare(sample_for(board_id, before, RANK_WINDOW), sample_for(board_id, after, RANK_WINDOW))
            if gap:
                return "ranking_pool_changed" if gap == "sample_changed" else gap
        return None

    def state_for(board_id: str) -> tuple[str, str, dict[str, Any]]:
        detail: dict[str, Any] = {"reason_code": "comparison_unavailable", "rank_jump": False}
        if len(timeline) < 2:
            return "unverified", "待核验", detail
        prev = timeline[-2]
        old, current, latest = (sample_for(board_id, d, w) for d, w in ((prev, 5), (day, 5), (day, 1)))
        reason = compare(old, current, latest)
        detail.update(reason_code=reason, previous_excess_pp=_number(old.excess),
                      rolling_excess_pp=_number(current.excess), daily_excess_pp=_number(latest.excess))
        if reason is not None:
            return "unverified", "不可比／待核验", detail
        a, b, c = old.excess, current.excess, latest.excess
        assert a is not None and b is not None and c is not None
        declining = False
        if len(timeline) >= 3:
            prior = sample_for(board_id, timeline[-3], 5)
            prior_reason = compare(prior, old, current, latest)
            detail.update(earlier_excess_pp=_number(prior.excess), two_day_reason_code=prior_reason)
            declining = prior_reason is None and prior.excess is not None and prior.excess > a > b and c < 0
        if a <= 0 < b and c > 0:
            gap = rank_comparison(prev, day)
            detail["rank_reason_code"] = gap
            if gap is None:
                current_ranks = ranks_for(day, 5)
                cutoff = (len(current_ranks) + 3) // 4
                detail["rank_jump"] = ranks_for(prev, 5)[board_id] > cutoff >= current_ranks[board_id]
            return "strengthening", "转强／接棒候选", detail
        if a > 0 and b <= 0 or declining:
            return "cooling", "开始降温", detail
        if a > 0 and b > 0 and c > 0:
            return "continuing", "强势延续", detail
        if a * c < 0:
            return "opposite", "单日反向", detail
        if b == 0:
            return "neutral", "暂无明确切换", detail
        return ("strong", "当前偏强", detail) if b > 0 else ("weak", "当前偏弱", detail)

    amount_days = inputs.days[-6:]
    amounts = {
        d: {code: Decimal(bar.amount) for code in traded[d]
            if positive((bar := stocks[code][d]).amount)}
        for d in amount_days
    }
    amount_totals = {d: sum(values.values(), Decimal(0)) for d, values in amounts.items()}
    amount_ready = {d: daily_coverage[d].ready and _ratio(len(values), len(traded[d]))
                    for d, values in amounts.items()}

    @cache
    def board_amount(board_id: str, end: date) -> tuple[dict[str, Decimal], int, Decimal | None, Decimal | None]:
        _, members = group_by_id[board_id]
        candidates = [code for code in members if code in traded[end]]
        values = {code: amounts[end][code] for code in candidates if code in amounts[end]}
        total = sum(values.values(), Decimal(0)) if values else None
        share = (total * 100 / amount_totals[end] if total is not None and amount_ready[end]
                 and _ratio(len(values), len(candidates)) else None)
        return values, len(candidates), total, share

    board_payload: dict[str, Any] = {}
    board_evidence: dict[str, Any] = {}
    stock_gaps: dict[int, set[date]] = {window: set() for window in windows}
    proof_gaps = Counter[int]()
    suspended: dict[int, set[tuple[str, date]]] = {window: set() for window in windows}
    delisted: dict[int, set[str]] = {window: set() for window in windows}
    rebuilt: dict[int, set[str]] = {window: set() for window in windows}
    backup: dict[int, set[tuple[str, date]]] = {window: set() for window in windows}
    for board_id, (name, members) in sorted(group_by_id.items()):
        state, state_label, comparison = state_for(board_id)
        own_amounts, amount_candidates, amount, share = board_amount(board_id, day)
        previous_shares = [value for d in amount_days[:-1] if (value := board_amount(board_id, d)[3]) is not None]
        share_change = (share - sum(previous_shares, Decimal(0)) / 5
                        if share is not None and len(previous_shares) == 5 else None)
        leaders = sorted(own_amounts, key=lambda code: (-own_amounts[code], code))[:3]
        concentration = (sum((own_amounts[code] for code in leaders), Decimal(0)) * 100 / amount
                         if amount is not None and len(leaders) == 3 and _ratio(len(own_amounts), amount_candidates)
                         else None)
        diffusion: dict[str, Any] = {"state": "unverified", "breadth_change_pp": None,
                                     "amount_share_change_pp": None, "reason_code": "comparison_unavailable"}
        if len(amount_days) >= 2:
            previous_day = amount_days[-2]
            before, after = (sample_for(board_id, d, 1) for d in (previous_day, day))
            gap = compare(before, after)
            past_share = board_amount(board_id, previous_day)[3]
            if gap is None and before.breadth is not None and after.breadth is not None:
                breadth_change = after.breadth - before.breadth
                if share is not None and past_share is not None:
                    amount_change = share - past_share
                    diffusion = {"state": "confirmed" if breadth_change >= 5 and amount_change > 0 else "absent",
                                 "breadth_change_pp": _number(breadth_change),
                                 "amount_share_change_pp": _number(amount_change), "reason_code": None}
                else:
                    diffusion.update(reason_code="amount_coverage", breadth_change_pp=_number(breadth_change))
            elif gap is not None:
                diffusion["reason_code"] = gap
        history = []
        history_evidence = {}
        for i, end in enumerate(timeline):
            ranks = ranks_for(end, RANK_WINDOW)
            sample = sample_for(board_id, end, RANK_WINDOW)
            rank = ranks.get(board_id)
            gap = rank_comparison(timeline[i - 1], end) if i > 0 and rank is not None else sample.reason_code
            history.append({
                "trade_date": str(end), "rank": rank, "excess_pp": _number(sample.excess),
                "ranked_count": len(ranks), "comparable": i > 0 and rank is not None and gap is None,
                "reason_code": gap,
                "rank_change": (ranks_for(timeline[i - 1], 5)[board_id] - rank
                                if i > 0 and rank is not None and gap is None else None),
            })
            history_evidence[str(end)] = {
                "window_dates": list(map(str, sample.dates)),
                "valid_members": list(sample.returns), "candidate_count": len(sample.candidates),
                "benchmark_return_pct": _number(benchmark_for(sample.dates, RANK_WINDOW)),
                "proof_read_at": {code: proof.read_at.isoformat() for code in sample.returns
                                  if (proof := proof_for(code, sample.dates)) is not None},
            }
        metrics: dict[str, Any] = {}
        evidence: dict[str, Any] = {}
        for window in windows:
            sample = sample_for(board_id, day, window)
            rank = ranks_for(day, window).get(board_id)
            metrics[str(window)] = {
                "rank": rank, "return_pct": _number(sample.average), "excess_pp": _number(sample.excess),
                "breadth_pct": _number(sample.breadth), "valid_count": len(sample.returns),
                "candidate_count": len(sample.candidates), "up_count": sample.up,
                **({"eligible_count": sample.eligible_count} if sample.eligible_count != len(members) else {}),
                "down_count": sum(value < 0 for value in sample.returns.values()),
                "flat_count": sum(value == 0 for value in sample.returns.values()), "reason_code": sample.reason_code,
                "reason": REASONS.get(sample.reason_code or ""),
            }
            entries = []
            for code in members:
                value = sample.returns.get(code)
                proof = proof_for(code, sample.dates) if value is not None else None
                code_reason = sample.missing.get(code)
                entry = {
                    "code": code, "return_pct": _number(value),
                    "contribution_pp": _number(value / len(sample.returns)) if value is not None else None,
                    "amount": _number(own_amounts.get(code)), "reason_code": code_reason,
                    "proof_read_at": proof.read_at.isoformat() if proof else None,
                    "close_points": [str(proof.closes[d]) if d in proof.closes else None for d in sample.dates] if proof else [],
                }
                if code in states:
                    state_evidence = {str(d): observed.as_evidence() for d in sample.dates if (observed := trade_state(code, d))}
                    if state_evidence:
                        entry["trade_states"] = state_evidence
                        suspended[window].update((code, date.fromisoformat(d)) for d, state in state_evidence.items()
                                                 if state["status"] == "suspended")
                        if code_reason == "confirmed_delisted":
                            delisted[window].add(code)
                if proof and code in origins:
                    lineage = {str(d): origins[code][d] for d in sample.dates if d in origins[code] and d in proof.closes}
                    if lineage:
                        entry["price_sources"] = lineage
                        rebuilt[window].add(code)
                        backup[window].update((code, date.fromisoformat(d)) for d, source in lineage.items() if source != "tdx")
                if code_reason == "missing_dates":
                    bars = stocks[code]
                    absent_days = [d for d in sample.dates if code not in traded[d] and not trade_state(code, d)
                                   and (d not in bars or bars[d].volume != 0)]
                    if absent_days:
                        entry["missing_dates"] = [str(d) for d in absent_days]
                        if rank is None and len(sample.candidates) >= MIN_PEERS:
                            stock_gaps[window].update(absent_days)
                elif code_reason == "price_unverified" and rank is None and len(sample.candidates) >= MIN_PEERS:
                    proof_gaps[window] += 1
                entries.append(entry)
            evidence[str(window)] = {
                "dates": list(map(str, sample.dates)), "valid_members": list(sample.returns),
                "candidate_members": list(sample.candidates), "members": entries,
                "benchmark_return_pct": _number(benchmark_for(sample.dates, window)),
                "benchmark_closes": {str(d): str(inputs.index[d].close) for d in sample.dates if d in inputs.index},
            }
        board_payload[board_id] = {
            "board_id": board_id, "name": name, "group": "industry", "windows": metrics,
            "mapped_count": len(members), "amount": _number(amount), "amount_share_pct": _number(share),
            "amount_share_change_pp": _number(share_change), "concentration_pct": _number(concentration),
            "amount_valid_count": len(own_amounts), "amount_candidate_count": amount_candidates,
            "amount_reason_code": None if share_change is not None else "amount_coverage",
            "state": state, "state_label": state_label, "rank_history": history, "rank_history_window": 5,
            "rank_jump": comparison["rank_jump"], "dispersion": diffusion,
        }
        board_evidence[board_id] = {
            "mapped_members": list(members), "windows": evidence, "rank_history": history_evidence,
            "comparison": comparison, "dispersion": diffusion,
            "turnover": {"leaders": [{"code": code, "amount": _number(own_amounts[code])} for code in leaders],
                         "market_amount": _number(amount_totals[day]) if amount_ready[day] else None,
                         "day_shares": {str(d): _number(board_amount(board_id, d)[3]) for d in amount_days},
                         "day_amounts": {str(d): _number(board_amount(board_id, d)[2]) for d in amount_days},
                         "market_day_amounts": {str(d): _number(amount_totals[d]) if amount_ready[d] else None
                                                for d in amount_days},
                         "valid_count": len(own_amounts), "candidate_count": amount_candidates},
        }

    coverage_days = {str(d): asdict(cov) for d, cov in daily_coverage.items()}
    ranked_counts = {str(w): len(ranks_for(day, w)) for w in windows}
    source_failures = sorted(inputs.failures & {"stocks", "counts", "proofs", "industry", "index"})
    window_status: dict[str, Any] = {}
    for w in windows:
        reason = window_reason(day, w)
        count = ranked_counts[str(w)]
        if reason is None and not count:
            reason = "no_ranked_boards"
        if reason is None and any((metrics := row["windows"][str(w)])["rank"] is None
                                  and metrics.get("eligible_count", row["mapped_count"]) >= MIN_PEERS
                                  for row in board_payload.values()):
            reason = "partial_coverage"
        dates = dates_for(day, w)
        market_gaps = {d for d in dates if daily_coverage[d].reason in {"missing_dates", "insufficient_coverage"}}
        for d in dates:
            if daily_coverage[d].reason == "missing_baseline":
                index = inputs.days.index(d)
                market_gaps.update(inputs.days[max(0, index - 5):index])
        benchmark_gaps = {d for d in dates if d not in inputs.index or not inputs.index[d].traded}
        missing = market_gaps | benchmark_gaps | stock_gaps[w]
        reason_counts = Counter(code for row in board_payload.values()
                                if (code := row["windows"][str(w)]["reason_code"]))
        retryable = len(dates) == w + 1 and bool(missing or proof_gaps[w] or source_failures)
        diagnostics = {
            "retryable": retryable, "missing_dates": sorted(map(str, missing)),
            "missing_market_dates": sorted(map(str, market_gaps)), "missing_benchmark_dates": sorted(map(str, benchmark_gaps)),
            "missing_daily_dates": sorted(map(str, stock_gaps[w])), "missing_proof_count": proof_gaps[w],
            "insufficient_sample_count": reason_counts["insufficient_sample"], "low_coverage_count": reason_counts["low_coverage"],
            "reason_counts": dict(reason_counts), "source_failures": source_failures,
        }
        if trade_states is not None:
            diagnostics.update(confirmed_suspension_count=len(suspended[w]), confirmed_delisted_count=len(delisted[w]),
                               rebuilt_price_count=len(rebuilt[w]), backup_daily_count=len(backup[w]))
        window_status[str(w)] = {"status": "partial" if reason and (count or board_payload) else
                                  "unavailable" if reason else "ready", "reason_code": reason,
                                  "reason": REASONS.get(reason or ""), "diagnostics": diagnostics}
    day_reason = None if all(item["status"] == "ready" for item in window_status.values()) else "partial_coverage"
    market_count = len(traded[day])
    mapped_count = sum(code in inputs.industry for code in traded[day])
    payload = {
        "trade_date": str(day), "status": "partial" if day_reason else "ready",
        "reason_code": day_reason, "reason": REASONS.get(day_reason or ""),
        "benchmark": {"code": BENCHMARK, "name": "沪深 300", "source": INDEX_SOURCE,
                      "windows": {str(w): _number(benchmark_for(dates_for(day, w), w)) for w in windows}},
        "calendar_source": calendar_source, "rule_version": version, "window_status": window_status,
        "rank_pool": {str(d): list(ranks_for(d, RANK_WINDOW)) for d in timeline},
        "coverage": {"market_ready": daily_coverage[day].ready, "ranked_count": len(ranks_for(day, RANK_WINDOW)),
                     "board_count": len(board_payload), "window_counts": ranked_counts, "mapped_count": mapped_count,
                     "market_count": market_count, "mapped_member_count": sum(len(codes) for codes in groups.values()),
                     "mapping_coverage_pct": mapped_count * 100 / market_count if market_count else None,
                     "daily": coverage_days, "missing_dates": [str(d) for d, c in daily_coverage.items() if not c.ready],
                     "failed_sources": sorted(inputs.failures), "amount_ready": amount_ready[day]},
        "boards": board_payload,
    }

    return payload, board_evidence, rotation_fingerprint(payload, board_evidence)
