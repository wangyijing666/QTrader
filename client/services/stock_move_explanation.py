"""按交易日和可见时点组织个股涨跌的只读取证。"""
from __future__ import annotations

from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime, time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pymysql import MySQLError

from client.infra import execution_evidence as observe
from client.services.db_pool import execute_query
from client.services.market_read_budget import MarketReadError
from client.services.report_analysis import security_kind
from client.services.report_dates import BEIJING, POSTCLOSE_START, PREOPEN_END, closed_trade_window
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

TOOL = "explain_stock_move"
_MAX_SESSIONS = 20


class StockMoveInput(BaseModel):
    """个股涨跌解读的公开条件。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: Annotated[str, Field(min_length=1, max_length=32, description="一只沪深 A 股的证券代码或准确简称")]
    trade_date: date | None = Field(None, description="所问交易日或区间终点，YYYY-MM-DD")
    start_date: date | None = Field(None, description="明确从某日收盘开始的起点，需要同时指定终点")
    sessions: Annotated[int, Field(ge=1, le=_MAX_SESSIONS, strict=True)] | None = Field(
        None, description="从终点倒推的交易日数，默认 1，和 start_date 互斥")
    known_at: Annotated[str, Field(min_length=10, max_length=40)] | None = Field(
        None, description="仅使用该时点已经可见的资料，日期或带时区的精确时刻")
    source_mode: Literal["auto", "local"] = Field("auto", description="用户限定只查本地时填 local")
    claim: Annotated[str, Field(min_length=1, max_length=240)] | None = Field(
        None, description="用户点名要核对的消息、公告编号或传闻")
    include_resumption: bool = Field(False, description="用户要求同时解释已发生的相邻停牌和复牌时开启")

    @model_validator(mode="after")
    def check_window(self) -> StockMoveInput:
        """校验明确区间和倒推窗口的组合。"""
        if self.start_date is not None and (
            self.trade_date is None or self.start_date >= self.trade_date or self.sessions is not None
        ):
            raise ValueError("明确的收盘区间需要不同的起止日，且不能同时指定倒推天数。")
        return self


def now_beijing() -> datetime:
    """固定本轮观察时钟。"""
    return datetime.now(BEIJING)


def _security(value: str) -> tuple[str, str]:
    from client.services.data_source import normalize_stock_code

    code = normalize_stock_code(value)
    if code and (not code.endswith((".SH", ".SZ")) or security_kind(code) != "a_share"):
        raise ValueError("请指定一只沪深 A 股。")
    try:
        rows = execute_query("SELECT stock_code,stock_name FROM trade_stock WHERE "
                             + ("stock_code=%s" if code else "stock_name=%s") + " LIMIT 2", (code or value,))
    except MySQLError:
        if code:
            return code, code
        raise ValueError("本机证券目录暂不可用，请使用股票代码。") from None
    if len(rows) == 1:
        code = str(rows[0]["stock_code"])
        if code.endswith((".SH", ".SZ")) and security_kind(code) == "a_share":
            return code, str(rows[0].get("stock_name") or code)
    if code and not rows:
        return code, code
    raise ValueError("请确认需要解读的沪深 A 股名称或证券代码。")


def _cutoff(value: str | None, now: datetime) -> datetime | None:
    if value is None:
        return None
    if len(value) == 10:
        day = date.fromisoformat(value)
        if day <= now.date():
            return min(now, datetime.combine(day, time.max, BEIJING))
    else:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is not None and stamp <= now:
            return stamp.astimezone(BEIJING)
    raise ValueError("请提供已经到达的可见截止日期，精确时点需带时区。")


def _window(query: StockMoveInput, calendar: VerifiedTradingDays, now: datetime,
            known_at: datetime | None) -> tuple[date, ...]:
    if calendar.source != VERIFIED_SOURCE:
        raise ValueError("当前交易日历缺少可信来源。")
    asked = query.trade_date
    if asked and asked > now.date():
        raise ValueError(f"{asked} 尚未到达。")
    bound = known_at or now
    end = asked or closed_trade_window(bound.date(), 1, now=bound, calendar=calendar)[-1]
    available = calendar.through(end)
    dates = (available[bisect_left(available, query.start_date):] if query.start_date is not None
             else available[-((query.sessions or 1) + 1):])
    if query.start_date is not None and dates[0] != query.start_date:
        raise ValueError(f"{query.start_date} 没有可比较的收盘端点。")
    expected = (query.sessions or 1) + 1
    if not 2 <= len(dates) <= _MAX_SESSIONS + 1 or (query.start_date is None and len(dates) != expected):
        raise ValueError("所选区间需有 1 至 20 次可比较的收盘涨跌。")
    return dates


def _read_evidence(symbol: str, name: str, start: date, observation_end: datetime, *, now: datetime,
                   known_at: datetime | None, local_only: bool, claim: str | None,
                   window_start: datetime) -> dict[str, Any]:
    from client.services.stock_move_evidence import read_stock_move_evidence

    return read_stock_move_evidence(symbol, name, start, observation_end, now=now, known_at=known_at,
                                    local_only=local_only, claim=claim, window_start=window_start)


def _read_market(symbol: str, dates: tuple[date, ...], *, known_at: datetime | None,
                 local_only: bool) -> dict[str, Any]:
    from client.services.stock_move_market import read_stock_move_market

    return read_stock_move_market(symbol, dates, known_at=known_at, local_only=local_only)


def _end(day: date) -> datetime:
    return datetime.combine(day, POSTCLOSE_START, BEIJING)


def _empty_market(reason: str) -> dict[str, Any]:
    return {"stock": None, "benchmark": None, "peers": None, "breadth": None,
            "assessment": {"code": "unverified", "industry_vs_market_pp": None, "stock_vs_peers_pp": None},
            "gaps": [reason], "attempts": []}


def _empty_evidence(reason: str) -> dict[str, Any]:
    return {"events": [], "after_close": [], "claim_result": None, "resumption": None, "excluded": {},
            "attempts": [],
            "coverage": {part: {"status": "unavailable", "complete": False, "reason": reason}
                         for part in ("official", "news")}}


def _company_evidence(query: StockMoveInput, symbol: str, name: str, dates: tuple[date, ...],
                      calendar: VerifiedTradingDays, now: datetime, known_at: datetime | None) -> dict[str, Any]:
    first = bisect_left(calendar.days, dates[1])
    since = calendar.days[max(0, first - 3)]
    start = datetime.combine(dates[1], PREOPEN_END, BEIJING)
    end = min(_end(dates[-1]), known_at or now)
    try:
        result = _read_evidence(symbol, name, since, end, now=now, known_at=known_at,
                                local_only=query.source_mode == "local", claim=query.claim, window_start=start)
    except (MarketReadError, MySQLError, OSError):
        return _empty_evidence("本轮公告及新闻读取未完成。")
    if known_at is not None:
        return {**result, "after_close": []}
    return result


def _market_evidence(symbol: str, dates: tuple[date, ...], bound: datetime,
                     known_at: datetime | None, local_only: bool) -> dict[str, Any]:
    if _end(dates[-1]) > bound:
        return _empty_market(f"截至 {bound.isoformat(sep=' ', timespec='minutes')}，"
                             f"{dates[-1]} 的收盘值尚不可见，缺少同窗收盘比较。")
    try:
        return _read_market(symbol, dates, known_at=known_at, local_only=local_only)
    except (MarketReadError, MySQLError, OSError):
        return _empty_market("本轮行情读取未完成，保留已查公告及新闻依据。")


def _resumption_pair(evidence: dict[str, Any], asked: date, calendar: VerifiedTradingDays,
                     bound: datetime) -> tuple[date, ...] | None:
    event = evidence.get("resumption") or {}
    if not event.get("suspended_on") or not event.get("resumed_on"):
        return None
    paused, resumed = (date.fromisoformat(event[key]) for key in ("suspended_on", "resumed_on"))
    if asked not in {paused, resumed} or not paused < resumed or _end(resumed) > bound:
        return None
    previous = calendar.through(paused)
    if len(previous) < 2 or resumed not in calendar.days:
        return None
    return previous[-2], resumed


def explain_stock_move(symbol: str, trade_date: str | None = None, start_date: str | None = None,
                       sessions: int | None = None, known_at: str | None = None,
                       source_mode: Literal["auto", "local"] = "auto", claim: str | None = None,
                       include_resumption: bool = False) -> dict[str, Any]:
    """解读一只沪深 A 股的收盘涨跌，计算同期大盘和同行对照，核查可见公告与新闻。

    适用：问个股为什么涨跌、是否有独立走势、点名的公告能否解释收盘变化。单查价格或技术指标用对应指标工具。
    trade_date 与 known_at 分别限定观察日和证据可见时间。回执区分行情事实、公开线索及缺口。
    """
    now = now_beijing()
    try:
        query = StockMoveInput.model_validate({"symbol": symbol, "trade_date": trade_date, "start_date": start_date,
                                               "sessions": sessions, "known_at": known_at, "source_mode": source_mode,
                                               "claim": claim, "include_resumption": include_resumption})
        cutoff = _cutoff(query.known_at, now)
        code, name = _security(query.symbol)
    except (ValidationError, ValueError) as error:
        reason = "请核对沪深股票、日期范围及可见截止。" if isinstance(error, ValidationError) else str(error)
        return {"status": "needs_clarification", "reason": reason, "gaps": [reason]}
    try:
        calendar = get_calendar().verified_days()
        dates = _window(query, calendar, now, cutoff)
    except (IndexError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else "交易日历未覆盖所问的收盘区间。"
        return {"status": "unavailable", "symbol": code, "name": name, "requested_date": trade_date,
                "reason": reason, "gaps": [reason]}

    bound = cutoff or now
    requested = dates[-1]
    local = query.source_mode == "local"
    suspended: str | None = None
    resumed: str | None = None
    if query.include_resumption:
        evidence = _company_evidence(query, code, name, dates, calendar, now, cutoff)
        event = evidence.get("resumption") or {}
        if event.get("suspended_on") == requested.isoformat():
            suspended = event["suspended_on"]
        if pair := _resumption_pair(evidence, requested, calendar, bound):
            suspended = event["suspended_on"]
            resumed = event["resumed_on"]
            dates = pair
            evidence = _company_evidence(query, code, name, dates, calendar, now, cutoff)
            market = _market_evidence(code, dates, bound, cutoff, local)
        else:
            market = (_empty_market(f"{requested} 已停牌，暂无截止前可核验的复牌收盘。") if suspended else
                      _market_evidence(code, dates, bound, cutoff, local))
    else:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="stock-move") as pool:
            market_read = pool.submit(copy_context().run, _market_evidence, code, dates, bound, cutoff, local)
            company_read = pool.submit(copy_context().run, _company_evidence,
                                       query, code, name, dates, calendar, now, cutoff)
            market, evidence = market_read.result(), company_read.result()
        if (evidence.get("resumption") or {}).get("suspended_on") == requested.isoformat():
            suspended = requested.isoformat()

    coverage = evidence.get("coverage") or {}
    gaps = [*market.get("gaps", [])]
    for part, label in (("official", "公告"), ("news", "新闻")):
        state = coverage.get(part) or {}
        if not state.get("complete"):
            gaps.append(f"{label}覆盖待核实。{state.get('reason') or ''}")
    comparable = all((market.get(key) or {}).get("return_pct") is not None
                     for key in ("stock", "benchmark", "peers"))
    has_evidence = (any(market.get(key) for key in ("stock", "benchmark", "peers", "breadth"))
                    or bool(evidence.get("events") or evidence.get("after_close")
                            or evidence.get("claim_result") or suspended))
    status = "complete" if comparable and not gaps else "partial" if has_evidence else "unavailable"
    result = {"status": status, "symbol": code, "name": name, "trade_date": dates[-1].isoformat(),
              "requested_date": requested.isoformat(), "start_date": dates[0].isoformat(),
              "known_at": cutoff.isoformat() if cutoff else None, "as_of": min(bound, _end(dates[-1])).isoformat(),
              "suspended_on": suspended, "resumed_on": resumed, "market": market, "evidence": evidence,
              "gaps": list(dict.fromkeys(gaps))}
    observe.record("stock_move.evidence", {key: result[key] for key in (
        "symbol", "requested_date", "trade_date", "known_at", "as_of", "status", "gaps")}, label="个股涨跌解读证据边界")
    return result
