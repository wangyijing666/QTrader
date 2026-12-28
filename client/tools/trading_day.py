"""查询 A 股市场的已核验交易日，所有日期均按北京时间解释。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date as CalendarDate
from typing import Any

from client.services.trading_calendar import get_calendar

OPERATIONS = ("is_open", "previous", "next", "neighbors", "range")
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["operation"],
    "properties": {
        "market": {"type": "string", "description": "默认 CN_A（A股）。若用户明确问其他市场，传其原称或代码，例如 HK、US、SGE。"},
        "operation": {"type": "string", "enum": list(OPERATIONS),
                      "description": "依次为指定日是否开市、严格前一交易日、严格后一交易日、前后各一日、闭区间开市日列表及数量。"},
        "date": {"type": "string", "format": "date", "description": "单日或相邻日查询的基准日期 YYYY-MM-DD。"},
        "start_date": {"type": "string", "format": "date", "description": "仅 range，含首日。"},
        "end_date": {"type": "string", "format": "date", "description": "仅 range，含末日。"},
    },
}


def _day(value: str | None) -> CalendarDate:
    """只接受规范的完整日期，避免紧凑写法或 ISO 周日期被解释成另一种输入。"""
    if isinstance(value, str):
        try:
            parsed = CalendarDate.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except ValueError:
            pass
    raise ValueError("日期必须是有效的 YYYY-MM-DD。")


def query_trading_day(operation: str, date: str | None = None, start_date: str | None = None,
                      end_date: str | None = None, market: str = "CN_A") -> dict[str, Any]:
    """查询市场交易日历。A 股支持指定日开休市、严格前后交易日或含首尾的区间。仅凭已核验日历回答。"""
    fields = {k: v for k, v in (("date", date), ("start_date", start_date), ("end_date", end_date)) if v is not None}
    result: dict[str, Any] = {"market": market, "operation": operation, **fields}
    if not isinstance(market, str) or not market.strip():
        return {**result, "status": "invalid_request", "reason": "市场不能为空。"}
    if market.strip().upper() not in ("CN_A", "A股", "A"):
        label = {"HK": "港股", "US": "美股", "SGE": "上金所"}.get(market.strip().upper(), market)
        return {**result, "status": "unsupported_market", "reason": f"当前交易日历仅支持 A 股，无法核实{label}的开休市安排。"}
    result["market"] = "CN_A"
    try:
        if operation not in OPERATIONS:
            raise ValueError("未知交易日历操作。")
        if operation == "range":
            if set(fields) != {"start_date", "end_date"}:
                raise ValueError("区间查询需且仅需 start_date 和 end_date。")
            first, last = _day(start_date), _day(end_date)
            if last < first:
                raise ValueError("起始日期不能晚于结束日期。")
        else:
            if set(fields) != {"date"}:
                raise ValueError("单日或相邻日查询需且仅需 date。")
            first = last = _day(date)
    except ValueError as exc:
        return {**result, "status": "invalid_request", "reason": str(exc)}
    try:
        calendar = get_calendar().verified_days()
    except ValueError:
        return {**result, "status": "unavailable", "reason": "未取得已核验的 A 股交易日历。"}
    days = calendar.days
    if not days:
        return {**result, "status": "unavailable", "reason": "已核验的 A 股交易日历没有可用日期。"}
    result.update(source=calendar.source, coverage={"start": days[0].isoformat(), "end": days[-1].isoformat()})
    if first < days[0] or last > days[-1]:
        return {**result, "status": "unavailable", "reason": "所问日期超出已核验的 A 股交易日历覆盖范围。"}
    left, right = bisect_left(days, first), bisect_right(days, last)
    if operation == "range":
        return {**result, "status": "ok", "trading_days": [d.isoformat() for d in days[left:right]], "count": right - left}
    if operation == "is_open":
        return {**result, "status": "ok", "is_open": left != right}
    neighbors: dict[str, str | None] = {}
    if operation in ("previous", "neighbors"):
        neighbors["previous"] = days[left - 1].isoformat() if left else None
    if operation in ("next", "neighbors"):
        neighbors["next"] = days[right].isoformat() if right < len(days) else None
    if None in neighbors.values():
        sides = "、".join(label for k, label in (("previous", "前一"), ("next", "后一")) if k in neighbors and neighbors[k] is None)
        return {**result, **neighbors, "status": "partial" if any(neighbors.values()) else "unavailable",
                "reason": f"已核验范围内缺少{sides}个交易日。"}
    return {**result, **neighbors, "status": "ok"}
