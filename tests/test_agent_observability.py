"""Agent 运行时可观测测试（事件解析 / 指标 / 去重 / trace）

覆盖 2026-10-20 探针确认过的字段口径：
- 模型名在 `request.request_options.model`（框架 telemetry.model 恒为 null）
- usage 在 `model.meta`，缺失时记 usage_missing，不得用 0 冒充
- 工具耗时用 action.started → action.completed 的间隔
- 没有 model.requesting 的 response 是 action loop 合成事件，不算真实调用
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from prometheus_client import REGISTRY

pytestmark = pytest.mark.unit

from client.infra import agent_observability as obs
from client.infra import metrics


def _run(event) -> None:
    """项目未安装 pytest-asyncio，同步用例里直接跑事件处理"""
    asyncio.run(obs.handle_event(event))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """每个用例：清空模块状态、关闭 JSONL、屏蔽真实 OTel span"""
    metrics.setup_metrics()
    obs.reset_for_tests()
    obs._config = {
        "enabled": True,
        "jsonl": False,
        "dir": str(tmp_path / "agent_events"),
        "default_model": "default-model",
    }
    monkeypatch.setattr(obs, "_start_span", lambda *a, **k: None)
    monkeypatch.setattr(obs, "_end_span", lambda *a, **k: None)
    monkeypatch.setattr(obs, "_annotate_span", lambda *a, **k: None)
    yield
    obs.reset_for_tests()


def _event(event_type: str, payload: dict, *, response_id: str | None = None,
           agent_name: str = "agent-1", root_run_id: str = "root-1",
           timestamp: int = 1_700_000_000_000):
    run = SimpleNamespace(
        run_id="run-1",
        root_run_id=root_run_id,
        parent_run_id=None,
        run_kind="model_request",
        agent_name=agent_name,
        session_id=None,
        response_id=response_id,
        execution_id="exec-1",
    )
    return SimpleNamespace(
        event_type=event_type,
        payload=payload,
        run=run,
        timestamp=timestamp,
        source="test",
        level="INFO",
        message="",
        meta={},
        error=None,
    )


def _sample(name: str, labels: dict) -> float:
    value = REGISTRY.get_sample_value(name, labels)
    return float(value or 0.0)


# ══════════════════════════════════════════════════════════════════
# 字段提取
# ══════════════════════════════════════════════════════════════════

class TestExtractModelName:

    def test_request_options_is_primary_source(self):
        payload = {"request": {"request_options": {"model": "deepseek-v4.1-flash"}}}
        assert obs.extract_model_name(payload) == "deepseek-v4.1-flash"

    def test_falls_back_to_telemetry(self):
        payload = {"model_request_telemetry": {"model": "telemetry-model"}}
        assert obs.extract_model_name(payload) == "telemetry-model"

    def test_falls_back_to_default(self):
        assert obs.extract_model_name({}, "default-x") == "default-x"

    def test_unknown_when_nothing_available(self):
        assert obs.extract_model_name({}) == "unknown"

    def test_request_options_wins_over_telemetry_null(self):
        payload = {
            "model_request_telemetry": {"model": None},
            "request": {"request_options": {"model": "real-model"}},
        }
        assert obs.extract_model_name(payload) == "real-model"


class TestExtractUsage:

    def test_prompt_completion_tokens(self):
        payload = {"model_request_telemetry": {"usage": {
            "prompt_tokens": 100, "completion_tokens": 20}}}
        assert obs.extract_usage(payload) == (100, 20)

    def test_input_output_tokens(self):
        payload = {"model_request_telemetry": {"usage": {
            "input_tokens": 7, "output_tokens": 3}}}
        assert obs.extract_usage(payload) == (7, 3)

    def test_meta_usage_path(self):
        payload = {"meta": {"usage": {"prompt_tokens": 5, "completion_tokens": 2}}}
        assert obs.extract_usage(payload) == (5, 2)

    def test_missing_returns_none_not_zero(self):
        assert obs.extract_usage({"model_request_telemetry": {"usage": None}}) is None
        assert obs.extract_usage({}) is None

    def test_zero_tokens_is_not_missing(self):
        payload = {"model_request_telemetry": {"usage": {
            "prompt_tokens": 0, "completion_tokens": 0}}}
        assert obs.extract_usage(payload) == (0, 0)


class TestExtractAction:

    def test_duration_seconds(self):
        payload = {"model_request_telemetry": {"duration_ms": 1500}}
        assert obs.extract_duration_ms(payload) == 1.5

    def test_action_success_from_record(self):
        payload = {"record": {"success": True, "status": "success"}}
        assert obs.extract_action_success(payload) == (True, "success")

    def test_action_failure_status_only(self):
        payload = {"record": {"status": "blocked"}}
        assert obs.extract_action_success(payload) == (False, "blocked")


# ══════════════════════════════════════════════════════════════════
# 指标写入
# ══════════════════════════════════════════════════════════════════

class TestModelEvents:

    def test_requesting_maps_response_to_model(self):
        _run(_event("model.requesting", {
            "response_id": "r1",
            "request": {"request_options": {"model": "m1"}},
        }))
        # model.meta 自身没有 requester 配置，必须靠映射回查
        _run(_event("model.meta", {
            "response_id": "r1",
            "model_request_telemetry": {"usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        }))
        assert _sample("qtrader_llm_token_usage_total",
                       {"model": "m1", "direction": "input"}) == 10
        assert _sample("qtrader_llm_token_usage_total",
                       {"model": "m1", "direction": "output"}) == 2

    def test_duplicate_meta_counted_once(self):
        _run(_event("model.requesting", {
            "response_id": "r1",
            "request": {"request_options": {"model": "default-model"}},
        }, response_id="r1"))
        payload = {"response_id": "r1",
                   "model_request_telemetry": {"usage": {"prompt_tokens": 10,
                                                         "completion_tokens": 2}}}
        _run(_event("model.meta", payload, response_id="r1"))
        _run(_event("model.meta", payload, response_id="r1"))
        assert _sample("qtrader_llm_token_usage_total",
                       {"model": "default-model", "direction": "input"}) == 10

    def test_missing_usage_increments_counter(self):
        _run(_event("model.requesting", {
            "response_id": "r-missing",
            "request": {"request_options": {"model": "default-model"}},
        }, response_id="r-missing"))
        _run(_event("model.meta", {
            "response_id": "r-missing",
            "model_request_telemetry": {"usage": None},
        }, response_id="r-missing"))
        assert _sample("qtrader_llm_usage_missing_total",
                       {"model": "default-model"}) == 1

    def test_latency_counted_once_across_status_and_completed(self):
        _run(_event("model.requesting", {
            "response_id": "r1",
            "request": {"request_options": {"model": "default-model"}},
        }, response_id="r1"))
        payload = {"response_id": "r1",
                   "model_request_telemetry": {"duration_ms": 2000}}
        _run(_event("model.status", payload, response_id="r1"))
        _run(_event("model.completed", payload, response_id="r1"))
        assert _sample("qtrader_llm_latency_seconds_count",
                       {"model": "default-model"}) == 1

    def test_failed_event_records_error_request(self):
        _run(_event("model.failed", {
            "response_id": "r-fail",
            "model_request_telemetry": {"model": "m-fail"},
        }, response_id="r-fail"))
        assert _sample("qtrader_llm_requests_total",
                       {"model": "m-fail", "status": "error"}) == 1

    def test_synthetic_response_not_counted_as_llm_call(self):
        """没有 model.requesting 的 response 是 action loop 合成事件"""
        _run(_event("model.meta", {
            "response_id": "synthetic",
            "meta": {"action_response_delivery": "direct"},
        }, response_id="synthetic"))
        assert obs.stats()["llm_calls"] == 0
        assert obs.stats()["llm_usage_missing"] == 0


class TestTTFT:

    def _stream(self, response_id: str, ts_ms: int):
        return _event("model.streaming", {
            "response_id": response_id, "delta": "x",
        }, response_id=response_id, timestamp=ts_ms)

    def test_ttft_recorded_once(self):
        from client.infra.metrics_window import store

        store.clear()
        now_ms = int(time.time() * 1000)
        _run(_event("model.requesting", {
            "response_id": "r-ttft",
            "request": {"request_options": {"model": "m-ttft"}},
        }, response_id="r-ttft", timestamp=now_ms - 5000))
        event = self._stream("r-ttft", now_ms)
        asyncio.run(obs.handle_stream_event(event))
        asyncio.run(obs.handle_stream_event(event))
        payload = store.query("ttft", "5m")
        assert payload["count"] == 1
        assert abs(payload["p95"] - 5.0) < 1e-9
        store.clear()

    def test_streaming_without_requesting_is_ignored(self):
        from client.infra.metrics_window import store

        store.clear()
        now_ms = int(time.time() * 1000)
        asyncio.run(obs.handle_stream_event(self._stream("unknown", now_ms)))
        assert store.query("ttft", "5m")["count"] == 0


class TestActionEvents:

    def test_framework_quote_records_only_replay_evidence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows: list[dict] = []
        monkeypatch.setattr(obs, "_write_jsonl", rows.append)
        monkeypatch.setattr(metrics, "record_tool_execution", lambda **kwargs: None)
        monkeypatch.setattr(metrics, "record_tool_latency", lambda **kwargs: None)
        _run(_event("action.started", {
            "action_name": "get_market_quote", "command_index": 0,
            "command": {"action_input": {"code": "600519", "private_note": "不归档的输入"}},
        }))
        _run(_event("action.completed", {
            "action_name": "get_market_quote", "record_index": 0,
            "record": {"success": True, "result": {"data": {
                "last_price": 1435.26, "as_of": "2026-11-13 15:00:00", "private_note": "不归档的结果",
            }}},
        }))
        assert rows[0]["tool_input"] == {"code": "600519"}
        assert rows[1]["tool_output"] == {"last_price": 1435.26, "as_of": "2026-11-13 15:00:00"}
        assert "不归档" not in json.dumps(rows, ensure_ascii=False)

    def test_framework_business_error_retains_reason_and_fails_span(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows: list[dict] = []
        monkeypatch.setattr(obs, "_write_jsonl", rows.append)
        _run(_event("action.completed", {
            "action_name": "get_market_quote",
            "record": {"success": True, "result": {"error": "标的不匹配", "reason_code": "quote_symbol_mismatch"}},
        }))
        assert rows[0]["success"] is False
        assert rows[0]["error_kind"] == "quote_symbol_mismatch"
        assert rows[0]["failure_reason"] == "标的不匹配"

    def test_model_failure_keeps_exception_type_without_raw_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows: list[dict] = []
        monkeypatch.setattr(obs, "_write_jsonl", rows.append)
        event = _event("model.request_failed", {"response_id": "failed"}, response_id="failed")
        event.error = SimpleNamespace(type="TimeoutError", message="不归档的请求正文")
        _run(event)
        assert rows[0]["error_kind"] == "TimeoutError"
        assert "不归档" not in json.dumps(rows, ensure_ascii=False)

    def test_tool_success_and_duration(self) -> None:
        labels = {"tool_name": "get_market_quote"}
        success_labels = {**labels, "status": "success"}
        before_calls = _sample("qtrader_tool_executions_total", success_labels)
        before_duration = _sample("qtrader_tool_execution_duration_seconds_count", labels)
        _run(_event("action.started", {
            "action_name": "get_market_quote", "command_index": 0}, root_run_id="root-1"))
        _run(_event("action.completed", {
            "action_name": "get_market_quote", "record_index": 0,
            "record": {"success": True, "status": "success"},
        }, root_run_id="root-1"))
        assert _sample("qtrader_tool_executions_total", success_labels) == before_calls + 1
        assert _sample("qtrader_tool_execution_duration_seconds_count", labels) == before_duration + 1
        assert obs.stats()["tool_calls"] == 1

    def test_tool_failure_counted(self):
        _run(_event("action.completed", {
            "action_name": "place_order", "record_index": 0,
            "record": {"success": False, "status": "blocked"},
        }))
        assert _sample("qtrader_tool_executions_total",
                       {"tool_name": "place_order", "status": "error"}) == 1
        assert obs.stats()["tool_failures"] == 1

    def test_completed_without_started_still_records(self):
        """事件可能从中间开始订阅：缺 started 也要记成功/失败，只是没有耗时"""
        _run(_event("action.completed", {
            "action_name": "get_kline", "record_index": 0,
            "record": {"success": True},
        }))
        assert _sample("qtrader_tool_executions_total",
                       {"tool_name": "get_kline", "status": "success"}) == 1


class TestToolResultStorage:
    """工具返回正文落明细表（spec 93 §2.5.3：评测断言的唯一事实源）"""

    def setup_method(self):
        from client.infra.metrics_window import store

        store.clear()

    def teardown_method(self):
        from client.infra.metrics_window import store

        store.clear()

    def test_result_text_persisted_with_trace(self):
        from client.infra.metrics_window import store

        obs.begin_trace(session_id="s1", trace_id="t-obs")
        _run(_event("action.completed", {
            "action_name": "review_signal", "record_index": 0,
            "record": {"success": True,
                       "result": {"data": {"verdict": "strong", "score": 82}}},
        }))
        rows = store.fetch_tool_calls_by_trace("t-obs")
        assert len(rows) == 1
        payload = json.loads(rows[0]["result_text"])
        assert payload["data"]["verdict"] == "strong"
        assert payload["data"]["score"] == 82

    def test_credentials_redacted_before_storage(self):
        from client.infra.metrics_window import store

        obs.begin_trace(session_id="s1", trace_id="t-redact")
        _run(_event("action.completed", {
            "action_name": "web_search", "record_index": 0,
            "record": {"success": True,
                       "result": {"api_key": "sk-abcdefghijklmnop",
                                  "contact": "13812345678"}},
        }))
        text = store.fetch_tool_calls_by_trace("t-redact")[0]["result_text"]
        assert "sk-abcdefghijklmnop" not in text
        assert "13812345678" not in text
        assert "<redacted>" in text

    def test_long_result_truncated_with_marker(self):
        from client.app.chat_budget import tool_result_limit

        long_text = "x" * (tool_result_limit() + 500)
        text = obs._tool_result_for_storage({"result": {"blob": long_text}})
        assert len(text) < tool_result_limit() + 500
        assert '"_truncated": true' in text.replace("True", "true")

    def test_missing_result_is_empty(self):
        assert obs._tool_result_for_storage({}) == ""
        assert obs._tool_result_for_storage({"result": None}) == ""

    def test_non_serializable_result_falls_back_to_str(self):
        text = obs._tool_result_for_storage({"result": {"obj": object()}})
        assert "object" in text


# ══════════════════════════════════════════════════════════════════
# trace 生命周期
# ══════════════════════════════════════════════════════════════════

class TestTrace:

    def test_conversation_span_is_active_until_trace_finishes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider

        tracer = TracerProvider().get_tracer("eval-test")
        root = tracer.start_span("chat")
        previous = trace.get_current_span()
        monkeypatch.setattr(obs, "_start_span", lambda *args: root)
        monkeypatch.setattr(obs.window_store, "record_conversation", lambda **kwargs: None)

        obs.begin_trace(trace_id="otel-test")
        try:
            with tracer.start_as_current_span("supervisor") as child:
                assert child.get_span_context().trace_id == root.get_span_context().trace_id
                assert child.parent.span_id == root.get_span_context().span_id
        finally:
            obs.finish_trace()
            root.end()
        assert trace.get_current_span() is previous

    def test_host_tool_is_correlated_in_metrics_and_trace_tree(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.infra.trace_tree import build_tree

        rows: list[dict] = []
        stored: list[dict] = []
        monkeypatch.setattr(obs, "_write_jsonl", rows.append)
        monkeypatch.setattr(obs.window_store, "record_tool_call", lambda **row: stored.append(row))
        obs.begin_trace(session_id="s1", trace_id="trace-host")

        obs.record_host_tool("get_market_quote", task_id=2, started_at=1_700_000_000.0,
                             duration_ms=125, success=False, result={"error": "行情源未就绪"},
                             failure_reason="行情源未就绪", error_kind="tool_error",
                             arguments={"code": "600519", "password": "不得写入"},
                             evidence={"outcome": "failed"})

        assert stored[0]["trace_id"] == "trace-host"
        assert json.loads(stored[0]["result_text"]) == {"error": "行情源未就绪"}
        assert rows[-1]["event_type"] == "action.failed"
        assert rows[-1]["failure_reason"] == "行情源未就绪"
        assert obs.current_trace()["tool_calls"] == 1
        root = build_tree("trace-host", events=rows)["root"]
        host = root["children"][0]
        tool = host["children"][0]
        assert (tool["name"], tool["duration_ms"], tool["status"]) == ("get_market_quote", 125, "error")
        assert host["parent_id"] == root["span_id"] and not host.get("orphan")
        assert tool["events"][0]["input"] == {"code": "600519"}
        assert tool["events"][1]["error_kind"] == "tool_error"
        assert "不得写入" not in str(rows)

    def test_begin_and_current(self):
        trace_id = obs.begin_trace(session_id="s1", trace_id="t1", is_new=True)
        assert trace_id == "t1"
        ctx = obs.current_trace()
        assert ctx["trace_id"] == "t1"
        assert ctx["session_id"] == "s1"

    def test_finish_resets_context(self):
        obs.begin_trace(session_id="s1", trace_id="t1")
        obs.finish_trace(final_text="hello", llm_calls=2, tool_calls=1)
        assert obs.current_trace() is None

    def test_finish_records_conversation_metrics(self):
        obs.begin_trace(session_id="s1", trace_id="t1")
        before_tools = _sample("qtrader_agent_tool_calls_total", {})
        before_llm = _sample("qtrader_agent_llm_calls_total", {})
        obs.finish_trace(final_text="hello", llm_calls=3, tool_calls=2)
        assert _sample("qtrader_agent_tool_calls_total", {}) == before_tools + 2
        assert _sample("qtrader_agent_llm_calls_total", {}) == before_llm + 3

    def test_finish_records_agent_latency(self):
        from client.infra.metrics_window import store

        store.clear()
        obs.begin_trace(session_id="s1", trace_id="t1")
        obs.finish_trace(final_text="hello", llm_calls=1, tool_calls=0)
        payload = store.query("agent", "5m")
        assert payload["count"] == 1
        assert payload["p95"] is not None
        store.clear()

    def test_finish_writes_summary_jsonl(self, tmp_path):
        obs._config["jsonl"] = True
        obs._config["dir"] = str(tmp_path)
        obs.begin_trace(session_id="s1", trace_id="t1")
        obs.finish_trace(final_text="hello", llm_calls=2, tool_calls=1, outcome="stop")
        files = list(tmp_path.glob("events_*.jsonl"))
        assert len(files) == 1
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        summary = [r for r in rows if r.get("type") == "conversation_summary"][0]
        assert summary["trace_id"] == "t1"
        assert summary["session_id"] == "s1"
        assert summary["llm_calls"] == 2
        assert summary["tool_calls"] == 1
        assert summary["outcome"] == "stop"
        assert obs.load_trace("t1")["summary"] == summary

    def test_finish_without_begin_is_noop(self):
        obs.finish_trace(final_text="x", llm_calls=1, tool_calls=0)
        assert obs.current_trace() is None


# ══════════════════════════════════════════════════════════════════
# 安装 / 配置
# ══════════════════════════════════════════════════════════════════

class TestInstall:

    def test_install_is_idempotent(self):
        assert obs.install() is True
        assert obs.install() is True
        assert obs.is_installed() is True
        obs.uninstall()
        assert obs.is_installed() is False

    def test_disabled_config_does_not_install(self):
        obs._config["enabled"] = False
        assert obs.install() is False
        assert obs.is_installed() is False
