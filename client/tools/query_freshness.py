"""在工具结果交给 Agent 时按真实业务时点判定用途，并确定同轮下一次实读时间。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from typing import Any

from client.services import trading_calendar
from client.services.app_config import checked_section
from client.services.calculator import receipt_matches_inputs
from client.services.market_indicator_contract import TOOL as MARKET_INDICATORS, timestamp as indicator_timestamp
from client.services.market_quote_time import BEIJING, LIVE_AGE, TRADING_SESSIONS, VERIFIED_CLOSE, minute_as_of, quote_timestamp, trading_segment
from client.services.report_dates import POSTCLOSE_START, closed_trade_window, resolve_account_trade_date

_LIMITS = {
    "minute_seconds": 120, "rotation_seconds": 360, "account_seconds": 30,
    "calendar_hours": 24, "catalyst_days": 7, "monthly_macro_days": 45,
    "bond_days": 7, "financial_days": 180, "same_quarter_days": 500, "report_days": 30,
}
_ACCOUNT = {"get_portfolio", "get_today_orders", "get_today_deals"}
_MINUTE = {"get_intraday_data", "get_5day_intraday", "get_intraday_tactics", "analyze_intraday"}
_DAILY = {"daily_bars", "get_market_overview", "get_sector", "get_sector_sentiment",
          "get_market_status", "get_sector_rotation", "get_morning_brief", "get_post_market_review",
          "scan_market_patterns", "get_similar_history", "get_similar_trades", "review_signal", "scan_strategy"}
_PUBLIC_DISCLOSURE_TOOLS = {
    "query_company_event_progress",
    "query_etf_holdings_comparison",
    "query_stock_unlock_reduction",
    "query_company_ir_activity",
}
_DOCUMENTS = {"web_search", "search_deepseek_news", "search_research_kb", "search_memory", "read_stock_file",
              "list_stock_files", "get_sector_members", "get_sector_list", "query_strategy",
              "backtest_strategy", "backtest_review", "sector_rotation.resolve_board"}
_ACCOUNT_ACTION = "重新读取 QMT 账户快照；若源时间仍无效，检查终端连接和时钟后再查。"
_QUOTE_ACTION = "重新查询只读报价；各源仍缺有效报价时，只引用带日期的快照，暂停当前价格判断。"
_MINUTE_ACTION = "重新查询该证券的单日分时；仍有缺口时说明最后有效分钟，暂停盘中判断。"
_DAILY_ACTION = "核对目标交易日，在数据中心补采对应行情或等待归档完成后重查。"
_SOURCE_RETRY = {**dict.fromkeys(_ACCOUNT, _ACCOUNT_ACTION), "quote_snapshot": _QUOTE_ACTION, "fin_base_stock_indicator_query": _QUOTE_ACTION,
                 MARKET_INDICATORS: _MINUTE_ACTION, "daily_bars": _DAILY_ACTION,
                 "get_intraday_data": _MINUTE_ACTION, "get_5day_intraday": _MINUTE_ACTION}
_MACRO_ACTION = "在数据中心更新相应宏观指标，再核对来源的统计期。"
_FINANCE_ACTION = "核对最新定期报告披露，按确认的报告期重查财务指标；缺失时在数据中心采集财务。"
_BAD = {"stale", "unverified", "partial"}


def now_beijing() -> datetime:
    """取本次工具交付或缓存消费的北京时间。"""
    return datetime.now(BEIJING)


def _limit(key: str) -> int:
    value = checked_section("agent_freshness").get(key, _LIMITS[key])
    if type(value) is not int or value < 1:
        raise ValueError(f"agent_freshness.{key} 需要正整数")
    return value


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.astimezone(BEIJING).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    if len(value) > 10:
        stamp = _stamp(value)
        return stamp.date() if stamp else None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _stamp(value: Any) -> datetime | None:
    """数据库 DATETIME 使用项目北京时间，日期和时间分开核验。"""
    if isinstance(value, str) and len(value) > 10:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(BEIJING) if value.tzinfo else value.replace(tzinfo=BEIJING)


def _decision(status: str, stamp: Any, rule: str, action: str = "",
              *, expires: datetime | None = None) -> dict[str, Any]:
    result = {"status": status, "as_of": stamp.isoformat() if isinstance(stamp, date) else stamp, "rule": rule}
    if action:
        result["next_action"] = action
    if expires is not None:
        result["expires_at"] = expires.isoformat()
    return result


def _age(stamp: datetime | None, now: datetime, seconds: int, rule: str, action: str) -> dict[str, Any]:
    if stamp is None or stamp > now:
        return _decision("unverified", stamp, rule, action)
    expiry = stamp + timedelta(seconds=seconds)
    return _decision("fresh" if now <= expiry else "stale", stamp, rule,
                     action if now > expiry else "", expires=expiry)


def _history(stamp: date | None, requested: str, now: datetime, rule: str, action: str) -> dict[str, Any]:
    day = _day(stamp)
    if day is not None and day == _day(requested) and day <= now.date():
        return _decision("historical", stamp, rule)
    return _decision("unverified", stamp, rule, action)


def _archived_candidates(args: dict[str, Any], row: dict[str, Any], now: datetime) -> dict[str, Any]:
    """按归档末日和截止日对应的收盘窗口核验，盘中申请的当日窗口在收盘时推进。"""
    rule = "按通达信日线归档中实际参与选股的最后一个收盘交易日引用。"
    missing = _decision("unverified", None, rule, "核对查询截止日和通达信日线归档的实际交易日。")
    cutoff, archived = _day(args.get("end_date")), _day(row.get("trade_date"))
    if not cutoff or not archived or row.get("data_source") != "tdx" or not row.get("rows"):
        return missing
    try:
        calendar = trading_calendar.get_calendar().verified_days()
        expected, = closed_trade_window(cutoff, 1, now=now, calendar=calendar)
    except ValueError:
        return missing
    if archived != expected:
        return missing
    state = _decision("historical", archived, rule)
    if cutoff == now.date() and archived < cutoff and cutoff in calendar.days:
        state["recheck_at"] = datetime.combine(cutoff, POSTCLOSE_START, BEIJING).isoformat()
    return state


def _closed_evidence(name: str, args: dict[str, Any], raw: dict[str, Any], now: datetime) -> dict[str, Any]:
    """收盘分析按实际所用日和可见截止引用，区分部分覆盖与完整证据。"""
    rule = "按实际收盘日和回执所示可见截止引用"
    day, stamp = _day(raw.get("trade_date")), _stamp(raw.get("as_of"))
    requested = _day(args.get("trade_date"))
    cutoff = _stamp(raw.get("known_at"))
    historical = bool(cutoff or (requested and requested < now.date()))
    matching_day = (_day(raw.get("requested_date")) if name == "explain_stock_move" and args.get("include_resumption")
                    else day)
    if (not day or not stamp or stamp > now or (args.get("known_at") and (not cutoff or stamp > cutoff))
            or (requested and requested < now.date() and matching_day != requested)):
        return _decision("unverified", stamp, rule, _DAILY_ACTION)
    if raw.get("status") == "partial":
        return _decision("partial", stamp, rule, raw.get("reason") or "检查回执的证据缺口，再按需重查。")
    if raw.get("status") not in {"ok", "complete"}:
        return _decision("unverified", stamp, rule, raw.get("reason") or _DAILY_ACTION)
    if historical:
        return _decision("historical", stamp, rule)
    return _daily(name, {}, raw, raw, now)


def _operating_disclosures(raw: dict[str, Any], now: datetime) -> dict[str, Any]:
    """每组按实际披露日、报告版本与当时可见性判定。"""
    rule = "按已核对的披露时点、报告期和报告版本引用"
    action = "按各组的披露时间及缺口核对财报原文。"
    parts = {}
    for item in raw.get("results", []):
        key = f"{item.get('request_index')}/{item.get('symbol')}"
        published = item.get("published_at") or item.get("disclosure_date")
        bound = min(_stamp(item.get("known_at")) or now, now)
        verified = item.get("report_version") and (day := _day(published)) and day <= bound.date()
        stamp = _stamp(published)
        status = item.get("status")
        if not verified or (stamp and stamp > bound) or status not in {"ok", "not_applicable", "partial"}:
            parts[key] = _decision("unverified", published, rule, action)
        elif status == "partial":
            parts[key] = _decision("partial", published, rule, action)
        else:
            parts[key] = _decision("historical" if item.get("known_at_requested") else "reference", published, rule)
    if len(parts) == 1:
        return next(iter(parts.values()))
    return _combined(parts, rule, action)


def _market_clock(stamp: datetime | None, now: datetime, seconds: int, action: str) -> dict[str, Any]:
    rule = f"连续竞价同交易段 {seconds} 秒；休市核对最近交易段末快照"
    if stamp is None or stamp > now:
        return _decision("unverified", stamp, rule, action)
    try:
        target = resolve_account_trade_date(now)
    except ValueError:
        return _decision("unverified", stamp, rule, "更新可信交易日历，再核对市场时段。")
    if stamp.date() != target:
        return _decision("stale", stamp, rule, action)
    segment = trading_segment(now)
    if now.date() == target and segment:
        if trading_segment(stamp) != segment:
            return _decision("stale", stamp, rule, action)
        return _age(stamp, now, seconds, rule, action)
    closing = time(11, 30) if now.date() == target and now.time() < time(13) else time(15)
    end = datetime.combine(target, closing, BEIJING)
    if abs((stamp - end).total_seconds()) <= seconds:
        return _decision("session_snapshot", stamp, rule)
    return _decision("stale", stamp, rule, action)


def _daily(name: str, args: dict[str, Any], raw: dict[str, Any], row: dict[str, Any], now: datetime) -> dict[str, Any]:
    requested = args.get("trade_date") or args.get("end_date") or args.get("date") or ""
    rule = "指定日期须匹配；默认核对最近已收盘交易日"
    value = row.get("trade_date") or row.get("date") or row.get("as_of") or raw.get("as_of")
    date_only_market = name in {"get_market_overview", "get_sector", "get_sector_sentiment"}
    if name == "daily_bars":
        dates = row.get("dates") or []
        value = dates[-1] if dates else None
    elif name == "get_market_overview":
        overview = row.get("overview") or {}
        snapshot = overview.get("dated") or overview
        if snapshot.get("date_basis") == "snapshot_saved":
            return _decision("unverified", None, "只有快照保存日期，缺少源行情日期", _DAILY_ACTION)
        value = snapshot.get("as_of")
    elif name == "get_similar_history":
        value = (row.get("template") or {}).get("end")
    day = _day(value)
    if requested and (_day(requested) != now.date() or day != now.date()):
        return _history(day, requested, now, rule, _DAILY_ACTION)
    if day is None or day > now.date():
        return _decision("unverified", day, rule, _DAILY_ACTION)
    try:
        calendar = trading_calendar.get_calendar().verified_days()
        expected, = closed_trade_window(now.date(), 1, now=now, calendar=calendar)
        started = resolve_account_trade_date(now, calendar)
        if name == "get_morning_brief" and args.get("scope", "report") == "report":
            expected = now.date() if now.date() in calendar.days else expected
        elif date_only_market:
            expected = started
    except ValueError:
        return _decision("unverified", day, rule, "更新可信交易日历后重查。")
    if day not in calendar.days:
        return _decision("unverified", day, rule, _DAILY_ACTION)
    if day != expected:
        if name == "daily_bars" and day == started and day > expected:
            return _decision("reference", day, "当日 K 线尚未收盘，仅可引用阶段值", "收盘后重查最终 K 线。")
        return _decision("stale", day, rule, _DAILY_ACTION)
    if date_only_market:
        return _decision("reference", day, "快照仅核验到交易日，无法证明分钟级时效", "按所示日期引用；盘中判断需再查带时间的报价。")
    return _decision("fresh", day, rule)


def _period_end(day: date, days: int) -> datetime:
    return datetime.combine(day + timedelta(days=days + 1), time.min, BEIJING)


def _period(day: date | None, now: datetime, days: int, rule: str, action: str) -> dict[str, Any]:
    if day is None or day > now.date():
        return _decision("unverified", day, rule, action)
    expiry = _period_end(day, days)
    return _decision("fresh" if now < expiry else "stale", day, rule, action if now >= expiry else "", expires=expiry)


def _combined(parts: dict[str, dict[str, Any]], rule: str, action: str) -> dict[str, Any]:
    statuses = {part["status"] for part in parts.values()}
    if not statuses:
        status = "unverified"
    elif len(statuses) == 1:
        status = next(iter(statuses))
    else:
        status = "partial" if statuses & _BAD else "reference"
    result = _decision(status, None, rule, action if status in _BAD else "")
    expiries = [p["expires_at"] for p in parts.values() if p.get("expires_at")]
    if expiries:
        result["expires_at"] = min(expiries)
    result["components"] = parts
    return result


def _portfolio_prices(data: dict[str, Any], now: datetime, state: dict[str, Any]) -> dict[str, Any]:
    """分别核对账户快照中的行情。单只行情缺口不影响已核验的股数及券商资产。"""
    portfolio = dict(data)
    summary = dict(data.get("summary") or {})
    gaps = 0
    for owner in (portfolio, summary):
        if not isinstance(owner.get("positions"), list):
            continue
        positions = []
        for row in owner["positions"]:
            stamp = quote_timestamp(row.get("quote_as_of"))
            price = _market_clock(stamp, now, int(LIVE_AGE.total_seconds()), _QUOTE_ACTION)
            row = {**row, "price_status": price["status"]}
            if price["status"] not in {"fresh", "session_snapshot"}:
                gaps += 1
                for key in ("last_price", "pre_close", "profit", "today_profit", "today_profit_ratio", "today_weight_pct"):
                    if key in row:
                        row[key] = None
            if price.get("expires_at") and price["status"] == "fresh":
                state["recheck_at"] = min(state["recheck_at"], price["expires_at"])
            positions.append(row)
        owner["positions"] = positions
    if gaps:
        state["price_note"] = "部分持仓行情缺少有效源时间，股数和券商资产按账户快照读取，价格可另查个股报价。"
        if summary:
            summary.update(today_profit=None, today_profit_ratio=None, today_profit_reason=state["price_note"])
            for key in ("profit_count", "loss_count", "today_profit_count", "today_loss_count"):
                if key in summary:
                    summary[key] = None
            for row in summary.get("positions") or []:
                row.pop("today_weight_pct", None)
    if summary:
        portfolio["summary"] = summary
    return portfolio


def _macro(rows: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    latest: dict[str, dict[str, Any]] = {}
    for item in rows:
        key, value = str(item.get("indicator") or ""), str(item.get("period") or "")
        if key not in latest or value > str(latest[key].get("period") or ""):
            latest[key] = item
    parts = {}
    for key, item in latest.items():
        value = str(item.get("period") or "")
        fetched = _stamp(item.get("fetched_at"))
        if fetched is not None and fetched > now:
            parts[key] = _decision("unverified", value, "采集时间晚于核查时间", _MACRO_ACTION)
            continue
        if len(value) == 7 and (first := _day(value + "-01")):
            days = _limit("monthly_macro_days")
            end = first.replace(day=monthrange(first.year, first.month)[1])
            rule = f"统计月末后 {days} 天"
            part = _period(end, now, days, rule, _MACRO_ACTION)
            if first <= now.date() < end:
                if key in {"lpr_1y", "lpr_5y"} and fetched and fetched.date() >= first:
                    part = _decision("fresh", value, f"已取得当月 LPR 报价，{rule}", expires=_period_end(end, days))
                else:
                    part = _decision("unverified", value, "当月统计期尚未结束，须核验正式发布值", _MACRO_ACTION)
            part["as_of"] = value
        else:
            days = _limit("bond_days")
            part = _period(_day(value), now, days, f"日频观测后 {days} 天", _MACRO_ACTION)
        parts[key] = part
    return _combined(parts, "逐指标核对最新统计期，历史各期按原日期引用", _MACRO_ACTION)


def _indicator_bar_ends(days: tuple[date, ...], i: int, period: str) -> list[datetime]:
    """用可信交易日和两个交易时段生成当日的合法收线坐标。"""
    day = days[i]
    if period == "1w":
        if day.weekday() != 4 and (i + 1 == len(days) or days[i + 1].isocalendar()[:2] == day.isocalendar()[:2]):
            return []
        return [datetime.combine(day, POSTCLOSE_START, BEIJING)]
    if period == "1d":
        return [datetime.combine(day, POSTCLOSE_START, BEIJING)]
    if period not in {"5m", "15m", "30m", "60m"}:
        return []
    minutes = int(period[:-1])
    return [datetime.combine(day, start, BEIJING) + timedelta(minutes=offset)
            for start, stop in TRADING_SESSIONS
            for offset in range(minutes, (stop.hour - start.hour) * 60 + stop.minute - start.minute + 1, minutes)]


def _indicator_row(row: dict[str, Any], group: dict[str, Any], now: datetime) -> dict[str, Any]:
    """按真实报价、形成中观测、已收线或披露日分别核验，保留同批其他字段。"""
    from client.services.market_indicator_special import SPECIAL_METRICS

    window = group.get("time") or {}
    period, name = row.get("period", ""), row.get("metric")
    proof = row.get("evidence") or {}
    rule = "按该标的、周期和请求窗口核对实际行情或披露时点"
    try:
        cutoff_text = window.get("at") or window.get("end")
        since = indicator_timestamp(window["start"], end=False) if window.get("start") else None
        known = indicator_timestamp(group["known_at"]) if group.get("known_at") else None
        bounds = [t for t in (indicator_timestamp(cutoff_text) if cutoff_text else None, known) if t]
        cutoff = min([now, *bounds])
        calendar = trading_calendar.get_calendar().verified_days()
        days = calendar.days
        if calendar.source != trading_calendar.VERIFIED_SOURCE or not days or not days[0] <= cutoff.date() <= days[-1]:
            raise ValueError("交易日历未覆盖指标截止时点")
    except (ValueError, TypeError, OverflowError) as error:
        return {**row, "status": "unavailable", "reason": str(error), "points": [],
                "freshness": _decision("unverified", None, rule, str(error))}
    fixed = bool(bounds and min(bounds) <= now)
    slot = bisect_left(days, cutoff.date())
    # 一周至多五个交易日，前后各六个开市日可定位相邻的完整交易周。
    pad = 6 if period == "1w" else 1
    ends = [end for i in range(max(0, slot - pad), min(len(days), slot + pad + 1))
            for end in _indicator_bar_ends(days, i, period)]
    offset = bisect_right(ends, cutoff)
    previous = ends[offset - 1] if offset else None
    following = ends[offset] if offset < len(ends) else None
    day_ends: dict[date, list[datetime]] = {}

    def check(point: dict[str, Any], *, terminal: bool) -> dict[str, Any]:
        stamp = quote_timestamp(point.get("as_of"))
        if not stamp or stamp > cutoff or since and stamp < since:
            return _decision("unverified", stamp, rule, "核对源时点和所问区间。")
        i = bisect_left(days, stamp.date())
        if i == len(days) or days[i] != stamp.date():
            return _decision("unverified", stamp, rule, "核对来源所指的交易日。")
        record = (proof.get("days") or {}).get(stamp.date().isoformat(), proof)
        if known:
            versions = (record, record.get("benchmark") or {}, record.get("industry_archive") or {})
            if any(t > known for version in versions for key in ("published_at", "available_at", "latest_available_at", "data_version")
                   if (t := _stamp(version.get(key))) is not None):
                return _decision("unverified", stamp, rule, "该版本晚于要求的已知截止时点。")
        if period == "snapshot":
            if window.get("mode") == "at" and stamp.date() != cutoff.date():
                return _decision("unverified", stamp, rule, "所问日期缺少可核验的交易快照。")
            if name in SPECIAL_METRICS:
                first = quote_timestamp(record.get("first_source_time"))
                last = quote_timestamp(record.get("last_source_time"))
                if first is None or last is None or not first <= last <= cutoff:
                    return _decision("unverified", first, rule, "缺少成员真实报价的起止时刻。")
                stamp = first
            state = _market_clock(stamp, cutoff, int(LIVE_AGE.total_seconds()), _QUOTE_ACTION)
        elif name in SPECIAL_METRICS:
            # 资金及两融的业务日期可以早于最近收盘，以实际披露日供引用。
            return _decision("historical" if fixed else "reference", stamp, "按核实的业务日及可见版本引用")
        elif point.get("bar_state") == "forming":
            observed = _stamp(proof.get("observed_at"))
            end = quote_timestamp(point.get("bar_end"))
            if (not group.get("include_partial") or name == "macd_cross" or end != following
                    or end is None or end <= stamp or observed != stamp):
                return _decision("unverified", stamp, rule, "核对形成中行情的实际观测和预计收线时刻。")
            child = _stamp((proof.get("forming_source") or {}).get("latest_closed_child"))
            age = 60 if child == stamp else int(LIVE_AGE.total_seconds())
            state = _market_clock(stamp, cutoff, age, _MINUTE_ACTION)
            if child == stamp and state["status"] == "fresh" and cutoff >= stamp + timedelta(minutes=1):
                state = _decision("stale", stamp, rule, "下一根分钟子线已收，需重新取得形成中观测。")
        else:
            if stamp.date() not in day_ends:
                day_ends[stamp.date()] = _indicator_bar_ends(days, i, period)
            if (point.get("bar_state") != "closed" or quote_timestamp(point.get("bar_end")) != stamp
                    or stamp not in day_ends[stamp.date()]):
                return _decision("unverified", stamp, rule, "核对该周期的实际收线时刻。")
            if terminal and stamp != previous:
                return _decision("stale", stamp, rule, "重新读取截至所问时点最近一根已收行情。")
            state = _decision("fresh", stamp, "按已完成的交易周期引用，下一根收线时重查", expires=following)
        return _decision("historical", stamp, rule) if fixed and state["status"] not in _BAD else state

    points: list[dict[str, Any]] = []
    states: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    source_points = row.get("points") or []
    events = name == "macd_cross"
    for i, point in enumerate(source_points):
        if point.get("value") is None:
            gaps.append(_decision("unverified", None, point.get("reason") or rule))
            points.append(point)
            continue
        state = check(point, terminal=not events and i + 1 == len(source_points))
        if state["status"] in _BAD:
            gaps.append(state)
            if not events:
                points.append({**point, "value": None, "reason": state.get("next_action") or state["rule"]})
        else:
            states.append(state)
            points.append(point)
    if events:
        start, end = _stamp(proof.get("search_start")), _stamp(proof.get("search_end"))
        if (start and end and start <= end and (not since or start >= since) and end <= cutoff
                and proof.get("count") == len(source_points) and (source_points or proof.get("missing_comparisons") == [])):
            window_state = check({"as_of": end.isoformat(), "bar_end": end.isoformat(), "bar_state": "closed"}, terminal=True)
            (gaps if window_state["status"] in _BAD else states).append(window_state)
        else:
            gaps.append(_decision("unverified", end, rule, "核对交叉搜索的起止、覆盖及缺口。"))
    if not states:
        state = gaps[0] if gaps else _decision("unverified", None, rule)
        return {**row, "points": points, "freshness": state, "status": "unavailable",
                "reason": state.get("next_action") or row.get("reason") or state["rule"]}
    if gaps or row["status"] == "partial":
        reason = row.get("reason") or (gaps[0].get("next_action") or gaps[0]["rule"] if gaps else "指标覆盖不全")
        return {**row, "points": points, "status": "partial", "reason": reason,
                "freshness": _decision("partial", states[-1]["as_of"], rule, reason)}
    return {**row, "points": points, "freshness": states[-1]}


def _qualify_market_indicators(args: dict[str, Any], raw: dict[str, Any], now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    """按请求组保留历史、盘中、披露和错误结果，汇总最先到期的可交付观测。"""
    groups = args.get("requests") or []
    results = []
    for row in raw.get("results") or []:
        i = row.get("request_index")
        if row.get("status") not in {"ok", "partial"}:
            results.append({**row, "freshness": _decision("unverified", None, row.get("reason") or "指标证据不全")})
        elif type(i) is int and 0 <= i < len(groups) and isinstance(groups[i], dict):
            results.append(_indicator_row(row, groups[i], now))
        else:
            state = _decision("unverified", None, "指标回执缺少对应的请求组")
            results.append({**row, "freshness": state, "status": "unavailable", "points": [], "reason": state["rule"]})
    parts = {f"{i + 1}/{(r.get('target') or {}).get('code', '')}/{r.get('metric', '')}": r["freshness"]
             for i, r in enumerate(results)}
    state = (dict(next(iter(parts.values()))) if len(parts) == 1
             else _combined(parts, "按标的、指标和时间窗口分别核验", "按指标查看行情或可见性缺口。"))
    statuses = {r["status"] for r in results}
    if not statuses:
        return raw, state
    status = next(iter(statuses)) if len(statuses) == 1 else ("partial" if statuses & {"ok", "partial"} else "unavailable")
    return {**raw, "results": results, "status": status}, state


def _classify(name: str, args: dict[str, Any], raw: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    data = raw.get("data")
    row = data if isinstance(data, dict) else {}
    rows = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    if name == "calculate_expression":
        rule = "纯计算仅对本次公式、输入值、单位和精度有效。"
        if receipt_matches_inputs(args, raw):
            return _decision("reference", None, rule)
        return _decision("unverified", None, rule, "核对公式和输入后重新计算。")
    if name == "get_archived_stock_candidates":
        return _archived_candidates(args, row, now)
    if name in {"stock_select", "explain_stock_move"}:
        return _closed_evidence(name, args, raw, now)
    if name == "fin_base_oper_indicator_query":
        return _operating_disclosures(raw, now)
    if name == "query_trading_day":
        verified = raw.get("source") and raw.get("coverage") and raw.get("status") == "ok"
        return _decision("reference" if verified else "unverified", None, "仅在已核验交易日历的覆盖区间内引用开休市安排")
    if name in {"get_sector_rotation", "get_post_market_review", "get_morning_brief"} and row.get("status") == "unavailable":
        return _decision("unverified", None, "未取得目标交易日的归档", str(row.get("reason") or "") + " " + _DAILY_ACTION)
    if name == "read_benchmark_market":
        return _classify("quote_snapshot" if args.get("kind") == "quote" else "daily_bars", args, raw, now)
    if name == "fin_base_stock_indicator_query":
        parts = {}
        for item in raw.get("results", []):
            window = item.get("time") or {}
            key = f"{item['request_index']}/{item['symbol']}/{item['metric']}"
            day = _day(item.get("as_of"))
            if item.get("status") not in {"ok", "no_event", "not_applicable"}:
                parts[key] = _decision("unverified", day, item.get("reason") or "指标证据不全")
            elif item.get("freshness"):
                parts[key] = item["freshness"]
            elif item.get("financial_basis") == "source_record":
                parts[key] = _decision("reference", day, "按财务库原始列引用，该时间表示库内版本的采集时点")
            elif item.get("metric") in {"open","high","low","close","volume","amount"} and window.get("mode") in {"last_n_sessions","last_n_bars"}:
                dates = [v["trade_date"] for v in (item.get("value") or []) if isinstance(v, dict) and v.get("status") == "ok"]
                parts[key] = _daily("daily_bars", {"end_date":window.get("end")}, {}, {"dates": dates}, now)
            elif window.get("mode") in {"on_date", "range", "report_period"} or window.get("end"):
                parts[key] = _decision("historical", day, "指定时点，按该记录的来源和版本引用")
            elif item.get("basis") == "raw" and item.get("trade_date"):
                parts[key] = _daily("daily_bars", {}, {}, {"dates": [item["trade_date"]]}, now)
            else:
                parts[key] = _decision("reference", day, "按披露日或最后一个已核实的样本引用")
        if len(parts) == 1:
            return dict(next(iter(parts.values())))
        return _combined(parts, "各证券、字段与时间窗口分别核验", "按字段查看缺口并核对来源。")
    if name == "get_factor_research_report":
        stamp = _stamp(row.get("captured_at"))
        if row.get("status") in {"ready", "partial", "no_metrics"} and stamp and stamp <= now:
            return _decision("historical", stamp, "按冻结报告编号、区间和输入版本引用")
        return _decision("unverified", None, "未取得可引用的因子检验归档")
    if name == "get_archived_daily_prices":
        requested = args.get("trade_date") or ""
        observed = _day(row.get("trade_date") if row else requested)
        return _history(observed, requested, now, "精确核对指定交易日的 MySQL 归档", _DAILY_ACTION)
    if name == "quote_snapshot":
        if (row.get("status") == VERIFIED_CLOSE and (day := _day(row.get("trade_date"))) is not None
                and (row.get("close_verification") or {}).get("trade_date") == day.isoformat()):
            rule = "同一证券和交易日的价格已与通达信归档收盘价核对"
            try:
                target = resolve_account_trade_date(now)
            except ValueError:
                return _decision("unverified", day, rule, _QUOTE_ACTION)
            if day == target and (day < now.date() or now.time() >= POSTCLOSE_START):
                return _decision("session_snapshot", day, rule)
            return _decision("stale" if day < target else "unverified", day, rule, _QUOTE_ACTION)
        stamp = quote_timestamp(row.get("as_of"))
        result = _market_clock(stamp, now, int(LIVE_AGE.total_seconds()), _QUOTE_ACTION)
        if row.get("status") in {"unknown_time", "unknown_session", "missing", "source_unavailable"}:
            return _decision("unverified", stamp, result["rule"], _QUOTE_ACTION)
        if row.get("status") == "stale" and result["status"] == "fresh":
            return _decision("stale", stamp, result["rule"], _QUOTE_ACTION)
        return result
    if name in _MINUTE or (name == "get_sector_rotation" and args.get("mode") == "intraday"):
        stamp = minute_as_of(row)
        requested = args.get("trade_date")
        slot = args.get("slot")
        cutoff = _stamp(args.get("known_at"))
        if (slot and (not stamp or stamp.strftime("%H:%M") != slot)
                or cutoff and (not stamp or stamp > cutoff) or stamp and stamp > now):
            return _decision("unverified", stamp, "核对指定分钟、可见截止和源时间", _MINUTE_ACTION)
        if slot or cutoff or requested and _day(requested) != now.date():
            target = requested or (cutoff or now).date().isoformat()
            return _history(stamp, target, now, "按指定日期和已归档分钟引用", _MINUTE_ACTION)
        rotation = name == "get_sector_rotation"
        return _market_clock(stamp, now, _limit("rotation_seconds" if rotation else "minute_seconds"),
                             "等待下一次五分钟板块采样并重查归档。" if rotation else _MINUTE_ACTION)
    if name in _ACCOUNT:
        seconds = _limit("account_seconds")
        rule = f"QMT 账户源读取后 {seconds} 秒"
        if name == "get_portfolio":
            times = raw.get("source_read_times") or {}
            parts = {key: _age(_stamp(value), now, seconds, rule, _ACCOUNT_ACTION) for key, value in times.items()}
            return _combined(parts, rule, _ACCOUNT_ACTION)
        stamp = _stamp(row.get("read_at"))
        state = _age(stamp, now, seconds, rule, _ACCOUNT_ACTION)
        if state["status"] == "fresh":
            try:
                day = resolve_account_trade_date(now)
            except ValueError:
                return _decision("unverified", stamp, rule, "更新可信交易日历后重读 QMT 账户。")
            actual = _day(row.get("trade_date"))
            if actual != day:
                return _decision("stale" if actual and actual < day else "unverified", stamp, rule, _ACCOUNT_ACTION)
        return state
    if name == "get_market_status":
        sentiment = row.get("sentiment") or {}
        parts = {"sentiment": _market_clock(_stamp(sentiment.get("as_of")), now, int(LIVE_AGE.total_seconds()), _QUOTE_ACTION),
                 "environment": _daily(name, {}, {}, row.get("environment") or {}, now)}
        if (latest := _stamp(sentiment.get("latest_as_of"))) and latest > now:
            parts["sentiment"] = _decision("unverified", latest, "参与聚合的报价含未来时间", _QUOTE_ACTION)
        if "volume_as_of" in sentiment:
            parts["volume"] = _daily("daily_bars", {}, {}, {"dates": [sentiment["volume_as_of"]]}, now)
        return _combined(parts, "分别核对情绪成分报价、成交额日线和市场环境交易日", "重新读取市场状态，核对未通过的分项。")
    if name in _DAILY:
        return _daily(name, args, raw, row, now)
    if name == "get_stock_news":
        from client.services.news_refresh import NEWS_FRESH_SECONDS
        refresh = row.get("refresh") or {}
        action = "重查个股新闻第一页，等待该股采集成功后核对。"
        from client.tools.deps import as_int
        if args.get("indexed_only") or as_int(args.get("page"), 1, 1, 50) > 1:
            return _decision("reference", None, "本地索引或后续页，仅按报道发布日期引用", action)
        stamp = _stamp(refresh.get("checked_at")) if refresh.get("status") == "completed" else None
        return _age(stamp, now, NEWS_FRESH_SECONDS, f"该股新闻源成功核查后 {NEWS_FRESH_SECONDS} 秒", action)
    if name == "financial_records":
        period = max((day for item in rows if (day := _day(item.get("report_date")))), default=None)
        if args.get("report_period"):
            return _history(period, args["report_period"], now, "指定财报期末", _FINANCE_ACTION)
        same_quarter = bool(args.get("report_type"))
        days = _limit("same_quarter_days" if same_quarter else "financial_days")
        scope = "所选季度类型" if same_quarter else "最近报告期"
        return _period(period, now, days, f"{scope}期末后 {days} 天；最新披露需核对公告", _FINANCE_ACTION)
    if name == "get_macro_indicators":
        return _macro(rows, now)
    if name in {"get_calendar_events", "get_catalyst_events"}:
        calendar = name == "get_calendar_events"
        seconds = 3600 * _limit("calendar_hours") if calendar else 86400 * _limit("catalyst_days")
        action = "在定时任务中更新财经日历后重查。" if calendar else "更新催化剂排期并核对发布机构原文。"
        rule = f"逐条按采集核验时间检查，最长 {seconds // 3600} 小时"
        checks = [_age(_stamp(item.get("verified_at")), now, seconds, rule, action) for item in rows]
        if not checks:
            return _decision("unverified", None, rule, action)
        statuses = {entry["status"] for entry in checks}
        oldest = min((entry["as_of"] for entry in checks if entry["as_of"]), default=None)
        status = next(iter(statuses)) if len(statuses) == 1 else "partial"
        result = _decision(status, oldest, rule, action if status in _BAD else "")
        result["counts"] = {key: sum(entry["status"] == key for entry in checks) for key in sorted(statuses)}
        expiries = [entry["expires_at"] for entry in checks if entry.get("expires_at")]
        if expiries:
            result["expires_at"] = min(expiries)
        return result
    if name == "get_report_data":
        days = _limit("report_days")
        day = max((d for item in rows if item.get("broker") != "一致预期" and (d := _day(item.get("report_date")))), default=None)
        result = _period(day, now, days, f"机构观点发表后 {days} 天；逐篇引用原日期", "更新研报索引并核对最新机构原文。")
        if result["status"] == "fresh":
            result["status"] = "reference"
        return result
    if name == "get_news_sentiment":
        source = row.get("stock") or row
        stamp = _stamp(source.get("latest_publication"))
        days = int(source.get("days") or 7)
        action = "核对窗口内最新报道；需要当前舆情时，先刷新个股新闻，再查情绪分析覆盖。"
        result = _age(stamp, now, days * 86400, f"以近 {days} 天已收录报道聚合，不能证明外部来源齐全", action)
        if result["status"] == "fresh":
            result.update(status="reference", next_action=action)
        return result
    if name in {"get_public_daily_closes", "get_public_stock_daily", "fetch_concept_history"}:
        dates = row.get("dates") or []
        end = _day(args.get("end_date"))
        day = _day(dates[-1] if dates else row.get("as_of"))
        start = _day(args.get("start_date"))
        if day and end and (not start or start <= day) and day <= end and day <= now.date():
            if name == "get_public_stock_daily":
                rule = "按所需收盘日核对腾讯财经实际返回的前复权日线"
                return _decision("fresh", day, rule) if day == end else _decision("stale", day, rule, _DAILY_ACTION)
            return _decision("historical", day, "仅按请求区间内实际取得的日线引用")
        return _decision("unverified", day, "核对日线实际截止日", _DAILY_ACTION)
    if name == "get_trade_plan":
        expiries = [_stamp(item.get("expires_at")) for item in ([row] if row else rows)]
        expiry = min((x for x in expiries if x is not None), default=None)
        action = "重新读取生效计划，核对版本和到期时间。"
        if expiries and (None in expiries or expiry is None or expiry <= now):
            return _decision("unverified" if None in expiries else "stale", expiry, "按计划自身到期时间", action)
        return _decision("fresh", now, "本次读取的计划状态；复用至最早到期时间", expires=expiry)
    if name == "get_system_health":
        stamp = now if args.get("scope") == "alerts" else _stamp(row.get("checked_at"))
        return _age(stamp, now, 30, "组件探测或告警队列观察后 30 秒", "重新运行组件体检或读取告警队列。")
    if name == "get_data_health":
        parts = {key: _age(_stamp(section.get("checked_at")), now, 300, "数据盘点后 5 分钟", "重新读取数据体检。")
                 for key, section in row.items() if key in {"inventory", "gaps"} and isinstance(section, dict)}
        if "tasks" in row:
            parts["tasks"] = _decision("reference" if isinstance(row["tasks"], list) else "unverified", None,
                                       "采集历史按各次运行日期引用", "核对任务运行记录。")
        return _combined(parts, "逐项核对数据盘点和采集记录", "重查相应体检分项并核对采集历史。")
    if name == "query_plan_disclosures":
        if row.get("disclosure_status") not in {"available", "empty"}:
            return _decision("unverified", None, "按证券和指定日期核查巨潮公告索引", "核实证券在巨潮的披露范围。")
        if args.get("as_of_date"):
            cutoff = _day(args["as_of_date"])
            if cutoff is None or cutoff > now.date():
                return _decision("unverified", cutoff, "公告索引截止日不能晚于核查日", "以已到达的日期重新查询公告索引。")
            if cutoff < now.date():
                return _decision("historical", cutoff, "公告索引仅核查至所选日期，条目按披露日引用")
        return _decision("fresh", now, "本次公告源核查；索引条目按本身披露日期引用", expires=now + timedelta(minutes=5))
    if name in _PUBLIC_DISCLOSURE_TOOLS:
        rule = "公开披露资料按实际证据及查询截止引用"
        source = raw.get("cutoff") or raw.get("known_at")
        day = _day(source) if isinstance(source, str) and len(source) == 10 else None
        cutoff = _stamp(source) if day is None else None
        status = raw.get("status")
        if status not in {"ok", "no_event", "partial", "ambiguous"} or not (
            (day and day <= now.date()) or (cutoff and cutoff <= now)
        ):
            return _decision("unverified", None, rule, "核对披露截止与正式资料覆盖。")
        return _decision("partial" if status == "partial" else "reference", day or cutoff, rule)
    if name in _DOCUMENTS or name.startswith("mcp_"):
        return _decision("reference", None, "档案、目录或外部来源；仅按记录自身日期及版本引用",
                         "涉及当前状态时，另查具有可核验源时点的对应工具。")
    return None


def qualify(name: str, args: dict[str, Any], raw: Any, *, now: datetime | None = None) -> Any:
    """保留源结果与错误契约，限制无法核验的账户值和实时判断，并把时效置于载荷开头。"""
    if not isinstance(raw, dict):
        return raw
    now = (now or now_beijing()).astimezone(BEIJING)
    failed = bool(raw.get("error")) or raw.get("ok") is False
    if failed and name not in {"calculate_expression", "get_archived_stock_candidates"} | _PUBLIC_DISCLOSURE_TOOLS:
        reason = str(raw.get("reason_code") or "")
        delay = 30
        if name == "get_stock_news" and isinstance(raw.get("data"), dict) and "refresh" in raw["data"]:
            status = raw["data"]["refresh"].get("status")
            pending = status in {"collecting", "busy"}
            action = "等待当前新闻采集结束，再查询第一页。" if pending else "检查新闻采集失败的来源后重新查询第一页。"
            state = _decision("unverified", None, "新闻源尚未完成本次检查", action)
            delay = 5 if pending else 30
        elif name in _SOURCE_RETRY and (reason.endswith("_unavailable") or reason in {
                "upstream_timeout", "source_timeout", "connection_error", "source_busy", "source_rate_limited"}):
            state = _decision("unverified", None, "本次查询未取得源数据", _SOURCE_RETRY[name])
        else:
            return raw
        state.update(checked_at=now.isoformat(), recheck_at=(now + timedelta(seconds=delay)).isoformat())
        return {"freshness": state, **raw}
    if name == MARKET_INDICATORS:
        raw, state = _qualify_market_indicators(args, raw, now)
    else:
        state = _classify(name, args, {} if failed else raw, now)
    if state is None:
        return raw
    state["checked_at"] = now.isoformat()
    if state["status"] != "historical" and name != "calculate_expression":
        # 日历切段、跨日、业务到期三个边界中最早的一个使同轮缓存失效。
        midnight = datetime.combine(now.date() + timedelta(days=1), time.min, BEIJING)
        boundaries = [midnight]
        if name != MARKET_INDICATORS or state["status"] in _BAD or not state.get("expires_at"):
            boundaries.append(now + timedelta(seconds=30 if state["status"] in _BAD else 300))
        boundaries.extend(moment for hh, mm in ((9, 30), (11, 30), (13, 0), (15, 0))
                          if (moment := now.replace(hour=hh, minute=mm, second=0, microsecond=0)) > now)
        if (expiry := _stamp(state.get("expires_at"))) and expiry >= now:
            boundaries.append(expiry)
        state["recheck_at"] = min(boundaries).isoformat()
    if state["status"] == "unverified" and not raw.get("error"):
        if name == "get_archived_stock_candidates":
            return {"freshness": state, "error": "无法核实选股归档的实际交易日。",
                    "reason_code": raw.get("reason_code") or "archived_candidates_unavailable"}
        if name == "calculate_expression":
            return {"freshness": state, "status": "invalid_request", "error": "计算回执与本次输入不一致。",
                    "result": None, "unit": raw.get("unit", "")}
    if name in _ACCOUNT | {"get_trade_plan", "get_intraday_tactics", "analyze_intraday", "review_signal"} and state["status"] in _BAD:
        return {"freshness": state, "ok": False, "error": freshness_note(state), "reason_code": f"tool_data_{state['status']}"}
    if name == "get_portfolio":
        raw = {**raw, "data": _portfolio_prices(raw["data"], now, state)}
    elif (name == "get_market_overview" and isinstance(raw.get("data"), dict)
          and isinstance(raw["data"].get("overview"), dict)):
        from client.services.chat_fact_summary import market_overview_for_agent

        data = raw["data"]
        raw = {**raw, "data": {**data, "overview": market_overview_for_agent(data["overview"])}}
    elif name in {"get_calendar_events", "get_catalyst_events"} and state["status"] == "partial":
        seconds = 3600 * _limit("calendar_hours") if name == "get_calendar_events" else 86400 * _limit("catalyst_days")
        raw = {**raw, "data": [{**item, "freshness_status": _age(_stamp(item.get("verified_at")), now, seconds, "", "")["status"]}
                               for item in raw["data"]]}
    return {"freshness": state, **{key: value for key, value in raw.items() if key != "freshness"}}


def needs_reread(state: Any) -> bool:
    """同一轮再次消费时核对宿主签发的最早重查时间。"""
    stamp = _stamp(state.get("recheck_at")) if isinstance(state, dict) else None
    return stamp is not None and now_beijing() >= stamp


def freshness_note(state: dict[str, Any]) -> str:
    """给直接宿主答复和分析缺口共用的时效说明。"""
    label = {"stale": "数据已过期", "unverified": "数据时点未核实", "partial": "部分数据时效未通过", "session_snapshot": "休市快照",
             "reference": "仅供按来源引用"}.get(state.get("status"), "")
    if not label:
        return state.get("price_note", "")
    stamp = f"（截至 {state['as_of']}）" if state.get("as_of") else ""
    parts = "、".join(key for key, value in state.get("components", {}).items() if value["status"] in _BAD)
    detail = f"涉及 {parts}。" if parts else ""
    return f"{label}{stamp}。{detail}{state.get('next_action', '')}"
