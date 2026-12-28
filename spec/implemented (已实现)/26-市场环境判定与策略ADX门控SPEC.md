# 26-市场环境判定与策略 ADX 门控 SPEC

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
  - 复用 `pattern_scanner._load_daily_window` 批量读全市场日 K（`trade_stock_daily`，最近 60 个归档交易日均有记录的标的）。按 Spec 103 的股票代码和市场筛出沪深京 A 股，排除基金和指数，再用高、低、收数组逐股计算 `talib.ADX(14)`，统计 ADX>=25 的占比 `trending_ratio`。
  - 判定：`trending_ratio >= 0.6` → **趋势市**；`<= 0.4` → **震荡市**；中间 → **过渡市**；无数据/全 NaN → **未知**。
  - **同日缓存**：有效期为交易时段 300s、其他时段 1800s。无缓存时启动预热和普通请求共享一次计算，同步等待结果，失败时共同收到异常且可重新请求。已有同日缓存软过期时立即返回该日旧值并只发起一次后台刷新。手动清理缓存后不接受此前的任务回写。
  - `get_market_env(date)` 模块入口把 date 归一化（None→最新交易日）保证缓存 key 一致。
  - `date` 与 `as_of` 均指实际归档交易日。查询非交易日时使用截至请求日期的最近归档日，完全没有可用归档日时分别返回空串和 `null`。
  - `window_start` 为本次所用归档的首日。以独立日历核对该日至 `as_of` 的开市日，`missing_dates` 列出缺失日，无缺口返回空数组。日期范围无法核验时该字段为 `null`，`calendar_error` 给出原因。保留近 60 个归档日的计算口径，不把缺档窗口描述为连续 60 个交易日。
  - 每只股票须有 60 根完整数据，满足最低价为正且开盘和收盘都在最低价与最高价之间。正价格的四价相同日保留。价格关系异常或 ADX 非有限、超出 0 至 100 的样本整股排除，不向前借数。原始归档缺失字段或非有限价格仍由共享读取层明确报错。
  - 返回 `{date, as_of, universe, stock_count, invalid_count, excluded_count, trending_ratio, label, avg_adx, breakdown:{trend, transition, range}}`。`universe` 为「沪深京A股」。满 60 日的已加载标的分为有效股票 `stock_count`、价格或 ADX 无效的股票 `invalid_count`、范围外证券 `excluded_count`。无有效样本时保留范围和各项计数，标为未知。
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
| 测试 | `tests/test_market_env.py` / `tests/test_strategy_adx_gate.py` / `tests/test_feature_extractor.py` / `tests/test_pattern_scanner.py` |

## 验收标准

1. `get_market_env` 对全市场 ADX 分布给出趋势市/震荡市/过渡市/未知判定（趋势股占比 + 平均 ADX + 分布）。
   - 2026-12-21 只读抽查沪深京 6 只股票、2 只 ETF 和 2 只北交所指数，各 60 根真实日线。查询 12 月 19 日，实际截至 12 月 18 日。原先混算 10 只，平均 ADX 为 22.92、趋势占比 30%。修正后采用 6 只股票，平均 24.18、占比 50%，与只取这 6 只的结果一致。仅在内存把其中一只股票末日四价设为零，有效 5 只、无效 1 只、范围外 4 只，平均 25.40、占比 60%，与只计算其余 5 只股票一致。以上仅为抽查结果。
2. 策略回测 `adx_env="trend"` 仅在高 ADX（趋势）行情放行开仓，震荡行情拦截；`"range"` 反向；`"none"` 行为不变。
3. `build_snapshot` 返回含 `market_env` 字段，AI 评审 prompt 含大盘环境。
4. `/market/env` 端点 + `get_market_env` AI 工具可查询；行情页"市场环境"卡片展示。
5. 后端测试 897 用例全绿（含 12 skipped；1 个预存失败 test_qmt_http_source_methods::TestGetOrders 与本次无关）；前端类型检查 + 97 单测通过。
6. 市场环境软过期时立即返回同日旧值并后台刷新，启动预热后首次访问即命中缓存。
7. 预热与同日普通首访并发时只查一次日线，异常不入缓存，清理前启动的慢查询不得覆盖手动刷新结果。

## 变更记录

2026-12-21 直接复用日线数组，合并同日冷请求并隔离手动清理前后的计算。隔离并发重放见 `tests/test_market_env.py`，实测范围和限制见 27-SPEC。
