"""股票快照和周期日线的取证与聚合。"""
from __future__ import annotations

from datetime import date, datetime
from itertools import groupby
from math import isfinite
from typing import Any

from client.services.calculator import calculate_expression
from client.services.market_quote_time import quote_timestamp
from client.services.report_dates import closed_trade_window, resolve_account_trade_date
from client.services.trading_calendar import get_calendar
from client.services.stock_indicators import IndicatorGroup, gap, price_history, price_point, summarize, unit_for

LIMIT_FIELDS = {"limit_up_price": "UpStopPrice", "limit_down_price": "DownStopPrice"}
QUOTE_INFO = {"name", "exchange", "market_open", "checked_at", "source_updated_at", "as_of"}
DATED_SNAPSHOT = {"last_price", "reference_close", "change", "change_pct", "amplitude_pct",
                  "order_book", "best_bid_ask", *LIMIT_FIELDS, *QUOTE_INFO}
SNAPSHOT_FIELDS = DATED_SNAPSHOT | {"open", "high", "low", "volume", "amount"}


def snapshot_metrics(group: IndicatorGroup, snapshot_only: bool = False) -> list[str]:
    """指定日的成交四价默认读日线，明确限定快照时按快照字段取证。"""
    if group.time.mode not in {"latest", "on_date", "last_closed_session", "last_snapshot", "live"}:
        return []
    fields = DATED_SNAPSHOT if group.time.mode in {"on_date", "last_closed_session"} and not snapshot_only else SNAPSHOT_FIELDS
    return [m for m in group.metrics if m in fields]


def snapshot_day(group: IndicatorGroup, cutoff: datetime) -> date:
    """按显式交易日、最近完整交易日或最近开盘日确定所问日期。"""
    if group.time.date:
        return date.fromisoformat(group.time.date)
    if group.time.mode == "last_closed_session":
        return closed_trade_window(cutoff.date(), 1, now=cutoff)[-1]
    return resolve_account_trade_date(cutoff)


def with_archived_quotes(batch: dict[str, Any], codes: list[str], day: date, cutoff: datetime) -> dict[str, Any]:
    """按证券、交易日和源时间从实际观测与日末留存中选择最近一笔。"""
    from client.services.stock_quote_archive import archived_quotes

    data = dict(batch.get("data", {}))
    for code, saved in archived_quotes(codes, day, cutoff).items():
        current = data.get(code) or {}
        stamp = quote_timestamp(current.get("as_of"))
        archived = quote_timestamp(saved.get("as_of"))
        if archived and (current.get("source") != "qmt_shared" or current.get("code") != code or not stamp
                         or stamp.date() != day or stamp > cutoff or archived > stamp):
            data[code] = saved
    return {**batch, "data": data}


def contract_limits(source: Any, targets: dict[str, list[str]], group: IndicatorGroup,
                    cutoff: datetime) -> dict[str, dict[str, Any]]:
    """批读实际合约限制，以合约自身的交易日为证据，禁止按昨收比例估算。"""
    from client.services.market_monitor import _limits
    from client.services.market_read_budget import MarketReadError

    read = getattr(source, "read_instrument_limits", None)
    if not targets or not callable(read):
        return {}
    try:
        target_day = snapshot_day(group, cutoff)
        records = read(list(targets))
    except (ConnectionError, TimeoutError, OSError, ValueError, MarketReadError) as exc:
        return {s: {m: gap(f"合约限价读取失败（{exc}）", source="QMT 合约资料") for m in fields} for s, fields in targets.items()}
    result = {}
    for symbol, fields in targets.items():
        row = records.get(symbol) or {}
        bounds = _limits(row.get("UpStopPrice"), row.get("DownStopPrice"))
        if not bounds or str(row.get("TradingDay")) != target_day.strftime("%Y%m%d"):
            result[symbol] = {m: gap("合约资料没有所问交易日的有效限价", source="QMT 合约资料",
                                     requested_trade_date=str(target_day)) for m in fields}
            continue
        result[symbol] = {
            m: {"status": "ok", "value": float(row[LIMIT_FIELDS[m]]), "unit": "元/股", "basis": "raw",
                "trade_date": str(target_day), "as_of": str(target_day), "time_precision": "date",
                "source": "QMT 合约资料", "source_field": LIMIT_FIELDS[m],
                "evidence_ref": f"QMT/get_instrument_limits/{symbol}/{target_day}/{LIMIT_FIELDS[m]}"}
            for m in fields}
    return result


def positive(value: Any) -> float | None:
    """只接受数据源实际记录的有限正数。"""
    return value if type(value) in (int, float) and isfinite(value) and value > 0 else None


def order_book(row: dict[str, Any], group: IndicatorGroup, facts: dict[str, Any]) -> dict[str, Any]:
    """按原始档位配对价量，保留空档、缺档及来源数量精度。"""
    sides = [group.book_side] if group.book_side else ["bid", "ask"]
    result = {}
    missing = []
    for side in sides:
        prices = row.get(side + "_prices")
        volumes = row.get(side + "_vols")
        prices = prices if isinstance(prices, (tuple, list)) else []
        volumes = volumes if isinstance(volumes, (tuple, list)) else []
        depth = max(len(prices), len(volumes))
        levels = [group.book_level] if group.book_level else range(1, depth + 1)
        label = "买" if side == "bid" else "卖"
        unit = row.get("book_quantity_unit")
        if not unit and row.get("source") == "qmt_shared" and row["code"].endswith((".SH", ".SZ")) and depth <= 5:
            unit = "手"
        result[side] = []
        if not depth:
            missing.append(f"{label}盘缺少源记录")
        for level in levels:
            i = level - 1
            raw_price = prices[i] if i < len(prices) else None
            raw_qty = volumes[i] if i < len(volumes) else None
            price = positive(raw_price)
            quantity = raw_qty if type(raw_qty) in (float, int) and isfinite(raw_qty) and raw_qty >= 0 else None
            qty_unit = unit
            state = "ok"
            if type(raw_price) in (int, float) and raw_price == 0 and quantity == 0:
                state = "empty"
            elif price is None or quantity is None or not unit:
                state = "partial"
                missing.append(f"{label}{level}档的价格、数量或数量单位缺少源记录")
            elif group.display_unit == "手" and unit == "股":
                quantity, qty_unit = quantity / 100, "手"
            elif group.display_unit in {"手", "股"} and group.display_unit != unit:
                state = "partial"
                missing.append(f"{label}{level}档源数量以{unit}计，无法核实精确{group.display_unit}数")
            if i < depth:
                result[side].append({"level": level, "price": price, "quantity": quantity,
                                     "quantity_unit": qty_unit, "status": state})
    if not any(p["price"] is not None or p["quantity"] is not None for levels in result.values() for p in levels):
        return gap("所问盘口档位未取得", **facts)
    return {"status": "partial" if missing else "ok", "value": result, **facts, "price_unit": "元/股",
            **({"reason": "；".join(dict.fromkeys(missing))} if missing else {})}


def snapshot_fields(symbol: str, metrics: list[str], batch: dict[str, Any], cutoff: datetime,
                    group: IndicatorGroup) -> dict[str, dict[str, Any]]:
    """核对证券、时间和原始报价；仅价格通过收盘核验时只交付该项。"""
    from client.services.readonly_quotes import missing_quote
    from client.tools.query_freshness import qualify

    if group.time.mode == "live":
        from client.services.market_quote_time import quote_context

        session = quote_context(cutoff, get_calendar())
        if session["market_open"] is False:
            meta = {"source": "市场交易日历", "as_of": session["checked_at"], "checked_at": session["checked_at"],
                    "evidence_ref": f"交易日历/{symbol}/{cutoff.isoformat()}", "basis": "raw"}
            return {m: ({"status": "ok", "value": session[m], **meta} if m in {"checked_at", "market_open"}
                       else gap("所问时点已休市，没有盘中实时行情", source=meta["source"], as_of=None,
                                checked_at=session["checked_at"], reason_code="market_closed")) for m in metrics}
    row = batch["data"].get(symbol)
    if not row or row.get("code") != symbol:
        cause = missing_quote(batch, symbol).get("reason_code") if not row else "quote_symbol_mismatch"
        return {m: gap(f"未取得该证券的报价（{cause}）", source="行情读取器", reason_code=cause) for m in metrics}
    stamp, status, day = quote_timestamp(row.get("as_of")), row.get("status"), row.get("trade_date")
    state = qualify("quote_snapshot", {}, {"data": row}, now=cutoff).get("freshness", {})
    proof = row.get("close_verification") or {}
    verified = status == "verified_close" and day and proof.get("trade_date") == day
    facts = {"source": row.get("source"), "as_of": row.get("as_of") or (day if verified else None),
             "trade_date": day, "checked_at": row.get("checked_at"), "quote_status": status, "freshness": state, "basis": "raw",
             "evidence_ref": f"{row.get('source')}/{symbol}/{row.get('as_of') or day}"}
    eligible = state.get("status") in {"fresh", "session_snapshot"} and (verified or (stamp and stamp <= cutoff))
    dated_snapshot = False
    dated_request = group.time.mode in {"on_date", "last_closed_session", "last_snapshot"}
    if stamp and stamp <= cutoff and row.get("source") == "qmt_shared" and not verified:
        try:
            calendar = get_calendar()
            dated_snapshot = (not calendar.is_degraded(stamp.date()) and calendar.is_trading_day(stamp.date())
                              and day == stamp.date().isoformat() == str(snapshot_day(group, cutoff))
                              and (dated_request or (group.time.mode == "latest" and status in {"market_closed", "archived_snapshot"})))
        except ValueError:
            dated_snapshot = False
    if dated_request:
        eligible = False
    elif group.time.mode == "live":
        eligible = bool(eligible and status == "live" and state.get("status") == "fresh")
    if dated_request and not dated_snapshot:
        return {m: gap("未留存所问交易日、截止时间以内的有效行情快照", source="行情读取器",
                       requested_trade_date=group.time.date, as_of=None, trade_date=None,
                       reason_code="snapshot_outside_window") for m in metrics}
    if verified:
        facts["close_verification"] = proof
    price = positive(row.get("last_price"))
    reference = positive(row.get("last_close") if row.get("source") in {"tencent", "sina"} else row.get("reference_close_observed"))
    values = {m: positive(row.get(m)) for m in ("last_price", "open", "high", "low")}
    values.update(reference_close=reference, amount=row.get("observed_amount"), volume=row.get("observed_volume_shares"))
    values.update(limit_up_price=positive(row.get("up_stop")), limit_down_price=positive(row.get("down_stop")))
    calc = {}
    if reference and price:
        prices = {"last_price": price, "reference_close": reference}
        formulas = {"change": ("last_price - reference_close", prices), "change_pct": ("(last_price / reference_close - 1) * 100", prices)}
        if values["high"] and values["low"] and values["high"] >= values["low"]:
            formulas["amplitude_pct"] = ("(high - low) / reference_close * 100", {
                "high": values["high"], "low": values["low"], "reference_close": reference})
        for m in set(metrics) & formulas.keys():
            formula, inputs = formulas[m]
            receipt = calculate_expression(formula, inputs, unit_for(m) or "")
            if receipt["status"] == "ok":
                values[m] = float(receipt["result"])
                calc[m] = {**receipt, "inputs": inputs}
    info = {"name": row.get("name"), "exchange": symbol.split(".")[1], "market_open": row.get("market_open"),
            "checked_at": row.get("checked_at"), "source_updated_at": row.get("source_updated_at"), "as_of": row.get("as_of")}
    result = {}
    for m in metrics:
        meta = {**facts, "unit": unit_for(m)}
        if dated_snapshot and (dated_request or m in DATED_SNAPSHOT - {"last_price"}):
            label = "historical" if group.time.mode == "on_date" else "session_snapshot"
            meta["freshness"] = {"status": label, "as_of": row["as_of"], "rule": "按所问交易日引用保留的带时标快照"}
        elif not eligible:
            result[m] = gap("该快照缺少符合所问时点的交易时间或收盘核验", **meta)
            continue
        if verified and m != "last_price":
            result[m] = gap("收盘归档只核验了最新成交价", **meta)
        elif m in QUOTE_INFO:
            value = info[m]
            result[m] = ({"status": "ok", "value": value, **meta} if value is not None and value != "" and
                         (m != "name" or value != symbol) else gap("快照未记录该元数据", **meta))
        elif m == "volume" and values["volume"] is None and row.get("observed_volume_hands") is not None:
            result[m] = {"status": "ok", "value": row["observed_volume_hands"], **meta, "unit": "手"}
        elif m == "order_book":
            result[m] = order_book(row, group, meta)
        elif m == "best_bid_ask":
            sides = {s: arr[0] for s in ("bid", "ask") if (arr := row.get(s + "_prices")) and positive(arr[0])}
            result[m] = ({"status": "ok" if len(sides) == 2 else "partial", "value": sides, **meta,
                          **({"reason": "另一侧没有可核验的挂单"} if len(sides) == 1 else {})} if sides
                         else gap("快照没有有效的买一、卖一挂单", **meta))
        elif type(value := values.get(m)) in (float, int) and isfinite(value) and (m not in {"volume", "amount"} or value >= 0):
            result[m] = {"status": "ok", "value": value, **meta}
            if m in calc:
                result[m]["calculation"] = calc[m]
        else:
            result[m] = gap("快照未提供经核验的原始字段", **meta)
    return result


def period_values(group: IndicatorGroup, symbol: str, metrics: list[str], end: date, cutoff: datetime,
                  local_only: bool) -> dict[str, dict[str, Any]]:
    """按截至日聚合已收盘的日线，同时记录对应自然周期是否收完。"""
    from client.services.qmt_fallback import _period_start

    verified = get_calendar().verified_days()
    last = closed_trade_window(end, 1, now=cutoff, calendar=verified)[-1]
    period = {"W": "1w", "M": "1M", "Q": "1Q", "Y": "1Y"}[group.time.period]
    windows = []
    for _, it in groupby(verified.days, key=lambda d: _period_start(d, period)):
        scheduled = list(it)
        if scheduled[0] > last:
            break
        if scheduled[0] == verified.days[0]:
            continue
        complete = scheduled[-1] <= last and scheduled[-1] < verified.days[-1]
        if complete or group.time.include_partial is not False:
            windows.append(([day for day in scheduled if day <= last], complete))
    if (group.time.include_partial is True and group.time.n == 1
            and _period_start(last, period) < _period_start(end, period)):
        raise ValueError("所问当期截至该时点还没有已收盘的交易日")
    windows = windows[-group.time.n:]
    if not windows:
        raise ValueError("交易日历没有覆盖所问的完整周期")
    first_period, _ = windows[0]
    last_period, _ = windows[-1]
    origin, bars, proof = price_history(group, symbol, first_period[0], last_period[-1], cutoff, local_only)
    evidence = proof.pop("daily_evidence", {})
    result = {}
    for metric in metrics:
        points = []
        for days, complete in windows:
            values = [price_point(bars.get(str(d)), metric, d, origin, evidence=evidence.get(str(d))) for d in days]
            missing = [p["requested_trade_date"] for p in values if p["status"] != "ok"]
            traded = [p for p in values if p["status"] == "ok"]
            first_trade = traded[0]["trade_date"] if traded else None
            last_trade = traded[-1]["trade_date"] if traded else None
            info = {"start": str(days[0]), "end": str(days[-1]), "trade_date": last_trade, "period": group.time.period,
                    "period_complete": complete, "first_trade_date": first_trade, "last_trade_date": last_trade,
                    "as_of": last_trade, **proof, "unit": unit_for(metric),
                    "evidence_ref": f"{origin}#{days[0]}/{days[-1]}",
                    "coverage": {"expected": len(days), "available": len(traded), "missing": missing}}
            if evidence and traded:
                anchors = {p["adjustment_date"] for p in traded}
                info["adjustment_date"] = next(iter(anchors)) if len(anchors) == 1 else None
                info["versions_by_day"] = {p["trade_date"]: p["data_version"] for p in traded}
                if metric in {"high", "low"} and len(traded) > 1 and info["adjustment_date"] is None:
                    points.append(gap("周期各日缺少可核对的共同复权基准，无法比较高低价", **info))
                    continue
                if metric in {"open", "close"}:
                    info["adjustment_date"] = traded[0 if metric == "open" else -1]["adjustment_date"]
            if not traded or (missing and not group.time.allow_missing_sessions):
                points.append(gap("周期内缺少原始成交日线", **info))
                continue
            nums = [p["value"] for p in traded]
            value = {"open": nums[0], "high": max(nums), "low": min(nums), "close": nums[-1]}.get(metric)
            points.append({"status": "partial" if missing else "ok", "value": value if value is not None else sum(nums), **info})
        state = summarize(points)
        if len(points) < group.time.n and state == "ok":
            state = "partial"
        result[metric] = {"status": state, "value": points if state != "unavailable" else None, **proof,
                          "unit": unit_for(metric), "evidence_ref": origin,
                          "as_of": points[-1]["as_of"], "coverage": {"expected": group.time.n,
                          "available": sum(v["value"] is not None for v in points),
                          "missing": [d for p in points for d in p["coverage"]["missing"]]},
                          "period_coverage": [{k: p[k] for k in ("start", "end", "period_complete", "coverage")} for p in points],
                          **({"reason": next((p["reason"] for p in points if p.get("reason")),
                                            "所问周期没有完全覆盖")} if state != "ok" else {})}
    return result
