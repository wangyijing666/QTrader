"""按交易日读取原生分钟、补齐价格点并保留逐源双口径覆盖率。"""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Any, Callable

from client.services.data_source import DataSource
from client.services.market_halts import read_szse_halts
from client.services.market_public_quotes import public_symbols
from client.services.market_quote_time import BEIJING, TRADING_SESSIONS, latest_started_trade_date
from client.services.market_read_budget import MarketReadError, public_response, read_public_capability, within_read_budget
from client.services.market_review import INDEX_CODES
from client.services.trading_calendar import TradingCalendar, get_calendar

_FIELDS = ("open", "high", "low", "close", "volume", "amount")
PRIMARY = "qmt_shared"
_SECONDARY = "tencent"
_OPENING_MINUTE = TRADING_SESSIONS[0][0].strftime("%H%M")
_CLOSING_MINUTE = TRADING_SESSIONS[-1][1].strftime("%H%M")
_MINUTE_WINDOWS = tuple((start.strftime("%H%M"), end.strftime("%H%M")) for start, end in TRADING_SESSIONS)
_PENDING: dict[tuple[int, str, date | None, bool, bool], Future] = {}
_PENDING_LOCK = Lock()


@dataclass
class MinuteSource:
    """一个来源的独立分钟记录和真实昨收。"""

    source: str
    points: dict[str, dict[str, float | None]]
    pre_close: float | None = None
    seed_prices: list[float] = field(default_factory=list)
    reason: str | None = None
    conflicts: set[str] = field(default_factory=set)
    suspended: bool = False
    checked_at: datetime | None = None
    pre_close_date: str | None = None
    pre_close_reason: str | None = None
    latest_available_date: str | None = None


def expected_minutes(day: date, now: datetime,
                     halts: tuple[tuple[datetime, datetime], ...] = ()) -> tuple[str, ...]:
    """生成已闭合分钟，剔除被同日停复牌区间完整覆盖的分钟。"""
    local = now.astimezone(BEIJING)
    result = []
    for start, end in TRADING_SESSIONS:
        left = datetime.combine(day, start, BEIJING)
        right = min(datetime.combine(day, end, BEIJING), local)
        count = int((right - left).total_seconds() // 60)
        for index in range(1, count + 1):
            minute_left = left + timedelta(minutes=index - 1)
            minute_right = minute_left + timedelta(minutes=1)
            if not any(start <= minute_left and minute_right <= resume for start, resume in halts):
                result.append(minute_right.strftime("%H%M"))
    return tuple(result)


def _number(value: Any, *, zero: bool = False) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) and (result >= 0 if zero else result > 0) else None


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value) if ch.isascii() and ch.isdigit())


def _append(series: MinuteSource, moment: str, point: dict[str, float | None]) -> None:
    if len(moment) != 4 or _digits(moment) != moment or moment[:2] >= "24" or moment[2:] >= "60":
        return
    if moment in series.conflicts or point["close"] is None:
        return
    previous = series.points.get(moment)
    if previous is not None and previous != point:
        series.conflicts.add(moment)
        series.points.pop(moment)
    else:
        series.points[moment] = point


def native_minute_sessions(payload: dict, until: date) -> dict[str, MinuteSource]:
    """一次解析整批原生分钟，按交易日分别隔离无效、冲突和占位记录。"""
    target = until.strftime("%Y%m%d")
    history: dict[str, MinuteSource] = {}
    fields = payload.get("fields") or {}
    for index, value in enumerate(payload.get("index") or ()):
        stamp = _digits(value)
        if len(stamp) not in (12, 14) or stamp[12:] >= "60" or stamp[:8] > target:
            continue
        session, moment = stamp[:8], stamp[8:12]
        if session not in history:
            try:
                date.fromisoformat(session)
            except ValueError:
                continue
            history[session] = MinuteSource(PRIMARY, {})
        values = {
            name: _number(column[index], zero=name in {"volume", "amount"})
            if isinstance(column := fields.get(name), list) and index < len(column) else None
            for name in _FIELDS
        }
        _append(history[session], moment, values)
    for series in history.values():
        if series.points and all(point.get("volume") == 0 for point in series.points.values()):
            series.points.clear()
            series.reason = "intraday_placeholder"
    return history


def _session_point(moment: str) -> bool:
    """分时图只采信开盘基准点和连续交易时段的分钟结束时间。"""
    return moment == _OPENING_MINUTE or any(start < moment <= end for start, end in _MINUTE_WINDOWS)


def native_minute_series(payload: dict, day: date, reference_day: date | None = None, *,
                         now: datetime | None = None, calendar: TradingCalendar | None = None) -> MinuteSource:
    """读取指定日原生分钟，其他日期只用于核实前日基准和诊断原生缓存。"""
    target = day.strftime("%Y%m%d")
    local = now.astimezone(BEIJING) if now else None
    history = native_minute_sessions(payload, local.date() if local else day)
    series = history.pop(target, MinuteSource(PRIMARY, {}))
    series.suspended = payload.get("suspended_on") == target
    if (not series.points and not series.suspended and not series.reason and not series.conflicts
            and local and calendar):
        for stamp in sorted(history, reverse=True):
            session = date.fromisoformat(stamp)
            if calendar.is_degraded(session) or not calendar.is_trading_day(session):
                continue
            end = local.strftime("%H%M") if session == local.date() else _CLOSING_MINUTE
            if any(moment <= end and _session_point(moment) for moment in history[stamp].points):
                series.latest_available_date = session.isoformat()
                series.reason = "intraday_cache_stale" if session < day else "intraday_trade_date_mismatch"
                break
    # 仅以前一交易日预热，缺日或日历未知时不借更早交易日的分钟。
    previous = history.get(reference_day.strftime("%Y%m%d")) if reference_day and reference_day < day else None
    if previous and reference_day:
        series.pre_close = previous.points.get(_CLOSING_MINUTE, {}).get("close")
        if series.pre_close is not None:
            series.pre_close_date = reference_day.isoformat()
        series.seed_prices = [
            close for moment, point in sorted(previous.points.items())
            if _session_point(moment) and (close := point["close"]) is not None
        ][-60:]
    return series


def parse_tencent_minutes(code: str, payload: dict, day: date) -> MinuteSource:
    """按腾讯记录标签读取价格点。累积量额在单位核验后才能进入同口径分钟线。"""
    series = MinuteSource(_SECONDARY, {})
    data = payload.get("data")
    if not isinstance(data, dict):
        raise MarketReadError("source_payload_invalid")
    rows, reported_day = data.get("data"), data.get("date")
    if not isinstance(rows, list) or not isinstance(reported_day, str):
        raise MarketReadError("source_payload_invalid")
    if reported_day == "" and all(isinstance(row, str) and row.strip() == "0" for row in rows):
        return series
    target = day.strftime("%Y%m%d")
    if reported_day != target:
        series.reason = "intraday_trade_date_mismatch"
        return series
    symbol = next(iter(public_symbols([code])), "")
    quotes = payload.get("qt")
    quote = quotes.get(symbol) if isinstance(quotes, dict) else None
    if isinstance(quote, list) and len(quote) > 30 and quote[2] == symbol[2:] and _digits(quote[30])[:8] == target:
        series.pre_close = _number(quote[4])
    for row in rows:
        parts = row.split() if isinstance(row, str) else []
        if len(parts) >= 2:
            _append(series, parts[0], {"close": _number(parts[1])})
    if rows and not series.points and not series.conflicts:
        raise MarketReadError("source_payload_invalid")
    return series


def _tencent(code: str, day: date, timeout: float) -> MinuteSource:
    symbols = public_symbols([code])
    if not symbols:
        return MinuteSource(_SECONDARY, {}, reason="source_instrument_unsupported")
    symbol = next(iter(symbols))
    response = public_response("https://web.ifzq.gtimg.cn/appstock/app/minute/query",
                               timeout, upstream="tencent", params={"code": symbol})
    try:
        payload = response.json()
        data = (payload.get("data") or {}).get(symbol)
    except (AttributeError, ValueError) as error:
        raise MarketReadError("source_payload_invalid") from error
    if payload.get("code") != 0 or not isinstance(data, dict):
        raise MarketReadError("source_payload_invalid")
    result = parse_tencent_minutes(code, data, day)
    if result.reason and expected_minutes(day, datetime.now(BEIJING)):
        raise MarketReadError(result.reason)
    return result


def _complete(point: dict[str, float | None]) -> bool:
    opening, close = point.get("open"), point.get("close")
    low, high = point.get("low"), point.get("high")
    if opening is None or close is None or low is None or high is None or point.get("volume") is None:
        return False
    return low <= opening <= high and low <= close <= high


def _display_point(point: dict[str, float | None]) -> dict[str, float | None]:
    """不展示与本分钟开收盘相矛盾的极值，源记录仍供冲突核验。"""
    high, low = point.get("high"), point.get("low")
    for price in (point.get("open"), point.get("close")):
        if price is not None:
            if high is not None and high < price:
                high = None
            if low is not None and low > price:
                low = None
    if high != point.get("high") or low != point.get("low"):
        return {**point, "high": high, "low": low}
    return point


def _coverage(points: dict[str, dict[str, float | None]], expected: tuple[str, ...],
              failed: bool) -> dict[str, Any]:
    def stat(full: bool) -> dict[str, Any]:
        missing = []
        latest = None
        for moment in expected:
            if moment not in points or (full and not _complete(points[moment])):
                missing.append(moment)
            else:
                latest = moment
        valid = len(expected) - len(missing)
        return {"expected": len(expected), "valid": valid,
                "coverage": valid / len(expected) if expected and not failed else None,
                "missing": missing, "latest": latest}

    return {"price": stat(False), "ohlcv": stat(True)}


def combine_minute_views(code: str, day: date, expected: tuple[str, ...],
                         sources: list[MinuteSource]) -> tuple[dict | None, dict]:
    """只合并目标日已校验的分钟，价格覆盖率与完整 OHLCV 各自统计。"""
    selected: dict[str, dict[str, float | None]] = {}
    origin: dict[str, str] = {}
    replacements: dict[str, str] = {}
    conflicts: set[str] = set()
    summaries = {}
    for source in sources:
        if source.latest_available_date:
            status = "stale" if source.reason == "intraday_cache_stale" else "missing"
        else:
            status = "source_unavailable" if source.reason else "available" if source.points else "missing"
        summaries[source.source] = {
            **_coverage(source.points, expected, status == "source_unavailable"),
            "opening_price": source.points.get(_OPENING_MINUTE, {}).get("close"),
            "after_close_points": [
                {"minute": moment, "price": source.points[moment]["close"]}
                for moment in sorted(source.points) if moment > _CLOSING_MINUTE
            ],
            "reason_code": source.reason, "conflicts": sorted(source.conflicts),
            "checked_at": source.checked_at.isoformat(timespec="milliseconds") if source.checked_at else None,
            "status": status, "latest_available_date": source.latest_available_date,
        }
        for moment in (_OPENING_MINUTE, *expected):
            point = source.points.get(moment)
            if point is None:
                continue
            existing = selected.get(moment)
            if existing is not None:
                if _complete(existing) or not _complete(point):
                    continue
                # 同一分钟只能取一个来源。价格、量和金额中任一已有值冲突，保留主源并标缺。
                if any(existing.get(k) is not None and point.get(k) is not None and existing[k] != point[k]
                       for k in _FIELDS):
                    conflicts.add(moment)
                    continue
                if existing.get("amount") is not None and point.get("amount") is None:
                    continue
                conflicts.discard(moment)
            if source.source != PRIMARY:
                replacements[moment] = ("qmt_minute_incomplete" if origin.get(moment) == PRIMARY
                                        else sources[0].reason or "qmt_minute_missing")
            selected[moment], origin[moment] = point, source.source
    merged = _coverage(selected, expected, False)
    merged["ohlcv"]["conflicts"] = sorted(conflicts)
    quality = {"code": code, "trade_date": day.isoformat(), "sources": summaries, "merged": merged}
    if not selected:
        return None, quality
    moments = sorted(selected)
    rows = [_display_point(selected[moment]) for moment in moments]
    provenance = [origin[moment] for moment in moments]
    reasons = [replacements.get(moment) for moment in moments]
    first = next((series for series in sources if series.points and series.pre_close is not None), None)
    as_of = datetime.combine(day, datetime.strptime(moments[-1], "%H%M").time(), BEIJING)
    view = {
        "code": code, "trade_date": day.strftime("%Y%m%d"), "as_of": as_of.isoformat(),
        "pre_close": first.pre_close if first else None, "times": moments,
        "pre_close_date": first.pre_close_date if first else None,
        "pre_close_reason": None if first else next((s.pre_close_reason for s in sources if s.pre_close_reason), None),
        "prices": [row["close"] for row in rows],
        "opens": [row.get("open") for row in rows],
        "highs": [row.get("high") for row in rows],
        "lows": [row.get("low") for row in rows],
        "volumes": [row.get("volume") for row in rows],
        "amounts": [row.get("amount") for row in rows],
        "avg_prices": [None] * len(rows) if code in dict(INDEX_CODES) else _averages(rows, provenance, expected, moments),
        "seed_prices": sources[0].seed_prices,
        "source": provenance[0] if len(set(provenance)) == 1 else "mixed",
        "point_sources": provenance, "point_fallback_reasons": reasons,
        "missing_times": merged["price"]["missing"], "ohlcv_conflicts": merged["ohlcv"]["conflicts"],
    }
    if replacements:
        view.update(fallback_from=PRIMARY, fallback_reason=next(reason for reason in reasons if reason))
    if sources[0].latest_available_date:
        view["qmt_latest_available_date"] = sources[0].latest_available_date
    return view, quality


def _averages(rows: list[dict], provenance: list[str], expected: tuple[str, ...],
              moments: list[str]) -> list[float | None]:
    """只在已有连续 QMT 量额时沿用分时均价口径。"""
    averages: list[float | None] = [None] * len(rows)
    volume = amount = 0.0
    next_minute = 0
    for i, (row, label, moment) in enumerate(zip(rows, provenance, moments)):
        if label != PRIMARY or row.get("volume") is None or row.get("amount") is None:
            break
        if moment != _OPENING_MINUTE:
            if next_minute >= len(expected) or moment != expected[next_minute]:
                break
            next_minute += 1
        volume += row["volume"]
        amount += row["amount"]
        if volume:
            averages[i] = round(amount / (volume * 100), 3)
    return averages


def _stored_series(data: dict | None, day: date, code: str, reference_day: date | None) -> MinuteSource:
    label = str(data.get("source") or "tdx_file") if data else "tdx_file"
    series = MinuteSource(label, {})
    if not data:
        return series
    if data.get("code") != code:
        series.reason = "intraday_symbol_mismatch"
        return series
    if _digits(data.get("trade_date") or data.get("as_of") or "")[:8] != day.strftime("%Y%m%d"):
        series.reason = "intraday_trade_date_mismatch"
        return series
    reference = _number(data.get("pre_close"))
    if reference is None:
        series.pre_close_reason = data.get("pre_close_reason") or "缺少可核验的原始收盘价"
    elif reference_day is None or data.get("pre_close_date") != reference_day.isoformat():
        series.pre_close_reason = "归档昨收日期与前一交易日不符"
    else:
        series.pre_close = reference
        series.pre_close_date = reference_day.isoformat()
    for index, moment in enumerate(data.get("times") or ()):
        point = {
            name: _number(column[index], zero=name in {"volume", "amount"})
            if isinstance(column := data.get(alias), list) and index < len(column) else None
            for name, alias in (("close", "prices"), ("open", "opens"), ("high", "highs"),
                                ("low", "lows"), ("amount", "amounts"), ("volume", "volumes"))
        }
        _append(series, _digits(moment), point)
    return series


def _read_minutes(fetch: Callable[[float], MinuteSource], source: str,
                  timeout: float) -> MinuteSource:
    def read() -> MinuteSource:
        return within_read_budget(lambda: fetch(timeout), timeout)

    try:
        result = read_public_capability(source, "intraday", read) if source == _SECONDARY else read()
    except MarketReadError as error:
        result = MinuteSource(source, {}, reason=error.reason)
    except (OSError, TypeError, ValueError):
        result = MinuteSource(source, {}, reason="source_unavailable")
    result.checked_at = datetime.now(BEIJING)
    return result


def read_intraday(source: DataSource, code: str, day: date | None = None, *,
                  now: datetime | None = None, calendar: TradingCalendar | None = None,
                  diagnose: bool = False, local_only: bool = False) -> tuple[dict | None, dict]:
    """合并 REST、WS 与 Agent 发起的同参数原生分时查询。"""
    if now is not None or calendar is not None:
        return _read_intraday(source, code, day, now or datetime.now(BEIJING),
                              calendar or get_calendar(), diagnose, local_only)
    key = (id(source), code, day, diagnose, local_only)
    with _PENDING_LOCK:
        pending = _PENDING.get(key)
        owner = pending is None
        if pending is None:
            pending = Future()
            _PENDING[key] = pending
    if not owner:
        return pending.result()
    try:
        result = _read_intraday(source, code, day, datetime.now(BEIJING), get_calendar(), diagnose, local_only)
        pending.set_result(result)
        return result
    except Exception as exc:
        pending.set_exception(exc)
        raise
    finally:
        with _PENDING_LOCK:
            _PENDING.pop(key, None)


def _read_intraday(source: DataSource, code: str, day: date | None, now: datetime,
                   calendar: TradingCalendar, diagnose: bool, local_only: bool = False) -> tuple[dict | None, dict]:
    """按最近交易日顺序读取 QMT、腾讯和同日历史仓储。"""
    now = now.astimezone(BEIJING)
    today = now.date()
    latest = latest_started_trade_date(now, calendar)
    target = day or latest
    native = getattr(type(source), "read_native_minutes", None)
    if not callable(native):
        if local_only:
            return None, {"status": "source_restricted"}
        data = (source.get_intraday_by_date(code, target.strftime("%Y%m%d")) if day and target
                else source.get_intraday(code, use_db_cache=False))
        if data and data.get("code", code) != code:
            return None, {"code": code, "status": "intraday_symbol_mismatch"}
        if data and day:
            actual = data.get("trade_date") or data.get("date") or data.get("as_of")
            if actual and _digits(actual)[:8] != day.strftime("%Y%m%d"):
                return None, {"code": code, "trade_date": day.isoformat(), "status": "intraday_trade_date_mismatch"}
        return data, {}
    if target is None or calendar.is_degraded(target) or calendar.is_degraded(today):
        return None, {"code": code, "trade_date": target.isoformat() if target else None,
                      "status": "calendar_unavailable"}
    if target > today or not calendar.is_trading_day(target):
        return None, {"code": code, "trade_date": target.isoformat(), "status": "non_trading_day"}
    if target == today and now.time() < TRADING_SESSIONS[0][0]:
        _, detail = combine_minute_views(code, target, (), [])
        return None, {**detail, "status": "not_started", "checked_at": now.isoformat()}
    expected = expected_minutes(target, now)
    reference_day = calendar.previous_trading_day(target)
    if reference_day and calendar.is_degraded(reference_day):
        reference_day = None
    deadline = monotonic() + 4.0
    count = 480 if target == latest else 2400
    live_native = getattr(type(source), "read_live_minutes", None)
    live = (callable(live_native) and target == today and not (diagnose or local_only)
            and any(start <= now.time() < end for start, end in TRADING_SESSIONS))

    def read_primary(timeout: float) -> MinuteSource:
        payload = live_native(source, code, count, timeout, target) if live else native(source, code, count, timeout)
        return native_minute_series(payload, target, reference_day, now=now, calendar=calendar)

    primary = _read_minutes(read_primary, PRIMARY, min(2.3, deadline - monotonic()))
    is_index = any(code == index_code for index_code, _ in INDEX_CODES)
    # QMT 的股票停牌字段不能证明指数停牌，继续核对同日分钟。
    if not is_index and primary.suspended and not primary.points:
        _, detail = combine_minute_views(code, target, (), [primary])
        return None, {**detail, "status": "suspended", "checked_at": now.astimezone(BEIJING).isoformat()}
    halt_details = {}
    if not local_only and code.endswith(".SZ") and not code.startswith(("399", "980")) and any(
            primary.points.get(moment, {}).get("volume") in (None, 0) for moment in expected):
        try:
            halts = read_szse_halts(code, target, min(2.0, deadline - monotonic() - 0.5))
        except MarketReadError as error:
            halt_details["halt_reason"] = error.reason
        else:
            if halts:
                remaining = expected_minutes(target, now, tuple((row.start, row.resume) for row in halts))
                halt_details.update(
                    suspended_minutes=len(expected) - len(remaining),
                    halt_intervals=[{"source": "szse", "start": row.start.isoformat(),
                                     "resume": row.resume.isoformat(), "url": row.url} for row in halts],
                )
                expected = remaining
    lanes = [primary]
    if not local_only and target == latest and (diagnose or any(moment not in primary.points for moment in expected) or not primary.points):
        lanes.append(_read_minutes(lambda timeout: _tencent(code, target, timeout), _SECONDARY,
                                   deadline - monotonic() - 0.35))
    closed = target < today or now.time() >= TRADING_SESSIONS[-1][1]
    if closed and (diagnose or any(not any(_complete(lane.points.get(moment, {})) for lane in lanes)
                                  for moment in expected)):
        from client.services.tdx_import_service import read_tdx_intraday
        lanes.append(_read_minutes(lambda _: _stored_series(
            read_tdx_intraday(code, target.strftime("%Y%m%d")), target, code, reference_day),
            "tdx_file", deadline - monotonic()))
    data, quality = combine_minute_views(code, target, expected, lanes)
    quality.update(halt_details)
    quality["checked_at"] = now.astimezone(BEIJING).isoformat()
    quality["status"] = "available" if data else "missing"
    if data:
        data["stale"] = target < today
        if is_index:
            data["instrument_kind"] = "index"
    return data, quality
