# 前端 Vue 重构 SPEC

- **状态**：implemented
- **领域（feature-domain）**：frontend
- **更新于**：2026-07-16
- **负责人**：QTrader

## 1. 背景 / 目标

当前前端为 Flask SPA，所有 HTML、JS、CSS 内联在 `client/templates/layout.html`（约 2005 行），使用原生 JS + DOM 操作 + ECharts。随着功能增多（自选行情、交易计划等），该架构难以维护。

目标：将前端重构为 **Vite + Vue 3 + TypeScript + Pinia + Vue Router** 的现代 SPA 架构，功能零损失，代码质量显著提升。

### 约束
- 后端 Flask API 不变（`/api/local/*`、`/api/agent/chat-stream`）
- 视觉风格保留（侧边栏暗蓝色 #001529，白底内容区，红涨绿跌）
- 保留 ECharts 作为图表库

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 路由 / 导航

| 路由路径 | 对应页面 | 说明 |
|----------|---------|------|
| `/` | 持仓 | 默认首页，加载账户资产/持仓数据 |
| `/stock/:code` | 个股详情 | 行情 + 分时 + K线 + 技术指标 |
| `/market` | 行情 | 概览、情绪、环境、榜单、日历与资讯 |
| `/sector-rotation`、`/impact-factors`、`/patterns` | 研究 | 板块轮动、影响因子、形态雷达 |
| `/strategy`、`/training`、`/sim` | 策略与模拟 | 策略、训练营、模拟盘 |
| `/plans`、`/brief`、`/review` | 计划与复盘 | 交易计划、盘前晨报、盘后复盘 |
| `/knowledge`、`/memory` | 资料 | 知识库与记忆 |
| `/data-center`、`/settings`、`/logs`、`/observability` | 系统 | 数据中心、设置、日志、运行观测 |

**不变量**
- `/holdings` 是首页别名，`/cron` 转入数据中心。导航顺序与入口由 `Sidebar.vue` 及路由定义共同维护。
- 顶栏窄屏保留通知、页面标题和搜索。切页取消离开页面的在途读取，通知与启动自检独立于页面生命周期。
- 页面切换时，当前活动菜单项高亮
- 从持仓页点击股票行，跳转到个股详情页
- 个股详情页回退后回到持仓页

### 2.2 持仓页（HoldingsPage）

**输入 / 接口**：
- `GET /api/local/account/asset` → `{ code, data: { total_asset, cash, market_value } }`
- `GET /api/local/account/portfolio/summary` → `{ code, data: { total_profit, total_profit_ratio, holding_count, profit_count, loss_count, position_ratio, positions[] } }`

**输出 / 行为**：
- 加载时显示 spinner
- 资产卡片：总资产、可用现金、持仓市值（3 格）
- 组合摘要：总盈亏、持仓个数、盈利个股、亏损个股、仓位比例（5 格）
- 持仓分布：Top-10 持仓横向柱状图
- 持仓表格：股票名/代码、持仓、可用、均价、现价、市值、盈亏、盈亏率、占比、操作
- 可见页面每 30 秒更新组合摘要、委托成交、告警和自选分时。有请求在途时跳过重叠刷新。离开持仓页停止报价订阅、轮询、分时首轮延迟与缺数重试。返回时立即核实账户并重新同步自选股。
- 连接核验失败时撤下账户数据并显示原因。设置页变更账户或启停 QMT 后清除资产、持仓、交易明细、提醒队列，拒收上一账户的在途结果。同源标签页通过 BroadcastChannel 发送失效通知，消息不含账号和金额。
- 搜索框实时过滤股票代码/名称
- 点击行跳转个股详情
- 组合摘要读取失败时撤下旧摘要，允许立即重新读取。持仓完整性未获证明时明确提示，不能据此判断清仓。
- 空仓状态显示"暂无持仓"

**不变量**：
- 涨跌颜色：盈利用红色（`color: #e74c3c`），亏损用绿色（`#27ae60`）
- 表格列顺序和标签不变
- 搜索过滤逻辑（严格子串匹配，代码/名称双字段）

### 2.3 个股详情页（StockDetailPage）

**输入 / 接口**：
- `GET /api/local/market/quote?code=X` → 行情详情
- `GET /api/local/market/intraday?code=X` → 分时数据
- `GET /api/local/market/kline?code=X&count=N` → K线数据

**输出 / 行为**：
- 股票头部：名称、代码、交易所标识、最新价、涨跌额、涨跌幅
- 9 格详情：今开、最高、最低、昨收、成交量、成交额、换手率、总市值、流通市值
- "更多数据"弹窗（5 档买卖盘口）
- 我的持仓卡片（如有持仓）
- 走势分析：分时 / 5日 / 日K / 周K / 月K / 季K / 年K Tab 切换
- 技术指标：MA / BOLL / MACD / RSI（仅 K 线模式显示）
- 分时图：价格线、均价线、成交量柱、昨收标记线
- K线图：K线 + 成交量 + 切换指标叠加
- 个股详情通过 WebSocket 更新分时。报价有 `as_of` 时显示行情截至时间（北京时间）；分时有 `trade_date` 时显示实际交易日期。

**不变量**：
- 图表 Tab 名称和顺序：分时、5日、日K、周K、月K、季K、年K
- 指标按钮名称：MA、BOLL、MACD、RSI
- 进入页面默认选中分时图

### 2.4 行情页（MarketPage）

**输入 / 接口**：`GET /api/local/market/quotes?codes=X,Y`

**输出 / 行为**：
- 搜索框输入股票代码（逗号分隔批量查询）
- 展示行情结果

### 2.5 策略页（StrategyPage）

**输入 / 接口**：
- `GET /api/local/strategy/list` → 策略元数据列表
- `GET /api/local/strategy/<key>` → 单个策略详情

**输出 / 行为**：
- 策略列表展示
- 点击策略显示详情弹窗

### 2.6 设置页（SettingsPage）

**输入 / 接口**：
- `GET /api/local/settings/data-source` → 当前数据源配置（qmt_shared）与不可读的配置版本 `revision`。缺少版本时禁止提交，提示重新读取。
- `PUT /api/local/settings/data-source` → 保存与单独启停均带原版本。表单只提交已修改的共享内存可写项，未修改的账户掩码不回传。启停成功更新版本，保留未提交的表单编辑。`data_source_revision_conflict` 冲突时撤下旧账户、重新读取并提示用户核对，禁止自动重提。计划约束拒绝时保留输入。配置已保存但连接重建失败时允许空对象重新应用。
- `POST /api/local/account/connect` → 手动连接
- `GET /api/local/account/health` → 连接状态

**输出 / 行为**：
- 读取到共享内存配置后才能编辑资金账号、自动注入和请求超时。路径与共享内存名只读，读取失败可重试。
- 保存、启停、手动连接互斥。连接体检失败不阻止读取配置，保存后重新获取脱敏配置。预检未通过时保留用户输入，说明具体原因。配置写入成功但重建失败时提供「重新应用」。配置重读、切回设置或收到其他标签页通知时，按实时 `reload_pending` 核对应用状态。待应用状态可恢复，只有明确应用成功才收起。

### 2.7 AI 聊天面板（AiChatPanel）

**输入 / 接口**：`POST /api/agent/chat-stream`（SSE 流式）

**输出 / 行为**：
- 右下角浮动开关按钮（💬）
- 默认对话宽度为 500px，视口宽度不超过 1440px 时为 440px。桌面可拖动宽度，也可用「宽屏」临时扩到 800px，关闭后恢复此前宽度。手机使用可用整屏。
- 结束帧和历史中的 `presentation.version=1` 可按子项提供经核验的正文原句和缺口。长回答、复合分析及图表可以展开原文，短答直接显示。窄栏和宽屏共用同一阅读组件，复制按钮读取完整 Markdown。既有消息保留其原始内容和兼容视图。
- 消息串行队列（防止并发 SSE 冲突）
- 工具调用可视化（折叠面板，显示工具名、参数、状态）
- "新对话"按钮清空会话
- Enter 发送，Shift+Enter 换行

**不变量**：
- SSE 事件类型：`meta`、`tool`、`tool_result`、`chunk`、`done`、`error`
- 工具调用每个最多 5 轮，每轮 15 秒超时
- 聊天气泡样式：用户右对齐（`#1a73e8`），机器人左对齐（`#f5f5f5`）

### 2.8 已知可疑行为

| 行为 | 说明 | 是否保留 |
|------|------|---------|
| 空仓状态显示"暂无持仓" | 持仓数量=0时显示空状态 | 保留 |
| 快速卖出按钮弹 alert | 功能未实现，alert 占位 | 保留 |
| 进入个股详情后菜单保持"持仓"高亮 | 个股详情不是独立菜单项 | 保留 |
| 更多数据弹窗（5 档盘口） | 点击"更多数据"弹出买卖盘 | 保留 |

## 3. 验收标准

### 功能对等
- [x] 持仓页：资产卡片、组合摘要、持仓分布、持仓表格、搜索过滤、空仓状态、可见时每 30 秒刷新
- [x] 个股详情：股票头部、9格详情、我的持仓、走势分析 Tab、技术指标、ECharts 分时/K线渲染、WebSocket 分时刷新及数据时间显示
- [x] 行情页：搜索框 + 批量查询 + 结果展示
- [x] 策略页：列表 + 详情弹窗
- [x] 设置页：配置表单 + 保存 + 连接状态 + 手动连接
- [x] AI 聊天：SSE 流式、Markdown 渲染、工具调用展示、消息队列

### 类型与代码质量
- [x] `npm run type-check` 无 TypeScript 错误
- [x] 所有组件使用 Composition API + `<script setup lang="ts">`
- [x] 所有 Pinia store 有完整类型定义

### 测试
- [x] 每个 Pinia store 有 Vitest 单元测试覆盖核心 action
- [x] API 层有 mock 测试
- [x] 路由配置有基本测试

### 构建
- [x] `npm run build` 生产构建成功
- [x] Flask 正确服务静态文件
- [x] 所有路由在 history 模式下刷新页面不 404

## 4. 实现锚点（implemented 时填）

### 文件结构

```
client/
├── ui/                              # Vue 3 项目根
│   ├── package.json
│   ├── vite.config.ts               # Vite 配置 + dev proxy → :5858
│   ├── tsconfig.json
│   ├── tsconfig.node.json
│   ├── vitest.config.ts             # Vitest + jsdom
│   ├── index.html
│   └── src/
│       ├── main.ts                  # 入口：createApp + router + pinia
│       ├── App.vue                  # 根组件 (全局样式)
│       ├── env.d.ts                 # 类型声明
│       ├── router/
│       │   └── index.ts             # Vue Router 页面与兼容入口
│       ├── types/
│       │   └── index.ts             # 全局类型 (Asset, Position, Quote, KlineData, IntradayData, etc.)
│       ├── api/
│       │   ├── client.ts            # axios 实例 + get/post/put/del 封装
│       │   ├── account.ts           # 资产/持仓/健康检查/连接 API
│       │   ├── market.ts            # 行情/K线/分时 API
│       │   ├── strategies.ts        # 策略列表/详情/统计 API
│       │   ├── settings.ts          # 数据源配置读写 API
│       │   └── chat.ts              # SSE 流式聊天 (原生 fetch)
│       ├── stores/
│       │   ├── holdings.ts          # 持仓 Pinia store (asset + summary + positions)
│       │   ├── market.ts            # 行情 Pinia store (quote + intraday + kline + indicator)
│       │   ├── strategies.ts        # 策略 Pinia store
│       │   ├── settings.ts          # 设置 Pinia store
│       │   └── chat.ts              # 聊天 Pinia store (SSE 解析 + 工具调用 + 消息队列)
│       ├── components/
│       │   ├── layout/
│       │   │   ├── AppLayout.vue    # 主布局 (sidebar + header + content + AI chat)
│       │   │   ├── Sidebar.vue      # 左侧导航
│       │   │   ├── MainHeader.vue   # 顶部标题栏
│       │   │   ├── AiChatPanel.vue  # AI 聊天面板 (SSE 流式 + Markdown + 工具调用折叠)
│       │   │   └── AiToggle.vue     # AI 开关按钮
│       │   ├── common/
│       │   │   ├── Card.vue         # 卡片容器 (card / card-hd / card-bd)
│       │   │   ├── Modal.vue        # 弹窗 (teleport + v-model)
│       │   │   ├── Spinner.vue      # 加载动画
│       │   │   └── PriceDisplay.vue # 涨跌颜色文本
│       │   └── chart/
│       │       ├── IntradayChart.vue  # ECharts 分时图 (240分钟对齐 + 蓝色价格线 + 对称纵坐标)
│       │       └── KlineChart.vue     # ECharts K线图 (MA/BOLL/MACD/RSI + slider + 中文tooltip)
│       └── pages/
│           ├── HoldingsPage.vue     # 持仓页 (资产/摘要/分布/表格/搜索/60s刷新)
│           ├── StockDetailPage.vue  # 个股详情 (行情头/分时/K线/Tab切换/30s刷新)
│           ├── MarketPage.vue       # 行情页 (搜索 + 批量查询)
│           ├── StrategyPage.vue     # 策略页 (列表 + 详情弹窗)
│           ├── PicksPage.vue        # 选股 (占位)
│           ├── PlansPage.vue        # 交易计划 (占位)
│           └── SettingsPage.vue     # 设置页 (数据源配置 qmt_shared + 连接管理)
├── static/                          # Vite build 输出 (git-ignored)
└── app/
    ├── server.py                    # Flask: 静态文件服务 + Vue router fallback
    └── ui_bp.py                     # 旧模板重定向
```

### 后端修改

| 文件 | 修改内容 |
|------|---------|
| `client/services/market_service.py` | `get_intraday`: 非交易时段自动回退最近交易日数据 |
| `client/services/trade_service.py` | 使用时间戳 session ID 避免旧 session 冲突 |

### 测试

| 文件 | 用例 |
|------|------|
| `src/api/api.test.ts` | 6 个 — API 模块导出验证 |
| `src/stores/holdings.test.ts` | 6 个 — 持仓 store CRUD + 错误处理 |
| `src/stores/market.test.ts` | 7 个 — 行情 store 多数据加载 + 指标切换 |
| `src/stores/chat.test.ts` | 7 个 — 聊天 store 消息/工具/流式控制 |
│       │   ├── account.ts           # 资产/持仓 API
│       │   ├── market.ts            # 行情/K线/分时 API
│       │   ├── strategies.ts        # 策略 API
│       │   ├── settings.ts          # 设置 API
│       │   └── chat.ts              # SSE 聊天 API
│       ├── stores/
│       │   ├── holdings.ts          # 持仓 Pinia store
│       │   ├── market.ts            # 行情 Pinia store
│       │   ├── strategies.ts        # 策略 Pinia store
│       │   ├── settings.ts          # 设置 Pinia store
│       │   └── chat.ts              # 聊天 Pinia store
│       ├── components/
│       │   ├── layout/
│       │   │   ├── AppLayout.vue    # 主布局 (sidebar + header + content)
│       │   │   ├── Sidebar.vue      # 左侧导航菜单
│       │   │   ├── MainHeader.vue   # 顶部标题栏
│       │   │   ├── AiChatPanel.vue  # AI 聊天面板
│       │   │   └── AiToggle.vue     # AI 开关按钮
│       │   ├── common/
│       │   │   ├── Card.vue         # 卡片容器 (card / card-hd / card-bd)
│       │   │   ├── Modal.vue        # 弹窗 (modal-overlay / modal-box)
│       │   │   ├── Spinner.vue      # 加载动画
│       │   │   └── PriceDisplay.vue # 涨跌颜色文本 (up/down class + sign)
│       │   └── chart/
│       │       ├── IntradayChart.vue  # ECharts 分时图
│       │       └── KlineChart.vue     # ECharts K线图 (含技术指标)
│       └── pages/
│           ├── HoldingsPage.vue     # 持仓页
│           ├── StockDetailPage.vue  # 个股详情页
│           ├── MarketPage.vue       # 行情页
│           ├── StrategyPage.vue     # 策略页
│           ├── PicksPage.vue        # 选股 (占位)
│           ├── PlansPage.vue        # 交易计划 (占位)
│           └── SettingsPage.vue     # 设置页
├── static/                          # Vite build 输出 (git-ignored)
└── app/server.py                    # Flask: 新增 static_folder 配置
```

## 5. 技术选型

| 技术 | 版本 | 用途 |
|------|------|------|
| Vue 3 | ^3.5 | 前端框架 (Composition API) |
| Vite | ^6.x | 构建工具 |
| TypeScript | ^5.7 | 类型系统 |
| Pinia | ^3.x | 状态管理 |
| Vue Router | ^4.x | 路由 |
| Axios | ^1.x | HTTP 请求 |
| ECharts | ^5.x | 图表 (保留现有版本) |
| marked | ^15.x | Markdown 渲染 (保留现有版本) |
| Vitest | ^3.x | 单元测试 |
| @vue/test-utils | ^2.x | Vue 组件测试 |
| jsdom | ^26.x | DOM 模拟 |

### 为什么不用 UI 组件库？
现有项目 CSS 总量约 200 行，样式简单。引入 Element Plus / Naive UI 会增加 1MB+ 体积和依赖复杂性，且需要覆盖大量样式来匹配现有视觉。保持手写轻量 CSS 更合适。

## 6. 实施步骤

### Step 0: 脚手架搭建
文件：`package.json`、`vite.config.ts`、`tsconfig.json`、`vitest.config.ts`、`index.html`、`env.d.ts`、`main.ts`、`router/index.ts`、`types/index.ts`、`App.vue`、`api/client.ts`

- [ ] 初始化 Vite + Vue3 + TS + Pinia + Router
- [ ] 配置 dev proxy → `127.0.0.1:5858`
- [ ] 配置 Vitest 环境 (jsdom)
- [ ] 验证：`npm run dev` 能启动，`npm run test:unit` 能运行

### Step 1: 类型 + API 层
文件：`types/index.ts`、`api/account.ts`、`api/market.ts`、`api/strategies.ts`、`api/settings.ts`、`api/chat.ts`

- [ ] 定义全局类型 (Position, Asset, PortfolioSummary, Quote, KlineData, IntradayData, etc.)
- [ ] 实现 6 个 API 模块，覆盖所有现有 fetch 调用
- [ ] 测试：mock axios，验证每个 API 函数发送正确的 URL 和处理响应

### Step 2: 布局 + 公共组件
文件：`AppLayout.vue`、`Sidebar.vue`、`MainHeader.vue`、`Card.vue`、`Modal.vue`、`Spinner.vue`、`PriceDisplay.vue`

桌面验收使用 2560×1440 和当前屏幕缩放下的 1707×960 浏览器视口。全局弹窗叠加时只有最上层可点击和接受键盘输入。Tab 焦点保持在当前对话框内，Esc 关闭当前对话框后交还焦点。最后一个弹窗关闭才恢复原有滚动设置。

- [ ] 渲染侧边栏导航、标识与底部入口
- [ ] 实现路由切换联动（高亮菜单项、更新标题）
- [ ] Card 组件：header + body 插槽
- [ ] Modal 组件：overlay + box + header/body/footer 插槽
- [ ] PriceDisplay：接受数值，按正负显示颜色和符号

### Step 3: 持仓页（HoldingsPage + holdingsStore）
文件：`stores/holdings.ts`、`HoldingsPage.vue`

- [ ] 实现 holdingsStore（asset / summary / positions 状态 + actions）
- [ ] 资产卡片（3 格网格 + 数据绑定）
- [ ] 组合摘要（5 格网格 + 盈亏颜色）
- [ ] 持仓分布（Top-10 横向柱状）
- [ ] 持仓表格（列对齐 + 涨跌色 + 点击行 + 卖出按钮 alert）
- [ ] 搜索过滤（客户端子串匹配）
- [ ] 空仓状态 / 错误状态
- [ ] 60 秒自动刷新
- [ ] 测试：store 单元测试（mock API 响应，验证状态更新和计算属性）

### Step 4: 个股详情页（StockDetailPage + IntradayChart + KlineChart + marketStore）
文件：`stores/market.ts`、`StockDetailPage.vue`、`IntradayChart.vue`、`KlineChart.vue`

- [ ] 实现 marketStore（quote / intraday / kline 状态 + actions）
- [ ] 股票头部 + 9 格详情 + 持仓卡片
- [ ] 更多数据弹窗（买卖盘 5 档）
- [ ] 走势 Tab 切换（分时/5日/日K/周K/月K/季K/年K）
- [ ] IntradayChart（价格线 + 均价线 + 成交量柱 + 昨收标记线 + tooltip）
- [ ] KlineChart（K线 + 成交量 + MA/BOLL/MACD/RSI 指标切换）
- [x] 分时通过 WebSocket 自动刷新并显示实际交易日期
- [ ] 测试：图表组件渲染测试（mock ECharts）、store 测试

### Step 5: 其余页面
文件：`MarketPage.vue`、`stores/strategies.ts`、`StrategyPage.vue`、`PicksPage.vue`、`PlansPage.vue`、`stores/settings.ts`、`SettingsPage.vue`

- [ ] MarketPage：搜索框 + 批量查询 + 结果展示
- [ ] strategiesStore + StrategyPage：列表 + 详情弹窗
- [ ] PicksPage / PlansPage：占位文字
- [ ] settingsStore + SettingsPage：配置表单 + 保存 + 连接状态 + 手动连接
- [ ] 测试：strategies store 和 settings store 测试

### Step 6: AI 聊天面板（AiChatPanel + AiToggle + chatStore）
文件：`stores/chat.ts`、`api/chat.ts`、`AiChatPanel.vue`、`AiToggle.vue`

- [ ] 实现 chatStore（sessionId / messages / streaming / toolInfos 状态）
- [ ] SSE 流式接收（fetch + ReadableStream 方式，复用现有协议）
- [ ] 消息显示（Markdown 渲染 via marked）
- [ ] 工具调用折叠面板（名称 + 参数 + 状态 ✓/⟳）
- [ ] 串行消息队列（Promise chain 防并发）
- [ ] 新对话 / 切换会话
- [ ] 测试：SSE 解析逻辑测试

### Step 7: Flask 集成 + 生产构建
文件：`client/app/server.py`、`client/app/ui_bp.py`

- [ ] Flask 添加 `static_folder` 和 `static_url_path`
- [ ] Vue Router history fallback 路由
- [ ] `npm run build` 输出到 `client/static/`
- [ ] 删除 `client/templates/layout.html`（所有功能验证通过后）

### Step 8: 整体验收
- [ ] 逐个验证每个页面功能与原有完全一致
- [ ] npm run type-check 无错误
- [ ] npm run test:unit 全部通过
- [ ] npm run build 成功
- [ ] Flask 生产模式所有路由正常

## 7. 兼容性影响

- **公共 API 路径**：无变化，后端 API 不动
- **弃用文件**（验收后删除）：
  - `client/templates/layout.html` — 完整功能迁移后删除
  - `client/templates/holdings.html` — 已废弃，可删除
  - `client/templates/dashboard.html` — 老旧可删除
- **影响范围**：
  - `client/app/server.py` — 新增静态文件配置
  - `client/app/ui_bp.py` — 简化 / 路由指向 index.html

## 8. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|------|---------|-----------------|
| 2026-07-16 | 初稿 | — |
| 2026-07-16 | 实现: 全部 9 步完成, 38 源文件, 26 测试通过 | commit `8af5eb0` |
| 2026-07-18 | 暗色/亮色主题切换, SVG 图标, AI 面板重设计, SSE 流式修复, 工具调用参数显示 | commit `0a807a5` ~ `4597b4e` |
| 2026-07-17 | 调优: 分时图回退最近交易日/蓝色曲线/对称纵坐标; K线图 slider/中文tooltip/图例; session ID 冲突修复 | commit `5dc6dbc` |
