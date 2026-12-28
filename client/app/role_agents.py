"""角色 Agent 工厂（spec 97 Phase 1）

把 4 个角色（`charles-data` / `zoe-analysis` / `ethan-plans` / `kris-risk`）构造成
各自独立的 Agently Agent 实例：独立 system prompt、独立工具集、可独立配置模型。

与 `client/app/agent.py` 的分工：

| 模块 | 形态 | 工具集 | 提示词 |
|------|------|--------|--------|
| `agent.py` | 全局单例（既有对话路径） | 全部工具 | 四角色合一 |
| `role_agents.py` | 每角色一个实例 | 仅该角色 SKILL 声明的 | 该角色 SKILL 正文 |

工具集来自 SKILL frontmatter 的 `tools:`（`loader.list_skills` 已解析），
角色需要访问的新增工具由 SKILL 声明。普通聊天专用工具由对应子任务绑定。
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

from client.prompts.loader import list_skills, load_prompt, load_skill
from client.tools import manager, model_can_call

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
SETTINGS_PATH = ROOT / "client" / "settings.yaml"

#: 参与 supervisor 协作的角色（与 client/prompts/skills/ 下的目录名一致）
ROLE_SKILLS: tuple[str, ...] = ("charles-data", "zoe-analysis", "ethan-plans", "kris-risk")

_MODEL_PREFIX = "plugins.ModelRequester.OpenAICompatible"

_role_agents: dict[str, Any] = {}
_lock = threading.RLock()


# ── 工具映射 ──


def _require_role(role: str) -> None:
    if role not in ROLE_SKILLS:
        raise KeyError(f"未知角色: {role}（可选: {', '.join(ROLE_SKILLS)}）")


def role_tool_names(role: str) -> list[str]:
    """角色声明的工具名（来自 SKILL frontmatter，保持声明顺序）

    Raises:
        KeyError: role 不在 `ROLE_SKILLS` 中
    """
    _require_role(role)
    for skill in list_skills():
        if skill["name"] == role:
            return list(skill["tools"])
    return []


def role_system_prompt(role: str) -> str:
    """角色系统提示词 = SKILL 正文（已剥离 frontmatter）+ 通用规则

    Raises:
        KeyError: role 不在 `ROLE_SKILLS` 中
    """
    _require_role(role)
    body = load_skill(role).strip()
    rules = (load_prompt("system_prompt", "rules") or "").strip()
    if rules:
        return f"{body}\n\n## 规则\n{rules}"
    return body


# ── 模型配置 ──


def _load_model_config() -> Optional[dict]:
    """从 settings.yaml 读模型配置；缺文件或缺凭据返回 None"""
    if not SETTINGS_PATH.exists():
        logger.warning("[role_agents] settings.yaml 不存在: %s", SETTINGS_PATH)
        return None
    try:
        import yaml

        config = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001 — 配置不可读不应阻断，返回 None 由调用方判定
        logger.warning("[role_agents] 读取 settings.yaml 失败: %s", e)
        return None

    model_cfg = dict(config.get("model", {}) or {})
    api_key = os.getenv("LLM_API_KEY") or model_cfg.get("api_key", "")
    if not api_key:
        logger.warning("[role_agents] 未配置 LLM 凭据（LLM_API_KEY 或 model.api_key）")
        return None
    model_cfg["api_key"] = api_key
    return model_cfg


def _session_headers() -> dict[str, str]:
    """opencode 网关要求的会话标识头；取不到就不带（由网关报错暴露）"""
    try:
        from client.services.llm_client import llm_session_id

        return {"x-opencode-session": llm_session_id()}
    except Exception as e:  # noqa: BLE001
        logger.warning("[role_agents] x-opencode-session 未设置: %s", e)
        return {}


def configure_agent_model(agent: Any, model_cfg: dict, *, model_override: str | None = None) -> None:
    """把模型配置灌入 agent 实例

    与 `client/app/agent.py::get_agent` 保持同一套键路径（两边漂移会导致
    「单例能跑、角色实例 401」这类难查故障）。

    Args:
        model_override: 覆盖 model_name，用于给不同角色分配不同模型档位
            （对接 91-SPEC 多模型路由）；None 时用 settings.yaml 的值。
    """
    from client.infra.agently_evidence import register_capture_requester

    register_capture_requester(agent)
    agent.settings.set(f"{_MODEL_PREFIX}.base_url", model_cfg.get("base_url", ""))
    agent.settings.set(f"{_MODEL_PREFIX}.api_key", model_cfg.get("api_key", ""))
    model_name = model_override or model_cfg.get("model_name", "")
    agent.settings.set(f"{_MODEL_PREFIX}.model", model_name)
    agent.settings.set(f"{_MODEL_PREFIX}.stream", True)
    effort = model_cfg.get("task_plan_reasoning_effort", {}).get(model_name)
    if effort in ("low", "high", "max", "none"):
        agent.settings.set("qtrader.task_plan_reasoning_effort", effort)

    client_options: dict[str, Any] = {"http2": False, "trust_env": False}
    headers = _session_headers()
    if headers:
        client_options["headers"] = headers
    agent.settings.set(f"{_MODEL_PREFIX}.client_options", client_options)

    agent.activate_model(model_cfg.get("provider", ""))


# ── Agent 构造 ──


def _ensure_framework_patches() -> None:
    """安装与单例 agent 相同的框架补丁（类级/全局，重复调用幂等）"""
    try:
        from client.app.agent import (
            _patch_action_artifact_limits,
            _patch_openai_compatible_tools,
        )

        _patch_openai_compatible_tools()
        _patch_action_artifact_limits()
    except Exception as e:  # noqa: BLE001 — 补丁失败不影响角色 agent 基本可用
        logger.warning("[role_agents] 框架补丁安装失败: %s", e)


def _register_role_tools(agent: Any, role: str, *, required_tool: str | None = None) -> list[str]:
    """只注册该角色声明的工具；返回实际注册成功的名字列表"""
    registered: list[str] = []
    for name in role_tool_names(role):
        if required_tool is not None and name != required_tool:
            continue
        if not model_can_call(name, role=role):
            continue
        if not manager.has(name):
            logger.warning("[role_agents] %s 声明的工具 %s 未注册，已跳过", role, name)
            continue
        try:
            agent.action_func(manager.get_turn_action_func(name))
            registered.append(name)
        except Exception as e:  # noqa: BLE001 — 单个工具注册失败不应拖垮整个角色
            logger.warning("[role_agents] 注册工具 %s 到 %s 失败: %s", name, role, e)
    return registered


def build_role_agent(
    role: str,
    *,
    model_cfg: dict | None = None,
    model_override: str | None = None,
    required_tool: str | None = None,
) -> Any:
    """构造一个角色 agent 实例（不缓存；每次调用返回新实例）

    Args:
        role: `ROLE_SKILLS` 之一
        model_cfg: 模型配置；None 时从 settings.yaml 读
        model_override: 覆盖模型名（按角色分配档位）
        required_tool: 本次限定的工具。角色必须声明该工具且注册成功。

    Raises:
        KeyError: 未知角色
        RuntimeError: 缺模型配置
    """
    _require_role(role)
    cfg = model_cfg if model_cfg is not None else _load_model_config()
    if cfg is None:
        raise RuntimeError(f"无法构造角色 agent（{role}）：缺少模型配置或凭据")

    _ensure_framework_patches()

    import agently

    agent = agently.Agent()
    configure_agent_model(agent, cfg, model_override=model_override)

    agent.set_agent_prompt("system", role_system_prompt(role))
    registered = _register_role_tools(agent, role, required_tool=required_tool)
    if required_tool is not None and required_tool not in registered:
        raise ValueError("角色未注册所需的工具")
    agent.set_agent_prompt("tools", _tool_prompt_entries(registered))

    agent.settings.set("action.protocol", "native_tool_calls")
    agent.set_action_loop(enabled=False)

    return agent


def _tool_prompt_entries(registered: list[str]) -> list[dict]:
    """把已注册的工具渲染成 prompt 的 tools 列表（与 agent.py 同形状）

    只列**注册成功**的工具 —— 声明了但注册失败的工具若仍出现在 prompt 里，
    模型会调用一个不存在的工具。
    """
    entries: list[dict] = []
    for name in registered:
        info = manager.get_info(name)
        entries.append(
            {"name": info["name"], "desc": info["desc"], "kwargs": info["args"]}
        )
    return entries


def get_role_agent(role: str, *, required_tool: str | None = None) -> Optional[Any]:
    """获取或创建角色 agent（按角色缓存单例）

    构造失败（如缺凭据）返回 None，不抛 —— 与 `agent.get_agent()` 的既有立场一致。
    """
    if required_tool is not None:
        # 限定工具的角色实例不进入常驻缓存。
        return build_role_agent(role, required_tool=required_tool)
    _require_role(role)
    cached = _role_agents.get(role)
    if cached is not None:
        return cached

    with _lock:
        cached = _role_agents.get(role)
        if cached is not None:
            return cached
        try:
            agent = build_role_agent(role)
        except Exception as e:  # noqa: BLE001 — 初始化失败应可诊断而非崩溃
            logger.warning("[role_agents] 构造角色 agent 失败 (%s): %s", role, e)
            return None
        _role_agents[role] = agent
        logger.info("[role_agents] 角色 agent 就绪: %s（%d 个工具）",
                    role, len(role_tool_names(role)))
        return agent


def get_all_role_agents() -> dict[str, Any]:
    """获取全部角色实例（构造失败的跳过）"""
    result: dict[str, Any] = {}
    for role in ROLE_SKILLS:
        agent = get_role_agent(role)
        if agent is not None:
            result[role] = agent
    return result


def invalidate_roles_for_tools(tool_names: set[str]) -> None:
    """让后续请求重新装载角色新获得的工具，保留在用实例。"""
    with _lock:
        for role in tuple(_role_agents):
            if any(model_can_call(name, role=role)
                   for name in tool_names.intersection(role_tool_names(role))):
                _role_agents.pop(role)


def reset_role_agents() -> None:
    """清空缓存（测试用）"""
    with _lock:
        _role_agents.clear()
