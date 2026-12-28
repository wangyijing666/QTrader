"""个股涨跌解读从所问日期到各证据读口的回归。"""
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from client.services import stock_move_explanation as move
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 8, 20, tzinfo=BEIJING)
OFFICIAL = {"kind": "official", "title": "交易风险提示", "url": "https://example.com/disclosure"}
EVIDENCE = {
    "events": [], "after_close": [], "attempts": [], "excluded": {}, "resumption": None,
    "claim_result": None, "coverage": {"official": {"complete": True}, "news": {"complete": True}},
}
MARKET = {
    "stock": {"return_pct": 2.0}, "benchmark": {"return_pct": 1.0}, "peers": {"return_pct": 2.1},
    "breadth": {}, "assessment": {"code": "market_follow"}, "gaps": [], "attempts": [],
}


class _Calendar:
    def verified_days(self) -> VerifiedTradingDays:
        days = (DAY - timedelta(days=offset) for offset in range(30, -5, -1))
        return VerifiedTradingDays(VERIFIED_SOURCE, tuple(day for day in days if day.weekday() < 5))


@pytest.fixture(autouse=True)
def _inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(move, "now_beijing", lambda: NOW)
    monkeypatch.setattr(move, "get_calendar", _Calendar)
    monkeypatch.setattr(move, "_security", lambda value: ("603232.SH", "格尔软件"))


def test_intraday_cutoff_cannot_read_daily_or_admit_later_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    def read_evidence(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args[3], kwargs["known_at"], kwargs["local_only"]))
        return {**EVIDENCE, "after_close": [OFFICIAL], "claim_result": {"state": "unverified_at_cutoff"}}

    def read_market(*args: Any, **kwargs: Any) -> dict[str, Any]:
        pytest.fail("未收盘时不能读取当天收盘结果")

    calls: list[tuple[datetime, datetime, bool]] = []
    monkeypatch.setattr(move, "_read_evidence", read_evidence)
    monkeypatch.setattr(move, "_read_market", read_market)

    result = move.explain_stock_move("603232.SH", "2026-12-07", known_at="2026-12-07T14:55:00+08:00",
                                    claim="2026-066", source_mode="local")

    cutoff = datetime(2026, 12, 7, 14, 55, tzinfo=BEIJING)
    assert calls == [(cutoff, cutoff, True)]
    assert result["status"] == "partial"
    assert result["trade_date"] == "2026-12-07"
    assert result["market"]["stock"] is None
    assert result["evidence"]["after_close"] == []


def test_regular_review_retains_market_when_evidence_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def read_evidence(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise TimeoutError("公告资料超时")

    monkeypatch.setattr(move, "_read_evidence", read_evidence)
    monkeypatch.setattr(move, "_read_market", lambda *args, **kwargs: MARKET)

    result = move.explain_stock_move("603232.SH", "2026-12-07")

    assert result["status"] == "partial"
    assert result["market"]["stock"]["return_pct"] == 2.0
    assert result["evidence"]["coverage"]["official"]["complete"] is False


def test_suspension_replay_uses_original_previous_close_and_only_confirmed_resumption(monkeypatch: pytest.MonkeyPatch) -> None:
    halted, resumed = date(2026, 11, 25), date(2026, 11, 26)
    resumption = {"suspended_on": str(halted), "resumed_on": str(resumed),
                  "evidence_url": OFFICIAL["url"], "public_by": "2026-11-25T00:00:00+08:00"}
    market_windows: list[tuple[date, ...]] = []
    observations: list[datetime] = []

    def read_evidence(*args: Any, **kwargs: Any) -> dict[str, Any]:
        observations.append(args[3])
        return {**EVIDENCE, "events": [OFFICIAL], "resumption": resumption}

    def read_market(symbol: str, dates: tuple[date, ...], **kwargs: Any) -> dict[str, Any]:
        market_windows.append(dates)
        return MARKET

    monkeypatch.setattr(move, "_read_evidence", read_evidence)
    monkeypatch.setattr(move, "_read_market", read_market)

    result = move.explain_stock_move("300670.SZ", str(halted), include_resumption=True)

    assert observations[-1].date() == resumed
    assert market_windows == [(date(2026, 11, 24), resumed)]
    assert result["suspended_on"] == str(halted)
    assert result["resumed_on"] == str(resumed)
    assert result["trade_date"] == str(resumed)
    assert result["requested_date"] == str(halted)


@pytest.mark.parametrize(("kwargs", "status"), [
    ({"trade_date": "2026-12-06"}, "unavailable"),
    ({"trade_date": "2026-12-07", "sessions": 5, "start_date": "2026-12-03"}, "needs_clarification"),
])
def test_invalid_window_is_never_swapped_for_a_different_trading_day(monkeypatch: pytest.MonkeyPatch,
                                                                     kwargs: dict[str, Any], status: str) -> None:
    def unexpected(*args: Any, **kw: Any) -> dict[str, Any]:
        pytest.fail("无效区间不能取行情或新闻")

    monkeypatch.setattr(move, "_read_evidence", unexpected)
    monkeypatch.setattr(move, "_read_market", unexpected)

    assert move.explain_stock_move("603232.SH", **kwargs)["status"] == status
