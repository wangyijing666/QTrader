"""按交易日保存和读取原生快照识别出的异动。"""
from __future__ import annotations

from datetime import date, datetime, time
from functools import lru_cache
from typing import Any

from client.services.local_db import get_db
from client.services.market_monitor import TYPE_LABELS
from client.services.market_quote_time import BEIJING
from client.services.trading_calendar import get_calendar

_CREATE_SCAN = """CREATE TABLE IF NOT EXISTS trade_market_anomaly_scan (
    trade_date DATE PRIMARY KEY,
    checked_at DATETIME(3) NOT NULL,
    covered_from DATETIME(3) NULL,
    scanned INT NOT NULL,
    expected INT NOT NULL,
    missing_limits INT NOT NULL,
    status VARCHAR(24) NOT NULL,
    elapsed_seconds DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
_CREATE_EVENT = """CREATE TABLE IF NOT EXISTS trade_market_anomaly (
    trade_date DATE NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    source_at DATETIME(3) NOT NULL,
    observed_at DATETIME(3) NOT NULL,
    stock_name VARCHAR(80) NOT NULL,
    last_price DECIMAL(18,6) NOT NULL,
    change_pct DOUBLE NOT NULL,
    delta_pct DOUBLE NULL,
    volume_ratio DOUBLE NULL,
    PRIMARY KEY (trade_date,stock_code,event_type,source_at),
    INDEX idx_market_anomaly_date_time (trade_date,observed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

_SAVE_SCAN = """INSERT INTO trade_market_anomaly_scan
(trade_date,checked_at,covered_from,scanned,expected,missing_limits,status,elapsed_seconds)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
checked_at=VALUES(checked_at), covered_from=COALESCE(covered_from,VALUES(covered_from)),
scanned=VALUES(scanned), expected=VALUES(expected), missing_limits=VALUES(missing_limits),
status=VALUES(status), elapsed_seconds=VALUES(elapsed_seconds)"""
_SAVE_EVENT = """INSERT INTO trade_market_anomaly
(trade_date,stock_code,event_type,source_at,observed_at,stock_name,last_price,change_pct,delta_pct,volume_ratio)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE observed_at=observed_at"""


@lru_cache(maxsize=1)
def ensure_market_anomaly_store() -> None:
    """初始化异动事件和逐日覆盖账本。"""
    db = get_db("live")
    db.execute_update(_CREATE_SCAN)
    db.execute_update(_CREATE_EVENT)


def _db_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(BEIJING).replace(tzinfo=None)


def _as_of(value: datetime | None) -> str | None:
    return value.replace(tzinfo=BEIJING).isoformat() if value else None


def save_market_anomalies(result: dict[str, Any]) -> None:
    """事件和本轮扫描状态在同一事务写入，保留首次观测时点。"""
    ensure_market_anomaly_store()
    day = result["trade_date"]
    statements = [(_SAVE_EVENT, (
        day, row["stock_code"], row["type"], _db_time(row["source_at"]), _db_time(row["observed_at"]),
        row["stock_name"], row["last_price"], row["change_pct"], row.get("delta_pct"), row.get("volume_ratio"),
    )) for row in result["events"]]
    covered_from = result.get("covered_from")
    statements.append((_SAVE_SCAN, (
        day, _db_time(result["checked_at"]), _db_time(covered_from) if covered_from else None, result["scanned"],
        result["expected"], result["missing_limits"], result["status"], result["elapsed_seconds"],
    )))
    get_db("live").execute_tx(statements)


def query_market_anomalies(day: date | None = None) -> dict[str, Any]:
    """读取当日或指定交易日快照结果，查询不会触发行情采集。"""
    ensure_market_anomaly_store()
    if day is None:
        now = datetime.now(BEIJING)
        today = now.date()
        calendar = get_calendar()
        day = today if calendar.is_degraded(today) else calendar.previous_trading_day(
            today, include_today=now.time() >= time(9, 30)
        ) or today
    db = get_db("live")
    meta_rows = db.execute("SELECT * FROM trade_market_anomaly_scan WHERE trade_date=%s", (day,))
    if not meta_rows:
        return {"trade_date": day.isoformat(), "timestamp": "", "scanned": 0, "expected": 0,
                "missing_limits": 0, "elapsed_seconds": 0, "status": "no_observations", "events": []}
    meta = meta_rows[0]
    rows = db.execute(
        "SELECT * FROM trade_market_anomaly WHERE trade_date=%s "
        "ORDER BY observed_at DESC, stock_code, event_type LIMIT 100", (day,)
    )
    events = [{
        "type": row["event_type"], "label": TYPE_LABELS[row["event_type"]], "stock_code": row["stock_code"],
        "stock_name": row["stock_name"], "last_price": float(row["last_price"]), "change_pct": row["change_pct"],
        "delta_pct": row["delta_pct"], "volume_ratio": row["volume_ratio"], "source_at": _as_of(row["source_at"]),
        "observed_at": _as_of(row["observed_at"]), "detected_at": row["observed_at"].strftime("%H:%M:%S"),
    } for row in rows]
    return {
        **meta, "trade_date": day.isoformat(), "timestamp": meta["checked_at"].strftime("%H:%M:%S"),
        "checked_at": _as_of(meta["checked_at"]), "covered_from": _as_of(meta["covered_from"]),
        "source": "qmt_shared", "events": events,
    }
