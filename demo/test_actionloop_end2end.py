"""
端到端测试：Agently ActionLoop + get_strategy_list
"""
import os, sys, json
os.environ["LLM_API_KEY"] = "PROXY_MANAGED"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agently
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent
with open(ROOT / "client" / "settings.yaml", encoding="utf-8") as f:
    cfg = yaml.safe_load(f) or {}
mc = cfg.get("model", {})

agent = agently.Agent()
agent.settings.set("plugins.ModelRequester.OpenAICompatible.base_url", mc["base_url"])
agent.settings.set("plugins.ModelRequester.OpenAICompatible.api_key", os.getenv("LLM_API_KEY") or mc.get("api_key", ""))
agent.settings.set("plugins.ModelRequester.OpenAICompatible.model", mc["model_name"])
agent.settings.set("plugins.ModelRequester.OpenAICompatible.client_options", {"http2": False, "trust_env": False, "verify": False})
agent.settings.set("plugins.ModelRequester.OpenAICompatible.stream", True)
agent.activate_model(mc.get("provider", "openai"))

# 正常导入工具模块（触发其注册到 ALL_ACTIONS）
import client.tools as _tools

# 注册所有 18 个工具（打 **kwargs 补丁）
for act in _tools.ALL_ACTIONS:
    agent.register_action(**act)
print(f"已注册 {len(_tools.ALL_ACTIONS)} 个 Action")

# 注入系统提示词
with open(ROOT / "client" / "prompts" / "system_prompt.yaml", encoding="utf-8") as f:
    sp = yaml.safe_load(f) or {}
parts = [sp["role"]]
if sp.get("workflow"): parts.append(f"\n## 工作方式\n{sp['workflow']}")
if sp.get("rules"): parts.append(f"\n## 规则\n{sp['rules']}")
agent.set_agent_prompt("system", "\n".join(parts))

# 注入 Skills
skills_dir = ROOT / "client" / "prompts" / "skills"
if skills_dir.is_dir():
    for entry in sorted(skills_dir.iterdir()):
        skill_file = entry / "SKILL.md"
        if skill_file.is_file():
            agent.use_skills([skill_file.read_text("utf-8")])

# 开启 ActionLoop
agent.set_action_loop(enabled=True, max_rounds=10, timeout=30)

print("=== ActionLoop + get_strategy_list 端到端测试 ===")
req = agent.request
req.input("查一下有哪些可用策略")

t0 = __import__("time").time()
for event_type, data in req.get_generator(type="specific"):
    if event_type == "delta":
        print(data, end="", flush=True)
    elif event_type == "done":
        print("\n[done]")
    elif event_type == "tool_calls":
        print(f"\n[tool_calls] {json.dumps(data, ensure_ascii=False)[:200]}")
    elif event_type == "status":
        s = data.get("status","") if isinstance(data, dict) else ""
        if s not in ("requesting",):
            print(f"\n[status] {s}")
    elif event_type == "reasoning_delta":
        pass

t1 = __import__("time").time()
print(f"耗时: {t1-t0:.1f}s")
print("=== 完成 ===")
