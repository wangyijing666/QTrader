"""验证普通聊天的选场、历史截止、字段绑定和答复证据。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from client.services import chat_company_ir as ir
from client.services import chat_subtasks as chat
from client.services.market_quote_time import BEIJING

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=BEIJING)
ISSUER = {"中际旭创": "300308.SZ"}
OTHER = {"澜起科技": "688008.SH"}
URL = "https://static.cninfo.com.cn/finalpage/sample.PDF"
OCT = {
    "activity_id": "2026-009", "date": "2026-10-29", "event_type": "call",
    "title": "中际旭创投资者关系活动记录表", "start_time": "20:00", "end_time": "21:00",
    "evidence": {"url": URL, "disclosure_date": "2026-10-29",
                 "published_at": "2026-10-29T23:00:33+08:00", "precision": "second"},
}


def test_activity_window_and_hosts_participants_followup() -> None:
    """日期窗口和公开截止独立，第二问选用户指明的那一场。"""
    first = ir.ir_request("按 11 月 4 日能看到的资料，中际旭创从 10 月 27 日起开过哪些电话会？",
                          ISSUER, [], NOW)
    assert first.arguments["view"] == "list"
    assert first.arguments["known_at"] == "2026-11-04"
    assert first.arguments["event_types"] == ["call"]
    assert first.arguments["window"] == {
        "axis": "activity_date", "start": "2026-10-27", "end": "2026-11-04",
    }
    second = ir.ir_request("10 月 29 日那场谁来的？摩根也来了吗？公司谁接待？", {},
                           [first.binding({"rows": [OCT, {**OCT, "activity_id": "2026-010"}]})], NOW,
                           institution_hint="摩根")
    assert second.arguments["known_at"] == "2026-11-04"
    assert second.arguments["activity_refs"] == [{"on": "2026-10-29"}]
    assert set(second.arguments["fields"]) == {"hosts", "participants"}
    assert second.arguments["institution"] == "摩根"


def test_cutoff_before_after_same_second_without_future_context() -> None:
    """目录没有可见活动时仍可用用户给出的日期、会型和时钟推进。"""
    first = ir.ir_request("10 月 29 日晚上九点过五分，当时能看到中际旭创电话会的问答吗？", ISSUER, [], NOW)
    assert first.arguments["known_at"] == "2026-10-29T21:05:00+08:00"
    assert first.arguments["activity_refs"] == [{"on": "2026-10-29", "event_type": "call"}]
    history = [first.binding({"status": "unavailable", "rows": []})]
    assert "2026-009" not in str(history)
    second = ir.ir_request("那到 23:00:32 呢？", {}, history, NOW)
    assert second.arguments["known_at"] == "2026-10-29T23:00:32+08:00"
    assert second.arguments["activity_refs"] == first.arguments["activity_refs"]
    assert second.arguments["fields"] == ["qas"]
    at_publication = ir.ir_request("那到 23:00:33 呢？", {}, [second.binding({})], NOW)
    assert at_publication.arguments["known_at"] == "2026-10-29T23:00:33+08:00"
    history_after = [at_publication.binding({"rows": [OCT]})]
    before = ir.ir_request("改回 23:00:32 当时", {}, history_after, NOW)
    assert before.arguments["known_at"] == "2026-10-29T23:00:32+08:00"
    answer = ir.ir_text(before, {"status": "unavailable", "known_at": before.arguments["known_at"]})
    assert "23:00:32" in answer
    assert "21:00" not in answer and URL not in answer and "2026-009" not in answer


def test_notification_then_anonymous_participants_and_question() -> None:
    """只改同日时钟和字段后仍定位一场，随后换成主题问答。"""
    first = ir.ir_request("回到 5 月 15 日下午四点半，中际旭创网上接待日都说了什么？", ISSUER, [], NOW)
    assert first.arguments["known_at"] == "2026-05-15T16:30:00+08:00"
    assert first.arguments["activity_refs"] == [{"on": "2026-05-15", "event_type": "online_reception"}]
    evening = ir.ir_request("晚七点半呢？哪些机构来了？", {}, [first.binding({})], NOW)
    assert evening.arguments["known_at"] == "2026-05-15T19:30:00+08:00"
    assert evening.arguments["fields"] == ["participants"]
    focus = ir.ir_request("那场泰国工厂怎么说？年化 2800 多万只，公司有确认吗？",
                          {}, [evening.binding({})], NOW)
    assert focus.arguments["known_at"] == evening.arguments["known_at"]
    assert focus.arguments["activity_refs"] == evening.arguments["activity_refs"]
    assert focus.arguments["topic"] == "泰国工厂 2800 多万"
    assert "qas" in focus.arguments["fields"] and "participants" not in focus.arguments["fields"]


def test_auto_selected_recent_scene_does_not_lock_until_asked() -> None:
    """最近场次换截止时重选。随后点名旧场时保留原截止，清除旧主题。"""
    initial = ir.ir_request("截至 11 月 3 日晚上十点半，中际旭创最近一次怎么说 1.6T？", ISSUER, [], NOW)
    assert initial.arguments["known_at"] == "2026-11-03T22:30:00+08:00"
    assert initial.arguments["topic"] == "1.6T"
    history = [initial.binding({"rows": [OCT]})]
    assert not history[0].get("activity_refs")
    after = ir.ir_request("那按 11 月 3 日全天，最近一次有说到具体客户的订单吗？", {}, history, NOW)
    assert after.arguments["known_at"] == "2026-11-03"
    assert after.arguments["recency"] == "latest"
    assert after.arguments["topic"] == "客户订单"
    assert not after.arguments.get("activity_refs")
    switched = ir.ir_request("换回 10 月 29 日那场，有说 1.6T 收入占比吗？", {}, [after.binding({})], NOW)
    assert switched.arguments["known_at"] == "2026-11-03"
    assert switched.arguments["activity_refs"] == [{"on": "2026-10-29"}]
    assert switched.arguments["topic"] == "1.6T 收入占比"
    assert not switched.arguments.get("recency")


def test_comparison_keeps_scope_for_each_side_and_explicit_cutoff() -> None:
    """查两个活动时日期不会混淆。月份精度和活动类型各归对应侧。"""
    query = ir.ir_request("截至 10 月 29 日全天，中际旭创 5 月接待日和 10 月 29 日那次放一起看，1.6T 出货有什么进展？",
                          ISSUER, [], NOW)
    assert query.arguments["known_at"] == "2026-10-29"
    assert query.arguments["view"] == "compare"
    assert query.arguments["activity_refs"] == [
        {"month": "2026-05", "event_type": "online_reception"}, {"on": "2026-10-29"},
    ]
    assert "event_types" not in query.arguments
    relative = ir.ir_request(
        "截至 8 月 23 日全天，中际旭创 7 月 12 日和 8 月 23 日两次都聊了 3.2T，量产时间提前了吗？",
        ISSUER, [], NOW,
    )
    assert relative.arguments["view"] == "compare" and relative.arguments["topic"] == "3.2T 量产"


def test_only_published_activity_ref_can_be_reused_as_this_meeting() -> None:
    """自动列出的场次需用户指认后才锁场，切换证券清除旧会话事实。"""
    first = ir.ir_request("中际旭创最近一次说了什么？只用本地资料。", ISSUER, [], NOW, local_only=True)
    next_ = ir.ir_request("就那场，给我原文。", {}, [first.binding({"rows": [OCT]})], NOW)
    assert next_.arguments["activity_refs"] == [{"activity_id": "2026-009", "on": "2026-10-29"}]
    assert next_.arguments["local_only"] is True
    other = ir.ir_request("换澜起科技最近的调研有哪些？可以联网查。", OTHER, [next_.binding({})], NOW)
    assert other.arguments["symbol"] == "688008.SH"
    assert "activity_refs" not in other.arguments and "local_only" not in other.arguments


def test_previous_activity_and_relative_close_use_the_identified_scene() -> None:
    """沿当前正式场次向前查上次，续问开收盘时用对应的实际活动日。"""
    initial = ir.ir_request("按 11 月 4 日，中际旭创 10 月 29 日那场谁参加了？", ISSUER, [], NOW)
    history = [initial.binding({"rows": [OCT]})]
    relative = ir.ir_request("那场当天收盘时能看到什么？", {}, history, NOW)
    assert relative.arguments["known_at"] == "2026-10-29T15:00:00+08:00"
    assert relative.arguments["activity_refs"] == [{"activity_id": "2026-009", "on": "2026-10-29"}]
    earlier = ir.ir_request("那上次谁参加？", {}, history, NOW)
    assert earlier.arguments["recency"] == "previous"
    assert earlier.arguments["activity_refs"] == relative.arguments["activity_refs"]
    refs = earlier.binding({"rows": [{**OCT, "activity_id": "2026-008", "date": "2026-08-23"}]})
    assert refs["activity_refs"] == [{"activity_id": "2026-008", "on": "2026-08-23"}]
    assert "recency" not in refs


def test_render_quote_roles_and_physical_pages() -> None:
    """问题里的数字、公司答复和物理 PDF 页一一关联。"""
    req = ir.ir_request("中际旭创 10 月 29 日电话会问了什么？", ISSUER, [], NOW)
    row = {**OCT, "qas": [{
        "number": "1", "question": {"text": "2800 多万只对吗？", "pages": [1]},
        "answer": {"text": "产能会陆续释放。", "pages": [2, 3]},
    }]}
    answer = ir.ir_text(req, {"status": "ok", "rows": [row]})
    assert "投资者提问" in answer and "2800 多万只" in answer
    assert "公司答复" in answer and "第 2–3 页" in answer
    assert f"{URL}#page=2" in answer and f"{URL}#page=1" in answer


def test_render_comparison_uses_each_sides_selected_passages_in_order() -> None:
    """对比中的开场说明和问答各自引用原页，排除未入选的宽泛问答。"""
    req = ir.ir_request("中际旭创 5 月接待日和 10 月 29 日那次放一起看，1.6T 出货有什么进展？", ISSUER, [], NOW)
    later = {**OCT, "hosts": [{"name": "王某", "pages": [2]}], "qas": [
        {"number": "10", "answer": {"text": "未入选的其他话题。", "pages": [4]}},
    ]}
    may_url = URL.replace("sample", "may")
    earlier = {**OCT, "date": "2026-05-15", "activity_id": "2026-005", "evidence": {"url": may_url}}
    comparison = {
        "status": "actual_progress", "summary": "两次出货表述的核对结果。",
        "earlier": [{"number": "3", "answer": {"text": "早先已批量出货。", "pages": [2]}}],
        "later": [
            {"text": "三季度出货规模扩大，相关产品收入增势加快。", "pages": [3]},
            {"number": "2", "answer": {"text": "随后答复补充经营情况。", "pages": [4]}},
        ],
    }
    result = {"status": "ok", "rows": [earlier, later], "comparison": comparison}
    answer = ir.ir_text(req, result)
    assert f"{may_url}#page=2" in answer and f"{URL}#page=3" in answer and f"{URL}#page=4" in answer
    assert answer.index("早先已批量出货") < answer.index("三季度出货规模扩大") < answer.index("随后答复")
    assert "公司开场说明" in answer and "未入选的其他话题" not in answer
    hosts = ir.ChatCompanyIr({**req.arguments, "fields": ["hosts"]}, req.label)
    host_answer = ir.ir_text(hosts, result)
    assert "王某" in host_answer and "三季度出货规模扩大" not in host_answer


def test_chat_only_accepts_actual_choices_and_records_one_action_per_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """歧义卡候选来自工具，点选按相同日期范围恢复。"""
    calls: list[dict[str, Any]] = []
    choices = [OCT, {**OCT, "date": "2026-11-03", "activity_id": "2026-010"}]

    async def plan(message: str, *args: Any, **kwargs: Any) -> chat.TurnPlan:
        return chat.TurnPlan(tasks=[chat.Task(kind="company_ir", question="路由转述" + message)])

    async def action(_calls: Any, _id: int, name: str, args: dict[str, Any], _emit: Any) -> dict[str, Any]:
        assert name == ir.TOOL
        calls.append(args)
        return {"status": "ambiguous", "options": choices} if len(calls) == 1 else {"status": "ok", "rows": [OCT]}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_symbols", lambda texts: ISSUER if any("中际旭创" in x for x in texts) else {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)

    def turn(question: str, pending: list[dict[str, Any]], clarification: str | None = None) -> dict[str, Any]:
        return asyncio.run(chat.run_chat_tasks(question, session_id="spec134", history=[], pending=pending,
                                               clarification_id=clarification, on_event=lambda _event: None))

    first = turn("按 11 月 4 日，中际旭创那场电话会说了什么？", [])
    card = chat.clarification_cards(first["pending"])[0]
    assert [option["command"] for option in card["options"]] == ["2026-009", "2026-010"]
    assert len(calls) == 1 and not first["references"]
    assert turn("没有这个场次", first["pending"], card["id"])["error"]
    assert len(calls) == 1
    picked = turn("2026-009", first["pending"], card["id"])
    assert len(calls) == 2 and calls[-1]["activity_refs"] == [{"activity_id": "2026-009", "on": "2026-10-29"}]
    assert calls[-1]["known_at"] == "2026-11-04"
    assert picked["outcomes"][0]["status"] == "completed"
    assert "2026-009" in picked["final_text"] and "23:00:33" in picked["final_text"]
    assert "23:00:33" not in picked["routing_text"]
    assert picked["references"][0]["company_ir"]["activity_refs"] == calls[-1]["activity_refs"]
