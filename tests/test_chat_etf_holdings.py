"""ETF 对比普通聊天的请求绑定、点选和时点续问回归。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from client.services import chat_etf_holdings as etf
from client.services import chat_subtasks as chat
from client.services.market_quote_time import BEIJING

NOW = datetime(2026, 12, 9, 12, tzinfo=BEIJING)
HUA, YI, PENG = "588000.SH", "588080.SH", "588410.SH"


def _candidates(query: str, *, source_scope: str = "auto", known_at: datetime | None = None) -> list[dict[str, Any]]:
    """返回测试中独立于域层的产品消歧结果。"""
    products = [
        {"symbol": HUA, "name": "华夏科创50ETF", "manager": "华夏基金管理有限公司"},
        {"symbol": YI, "name": "易方达科创50ETF", "manager": "易方达基金管理有限公司"},
        {"symbol": PENG, "name": "鹏华科创创业人工智能ETF", "manager": "鹏华基金管理有限公司"},
    ]
    return [item for item in products if item["manager"][:2] in query] or products[:2]


def test_routes_only_requested_fields_and_preserves_user_pair_order(monkeypatch: Any) -> None:
    """单看持仓与同指数全量差别保留不同字段计划。"""
    monkeypatch.setattr(etf, "find_etf_products", _candidates)

    single = etf.etf_request("按 2026 年 10 月 28 日能看到的资料，华夏那只科创 50 里面都买了什么？", [], NOW)
    comparison = etf.etf_request("按 2026 年 10 月 28 日全天，易方达和华夏两只科创 50 有啥区别？", [], NOW)
    only_fee = etf.etf_request("只给 588000 的管理费和托管费。", [], NOW)
    industries = etf.etf_request("看看 588000 的行业配置。", [], NOW)

    assert single.arguments["symbols"] == [HUA]
    assert single.arguments["fields"] == ["holdings"]
    assert single.arguments["known_at"] == "2026-10-28"
    assert comparison.arguments["symbols"] == [YI, HUA]
    assert set(comparison.arguments["fields"]) == {"product", "holdings", "scale", "fees", "overlap"}
    assert only_fee.arguments["fields"] == ["fees"]
    assert industries.arguments["fields"] == ["industries"]


def test_amounts_pin_the_reports_while_a_cutoff_change_reselects(monkeypatch: Any) -> None:
    """金额续问冻结已核期末，历史重查清除旧版和金额。"""
    monkeypatch.setattr(etf, "find_etf_products", _candidates)
    initial = etf.etf_request(
        "按 2026 年 10 月 28 日看，已经买了华夏科创 50，再买鹏华双创 AI 会不会重复？", [], NOW,
    )
    first = initial.binding({
        "status": "ok", "comparison": {"report_end": "2026-09-30"},
        "results": [
            {"symbol": HUA, "report_end": "2026-09-30", "report_ref": "a-q3"},
            {"symbol": PENG, "report_end": "2026-09-30", "report_ref": "c-q3"},
        ],
    })

    amount = etf.etf_request("那两只各买一万呢？", [first], NOW)
    historical = etf.etf_request("回到 2026 年 10 月 25 日，当时这两只怎么比？", [first, amount.binding({})], NOW)

    assert initial.arguments["fields"] == ["product", "overlap"]
    assert amount.arguments["amounts"] == {HUA: "10000", PENG: "10000"}
    assert amount.arguments["known_at"] == "2026-10-28"
    assert amount.arguments["report_end"] == "2026-09-30"
    assert amount.arguments["report_refs"] == {HUA: "a-q3", PENG: "c-q3"}
    assert historical.arguments["symbols"] == [HUA, PENG]
    assert historical.arguments["known_at"] == "2026-10-25"
    assert historical.arguments["fields"] == initial.arguments["fields"]
    assert not {"report_end", "report_refs", "amounts"} & historical.arguments.keys()


def test_intraday_to_full_day_and_aligned_comparison() -> None:
    """精确盘中时间、当日全天、各自最新与共同期各送各自参数。"""
    first = etf.etf_request("按 2026-10-28 比 588000 和 588410 的持仓重合。", [], NOW)

    intraday = etf.etf_request("按 2026 年 10 月 26 日 15 点，把两只各自最新持仓列出来。", [first.binding({})], NOW)
    full_day = etf.etf_request("按 26 日全天呢？", [intraday.binding({})], NOW)
    common = etf.etf_request("那按同一时间还重合吗？", [full_day.binding({})], NOW)

    assert intraday.arguments["known_at"] == "2026-10-26T15:00:00+08:00"
    assert intraday.arguments["report_selection"] == "individual_latest"
    assert full_day.arguments["known_at"] == "2026-10-26"
    assert full_day.arguments["report_selection"] == "individual_latest"
    assert full_day.arguments["fields"] == ["holdings"]
    assert common.arguments["known_at"] == "2026-10-26"
    assert common.arguments["report_selection"] == "common"
    assert common.arguments["symbols"] == [HUA, PENG]


def test_report_end_and_public_cutoff_are_independent() -> None:
    """报告期可单独更改，来源授权及两只基金相应金额保留。"""
    first = etf.etf_request("截至 2026-10-28 只用本机资料查 588080 的 2026 年三季报持仓。",
                            [], NOW, local_only=True)

    follow = etf.etf_request("那改看 2026 年中报呢？", [first.binding({})], NOW)

    assert first.arguments["known_at"] == "2026-10-28"
    assert first.arguments["report_end"] == "2026-09-30"
    assert follow.arguments["report_end"] == "2026-06-30"
    assert follow.arguments["report_type"] == "semiannual"
    assert follow.arguments["known_at"] == "2026-10-28"
    assert follow.arguments["symbols"] == [YI]
    assert follow.arguments["fields"] == ["holdings"]
    assert follow.arguments["local_only"]


def test_real_candidate_choice_anchors_followup(monkeypatch: Any) -> None:
    """候选可以定向点选，无关代码不得篡改同一澄清。"""
    monkeypatch.setattr(etf, "find_etf_products", _candidates)

    request = etf.etf_request("科创 50 ETF 有哪些重仓股？", [], NOW)
    chosen = etf.etf_choice(request.selection(), YI)
    invalid = etf.etf_choice(request.selection(), PENG)

    assert [item["command"] for item in request.choices] == [HUA, YI]
    assert invalid is None
    assert chosen is not None
    assert chosen.arguments["symbols"] == [YI]
    assert chosen.arguments["fields"] == ["holdings"]
    following = etf.etf_request("回到 2026 年 10 月 25 日呢？", [chosen.binding({})], NOW)
    assert following.arguments["symbols"] == [YI]
    assert following.arguments["known_at"] == "2026-10-25"


def test_chat_subtask_uses_one_action_and_persists_deterministic_choice(monkeypatch: Any) -> None:
    """普通聊天点选调用唯一工具，续问使用宿主确认证券。"""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(etf, "find_etf_products", _candidates)
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)
    monkeypatch.setattr(chat, "_symbols", lambda _texts: {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)

    async def plan(message: str, *_args: Any, **_kwargs: Any) -> chat.TurnPlan:
        return chat.TurnPlan(tasks=[chat.Task(kind="etf_holdings", question=message + "（路由转述）")])

    async def action(_calls: Any, _id: int, name: str, arguments: dict[str, Any], _emit: Any) -> dict[str, Any]:
        assert name == "query_etf_holdings_comparison"
        calls.append(arguments)
        return {"status": "ok", "known_at": arguments.get("known_at", NOW.isoformat()),
                "results": [{"symbol": YI, "name": "易方达科创50ETF", "report_end": "2026-06-30",
                             "report_type": "semiannual", "report_evidence": {
                                 "url": "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-08-31/588080_20260831_NRQ7.pdf",
                                 "page": 25, "disclosure_date": "2026-08-31", "source": "sse",
                             }}]}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)

    async def turn(message: str, pending: list[dict[str, Any]], chosen: str | None = None) -> dict[str, Any]:
        return await chat.run_chat_tasks(message, session_id="etf-holdings", history=[], pending=pending,
                                         on_event=lambda _event: None, clarification_id=chosen)

    first = asyncio.run(turn("科创 50 ETF 有哪些重仓股？", []))
    cards = chat.clarification_cards(first["pending"])
    handoff = asyncio.run(turn(YI, first["pending"], cards[0]["id"]))
    monkeypatch.setattr(chat, "_etf_history", lambda: [row["etf_holdings"] for row in handoff["references"]])
    follow = asyncio.run(turn("回到 2026 年 10 月 25 日呢？", []))

    assert [item["command"] for item in cards[0]["options"]] == [HUA, YI]
    assert [call["symbols"] for call in calls] == [[YI], [YI]]
    assert handoff["model_steps"] == 0
    assert handoff["pending"] == []
    assert follow["outcomes"][0]["kind"] == "etf_holdings"
    assert "2026-06-30" in follow["final_text"]
    assert "#page=25" in follow["final_text"]


def test_only_named_fields_do_not_limit_source_to_the_archive(monkeypatch: Any) -> None:
    """模型误把只查字段判成本地时，宿主以用户确实说出的来源限制为准。"""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "now_beijing", lambda: NOW)
    monkeypatch.setattr(chat, "_symbols", lambda _texts: {})
    monkeypatch.setattr(chat, "_missing_read_tool", lambda _name: None)
    request = "截至 2026 年 10 月 28 日，只查 588080 的 2026 年三季报重仓和期末规模。"

    async def plan(message: str, *_args: Any, **_kwargs: Any) -> chat.TurnPlan:
        return chat.TurnPlan(tasks=[chat.Task(
            kind="etf_holdings", question=message, source_mode="local",
            source_constraint="只查 588080 的 2026 年三季报重仓和期末规模",
        )])

    async def action(_calls: Any, _id: int, _name: str, arguments: dict[str, Any], _emit: Any) -> dict[str, Any]:
        calls.append(arguments)
        return {"status": "unavailable", "results": []}

    monkeypatch.setattr(chat, "plan_turn", plan)
    monkeypatch.setattr(chat, "_read_analysis_tool", action)

    for message in (request, "只用本地归档。" + request):
        asyncio.run(chat.run_chat_tasks(message, session_id="etf-holdings", history=[], pending=[],
                                        on_event=lambda _event: None))

    assert calls[0]["symbols"] == calls[1]["symbols"] == [YI]
    assert calls[0]["fields"] == calls[1]["fields"] == ["holdings", "scale"]
    assert "local_only" not in calls[0]
    assert calls[1]["local_only"] is True


def test_replaces_the_fund_the_user_named_in_the_previous_pair(monkeypatch: Any) -> None:
    """同一会话只说发行人时，从上轮已确认对象定位替换位置。"""
    monkeypatch.setattr(etf, "find_etf_products", _candidates)
    request = etf.etf_request("截至 2026 年 10 月 28 日，比较 588000 和 588080 的持仓重合。", [], NOW)
    scope = request.binding({"results": [
        {"symbol": HUA, "name": "华夏科创50ETF", "manager": "华夏基金管理有限公司"},
        {"symbol": YI, "name": "易方达科创50ETF", "manager": "易方达基金管理有限公司"},
    ]})

    replacement = etf.etf_request("那把易方达换成鹏华双创 AI 呢？", [scope], NOW)

    assert replacement.arguments["symbols"] == [HUA, PENG]
    assert replacement.arguments["known_at"] == "2026-10-28"
    assert replacement.arguments["fields"] == request.arguments["fields"]
