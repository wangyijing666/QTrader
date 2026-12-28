"""上市公司事项的普通聊天取证与续问回归。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from client.services import chat_company_event as company
from client.services import chat_subtasks as chat

NOW = datetime(2026, 12, 9, 12, tzinfo=timezone(timedelta(hours=8)))
MAOTAI = {"茅台": "600519.SH", "贵州茅台": "600519.SH"}
CATL = {"宁德时代": "300750.SZ"}
BUYBACK_REF = "buyback:600519.SH:1224789661"
DIVIDEND_REF = "cash_dividend:300750.SZ:2026H1"


def test_historical_cutoff_and_first_disclosure_are_independent() -> None:
    """同时给首披日期和盘中回看时间，分别送入选择器和截止。"""
    request = company.event_request(
        "回到 2026 年 5 月 28 日 15 点，茅台 2025 年 11 月 6 日披露的那轮回购做完了吗？",
        MAOTAI, [], NOW,
    )

    assert request.arguments == {
        "symbol": "600519.SH", "event_type": "buyback",
        "selector": {"first_disclosed_on": "2025-11-06"}, "known_at": "2026-05-28T15:00:00+08:00",
    }
    assert request.stage_only


def test_changes_only_the_requested_fields_or_date() -> None:
    """改字段保留旧截止，改截止保留同一批次和原字段。"""
    first = company.event_request("截至2025年12月24日，茅台这轮回购价上限多少？", MAOTAI, [], NOW)
    binding = first.binding({"event_ref": BUYBACK_REF})
    follow = company.event_request("换成 12 月 25 日呢？", {}, [binding], NOW)

    assert follow.arguments == {
        "symbol": "600519.SH", "event_type": "buyback", "selector": {"event_ref": BUYBACK_REF},
        "known_at": "2025-12-25", "fields": ["price_cap"],
    }
    next_binding = follow.binding({"event_ref": BUYBACK_REF})
    amount = company.event_request("那实际花了多少钱？", {}, [next_binding], NOW)
    assert amount.arguments["known_at"] == "2025-12-25"
    assert amount.arguments["selector"] == {"event_ref": BUYBACK_REF}
    assert amount.arguments["fields"] == ["paid_amount", "transaction_fee_basis", "progress_through"]

    current = company.event_request("那现在花了多少？", {}, [next_binding], NOW)
    assert current.arguments["selector"] == {"event_ref": BUYBACK_REF}
    assert "known_at" not in current.arguments

    latest_round = company.event_request("最近一轮呢？", {}, [next_binding], NOW)
    assert latest_round.arguments["selector"] == {"recency": "latest_round"}
    assert "known_at" not in latest_round.arguments


def test_dividend_cutoff_and_unavailable_lookup_keep_the_period() -> None:
    """截止内无可见方案时保留用户已经明确的公司及期次。"""
    request = company.event_request(
        "按 2026 年 7 月 24 日当时的公告，宁德时代这次中期分红定了吗？",
        CATL, [], NOW,
    )
    assert request.arguments["known_at"] == "2026-07-24"
    assert request.arguments["selector"] == {"period": "2026H1"}

    response = {"status": "unavailable", "coverage": {"from": "2026-01-01", "through": "2026-07-24"},
                "gaps": ["截止前未核到该期已公开的派息方案"]}
    text = company.event_text(request, response)
    assert "2026-01-01" in text and "2026-07-24" in text
    assert "1.411" not in text

    follow = company.event_request(
        "截至 2026 年 7 月 25 日，宁德时代这次每股能分多少？哪天发？",
        CATL, [request.binding(response)], NOW,
    )
    assert follow.arguments == {
        "symbol": "300750.SZ", "event_type": "cash_dividend", "selector": {"period": "2026H1"},
        "known_at": "2026-07-25", "fields": ["dividend_per_share", "dividend_tax_basis", "payable_date"],
    }


def test_dividend_dates_and_personal_credit_are_distinct() -> None:
    """展示公告确认的日期和原文，并说明个人到账的证据缺口。"""
    start = company.event_request(
        "截至2026年7月25日，宁德时代2026年中期分红每股多少？", CATL, [], NOW,
    )
    refs = [start.binding({"event_ref": DIVIDEND_REF, "period": "2026H1"})]
    dates = company.event_request("那按2026年8月4日的公告，这次什么时候登记、什么时候发钱？", {}, refs, NOW)
    assert dates.arguments["selector"] == {"event_ref": DIVIDEND_REF, "period": "2026H1"}
    assert dates.arguments["fields"] == ["record_date", "payable_date"]

    payment = company.event_request("按2026年8月11日能看到的公告，我的宁德时代分红到了吗？", CATL, refs, NOW)
    evidence = {"url": "https://static.cninfo.com.cn/finalpage/2026-08-04/1225456175.PDF",
                "page": 3, "disclosure_date": "2026-08-04"}
    text = company.event_text(payment, {"status": "ok", "stage_label": "已公告实施安排",
                                       "facts": {"payable_date": {"value": "2026-08-10", "evidence": evidence}}})
    assert "2026-08-10" in text and "已过" in text and "券商" in text
    assert "1225456175.PDF#page=3" in text and "已到账" not in text


def test_chat_records_one_action_and_reloads_the_bound_round(monkeypatch: Any) -> None:
    """从同一个会话的结果引用重新取证，只用用户原文解析具体范围。"""
    calls: list[dict[str, Any]] = []

    async def plan(message: str, *args: Any, **kwargs: Any) -> chat.TurnPlan:
        return chat.TurnPlan(tasks=[chat.Task(kind="company_event", question=message + "（路由转述）")])

    async def action(_calls: Any, _id: int, name: str, arguments: dict[str, Any], _emit: Any) -> dict[str, Any]:
        assert name == "query_company_event_progress"
        calls.append(arguments)
        return {"symbol": "600519.SH", "event_type": "buyback", "status": "ok", "event_ref": BUYBACK_REF,
                "stage_label": "已审议待实施", "facts": {"price_cap": {
                    "value": "1887.63" if len(calls) == 1 else "1863.67", "unit": "元/股"}}}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_symbols", lambda texts: MAOTAI if any("茅台" in text for text in texts) else {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)

    async def turn(question: str) -> dict[str, Any]:
        return await chat.run_chat_tasks(question, session_id="company-event", history=[], pending=[],
                                         on_event=lambda _event: None)

    first = asyncio.run(turn("截至2025年12月24日，茅台这轮回购价上限多少？"))
    monkeypatch.setattr(chat, "_company_event_history", lambda: [row["company_event"] for row in first["references"]])
    second = asyncio.run(turn("换成12月25日呢？"))

    assert [call["known_at"] for call in calls] == ["2025-12-24", "2025-12-25"]
    assert calls[1]["selector"] == {"event_ref": BUYBACK_REF}
    assert second["outcomes"][0]["status"] == "completed"
    assert "1,863.67" in second["final_text"]


def test_explicit_monthly_activity_does_not_modify_the_cutoff() -> None:
    """单月、累计和公开资料截止各自独立。"""
    first = company.event_request(
        "截至2026年5月27日，茅台这轮回购2026年4月单月买了多少？", MAOTAI, [], NOW,
    )

    assert first.arguments["activity_month"] == "2026-04"
    assert first.arguments["known_at"] == "2026-05-27"
    assert "purchased_shares" in first.arguments["fields"]

    refs = [first.binding({"event_ref": BUYBACK_REF})]
    newer = company.event_request("截至5月28日呢？", {}, refs, NOW)
    same_month = company.event_request("那当月花了多少钱？", {}, refs, NOW)
    cumulative = company.event_request("那累计花了多少钱？", {}, refs, NOW)

    assert newer.arguments["activity_month"] == same_month.arguments["activity_month"] == "2026-04"
    assert newer.arguments["known_at"] == "2026-05-28"
    assert "activity_month" not in cumulative.arguments

    raw = {"status": "ok", "activity_month": "2026-04", "facts": {"purchased_shares": {"value": 289147, "unit": "股"}}}
    assert "2026-04 当月" in (text := company.event_text(first, raw))
    assert "当月回购股数 289,147 股" in text and "累计回购股数" not in text


def test_actual_and_future_price_use_their_own_versions() -> None:
    """保留当时有效值，以及已公开但尚未生效的条款原文。"""
    request = company.event_request("截至2026年7月10日，茅台回购价上限多少？", MAOTAI, [], NOW)
    present = {"url": "https://static.cninfo.com.cn/finalpage/2026-05-15/1225312345.PDF", "page": 1}
    future = {"url": "https://static.cninfo.com.cn/finalpage/2026-07-09/1225431234.PDF", "page": 2}
    raw = {"status": "ok", "facts": {"price_cap": {"value": "1887.63", "unit": "元/股", "evidence": present}},
           "upcoming_facts": {"price_cap": [
               {"value": "1863.67", "unit": "元/股", "effective_on": "2026-07-12", "evidence": future}]}}

    text = company.event_text(request, raw)
    assert "1,887.63" in text and "1225312345.PDF#page=1" in text
    assert "1,863.67" in text and "2026-07-12 生效" in text and "1225431234.PDF#page=2" in text

    conflicting = {"status": "partial", "conflicts": {"price_cap": [
        {"value": "1887.63", "unit": "元/股", "evidence": present},
        {"value": "1863.67", "unit": "元/股", "evidence": future}
    ]}}
    text = company.event_text(request, conflicting)
    assert "冲突" in text
    assert "1225312345.PDF#page=1" in text and "1225431234.PDF#page=2" in text


def test_coverage_rendering_does_not_show_future_archive_windows() -> None:
    """目录早已被后续查询扩展时，答复只列当次历史范围。"""
    request = company.event_request("截至2026年7月24日，宁德时代中期分红定了吗？", CATL, [], NOW)
    raw = {"status": "unavailable", "coverage": [
        {"from": "2026-01-01", "to": "2026-08-11", "through": "2026-07-24T23:59:59+08:00"},
        {"from": "2026-08-01", "to": "2026-08-11", "through": "2026-08-11T15:00:00+08:00"},
    ]}

    text = company.event_text(request, raw)

    assert "2026-01-01 至 2026-07-24" in text
    assert "2026-08-01" not in text and "2026-08-11" not in text


def test_ambiguous_round_accepts_the_disclosed_date_from_its_card(monkeypatch: Any) -> None:
    """只从实际候选消歧，并带原截止、字段和本地范围再次查询。"""
    calls: list[dict[str, Any]] = []

    async def plan(message: str, *args: Any, **kwargs: Any) -> chat.TurnPlan:
        assert not calls
        return chat.TurnPlan(tasks=[chat.Task(kind="company_event", question=message)])

    async def action(_calls: Any, _id: int, name: str, arguments: dict[str, Any], _emit: Any) -> dict[str, Any]:
        calls.append(arguments)
        if len(calls) == 1:
            return {"status": "ambiguous", "candidates": [
                {"event_ref": "600519.SH:buyback:2025-05-01", "first_disclosed_date": "2025-05-01", "title": "前一轮"},
                {"event_ref": BUYBACK_REF, "first_disclosed_date": "2025-11-06", "title": "拟回购股份方案"},
            ]}
        return {"status": "ok", "event_ref": BUYBACK_REF, "stage_label": "已审议待实施",
                "facts": {"price_cap": {"value": "1887.63", "unit": "元/股"}}}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_symbols", lambda texts: MAOTAI if any("茅台" in text for text in texts) else {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)

    async def turn(question: str, pending: list[dict[str, Any]], clarification: str | None = None) -> dict[str, Any]:
        return await chat.run_chat_tasks(question, session_id="company-event", history=[], pending=pending,
                                         clarification_id=clarification, on_event=lambda _event: None)

    first = asyncio.run(turn("只用本地公告，截至2025年12月24日茅台回购价上限是多少？", []))
    cards = chat.clarification_cards(first["pending"])
    assert len(cards[0]["options"]) == 2
    assert "2025-11-06" in cards[0]["options"][1]["label"]
    resolved = asyncio.run(turn("2025年11月6日", first["pending"], cards[0]["id"]))

    assert len(calls) == 2
    assert calls[1]["selector"] == {"event_ref": BUYBACK_REF, "first_disclosed_on": "2025-11-06"}
    assert calls[1]["known_at"] == "2025-12-24"
    assert calls[1]["fields"] == ["price_cap"] and calls[1]["local_only"]
    assert resolved["outcomes"][0]["status"] == "completed"
    assert "1,887.63" in resolved["final_text"]
