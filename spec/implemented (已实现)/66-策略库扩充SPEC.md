# 策略库扩充:经典指标 + 日内突破 SPEC

- **状态**:implemented
- **领域(feature-domain)**:strategy
- **更新于**:2026-10-05
- **负责人**:QTrader
- **覆盖策略**:`donchian-channel` / `keltner-channel` / `kdj` / `cci` / `williams-r`(日K) + `opening-range` / `dual-thrust` / `vwap-breakout` / `vwap-reversion` / `intraday-momentum`(分时)

## 1. 背景 / 目标

为「**模拟盘 AI 判别某支股票适合哪些策略**」做准备:判别质量取决于策略库的**风格多样性**。既有 12 个策略集中在 MACD 系 / 均线 / RSI / 布林 / 乖离 / 动量 / 九转 + 两个形态战法,缺口明显——缺**通道突破类**(唐奇安/肯特纳)、**震荡摆动类**(KDJ/CCI/威廉),分时侧只有 `intraday-t` 一个。

本 spec 通过联网 + GitHub 检索(`tqsdk-strategies` / 海龟交易法则 / HANS123 等社区公认策略),筛选 **10 个**参考意义强的经典策略落地,覆盖**趋势突破 / 波动通道 / 摆动超买超卖 / 日内突破 / 日内回归 / 日内动量**六类范式,为后续 AI 匹配提供风格完整的策略库。

**参考来源**:
- `github.com/ringoshinnytech/tqsdk-strategies`:唐奇安通道(15)、肯特纳(21)、KDJ(07)、CCI(08)、威廉%R(19)、DualThrust(04)、开盘区间(13)、VWAP 突破(34)、VWAP 回归(18/31)、动量(10)
- 经典「海龟交易法则」唐奇安通道突破(`myquant.cn` 掘金经典策略)
- HANS123 开盘区间突破(优宽量化 / 外汇日内经典)

## 2. 契约(对外行为,必须稳定的那部分)

### 2.1 策略接口(02-04 三步规范)

每个策略文件含 `STRATEGY_META`(name/category/timeframe/params/params_desc/logic)+ `class Strategy(ABaseStrategy)`(`__init__` 建指标,`_next_logic()` 调 `self._signal(...)`)。

### 2.2 信号语义:穿越事件驱动(02-05 §2.2)

只在**首次穿越当根**发一次信号,天然不重复,与 `bt.indicators.CrossOver` 语义一致。撮合引擎的"已有持仓忽略买入 / 空仓忽略卖出"约束兜底。

### 2.3 参数命名(02-05 §2.3)

周期参数一律加前缀(`entry_period`/`exit_period`/`kc_period`/`kdj_period`/`cci_period`/`wr_period`/`mom_period`),**避开系统保留的 `period`**(K 线周期级别)。

### 2.4 日K策略信号定义

| 策略 | 买入 | 卖出 |
|---|---|---|
| donchian-channel | 收盘上穿前 `entry_period` 日最高价(上轨) | 收盘跌破前 `exit_period` 日最低价(下轨) |
| keltner-channel | 收盘上穿 `EMA±mult×ATR` 上轨 | 收盘下穿下轨 |
| kdj | 低位(D<oversold)K 上穿 D | 高位(D>overbought)K 下穿 D |
| cci | CCI 上穿 +100 | CCI 下穿 −100 |
| williams-r | %R 上穿超卖线(-80) | %R 下穿超买线(-20) |

- 通道类(唐奇安/肯特纳)上/下轨取**前一根**轨道值判定穿越,不含当前 bar,规避前视偏差。
- K 线不足 `min_bars` 根或指标含 NaN → hold。

### 2.5 分时策略信号定义(1m)

| 策略 | 买入 | 卖出 |
|---|---|---|
| opening-range | 上破开盘前 `or_minutes` 分钟区间高点 | 下破区间低点 |
| dual-thrust | 上穿 `开盘价 + k1×前日Range` | 下穿 `开盘价 − k2×前日Range` |
| vwap-breakout | 价格上穿日内累计 VWAP | 下穿 VWAP |
| vwap-reversion | 价格低于 VWAP 超 `dev_pct` 反向买入 | 回归 VWAP(或反向偏离)卖出 |
| intraday-momentum | 近 `mom_period` 分钟 ROC 上穿正阈值 | 下穿负阈值 |

- 双重推力以当日首根分钟线的开盘价为中心，以上一交易日最高价减最低价为区间宽度。开盘价缺失、前日无有效区间、当日只有一根分钟线时均不判定穿越。模拟盘重演按 64 使用上一完整交易日的分钟线预热。条件清单按 68 采用同一开盘价。
- **当日状态重置**:开盘价 / 日内高低点 / 累计 VWAP 在日期翻转时重置(`self.data.datetime.date(0)` 变化),确保不跨日串状态。
- **不做尾盘强制平仓**:A 股 T+1,当日买入不可卖;卖出语义留给撮合层(与 `intraday-t` 一致)。

### 2.6 不变量 / 边界

- 只新增策略,**不改动既有 12 个策略的任何逻辑**。
- 新策略全部 `kind="indicator"`(`adx_env` 由 loader 末尾循环自动注入 `"none"`,默不过滤)。
- 分时策略只有 `timeframe=="1m"` 才能被回测(`backtrader_engine` 1m count≤1200)/信号评估(`signal_runner` 1m count=480)/模拟盘(`sim_engine` 允许 1d/1m)三条链路复用。

## 3. 验收标准

- [ ] `tests/test_strategy_classics.py`:5 个日K策略——META 齐全 + 触发序列产出 buy/sell + nav/metrics 完整。
- [ ] `tests/test_intraday_strategies.py`:5 个分时策略——META(`timeframe=="1m"`)+ 产出信号 + 多日状态重置 + VWAP 无偏离不触发。
- [ ] `tests/test_strategy_loader.py` 不回归(策略数 ≥ 9)。
- [ ] `tests/test_tools_strategy_file_coverage.py`:策略总数 12 → 22。
- [ ] 前端 `constants.ts` 的 `MAIN_CHART_MARK_STRATEGIES` 登记 5 个日K(否则 K 线 B/S 静默丢失);`INTRADAY_CHART_STRATEGIES` 登记 5 个分时;`StrategyPage`/`BacktestPanel` 用新集合切分时图。
- [ ] 后端 `pytest` 全绿(基线 2047 + 新增 22);前端 `vue-tsc --noEmit && vitest run` 全绿。

## 4. 风险与前置依赖

- **前置依赖**:`strategy_loader`(注册)、`backtrader_engine`(回测驱动)、`signal_runner`(信号评估)、`sim_engine`(模拟盘)、前端 `constants.ts`。
- **风险等级**:低。
- **主要风险**:分时策略 1m 数据源可用性由运行期保证;测试用注入式 mock K 线。
- **预计工作量**:1 人天。

## 5. 实现锚点(implemented 时填)

- 策略文件:`client/domain/strategies/{donchian_channel,keltner_channel,kdj,cci,williams_r,opening_range,dual_thrust,vwap_breakout,vwap_reversion,intraday_momentum}.py`
- 注册:`client/services/strategy_loader.py`(`_BUILTIN_METAS` + `_BUILTIN_MODULE_MAP` 各 +10)
- 测试:`tests/test_strategy_classics.py`(10 用例)、`tests/test_intraday_strategies.py`(12 用例)
- 前端:`client/ui/src/pages/strategy/constants.ts`(`MAIN_CHART_MARK_STRATEGIES` + `INTRADAY_CHART_STRATEGIES`)、`pages/StrategyPage.vue`、`pages/strategy/BacktestPanel.vue`、`pages/strategy/__tests__/constants.test.ts`

## 6. 兼容性影响

- **公共 import / API**:仅新增策略注册,不改既有策略与端点。策略列表 API 数量 12 → 22。
- **表结构**:无。
- **弃用**:无。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-05 | 初稿:新增 10 个经典策略(日K 5 + 分时 5),注册 + 测试 + 前端登记 + 文档同步 | - |
