"""Agent 运行时可观测（事件驱动采集）

**做什么**

订阅 Agently 的全局 RuntimeEvent，把一次对话的模型调用、工具调用、编排节点
转成三类可消费信号：

1. Prometheus 指标 —— 供现有 `/metrics` 与「指标看板」消费（spec 92）
2. OTel span —— 供链路追踪（`observability.tracing.enabled` 控制）
3. JSONL 事件流 —— 本地可回放、可离线分析（`observability.agent_events.*` 控制）

**为什么从事件取而不是改业务代码**

Agently 在 LLM / Action / TriggerFlow 边界已经发出标准事件，业务侧不需要在每个
工具函数里手写埋点；supervisor 的业务节点（角色分发、汇总）不自动产生有语义的
span，因此另外由 `begin_trace` / `finish_trace` 记录对话级事实。

**实测字段口径（2026-10-20 探针 `demo/_probe_agently_events.py`）**

- `model.completed` 带 `duration_ms`，**不带 usage**；
- `model.meta` 带真实 `usage`（非流式调用），流式调用可能缺失 —— 缺失时记
  `qtrader_llm_usage_missing_total`，**不得用 0 冒充 token**；
- 模型名在 `payload.request.request_options.model`，框架的
  `model_request_telemetry.model` 恒为 null（提取路径未覆盖 requester 配置）；
- `action.started` / `action.completed` 带 `action_name` 与 `record.success`，
  但**没有耗时字段**，耗时用两个事件的 `timestamp` 差计算。

**边界**

- 事件处理失败只记日志，绝不向对话链路抛异常；
- JSONL 只写摘要，不落完整 prompt / 响应正文（对话可能含持仓与交易意图）；
- 指标 label 基数受控：model / tool_name 来自有限集合。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from client.infra.metrics_window import store as window_store

logger = logging.getLogger(__name__)

# ── 全局状态 ──

_TRACE: ContextVar[dict[str, Any] | None] = ContextVar("qtrader_agent_trace", default=None)

_installed = False
_lock = threading.Lock()

#: 去重键：同一 response 的同一事实只记一次（model.meta / model.completed 可能重复发）
_seen: set[str] = set()
#: response_id -> 实际模型名。model.meta 的 payload 不含 requester 配置，
#: 必须在 model.requesting 时先把模型名记下来，后续按 response_id 回查。
_response_models: dict[str, str] = {}
#: 已计过数的 response_id（每次模型请求只计一次 LLM 调用）
_llm_counted: set[str] = set()
#: response_id -> 请求发出时间（epoch 秒），用于算 TTFT
_request_started: dict[str, float] = {}
#: 已算过 TTFT 的 response_id（逐 token 事件只取第一条）
_ttft_seen: set[str] = set()
#: 工具开始时间：key=(root_run_id, action_name, command_index) -> monotonic 秒
_tool_started: dict[tuple[str, str, int], float] = {}
#: 进行中的 OTel span
_spans: dict[str, Any] = {}
#: 采集统计（供状态端点与测试断言）
_stats: dict[str, int] = {
    "events_total": 0,
    "llm_calls": 0,
    "llm_usage_missing": 0,
    "tool_calls": 0,
    "tool_failures": 0,
    "ttft_samples": 0,
    "jsonl_errors": 0,
}

#: 配置缓存（settings.yaml 只在首次使用时读一次）
_config: dict[str, Any] | None = None


# ══════════════════════════════════════════════════════════════════
# 配置
# ══════════════════════════════════════════════════════════════════

def _load_config() -> dict[str, Any]:
    global _config
    if _config is not None:
        return _config
    cfg: dict[str, Any] = {
        "enabled": True,
        "jsonl": True,
        "dir": str(Path(__file__).resolve().parents[1] / "logs" / "agent_events"),
        "default_model": "",
    }
    try:
        import yaml

        settings_path = Path(__file__).resolve().parents[1] / "settings.yaml"
        if settings_path.exists():
            raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
            obs = raw.get("observability", {}).get("agent_events", {}) or {}
            if "enabled" in obs:
                cfg["enabled"] = bool(obs["enabled"])
            if "jsonl" in obs:
                cfg["jsonl"] = bool(obs["jsonl"])
            if obs.get("dir"):
                cfg["dir"] = str(obs["dir"])
            cfg["default_model"] = str(raw.get("model", {}).get("model_name", "") or "")
    except Exception:
        logger.exception("[AGENT_OBS] 读取配置失败，使用默认值")
    _config = cfg
    return cfg


def _reset_config_cache() -> None:
    """测试用：让下一次读取重新解析 settings"""
    global _config
    _config = None


# ══════════════════════════════════════════════════════════════════
# trace 上下文（对话级关联）
# ══════════════════════════════════════════════════════════════════

def begin_trace(*, session_id: str = "", trace_id: str | None = None,
                is_new: bool = False) -> str:
    """在对话入口开启一个 trace，返回 trace_id

    必须在**真正执行 supervisor 的那个线程/事件循环**里调用，事件 hook 才能
    通过 ContextVar 读到它。`chat_api` 的 `_worker` 已按此约定接入。
    """
    import uuid

    resolved = trace_id or uuid.uuid4().hex
    ctx = {
        "trace_id": resolved,
        "session_id": session_id or "",
        "is_new": bool(is_new),
        "started_at": time.time(),
        "llm_calls": 0,
        "tool_calls": 0,
    }
    _TRACE.set(ctx)
    span = _start_span(
        resolved,
        "agent.conversation",
        {"trace_id": resolved, "session_id": session_id or "", "is_new": bool(is_new)},
    )
    if span is not None:
        from opentelemetry import context, trace

        ctx["otel_token"] = context.attach(trace.set_span_in_context(span))
    logger.info("[AGENT_OBS] trace 开始: trace=%s session=%s is_new=%s",
                resolved, session_id or "-", is_new)
    return resolved


def current_trace() -> dict[str, Any] | None:
    """返回当前 trace（未开启时为 None）"""
    return _TRACE.get()


def _trace_ids() -> tuple[str, str]:
    """当前对话的 `(trace_id, session_id)`；未开启时为空串"""
    ctx = _TRACE.get()
    if not ctx:
        return "", ""
    return str(ctx.get("trace_id") or ""), str(ctx.get("session_id") or "")


def _metric_trace_ids() -> tuple[str, str]:
    """指标明细有实际执行时使用 v2 归属，旧事件仍使用原对话标识。"""
    from client.infra.execution_evidence import current_run

    run = current_run()
    if run is not None:
        return run.trace_id, run.session_id or ""
    return _trace_ids()


def finish_trace(*, final_text: str = "", llm_calls: int | None = None,
                 tool_calls: int | None = None, outcome: str = "") -> None:
    """在对话结束时收尾：写 conversation_summary、记指标、关 span

    参数优先使用调用方传入的 done.stats（调度侧事实）；缺省时用事件侧计数。
    两者不一致恰恰是有价值的信号（说明事件订阅漏采），JSONL 里两个数都保留。
    """
    ctx = _TRACE.get()
    if not ctx:
        return
    token = ctx.pop("otel_token", None)
    if token is not None:
        from opentelemetry import context

        context.detach(token)
    _TRACE.set(None)
    from client.infra.metrics import record_agent_conversation

    finished_at = time.time()
    elapsed_ms = int((finished_at - float(ctx.get("started_at") or finished_at)) * 1000)
    event_llm = int(ctx.get("llm_calls") or 0)
    event_tool = int(ctx.get("tool_calls") or 0)
    resolved_llm = event_llm if llm_calls is None else int(llm_calls)
    resolved_tool = event_tool if tool_calls is None else int(tool_calls)

    record_agent_conversation(tool_calls=resolved_tool, llm_calls=resolved_llm)
    _write_jsonl({
        "type": "conversation_summary",
        "ts": int(finished_at * 1000),
        "trace_id": ctx.get("trace_id"),
        "session_id": ctx.get("session_id"),
        "is_new": ctx.get("is_new"),
        "outcome": outcome,
        "duration_ms": elapsed_ms,
        "llm_calls": resolved_llm,
        "tool_calls": resolved_tool,
        "event_llm_calls": event_llm,
        "event_tool_calls": event_tool,
        "final_chars": len(final_text or ""),
    })
    window_store.record_conversation(
        duration_ms=elapsed_ms,
        llm_calls=resolved_llm,
        tool_calls=resolved_tool,
        outcome=outcome,
        trace_id=str(ctx.get("trace_id") or ""),
        session_id=str(ctx.get("session_id") or ""),
        final_chars=len(final_text or ""),
        at=float(ctx.get("started_at") or time.time()),
    )
    _end_span(str(ctx.get("trace_id")), llm_calls=resolved_llm, tool_calls=resolved_tool,
              duration_ms=elapsed_ms, outcome=outcome)
    logger.info("[AGENT_OBS] trace 结束: trace=%s duration=%dms llm=%d tool=%d outcome=%s",
                ctx.get("trace_id"), elapsed_ms, resolved_llm, resolved_tool, outcome or "-")


# ══════════════════════════════════════════════════════════════════
# 字段提取（纯函数，便于单测）
# ══════════════════════════════════════════════════════════════════

def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def extract_model_name(payload: Any, default_model: str = "") -> str:
    """从事件 payload 提取模型名

    顺序：telemetry.model → request.request_options.model →
    request.data.model → request.model → payload.model → 配置默认值。

    `request_options.model` 是 OpenAICompatible requester 的实际位置，
    框架自带的 telemetry 提取没有覆盖它（实测恒为 null）。
    """
    data = _mapping(payload)
    telemetry = _mapping(data.get("model_request_telemetry"))
    for candidate in (
        telemetry.get("model"),
        _mapping(_mapping(data.get("request")).get("request_options")).get("model"),
        _mapping(_mapping(data.get("request")).get("data")).get("model"),
        _mapping(data.get("request")).get("model"),
        data.get("model"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return default_model or "unknown"


def extract_usage(payload: Any) -> tuple[int, int] | None:
    """提取真实 token 用量，返回 `(input_tokens, output_tokens)`；缺失返回 None

    **缺失与 0 是两件事**：返回 None 表示网关没给 usage，调用方必须记
    `usage_missing`，不得把 None 当 0 记进成本。
    """
    data = _mapping(payload)
    telemetry = _mapping(data.get("model_request_telemetry"))
    usage = (
        telemetry.get("usage")
        or _mapping(data.get("meta")).get("usage")
        or data.get("usage")
    )
    if not isinstance(usage, Mapping):
        return None

    def _num(*keys: str) -> int | None:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return int(value)
        return None

    input_tokens = _num("prompt_tokens", "input_tokens")
    output_tokens = _num("completion_tokens", "output_tokens")
    if input_tokens is None and output_tokens is None:
        return None
    return (input_tokens or 0, output_tokens or 0)


def extract_duration_ms(payload: Any) -> float | None:
    """提取模型调用耗时（秒）"""
    telemetry = _mapping(_mapping(payload).get("model_request_telemetry"))
    value = telemetry.get("duration_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) / 1000.0


def extract_response_id(event: Any, payload: Any) -> str:
    run = getattr(event, "run", None)
    rid = getattr(run, "response_id", None) if run is not None else None
    if rid:
        return str(rid)
    return str(_mapping(payload).get("response_id") or "")


def extract_action_name(payload: Any) -> str:
    return str(_mapping(payload).get("action_name") or "")


def extract_action_success(payload: Any) -> tuple[bool, str]:
    """返回 `(是否成功, 状态字符串)`"""
    record = _mapping(_mapping(payload).get("record"))
    success = record.get("success")
    status = str(record.get("status") or "")
    if isinstance(success, bool):
        return success, status
    # 框架在某些失败路径只给 status
    return status in ("success", "completed", ""), status


def _tool_result_for_storage(record: Any) -> str:
    """把工具返回正文序列化、脱敏、截断，用于明细落库

    顺序是**先脱敏后截断**：反过来的话，凭据可能正好被截断在半截，
    正则匹配不到就会漏进库里。

    评测（spec 93）的结构化与数字接地断言读这一列，所以它是「工具看到了
    什么」的唯一事实源；截断上限与模型上下文共用 `chat_budget` 口径。
    """
    from client.app.chat_budget import truncate_tool_result
    from client.infra.log_redaction import sanitize_value

    data = _mapping(record)
    if "result" not in data or data.get("result") is None:
        return ""
    try:
        cleaned = sanitize_value(data["result"])
        text = json.dumps(cleaned, ensure_ascii=False, default=str)
    except Exception as e:  # noqa: BLE001 — 脱敏失败不得原样落库
        logger.warning("[OBS] 工具结果脱敏失败，跳过正文落库: %s", e)
        return ""
    return truncate_tool_result(text)


# ══════════════════════════════════════════════════════════════════
# 事件处理
# ══════════════════════════════════════════════════════════════════

def _dedupe(key: str) -> bool:
    """返回 True 表示首次出现；同一 key 第二次起返回 False"""
    with _lock:
        if key in _seen:
            return False
        _seen.add(key)
        return True


async def handle_event(event: Any) -> None:
    """处理一条 Agently RuntimeEvent（对外的唯一入口）"""
    try:
        event_type = str(getattr(event, "event_type", "") or "")
        payload = getattr(event, "payload", None)
        if event_type == "model.requesting":
            _on_model_requesting(event, payload)
        elif event_type == "model.meta":
            _on_model_meta(event, payload)
        elif event_type in ("model.completed", "model.status"):
            _on_model_completed(event, payload, event_type)
        elif event_type in ("model.failed", "model.request_failed", "model.parse_failed",
                            "model.validation_error", "model.validation_failed"):
            _on_model_failed(event, payload, event_type)
        elif event_type == "action.started":
            _on_action_started(event, payload)
        elif event_type in ("action.completed", "action.failed", "action.blocked",
                            "action.approval_required"):
            _on_action_completed(event, payload, event_type)
        elif event_type in ("action.loop_completed", "action.loop_failed"):
            _write_event(event, event_type, payload)
        else:
            _write_event(event, event_type, payload)
    except Exception:  # noqa: BLE001 — 采集失败绝不能影响对话
        logger.exception("[AGENT_OBS] 事件处理失败: %s", getattr(event, "event_type", "?"))


async def handle_stream_event(event: Any) -> None:
    """只处理 `model.streaming`，计算首 token 延迟（TTFT）

    高频事件：每条 delta 都会进来，第一条之后直接早退；投递策略为 background。
    TTFT = 首个 delta 的事件时间 - `model.requesting` 的事件时间。
    """
    try:
        data = _mapping(getattr(event, "payload", None))
        run = getattr(event, "run", None)
        response_id = str(
            getattr(run, "response_id", None) or data.get("response_id") or "")
        if not response_id:
            return
        with _lock:
            if response_id in _ttft_seen:
                return
            started = _request_started.get(response_id)
            if started is None:
                return
            _ttft_seen.add(response_id)
            model = (_response_models.get(response_id)
                     or _load_config().get("default_model", "") or "unknown")
        ts = _event_ts(event)
        if ts is None:
            return
        ttft = max(0.0, ts - started)
        window_store.record_ttft(response_id, model, ttft, ts=ts)
        _stats["ttft_samples"] += 1
    except Exception:  # noqa: BLE001 — 观测失败不得影响对话
        logger.debug("[AGENT_OBS] TTFT 处理失败", exc_info=True)


def _on_model_requesting(event: Any, payload: Any) -> None:
    """记录 response_id -> 模型名；这是后续 model.meta 回查模型名的唯一来源"""
    cfg = _load_config()
    model = extract_model_name(payload, cfg.get("default_model", ""))
    response_id = extract_response_id(event, payload)
    if response_id:
        with _lock:
            _response_models[response_id] = model
            _request_started[response_id] = _event_ts(event) or time.time()
        if _dedupe(f"{response_id}:request"):
            _bump_trace("llm_calls")
            _stats["llm_calls"] += 1
    options = _mapping(_mapping(_mapping(payload).get("request")).get("request_options"))
    effort = options.get("reasoning_effort")
    fields = {"model": model}
    if effort in ("low", "high", "max", "none"):
        fields["reasoning_effort"] = str(effort)
    _write_event(event, "model.requesting", payload, extra=fields)


def _model_for_response(response_id: str, default_model: str = "") -> str:
    if response_id:
        with _lock:
            model = _response_models.get(response_id)
        if model:
            return model
    return default_model or "unknown"


def _event_ts(event: Any) -> float | None:
    """事件时间戳（毫秒）→ epoch 秒；缺失返回 None（交给窗口层取当前时间）"""
    value = getattr(event, "timestamp", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000.0
    return None


def _on_model_meta(event: Any, payload: Any) -> None:
    from client.infra.metrics import record_llm_tokens, record_usage_missing

    cfg = _load_config()
    response_id = extract_response_id(event, payload)
    # 没有 model.requesting 的 response 是 action loop 的直答合成事件：
    # 它不是新的 LLM 请求，也不该把「没有 usage」算成缺失。
    if response_id and not _has_request(response_id):
        _write_event(event, "model.meta", payload)
        return
    model = _model_for_response(response_id, cfg.get("default_model", ""))
    key = f"{response_id}:usage"
    ts = _event_ts(event)

    usage = extract_usage(payload)
    trace_id, session_id = _metric_trace_ids()
    if usage is None:
        if _dedupe(key):
            _stats["llm_usage_missing"] += 1
            record_usage_missing(model)
            window_store.record_llm_call(
                call_key=response_id, model=model,
                trace_id=trace_id, session_id=session_id,
                usage_missing=True, at=ts,
            )
    elif _dedupe(key):
        input_tokens, output_tokens = usage
        record_llm_tokens(model=model, input_tokens=input_tokens,
                          output_tokens=output_tokens)
        raw_usage = _mapping(_mapping(payload).get("model_request_telemetry")).get("usage")
        raw_usage = _mapping(raw_usage)
        cached = _mapping(raw_usage.get("prompt_tokens_details")).get("cached_tokens") or 0
        reasoning = _mapping(raw_usage.get("completion_tokens_details")).get("reasoning_tokens") or 0
        window_store.record_llm_call(
            call_key=response_id, model=model,
            trace_id=trace_id, session_id=session_id,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cached_tokens=int(cached), reasoning_tokens=int(reasoning), at=ts,
        )

    _write_event(event, "model.meta", payload, extra={"model": model})
    _annotate_span(response_id, model=model, usage=usage)


def _on_model_completed(event: Any, payload: Any, event_type: str) -> None:
    from client.infra.metrics import record_llm_latency, record_llm_request

    cfg = _load_config()
    response_id = extract_response_id(event, payload)
    if response_id and not _has_request(response_id):
        _write_event(event, event_type, payload)
        return
    model = _model_for_response(response_id, cfg.get("default_model", ""))
    key = f"{response_id}:latency"

    seconds = extract_duration_ms(payload)
    ts = _event_ts(event)
    if _dedupe(key):
        # model.status 的 status 缺失时视为成功；model.completed 只表示解析完成
        status = str(_mapping(payload).get("status") or "success")
        success = status in ("success", "completed", "")
        record_llm_request(model=model, status="success" if status == "completed" else status)
        trace_id, session_id = _metric_trace_ids()
        window_store.record_llm_call(
            call_key=response_id, model=model,
            trace_id=trace_id, session_id=session_id,
            duration_ms=None if seconds is None else seconds * 1000.0,
            success=success, at=ts,
        )
        if seconds is not None:
            record_llm_latency(model=model, seconds=seconds)

    _write_event(event, event_type, payload,
                 extra={"model": model, "duration_ms": None if seconds is None else round(seconds * 1000)})
    _annotate_span(response_id, duration_ms=None if seconds is None else round(seconds * 1000))


def _has_request(response_id: str) -> bool:
    with _lock:
        return response_id in _response_models


def _on_model_failed(event: Any, payload: Any, event_type: str) -> None:
    from client.infra.metrics import record_llm_request

    cfg = _load_config()
    response_id = extract_response_id(event, payload)
    model = extract_model_name(payload, cfg.get("default_model", ""))
    if model == "unknown":
        model = _model_for_response(response_id, cfg.get("default_model", ""))
    if _dedupe(f"{response_id}:failed"):
        record_llm_request(model=model, status="error")
        trace_id, session_id = _metric_trace_ids()
        window_store.record_llm_call(
            call_key=response_id, model=model,
            trace_id=trace_id, session_id=session_id,
            success=False, at=_event_ts(event),
        )
    _write_event(event, event_type, payload, extra={
        "model": model, "success": False,
        "error_kind": _runtime_error_kind(event),
    })


def _runtime_error_kind(event: Any) -> str | None:
    """读取 Agently ErrorInfo 的类型，不归档原始异常消息和堆栈。"""
    error = getattr(event, "error", None)
    kind = getattr(error, "type", None)
    return kind if isinstance(kind, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,95}", kind) else None


def _action_key(event: Any, payload: Any, name: str) -> tuple[str, str, int]:
    """不同 Action run 即使工具名和序号相同，也分别计算耗时。"""
    run = getattr(event, "run", None)
    fields = _mapping(payload)
    index = fields.get("command_index", fields.get("record_index", 0))
    return str(getattr(run, "run_id", "") or ""), name, index if type(index) is int else 0


def _on_action_started(event: Any, payload: Any) -> None:
    from client.infra.trace_tree import project_tool_evidence

    name = extract_action_name(payload)
    if not name:
        return
    key = _action_key(event, payload, name)
    with _lock:
        _tool_started[key] = time.monotonic()
    _start_span(f"tool:{key}", "agent.tool_execution",
                {"tool_name": name, "agent_name": str(_mapping(payload).get("agent_name") or "")})
    command = _mapping(_mapping(payload).get("command"))
    arguments, _ = project_tool_evidence(command.get("action_input"), None)
    _write_event(event, "action.started", payload, extra={"tool_input": arguments})


def _on_action_completed(event: Any, payload: Any, event_type: str) -> None:
    from client.infra.execution_evidence import current_run
    from client.infra.trace_tree import project_tool_evidence

    name = extract_action_name(payload)
    if not name:
        return
    key = _action_key(event, payload, name)
    with _lock:
        started = _tool_started.pop(key, None)
    elapsed = None if started is None else max(0.0, time.monotonic() - started)

    success, status = extract_action_success(payload)
    record = _mapping(_mapping(payload).get("record"))
    raw_result = _mapping(record.get("result"))
    preview = _mapping(raw_result.get("result_preview"))
    result = preview if preview else raw_result
    failure = _tool_failure_detail(record)
    success = success and event_type == "action.completed" and not failure
    code = result.get("reason_code") or result.get("error_code")
    error_kind = (code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
                  else _runtime_error_kind(event))
    _, evidence = project_tool_evidence(None, _framework_tool_output(name, result) if success else None)
    if result.get("reused") is True:
        evidence["reused"] = True
    run = current_run()
    receipt = run.framework_tool(key[0]) if run is not None else None
    evidence_span_id = receipt.span_id if receipt is not None else None
    if receipt is None or evidence_span_id is not None:
        _record_tool_metric(
            name, success=success, duration_ms=None if elapsed is None else elapsed * 1000,
            at=_event_ts(event), result_text=_tool_result_for_storage(record),
            evidence_span_id=evidence_span_id,
        )

    _write_event(event, event_type, payload, extra={
        "action_name": name,
        "success": success,
        "status": status,
        "duration_ms": None if elapsed is None else round(elapsed * 1000),
        "tool_output": evidence,
        "error_kind": error_kind if not success else None,
        **({"evidence_span_id": evidence_span_id} if evidence_span_id else {}),
        **(failure if not success else {}),
    })
    _end_span(f"tool:{key}",
              success=success, duration_ms=None if elapsed is None else round(elapsed * 1000))


def _framework_tool_output(name: str, result: Mapping[str, Any]) -> dict[str, Any]:
    """仅从已知工具契约提取可核对的结果，未知工具不保留正文。"""
    data = _mapping(result.get("data"))
    if name in {"fin_base_market_indicator_query", "query_stock_unlock_reduction"}:
        return {"items_count": len(result.get("results") or []), "outcome": result.get("status")}
    if name == "query_company_ir_activity":
        return {"items_count": len(result.get("rows") or []), "outcome": result.get("status"),
                "known_at": result.get("known_at")}
    if name == "query_etf_holdings_comparison":
        return {"items_count": len(result.get("results") or []), "outcome": result.get("status"),
                "common_count": _mapping(result.get("comparison")).get("common_count")}
    if name == "query_company_event_progress":
        return {"items_count": len(result.get("facts") or {}), "outcome": result.get("status")}
    if name == "fin_base_oper_indicator_query":
        return {"items_count": len(result.get("results") or []), "comparison_count": len(result.get("comparisons") or []),
                "outcome": result.get("status")}
    if name == "stock_select":
        return {"items_count": len(result.get("rows") or []), "market_regime": _mapping(result.get("market")).get("regime"),
                "market_as_of": result.get("trade_date"), "outcome": result.get("status")}
    if name == "explain_stock_move":
        market = _mapping(result.get("market"))
        evidence = _mapping(result.get("evidence"))
        return {"items_count": len(evidence.get("events") or []), "market_as_of": result.get("trade_date"),
                "breakdown": _mapping(market.get("assessment")).get("code"), "outcome": result.get("status")}
    if name == "fin_base_stock_indicator_query":
        return {"items_count": len(result.get("results") or []), "indicator_status": result.get("status")}
    if name == "get_market_quote":
        return {key: data.get(key) for key in ("last_price", "change_pct", "as_of")}
    if name == "get_kline_data":
        dates = data.get("dates")
        if isinstance(dates, list):
            return {"items_count": len(dates), "last_date": dates[-1] if dates else None,
                    "data_source": data.get("source")}
    if name == "get_stock_news" and isinstance(items := data.get("items"), list):
        return {"items_count": len(items), "refresh_status": _mapping(data.get("refresh")).get("status")}
    if name == "get_trade_plan":
        return {"plan_status": result.get("plan_status"),
                "expires_at": result.get("expires_at") or data.get("expires_at")}
    return {}


def _tool_failure_detail(record: Mapping[str, Any]) -> dict[str, str]:
    """从框架记录中取简短错误，不把成功响应或完整工具结果写入 Trace。"""
    from client.infra.log_redaction import sanitize_text

    result = _mapping(record.get("result"))
    preview = _mapping(record.get("result_preview") or result.get("result_preview"))
    reason = preview.get("error") or result.get("error") or record.get("error") or record.get("error_message")
    return {"failure_reason": sanitize_text(reason)[:400]} if isinstance(reason, str) and reason.strip() else {}


def record_chat_route(*, status: str, task_kinds: list[str], duration_ms: float,
                      tasks: list[dict[str, Any]] | None = None, error_kind: str = "",
                      task_id: int | None = None, field: str = "") -> None:
    """保存应用路由的类别及耗时，不写入对话或模型原文。"""
    trace_id, _ = _trace_ids()
    if not trace_id or not _load_config()["enabled"]:
        return
    _write_event(None, f"routing.{status}", {}, extra={
        "source": "chat_subtasks", "duration_ms": round(duration_ms, 2),
        "task_kinds": task_kinds, "tasks": tasks or [], "success": status == "planned",
        **({"error_kind": error_kind} if error_kind else {}),
        **({"task_id": task_id} if task_id is not None else {}),
        **({"field": field} if field else {}),
    })


def record_chat_outcomes(outcomes: list[dict[str, Any]]) -> None:
    """记录每个子任务的业务结果，与工具执行是否成功分开。"""
    trace_id, _ = _trace_ids()
    if trace_id and _load_config()["enabled"]:
        _write_event(None, "routing.outcomes", {}, extra={
            "source": "chat_subtasks",
            "tasks": [{key: item[key] for key in ("task_id", "kind", "status", "depends_on", "reason_code")
                       if key in item} for item in outcomes],
        })


def record_clarification(status: str, *, clarification_id: str, task_id: int,
                         origin_trace_id: str) -> None:
    """记录澄清交互及跨轮关联，不采集用户答案或计入业务工具。"""
    trace_id, _ = _trace_ids()
    if trace_id and _load_config()["enabled"]:
        _write_event(None, f"clarification.{status}", {}, extra={
            "source": "ask_clarification", "clarification_id": clarification_id,
            "task_id": task_id, "origin_trace_id": origin_trace_id,
        })


def record_plan_approval(event: str, *, execution_id: str, session_id: str,
                         origin_trace_id: str | None, plan_version_id: int | None,
                         state: str | None, error_kind: str | None) -> None:
    """关联生成与审批事件，跨请求沿用归档标识，不延长原 Span。"""
    if _load_config()["enabled"]:
        trace_id, _ = _trace_ids()
        _write_event(None, f"plan_approval.{event}", {}, extra={
            "source": "plan_approval", "trace_id": trace_id or origin_trace_id,
            "origin_trace_id": origin_trace_id, "execution_id": execution_id,
            "session_id": session_id, "plan_version_id": plan_version_id,
            "state": state, "error_kind": error_kind,
        })


def _record_tool_metric(
    tool_name: str, *, success: bool, duration_ms: float | None, at: float | None,
    result_text: str, evidence_span_id: str | None,
) -> None:
    """映射到已有指标表，重复的实际执行标识只计一次。"""
    from client.infra.metrics import record_tool_execution, record_tool_latency

    trace_id, session_id = _metric_trace_ids()
    inserted = window_store.record_tool_call(
        tool_name=tool_name, trace_id=trace_id, session_id=session_id, duration_ms=duration_ms,
        success=success, at=at, result_text=result_text, evidence_span_id=evidence_span_id,
    )
    if inserted is False or (inserted is None and evidence_span_id is not None):
        return
    record_tool_execution(tool_name=tool_name, success=success)
    if duration_ms is not None:
        record_tool_latency(tool_name=tool_name, seconds=duration_ms / 1000)
    _bump_trace("tool_calls")
    _stats["tool_calls"] += 1
    if not success:
        _stats["tool_failures"] += 1


def record_host_tool(tool_name: str, *, task_id: int, started_at: float,
                     duration_ms: float, success: bool, result: Any = None,
                     failure_reason: str = "", source: str = "chat_subtasks",
                     arguments: dict[str, Any] | None = None,
                     evidence: dict[str, Any] | None = None,
                     error_kind: str | None = None, evidence_span_id: str | None = None,
                     executed: bool = True) -> None:
    """记录应用直调工具，沿用对话 trace、明细表和工具指标。"""
    trace_id, _ = _metric_trace_ids()
    if not trace_id or not _load_config()["enabled"]:
        return
    if executed:
        _record_tool_metric(
            tool_name, success=success, duration_ms=duration_ms, at=started_at,
            result_text=_tool_result_for_storage({"result": result}), evidence_span_id=evidence_span_id,
        )
    run_id = f"host-{trace_id}" if source == "chat_subtasks" else f"host-{source}-{trace_id}"
    fields = {"run_id": run_id, "source": source, "task_id": task_id,
              "action_name": tool_name}
    payload = {"action_name": tool_name, "command_index": task_id, "record": {"success": success}}
    start_ms = round(started_at * 1000)
    from client.infra.trace_tree import project_tool_evidence

    arguments, evidence = project_tool_evidence(arguments, evidence)
    _write_event(None, "action.started", payload, extra={
        **fields, "ts": start_ms, "tool_input": arguments,
    })
    _write_event(None, "action.completed" if success else "action.failed", payload, extra={
        **fields, "ts": start_ms + round(duration_ms), "duration_ms": duration_ms, "success": success,
        "tool_output": evidence, "error_kind": error_kind,
        **({"evidence_span_id": evidence_span_id} if evidence_span_id else {}),
        **(_tool_failure_detail({"error": failure_reason}) if not success else {}),
    })


def record_plan_model(model: str, *, started_at: float, duration_ms: float,
                      usage: Any, success: bool, attempt_id: str, source: str = "trade_plan_preview") -> None:
    """将计划预览或研究专家的实际直连调用接入对话 Trace 和用量统计。"""
    from types import SimpleNamespace

    trace_id, _ = _metric_trace_ids()
    if not trace_id or not _load_config()["enabled"]:
        return
    try:
        run = SimpleNamespace(run_id=f"host-{source}-{trace_id}")
        started_ms = round(started_at * 1000)
        start = SimpleNamespace(run=run, source=source, timestamp=started_ms)
        end = SimpleNamespace(run=run, source=start.source, timestamp=started_ms + round(duration_ms))
        payload = {"response_id": attempt_id, "model": model,
                   "model_request_telemetry": {"duration_ms": duration_ms, "usage": usage}}
        _on_model_requesting(start, payload)
        if success or usage is not None:
            _on_model_meta(end, payload)
        if success:
            _on_model_completed(end, payload, "model.completed")
        else:
            _on_model_failed(end, payload, "model.failed")
    except Exception:
        logger.debug("直连模型观测记录失败 source=%s", source, exc_info=True)


def _bump_trace(field: str) -> None:
    ctx = _TRACE.get()
    if ctx is not None:
        ctx[field] = int(ctx.get(field) or 0) + 1


# ══════════════════════════════════════════════════════════════════
# OTel
# ══════════════════════════════════════════════════════════════════

def _get_tracer() -> Any:
    try:
        from client.infra.tracing import get_tracer

        return get_tracer()
    except Exception:
        return None


def _start_span(span_id: str, name: str, attributes: dict[str, Any]) -> Any:
    tracer = _get_tracer()
    if tracer is None:
        return None
    try:
        span = tracer.start_span(name)
        for key, value in attributes.items():
            if isinstance(value, (str, int, float, bool)):
                span.set_attribute(key, value)
        with _lock:
            _spans[span_id] = span
        return span
    except Exception:
        logger.debug("[AGENT_OBS] 创建 span 失败: %s", name, exc_info=True)
        return None


def _annotate_span(span_id: str, **attributes: Any) -> None:
    if not span_id:
        return
    with _lock:
        span = _spans.get(span_id)
    if span is None:
        return
    try:
        for key, value in attributes.items():
            if value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                span.set_attribute(key, value)
            elif isinstance(value, tuple) and len(value) == 2:
                span.set_attribute("input_tokens", value[0])
                span.set_attribute("output_tokens", value[1])
    except Exception:
        logger.debug("[AGENT_OBS] 设置 span 属性失败", exc_info=True)


def _end_span(span_id: str, **attributes: Any) -> None:
    _annotate_span(span_id, **attributes)
    with _lock:
        span = _spans.pop(span_id, None)
    if span is not None:
        try:
            span.end()
        except Exception:
            logger.debug("[AGENT_OBS] 结束 span 失败", exc_info=True)


# ══════════════════════════════════════════════════════════════════
# JSONL
# ══════════════════════════════════════════════════════════════════

def _jsonl_path() -> Path:
    cfg = _load_config()
    directory = Path(cfg["dir"])
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"events_{datetime.now().strftime('%Y%m%d')}.jsonl"


def _payload_digest(payload: Any) -> dict[str, Any]:
    """事件落盘摘要：只保留可观测字段，**不落完整 prompt / 响应正文**"""
    data = _mapping(payload)
    digest: dict[str, Any] = {}
    for key in ("agent_name", "action_name", "action_type", "status", "attempt_index",
                "response_id", "round_index", "command_index", "record_index", "format"):
        if key in data:
            digest[key] = data[key]
    record = _mapping(data.get("record"))
    if record:
        digest["record"] = {
            k: record.get(k) for k in ("status", "success", "action_id", "tool_name")
            if k in record
        }
    return digest


def _write_event(event: Any, event_type: str, payload: Any,
                 extra: dict[str, Any] | None = None) -> None:
    _stats["events_total"] += 1
    run = getattr(event, "run", None)
    ctx = _TRACE.get() or {}
    row = {
        "type": "event",
        "ts": getattr(event, "timestamp", None) or int(time.time() * 1000),
        "event_type": event_type,
        "source": getattr(event, "source", None),
        "level": getattr(event, "level", None),
        "trace_id": ctx.get("trace_id"),
        "session_id": ctx.get("session_id"),
        "agent_name": getattr(run, "agent_name", None) if run is not None else None,
        "run_id": getattr(run, "run_id", None) if run is not None else None,
        "root_run_id": getattr(run, "root_run_id", None) if run is not None else None,
        "parent_run_id": getattr(run, "parent_run_id", None) if run is not None else None,
        "execution_id": getattr(run, "execution_id", None) if run is not None else None,
        "payload": _payload_digest(payload),
    }
    if extra:
        row.update(extra)
    _write_jsonl(row)


def _blob_limit() -> int:
    """大字符串落 blob 的阈值（与工具结果上限一致）；取不到时关闭 blob"""
    try:
        from client.app.chat_budget import tool_result_limit

        return int(tool_result_limit())
    except Exception:  # noqa: BLE001
        return 0


def _write_jsonl(row: dict[str, Any]) -> None:
    cfg = _load_config()
    if not cfg.get("jsonl"):
        return
    # 脱敏必须在**唯一落盘出口**做：任何新增字段自动受保护
    from client.infra.log_redaction import sanitize_json_line

    path = _jsonl_path()
    line = sanitize_json_line(row, blob_dir=path.parent, blob_limit=_blob_limit())
    if line is None:
        _stats["jsonl_errors"] += 1
        return
    try:
        with _lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        _stats["jsonl_errors"] += 1
        logger.debug("[AGENT_OBS] 写 JSONL 失败", exc_info=True)


# ══════════════════════════════════════════════════════════════════
# 安装 / 卸载
# ══════════════════════════════════════════════════════════════════

#: 订阅的事件闭集。**不订阅 model.streaming / reasoning.delta**：
#: 逐 token 事件量极大且对指标无贡献；triggerflow/session 事件也不进 JSONL。
_EVENT_TYPES = [
    "model.requesting",
    "model.meta",
    "model.status",
    "model.completed",
    "model.failed",
    "model.request_failed",
    "model.parse_failed",
    "model.validation_error",
    "model.validation_failed",
    "action.started",
    "action.completed",
    "action.failed",
    "action.blocked",
    "action.approval_required",
    "action.loop_completed",
    "action.loop_failed",
    "agent_execution.started",
    "agent_execution.completed",
    "agent_execution.failed",
]


def install() -> bool:
    """注册 Agently 全局事件 hook（幂等）

    Returns: True 表示已安装（或原本已安装）；False 表示配置关闭或框架不可用。
    """
    global _installed
    cfg = _load_config()
    if not cfg.get("enabled", True):
        logger.info("[AGENT_OBS] 事件采集已关闭（observability.agent_events.enabled=false）")
        return False
    with _lock:
        if _installed:
            return True
    try:
        from agently.base import event_center

        event_center.register_hook(
            handle_event,
            event_types=_EVENT_TYPES,
            hook_name="qtrader_agent_observability",
            # await：事件处理是纯本地操作，且必须保证 conversation 收尾前
            # 计数已落定（background 会让 finish_trace 读到偏小的数）。
            delivery_policy={"mode": "raw", "dispatch": "await"},
        )
        # 逐 token 事件单独一个 background hook：只用于 TTFT，首条之后早退
        event_center.register_hook(
            handle_stream_event,
            event_types=["model.streaming"],
            hook_name="qtrader_agent_observability_stream",
            delivery_policy={"mode": "raw", "dispatch": "background"},
        )
    except Exception:
        logger.exception("[AGENT_OBS] 注册事件 hook 失败")
        return False

    with _lock:
        _installed = True
    logger.info("[AGENT_OBS] Agently 事件采集已启用")
    return True


def uninstall() -> None:
    """移除 hook（测试与热切换用）"""
    global _installed
    try:
        from agently.base import event_center

        event_center.unregister_hook("qtrader_agent_observability")
        event_center.unregister_hook("qtrader_agent_observability_stream")
    except Exception:
        logger.debug("[AGENT_OBS] 卸载 hook 失败", exc_info=True)
    with _lock:
        _installed = False
        _seen.clear()
        _tool_started.clear()
        for span in _spans.values():
            try:
                span.end()
            except Exception:
                pass
        _spans.clear()


def is_installed() -> bool:
    return _installed


def stats() -> dict[str, int]:
    """返回采集统计快照（供状态端点）"""
    with _lock:
        snapshot = dict(_stats)
    snapshot["installed"] = 1 if _installed else 0
    return snapshot


def reset_for_tests() -> None:
    """测试用：清空去重表、工具计时、trace 与统计"""
    global _installed
    with _lock:
        _seen.clear()
        _response_models.clear()
        _llm_counted.clear()
        _request_started.clear()
        _ttft_seen.clear()
        _tool_started.clear()
        _spans.clear()
        for key in _stats:
            _stats[key] = 0
    _TRACE.set(None)
    _installed = False
    window_store.clear()


def load_trace(trace_id: str, *, days: int | None = 7, limit: int = 500,
               directory: Path | None = None) -> dict[str, Any]:
    """按 trace_id 从 JSONL 回放一次对话的事件序列（瀑布图数据源）

    **不新增内存缓冲**：JSONL 已含 trace_id 与时间戳，直接扫描即可，重启后仍可回溯。
    只读最近 `days` 天的事件；离线恢复传入 None 可检查备份中的旧事件。
    单次最多 `limit` 条。
    """
    wanted = (trace_id or "").strip()
    if not wanted:
        return {"trace_id": "", "event_count": 0, "summary": None, "events": []}
    directory = Path(_load_config()["dir"]) if directory is None else directory
    cutoff_ms = None if days is None else (time.time() - max(1, days) * 86400) * 1000
    events: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in sorted(directory.glob("events_*.jsonl"), reverse=True):
            if not path.resolve().is_relative_to(directory.resolve()):
                continue
            try:
                with path.open(encoding="utf-8") as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except Exception:
                            continue
                        if str(row.get("trace_id") or "") != wanted:
                            continue
                        if cutoff_ms is not None and float(row.get("ts") or 0) < cutoff_ms:
                            continue
                        events.append(row)
                        if len(events) >= limit:
                            break
            except OSError:
                logger.debug("[AGENT_OBS] 读取 trace 文件失败: %s", path, exc_info=True)
            if len(events) >= limit:
                break
    events.sort(key=lambda row: float(row.get("ts") or 0))
    summary = next(
        (row for row in events if row.get("type") == "conversation_summary"), None)
    return {
        "trace_id": wanted,
        "event_count": len(events),
        "summary": summary,
        "events": events,
    }


__all__ = [
    "install",
    "uninstall",
    "is_installed",
    "begin_trace",
    "finish_trace",
    "current_trace",
    "handle_event",
    "handle_stream_event",
    "load_trace",
    "extract_model_name",
    "extract_usage",
    "extract_duration_ms",
    "extract_action_name",
    "extract_action_success",
    "stats",
    "reset_for_tests",
]
