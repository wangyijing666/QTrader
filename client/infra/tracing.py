"""
OpenTelemetry 追踪模块

为 Agent 层提供全链路追踪能力：
- agent.conversation  — 一次完整对话
- agent.llm_inference  — LLM 单次调用
- agent.tool_execution — 工具单次执行
- agent.stock_mention  — 股票提及解析

降级策略：OTel 初始化失败时降级为 NoOp tracer，不影响业务。
"""
from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any, Generator

from opentelemetry import trace

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

logger = logging.getLogger(__name__)

# ── 全局状态 ──

_tracer = None
_initialized = False
_export_lock = Lock()
_export_health: dict[str, Any] = {
    "status": "uninitialized", "successful_batches": 0, "failed_batches": 0,
    "last_success_at": None, "last_failure_at": None,
}


def otlp_health() -> dict[str, Any]:
    """返回实际 OTLP 批次状态，配置成功与发送成功分别可见。"""
    with _export_lock:
        return dict(_export_health)


def _monitor_otlp(endpoint: str) -> SpanExporter:
    """在现有批处理器的导出结果边界计数。"""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import SpanExportResult

    class ObservedOtlpExporter(OTLPSpanExporter):
        def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
            try:
                result = super().export(spans)
            except Exception:
                result = SpanExportResult.FAILURE
            now = datetime.now(UTC)
            with _export_lock:
                if result is SpanExportResult.SUCCESS:
                    _export_health["status"] = "ok"
                    _export_health["successful_batches"] += 1
                    _export_health["last_success_at"] = now
                else:
                    _export_health["status"] = "failed"
                    _export_health["failed_batches"] += 1
                    _export_health["last_failure_at"] = now
            if result is not SpanExportResult.SUCCESS:
                logger.warning("[TRACING] OTLP 批次导出失败")
            return result

    return ObservedOtlpExporter(endpoint=endpoint)


def setup_tracing(
    service_name: str = "qtrader-agent",
    endpoint: str | None = None,
    sample_rate: float = 1.0,
) -> Any:
    """初始化 OpenTelemetry 追踪（幂等）。

    Args:
        service_name: 服务名称，出现在 span 的 service.name 属性中
        endpoint: OTLP collector 端点，如 http://localhost:4318/v1/traces
                  为 None 时从环境变量 OTEL_EXPORTER_OTLP_ENDPOINT 读取
        sample_rate: 采样率 0.0~1.0，1.0 表示全量采集

    Returns:
        tracer 实例（失败时返回 NoOp tracer）
    """
    global _tracer, _initialized
    if _initialized:
        return _tracer
    _initialized = True

    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

        resource = Resource.create({"service.name": service_name})
        sampler = TraceIdRatioBased(sample_rate)
        provider = TracerProvider(resource=resource, sampler=sampler)

        # 尝试 OTLP exporter
        resolved_endpoint = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        if resolved_endpoint:
            try:
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                with _export_lock:
                    _export_health["status"] = "waiting"
                provider.add_span_processor(BatchSpanProcessor(_monitor_otlp(resolved_endpoint)))
                logger.info("[TRACING] OTLP 导出器已配置")
            except ImportError:
                with _export_lock:
                    _export_health["status"] = "unavailable"
                logger.warning(
                    "[TRACING] opentelemetry-exporter-otlp 未安装，"
                    "span 将仅输出到控制台"
                )
                _add_console_exporter(provider)
        else:
            # 无 OTLP endpoint 时输出到控制台（开发环境）
            _add_console_exporter(provider)
            with _export_lock:
                _export_health["status"] = "local"

        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer(service_name)
        logger.info("[TRACING] OpenTelemetry 追踪已初始化: service=%s", service_name)
        return _tracer

    except ImportError:
        with _export_lock:
            _export_health["status"] = "unavailable"
        logger.warning(
            "[TRACING] opentelemetry 未安装，降级为 NoOp tracer。"
            "安装: pip install opentelemetry-api opentelemetry-sdk"
        )
        _tracer = trace.get_tracer(service_name) if _tracer is None else _tracer
        return _tracer
    except Exception as error:
        with _export_lock:
            _export_health["status"] = "unavailable"
        logger.warning("[TRACING] 追踪初始化失败 type=%s", type(error).__name__)
        _tracer = trace.get_tracer(service_name)
        return _tracer


def _add_console_exporter(provider: Any) -> None:
    """添加控制台 span 输出（开发调试用）"""
    try:
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor

        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    except ImportError:
        pass


def get_tracer() -> Any:
    """获取全局 tracer（未初始化时自动降级为 NoOp）"""
    global _tracer, _initialized
    if not _initialized:
        setup_tracing()
    return _tracer


@contextmanager
def trace_span(
    name: str,
    attributes: dict[str, Any] | None = None,
) -> Generator[Any, None, None]:
    """便捷的 span 上下文管理器。

    用法::

        with trace_span("tool_execution", {"tool_name": "get_quote"}):
            result = do_something()
    """
    tracer = get_tracer()
    if tracer is None:
        yield None
        return
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for k, v in attributes.items():
                span.set_attribute(k, v if isinstance(v, (str, int, float, bool)) else str(v))
        yield span
