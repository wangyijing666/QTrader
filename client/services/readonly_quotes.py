"""按标的选取 QMT 和公开备源报价，供只读接口共用。"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Any, Callable

from pymysql.err import MySQLError

from client.infra import execution_evidence as observe
from client.services.data_source import DataSource, normalize_stock_code
from client.services.market_public_quotes import sina_quotes, tencent_quotes
from client.services.market_quote_time import (
    BEIJING, TRADING_SESSIONS, VERIFIED_CLOSE, latest_started_trade_date, qualify_quote, quote_context, quote_timestamp,
)
from client.services.market_read_budget import (
    MarketReadError, public_source_excluded, read_public_capability, within_read_budget,
)
from client.services.market_review import INDEX_CODES
from client.services.plan_conditions import positive_decimal
from client.services.qmt_fallback import archived_daily_closes
from client.services.trading_calendar import TradingCalendar, get_calendar

Provider = Callable[[list[str], float], dict[str, dict]]
PRIMARY = "qmt_shared"
_HISTORY = "tdx_file"
_PUBLIC_QUOTES = frozenset({"tencent", "sina"})
_INDEX_NAMES = dict(INDEX_CODES)
_MESSAGES = {
    "qmt_disabled": "QMT 已停用",
    "quote_source_unavailable": "实时行情数据源未连接或读取失败",
    "connection_error": "行情工具连接中断，请检查数据源连接后重试",
    "quote_unavailable": "未找到标的的有效报价",
    "quote_symbol_mismatch": "行情响应标的不匹配",
    "quote_price_invalid": "行情价格无效",
    "source_timeout": "行情源请求超时",
    "source_rate_limited": "行情源限制了查询频率",
    "source_busy": "行情源当前繁忙",
    "source_excluded": "行情源多次无法验证，已停止使用",
}


def quote_error(reason: str, code: str | None = None) -> str:
    """显示适于页面和工具的取数失败文本。"""
    if reason == "quote_unavailable" and code:
        return f"未找到 {code} 的行情数据"
    return _MESSAGES.get(reason, "行情数据暂不可用")


def missing_quote(batch: dict[str, Any], code: str) -> dict[str, Any]:
    """保留没有可展示报价时的原因和独立市场状态。"""
    reason = batch["missing_reasons"].get(code, "quote_unavailable")
    status = ("missing" if reason in {"quote_unavailable", "quote_symbol_mismatch", "quote_price_invalid"}
              else "source_unavailable")
    return {"code": code, "source": PRIMARY, "as_of": None, "trade_date": None,
            "checked_at": batch["checked_at"], "market_open": batch["market_open"],
            "status": status, "reason_code": reason}


def _code(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return normalize_stock_code(value) or value.strip().upper()


def _checked(row: Any, code: str, provider: str, context: dict[str, Any]) -> tuple[dict | None, str]:
    if row is None:
        return None, "quote_unavailable"
    if not isinstance(row, dict) or _code(row.get("code")) != code:
        return None, "quote_symbol_mismatch"
    price = row.get("last_price")
    if type(price) not in (int, float) or not isfinite(price) or not 0 < price < 1e9:
        return None, "quote_price_invalid"
    current = qualify_quote({**row, "code": code, "source": provider}, context)
    if index_name := _INDEX_NAMES.get(code):
        current.update(name=index_name, instrument_kind="index")
    return current, current["reason_code"] or "quote_unavailable"


def _reference_key(row: dict, target_date: str | None) -> tuple[int, str, str]:
    day = row.get("trade_date") or ""
    stamp = row.get("as_of") or ""
    rank = (3 if stamp else 2) if day == target_date else (1 if stamp else 0)
    return rank, day, stamp


def _can_verify_close(row: dict[str, Any], day: date | None, now: datetime) -> bool:
    """只对已收盘目标日且带同日网页时点的腾讯参考报价核对收盘价。"""
    if (day is None or row.get("status") != "unknown_time" or row.get("source") != "tencent"
            or row.get("market_open") is not False or row.get("trade_date") != day.isoformat()):
        return False
    closing = datetime.combine(day, TRADING_SESSIONS[-1][1], BEIJING)
    updated = quote_timestamp(row.get("source_updated_at"))
    return updated is not None and updated.date() == day and closing <= updated <= now


def refresh_quote_status(row: dict, now: datetime | None = None) -> dict:
    """共享快照再次推送时，用原始时点重新校验。"""
    now = now or datetime.now(BEIJING)
    calendar = get_calendar()
    context = quote_context(now, calendar)
    source = row.get("source") or PRIMARY
    if source in _PUBLIC_QUOTES and public_source_excluded(source, "quotes"):
        return {"code": row.get("code"), **context, "source": source, "as_of": None, "trade_date": None,
                "status": "source_unavailable", "reason_code": "source_excluded"}
    if "last_price" not in row:
        return {**row, **context}
    current = qualify_quote(row, context)
    if (row.get("status") == VERIFIED_CLOSE and isinstance(proof := row.get("close_verification"), dict)
            and proof.get("trade_date") == row.get("trade_date") and current["market_open"] is False
            and _can_verify_close(current, latest_started_trade_date(now, calendar), now)):
        return {**current, "status": VERIFIED_CLOSE, "reason_code": None, "close_verification": proof}
    if row.get("status") == "stale" and current["status"] == "live":
        return {**current, "status": "stale", "reason_code": row.get("reason_code")}
    return current


@dataclass(frozen=True, slots=True)
class _CloseCheck:
    """保存在途读取的收盘核验输入和结果，供等候方归档。"""

    inputs: dict[str, Any]
    results: dict[str, dict[str, str | bool | None]] | None = None
    error_code: str | None = None


class QuoteReader:
    """共享在途查询、按标的补取并限制每次查询的总等待。"""

    def __init__(self, providers: tuple[tuple[str, Provider], ...], *,
                 clock: Callable[[], datetime] = lambda: datetime.now(BEIJING),
                 calendar: Callable[[], TradingCalendar] = get_calendar,
                 budget: float = 3.5, history: Provider | None = None,
                 closing_prices: Callable[[list[str], date], dict[str, Decimal]] | None = None) -> None:
        self._providers = providers
        self._history = history
        self._closing_prices = closing_prices
        self._clock = clock
        self._calendar = calendar
        self._budget = budget
        self._lock = Lock()
        self._pending: dict[tuple[int, tuple[str, ...]], Future[tuple[dict[str, Any], _CloseCheck | None]]] = {}
        self._last: OrderedDict[tuple[int, str], dict] = OrderedDict()
        self._paused: dict[str, tuple[float, str]] = {}

    def read(self, source: DataSource, codes: list[str]) -> dict[str, Any]:
        """读取报价及逐标的缺失原因。"""
        symbols = tuple(dict.fromkeys(filter(None, (_code(code) for code in codes))))
        key = (id(source), symbols)
        with self._lock:
            pending = self._pending.get(key)
            owner = pending is None
            if pending is None:
                pending = Future()
                self._pending[key] = pending
        if not owner:
            result, check = pending.result()
            if check is not None:
                with observe.span("data_reuse", "mysql_daily_close", inputs=check.inputs,
                                  label="close_verification_input", owner="readonly_quotes") as span:
                    if span is not None:
                        if check.error_code is not None:
                            span.finish(status="failed", error_code=check.error_code)
                        else:
                            span.finish(check.results, label="close_verification_result")
            return result
        try:
            result, check = self._read(source, list(symbols))
        except Exception as error:
            pending.set_exception(error)
            raise
        else:
            pending.set_result((result, check))
            return result
        finally:
            with self._lock:
                self._pending.pop(key, None)

    def _read(self, source: DataSource, symbols: list[str]) -> tuple[dict[str, Any], _CloseCheck | None]:
        deadline = monotonic() + self._budget
        calendar = self._calendar()
        checked_at = self._clock()
        context = quote_context(checked_at, calendar)
        target = latest_started_trade_date(checked_at, calendar)
        target_date = target.isoformat() if target else None
        source_id = id(source)
        with self._lock:
            previous = {
                code: cached for code in symbols
                if (cached := self._last.get((source_id, code)))
                and not public_source_excluded(cached["source"], "quotes")
            }

        def primary(codes: list[str], timeout: float) -> dict[str, dict]:
            if getattr(source, "quote_enabled", True) is False:
                raise MarketReadError("qmt_disabled")
            if not source.check_connection():
                raise MarketReadError("quote_source_unavailable")
            native = getattr(type(source), "read_native_quotes", None)
            return native(source, codes, timeout) if callable(native) else source.get_realtime_quotes(codes)

        sources = ((PRIMARY, primary), *self._providers)
        missing = symbols.copy()
        errors: dict[str, str] = {}
        candidates: dict[str, list[dict]] = {code: [] for code in symbols}
        data: dict[str, dict] = {}
        for index, (name, fetch) in enumerate(sources):
            if not missing:
                break
            reserve = (len(sources) - index - 1) * min(0.55, self._budget / len(sources))
            if self._history is not None:
                reserve += 0.30
            timeout = deadline - monotonic() - reserve
            values, failed = self._attempt(name, fetch, missing.copy(), timeout)
            context = quote_context(self._clock(), calendar)
            for code in missing.copy():
                row, issue = _checked(values.get(code), code, name, context)
                if name == PRIMARY:
                    errors[code] = failed or issue
                if row is None:
                    continue
                candidates[code].append(row)
                old = previous.get(code)
                precedes_old = bool(old and old.get("as_of") and row.get("as_of")
                                    and old["as_of"] > row["as_of"])
                valid_close = row["status"] == "market_closed" and (
                    target_date is None or row["trade_date"] == target_date
                )
                if (row["status"] == "live" or valid_close) and not precedes_old:
                    data[code] = row
                    missing.remove(code)
                elif name == PRIMARY:
                    if precedes_old:
                        errors[code] = "quote_older_than_displayed"
                    elif row["status"] == "market_closed":
                        errors[code] = "quote_stale"

        if self._history is not None and missing:
            values, _ = self._attempt(_HISTORY, self._history, missing.copy(), deadline - monotonic())
            context = quote_context(self._clock(), calendar)
            for code in missing:
                row, _ = _checked(values.get(code), code, _HISTORY, context)
                if row is not None:
                    candidates[code].append(row)

        for code in missing.copy():
            old = previous.get(code)
            if old and not public_source_excluded(old["source"], "quotes"):
                previous_row = {**qualify_quote(old, context), "cached": True}
                previous_row.pop("source_reason", None)
                if old["source"] == PRIMARY and errors.get(code) in {
                    "qmt_disabled", "quote_source_unavailable", "connection_error", "source_timeout", "source_busy"
                }:
                    previous_row["source_reason"] = errors[code]
                if previous_row["status"] == "live":
                    previous_row = {**previous_row, "status": "stale",
                                    "reason_code": errors.get(code) or "quote_stale"}
                candidates[code].append(previous_row)
            if candidates[code]:
                data[code] = max(candidates[code], key=lambda row: _reference_key(row, target_date))
                missing.remove(code)

        for code, row in data.items():
            if row["source"] != PRIMARY:
                data[code] = {**row, "fallback_from": PRIMARY,
                              "fallback_reason": errors.get(code) or "quote_unavailable"}
        check = self._verify_closes(data, context, calendar, deadline)
        with self._lock:
            for code, row in data.items():
                key = (source_id, code)
                latest = self._last.get(key)
                if (latest and not public_source_excluded(latest["source"], "quotes")
                        and latest.get("as_of") and row.get("as_of")
                        and latest["as_of"] > row["as_of"]):
                    data[code] = qualify_quote(latest, context)
                    continue
                self._last[key] = row.copy()
                self._last.move_to_end(key)
            while len(self._last) > 512:
                self._last.popitem(last=False)
        return {**context, "data": data, "missing_codes": missing,
                "missing_reasons": {code: errors.get(code, "quote_unavailable") for code in missing}}, check

    def _verify_closes(self, data: dict[str, dict], context: dict[str, Any],
                       calendar: TradingCalendar, deadline: float) -> _CloseCheck | None:
        """在原读取预算内精确比对日线收盘价，归档缺失时保留已取得的参考报价。"""
        read = self._closing_prices
        if read is None or context["market_open"] is not False:
            return None
        now = datetime.fromisoformat(context["checked_at"])
        day = latest_started_trade_date(now, calendar)
        if day is None:
            return None
        candidates = {code: row for code, row in data.items() if _can_verify_close(row, day, now)}
        if not candidates:
            return None
        inputs = {"trade_date": day.isoformat(), "quotes": {code: row["last_price"] for code, row in candidates.items()}}
        with observe.span("data_read", "mysql_daily_close", inputs=inputs,
                          label="close_verification_input", owner="readonly_quotes") as span:
            try:
                closes = within_read_budget(lambda: read(list(candidates), day), deadline - monotonic())
            except (MarketReadError, MySQLError) as exc:
                error_code = exc.reason if isinstance(exc, MarketReadError) else "archive_query_failed"
                if span is not None:
                    span.finish(status="failed", error_code=error_code)
                return _CloseCheck(inputs, error_code=error_code)
            checks = {}
            for code, row in candidates.items():
                close = closes.get(code)
                matched = close is not None and close == positive_decimal(row["last_price"])
                price = format(close, "f") if close is not None else None
                checks[code] = {"archive_close": price, "matched": matched}
                if matched:
                    data[code] = {**row, "status": VERIFIED_CLOSE, "reason_code": None, "close_verification": {
                        "source": "mysql", "data_source": "tdx", "trade_date": day.isoformat(), "close_price": price,
                    }}
            if span is not None:
                span.finish(checks, label="close_verification_result")
            return _CloseCheck(inputs, checks)

    def _attempt(self, name: str, fetch: Provider, codes: list[str],
                 timeout: float) -> tuple[dict[str, dict], str | None]:
        with self._lock:
            paused = self._paused.get(name)
        if paused and paused[0] > monotonic():
            return {}, paused[1]
        def read() -> dict[str, dict]:
            try:
                values = within_read_budget(lambda: fetch(codes, timeout), timeout)
            except MarketReadError:
                raise
            except ConnectionError as error:
                raise MarketReadError("connection_error" if name == PRIMARY else "source_unavailable") from error
            except (OSError, RuntimeError, ValueError, TypeError, MySQLError) as error:
                reason = "source_unavailable" if name in _PUBLIC_QUOTES else "quote_source_unavailable"
                raise MarketReadError(reason) from error
            if not isinstance(values, dict):
                raise MarketReadError("source_payload_invalid")
            return values

        try:
            values = read_public_capability(name, "quotes", read) if name in _PUBLIC_QUOTES else read()
            return values, None
        except MarketReadError as error:
            if name != PRIMARY and error.reason == "source_rate_limited":
                with self._lock:
                    self._paused[name] = (monotonic() + (error.retry_after or 30), error.reason)
            return {}, error.reason


def _archived_close_quotes(codes: list[str], timeout: float) -> dict[str, dict]:
    """读取库内最近的原始通达信收盘分钟，只作真实历史快照。"""
    from client.services.db_pool import execute_query

    now = datetime.now(BEIJING)
    midnight = datetime.combine(now.date() - timedelta(days=30), time(), BEIJING).replace(tzinfo=None)
    cutoff = now.replace(tzinfo=None)
    placeholders = ",".join(["%s"] * len(codes))
    rows = execute_query(f"""SELECT stock_code,trade_date,trade_time,close_price FROM (
        SELECT stock_code,trade_date,trade_time,close_price,
               ROW_NUMBER() OVER (PARTITION BY stock_code ORDER BY trade_time DESC) AS position_no
        FROM trade_stock_minute
        WHERE stock_code IN ({placeholders}) AND period='1m' AND data_source='tdx'
          AND trade_time BETWEEN %s AND %s AND TIME(trade_time)='15:00:00' AND close_price>0
    ) AS closes WHERE position_no=1""", (*codes, midnight, cutoff))
    return {row["stock_code"]: {
        "code": row["stock_code"], "name": row["stock_code"], "last_price": float(row["close_price"]),
        "as_of": row["trade_time"].replace(tzinfo=BEIJING).isoformat(), "quote_kind": "archived_close",
        "stale": True,
    } for row in rows if row["trade_date"] == row["trade_time"].date()}


quote_reader = QuoteReader((("tencent", tencent_quotes), ("sina", sina_quotes)), history=_archived_close_quotes,
                           closing_prices=archived_daily_closes)
local_quote_reader = QuoteReader((), history=_archived_close_quotes)
