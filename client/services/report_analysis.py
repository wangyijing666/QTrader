"""Spec 112：大盘、行业和持仓共用的纯计算，不访问行情源、账户或数据库。"""
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from math import isfinite
from typing import Any, TypeGuard, TypeVar

from client.services.data_source import normalize_stock_code
from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.report_dates import session_coverage
from client.services.tdx_file_parser import is_a_share

VERSION = "112.2"
BENCHMARK = "000300.SH"
STOCK_SOURCE = "trade_stock_daily / 通达信同批前复权"
INDEX_SOURCE = "review_index_daily / 通达信"
AMOUNT_SOURCE = "trade_stock_daily"
INDUSTRY_SOURCE = STOCK_SOURCE + " / trade_stock.industry"
MIN_PEERS = 5
Number = TypeVar("Number", bound=Decimal | int | float)


def positive(value: Number | None) -> TypeGuard[Number]:
    """判断有限正数；缺数不能表示成零。"""
    return value is not None and isfinite(value) and value > 0


@lru_cache(maxsize=16384)
def security_kind(code: str) -> str:
    """分类标准代码；没有证据的类型与已知非 A 股分开。"""
    digits, _, market = normalize_stock_code(code).partition(".")
    if is_a_share(digits, market.lower()):
        return "a_share"
    if ((market == "SH" and digits.startswith(("000", "50", "51", "52", "56", "58", "900",
                                                "110", "113", "118", "01", "02", "10", "13")))
            or (market == "SZ" and digits.startswith(("399", "15", "16", "18", "20", "12")))):
        return "other"
    return "unknown"


@dataclass(frozen=True)
class Bar:
    """行情中可用于收益、成交额的字段。"""

    close: Decimal | None
    volume: int | None
    amount: Decimal | int | None

    @property
    def traded(self) -> bool:
        return positive(self.close) and positive(self.volume)


@dataclass(frozen=True)
class PriceProof:
    """一次通达信导入中同一证券的前复权收盘序列。"""

    read_at: datetime
    closes: dict[date, Decimal]
    bars: dict[date, list[float | int | None]] = field(default_factory=dict)
    adjustment_date: date | None = None


@dataclass(frozen=True)
class Position:
    """成功读取的单条持仓。"""

    code: str
    quantity: int
    market_value: Decimal | None


@dataclass(frozen=True)
class PositionSnapshot:
    """已核验完整的账户截面；空元组表示真实空仓。"""

    read_at: datetime
    source: str
    positions: tuple[Position, ...]
    account: str = ""


@dataclass(frozen=True)
class AnalysisInput:
    """由报表装配的一套日期、行情、行业映射及采集凭据。"""

    days: tuple[date, ...]
    stocks: dict[str, dict[date, Bar]]
    index: dict[date, Bar]
    industry: dict[str, str]
    proofs: dict[str, list[PriceProof]]
    counts: dict[date, int]
    failures: frozenset[str] = frozenset()
    known_by: datetime | None = None

    def verified(self, code: str, days: tuple[date, ...]) -> bool:
        """校验整段库内收盘值与同一份凭据相符。"""
        return self.matching_proof(code, days) is not None

    def matching_proof(self, code: str, days: tuple[date, ...]) -> PriceProof | None:
        """返回与整段库内收盘值一致的单批凭据。"""
        bars = self.stocks[code]
        return next((proof for proof in self.proofs.get(code, ())
                     if (self.known_by is None or proof.read_at <= self.known_by)
                     and all(d in bars and proof.closes.get(d) == bars[d].close
                             and d in proof.closes for d in days)), None)


@dataclass(frozen=True)
class Metric:
    """保留未取整的值、样本、窗口及证据状态。"""

    as_of: date
    window: int
    unit: str
    source: str
    value: Decimal | None
    valid: int
    candidates: int
    reason: str | None = None
    representative: bool = False
    components: frozenset[str] = field(default_factory=frozenset, repr=False)
    dates: tuple[date, ...] = field(default_factory=tuple, repr=False)
    reference: str | None = None

    def public(self) -> dict[str, Any]:
        """生成可归档的指标，舍入后为零的非零值单独标明方向。"""
        v = self.value
        direction = (1 if v > 0 else -1) if v is not None and v != 0 and not round(v, 2) else None
        return {
            "as_of": str(self.as_of), "window": self.window, "unit": self.unit,
            "source": self.source, "value": float(v) if v is not None else None,
            "valid": self.valid, "candidates": self.candidates, "reason": self.reason,
            "representative": self.representative, "dates": [str(d) for d in self.dates],
            "reference": self.reference, "small_direction": direction,
        }


@dataclass(frozen=True)
class Comparison:
    """复盘标签与不满足可比条件的原因。"""

    direction: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Analysis:
    """同一行情截止日的大盘、行业、个股和账户权重。"""

    as_of: date
    market: dict[str, Any]
    industries: dict[str, dict[str, Metric]]
    stocks: dict[str, dict[str, Metric]]
    weights: dict[str, Any]

    def public(self) -> dict[str, Any]:
        """供晨报和复盘共用的可序列化结果。"""
        def metrics(values: dict[str, Metric]) -> dict[str, Any]:
            return {key: metric.public() for key, metric in values.items()}

        market = metrics({key: item for key, item in self.market.items() if key != "breadth"})
        market["breadth"] = [item.public() for item in self.market["breadth"]]
        return {"version": VERSION, "market_as_of": str(self.as_of), "benchmark": BENCHMARK,
                "market": market, "industries": {key: metrics(row) for key, row in self.industries.items()},
                "stocks": {key: metrics(row) for key, row in self.stocks.items()}, "weights": self.weights,
                "industry_source": "trade_stock.industry（现有行业分类）"}


def position_market_values(snapshot: PositionSnapshot) -> tuple[str, dict[str, Decimal]]:
    """合并同代码正持仓的券商市值，分母不可核验时返回缺项。"""
    a_shares: defaultdict[str, Decimal] = defaultdict(Decimal)
    held = [position for position in snapshot.positions if position.quantity > 0]
    for position in held:
        code = normalize_stock_code(position.code)
        kind = security_kind(code)
        if kind == "unknown":
            return "security_type_unverified", {}
        if kind == "a_share":
            value = position.market_value
            if not positive(value):
                return "market_value_unverified", {}
            a_shares[code] += value
    return ("available" if a_shares else "no_a_share" if held else "empty"), dict(a_shares)


def _weights(snapshot: PositionSnapshot | None, industry: dict[str, str]) -> dict[str, Any]:
    """只用该份真实账户快照的全部 A 股市值计算权重。"""
    result: dict[str, Any] = {
        "status": "position_unverified", "source": None, "read_at": None, "denominator": None,
        "unit": "%", "denominator_unit": "元", "stocks": {}, "industries": {},
    }
    if snapshot is None:
        return result
    status, a_shares = position_market_values(snapshot)
    result.update(status=status, source=snapshot.source, read_at=snapshot.read_at.isoformat())
    if status != "available":
        return dict(result, denominator=0 if status in ("empty", "no_a_share") else None)
    total = sum(a_shares.values())
    sector_totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    for code, value in a_shares.items():
        sector_totals[industry.get(code) or "未分类"] += value
    return dict(result, status="available", denominator=float(total),
                stocks={code: float(value * 100 / total) for code, value in a_shares.items()},
                industries={key: float(value * 100 / total) for key, value in sector_totals.items()})


def analyze(inputs: AnalysisInput, day: date, *, codes: tuple[str, ...] = (),
            snapshot: PositionSnapshot | None = None) -> Analysis:
    """用指定开市日的严格窗口计算；未核验和局部缺数保留自己的状态。"""
    if day not in inputs.days:
        raise ValueError(f"分析截止日 {day} 不在已核验的交易日内")
    index = inputs.days.index(day)
    days = inputs.days[:index + 1]

    def window(end: date, n: int) -> tuple[date, ...]:
        i = days.index(end)
        return days[max(0, i - n):i + 1]

    def metric(end: date, n: int, unit: str, source: str, value: Decimal | None,
               valid: int, candidates: int, reason: str | None = None, *,
               representative: bool = True, components: frozenset[str] = frozenset(),
               reference: str | None = None) -> Metric:
        return Metric(end, n, unit, source, value, valid, candidates, reason,
                      value is not None and representative, components, window(end, n), reference)

    @lru_cache(maxsize=None)
    def stock_return(code: str, end: date, n: int) -> Metric:
        return price_return(inputs.stocks.get(code, {}), end, n, code)

    def price_return(bars: dict[date, Bar], end: date, n: int, code: str | None = None) -> Metric:
        selected = window(end, n)
        valid = sum(d in bars and bars[d].traded for d in selected)
        source = STOCK_SOURCE if code else INDEX_SOURCE
        reason = None
        if ("stocks" if code else "index") in inputs.failures:
            reason = "read_failed"
        elif code and n == 20 and "stock_history" in inputs.failures:
            reason = "read_failed"
        elif len(selected) != n + 1:
            reason = "calendar_unverified"
        elif valid != n + 1:
            reason = "missing_dates"
        elif code and "proofs" in inputs.failures:
            reason = "read_failed"
        elif code and not inputs.verified(code, selected):
            reason = "price_unverified"
        value = None
        if reason is None:
            last, first = bars[selected[-1]].close, bars[selected[0]].close
            assert last is not None and first is not None
            value = (last / first - 1) * 100
        return metric(end, n, "%", source, value, valid, n + 1, reason, reference=code or BENCHMARK)

    a_codes = tuple(code for code in inputs.stocks if security_kind(code) == "a_share")
    by_day: dict[date, set[str]] = {
        d: {code for code in a_codes if (bar := inputs.stocks[code].get(d)) is not None and bar.traded}
        for d in days[-6:]
    }
    covered = {d: session_coverage(inputs.days, d, inputs.counts).ready for d in by_day}

    def breadth(end: date) -> Metric:
        selected = window(end, 1)
        candidates = set().union(*(by_day[d] for d in selected))
        valid = [item.value for code in candidates
                 if (item := stock_return(code, end, 1)).value is not None]
        full = all(covered[d] for d in selected) and len(valid) >= len(candidates) * COVERAGE_MIN_RATIO
        reason = ("read_failed" if inputs.failures & {"stocks", "proofs", "counts"} else
                  "calendar_unverified" if len(selected) != 2 else "insufficient_sample" if not valid else
                  "low_coverage" if not full else None)
        v = Decimal(sum(value > 0 for value in valid) * 100) / len(valid) if valid else None
        return metric(end, 1, "%", STOCK_SOURCE, v, len(valid), len(candidates), reason, representative=full)

    index_returns = {n: price_return(inputs.index, day, n) for n in (1, 5)}
    market: dict[str, Any] = {f"r{n}": item for n, item in index_returns.items()}
    market["breadth"] = [breadth(d) for d in days[-5:]]
    amounts: dict[date, dict[str, Decimal]] = {}
    traded_counts: dict[date, int] = {}
    for d in by_day:
        day_amounts = amounts[d] = {}
        traded_counts[d] = 0
        for code in a_codes:
            bar = inputs.stocks[code].get(d)
            if bar is None or not positive(bar.volume):
                continue
            traded_counts[d] += 1
            amount = bar.amount
            if amount is not None and positive(amount):
                day_amounts[code] = Decimal(amount)
    total = amounts[day]
    market["amount"] = metric(day, 0, "元", AMOUNT_SOURCE, sum(total.values(), Decimal(0)) if total else None,
                              len(total), traded_counts[day],
                              "read_failed" if "stocks" in inputs.failures
                              else "insufficient_sample" if not total else None)
    common = set.intersection(*(set(values) for values in amounts.values()))
    max_day = max(map(len, by_day.values()))
    ratio_reason = ("read_failed" if inputs.failures & {"stocks", "counts"} else
                    "calendar_unverified" if len(amounts) != 6 else
                    "insufficient_coverage" if not all(covered.values()) else
                    "insufficient_sample" if not common or len(common) < max_day * COVERAGE_MIN_RATIO else None)
    ratio = (sum((total[c] for c in common), Decimal(0)) * 5
             / sum((amounts[d][c] for d in amounts if d != day for c in common), Decimal(0))
             if ratio_reason is None else None)
    market["turnover_ratio"] = metric(day, 5, "倍", AMOUNT_SOURCE, ratio, len(common), max_day, ratio_reason)

    groups: defaultdict[str, set[str]] = defaultdict(set)
    for code in a_codes:
        if industry := inputs.industry.get(code):
            groups[industry].add(code)

    def mean(n: int, candidates: set[str], exclude: str | None = None,
             up: bool = False) -> Metric:
        valid = {code: value for code in candidates if code != exclude
                 and (value := stock_return(code, day, n).value) is not None}
        count = len(candidates) - int(exclude in candidates)
        enough = len(valid) >= MIN_PEERS
        full = len(valid) >= count * COVERAGE_MIN_RATIO
        reason = ("read_failed" if inputs.failures & {"stocks", "industry", "proofs"} else
                  "calendar_unverified" if len(days) < n + 1 else
                  "insufficient_sample" if not enough else "low_coverage" if not full else None)
        value = ((Decimal(sum(r > 0 for r in valid.values()) * 100) if up else sum(valid.values(), Decimal(0)))
                 / len(valid) if enough else None)
        return metric(day, n, "%", INDUSTRY_SOURCE, value, len(valid), count, reason, representative=full,
                      components=frozenset(valid))

    def relative(left: Metric, right: Metric, sample: Metric, reference: str,
                 extra_codes: frozenset[str] = frozenset()) -> Metric:
        reason = next((m.reason for m in (left, right) if m.value is None), sample.reason)
        value = left.value - right.value if left.value is not None and right.value is not None else None
        return metric(day, sample.window, "百分点", INDUSTRY_SOURCE, value, sample.valid, sample.candidates,
                      reason, representative=left.representative and right.representative,
                      components=sample.components | extra_codes, reference=reference)

    candidates: dict[tuple[str, int], set[str]] = {}
    industries: dict[str, dict[str, Metric]] = {}
    for industry, group in sorted(groups.items()):
        row = industries[industry] = {}
        for n in (1, 5):
            selected = window(day, n)
            eligible = candidates[industry, n] = {c for c in group if any(c in by_day[d] for d in selected)}
            row[f"r{n}"] = avg = mean(n, eligible)
            row[f"relative{n}"] = relative(avg, index_returns[n], avg, BENCHMARK)
        row["breadth"] = mean(1, candidates[industry, 1], up=True)

    requested = set(codes)
    if snapshot:
        requested.update(position.code for position in snapshot.positions if position.quantity > 0)
    stocks: dict[str, dict[str, Metric]] = {}
    for code in sorted({normalize_stock_code(code) for code in requested} - {""}):
        row = stocks[code] = {f"r{n}": stock_return(code, day, n) for n in (1, 5, 20)}
        industry = inputs.industry.get(code) if security_kind(code) == "a_share" else None
        for n in (1, 5):
            peer_candidates = candidates.get((industry, n)) if industry else None
            peers = (mean(n, peer_candidates, exclude=code) if peer_candidates is not None else
                     metric(day, n, "%", INDUSTRY_SOURCE, None, 0, 0,
                            "read_failed" if "industry" in inputs.failures else "industry_unavailable"))
            row[f"peers{n}"] = peers
            row[f"relative{n}"] = relative(row[f"r{n}"], peers, peers, industry or "", frozenset({code}))
    return Analysis(day, market, industries, stocks, _weights(snapshot, inputs.industry))


def compare_relative(inputs: AnalysisInput, baseline: Metric, current: Metric) -> Comparison:
    """只有同一基准、同一有效成分及同一批价格证据才比较方向。"""
    if baseline.value is None or current.value is None:
        return Comparison(reason="evidence_unavailable")
    if baseline.reference != current.reference:
        return Comparison(reason="reference_changed")
    if baseline.components != current.components:
        return Comparison(reason="sample_changed")
    if not baseline.representative or not current.representative:
        return Comparison(reason="low_coverage")
    dates = tuple(sorted(set(baseline.dates) | set(current.dates)))
    if not all(inputs.verified(code, dates) for code in current.components):
        return Comparison(reason="price_unverified")
    if baseline.value == 0 or current.value == 0:
        return Comparison()
    same_direction = (baseline.value > 0) == (current.value > 0)
    if current.window == 5:
        return Comparison(None if same_direction else "滚动 5 日变号")
    return Comparison("单日同向" if same_direction else "单日反向")


def analyze_review(inputs: AnalysisInput, day: date, *, codes: tuple[str, ...] = (),
                   snapshot: PositionSnapshot | None = None) -> dict[str, Any]:
    """复盘共用前日基线、今日差值及滚动状态，持仓只关联当前截面。"""
    index = inputs.days.index(day)
    if index == 0:
        raise ValueError("交易日历未覆盖前一交易日")
    held = tuple(position.code for position in snapshot.positions if position.quantity > 0) if snapshot else ()
    baseline = analyze(inputs, inputs.days[index - 1], codes=tuple(set(codes) | set(held)))
    current = analyze(inputs, day, codes=codes, snapshot=snapshot)

    def changes(before: dict[str, dict[str, Metric]],
                after: dict[str, dict[str, Metric]]) -> dict[str, Any]:
        result = {}
        for name in before.keys() | after.keys():
            old = before.get(name, {}).get("relative5")
            today = after.get(name, {}).get("relative1")
            rolling = after.get(name, {}).get("relative5")
            result[name] = {
                "baseline": old.public() if old else None,
                "today": today.public() if today else None,
                "rolling": rolling.public() if rolling else None,
                "daily_comparison": asdict(compare_relative(inputs, old, today) if old and today else
                                           Comparison(reason="evidence_unavailable")),
                "rolling_comparison": asdict(compare_relative(inputs, old, rolling) if old and rolling else
                                             Comparison(reason="evidence_unavailable")),
            }
        return result

    return {
        "analysis": current.public(), "baseline_as_of": str(baseline.as_of),
        "industry_changes": changes(baseline.industries, current.industries),
        "stock_changes": changes(baseline.stocks, current.stocks),
    }
