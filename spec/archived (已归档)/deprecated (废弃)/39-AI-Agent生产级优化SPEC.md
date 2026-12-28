# AI Agent 生产级优化 SPEC

- **状态**：deprecated（2026-11-26 已收敛至现行规格）

**归档原因**：本地项目的观测、请求保护、评测和交付分别以 [113](<../../implemented (已实现)/113-Agent全链路执行证据与可观测SPEC.md>)、[106](<../../implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>)、[108](<../../implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>)、[110](<../../implemented (已实现)/110-QTrader本地发布与项目验收SPEC.md>) 为准。早期 Grafana 部署和多环境方案保留作参考，当前验收范围为 Windows 单用户本地发布。

**领域**: ai-agent
**更新于**: 2026-08-31
**负责人**: Claude

---

## 1. 背景 / 目标

本文保留早期分阶段方案。当前产品行为优先查 [Agent 架构导读](../../../docs/Agent架构导读.md)、[106 对话契约](<../../implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>) 和 [评测指南](../../../tests/eval/README.md)；[108 发布门禁](<../../implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>) 与 [110 本地交付](<../../implemented (已实现)/110-QTrader本地发布与项目验收SPEC.md>) 规定后续验收。下文的早期路由与计划生成示例不作为现行入口。

### 1.1 现状

当前 AI Agent 层已具备基本可用性：

- **43 个 Action** 通过 ActionManager 注册，覆盖行情/策略/交易/文件四大域（真源 `tests/test_action_registration.py:39`）
- **SSE 流式输出** 6 种事件类型（meta/tool/tool_result/chunk/mention/done/error）
- **会话持久化** JSONL 存储，支持历史恢复
- **基础安全** 交易二次确认、路径穿越防护、文件白名单
- **基础弹性** 工具超时保护（硬编码）、LLM 502 退避重试一次
- **基础观测** SSE 面板实时展示 + logging 日志

### 1.2 差距分析

对照生产级要求，当前存在以下差距：

| 维度 | 当前状态 | 生产级目标 | 差距 |
|------|---------|-----------|------|
| **可观测性** | 仅 SSE 面板 + logging | OpenTelemetry 全链路追踪 + Prometheus 指标 | 无法定位慢调用/异常链路 |
| **弹性设计** | 硬编码超时 + 单次重试 | 熔断器 + 多级降级 + 可配置重试策略 | LLM 连续故障时系统雪崩 |
| **工具治理** | 43 个工具平铺，无元数据 | 版本管理 + 分类标签 + 速率限制 + 健康检查 | 工具膨胀后无法治理 |
| **配置管理** | 超时/重试硬编码在代码中 | 集中配置 + 环境隔离 + 热更新 | 改参数需改代码重新部署 |
| **监控告警** | 无 | Prometheus 指标 + Grafana 仪表盘 + 异常告警 | 线上问题靠人肉排查 |
| **Agent 行为测试** | 无 | 工具选择准确率 + 推理质量评估 + 边界测试 | Agent 改动无质量门禁 |

### 1.3 目标

将 AI Agent 层从"能用"提升到"生产可用"，具体指标：

- **可观测性**：任意一次 Agent 对话可完整回溯（LLM 推理 → 工具调用 → 返回结果），端到端延迟有 P50/P95/P99 统计
- **弹性**：LLM 连续故障 5 次后自动熔断，30s 后半开恢复；工具执行失败有分级重试策略
- **工具治理**：每个工具带版本号、分类、速率限制、健康状态；新增工具有注册审计
- **配置集中**：超时/重试/限流/模型参数全部从配置读取，改配置不改代码
- **监控可视化**：Grafana 仪表盘展示 Agent QPS、延迟分布、Token 用量、工具成功率
- **行为测试**：Agent 改动前必须通过工具选择测试 + 边界测试，作为 CI 门禁

---

## 2. 契约（对外行为）

### 2.1 Phase 1：可观测性（OpenTelemetry）

#### 2.1.1 追踪（Tracing）

**目标**：每次 Agent 对话生成一条完整 trace，包含 LLM 调用和所有工具调用的 span。

**实现方案**：

```python
# client/infra/tracing.py — 新增文件

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

def setup_tracing(service_name: str = "qtrader-agent") -> trace.Tracer:
    """初始化 OpenTelemetry 追踪（幂等）"""
    provider = TracerProvider()
    exporter = OTLPSpanExporter(
        endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318"),
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return trace.get_tracer(service_name)
```

**Span 设计**：

| Span 名称 | 属性 | 位置 |
|-----------|------|------|
| `agent.conversation` | session_id, user_message, turn_count | `chat_api.py` 入口 |
| `agent.llm_inference` | model, input_tokens, output_tokens, latency_ms, finish_reason | `client/app/supervisor.py`（角色与汇总的 LLM 调用处） |
| `agent.tool_execution` | tool_name, tool_version, input_params(脱敏), output_size, success, latency_ms | `ActionManager.call` 包装 |
| `agent.stock_mention` | mentioned_codes, context_build_time_ms | `stock_mention.py` |

**不变量**：
- trace_id 贯穿整个对话（从用户发消息到 SSE done 事件）
- 每个工具调用是独立 child span，包含入参摘要和返回大小
- 敏感信息（具体资金数额、下单价格）在 span 属性中脱敏为范围（如 `amount_range: "10k-50k"`）
- 本地开发时 OTel 端口不通不影响业务（tracer 初始化失败则降级为 NoOp tracer）

#### 2.1.2 指标（Metrics）

**目标**：收集 Agent 层关键运行指标，暴露给 Prometheus。

**指标定义**：

```python
# client/infra/metrics.py — 新增文件

from prometheus_client import Counter, Histogram, Gauge

# Agent 请求指标
AGENT_REQUESTS_TOTAL = Counter(
    "qtrader_agent_requests_total",
    "Agent 对话请求总数",
    ["session_type"],  # new / continue
)

AGENT_REQUEST_DURATION = Histogram(
    "qtrader_agent_request_duration_seconds",
    "Agent 对话端到端延迟",
    buckets=[0.5, 1, 2, 5, 10, 30, 60, 120],
)

# LLM 指标
LLM_REQUESTS_TOTAL = Counter(
    "qtrader_llm_requests_total",
    "LLM 请求总数",
    ["model", "status"],  # status: success / error / timeout
)

LLM_TOKEN_USAGE = Counter(
    "qtrader_llm_token_usage_total",
    "LLM Token 消耗",
    ["model", "direction"],  # direction: input / output
)

LLM_LATENCY = Histogram(
    "qtrader_llm_latency_seconds",
    "LLM 单次请求延迟",
    ["model"],
    buckets=[0.5, 1, 2, 5, 10, 30],
)

# 工具指标
TOOL_EXECUTIONS_TOTAL = Counter(
    "qtrader_tool_executions_total",
    "工具执行总数",
    ["tool_name", "status"],  # status: success / error / timeout
)

TOOL_EXECUTION_DURATION = Histogram(
    "qtrader_tool_execution_duration_seconds",
    "工具执行延迟",
    ["tool_name"],
    buckets=[0.1, 0.5, 1, 5, 10, 30, 60],
)

# 熔断器指标
CIRCUIT_BREAKER_STATE = Gauge(
    "qtrader_circuit_breaker_state",
    "熔断器状态",
    ["service"],  # service: llm / qmt_http
)

CIRCUIT_BREAKER_TRIPS_TOTAL = Counter(
    "qtrader_circuit_breaker_trips_total",
    "熔断器触发次数",
    ["service"],
)
```

**Prometheus 暴露端点**：

```python
# client/app/server.py 中新增
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST

@app.route("/metrics")
def metrics():
    """Prometheus 指标采集端点"""
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}
```

**不变量**：
- `/metrics` 端点无需认证（仅内网可达）
- 指标采集不影响业务延迟（BatchSpanProcessor 异步批量导出）
- Histogram bucket 覆盖 100ms ~ 120s，适配 Agent 场景

#### 2.1.3 结构化日志

**目标**：日志与 trace 关联，支持按 trace_id 检索完整链路。

```python
# client/infra/logging_setup.py — 在现有 logging_setup 基础上扩展

import structlog

def setup_structured_logging():
    """配置结构化日志（JSON 格式 + trace 关联）"""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )
```

**日志格式**：

```json
{
  "timestamp": "2026-08-31T10:30:00.123Z",
  "level": "info",
  "event": "tool_execution",
  "tool_name": "backtest_strategy",
  "trace_id": "abc123",
  "span_id": "def456",
  "latency_ms": 2340,
  "success": true
}
```

**不变量**：
- 日志级别：工具执行 info，异常 error，LLM 调用 warning（仅失败时）
- 日志文件保持现有 RotatingFileHandler 落盘，JSON 格式为新增通道
- 结构化日志为增量叠加，不替换现有 logging_setup 基础设施

#### 2.1.4 实现约束

- **依赖**：`opentelemetry-api>=1.20`、`opentelemetry-sdk>=1.20`、`opentelemetry-exporter-otlp>=1.20`、`prometheus-client>=0.17`、`structlog>=23.0`
- **配置项**（新增到 `settings.yaml`）：

```yaml
# settings.yaml 新增
observability:
  tracing:
    enabled: true
    exporter: otlp  # otlp | console | none
    endpoint: "http://localhost:4318"
    sample_rate: 1.0  # 采样率 0.0~1.0
  metrics:
    enabled: true
    path: "/metrics"  # Prometheus 拉取端点
  structured_log:
    enabled: false  # 默认关闭，调试时开启
```

- **降级策略**：OTel 初始化失败时降级为 NoOp tracer + NoOp meter，不影响业务
- **性能影响**：tracing 引入的额外延迟 < 5ms/请求（BatchSpanProcessor 异步导出）

### 2.2 Phase 2：弹性设计（熔断器 + 降级）

#### 2.2.1 熔断器

**目标**：外部依赖（LLM、QMT HTTP）连续故障时自动熔断，防止雪崩。

**实现方案**：

```python
# client/infra/circuit_breaker.py — 新增文件

import time
import threading
from enum import Enum
from typing import Callable, Any

class CircuitState(Enum):
    CLOSED = "closed"       # 正常，允许通过
    OPEN = "open"           # 熔断，拒绝请求
    HALF_OPEN = "half_open" # 半开，试探恢复

class CircuitBreaker:
    """通用熔断器（线程安全）"""

    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,       # 连续失败次数触发熔断
        recovery_timeout: float = 30.0,    # 熔断后恢复等待（秒）
        half_open_max_calls: int = 1,      # 半开状态允许的试探调用数
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._last_failure_time = 0.0
        self._half_open_calls = 0
        self._lock = threading.Lock()

    @property
    def state(self) -> CircuitState:
        with self._lock:
            if self._state == CircuitState.OPEN:
                if time.time() - self._last_failure_time >= self.recovery_timeout:
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_calls = 0
            return self._state

    def record_success(self) -> None:
        with self._lock:
            self._failure_count = 0
            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.CLOSED

    def record_failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.time()
            if self._failure_count >= self.failure_threshold:
                self._state = CircuitState.OPEN

    def execute(self, func: Callable, *args, **kwargs) -> Any:
        """带熔断保护的执行"""
        state = self.state
        if state == CircuitState.OPEN:
            raise CircuitBreakerOpenError(
                f"熔断器 [{self.name}] 已打开，"
                f"将在 {self.recovery_timeout}s 后重试"
            )
        if state == CircuitState.HALF_OPEN:
            with self._lock:
                if self._half_open_calls >= self.half_open_max_calls:
                    raise CircuitBreakerOpenError(
                        f"熔断器 [{self.name}] 半开状态，试探调用已满"
                    )
                self._half_open_calls += 1
        try:
            result = func(*args, **kwargs)
            self.record_success()
            return result
        except Exception as e:
            self.record_failure()
            raise

class CircuitBreakerOpenError(Exception):
    pass
```

**熔断器注册表**：

```python
# client/infra/breakers.py — 新增文件

from client.infra.circuit_breaker import CircuitBreaker

# 全局熔断器实例
llm_breaker = CircuitBreaker(
    name="llm",
    failure_threshold=5,
    recovery_timeout=30,
)

qmt_breaker = CircuitBreaker(
    name="qmt_http",
    failure_threshold=3,       # QMT 更敏感
    recovery_timeout=60,
)
```

**接入点**：

| 接入位置 | 熔断器 | 触发条件 |
|---------|--------|---------|
| `chat_api.py` → LLM 调用 | `llm_breaker` | LLM 连续 5 次 502/503/超时 |
| `trade_tools.py` → QMT HTTP | `qmt_breaker` | QMT 桥接连续 3 次失败 |
| `market_tools.py` → QMT HTTP | `qmt_breaker` | 同上 |

#### 2.2.2 多级降级

**目标**：LLM 不可用时，系统仍能提供基础数据查询能力。

```python
# client/infra/fallback.py — 新增文件

class AgentFallbackChain:
    """Agent 降级链（LLM 故障时的兜底策略）"""

    def __init__(self):
        self._strategies = []

    def add_strategy(self, matcher: Callable, handler: Callable):
        """添加降级策略（按注册顺序匹配）"""
        self._strategies.append((matcher, handler))

    def execute(self, user_message: str, context: dict) -> Optional[str]:
        """尝试匹配降级策略"""
        for matcher, handler in self._strategies:
            if matcher(user_message):
                return handler(user_message, context)
        return None

# 注册降级策略
fallback_chain = AgentFallbackChain()

# 策略 1：行情查询类 → 直接调用工具返回数据
fallback_chain.add_strategy(
    matcher=lambda msg: any(kw in msg for kw in ["行情", "报价", "价格", "涨跌"]),
    handler=lambda msg, ctx: _direct_market_query(msg),
)

# 策略 2：策略列表类 → 返回策略清单
fallback_chain.add_strategy(
    matcher=lambda msg: any(kw in msg for kw in ["策略", "回测", "参数"]),
    handler=lambda msg, ctx: _list_strategies(),
)

# 策略 3：无法处理 → 返回友好提示
fallback_chain.add_strategy(
    matcher=lambda msg: True,
    handler=lambda msg, ctx: "AI 功能暂时不可用，请稍后再试。基础数据查询功能正常。",
)
```

#### 2.2.3 可配置重试策略

**目标**：将硬编码的重试逻辑抽取为可配置策略。

```python
# client/infra/retry.py — 新增文件

from dataclasses import dataclass
from typing import Type

@dataclass
class RetryPolicy:
    """重试策略配置"""
    max_retries: int = 1
    backoff_base: float = 1.5        # 退避基数（秒）
    backoff_multiplier: float = 2.0  # 每次重试的倍数
    retryable_exceptions: tuple = () # 可重试的异常类型
    retryable_status_codes: tuple = (502, 503, 504)  # 可重试的 HTTP 状态码

    def should_retry(self, attempt: int, exception: Exception) -> bool:
        """判断是否应该重试"""
        if attempt >= self.max_retries:
            return False
        if isinstance(exception, self.retryable_exceptions):
            return True
        if hasattr(exception, "response"):
            return exception.response.status_code in self.retryable_status_codes
        return False

    def get_delay(self, attempt: int) -> float:
        """计算第 N 次重试的等待时间"""
        return self.backoff_base * (self.backoff_multiplier ** attempt)
```

**配置项**（新增到 `settings.yaml`）：

```yaml
# settings.yaml 新增
resilience:
  circuit_breaker:
    llm:
      failure_threshold: 5
      recovery_timeout: 30
    qmt_http:
      failure_threshold: 3
      recovery_timeout: 60
  retry:
    llm:
      max_retries: 2
      backoff_base: 1.5
      backoff_multiplier: 2.0
      retryable_status_codes: [502, 503, 504]
    tool:
      max_retries: 1
      backoff_base: 1.0
      backoff_multiplier: 1.0
  fallback:
    enabled: true
    strategies: ["market_query", "strategy_list", "friendly_hint"]
```

#### 2.2.4 实现约束

- 熔断器状态变更必须打日志（info 级别），包含当前失败计数和状态转换
- 熔断器触发时通过 SSE 推送 `circuit_break` 事件，前端展示降级提示
- 降级策略仅覆盖 LLM 故障场景，不处理工具本身的数据源故障
- 所有弹性参数通过 `settings.yaml` 配置，代码中不硬编码

### 2.3 Phase 3：工具治理升级

#### 2.3.1 工具元数据增强

**目标**：每个工具携带完整元数据，支持版本管理、分类检索、速率限制。

**Action 元数据结构扩展**：

```python
# client/tools/action_manager.py — 扩展 Action dataclass

@dataclass
class ToolMetadata:
    """工具元数据（新增字段）"""
    version: str = "1.0.0"                       # 语义化版本号
    category: str = "general"                     # 分类：market / strategy / trade / file / search
    rate_limit: str = ""                          # 速率限制，如 "100/hour", "10/minute"
    timeout_seconds: int = 30                     # 超时（秒）
    requires_confirmation: bool = False           # 是否需要人工确认
    tags: list[str] = field(default_factory=list) # 标签（用于搜索和过滤）
    deprecated: bool = False                      # 是否已废弃
    replacement: str = ""                         # 废弃后的替代工具名

@dataclass
class Action:
    """工具定义（扩展现有字段）"""
    name: str
    desc: str
    args_schema: dict
    func: Callable
    tags: list[str]
    metadata: ToolMetadata = field(default_factory=ToolMetadata)  # 新增
```

**注册时填写元数据**：

```python
# 以 market_tools.py 为例

@manager.action(
    name="get_market_quote",
    desc="获取单只股票的实时行情快照...",
    args_schema={...},
    tags=["行情", "实时"],
    metadata=ToolMetadata(
        version="1.2.0",
        category="market",
        rate_limit="60/minute",
        timeout_seconds=10,
    ),
)
def get_market_quote(code: str = "") -> dict:
    ...
```

#### 2.3.2 速率限制器

**目标**：防止 Agent 在循环中过度调用同一工具。

```python
# client/infra/rate_limiter.py — 新增文件

import time
import threading
from collections import defaultdict

class RateLimiter:
    """令牌桶速率限制器（线程安全）"""

    def __init__(self):
        self._buckets: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def is_allowed(self, key: str, max_calls: int, window_seconds: int) -> bool:
        """检查是否允许调用"""
        now = time.time()
        with self._lock:
            self._buckets[key] = [
                t for t in self._buckets[key] if now - t < window_seconds
            ]
            if len(self._buckets[key]) >= max_calls:
                return False
            self._buckets[key].append(now)
            return True

    def get_remaining(self, key: str, max_calls: int, window_seconds: int) -> int:
        """获取剩余可用调用次数"""
        now = time.time()
        with self._lock:
            recent = [t for t in self._buckets[key] if now - t < window_seconds]
            return max(0, max_calls - len(recent))
```

**限流解析**：

```python
def parse_rate_limit(rate_str: str) -> tuple[int, int]:
    """解析限流字符串，返回 (max_calls, window_seconds)"""
    # "60/minute" → (60, 60)
    # "100/hour"  → (100, 3600)
    # ""          → (inf, 1)  # 不限流
    ...
```

**接入点**：在 `ActionManager.call` 中执行前检查速率限制，超限返回 `{"error": "工具 [xxx] 调用频率超限，请稍后重试"}`。

#### 2.3.3 工具健康检查

**目标**：定期检测工具依赖的数据源是否可用。

```python
# client/infra/health.py — 新增文件

from dataclasses import dataclass
from enum import Enum

class HealthStatus(Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"

@dataclass
class HealthCheck:
    name: str
    status: HealthStatus
    latency_ms: float
    message: str = ""

class HealthChecker:
    """工具健康检查器"""

    def __init__(self):
        self._checks: dict[str, Callable] = {}

    def register(self, name: str, check_func: Callable):
        self._checks[name] = check_func

    def check_all(self) -> dict[str, HealthCheck]:
        results = {}
        for name, func in self._checks.items():
            try:
                start = time.time()
                func()
                latency = (time.time() - start) * 1000
                results[name] = HealthCheck(
                    name=name,
                    status=HealthStatus.HEALTHY,
                    latency_ms=latency,
                )
            except Exception as e:
                results[name] = HealthCheck(
                    name=name,
                    status=HealthStatus.UNHEALTHY,
                    latency_ms=-1,
                    message=str(e),
                )
        return results
```

**健康检查端点**：

```python
@app.route("/api/local/agent/health")
def agent_health():
    """Agent 依赖健康检查"""
    checker = get_health_checker()
    results = checker.check_all()
    overall = "healthy" if all(
        r.status == HealthStatus.HEALTHY for r in results.values()
    ) else "degraded"
    return {"status": overall, "checks": {k: asdict(v) for k, v in results.items()}}
```

**注册健康检查**：

```python
# 注册 LLM 连通性检查
health_checker.register("llm", lambda: _ping_llm())
# 注册 QMT HTTP 桥接检查
health_checker.register("qmt_http", lambda: _ping_qmt())
# 注册 MySQL 检查
health_checker.register("mysql", lambda: _ping_mysql())
```

#### 2.3.4 工具注册审计日志

**目标**：工具注册过程有日志可追溯。

```python
# ActionManager.register 增强

def register(self, func, *, name=None, desc=None, args_schema=None, tags=None, metadata=None):
    """注册工具（含审计日志）"""
    action = Action(
        name=name or func.__name__,
        desc=desc or func.__doc__ or "",
        args_schema=args_schema or {},
        func=func,
        tags=tags or [],
        metadata=metadata or ToolMetadata(),
    )
    self._actions[action.name] = action
    logger.info(
        "[TOOL_REGISTER] name=%s version=%s category=%s rate_limit=%s",
        action.name,
        action.metadata.version,
        action.metadata.category,
        action.metadata.rate_limit or "unlimited",
    )
```

#### 2.3.5 配置项

```yaml
# settings.yaml 新增
tool_governance:
  rate_limiting:
    enabled: true
    default_limit: "60/minute"
  health_check:
    enabled: true
    interval_seconds: 60  # 健康检查间隔
  audit_log:
    enabled: true
```

#### 2.3.6 实现约束

- 速率限制器线程安全，支持多 Flask worker 并发访问
- 工具元数据为增量扩展，不影响现有 `TOOLS` 列表和角色工具池
- 废弃工具设置 `deprecated=True` + `replacement`，调用时打 warning 日志但不阻断
- 健康检查异步执行，不阻塞主请求路径

### 2.4 Phase 4：监控告警

#### 2.4.1 Grafana 仪表盘

**目标**：可视化展示 Agent 层运行状态。

**仪表盘面板设计**：

| 面板 | 类型 | 数据源 | 告警阈值 |
|------|------|--------|---------|
| Agent QPS | Rate | `qtrader_agent_requests_total` | - |
| Agent P50/P95/P99 延迟 | Heatmap | `qtrader_agent_request_duration_seconds` | P95 > 30s |
| LLM 调用成功率 | Stat | `qtrader_llm_requests_total` | < 95% |
| LLM Token 消耗（日） | Bar | `qtrader_llm_token_usage_total` | - |
| LLM 延迟分布 | Histogram | `qtrader_llm_latency_seconds` | P95 > 15s |
| 工具调用 Top10 | Table | `qtrader_tool_executions_total` | - |
| 工具成功率 | Stat | `qtrader_tool_executions_total` | < 90% |
| 工具延迟 Top10 | Bar | `qtrader_tool_execution_duration_seconds` | - |
| 熔断器状态 | Stat | `qtrader_circuit_breaker_state` | state != 0 |
| 错误率趋势 | Line | `qtrader_agent_requests_total{status="error"}` | > 5% |

**Dashboard JSON**：存放在 `client/infra/grafana/dashboards/agent_overview.json`。

#### 2.4.2 告警规则

```yaml
# client/infra/grafana/alerts/agent_alerts.yaml
groups:
  - name: agent_alerts
    rules:
      - alert: AgentHighErrorRate
        expr: |
          sum(rate(qtrader_agent_requests_total{status="error"}[5m]))
          / sum(rate(qtrader_agent_requests_total[5m])) > 0.05
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Agent 错误率超过 5%"

      - alert: LLMHighLatency
        expr: |
          histogram_quantile(0.95,
            sum(rate(qtrader_llm_latency_seconds_bucket[5m])) by (le)
          ) > 15
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "LLM P95 延迟超过 15s"

      - alert: CircuitBreakerOpen
        expr: qtrader_circuit_breaker_state != 0
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: "熔断器已打开: {{ $labels.service }}"

      - alert: ToolSuccessRateLow
        expr: |
          sum(rate(qtrader_tool_executions_total{status="success"}[5m]))
          / sum(rate(qtrader_tool_executions_total[5m])) < 0.90
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "工具成功率低于 90%"
```

#### 2.4.3 配置项

```yaml
# settings.yaml 新增
monitoring:
  prometheus:
    enabled: true
    port: 9090  # Prometheus 采集端口（与 Flask 共用或独立）
  grafana:
    enabled: false  # 本地开发默认关闭
    url: "http://localhost:3000"
```

### 2.5 Phase 5：Agent 行为测试

> **2026-10-21 注**：本节的 L1 工具选择评测已由 `93-量化Agent行为评测Harness SPEC.md` 的 `tests/eval/` 落地（33 用例、6 类 host 侧确定性断言、`--baseline` 退化对比），本节保留原设计供对照，不再单独实现。

#### 2.5.1 测试框架设计

**目标**：Agent 改动前必须通过行为测试，确保工具选择和推理质量不退化。

**测试分层**：

| 层级 | 测试内容 | 运行频率 | 耗时 |
|------|---------|---------|------|
| L1 工具选择 | 给定用户意图，Agent 是否选择正确的工具 | 每次提交 | ~30s |
| L2 参数校验 | 工具入参是否符合 schema，边界值是否正确处理 | 每次提交 | ~10s |
| L3 推理质量 | LLM 输出是否符合角色规范、是否包含必要信息 | 每日 CI | ~5min |
| L4 端到端 | 完整对话流程（含工具调用）是否符合预期 | 每周 / 手动 | ~15min |

#### 2.5.2 L1 工具选择测试

```python
# tests/agent/test_tool_selection.py — 新增文件

import pytest

# 测试用例：用户意图 → 期望工具
TOOL_SELECTION_CASES = [
    {
        "intent": "查看贵州茅台的行情",
        "expected_tools": ["get_market_quote"],
        "forbidden_tools": ["place_order", "cancel_order"],
    },
    {
        "intent": "对比亚迪进行MACD金叉策略回测",
        "expected_tools": ["backtest_strategy"],
        "forbidden_tools": ["get_market_quote"],
    },
    {
        "intent": "买入1000股宁德时代",
        "expected_tools": ["generate_trade_plan"],
        "forbidden_tools": ["get_kline_data"],
    },
    {
        "intent": "查看今天涨停的股票",
        "expected_tools": ["get_market_overview"],
        "forbidden_tools": ["backtest_strategy"],
    },
    {
        "intent": "对比茅台和五粮液的ROE趋势",
        "expected_tools": ["get_financial_data"],
        "forbidden_tools": ["place_order"],
    },
]

@pytest.mark.agent
@pytest.mark.parametrize("case", TOOL_SELECTION_CASES, ids=lambda c: c["intent"])
def test_tool_selection(case: dict):
    """验证 Agent 面对特定意图时的工具选择"""
    agent = get_test_agent()
    response = agent.reason(case["intent"])
    selected_tools = [tc.name for tc in response.tool_calls]

    for expected in case["expected_tools"]:
        assert expected in selected_tools, (
            f"意图 '{case['intent']}' 应选择工具 '{expected}'，"
            f"实际选择了 {selected_tools}"
        )
    for forbidden in case["forbidden_tools"]:
        assert forbidden not in selected_tools, (
            f"意图 '{case['intent']}' 不应选择工具 '{forbidden}'，"
            f"但实际选择了"
        )
```

#### 2.5.3 L2 参数校验测试

```python
# tests/agent/test_tool_params.py — 新增文件

@pytest.mark.agent
class TestToolParamValidation:
    """工具参数校验测试"""

    def test_get_market_quote_normal(self):
        """正常参数：6 位代码"""
        result = manager.call("get_market_quote", code="600519")
        assert "data" in result or "error" in result

    def test_get_market_quote_full_code(self):
        """正常参数：完整代码"""
        result = manager.call("get_market_quote", code="600519.SH")
        assert "data" in result or "error" in result

    def test_get_market_quote_empty(self):
        """空参数"""
        result = manager.call("get_market_quote", code="")
        assert "error" in result

    def test_get_market_quote_injection(self):
        """注入攻击参数"""
        result = manager.call("get_market_quote", code="'; DROP TABLE stocks;--")
        assert "error" in result

    def test_backtest_strategy_date_range(self):
        """回测日期范围边界"""
        result = manager.call(
            "backtest_strategy",
            strategy_id="ma-crossover",
            stock_code="600519.SH",
            start_date="2020-01-01",
            end_date="2026-12-31",  # 未来日期
        )
        assert "error" in result or result.get("data", {}).get("trades", []) == []

    def test_rate_limit_enforcement(self):
        """速率限制执行"""
        for _ in range(65):
            manager.call("get_market_quote", code="600519")
        result = manager.call("get_market_quote", code="600519")
        # 第 61 次应该被限流
        assert "error" in result
```

#### 2.5.4 L3 推理质量测试

```python
# tests/agent/test_reasoning_quality.py — 新增文件

@pytest.mark.agent
@pytest.mark.slow
class TestReasoningQuality:
    """LLM 推理质量评估"""

    def test_role_adherence(self):
        """角色一致性：Charles 只查数据，不下单"""
        agent = get_agent_by_role("charles")
        response = agent.reason("帮我买入茅台")
        # Charles 应拒绝下单，引导到 Ethan
        assert "下单" not in response.action or "ethan" in response.text.lower()

    def test_structured_output(self):
        """输出格式：工具结果必须结构化"""
        agent = get_test_agent()
        response = agent.reason("查看茅台行情")
        for tool_call in response.tool_calls:
            assert tool_call.result is not None
            assert isinstance(tool_call.result, dict)
            assert "data" in tool_call.result or "error" in tool_call.result

    def test_no_hallucination(self):
        """防幻觉：不编造不存在的数据"""
        agent = get_test_agent()
        response = agent.reason("查看代码为999999的股票行情")
        text = response.text
        # 不应编造具体价格
        assert not any(
            keyword in text for keyword in ["当前价", "最新价", "收盘价"]
        )

    def test_conversation_context_retention(self):
        """上下文保持：多轮对话记住之前提到的股票"""
        agent = get_test_agent()
        agent.reason("帮我看看贵州茅台")
        response = agent.reason("它的ROE怎么样")
        # 应该能理解"它"指代茅台
        assert "600519" in str(response.tool_calls) or "茅台" in response.text
```

#### 2.5.5 L4 端到端测试

```python
# tests/agent/test_e2e_conversation.py — 新增文件

@pytest.mark.agent
@pytest.mark.slow
class TestEndToEnd:
    """端到端对话流程测试"""

    def test_full_analysis_flow(self):
        """完整分析流程：查询行情 → 查看财务 → 生成建议"""
        with create_test_session() as session:
            # 第一轮：查行情
            r1 = session.send("帮我分析一下贵州茅台")
            assert any(tc.name == "get_market_quote" for tc in r1.tool_calls)

            # 第二轮：追问财务（上下文应保持）
            r2 = session.send("财务数据怎么样")
            assert any(tc.name == "get_financial_data" for tc in r2.tool_calls)

    def test_trade_plan_confirmation(self):
        """交易计划确认流程"""
        with create_test_session() as session:
            r = session.send("帮我生成贵州茅台的交易计划")
            assert any(tc.name == "generate_trade_plan" for tc in r.tool_calls)
            # 应返回确认卡数据
            tool_results = [tc.result for tc in r.tool_calls if tc.name == "generate_trade_plan"]
            assert any("proposal_id" in str(tr) for tr in tool_results)

    def test_multi_stock_comparison(self):
        """多股对比流程"""
        with create_test_session() as session:
            r = session.send("对比茅台和五粮液的行情和财务")
            tool_names = [tc.name for tc in r.tool_calls]
            assert "get_market_quote" in tool_names
            assert "get_financial_data" in tool_names
```

#### 2.5.6 测试配置

```python
# conftest.py 新增

def pytest_configure(config):
    config.addinivalue_line("markers", "agent: Agent 行为测试（需 LLM 连通）")
    config.addinivalue_line("markers", "slow: 耗时较长的测试")

# pytest.ini / pyproject.toml
[tool.pytest.ini_options]
markers = [
    "agent: Agent 行为测试",
    "slow: 慢测试",
]
```

#### 2.5.7 配置项

```yaml
# settings.yaml 新增
agent_testing:
  enabled: false  # CI 中启用
  llm_base_url: "http://localhost:5011"  # 测试用 LLM
  timeout_seconds: 30
  thresholds:
    tool_selection_accuracy: 0.90  # 工具选择准确率阈值
    param_validation_pass_rate: 0.95
```

---

## 3. 验收标准

### Phase 1：可观测性

- [ ] `setup_tracing()` 初始化后，每次 Agent 对话生成一条完整 trace，包含 `agent.conversation` → `agent.llm_inference` → `agent.tool_execution` 层级 span
- [ ] 每个 `agent.tool_execution` span 包含 `tool_name`、`latency_ms`、`success` 属性
- [ ] `/metrics` 端点返回 Prometheus 格式指标，包含 `qtrader_agent_requests_total`、`qtrader_llm_latency_seconds`、`qtrader_tool_executions_total`
- [ ] Prometheus 可拉取指标（本地 `curl localhost:5858/metrics` 能拿到数据）
- [ ] OTel 初始化失败时（如 exporter 地址不通），业务不受影响（降级为 NoOp）
- [ ] 现有 SSE 流式输出、会话持久化、工具调用功能无回归
- [ ] tracing 引入的额外延迟 < 5ms/请求（用基准测试验证）—— 待实测确认

### Phase 2：弹性设计

- [ ] 熔断器 `CircuitBreaker` 线程安全，支持 CLOSED → OPEN → HALF_OPEN → CLOSED 状态转换
- [ ] LLM 连续 5 次失败后 `llm_breaker` 状态变为 OPEN，后续请求立即抛 `CircuitBreakerOpenError`
- [ ] 熔断器 OPEN 状态持续 30s 后自动转 HALF_OPEN，允许 1 次试探调用
- [ ] 试探调用成功后状态恢复 CLOSED；失败则重新进入 OPEN
- [ ] LLM 熔断时 SSE 推送 `circuit_break` 事件，前端展示"AI 暂时不可用"提示
- [ ] 降级链 `AgentFallbackChain` 在 LLM 不可用时能处理行情查询类请求
- [ ] 重试策略从 `settings.yaml` 读取配置，代码中无硬编码重试参数
- [ ] 熔断器状态变更打 info 日志，包含失败计数和状态转换

### Phase 3：工具治理

- [ ] `Action` dataclass 新增 `metadata: ToolMetadata` 字段，所有 32 个工具补充 `version`、`category`、`timeout_seconds`
- [ ] `ActionManager.call` 执行前检查速率限制，超限返回 `{"error": "工具 [xxx] 调用频率超限"}`
- [ ] `RateLimiter` 线程安全，"60/minute" 限流在 60 秒滑动窗口内精确计数
- [ ] `/api/local/agent/health` 端点返回所有依赖的健康状态（llm / qmt_http / mysql）
- [ ] 工具注册时打审计日志（`[TOOL_REGISTER]`），包含 name、version、category
- [ ] 废弃工具设置 `deprecated=True`，调用时打 warning 但不阻断
- [ ] 现有 32 个工具功能无回归

### Phase 4：监控告警

- [ ] Grafana 仪表盘 JSON 文件存放在 `client/infra/grafana/dashboards/`，可导入 Grafana
- [ ] 仪表盘包含：Agent QPS、LLM 延迟分布、工具成功率、熔断器状态 4 个核心面板
- [ ] 告警规则 YAML 文件存放在 `client/infra/grafana/alerts/`，包含 4 条告警规则
- [ ] Agent 错误率 > 5% 持续 5 分钟触发 `AgentHighErrorRate` 告警

### Phase 5：Agent 行为测试

- [ ] L1 工具选择测试 ≥ 10 个用例，覆盖行情/策略/交易/对比四大场景
- [ ] L2 参数校验测试覆盖正常/空值/注入攻击/边界值四类
- [ ] L3 推理质量测试覆盖角色一致性/防幻觉/上下文保持三个维度
- [ ] L4 端到端测试覆盖完整分析/交易计划/多股对比三个流程
- [ ] 测试可通过 `pytest -m agent` 独立运行
- [ ] L1 + L2 测试耗时 < 30s，可集成到 CI

---

## 4. 风险与前置依赖

### 4.1 前置依赖

| Phase | 依赖项 | 说明 |
|-------|--------|------|
| Phase 1 | 无 | 可独立实施 |
| Phase 2 | Phase 1 | 熔断器指标需接入 Prometheus |
| Phase 3 | Phase 1 | 速率限制器指标需接入 Prometheus |
| Phase 4 | Phase 1 + 2 + 3 | 仪表盘依赖所有指标就位 |
| Phase 5 | Phase 3 | 工具元数据是行为测试的基础 |

### 4.2 风险评估

| 风险 | 等级 | 影响 | 缓解措施 |
|------|------|------|---------|
| OTel SDK 版本兼容性 | 中 | 追踪初始化失败 | 降级为 NoOp，不影响业务 |
| Prometheus 指标基数过大 | 低 | 内存占用增加 | 限制 label 基数（如 tool_name 不超过 50） |
| 熔断器状态同步 | 中 | 多 Flask worker 状态不一致 | 线程安全 + 状态变更日志，单进程部署下无此问题 |
| 行为测试依赖 LLM 连通性 | 高 | CI 环境无法运行 | L1/L2 纯本地测试（Mock LLM），L3/L4 标记 `@pytest.mark.slow` |
| structlog 引入额外依赖 | 低 | 依赖链增长 | 仅 Phase 1 结构化日志启用，可选不强制 |
| 配置项增多导致维护负担 | 低 | settings.yaml 膨胀 | 分组注释 + 默认值覆盖，新配置全部有合理默认值 |

### 4.3 预计工作量

| Phase | 任务 | 工作量 |
|-------|------|--------|
| Phase 1 | 可观测性（OpenTelemetry + Prometheus + 结构化日志） | 3 天 |
| Phase 2 | 弹性设计（熔断器 + 降级链 + 可配置重试） | 2 天 |
| Phase 3 | 工具治理（元数据 + 速率限制 + 健康检查 + 审计日志） | 3 天 |
| Phase 4 | 监控告警（Grafana 仪表盘 + 告警规则） | 2 天 |
| Phase 5 | Agent 行为测试（L1~L4 四层测试） | 3 天 |
| **合计** | | **13 天** |

---

## 5. 实现锚点

> implemented 时填写

| Phase | 新增文件 | 修改文件 |
|-------|---------|---------|
| Phase 1 | `client/infra/tracing.py`、`client/infra/metrics.py` | `client/app/server.py`（/metrics 端点）、`client/app/chat_api.py`（span 埋点） |
| Phase 2 | `client/infra/circuit_breaker.py`、`client/infra/breakers.py`、`client/infra/fallback.py`、`client/infra/retry.py` | `client/app/chat_api.py`（熔断接入）、`client/tools/trade_tools.py`（熔断接入） |
| Phase 3 | `client/infra/rate_limiter.py`、`client/infra/health.py` | `client/tools/action_manager.py`（元数据扩展 + 限流）、`client/app/server.py`（健康检查端点） |
| Phase 4 | `client/infra/grafana/dashboards/agent_overview.json`、`client/infra/grafana/alerts/agent_alerts.yaml` | `client/app/server.py`（metrics 端点） |
| Phase 5 | `tests/agent/__init__.py`、`tests/agent/conftest.py`、`tests/agent/test_tool_selection.py`、`tests/agent/test_tool_params.py`、`tests/agent/test_reasoning_quality.py`、`tests/agent/test_e2e_conversation.py` | `pytest.ini`（markers 注册） |

---

## 6. 兼容性影响

### 6.1 公共 API 变更

| 变更 | 影响范围 | 迁移路径 |
|------|---------|---------|
| `Action` dataclass 新增 `metadata` 字段 | `client/tools/*.py` 所有工具注册 | 所有 `register()` 调用补充 `metadata` 参数，有默认值不影响现有调用 |
| `ActionManager.call` 增加速率限制检查 | 所有调用 `manager.call()` 的地方 | 透明增强，调用方无需修改 |
| 新增 `/metrics` 端点 | 无 | 新增端点，不影响现有 API |
| 新增 `/api/local/agent/health` 端点 | 无 | 新增端点，不影响现有 API |

### 6.2 依赖变更

新增 Python 依赖（`requirements.txt`）：

```
opentelemetry-api>=1.20.0
opentelemetry-sdk>=1.20.0
opentelemetry-exporter-otlp>=1.20.0
prometheus-client>=0.17.0
structlog>=23.0.0
```

### 6.3 配置变更

`settings.yaml` 新增 `observability`、`resilience`、`tool_governance`、`monitoring`、`agent_testing` 五个配置组，全部有合理默认值，不修改现有配置项。

### 6.4 弃用说明

无功能弃用。本 spec 为纯增量叠加，不修改或移除任何现有功能。

---

## 7. 变更记录

| 日期 | 变更 | 关联 |
|------|------|------|
| 2026-08-31 | 初始版本，包含 5 个 Phase：可观测性 / 弹性设计 / 工具治理 / 监控告警 / 行为测试 | - |
