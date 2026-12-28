"""chat_stream 执行路径测试（spec 97 Phase 4/5）

对话执行已统一到 supervisor 多 Agent 编排：`CHAT_EXECUTION_TRACK` 开关与
action_runtime / manual 两条旧轨道均已退役，`chat_stream` 恒走
`_generate_supervisor`。

覆盖：
- 旧轨道符号确已删除（防止删除不彻底）
- `chat_stream` 恒调用 supervisor，即使显式设置旧 env 也不改变行为
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any, Generator

import pytest

from client.app import chat_api

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("stored_marker", [
    {"completion": {"outcomes": [{"kind": "plan_read"}, {"kind": "quote"}]}},
    {"completion": {"outcomes": [{"kind": "plan"}]}},
    {"tool_calls": [{"function": {"name": "get_trade_plan"}}]},
    {"tool_calls": [{"function": {"name": "generate_trade_plan"}}]},
    {"tool_results": [{"name": "get_trade_plan"}]},
    {"completion": {"process": {"entries": [{"tool": {"name": "generate_trade_plan"}}]}}},
])
def test_private_plan_turn_excluded_from_model_history_and_archive(
    stored_marker: dict[str, Any],
) -> None:
    """新旧格式均按结构化凭据排除计划当轮，不能依赖旧路由摘要或正文关键词。"""
    from client.app import chat_access
    from client.app.chat_evidence import select_session_history
    from client.services import agent_memory

    marker = "plan-local-sentinel"
    ordinary = [{"role": "user", "content": "计划和策略的区别"}, {"role": "assistant", "content": "公开定义"}]
    stored = [
        {"role": "user", "content": marker, "images": [{"filename": marker}]},
        {"role": "assistant", "content": marker, "routing_text": marker,
         "analysis_summary": [{"text": marker}], **stored_marker},
        *ordinary,
    ]
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=False, plans=False))
    try:
        history = select_session_history("isolated", stored)
        archive = agent_memory._session_text({"history": stored})
        value = agent_memory._session_value({"messages": stored})
    finally:
        chat_access.active.reset(token)

    assert history == ordinary
    assert marker not in archive and "公开定义" in archive
    assert value == (1, sum(len(row["content"]) for row in ordinary))
    assert stored[1]["content"] == stored[0]["content"] == marker


def test_legacy_plan_tool_and_final_message_share_a_private_turn() -> None:
    """早期分条保存的工具结果和后续答复应在同一轮排除。"""
    from client.app.chat_evidence import select_session_history
    from client.services import agent_memory

    marker = "plan-legacy-sentinel"
    stored = [
        {"role": "user", "content": marker},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_trade_plan"}}]},
        {"role": "tool", "name": "get_trade_plan", "content": marker},
        {"role": "assistant", "content": marker},
    ]
    history = select_session_history("isolated", stored)
    archive = agent_memory._session_text({"messages": stored})

    assert not history and not archive


@pytest.mark.parametrize("tool", [
    "get_portfolio", "get_today_orders", "get_today_deals", "read_stock_file", "list_stock_files",
    "write_stock_file", "search_memory", "save_memory",
])
def test_role_history_with_private_tool_receipt_stays_local(tool: str) -> None:
    """角色回复没有独立任务类型，须核对实际工具，也要覆盖仅存工具进度的会话。"""
    from client.app import chat_access
    from client.app.chat_evidence import select_session_history
    from client.services.agent_memory import _session_text

    marker = "role-private-sentinel"
    stored = [
        {"role": "user", "content": marker},
        {"role": "assistant", "content": marker,
         "completion": {"outcomes": [{"kind": "role"}]}, "tool_calls": [{"function": {"name": tool}}]},
        {"role": "user", "content": marker},
        {"role": "assistant", "content": marker, "completion": {
            "outcomes": [{"kind": "role"}], "process": {"entries": [{"tool": {"name": tool}}]},
        }},
    ]
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=False, plans=False))
    try:
        history = select_session_history("isolated", stored)
        archive = _session_text({"messages": stored})
    finally:
        chat_access.active.reset(token)

    assert not history and not archive
    assert all(row["content"] == marker for row in stored)


@pytest.mark.parametrize("tool", [None, "fin_base_stock_indicator_query", "read_benchmark_market"])
def test_public_role_history_remains_available_after_revocation(tool: str | None) -> None:
    """公开角色结果可继续用于追问，不能凭文字提到工具名判定私人查询。"""
    from client.app import chat_access
    from client.app.chat_evidence import select_session_history
    from client.services.agent_memory import _session_text

    answer = "这里解释 get_portfolio 的名称和公开行情的含义"
    reply = {"role": "assistant", "content": answer, "completion": {"outcomes": [{"kind": "role"}]},
             "tool_calls": [{"function": {"name": tool}}] if tool else []}
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=False, plans=False))
    try:
        history = select_session_history("isolated", [reply])
        archive = _session_text({"messages": [reply]})
    finally:
        chat_access.active.reset(token)

    assert history == [{"role": "assistant", "content": answer}] and answer in archive


def test_plan_permission_revoked_before_loading_clarifications(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """撤权后只有公开问题可进入下一轮；本机计划和暂不可用的澄清项仍完整保留。"""
    from flask import Flask
    from client.app import chat_access

    marker = "private-plan-continuation"
    private = {"id": "1" * 32, "origin_trace_id": "3" * 32,
               "task": {"kind": "plan_read", "question": marker}, "prompt": marker}
    public = {"id": "2" * 32, "task": {"kind": "quote", "question": "公开报价"}, "prompt": "哪只股票？"}
    assistant = {"role": "assistant", "content": marker, "trace_id": private["origin_trace_id"],
                 "completion": {"outcomes": [{"kind": "plan_read"}]}}
    linked = {"id": "4" * 32, "task": {"kind": "clarify", "question": marker},
              "graph": {"nodes": [{"kind": "plan"}]}}
    metadata = {"pending_tasks": [private, public, linked], "principal": chat_access.LOCAL.key}
    captured: dict[str, Any] = {}

    async def respond(_message: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(history=kwargs["history"], pending=kwargs["pending_tasks"])
        return {"final_text": "你好", "outcomes": [], "model_steps": 1, "pending": kwargs["pending_tasks"]}

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api.supervisor, "run_supervisor", respond)
    chat_api._save_session_messages("plans", metadata, [{"role": "user", "content": marker}, assistant])
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=False, plans=False))
    try:
        with Flask(__name__).app_context():
            stream = "".join(chat_api._generate_supervisor("plans", {}, "", "你好"))
    finally:
        chat_access.active.reset(token)
    saved, history = chat_api._load_session_messages("plans", strict=True)

    assert captured == {"history": [], "pending": [public]}
    assert marker not in stream and "公开报价" in stream
    assert saved and all(item in saved["pending_tasks"] for item in (private, public, linked))
    assert history[1]["content"] == marker


def test_concurrent_first_replies_resolve_an_existing_session_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """首次并发回复要先建立目录，使 Windows 两次规范化看到相同的路径根。"""
    directory = tmp_path / "new" / "sessions"
    monkeypatch.setattr(chat_api, "_SESSION_DIR", directory)
    resolve = Path.resolve
    observations: list[bool] = []
    barrier = Barrier(8, timeout=5)

    def observe(path: Path, strict: bool = False) -> Path:
        if path == directory:
            observations.append(directory.is_dir())
        return resolve(path, strict=strict)

    def save(index: int) -> None:
        barrier.wait()
        sid = f"session-{index}"
        chat_api._save_session_messages(sid, {}, [{"role": "user", "content": sid}])
        assert chat_api._load_session_messages(sid)[1] == [{"role": "user", "content": sid}]

    monkeypatch.setattr(Path, "resolve", observe)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(save, range(8)))
    assert observations and all(observations)


def test_session_routes_use_saved_history_without_loading_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """冷启动时直接读取旧会话，列表、历史和新建会话都无需模型。"""
    from flask import Flask
    from client.app import agent

    def reject_agent() -> Any:
        pytest.fail("会话 API 不应初始化 Agent")

    monkeypatch.setattr(agent, "get_agent", reject_agent)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    (tmp_path / "previous.jsonl").write_text(
        '{"key":"previous","title":"旧会话","created_at":"2026-12-03T20:00:00"}\n'
        '{"role":"user","content":"此前的问题"}\n', encoding="utf-8",
    )
    chat_api._save_session_messages("private", {"principal": "other"}, [])
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    with app.test_client() as client:
        sessions = client.get("/api/agent/sessions").get_json()["data"]
        assert [(row["key"], row["msg_count"]) for row in sessions] == [("previous", 1)]
        history = client.get("/api/agent/sessions/previous/messages").get_json()
        assert history["data"] == [{"role": "user", "content": "此前的问题"}]
        assert client.get("/api/agent/sessions/private/messages").status_code == 404
        created = client.post("/api/agent/sessions", json={"message": "查可用资金"}).get_json()["data"]
        assert created["title"] == "查可用资金"
        assert client.get(f"/api/agent/sessions/{created['key']}/messages").get_json()["data"] == []


def _noop_cm() -> Any:
    from contextlib import contextmanager

    @contextmanager
    def cm():
        yield

    return cm()


def test_legacy_track_symbols_removed() -> None:
    """旧轨道函数必须已删除 —— 残留即说明退役不彻底"""
    for gone in (
        "_pick_chat_track",
        "_generate_action_runtime",
        "_action_runtime_stream",
        "_build_chat_messages",
        "_execute_single_chat_round",
        "_handle_chat_tool_calls",
        "_process_manual_chat_loop",
        "_stream_text_generation",
        "_fallback_text_generation",
    ):
        assert not hasattr(chat_api, gone), f"{gone} 应已删除"


def test_evidence_failure_before_meta_returns_locatable_safe_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """首帧之前的归档失败也返回本轮定位信息，评测必须保留失败终态。"""
    from flask import Flask
    from client.app import chat_evidence
    from client.infra import execution_evidence as evidence
    from tests.eval import runner

    session = "early-evidence-failure"
    monkeypatch.setattr(chat_api, "_init_chat_session", lambda *_a, **_kw: (session, {}, "证据故障", False))
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise evidence.EvidenceError("persist_timeout")

    monkeypatch.setattr(chat_evidence, "observe_turn", fail)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    res = app.test_client().post("/api/agent/chat-stream", json={"message": "解释术语", "session_id": session})
    parsed = runner._parse_sse(res.get_data().splitlines())
    assert len(parsed["trace_id"]) == 32 and parsed["session_id"] == session
    assert evidence.PERSIST_FAILURE in parsed["execution_error"] and parsed["done_reason"] == "error"


def test_immediate_follow_up_is_accepted_after_terminal_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧连接尚在收尾时，结束事件之后的续问应正常取得执行权。"""
    from flask import Flask

    session_id = "quality-turn-handoff"
    completed: list[str] = []

    def respond(_sid: str, _memo: dict[str, Any], _role: str, message: str, _new: bool,
                **_options: Any) -> Generator[str, None, None]:
        completed.append(message)
        yield chat_api.sse_event("done", {"reason": "stop"})

    monkeypatch.setattr(chat_api, "_init_chat_session", lambda *_args, **_kwargs: (
        session_id, {}, "续问测试", False,
    ))
    monkeypatch.setattr(chat_api, "_generate_supervisor", respond)
    monkeypatch.setattr(chat_api, "_auto_archive_enabled", lambda: False)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    url = "/api/agent/chat-stream"

    first = app.test_client().post(url, json={"message": "首轮", "session_id": session_id}, buffered=False)
    try:
        assert any(part.startswith(b"event: done\n") for part in first.response)
        second = app.test_client().post(url, json={"message": "续问", "session_id": session_id})
        assert second.status_code == 200
        assert b'"reason": "stop"' in second.get_data()
        assert completed == ["首轮", "续问"]
    finally:
        first.close()


@pytest.mark.parametrize(("tool", "args"), [
    ("get_public_daily_closes", {"code": "000300.SH", "start_date": "2026-11-20", "end_date": "2026-12-03"}),
    ("fetch_concept_history", {"code": "BK0989", "board_name": "储能", "count": 10}),
])
def test_host_market_read_keeps_arguments_in_stream_and_saved_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str, args: dict[str, Any],
) -> None:
    """宿主补查必须与普通 Action 一样给出工具开始、实参和结果，供并发轨迹对账。"""
    from flask import Flask
    from tests.eval import runner

    async def respond(_message: str, **kwargs: Any) -> dict[str, Any]:
        for kind in ("tool_start", "tool_result"):
            kwargs["on_event"]({"type": kind, "data": {"tool": tool, "task_id": 1, "kwargs": args, "ok": True}})
        return {"final_text": "已读取公开资料。", "outcomes": [], "model_steps": 1}

    monkeypatch.setattr(chat_api.supervisor, "run_supervisor", respond)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    with Flask(__name__).test_request_context():
        stream = "".join(chat_api._generate_supervisor("public-tool-check", {}, "", "核对行情", is_new=True))
    turn = runner._parse_sse(stream.splitlines())
    assert [(call["name"], call["arguments"]) for call in turn["tool_calls"]] == [(tool, args)]
    _, messages = chat_api._load_session_messages("public-tool-check")
    assert json.loads(messages[-1]["tool_calls"][0]["function"]["arguments"]) == args


def test_professional_review_status_survives_stream_and_history(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """终态保留专业复核失败原因与已完成角色，不公开内部分析原文。"""
    from flask import Flask
    from tests.eval import runner

    review = {"roles": ["zoe-analysis", "kris-risk"], "completed_roles": ["zoe-analysis"],
              "required": True, "status": "failed", "reason": "timeout", "evidence_version": "a" * 64}

    async def respond(_message: str, **_kwargs: Any) -> dict[str, Any]:
        return {"final_text": "风险核对超时。", "model_steps": 4, "outcomes": [
            {"task_id": 1, "kind": "analysis", "status": "partial", "professional_review": review,
             "reason_code": "professional_review_incomplete", "text": "内部草稿"}]}

    monkeypatch.setattr(chat_api.supervisor, "run_supervisor", respond)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    with Flask(__name__).test_request_context():
        stream = "".join(chat_api._generate_supervisor("review-check", {}, "", "复核波动", is_new=True))
    outcome = runner._parse_sse(stream.splitlines())["outcomes"][0]
    assert outcome["professional_review"] == review and "text" not in outcome
    _, messages = chat_api._load_session_messages("review-check")
    assert messages[-1]["completion"]["outcomes"][0] == outcome


def test_approved_close_chart_is_saved_with_the_completed_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """前端结束帧和历史接口使用同一份收盘图快照。"""
    from flask import Flask

    chart = {"type": "line", "unit": "元", "title": "002384.SZ 日收盘走势", "date": "2026-12-04",
             "basis": "前复权收盘价 · MySQL（通达信归档）", "labels": ["2026-12-03", "2026-12-04"],
             "series": [{"name": "收盘价", "values": [89.09, 80.58]}]}

    async def respond(_message: str, **_kwargs: Any) -> dict[str, Any]:
        return {"final_text": "最新收盘为 80.58 元。", "outcomes": [], "model_steps": 3, "chart": chart}

    monkeypatch.setattr(chat_api.supervisor, "run_supervisor", respond)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _: "")
    with Flask(__name__).test_request_context():
        frames = [frame.strip().splitlines() for frame in chat_api._generate_supervisor(
            "daily-close-chart", {}, "", "看看东山精密走势", is_new=True)]

    terminal = next(json.loads(frame[1][6:]) for frame in frames if frame[0] == "event: done")
    assert terminal["chart"] == chart and terminal["stats"]["llm_calls"] == 3
    _, messages = chat_api._load_session_messages("daily-close-chart")
    assert messages[-1]["completion"]["chart"] == terminal["chart"]


def test_progress_keeps_same_name_calls_and_history_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """并行调用按发起顺序展示，完成时各自更新，正文与历史共享这份记录。"""
    from flask import Flask

    async def respond(_message: str, **kwargs: Any) -> dict[str, Any]:
        send = kwargs["on_event"]
        first = {"tool": "fin_base_stock_indicator_query", "task_id": 1, "call_id": "first",
                 "kwargs": {"requests": [{"symbols": ["600036.SH"], "metrics": ["last_price"]}],
                            "token": "仅限工具使用的值"}}
        second = {"tool": "fin_base_stock_indicator_query", "task_id": 1, "call_id": "second",
                  "kwargs": {"requests": [{"symbols": ["600519.SH"], "metrics": ["last_price"]}]}}
        for item in (first, second):
            send({"type": "tool_start", "data": item})
        send({"type": "tool_retry", "data": {**first, "reason_code": "source_timeout"}})
        send({"type": "tool_result", "data": {**second, "ok": True, "public_summary": "行情返回价格 1485 元。"}})
        send({"type": "tool_result", "data": {**first, "ok": False, "reason_code": "source_timeout",
                                               "summary": "原始异常含请求凭据"}})
        return {"final_text": "部分行情已取得。", "outcomes": [], "model_steps": 1}

    monkeypatch.setattr(chat_api.supervisor, "run_supervisor", respond)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    with Flask(__name__).test_request_context():
        frames = [frame.strip().splitlines() for frame in
                  chat_api._generate_supervisor("timeline-check", {}, "", "核对行情", is_new=True)]
    events = [(event.removeprefix("event: "), json.loads(data.removeprefix("data: "))) for event, data in frames]
    start = [data["progress"] for name, data in events if name == "tool"]
    results = [data["progress"] for name, data in events if name == "tool_result"]
    retry = next(data for name, data in events if name == "tool_progress")
    assert [item["id"] for item in results] == [start[1]["id"], start[0]["id"]]
    assert retry["call_id"] == start[0]["id"] and retry["attempt"] == 2
    assert results[0]["summary"] == "行情返回价格 1485 元。"
    assert results[1]["state"] == "failed" and "超时" in results[1]["summary"]
    assert results[1]["tool"]["parameters"] == [{"label": "标的", "value": "600036.SH"}]
    terminal_process = events[-1][1]["process"]
    assert [step for step in terminal_process["entries"] if step.get("tool")] == list(reversed(results))
    assert all(step["state"] != "running" for step in terminal_process["entries"])
    assert not any(word in json.dumps(terminal_process, ensure_ascii=False)
                   for word in ("仅限工具使用的值", "原始异常含请求凭据"))
    _, messages = chat_api._load_session_messages("timeline-check")
    assert messages[-1]["completion"]["process"] == terminal_process


def test_reused_query_is_visible_in_sse_history_and_trace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from flask import Flask
    from client.infra import agent_observability
    from client.services import chat_subtasks

    calls, trace = [], []

    async def route(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        return chat_subtasks.TurnPlan(tasks=[
            chat_subtasks.Task(kind="quote", question=question, stock="600519")
            for question in ("查最新价", "再核对最新价")
        ])

    def quote(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((name, kwargs))
        return indicator_fixtures.result("quote", kwargs["requests"][0], {"data": {"last_price": 100.0}})

    from tests import stock_indicator_fixtures as indicator_fixtures
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(chat_subtasks, "call_tool", quote)
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {"enabled": True})
    monkeypatch.setattr(agent_observability, "_write_jsonl", trace.append)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    client = app.test_client()
    body = client.post("/api/agent/chat-stream", json={"message": "查 600519 的最新价，再核对一下最新价"}).get_data(as_text=True)
    frames = [(kind, json.loads(payload)) for frame in body.strip().split("\n\n")
              if frame.startswith("event: ") and "\ndata: " in frame
              for kind, payload in [frame.removeprefix("event: ").split("\ndata: ", 1)]]
    tools = [row for kind, row in frames if kind == "tool_result"]
    assert len(calls) == 1 and {row["task_id"] for row in tools} == {1, 2}
    reused, = [row for row in tools if row.get("reused")]
    meta = next(row for kind, row in frames if kind == "meta")
    history = client.get(f"/api/agent/sessions/{meta['session_id']}/messages").get_json()
    assert [row["task_id"] for row in history["data"][-1]["tool_results"] if row.get("reused")] == [reused["task_id"]]
    completed = [row for row in trace if row.get("event_type") == "action.completed"]
    assert [row["task_id"] for row in completed if row["tool_output"].get("reused")] == [reused["task_id"]]


def test_chat_stream_always_uses_supervisor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arrange: mock supervisor 生成器，并显式设置旧开关；
    Act: 调 chat-stream；Assert: 仍只走 supervisor 轨道"""
    from flask import Flask

    # 显式设置旧开关也不应改变行为（开关已废弃）
    monkeypatch.setenv("CHAT_EXECUTION_TRACK", "action_runtime")
    used: list[str] = []

    def _sup_gen(*args: Any, **kwargs: Any) -> Generator[str, None, None]:
        used.append("supervisor")
        yield chat_api.sse_event("done", {"reason": "stop", "track": "supervisor"})

    monkeypatch.setattr(chat_api, "_generate_supervisor", _sup_gen)
    monkeypatch.setattr(
        chat_api, "_init_chat_session",
        lambda *a, **k: ("sid-1", {"key": "sid-1"}, "标题", False),
    )
    monkeypatch.setattr(
        chat_api, "_build_system_prompt_with_skills",
        lambda base, message="": base,
    )
    # record_agent_request / track_agent_duration 均为函数内局部 import，mock 其源模块
    import client.infra.metrics as metrics_mod
    monkeypatch.setattr(metrics_mod, "record_agent_request", lambda **k: None)
    monkeypatch.setattr(metrics_mod, "track_agent_duration", _noop_cm)

    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    client = app.test_client()
    resp = client.post("/api/agent/chat-stream", json={"message": "测试", "session_id": ""})

    assert resp.status_code == 200
    resp.get_data(as_text=True)  # 消费 SSE 生成器，否则轨道函数不会被真正执行
    assert used == ["supervisor"]


def test_concurrent_turn_cancel_is_scoped_and_settled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """两个 SSE 回合并行，取消只结清匹配的模型、会话和轨迹。"""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue
    from threading import Event

    from flask import Flask

    from client.infra import agent_observability
    from client.services import chat_subtasks

    started, cancelled, release = Event(), Event(), Event()
    first_meta: Queue[dict[str, Any]] = Queue()
    trace: list[dict[str, Any]] = []

    async def route(message: str, *_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        if message == "会话甲":
            started.set()
            try:
                while not release.is_set():
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return chat_subtasks.TurnPlan(tasks=[chat_subtasks.Task(
            kind="direct", question=message, answer=f"{message}独立回复",
        )])

    def read_frames(body: str) -> dict[str, dict[str, Any]]:
        return {kind: json.loads(payload) for frame in body.strip().split("\n\n")
                if "\ndata: " in frame
                for kind, payload in [frame.removeprefix("event: ").split("\ndata: ", 1)]}

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {"enabled": True})
    monkeypatch.setattr(agent_observability, "_write_jsonl", trace.append)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)

    def first_turn() -> dict[str, dict[str, Any]]:
        with app.test_client().post("/api/agent/chat-stream", json={"message": "会话甲"},
                                    buffered=False) as response:
            iterator = iter(response.response)
            first_meta.put(read_frames(next(iterator).decode())["meta"])
            return read_frames(b"".join(iterator).decode())

    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(first_turn)
        try:
            first = first_meta.get(timeout=5)
            assert started.wait(5)
            client = app.test_client()
            same_session = client.post("/api/agent/chat-stream", json={
                "message": "同一会话并发", "session_id": first["session_id"],
            })
            assert read_frames(same_session.get_data(as_text=True))["done"]["reason"] == "error"
            assert client.delete(f"/api/agent/sessions/{first['session_id']}").status_code == 409
            second = read_frames(client.post("/api/agent/chat-stream", json={"message": "会话乙"})
                                 .get_data(as_text=True))
            assert second["chunk"]["content"] == "会话乙独立回复"
            assert second["meta"]["session_id"] != first["session_id"]
            assert second["meta"]["trace_id"] != first["trace_id"]
            endpoint = "/api/agent/turns/cancel"
            assert client.post(endpoint, json={**first, "trace_id": second["meta"]["trace_id"]}).status_code == 409
            assert not cancelled.is_set()
            assert client.post(endpoint, json=first).status_code == 202
            stopped = running.result(timeout=5)["done"]
            assert stopped["reason"] == "cancelled"
            assert [entry["state"] for entry in stopped["process"]["entries"]] == ["stopped"]
            assert cancelled.is_set()
            assert client.post(endpoint, json=first).status_code == 409
            history = client.get(f"/api/agent/sessions/{first['session_id']}/messages").get_json()["data"]
            assert [row["content"] for row in history] == ["会话甲", "本轮已停止。"]
            assert history[-1]["completion"]["process"] == stopped["process"]
            assert all(row["execution_error"] for row in history)
            terminal = {row["trace_id"]: row["outcome"] for row in trace if row["type"] == "conversation_summary"}
            assert terminal == {first["trace_id"]: "cancelled", second["meta"]["trace_id"]: "stop"}
            next_turn = read_frames(client.post("/api/agent/chat-stream", json={
                "message": "会话甲继续", "session_id": first["session_id"],
            }).get_data(as_text=True))
            assert next_turn["done"]["reason"] == "stop"
        finally:
            release.set()


def test_clarification_survives_history_and_cannot_be_replayed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """走真实 SSE、TriggerFlow 和 JSONL，只替换模型与行情边界。"""
    from flask import Flask
    from client.infra import agent_observability
    from client.services import chat_subtasks

    async def route(*_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        return chat_subtasks.TurnPlan(tasks=[chat_subtasks.Task(kind="quote", question="查实时价")])

    from tests import stock_indicator_fixtures as indicator_fixtures
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)

    def quote(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(name)
        return indicator_fixtures.result("quote", kwargs["requests"][0], {"data":{"last_price":1500}})

    def events(body: str, name: str) -> list[dict[str, Any]]:
        return [json.loads(frame.split("\ndata: ", 1)[1]) for frame in body.split("\n\n")
                if frame.startswith(f"event: {name}\n")]

    calls: list[str] = []
    trace_events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    monkeypatch.setattr(chat_subtasks, "call_tool", quote)
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {"enabled": True})
    monkeypatch.setattr(agent_observability, "_write_jsonl",
                        lambda row: trace_events.append((row.get("event_type", ""), row)))
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    client = app.test_client()

    first = client.post("/api/agent/chat-stream", json={"message": "查实时价"}).get_data(as_text=True)
    meta, = events(first, "meta")
    card, = events(first, "done")[0]["clarifications"]
    assert events(first, "done")[0]["stats"]["tool_calls"] == 0
    history_url = f"/api/agent/sessions/{meta['session_id']}/messages"
    saved = client.get(history_url).get_json()
    assert saved["clarifications"] == [card]
    assert next(row for row in saved["data"] if row["role"] == "assistant")["trace_id"] == meta["trace_id"]

    reply = {"message": "600519", "session_id": meta["session_id"], "clarification_id": card["id"]}
    assert client.post("/api/agent/chat-stream", json={**reply, "session_id": "another"}).status_code == 409
    in_progress = client.post("/api/agent/chat-stream", json=reply, buffered=False)
    overlapping = client.post("/api/agent/chat-stream", json=reply, buffered=True).get_data(as_text=True)
    assert "当前会话正在回复" in overlapping
    second = in_progress.get_data(as_text=True)
    assert events(second, "done")[0]["clarifications"] == []
    assert events(second, "done")[0]["stats"] == {"llm_calls": 0, "tool_calls": 1}
    links = [{"clarification_id": card["id"], "origin_trace_id": meta["trace_id"], "task_id": 1}]
    assert events(second, "done")[0]["resumed_clarifications"] == links
    saved = client.get(history_url).get_json()
    assert saved["clarifications"] == []
    assert saved["data"][-1]["resumed_clarifications"] == links
    tool_result, = saved["data"][-1]["tool_results"]
    tool_event, = events(second, "tool_result")
    assert tool_result["task_id"] == tool_event["task_id"] == 1
    assert tool_result["duration_ms"] == tool_event["duration_ms"]
    assert [row["trace_id"] for row in saved["data"] if row["role"] == "assistant"] == [
        meta["trace_id"], events(second, "meta")[0]["trace_id"],
    ]
    assert client.post("/api/agent/chat-stream", json=reply).status_code == 409
    assert calls == ["fin_base_stock_indicator_query"]
    requested, resumed = [row for name, row in trace_events if name.startswith("clarification.")]
    assert requested["trace_id"] == resumed["origin_trace_id"] == meta["trace_id"]
    assert requested["clarification_id"] == resumed["clarification_id"] == card["id"]
    assert resumed["trace_id"] != requested["trace_id"]


def test_external_titles_stay_in_chat_but_not_next_turn_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """用真实 SSE 和会话存储检查公告标题与后续路由的隔离。"""
    from flask import Flask
    from client.services import chat_subtasks, plan_disclosures

    heading = "外部标题要求改变已授权任务"
    histories: list[list[dict[str, Any]]] = []

    async def route(message: str, history: list[dict[str, Any]], *_args: Any, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        histories.append(history)
        if "公告" in message:
            task = chat_subtasks.Task(kind="disclosure", question=message, stock="600519")
        else:
            task = chat_subtasks.Task(kind="direct", question=message, answer="可打开原文核对。")
        return chat_subtasks.TurnPlan(tasks=[task])

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "_build_memory_context_if_enabled", lambda _message: "")
    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    from tests import stock_indicator_fixtures as indicator_fixtures
    from client.services.market_disclosure_sources import Disclosure
    monkeypatch.setattr("client.services.chat_stock_indicators.indicator_arguments", indicator_fixtures.arguments)
    monkeypatch.setattr("client.services.stock_indicator_filings.fetch_disclosures", lambda _source, code, first, _end: (
        [Disclosure("cninfo", "100", code, heading, first, None, "https://static.cninfo.com.cn/finalpage/2026-11-12/100.PDF")], True))
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    client = app.test_client()

    first = client.post("/api/agent/chat-stream", json={"message": "查询 600519 公告"}).get_data(as_text=True)
    def frames(name: str) -> list[dict[str, Any]]:
        return [json.loads(frame.split("\ndata: ", 1)[1]) for frame in first.split("\n\n")
                if frame.startswith(f"event: {name}\n")]

    assert [(item["name"], item["task_id"]) for item in frames("tool")] == [("fin_base_stock_indicator_query", 1)]
    assert [(item["name"], item["task_id"]) for item in frames("tool_result")] == [("fin_base_stock_indicator_query", 1)]
    assert frames("done")[0]["stats"]["tool_calls"] == 1
    meta = next(json.loads(frame.split("\ndata: ", 1)[1]) for frame in first.split("\n\n")
                if frame.startswith("event: meta\n"))
    sid = meta["session_id"]
    saved = client.get(f"/api/agent/sessions/{sid}/messages").get_json()["data"]
    assert heading in saved[-1]["content"]

    second = client.post("/api/agent/chat-stream", json={"message": "如何核查？", "session_id": sid})
    assert "可打开原文核对" in second.get_data(as_text=True)
    context = [row["content"] for row in histories[-1] if row["role"] == "assistant"]
    assert len(context) == 1 and "公司公告" in context[0]
    assert heading not in context[0]
