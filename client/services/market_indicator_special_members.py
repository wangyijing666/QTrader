"""按同一日名册、收盘或同刻快照计算板块参与程度。"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any

from pymysql import MySQLError

from client.services.market_monitor import _limits, _limit_state
from client.services.market_quote_time import LIVE_AGE
from client.services.market_read_budget import MarketReadError
from client.services.qmt_utils import _tick_datetime
from client.services.report_dates import BEIJING
from client.services.sector_rotation import _archive_read, _read_snapshot
from client.services.sector_rotation_analysis import _board_id
from client.services.sector_rotation_concepts import _complete_members
from client.services.trading_calendar import get_calendar

MEMBER_METRICS = {"advancers", "decliners", "unchanged", "limit_up", "limit_down", "leaders", "above_ma_ratio"}
STOCK = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)\Z")


def payload(value: Any) -> dict[str, Any]:
    """解析已有归档的 JSON 对象。"""
    return json.loads(value) if isinstance(value, (str, bytes)) else value or {}


def number(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except InvalidOperation:
        return None


def stamp(value: datetime) -> str:
    return (value.replace(tzinfo=BEIJING) if value.tzinfo is None else value.astimezone(BEIJING)).isoformat()


def close_at(day: date) -> datetime:
    return datetime.combine(day, time(15), BEIJING)


def membership(target: dict[str, str], day: date, cutoff: datetime | None
               ) -> tuple[list[str], dict[str, Any], dict[str, dict[str, Any]]]:
    """只接受指定目录、业务日及截至时已发布的完整成分；股票反查必须唯一。"""
    group, key = target["type"], target["code"]
    evidence = {"catalog": target.get("catalog"), "requested_code": key, "membership_date": str(day)}
    board_id = key
    if group == "industry" and target.get("catalog") == "industry_archive":
        if STOCK.fullmatch(key):
            version = _read_snapshot(day, "", "", group, cutoff=cutoff)
            matches = _archive_read(
                "SELECT k.board_id FROM sector_rotation_daily_archive a JOIN JSON_TABLE(JSON_KEYS(a.evidence_json),"
                "'$[*]' COLUMNS(board_id VARCHAR(64) PATH '$')) AS k WHERE revision=%s AND "
                "JSON_CONTAINS(JSON_EXTRACT(a.evidence_json,CONCAT('$.',JSON_QUOTE(k.board_id),'.mapped_members')),"
                "JSON_QUOTE(%s))", (version["revision"], key),
            ) if version else []
            if not version or len(matches) != 1:
                return [], {**evidence, "reason": "该日归档无法唯一确认这只股票的所属行业"}, {}
            board_id = matches[0]["board_id"]
            evidence["membership_stock"] = key
            selected_version = f"{version['rule_version']}-r{version['revision']}"
        else:
            board_id = key if key.startswith("industry-") else _board_id(key)
            selected_version = ""
    elif group == "concept" and target.get("catalog") == "eastmoney_board":
        board_id, selected_version = f"concept-{key}", ""
    else:
        return [], {**evidence, "reason_code": "verification_pending",
                    "reason": "这个目录的日期成分尚待核验"}, {}
    row = _read_snapshot(day, selected_version, board_id, group, cutoff=cutoff)
    if not row:
        return [], {**evidence, "reason": "所问日期及可见时点缺少已发布的成分归档"}, {}
    summary, detail = payload(row["summary_json"]), payload(row.get("board_evidence"))
    board = summary.get("boards", {}).get(board_id)
    if not board or row["trade_date"] != day:
        return [], {**evidence, "reason": "所问日期的归档未包含这个板块"}, {}
    evidence.update(board_id=board_id, name=board["name"], member_source="板块轮动日终成分归档",
                    revision=row["revision"], published_at=stamp(row["published_at"]))
    if row.get("observed_at"):
        evidence["membership_observed_at"] = stamp(row["observed_at"])
    archived = {}
    if group == "industry":
        cov = summary["coverage"]
        if cov.get("classification_mode") != "historical" or cov.get("mapping_date") != str(day):
            return [], {**evidence, "reason": "缺少所问日期的历史行业分类"}, {}
        codes = detail.get("mapped_members", [])
    else:
        member_list = _complete_members(detail.get("member_snapshot") or {}, day)
        if not member_list or detail.get("board_code") != key:
            return [], {**evidence, "reason": "缺少同日同一概念代码且数量完整的成分归档"}, {}
        archived = {item["code"]: item for item in member_list["close_members"]}
        codes = [item["code"] for item in member_list["close_members"]]
        if set(detail.get("mapped_members", [])) != set(codes):
            return [], {**evidence, "reason": "成分归档与同日完整报价名册不一致"}, {}
    if not codes or any(not isinstance(c, str) or not STOCK.fullmatch(c) for c in codes) or len(set(codes)) != len(codes):
        return [], {**evidence, "reason": "归档名册为空或含重复、无市场身份的股票"}, {}
    return codes, evidence, archived


def _valid_quote(price: Any, prev: Any, volume: Any, name: str, source: str) -> dict[str, Any] | None:
    p, reference, traded = number(price), number(prev), number(volume)
    if p is None or reference is None or traded is None or min(p, reference, traded) <= 0:
        return None
    return {"price": p, "prev": reference, "name": name, "source": source}


def _at_target(observed: datetime, day: date, at: datetime) -> bool:
    if observed.date() != day:
        return False
    if at >= close_at(day):
        return observed >= close_at(day)
    return at - LIVE_AGE <= observed <= at


def member_quotes(codes: list[str], day: date, at: datetime, cutoff: datetime | None, local_only: bool,
                  need_limits: bool, archived: dict[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """批量核对实成交、官方参考前收和逐券当日限价，同日停牌独列。"""
    from client.services.qmt_shared_client import QmtSharedClient
    from client.services.stock_indicators import raw_bars

    now = datetime.now(BEIJING)
    verified = get_calendar().verified_days().days
    current = max((d for d in verified if d < now.date() or (d == now.date() and now.time() >= time(9, 15))), default=None)
    live = not (local_only or cutoff) and day == current
    result: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    stamps: list[str] = []
    archive_reads: list[str] = []
    if live:
        client = QmtSharedClient()
        try:
            ticks = client.query("get_full_tick", [codes], timeout=4.0, strict=True)
            for code, tick in (ticks or {}).items():
                if code not in codes or not isinstance(tick, dict):
                    continue
                ts = _tick_datetime(tick)
                if ts and _at_target(ts, day, at):
                    quote = _valid_quote(tick.get("lastPrice"), tick.get("lastClose"), tick.get("volume"),
                                         "", "QMT 同批快照")
                    if quote:
                        result[code] = quote
                        stamps.append(stamp(ts))
        except (RuntimeError, ValueError, OSError, TimeoutError) as error:
            notes.append(f"QMT 快照读取失败（{type(error).__name__}）")
    missing = [c for c in codes if c not in result]
    if missing:
        dates = " AND captured_at<=%s" if cutoff else ""
        rows = _archive_read(
            "SELECT stock_code,as_of,captured_at,quote_json FROM stock_daily_quote_snapshot "
            "WHERE trade_date=%s AND stock_code IN (" + ",".join(["%s"] * len(missing)) + ")" + dates,
            (day, *missing, *((cutoff.astimezone(BEIJING).replace(tzinfo=None),) if cutoff else ())))
        for row in rows:
            code, quote = row["stock_code"], payload(row["quote_json"])
            ts = row["as_of"].replace(tzinfo=BEIJING)
            if quote.get("code") != code or quote.get("source") != "qmt_shared" or (cutoff and ts > cutoff):
                continue
            if _at_target(ts, day, at):
                item = _valid_quote(quote.get("last_price"), quote.get("reference_close_observed"),
                                    quote.get("volume"), quote.get("name", ""), "日内 QMT 快照归档")
                price_time = ts
            elif ts.date() == day and at >= close_at(day) and not cutoff:
                try:
                    _, bars = raw_bars(code, day, day)
                except (OSError, ValueError, RuntimeError):
                    continue
                fields = bars.get(str(day))
                item = _valid_quote(fields[3], quote.get("reference_close_observed"), fields[4],
                                    quote.get("name", ""), "通达信原始收盘和同日 QMT 官方前收") if fields else None
                price_time = close_at(day)
            else:
                continue
            if item:
                if need_limits and quote.get("trade_date") == str(day):
                    bounds = _limits(quote.get("up_stop"), quote.get("down_stop"))
                    item["state"] = _limit_state(float(item["price"]), bounds)
                    if item["state"]:
                        item["limit_source"] = "同日 QMT 成交快照归档限价"
                result[code] = item
                stamps.append(stamp(price_time))
                archive_reads.append(stamp(row["captured_at"]))
    for code, quote in result.items():
        quote["name"] = quote.get("name") or archived.get(code, {}).get("name", "")
    if need_limits and live and result:
        traded = [code for code, quote in result.items() if not quote.get("state")]
        for first in range(0, len(traded), 50):
            try:
                limits = client.query("get_instrument_limits", [traded[first:first + 50]], timeout=4.0, strict=True)
                for code, contract in (limits or {}).items():
                    if code in result and isinstance(contract, dict) and str(contract.get("TradingDay")) == day.strftime("%Y%m%d"):
                        bounds = _limits(contract.get("UpStopPrice"), contract.get("DownStopPrice"))
                        result[code]["state"] = _limit_state(float(result[code]["price"]), bounds)
                        if result[code]["state"]:
                            result[code]["limit_source"] = "QMT 当日合约涨跌停价"
            except (RuntimeError, ValueError, OSError) as error:
                notes.append(f"QMT 限价读取失败（{type(error).__name__}）")
    suspended: list[str] = []
    missing = [c for c in codes if c not in result]
    if missing and not (local_only or cutoff):
        from client.services.sector_rotation_trade_status import _read_suspensions
        try:
            proven = _read_suspensions(day, 0)
            suspended = sorted(c for c in missing if c in proven)
        except (MarketReadError, ValueError, OSError):
            notes.append("缺少当日全日停牌证明")
    return result, {"quote_sources": dict(Counter(q["source"] for q in result.values())),
                    "limit_sources": dict(Counter(q["limit_source"] for q in result.values() if q.get("limit_source"))),
                    "reference_field": "QMT lastClose", "price_basis": "raw", "captured_at": stamp(now),
                    "first_source_time": min(stamps, default=None), "last_source_time": max(stamps, default=None),
                    "first_archive_read": min(archive_reads, default=None), "last_archive_read": max(archive_reads, default=None),
                    "suspended": suspended, "source_notes": notes}


def _ma_windows(codes: list[str], day: date, windows: set[int], cutoff: datetime | None
                ) -> dict[int, tuple[int, int, dict[str, Any]]]:
    sessions = tuple(map(str, get_calendar().verified_days().through(day)))
    floor = sessions[-min(len(sessions), min(windows))]
    sql = ("SELECT stock_code,read_at,closes_json,bars_json FROM report_price_evidence WHERE data_source='tdx' "
           "AND adjustment_date=%s AND start_date<=%s AND end_date>=%s AND stock_code IN (" +
           ",".join(["%s"] * len(codes)) + ")")
    params: tuple[Any, ...] = (day, floor, day, *codes)
    if cutoff:
        sql += " AND read_at<=%s"
        params += (cutoff.astimezone(BEIJING).replace(tzinfo=None),)
    rows = sorted(_archive_read(sql, params), key=lambda r: r["read_at"], reverse=True)
    by_window: dict[int, dict[str, tuple[bool, str]]] = {n: {} for n in windows}
    for row in rows:
        code = row["stock_code"]
        closes, bars = payload(row["closes_json"]), payload(row["bars_json"])
        for n, valid in by_window.items():
            dates = sessions[-n:]
            if code in valid or len(dates) < n:
                continue
            prices = [price for d in dates if (price := number(closes.get(d))) is not None and price > 0]
            if len(prices) != n:
                continue
            if any(not isinstance((bar := bars.get(d)), list) or len(bar) < 5
                   or number(bar[3]) != p or (number(bar[4]) or 0) <= 0 for d, p in zip(dates, prices)):
                continue
            valid[code] = (prices[-1] * n > sum(prices), stamp(row["read_at"]))
    result = {}
    for n, valid in by_window.items():
        dates = sessions[-n:]
        result[n] = (sum(v[0] for v in valid.values()), len(valid),
                     {"source": "通达信前复权日线冻结归档", "adjustment_date": str(day),
                      "price_basis": "qfq", "required_bars": n, "first_bar": dates[0],
                      "last_bar": dates[-1], "evidence_table": "report_price_evidence",
                      "read_versions": sorted({v[1] for v in valid.values()})})
    return result


def daily_members(target: dict[str, str], metrics: list[dict[str, Any]], day: date, at: datetime,
                  cutoff: datetime | None, local_only: bool) -> list[dict[str, Any]]:
    """一次核对成分，各类分母取各自能证明的有效样本。"""
    codes, base, archived = membership(target, day, cutoff)
    if not codes:
        status = "unsupported" if base.get("reason_code") == "verification_pending" else "unavailable"
        return [{"status": status, "points": [], "reason": base["reason"], "evidence": base} for _ in metrics]
    windows = {m["params"].get("n", 20) for m in metrics if m["name"] == "above_ma_ratio"}
    mas: dict[int, tuple[int, int, dict[str, Any]]] = {}
    quotes: dict[str, dict[str, Any]] = {}
    evidence: dict[str, Any] = {}
    if windows:
        try:
            mas = _ma_windows(codes, day, windows, cutoff)
        except (MySQLError, ValueError) as error:
            mas = {n: (0, 0, {"reason": f"前复权归档不可读（{type(error).__name__}）"}) for n in windows}
    if any(m["name"] != "above_ma_ratio" for m in metrics):
        try:
            quotes, evidence = member_quotes(codes, day, at, cutoff, local_only,
                                             any(m["name"] in {"limit_up", "limit_down"} for m in metrics), archived)
        except (MySQLError, ValueError) as error:
            evidence = {"reason": f"成分快照不可读（{type(error).__name__}）"}
    output = []
    for m in metrics:
        name = m["name"]
        value: float | int | list[dict[str, Any]] | None
        unit, details = "家", evidence
        suspended = evidence.get("suspended", []) if name != "above_ma_ratio" else []
        if name == "above_ma_ratio":
            numerator, valid, details = mas[m["params"].get("n", 20)]
            value, unit = (100 * numerator / valid if valid else None), "%"
        elif name in {"limit_up", "limit_down"}:
            states = [q["state"] for q in quotes.values() if q.get("state") in {"up", "down", "normal"}]
            valid, numerator = len(states), states.count("up" if name == "limit_up" else "down")
            value = numerator
        elif name == "leaders":
            ranked = sorted(quotes, key=lambda c: (-(quotes[c]["price"] / quotes[c]["prev"]), c))
            valid = len(ranked)
            ranked = ranked[:m["params"].get("top_n", 5)]
            missing_names = [c for c in ranked if not quotes[c]["name"]]
            if missing_names:
                found = _archive_read("SELECT stock_code,stock_name FROM trade_stock WHERE updated_at<=%s "
                                      "AND stock_code IN (" + ",".join(["%s"] * len(missing_names)) + ")",
                                      ((min(at, cutoff) if cutoff else at).replace(tzinfo=None), *missing_names))
                for row in found:
                    quotes[row["stock_code"]]["name"] = row["stock_name"]
            leaders = [{"code": c, "name": quotes[c]["name"],
                      "change_pct": float((quotes[c]["price"] / quotes[c]["prev"] - 1) * 100)}
                     for c in ranked]
            value, numerator = leaders, len(leaders)
        else:
            moves = [q["price"] - q["prev"] for q in quotes.values()]
            valid = len(moves)
            numerator = sum((p > 0 if name == "advancers" else p < 0 if name == "decliners" else p == 0) for p in moves)
            value = numerator
        all_count = len(codes)
        fields = {"numerator": numerator, "denominator": valid, "valid_members": valid, "total_members": all_count,
                  "coverage_pct": 100 * valid / all_count, "suspended_members": len(suspended)}
        complete = valid + len(suspended) == all_count
        status = "ok" if complete else "partial" if valid else "unavailable"
        as_of = min(at, close_at(day)).isoformat()
        reason = "" if status == "ok" else details.get("reason") or f"全体 {all_count} 家，仅 {valid} 家具有该项完整证据"
        output.append({"status": status, "reason": reason,
                       "points": [{"as_of": as_of, "value": value, "unit": unit, **fields}] if valid or complete else [],
                       "evidence": {**base, **details, **fields, "as_of": as_of, "unit": unit}})
    return output
