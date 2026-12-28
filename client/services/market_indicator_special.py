"""股票、板块的成分统计、人民币日终资金与融资融券查询。"""
from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from pymysql import MySQLError

from client.services import market_indicator_special_members as members
from client.services.market_concepts import _deepseek_history_json, _json_get
from client.services.market_read_budget import MarketReadError, read_public_capability, within_read_budget
from client.services.report_dates import BEIJING
from client.services.sector_rotation import _archive_read
from client.services.sector_rotation_fund_source import FUND_READY_AT
from client.services.trading_calendar import get_calendar

FUNDS = {"main_net_inflow": "net_inflow_cny", "large_net_inflow": "large_net_inflow_cny",
         "super_large_net_inflow": "super_large_net_inflow_cny"}
MARGIN = {"financing_balance": "融资余额", "financing_buy_amount": "融资买入额", "financing_repaid_amount": "融资偿还额",
          "short_balance_shares": "融券余量", "short_balance_amount": "融券余额"}
SPECIAL_METRICS: set[str] = members.MEMBER_METRICS | FUNDS.keys() | MARGIN.keys()


def _gap(message: str, evidence: dict[str, Any] | None = None, status: str = "unavailable") -> dict[str, Any]:
    return {"status": status, "reason": message, "points": [], "evidence": evidence or {}}


def _point(day: date, value: Any, unit: str, evidence: dict[str, Any]) -> dict[str, Any]:
    stamp = members.close_at(day).isoformat()
    return {"status": "ok", "reason": "", "points": [{"as_of": stamp, "value": value, "unit": unit}],
            "evidence": {**evidence, "trade_date": str(day), "as_of": stamp, "unit": unit,
                         "sample_count": 1, "required_samples": 1}}


def _fund_archive(group: str, days: list[date], cutoff: datetime | None) -> dict[date, dict[str, Any]]:
    sql = ("SELECT a.trade_date,a.revision,a.published_at,a.observed_at,a.payload_json "
           "FROM sector_rotation_fund_daily_archive a JOIN (SELECT trade_date,MAX(revision) AS r "
           "FROM sector_rotation_fund_daily_archive WHERE board_group=%s AND trade_date BETWEEN %s AND %s "
           "AND published_at IS NOT NULL")
    params: tuple[Any, ...] = (group, min(days), max(days))
    if cutoff:
        sql += " AND published_at<=%s AND observed_at<=%s"
        when = cutoff.astimezone(BEIJING).replace(tzinfo=None)
        params += (when, when)
    return {r["trade_date"]: r for r in _archive_read(sql + " GROUP BY trade_date) h ON a.revision=h.r", params)}


def _stock_funds(symbol: str, days: list[date], cutoff: datetime | None, local_only: bool
                 ) -> dict[date, tuple[dict[str, Any], dict[str, Any]]]:
    """优先采用已留存的收盘累计；东财按股日值接口与盘中资金接口独立。"""
    sql = ("SELECT record_at,source_at,checked_at,main_cny,large_cny,super_large_cny FROM trade_market_fund_flow "
           "WHERE source='eastmoney' AND kind='stock_minute' AND symbol=%s AND record_at BETWEEN %s AND %s "
           "AND TIME(record_at)='15:00:00' AND source_at=record_at")
    params: tuple[Any, ...] = (symbol, datetime.combine(min(days), time()), datetime.combine(max(days), time.max))
    if cutoff:
        sql += " AND checked_at<=%s"
        params += (cutoff.astimezone(BEIJING).replace(tzinfo=None),)
    daily: dict[date, tuple[dict[str, Any], dict[str, Any]]] = {}
    for row in _archive_read(sql, params):
        saved_fields = dict(zip(FUNDS.values(), (row["main_cny"], row["large_cny"], row["super_large_cny"])))
        proof = {"source": "东方财富收盘累计归档", "stock_code": symbol, "observed_at": members.stamp(row["checked_at"])}
        daily[row["record_at"].date()] = (saved_fields, proof)
    if local_only or cutoff or all(d in daily for d in days):
        return daily
    digits, exchange = symbol.split(".")
    market = {"SH": 1, "SZ": 0}.get(exchange)
    if market is None:
        return daily
    via_fetch = bool(os.environ.get("DEEPSEEK_API_KEY", "").strip())
    source = "东方财富个股日资金（DeepSeek 官方 Fetch）" if via_fetch else "东方财富个股日资金"

    def fetch() -> dict[str, Any]:
        lookback = (datetime.now(BEIJING).date() - min(days)).days + 1
        params: dict[str, str | int] = {"secid": f"{market}.{digits}", "klt": 101, "lmt": min(1000, max(2, lookback)),
                                       "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f55,f56"}
        reader = _deepseek_history_json if via_fetch else _json_get
        raw = reader("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get", params)
        data = raw.get("data") or {}
        if raw.get("rc") != 0 or data.get("code") != digits or data.get("market") != market:
            raise MarketReadError("source_payload_invalid")
        return data

    try:
        data = read_public_capability("eastmoney", "stock_funds_daily", lambda: within_read_budget(fetch, 19.0 if via_fetch else 5.0))
    except (MarketReadError, ValueError, OSError) as error:
        for day in days:
            daily.setdefault(day, ({}, {"source": source, "stock_code": symbol, "source_error": type(error).__name__,
                                       "reason": f"日资金读取失败（{error}）"}))
        return daily
    checked = datetime.now(BEIJING)
    observed: dict[date, tuple[str, ...]] = {}
    for line in data.get("klines") or []:
        fields = line.split(",")
        if len(fields) != 4:
            raise ValueError("东方财富日资金分档数量不符")
        day = date.fromisoformat(fields[0])
        if day not in days or day in daily or (day == checked.date() and checked.time() < FUND_READY_AT):
            continue
        values = tuple(fields[1:])
        amounts = [v for f in values if (v := members.number(f)) is not None]
        if len(amounts) == 3:
            main, large, super_large = amounts
            tolerance = max(Decimal("0.01"), sum(abs(v) for v in amounts) * Decimal("0.00000006"))
            if abs(main - large - super_large) > tolerance:
                daily[day] = ({}, {"source": source, "stock_code": symbol, "reason": "主力净额与两项分档金额冲突"})
                continue
        if day in observed and observed[day] != values:
            raise ValueError("同一日资金有冲突版本")
        observed[day] = values
    for day, vals in observed.items():
        daily[day] = (dict(zip(FUNDS.values(), vals)), {"source": source, "stock_code": symbol,
                       "source_fields": ["f52", "f55", "f56"], "observed_at": members.stamp(checked)})
    return daily


def _board_fund(target: dict[str, str], day: date, archive: dict[str, Any] | None,
                cutoff: datetime | None) -> tuple[dict[str, Any], dict[str, Any]]:
    if not archive:
        return {}, {"reason": "没有该业务日在截止时已经发布的板块资金版本"}
    blob = members.payload(archive["payload_json"])
    boards = blob.get("boards", {})
    evidence = {"source": blob["source"], "scope": blob["scope"], "revision": archive["revision"],
                "published_at": members.stamp(archive["published_at"]), "observed_at": members.stamp(archive["observed_at"]),
                "coverage_boards": len(boards), "catalog": "eastmoney_board"}
    if target.get("catalog") == "industry_archive":
        _, identity, _ = members.membership(target, day, cutoff)
        if identity.get("reason"):
            return {}, {**evidence, "reason": identity["reason"]}
        rows = [r for r in boards.values() if r["name"] == identity["name"]]
        evidence["industry_archive"] = identity
    else:
        rows = [r for r in boards.values() if r.get("code") == target["code"]]
    if len(rows) != 1:
        return {}, {**evidence, "reason": "该资金归档中未找到唯一对应的发布方板块"}
    row, = rows
    return row, {**evidence, "board_code": row["code"], "board_name": row["name"]}


def _margin_details(market: str, day: date) -> dict[str, dict[str, Any]]:
    """读取单个交易所、单个业务日全部证券，从官方逐股披露保留原生字段。"""
    import akshare as ak

    reader = ak.stock_margin_detail_sse if market == "SH" else ak.stock_margin_detail_szse
    try:
        frame = within_read_budget(lambda: reader(date=day.strftime("%Y%m%d")), 7.0)
    except ValueError as error:
        if market == "SH" and "Expected axis has 0 elements" in str(error):
            return {}
        raise
    entries = {}
    for row in frame.to_dict("records"):
        if market == "SH" and str(row["信用交易日期"]).replace("-", "")[:8] != day.strftime("%Y%m%d"):
            raise ValueError("上交所明细未对应所问业务日")
        key = str(row["标的证券代码" if market == "SH" else "证券代码"])
        if not (len(key) == 6 and key.isascii() and key.isdigit()):
            raise ValueError("两融披露含无市场身份的证券")
        code = f"{key}.{market}"
        if code in entries:
            raise ValueError("两融日期内重复证券")
        entries[code] = row
    return entries


def _sz_eligible(day: date) -> dict[str, dict[str, Any]]:
    import akshare as ak

    frame = within_read_budget(lambda: ak.stock_margin_underlying_info_szse(date=day.strftime("%Y%m%d")), 7.0)
    if frame.empty or not {"证券代码", "融资标的", "融券标的"}.issubset(frame.columns):
        raise ValueError("缺少深交所当日标的资格名册")
    rows = {}
    for r in frame.to_dict("records"):
        code = f"{r['证券代码']}.SZ"
        if not members.STOCK.fullmatch(code) or code in rows or any(str(r[k]).strip() not in {"Y", "N"} for k in ("融资标的", "融券标的")):
            raise ValueError("深交所标的名册缺少唯一证券或资格字段")
        rows[code] = r
    return rows


def _margin_day(target: dict[str, str], metrics: list[dict[str, Any]], day: date, cutoff: datetime | None,
                local_only: bool, shared: dict[Any, Any]) -> list[dict[str, Any]]:
    board = target["type"] != "stock"
    base: dict[str, Any] = {"source": "AkShare 转接交易所融资融券明细", "trade_date": str(day), "code": target["code"]}
    if board:
        codes, identity, _ = members.membership(target, day, cutoff)
        base.update(identity)
        if not codes:
            return [_gap(identity["reason"], base) for _ in metrics]
    else:
        codes = [target["code"]]
    if local_only or cutoff:
        return [_gap("缺少在所限时点可见的本地两融披露归档", base) for _ in metrics]

    def fetch_once(market: str, table: str, fetch: Callable[[], dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
        key = ("两融", market, table, day, cutoff, local_only)
        if key not in shared:
            try:
                shared[key] = fetch()
            except (ValueError, OSError, RuntimeError, KeyError) as error:
                shared[key] = error
        value = shared[key]
        if isinstance(value, Exception):
            raise value
        return value

    exchanges = {c[-2:] for c in codes}
    tables, errors = {}, {}
    for market in sorted(exchanges & {"SH", "SZ"}):
        try:
            tables[market] = fetch_once(market, "明细", lambda: _margin_details(market, day))
        except (ValueError, OSError, RuntimeError, KeyError) as error:
            errors[market] = f"明细读取失败（{type(error).__name__}）"
    eligible = {}
    if board and tables.get("SZ"):
        try:
            eligible = fetch_once("SZ", "资格", lambda: _sz_eligible(day))
        except (ValueError, OSError, RuntimeError, KeyError) as error:
            errors["SZ_eligibility"] = f"缺少资格名册（{type(error).__name__}）"
    base.update(observed_at=members.stamp(datetime.now(BEIJING)), source_errors=errors)
    results = []
    for m in metrics:
        name = m["name"]
        field, unit = MARGIN[name], "股" if name == "short_balance_shares" else "元"
        if not board:
            market = codes[0][-2:]
            row = tables.get(market, {}).get(codes[0], {})
            evidence = {**base, "market": market, "source_field": field, "disclosed_rows": len(tables.get(market, {}))}
            value = members.number(row.get(field))
            if value is not None and value >= 0:
                result = _point(day, float(value), unit, evidence)
            elif market not in {"SH", "SZ"} or (row and field not in row):
                result = _gap("该交易所的逐股披露未提供这个字段", evidence, "unsupported")
            else:
                result = _gap(errors.get(market) or "该日没有这只股票的所问披露", evidence)
        else:
            eligible_codes, unknown, valid = [], [], []
            for code in codes:
                market = code[-2:]
                row = tables.get(market, {}).get(code, {})
                if market == "SH" and row:
                    # 上交所明细只含当前两融标的；没有明细的成分，资格仍为未知。
                    eligible_codes.append(code)
                elif market == "SZ" and eligible:
                    key = "融券标的" if name.startswith("short_") else "融资标的"
                    if str(eligible.get(code, {}).get(key, "N")).strip() != "Y":
                        continue
                    eligible_codes.append(code)
                else:
                    unknown.append(code)
                    continue
                value = members.number(row.get(field))
                if value is not None and value >= 0:
                    valid.append(value)
            evidence = {**base, "total_members": len(codes), "eligible_members": len(eligible_codes),
                        "unknown_eligibility": len(unknown), "valid_members": len(valid), "source_field": field,
                        "eligibility_source": "上交所当日标的逐股明细、深交所当日融资及融券标的名册"}
            result = _point(day, float(sum(valid)), unit, evidence) if valid else _gap("缺少同日合资格成分及相应披露", evidence)
            if valid:
                counts = {k: evidence[k] for k in ("total_members", "eligible_members", "unknown_eligibility", "valid_members")}
                result["points"][0].update(counts)
                if len(valid) != len(eligible_codes) or unknown:
                    result.update(status="partial", reason="仅汇总资格和数值均已核实的成分")
        results.append(result)
    return results


def _merge(rows: list[dict[str, Any]], days: list[date], latest: bool) -> dict[str, Any]:
    if len(rows) == 1:
        return rows[0]
    useful = [r for r in rows if r["points"]]
    if latest:
        index = next((i for i in reversed(range(len(rows))) if rows[i]["points"]), None)
        if index is not None:
            result = dict(rows[index])
            if any(r["evidence"].get("source_error") or r["evidence"].get("source_errors") for r in rows[index + 1:]):
                result.update(status="partial", reason="较新业务日的披露源读取失败，给出最近可核实的一笔")
        else:
            result = next((dict(r) for r in reversed(rows) if r["status"] == "unsupported"), dict(rows[-1]))
        result["evidence"] = {**result["evidence"], "searched_dates": list(map(str, days))}
        if not useful:
            result["evidence"]["lookback_limit"] = "本次检查最近五个已收盘交易日内的可见披露"
        return result
    holes = [{"trade_date": str(d), "reason": r["reason"]} for d, r in zip(days, rows) if r["status"] != "ok"]
    return {"status": "ok" if not holes else "partial" if useful else rows[-1]["status"],
            "points": [p for r in useful for p in r["points"]], "reason": "部分交易日缺少完整证据" if holes else "",
            "evidence": {"days": {str(d): r["evidence"] for d, r in zip(days, rows)}, "gaps": holes}}


def read_special(target: dict[str, str], metrics: list[dict[str, Any]], *, period: str, start: date | None,
                 end: datetime, known_at: datetime | None, local_only: bool, output: str, limit: int | None,
                 latest: bool, shared: dict[Any, Any] | None = None) -> list[dict[str, Any]]:
    """按请求分组，共享成分、快照、资金日版本和两融逐股表；每项独立报告可用性。"""
    end = end.astimezone(BEIJING)
    if shared is None:
        shared = {}
    if known_at:
        known_at = known_at.astimezone(BEIJING)
    all_days = get_calendar().verified_days().days
    now = datetime.now(BEIJING)
    if not all_days or not all_days[0] <= end.date() <= all_days[-1] or end.date() > now.date():
        return [_gap("日期在已核验的交易日历或当前时间之外") for _ in metrics]
    effective = min(end, now, known_at) if latest and known_at else min(end, now)
    if not start and not latest and end.date() not in all_days:
        return [_gap("所问日期不是交易日") for _ in metrics]
    days = [d for d in all_days if (start is None or d >= start) and d <= effective.date()]
    if latest and (period == "1d" and effective.time() < time(15) or effective.time() < time(9, 30)):
        days = [d for d in days if d < effective.date()]
    if output == "value":
        days = days[-5:] if latest else days[-1:]
    elif limit:
        days = days[-limit:]
    if not days:
        return [_gap("范围中没有可核验的交易日") for _ in metrics]
    results: list[dict[str, Any]] = [{} for _ in metrics]
    groups: dict[str, list[int]] = {"members": [], "funds": [], "margin": []}
    for i, m in enumerate(metrics):
        name, params = m["name"], m.get("params", {})
        allowed = {"n"} if name == "above_ma_ratio" else {"top_n"} if name == "leaders" else set()
        if set(params) - allowed or any(type(v) is not int or v <= 0 for v in params.values()):
            results[i] = _gap("指标参数名称或正整数取值不符合该项约定", status="invalid_request")
            continue
        if name in members.MEMBER_METRICS:
            if name == "above_ma_ratio" and params.get("n", 20) not in {20, 60}:
                results[i] = _gap("成分均线支持 20 或 60 日", status="invalid_request")
            elif target["type"] not in {"industry", "concept"} or period not in ({"1d"} if name == "above_ma_ratio" else {"1d", "snapshot"}):
                results[i] = _gap("该成分统计不适用于这个标的或周期", status="unsupported")
            else:
                groups["members"].append(i)
        elif name in FUNDS or name in MARGIN:
            if period != "1d" or target["type"] not in {"industry", "concept", "stock"}:
                results[i] = _gap("资金及两融仅适用股票或板块的日频披露", status="unsupported")
            else:
                groups["funds" if name in FUNDS else "margin"].append(i)
        else:
            results[i] = _gap("未知指标", status="unsupported")
    if output == "events":
        return [_gap("该指标不提供交叉事件", status="unsupported") for _ in metrics]
    latest_value = latest and output == "value" and start is None
    for kind, indices in groups.items():
        if not indices:
            continue
        requested = [metrics[i] for i in indices]
        daily_results: dict[date, list[dict[str, Any]]] = {}
        settled: set[int] = set()
        # 最新成分快照只代表最近一个交易时段。披露按业务日倒序至最近可证的一版。
        query_days = days[-1:] if latest_value and kind == "members" else days
        stock_funds, archived_funds = {}, {}
        try:
            if kind == "funds":
                if target["type"] == "stock":
                    stock_funds = _stock_funds(target["code"], query_days, known_at, local_only)
                else:
                    archived_funds = _fund_archive(target["type"], query_days, known_at)
            for day in reversed(query_days):
                at = min(effective, members.close_at(day))
                if ((period == "1d" and at < members.close_at(day))
                        or (known_at and (known_at < at or known_at.date() < day))):
                    values = [_gap("截至指定时点，该交易日尚未形成或未能证实可见") for _ in indices]
                elif kind == "members":
                    values = members.daily_members(target, requested, day, at, known_at, local_only)
                elif kind == "margin":
                    values = _margin_day(target, requested, day, known_at, local_only, shared)
                else:
                    fund, proof = (stock_funds.get(day, ({}, {})) if target["type"] == "stock"
                                   else _board_fund(target, day, archived_funds.get(day), known_at))
                    values = []
                    for m in requested:
                        field = FUNDS[m["name"]]
                        n = members.number(fund.get(field))
                        values.append(_point(day, float(n), "元", {**proof, "source_field": field}) if n is not None
                                      else _gap(proof.get("reason", "缺少所问日已披露的人民币资金净额"), proof))
                daily_results[day] = values
                if latest_value:
                    settled.update(idx for idx, row in enumerate(values) if row["points"] or row["status"] == "unsupported")
                    if len(settled) == len(requested):
                        break
        except (MySQLError, ValueError, OSError, RuntimeError, KeyError) as error:
            for d in query_days:
                daily_results.setdefault(d, [_gap(f"所需数据读取失败（{type(error).__name__}）",
                                                  {"source_error": str(error)}) for _ in indices])
        read_days = sorted(daily_results)
        for position, i in enumerate(indices):
            results[i] = _merge([daily_results[d][position] for d in read_days], read_days, latest_value)
    return results
