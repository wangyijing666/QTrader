"""读取东方财富发布方原始板块指数，通过同一代码和两个收盘日复核已登记的周期。"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from time import perf_counter
from typing import Any

import pandas as pd

from client.services.market_concepts import _DAILY_URL, _deepseek_history_json, _json_get
from client.services.market_indicator_source_grid import COLUMNS, minute_grid, numeric_bars
from client.services.market_read_budget import MarketReadError, require_public_ready

# 来自行业、概念目录及该发布方历史接口的正式代码和名称。
BOARDS = {"BK1036": ("industry", "半导体"), "BK0989": ("concept", "储能概念")}
_VERIFIED_PERIODS = {"1d": 101, "1w": 102, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
_LIMITS = {"1d": 155, "5m": 150, "15m": 150, "30m": 155, "60m": 155}
_WEEK_LIMITS = {"BK1036": 100, "BK0989": 150}
_TRENDS_URL = "https://push2his.eastmoney.com/api/qt/stock/trends2/get"


def _publisher_payload(url: str, params: dict[str, str | int], accept: Callable[[Any], bool],
                       *, fetch_first: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """按两条通道读取同一个东方财富端点，保留核验和切换结果。"""
    require_public_ready("eastmoney")
    routes = (("DeepSeek 官方 Fetch", _deepseek_history_json), ("东方财富直连", _json_get))
    checks = []
    for name, read in routes if fetch_first else routes[::-1]:
        try:
            data = read(url, params).get("data")
            if not accept(data) or not isinstance(data, dict):
                raise MarketReadError("发布方代码、市场身份或所问行情不符")
        except MarketReadError as error:
            checks.append({"source": name, "reason": error.reason, "attempted": error.attempted})
            continue
        return data, {"source": name, "upstream": "东方财富", "ref": url,
                      "http_requests": 1, "transport_failures": checks}
    reasons = "，".join(f"{check['source']}（{check['reason']}）" for check in checks)
    raise MarketReadError(f"东方财富原始行情暂未取得，{reasons}",
                          attempted=any(check["attempted"] for check in checks))


def read_publisher_bars(kind: str, code: str, period: str, start: date, end: date,
                        count: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    """只读取指定指数和周期，验证发布方身份、字段布局和收线时标。"""
    identity = BOARDS.get(code)
    if not identity or identity[0] != kind or period not in _VERIFIED_PERIODS:
        raise MarketReadError("verification_pending", attempted=False)
    maximum = _WEEK_LIMITS[code] if period == "1w" else _LIMITS[period]
    clean, proof = _native_klines(f"90.{code}", period, start, end, count, maximum, name=identity[1])
    # 分钟金额合计与发布方日总额超出逐行金额的舍入精度。
    clean["volume"] = float("nan")
    field_notes = {"volume": "发布方板块股数与手数定义尚未核实"}
    if period not in {"1d", "1w"}:
        clean["amount"] = float("nan")
        field_notes["amount"] = "同日分钟成交额合计与日线成交额尚未通过一致性核验"
    return clean, {**proof, "publisher_code": f"90.{code}", "publisher_name": identity[1],
                   "catalog": "eastmoney_board", "volume_unit": None, "field_notes": field_notes}


def read_security_klines(kind: str, code: str, period: str, start: date, end: date,
                         count: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读取已核对市场身份的沪深股票及宽基原价 15 分钟或日线。"""
    symbol, market = code.split(".")
    if market not in {"SH", "SZ"} or period not in {"15m", "1d"}:
        raise MarketReadError("verification_pending", attempted=False)
    clean, proof = _native_klines(f"{int(market == 'SH')}.{symbol}", period, start, end, count, 150)
    if kind == "stock":
        _verify_stock_volume(clean)
    else:
        clean["volume"] = float("nan")
    return clean, {**proof, "source": "东方财富", "transport": proof["source"],
                   "volume_unit": "股" if kind == "stock" else None}


def _native_klines(secid: str, period: str, start: date, end: date, count: int, maximum: int, *,
                   name: str | None = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """以发布方的代码、市场、时标及原始字段校验同一接口。"""
    market, code = secid.split(".")
    limit = min(max(count, 1), maximum)
    params: dict[str, str | int] = {
        "secid": secid, "klt": _VERIFIED_PERIODS[period], "fqt": 0,
        "end": end.strftime("%Y%m%d"), "lmt": limit, "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
    }
    began = perf_counter()

    def matched(raw: Any) -> bool:
        return (isinstance(raw, dict) and (raw.get("code"), raw.get("market")) == (code, int(market))
                and (name is None or raw.get("name") == name)
                and isinstance(raw.get("klines"), list) and bool(raw["klines"]))

    raw, transport = _publisher_payload(_DAILY_URL, params, matched, fetch_first=name is not None)
    rows = raw["klines"]
    columns = ["stamp", "open", "close", "high", "low", "volume", "amount", "amplitude", "change_pct", "change", "turnover_rate"]
    parsed = [row.split(",") if isinstance(row, str) else [] for row in rows]
    if any(len(row) != len(columns) for row in parsed):
        raise MarketReadError("发布方行情字段数量不符")
    frame = pd.DataFrame(parsed, columns=columns)
    try:
        format_string = "%Y-%m-%d" if period in {"1d", "1w"} else "%Y-%m-%d %H:%M"
        stamps = pd.DatetimeIndex(pd.to_datetime(frame.pop("stamp"), format=format_string))
    except ValueError as exc:
        raise MarketReadError("发布方行情时标或周期不符") from exc
    if period in {"1d", "1w"}:
        stamps = stamps + pd.Timedelta(hours=15)
    else:
        expected = minute_grid(tuple(sorted(set(stamps.date))), _VERIFIED_PERIODS[period])
        if not stamps.isin(expected).all():
            raise MarketReadError("发布方分钟线与所问周期收线时刻不符")
    frame.index = stamps
    clean = numeric_bars(frame, stamps, zero_day_check=False)
    if name is not None and clean[["open", "high", "low", "close"]].isna().any().any():
        raise MarketReadError("发布方开高低收未通过价格校验")
    selected = clean.loc[(stamps.date >= start) & (stamps.date <= end), list(COLUMNS)]
    proof = {**transport, "parameters": params, "rows_received": len(rows), "source_limit": maximum,
             "source_limit_reason": f"每次最多读取已验收的{maximum}根原始行情", "amount_unit": "元",
             "upstream_seconds": round(perf_counter() - began, 3), "basis": "raw"}
    return selected, proof


def _verify_stock_volume(frame: pd.DataFrame) -> None:
    """成交额和高低价支持同根手数换算时才交付股数。"""
    shares = frame.volume * 100
    mean_price = frame.amount.div(shares.where(shares > 0))
    frame["volume"] = shares.where(mean_price.between(frame.low - 0.02, frame.high + 0.02))


def read_stock_trends(code: str, start: date, end: datetime) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读取沪深股票发布方的一分钟原始量价，单独剔除开盘基准与盘后点。"""
    symbol, market = code.split(".")
    if market not in {"SH", "SZ"}:
        raise MarketReadError("verification_pending", attempted=False)
    market_id = int(market == "SH")
    params: dict[str, str | int] = {
        "secid": f"{market_id}.{symbol}", "ndays": min(5, (end.date() - start).days + 1),
        "iscr": 0, "iscca": 0, "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
    }

    def matched(raw: Any) -> bool:
        return (isinstance(raw, dict) and (raw.get("code"), raw.get("market")) == (symbol, market_id)
                and isinstance(raw.get("trends"), list) and bool(raw["trends"]))

    raw, transport = _publisher_payload(_TRENDS_URL, params, matched, fetch_first=False)
    rows = [row.split(",") for row in raw["trends"] if isinstance(row, str)]
    if len(rows) != len(raw["trends"]) or any(len(row) != 8 for row in rows):
        raise MarketReadError("东方财富分时量价字段数量不符")
    columns = ["stamp", "open", "close", "high", "low", "volume", "amount", "average"]
    frame = pd.DataFrame(rows, columns=columns)
    stamps = pd.DatetimeIndex(pd.to_datetime(frame.pop("stamp"), format="%Y-%m-%d %H:%M"))
    frame.index = stamps
    grid = minute_grid(tuple(sorted(set(stamps.date))), 1)
    frame = frame.loc[stamps.isin(grid) & (stamps >= pd.Timestamp(start)) & (stamps <= end.replace(tzinfo=None))]
    data = numeric_bars(frame, frame.index, zero_day_check=True)
    _verify_stock_volume(data)
    return data, {**transport, "source": "东方财富", "transport": transport["source"], "parameters": params,
                  "rows_received": len(rows), "volume_unit": "股", "basis": "raw"}


def verify_two_closes(kind: str, code: str, earlier: date, later: date, *, period: str = "30m") -> list[dict[str, Any]]:
    """显式复测两个收盘日的日线与所问分钟周期，核对同日末价和应有的完整根数。"""
    if earlier >= later or period not in {"5m", "15m", "30m", "60m"}:
        raise ValueError("板块复测需要先后两个不同交易日及可复测的分钟周期")
    checks = []
    for day in (earlier, later):
        daily, daily_proof = read_publisher_bars(kind, code, "1d", day, day, _LIMITS["1d"])
        minute, minute_proof = read_publisher_bars(kind, code, period, day, day, _LIMITS[period])
        close = pd.Timestamp(datetime.combine(day, time(15)))
        if (len(daily) != 1 or len(minute) != 240 // _VERIFIED_PERIODS[period] or close not in daily.index or close not in minute.index
                or daily.at[close, "close"] != minute.at[close, "close"]):
            raise MarketReadError("板块日线和所问分钟周期无法在指定交易日复核收盘")
        checks.append({"date": str(day), "close": float(daily.at[close, "close"]), "minute_bars": len(minute),
                       "daily_source": daily_proof, "minute_source": minute_proof})
    return checks
