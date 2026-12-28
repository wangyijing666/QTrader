"""
QTrader Action 工具集

通过 ActionManager 统一管理所有 AI 工具（本地 Python 函数）。

用法：
    from client.tools import manager

    # 读取工具信息
    info = manager.get_info("fin_base_stock_indicator_query")

    # 调用工具
    result = manager.call("fin_base_stock_indicator_query", requests=[{"symbols": ["600519.SH"], "metrics": ["last_price"]}])

**角色工具池不在这里**：每个角色的工具列表由
`client/prompts/skills/<role>/SKILL.md` 的 `tools` 字段声明，
运行时经 `client.app.role_agents.role_tool_names()` 读取并裁剪。
（本文件曾有四份 `CHARLES_TOOLS` 等常量，无任何调用方，2026-10-21 删除。）
"""
from client.tools.action_manager import ActionManager

_HOST_ONLY_TOOLS = frozenset({
    "web_search", "save_memory", "write_stock_file", "get_today_orders", "get_today_deals", "get_intraday_data",
    "search_deepseek_news", "query_company_event_progress", "query_etf_holdings_comparison",
    "query_stock_unlock_reduction", "query_company_ir_activity",
})
_ROLE_MCP_TOOLS = frozenset({
    "mcp_stockdata_stock_zt_pool", "mcp_stockdata_stock_fund_flow",
    "mcp_stockdata_stock_lhb_ggtj_sina", "mcp_stockdata_stock_north_flow",
})


def model_can_call(name: str, *, role: str = "") -> bool:
    """宿主专用能力不交给模型；远端工具只开放明确审定的角色能力。"""
    if name.startswith("mcp_"):
        return role == "charles-data" and name in _ROLE_MCP_TOOLS
    return name not in _HOST_ONLY_TOOLS


# ── 全局 ActionManager 实例 ──
manager = ActionManager()

from client.services.calculator import calculate_expression
from client.tools.trading_day import SCHEMA as TRADING_DAY_SCHEMA, query_trading_day

manager.register(calculate_expression, category="utilities", desc=calculate_expression.__doc__,
                 args_schema={"type": "object", "additionalProperties": False, "required": ["expression"],
                              "properties": {
                                  "expression": {"type": "string", "description": "使用 + - * / ** 和括号，可用 abs、min、max、sqrt、round。百分比输出显式乘 100。"},
                                  "variables": {"type": "object", "additionalProperties": {"type": "string"},
                                                "description": "将给定的数值按十进制字符串传入，例如 loss 为 0.20。"},
                                  "unit": {"type": "string", "description": "结果单位，例如元、倍、%。"},
                                  "precision": {"type": "integer", "minimum": 1, "maximum": 100, "description": "十进制有效数字，默认 48。"}}})

# ── 逐模块注册工具 ──
manager.register(query_trading_day, category="utilities", desc=query_trading_day.__doc__, args_schema=TRADING_DAY_SCHEMA)

from client.tools import search_tool
search_tool.register(manager)

from client.tools import stock_file_tools
stock_file_tools.register(manager)

from client.tools import trade_tools
trade_tools.register(manager)

from client.tools import strategy_tools
strategy_tools.register(manager)

from client.tools import market_tools
market_tools.register(manager)

# spec 62：简报 / 体检类工具（纯读）
from client.tools import diagnostic_tools
diagnostic_tools.register(manager)

# spec 89：研报知识库检索（RAG 混合检索 + 引用溯源）
from client.tools import knowledge_tools
knowledge_tools.register(manager)

# spec 43：Agent 记忆（用户自己的历史结论 / 规则 / 教训）
from client.tools import memory_tools
memory_tools.register(manager)


def register_mcp_tools() -> int:
    """MCP 工具条件注册（spec 88 §2.5）

    `mcp.enabled=false`（默认）→ 直接返回 `0`，工具面与改造前完全一致。
    开启时注册发现的 MCP 工具、注入标签/超时。**幂等**：重复调用不新增、不抛。
    """
    from client.services.mcp_client import mcp_enabled

    if not mcp_enabled():
        return 0

    from client.tools import mcp_tools

    count = mcp_tools.register(manager)
    if count > 0:
        mcp_tools.sync_labels()
    return count


# ── 内置工具启动摘要，外部工具由服务后台发现 ──
print(f"[tools] 已注册 {manager.count()} 个 Action")
