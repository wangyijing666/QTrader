"""按证券、交易日、可见时点和股份类别核对股本及三项派生指标。"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any

import requests

from client.services import db_pool, stock_indicators as indicators
from client.services.calculator import calculate_expression
from client.services.market_quote_time import quote_timestamp
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING, closed_trade_window, resolve_account_trade_date
from client.services.trading_calendar import get_calendar

SHARES = {"total_shares", "float_shares"}
DERIVED = {"market_cap", "float_cap", "turnover_rate"}
EQUITY_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EQUITY_COLUMNS = "SECUCODE,END_DATE,NOTICE_DATE,INFO_CODE,TOTAL_SHARES,TOTAL_A_SHARES,LISTED_A_SHARES,H_FREE_SHARE,B_FREE_SHARE"


def equity_history(symbol: str, first: date, last: date) -> list[dict[str, Any]]:
    """从目标末日向前读取完整股本变动，包含窗口起日以前最后生效的记录。"""
    params = {"reportName": "RPT_F10_EH_EQUITY", "columns": EQUITY_COLUMNS, "source": "WEB", "client": "WEB",
              "filter": f"""(SECUCODE="{symbol}")(END_DATE<='{last}')""", "sortColumns": "END_DATE,NOTICE_DATE",
              "sortTypes": "-1,-1", "pageSize": 100}
    records = []
    page = 1
    while True:
        response = requests.get(EQUITY_URL, params={**params, "pageNumber": page}, timeout=(3, 8))
        response.raise_for_status()
        payload = response.json()
        result = payload.get("result") or {}
        rows = result.get("data")
        if not payload.get("success") or not isinstance(rows, list) or not isinstance(result.get("pages"), int):
            raise ValueError("股本变动来源未返回可核验的记录集")
        if any(not isinstance(r, dict) or r.get("SECUCODE") != symbol or not r.get("END_DATE") for r in rows):
            raise ValueError("股本变动记录缺少匹配的证券或生效日")
        for row in rows:
            date.fromisoformat(str(row["END_DATE"])[:10])
            if row.get("NOTICE_DATE"):
                date.fromisoformat(str(row["NOTICE_DATE"])[:10])
        records.extend(rows)
        if not rows or page >= int(result["pages"]):
            return records
        # 再多跨过一个生效日，确保起日前最近一次变更的各披露版本都在集合中。
        if len({str(r["END_DATE"])[:10] for r in rows if str(r["END_DATE"])[:10] < str(first)}) >= 2:
            return records
        page += 1


def select_disclosure(records: list[dict[str, Any]], day: date, cutoff: datetime) -> dict[str, Any] | None:
    """只采纳当日最近生效、截至所问时点已可见的披露版本。同日仅有日期按日终处理。"""
    eligible = [r for r in records if r.get("END_DATE") and str(r["END_DATE"])[:10] <= str(day)]
    if not eligible:
        return None
    effective = max(str(r["END_DATE"])[:10] for r in eligible)
    visible = [r for r in eligible if str(r["END_DATE"])[:10] == effective and re.fullmatch(r"AN\d+", str(r.get("INFO_CODE"))) and r.get("NOTICE_DATE")
               and datetime.combine(date.fromisoformat(str(r["NOTICE_DATE"])[:10]), time.max, BEIJING) <= cutoff]
    if not visible:
        return None
    latest = max(str(r["NOTICE_DATE"]) for r in visible)
    versions = [r for r in visible if str(r["NOTICE_DATE"]) == latest]
    fields = ("TOTAL_SHARES", "TOTAL_A_SHARES", "LISTED_A_SHARES", "H_FREE_SHARE", "B_FREE_SHARE")
    return versions[0] if len({tuple(r.get(k) for k in fields) for r in versions}) == 1 else None


def save_observations(symbol: str, observed: datetime, rows: list[tuple[date, str, dict[str, Any]]]) -> None:
    """一次写入本次实际取得的资料，采集时间独立于交易日及公告日。"""
    if rows:
        with db_pool.transaction(db_pool.get_conn()) as cursor:
            cursor.executemany("INSERT INTO stock_share_capital_evidence(stock_code,trade_date,source,captured_at,payload_json)"
                               " VALUES(%s,%s,%s,%s,%s)", [(symbol, d, src, observed.astimezone(BEIJING).replace(tzinfo=None),
                               json.dumps(row, ensure_ascii=False, allow_nan=False)) for d, src, row in rows])


def local_observations(symbol: str, first: date, last: date, cutoff: datetime) -> dict[tuple[date, str], dict[str, Any]]:
    """仅重放当时已入库的同证券、同交易日资料。"""
    rows = db_pool.execute_query("SELECT trade_date,source,captured_at,payload_json FROM (SELECT trade_date,source,captured_at,"
                                 "payload_json,ROW_NUMBER() OVER (PARTITION BY trade_date,source ORDER BY captured_at DESC) AS rn "
                                 "FROM stock_share_capital_evidence WHERE stock_code=%s AND trade_date BETWEEN %s AND %s "
                                 "AND captured_at<=%s) versions WHERE rn=1",
                                 (symbol, first, last, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
    return {(r["trade_date"], r["source"]): {**json.loads(r["payload_json"]),
             "captured_at": r["captured_at"].replace(tzinfo=BEIJING).isoformat()} for r in rows}


def share_count(value: Any) -> int | None:
    """只接受有限、正的整数股，保留零值与缺数的区别。"""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return int(number) if number.is_finite() and number > 0 and number == number.to_integral_value() else None


def capital_dates(group: indicators.IndicatorGroup, cutoff: datetime) -> tuple[date, ...]:
    """使用交易日历定位股本查询，指定日必须本身就是交易日。"""
    window = group.time
    if window.mode in {"latest", "last_snapshot", "live", "on_date"}:
        day = date.fromisoformat(window.date) if window.date else resolve_account_trade_date(cutoff)
        calendar = get_calendar()
        if day > cutoff.date() or calendar.is_degraded(day) or not calendar.is_trading_day(day):
            raise ValueError("所问日期并非截至该时点已核实的交易日")
        return (day,)
    if window.mode in {"last_closed_session", "range", "last_n_sessions"}:
        end = date.fromisoformat(window.end) if window.end else cutoff.date()
        days = closed_trade_window(end, window.n or 1, now=cutoff,
                                   start=date.fromisoformat(window.start) if window.start else None)
        if days:
            return days
    raise ValueError("股本及市值需要可核实的交易日或交易日区间")


def share_inputs(symbol: str, day: date, contract: dict[str, Any], disclosure: dict[str, Any] | None
                 ) -> dict[str, dict[str, Any]]:
    """逐字段对齐同日 QMT 合约与生效披露，A 股股类由股本结构证明。"""
    valid_contract = (contract.get("InstrumentID"), contract.get("ExchangeID"), str(contract.get("TradingDay"))) == (
        *symbol.split("."), day.strftime("%Y%m%d"))
    filing = disclosure if disclosure and disclosure.get("SECUCODE") == symbol else {}
    ref = (f"https://data.eastmoney.com/notices/detail/{symbol[:6]}/{filing['INFO_CODE']}.html" if filing else None)
    data = {}
    for metric, field, prefix, scope in (
        ("total_shares", "TOTAL_SHARES", "Total", "公司全部股类"), ("float_shares", "LISTED_A_SHARES", "Float", "上市流通 A 股"),
        ("total_a_shares", "TOTAL_A_SHARES", "", "全部已发行 A 股")):
        aliases = [contract[k] for k in (prefix + "Volume", prefix + "Volumn") if valid_contract and prefix and contract.get(k) is not None]
        counts = {share_count(v) for v in aliases}
        stated = share_count(filing.get(field))
        facts = {"symbol": symbol, "trade_date": str(day), "as_of": str(day), "unit": "股", "scope": scope,
                 "effective_date": str(filing["END_DATE"])[:10] if filing else None,
                 "published_at": str(filing["NOTICE_DATE"])[:10] if filing else None, "source_field": field,
                 "source": "东方财富 F10 股本变动披露", "evidence_ref": ref}
        if filing.get("captured_at"):
            facts["disclosure_captured_at"] = filing["captured_at"]
        if valid_contract and contract.get("captured_at"):
            facts["contract_captured_at"] = contract["captured_at"]
        contract_ref = f"QMT/get_instrumentdetail/{symbol}/{day}/{prefix}Volume"
        if counts and (None in counts or len(counts) != 1 or (stated is not None and stated not in counts)):
            data[metric] = indicators.gap("同日合约字段无效或与股本披露数值不一致", **facts, contract_ref=contract_ref)
        elif stated is not None:
            data[metric] = {"status": "ok", "value": stated, **facts, **({"contract_ref": contract_ref} if counts else {})}
        elif metric == "total_shares" and counts:
            data[metric] = {**facts, "status": "ok", "value": next(iter(counts)), "source": "QMT 当日证券合约",
                            "source_field": prefix + "Volume", "evidence_ref": contract_ref, "effective_date": None,
                            "published_at": None}
        else:
            data[metric] = indicators.gap("缺少该交易日已生效、可见且股类明确的股本记录", **facts)
    total, issued, listed = (data[k]["value"] for k in ("total_shares", "total_a_shares", "float_shares"))
    if total and issued and issued > total:
        for key in ("total_a_shares", "total_shares"):
            data[key].update(status="unavailable", value=None, reason="已发行 A 股股数超过公司总股本，股本记录不一致")
    if listed and any(listed > ceiling for ceiling in (total, issued) if ceiling):
        data["float_shares"].update(status="unavailable", value=None, reason="流通 A 股超过已发行股本，股本记录不一致")
    return data


def capital_calculation(metric: str, price_or_volume: dict[str, Any], shares: dict[str, Any], share_key: str) -> dict[str, Any]:
    """按已核实的同日输入执行固定股本算式，回执随业务结果返回。"""
    turnover = metric == "turnover_rate"
    key = "volume" if turnover else "price"
    entries = {key: price_or_volume, share_key: shares}
    formula = f"{key} / {share_key} * 100" if turnover else f"{key} * {share_key}"
    receipt = calculate_expression(formula, {k: v["value"] for k, v in entries.items()}, "%" if turnover else "元", precision=28)
    if receipt["status"] != "ok":
        raise ValueError(receipt["error"])
    parts = {k: {p: v[p] for p in ("symbol", "trade_date", "value", "unit", "source", "evidence_ref")} for k, v in entries.items()}
    return {**receipt, "expression": formula, "formula": formula.replace("*", "×"), "inputs": parts}


def derived_point(metric: str, group: indicators.IndicatorGroup, inputs: dict[str, dict[str, Any]],
                  market: dict[str, dict[str, Any]], filing: dict[str, Any] | None) -> dict[str, Any]:
    """单独核对各分母、股类及原始量价，缺一个输入只影响依赖它的结果。"""
    company = metric == "market_cap" and group.capital_scope != "a_share"
    share_key = ("total_shares" if company else "total_a_shares") if metric == "market_cap" else "float_shares"
    shares = inputs[share_key]
    facts = {k: shares[k] for k in ("symbol", "trade_date", "as_of", "scope", "effective_date", "published_at", "evidence_ref")}
    facts.update(unit=indicators.unit_for(metric), source="股本与同日未复权行情")
    if shares["value"] is None:
        return indicators.gap(shares["reason"], **facts)
    if company and inputs["total_a_shares"]["value"] != shares["value"]:
        if inputs["total_a_shares"]["value"] is None:
            return indicators.gap("缺少公司全部股类与已发行 A 股的匹配依据", **facts)
        other = "H 股" if filing and share_count(filing.get("H_FREE_SHARE")) else "其他股类"
        return indicators.gap(f"公司包含{other}，缺少同日对应股类价格与人民币折算依据，无法核实公司总市值", **facts)
    turnover = metric == "turnover_rate"
    if not turnover and group.price_basis != "raw":
        return indicators.gap("核对市值需要同日未复权价，所问复权口径不适用", **facts)
    quote = market["volume" if turnover else "price"]
    if quote.get("value") is None or (turnover and (quote.get("unit") != "股" or not share_count(quote["value"]))):
        return indicators.gap(quote.get("reason") or "缺少同一时点的精确成交股数", **facts)
    if (quote.get("trade_date"), quote.get("symbol")) != (shares["trade_date"], shares["symbol"]):
        return indicators.gap("行情与股本的交易日或证券不一致", **facts)
    receipt = capital_calculation(metric, quote, shares, share_key)
    return {**facts, "status": "ok", "value": float(receipt["result"]), "calculation": receipt, "as_of": quote["as_of"],
            "basis": "raw", "price_or_volume_basis": quote["source"]}


def capital_fields(group: indicators.IndicatorGroup, symbol: str, metrics: list[str], cutoff: datetime,
                   local_only: bool, batch: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """对一只股票一次取齐变动及行情，再逐交易日生成独立可复算的结果。"""
    from client.services.stock_indicator_history import _raw_quantities
    from client.services.stock_indicator_prices import snapshot_fields
    from client.tools.deps import _get_source

    try:
        days = capital_dates(group, cutoff)
    except ValueError as exc:
        return {m: indicators.gap(str(exc), requested_trade_date=group.time.date) for m in metrics}
    first, last = days[0], days[-1]
    stored = local_observations(symbol, first, last, cutoff) if local_only or group.known_at else {}
    observations = []
    records = []
    problems = []
    if not local_only:
        try:
            records = equity_history(symbol, first, last)
        except (requests.RequestException, ValueError) as exc:
            problems.append(f"股本披露读取失败（{exc}）")
    if last == datetime.now(BEIJING).date() and not group.known_at:
        try:
            contract = _get_source().read_share_capital(symbol)
            if str(contract.get("TradingDay")) == last.strftime("%Y%m%d"):
                stored[last, "qmt"] = contract
                observations.append((last, "qmt", contract))
        except (ConnectionError, OSError, ValueError, MarketReadError) as exc:
            problems.append(f"QMT 合约读取失败（{exc}）")
    intraday = (group.time.mode in {"live", "last_snapshot"} or
                (group.time.mode == "latest" and last == cutoff.date() and cutoff.time() < time(15)))
    needs_market = bool(set(metrics) & DERIVED)
    origin, bars = "", {}
    if needs_market and not intraday:
        try:
            if group.known_at:
                path = indicators.tdx_day_path(symbol)
                bars, _ = _raw_quantities(path, first, last, cutoff)
                origin = str(path)
            else:
                origin, bars = indicators.raw_bars(symbol, first, last)
        except (OSError, ValueError) as exc:
            problems.append(f"未复权日线读取失败（{exc}）")
    points: dict[str, list[dict[str, Any]]] = {m: [] for m in metrics}
    for day in days:
        visible_by = min(cutoff, datetime.combine(day, time.max, BEIJING))
        saved = stored.get((day, "f10"), {})
        if local_only:
            candidates = [{**r, "captured_at": saved["captured_at"]} for r in saved.get("records", [saved]) if r]
        else:
            effective = max((r["END_DATE"] for r in records if r["END_DATE"][:10] <= str(day)), default=None)
            candidates = [r for r in records if r["END_DATE"] == effective]
            if candidates:
                observations.append((day, "f10", {"records": candidates}))
        contract = stored.get((day, "qmt"), {})
        filing = select_disclosure(candidates, day, visible_by)
        shares = share_inputs(symbol, day, contract, filing)
        market = {}
        if needs_market:
            if intraday and batch is None:
                market = dict.fromkeys(("price", "volume"), indicators.gap("所问时点缺少可核实的行情快照"))
            elif intraday:
                tick = snapshot_fields(symbol, ["last_price", "volume"], batch, cutoff, group)
                market = {"price": tick["last_price"], "volume": tick["volume"]}
            elif datetime.combine(day, time(15), BEIJING) > cutoff:
                market = dict.fromkeys(("price", "volume"), indicators.gap("截至所问时点尚未收盘"))
            else:
                market = {key: indicators.price_point(bars.get(str(day)), field, day, origin)
                          for key, field in (("price", "close"), ("volume", "volume"))}
            market = {key: {**value, "symbol": symbol} for key, value in market.items()}
            valuation_at = datetime.combine(day, time(15), BEIJING)
            if intraday:
                stamp = quote_timestamp(market["price"].get("as_of") or market["volume"].get("as_of"))
                valuation_at = stamp or min(valuation_at, cutoff)
            valuation_filing = select_disclosure(candidates, day, min(cutoff, valuation_at))
            valuation_shares = shares if valuation_filing == filing else share_inputs(symbol, day, contract, valuation_filing)
        for metric in metrics:
            point = shares[metric] if metric in SHARES else derived_point(metric, group, valuation_shares, market, valuation_filing)
            if local_only and point["value"] is None and not filing and not contract:
                point = {**point, "reason": "截至查询时点，本地缺少该交易日已入库的可核实股本记录"}
            if point["value"] is None and problems:
                point = {**point, "source_errors": problems, "reason": point["reason"] + "。" + "。".join(problems)}
            points[metric].append(point)
    save_observations(symbol, datetime.now(BEIJING), observations)
    if group.time.mode not in {"range", "last_n_sessions"}:
        return {m: values[0] for m, values in points.items()}
    result = {}
    for m, values in points.items():
        state = indicators.summarize(values)
        missing = [p["trade_date"] for p in values if p["value"] is None]
        result[m] = {"status": state, "value": values if state != "unavailable" else None, "unit": indicators.unit_for(m),
                     "as_of": next((p["as_of"] for p in reversed(values) if p["value"] is not None), None),
                     "coverage": {"expected": len(values), "available": len(values) - len(missing), "missing": missing},
                     **({"reason": next(p["reason"] for p in values if p["value"] is None)} if missing else {})}
    return result
