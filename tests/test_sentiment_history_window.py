"""市场情绪查询无写入，历史采样只接受已核验的交易时段。"""
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import local_db
from client.services.market_aggregate import MarketAggregator
from client.services.market_quote_time import BEIJING
from client.services.market_service import MarketService
from client.services.trading_calendar import VerifiedTradingDays


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> Iterator[local_db.LocalDB]:
    """独占隔离测试连接的同名临时表，连接外不可见。"""
    db = local_db.get_db("live")
    conn = db._connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT DATABASE()")
            assert cursor.fetchone()[0].casefold() == "qtrader_test"
            schema = next(sql for sql in local_db._SCHEMA_STATEMENTS if "CREATE TABLE IF NOT EXISTS market_sentiment_history " in sql)
            cursor.execute(schema.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMPORARY TABLE", 1))
        monkeypatch.setattr(db, "_connect", lambda: SimpleNamespace(cursor=conn.cursor, commit=conn.commit, close=lambda: None))
        days = VerifiedTradingDays("测试日历", (date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 21)))
        monkeypatch.setattr("client.services.trading_calendar.TradingCalendar.verified_days", lambda _: days)
        yield db
    finally:
        with conn.cursor() as cursor:
            cursor.execute("DROP TEMPORARY TABLE IF EXISTS market_sentiment_history")
        conn.close()


def _sample(stamp: datetime, score: float) -> dict[str, Any]:
    """构造受测试时钟约束的源端行情元数据。"""
    return {"trade_date": str(stamp.date()), "latest_as_of": stamp.isoformat(), "universe": "沪深A股",
            "sample_count": 1, "composite_score": score, "composite_label": "正常"}


def test_calculation_does_not_write_history(history: local_db.LocalDB) -> None:
    """只读计算，重复取价不改变行情曲线。"""
    service = MarketService()
    for _ in range(2):
        result = service.compute_market_sentiment([("600519.SH", 1.0, 100.0, None)], None, None)
        assert result and result["trend"] == "待比较"
    assert not history.execute("SELECT id FROM market_sentiment_history")


def test_snapshots_use_fixed_time_windows_and_real_source_time(history: local_db.LocalDB) -> None:
    """每分钟采集半小时留七个时段。迟到数据、盘前、跨日和周末均不能变成当日采样。"""
    service = MarketService()
    start = datetime(2026, 12, 18, 9, 30, tzinfo=BEIJING)
    for minute in range(31):
        stamp = start + timedelta(minutes=minute)
        service._record_sentiment_snapshot(_sample(stamp, 30 + minute), now=stamp + timedelta(seconds=7))
    for stamp in (start, start - timedelta(hours=3), start + timedelta(hours=3), start + timedelta(days=1)):
        service._record_sentiment_snapshot(_sample(stamp, 99), now=stamp)
    for delay in (-1, 600, 86400 * 3):
        service._record_sentiment_snapshot(_sample(start + timedelta(minutes=32), 1),
                                           now=start + timedelta(minutes=32, seconds=delay))
    rows = history.execute("SELECT recorded_at, composite_score FROM market_sentiment_history ORDER BY recorded_at")
    assert [row["recorded_at"].strftime("%H:%M:%S") for row in rows] == [
        "09:34:00", "09:39:00", "09:44:00", "09:49:00", "09:54:00", "09:59:00", "10:00:00"]
    assert [float(row["composite_score"]) for row in rows] == [34, 39, 44, 49, 54, 59, 60]
    assert service._last_sentiment_score(start + timedelta(minutes=32)) == 59


def test_history_days_are_window_not_row_count(history: local_db.LocalDB) -> None:
    """天数限定北京时间窗口，保留窗口内有效点，排除周末、盘前、未来和午休。"""
    stamps = ["17 10:01", "18 09:31", "18 14:58", "19 10:00", "21 06:20", "21 10:01", "21 12:15", "21 14:00"]
    for stamp in stamps:
        history.execute_update("INSERT INTO market_sentiment_history(recorded_at,composite_score) VALUES (%s,50)",
                               ("2026-12-" + stamp + ":00",))
    agg = MarketAggregator(None)  # type: ignore[arg-type]
    now = datetime(2026, 12, 21, 13, 30, tzinfo=BEIJING)
    rows = agg.sentiment_history(days=4, now=now)
    assert [r["recorded_at"] for r in rows] == ["2026-12-21 10:01:00", "2026-12-18 14:58:00", "2026-12-18 09:31:00"]
    assert all(isinstance(r["composite_score"], float) for r in rows)
    assert len(agg.sentiment_history(days=1, now=now)) == 1
    later = datetime(2026, 12, 18, 15, 0, tzinfo=BEIJING)
    assert len(agg.sentiment_history(days=1, now=later)) == 2


def test_history_query_error_is_not_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """存储异常必须由接口明确报告。"""
    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("历史查询中断")

    monkeypatch.setattr(local_db, "get_db", broken)
    with pytest.raises(RuntimeError, match="历史查询中断"):
        MarketAggregator(None).sentiment_history()  # type: ignore[arg-type]
