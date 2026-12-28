"""普通对话的独立 CrewAI 研究节点，宿主持有全部模型凭据与证据。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, time
from typing import Any

import httpx

from client.infra import execution_evidence as observe
from client.infra.model_evidence import direct_chat_json, take_chat_message
from client.services.app_config import checked_section as section
from client.services.chat_analysis import AnalysisReview
from client.services.chat_prompts import chat_prompt_snapshot
from client.services.llm_client import llm_headers
from client.services.resilience import get_llm_breaker

_ROOT = Path(__file__).resolve().parents[2]
_WORKER = _ROOT / "client/workflow/research_worker/run.py"


def backend() -> str:
    """部署方选择研究实现，同一回合不会自动切换。"""
    value = os.environ.get("QTRADER_RESEARCH_BACKEND") or section("chat_control").get("research_backend", "agently")
    if value not in {"agently", "crewai"}:
        raise ValueError("研究框架只能选择 agently 或 crewai")
    return value


def _complete(role: str, messages: Any, session_id: str) -> str:
    """仅接受文本消息，使用主应用的供应商和实际发送边界。"""
    if role not in {"研究员", "独立复核员"} or not isinstance(messages, list) or not messages:
        raise ValueError("研究进程提交了无效的角色或请求")
    if any(not isinstance(m, dict) or m.get("role") not in {"user", "system", "assistant"}
           or not isinstance(m.get("content"), str) for m in messages):
        raise ValueError("专家只能提交文本模型请求")
    cfg = section("model")
    key = os.getenv("LLM_API_KEY") or cfg.get("api_key")
    if not key or not cfg.get("base_url") or not cfg.get("model_name"):
        raise ValueError("模型网关未配置")
    profile = chat_prompt_snapshot().stages.get("analysis_specialist")
    model = profile.model_name if profile and profile.model_name else cfg["model_name"]
    body = {"model": model, "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "max_tokens": 3072, "stream": False}
    effort = (cfg.get("task_plan_reasoning_effort") or {}).get(model)
    if profile is not None:
        body.update(profile.wire_options(effort, truncated=False))
    elif effort:
        body["reasoning_effort"] = effort
    breaker = get_llm_breaker()
    if not breaker.allow_request():
        raise RuntimeError("模型供应商熔断中")
    from client.infra.agent_observability import record_plan_model
    started_at, started = time(), monotonic()
    sent: list[str] = []
    usage, success = None, False
    limits = getattr(observe.current_run(), "chat_limits", None)
    timeout = profile.attempt_timeout_seconds if profile is not None else 60
    if limits is not None:
        timeout = max(.1, min(timeout, limits.deadline - started))
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client, direct_chat_json(
            client, cfg["base_url"].rstrip("/") + "/chat/completions", body=body, headers=llm_headers(key, session_id),
            name=f"crewai.{role}", on_attempt=sent.append,
        ) as (payload, node, payload_id):
            usage = payload.get("usage")
            message, _ = take_chat_message(payload, node, payload_id)
            if payload["choices"][0].get("finish_reason") == "length":
                raise ValueError("专业核对输出达到长度限制，不能交接未完成的意见")
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("专家模型没有返回正文")
            success = True
    except (httpx.TimeoutException, httpx.NetworkError):
        breaker.record_failure()
        raise
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500 or exc.response.status_code == 429:
            breaker.record_failure()
        else:
            breaker.release_probe()
        raise
    except BaseException:
        breaker.release_probe()
        raise
    finally:
        if sent:
            record_plan_model(model, started_at=started_at, duration_ms=(monotonic() - started) * 1000,
                              usage=usage, success=success, attempt_id=sent[0], source=f"crewai.{role}")
    breaker.record_success()
    return content


async def review(payload: dict[str, Any], session_id: str) -> tuple[dict[str, Any], int]:
    """运行一次研究与交叉复核，取消或超时后回收子进程。"""
    executable = Path(os.environ.get("QTRADER_CREW_PYTHON") or _ROOT / ".venv/crewai/Scripts/python.exe")
    if not executable.is_file():
        raise FileNotFoundError("CrewAI 独立解释器尚未安装")
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "LANG")
           if key in os.environ}
    env.update(CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", CREWAI_TRACING_ENABLED="false",
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1", NO_COLOR="1")
    with TemporaryDirectory(prefix="qtrader-crew-") as workspace:
        local, roaming = (Path(workspace) / "AppData" / name for name in ("Local", "Roaming"))
        local.mkdir(parents=True)
        roaming.mkdir()
        env.update(HOME=workspace, USERPROFILE=workspace, LOCALAPPDATA=str(local), APPDATA=str(roaming),
                   CREWAI_STORAGE_DIR=workspace)
        proc = await asyncio.create_subprocess_exec(
            str(executable), "-X", "utf8", str(_WORKER), cwd=workspace, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=1024 * 1024, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.stdin is not None and proc.stdout is not None
        count = 0
        try:
            async with asyncio.timeout(105):
                next_message: dict[str, Any] = {"payload": payload}
                while True:
                    proc.stdin.write(json.dumps(next_message, ensure_ascii=False).encode("utf-8") + b"\n")
                    await proc.stdin.drain()
                    line = await proc.stdout.readline()
                    if not line:
                        raise RuntimeError("CrewAI 进程提前结束")
                    frame = json.loads(line)
                    if frame.get("type") == "error":
                        raise RuntimeError(f"CrewAI 研究节点失败（{frame.get('reason')}，{frame.get('location')}）")
                    if frame.get("type") == "result":
                        evidence = payload["证据"]
                        outcome = {key: AnalysisReview.model_validate_json(frame[key]).checked(
                                       evidence, draft=payload.get("待核对草稿"), user_clause=payload.get("本项用户原话", ""))
                                   for key in ("research", "review")}
                        if await proc.wait() != 0:
                            raise RuntimeError("CrewAI 未正常结束")
                        return outcome, count
                    if frame.get("type") != "model" or count >= 4:
                        raise ValueError("CrewAI 未交付有效结果或已达到模型轮次上限")
                    count += 1
                    role = frame["role"]
                    with observe.span("specialist", role, data={"engine": "crewai", "call_index": count}):
                        content = await asyncio.to_thread(_complete, role, frame["messages"], session_id)
                    next_message = {"type": "answer", "content": content}
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
