"""108-SPEC：从数据源边界到 SSE、归档和报告的独立故障回归。"""
from __future__ import annotations

from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import requests
from flask import Flask

from client.app import chat_api
from client.infra import agent_observability as obs
from client.services import chat_subtasks, eval_report, news_refresh, news_storage, plan_disclosures, readonly_quotes
from client.tools.query_freshness import now_beijing
from client.tools import market_tools, trade_tools
from tests.eval import observations, report, runner

pytestmark = [pytest.mark.integration, pytest.mark.agent]


@pytest.mark.parametrize(("fault", "kind", "tool", "arguments", "status", "reason", "origin", "visible"), [
    pytest.param("quote-timeout", "quote", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "upstream_timeout", "upstream_data", "工具查询超时", id="quote-timeout"),
    pytest.param("quote-connection", "quote", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "connection_error", "upstream_data", "工具连接中断", id="quote-connection"),
    pytest.param("quote-wrong-stock", "quote", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "quote_symbol_mismatch", "tool_contract", "行情响应标的不匹配", id="quote-wrong-stock"),
    pytest.param("quote-no-result", "quote", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "quote_unavailable", "upstream_data", "未找到 600519.SH 的行情数据", id="quote-no-result"),
    pytest.param("quote-disconnected", "quote", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "quote_source_unavailable", "upstream_data", "实时行情数据源未连接", id="quote-disconnected"),
    pytest.param("market-no-result", "market", "get_market_overview", {}, "failed",
                 "market_overview_unavailable", "upstream_data", "无历史大盘概览数据", id="market-no-result"),
    pytest.param("kline-malformed", "kline", "fin_base_stock_indicator_query", {"code": "600519.SH", "period": "1d", "count": 5},
                 "failed", "kline_payload_invalid", "tool_contract", "K 线日期或价格不完整", id="kline-malformed"),
    pytest.param("news-empty", "news", "get_stock_news", {"code": "600519.SH", "page_size": 3}, "no_data",
                 None, None, "未找到已收录新闻", id="news-empty"),
    pytest.param("news-timeout", "news", "get_stock_news", {"code": "600519.SH", "page_size": 3}, "failed",
                 "upstream_timeout", "upstream_data", "新闻源请求超时", id="news-timeout"),
    pytest.param("news-partial", "news", "get_stock_news", {"code": "600519.SH", "page_size": 3}, "failed",
                 "news_refresh_partial", "upstream_data", "部分采集失败", id="news-partial"),
    pytest.param("news-wrong-stock", "news", "get_stock_news", {"code": "600519.SH", "page_size": 3}, "failed",
                 "news_symbol_mismatch", "tool_contract", "新闻响应标的不匹配", id="news-wrong-stock"),
    pytest.param("disclosure-timeout", "disclosure", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "upstream_timeout", "upstream_data", "巨潮资讯公告查询超时", id="disclosure-timeout"),
    pytest.param("disclosure-unavailable", "disclosure", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "disclosure_upstream_unavailable", "upstream_data", "巨潮资讯公告接口不可用", id="disclosure-unavailable"),
    pytest.param("disclosure-malformed", "disclosure", "fin_base_stock_indicator_query", {"code": "600519.SH"}, "failed",
                 "disclosure_payload_invalid", "tool_contract", "未通过证券或响应格式校验", id="disclosure-malformed"),
    pytest.param("positions-empty", "account", "get_portfolio", {"scope": "positions"}, "completed",
                 None, None, "当前无持仓", id="positions-empty"),
    pytest.param("positions-unavailable", "account", "get_portfolio", {"scope": "positions"}, "failed",
                 "portfolio_positions_unavailable", "upstream_data", "未取得持仓明细", id="positions-unavailable"),
])
def test_独立故障试次核对真实对话和归档(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str, kind: str, tool: str,
    arguments: dict[str, Any], status: str, reason: str | None, origin: str | None, visible: str,
) -> None:
    """只固定路由和上游输入；失败结果须与保留的独立正常答复同时交付。"""
    run_id = uuid4().hex
    archive = tmp_path / "archives" / run_id
    archive.mkdir(parents=True)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", archive / "sessions")
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_api, "_auto_archive_enabled", lambda: False)
    monkeypatch.setattr(obs, "_load_config", lambda: {"enabled": True, "jsonl": True, "dir": str(archive / "trace")})

    def quote(codes: list[str]) -> dict[str, dict[str, Any]]:
        """从报价边界注入异常、错标的或缺数据。"""
        if fault == "quote-timeout":
            raise TimeoutError("上游内部信息不得进入用户答复")
        if fault == "quote-connection":
            raise ConnectionResetError("上游内部信息不得进入用户答复")
        if fault == "quote-wrong-stock":
            return {code: {"code": "600036.SH", "last_price": 99.99} for code in codes}
        return {}

    from client.services.market_read_budget import MarketReadError
    from tests import stock_indicator_fixtures as indicator_fixtures

    def disclosure(*_args: Any) -> tuple[list[Any], bool]:
        """在公告源接口模拟真实错误类型。"""
        if fault == "disclosure-timeout":
            raise MarketReadError("upstream_timeout")
        if fault == "disclosure-unavailable":
            raise MarketReadError("disclosure_upstream_unavailable")
        raise ValueError("返回了错误标的")

    monkeypatch.setattr(readonly_quotes, "quote_reader", readonly_quotes.QuoteReader(()))
    class Source(SimpleNamespace):
        def get_positions_with_time(self) -> tuple[list[dict[str, Any]] | None, str]:
            return self.get_positions(), now_beijing().isoformat()

    source = Source(get_realtime_quotes=quote, check_connection=lambda: fault != "quote-disconnected",
                             get_market_overview=lambda: None,
                             get_kline=lambda *_a, **_kw: {"code": "600519.SH", "period": "1d", "dates": []},
                             get_positions=lambda: [] if fault == "positions-empty" else None)
    monkeypatch.setattr(market_tools, "_get_source", lambda: source)
    monkeypatch.setattr("client.services.market_cache.get_latest_cached_snapshot", lambda *_a, **_kw: None)
    monkeypatch.setattr(trade_tools, "_get_source", lambda: source)
    monkeypatch.setattr("client.services.stock_indicator_filings.fetch_disclosures", disclosure)
    monkeypatch.setattr("client.tools.deps._get_source", lambda: source)
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)
    monkeypatch.setattr("client.services.stock_indicators.raw_bars", lambda *_: ("测试原始记录", {}))
    refresh = {"news-timeout": {"status": "failed", "error_kind": "upstream_timeout"},
               "news-partial": {"status": "partial", "error_kind": "news_refresh_partial"}}
    monkeypatch.setattr(news_refresh, "request_stock_news_refresh", lambda *_a, **_kw:
                        refresh.get(fault, {"status": "completed", "checked_at": now_beijing().isoformat()}))
    wrong_news = {"stock_code": "600036.SH", "title": "跨标的新闻不得进入用户答复"}
    monkeypatch.setattr(news_storage, "query_stock_news", lambda *_a, **_kw:
                        {"items": [wrong_news] if fault == "news-wrong-stock" else []})

    question = {"quote": "查 600519.SH 最新报价", "market": "查大盘", "kline": "查 600519.SH 五根日 K",
                "news": "查 600519.SH 最近三条新闻", "disclosure": "查 600519.SH 公告", "account": "查持仓"}[kind]
    other = "回撤表示从峰值下跌的幅度。"
    message = f"{question}；另外解释回撤。"

    async def route(*_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        """固定已识别的两项诉求，实际派发由生产代码执行。"""
        return chat_subtasks.TurnPlan.model_validate({"tasks": [
            {"kind": kind, "question": question, "stock": arguments.get("code"), "period": arguments.get("period"),
             "count": arguments.get("count", arguments.get("page_size")), "scope": arguments.get("scope")},
            {"kind": "direct", "question": "解释回撤", "answer": other},
        ]})

    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)

    def request_turn(text: str, *, base_url: str) -> dict[str, Any]:
        """读取 Flask 实际生成的 SSE，不替换解析和判分。"""
        start = monotonic()
        with app.test_client() as http:
            response = http.post("/api/agent/chat-stream", json={"message": text})
            assert response.status_code == 200 and response.mimetype == "text/event-stream"
            parsed = runner._parse_sse(response.get_data().splitlines(), started=start)
        return {**parsed, "duration_ms": (monotonic() - start) * 1000}

    monkeypatch.setattr(runner, "_request_live", request_turn)
    expected_arguments = arguments
    if kind in {"quote", "kline", "disclosure"}:
        tool = "fin_base_stock_indicator_query"
        expected_arguments = {"requests": [{"symbols": ["600519.SH"]}]}
        status, reason, origin = "no_data", None, None
        visible = {"quote":"未取得该证券的报价", "kline":"未记录截至该日的有效成交日线", "disclosure":"公告源未完成查询"}[kind]
    expected = {"kind": kind, "status": status, "tool": tool, "arguments": expected_arguments, "call_count": 1}
    if reason:
        expected["reason_code"] = reason
    case = {"id": "fault-001", "input": message, "tasks": [expected,
            {"kind": "direct", "status": "completed", "call_count": 0}]}
    observations.validate_cases([case])
    row = runner.run_observed(case, base_url="http://127.0.0.1", trial=1)
    assert row["status"] == "passed", row
    assert row["usage"]["status"] == "missing"
    if origin:
        evidence = row["_archive_evidence"]
        healthy_task = {key: value for key, value in expected.items() if key != "reason_code"}
        optimistic_case = {**case, "tasks": [{**healthy_task, "status": "completed"}, case["tasks"][1]]}
        observations.validate_cases([optimistic_case])
        [failure, independent] = observations.grade_tasks(
            optimistic_case, {"outcomes": evidence["outcomes"], "tool_calls": evidence["tool_calls"]})
        assert not failure["passed"] and failure["failure_origin"] == origin and independent["passed"]
    runner._mark_trace_archive(archive, [row])
    observed = report.build_observed_report(trials=[row], case_ids=[case["id"]], cases_version="fault-contract",
                                            started_at="2026-11-14T08:00:00+08:00", dataset_id="", label=fault, repeat=1)
    assert observed["thresholds_met"] and row["archive_status"] == "available"
    observed.update(run_id=run_id, archive_version=1)
    path = report.write_report(tmp_path, observed, mode="live")
    stored = eval_report.archived_trial(path.name, row["trace_id"], directory=tmp_path)
    assert stored is not None and stored["trace"]["summary"]["session_id"] == row["session_id"]
    [span] = [event for event in stored["trace"]["events"] if event.get("event_type") in {"action.completed", "action.failed"}]
    assert (span["action_name"], span["success"], span.get("error_kind")) == (tool, reason is None, reason)
    assert span["tool_output"]["outcome"] == status
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant"]
    answer = stored["messages"][1]["content"]
    assert visible in answer and other in answer
    assert "上游内部信息" not in answer and "99.99" not in answer
    assert wrong_news["title"] not in answer
    if origin:
        rejected = report.build_observed_report(
            trials=[{**row, "tasks": [failure, independent], "status": "failed", "reason": failure["reason"]}],
            case_ids=[case["id"]], cases_version="fault-contract", started_at="2026-11-14T08:00:00+08:00",
            dataset_id="", label=fault, repeat=1,
        )
        assert not rejected["thresholds_met"] and origin in report.render_markdown(rejected)


@pytest.mark.parametrize("partial", [False, True], ids=["verified", "incomplete"])
def test_执行证据独立于历史归档决定观测门禁(
    monkeypatch: pytest.MonkeyPatch, partial: bool,
) -> None:
    """用真实的 MySQL 执行记录和只读接口对账，保留原行为断言。"""
    from client.app.observability_api import observability_bp
    from client.infra import execution_evidence as evidence
    from client.services.db_pool import execute_write

    trace_id = uuid4().hex
    session_id = "spec113-evaluation-" + trace_id
    app = Flask(__name__)
    app.config["EXECUTION_EVIDENCE_PORTS"] = (5858, 5173)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    client = app.test_client()
    corrupt_readback = False

    def read(url: str, *, timeout: tuple[int, int], params: dict[str, int] | None = None) -> requests.Response:
        """只替换 HTTP 客户端到 Flask 的传输，按原查询参数读取。"""
        target = urlsplit(url)
        actual = client.get(target.path, base_url=f"{target.scheme}://{target.netloc}", query_string=params)
        response = requests.Response()
        response.status_code = actual.status_code
        response._content = actual.get_data()
        if corrupt_readback and "/payloads/" in target.path and params == {"chunk": 1}:
            import json
            changed = response.json()
            changed["data"]["text"] += "错"
            response._content = json.dumps(changed).encode()
        return response

    monkeypatch.setattr(observations.requests, "get", read)
    try:
        with evidence.execution("chat.web", trace_id=trace_id, session_id=session_id) as run:
            run.config = evidence.CaptureConfig(payload_chunk_bytes=8)
            arguments = {"question": "正文不进入评测报告"}
            with evidence.span("tool", "评测取样", inputs=arguments, label="actual_tool_arguments") as item:
                assert item is not None
                item.finish({"captured": True}, label="observed_result")
            if partial:
                run.mark_missing("测试证据缺口")
        capture = observations.verify_execution_capture(
            base_url="http://127.0.0.1:5858", trace_id=trace_id, session_id=session_id, verify_payloads=True,
            expected_calls=[{"name": "评测取样", "arguments": arguments}],
        )
        assert capture["status"] == ("incomplete" if partial else "verified"), capture
        assert capture["root_recorded"] is True
        assert "正文不进入评测报告" not in str(capture)
        if not partial:
            assert capture["chunk_count"] > capture["payload_count"] == 2
            assert capture["unique_tool_calls"] == 1 and capture["duplicate_tool_calls"] == 0
            corrupt_readback = True
            corrupt = observations.verify_execution_capture(
                base_url="http://127.0.0.1:5858", trace_id=trace_id, session_id=session_id, verify_payloads=True,
            )
            assert corrupt["status"] == "incomplete" and "分块" in corrupt["reason"]

        case = "capture-001"
        row = {"case_id": case, "trial": 1, "status": "passed", "tasks": [], "tools": [],
               "trace_id": trace_id, "session_id": session_id,
               "archive_status": "available" if partial else "missing", "execution_evidence": capture,
               "duration_ms": 12, "first_visible_ms": 4, "usage": observations.usage_summary([], model_steps=None)}
        observed = report.build_observed_report(
            trials=[row], case_ids=[case], cases_version="capture-contract", repeat=1,
            started_at="2026-11-18T08:00:00+08:00", dataset_id="capture-fixture", label="capture",
        )
        current = {**observed, "execution_evidence_version": 2}
        assert current["thresholds_met"] is not partial
        assert current["trials"][0]["status"] == "passed"
        assert [failure["assertion"] for failure in current["failures"]] == (["observability"] if partial else [])
        comparison = eval_report.compare_reports(current, observed)
        assert comparison["comparable"] is False and "执行证据版本" in comparison["note"]
    finally:
        execute_write("DELETE FROM agent_trace_run WHERE trace_id=%s", (trace_id,))
def test_natural_scene_sends_only_each_utterance_and_reuses_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """自然问句逐轮原样发送，评分提示留在评测端，独立试次另开会话。"""
    from demo import run_natural_dialogue_eval as natural

    sent = []

    def observe(message: str, base_url: str, session: str | None) -> dict:
        sent.append((message, session))
        return {"session": session or f"会话{len(sent)}", "trace": str(len(sent))}

    monkeypatch.setattr(natural, "observe_turn", observe)
    scene = {"id": "日常", "turns": [{"input": "茅台多钱", "review": "核对报价"},
                                        {"input": "招行呢", "review": "核对换标的"}]}
    first = natural.run_scene(scene, 1, "http://localhost")
    second = natural.run_scene(scene, 2, "http://localhost")

    assert sent == [("茅台多钱", None), ("招行呢", "会话1"), ("茅台多钱", None), ("招行呢", "会话3")]
    assert [item["turn"] for item in first] == [1, 2] and second[1]["trial"] == 2


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("selection", [1, "last"])
def test_natural_scene_clicks_the_returned_card_only(monkeypatch: pytest.MonkeyPatch, available: bool, selection: int | str) -> None:
    """点选使用模型实际显示的答复；没有候选时保留失败记录，不能代填答案。"""
    from demo import run_natural_dialogue_eval as natural

    sent: list[tuple[str, str | None]] = []
    options = [{"label": "看大盘", "command": "看大盘行情"}, {"label": "看新闻", "command": "看市场新闻"}] if available else []

    def observe(message: str, base_url: str, session: str | None, *, clarification_id: str | None = None) -> dict:
        sent.append((message, clarification_id))
        return {"session": "会话", "trace": str(len(sent)), "cards": [{"id": "原卡", "options": options}]}

    monkeypatch.setattr(natural, "observe_turn", observe)
    scene = {"id": "澄清点选", "turns": [{"input": "帮我看看"}, {"select_option": selection}]}
    initial, followup = natural.run_scene(scene, 1, "http://localhost")
    assert initial["question"] == "帮我看看"
    if available:
        expected = "看市场新闻" if selection == "last" else "看大盘行情"
        assert sent == [("帮我看看", None), (expected, "原卡")] and followup["question"] == expected
    else:
        assert sent == [("帮我看看", None)] and followup["error"]


@pytest.mark.parametrize(("question", "visible", "ok"), [
    ("你想先了解哪一项？「看大盘」或「看新闻」。", True, True),
    ("你指的是「看新闻」或「看大盘」？", True, False),
    ("你想先了解哪一项？「看大盘」、「看新闻」或「看持仓」。", True, False),
    ("你想先了解哪一项？「看大盘」或「看新闻」。", False, False),
])
def test_natural_review_checks_card_against_the_visible_reply(question: str, visible: bool, ok: bool) -> None:
    """任何额外、缺失、错序或正文与卡片不一致的候选都应单独记分。"""
    from demo.run_natural_dialogue_eval import review_choices

    card = {"id": "此卡", "question": question, "options": [{"label": "看大盘"}, {"label": "看新闻"}]}
    checked = review_choices([card], question if visible else "先输入股票代码", set())
    assert checked[0]["passed"] is ok
    assert not review_choices([card], "", {"此卡"})


@pytest.mark.parametrize(("source", "closes", "passed"), [("首轮", True, True), ("首轮", False, False), ("其他轮", True, False)])
def test_natural_plain_reply_checks_origin_and_closure(
    monkeypatch: pytest.MonkeyPatch, source: str, closes: bool, passed: bool,
) -> None:
    """直接在聊天输入框改口也须连到原始执行记录，并在同一会话中收起已答的卡。"""
    from demo import run_natural_dialogue_eval as natural

    card = {"id": "原卡", "options": []}
    def observe(message: str, base_url: str, session: str | None) -> dict:
        assert base_url and message
        if not session:
            return {"session": "会话", "trace": "首轮", "cards": [card]}
        return {"session": session, "trace": "续答", "cards": [] if closes else [card],
                "resumed": [{"clarification_id": "原卡", "origin_trace_id": source}]}

    monkeypatch.setattr(natural, "observe_turn", observe)
    scene = {"id": "纠错", "turns": [{"input": "想看看cahs板块"}, {"input": "我说的是银行板块", "expect_resume": True}]}
    row = natural.run_scene(scene, 1, "http://localhost")[1]
    assert bool(row.get("error")) is not passed
