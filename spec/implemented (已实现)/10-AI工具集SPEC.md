# AI 工具集 SPEC

- **状态**：implemented（清单中的扩展项已由 41/62/74/78/88 等后续 spec 落地）
- **领域（feature-domain）**：ai-agent / tools
- **更新于**：2026-12-09（注册清单、策略名称查询和检索范围核验）
- **负责人**：Claude Code

---

## 1. 背景 / 目标

AI 对话通过 Action 查询行情、财报、策略等资料。角色可用的工具由 SKILL 和宿主授权确定。下单和撤单仅生成告警，文件写入及公开网页搜索经宿主限制。

当前共 **55 个内置工具**（`tests/test_action_registration.py::EXPECTED_TOOL_COUNT`），其中 42 个供角色调用、2 个由普通聊天单独派发，另有 11 个仅由宿主调用。`mcp.enabled=true` 时另加发现的 MCP 工具。
> 计数沿革：31（spec 48 基线）→ 36（spec 62 新增 5 个）→ 34（2026-09-24 删除 `optimize_strategy` 参数优化 + `check_strategy_health` 策略体检，见 §4.1.1 与 §7）→ 35（2026-09-28 `scan_strategy` 随选股器重建恢复注册）→ 36（2026-09-29 `analyze_intraday`）→ 37（2026-10-05 纯读聚合扩展）→ 38（2026-10-08 `get_similar_trades`）→ 39（2026-10-08 `get_similar_history`）→ **40**（2026-10-17 `search_research_kb`，spec 89）。
> 当前内置名称与业务分类见 §2，由注册回归核验。动态 MCP 工具按启用状态与成功发现的能力注册。

> 注册路径已统一到 `ActionManager`（`@action` / `register`，见 `35-AI工具集ActionManager迁移SPEC`）；本文档早期描述的"`TOOLS` dict 双轨"已随 `10-01-AI工具集Agently原生Action迁移SPEC`（deprecated）作废，仅保留手动工具循环。
> 工具计数、服务端和前端展示随注册表更新。相关回归维护在 `tests/test_action_registration.py` 和 `client/ui/src/stores/chat.test.ts`。

### 1.1 现行业务分类

`ActionManager` 注册元数据的 `category` 记录主要用途。原有来源与功能标签继续用于标签过滤，角色 SKILL 和宿主派发控制可见性。

| 分类值 | 业务用途 | 内置数量 |
|---|---|---:|
| `stock_selection` | 选股与相似检索 | 5 |
| `instrument_indicators` | 个股与市场指标 | 8 |
| `market_sectors` | 大盘与板块 | 7 |
| `intraday` | 分时数据与解读 | 4 |
| `strategy_research` | 策略与因子研究 | 5 |
| `news_research` | 新闻、研报与搜索 | 6 |
| `market_events` | 宏观事件与复盘 | 5 |
| `account_plans` | 账户、计划与告警 | 6 |
| `files_memory` | 个股文件与记忆 | 5 |
| `utilities` | 通用计算与交易日历 | 2 |
| `diagnostics` | 数据与系统体检 | 2 |

---

## 2. 当前内置工具清单

| 业务分类 | 注册工具 |
|---|---|
| `stock_selection` | `get_similar_history`、`get_similar_trades`、`scan_market_patterns`、`scan_strategy`、`stock_select` |
| `instrument_indicators` | `explain_stock_move`、`fin_base_market_indicator_query`、`fin_base_oper_indicator_query`、`fin_base_stock_indicator_query`、`query_company_event_progress`、`query_company_ir_activity`、`query_etf_holdings_comparison`、`query_stock_unlock_reduction` |
| `market_sectors` | `get_market_overview`、`get_market_status`、`get_sector`、`get_sector_list`、`get_sector_members`、`get_sector_rotation`、`get_sector_sentiment` |
| `intraday` | `analyze_intraday`、`get_5day_intraday`、`get_intraday_data`、`get_intraday_tactics` |
| `strategy_research` | `backtest_review`、`backtest_strategy`、`get_factor_research_report`、`query_strategy`、`review_signal` |
| `news_research` | `get_news_sentiment`、`get_report_data`、`get_stock_news`、`search_deepseek_news`、`search_research_kb`、`web_search` |
| `market_events` | `get_calendar_events`、`get_catalyst_events`、`get_macro_indicators`、`get_morning_brief`、`get_post_market_review` |
| `account_plans` | `cancel_order`、`get_portfolio`、`get_today_deals`、`get_today_orders`、`get_trade_plan`、`place_order` |
| `files_memory` | `list_stock_files`、`read_stock_file`、`save_memory`、`search_memory`、`write_stock_file` |
| `utilities` | `calculate_expression`、`query_trading_day` |
| `diagnostics` | `get_data_health`、`get_system_health` |

### 2.1 现行选用规则

- 策略目录和详情共用 `query_strategy`。目录省略 `strategy_key`。详情接受正式键或唯一的显示名称，重名时返回候选键。
- 相似 K 线的候选池为全市场或当前自选。明确限定自选时由宿主绑定范围，其他股票池返回范围缺口。相似因子回测订单使用 `get_similar_trades`。
- 数据官读取最近五日分时原值和当日分时解读。策略师的分时工具用于四因子战术。具体历史时点的数值查询使用支持该周期的市场指标。
- 现价与日线 MACD 交叉可以在一次市场指标调用中分别成组。问最近一次交叉方向时取一条事件，覆盖金叉和死叉。

<details>
<summary>历史接口快照与兼容记录</summary>

以下表格保留早期接口、旧执行记录和部分回执沿革。当前可用名称与分类以上方注册清单为准。

#### 行情工具 `market_tools.py`

| 工具名 | 用途 | 参数 | 对应后端 |
|--------|------|------|----------|
| `get_market_quote` | 单只股票实时行情快照（最新价/涨跌幅/成交量/五档盘口等） | `code` (str) | `DataSourceManager.get_realtime_quote()` |
| `get_kline_data` | K 线数据（日/周/月/季/年），含开盘/收盘/最高/最低/成交量 | `code`, `period` (1d/W/M/Q/Y), `count` (1~500) | `DataSourceManager.get_kline()` |
| `get_5day_intraday` | 近 5 个交易日分时叠加数据（每分钟价格/均价/成交量） | `code` (str) | `DataSourceManager.get_5day_intraday()` |
| `get_limit_up_down` | 全市场涨跌停全景（涨停/跌停数量、炸板数、涨停股列表） | 无参 | `DataSourceManager.get_limit_up_down_stats()` |
| `get_market_overview` | 市场概览（大盘指数实时行情 + 全市场涨跌分布 9 个区间） | 无参 | `DataSourceManager.get_market_overview()` |
| `get_market_sentiment` | 市场情绪综合指标（综合分/情绪标签/涨跌比/成交额变化/市场宽度） | 无参 | `DataSourceManager.get_market_sentiment()` |
| `get_stock_news` | 个股新闻（MySQL 缓存，关键词打标 + LLM 精析） | `code`, `page`(可选), `page_size`(可选) | `news_storage.query_stock_news()` |
| `get_sector_list` | 所有板块列表（行业/概念/地域） | 无参 | `DataSourceManager.get_sector_list()` |
| `get_sector_performance` | 指定板块实时行情聚合（涨跌幅均值/上涨家数/下跌家数/领涨领跌） | `sector_name` | `DataSourceManager.get_sector_realtime_performance()` |
| `get_sector_rankings` | 所有板块涨跌幅排名（按涨幅降序） | `top_n`(可选) | `DataSourceManager.get_all_sectors_performance()` |
| `get_sector_members` | 指定板块全部成分股代码/名称 | `sector_name` | `DataSourceManager.get_sector_members()` |
| `get_sector_sentiment` | 板块情绪排名（热点/冰点板块识别，含情绪分/涨跌家数） | `top_n`, `direction`(top/bottom) | `DataSourceManager.get_sector_sentiment()` |
| `get_sector_rotation` | 读取行业和重点概念的日终轮动排行、板块轨迹、覆盖、归档版本和证据。动能按同类板块和同一收益窗口计算近 15 个交易日的上榜次数、连续日数及较上一交易日的名次变化。实际阈值见 `momentum.rank_threshold`，行业前 10、重点概念前 3 | `mode`, `trade_date`, `group`, `window`, `board_id`, `slot`, `version`, `limit`（均可选） | `sector_rotation.query_sector_rotation()` |
| `get_macro_indicators` | 宏观经济指标（CPI/PPI/PMI/M2/LPR/国债收益率，AkShare 采集入库） | `indicator`(可选), `limit` | MySQL `macro_indicators`（`macro_collector` 采集） |
| `get_financial_data` | 个股财务（营收/净利润/ROE/毛利率/EPS 等，QMT 双源采集入库） | `code`, `report_type`(可选) | `financial_storage.query_stock_financial()` |
| `get_report_data` | 默认查询机构评级和一致预期，返回分页条目、总数及评级分布。仅查机构研报时先过滤一致预期再计数和分页 | `code`, `page`, `page_size`, `institution_only`（默认 `false`） | `report_storage.query_stock_report()` |
| `get_calendar_events` | 财经日历事件（数据公布/央行决议/政策会议，AkShare 每日采集） | `days_ahead`, `country`, `importance`, `category` | `calendar_storage.query_calendar_events()` |
| `get_catalyst_events` | AI 分析催化剂事件（政策会议/解禁/IPO 等，LLM 每周采集） | `days_ahead`, `importance` | `catalyst_storage.query_catalyst_events()` |
| `scan_market_patterns` | **全市场 K 线形态聚合扫描**（TA-Lib 61 种 CDL 形态，看涨/看跌/强信号/方向） | `date`(可选) | `PatternScanner.scan_all()` |
| `scan_pattern_stocks` | **查询命中指定 K 线形态的个股列表**（代码/名称/收盘/涨跌/信号强度） | `func`(CDL 名), `date`(可选) | `PatternScanner.scan_pattern()` + `fetch_stock_names()` |

#### 交易工具 `trade_tools.py`

| 工具名 | 用途 | 参数 |
|--------|------|------|
| `get_account_asset` | 查询账户资产信息（总资产/可用现金/持仓市值/冻结资金） | 无参 |
| `get_positions` | 查询当前持仓列表（股票代码/名称/数量/均价/盈亏） | 无参 |
| `get_portfolio_summary` | 查询组合摘要（总资产/仓位比例/持仓明细/盈亏统计） | 无参 |
| `place_order` | 校验证券、方向和数量，返回下单告警 | `stock_code`, `side`(buy/sell), `qty`, `price`(可选), `stock_name`(可选) |
| `cancel_order` | 返回撤单告警 | `order_id`(可选) |

#### 个股文件工具 `stock_file_tools.py`

| 工具名 | 用途 | 参数 |
|--------|------|------|
| `list_stock_files` | 列出个股项目目录下的文件，或不传 code 时列出所有个股 | `code` (可选) |
| `read_stock_file` | 读取个股骨架文件内容 | `code`, `filename` (白名单: 交易计划.md/基本面分析.md/技术面分析.md/交易笔记.md/产业逻辑.md) |
| `write_stock_file` | 写入个股骨架文件（不存在则创建） | `code`, `filename`, `content` |

> **返回契约（2026-10-21 修订）**：`list_stock_files` / `read_stock_file` 在
> 「个股目录或文件尚未创建」时返回 `{"data": [], "exists": false, "note": "..."}`
> （read 的 `data` 为 `{"filename", "content": "", "size": 0, "exists": false}`），
> **不返回 `error`**。该股尚未做交易计划/基本面分析是正常状态，返回 `error`
> 会被 action 层判为工具失败，污染工具失败率与前端红叉。参数缺失、非白名单文件
> 仍返回 `error`（那是调用方错误）。

#### 搜索工具 `search_tool.py`

| 工具名 | 用途 | 参数 |
|--------|------|------|
| `web_search` | 联网搜索获取实时信息（通过 DuckDuckGo） | `query`, `max_results`(可选, 1~10) |
| `search_deepseek_news` | 宿主按已确认的板块和日期调用 DeepSeek 官方搜索 | `query`, `max_results`（板块分析最多 5 条） |

#### 策略工具 `strategy_tools.py`

| 工具名 | 用途 | 参数 |
|--------|------|------|
| `query_strategy` | 读取已注册策略。省略名称或键返回目录与总数，填写唯一名称或正式键返回指定策略的配置和版本，未知策略返回明确错误。历史执行记录仍按原工具名展示 | `strategy_key`(可选) |
| `scan_strategy` | 按已注册扫描策略查近期买入信号。策略键列表由扫描器注册表生成 | `strategy_key`, `lookback_days`, `bar_days`, `params`, `codes` |
| `backtest_strategy` | **单股单策略历史回测**（Backtrader 撮合：T+1/涨跌停/佣金/印花税），返回绩效指标 + 买卖信号摘要（大数组裁剪） | `strategy_key`, `stock_code`, `count`(可选), `cash`(可选), `params`(可选) |
| `optimize_strategy` | **单股单策略参数网格优化**（全组合回测按收益降序），返回最优参数 best + 前若干组对比 | `strategy_key`, `stock_code`, `param_grid`, `count`(可选), `cash`(可选) |
| `review_signal` | **只读单信号 AI 强弱评审**（talib 因子快照与 LLM 综合判断），返回 strong/weak/reject、评分和证据链 | `stock_code`, `strategy_key`, `signal`(buy/sell), `date`(可选), `price`(可选), `reason`(可选) |
| `backtest_review` | **只读回测批量评审对照**（逐笔买入信号 LLM 评审），返回 baseline（全部交易）及 filtered（仅 strong/weak）的胜率和盈亏比 | `strategy_key`, `stock_code`, `count`(可选), `cash`(可选) |

---

</details>

## 3. 工具架构与调用方式

### 3.1 注册机制（双轨模式）

**轨道 A（手动循环，旧格式）**：每个工具模块导出 `TOOLS` 列表，每项包含：

```python
{
    "name": str,          # Action 名称（LLM tool_calls 用）
    "desc": str,          # 功能描述（LLM 理解用）
    "kwargs": dict,       # JSON Schema 参数定义
    "func": callable,     # 实现函数 (接收 dict 返回 dict)
}
```

所有模块的 `TOOLS` 由 `tools/__init__.py` 的 `_collect_tools()` 聚合 → `ALL_ACTIONS`，在 `agent.py` 中注册到 Agently Agent。

**轨道 B（ActionRuntime 自动循环，新格式）**：每个工具模块导出 `ACTIONS` 函数列表：

```python
# client/tools/market_tools.py
from typing import Annotated

def get_market_quote(
    code: Annotated[str, "股票代码，如 600519.SH"],
) -> dict:
    """获取单只股票的实时行情快照（最新价/涨跌幅/成交量/五档盘口等）"""
    ...

ACTIONS = [get_market_quote, get_kline_data, ...]
```

由 `tools/__init__.py` 的 `register_to_agent(agent)` 统一注册（`agent.action_func(fn)`）。

### 3.2 调用约定

- 入参：轨道 A 接收 `dict`，从 `params.get(key)` 取值；轨道 B 使用 `Annotated` 具名参数
- 返回：成功 `{"data": ...}`，失败 `{"error": "..."}`
- 超时：工具执行有 15s 超时保护（`ThreadPoolExecutor`）
- 轮次：工具循环最多 **10 轮**（配合 `scan_strategy` 批量选股工具，通常 2-3 轮即可完成复杂查询）

### 3.3 实现锚点

| 模块 | 文件 |
|------|------|
| 工具入口 / 聚合 | `client/tools/__init__.py` |
| 行情工具 | `client/tools/market_tools.py` |
| 交易工具 | `client/tools/trade_tools.py` |
| 个股文件工具 | `client/tools/stock_file_tools.py` |
| 搜索工具 | `client/tools/search_tool.py` |
| 策略工具 | `client/tools/strategy_tools.py` |
| Agent 构造器（注册入口） | `client/app/agent.py` |

---

## 4. 工具缺口分析

> 对比项目早期功能规划及项目 spec，以下功能有后端能力但**缺少 AI 工具**，或**连后端都未实现**。

### 4.1 有后端但缺 AI 工具（已补齐）

| 缺失工具 | 后端能力 | 后端文件 | 状态 |
|----------|----------|----------|------|
| ~~`get_market_snapshot`~~ | 全市场 10s 快照（涨跌家数/涨跌停/板块热度） | `market_api.py` 部分实现 | 待评估 |
| ~~`get_limit_up_down`~~ | 涨跌停全景（涨停/跌停/炸板统计） | `market_service.py` | ✅ **2026-07-24 已补齐** |
| ~~`get_market_sentiment`~~ | 市场情绪（涨跌分布） | `market_service.py` | ✅ **2026-07-24 已补齐** |
| ~~`get_news`~~ | 个股新闻列表 | `news_storage.py` | ✅ **2026-07-24 已补齐** |
| ~~`get_sector_list` / `get_sector_members`~~ | 板块成分股 + 行情聚合 | `market_service.py` | ✅ **2026-08-05 已补齐** |
| ~~`get_sector_rankings`~~ | 板块涨跌幅排名 | `market_service.py` | ✅ **2026-08-05 已补齐** |
| ~~`get_research_reports`~~ | 研究报告列表 + 评级 | `report_storage.py` | ✅ **2026-08-05 已补齐**（`get_report_data`） |
| ~~`get_financial_data`~~ | 基本面财务指标 | `financial_storage.py` | ✅ **2026-08-05 已补齐** |
| ~~`get_signal_evaluation`~~ | 信号评估（策略对某只股票出信号） | `strategy_scanner.py` | ⚠️ **2026-08-12 补齐（`scan_strategy`），2026-09-23 随选股器退役下线**（`evaluate_signal` 全仓库已无定义）→ 单标的评估现由 `backtest_strategy` 覆盖；**2026-09-28 `scan_strategy` 随选股器重建（`strategy_scanner.scan_market`，支持 golden-pit/macd-box/shadow-lure）恢复注册** |

#### 4.1.1 2026-09 批次：简报 / 诊断类（**2026-09-24 已补齐**，spec 62）

> 背景：spec 46–61 那批能力（告警路由 / 完整性看板 / 系统健康 / 盘前晨报 / 新闻情绪 / 策略体检 / 复盘三层…）**后端与前端都落地了，但一个 AI 工具都没暴露**——工具面自 2026-08-12 起停滞（`10-AI工具集SPEC` 本节也一直停在 2026-07-24 / 17 个工具）。spec 62 按**聚合**方式补齐 5 个**纯读**工具（31 → 36）；**当日回滚 2 个**（见下表与下方"有意不封装"）。

> ⚠️ **2026-09-24 回滚**：`check_strategy_health`（策略体检）与 `optimize_strategy`（参数优化，原属 02-12）**已删除**，工具数 36 → **34**。用户决定策略模块从 0 重构：参数搜索属曲线拟合、单标的体检外推性差，不接受"由搜索/算法判定策略是否可行"（详见 `62-AI工具集扩展SPEC` 文件头注记）。连同 `walk_forward`（Walk-Forward 验证）与 spec 51/58 一并下线。

| 缺失工具 | 后端能力 | 后端文件 | 状态 |
|----------|----------|----------|------|
| ~~`get_morning_brief`~~ | 盘前晨报（市场概览 / 行业强度 / 多因子关注池 / 持仓计划） | `morning_brief.py` | ✅ **2026-09-24 已补齐**（spec 62；digest 裁剪，实测 5,760 vs 全量 17,895 字符） |
| ~~`get_news_sentiment`~~ | 新闻事件抽取（23 类）+ 个股情绪聚合 + 全市场情绪榜单 | `news_events.py` | ✅ **2026-09-24 已补齐**（spec 62；保留 `basis` / `analyzed_ratio` 口径字段） |
| ~~`get_data_health`~~ | 数据缺口告警 / 完整性矩阵 / 采集任务历史 | `data_gap_alert.py` + `data_inventory.py` + `task_history_storage.py` | ✅ **2026-09-24 已补齐**（spec 62；**只告知不自动补采**） |
| ~~`get_system_health`~~ | 10 项组件体检 + 告警投递积压 | `system_health.py` + `alert_router.py` | ✅ **2026-09-24 已补齐**（spec 62；探测点纯观察） |
| ~~`check_strategy_health`~~ | 策略体检（七道关卡三态 + 四态结论 + 建议） | `strategy_health.py` | ✅ 2026-09-24 已补齐（spec 62） → ❌ **同日删除**（`strategy_health.py` 与 spec 58 一并下线） |

**spec 62 明确"有后端但有意不封装"的项**（避免后续重复评估，理由见 62-spec §2.3）：

| 能力 | 不封装的理由 |
|------|-------------|
| Walk-Forward（51） | ~~`walk_forward()` 的 `param_grid` **必填**且为分钟级重算，模型供不出可靠网格~~ → **2026-09-24 该能力已整体删除**（`walk_forward.py` + spec 51），不再是"不封装"而是"不存在" |
| 参数优化（02-12 P4） | **2026-09-24 已删除**（`strategy_optimizer.py` / `optimize_strategy` 工具 / `/strategy/optimize` / 前端入口）：参数网格最优只是历史巧合，属曲线拟合 |
| Brinson 归因（52） | `brinson_from_trades()` 的 `trades` **必填**（成交流水），LLM 无法提供，需先接数据源——**该能力仍在**，只是未暴露为工具 |
| Brinson 归因（52） | `brinson_from_trades()` 的 `trades` **必填**（成交流水），LLM 无法提供，需先接数据源 |
| 实盘/回测净值对比（60） | 实测 `/performance/snapshots` 仅 **1 个点**（`return_pct=null`），封装即空工具 |
| 复盘读取（55/61） | `/review/*` 只读**库内已落库日**（实测大盘 2 天 / 计划四态 1 天）；要覆盖 904 天须走**会写库**的 `/run` |
| 分时资金特征（30） | 可用，但须在描述声明"**估算**口径"（桥接无逐笔），留作后续 |
| 审批门预校验（57） / 各类采集触发 | 内部流程件 / **有写库与发通知副作用**（若给须走 spec 57 确认门） |

### 4.2 后端正待实现 + 缺 AI 工具

| 缺失工具 | 说明 | 对应 spec | 优先级 |
|----------|------|-----------|--------|
| `get_tick_data` | 分笔成交数据（后端 `/market/tick` 已实现，缺 AI 工具） | 05-行情数据 §12.4 | P2 |
| `get_money_flow` | 资金流向（主力/散户净流入） | 05-行情数据 §12.4 | P2 |
| `get_stock_anomaly` | 个股异动监控（快速拉升/跳水） | 05-行情数据 §12.5 | P1 |
| `start_simulated_trade` / `get_sim_account` | 模拟盘交易 + 查询（后端 `/api/local/sim/*` 已实现，缺 AI 工具） | 03-01-模拟盘执行引擎SPEC | P2 |

### 4.3 原 QTrader 有、本系统完全缺失的工具

| 原 QTrader 工具 | 功能 | 当前状态 |
|-----------------|------|----------|
| `update_user_preference` | 更新用户偏好（归档判官） | 无归档判官 |
| `plan_with_attach` | 带附件生成交易计划 | 无对应实现 |
| `get_current_view` | 获取当前前端页面/视图上下文 | 无对应实现 |
| `list_open_files` / `read_open_file` | 读取 IDE / 当前编辑文件 | 无对应实现 |
| `wucai_save_pick` | 保存选股结果 | `picks_api.py` 有后端但无 AI 工具 |

---

## 5. 验收标准

> 口径更新（2026-09-24，spec 62）：注册路径已统一到 `ActionManager`，"`TOOLS` dict / `ALL_ACTIONS` / `(params: dict)`"是迁移前的旧协议（见 §6.1），下列条目按当前实现改写。

- [x] 每个工具模块提供 `register(manager)`，工具函数以 `Annotated[type, "描述"(, "required")]` 声明签名，由 `ActionManager._infer_schema_from_signature` 自动推导 JSON Schema
- [x] `tools/__init__.py` 逐模块 `register()`，内置工具数与 `tests/test_action_registration.py::EXPECTED_TOOL_COUNT` 一致（当前 **46**）
- [x] **服务端标签守卫**：每个已注册工具都必须在 `client/app/chat_api.py::TOOL_LABELS` 有中文标签（`tests/test_action_registration.py::test_every_tool_has_server_label`）—— 该表缺项会让 tool 事件回落**英文原名**，且前端优先采用服务端 label、不再回落自己的映射
- [x] 工具返回 `dict`，错误返回 `{"error": "..."}`（LLM 边界经 `normalize_tool_result` 补 `ok`）
- [x] 所有新增工具都对应有后端实现（数据源或服务层），不出现"AI 工具直接对接空实现"
- [x] **结果体积**：默认参数下单条工具结果 ≤ 14,400 字符（`chat_budget.DEFAULT_TOOL_RESULT_MAX_CHARS`），长列表工具须自带裁剪参数
- [x] 新增工具须同步：本 spec §4 缺口分析 + `EXPECTED_TOOL_COUNT` + 前端 `TOOL_LABELS` / `ALL_TOOL_NAMES` + 对应 SKILL.md 的 `tools:`

---

## 6. 架构变更记录

### 6.1 Agently 原生 API 迁移（2026-07-24）

| 模块 | 改前 | 改后 |
|------|------|------|
| `chat_api.py` | `urllib` 直发 HTTP → `/chat/completions`，`session_service` 管理会话，手动 tool 定义 | **仍用 `urllib`**（兼容 httpx 不兼容的代理），SessionExtension 管理会话 CRUD，local `messages` 列表管理消息历史 |
| `agent.py` | 导出 `get_model_config()`、`get_tools_defs()`、`print_agent_summary()` | 已精简，`set_action_loop(enabled=False)` 关闭自动工具循环 |
| `search_tool.py` | DuckDuckGo HTML 爬取 + 正则解析 | 替换为 `agently.builtins.actions.Search`（10+ 后端，自动降级重试） |
| `session_service.py` | 自定义 JSONL 持久化 | 废弃（文件保留作参考），改用 Agently `SessionExtension` |
| Agent 自动循环 | 默认启用 | 显式关闭（`set_action_loop(enabled=False)`），`chat_api.py` 手动管理 |

### 6.2 已知限制

- `urllib` 用于 LLM 请求，因 httpx/httpcore 与 LLM 代理网关的兼容性问题。已配置 `http2=False, trust_env=False` 但暂未切换。
- 会话 `context_window`（ChatMessage）仅存 `role`/`content`，不存 `tool_calls`/`tool_call_id`。消息历史由 `generate()` 内的局部 `messages` 列表自行管理，对话完成后通过 `_save_session_messages()` 直接写入 JSONL 持久化。
- 会话重启恢复：`_ensure_sessions_loaded()` 从 JSONL 加载元数据到 `agent.sessions`，消息通过 `_load_session_messages()` 按需读取。**会话列表和消息均可跨重启恢复。**

---

## 7. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-16 | 基础 13 个 Action 实现完成 |
| 2026-07-24 | 新增 `get_5day_intraday`、`get_limit_up_down`、`get_market_overview`、`get_stock_news` 工具（共 17 个） |
| 2026-07-24 | 创建本 spec，整理工具清单 + 缺口分析 |
| 2026-07-24 | Agently 原生 API 迁移：chat_api 改用 SessionExtension + set_action_loop(False) + 替换 search_tool |
| 2026-07-24 | JSONL 消息持久化 + 会话跨重启恢复 + AI 面板默认展开 |
| 2026-07-27 | 新增 `scan_strategy` 批量策略选股扫描工具（共 18 个）；工具轮次上限 5→10；`get_kline_data` 描述增加 scan_strategy 指引；Charles/Zoe SKILL.md 增加批量扫描指引；StrategyScanner hs300 降级到沪深A股前300只 |
| 2026-08-12 | 新增形态雷达 `scan_market_patterns` / `scan_pattern_stocks`、策略回测 `backtest_strategy`、参数优化 `optimize_strategy` 4 工具（共 33 个）；回测/优化返回精简（大数组裁剪），补齐 AI 决策闭环 |
| 2026-08-12 | 新增信号评审 `review_signal` / 回测评审 `backtest_review` 2 工具（共 35 个）；talib 全因子快照 + LLM 结构化强弱判定（详见 02-15-AI信号评审SPEC），补齐 AI 假信号过滤闭环 |
| 2026-08-26 | **Phase 1 双轨完成**：所有工具 Annotated 签名改造（`**kwargs` → 具名参数）+ `ACTIONS` 函数列表导出；新增板块工具 `get_sector_list`/`get_sector_performance`/`get_sector_rankings`/`get_sector_members`（35 → 38 个）；`register_to_agent(agent)` 统一注册入口；双轨模式（`ALL_ACTIONS` + `ALL_FUNCS`）|
| 2026-09-24 | **spec 62 落地（31 → 36）**：新增 `client/tools/diagnostic_tools.py`（`get_morning_brief` / `get_news_sentiment` / `get_data_health` / `get_system_health`）+ `strategy_tools.check_strategy_health`，模块数 5 → 6。**§4 缺口分析从 2026-07-24（17 个工具）更新到当前**，并新增 §4.1.1 记录本批次与"有意不封装"清单；§4.1 更正 `scan_strategy` 退役状态；§1 计数 38 → 36、§5 验收标准按 ActionManager 现状改写。工具总数文档漂移（38/36/32/31）收敛为 **36** |
| 2026-09-24 | **回滚至 34（同日）**：删除 `optimize_strategy`（参数优化）与 `check_strategy_health`（策略体检）——用户决定策略模块从 0 重构，不接受"由参数搜索/单标的体检判定策略可行"；同批删除 `strategy_optimizer.py`、`strategy_health.py`、`walk_forward.py`、`/strategy/{optimize,walk-forward,health}` 三端点、前端参数优化卡片与 2 个结果组件、`test_strategy_optimizer.py`(18)/`test_walk_forward.py`(41)/`test_strategy_health.py`(58)，spec 51/58 硬删、02-12 参数优化节标注下线（撮合主体保留）。**顺带修复 spec 62 遗留的服务端标签漂移**（`chat_api.py::TOOL_LABELS` 漏配新工具 → 对话显示英文原名）并加 `test_every_tool_has_server_label` 守卫 |
