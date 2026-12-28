"""验证日 K 采集服务的目标交易日。"""
from __future__ import annotations

from datetime import date, datetime

import pytest
import client.services.task_registry as tr
import client.services.trading_calendar as calendar

pytestmark = pytest.mark.unit


class TestTargetTradeDate:

    def test_before_ready_time_uses_previous_trading_day(self, monkeypatch):
        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: True)
        monkeypatch.setattr(
            calendar, "previous_trading_day",
            lambda d=None, include_today=False: date(2026, 10, 19))
        assert tr._target_trade_date(datetime(2026, 10, 20, 10, 0)) == date(2026, 10, 19)

    def test_after_ready_time_uses_today(self, monkeypatch):
        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: True)
        monkeypatch.setattr(
            calendar, "previous_trading_day",
            lambda d=None, include_today=False: date(2026, 10, 19))
        assert tr._target_trade_date(datetime(2026, 10, 20, 15, 30)) == date(2026, 10, 20)

    def test_non_trading_day_uses_previous(self, monkeypatch):
        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: False)
        monkeypatch.setattr(
            calendar, "previous_trading_day",
            lambda d=None, include_today=False: date(2026, 10, 17))
        assert tr._target_trade_date(datetime(2026, 10, 18, 10, 0)) == date(2026, 10, 17)

    def test_calendar_failure_falls_back_to_today(self, monkeypatch):
        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: False)
        monkeypatch.setattr(
            calendar, "previous_trading_day",
            lambda d=None, include_today=False: None)
        assert tr._target_trade_date(datetime(2026, 10, 20, 10, 0)) == date(2026, 10, 20)
