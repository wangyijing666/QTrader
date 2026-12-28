# AI 工具集 ActionManager 迁移 SPEC

- **状态**：implemented
- **领域**：ai-agent / tools / architecture
- **更新于**：2026-08-28
- **负责人**：Claude Code
- **前置依赖**：10-AI工具集SPEC（已实现，38 个本地工具）

---

## 1. 背景 / 问题

### 1.1 ActionManager 的定位

ActionManager 是**Agent 行动能力的统一管理层**。完整的 ActionManager 可以管理三类能力来源：

```
┌─────────────────────────────────────────────────────────────┐
│                     ActionManager                           │
│                                                              │
│  ┌──────────────┐  ┌──────────────┐  ┌───────────────────┐ │
│  │ Local Tools   │  │  MCP Tools   │  │   Sandbox         │ │
│  │ 本地 Python    │  │ 远程协议工具   │  │ 沙盒执行环境       │ │
│  │ 函数           │  │              │  │                   │ │
│  └──────────────┘  └──────────────┘  └───────────────────┘ │
│                                                              │
│  统一接口：register → get_info(s) → call                     │
└─────────────────────────────────────────────────────────────┘
```

本 SPEC **只聚焦 Local Tools**（当前 38 个本地工具的双轨迁移）。MCP 和 Sandbox 是预留扩展方向，等项目需要时再接入。

### 1.2 当前痛点

**双轨重复维护**：每个工具要写两遍（函数定义 + TOOLS dict），38 个工具 × 2 = 76 处定义

**注册与定义分离**：函数在一个地方，ACTIONS/TOOLS 列表在文件尾部，不贴近函数定义

**调用入口分散**：chat_api.py 手写遍历匹配 name → 执行 func

---

## 2. 设计目标

1. **消除双轨重复**——工具只维护函数定义，元数据从签名/docstring 自动推导
2. **统一注册入口**——`@manager.action()` 装饰器，注册贴近定义
3. **按角色动态装载**——每个 Agent 角色只拿到自己需要的工具子集
4. **统一调用入口**——`manager.call(name, **kwargs)` 替代手写遍历匹配
5. **预留扩展**——设计时考虑未来 MCP/Sandbox 接入（本 SPEC 不实现）

---

## 3. 架构设计

### 3.1 ActionManager 核心类

```
client/tools/
├── action_manager.py      ← ActionManager 核心（新建）
├── __init__.py            ← 全局 manager 实例 + 角色工具池
├── market_tools.py        ← 本地工具（@manager.action 装饰器）
├── trade_tools.py
├── strategy_tools.py
├── stock_file_tools.py
└── search_tool.py
```

### 3.2 Action 数据模型

```python
@dataclass
class Action:
    name: str              # 稳定名称（目录索引键）
    desc: str              # 功能描述（给模型看）
    args_schema: dict      # JSON Schema 参数定义（给模型看）
    func: Callable         # 真实执行函数（不给模型）
```

### 3.3 注册方式

```python
from client.tools.action_manager import ActionManager
manager = ActionManager()

# 装饰器：注册贴近函数定义，消除 TOOLS dict 重复
@manager.action(
    name="get_market_quote",
    desc="获取单只股票的实时行情快照",
)
def get_market_quote(
    code: Annotated[str, "股票代码，如 600519.SH"] = "",
) -> dict:
    """获取单只股票的实时行情快照（最新价/涨跌幅/成交量/五档盘口等）"""
    ...
```

自动推导：未提供 `desc` 时从 docstring 取；未提供 `args_schema` 时从 `Annotated` 签名推导。

### 3.4 统一调用入口

```python
# 替代 chat_api.py 中的手写遍历匹配
result = manager.call("get_market_quote", code="600519.SH")
```

### 3.5 Agent 工具池（按角色动态装载）

```python
# tools/__init__.py

# 每个角色只存 name 列表
CHARLES_TOOLS = [
    # 数据官：行情、K线、新闻、宏观、日历 + 搜索
    "get_market_quote", "get_kline_data", "get_5day_intraday",
    "get_market_overview", "get_market_sentiment", "get_market_env",
    "get_limit_up_down", "get_stock_news",
    "get_sector_list", "get_sector_performance", "get_sector_rankings",
    "get_sector_members", "get_sector_sentiment",
    "get_macro_indicators", "get_financial_data", "get_report_data",
    "get_calendar_events", "get_catalyst_events",
    "scan_market_patterns", "scan_pattern_stocks",
    "web_search",
]

ZOE_TOOLS = [
    # 策略师：策略查询、扫描、回测、评审
    "get_strategy_list", "get_strategy_detail",
    "scan_strategy", "backtest_strategy", "optimize_strategy",
    "review_signal", "backtest_review",
    "get_kline_data", "get_market_quote",  # 技术分析需要
]

ETHAN_TOOLS = [
    # 交易策略师：下单、持仓、交易计划
    "get_account_asset", "get_positions", "get_portfolio_summary",
    "place_order", "cancel_order",
    "generate_trade_plan", "write_trade_plan",
    "list_stock_files", "read_stock_file", "write_stock_file",
]

KRIS_TOOLS = [
    # 风控官：只读账户/持仓
    "get_account_asset", "get_positions", "get_portfolio_summary",
]

# 未来接入 MCP 后，按需加入
# CHARLES_TOOLS.append("query_database")  # MySQL MCP
# ETHAN_TOOLS.append("python_eval")       # Python 沙盒（仓位计算）
```

### 3.6 对外接口

```python
class ActionManager:
    # ── 注册 ──
    def action(self, *, name=None, desc=None) -> decorator
    def register(self, func, *, name=None, desc=None) -> Action

    # ── 信息读取 ──
    def get_info(self, name: str) -> dict          # {name, desc, args}
    def get_infos(self, names: list[str]) -> list[dict]
    def get_all_infos(self) -> list[dict]

    # ── 调用 ──
    def call(self, name: str, **kwargs) -> Any

    # ── 辅助 ──
    def has(self, name: str) -> bool
    def names(self) -> list[str]
    def count(self) -> int
```

### 3.7 预留扩展点

ActionManager 设计时预留 MCP 和 Sandbox 的扩展能力（本 SPEC 不实现）：

```python
# 未来接入 MCP 时，可扩展：
# def register_mcp(self, *, name, url, headers=None) -> list[Action]
# def register_mcp_tool(self, *, name, desc, server_url, tool_name, args_schema) -> Action

# 未来接入 Sandbox 时，可扩展：
# def register_sandbox(self, *, name, desc, sandbox_type, permissions) -> Action
```

当前 `call()` 只处理 `source == "local"` 的情况，未来按 `action.source` 路由到不同执行器。

---

## 4. 迁移路径（3 步）

### Step 1：创建 ActionManager + 迁移 5 个工具模块

**改什么**：
- 新建 `client/tools/action_manager.py`（ActionManager + Action + Schema 推导）
- 重构 `client/tools/__init__.py`：创建全局 `manager` 实例 + 角色工具池
- 逐模块迁移 5 个工具文件：`@manager.action()` 装饰器替代 ACTIONS/TOOLS 双轨
  - search_tool.py（1 个工具，最小，先试水）
  - stock_file_tools.py（3 个）
  - trade_tools.py（7 个）
  - strategy_tools.py（7 个）
  - market_tools.py（20 个，最后）

**不改什么**：
- chat_api.py、agent.py 暂不改（通过兼容层过渡）
- 工具函数内部实现不变

**验证**：`manager.count() == 38`，`manager.get_info("get_market_quote")` 返回正确信息

### Step 2：改造消费方（agent.py + chat_api.py）

**agent.py**：
```python
# 改前
from client.tools import register_to_agent
action_count = register_to_agent(agent)

# 改后
from client.tools import manager
for fn in manager.get_action_funcs():
    agent.action_func(fn)
```

**chat_api.py**：
```python
# 改前
import client.tools as _tools
tools_defs = [
    {"type": "function", "function": {"name": act["name"], "description": act["desc"], "parameters": act["kwargs"]}}
    for act in _tools.ALL_ACTIONS
]
for act in _tools.ALL_ACTIONS:
    if act["name"] == tool_name:
        fut = executor.submit(act["func"], **tool_args)

# 改后
from client.tools import manager
tools_defs = [
    {"type": "function", "function": {"name": info["name"], "description": info["desc"], "parameters": info["args"]}}
    for info in manager.get_all_infos()
]
fut = executor.submit(manager.call, tool_name, **tool_args)
```

**验证**：启动 Flask → 发送对话 → 工具正常调用

### Step 3：清理旧代码

- 删除每个工具模块的 `ACTIONS` 列表和 `TOOLS` 列表
- 删除 `tools/__init__.py` 的 `ALL_ACTIONS` / `ALL_FUNCS` / `_collect_tools()` / `_collect_actions()` / `register_to_agent()`
- 删除工具模块 docstring 中"双轨模式"注释
- 更新 10-AI工具集SPEC 状态

**验证**：`pytest tests/` 全部通过

---

## 5. 改动范围

### 5.1 新建文件

| 文件 | 内容 |
|------|------|
| `client/tools/action_manager.py` | ActionManager 核心类 + Action 数据类 + Schema 推导 |

### 5.2 修改文件

| 文件 | 改动 |
|------|------|
| `client/tools/__init__.py` | 创建 `manager` 实例 + 角色工具池 + 删除旧聚合逻辑 |
| `client/tools/market_tools.py` | `@manager.action()` 装饰器 + 删除 ACTIONS/TOOLS |
| `client/tools/trade_tools.py` | 同上 |
| `client/tools/strategy_tools.py` | 同上 |
| `client/tools/stock_file_tools.py` | 同上 |
| `client/tools/search_tool.py` | 同上 |
| `client/app/agent.py` | 简化注册逻辑 |
| `client/app/chat_api.py` | 工具定义构造 + 工具执行改用 manager |

### 5.3 不改的文件

| 文件 | 原因 |
|------|------|
| `client/prompts/skills/*/SKILL.md` | 角色描述不变 |
| `client/prompts/system_prompt.yaml` | 系统提示词不变 |
| `client/services/*` | 服务层不变 |
| `tests/*` | 通过兼容层继续通过 |

---

## 6. 分步验证

| Step | 验证方式 | 通过标准 |
|------|----------|----------|
| 1 | `manager.count()` + `manager.get_info(name)` | 38 个工具全部注册，信息正确 |
| 2 | 启动 Flask → 对话 → 工具调用日志 | 工具正常执行，无回归 |
| 3 | `pytest tests/` | 全部通过 |

---

## 7. 风险与降级

| 风险 | 应对 |
|------|------|
| Schema 自动推导与手写不一致 | Step 1 逐模块对比推导结果与原 TOOLS dict |
| chat_api 手动循环对工具格式有隐式依赖 | Step 2 只改调用入口，不改消息格式 |
| 轨道 B ActionRuntime 对注册方式有要求 | 已实测 `agent.action_func(fn)` 兼容，Step 2 验证 |
| market_tools 20个工具改动量大 | 最后迁移，前4个模块验证模式后再动 |

---

## 8. 验收标准

- [x] `client/tools/action_manager.py` 实现 ActionManager（`@action` 注册 + 统一 `get_info`/`call` 接口）
- [x] 各工具模块迁移到 `@action` 装饰器，消除 `TOOLS` dict 双轨
- [x] 消费方改造完成：`agent.py` 按角色装载工具池、`chat_api.py` 走统一调用入口
- [x] 旧双轨注册代码清理（不再有手写遍历匹配）
- [x] 配套测试 `tests/test_action_registration.py` 全绿
- [x] 预留扩展点（MCP / Sandbox 注册）—— **MCP 已实现**（落地于 `implemented (已实现)/88-MCP联网搜索接入SPEC.md`，2026-10-17 真机验证；Sandbox 仍为预留）

## 9. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-10-16 | §8 补指针：§3.7 的 MCP 预留扩展点由 `planned (待实现)/88-MCP联网搜索接入SPEC.md` 承接（Sandbox 仍预留）；不修改本 spec 的既有契约 |
| 2026-09-24 | 补「验收标准」章节（原稿为设计文档形态，缺此节）；文档整合轮次 |
| 2026-08-28 | 创建本 spec，聚焦 Local Tools 的 ActionManager 迁移（MCP/Sandbox 为预留扩展点） |
