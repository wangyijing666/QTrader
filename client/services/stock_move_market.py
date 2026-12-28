"""Spec 130 收盘涨跌解释使用的个股、同窗指数和历史行业行情。"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

import pandas as pd
from pymysql import MySQLError

from client.services.factor_research_inputs import _fetch_security_records
from client.services.kline_probe import COVERAGE_MIN_RATIO
from client.services.market_indicator_source_eastmoney import read_security_klines
from client.services.market_indicator_source_grid import daily_grid, numeric_bars
from client.services.market_indicator_source_qmt import read_qmt_bars
from client.services.market_read_budget import MarketReadError
from client.services.market_review import BROAD_UP_RATIO
from client.services.report_analysis import BENCHMARK, MIN_PEERS, AnalysisInput, Bar, positive, security_kind
from client.services.report_dates import BEIJING, POSTCLOSE_START, session_coverage
from client.services.report_market_data import load_analysis_input
from client.services.sector_rotation import _archive_read, _version
from client.services.sector_rotation_input_repair import _read_akshare_tencent
from client.services.stock_indicators import raw_bars, tdx_day_path
from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

_STOCK_ARCHIVE = "通达信同批前复权"
_INDEX_ARCHIVE = "通达信宽基日线"
_BASIS = Literal["forward_adjusted", "raw"]


@dataclass(frozen=True)
class IndustryMembership:
    """所问收盘日的历史行业身份与窗口内实际核到的共同名册。"""

    industry: str
    version: str
    members: tuple[str, ...]
    published_at: datetime
    mapping_dates: tuple[date, ...]


@dataclass(frozen=True)
class PricePoint:
    """一条实有收盘及该日可核的成交额。"""

    close: Decimal
    amount_cny: Decimal | None


@dataclass(frozen=True)
class PriceSeries:
    """单一来源及同一口径的价格序列，缺失日期保持缺失。"""

    source: str
    basis: _BASIS
    points: dict[date, PricePoint]
    reference: str | None = None
    data_version: str | None = None


class PriceEvidence(TypedDict):
    """JSON 回执中分别保留计算口径的价格和实际未复权末价。"""

    symbol: str
    source: str
    basis: _BASIS
    dates: list[str]
    closes: list[float | None]
    close: float | None
    amount_cny: float | None
    return_pct: float | None
    reference: str | None
    data_version: str | None


def _historical_industry(symbol: str, dates: tuple[date, ...], cutoff: datetime) -> IndustryMembership | None:
    """从目标日可核验的归档定位证券，不借用后来回填的当前行业名册。"""
    candidates = _archive_read(
        """SELECT trade_date,rule_version,revision,observed_at,published_at,
                  JSON_SEARCH(evidence_json,'all',%s,NULL,'$.*.mapped_members[*]') AS member_path
           FROM sector_rotation_daily_archive WHERE board_group='industry' AND trade_date BETWEEN %s AND %s
             AND published_at<=%s
             AND JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.coverage.classification_mode'))='historical'
             AND JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.coverage.mapping_date'))=CAST(trade_date AS CHAR)""",
        (symbol, dates[0], dates[-1], cutoff.astimezone(BEIJING).replace(tzinfo=None)),
    )
    # 在进程中只整理轻量投影，避免让数据库排序整份行业证据。
    unique = {row["trade_date"]: row for row in sorted(candidates, key=lambda row: (row["observed_at"], row["revision"]))}
    rows = [unique[day] for day in sorted(unique)]
    if not rows or rows[-1]["trade_date"] != dates[-1]:
        return None
    paths: set[str] = set()
    for row in rows:
        path = json.loads(row["member_path"]) if row["member_path"] else None
        if not isinstance(path, str) or ".mapped_members[" not in path:
            return None
        paths.add(path.rsplit(".mapped_members[", 1)[0])
    if len(paths) != 1:
        return None

    path = paths.pop()
    revisions = tuple(row["revision"] for row in rows)
    placeholders = ",".join(["%s"] * len(revisions))
    members = _archive_read(
        f"""SELECT JSON_EXTRACT(evidence_json,%s) AS members
            FROM sector_rotation_daily_archive WHERE revision IN ({placeholders})""",
        (path + ".mapped_members", *revisions),
    )
    names = _archive_read(
        "SELECT JSON_UNQUOTE(JSON_EXTRACT(summary_json,%s)) AS name FROM sector_rotation_daily_archive WHERE revision=%s",
        ("$.boards" + path[1:] + ".name", revisions[-1]),
    )
    if len(members) != len(rows) or not all(member["members"] for member in members) or not names or not names[0]["name"]:
        return None
    common = set.intersection(*(set(json.loads(row["members"])) for row in members))
    if symbol not in common:
        return None
    latest = rows[-1]
    return IndustryMembership(names[0]["name"], _version(latest),
                              tuple(sorted(code for code in common if security_kind(code) == "a_share")),
                              latest["published_at"].replace(tzinfo=BEIJING),
                              tuple(row["trade_date"] for row in rows))


def _return(first: Decimal, last: Decimal) -> Decimal:
    return (last / first - 1) * 100


def _stock_pair(inputs: AnalysisInput, symbol: str, dates: tuple[date, ...]) -> tuple[Decimal, Decimal] | None:
    """收益所用各日均有实际成交且与同一批前复权收盘一致。"""
    bars = inputs.stocks.get(symbol, {})
    if not all((bar := bars.get(day)) is not None and bar.traded for day in dates) or not inputs.verified(symbol, dates):
        return None
    first, last = bars[dates[0]].close, bars[dates[-1]].close
    assert first is not None and last is not None
    return first, last


def _archive_series(inputs: AnalysisInput, symbol: str, dates: tuple[date, ...]) -> PriceSeries | None:
    """以固化的同批日线凭据构建目标价格，不拼接不同复权版本。"""
    basis: _BASIS
    if symbol == BENCHMARK:
        bars = inputs.index
        if not all(day in bars and bars[day].traded for day in dates):
            return None
        source, basis, version = _INDEX_ARCHIVE, "raw", None
        reference = f"review_index_daily/{BENCHMARK}"
    else:
        if _stock_pair(inputs, symbol, dates) is None:
            return None
        bars = inputs.stocks[symbol]
        proof = inputs.matching_proof(symbol, dates)
        assert proof is not None
        source, basis, version = _STOCK_ARCHIVE, "forward_adjusted", proof.read_at.isoformat()
        reference = f"report_price_evidence/{symbol}/{version}"
    points = {}
    for day in dates:
        bar = bars[day]
        assert bar.close is not None
        points[day] = PricePoint(bar.close, Decimal(bar.amount) if positive(bar.amount) else None)
    return PriceSeries(source, basis, points, reference, version)


def _local_raw(symbol: str, dates: tuple[date, ...], known_at: datetime | None) -> PriceSeries | None:
    """读取时间可见且实际发生交易的通达信原始未复权行情。"""
    try:
        path = tdx_day_path(symbol)
        before = path.stat()
        stamp = datetime.fromtimestamp(before.st_mtime, BEIJING)
        if stamp > (known_at or datetime.now(BEIJING)):
            return None
        ref, rows = raw_bars(symbol, dates[0], dates[-1])
        after = path.stat()
        if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
            return None
    except (OSError, ValueError):
        return None
    points = {}
    for day in dates:
        row = rows.get(str(day))
        if row and all(map(positive, row[:5])) and row[2] <= min(row[0], row[3]) <= max(row[0], row[3]) <= row[1]:
            points[day] = PricePoint(Decimal(str(row[3])), Decimal(str(row[5])) if positive(row[5]) else None)
    return PriceSeries("通达信本地原始日线", "raw", points, ref, stamp.isoformat()) if points else None


def _provider_series(frame: pd.DataFrame, metadata: Mapping[str, Any], provider: str,
                     dates: tuple[date, ...]) -> PriceSeries:
    """仅采用交易日历收盘上的有限正价格和真实成交证据。"""
    if metadata.get("basis") != "raw":
        raise MarketReadError("来源未确认未复权价格口径")
    grid = daily_grid(dates)
    bars = numeric_bars(frame, grid, zero_day_check=True)
    points = {}
    for day, (close, volume, amount) in zip(dates, bars[["close", "volume", "amount"]].itertuples(index=False, name=None)):
        if positive(close) and (positive(volume) or positive(amount)):
            points[day] = PricePoint(Decimal(str(close)), Decimal(str(amount)) if positive(amount) else None)
    return PriceSeries(provider, "raw", points, metadata.get("ref"), datetime.now(BEIJING).isoformat())


def _akshare_tencent_series(symbol: str, dates: tuple[date, ...]) -> PriceSeries:
    """复用板块日线已核验的 AkShare 腾讯原价适配器及请求预算。"""
    raw = _read_akshare_tencent(symbol, dates[0], dates[-1])
    points = {day: PricePoint(Decimal(str(raw[day].close_price)), Decimal(str(raw[day].amount)))
              for day in dates if day in raw}
    return PriceSeries("AkShare 腾讯财经", "raw", points, f"stock_zh_a_hist_tx/{symbol}",
                       datetime.now(BEIJING).isoformat())


def _conflicts(previous: PriceSeries, candidate: PriceSeries) -> list[dict[str, Any]]:
    """记录同源口径的重叠端点差异，拒绝把两个供应方拼成一段。"""
    differences = []
    for day in sorted(previous.points.keys() & candidate.points.keys()):
        before = previous.points[day].close
        after = candidate.points[day].close
        if abs(before - after) > Decimal("0.01"):
            differences.append({"date": str(day), previous.source: float(before), candidate.source: float(after)})
    return differences


def _raw_backup(symbol: str, dates: tuple[date, ...], local: PriceSeries | None,
                attempts: list[dict[str, Any]]) -> tuple[PriceSeries | None, bool, str | None]:
    """按已核对的独立提供方整段读取，无除权记录的原价才可比较。"""
    kind = "index" if symbol == BENCHMARK else "stock"
    count = (datetime.now(BEIJING).date() - dates[0]).days + 4
    readers = [("QMT", lambda: _provider_series(*read_qmt_bars(kind, symbol, "1d", count), "QMT", dates))]
    if kind == "stock":
        readers.append(("AkShare 腾讯财经", lambda: _akshare_tencent_series(symbol, dates)))
    readers.append(("东方财富", lambda: _provider_series(
        *read_security_klines(kind, symbol, "1d", dates[0], dates[-1], len(dates)), "东方财富", dates)))
    best = local
    for source, read in readers:
        attempt: dict[str, Any] = {"symbol": symbol, "source": source}
        attempts.append(attempt)
        try:
            candidate = read()
        except (MarketReadError, OSError, ValueError) as error:
            attempt.update(status="unavailable", reason=getattr(error, "reason", str(error)))
            continue
        diff = _conflicts(best, candidate) if best is not None else []
        if diff:
            attempt["price_conflicts"] = diff
        attempt.update(status="insufficient", valid=len(candidate.points), required=len(dates))
        if best is None or (dates[-1] in candidate.points, len(candidate.points)) > (
                dates[-1] in best.points, len(best.points)):
            best = candidate
        if len(candidate.points) != len(dates):
            continue
        if diff:
            return candidate, False, f"{symbol} 的行情备源有未解释的收盘价差异，暂不能计算区间涨跌。"
        if kind == "stock":
            try:
                actions = _fetch_security_records([symbol], dates[0], dates[-1]).get(symbol, {}).get("actions")
            except (OSError, ValueError) as error:
                actions = None
                attempt["corporate_action_error"] = str(error)
            attempt["corporate_action_check"] = {"source": "通达信除权记录", "actions": actions}
            if actions != []:
                attempt["status"] = "raw_price_only"
                return candidate, False, f"{symbol} 的区间除权情况无法支持直接比较原始收盘价。"
        attempt["status"] = "used"
        return candidate, True, None
    return best, False, f"{symbol} 缺少可独立核对同窗收盘与涨跌的整段备源。"


def _price_evidence(series: PriceSeries, symbol: str, dates: tuple[date, ...], *,
                    usable: bool, raw_close: Decimal | None) -> PriceEvidence:
    """使用实际数据保留可复算字段，未核实的收益与原价分别置空。"""
    last = series.points.get(dates[-1])
    value = float(_return(series.points[dates[0]].close, last.close)) if usable and last else None
    close = last.close if last and series.basis == "raw" else raw_close
    return {"symbol": symbol, "source": series.source, "basis": series.basis,
            "dates": [str(day) for day in dates],
            "closes": [float(series.points[day].close) if day in series.points else None for day in dates],
            "close": float(close) if close is not None else None,
            "amount_cny": float(last.amount_cny) if last and last.amount_cny is not None else None,
            "return_pct": value, "reference": series.reference, "data_version": series.data_version}


def _prices(inputs: AnalysisInput, symbol: str, dates: tuple[date, ...], known_at: datetime | None, local_only: bool,
            attempts: list[dict[str, Any]], gaps: list[str]) -> PriceEvidence | None:
    archive = _archive_series(inputs, symbol, dates)
    local = _local_raw(symbol, dates, known_at) if symbol != BENCHMARK else None
    raw_last = local.points.get(dates[-1]) if local else None
    attempts.append({"symbol": symbol, "source": _INDEX_ARCHIVE if symbol == BENCHMARK else _STOCK_ARCHIVE,
                     "status": "used" if archive else "insufficient"})
    if archive:
        return _price_evidence(archive, symbol, dates, usable=True, raw_close=raw_last.close if raw_last else None)
    if local_only or known_at is not None:
        gaps.append(f"{symbol} 缺少所问窗口内可核对的同批收盘与涨跌凭据。")
        return _price_evidence(local, symbol, dates, usable=False, raw_close=None) if local else None
    series, usable, reason = _raw_backup(symbol, dates, local, attempts)
    if reason:
        gaps.append(reason)
    return _price_evidence(series, symbol, dates, usable=usable, raw_close=None) if series and series.points else None


def _peer_evidence(inputs: AnalysisInput, cohort: IndustryMembership, symbol: str,
                   dates: tuple[date, ...]) -> dict[str, Any]:
    others = set(cohort.members) - {symbol}
    values = {peer: _return(*pair) for peer in sorted(others) if (pair := _stock_pair(inputs, peer, dates)) is not None}
    valid, total = len(values), len(others)
    up = sum(value > 0 for value in values.values())
    down = sum(value < 0 for value in values.values())
    ready = valid >= MIN_PEERS and valid >= total * COVERAGE_MIN_RATIO
    return {"industry": cohort.industry, "version": cohort.version, "published_at": cohort.published_at.isoformat(),
            "mapping_dates": [str(day) for day in cohort.mapping_dates], "dates": [str(day) for day in dates],
            "source": "历史行业名册与通达信同批前复权", "valid": valid, "total": total,
            "coverage": valid / total if total else None, "up": up, "down": down, "flat": valid - up - down,
            "return_pct": float(sum(values.values(), Decimal(0)) / valid) if ready else None}


def _breadth(inputs: AnalysisInput, first: date, end: date, *, single_day: bool) -> dict[str, Any] | None:
    """核对同一起止日的全市场实际样本及是否具有代表性。"""
    candidates = [code for code, bars in inputs.stocks.items() if security_kind(code) == "a_share"
                  and any(bars[day].traded for day in (first, end) if day in bars)]
    values = [_return(*pair) for code in candidates if (pair := _stock_pair(inputs, code, (first, end))) is not None]
    valid = len(values)
    if not valid:
        return None
    up, down = (sum(value > 0 for value in values), sum(value < 0 for value in values))
    representative = (valid >= len(candidates) * COVERAGE_MIN_RATIO
                      and not inputs.failures & {"stocks", "counts", "proofs"}
                      and all(session_coverage(inputs.days, day, inputs.counts).ready for day in (first, end)))
    return {"dates": [str(first), str(end)], "up": up, "down": down, "flat": valid - up - down,
            "valid": valid, "total": len(candidates), "up_pct": up * 100 / valid, "down_pct": down * 100 / valid,
            "representative": representative,
            "label": ("普涨" if single_day and representative and up / valid >= BROAD_UP_RATIO else
                      "普跌" if single_day and representative and down / valid >= BROAD_UP_RATIO else None)}


def _assessment(stock: PriceEvidence | None, benchmark: PriceEvidence | None, peers: dict[str, Any] | None,
                single_day: bool) -> dict[str, Any]:
    """以未取整差值的绝对值分档，保留带符号的两段比较。"""
    move = stock["return_pct"] if stock else None
    market = benchmark["return_pct"] if benchmark else None
    group = peers["return_pct"] if peers else None
    stock_diff = Decimal(str(move)) - Decimal(str(group)) if move is not None and group is not None else None
    industry_diff = Decimal(str(group)) - Decimal(str(market)) if group is not None and market is not None else None
    threshold = 1 if single_day else 2
    code = "unverified"
    if stock_diff is not None and abs(stock_diff) >= threshold:
        code = "stock_divergence"
    elif move is not None and group is not None and market is not None and peers:
        follow_group = (move * group > 0 and peers["valid"] > 0
                        and peers["up" if group > 0 else "down"] > peers["valid"] / 2)
        assert industry_diff is not None
        if follow_group and abs(industry_diff) >= threshold:
            code = "industry_follow"
        elif follow_group and market * group > 0:
            code = "broad_follow"
        else:
            code = "mixed"
    return {"code": code, "industry_vs_market_pp": float(industry_diff) if industry_diff is not None else None,
            "stock_vs_peers_pp": float(stock_diff) if stock_diff is not None else None,
            "threshold_pp": threshold}


def read_stock_move_market(symbol: str, dates: tuple[date, ...], *, known_at: datetime | None,
                           local_only: bool) -> dict[str, Any]:
    """收盘取证。目标日期可略过已经证实的停牌，指数和同行统一按市场日历比较。"""
    result: dict[str, Any] = {"stock": None, "benchmark": None, "peers": None, "breadth": None,
                              "assessment": _assessment(None, None, None, len(dates) == 2), "attempts": [], "gaps": []}
    if len(dates) < 2 or tuple(sorted(set(dates))) != dates:
        raise ValueError("行情窗口须有递增的基期和末期交易日")
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("行情截止时点需要带时区")
    now = datetime.now(BEIJING)
    cutoff = min(now, known_at.astimezone(BEIJING)) if known_at is not None else now
    if datetime.combine(dates[-1], POSTCLOSE_START, BEIJING) > cutoff:
        result["gaps"].append(f"{dates[-1]} 收盘尚未进入所问时点的可见范围。")
        return result
    try:
        calendar = get_calendar().verified_days()
        history = calendar.through(dates[-1])
    except ValueError:
        result["gaps"].append("可信交易日历未覆盖所问收盘区间。")
        return result
    if calendar.source != VERIFIED_SOURCE or any(day not in history for day in dates):
        result["gaps"].append("可信交易日历未覆盖所问收盘区间。")
        return result
    start_idx = history.index(dates[0])
    window = history[start_idx:]
    visible = cutoff if known_at is not None else None
    data = load_analysis_input(history[max(0, start_idx - 5):], market_sessions=len(window),
                               include_industry=False, known_by=visible)
    attempts, gaps = result["attempts"], result["gaps"]
    stock = _prices(data, symbol, dates, visible, local_only, attempts, gaps)
    benchmark = _prices(data, BENCHMARK, window, visible, local_only, attempts, gaps)
    breadth = _breadth(data, window[0], window[-1], single_day=len(window) == 2)
    try:
        industry = _historical_industry(symbol, window, cutoff)
    except (MySQLError, ValueError):
        industry = None
    peers = _peer_evidence(data, industry, symbol, window) if industry else None
    if peers is None:
        gaps.append("缺少该窗口内可核实的历史行业名册，暂不能判断同行相对表现。")
    elif peers["return_pct"] is None:
        gaps.append(f"{peers['industry']} 同行的可比收盘样本只有 {peers['valid']}/{peers['total']} 只，暂不能确认行业比较。")
    result.update(stock=stock, benchmark=benchmark, peers=peers, breadth=breadth,
                  assessment=_assessment(stock, benchmark, peers, len(window) == 2))
    return result
