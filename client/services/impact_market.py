"""Spec 119 只读市场观察以可信日历及证据截止时间解析视图。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from client.services.report_dates import BEIJING, POSTCLOSE_START, PREOPEN_END


@dataclass(frozen=True)
class Observation:
    """本次市场读取的交易日及已锁定的时点。"""

    trade_date: date
    mode: str
    known_at: datetime
    current_schedule: bool
    today: date

    @property
    def schedule_days(self) -> tuple[date, date]:
        """提供半开区间，保留当前与历史的排期范围。"""
        if self.current_schedule:
            return self.today, self.today + timedelta(days=7)
        return self.trade_date, self.trade_date + timedelta(days=1)




def resolve_observation(days: tuple[date, ...], *, now: datetime, date_filter: str = "",
                        mode: str = "", known_at: str = "") -> Observation:
    """验证显式交易日，按实际查询时点推导默认交易日与模式。"""
    if now.tzinfo is None or mode not in ("", "daily", "intraday") or not days:
        raise ValueError("查询模式或可信交易日历无效")
    local_now = now.astimezone(BEIJING)
    cutoff = datetime.fromisoformat(known_at) if known_at else local_now
    if cutoff.tzinfo is None or cutoff > local_now:
        raise ValueError("证据截止需要已到达的带时区时间")
    cutoff = cutoff.astimezone(BEIJING)
    if date_filter:
        day = date.fromisoformat(date_filter)
        index = bisect_left(days, day)
        if day.isoformat() != date_filter or index == len(days) or days[index] != day or day > cutoff.date():
            raise ValueError("所选日期须为已到达的可信交易日")
    else:
        index = bisect_right(days, cutoff.date()) - 1
        if index >= 0 and days[index] == cutoff.date() and (
            cutoff.time() < PREOPEN_END or (mode == "daily" and cutoff.time() < POSTCLOSE_START)
        ):
            index -= 1
        if index < 0 or cutoff.date() > days[-1] + timedelta(days=7):
            raise ValueError("交易日历未核验所需时点")
        day = days[index]
    if not mode:
        mode = ("intraday" if day == cutoff.date() and PREOPEN_END <= cutoff.time() < POSTCLOSE_START
                else "daily")
    return Observation(day, mode, cutoff, not date_filter and not known_at, local_now.date())


def _intraday_market(rotation: dict) -> dict:
    """读取以真实成交为依据的同批大盘快照。"""
    metrics = rotation.get("coverage", {}).get("impact_market")
    benchmark = rotation.get("benchmark")
    reason = rotation.get("reason")
    if not metrics:
        reason = "该盘中归档仅保留原轮动口径，大盘真实成交家数和成交额缺少证据"
    breadth_ready = bool(metrics and metrics["candidate_count"] and metrics["amount_valid_count"]
                         and metrics["valid_count"] * 10 >= metrics["candidate_count"] * 9)
    return {"status": "ready" if breadth_ready and benchmark else "partial" if benchmark or metrics else "unavailable",
            "reason": reason if not breadth_ready else None, "breadth": metrics, "benchmark": benchmark,
            "as_of": rotation.get("as_of"), "published_at": rotation.get("published_at"),
            "source": "国金 QMT 全市场同批报价", "slot": rotation["slot"],
            "version": rotation.get("published_at")}


def _daily_market(selection: Observation, days: tuple[date, ...]) -> dict:
    """复用同批价格凭据和 Spec 112 两日覆盖，分别核对家数和金额。"""
    from decimal import Decimal

    from client.services.impact_storage import digest
    from client.services.kline_probe import COVERAGE_MIN_RATIO
    from client.services.report_analysis import BENCHMARK, positive
    from client.services.report_dates import session_coverage
    from client.services.report_market_data import load_analysis_input

    day = selection.trade_date
    if len(days) < 2:
        return {"status": "unavailable", "reason": "日历未覆盖前一交易日"}
    pair = days[-2:]
    source = load_analysis_input(days, known_by=selection.known_at, include_industry=False, market_sessions=2)
    amount = Decimal(0)
    amounts = up = down = flat = no_benchmark = no_trade = missing = 0
    proofs = []
    for code, bars in source.stocks.items():
        previous = bars.get(pair[0])
        current = bars.get(day)
        if current is None:
            missing += 1
            continue
        if current.volume == 0:
            no_trade += 1
            continue
        if not current.traded:
            missing += 1
            continue
        if positive(current.amount):
            amount += Decimal(current.amount)
            amounts += 1
        proof = source.matching_proof(code, pair)
        if not previous or not previous.traded or proof is None:
            no_benchmark += 1
        else:
            proofs.append(proof.read_at)
            up += current.close > previous.close
            down += current.close < previous.close
            flat += current.close == previous.close
    count = up + down + flat
    total = len(source.stocks)
    available = bool(count or amounts)
    enough = (total and count >= total * COVERAGE_MIN_RATIO and
              all(session_coverage(days, d, source.counts).ready for d in pair) and not source.failures)
    index = [source.index.get(d) for d in pair]
    benchmark = None
    if all(bar and bar.traded for bar in index):
        benchmark = {"code": BENCHMARK, "name": "沪深 300", "source": "通达信日线",
                     "return_pct": float((index[1].close / index[0].close - 1) * 100)}
    metrics = {"up_count": up if count else None, "down_count": down if count else None,
               "flat_count": flat if count else None, "valid_count": count, "candidate_count": total,
               "zero_trade_count": no_trade, "no_base_count": no_benchmark, "missing_count": missing,
               "amount_cny": float(amount) if amounts else None, "amount_valid_count": amounts}
    last_proof = max(proofs).isoformat() if proofs else None
    return {"status": "ready" if enough and benchmark and amounts else "partial" if available or benchmark else "unavailable",
            "reason": None if enough and benchmark and amounts else "同日价格、基准或成交额覆盖不足",
            "breadth": metrics, "benchmark": benchmark,
            "as_of": datetime.combine(day, POSTCLOSE_START, BEIJING).isoformat(),
            "published_at": last_proof, "version": digest((str(day), metrics, last_proof, benchmark))[:24],
            "source": "通达信日线及同批前复权凭据"}


def _board_funds(day: date, group: str, board: dict, cutoff: datetime) -> dict:
    """从东方财富板块资金不可变归档匹配同日同一板块。"""
    from client.services.sector_rotation_fund_archive import read_fund_windows

    frame = read_fund_windows((day,), group, 1, cutoff=cutoff, published_only=True).get(day, {})
    rows = [row for row in frame.get("rows", []) if row["board_id"] == board["board_id"]]
    if not rows and group == "industry":
        rows = [row for row in frame.get("rows", []) if row["name"] == board["name"]]
    row = rows[0] if len(rows) == 1 else {}
    amount = row.get("net_inflow_cny")
    large, super_large = row.get("large_net_inflow_cny"), row.get("super_large_net_inflow_cny")
    return {"status": "ready" if all(value is not None for value in (amount, large, super_large)) else
            "partial" if amount is not None else "unavailable",
            "reason": None if large is not None and super_large is not None else
            "该版本未取得大单和超大单分项" if amount is not None else "所选板块没有同日已核验的资金归档",
            "net_inflow_cny": amount, "large_net_inflow_cny": large, "super_large_net_inflow_cny": super_large,
            "version": frame.get("version"), "observed_at": frame.get("observed_at"),
            "coverage": frame.get("coverage"), "evidence_link": row.get("evidence_link")}


def read_market_observation(*, scope: str = "market", board_id: str = "", trade_date: str = "",
                            mode: str = "", known_at: str = "") -> dict:
    """以固定截止时间读取市场行情、新闻和排期，查询不采集外部数据。"""
    from json import loads
    from urllib.parse import urlencode

    from client.services.impact_news_archive import read_impact_news
    from client.services.impact_schedule import read_impact_schedule
    from client.services.impact_storage import json_text
    from client.services.sector_rotation import query_sector_rotation
    from client.services.sector_rotation_intraday import read_intraday
    from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

    if scope not in ("market", "industry", "concept") or (scope == "market" and board_id):
        raise ValueError("观察对象须为大盘、行业或重点概念")
    calendar = get_calendar().verified_days()
    if calendar.source != VERIFIED_SOURCE:
        raise ValueError("观察日期缺少可信交易日历")
    selection = resolve_observation(calendar.days, now=datetime.now(BEIJING), date_filter=trade_date,
                                    mode=mode, known_at=known_at)
    day = selection.trade_date
    cutoff = selection.known_at
    choices: list[dict] = []
    board = None
    funds = None
    if selection.mode == "daily" and cutoff < datetime.combine(day, POSTCLOSE_START, BEIJING):
        market = {"status": "unavailable", "reason": "证据截止时点尚未收盘"}
    elif scope == "market" and selection.mode == "daily":
        market = _daily_market(selection, calendar.through(day))
    else:
        group = "industry" if scope == "market" else scope
        rotation = (read_intraday(day, group, "", "", None, now=cutoff, calendar=calendar)
                    if selection.mode == "intraday" else query_sector_rotation(
                        trade_date=str(day), group=group, window=1, limit=None, include_momentum=False, cutoff=cutoff))
        if scope == "market":
            market = _intraday_market(rotation)
        else:
            choices = [{"board_id": row["board_id"], "name": row["name"]} for row in rotation["rows"]]
            board = next((row for row in rotation["rows"] if row["board_id"] == board_id), None)
            if board and selection.mode == "daily":
                funds = _board_funds(day, scope, board, cutoff)
            market = {key: rotation.get(key) for key in (
                "status", "reason", "benchmark", "as_of", "published_at", "coverage", "version", "slot")}
            market["source"] = (rotation.get("coverage") or {}).get("source")
            if board_id and not board:
                market.update(status="unavailable", reason="所选日期和时点没有该板块的可核验归档")
            elif board and (board.get("return_pct") is None or board.get("excess_pp") is None):
                market.update(status="partial", reason="板块或同口径沪深 300 收益缺失")
    link = "/impact-factors?" + urlencode({key: value for key, value in (
        ("scope", scope), ("board_id", board_id), ("date", day), ("mode", selection.mode),
        ("known_at", cutoff.isoformat())) if value})
    news = read_impact_news(day, cutoff) if scope == "market" else {
        "status": "unavailable", "reason": "板块关联证据尚未接入，可在大盘查看公开快讯", "items": []}
    return loads(json_text({"scope": scope, "board_id": board_id or None, "trade_date": str(day),
                            "mode": selection.mode, "known_at": cutoff.isoformat(),
                            "current_schedule": selection.current_schedule, "market": market,
                            "boards": choices, "board": board, "funds": funds,
                            "news": news, "schedule": read_impact_schedule(selection),
                            "evidence_link": link}))
