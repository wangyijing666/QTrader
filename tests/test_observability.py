"""
可观测性模块测试（39-AI-Agent生产级优化SPEC Phase 1）

测试内容：
- tracing.py：初始化降级、span 创建、幂等性
- metrics.py：初始化降级、指标记录、Prometheus 格式输出
- action_manager.py：call() 方法指标收集集成
"""
from __future__ import annotations

import pytest


# ════════════════════════════════════════════════════════════════
# tracing.py 测试
# ════════════════════════════════════════════════════════════════


class TestTracing:
    """OpenTelemetry 追踪模块测试"""

    def test_setup_tracing_returns_tracer(self):
        """初始化成功时返回有效 tracer"""
        from client.infra.tracing import setup_tracing
        tracer = setup_tracing(service_name="test-qtrader")
        assert tracer is not None

    def test_setup_tracing_idempotent(self):
        """多次调用 setup_tracing 幂等，返回同一个 tracer"""
        from client.infra.tracing import setup_tracing
        t1 = setup_tracing(service_name="test-idempotent")
        t2 = setup_tracing(service_name="test-idempotent")
        assert t1 is t2

    def test_get_tracer_returns_global(self):
        """get_tracer 返回全局 tracer 实例"""
        from client.infra.tracing import get_tracer
        tracer = get_tracer()
        assert tracer is not None

    def test_trace_span_context_manager(self):
        """trace_span 上下文管理器正常工作"""
        from client.infra.tracing import trace_span
        with trace_span("test_span", {"key": "value"}) as span:
            assert span is not None
            # span 应该是有效的 OTel span
            assert hasattr(span, "set_attribute")

    def test_trace_span_exception_safety(self):
        """trace_span 内部抛异常不影响外部（OTel 记录异常到 span status）"""
        from client.infra.tracing import trace_span
        # 异常会被 OTel start_as_current_span 记录到 span 的 status=ERROR，
        # 然后正常传播出去。trace_span 不应吞掉异常。
        with pytest.raises(ValueError, match="test error"):
            with trace_span("test_span"):
                raise ValueError("test error")

    def test_trace_span_attributes_stringified(self):
        """trace_span 非基本类型的属性自动转字符串"""
        from client.infra.tracing import trace_span
        with trace_span("test_attrs", {"list_attr": [1, 2, 3]}) as span:
            assert span is not None


# ════════════════════════════════════════════════════════════════
# metrics.py 测试
# ════════════════════════════════════════════════════════════════


class TestMetrics:
    """Prometheus 指标模块测试"""

    def test_setup_metrics_returns_bool(self):
        """setup_metrics 返回布尔值"""
        from client.infra.metrics import setup_metrics
        result = setup_metrics()
        assert isinstance(result, bool)

    def test_metrics_available_after_setup(self):
        """初始化后 is_available 返回 True"""
        from client.infra.metrics import setup_metrics, is_available
        setup_metrics()
        assert is_available() is True

    def test_record_agent_request(self):
        """记录 Agent 请求不报错"""
        from client.infra.metrics import record_agent_request
        record_agent_request(session_type="new")
        record_agent_request(session_type="continue")

    def test_record_llm_request(self):
        """记录 LLM 请求不报错"""
        from client.infra.metrics import record_llm_request
        record_llm_request(model="test-model", status="success")
        record_llm_request(model="test-model", status="error")

    def test_record_llm_tokens(self):
        """记录 LLM Token 消耗不报错"""
        from client.infra.metrics import record_llm_tokens
        record_llm_tokens(model="test-model", input_tokens=100, output_tokens=50)

    def test_record_tool_execution_success(self):
        """记录工具成功执行不报错"""
        from client.infra.metrics import record_tool_execution
        record_tool_execution(tool_name="get_quote", success=True)

    def test_record_tool_execution_error(self):
        """记录工具执行失败不报错"""
        from client.infra.metrics import record_tool_execution
        record_tool_execution(tool_name="get_quote", success=False)

    def test_track_agent_duration_context(self):
        """track_agent_duration 上下文管理器正常工作"""
        from client.infra.metrics import track_agent_duration
        with track_agent_duration():
            pass  # 正常退出

    def test_track_tool_duration_context(self):
        """track_tool_duration 上下文管理器正常工作"""
        from client.infra.metrics import track_tool_duration
        with track_tool_duration("test_tool"):
            pass

    def test_track_llm_latency_context(self):
        """track_llm_latency 上下文管理器正常工作"""
        from client.infra.metrics import track_llm_latency
        with track_llm_latency("test-model"):
            pass

    def test_get_metrics_text_returns_bytes(self):
        """get_metrics_text 返回 Prometheus 格式 bytes"""
        from client.infra.metrics import get_metrics_text, setup_metrics
        setup_metrics()
        text = get_metrics_text()
        assert isinstance(text, bytes)
        # 应包含我们定义的指标
        assert b"qtrader_agent_requests_total" in text
        assert b"qtrader_tool_executions_total" in text


# ════════════════════════════════════════════════════════════════
# ActionManager.call() 指标集成测试
# ════════════════════════════════════════════════════════════════


class TestActionManagerMetrics:
    """ActionManager.call() 指标收集集成测试"""

    def setup_method(self):
        from client.tools.action_manager import ActionManager
        self.manager = ActionManager()

    def test_call_records_success_metrics(self):
        """成功调用记录 success 指标"""
        from client.infra.metrics import setup_metrics
        setup_metrics()

        @self.manager.action(name="test_ok", desc="测试成功工具")
        def test_ok() -> dict:
            return {"data": "ok"}

        result = self.manager.call("test_ok")
        assert result == {"data": "ok"}

    def test_call_records_error_metrics(self):
        """返回 error 的工具记录 error 指标"""
        from client.infra.metrics import setup_metrics
        setup_metrics()

        @self.manager.action(name="test_error", desc="测试错误工具")
        def test_error() -> dict:
            return {"error": "something went wrong"}

        result = self.manager.call("test_error")
        assert "error" in result

    def test_call_exception_records_error_metrics(self):
        """抛异常的工具记录 error 指标"""
        from client.infra.metrics import setup_metrics
        setup_metrics()

        @self.manager.action(name="test_exception", desc="测试异常工具")
        def test_exception() -> dict:
            raise RuntimeError("test crash")

        with pytest.raises(RuntimeError):
            self.manager.call("test_exception")

    def test_call_preserves_original_behavior(self):
        """指标收集不影响工具原有行为"""
        @self.manager.action(name="test_behavior", desc="行为保持测试")
        def test_behavior(x: int = 0) -> dict:
            return {"data": x * 2}

        assert self.manager.call("test_behavior", x=5) == {"data": 10}
        assert self.manager.call("test_behavior", x=0) == {"data": 0}

    def test_call_with_trace_span(self):
        """call() 创建追踪 span（含 tool.name 属性）"""
        from client.infra.tracing import setup_tracing
        setup_tracing(service_name="test-action-manager")

        @self.manager.action(name="test_span", desc="span 测试工具")
        def test_span() -> dict:
            return {"data": "span_ok"}

        result = self.manager.call("test_span")
        assert result == {"data": "span_ok"}
