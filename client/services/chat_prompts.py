"""普通对话的启动快照、提示词契约与模型阶段配置。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from client.services.app_config import checked_section

_PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"
_STAGE_TIMEOUTS = {"task_plan": 75, "analysis_reasoning": 180, "analysis_specialist": 45, "analysis_answer": 90,
                   "analysis_revision": 90, "analysis_audit": 75}


class ChatPromptConfigurationError(ValueError):
    """当前对话阶段所需的提示词或模型配置不可用。"""


class ModelStageOptions(BaseModel):
    """本轮模型阶段的供应商参数与等待上限。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)
    model_name: str | None = Field(default=None, min_length=1, max_length=160)
    reasoning_effort: Literal["low", "high", "max", "none"] | None = None
    thinking: bool | None = None
    json_mode: bool = False
    max_output_tokens: int | None = Field(default=None, gt=0)
    repair_max_output_tokens: int | None = Field(default=None, gt=0)
    attempt_timeout_seconds: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_repair_limit(self) -> ModelStageOptions:
        """截断修复额度不得低于首发额度。"""
        if (self.max_output_tokens is not None and self.repair_max_output_tokens is not None
                and self.repair_max_output_tokens < self.max_output_tokens):
            raise ValueError("阶段修复输出额度不得小于首发额度")
        return self

    def wire_options(self, default_effort: str | None, *, truncated: bool) -> dict[str, Any]:
        """仅发送本阶段声明的供应商选项，长度截断才启用修复额度。"""
        options: dict[str, Any] = {}
        effort = self.reasoning_effort
        if effort is None and self.model_name is None and self.thinking is not False:
            effort = default_effort
        if effort is not None:
            options["reasoning_effort"] = effort
        if self.thinking is not None:
            options["thinking"] = {"type": "enabled" if self.thinking else "disabled"}
        if self.json_mode:
            options["response_format"] = {"type": "json_object"}
        maximum = self.repair_max_output_tokens if truncated and self.repair_max_output_tokens else self.max_output_tokens
        if maximum is not None:
            options["max_tokens"] = maximum
        return options


@dataclass(frozen=True)
class ChatPromptSnapshot:
    """一次启动得到的提示词和配置校验结果。"""

    task_plan: str
    analysis: Mapping[str, str]
    stages: Mapping[str, ModelStageOptions]
    task_plan_error: str
    analysis_error: str
    prompt_sha256: str
    route_sections: Mapping[str, str] = field(default_factory=dict)

    def routing_instructions(self, *, history: bool, references: bool, pending: bool, target: bool,
                             dated: bool = False) -> str:
        """按日期和已有会话材料补充契约，保留精简的意图目录。"""
        enabled = {"dated": dated, "history": history, "references": references, "pending": pending, "target": target}
        return "\n".join([self.task_plan, *(self.route_sections[key] for key in enabled if enabled[key])])


def _read_prompts(name: str, required: tuple[str, ...]) -> dict[str, str]:
    """校验文件是映射且所有实际消耗的模板均非空。"""
    try:
        value = yaml.safe_load((_PROMPT_DIR / name).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ChatPromptConfigurationError(f"无法读取或解析 {name}") from exc
    if not isinstance(value, dict):
        raise ChatPromptConfigurationError(f"{name} 必须是提示词映射")
    missing = [key for key in required if not isinstance(value.get(key), str) or not value[key].strip()]
    if missing:
        raise ChatPromptConfigurationError(f"{name} 缺少有效提示词 {'、'.join(missing)}")
    return {key: value[key] for key in required}


def _model_stages() -> dict[str, ModelStageOptions]:
    """按已实现的普通对话阶段校验配置，保留独立研判与正文的职责。"""
    raw = checked_section("chat_control").get("model_stages", {})
    if not isinstance(raw, dict):
        raise ChatPromptConfigurationError("chat_control.model_stages 必须是映射")
    reasoning = "analysis_reasoning" in raw
    stages: dict[str, ModelStageOptions] = {}
    for name, seconds in _STAGE_TIMEOUTS.items():
        if name not in raw and not (reasoning and name in {"analysis_answer", "analysis_revision"}):
            continue
        configured = raw.get(name, raw.get("analysis_answer", {}) if name == "analysis_revision" else {})
        if not isinstance(configured, dict):
            raise ChatPromptConfigurationError(f"chat_control.model_stages.{name} 必须是映射")
        if reasoning and name in {"analysis_answer", "analysis_revision"}:
            if configured.get("thinking") is True or configured.get("reasoning_effort") is not None:
                raise ChatPromptConfigurationError("启用独立研判时，分析正文和修订须关闭模型推理")
            configured = {**configured, "thinking": False}
        try:
            stages[name] = ModelStageOptions.model_validate({"attempt_timeout_seconds": seconds, **configured})
        except ValidationError as exc:
            raise ChatPromptConfigurationError(f"chat_control.model_stages.{name} 配置无效") from exc
    return stages


@cache
def chat_prompt_snapshot() -> ChatPromptSnapshot:
    """启动时装载并保留校验结果，切换分支后继续使用本进程已加载的内容。"""
    routing, analysis, stages = "", {}, {}
    sections: dict[str, str] = {}
    task_plan_error = analysis_error = ""
    try:
        route = _read_prompts("chat_task_plan.yaml", ("instructions", "sector_evidence", "history", "references",
                                                     "pending", "target", "dated"))
        routing = route["instructions"] + "\n" + route["sector_evidence"]
        sections = {key: route[key] for key in ("history", "references", "pending", "target", "dated")}
    except ChatPromptConfigurationError as exc:
        task_plan_error = str(exc)
    try:
        stages = _model_stages()
    except ValueError as exc:
        analysis_error = str(exc)
        task_plan_error = task_plan_error or analysis_error
    else:
        required = ("instructions", "revision", "review", "correction_review", "adjudicate", "audit",
                    "stock_outlook", "daily_calculation", "daily_answer", "daily_audit")
        if "analysis_reasoning" in stages:
            required += ("reasoning", "index_outlook")
        try:
            analysis = _read_prompts("chat_analysis.yaml", required)
        except ChatPromptConfigurationError as exc:
            analysis_error = str(exc)
    digest = sha256(yaml.safe_dump({"task_plan": routing, "route_sections": sections, "analysis": analysis},
                                  allow_unicode=True, sort_keys=True).encode("utf-8")).hexdigest()
    return ChatPromptSnapshot(routing, MappingProxyType(analysis), MappingProxyType(stages),
                              task_plan_error, analysis_error, digest, MappingProxyType(sections))
