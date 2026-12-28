"""共享 LLM 调用薄封装（settings.yaml → OpenAI 兼容 /chat/completions）

动机：`news_analyzer._call_llm` 与 `catalyst_collector._call_llm` 各有一份几乎相同的
实现（读 settings.yaml + httpx 直连 + 取 content/reasoning_content），第三处调用方
（spec 61 复盘叙述）不该再抄一份。

模型不可用时保留既有空串语义。核心证据未提交时按 Spec 113 关闭派发并向调用方报错。
"""
from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from pathlib import Path
from time import sleep
from typing import Any

import httpx

from client.infra import execution_evidence as evidence
from client.infra.model_evidence import ModelAttempt, parse_chat_payload, post_json, take_chat_message
from client.infra.tracing import trace_span

logger = logging.getLogger(__name__)

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "settings.yaml"


def _model_config() -> dict[str, Any]:
    import yaml

    if not SETTINGS_PATH.exists():
        return {}
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return cfg.get("model", {}) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[LLM] 读取 settings.yaml 失败: %s", e)
        return {}


# opencode Go 网关（zen/go）要求每个请求带 `x-opencode-session`（缺失 → 400
# MissingSessionID）；文档要求同一对话复用同一 ID 以优化路由，故进程内生成一次。
_SESSION_ID = f"qtrader-{uuid.uuid4().hex}"


def llm_session_id() -> str:
    """进程级 LLM 会话标识（opencode Go 网关用于路由优化；同进程稳定复用）"""
    return _SESSION_ID


def llm_headers(api_key: str, session: str | None = None) -> dict[str, str]:
    """LLM 请求公共头（Bearer 认证 + opencode 网关会话标识）

    Args:
        api_key: Bearer 密钥
        session: 会话标识；缺省复用进程级稳定 ID。对话流可传自己的会话 ID，
            使同一对话的多次请求落在同一路由上。

    Returns:
        含 Content-Type / Authorization / x-opencode-session 的请求头
    """
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "x-opencode-session": session or _SESSION_ID,
    }


def call_llm(system: str, user_prompt: str, max_tokens: int = 1024,
             temperature: float = 0.1, timeout: int = 60,
             fallback_to_reasoning: bool = True) -> str:
    """调用 LLM，在提交原始响应后处理结果。

    Args:
        fallback_to_reasoning: `content` 为空时是否退回 `reasoning_content`。
            思考型模型（如 deepseek-v4-flash）先输出思考再给答案；若 max_tokens
            在思考阶段就被耗尽，则 `content` 为空而 `reasoning_content` 是**内心
            独白**（常含英文、自我推演）。需要"绝不泄漏思考过程"的调用方
            （如分时走势分析）应传 False —— 宁可降级为空，也不把思考当答案。
    """
    cfg = dict(_model_config())

    resolved_key = cfg.get("api_key", "")
    resolved_base = cfg.get("base_url", "")
    resolved_model = cfg.get("model_name", "")
    if not resolved_key or not resolved_base or not resolved_model:
        logger.info("[LLM] 未配置 model（api_key/base_url/model_name），跳过调用")
        return ""

    existing = evidence.current_run()
    scope = nullcontext(existing) if existing is not None else evidence.execution("model.direct")
    with scope as run:
        return _call_completions(
            run, own_execution=existing is None, url=f"{resolved_base.rstrip('/')}/chat/completions",
            headers=llm_headers(resolved_key), body={
                "model": resolved_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
                "max_tokens": int(max_tokens), "temperature": float(temperature),
            }, timeout=timeout, fallback_to_reasoning=fallback_to_reasoning,
        )


def _call_completions(
    run: evidence.Execution, *, own_execution: bool, url: str, headers: dict[str, str],
    body: dict[str, Any], timeout: int, fallback_to_reasoning: bool,
) -> str:
    """记录一次逻辑调用和它的每次实际尝试，保留原有重试条件。"""
    from client.services.resilience import get_llm_breaker, llm_retry_settings

    run.ensure_open()
    breaker = get_llm_breaker()
    if not breaker.allow_request():
        logger.warning("[LLM] 熔断器处于 %s，跳过调用", breaker.state)
        evidence.record("model.dispatch.skipped", data={"reason": "circuit_open"})
        if own_execution:
            run.finish(status="failed", outcome="failed", error_code="circuit_open")
        return ""

    logical_request_id = uuid.uuid4().hex
    retries, backoff = llm_retry_settings()
    with evidence.span("model_request", "direct_chat_completions", logical_request_id=logical_request_id) as logical:
        assert logical is not None
        for index in range(retries + 1):
            try:
                with trace_span("agent.llm_inference", {
                        "provider": "openai_compatible", "model": body["model"], "attempt": index + 1,
                }) as telemetry:
                    try:
                        with httpx.Client(timeout=timeout) as client:
                            response, attempt = post_json(
                                client, url, body=body, headers=headers, name="direct_chat_completions",
                                logical_request_id=logical_request_id,
                            )
                        response.raise_for_status()
                        assert attempt is not None
                        content = _consume_chat_reply(response, attempt, fallback_to_reasoning=fallback_to_reasoning)
                    except Exception:
                        if telemetry is not None:
                            telemetry.set_attribute("success", False)
                        raise
                    if telemetry is not None:
                        telemetry.set_attribute("success", True)
                    breaker.record_success()
                    outcome = "no_data" if not content else ("partial" if attempt.producer_complete is False else "completed")
                    logical.finish(data={"outcome": outcome})
                    break
            except evidence.EvidenceError:
                raise
            except Exception as error:
                if index < retries:
                    logger.warning("[LLM] 第 %d 次调用失败，%.2fs 后重试: %s", index + 1, backoff,
                                   type(error).__name__)
                    sleep(backoff)
                else:
                    logger.warning("[LLM] 调用失败: %s", type(error).__name__)
        else:
            breaker.record_failure()
            logical.finish(status="failed", error_code="model_attempts_failed")
            if own_execution:
                run.finish(status="failed", outcome="failed", error_code="model_attempts_failed")
            return ""
    if own_execution:
        run.finish(outcome=outcome)
    return content


def _consume_chat_reply(response: httpx.Response, attempt: ModelAttempt, *, fallback_to_reasoning: bool) -> str:
    """分别记录实际 JSON 解析、消息结构校验和下游消费。"""
    source = {"source_span_id": attempt.span.span_id, "source_payload_id": attempt.raw_payload_id}
    with evidence.span("model_processing", "direct_chat_reply", data=source) as processing:
        assert processing is not None
        parsed, parsed_id = parse_chat_payload(response, attempt, processing)
        message, validated_id = take_chat_message(parsed, processing, parsed_id)
        content = str(message.get("content") or "")
        if not content and fallback_to_reasoning:
            content = str(message.get("reasoning_content") or "")
            delivered = {"reasoning_content": content} if content else {"content": ""}
        else:
            delivered = {"content": content}
        processing.finish(delivered, label="consumed_output", data={"source_payload_id": validated_id})
        return content
