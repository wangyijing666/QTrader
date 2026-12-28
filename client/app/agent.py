"""
Agently Agent 构造器

管理 Agently Agent 的完整生命周期:
  - 模型配置（从 settings.yaml 加载）
  - Skills 注入（4 个 AI 角色 SKILL.md）
  - Action 注册（38 个工具，通过 ActionManager 统一管理）
  - Action Loop 配置（关闭自动循环，由 chat_api 手动管理）
  - 运行时环境注入（持仓/资产/风控上下文）
"""
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

from client.tools import manager, model_can_call

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
SETTINGS_PATH = ROOT / "client" / "settings.yaml"
SKILLS_DIR = ROOT / "client" / "prompts" / "skills"


def _patch_openai_compatible_tools() -> None:
    """在 Agently 合并原生工具前按名称归一，项目工具使用 ActionManager 的 Schema。"""
    from agently.builtins.plugins.ModelRequester.OpenAICompatible.modules.request_builder import (
        OpenAICompatibleRequestBuilderMixin,
    )

    convert = OpenAICompatibleRequestBuilderMixin._prompt_tool_functions
    if getattr(convert, "_qtrader_tool_schema", False):
        return
    build_functions = getattr(convert, "__func__")

    def normalize(cls: type[Any], prompt_tools: Any) -> list[dict[str, Any]]:
        # 4.1.4.11 自行将 prompt tools 写入 request_options。角色注册和提示词声明
        # 可能产生同名定义，应在合并每次请求显式提供的工具之前去重。
        definitions: dict[str, dict[str, Any]] = {}
        for function in build_functions(cls, prompt_tools):
            definitions.setdefault(function["name"], function)
        if isinstance(prompt_tools, list):
            for tool in _prompt_tools_to_openai(prompt_tools):
                function = tool["function"]
                if function["name"] in definitions:
                    definitions[function["name"]] = function
        return list(definitions.values())

    setattr(normalize, "_qtrader_tool_schema", True)
    setattr(OpenAICompatibleRequestBuilderMixin, "_prompt_tool_functions", classmethod(normalize))

_agent = None
_lock = threading.Lock()


# ── Action artifact 阈值补丁（2026-10-18）────────────────────────────
# Agently 把**超过 6000 字节**的工具结果转存为 artifact，模型只看得到 2400 字节预览；
# 而它的召回上限只有 8000 字节，比结果本身还小 —— 于是模型**永远读不全**，只能回答
# "数据被截断"。实测 `search_research_kb` 返回 10,822 字节（5 条片段，每条 text 约
# 1.8KB），必然越界；而该工具的全部价值就是"把依据原文交给模型"，被转存后等于没给。
#
# 五个阈值必须**一起**放大：只看 RECORD 不够 —— `_ACTION_CARRIER_MAX_BYTES`（16000）
# 也在同一条判断链上（`ActionArtifactManager` L1495），漏掉它 artifact 照样触发
# （2026-10-18 实测：只改前三个时 artifact 召回依旧出现）。
ARTIFACT_LIMITS = {
    "_MODEL_VISIBLE_RECORD_MAX_BYTES": 32000,       # 默认 6000：超它即转 artifact
    "_MODEL_VISIBLE_RESULT_PREVIEW_MAX_BYTES": 16000,  # 默认 2400：转存后的预览大小
    "_MODEL_VISIBLE_INSTRUCTION_MAX_BYTES": 4000,   # 默认 1200：随预览一起给模型的提示
    "_MODEL_VISIBLE_RECALL_VALUE_MAX_BYTES": 32000,  # 默认 8000：召回上限
    "_ACTION_CARRIER_MAX_BYTES": 32000,             # 默认 16000：同一条判断链上的另一道闸
}

#: `_compact_value` 字符串截断的字符下限。框架在 `_build_execution_digest` 里
#: 以 8000 字符调用。这里取较大值，避免较长研报过早丢失正文。
COMPACT_TEXT_MIN_LIMIT = 32000


def _action_artifact_cls():
    """独立成函数便于测试注入（框架换版后模块路径可能变）"""
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager

    return ActionArtifactManager


#: 间接层：测试可 monkeypatch 成返回 None 来模拟"模块不存在"
_ACTION_ARTIFACT_IMPORT = _action_artifact_cls


def _patch_action_artifact_limits() -> None:
    """放大 Agently 的 artifact 阈值 + 放开 `_compact_value` 的嵌套深度

    与 `_patch_openai_compatible_tools` 同样的立场：**失败只提示，不中断**
    —— 补丁失效最多回到"大结果读不全"，绝不能因此让 Agent 起不来。
    用 logger（不是 print）：Flask 以 `-WindowStyle Hidden` 启动时 stdout 是丢掉的，
    打日志才有可能确认补丁到底有没有生效。
    """
    try:
        cls = _ACTION_ARTIFACT_IMPORT()
        if cls is None:
            raise RuntimeError("artifact 模块不可用")
        applied = {}
        for name, value in ARTIFACT_LIMITS.items():
            if hasattr(cls, name):
                setattr(cls, name, value)
                applied[name] = value
        missing = sorted(set(ARTIFACT_LIMITS) - set(applied))
        logger.info("[agent] Action artifact 阈值已放大 %s（生效 %d 项）",
                    ARTIFACT_LIMITS, len(applied))
        if missing:
            # 框架换版后常量改名 —— 说明给足，别让它静默失效
            logger.warning("[agent] 下列 artifact 阈值常量不存在，补丁未覆盖: %s", missing)

        _patch_compact_depth(cls)
        _patch_research_query_classification(cls)
        _patch_freshness_digest(cls)
    except Exception as e:  # noqa: BLE001 — 补丁失败不影响对话
        logger.warning("[agent] Action artifact 阈值补丁跳过（不影响对话）: %s", e)


def _patch_compact_depth(cls) -> None:
    """放开 `_compact_value` 的 depth 限制（**这一步才是关键**）

    Agently 的 `_compact_value` 在 `depth >= 2` 时**直接丢弃整个 dict**，只留一行
    `"[dict keys=[...]]"`。而我们的工具返回几乎都是 `{"data": [{...}]}` 或
    `{"ok":…, "items": [{…}]}` 这种**两层**结构 —— 最内层恰好落在 depth=2，于是
    模型一个字段都读不到，只能回答"内容被截断"（实测模型原话：
    `get_report_data returned success with 7947 bytes, but preview omitted`）。

    **所以只放大字节阈值是没用的**（2026-10-18 实测：阈值改到 32000 后模型照样读不到）
    —— 卡住它的是深度，不是大小。

    做法上不复制框架代码，而是把入口的 `depth` 平移成负数：递归里 `depth=depth+1`
    依然成立，只是要递归上百层才会再碰到那个阈值。
    """
    if getattr(cls, "_qtrader_compact_depth_patched", False):
        return
    original = cls._compact_value.__func__          # classmethod 取底层函数

    @classmethod                       # type: ignore[misc]
    def _deep_compact(inner_cls, value, *, limit=4000, depth=0):
        # ① depth 平移：递归里 `depth=depth+1` 照常，要上百层才会再碰到丢弃阈值。
        # ② limit 抬底：`_build_execution_digest` 是**硬编码** `limit=8000` 调的
        #    （第 796 行），RAG 的 15KB 结果会被截到 8KB 并标 `truncated: true` ——
        #    模型把这读作 "preview omitted"。这里取 max，别让调用方的小 limit 说了算。
        return original(inner_cls, value, limit=max(limit, COMPACT_TEXT_MIN_LIMIT),
                        depth=depth - 100)

    cls._compact_value = _deep_compact
    cls._qtrader_compact_depth_patched = True
    logger.info("[agent] ActionCompact 已放开 depth 限制（depth>=2 原来会丢弃整层 dict）"
                "并把文本截断下限抬到 %d 字符（框架硬编码的 8000 是 RAG 结果的瓶颈）",
                COMPACT_TEXT_MIN_LIMIT)


def _patch_research_query_classification(cls: type) -> None:
    """研报工具的 query 是检索文本，不是需要隔离的可执行指令。"""
    if getattr(cls, "_qtrader_research_query_patched", False):
        return
    original = cls._is_instruction_heavy_record

    @classmethod
    def _is_instruction_heavy_record(inner_cls: type, record: dict[str, object]) -> bool:
        if record.get("action_id") == "search_research_kb":
            return False
        return original(record)

    cls._is_instruction_heavy_record = _is_instruction_heavy_record
    cls._qtrader_research_query_patched = True


def _patch_freshness_digest(cls: type[Any]) -> None:
    """大查询转存附件后，模型仍需直接读到时效结论以决定能否引用或重查。"""
    if getattr(cls, "_qtrader_freshness_digest", False):
        return
    original = cls._build_execution_digest

    def build_digest(artifacts: Any, record: dict[str, Any], *, artifact_refs: list[dict[str, Any]],
                     redaction_report: list[str]) -> dict[str, Any]:
        digest = original(artifacts, record, artifact_refs=artifact_refs, redaction_report=redaction_report)
        data = record.get("data", record.get("result"))
        state = data.get("freshness") if isinstance(data, dict) else None
        if not isinstance(state, dict) or not state.get("checked_at") or not manager.has(record.get("action_id", "")):
            return digest
        fields = ("status", "as_of", "checked_at", "expires_at", "recheck_at", "rule", "next_action", "price_note", "counts")
        summary = {key: state[key] for key in fields if key in state}
        if "components" in state:
            summary["components"] = {key: {"status": item["status"], "as_of": item.get("as_of")}
                                     for key, item in state["components"].items()}
        digest["freshness"] = summary
        return digest

    cls._build_execution_digest = build_digest
    cls._qtrader_freshness_digest = True


def _prompt_tools_to_openai(prompt_tools: list) -> list[dict]:
    """把 Agently prompt tools 转成 OpenAI function calling 定义。

    schema 不用 Agently 自解析的 kwargs（Annotated 解析坏形状：字符串列表
    无 type 字段，2026-10-09 实测网关 400），改从 ActionManager 按名取
    `_infer_schema_from_signature` 推导的标准 JSON Schema；
    ActionManager 未收录的名字（幽灵条目）直接跳过。
    """
    from client.tools import manager as _mgr

    # 按 name 去重（2026-10-10 实测 HTTP 进程内 prompt.tools 会出现 39x2 的双份
    # ——— ActionManager 注册自动注入 + set_agent_prompt('tools') 手动注入
    # 在特定线程时序下叠加；网关要求 Tool names must be unique）
    openai_tools: list[dict] = []
    seen_names: set[str] = set()
    for tool in prompt_tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name", "")
        if not name or name in seen_names or not _mgr.has(name):
            continue
        seen_names.add(name)
        info = _mgr.get_info(name)
        openai_tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": tool.get("desc", "") or info["desc"],
                "parameters": info["args"],
            },
        })
    return openai_tools


def _load_skills() -> list[str]:
    """从 prompts/skills/ 下加载所有 SKILL.md 文件

    返回 Skills 内容列表，每个子目录下的 SKILL.md 为一个 Skill。
    """
    if not SKILLS_DIR.is_dir():
        print("[agent] Skills 目录不存在")
        return []

    skills = []
    for entry in sorted(SKILLS_DIR.iterdir()):
        if not entry.is_dir():
            continue
        skill_path = entry / "SKILL.md"
        if skill_path.is_file():
            try:
                content = skill_path.read_text(encoding="utf-8")
                skills.append(content)
            except Exception as e:
                print(f"[agent] 读取 Skill {entry.name} 失败: {e}")
    return skills


def _build_system_prompt() -> str:
    """构建系统提示词

    从 prompts/system_prompt.yaml 加载角色定义、行为准则和工具使用规范。
    """
    from client.prompts.loader import load_prompt

    role = load_prompt("system_prompt", "role")
    charles_role = load_prompt("system_prompt", "roles.charles")
    zoe_role = load_prompt("system_prompt", "roles.zoe")
    ethan_role = load_prompt("system_prompt", "roles.ethan")
    kris_role = load_prompt("system_prompt", "roles.kris")
    workflow = load_prompt("system_prompt", "workflow")
    rules = load_prompt("system_prompt", "rules")

    parts = [role, "\n## 角色分工"]
    parts.append(f"- {charles_role}" if charles_role else "")
    parts.append(f"- {zoe_role}" if zoe_role else "")
    parts.append(f"- {ethan_role}" if ethan_role else "")
    parts.append(f"- {kris_role}" if kris_role else "")
    if workflow:
        parts.append(f"\n## 工作方式\n{workflow}")
    if rules:
        parts.append(f"\n## 规则\n{rules}")

    return "\n".join(p for p in parts if p)


def _build_context_block() -> str:
    """构建运行时上下文注入块

    包含账户资产、持仓状态、风控参考等实时信息。
    失败时返回空字符串，不影响 Agent 正常启动。
    使用了超时保护，不会因数据源未连接而阻塞。
    """
    collected = []
    done = threading.Event()

    def _collect() -> None:
        try:
            from client.services.data_source import DataSourceManager
            src = DataSourceManager().get_active()

            # 只检查已有连接，不发起新连接（避免数据源阻塞）
            if not src.check_connection():
                done.set()
                return

            from client.tools import manager
            snapshot = manager.call_for_agent("get_portfolio", scope="summary")
            if snapshot.get("error"):
                collected.append(str(snapshot["error"]))
                return
            summary = (snapshot.get("data") or {}).get("summary")
            if summary:
                state = snapshot["freshness"]
                collected.append(f"## 账户状态\n- 账户源时间: {state['components']['summary.asset']['as_of']}")
                collected.append(f"- 最迟重查时间: {state['recheck_at']}")
                collected.append(f"- 总资产: {summary.get('total_asset', 'N/A')}")
                collected.append(f"- 可用现金: {summary.get('cash', 'N/A')}")
                collected.append(f"- 持仓市值: {summary.get('market_value', 'N/A')}")
                collected.append(f"- 仓位比例: {summary.get('position_ratio', 'N/A')}%")
                collected.append(f"- 持仓个数: {summary.get('holding_count', 'N/A')}")
                collected.append(f"- 总盈亏: {summary.get('total_profit', 'N/A')}")
                if summary.get("positions"):
                    collected.append("\n### 持仓明细")
                    for p in summary["positions"]:
                        collected.append(
                            f"- {p.get('stock_name','')}({p.get('stock_code','')}): "
                            f"{p.get('volume',0)}股, 盈亏{p.get('profit_ratio',0)}%"
                        )
        except Exception:
            pass
        finally:
            done.set()

    t = threading.Thread(target=_collect, daemon=True)
    t.start()
    ok = done.wait(timeout=3.0)  # 最多等 3 秒

    if ok and collected:
        return "\n".join(collected)
    return ""


def get_agent() -> Optional[object]:
    """获取或创建 Agently Agent 单例（含 Skills + Action 注册）"""
    global _agent
    if _agent is not None:
        return _agent

    with _lock:
        if _agent is not None:
            return _agent

        if not SETTINGS_PATH.exists():
            print("[agent] settings.yaml 不存在，跳过 Agent 初始化")
            return None

        try:
            import yaml
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                config = yaml.safe_load(f) or {}

            model_cfg = config.get("model", {})
            provider = model_cfg.get("provider", "")
            api_key = os.getenv("LLM_API_KEY") or model_cfg.get("api_key", "")
            base_url = model_cfg.get("base_url", "")
            model_name = model_cfg.get("model_name", "")
            plan_effort = model_cfg.get("task_plan_reasoning_effort", {}).get(model_name)

            if not api_key:
                print("[agent] LLM_API_KEY 未配置，跳过 Agent 初始化")
                return None

            import agently

            from client.infra.agently_evidence import register_capture_requester
            from client.services.llm_client import llm_session_id

            # ── 安装 tools 补丁（在 Agent 创建前，确保 patch 生效）──
            _patch_openai_compatible_tools()
            # ── 放大 artifact 阈值：否则大工具结果被转存，模型只能读到 2400 字节预览 ──
            _patch_action_artifact_limits()

            # ── 创建 Agent ──
            agent = agently.Agent()
            register_capture_requester(agent)
            agent.settings.set("debug", True)
            if plan_effort is not None:
                if plan_effort not in ("low", "high", "max", "none"):
                    raise ValueError("任务规划推理档位必须是 low、high、max 或 none")
                agent.settings.set("qtrader.task_plan_reasoning_effort", plan_effort)

            # ── 配置模型（直接设置插件级路径）──
            agent.settings.set("plugins.ModelRequester.OpenAICompatible.base_url", base_url)
            agent.settings.set("plugins.ModelRequester.OpenAICompatible.api_key", api_key)
            agent.settings.set("plugins.ModelRequester.OpenAICompatible.model", model_name)
            agent.settings.set("plugins.ModelRequester.OpenAICompatible.client_options", {
                "http2": False,
                "trust_env": False,
                # opencode Go 网关要求 x-opencode-session（缺 → 400 MissingSessionID）
                "headers": {"x-opencode-session": llm_session_id()},
            })
            # 保持流式开启（chat_api 用 get_generator 消费）
            agent.settings.set("plugins.ModelRequester.OpenAICompatible.stream", True)
            # 让网关在流式响应的最后一个 chunk 返回 usage：否则汇总等流式调用
            # 拿不到 token，成本看板只能估算（spec 92 采集层）。
            # 必须在 agent 创建时设置——requester 会缓存创建时的 plugin_settings。
            agent.settings.set(
                "plugins.ModelRequester.OpenAICompatible.request_options",
                {"stream_options": {"include_usage": True}},
            )

            # ── 激活模型提供方 ──
            agent.activate_model(provider)

            # ── 加载 Skills ──
            skills = _load_skills()
            skill_count = len(skills)
            if skills:
                try:
                    agent.use_skills(skills)
                    print(f"[agent] 已注入 {skill_count} 个 Skill")
                except AttributeError:
                    # 尝试备用 API
                    try:
                        agent.require_skills(skills)
                        print(f"[agent] 已注入 {skill_count} 个 Skill (require_skills)")
                    except Exception as e2:
                        print(f"[agent] Skills 注入失败: {e2}")
                except Exception as e:
                    print(f"[agent] Skills 注入失败 (不影响启动): {e}")

            # ── 设置系统提示词 ──
            system_prompt = _build_system_prompt()
            try:
                agent.set_agent_prompt("system", system_prompt)
            except Exception as e:
                print(f"[agent] 设置系统提示词失败: {e}")

            # ── 注册 Action（通过 ActionManager 统一管理）──
            action_count = 0
            for fn in manager.get_action_funcs():
                if not model_can_call(fn.__name__):
                    continue
                try:
                    agent.action_func(manager.get_turn_action_func(fn.__name__))
                    action_count += 1
                except Exception as e:
                    print(f"[agent] 注册 Action '{fn.__name__}' 失败: {e}")
            print(f"[agent] 已注册 {action_count} 个 Action")

            # ── 将 Action 注入到 Prompt 的 tools 列表中 ──
            # 这样 LLM 就能通过 function calling 协议使用工具
            try:
                action_info = agent.action.get_action_info()
                agently_tools = []
                for action_id, info in action_info.items():
                    name = info.get('name', action_id)
                    desc = info.get('desc', '')
                    kwargs_schema = info.get('kwargs', {})
                    agently_tools.append({
                        'name': name,
                        'desc': desc,
                        'kwargs': kwargs_schema
                    })
                if agently_tools:
                    agent.set_agent_prompt('tools', agently_tools)
                    print(f"[agent] 已将 {len(agently_tools)} 个 Action 注入到 Prompt 的 tools 列表")
            except Exception as e:
                print(f"[agent] 注入 tools 到 Prompt 失败: {e}")

            # ── Action Loop 配置 ──
            # 2026-10-10 全面切换框架自动编排：规划协议锁定 native_tool_calls
            # （structured_plan 要模型输出 JSON 决策，deepseek-v4.1-flash 合规
            # 率低，实测出现乱补调用与"无法调用工具"伪拒绝）；action loop 在
            # chat_api 轨道 B 执行时临时开启，agent 级默认仍保持 False。
            try:
                agent.settings.set("action.protocol", "native_tool_calls")
            except Exception as e:
                print(f"[agent] 设置 action.protocol 失败: {e}")
            try:
                agent.set_action_loop(enabled=False)
            except Exception:
                pass

            _agent = agent
            print(f"[agent] Agently 初始化成功 (provider={provider}, model={model_name})")
            return agent

        except Exception as e:
            print(f"[agent] 初始化失败: {e}")
            return None


def get_context_for_session() -> str:
    """获取用于注入会话的运行时上下文

    返回 Markdown 格式的上下文文本，包含账户/持仓/风控等实时信息。
    """
    return _build_context_block()


def is_agent_ready() -> bool:
    """检查 Agent 是否已初始化就绪"""
    return get_agent() is not None
