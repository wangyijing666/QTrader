"""从东方财富按名称查找板块，并按板块代码读取实际行情。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import isfinite
from typing import Any
from unicodedata import normalize
from urllib.parse import urlencode

import httpx

from client.services.data_source import normalize_stock_code
from client.services.market_quote_time import BEIJING, latest_started_trade_date
from client.services.trading_calendar import get_calendar
from client.services.market_read_budget import MarketReadError, public_response

_SUGGEST_URL = "https://searchapi.eastmoney.com/api/suggest/get"
_DAILY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_QUOTE_URL = "https://push2.eastmoney.com/webguest/api/qt/stock/get"
_MEMBERS_URL = "https://push2.eastmoney.com/webguest/api/qt/clist/get"
_MIN_DAILY_PAGE = 5
_BOARD_CODE = re.compile(r"BK\d{4}", re.ASCII)
_SEARCH_NAME = re.compile(r"[\w·+&\-]{1,40}")
# 别名只转换搜索词，映射结果仍必须命中供应商的实际板块。
_ALIASES = {"共封装光学": "cpo", "光电共封装": "cpo", "ai": "人工智能"}


@dataclass(frozen=True)
class ConceptSector:
    """东方财富目录中已核实的板块代码和正式名称。"""

    code: str
    name: str


def sector_name_key(value: str) -> str:
    """统一全半角、大小写、空格及口语中的板块后缀。"""
    return "".join(normalize("NFKC", value).split()).casefold().removesuffix("板块").removesuffix("题材").removesuffix("行业")


def _json_get(url: str, params: dict[str, str | int]) -> dict[str, Any]:
    response = public_response(
        url, 4.0, direct=True, upstream="eastmoney", params=params,
        headers={"Referer": "https://quote.eastmoney.com/", "User-Agent": "Mozilla/5.0"},
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise MarketReadError("source_invalid_payload") from exc
    if not isinstance(payload, dict) or payload.get("rc", 0) != 0:
        raise MarketReadError("source_invalid_payload")
    return payload


def _suggest(name: str) -> list[dict[str, Any]]:
    payload = _json_get(_SUGGEST_URL, {
        "input": name, "type": 14, "token": "D43BF722C8E33BDC906FB84D85E326E8", "count": 20,
    })
    table = payload.get("QuotationCodeTable")
    if not isinstance(table, dict) or "Data" not in table:
        raise MarketReadError("source_invalid_payload")
    rows = table["Data"]
    if rows is None:
        return []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise MarketReadError("source_invalid_payload")
    return rows


def resolve_concepts(name: str) -> list[ConceptSector]:
    """按代码、全名、等义简称、名称前缀的顺序匹配实际板块。"""
    key = sector_name_key(name).removeprefix("90.")
    key = _ALIASES.get(key.removesuffix("概念"), key)
    if not _SEARCH_NAME.fullmatch(key):
        return []
    by_code: dict[str, ConceptSector] = {}
    for row in _suggest(key):
        code, label = row.get("Code"), row.get("Name")
        if (row.get("Classify") == "BK" and isinstance(code, str) and _BOARD_CODE.fullmatch(code)
                and row.get("QuoteID") == f"90.{code}" and isinstance(label, str)
                and label.strip() and label.isprintable() and len(label) <= 40):
            by_code[code] = ConceptSector(code, label.strip())
    if _BOARD_CODE.fullmatch(key.upper()):
        return [by_code[key.upper()]] if key.upper() in by_code else []
    boards = list(by_code.values())
    exact = [board for board in boards if sector_name_key(board.name) == key]
    if exact:
        return exact
    alias = key.removesuffix("概念")
    equivalent = [board for board in boards if sector_name_key(board.name).removesuffix("概念") == alias]
    if equivalent:
        return equivalent
    return [board for board in boards if len(alias) >= 2 and sector_name_key(board.name).startswith(alias)]


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _deepseek_history_json(url: str, params: dict[str, str | int]) -> dict[str, Any]:
    """通过 DeepSeek Fetch 读取东方财富原始行情响应。"""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise MarketReadError("deepseek_fetch_not_configured", attempted=False)
    try:
        result = httpx.post(
            "https://api.deepseek.com/v1/tools/fetch",
            headers={"Authorization": f"Bearer {key}"},
            json={"url": f"{url}?{urlencode(params)}"},
            timeout=18.0,
        )
    except httpx.TimeoutException as exc:
        raise MarketReadError("source_timeout") from exc
    except httpx.RequestError as exc:
        raise MarketReadError("source_unavailable") from exc
    if result.status_code != 200:
        raise MarketReadError("source_unavailable")
    try:
        body = json.loads(result.json()["content"])
    except (ValueError, KeyError, TypeError) as exc:
        raise MarketReadError("source_invalid_payload") from exc
    if not isinstance(body, dict) or body.get("rc") != 0:
        raise MarketReadError("source_invalid_payload")
    return body


def _daily_bars(
    board: ConceptSector, end: date, start: date | None, count: int,
    *, get_payload: Callable[[str, dict[str, str | int]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """短区间读取至少一个交易周的日线，只交付所需日期或根数。"""
    range_start = start if start and (end - start).days >= _MIN_DAILY_PAGE else None
    params: dict[str, str | int] = {
        "secid": f"90.{board.code}", "klt": 101, "fqt": 0, "lmt": 500 if range_start else max(count, _MIN_DAILY_PAGE),
        "end": end.strftime("%Y%m%d"), "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
    }
    if range_start:
        params["beg"] = range_start.strftime("%Y%m%d")
    data = (get_payload or _json_get)(_DAILY_URL, params).get("data")
    if data is None:
        return []
    if not isinstance(data, dict) or data.get("code") != board.code or data.get("name") != board.name:
        raise MarketReadError("source_invalid_payload")
    rows = data.get("klines")
    if not isinstance(rows, list):
        raise MarketReadError("source_invalid_payload")
    by_day: dict[date, dict[str, Any]] = {}
    for row in rows:
        fields = row.split(",") if isinstance(row, str) else []
        try:
            day = date.fromisoformat(fields[0])
            close, amount, change = (_number(fields[index]) for index in (2, 6, 8))
        except (IndexError, ValueError) as exc:
            raise MarketReadError("source_invalid_payload") from exc
        if day > end or (start and day < start):
            continue
        if close is None or close <= 0 or amount is None or amount < 0 or change is None or day in by_day:
            raise MarketReadError("source_invalid_payload")
        by_day[day] = {"date": day.isoformat(), "close": close, "amount": amount, "change_pct": change}
    days = sorted(by_day)
    if start is None:
        days = days[-count:]
    return [by_day[day] for day in days]


def fetch_concept_history(
    code: str, board_name: str, end_date: str, start_date: str = "", count: int = 10,
    *, now: datetime | None = None,
) -> dict[str, Any]:
    """为已确认的东方财富板块补查收盘日线，沿用原行情口径。"""
    if not _BOARD_CODE.fullmatch(code) or not board_name.strip():
        raise ValueError("补查需要已核实的东方财富板块代码和名称")
    now = now or datetime.now(BEIJING)
    end = date.fromisoformat(end_date)
    start = date.fromisoformat(start_date) if start_date else None
    if end == now.date() and now.time() < time(15):
        end -= timedelta(days=1)
    if end > now.date() or (start and start > end):
        return {"error": "该范围没有已收盘的板块日线可补查。", "reason_code": "sector_date_unavailable"}
    try:
        bars = _daily_bars(ConceptSector(code, board_name), end, start, count, get_payload=_deepseek_history_json)
    except MarketReadError as exc:
        message = {
            "deepseek_fetch_not_configured": "DeepSeek 官方抓取未配置密钥。",
            "source_timeout": "DeepSeek 官方抓取东方财富板块日线超时。",
            "source_invalid_payload": "补查结果未通过板块身份或日线格式校验。",
        }.get(exc.reason, "DeepSeek 官方抓取未能取得东方财富板块日线。")
        return {"error": message, "reason_code": exc.reason}
    if not bars:
        return {"error": "东方财富未返回该范围的板块收盘日线。", "reason_code": "sector_no_quotes"}
    latest = bars[-1]
    as_of = latest["date"]
    return {"source": "eastmoney", "as_of": as_of, "data": {
        "code": code, "name": board_name, "type": "concept", "daily": bars, "as_of": as_of,
        "close": latest["close"], "amount": latest["amount"], "change_pct": latest["change_pct"],
        "price_basis": "收盘日线", "history_read_via": "DeepSeek 官方 Fetch",
    }}


def _member_snapshot(board: ConceptSector, day: date, now: datetime, *, close_only: bool = False) -> dict[str, Any]:
    """按发布方分页读取，并以同日同证券的有效报价计算覆盖。"""
    page_size = 100
    params: dict[str, str | int] = {
        "pn": 1, "pz": page_size, "po": 1, "np": 1, "fltt": 2, "invt": 2, "fid": "f12",
        "fs": f"b:{board.code} f:!50", "fields": "f12,f13,f14,f2,f3,f6,f124",
    }
    data = _json_get(_MEMBERS_URL, params).get("data")
    if not isinstance(data, dict) or not isinstance(rows := data.get("diff"), list):
        raise MarketReadError("source_invalid_payload")
    total = data.get("total")
    if type(total) is not int or not len(rows) <= total <= 10_000 or total <= 0:
        raise MarketReadError("source_invalid_payload")
    rows = list(rows)
    page_reason = ""
    for page in range(2, (total + page_size - 1) // page_size + 1):
        try:
            reply = _json_get(_MEMBERS_URL, {**params, "pn": page}).get("data")
        except MarketReadError as exc:
            page_reason = exc.reason
            break
        if not isinstance(reply, dict) or reply.get("total") != total or not isinstance(extra := reply.get("diff"), list) or not extra:
            page_reason = "source_invalid_payload"
            break
        rows.extend(extra)
    members: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = normalize_stock_code(str(row.get("f12") or ""))
        name = row.get("f14")
        change, price, updated = (_number(row.get(key)) for key in ("f3", "f2", "f124"))
        if (not code or not isinstance(name, str) or not name.strip() or not name.isprintable()
                or price is None or price <= 0 or change is None or updated is None
                or not 0 < updated <= (now + timedelta(seconds=5)).timestamp()):
            continue
        stamp = datetime.fromtimestamp(updated, BEIJING)
        if stamp.date() == day and (not close_only or stamp.time() >= time(15)):
            members[code] = {"code": code, "name": name[:40], "price": price, "change_pct": change,
                             "as_of": stamp.isoformat()}
            if close_only:
                amount = _number(row.get("f6"))
                members[code]["amount"] = amount if amount is not None and amount >= 0 else None
    ranked = sorted(members.values(), key=lambda row: row["change_pct"], reverse=True)
    result = {"member_count": total, "dated_member_count": len(ranked), "member_quote_date": day.isoformat()}
    if ranked:
        result["member_as_of"] = max(row["as_of"] for row in ranked)
    if not ranked:
        return {**result, "member_gap": "成分报价没有可核对的同日时间",
                **({"member_reason": page_reason} if page_reason else {})}
    if len(ranked) != total or page_reason:
        return {**result, "member_samples": ranked[:5], "member_gap": "成分报价仅取得部分同日样本",
                **({"member_reason": page_reason} if page_reason else {})}
    if close_only:
        result["close_members"] = sorted(ranked, key=lambda row: row["code"])
    return {**result, "up_count": sum(row["change_pct"] > 0 for row in ranked),
            "down_count": sum(row["change_pct"] < 0 for row in ranked),
            "flat_count": sum(row["change_pct"] == 0 for row in ranked),
            "top_gainers": ranked[:5], "top_losers": ranked[-5:][::-1]}


def read_concept_close_members(board: ConceptSector, day: date, *, now: datetime) -> dict[str, Any]:
    """仅核对当日全部带同日收盘时戳的成分报价。"""
    local = now.astimezone(BEIJING)
    if day != local.date() or local.time() < time(15):
        raise ValueError("成分收盘证据需要在当日收盘后读取")
    return _member_snapshot(board, day, local, close_only=True)


def _board_snapshot(board: ConceptSector, now: datetime) -> dict[str, Any]:
    row = _json_get(_QUOTE_URL, {"secid": f"90.{board.code}", "fltt": 2,
                                "fields": "f57,f58,f43,f48,f86,f170"}).get("data")
    if not isinstance(row, dict) or row.get("f57") != board.code or row.get("f58") != board.name:
        raise MarketReadError("source_invalid_payload")
    points, amount, change, stamp = (_number(row.get(key)) for key in ("f43", "f48", "f170", "f86"))
    if (points is None or points <= 0 or amount is None or amount < 0 or change is None
            or stamp is None or not 0 < stamp <= (now + timedelta(seconds=5)).timestamp()):
        raise MarketReadError("source_invalid_payload")
    as_of = datetime.fromtimestamp(stamp, BEIJING)
    return {"as_of": as_of.isoformat(), "close": points, "amount": amount, "change_pct": change,
            "price_basis": "盘中快照" if as_of.time() < time(15) else "收盘后快照"}


def concept_performance(
    board: ConceptSector, *, trade_date: date | None = None, start_date: date | None = None,
    count: int = 20, now: datetime | None = None, snapshot_only: bool = False, daily_only: bool = False,
) -> dict[str, Any]:
    """返回实测日线及能核对日期的成分行情，缺口按资料类型返回。"""
    now = now or datetime.now(BEIJING)
    today = now.date()
    end = trade_date or today
    if end > today or (start_date and start_date > end):
        return {"error": "板块行情日期超出可核对范围", "reason_code": "sector_date_unavailable"}
    # 最新行情允许盘中快照。跨日时仅接纳所问最近交易日的收盘后观测。
    spot: dict[str, Any] = {}
    spot_reason = ""
    if not daily_only and (snapshot_only or end == today) and not start_date:
        try:
            spot = _board_snapshot(board, now)
        except MarketReadError as exc:
            spot_reason = exc.reason
    if snapshot_only:
        if not spot or (trade_date and spot["as_of"][:10] != trade_date.isoformat()):
            return {"error": "该日期没有可核对的板块快照", "reason_code": spot_reason or "sector_no_quotes"}
        day = date.fromisoformat(spot["as_of"][:10])
        data = {**spot, "name": board.name, "code": board.code, "type": "concept"}
        try:
            data.update(_member_snapshot(board, day, now))
        except MarketReadError as exc:
            data.update(member_gap="同日成分行情不可用", member_reason=exc.reason)
        return {"data": data, "as_of": spot["as_of"], "source": "eastmoney"}
    daily_reason = "sector_no_quotes"
    try:
        bars = _daily_bars(board, end, start_date, count)
    except MarketReadError as exc:
        bars = []
        daily_reason = exc.reason
    latest = bars[-1] if bars else {}
    bar_day = latest.get("date", "")
    if not daily_only and end < today and bar_day != end.isoformat() and latest_started_trade_date(now, get_calendar()) == end:
        try:
            observed = _board_snapshot(board, now)
        except MarketReadError as exc:
            spot_reason = exc.reason
        else:
            if observed["as_of"][:10] == end.isoformat() and observed["price_basis"] == "收盘后快照":
                spot = observed
    spot_day = spot.get("as_of", "")[:10]
    as_of = max(bar_day, spot_day)
    if not as_of or (trade_date and as_of != trade_date.isoformat()):
        return {"error": "东方财富未返回所需交易日的板块行情", "reason_code": daily_reason,
                **({"snapshot_reason": spot_reason} if spot_reason else {})}
    day = date.fromisoformat(as_of)
    live_bar = bar_day == today.isoformat() and now.time() < time(15)
    if spot_day and (spot_day > bar_day or (spot_day == bar_day and live_bar)):
        data = dict(spot)
        as_of = spot["as_of"]
    else:
        data = {key: latest[key] for key in ("close", "amount", "change_pct")}
        data["price_basis"] = "盘中日线" if live_bar else "收盘日线"
    data.update(code=board.code, name=board.name, type="concept", as_of=as_of, daily=bars,
                daily_includes_open_session=live_bar)
    if spot_reason:
        data["snapshot_reason"] = spot_reason
    if not bars:
        data.update(daily_gap="连续日线未取得，现有报价只覆盖一个时点", daily_reason=daily_reason)
    if day == today and not daily_only:
        try:
            data.update(_member_snapshot(board, day, now))
        except MarketReadError as exc:
            data.update(member_gap="东方财富未返回可用的成分行情", member_reason=exc.reason)
    return {"data": data, "as_of": as_of, "source": "eastmoney"}


def query_concept_sector(
    name: str, *, trade_date: str = "", start_date: str = "", daily_count: int = 20, snapshot_only: bool = False, daily_only: bool = False,
) -> dict[str, Any]:
    """将标准代码或公开别名绑定到板块行情，保留有歧义的已核实选项。"""
    try:
        choices = resolve_concepts(name)
    except MarketReadError as exc:
        return {"error": "东方财富板块目录暂不可用", "reason_code": "sector_catalog_unavailable",
                "source_reason": exc.reason}
    if not choices:
        return {"error": f"板块不存在：{name}", "reason_code": "sector_not_found"}
    if len(choices) > 1:
        return {"error": f"「{name}」对应多个板块，请选择要分析的板块。",
                "reason_code": "sector_ambiguous",
                "choices": [{"code": item.code, "name": item.name} for item in choices[:3]]}
    try:
        end = date.fromisoformat(trade_date) if trade_date else None
        start = date.fromisoformat(start_date) if start_date else None
    except ValueError:
        return {"error": "板块日期须使用 YYYY-MM-DD", "reason_code": "sector_date_unavailable"}
    board = choices[0]
    options = {key: True for key, flag in (("snapshot_only", snapshot_only), ("daily_only", daily_only)) if flag}
    result = concept_performance(board, trade_date=end, start_date=start, count=min(max(daily_count, 1), 500), **options)
    return {**result, "matched_focus": name, "concept_identity": {"code": board.code, "name": board.name}}
