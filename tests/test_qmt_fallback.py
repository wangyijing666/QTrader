"""QMT 不可用时的 MySQL 兜底测试（09-03 spec）

覆盖：日K/代码/名称/分时的兜底，以及无来源返回 None 而非伪造。
兜底函数与具体 QMT 通道解耦；通道可用性判断由各 DataSource 自行负责。
"""
from datetime import date

import pytest

pytestmark = pytest.mark.unit

from client.services import qmt_fallback as fb


# ── 日K 兜底 ──

class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _FakeCursor(self._rows)

    def close(self):
        pass


class TestKlineFallback:
    """日K 兜底：仅日线有库内来源，其余返回 None（不伪造）"""

    def test_non_day_period_returns_none(self):
        """分钟级无库内来源 → None（由调用方报错，不造数据）"""
        assert fb.kline_from_mysql("000001.SZ", "1m", 100) is None
        assert fb.kline_from_mysql("000001.SZ", "5m", 100) is None

    def test_day_kline_annotated(self, monkeypatch):
        """日线返回真实序列，并标注 source/as_of/stale"""
        rows = [
            (date(2026, 9, 24), 10.0, 10.5, 9.9, 10.2, 10000),
            (date(2026, 9, 23), 9.8, 10.1, 9.7, 10.0, 9000),
        ]
        monkeypatch.setattr("client.services.db_pool.get_conn",
                            lambda: _FakeConn(rows))
        k = fb.kline_from_mysql("000001.SZ", "1d", 240)
        assert (k["code"], k["period"]) == ("000001.SZ", "1d")
        assert k is not None
        assert k["source"] == "mysql"
        assert k["stale"] is True
        assert k["as_of"] == "20260924"
        # 升序返回（DB 按 DESC 取、代码内反转）
        assert k["dates"] == ["20260923", "20260924"]
        assert k["close"] == [10.0, 10.2]

    def test_empty_returns_none(self, monkeypatch):
        """库内无该股数据 → None"""
        monkeypatch.setattr("client.services.db_pool.get_conn",
                            lambda: _FakeConn([]))
        assert fb.kline_from_mysql("999999.SZ", "1d", 240) is None


@pytest.mark.parametrize(("period", "dates", "opens", "closes", "volumes"), [
    ("1w", ["20260102", "20260109"], [10.0, 13.0], [12.5, 13.5], [60.0, 40.0]),
    ("1M", ["20251231", "20260109"], [10.0, 12.0], [11.5, 13.5], [30.0, 70.0]),
    ("1Q", ["20251231", "20260109"], [10.0, 12.0], [11.5, 13.5], [30.0, 70.0]),
    ("1Y", ["20251231", "20260109"], [10.0, 12.0], [11.5, 13.5], [30.0, 70.0]),
])
def test_aggregate_real_rows_by_calendar_period(monkeypatch, period, dates, opens, closes, volumes):
    from client.services import db_pool, trading_calendar

    days = [date(2025, 12, 29), date(2025, 12, 31), date(2026, 1, 2), date(2026, 1, 9)]
    rows = [{"trade_date": day, "open_price": 10 + i, "high_price": 12 + i,
             "low_price": 9 + i, "close_price": 10.5 + i, "volume": 10 * (i + 1),
             "amount": 100 * (i + 1), "data_source": "qmt_shared"} for i, day in enumerate(days)]
    market_days = [*days, date(2026, 1, 7)]

    def query(sql: str, params: tuple) -> list[dict]:
        if "MIN(trade_date)" in sql:
            return [{"first_day": days[0], "last_day": days[-1]}]
        if "DISTINCT" in sql:
            return [{"trade_date": day} for day in market_days]
        return [row for row in rows if params[1] <= row["trade_date"] <= params[2]]

    monkeypatch.setattr(db_pool, "execute_query", query)
    monkeypatch.setattr(trading_calendar, "is_trading_day", lambda day: day in market_days)
    monkeypatch.setattr(trading_calendar, "is_degraded", lambda day: False)
    data = fb.aggregate_mysql_kline("600519.SH", period, 2)
    assert (data["dates"], data["open"], data["close"], data["volume"]) == (dates, opens, closes, volumes)
    assert data["low"][0] == 9.0 and data["high"][-1] == 15.0
    assert data["amount"] == [10 * volume for volume in volumes]
    assert data["as_of"] == dates[-1] and data["stale"] and data["source"] == "mysql"
    assert data["partial_dates"] == [dates[-1]]
    rows[1]["data_source"] = "tdx"
    mixed = fb.aggregate_mysql_kline("600519.SH", period, 2)
    assert mixed["dates"] == dates[-1:]
    monkeypatch.setattr(db_pool, "execute_query", lambda *_args: [])
    assert fb.aggregate_mysql_kline("999999.SZ", period, 2) is None


# ── 代码 / 名称 ──

class TestCodesAndNames:
    def test_codes_dedup_sorted(self, monkeypatch):
        """代码列表去重且有序"""
        monkeypatch.setattr("client.services.db_pool.get_conn",
                            lambda: _FakeConn([("000001.SZ",), ("600519.SH",)]))
        assert fb.stock_codes_from_mysql() == ["000001.SZ", "600519.SH"]

    def test_names_empty_input(self):
        """空入参直接返回空 dict（不查库）"""
        assert fb.stock_names_from_mysql([]) == {}

    def test_names_missing_code_not_fabricated(self, monkeypatch):
        """取不到的 code 不编造——直接缺席"""
        monkeypatch.setattr("client.services.db_pool.get_conn",
                            lambda: _FakeConn([]))
        assert fb.stock_names_from_mysql(["000001.SZ"]) == {}


# ── 分时兜底 ──

class TestIntradayFallback:
    def test_miss_returns_none_not_fake(self, monkeypatch):
        """未命中缓存 → None（不伪造序列）"""
        monkeypatch.setattr("client.services.intraday_cache.get_cached_intraday",
                            lambda code, d: None)
        assert fb.intraday_from_cache("000001.SZ", "20260924") is None

    def test_hit_annotated(self, monkeypatch):
        """命中缓存 → 返回并标注时效"""
        monkeypatch.setattr(
            "client.services.intraday_cache.get_cached_intraday",
            lambda code, d: {"prices": [10.0, 10.1], "pre_close": 9.9})
        out = fb.intraday_from_cache("000001.SZ", "20260924")
        assert out is not None
        assert out["source"] == "mysql"
        assert out["as_of"] == "20260924"
        assert out["stale"] is True
        assert out["prices"] == [10.0, 10.1]
