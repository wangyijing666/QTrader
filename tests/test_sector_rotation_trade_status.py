"""行业轮动采用已核验的全日交易状态和备源证据。"""

from datetime import date

import pytest

from client.services.sector_rotation_trade_status import TradeState, full_day_suspension, read_trade_states


def test_full_day_suspension_excludes_partial_session() -> None:
    """中间整日停牌成立，区间两端仍有可能交易。"""
    row = {"SUSPEND_START_TIME": "2026-11-19 10:30:00", "SUSPEND_END_TIME": "2026-11-23 10:00:00"}

    state = full_day_suspension(row)

    assert state == TradeState("suspended", date(2026, 11, 20), date(2026, 11, 22), "eastmoney")
    assert full_day_suspension({**row, "SUSPEND_END_TIME": "2026-11-19 15:00:00"}) is None
    assert full_day_suspension({**row, "SUSPEND_END_TIME": None}) is None


def test_trade_states_accept_only_the_effective_date_and_requested_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """无记录不能断定停牌；摘牌只从生效日应用。"""
    prior, later = date(2026, 11, 12), date(2026, 11, 13)
    ended = TradeState("delisted", later, None, "szse")
    suspended = TradeState("suspended", prior, prior, "eastmoney")
    monkeypatch.setattr("client.services.sector_rotation_trade_status._read_delistings",
                        lambda *_: {"002731.SZ": ended})
    monkeypatch.setattr("client.services.sector_rotation_trade_status._read_suspensions",
                        lambda day, _: {"000892.SZ": suspended, "000635.SZ": suspended} if day == prior else {})

    states = read_trade_states({"002731.SZ": {prior, later}, "000892.SZ": {prior, later}}, log=[].append)

    assert states == {"002731.SZ": {later: ended}, "000892.SZ": {prior: suspended}}
