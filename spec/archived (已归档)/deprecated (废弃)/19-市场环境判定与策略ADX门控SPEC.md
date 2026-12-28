# ~~19-市场环境判定与策略 ADX 门控 SPEC~~

> ⚠️ **编号冲突修复**：本文件已重新编号为 `26-市场环境判定与策略ADX门控SPEC.md`。本副本将移至 archived/deprecated。

> 状态：**已实现**（2026-08-14）
> 定位：行情数据（05 spec 相关）→ 用 ADX 判断行情是趋势还是震荡，落在**个股策略门控** + **大盘环境指标** + **AI 评审标签**三个层面。

## 背景

ADX（平均趋向指数）是判断趋势强度的标准指标：ADX 高说明当前处于趋势行情，低说明震荡（横盘）。项目内 `feature_extractor` 已用 `talib.ADX` 计算个股 ADX 因子，但未用于策略与大盘环境判断。本次落地"用 ADX 判断行情震荡/趋势"的完整能力。

## 设计

### 1. 个股层面：ABaseStrategy ADX 环境门控

- 基类 `ABaseStrategy`（`client/domain/strategies/base.py`）新增参数：
  - `adx_env`：`"trend"`（仅 ADX>=adx_high 放行开仓，趋势跟踪策略用）/ `"range"`（仅 ADX<=adx_low 放行，均值回归策略用）/ `"none"`（不过滤，默认）
  - `adx_period=14` / `adx_high=25.0` / `adx_low=20.0`
- 门控在统一下单入口 `_signal` 前置 `_adx_env_ok()`：不匹配直接拦截，signal_only 与真实下单两条路径同时生效。
- ADX 计算复用纯 numpy `indicators.adx`（`client/domain/strategies/indicators.py`），取已填充 high/low/close 数组逐 bar 缓存（`_current_adx`）；预热期 ADX=NaN 不放行。不用 `bt.indicators.ADX`——bt 指标须在 `__init__` 创建，而子类不调 `super().__init__()`，基类无法在 `__init__` 建指标。
- `strategy_loader` 9 个内置策略 `default_params` 统一注入 `adx_env="none"`（默认不过滤，不改变现有回测行为；前端回测参数面板可见，可显式配 trend/range）。

### 2. 市场层面：全市场 ADX 分布 → 大盘环境

- 新服务 `client/services/market_env.py`：
  - 复用 `pattern_scanner._load_all_kline` 一次 SQL 批量读全市场日K（`trade_stock_daily`，每只保留 60 根），逐股 `talib.ADX(14)`，统计 ADX>=25 的占比 `trending_ratio`。
  - 判定：`trending_ratio >= 0.6` → **趋势市**；`<= 0.4` → **震荡市**；中间 → **过渡市**；无数据/全 NaN → **未知**。
  - **软过期缓存**：全市场 ADX 计算约 20s（读 trade_stock_daily 约 70 万行），而市场环境是日级慢变量——缓存过期立即返回旧值 + 单飞后台线程重算（用户请求永不阻塞）；TTL 交易时段 300s / 非交易 1800s（原 60s 导致每次进行情页重算 22s）；启动预热（task_scheduler._prewarm 后台完成）。
  - `get_market_env(date)` 模块入口把 date 归一化（None→最新交易日）保证缓存 key 一致。
  - 返回：`{date, stock_count, trending_ratio, label, avg_adx, breakdown:{trend, transition, range}}`。
- 暴露三件套：
  - API：`GET /api/local/market/env?refresh=1`（`market_api.py`，refresh 清空软过期缓存强制重算）。
  - AI 工具：`get_market_env`（`market_tools.py` TOOLS 注册，工具总数 36）；前端 `chat.ts` TOOL_LABELS 补"市场环境"。
  - 前端：行情页 `MarketPage.vue` 新增"市场环境"卡片（趋势市/震荡市/过渡市标签 + 趋势股占比 + 平均 ADX + 样本数 + 趋势/震荡/过渡三段分布条 + 刷新；refresh 超时 120s）。

### 3. AI 评审：大盘环境标签

- `feature_extractor.build_snapshot` 返回新增 `market_env` 字段（`{label, trending_ratio, avg_adx}`，复用 market_env scan_cached 缓存，无数据为 None）。
- `signal_reviewer._build_prompt` / `pick_analyzer._build_prompt` 追加"【大盘环境】"一行，供 LLM 评审时参考大盘趋势/震荡环境。

## 实现锚点

| 模块 | 文件 |
|------|------|
| 大盘环境服务 | `client/services/market_env.py` |
| 策略门控 | `client/domain/strategies/base.py`（`_adx_env_ok` / `_current_adx` / params） |
| 策略参数暴露 | `client/services/strategy_loader.py`（default_params 注入 adx_env） |
| AI 评审标签 | `client/services/feature_extractor.py`（`_market_env`）+ `signal_reviewer.py` / `pick_analyzer.py` |
| API | `client/app/market_api.py`（`/market/env`） |
| AI 工具 | `client/tools/market_tools.py`（`get_market_env`）+ `client/ui/src/stores/chat.ts` |
| 前端卡片 | `client/ui/src/pages/MarketPage.vue` + `client/ui/src/api/market.ts` + `types/index.ts` |
| 测试 | `tests/test_market_env.py`（13）/ `tests/test_strategy_adx_gate.py`（6）/ `tests/test_feature_extractor.py`（+2） |

## 验收标准

1. `get_market_env` 对全市场 ADX 分布给出趋势市/震荡市/过渡市/未知判定（趋势股占比 + 平均 ADX + 分布）。
2. 策略回测 `adx_env="trend"` 仅在高 ADX（趋势）行情放行开仓，震荡行情拦截；`"range"` 反向；`"none"` 行为不变。
3. `build_snapshot` 返回含 `market_env` 字段，AI 评审 prompt 含大盘环境。
4. `/market/env` 端点 + `get_market_env` AI 工具可查询；行情页"市场环境"卡片展示。
5. 后端测试 897 用例全绿（含 12 skipped；1 个预存失败 test_qmt_http_source_methods::TestGetOrders 与本次无关）；前端类型检查 + 97 单测通过。
6. 市场环境软过期：用户请求永不阻塞（缓存过期返回旧值 + 后台刷新），启动预热后首次访问即命中缓存。
