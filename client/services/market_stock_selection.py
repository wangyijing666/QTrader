"""按已收盘 A 股行情与可见行业归档生成可复算的观察候选。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from statistics import median
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pymysql import MySQLError

from client.infra import execution_evidence as observe
from client.services.archived_stock_candidates import MAX_STOCK_CANDIDATES
from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.market_review import BROAD_UP_RATIO
from client.services.report_analysis import AnalysisInput, positive, security_kind
from client.services.report_dates import BEIJING, closed_trade_window, session_coverage
from client.services.report_market_data import load_analysis_input
from client.services.sector_rotation import _archive_read, _read_snapshot, _stamp, _version
from client.services.trading_calendar import get_calendar

TOOL = "stock_select"
RULE_VERSION = "129.1"
_LABELS = {"broad_up": "普涨", "broad_down": "普跌", "rotation": "板块快速轮动",
           "mixed": "结构分化", "unverified": "盘面判断待核验"}
_RULE_TEXT = {
    "broad_up": "关注上涨成分较多且近期跑赢市场的行业，从中查找五日行情强于其他同行、日均成交额达标的个股。",
    "rotation": "优先关注连续留在前列的行业，核对个股当日上涨、五日表现强于其他同行以及成交额。",
    "broad_down": "查看当日相对抗跌的行业。个股当日持平或上涨、跑赢其他同行且成交额达标才进入候选。",
    "mixed": "从当天与近期走势有依据的行业中筛选，核对近五日相对同行表现和成交额。",
    "unverified": "当前归档的有效样本不足以确定市场状态。",
}


class StockSelectionInput(BaseModel):
    """公开的日期、行业、偏好和数量条件。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    trade_date: date | None = Field(None, description="用户明确要求的交易日期，YYYY-MM-DD。可省略")
    known_at: str | None = Field(None, description="仅在用户要求还原当时可见资料时填写，日期或带时区的精确时点")
    industry: Annotated[str, Field(min_length=1, max_length=40)] | None = Field(None, description="用户限定的 A 股行业原称呼")
    preference: Literal["standard", "stable"] = Field("standard", description="用户要求稳一点时选 stable")
    count: Annotated[int, Field(strict=True, ge=1, le=MAX_STOCK_CANDIDATES)] = Field(3, description="候选展示上限，默认三只")


@dataclass(frozen=True)
class IndustryArchive:
    """一次正式发布的行业排名和名录身份。"""

    trade_date: date
    version: str
    rule_version: str
    published_at: datetime
    mapping_date: date | None
    classification_mode: str
    benchmark: str
    boards: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class StockValues:
    """同一组六个收盘日的原值和派生指标。"""

    closes: tuple[Decimal, ...]
    average_amount: Decimal
    amount: Decimal
    observation: datetime
    r1: Decimal
    r5: Decimal
    drawdown: Decimal


def now_beijing() -> datetime:
    """统一冻结此次选股的本机观察时点。"""
    return datetime.now(BEIJING)


def _known_at(value: str | None, now: datetime) -> datetime | None:
    if value is None:
        return None
    if len(value) == 10:
        day = date.fromisoformat(value)
        if day > now.date():
            raise ValueError("可见截止日期超出本次查询时间。")
        return min(datetime.combine(day, time.max, BEIJING), now)
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("可见截止时点需要时区。")
    if stamp > now:
        raise ValueError("可见截止时点超出本次查询时间。")
    return stamp.astimezone(BEIJING)


def _read_industry(day: date | None, cutoff: datetime) -> IndustryArchive | None:
    """从板块轮动的只读快照复用正式 1 日与 5 日榜单。"""
    row = _read_snapshot(day, "", "", "industry", cutoff=cutoff)
    if row is None:
        return None
    summary = json.loads(row["summary_json"])
    coverage = summary["coverage"]
    return IndustryArchive(row["trade_date"], _version(row), row["rule_version"],
                           datetime.fromisoformat(_stamp(row["published_at"])),
                           date.fromisoformat(coverage["mapping_date"]) if coverage.get("mapping_date") else None,
                           coverage.get("classification_mode", ""), summary["benchmark"]["code"], summary["boards"])


def _read_members(archive: IndustryArchive, board_ids: list[str]) -> dict[str, list[str]]:
    """按同一修订批量读取六日窗口核验过的候选成分口径。"""
    if not board_ids:
        return {}
    paths = tuple("$." + json.dumps(key) + '.windows."5".candidate_members' for key in board_ids)
    fields = ",".join(f"JSON_EXTRACT(evidence_json,%s) AS board_{i}" for i in range(len(board_ids)))
    rows = _archive_read(f"SELECT {fields} FROM sector_rotation_daily_archive WHERE revision=%s AND board_group='industry'",
                         (*paths, int(archive.version.rsplit("-r", 1)[-1])))
    if not rows:
        return {}
    return {key: json.loads(value) for i, key in enumerate(board_ids) if (value := rows[0][f"board_{i}"]) is not None}


def _ratio(first: Decimal, last: Decimal) -> Decimal:
    return (last / first - 1) * 100


def _market(inputs: AnalysisInput) -> dict[str, Any]:
    """对同批两日收盘核算广度，成交比值使用六日共同证券。"""
    dates = inputs.days[-6:]
    before, day = dates[-2:]
    coverages = [session_coverage(inputs.days, d, inputs.counts) for d in (before, day)]
    a_stocks = {code: bars for code, bars in inputs.stocks.items() if security_kind(code) == "a_share"}
    pairs = []
    breadth_candidates = 0
    for code, bars in a_stocks.items():
        available = tuple(bars[d].traded for d in (before, day) if d in bars)
        if any(available):
            breadth_candidates += 1
        if available == (True, True) and inputs.verified(code, (before, day)):
            first, last = bars[before].close, bars[day].close
            assert first is not None and last is not None
            pairs.append(_ratio(first, last))
    up, down = (sum(value > 0 for value in pairs), sum(value < 0 for value in pairs))
    valid = len(pairs)
    representative = bool(valid and valid >= breadth_candidates * COVERAGE_MIN_RATIO
                          and all(item.ready for item in coverages) and not inputs.failures & {"stocks", "counts", "proofs"})
    breadth = {"up": up, "down": down, "flat": valid - up - down, "valid": valid, "candidates": breadth_candidates,
               "up_pct": up * 100 / valid if valid else None, "down_pct": down * 100 / valid if valid else None,
               "median_pct": float(median(pairs)) if valid else None, "representative": representative}

    amounts = [{code: Decimal(bar.amount) for code, bars in a_stocks.items()
                if (bar := bars.get(d)) is not None and bar.traded and bar.amount is not None and positive(bar.amount)}
               for d in dates]
    common = set(amounts[0]).intersection(*amounts[1:])
    totals = [sum((values[code] for code in common), Decimal(0)) for values in amounts]
    baseline = sum(totals[:-1], Decimal(0)) / 5
    amount_denominator = max(map(len, amounts))
    multiple = (float(totals[-1] / baseline) if baseline > 0 and len(common) >= amount_denominator * COVERAGE_MIN_RATIO
                and all(session_coverage(inputs.days, d, inputs.counts).ready for d in dates) else None)
    amount = {"total_cny": float(sum(amounts[-1].values())), "valid": len(amounts[-1]), "common": len(common),
              "candidate_count": amount_denominator, "multiple": multiple}

    benchmark: dict[str, Any] = {"code": "000300.SH", "name": "沪深 300", "return_1d_pct": None, "return_5d_pct": None}
    for n in (1, 5):
        window = dates[-n - 1:]
        if all((bar := inputs.index.get(d)) is not None and bar.traded for d in window):
            first, last = inputs.index[window[0]].close, inputs.index[day].close
            assert first is not None and last is not None
            benchmark[f"return_{n}d_pct"] = float(_ratio(first, last))
    return {"breadth": breadth, "amount": amount, "benchmark": benchmark,
            "daily_coverage_pct": coverages[-1].ratio * 100 if coverages[-1].ratio is not None else None}


def _ranks(source: IndustryArchive) -> list[str]:
    ranked = [(rank, key) for key, row in source.boards.items() if (rank := row["windows"].get("1", {}).get("rank")) is not None]
    return [key for _, key in sorted(ranked)]


def _rotation(current: IndustryArchive | None, previous: IndustryArchive | None) -> dict[str, Any] | None:
    if current is None or previous is None or (current.rule_version, current.benchmark) != (previous.rule_version, previous.benchmark):
        return None
    then, now = _ranks(previous), _ranks(current)
    comparable = len(then) >= 5 and set(then) == set(now)
    if not comparable:
        return None
    before, current_top = then[:5], now[:5]
    common = sorted(set(before) & set(current_top))
    return {"previous_date": previous.trade_date.isoformat(), "previous_version": previous.version, "ranked": len(now),
            "overlap": len(common), "shared_ids": common, "previous_top5": [previous.boards[key]["name"] for key in before],
            "current_top5": [current.boards[key]["name"] for key in current_top]}


def _profile(market: dict[str, Any], rotation: dict[str, Any] | None) -> str:
    breadth = market["breadth"]
    if not breadth["representative"]:
        return "unverified"
    if breadth["up"] / breadth["valid"] >= BROAD_UP_RATIO:
        return "broad_up"
    if breadth["down"] / breadth["valid"] >= BROAD_UP_RATIO:
        return "broad_down"
    return "rotation" if rotation is not None and rotation["overlap"] <= 2 else "mixed"


def _industry_ids(archive: IndustryArchive, industry: str | None, regime: str,
                  rotation: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    if industry:
        requested = industry.removesuffix("板块").removesuffix("行业")
        named = [key for key, row in archive.boards.items() if row["name"] == requested]
        if not named:
            named = [key for key, row in archive.boards.items() if requested and requested in row["name"]]
        return (named if len(named) == 1 else []), [archive.boards[key]["name"] for key in named]
    shared = set(rotation["shared_ids"]) if rotation else set()
    ranked = []
    for key in _ranks(archive):
        row = archive.boards[key]
        one, five = (row["windows"].get(str(n), {}) for n in (1, 5))
        if five.get("rank") is None or five.get("excess_pp") is None or one.get("excess_pp") is None:
            continue
        if regime == "broad_down":
            if one["excess_pp"] > 0:
                ranked.append(((-one["excess_pp"], key), key))
        elif one.get("return_pct") is not None and one["return_pct"] > 0 and five["excess_pp"] > 0:
            if regime == "broad_up" and (one.get("breadth_pct") or 0) < 50:
                continue
            priority = (key not in shared, one["rank"], -five["excess_pp"]) if regime == "rotation" else (-five["excess_pp"], one["rank"])
            ranked.append(((*priority, key), key))
    return [key for _, key in sorted(ranked)[:5]], []


def _prices(inputs: AnalysisInput) -> dict[str, StockValues]:
    dates = inputs.days[-6:]
    prices = {}
    for code, bars in inputs.stocks.items():
        if security_kind(code) != "a_share" or not all(d in bars and bars[d].traded and positive(bars[d].amount) for d in dates):
            continue
        proof = inputs.matching_proof(code, dates)
        if proof is None:
            continue
        closes = tuple(proof.closes[d] for d in dates)
        amounts = []
        for day in dates:
            amount = bars[day].amount
            assert amount is not None
            amounts.append(Decimal(amount))
        peak, drawdown = closes[0], Decimal(0)
        for close in closes[1:]:
            peak = max(peak, close)
            drawdown = max(drawdown, -_ratio(peak, close))
        prices[code] = StockValues(closes, sum(amounts[1:], Decimal(0)) / Decimal(5), amounts[-1], proof.read_at,
                                   _ratio(closes[-2], closes[-1]), _ratio(closes[0], closes[-1]), drawdown)
    return prices


def _rank_candidates(archive: IndustryArchive, groups: list[str], member_codes: dict[str, list[str]],
                     prices: dict[str, StockValues], floor: Decimal | None, regime: str, stable: bool,
                     rotation: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = []
    coverages = []
    repeated = set(rotation["shared_ids"]) if rotation else set()
    for key in groups:
        board = archive.boards[key]
        codes = {code for code in member_codes.get(key, []) if security_kind(code) == "a_share"}
        valid = sorted(codes & prices.keys())
        usable = len(valid) >= 6 and len(valid) - 1 >= (len(codes) - 1) * COVERAGE_MIN_RATIO
        coverages.append({"name": board["name"], "board_id": key, "candidates": len(codes), "valid": len(valid), "usable": usable,
                          "return_1d_pct": board["windows"].get("1", {}).get("return_pct"),
                          "excess_5d_pp": board["windows"].get("5", {}).get("excess_pp"),
                          "link": "/sector-rotation?" + urlencode({"date": archive.trade_date, "group": "industry", "board_id": key,
                                                                     "version": archive.version, "window": 5})})
        if not usable or floor is None:
            continue
        sum1, sum5 = (sum((getattr(prices[code], field) for code in valid), Decimal(0)) for field in ("r1", "r5"))
        peers = len(valid) - 1
        for code in valid:
            values = prices[code]
            peer1, peer5 = (sum1 - values.r1) / peers, (sum5 - values.r5) / peers
            relative1, relative5 = values.r1 - peer1, values.r5 - peer5
            matches = ((values.r1 >= 0 and relative1 > 0) if regime == "broad_down" else
                       relative5 > 0 and (values.r1 > 0 if regime == "rotation" else values.r5 > 0))
            if not matches or values.average_amount < floor:
                continue
            principal = -relative1 if regime == "broad_down" else -relative5
            priority = ((values.drawdown,) if stable else ()) + ((key not in repeated,) if regime == "rotation" else ())
            rows.append(((*priority, principal, -values.average_amount, code), {
                "code": code, "industry": board["name"], "board_id": key,
                "return_1d_pct": float(values.r1), "return_5d_pct": float(values.r5),
                "relative_1d_pp": float(relative1), "relative_5d_pp": float(relative5),
                "peer_1d_pct": float(peer1), "peer_5d_pct": float(peer5), "peer_count": peers,
                "amount_cny": float(values.amount), "average_amount_5d_cny": float(values.average_amount),
                "drawdown_5d_pct": float(values.drawdown),
                "sources": {"closes": list(map(str, values.closes)), "recorded_at": values.observation.isoformat(),
                            "data_source": "通达信同批前复权", "industry_version": archive.version},
            }))
    unique: dict[str, dict[str, Any]] = {}
    for _, row in sorted(rows, key=lambda item: item[0]):
        unique.setdefault(row["code"], row)
    return list(unique.values()), coverages


def evaluate_selection(inputs: AnalysisInput, archive: IndustryArchive | None, previous: IndustryArchive | None,
                       member_codes: dict[str, list[str]], query: StockSelectionInput, *,
                       market_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """在固定行情和行业证据上生成有数值支撑的排序。"""
    day = inputs.days[-1]
    market = dict(market_snapshot) if market_snapshot is not None else _market(inputs)
    rotation = _rotation(archive, previous)
    regime = _profile(market, rotation)
    market.update(regime=regime, label=_LABELS[regime], rotation=rotation)
    policy = {"version": RULE_VERSION, "rule": regime, "reason": _RULE_TEXT[regime],
              "preference": query.preference, "count": query.count, "industry": query.industry}
    result: dict[str, Any] = {"status": "ok", "trade_date": day.isoformat(), "window": [str(d) for d in inputs.days[-6:]],
                               "market": market, "policy": policy, "rows": [], "eligible_count": 0, "industries": []}
    if archive is not None:
        result["industry_archive"] = {"version": archive.version, "published_at": archive.published_at.isoformat(),
                                      "mapping_date": str(archive.mapping_date) if archive.mapping_date else None,
                                      "classification_mode": archive.classification_mode,
                                      "reconstructed": archive.classification_mode == "current_classification"
                                      or archive.published_at.date() > day}
    if regime == "unverified":
        return {**result, "status": "partial", "reason": "同批前复权行情的涨跌样本覆盖不足，只能交付已核验范围。"}
    if archive is None:
        return {**result, "status": "partial", "reason": "该交易日缺少截止时点可用的行业排名和成分归档。"}
    board_ids, labels = _industry_ids(archive, query.industry, regime, rotation)
    if query.industry and not board_ids:
        reason = f"请确认行业范围（{'、'.join(labels)}）。" if labels else f"该日行业归档中未核对到「{query.industry}」。"
        return {**result, "status": "needs_clarification" if labels else "partial", "reason": reason}

    prices = _prices(inputs)
    if not prices:
        return {**result, "status": "partial", "reason": "近五日候选缺少连续成交和同批价格凭据。"}
    liquidity_codes = (prices.keys() & set().union(*(member_codes.get(key, []) for key in board_ids))
                       if query.industry else prices.keys())
    floor = median(prices[code].average_amount for code in liquidity_codes) if liquidity_codes else None
    rows, coverage = _rank_candidates(archive, board_ids, member_codes, prices, floor, regime, query.preference == "stable", rotation)
    policy.update(liquidity_floor_cny=float(floor) if floor is not None else None, liquidity_sample=len(liquidity_codes),
                  liquidity_scope=query.industry or "A 股有效样本")
    result.update(rows=rows[:query.count], eligible_count=len(rows), industries=coverage)
    if any(not row["usable"] for row in coverage):
        result.update(status="partial", reason="部分行业的同行样本覆盖不足，保留可核验的候选。")
    inputs_for_hash = {
        "policy": policy, "market": market, "archive": archive.version, "window": result["window"],
        "members": {key: sorted(member_codes.get(key, [])) for key in board_ids},
        "prices": [(code, tuple(map(str, value.closes)), str(value.average_amount), str(value.amount), value.observation.isoformat())
                   for code, value in sorted(prices.items())],
    }
    result["input_fingerprint"] = sha256(json.dumps(inputs_for_hash, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return result


def stock_select(trade_date: str | None = None, known_at: str | None = None, industry: str | None = None,
                 preference: Literal["standard", "stable"] = "standard", count: int = 3) -> dict[str, Any]:
    """结合 A 股收盘行情、大盘和行业强弱，筛选观察候选并交代入选依据。

    适用：根据某日盘面挑选值得观察的股票。按指定交易策略找买点用 scan_strategy，只按 K 线形态筛选用形态雷达。
    trade_date 是观察日，known_at 限制可用证据的截止时间。按同一归档给出盘面、候选及证据缺口。
    """
    now = now_beijing()
    try:
        query = StockSelectionInput.model_validate({"trade_date": trade_date, "known_at": known_at, "industry": industry,
                                                    "preference": preference, "count": count})
        known_by = _known_at(query.known_at, now)
    except ValidationError:
        return {"status": "invalid_request", "reason": "请核对交易日、行业、偏好和候选数量。", "rows": []}
    except ValueError as error:
        return {"status": "invalid_request", "reason": str(error), "rows": []}
    cutoff = known_by or now
    requested = query.trade_date
    latest_allowed = requested is None or (requested == now.date() and known_by is None)
    try:
        calendar = get_calendar().verified_days()
        last_closed = closed_trade_window(cutoff.date(), 1, now=cutoff, calendar=calendar)[-1]
        if requested is not None and not latest_allowed and (requested not in calendar.days or requested > last_closed):
            return {"status": "unavailable", "reason": "指定日期在当前截止时点没有已收盘的 A 股交易日线。",
                    "trade_date": requested.isoformat(), "rows": []}
        exact_day = requested if requested is not None and requested in calendar.days and requested <= last_closed else None
        current = _read_industry(exact_day, cutoff)
        if exact_day is not None and latest_allowed and current is None:
            current = _read_industry(None, cutoff)
        day = requested if requested is not None and not latest_allowed else (
            current.trade_date if current is not None and current.trade_date <= last_closed else last_closed)
        if known_by is not None and current is not None and (current.classification_mode != "historical"
                                                            or not current.mapping_date or current.mapping_date > day):
            current = None
        days = closed_trade_window(day, 11, now=cutoff, calendar=calendar)
        inputs = load_analysis_input(days, known_by=known_by, include_industry=False)
        market = _market(inputs)
        previous = None
        if current is not None and _profile(market, None) == "mixed":
            previous = _read_industry(days[-2], cutoff)
            if known_by is not None and previous is not None and (previous.classification_mode != "historical"
                                                                 or not previous.mapping_date or previous.mapping_date > previous.trade_date):
                previous = None
        rotation = _rotation(current, previous)
        regime = _profile(market, rotation)
        members = _read_members(current, _industry_ids(current, query.industry, regime, rotation)[0]) if (
            current is not None and regime != "unverified") else {}
    except (IndexError, ValueError, MySQLError):
        return {"status": "unavailable", "reason": "暂未取得可信交易日历和可核对的日线、行业归档。", "rows": []}

    result = evaluate_selection(inputs, current, previous, members, query, market_snapshot=market)
    result.update(requested_date=requested.isoformat() if requested else None,
                  known_at=known_by.isoformat() if known_by else None,
                  as_of=datetime.combine(day, time(15), BEIJING).isoformat())
    if result["rows"] and known_by is None:
        codes = [row["code"] for row in result["rows"]]
        try:
            lookup = _archive_read("SELECT stock_code,stock_name FROM trade_stock WHERE stock_code IN ("
                                   + ",".join(["%s"] * len(codes)) + ")", tuple(codes))
        except MySQLError:
            lookup = []
        names = {row["stock_code"]: row["stock_name"] for row in lookup}
        for row in result["rows"]:
            row["name"] = names.get(row["code"]) or row["code"]
    observe.record("stock_selection.market_evidence", {key: result.get(key) for key in (
        "trade_date", "requested_date", "known_at", "industry_archive", "market", "industries", "policy", "input_fingerprint", "status",
    )}, label="选股盘面、口径及冻结输入指纹")
    return result
