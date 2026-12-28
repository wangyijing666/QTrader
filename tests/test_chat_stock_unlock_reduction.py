"""锁定普通聊天的历史范围、解禁追问和减持批次续接。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from client.services import chat_stock_unlock_reduction as unlock
from client.services import chat_subtasks as chat
from client.services.market_quote_time import BEIJING

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=BEIJING)
HANWU = {"寒武纪": "688256.SH"}
ZHONGFU = {"中复神鹰": "688295.SH"}
H_REF = "688256.SH:unlock:sample"
Z_REF = "688295.SH:reduction:sample"
Y_REF = "688295.SH:reduction:other"


def _binding(request: unlock.ChatStockUnlockReduction, topic: str, ref: str,
             holder: str = "") -> list[dict[str, Any]]:
    """使用已核实的结构保存本轮查询范围。"""
    return [request.binding({"results": [{"topic": topic, "event_ref": ref, "holder": holder}]})]


def test_unlock_window_and_holder_followups() -> None:
    """保留上市流通周和公开截止，只细分股东或改所问口径。"""
    request = unlock.unlock_request("按 2026 年 4 月 10 日当时能看到的资料，寒武纪下周有解禁吗？有多少？",
                                    HANWU, [], NOW)
    assert request.arguments["known_at"] == "2026-04-10"
    assert request.arguments["window"] == {"axis": "listing_date", "start": "2026-04-13", "end": "2026-04-19"}
    assert request.arguments["fields"] == ["listing_date", "unlock_shares"]
    history = _binding(request, "unlock", H_REF)
    float_request = unlock.unlock_request("那占流通盘多少？", {}, history, NOW)
    assert float_request.arguments["fields"] == ["float_share_ratio"]
    assert float_request.arguments["selector"] == {"event_ref": H_REF}
    holder = unlock.unlock_request("广发这次有多少股能流通？还有多少股限售？", {}, history, NOW)
    assert holder.arguments["fields"] == ["holders"]
    assert holder.arguments["selector"] == {"event_ref": H_REF, "holder": "广发"}
    others = unlock.unlock_request("那其他几家呢？", {}, _binding(holder, "unlock", H_REF), NOW)
    assert others.arguments["fields"] == ["holders"]
    assert others.arguments["selector"] == {"event_ref": H_REF}
    assert others.arguments["known_at"] == "2026-04-10"


@pytest.mark.parametrize(("message", "cutoff"), [
    ("回到 4 月 8 日", "2026-04-08"),
    ("4 月 9 日下午 3 点呢？", "2026-04-09T15:00:00+08:00"),
    ("4 月 9 日全天呢？", "2026-04-09"),
])
def test_cutoff_only_preserves_the_batch_and_requested_fields(message: str, cutoff: str) -> None:
    """单改截止沿用批次及字段，盘中和日终传不同参数。"""
    initial = unlock.unlock_request("按 2026 年 4 月 10 日，寒武纪下周解禁多少？", HANWU, [], NOW)
    repeated = unlock.unlock_request(message, {}, _binding(initial, "unlock", H_REF), NOW)
    assert repeated.arguments["known_at"] == cutoff
    assert repeated.arguments["selector"] == {"event_ref": H_REF}
    assert repeated.arguments["window"] == initial.arguments["window"]
    assert repeated.arguments["fields"] == initial.arguments["fields"]


def test_same_day_and_float_basis_followups() -> None:
    """同日改全天沿用日期，只改流通盘基准不改变公告截止。"""
    initial = unlock.unlock_request("按2026年4月10日下午3点，寒武纪这批解禁占流通盘多少？", HANWU, [], NOW)
    history = _binding(initial, "unlock", H_REF)
    day = unlock.unlock_request("那按那天全天呢？", {}, history, NOW)
    assert day.arguments["known_at"] == "2026-04-10"
    assert day.arguments["fields"] == ["float_share_ratio"]
    for word, basis in (("当时", "known_at"), ("现在", "current")):
        query = unlock.unlock_request(f"那按{word}的流通盘算呢？", {}, history, NOW)
        assert query.arguments["known_at"] == "2026-04-10T15:00:00+08:00"
        assert query.arguments["selector"] == {"event_ref": H_REF, "float_basis": basis}
        assert query.arguments["fields"] == ["float_share_ratio"]


def test_reduction_changes_trade_slice_and_switches_holder() -> None:
    """成交区间和公开截止分别传递，换股东排除旧批次和旧字段。"""
    initial = unlock.unlock_request("按 2026 年 8 月 16 日，中复神鹰今年说的那轮减持，帮我看看",
                                    ZHONGFU, [], NOW)
    history = _binding(initial, "reduction", Z_REF, "中建材联合投资有限公司")
    amount = unlock.unlock_request("只告诉我那轮实际卖了多少钱", {}, history, NOW)
    assert amount.arguments["fields"] == ["actual_amount"]
    assert not amount.arguments.get("local_only")
    assert amount.arguments["selector"] == {"event_ref": Z_REF}
    switched = unlock.unlock_request("那改看海南鹰游那轮呢？", {}, _binding(amount, "reduction", Z_REF), NOW)
    assert switched.arguments["selector"] == {"holder": "海南鹰游"}
    assert switched.arguments["known_at"] == "2026-08-16"
    assert switched.arguments["window"] == {
        "axis": "disclosed_on", "start": "2026-01-01", "end": "2026-12-31",
    }
    assert not switched.arguments.get("fields")
    trade = unlock.unlock_request("那 5 月 8 日到 6 月 3 日这段实际卖了多少？", {}, history, NOW)
    assert trade.arguments["known_at"] == "2026-08-16"
    assert trade.arguments["window"] == {"axis": "trade_period", "start": "2026-05-08", "end": "2026-06-03"}
    assert trade.arguments["selector"] == {"event_ref": Z_REF}
    assert trade.arguments["fields"] == ["actual_shares"]
    single_day = unlock.unlock_request("那 3 月 26 日当天卖了多少？", {}, history, NOW)
    assert single_day.arguments["known_at"] == "2026-08-16"
    assert single_day.arguments["window"] == {"axis": "trade_period", "start": "2026-03-26", "end": "2026-03-26"}


def test_listing_vs_actual_amount_field_and_notices_without_document() -> None:
    """区分实可流通股数，目录缺正文只交付标题及公开日期。"""
    request = unlock.unlock_request("寒武纪这批解禁实际能流通多少股？", HANWU, [], NOW)
    assert request.arguments["fields"] == ["listed_shares"]
    answer = unlock.unlock_text(request, {"status": "unavailable", "results": [], "notices": [{
        "title": "向特定对象发行限售股上市流通公告",
        "disclosure_date": "2026-04-09", "url": "https://static.cninfo.com.cn/finalpage/sample.PDF",
    }]})
    assert "2026-04-09" in answer and "限售股上市流通公告" in answer
    assert "待核正文" in answer and "确认这项事实" in answer


def test_render_actual_cutoff_and_unconfirmed_edition() -> None:
    """实际有效截止和待核版本阶段由正式回执提供。"""
    request = unlock.unlock_request("按2026年12月10日，寒武纪解禁多少？", HANWU, [], NOW)
    answer = unlock.unlock_text(request, {
        "status": "partial", "known_at": "2026-12-09T10:00:00+08:00", "results": [
            {"topic": "unlock", "stage": "pending_evidence", "facts": {}},
        ],
    })
    assert "2026-12-09 10:00:00" in answer and "2026-12-10" not in answer
    assert "正式版本待核对" in answer


def test_two_topics_and_explicit_archive_scope() -> None:
    """一次查两个主题，历史公开时间和去年上市流通区间各自明确。"""
    request = unlock.unlock_request(
        "只用本地公告，按 2026 年 6 月 10 日全天，中复神鹰去年解禁的是哪批？这次大股东卖的跟它有关吗？",
        ZHONGFU, [], NOW, local_only=True,
    )
    assert request.arguments == {
        "symbol": "688295.SH", "topics": ["unlock", "reduction"], "known_at": "2026-06-10",
        "window": {"axis": "listing_date", "start": "2025-01-01", "end": "2025-12-31"},
        "selector": {"holder": "控股股东"}, "local_only": True,
    }
    later = unlock.unlock_request("现在可以联网查了", {}, [request.binding({})], NOW)
    assert "known_at" not in later.arguments and "local_only" not in later.arguments


def test_render_unavailable_float_and_verified_official_pages() -> None:
    """只问流通盘时用总股本比例说明口径，并保留来源链接和待确认项。"""
    request = unlock.unlock_request("按 2026 年 4 月 10 日，寒武纪这批解禁占流通盘多少？",
                                    HANWU, [], NOW)
    sse = "https://star.sse.com.cn/disclosure/stock.pdf"
    answer = unlock.unlock_text(request, {"status": "partial", "results": [{
        "topic": "unlock", "first_disclosed_on": "2026-04-09", "stage_label": "已披露上市安排",
        "facts": {"total_share_ratio": {"value": "0.79", "unit": "%",
                 "evidence": [{"url": sse, "page": 1}]}},
        "gaps": [{"field": "float_share_ratio", "message": "基准日 2026-04-15 尚未到达。"}],
    }]})
    assert "占总股本" in answer and "0.79%" in answer
    assert "2026-04-15" in answer and f"{sse}#page=1" in answer


def test_chat_ambiguity_and_resume_only_use_returned_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """歧义只显示工具候选，无法匹配的选择不触发读取，确认后精确查询一次。"""
    calls: list[dict[str, Any]] = []
    candidates = [
        {"topic": "reduction", "event_ref": Z_REF, "holder": "中建材联合投资有限公司",
         "first_disclosed_on": "2026-02-09", "announcement_number": "2026-006", "title": "减持计划"},
        {"topic": "reduction", "event_ref": Y_REF, "holder": "连云港鹰游科技有限公司",
         "first_disclosed_on": "2026-08-15", "announcement_number": "2026-039", "title": "减持计划"},
    ]

    async def plan(message: str, *args: Any, **kwargs: Any) -> chat.TurnPlan:
        return chat.TurnPlan(tasks=[chat.Task(kind="stock_unlock_reduction", question=message + "（路由转述）")])

    async def action(_calls: Any, _id: int, name: str, arguments: dict[str, Any], _emit: Any) -> dict[str, Any]:
        assert name == unlock.TOOL
        calls.append(arguments)
        if len(calls) == 1:
            return {"status": "ambiguous", "candidates": candidates, "results": []}
        return {"status": "ok", "results": [{"topic": "reduction", "event_ref": Z_REF,
                "stage_label": "届满，已披露结果",
                "facts": {"actual_amount": {"value": "781988419.97", "unit": "元"}}}]}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_symbols", lambda texts: ZHONGFU if any("中复神鹰" in text for text in texts) else {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)

    def turn(question: str, pending: list[dict[str, Any]], clarification: str | None = None) -> dict[str, Any]:
        return asyncio.run(chat.run_chat_tasks(question, session_id="spec133", history=[], pending=pending,
                                               clarification_id=clarification, on_event=lambda _event: None))

    first = turn("按2026年8月16日，只告诉我中复神鹰今年那轮减持实际卖了多少钱？", [])
    card = chat.clarification_cards(first["pending"])[0]
    assert len(calls) == 1 and len(card["options"]) == 2
    assert not first["references"] and "781,988,419.97" not in first["final_text"]
    assert "2026-006" in card["options"][0]["label"] and "2026-039" in card["options"][1]["label"]
    rejected = turn("不存在的批次", first["pending"], card["id"])
    assert rejected["error"] and len(calls) == 1
    resolved = turn(card["options"][0]["command"], first["pending"], card["id"])
    assert len(calls) == 2 and calls[1]["selector"] == {"event_ref": Z_REF}
    assert calls[1]["known_at"] == "2026-08-16" and calls[1]["fields"] == ["actual_amount"]
    assert not calls[1].get("local_only")
    assert resolved["outcomes"][0]["status"] == "completed"
    assert resolved["references"][0]["stock_unlock_reduction"]["selector"] == {"event_ref": Z_REF}
    assert "781,988,419.97" in resolved["final_text"]
