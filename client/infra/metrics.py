"""
Prometheus 指标模块

为 Agent 层提供运行时指标收集：
- Agent 请求量 / 延迟
- LLM 调用量 / 延迟 / Token 消耗
- 工具调用量 / 延迟 / 成功率

降级策略：prometheus_client 未安装时降级为 NoOp，不影响业务。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any, Generator

if TYPE_CHECKING:
    from prometheus_client.core import Metric

logger = logging.getLogger(__name__)

# ── 指标定义（延迟初始化） ──

_AGENT_REQUESTS = None
_AGENT_DURATION = None
_AGENT_TOOL_CALLS = None
_AGENT_LLM_CALLS = None
_AGENT_ROUNDS = None
_LLM_REQUESTS = None
_LLM_TOKENS = None
_LLM_LATENCY = None
_LLM_USAGE_MISSING = None
_LLM_BREAKER_OPEN = None
_TOOL_EXECUTIONS = None
_TOOL_DURATION = None

_metrics_available = False
_scrape_lock = Lock()
_scrape: dict[str, Any] = {"status": "waiting", "last_success_at": None,
                           "last_failure_at": None, "failed_scrapes": 0}

#: 指标首次初始化成功的时刻（epoch 秒）。spec 92 §2.3：进程内 Histogram 是**自此刻起累计**，
#: 分位查询接口必须把该时刻如实回传（`since` / `since_ts`），避免调用方把「启动至今」
#: 误读成「最近 N 分钟」。从未初始化时为 None —— **不编造时间**。
METRICS_START_TS: float | None = None


class _ExecutionEvidenceCollector:
    """采集时读取现有核心归档计数，指标出口与事务写入互不等待。"""

    def collect(self) -> Iterator[Metric]:
        from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

        from client.infra.execution_evidence import write_health

        health = write_health()
        for name, description in (
            ("write_failures", "核心证据写入失败次数"),
            ("duplicate_events", "已去重的证据事件数"),
            ("integrity_failures", "证据正文完整性错误次数"),
            ("missing_parents", "确认缺少父节点的证据节点数"),
        ):
            yield CounterMetricFamily("qtrader_evidence_" + name, description, value=health[name])
        yield GaugeMetricFamily("qtrader_evidence_pending_writes", "未完成的证据写入数", value=health["pending"])
        if health["last_write_ms"] is not None:
            yield GaugeMetricFamily("qtrader_evidence_last_commit_seconds", "最近一次证据提交的等待时间",
                                    value=health["last_write_ms"] / 1000)


class _DailyPublicationCollector:
    """独立采集交易日覆盖和复盘归档，每分钟核查一次，不在指标注册时访问数据库。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._expires = 0.0
        self._status: tuple[bool, bool] | None = None

    def describe(self) -> Iterator[Metric]:
        from prometheus_client.core import GaugeMetricFamily

        yield GaugeMetricFamily("qtrader_daily_publication_verified", "日线覆盖和复盘归档是否可核验")
        yield GaugeMetricFamily("qtrader_daily_coverage_ready", "截至计划导入时刻最近应到交易日的日线是否达标")
        yield GaugeMetricFamily("qtrader_review_archive_pending", "应复盘交易日日线已达标且仍缺归档")

    def collect(self) -> Iterator[Metric]:
        from client.services.data_gap_alert import daily_publication_status

        with self._lock:
            if time.monotonic() >= self._expires:
                try:
                    self._status = daily_publication_status(datetime.now(UTC))
                except Exception as exc:
                    logger.warning("日线和复盘时效核验失败：%s", exc)
                    self._status = None
                self._expires = time.monotonic() + 60
            status = self._status
        verified, ready, pending = self.describe()
        verified.add_metric([], int(status is not None))
        yield verified
        if status is not None:
            ready.add_metric([], int(status[0]))
            pending.add_metric([], int(status[1]))
            yield ready
            yield pending


def setup_metrics() -> bool:
    """初始化 Prometheus 指标（幂等）。

    Returns:
        True 表示指标可用，False 表示降级
    """
    global _metrics_available, METRICS_START_TS
    if _metrics_available:
        return True

    try:
        from prometheus_client import Counter, Gauge, Histogram, REGISTRY

        global _AGENT_REQUESTS, _AGENT_DURATION
        global _AGENT_TOOL_CALLS, _AGENT_LLM_CALLS, _AGENT_ROUNDS
        global _LLM_REQUESTS, _LLM_TOKENS, _LLM_LATENCY
        global _LLM_USAGE_MISSING, _LLM_BREAKER_OPEN
        global _TOOL_EXECUTIONS, _TOOL_DURATION

        _AGENT_REQUESTS = Counter(
            "qtrader_agent_requests_total",
            "Agent 对话请求总数",
            ["session_type"],
        )
        _AGENT_DURATION = Histogram(
            "qtrader_agent_request_duration_seconds",
            "Agent 对话端到端延迟（秒）",
            buckets=[0.5, 1, 2, 5, 10, 30, 60, 120],
        )
        _AGENT_TOOL_CALLS = Counter(
            "qtrader_agent_tool_calls_total",
            "每次对话实际发生的工具调用数",
        )
        _AGENT_LLM_CALLS = Counter(
            "qtrader_agent_llm_calls_total",
            "每次对话实际发生的 LLM 调用数",
        )
        _AGENT_ROUNDS = Histogram(
            "qtrader_agent_rounds",
            "每次对话的 LLM 调用轮次分布",
            buckets=[1, 2, 3, 5, 8, 13, 21, 34],
        )
        _LLM_REQUESTS = Counter(
            "qtrader_llm_requests_total",
            "LLM 请求总数",
            ["model", "status"],
        )
        _LLM_TOKENS = Counter(
            "qtrader_llm_token_usage_total",
            "LLM Token 消耗",
            ["model", "direction"],
        )
        _LLM_LATENCY = Histogram(
            "qtrader_llm_latency_seconds",
            "LLM 单次请求延迟（秒）",
            ["model"],
            buckets=[0.5, 1, 2, 5, 10, 30],
        )
        _LLM_USAGE_MISSING = Counter(
            "qtrader_llm_usage_missing_total",
            "模型响应未返回 usage 的次数（token 无法计入成本）",
            ["model"],
        )
        _LLM_BREAKER_OPEN = Gauge(
            "qtrader_llm_breaker_open",
            "LLM 熔断器是否为 OPEN（1=是）",
        )
        _TOOL_EXECUTIONS = Counter(
            "qtrader_tool_executions_total",
            "工具执行总数",
            ["tool_name", "status"],
        )
        _TOOL_DURATION = Histogram(
            "qtrader_tool_execution_duration_seconds",
            "工具执行延迟（秒）",
            ["tool_name"],
            buckets=[0.1, 0.5, 1, 5, 10, 30, 60],
        )

        REGISTRY.register(_ExecutionEvidenceCollector())
        REGISTRY.register(_DailyPublicationCollector())
        _metrics_available = True
        METRICS_START_TS = time.time()
        logger.info("[METRICS] Prometheus 指标已初始化")
        return True

    except ImportError:
        logger.warning(
            "[METRICS] prometheus_client 未安装，指标收集已降级。"
            "安装: pip install prometheus-client"
        )
        return False


def is_available() -> bool:
    """检查指标是否可用"""
    return _metrics_available


# ── Agent 指标 ──

def record_agent_request(session_type: str = "continue") -> None:
    """记录一次 Agent 请求"""
    if _AGENT_REQUESTS:
        _AGENT_REQUESTS.labels(session_type=session_type).inc()


@contextmanager
def track_agent_duration() -> Generator[None, None, None]:
    """跟踪 Agent 端到端延迟"""
    start = time.monotonic()
    try:
        yield
    finally:
        if _AGENT_DURATION:
            elapsed = time.monotonic() - start
            _AGENT_DURATION.observe(elapsed)


# ── LLM 指标 ──

def record_llm_request(model: str, status: str = "success") -> None:
    """记录一次 LLM 请求"""
    if _LLM_REQUESTS:
        _LLM_REQUESTS.labels(model=model, status=status).inc()


def record_llm_tokens(model: str, input_tokens: int, output_tokens: int) -> None:
    """记录 LLM Token 消耗"""
    if _LLM_TOKENS:
        _LLM_TOKENS.labels(model=model, direction="input").inc(input_tokens)
        _LLM_TOKENS.labels(model=model, direction="output").inc(output_tokens)


@contextmanager
def track_llm_latency(model: str) -> Generator[None, None, None]:
    """跟踪 LLM 单次延迟"""
    start = time.monotonic()
    try:
        yield
    finally:
        if _LLM_LATENCY:
            elapsed = time.monotonic() - start
            _LLM_LATENCY.labels(model=model).observe(elapsed)


def record_llm_latency(model: str, seconds: float) -> None:
    """记录一次已完成的 LLM 调用延迟（事件驱动路径用，spec 92 §3 路径 A）

    与 `track_llm_latency` 的区别：调用方拿到的已经是耗时，不需要再包一层上下文。
    """
    if _LLM_LATENCY and seconds is not None and seconds >= 0:
        _LLM_LATENCY.labels(model=model).observe(float(seconds))


def record_usage_missing(model: str) -> None:
    """记录一次「响应未返回 usage」（流式调用常见，禁止用 0 冒充 token）"""
    if _LLM_USAGE_MISSING:
        _LLM_USAGE_MISSING.labels(model=model).inc()


# ── 工具指标 ──

def record_tool_execution(tool_name: str, success: bool) -> None:
    """记录一次工具执行"""
    if _TOOL_EXECUTIONS:
        status = "success" if success else "error"
        _TOOL_EXECUTIONS.labels(tool_name=tool_name, status=status).inc()


@contextmanager
def track_tool_duration(tool_name: str) -> Generator[None, None, None]:
    """跟踪工具执行延迟"""
    start = time.monotonic()
    try:
        yield
    finally:
        if _TOOL_DURATION:
            elapsed = time.monotonic() - start
            _TOOL_DURATION.labels(tool_name=tool_name).observe(elapsed)


def record_tool_latency(tool_name: str, seconds: float) -> None:
    """记录一次已完成的工具执行延迟（事件驱动路径用）"""
    if _TOOL_DURATION and seconds is not None and seconds >= 0:
        _TOOL_DURATION.labels(tool_name=tool_name).observe(float(seconds))


def record_agent_conversation(tool_calls: int, llm_calls: int) -> None:
    """记录一次对话结束时的调度侧事实（工具数 / LLM 轮次）

    这两个数来自 supervisor 的 done.stats，与事件侧独立采集的 LLM/工具调用
    可互相校验：若长期不一致，说明事件订阅漏采（例如框架内部工具未发事件）。
    """
    if _AGENT_TOOL_CALLS and tool_calls >= 0:
        _AGENT_TOOL_CALLS.inc(int(tool_calls))
    if _AGENT_LLM_CALLS and llm_calls >= 0:
        _AGENT_LLM_CALLS.inc(int(llm_calls))
    if _AGENT_ROUNDS and llm_calls >= 0:
        _AGENT_ROUNDS.observe(int(llm_calls))


def set_llm_breaker_open(is_open: bool) -> None:
    """更新 LLM 熔断器状态 gauge。"""
    if _LLM_BREAKER_OPEN:
        _LLM_BREAKER_OPEN.set(1 if is_open else 0)


def get_metrics_text() -> bytes:
    """获取 Prometheus 格式的指标文本（供 /metrics 端点使用）"""
    if not _metrics_available:
        return b"# metrics unavailable (prometheus_client not installed)\n"
    from prometheus_client import generate_latest

    try:
        result = generate_latest()
    except Exception:
        with _scrape_lock:
            _scrape.update(status="failed", last_failure_at=datetime.now(UTC))
            _scrape["failed_scrapes"] += 1
        raise
    with _scrape_lock:
        _scrape.update(status="ok", last_success_at=datetime.now(UTC))
    return result


def scrape_health() -> dict[str, Any]:
    """报告本进程指标初始化和实际生成的结果。"""
    with _scrape_lock:
        return {**_scrape, "initialized": _metrics_available,
                "status": _scrape["status"] if _metrics_available else "unavailable"}
