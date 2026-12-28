"""在后台观察 QMT 快照，记录具有源时间的盘中异动。"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Protocol

from client.services.market_quote_time import BEIJING, quote_context, quote_is_live, trading_segment
from client.services.qmt_utils import _tick_datetime
from client.services.trading_calendar import get_calendar

logger = logging.getLogger(__name__)

TYPE_LABELS = {
    "quick_rise": "快速拉升",
    "quick_fall": "快速跳水",
    "limit_up": "封涨停",
    "limit_down": "封跌停",
    "open_board": "炸板",
    "reseal": "回封",
    "open_down": "跌停打开",
    "volume_surge": "相对放量",
}

_PRIORITY = ("open_board", "reseal", "limit_up", "limit_down",
             "open_down", "quick_rise", "quick_fall", "volume_surge")
_LOCK = threading.RLock()
_PREVIOUS_TICKS: dict[str, tuple[datetime, float, float, float | None]] = {}
_VOLUME_SAMPLES: dict[str, list[float]] = {}
_LIMITS: dict[str, tuple[float, float]] = {}
_LIMIT_TRIED: dict[str, datetime] = {}
_SEALED: set[str] = set()
_EARLIEST: datetime | None = None
_PREVIOUS_AT: datetime | None = None
_CACHE_AT = 0.0
_CACHE_VALUE: dict[str, Any] | None = None
_SOURCE: MonitorSource | None = None
_PENDING: dict[str, Any] | None = None


class MonitorSource(Protocol):
    """异动扫描需要的只读批量接口。"""

    def get_all_stock_codes(self) -> list[str]: ...
    def get_market_ticks(self, codes: list[str]) -> dict[str, dict]: ...
    def get_stock_names(self, codes: list[str]) -> dict[str, str]: ...


def reset_monitor_state() -> None:
    """清空监控基线及本交易日的证券资料缓存。"""
    global _EARLIEST, _PREVIOUS_AT, _CACHE_AT, _CACHE_VALUE, _SOURCE
    with _LOCK:
        _PREVIOUS_TICKS.clear()
        _VOLUME_SAMPLES.clear()
        _LIMITS.clear()
        _LIMIT_TRIED.clear()
        _SEALED.clear()
        _EARLIEST = None
        _PREVIOUS_AT = None
        _CACHE_AT = 0.0
        _CACHE_VALUE = None
        _SOURCE = None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _limits(up_value: Any, down_value: Any) -> tuple[float, float] | None:
    up, down = _number(up_value), _number(down_value)
    if up is not None and down is not None and 0 < down < up < 1e9:
        return up, down
    return None


def _limit_state(price: float, bounds: tuple[float, float] | None) -> str | None:
    if bounds is None or not bounds[1] - 1e-6 <= price <= bounds[0] + 1e-6:
        return None
    if math.isclose(price, bounds[0], rel_tol=0, abs_tol=1e-6):
        return "up"
    if math.isclose(price, bounds[1], rel_tol=0, abs_tol=1e-6):
        return "down"
    return "normal"


def _board_event(code: str, current: str | None, previous: str | None) -> str | None:
    if current == "up":
        event = "reseal" if code in _SEALED else "limit_up"
        _SEALED.add(code)
        return event if previous in {"normal", "down"} else None
    if current is None:
        return None
    if previous == "up":
        _SEALED.add(code)
        return "open_board"
    if current == "down" and previous == "normal":
        return "limit_down"
    if previous == "down" and current == "normal":
        return "open_down"
    return None


def _load_limits(source: MonitorSource, changes: dict[str, float], now: datetime) -> None:
    read = getattr(source, "read_instrument_limits", None)
    if not callable(read):
        return
    stale_at = now - timedelta(minutes=10)
    candidates = [
        code for code in sorted(changes, key=lambda code: -abs(changes[code]))
        if code not in _LIMITS and (code not in _LIMIT_TRIED or _LIMIT_TRIED[code] <= stale_at)
    ][:50]
    if not candidates:
        return
    _LIMIT_TRIED.update(dict.fromkeys(candidates, now))
    try:
        result = read(candidates)
    except (ConnectionError, TimeoutError, ValueError) as exc:
        logger.debug("读取 QMT 当日涨跌停价失败: %s", exc)
        return
    for code in candidates:
        row = result.get(code) or {}
        if str(row.get("TradingDay")) != now.strftime("%Y%m%d"):
            continue
        bounds = _limits(row.get("UpStopPrice"), row.get("DownStopPrice"))
        if bounds is not None:
            _LIMITS[code] = bounds


def scan_market_anomalies(source: MonitorSource, *, threshold_pct: float = 3.0,
                          volume_ratio: float = 3.0, max_events: int | None = 50,
                          now: datetime | None = None, cache_seconds: float = 3.0) -> dict[str, Any]:
    """扫描同日有效快照。每个证券的首个有效样本只建立基线。"""
    global _EARLIEST, _PREVIOUS_AT, _CACHE_AT, _CACHE_VALUE, _SOURCE
    before = now or datetime.now(BEIJING)
    before = before.astimezone(BEIJING) if before.tzinfo else before.replace(tzinfo=BEIJING)
    with _LOCK:
        if _SOURCE is not source or (_PREVIOUS_AT is not None and _PREVIOUS_AT.date() != before.date()):
            reset_monitor_state()
        _SOURCE = source
        if _CACHE_VALUE is not None and cache_seconds > 0 and time.monotonic() - _CACHE_AT < cache_seconds:
            return _CACHE_VALUE

        codes = list(dict.fromkeys(source.get_all_stock_codes()))
        requested = set(codes)
        from client.services.qmt_shared_source import QmtSharedSource
        if codes and isinstance(source, QmtSharedSource):
            from client.services.sector_rotation_sampler import monitor_batch
            ticks = monitor_batch(source, codes, before)
        else:
            ticks = source.get_market_ticks(codes) if codes else {}
        observed = before if now is not None else datetime.now(BEIJING)
        valid: dict[str, tuple[datetime, float, float, float | None]] = {}
        for code, tick in ticks.items():
            if code not in requested or not isinstance(tick, dict) or tick.get("suspended"):
                continue
            stamp = _tick_datetime(tick)
            price, close = _number(tick.get("lastPrice")), _number(tick.get("lastClose"))
            if stamp is None or not quote_is_live(stamp, observed) or price is None or close is None:
                continue
            if not 0 < price < 1e9 or not 0 < close < 1e9:
                continue
            valid[code] = stamp, price, (price / close - 1) * 100, _number(tick.get("volume"))
            bounds = _limits(tick.get("up_stop"), tick.get("down_stop"))
            if bounds is not None:
                _LIMITS[code] = bounds

        _load_limits(source, {code: row[2] for code, row in valid.items()}, observed)
        events = []
        for code, (stamp, price, change, volume) in valid.items():
            previous = _PREVIOUS_TICKS.get(code)
            if previous and previous[0] >= stamp:
                continue
            _PREVIOUS_TICKS[code] = valid[code]
            bounds = _LIMITS.get(code)
            state = _limit_state(price, bounds)
            kind = _board_event(code, state, _limit_state(previous[1], bounds) if previous else None)
            if previous is None:
                continue

            details: list[dict[str, Any]] = []
            if kind:
                details.append({"type": kind})
            if (trading_segment(previous[0]) == trading_segment(stamp)
                    and stamp - previous[0] <= timedelta(seconds=45)):
                delta = change - previous[2]
                if not kind and abs(delta) >= threshold_pct:
                    details.append({"type": "quick_rise" if delta > 0 else "quick_fall",
                                    "delta_pct": round(delta, 2)})
                if volume is not None and previous[3] is not None and volume > previous[3] >= 0:
                    delta_vol = volume - previous[3]
                    samples = _VOLUME_SAMPLES.setdefault(code, [])
                    if len(samples) >= 2 and delta_vol >= volume_ratio * (average := sum(samples) / len(samples)):
                        details.append({"type": "volume_surge", "volume_ratio": round(delta_vol / average, 2)})
                    _VOLUME_SAMPLES[code] = (samples + [delta_vol])[-5:]
            else:
                _VOLUME_SAMPLES.pop(code, None)
            events.extend({
                **detail, "stock_code": code, "last_price": price, "change_pct": round(change, 2),
                "source_at": stamp.isoformat(), "observed_at": observed.isoformat(),
                "detected_at": observed.strftime("%H:%M:%S"),
            } for detail in details)

        if events:
            try:
                names = source.get_stock_names(list(dict.fromkeys(event["stock_code"] for event in events)))
            except (ConnectionError, TimeoutError, ValueError):
                names = {}
            for event in events:
                event["stock_name"] = names.get(event["stock_code"], "")
                event["label"] = TYPE_LABELS[event["type"]]
            events.sort(key=lambda event: (_PRIORITY.index(event["type"]), -abs(event["change_pct"])))

        elapsed = (observed - _PREVIOUS_AT).total_seconds() if _PREVIOUS_AT else 0
        _PREVIOUS_AT = observed
        if valid:
            _EARLIEST = _EARLIEST or observed
        result = {
            "trade_date": observed.date().isoformat(), "timestamp": observed.strftime("%H:%M:%S"),
            "checked_at": observed.isoformat(), "covered_from": _EARLIEST.isoformat() if _EARLIEST else None,
            "scanned": len(valid), "expected": len(codes),
            "missing_limits": sum(_limit_state(row[1], _LIMITS.get(code)) is None for code, row in valid.items()),
            "status": "available" if valid else "source_unavailable",
            "elapsed_seconds": round(elapsed, 1), "events": events[:max_events],
        }
        _CACHE_VALUE, _CACHE_AT = result, time.monotonic()
        return result


def collect_market_anomalies(*, now: datetime | None = None) -> None:
    """定时采集并持久化异动，数据库写入失败时保留原批次重试。"""
    from client.services.data_source import DataSourceManager
    from client.services.market_anomaly_store import save_market_anomalies
    from client.services.qmt_shared_source import QmtSharedSource

    global _PENDING
    if _PENDING is not None:
        save_market_anomalies(_PENDING)
        _PENDING = None

    stamp = now or datetime.now(BEIJING)
    if quote_context(stamp, get_calendar())["market_open"] is not True:
        return
    source = DataSourceManager().get_active()
    if isinstance(source, QmtSharedSource) and source.quote_enabled and source.check_connection():
        _PENDING = scan_market_anomalies(source, now=now, max_events=None, cache_seconds=0)
    else:
        _PENDING = {
            "trade_date": stamp.date().isoformat(), "checked_at": stamp.isoformat(),
            "scanned": 0, "expected": 0, "missing_limits": 0,
            "status": "source_unavailable", "elapsed_seconds": 0, "events": [],
        }
    save_market_anomalies(_PENDING)
    _PENDING = None
