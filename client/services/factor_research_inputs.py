"""从现有通达信读取可冻结的日线、证券存在性和除权资料。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from client.services.db_pool import fetch_records
from client.services.factor_research import (
    EXTENDED_FORMULA_VERSION, FACTOR_KEYS, FACTOR_LOOKBACKS, FORMULA_VERSION, HOLDING_DAYS, LEGACY_FACTOR_KEYS,
    QFQ_VERSION, SELECTION_FORMULA_VERSION, TALIB_VERSION, factor_definitions, normalize_factor_keys,
)
from client.services.factor_top_comparison import top_comparison_rules
from client.services.impact_storage import naive
from client.services.report_analysis import security_kind
from client.services.report_dates import POSTCLOSE_START
from client.services.tdx_file_parser import DailyBar, _DAY_STRUCT, _decode_day_date, apply_qfq, tdx_stock_code
from client.services.tdx_import_service import _XdxrSession, load_tdx_config
from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

DATE_FIELDS = ("start_date", "end_date", "out_of_sample_start")
BAR_FIELDS = ("open", "high", "low", "close", "volume_shares", "amount_cny")


@dataclass(frozen=True)
class StudyWindow:
    """固定信号日与取数时已经成熟的交易日。"""

    dates: tuple[date, ...]
    first_index: int
    end_index: int
    split: date
    closed_through: date
    calendar_source: str
    factor_keys: tuple[str, ...] = FACTOR_KEYS

    @property
    def signals(self) -> tuple[date, ...]:
        return self.dates[self.first_index:self.end_index + 1]

    @property
    def extended(self) -> bool:
        return not LEGACY_FACTOR_KEYS.issuperset(self.factor_keys)

    @property
    def price_days(self) -> int:
        return max(21, *(FACTOR_LOOKBACKS[key] for key in self.factor_keys))

    @property
    def input_start(self) -> date:
        return self.dates[self.first_index - self.price_days + 1]

    @property
    def input_end(self) -> date:
        return min(self.closed_through, self.dates[min(len(self.dates) - 1, self.end_index + 11)])

    def parameters(self) -> dict[str, Any]:
        """提供自动生成的可读取公式参数。"""
        parameters = {"start_date": str(self.signals[0]), "end_date": str(self.signals[-1]),
                      "out_of_sample_start": str(self.split), "formula_version": FORMULA_VERSION,
                      "qfq_version": QFQ_VERSION, "factor_keys": list(self.factor_keys), "holding_days": list(HOLDING_DAYS),
                      "price_window": self.price_days, "mad_scale": 1.4826, "mad_width": 3, "groups": 5,
                      "label": "open_to_open", "calendar_source": self.calendar_source,
                      "archive_format": "canonical_json_v1", "universe_rule": "tdx_raw_ipo_v1"}
        if self.factor_keys != FACTOR_KEYS:
            parameters.update(formula_version=SELECTION_FORMULA_VERSION,
                              factor_definitions=factor_definitions(self.factor_keys), talib_version=TALIB_VERSION)
        if self.extended:
            parameters.update(formula_version=EXTENDED_FORMULA_VERSION,
                              factor_lookbacks={key: FACTOR_LOOKBACKS[key] for key in self.factor_keys},
                              numpy_version=np.__version__)
            if comparison := top_comparison_rules(self.factor_keys):
                parameters["top_comparison"] = comparison
        return parameters


def normalize_research_request(params: dict[str, Any]) -> dict[str, Any]:
    """把相同日期和因子组合规范成同一任务参数。"""
    if set(params).difference((*DATE_FIELDS, "factor_keys")):
        raise ValueError("研究任务只接受三个日期参数和可选因子清单")
    try:
        dates: dict[str, Any] = {field: params[field] for field in DATE_FIELDS}
        if any(date.fromisoformat(value).isoformat() != value for value in dates.values()):
            raise ValueError("日期格式不规范")
    except (TypeError, KeyError, ValueError) as error:
        raise ValueError("请输入起止日期和样本外起始日，格式为 YYYY-MM-DD") from error
    if "factor_keys" in params:
        keys = normalize_factor_keys(params["factor_keys"])
        if keys != FACTOR_KEYS:
            dates["factor_keys"] = list(keys)
    return dates


def study_window(params: dict[str, Any], cutoff: datetime) -> StudyWindow:
    """检查日期边界只指向可核验且已收盘的信号日。"""
    normalized = normalize_research_request(params)
    first, end, split = (date.fromisoformat(normalized[field]) for field in DATE_FIELDS)
    calendar = get_calendar().verified_days()
    dates = calendar.days
    closed_by = cutoff.date() if cutoff.time() >= POSTCLOSE_START else cutoff.date() - timedelta(days=1)
    closed_index = bisect_right(dates, closed_by) - 1
    start_index = bisect_left(dates, first)
    if (calendar.source != VERIFIED_SOURCE or closed_index < 0 or not first < split <= end <= dates[closed_index]
            or first not in dates or end not in dates or split not in dates or start_index < 20):
        raise ValueError("日期须为可信交易日，样本外起始日晚于首日且不晚于已收盘的末日")
    window = StudyWindow(dates, start_index, bisect_left(dates, end), split, dates[closed_index], calendar.source,
                         tuple(normalized.get("factor_keys", FACTOR_KEYS)))
    if start_index + 1 < window.price_days:
        raise ValueError(f"可信交易日历未覆盖首个信号日前的 {window.price_days} 根日线")
    return window


def _day_range(path: Path, start_key: int, end_key: int) -> tuple[date, date, dict[str, list[float | int]]]:
    """读取同一份通达信文件的日期范围，保留以股为单位的原成交量。"""
    before = path.stat()
    raw = path.read_bytes()
    after = path.stat()
    if (not raw or len(raw) % _DAY_STRUCT.size or len(raw) != before.st_size
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
        raise ValueError("日线未稳定写盘")
    count = len(raw) // _DAY_STRUCT.size

    def key(index: int) -> int:
        return int.from_bytes(raw[index * _DAY_STRUCT.size:index * _DAY_STRUCT.size + 4], "little")

    indices = range(count)
    left = bisect_left(indices, start_key, key=key)
    right = bisect_right(indices, end_key, key=key)
    bars: dict[str, list[float | int]] = {}
    for index in range(left, right):
        d, o, h, low, c, amount, shares, _ = _DAY_STRUCT.unpack_from(raw, index * _DAY_STRUCT.size)
        day = _decode_day_date(d).isoformat()
        if day in bars:
            raise ValueError("通达信日线出现重复日期")
        bars[day] = [o / 100, h / 100, low / 100, c / 100, shares, round(amount, 2) if isfinite(amount) else None]
    return _decode_day_date(key(0)), _decode_day_date(key(count - 1)), bars


def _tdx_inventory(window: StudyWindow, cutoff: datetime) -> dict[str, dict[str, int | None]]:
    """取现有入库记录核对证券范围及明确的零成交日。"""
    _, rows = fetch_records(
        "SELECT stock_code,trade_date,volume FROM trade_stock_daily "
        "WHERE trade_date BETWEEN %s AND %s AND data_source='tdx' "
        "AND COALESCE(available_at,created_at)<=%s",
        (window.signals[0], window.signals[-1], naive(cutoff)),
    )
    inventory: dict[str, dict[str, int | None]] = {}
    for code, day, volume in rows:
        inventory.setdefault(code, {})[str(day)] = volume
    return inventory


def _fetch_security_records(symbols: list[str], first: date, end: date) -> dict[str, dict[str, Any]]:
    """复用通达信连接，分别核验除权记录和可从合约资料取得的上市日期。"""
    def fetch(batch: list[str]) -> dict[str, dict[str, Any]]:
        session = _XdxrSession()
        result: dict[str, dict[str, Any]] = {}
        try:
            for code in batch:
                digits, market = code.lower().split(".")
                try:
                    rows = session.read(digits, market)
                    actions = []
                    for row in rows:
                        if row["category"] != 1:
                            continue
                        ex = date(row["year"], row["month"], row["day"])
                        if first < ex <= end:
                            values = {field: float(row[field]) for field in ("fenhong", "peigu", "peigujia", "songzhuangu")}
                            if not all(map(isfinite, values.values())) or 10 + values["peigu"] + values["songzhuangu"] <= 0:
                                raise ValueError("除权字段无效")
                            actions.append({"category": 1, "year": ex.year, "month": ex.month, "day": ex.day, **values})
                    result[code] = {"actions": sorted(actions, key=lambda row: (row["year"], row["month"], row["day"]))}
                except (ConnectionError, ValueError, TypeError, KeyError):
                    result[code] = {"actions": None}
                try:
                    ipo = session.ipo_date(digits, market)
                except (OSError, ValueError) as error:
                    if isinstance(error, OSError):
                        session.close()
                    ipo = None
                if ipo is not None:
                    result[code].update(listed_on=str(ipo), listing_source="通达信证券资料")
        finally:
            session.close()
        return result

    chunks = [symbols[index:index + 160] for index in range(0, len(symbols), 160)]
    records: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="factor-xdxr") as executor:
        for result in executor.map(fetch, chunks):
            records.update(result)
    return records


def read_sources(window: StudyWindow, cutoff: datetime) -> dict[str, dict[str, Any]]:
    """仅冻结实际使用日期范围，保留股票池在该日的可重建依据。"""
    first = window.input_start
    end = window.input_end
    first_key, end_key = (int(day.strftime("%Y%m%d")) for day in (first, end))
    root = Path(load_tdx_config().tdx_path) / "vipdoc"
    inventory = _tdx_inventory(window, cutoff)
    sources: dict[str, dict[str, Any]] = {}
    for market in ("sh", "sz", "bj"):
        directory = root / market / "lday"
        for path in directory.glob(f"{market}[0-9][0-9][0-9][0-9][0-9][0-9].day"):
            code = tdx_stock_code(path.stem[2:], market)
            if security_kind(code) != "a_share":
                continue
            try:
                early, late, bars = _day_range(path, first_key, end_key)
            except (OSError, ValueError):
                sources[code] = {"first_bar": None, "last_bar": None, "bars": {},
                                 "file_error": "原始日线无法核验"}
                continue
            if early <= window.signals[-1] and (late >= window.signals[0] or code in inventory):
                sources[code] = {"first_bar": str(early), "last_bar": str(min(late, end)), "bars": bars}
    records = _fetch_security_records(sorted(sources), first, end)
    for code in sources.keys() | inventory.keys():
        row = sources.setdefault(code, {"first_bar": None, "last_bar": None, "bars": {}})
        row.update(kind=security_kind(code), inventory=inventory.get(code, {}), actions=None)
        row.update(records.get(code, {}))
    return dict(sorted(sources.items()))


def to_bar(day: str, fields: list[float | int]) -> DailyBar:
    """将冻结行转回仓库共用的前复权结构。"""
    open_, high, low, close, shares, amount = fields
    return DailyBar(date.fromisoformat(day), float(open_), float(high), float(low), float(close),
                    round(shares / 100), float(amount) if amount is not None else float("nan"))


class ExtendedPriceHistory:
    """复用同一除权生效区间的价格，信号只使用此前连续可核验的日线。"""

    def __init__(self, source: dict[str, Any]) -> None:
        self._rows = source["bars"]
        self._days = tuple(sorted(self._rows))
        self._positions = {day: index for index, day in enumerate(self._days)}
        self._raw = np.asarray([self._rows[day] for day in self._days], dtype=np.float64)
        self._listed = bisect_left(self._days, source["listed_on"]) if source.get("listed_on") else 0
        self._actions = source["actions"]
        self._events = tuple(date(row["year"], row["month"], row["day"]) for row in self._actions)
        self._basis = 0
        self._prices = self._raw[:, :4]

    def at(self, names: tuple[str, ...], signal: date) -> NDArray[np.float64]:
        """返回窗口末端连续的复权 OHLC、原始成交量及金额。"""
        end = self._positions[names[-1]] + 1
        start = max(self._listed, end - len(names))
        known = self._days[start:end]
        expected = names[-len(known):]
        if known != expected:
            for offset, (actual, required) in enumerate(zip(reversed(known), reversed(expected))):
                if actual != required:
                    start = end - offset
                    break
        basis = bisect_right(self._events, signal)
        if basis != self._basis:
            adjusted = apply_qfq([to_bar(day, self._rows[day]) for day in self._days], self._actions, as_of=signal)
            self._prices = np.asarray([(bar.open_price, bar.high_price, bar.low_price, bar.close_price)
                                       for bar in adjusted], dtype=np.float64)
            self._basis = basis
        prices = self._prices[start:end]
        volumes = self._raw[start:end, 4]
        close = prices[:, 3]
        bad = np.flatnonzero(~(np.isfinite(close) & (close > 0) & np.isfinite(volumes) & (volumes > 0)))
        start = start + int(bad[-1]) + 1 if len(bad) else start
        return np.column_stack((self._prices[start:end], self._raw[start:end, 4:]))
