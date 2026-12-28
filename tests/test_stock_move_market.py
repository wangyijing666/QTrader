"""个股涨跌解读的收盘行情、同窗比较和整段备源。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import pytest

from client.services import stock_move_market as move
from client.services.market_indicator_source_grid import COLUMNS, daily_grid
from client.services.market_read_budget import MarketReadError
from client.services.report_analysis import AnalysisInput, Bar, PriceProof
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

DAYS = tuple(date(2026, 11, 30) + timedelta(days=n) for n in (0, 1, 2, 3, 4, 7, 8))
WINDOW = DAYS[-2:]
STAMP = datetime(2026, 12, 8, 17, tzinfo=BEIJING)
STOCK = "000001.SZ"
MEMBERS = tuple(f"600{i:03d}.SH" for i in range(7))


def _inputs(stock: str = "98.14", peers: str = "97.76", benchmark: str = "98.67", *,
            unproved: tuple[str, ...] = ()) -> AnalysisInput:
    """构造独立的通达信入库数据和同批凭据。"""
    closes = {STOCK: stock, **dict.fromkeys(MEMBERS, peers)}
    bars = {code: {day: Bar(Decimal(end if day == WINDOW[1] else "100"), 1000, Decimal(1_000_000))
                   for day in WINDOW} for code, end in closes.items()}
    proofs = {code: [PriceProof(STAMP, {day: Decimal(end if day == WINDOW[1] else "100") for day in WINDOW})]
              for code, end in closes.items() if code not in unproved}
    index = {day: Bar(Decimal(benchmark if day == WINDOW[1] else "100"), 1000, Decimal(1_000_000))
             for day in WINDOW}
    return AnalysisInput(DAYS, bars, index, {}, proofs, dict.fromkeys(DAYS, len(closes)))


def _install(monkeypatch: pytest.MonkeyPatch, inputs: AnalysisInput) -> None:
    """隔离历史读数和行业样本，保留实际计算与状态分流。"""
    class Calendar:
        def verified_days(self) -> VerifiedTradingDays:
            return VerifiedTradingDays(VERIFIED_SOURCE, DAYS)

    def offline_tencent(*args: Any) -> move.PriceSeries:
        raise MarketReadError("公开备源未就绪", attempted=False)

    monkeypatch.setattr(move, "get_calendar", Calendar)
    monkeypatch.setattr(move, "load_analysis_input", lambda *args, **kwargs: inputs)
    monkeypatch.setattr(move, "_historical_industry", lambda *args: move.IndustryMembership(
        "银行", "117.3-r1", (STOCK, *MEMBERS), STAMP, (WINDOW[-1],)))
    monkeypatch.setattr(move, "_local_raw", lambda *args: None)
    monkeypatch.setattr(move, "_akshare_tencent_series", offline_tencent)


@pytest.mark.parametrize(("stock", "peers", "benchmark", "category", "relative"), [
    ("98.14", "97.76", "98.67", "broad_follow", 0.38),
    ("101.89", "102.25", "98.67", "industry_follow", -0.36),
    ("109.99", "97.94", "98.67", "stock_divergence", 12.05),
    ("96.80", "97.00", "99.00", "industry_follow", -0.20),
])
def test_three_way_comparison_and_negative_threshold(monkeypatch: pytest.MonkeyPatch, stock: str, peers: str,
                                                     benchmark: str, category: str, relative: float) -> None:
    _install(monkeypatch, _inputs(stock, peers, benchmark))

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=None, local_only=True)

    assert result["assessment"]["code"] == category
    assert result["assessment"]["stock_vs_peers_pp"] == pytest.approx(relative)
    assert result["peers"]["valid"] == result["peers"]["total"] == 7
    assert result["stock"]["dates"] == [str(day) for day in WINDOW]
    assert result["stock"]["closes"] == [100, float(stock)]
    assert result["stock"]["amount_cny"] == 1_000_000


def test_missing_peers_keep_full_population_but_withhold_unsupported_difference(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _inputs(unproved=MEMBERS[:1]))

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=None, local_only=True)

    assert result["assessment"]["code"] == "unverified"
    assert result["peers"]["valid"] == 6
    assert result["peers"]["total"] == 7
    assert result["peers"]["return_pct"] is None
    assert result["stock"]["return_pct"] == pytest.approx(-1.86)


def _frame(closes: list[float]) -> pd.DataFrame:
    """为严格提供方测试保留同一来源的日线标签与单位。"""
    frame = pd.DataFrame([[price, price, price, price, 10_000, price * 10_000] for price in closes],
                         columns=COLUMNS, index=daily_grid(WINDOW[:len(closes)]))
    return frame


def test_backup_uses_single_complete_source_and_corporate_action_clearance(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _inputs(unproved=(STOCK,)))
    def no_qmt(*args: Any) -> Any:
        raise MarketReadError("QMT 未就绪")

    monkeypatch.setattr(move, "read_qmt_bars", no_qmt)
    monkeypatch.setattr(move, "read_security_klines", lambda *args: (
        _frame([205.02, 205.80]), {"source": "东方财富", "basis": "raw"}))
    monkeypatch.setattr(move, "_fetch_security_records", lambda *args: {STOCK: {"actions": []}})

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=None, local_only=False)

    assert result["stock"]["return_pct"] == pytest.approx((205.80 / 205.02 - 1) * 100)
    assert result["stock"]["closes"] == [205.02, 205.80]
    assert result["stock"]["basis"] == "raw"
    assert [item["source"] for item in result["attempts"] if item["symbol"] == STOCK] == [
        "通达信同批前复权", "QMT", "AkShare 腾讯财经", "东方财富",
    ]


def test_backup_conflict_preserves_raw_facts_and_holds_return(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _inputs(unproved=(STOCK,)))
    monkeypatch.setattr(move, "read_qmt_bars", lambda *args: (
        _frame([205.05]), {"source": "QMT", "basis": "raw"}))
    monkeypatch.setattr(move, "read_security_klines", lambda *args: (
        _frame([205.02, 205.80]), {"source": "东方财富", "basis": "raw"}))
    monkeypatch.setattr(move, "_fetch_security_records", lambda *args: {STOCK: {"actions": []}})

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=None, local_only=False)

    assert result["stock"]["return_pct"] is None
    assert any("差异" in gap for gap in result["gaps"])
    assert result["stock"]["close"] == 205.80


@pytest.mark.parametrize("actions", [None, [{"year": 2026, "month": 12, "day": 8}]])
def test_backup_does_not_convert_raw_prices_when_adjustment_is_unverified(monkeypatch: pytest.MonkeyPatch,
                                                                           actions: Any) -> None:
    _install(monkeypatch, _inputs(unproved=(STOCK,)))
    monkeypatch.setattr(move, "read_qmt_bars", lambda *args: (
        _frame([205.02, 205.80]), {"source": "QMT", "basis": "raw"}))
    monkeypatch.setattr(move, "read_security_klines", lambda *args: (
        _frame([205.02, 205.80]), {"source": "东方财富", "basis": "raw"}))
    monkeypatch.setattr(move, "_fetch_security_records", lambda *args: {STOCK: {"actions": actions}})

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=None, local_only=False)

    assert result["stock"]["close"] == 205.80
    assert result["stock"]["return_pct"] is None
    assert any("除权" in gap for gap in result["gaps"])


def test_cutoff_before_close_excludes_even_an_already_present_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _inputs())
    cutoff = STAMP.replace(hour=14, minute=55)
    def unexpected(*args: Any) -> Any:
        pytest.fail("严格历史回看不使用当前网络行情")

    monkeypatch.setattr(move, "read_qmt_bars", unexpected)
    monkeypatch.setattr(move, "read_security_klines", unexpected)

    result = move.read_stock_move_market(STOCK, WINDOW, known_at=cutoff, local_only=False)

    assert result["stock"] is None
    assert result["benchmark"] is None
    assert result["peers"] is None
    assert any("收盘" in gap for gap in result["gaps"])
