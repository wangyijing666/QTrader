"""核对轮动自动补证的真实价格、已有凭据和并发保护契约。"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from client.services import sector_rotation_tdx as repair
from client.services.report_analysis import PriceProof
from client.services.report_dates import BEIJING
from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar
from client.services.tdx_import_service import TdxImportConfig
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

pytestmark = pytest.mark.unit

_DATES = (date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6))
_NOW = datetime(2026, 11, 6, 20, tzinfo=BEIJING)


def _bar(day: date, close: float) -> DailyBar:
    return DailyBar(trade_date=day, open_price=close, high_price=close, low_price=close, close_price=close,
                    volume_hand=100, amount=100_000, volume_shares=10_017)


def test_repair_matches_only_a_whole_existing_window_on_a_valid_adjustment_anchor() -> None:
    """后续除息时，同批查询按真实原有截止日核证，不替换库内价格。"""
    day = _DATES[1]
    prices = {d: Decimal("10.00") for d in _DATES[:2]}
    records = [{"category": 1, "year": 2026, "month": 11, "day": 6, "fenhong": 10}]
    raw = {d: _bar(d, 10) for d in _DATES}

    matched = repair._confirmed_proofs(raw, records, prices, [_DATES[:2]], current_anchor=_DATES[-1])
    wrong = repair._confirmed_proofs(raw, records, {**prices, day: Decimal("10.01")},
                                     [_DATES[:2]], current_anchor=_DATES[-1])

    assert matched == {day: ({d: raw[d] for d in _DATES[:2]}, 1)}
    assert wrong == {}


def test_repair_skips_existing_proof_and_partial_price_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅对价格齐全又没有已核验凭据的股票进行一次真源读取。"""
    windows = _DATES[1:]
    closes = dict.fromkeys(windows, Decimal("10.00"))
    price_rows = {"000001.SZ": closes, "000002.SZ": closes, "000006.SZ": {windows[-1]: Decimal("10.00")}}
    prior = {"000002.SZ": [PriceProof(_NOW - timedelta(days=1), closes)]}
    session = MagicMock()
    session.read.return_value = []
    monkeypatch.setattr(repair, "_XdxrSession", lambda: session)
    monkeypatch.setattr(repair, "load_tdx_config", lambda: TdxImportConfig())
    monkeypatch.setattr(repair, "_stored_prices", lambda *args, **kwargs: price_rows)
    monkeypatch.setattr(repair, "load_proofs", lambda *args, **kwargs: prior)
    monkeypatch.setattr(repair.TdxImportService, "_daily_files", lambda self: [
        (code, "sz", Path(f"sz{code[:6]}.day")) for code in price_rows
    ])
    monkeypatch.setattr(repair, "_stable_bars", lambda *args: [_bar(day, 10) for day in windows])
    written: list[dict[str, AdjustedDailySeries]] = []

    def save(batch: dict[str, AdjustedDailySeries]) -> set[str]:
        written.append(batch)
        return set(batch)

    monkeypatch.setattr(repair, "_save_current_proofs", save)
    messages: list[str] = []

    result = repair.repair_rotation_price_proofs({windows[-1]: (1,)}, VerifiedTradingDays(VERIFIED_SOURCE, _DATES),
                                                now=_NOW, cancel=lambda: False, log=messages.append)

    assert written == [{"000001.SZ": AdjustedDailySeries(windows[-1], {d: _bar(d, 10) for d in windows})}]
    session.read.assert_called_once_with("000001", "sz")
    session.close.assert_called_once()
    assert result["proof_codes"] == 1 and result["proof_windows"] == 1
    assert result["already_verified_windows"] == 1 and result["missing_bar_windows"] == 1
    assert "已补 1 只" in messages[-1]


def test_repair_rechecks_locked_prices_before_committing_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """同批写入前若有价格已经改变，不为旧值写入凭据。"""
    days = _DATES[1:]
    closes = dict.fromkeys(days, Decimal("10.00"))
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [("000001.SZ", day, closes[day]) for day in days] + [
        ("000002.SZ", days[0], Decimal("10.00")), ("000002.SZ", days[-1], Decimal("10.01")),
    ]
    save = MagicMock()
    monkeypatch.setattr(repair, "get_connection", lambda: connection)
    monkeypatch.setattr(repair, "save_proofs", save)

    series = AdjustedDailySeries(days[-1], {d: _bar(d, 10) for d in days})
    written = repair._save_current_proofs({"000001.SZ": series, "000002.SZ": series})

    assert written == {"000001.SZ"}
    assert save.call_args.args[0] == {"000001.SZ": series}
    assert "FOR SHARE NOWAIT" in cursor.execute.call_args.args[0]
    connection.rollback.assert_called_once()
    connection.close.assert_called_once()
