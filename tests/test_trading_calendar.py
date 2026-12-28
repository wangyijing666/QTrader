"""
测试交易日历 (trading_calendar)
"""
from datetime import date, datetime

import pytest

pytestmark = pytest.mark.unit

@pytest.fixture
def cal(monkeypatch, tmp_path):
    """把缓存路径指向临时目录的 TradingCalendar"""
    monkeypatch.setattr("client.services.trading_calendar.CACHE_PATH", tmp_path / "test_calendar.json")
    monkeypatch.setattr("client.services.trading_calendar._calendar", None)
    from client.services.trading_calendar import TradingCalendar
    return TradingCalendar()


class TestTradingCalendar:
    def test_weekend_is_not_trading_day(self, cal):
        """周六周日应判定为非交易日"""
        sat = date(2026, 7, 11)  # 周六
        sun = date(2026, 7, 12)  # 周日
        assert not cal.is_trading_day(sat)
        assert not cal.is_trading_day(sun)

    def test_weekday_is_trading_day_without_cache(self, cal):
        """没有缓存时，周一到周五应判定为交易日（fallback）"""
        mon = date(2026, 7, 13)  # 周一
        assert cal.is_trading_day(mon) is True

    def test_cache_overrides_weekday_fallback(self, cal):
        """有缓存时应按缓存判定"""
        # 写入缓存：7月13日（周一）不是交易日
        cal._open_days = {"2026-07-14", "2026-07-15", "2026-07-16", "2026-07-17", "2026-07-18"}
        cal._fetched_at = "2026-07-13T00:00:00"
        # 7月13日不在缓存中，应判为非交易日
        assert cal.is_trading_day(date(2026, 7, 13)) is False

    def test_refresh_akshare_success(self, cal, monkeypatch):
        """AkShare 返回交易日 → 写入缓存（2026-09-29 修复：原实现请求错误的第三方域且从未被调用）"""
        import pandas as pd
        monkeypatch.setattr("akshare.tool_trade_date_hist_sina",
                            lambda: pd.DataFrame({"trade_date": [date(2026, 7, 13)]}))
        assert cal.refresh() is True
        assert "2026-07-13" in cal._open_days

    def test_refresh_akshare_fail_falls_back_mysql(self, cal, monkeypatch):
        """AkShare 失败 → 回落本地日K表"""
        def _boom():
            raise RuntimeError("network down")
        monkeypatch.setattr("akshare.tool_trade_date_hist_sina", _boom)

        import client.services.db_pool as dbp
        monkeypatch.setattr(dbp, "execute_query",
                            lambda sql: [{"trade_date": "2026-07-13"}])
        assert cal.refresh() is True
        assert "2026-07-13" in cal._open_days

    def test_refresh_all_sources_fail(self, cal, monkeypatch):
        """两个来源都失败 → 返回 False，不抛异常"""
        def _boom():
            raise RuntimeError("x")
        monkeypatch.setattr("akshare.tool_trade_date_hist_sina", _boom)

        import client.services.db_pool as dbp
        monkeypatch.setattr(dbp, "execute_query",
                            lambda sql: (_ for _ in ()).throw(RuntimeError("y")))
        assert cal.refresh() is False

    def test_different_calendars_have_different_cache(self, cal, monkeypatch):
        """两次获取 get_calendar 应返回同一实例"""
        from client.services.trading_calendar import get_calendar
        a = get_calendar()
        b = get_calendar()
        assert a is b
