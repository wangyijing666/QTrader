"""分部经营查询的期次、可见性和一次读取契约。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from client.services import operating_indicators as operating
from client.services.market_read_budget import MarketReadError


def request(symbol: str = "300750.SZ", **fields: Any) -> dict[str, Any]:
    return {"symbol": symbol, "dimension": "product", "items": ["储能"],
            "metrics": ["revenue"], **fields}


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []
    catalogue = {
        "300750.SZ": [("2026-06-30", "2026-07-25"), ("2025-12-31", "2026-03-10")],
        "300014.SZ": [("2025-12-31", "2026-04-17")],
    }

    class Sources:
        def list_filings(self, symbol: str, cutoff: datetime, *, local_only: bool, historical: bool) -> list[dict[str, Any]]:
            calls.append(("catalogue", symbol, local_only, historical))
            return [{"symbol": symbol, "report_period": period, "date": published, "url": f"{symbol}/{period}"}
                    for period, published in catalogue[symbol] if published <= cutoff.date().isoformat()]

        def load_report(self, filing: dict[str, Any], cutoff: datetime, *, local_only: bool,
                        historical: bool, dimensions: set[str], prior_dimensions: set[str] | None = None) -> dict[str, Any]:
            calls.append(("report", filing["symbol"], filing["report_period"], frozenset(dimensions), local_only, historical))
            if filing["symbol"] == "300014.SZ":
                error = MarketReadError("source_unavailable")
                error.attempts = [{"source": "official_report", "status": "unavailable"}]
                raise error
            return {"document_hash": "report"}

    now = datetime.fromisoformat("2026-12-08T12:00:00+08:00")
    monkeypatch.setattr(operating, "now_beijing", lambda: now)
    monkeypatch.setattr(operating, "OperatingSources", Sources)
    monkeypatch.setattr(operating, "select_filings", lambda entries, cutoff: {f["report_period"]: f for f in entries})
    monkeypatch.setattr(operating, "build_result", lambda g, i, f, r: {
        "request_index": i, "symbol": g.symbol, "report_period": f["report_period"], "status": "ok", "rows": [],
    })
    monkeypatch.setattr(operating, "compare_results", lambda left, right, pair: {"requests": pair, "status": "insufficient"})
    return calls


def test_common_period_and_one_read_per_report(sources: list[tuple[Any, ...]]) -> None:
    result = operating.fin_base_oper_indicator_query([
        request(), request("300014.SZ"), request(dimension="industry", items=["采选冶炼"], report_period="2025-12-31"),
    ], [[0, 1]])

    assert [group["report_period"] for group in result["results"]] == ["2025-12-31"] * 3
    assert result["status"] == "partial"
    assert result["results"][1]["attempts"][0]["source"] == "official_report"
    assert result["comparisons"][0]["status"] == "insufficient"
    assert [c for c in sources if c[0] == "report" and c[1] == "300750.SZ"] == [
        ("report", "300750.SZ", "2025-12-31", frozenset({"product", "industry"}), False, False),
    ]
    assert len([c for c in sources if c[0] == "catalogue"]) == 2


def test_latest_independently_and_historical_local(sources: list[tuple[Any, ...]]) -> None:
    result = operating.fin_base_oper_indicator_query([
        request(known_at="2026-12-07"), request("300014.SZ"),
    ], [[0, 1]], local_only_groups=[0], historical_local_groups=[0], latest_independently=True)

    assert [g["report_period"] for g in result["results"]] == ["2026-06-30", "2025-12-31"]
    assert ("catalogue", "300750.SZ", True, True) in sources
    assert ("report", "300750.SZ", "2026-06-30", frozenset({"product"}), True, True) in sources


def test_future_end_of_day_and_no_older_period_substitution(sources: list[tuple[Any, ...]]) -> None:
    result = operating.fin_base_oper_indicator_query([
        request(known_at="2026-03-07", report_period="2025-12-31"),
        request(known_at="2026-12-08T12:01:00+08:00"),
        request(known_at="2026-12-08"),
        request(report_period="2025-09-30"),
        request(report_period="2025-06-30", report_type="annual"),
    ])

    groups = result["results"]
    assert [g["status"] for g in groups] == ["unavailable", "invalid_request", "ok", "unsupported", "invalid_request"]
    assert groups[0]["report_period"] == "2025-12-31"
    assert groups[0]["reason_code"] == "operating_report_not_visible"
    assert groups[2]["known_at"] == "2026-12-08T12:00:00+08:00"
    assert all(c[2] != "2025-12-31" for c in sources if c[0] == "report")


def test_comparison_requires_one_item_each_before_source_reads(sources: list[tuple[Any, ...]]) -> None:
    result = operating.fin_base_oper_indicator_query([
        request(items=["动力", "储能"]), request("300014.SZ"),
    ], [[0, 1]])

    assert result["status"] == "invalid_request"
    assert sources == []


def test_chat_repairs_missing_comparison_item_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import chat_operating_indicators as chat

    stages: list[str] = []

    def fill(payload: str, session_id: str, tool: str, instruction: str, stage: str, *, required: bool) -> dict[str, Any]:
        stages.append(stage)
        return {"requests": [request(items=None if len(stages) == 1 else ["储能"]), request("300014.SZ")],
                "comparisons": [[0, 1]]}

    monkeypatch.setattr(chat, "optional_arguments", fill)
    question = "比较宁德时代和亿纬锂能2025年各自储能营收"
    args, labels, unresolved = chat.operating_arguments(
        question, question, [], {"宁德时代": "300750.SZ", "亿纬锂能": "300014.SZ"}, date(2026, 12, 8), "test",
    )

    assert stages == ["operating_indicator_arguments", "operating_indicator_arguments_repair"]
    assert args["comparisons"] == [[0, 1]]
    assert [g["items"] for g in args["requests"]] == [["储能"], ["储能"]]
    assert not unresolved and set(labels) == {"300750.SZ", "300014.SZ"}


def test_chat_keeps_named_drivers_for_remaining_revenue(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import chat_operating_indicators as chat

    stages: list[str] = []

    def fill(payload: str, session_id: str, tool: str, instruction: str, stage: str, *, required: bool) -> dict[str, Any]:
        stages.append(stage)
        return {"requests": [request(metrics=["revenue_change_amount"], include_total=True,
                                     items=None if len(stages) == 1 else ["动力电池", "储能"])]}

    monkeypatch.setattr(chat, "optional_arguments", fill)
    question = "宁德时代动力电池和储能各增加多少收入？按完整产品分项核对总营收变化和其他业务抵消。"
    args, _, unresolved = chat.operating_arguments(question, question, [], {"宁德时代": "300750.SZ"}, date(2026, 12, 8), "test")

    assert stages == ["operating_indicator_arguments", "operating_indicator_arguments_repair"]
    assert args["requests"][0]["items"] == ["动力电池", "储能"]
    assert args["requests"][0]["include_total"] and not unresolved
