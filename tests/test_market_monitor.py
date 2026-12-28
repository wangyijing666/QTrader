"""全市场异动监控测试（spec 05-01 功能四）。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from client.services.market_monitor import reset_monitor_state, scan_market_anomalies
from client.services.market_quote_time import BEIJING

_START = datetime(2026, 11, 3, 10)

pytestmark = pytest.mark.unit


class FakeMonitorSource:
    def __init__(self):
        self.codes = ["600000.SH"]
        self.ticks = {"600000.SH": self._tick(10.0, 10.0, 100)}
        self.names = {"600000.SH": "浦发银行"}

    @staticmethod
    def _tick(last: float, close: float, volume: int, at: datetime = _START,
              up: float | None = 11.0, down: float | None = 9.0) -> dict:
        return {"lastPrice": last, "lastClose": close, "open": close,
                "time": int(at.replace(tzinfo=BEIJING).timestamp() * 1000),
                "up_stop": up, "down_stop": down,
                "high": max(last, close), "low": min(last, close),
                "volume": volume, "amount": volume * last}

    def get_all_stock_codes(self):
        return self.codes

    def get_market_ticks(self, codes):
        return {c: self.ticks[c] for c in codes if c in self.ticks}

    def get_stock_names(self, codes):
        return {c: self.names.get(c, "") for c in codes}


@pytest.fixture(autouse=True)
def _reset():
    reset_monitor_state()
    yield
    reset_monitor_state()


def test_first_scan_builds_baseline():
    src = FakeMonitorSource()
    r = scan_market_anomalies(src, now=datetime(2026, 11, 3, 10, 0, 0))
    assert r["scanned"] == 1
    assert r["events"] == []


def test_detects_quick_rise():
    src = FakeMonitorSource()
    t0 = datetime(2026, 11, 3, 10, 0, 0)
    scan_market_anomalies(src, now=t0)
    src.ticks["600000.SH"] = src._tick(10.4, 10.0, 200, t0 + timedelta(seconds=10))
    r = scan_market_anomalies(src, now=t0 + timedelta(seconds=10), cache_seconds=0)
    assert r["events"][0]["type"] == "quick_rise"
    assert r["events"][0]["stock_name"] == "浦发银行"


def test_detects_limit_up_transition():
    src = FakeMonitorSource()
    t0 = datetime(2026, 11, 3, 10, 0, 0)
    scan_market_anomalies(src, now=t0)
    src.ticks["600000.SH"] = src._tick(11.0, 10.0, 200, t0 + timedelta(seconds=10))
    r = scan_market_anomalies(src, now=t0 + timedelta(seconds=10), cache_seconds=0)
    assert any(e["type"] == "limit_up" for e in r["events"])


def test_cache_prevents_repeated_full_scan():
    src = FakeMonitorSource()
    t0 = datetime(2026, 11, 3, 10, 0, 0)
    first = scan_market_anomalies(src, now=t0, cache_seconds=3)
    second = scan_market_anomalies(src, now=t0 + timedelta(seconds=1), cache_seconds=3)
    assert second is first


def test_first_observed_seal_then_break_and_reseal_is_replay_safe() -> None:
    src = FakeMonitorSource()
    code = src.codes[0]
    src.ticks[code] = src._tick(10.5, 10.0, 100, up=10.5)
    assert scan_market_anomalies(src, now=_START)["events"] == []

    after = _START + timedelta(seconds=10)
    src.ticks[code] = src._tick(10.4, 10.0, 200, after, up=10.5)
    opened = scan_market_anomalies(src, now=after, cache_seconds=0)["events"]
    assert [event["type"] for event in opened] == ["open_board"]
    assert opened[0]["source_at"] == after.replace(tzinfo=BEIJING).isoformat()
    assert scan_market_anomalies(src, now=after, cache_seconds=0)["events"] == []

    reseal = after + timedelta(seconds=10)
    src.ticks[code] = src._tick(10.5, 10.0, 300, reseal, up=10.5)
    events = scan_market_anomalies(src, now=reseal, cache_seconds=0)["events"]
    assert [event["type"] for event in events] == ["reseal"]


def test_unknown_limits_and_stale_ticks_never_invent_board_event() -> None:
    src = FakeMonitorSource()
    code = src.codes[0]
    scan_market_anomalies(src, now=_START)
    after = _START + timedelta(seconds=60)
    src.ticks[code] = src._tick(11.0, 10.0, 200)
    stale = scan_market_anomalies(src, now=after, cache_seconds=0)
    assert stale["scanned"] == 0

    reset_monitor_state()
    src.ticks[code] = src._tick(10.0, 10.0, 100, _START, up=None, down=None)
    scan_market_anomalies(src, now=_START)
    after = _START + timedelta(seconds=10)
    src.ticks[code] = src._tick(11.0, 10.0, 200, after, up=None, down=None)
    fresh = scan_market_anomalies(src, now=after, cache_seconds=0)
    assert fresh["missing_limits"] == 1
    assert [event["type"] for event in fresh["events"]] == ["quick_rise"]

    tomorrow = _START + timedelta(days=1)
    src.ticks[code] = src._tick(10.5, 10.0, 100, tomorrow, up=10.5)
    assert scan_market_anomalies(src, now=tomorrow, cache_seconds=0)["events"] == []


@pytest.mark.integration
def test_anomaly_history_replay_preserves_first_observation() -> None:
    from client.services.db_pool import DB_CONFIG
    from client.services.local_db import get_db
    from client.services.market_anomaly_store import query_market_anomalies, save_market_anomalies

    assert str(DB_CONFIG["database"]).endswith("_test")
    start = datetime(2000, 2, 1, 10)
    source = FakeMonitorSource()
    code = source.codes[0]
    source.ticks[code] = source._tick(10.1, 10.0, 100, start)
    scan_market_anomalies(source, now=start, cache_seconds=0)
    stamp = start + timedelta(seconds=10)
    source.ticks[code] = source._tick(11.0, 10.0, 200, stamp)
    batch = scan_market_anomalies(source, now=stamp, cache_seconds=0)
    db = get_db("live")
    try:
        save_market_anomalies(batch)
        replay_stamp = (stamp + timedelta(seconds=12)).replace(tzinfo=BEIJING).isoformat()
        save_market_anomalies({**batch, "checked_at": replay_stamp,
                               "events": [{**batch["events"][0], "observed_at": replay_stamp}]})
        stored = query_market_anomalies(stamp.date())
        entry, = stored["events"]
        assert entry["type"] == "limit_up"
        assert entry["source_at"] == batch["events"][0]["source_at"]
        assert entry["observed_at"] == stamp.replace(tzinfo=BEIJING).isoformat()
    finally:
        db.execute_update("DELETE FROM trade_market_anomaly WHERE trade_date=%s AND stock_code=%s",
                          (stamp.date(), code))
        db.execute_update("DELETE FROM trade_market_anomaly_scan WHERE trade_date=%s", (stamp.date(),))


@pytest.mark.integration
def test_background_collection_retries_failed_anomaly_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """扫描状态写入中断时回滚事件，下一轮保留原始观测时间后重试。"""
    from pymysql.err import MySQLError

    from client.services import data_source, market_monitor, qmt_shared_source
    from client.services.db_pool import DB_CONFIG
    from client.services.local_db import get_db
    from client.services.market_anomaly_store import query_market_anomalies

    assert str(DB_CONFIG["database"]).endswith("_test")
    start = datetime(2000, 2, 2, 10, tzinfo=BEIJING)
    observed = start + timedelta(seconds=10)
    source_at = observed - timedelta(seconds=2)
    day = start.date()

    class ConnectedSource(FakeMonitorSource):
        quote_enabled = True

        def check_connection(self) -> bool:
            return True

    source = ConnectedSource()
    code = source.codes[0]
    calendar = SimpleNamespace(is_degraded=lambda _day: False, is_trading_day=lambda _day: True)
    monkeypatch.setattr(qmt_shared_source, "QmtSharedSource", ConnectedSource)
    monkeypatch.setattr(data_source, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
    monkeypatch.setattr(market_monitor, "get_calendar", lambda: calendar)
    monkeypatch.setattr(market_monitor, "_PENDING", None)
    db = get_db("live")
    execute_tx = db.execute_tx

    def fail_scan_write(statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        assert statements[-1][0].startswith("INSERT INTO trade_market_anomaly_scan")
        execute_tx([*statements[:-1], ("SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'anomaly scan interrupted'", ())])

    assert query_market_anomalies(day)["status"] == "no_observations"
    source.ticks[code] = source._tick(10.1, 10.0, 100, start)
    try:
        market_monitor.collect_market_anomalies(now=start)
        source.ticks[code] = source._tick(11.0, 10.0, 200, source_at)
        with monkeypatch.context() as patch:
            patch.setattr(db, "execute_tx", fail_scan_write)
            with pytest.raises(MySQLError, match="anomaly scan interrupted"):
                market_monitor.collect_market_anomalies(now=observed)

        assert query_market_anomalies(day)["events"] == []

        market_monitor.collect_market_anomalies(now=observed + timedelta(seconds=15))
        event, = query_market_anomalies(day)["events"]
        assert event["type"] == "limit_up"
        assert event["source_at"] == source_at.isoformat() and event["observed_at"] == observed.isoformat()
    finally:
        db.execute_update("DELETE FROM trade_market_anomaly WHERE trade_date=%s AND stock_code=%s", (day, code))
        db.execute_update("DELETE FROM trade_market_anomaly_scan WHERE trade_date=%s", (day,))
