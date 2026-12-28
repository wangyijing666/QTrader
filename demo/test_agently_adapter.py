"""测试适配 Agently ActionFlow：query_strategy"""
import os, sys, json
from typing import Any
os.environ["LLM_API_KEY"] = "PROXY_MANAGED"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agently

# ── 创建 Agent ──
agent = agently.Agent()
agent.settings.set("plugins.ModelRequester.OpenAICompatible.base_url", "http://127.0.0.1:15721")
agent.settings.set("plugins.ModelRequester.OpenAICompatible.api_key", "PROXY_MANAGED")
agent.settings.set("plugins.ModelRequester.OpenAICompatible.model", "deepseek-v4-flash")
agent.settings.set("plugins.ModelRequester.OpenAICompatible.client_options", {"http2": False, "trust_env": False, "verify": False})
agent.settings.set("plugins.ModelRequester.OpenAICompatible.stream", True)
agent.activate_model("openai")

# ── 导入原函数 ──
from client.tools import manager
from client.tools.strategy_tools import query_strategy

# ── 适配器：**kwargs 接住 Agently 传的参数 ──
def query_strategy_adapter(**kwargs: Any) -> dict[str, Any]:
    """查询注册的策略目录或详情。"""
    return query_strategy(**kwargs)

# ── 注册适配后的工具 ──
agent.register_action(
    name="query_strategy",
    desc=manager.get_info("query_strategy")["desc"],
    kwargs=manager.get_info("query_strategy")["args"],
    func=query_strategy_adapter,
)

# ── 开启 ActionLoop ──
agent.set_action_loop(enabled=True, max_rounds=5, timeout=30)
agent.set_agent_prompt("system",
    "你是一个量化交易助手。可以使用 query_strategy 工具查询策略列表。\n"
    "请先用工具获取策略信息，再根据结果回答。"
)

print("=== 测试 query_strategy (适配版) ===")
req = agent.request
req.input("有哪些可用的策略？请调用 query_strategy 查询。")

t0 = __import__('time').time()
for event_type, data in req.get_generator(type="specific"):
    if event_type == "delta":
        print(data, end="", flush=True)
    elif event_type == "done":
        print("\n[done]")
    elif event_type == "tool_calls":
        print(f"\n[tool_calls] {json.dumps(data, ensure_ascii=False)[:300]}")
    elif event_type == "error":
        print(f"\n[error] {data}")
    elif event_type == "status":
        s = data.get("status","") if isinstance(data, dict) else ""
        if s not in ("requesting",):
            print(f"\n[status] {s}")
    elif event_type == "reasoning_delta":
        pass  # 忽略思考过程

t1 = __import__('time').time()
print(f"\n耗时: {t1-t0:.1f}s")
