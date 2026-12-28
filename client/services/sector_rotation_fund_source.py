"""读取东方财富官方板块目录和已收盘主力净流入净额。"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

from client.services.market_concepts import _deepseek_history_json, _json_get
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING
from client.services.market_concepts import ConceptSector
from client.services.sector_rotation_pool import pools_for_days
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

FUND_SOURCE = "东方财富板块资金流 · DeepSeek 官方 Fetch"
FUND_READY_AT = time(16, 5)
_DIRECTORY_URL = "https://push2.eastmoney.com/webguest/api/qt/clist/get"
_HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
_BOARD_CODE = re.compile(r"BK[0-9]{4}")
_HALF_FLOAT32 = Decimal("0.00000006")


class FundAmounts(TypedDict):
    """已核验属于同一个板块和交易日的三项净额，单位为人民币元。"""

    net_inflow_cny: Decimal
    large_net_inflow_cny: Decimal
    super_large_net_inflow_cny: Decimal


def fund_boards(group: str, *, pool: tuple[ConceptSector, ...] | None = None) -> dict[str, dict[str, str]]:
    """读取东方财富完整资金行业目录或项目已核验的重点概念池。"""
    if group == "concept":
        if pool is None:
            today = datetime.now(BEIJING).date()
            pool = pools_for_days((today,))[today]
        return {f"concept-{board.code}": {"board_id": f"concept-{board.code}", "name": board.name, "code": board.code}
                for board in pool}
    if group != "industry":
        raise ValueError("板块资金流类型必须为 industry 或 concept")

    return board_directory("industry")


def board_directory(group: str) -> dict[str, dict[str, str]]:
    """按供应商分类读取完整目录，拒绝分页漂移、重复代码和缺页。"""
    scope = {"industry": "m:90 s:4", "concept": "m:90 t:3 f:!50"}[group]
    boards: dict[str, dict[str, str]] = {}
    page = 1
    total = None
    while total is None or len(boards) < total:
        response = _json_get(_DIRECTORY_URL, {
            "pn": page, "pz": 100, "po": 1, "np": 1, "fltt": 2,
            "fid": "f12", "fs": scope, "fields": "f12,f14",
        })
        data = response.get("data")
        if not isinstance(data, dict) or type(count := data.get("total")) is not int or count <= 0:
            raise MarketReadError("fund_directory_invalid")
        if total is None:
            total = count
        if total != count:
            raise MarketReadError("fund_directory_changed")
        rows = data.get("diff")
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list) or not rows:
            raise MarketReadError("fund_directory_incomplete")
        for row in rows:
            if not isinstance(row, dict):
                raise MarketReadError("fund_directory_invalid")
            code, name = row.get("f12"), row.get("f14")
            if (not isinstance(code, str) or not _BOARD_CODE.fullmatch(code) or not isinstance(name, str)
                    or not name.strip() or not name.isprintable()):
                raise MarketReadError("fund_directory_invalid")
            board_id = f"{group}-{code}"
            if board_id in boards:
                raise MarketReadError("fund_directory_changed")
            boards[board_id] = {"board_id": board_id, "name": name.strip(), "code": code}
        if len(boards) > total:
            raise MarketReadError("fund_directory_changed")
        page += 1
    return boards


def _fund_amount(value: str) -> Decimal:
    """保留净额方向和真零，并拒绝非有限金额。"""
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise MarketReadError("fund_history_amount_invalid") from exc
    if not parsed.is_finite() or abs(parsed) >= Decimal("1e16"):
        raise MarketReadError("fund_history_amount_invalid")
    return parsed


def _read_fund_breakdown(data: Any, code: str, name: str, sessions: set[date]) -> dict[date, FundAmounts]:
    """核对板块身份和净额分档，只保留请求范围内的可信交易日。"""
    if data is None:
        raise MarketReadError("fund_history_no_data")
    if not isinstance(data, dict) or (data.get("code"), data.get("name"), data.get("market")) != (code, name, 90):
        raise MarketReadError("fund_history_board_mismatch")
    if not isinstance(rows := data.get("klines"), list):
        raise MarketReadError("fund_history_invalid")
    values: dict[date, FundAmounts] = {}
    seen: set[date] = set()
    for line in rows:
        if not isinstance(line, str) or len(fields := line.split(",")) != 4:
            raise MarketReadError("fund_history_invalid")
        try:
            day = date.fromisoformat(fields[0])
        except ValueError as exc:
            raise MarketReadError("fund_history_invalid") from exc
        if fields[0] != day.isoformat():
            raise MarketReadError("fund_history_invalid")
        if day not in sessions:
            continue
        if day in seen:
            raise MarketReadError("fund_history_duplicate_date")
        seen.add(day)
        if any(value in {"", "-"} for value in fields[1:]):
            continue
        main, large, super_large = map(_fund_amount, fields[1:])
        # 净额分项由供应商用浮点返回，按三项单精度舍入误差的和核对。
        tolerance = max(Decimal("0.01"), (abs(main) + abs(large) + abs(super_large)) * _HALF_FLOAT32)
        if abs(main - large - super_large) > tolerance:
            raise MarketReadError("fund_history_amount_mismatch")
        values[day] = {"net_inflow_cny": main, "large_net_inflow_cny": large, "super_large_net_inflow_cny": super_large}
    return dict(sorted(values.items()))


def _read_historical_funds(data: Any, code: str, name: str, sessions: set[date]) -> dict[date, Decimal]:
    """保持既有主力净额读者的金额查询契约。"""
    return {day: values["net_inflow_cny"] for day, values in _read_fund_breakdown(data, code, name, sessions).items()}


def fetch_board_fund_breakdown(code: str, name: str, start: date, end: date, *, limit: int,
                               calendar: VerifiedTradingDays | None = None,
                               now: datetime | None = None) -> dict[date, FundAmounts]:
    """从现有东方财富查询保留主力及其两项组成金额。"""
    if not _BOARD_CODE.fullmatch(code) or not name.strip() or type(limit) is not int or limit < 1 or end < start:
        raise ValueError("板块资金流请求的身份、日期或条数无效")
    clock = now or datetime.now(BEIJING)
    if clock.tzinfo is None:
        raise ValueError("板块资金流读取时间需要带时区")
    local = clock.astimezone(BEIJING)
    if end > local.date() or (end == local.date() and local.time() < FUND_READY_AT):
        raise MarketReadError("fund_history_not_ready", attempted=False)
    if calendar is None:
        try:
            calendar = get_calendar().verified_days()
        except ValueError as exc:
            raise MarketReadError("calendar_unverified", attempted=False) from exc
    if calendar.source != VERIFIED_SOURCE or not calendar.days or not calendar.days[0] <= start <= end <= calendar.days[-1]:
        raise MarketReadError("calendar_unverified", attempted=False)
    sessions = {day for day in calendar.days if start <= day <= end}
    if not sessions:
        return {}
    response = _deepseek_history_json(_HISTORY_URL, {
        "secid": f"90.{code}", "klt": 101, "lmt": limit,
        "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f55,f56",
    })
    return _read_fund_breakdown(response.get("data"), code, name, sessions)


def fetch_board_funds(code: str, name: str, start: date, end: date, *, limit: int,
                      calendar: VerifiedTradingDays | None = None, now: datetime | None = None) -> dict[date, Decimal]:
    """通过已接入的 Fetch 读取东方财富板块的人民币主力净额。"""
    return {day: values["net_inflow_cny"] for day, values in
            fetch_board_fund_breakdown(code, name, start, end, limit=limit, calendar=calendar, now=now).items()}
