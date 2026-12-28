# 系统总体架构 SPEC

- **状态**：**deprecated**（已被 `01-01-系统架构V2-SPEC.md` 替代，见 `archived/deprecated/`）
- **领域**：system
- **更新于**：2026-07-13
- **废弃原因**：本文档基于早期 Vue 2 + layout.html + SQLite 架构编写，2026-08 起项目已重构为 Vue 3 + Vite + Pinia + Router + MySQL 统一存储，多处引用已过时（layout.html、local_api/*.py 旧路径、SQLite 表设计等）。新契约见 `01-01-系统架构V2-SPEC.md`。

> ⚠️ **本 spec 已废弃**。保留仅供历史参考。所有新增/修改请以 `01-01-系统架构V2-SPEC.md` 为准。

---

## 1. 背景 / 目标

QTrader 是一个 AI 量化交易学习辅助平台，面向散户投资者，提供行情数据、AI 对话、策略编写、回测模拟和实盘交易的一站式本地客户端。本规格说明书记录系统的整体运行架构、核心组件、API 路由、数据存储布局和启动流程。

---

## 2. 运行架构

```
┌─────────────────────────────────────────────────────────────┐
│                    用户浏览器 (Chrome/Edge)                    │
│              http://127.0.0.1:5858                           │
└────────────────────────┬────────────────────────────────────┘
                         │ HTTP / SSE
┌────────────────────────▼────────────────────────────────────┐
│              5858 本地 Flask Web 服务 (client/server.py)       │
│                                                              │
│  ┌──────────────────┐  ┌──────────────────┐                  │
│  │  Vue 前端静态文件   │  │  本地 REST API    │                  │
│  │ (client/web/dist) │  │ /api/local/*     │                  │
│  └──────────────────┘  └────────┬─────────┘                  │
│                                 │                             │
│  ┌──────────────────────────────▼──────────────────────────┐ │
│  │      后台线程 (Daemon)                                    │ │
│  ┌──────────────┐ ┌──────────┐ ┌──────────┐ ┌────────────┐  │ │
│  │  连接心跳     │ │ 市场快照   │ │ QMT同步   │ │ 策略调度器  │  │ │
│  │  heartbeat  │ │ snapshot │ │ qmt_sync│ │ scheduler│  │ │
│  └──────────────┘ └──────────┘ └──────────┘ └────────────┘  │ │
│  └──────────────────────────────────────────────────────────┘ │
└────────────────────────┬────────────────────────────────────┘
                         │ HTTP Proxy
┌────────────────────────▼────────────────────────────────────┐
│            5011 云端 API Server (api.qtrader.local)               │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────────┐   │
│  │ 认证/账户  │ │ 行情数据   │ │ LLM网关    │ │ SKILL/策略仓库 │   │
│  │ auth     │ │ charles  │ │ gateway  │ │ cloud_strategy│   │
│  └──────────┘ └──────────┘ └──────────┘ └──────────────┘   │
└────────────────────────────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│              miniQMT 客户端 (量化交易终端)                      │
│              XtMiniQmt.exe                                   │
└────────────────────────────────────────────────────────────┘
```

### 2.1 核心组件一览

| 核心组件 | 路径 | 职责 |
|------|------|------|
| Flask 服务器 | `client/app/server.py` | HTTP 服务入口，静态文件 + API 路由注册 + 心跳守护 |
| 设置 API | `client/app/settings_api.py` | miniQMT 配置读写（`/api/local/settings/miniqmt`） |
| 本地 API | `client/local_api/*.py` | 交易/行情/计划/设置等 REST API |
| 交易服务 | `client/services/trade_service.py` | 账户资产/持仓查询/组合摘要，动态读取 settings.yaml |
| 行情服务 | `client/services/market_service.py` | 实时行情/K 线/分时/股票名称查询 |
| 行情 API | `client/app/market_api.py` | `/api/local/market/*`（行情/批量/K线/分时/健康检查）路由 |
| 个股详情页 | `client/templates/layout.html` | `#page-stock` 独立 SPA 页面（ECharts K线+均线+分时+成本价），与持仓/行情同级 |
| 实盘交易引擎 | `client/live_trading/*.py` | 策略加载、信号评估、下单执行 |
| AI Agent | `client/app/agent.py` | Agently AI 对话 + Action 工具集 |
| 归档整理 | `client/agent_archivist/*.py` | AI 对话后自动整理知识到项目文件 |
| 计划审核 | `client/agent_review/*.py` | 盘后 AI 复盘交易计划 |
| 外部集成 | `client/integrations/*.py` | 飞书 / 企微 IM 集成 |
| QMT 同步 | `client/local_api/qmt_sync.py` | miniQMT 账户持仓同步 |
| 行情快照 | `client/local_api/market_snapshot.py` | 全市场实时行情快照 |

---

## 3. 契约（对外行为，必须稳定的那部分）

### 3.1 API 路由总览

| 前缀 | 模块 | 说明 |
|------|------|------|
| `/api/local/*` | 本地 API | 设置/偏好/自选股/板块等 |
| `/api/local/live/*` | 实盘 API | 实盘路由/订单/状态 |
| `/api/local/sim/*` | 模拟盘 API | 模拟盘路由/账户/状态 |
| `/api/local/plans/*` | 计划 API | 交易计划 CRUD |
| `/api/local/picks/*` | 选股 API | AI 选股清单 |
| `/api/local/market/*` | 市场 API | 大盘概览/板块/行情/K线/分时 |
| `/api/local/account/*` | 账户 API | 资产查询、持仓列表、组合摘要、连接状态、个股详情页行情 |
| `/api/local/settings/*` | 设置 API | miniQMT 配置读写（运行时生效） |
| `/api/local/portfolio/*` | 组合 API | 账户资产总览（规划中） |
| `/api/trade/*` | 交易代理 | 转发到 5011 或本地行情 |
| `/api/cloud/*` | 云代理 | 转发到 5011 |
| `/api/auth/*` | 认证代理 | 转发到 5011 |
| `/api/llm/*` | LLM 代理 | 转发到 5011 |
| `/api/payment/*` | 支付代理 | 转发到 5011 |
| `/api/agent/*` | Agent API | AI 对话会话管理 |
| `/api/integrations/*` | 集成 API | 飞书/企微配置 |
| `/api/local/projects/*` | 项目 API | 项目文件 CRUD |
| `/api/local/stock-files/*` | 股票文件 API | 个股文件系统 |
| `/api/local/notifications/*` | 通知 API | 铃铛通知中心 |

### 3.2 系统启动流程

```
1. 加载 settings.yaml (miniQMT 路径/账户 ID/服务端口)
2. 创建 Flask app + 注册所有 blueprint
3. 注册内置路由: /api/health, /api/local/account/health, /api/agent/status
4. 启动心跳守护线程 _heartbeat_loop (60 秒轮询 miniQMT 连接，首次立即执行)
5. 初始化 Agently Agent
6. 启动 Flask (默认 5858 端口)
7. 后台线程继续:
   a. heartbeat 心跳 (持续, 每 60 秒)
   b. 后续规划: qmt_sync / market_snapshot / scheduler / archivist
```

### 3.3 数据存储架构

> **存储现状提示（2026-08-05）**：本文档数据存储架构为早期设计（以 local.db + JSON 为主存储）。项目存储已**统一 MySQL QTrader 库**（2026-08-05 完成，见 [06-风控与数据持久化SPEC.md](06-风控与数据持久化SPEC.md) §4.4），本节原设计仅作历史参考。

```
~/.qtrader/
├── auth_token                    # JWT 登录令牌
├── _accounts/
│   └── <account_id>/
│       ├── qmt_status.json       # QMT 账户状态/持仓快照
│       └── account.db            # 成交归档 + 成本覆盖
├── users/
│   └── <user_id>/
│       ├── live/                 # 实盘模式
│       │   ├── data/
│       │   │   ├── state.json    # 运行时状态 (心跳/信号/熔断)
│       │   │   ├── watchlist.json # 自选股列表
│       │   │   ├── routes.json   # 策略路由配置
│       │   │   ├── sector_watchlist.json # 自选板块
│       │   │   ├── preferences.md # 用户交易偏好
│       │   │   └── trade_calendar.json # 交易日历缓存
│       │   ├── local.db          # 原本地库(已迁 MySQL)
│       │   └── agents/deepagents/sessions/ # AI 对话历史
│       ├── sim/                  # 模拟盘模式 (同上结构)
│       └── integrations/         # IM 集成配置
├── projects/
│   ├── stocks/<code>-<name>/     # 个股项目目录
│   ├── sectors/<sanitized>/      # 板块目录
│   └── strategies/               # 策略目录
├── strategies/                   # 策略目录（用户自建策略已移除，2026-08-07 起仅内置）
├── settings.json                 # 全局设置
└── _market/
    └── board_intraday.db         # 板块分时数据
```

---

## 4. 持仓页面与组合数据 SPEC

### 4.1 上下文

持仓页面是 QTrader 的默认首页（SPA 三栏布局中的内容区首页），用于展示账户资产概览和当前持仓明细。数据来源为 miniQMT 实时交易接口，不做本地持久化缓存。

### 4.2 组合数据 API

现有接口（`/api/local/account/*`，Blueprint: `account_bp`，定义于 `client/app/account_api.py`）：

| 方法 | 路径 | 说明 | 实现状态 |
|------|------|------|----------|
| GET | `/api/local/account/asset` | 账户资产（总资产/现金/市值/冻结资金） | **已实现** |
| GET | `/api/local/account/positions` | 持仓列表（含股票名称/市值） | **已实现** |
| GET | `/api/local/account/portfolio/summary` | 组合摘要（统计指标+持仓权重） | **已实现** |

#### 4.2.1 GET /api/local/account/asset

- 返回字段：`account_id, total_asset, cash, market_value, frozen_cash`
- 数据来源：`XtQuantTrader.query_stock_asset()`

#### 4.2.2 GET /api/local/account/positions

- 返回字段（每条持仓）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `stock_code` | str | 股票代码，如 `600519.SH` |
| `stock_name` | str | 股票名称，如 `贵州茅台`（从 xtdata 查询） |
| `volume` | int | 持仓数量 |
| `can_use_volume` | int | 可用数量（可卖出） |
| `avg_price` | float | 持仓均价（成本价） |
| `last_price` | float | 最新价 |
| `market_value` | float | 持仓市值（`volume * last_price`） |
| `profit` | float | 浮动盈亏（`(last_price - avg_price) * volume`） |
| `profit_ratio` | float | 盈亏率（`(last_price / avg_price - 1) * 100`，单位 %） |

- 股票名称从 `xtdata.get_instrument_detail(code)['InstrumentName']` 查询
- 后端在 `TradeService.get_positions()` 中先收集所有 stock_code，再批量调用 `MarketService.get_stock_names()` 一次获取，逐条填充
- MarketService 侧维护进程级 LRU 缓存 `_name_cache: dict[str, str]`，减少重复 I/O

#### 4.2.3 GET /api/local/account/portfolio/summary

组合摘要（新增接口），返回聚合统计和带权重的持仓明细：

```json
{
  "code": 200,
  "data": {
    "total_asset": 123456.78,
    "cash": 23456.78,
    "market_value": 100000.00,
    "total_profit": 5200.00,
    "total_profit_ratio": 5.48,
    "holding_count": 5,
    "profit_count": 3,
    "loss_count": 2,
    "position_ratio": 81.0,
    "positions": [
      {
        "stock_code": "600519.SH",
        "stock_name": "贵州茅台",
        "volume": 100,
        "can_use_volume": 100,
        "avg_price": 1210.50,
        "last_price": 1250.00,
        "market_value": 125000.00,
        "profit": 3950.00,
        "profit_ratio": 3.26,
        "weight_pct": 50.0
      }
    ]
  }
}
```

字段说明：

| 字段 | 类型 | 计算逻辑 |
|------|------|----------|
| `total_asset` | float | 总资产 |
| `cash` | float | 可用现金 |
| `market_value` | float | 持仓市值 |
| `total_profit` | float | 各持仓 `profit` 之和 |
| `total_profit_ratio` | float | `total_profit / (total_asset - market_value + total_profit)` × 100 |
| `holding_count` | int | 持仓只数 |
| `profit_count` | int | 盈利只数（profit >= 0） |
| `loss_count` | int | 亏损只数（profit < 0） |
| `position_ratio` | float | `market_value / total_asset * 100`（仓位比例，单位 %） |
| `positions` | array | 持仓列表，每条增加 `weight_pct` |
| `weight_pct` | float | `market_value / 持仓总市值 * 100`（该股占持仓总市值百分比，单位 %） |

- total_profit_ratio 计算：分母 = 总资产 - 持仓市值 + 各持仓（volume * last_price）≈ 总资产 + 浮动盈亏额
- 实现位置：`TradeService.get_portfolio_summary()`，内部直接调用 `_trader.query_stock_positions()` 避免重复 _connect

### 4.3 前端展示

#### 4.3.1 页面位置

持仓页是 SPA 三栏布局（`layout.html`）中 `#page-holdings` 区块，是默认首页（页面加载时 `.page.active`）。

独立页面 `/holdings`（`holdings.html`）已废弃，访问后 3 秒自动重定向到 `/`。

#### 4.3.2 SPA 页面结构

SPA 包含以下页面（`#page-*`），通过 `.page.active` 统一切换：

| 页面 | ID | 侧边栏菜单 | 说明 |
|------|-----|-----------|------|
| 持仓 | `#page-holdings` | ✅ 持仓（默认首页） | 账户资产、组合摘要、持仓表格 |
| 行情 | `#page-market` | ✅ 行情 | 市场概览 |
| 个股详情 | `#page-stock` | ❌（仅从持仓进入） | 实时行情、走势图、扩展模块 |
| 策略 | `#page-strategy` | ✅ 策略 | 策略管理 |
| 选股 | `#page-picks` | ✅ 选股 | AI 选股清单 |
| 交易计划 | `#page-plans` | ✅ 交易计划 | 交易计划、复盘 |
| 设置 | `#page-settings` | ✅ 设置 | miniQMT 配置 |

独立页面 `/holdings`（`holdings.html`）已废弃，访问后 3 秒自动重定向到 `/`。

#### 4.3.3 持仓页页面结构

自上而下依次展示：

```
page-holdings
├── 工具栏
│   ├── 搜索框（placeholder: "搜索股票代码或名称..."）
│   ├── 搜索按钮
│   └── 刷新按钮（手动触发 loadHoldings）
├── 账户资产卡片
│   └── 三列网格：总资产 / 可用现金 / 持仓市值
├── 组合摘要卡片
│   └── 五列网格：总盈亏 / 持仓个数 / 盈利个股 / 亏损个股 / 仓位比例
├── 持仓分布卡片（空仓隐藏）
│   └── CSS 水平条形图，前 10 大持仓显示，其余归入"其他"
└── 当前持仓卡片
    └── 表格（11 列）
```

#### 4.3.3 持仓表格列定义

| # | 列名 | 内容 | 对齐 | 说明 |
|---|------|------|------|------|
| 1 | 代码 | `stock_code` | 左 | 粗体 |
| 2 | 名称 | `stock_name` | 左 | 无名称显示 `--` |
| 3 | 持仓 | `volume` | 右 | 整数 |
| 4 | 可用 | `can_use_volume` | 右 | 整数 |
| 5 | 均价 | `avg_price` | 右 | 三位小数 |
| 6 | 现价 | `last_price` | 右 | 盈亏色<br>盈利=红、亏损=绿 |
| 7 | 市值 | `market_value` | 右 | 两位小数 |
| 8 | 盈亏 | `profit` | 右 | 盈亏色，正负号 |
| 9 | 盈亏率 | `profit_ratio` | 右 | 盈亏色，正负号 + % |
| 10 | 占比 | `weight_pct` | 右 | 一位小数 + % |
| 11 | 操作 | — | 中 | `[卖出]` 按钮 |

#### 4.3.5 交互行为

| 行为 | 触发 | 说明 |
|------|------|------|
| 自动刷新 | `setInterval(loadHoldings, 15000)` | 每 15 秒全量刷新 |
| 手动刷新 | 点击工具栏刷新按钮 | 立即重新加载 |
| 搜索筛选 | 搜索框 `input` 事件 | 前端在 `_allPositions` 上过滤，不产生网络请求 |
| 卖出占位 | 点击表格卖出按钮 | `alert()` 提示功能开发中 |

#### 4.3.6 三种状态

| 状态 | 显示 | 说明 |
|------|------|------|
| 加载中 | spinner 动画 + "加载中..." | 首次加载或刷新时 |
| 空仓 | 友好提示"暂无持仓" + 副标题 | `positions` 数组长度为 0 |
| 错误 | 红色背景错误提示 + 错误信息 | 网络异常或 API 返回非 200 |

### 4.4 数据流

```
miniQMT (xtdata)
  │
  ├─ get_instrument_detail(code) → 股票名称
  │     ↓
  │   MarketService._name_cache (进程级 LRU, dict)
  │
  ├─ XtQuantTrader.query_stock_positions() → 原始持仓
  │     ↓
  │   TradeService.get_positions()
  │     ├─ 批量查询名称
  │     ├─ 计算盈亏/市值
  │     └─ 返回丰富后的列表
  │
  ├─ XtQuantTrader.query_stock_asset() → 账户资产
  │     ↓
  │   TradeService.get_portfolio_summary()
  │     ├─ 直接调用 query_stock_positions + query_stock_asset
  │     ├─ 计算聚合统计指标
  │     └─ 返回组合摘要+持仓明细
  │
  └─ Flask API (/api/local/account/*)
        ↓
     前端 layout.html (原生 JS fetch)
        ├─ loadAsset() → /api/local/account/asset
        └─ loadPortfolio() → /api/local/account/portfolio/summary
              ├─ renderSummary()
              ├─ renderDistribution()
              └─ renderPositionsTable()
```

### 4.5 不变量 / 边界

- 持仓数据始终从 miniQMT 实时查询，不做本地缓存（确保与券商一致）
- 股票名称可缺失（查询失败时返回空字符串 `""`），前端显示 `--`
- 搜索输入为空时展示全部持仓
- 分布条形图最多展示前 10 大持仓，其余归入"其他"（避免视觉拥挤）
- 后端 `get_positions()` 和 `get_portfolio_summary()` 各自独立连接 miniQMT，互不依赖

### 4.6 实现锚点

| 组件 | 路径 | 说明 |
|------|------|------|
| 数据库 | `client/services/local_db.py` | MySQL QTrader 库，本次无需新增表 |
| 行情服务 | `client/services/market_service.py` | 新增 `get_stock_name()` / `get_stock_names()` + `_name_cache` |
| 交易服务 | `client/services/trade_service.py` | 修改 `get_positions()` 增加名称/市值；新增 `get_portfolio_summary()` |
| 账户 API | `client/app/account_api.py` | 新增 `/portfolio/summary` 路由 |
| 主布局 | `client/templates/layout.html` | 持仓区块 HTML/CSS/JS 全面重构 |
| 废弃独立页 | `client/templates/holdings.html` | 废弃标记 + 重定向 |

---

## 5. miniQMT 配置与连接管理 SPEC

### 5.1 上下文

miniQMT 配置通过 `client/settings.yaml` 管理，支持运行时热加载。系统内置心跳守护线程，确保项目先于 miniQMT 启动时能自动恢复连接。

### 5.2 配置文件 (settings.yaml)

```yaml
# client/settings.yaml — 唯一真源配置
miniqmt:
  dir: "F:/miniQMT/userdata_mini/<券商>QMT交易端/userdata_mini"
  account_id: "<your_account_id>"   # 六轮 P0-6：原为真实资金账号，已改为占位符
server:
  port: 5858
  host: "127.0.0.1"
model:
  provider: "openai"
  api_key: "..."
  base_url: "..."
  model_name: "deepseek-v4-flash"
trade:
  ai_order_mode: "confirm"   # direct / confirm
  default_mode: "sim"        # live / sim
```

### 5.3 设置 API

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/local/settings/miniqmt` | 读取 miniQMT 配置（dir + account_id） |
| PUT | `/api/local/settings/miniqmt` | 更新 miniQMT 配置，触发 TradeService.reload_config() |

**PUT 请求体：**
```json
{"dir": "F:/miniQMT/...", "account_id": "<your_account_id>"}
```

**实现位置：** `client/app/settings_api.py`，Blueprint `settings_bp`，前缀 `/api/local/settings`

### 5.4 连接管理

#### 5.4.1 连接架构

连接分三层，职责分离：

| 方法 | 层级 | 线程 | 说明 |
|------|------|------|------|
| `check_connection()` | 只读检查 | 心跳线程 | 纯读 `_trader` 和 `_connected`，不做任何 IO，不阻塞 |
| `ensure_connected()` | 自动重连 | 心跳线程 | trader 不存在时创建并连接；trader 存在但 disconnected 时重连 |
| `force_connect()` | 强制重连 | 用户触发（API） | 销毁旧 trader，全新创建并连接，由设置页"手动连接"按钮触发 |

#### 5.4.2 心跳守护线程

后台线程 (`server.py`::`_heartbeat_loop`)：

| 属性 | 值 |
|------|------|
| 轮询间隔 | 60 秒（首次立即执行） |
| 线程类型 | daemon（随主进程退出） |
| 重连策略 | 每轮检测到断开时立即调用 `ensure_connected()` |
| 存储 | `_heartbeat_status` 全局 dict |

**心跳状态字段：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `connected` | bool | 当前是否已连接 miniQMT |
| `account_id` | str | 证券账户 ID |
| `last_check` | str | 最后检查时间（HH:MM:SS） |
| `error` | str | 错误信息，空字符串表示正常 |

**健康检查端点：** `GET /api/local/account/health` → 返回心跳状态

#### 5.4.3 线程安全

`TradeService` 使用 `threading.RLock`（可重入锁）保护 `_connect()` 方法，确保：

- 心跳线程和 API 请求线程不会并发修改 `_trader` / `_connected` / `_last_query_ok`
- `force_connect()` 完全持有锁期间，心跳的 `ensure_connected()` 通过 `acquire(blocking=False)` 绕过，返回当前 `_connected` 状态
- 锁粒度覆盖整个 `_connect()` 流程（含 trader 创建、connect 轮询）

#### 5.4.4 连接恢复流程

```
项目先启动（miniQMT 未运行）:
  1. Flask 启动 → _heartbeat_loop 守护线程开始，首次立即检查
  2. heartbeat 调用 check_connection() → _trader 为 None → 返回 False
  3. heartbeat 调用 ensure_connected() → _connect()
  4. 创建 XtQuantTrader 实例 → trader.start() → connect() 失败
  5. 返回 False，状态保留"未连接"
  6. 前端轮询 /api/local/account/health → 显示"未连接"

用户稍后启动 miniQMT:
  7. 下次心跳（最长等 60 秒）→ ensure_connected() → _connect()
  8. trader 已存在，调 connect() → 成功 → _connected = True
  9. _heartbeat_status 同步更新
  10. 前端下一次轮询 → 状态变为"已连接"（绿色指示灯）

用户手动触发:
  7'. 设置页点击"手动连接" → POST /api/local/account/connect
  8'. force_connect() → 销毁旧 trader → 全新创建并连接
  9'. 成功后显式写入 _heartbeat_status["connected"] = True
  10'. 前端立即刷新健康检查 → 状态变为"已连接"
```

#### 5.4.5 非破坏性连接

`_connect()` 不再因查询超时销毁 trader：

```
旧逻辑（已废弃）:
  一次 _do_query 超时 → _last_query_ok = False
  → 下次 _connect() 调用 self._trader.stop() 销毁连接
  → 心跳每 10 秒触发 → 连接反复上下

新逻辑:
  查询超时仅标记 _last_query_ok = False（供上层知道结果过期）
  _connect() 不再检查 _last_query_ok
  trader 仅在 force_connect() 中被显式销毁
  连接稳定性不因偶发超时受影响
```

### 5.5 TradeService 动态配置

| 机制 | 说明 |
|------|------|
| 配置来源 | `reload_config()` 从 `settings.yaml` 读取 `miniqmt.dir` 和 `miniqmt.account_id` |
| 启动加载 | `__init__` 中调用 `reload_config()` |
| 运行时刷新 | `PUT /api/local/settings/miniqmt` 触发 `svc.reload_config()` |
| 连接重用 | `XtQuantTrader` 实例首次创建后永久保留，后续仅调 `connect()` 重连，不重复创建 |

```python
class TradeService:
    def __init__(self, ...):
        self._trader = None
        self.reload_config()          # 启动时读取 settings.yaml

    def reload_config(self):
        # 读取 settings.yaml 的 miniqmt.dir / miniqmt.account_id
        # 失败时使用硬编码 fallback 路径

    def _connect(self):
        # self._trader 为 None → 首次创建（存到 self._trader，不丢弃）
        # self._trader 已存在 → 直接 connect() 重试
        # 连接成功 → 同步更新 _heartbeat_status
```

### 5.6 前端状态显示

**侧边栏底部：** 显示连接状态指示灯（绿点/红点）+ "已连接"/"未连接" 文本
**设置页面：** 显示连接状态、账户 ID、最后检查时间 + **"手动连接"按钮**
**刷新间隔：** `setInterval(checkConnection, 60000)` — 60 秒轮询 `/api/local/account/health`；持仓 `setInterval(loadHoldings, 60000)`
**手动连接：** 设置页按钮触发 `POST /api/local/account/connect`，成功后立即刷新健康检查状态

### 5.7 实现锚点

| 组件 | 路径 | 说明 |
|------|------|------|
| 设置 API | `client/app/settings_api.py` | settings 蓝图，GET/PUT miniqmt 配置 |
| 心跳线程 | `client/app/server.py` | `_heartbeat_loop()` + `_start_heartbeat()` + `_heartbeat_status` |
| 健康端点 | `client/app/server.py` | `GET /api/local/account/health` |
| 交易服务 | `client/services/trade_service.py` | `reload_config()`, `_connect()`（非破坏性）, `check_connection()`（只读）, `ensure_connected()`（非阻塞）, `force_connect()`（强制重连） |
| 手动连接 API | `client/app/account_api.py` | `POST /api/local/account/connect` → `force_connect()` |
| 前端设置页 | `client/templates/layout.html` | `#page-settings` 配置表单 + `manualConnect()` + `checkConnection()` 60 秒轮询 |
| 线程安全 | `client/services/trade_service.py` | `threading.RLock` 保护 `_connect()` 并发安全 |

---

## 6. 不变量 / 边界

- 5858 端口是本地 Flask 服务的固定端口，所有前端请求和 AI 工具调用都打到 5858
- 5011 是云端 api_server 的地址，5858 作为透明代理转发 `/api/auth/*`、`/api/llm/*`、`/api/trade/*`
- `settings.json` 是唯一真源配置，编码使用 `utf-8-sig` 兼容 BOM
- 版本号的唯一定义点在 `client/version.py`，不散到多处
- 用户数据按 `users/<user_id>/<mode>/` 隔离，实盘和模拟盘数据物理分离

---

## 7. 关键设计决策

### 7.1 实盘/模拟盘双模式隔离
- 实盘 (live) 和模拟盘 (sim) 拥有完全独立的数据目录
- API 层通过 JWT 中的 `mode` 字段区分
- 模拟盘使用虚拟账户 (初始 100 万现金)，多策略共享资金池

### 7.2 本地优先架构
- 2026-05 重构后，自选股、板块、路由、状态等全部本地化
- 项目存储统一本地 MySQL QTrader 库（2026-08-05 完成，SQLite 退役，见 06 §4.4）
- 减少网络依赖，提高响应速度

### 7.3 策略来源信任模型
- 策略系统仅含内置策略（2026-08-07 起移除用户自建/导入功能，见 `02-策略系统SPEC.md` §2.7）
- 弃 AST 沙箱（2026-08-06 Backtrader 化，见 02-04）：策略经 importlib 直接加载为 bt.Strategy 类，安全边界从"沙箱拦截"改为"来源信任"（策略仅内置维护）
- 策略运行统一由 Backtrader 引擎驱动（回测 / 信号评估 / 批量扫描），evaluate 超时保护已随 evaluate 弃用

### 7.4 JWT 不验签设计
- 5011 云端签发 JWT，5858 本地只解析 payload (不验签)
- 降低本地计算开销，信任本地环境

---

## 8. 实现锚点

- 入口：`client/qtrader_app.py::main`
- Flask 服务：`client/app/server.py::create_app`
- 设置 API：`client/app/settings_api.py`
- 交易服务：`client/services/trade_service.py::TradeService`
- 行情服务：`client/services/market_service.py::MarketService`
- 版本定义：`client/version.py::header_value`
- 本地 API 目录：`client/local_api/`
- 实盘交易目录：`client/live_trading/`
- AI Agent 目录：`client/agent_deepagents/`

---

## 9. 兼容性影响

- 后端 URL 通过 `--backend` 参数注入，默认 `http://api.qtrader.local:5011`
- AI 对话可通过 `--no-agent` 关闭
- 浏览器通过 `--no-browser` 禁止自动打开
- `settings.yaml` 是 miniQMT 配置的唯一真源，修改后不需重启服务，`PUT /api/local/settings/miniqmt` 触发热加载

---

## 10. 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-07-13 | 新增第 5 节"miniQMT 配置与连接管理 SPEC"：设置 API、心跳守护、动态配置热加载 | settings_api.py, server.py, trade_service.py, layout.html |
| 2026-07-13 | 新增第 4 节"持仓页面与组合数据 SPEC"：组合摘要 API、前端展示、数据流 | holdings.html, layout.html, account_api.py, trade_service.py, market_service.py |
| 2026-04-23 | LLM 幻觉路径兼容 / 架构文档 | - |
| 2026-05-01 | scheduler 重构 / 信号归档 | - |
| 2026-05-03 | mode 隔离 / trailing stop V3 / 虚拟账户 | - |
| 2026-05-09 | routes_store 合并 (live+sim 共用) | - |
| 2026-05-11 | 自选股本地化 / QMT 同步 | - |
| 2026-05-15 | market_overview / 港股成本 / 成交归档 | - |
| 2026-05-17 | JWT 安全加固 / 市场快照改进 | - |
| 2026-05-20 | API schema 规范统一 | - |
| 2026-05-21 | multi-account 重构 | - |
| 2026-06-06 | 交易日历 / 标签系统 | - |
| 2026-07-14 | 连接管理重构：`check_connection()` 改为只读、新增 `ensure_connected()` / `force_connect()`、`_connect()` 改为非破坏性（不因查询超时销毁 trader）；心跳从 10s 改为 60s；RLock 线程安全；前端轮询从 10s/15s 改为 60s；设置页新增"手动连接"按钮；启动不阻塞主线程 | trade_service.py, server.py, layout.html, account_api.py |
| 2026-07-14 | 路由表增加 `/api/local/market/intraday` 分时路由；核心组件增加行情 API 和个股详情页 | market_api.py, layout.html |
