"""行情分析选股的盘面分流、数据可见性与阅读回执。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from client.services import chat_market_stock_selection as chat_selection
from client.services import market_stock_selection as selection
from client.services.report_analysis import AnalysisInput, Bar, PriceProof
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

END = date(2026, 12, 3)
DAYS = tuple(END - timedelta(days=n) for n in range(10, -1, -1))
STAMP = datetime(2026, 12, 3, 19, tzinfo=BEIJING)


def sample(up: int, down: int) -> tuple[AnalysisInput, dict[str, list[str]]]:
    """构造分流单元测试所需的同批日期、收盘和行业候选。"""
    prices = {}
    proofs = {}
    members: dict[str, list[str]] = {}
    for i in range(80):
        code = f"600{i:03d}.SH"
        closes = dict.fromkeys(DAYS, Decimal("100"))
        closes[END] += Decimal(1 + i % 8) / 10 if i < up else -1 - i % 8 if i < up + down else 0
        # 有些强势候选在前段向下波动，便于核对稳健偏好。
        closes[DAYS[-4]] -= i % 4
        prices[code] = {d: Bar(close, 1000, Decimal(10_000_000 + i * 100)) for d, close in closes.items()}
        proofs[code] = [PriceProof(STAMP, closes)]
        members.setdefault(f"industry-{i // 8}", []).append(code)
    prices["510300.SH"] = {d: Bar(Decimal(3), 10000, Decimal(1000000)) for d in DAYS}
    index = {d: Bar(Decimal(3990 if d == END else 4000), 10000, Decimal(1000000)) for d in DAYS}
    return AnalysisInput(DAYS, prices, index, {}, proofs, dict.fromkeys(DAYS, 81)), members


def archive(*, reverse: bool = False, day: date = END) -> selection.IndustryArchive:
    """给相同行业名册生成两份不同名次的测试输入。"""
    rows = {}
    for i in range(10):
        rank = 10 - i if reverse else i + 1
        rows[f"industry-{i}"] = {
            "name": "半导体" if i == 0 else f"行业{i}",
            "windows": {
                "1": {"rank": rank, "return_pct": 0.8, "excess_pp": 1.0, "breadth_pct": 60.0},
                "5": {"rank": rank, "return_pct": 1.2, "excess_pp": 1.5, "breadth_pct": 62.0},
            },
        }
    return selection.IndustryArchive(day, "117.3-r8" if day == END else "117.3-r7", "117.3",
                                     STAMP, day, "historical", "000300.SH", rows)


@pytest.mark.parametrize(("up", "down", "expected"), [
    (65, 10, "broad_up"), (50, 28, "rotation"), (12, 67, "broad_down"),
])
def test_same_request_uses_different_market_rules(up: int, down: int, expected: str) -> None:
    inputs, members = sample(up, down)
    current = archive()
    previous = archive(reverse=True, day=DAYS[-2])
    query = selection.StockSelectionInput()

    result = selection.evaluate_selection(inputs, current, previous, members, query)

    assert result["market"]["regime"] == expected
    assert result["market"]["breadth"]["valid"] == 80
    assert result["market"]["breadth"]["up"] == up
    assert result["market"]["breadth"]["down"] == down
    assert result["policy"]["rule"] == expected
    assert result["market"]["benchmark"]["return_1d_pct"] == -0.25
    assert len(result["rows"]) <= 3
    assert result["input_fingerprint"] == selection.evaluate_selection(inputs, current, previous, members, query)["input_fingerprint"]
    if expected == "rotation":
        assert result["market"]["rotation"]["overlap"] == 0


def test_industry_scope_and_stable_preference_keep_supported_data() -> None:
    inputs, members = sample(68, 9)
    current = archive()
    query = selection.StockSelectionInput(industry="半导体行业", count=5, preference="stable")

    result = selection.evaluate_selection(inputs, current, None, members, query)

    assert result["status"] == "ok"
    assert len(result["rows"]) == 4
    assert all(row["industry"] == "半导体" and row["code"] in members["industry-0"] for row in result["rows"])
    draws = [row["drawdown_5d_pct"] for row in result["rows"]]
    assert draws == sorted(draws)
    assert all(row["relative_5d_pp"] > 0 and len(row["sources"]["closes"]) == 6 for row in result["rows"])


def test_weak_market_can_return_no_candidates_with_valid_evidence() -> None:
    inputs, members = sample(0, 80)

    result = selection.evaluate_selection(inputs, archive(), None, members, selection.StockSelectionInput())

    assert result["market"]["regime"] == "broad_down"
    assert result["status"] == "ok"
    assert result["rows"] == []


def test_missing_shared_price_proof_cannot_support_a_market_label() -> None:
    inputs, members = sample(65, 10)
    limited = replace(inputs, proofs={key: inputs.proofs[key] for key in list(inputs.proofs)[:10]})

    result = selection.evaluate_selection(limited, archive(), None, members, selection.StockSelectionInput())

    assert result["status"] == "partial"
    assert result["market"]["regime"] == "unverified"
    assert result["market"]["breadth"]["valid"] == 10
    assert result["rows"] == []


def test_explicit_as_of_restricts_both_archives_and_price_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    inputs, _ = sample(65, 10)
    captured: list[tuple[str, datetime | None]] = []

    def read_industry(day: date | None, cutoff: datetime) -> selection.IndustryArchive | None:
        captured.append(("industry", cutoff))
        return None

    def read_inputs(days: tuple[date, ...], *, known_by: datetime | None, include_industry: bool) -> AnalysisInput:
        captured.append(("daily", known_by))
        return replace(inputs, known_by=known_by)

    class Calendar:
        def verified_days(self) -> VerifiedTradingDays:
            return VerifiedTradingDays(VERIFIED_SOURCE, (*DAYS, END + timedelta(days=1)))

    monkeypatch.setattr(selection, "now_beijing", lambda: STAMP)
    monkeypatch.setattr(selection, "get_calendar", Calendar)
    monkeypatch.setattr(selection, "_read_industry", read_industry)
    monkeypatch.setattr(selection, "load_analysis_input", read_inputs)

    result = selection.stock_select(trade_date=str(END), known_at="2026-12-03T15:10:00+08:00")

    cutoff = datetime(2026, 12, 3, 15, 10, tzinfo=BEIJING)
    assert captured == [("industry", cutoff), ("daily", cutoff)]
    assert result["trade_date"] == str(END)
    assert result["known_at"] == cutoff.isoformat()
    assert result["rows"] == []


@pytest.mark.parametrize("model_cutoff", [None, "2026-12-03T15:30:00+08:00"])
def test_selection_arguments_bind_visible_cutoff_from_user(
    monkeypatch: pytest.MonkeyPatch, model_cutoff: str | None,
) -> None:
    arguments = {"trade_date": "2026-12-02", "count": 2}
    if model_cutoff is not None:
        arguments["known_at"] = model_cutoff
    monkeypatch.setattr(chat_selection, "optional_arguments", lambda *args, **kwargs: arguments)
    question = "按 12 月 2 日收盘筛两只，只用截至 2026 年 12 月 3 日 14:30 当时可见的资料"

    result = chat_selection.selection_arguments(question, question, [], date(2026, 12, 9), "test")

    assert result["known_at"] == "2026-12-03T14:30:00+08:00"
    assert result["trade_date"] == "2026-12-02"
    assert result["count"] == 2


@pytest.mark.parametrize("question", [
    "复盘 12 月 3 日收盘行情并选几只股票",
    "按截至12月3日收盘的盘面挑两只股票",
    "站在行业角度，复盘12月3日收盘盘面并挑两只股票",
])
def test_selection_arguments_keep_ordinary_close_without_a_visibility_cutoff(
    monkeypatch: pytest.MonkeyPatch, question: str,
) -> None:
    monkeypatch.setattr(chat_selection, "optional_arguments",
                        lambda *args, **kwargs: {"trade_date": "2026-12-03", "known_at": "2026-12-03"})

    result = chat_selection.selection_arguments(question, question, [], date(2026, 12, 9), "test")

    assert "known_at" not in result
    assert result["trade_date"] == "2026-12-03"


@pytest.mark.parametrize(("question", "trade_day", "cutoff"), [
    ("按上周五收盘当时可见的资料，结合大盘和行业选两只", "2026-12-04", "2026-12-04T15:00:00+08:00"),
    ("按12月3日收盘情况选两只，只用截至今天14:30可见的资料", "2026-12-03", "2026-12-09T14:30:00+08:00"),
    ("按12月3日收盘情况选两只，只用截至上周五14:30可见的资料", "2026-12-03", "2026-12-04T14:30:00+08:00"),
    ("按12月3日收盘选两只，资料截至上周五", "2026-12-03", "2026-12-04"),
    ("站在昨天收盘看，结合盘面挑两只股票", "2026-12-08", "2026-12-08T15:00:00+08:00"),
    ("按2026-12-04 15:00当时可见的资料选两只", "2026-12-04", "2026-12-04T15:00:00+08:00"),
])
def test_selection_binds_relative_cutoff_and_observation_separately(
    monkeypatch: pytest.MonkeyPatch, question: str, trade_day: str, cutoff: str,
) -> None:
    """观察日和资料截止各按原话绑定，模型漏提或错填不扩大历史视野。"""
    monkeypatch.setattr(chat_selection, "optional_arguments", lambda *_args, **_kwargs: {
        "count": 2, "trade_date": trade_day, "known_at": "2026-12-09T16:00:00+08:00",
    })

    result = chat_selection.selection_arguments(question, question, [], date(2026, 12, 9), "test")

    assert result["trade_date"] == trade_day
    assert result["known_at"] == cutoff


def test_selection_requires_unresolved_historical_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧资料的截止日无法从当前问句和已提取参数绑定时，应要求补齐。"""
    question = "按那天14:30当时已经知道的资料挑两只"
    monkeypatch.setattr(chat_selection, "optional_arguments", lambda *_args, **_kwargs: {"count": 2})

    with pytest.raises(ValueError, match="截止"):
        chat_selection.selection_arguments(question, question, [], date(2026, 12, 9), "test")


def test_today_without_published_archive_uses_previous_and_shows_both_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    inputs, members = sample(65, 10)
    today = END + timedelta(days=1)
    read_days: list[date | None] = []

    def read_industry(day: date | None, cutoff: datetime) -> selection.IndustryArchive | None:
        read_days.append(day)
        return archive() if day is None else None

    class Calendar:
        def verified_days(self) -> VerifiedTradingDays:
            return VerifiedTradingDays(VERIFIED_SOURCE, (*DAYS, today))

    monkeypatch.setattr(selection, "now_beijing", lambda: STAMP + timedelta(days=1))
    monkeypatch.setattr(selection, "get_calendar", Calendar)
    monkeypatch.setattr(selection, "_read_industry", read_industry)
    monkeypatch.setattr(selection, "load_analysis_input", lambda *args, **kwargs: inputs)
    monkeypatch.setattr(selection, "_read_members", lambda *args: members)
    monkeypatch.setattr(selection, "_archive_read", lambda *args: [])

    result = selection.stock_select(trade_date=today.isoformat())

    assert read_days == [today, None]
    assert result["requested_date"] == today.isoformat()
    assert result["trade_date"] == END.isoformat()
    assert result["status"] == "ok"


def test_incomplete_sector_evidence_keeps_market_readout() -> None:
    inputs, members = sample(65, 10)
    query = selection.StockSelectionInput(industry="半导体")

    result = selection.evaluate_selection(inputs, archive(), None, {}, query)

    assert result["status"] == "partial"
    assert result["rows"] == []
    assert result["market"]["regime"] == "broad_up"
