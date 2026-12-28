# 策略系统 SPEC

- **状态**：implemented（2026-11-03；27 个内置策略；实盘执行按产品决策明确移出范围）
- **领域**：strategy
- **更新于**：2026-11-03（新增 `macd-divergence`；交易执行退役为仅告警）
- **关联**：`02-04-策略系统Backtrader化SPEC.md`（架构总纲，本 spec 的权威细节）；`02-01-MACD顶部削节箱体策略SPEC.md` / `02-02-分时做T系统策略SPEC.md` / `02-05-内置策略族SPEC.md`（各内置策略详细规格；2026-09-24 原 02-05~02-11 七份策略 spec 已合并入后者）

> 本 spec 是策略系统的**总览**。策略已全面 Backtrader 化（2026-08-06 起）：策略即 `bt.Strategy` 类，回测 / 信号评估 / 批量扫描统一由 Backtrader 驱动，弃 `evaluate` / `StrategyCtx` / AST 沙箱；策略系统**仅含 27 个内置策略**（用户自建/导入功能 2026-08-07 移除，见 §2.7）。**以代码为准**，架构与迁移细节见 02-04。

---

## 1. 背景 / 目标

策略系统是量化交易软件的核心决策层，负责策略的加载、信号生成与执行落地。策略系统**仅含 27 个内置策略**（见 §2.3），用户自建/导入策略功能已于 2026-08-07 移除（见 §2.7）。

自 2026-08-06 起全系统 Backtrader 化：策略直接写成 `class Strategy(bt.Strategy)`（Backtrader 原生形态），可直接使用 Backtrader 指标库 / Broker / 多数据源，并兼容行业标准（Backtrader 教程）形态。

---

## 2. 当前架构（以代码为准）

### 2.1 三层架构

```
┌──────────────────────────────────────────────────┐
│                策略定义层                          │
│  client/domain/strategies/*.py                    │
│  （内置）STRATEGY_META + class Strategy(bt.Strategy) │
└──────────────────┬───────────────────────────────┘
                   │ importlib 加载（来源信任，弃 AST 沙箱）
┌──────────────────▼───────────────────────────────┐
│                策略加载层                          │
│  client/services/strategy_loader.py               │
│  - get_strategy(key) → bt.Strategy 类             │
│  - get_meta / list_strategies / is_builtin        │
└──────────────────┬───────────────────────────────┘
                   │ 三类消费
┌──────────────────▼───────────────────────────────┐
│                消费层                              │
│  回测    BacktraderEngine（Cerebro 跑策略类撮合）    │
│  信号评估 signal_runner（signal_only 取 latest_signal）│
│  批量选股 strategy_scanner（2026-09-24 已重设计：bt signal_only 方式，/scan 恢复可用）│
└──────────────────────────────────────────────────┘
```

### 2.2 策略格式（三步规范）

每个策略一个文件，遵循 02-04 §2 三步规范：

```python
STRATEGY_META = {                      # 元数据：name/category/timeframe/params/params_desc/logic
    "name": "双均线金叉死叉",
    "params": {"fast": 10, "slow": 30, "min_bars": 30},
    ...
}

class Strategy(bt.Strategy):           # Backtrader 原生形态
    params = (("fast", 10), ("slow", 30), ("signal_only", False))
    def next(self): ...                # 信号写入 bt_signals 或 latest_signal

# 可选：批量扫描快速通道（~1ms/只）
def evaluate_signal(data, params=None) -> dict: ...
```

### 2.3 内置策略（26 个）

| key | 名称 | timeframe | 类型 | 详细 spec |
|-----|------|-----------|------|-----------|
| `macd-box` | MACD 顶部削节箱体与底部承接箱体 | 1d | 趋势/反转 | 02-01 |
| `macd-box-v2` | MACD 箱体 v2（量能位置过滤） | 1d | 趋势/反转 | 02-22 |
| `intraday-t` | 分时做T系统：量价+MACD红绿柱 | 1m | 日内做T | 02-02 |
| `ma-crossover` | 双均线金叉死叉 | 1d | 趋势跟踪 | 02-05 |
| `macd-cross` | MACD 金叉死叉 | 1d | 趋势跟踪 | 02-05 |
| `macd-divergence` | MACD 底/顶背离 | 1d | 反转 | 本 spec |
| `rsi-14` | RSI 超买超卖 | 1d | 反转 | 02-05 |
| `boll-band` | 布林带 | 1d | 反转/波动率 | 02-05 |
| `bias` | 乖离率 | 1d | 反转 | 02-05 |
| `momentum` | 动量 | 1d | 趋势跟踪 | 02-05 |
| `nine-turn` | 神奇九转 | 5m | 反转 | 02-05 |
| `golden-pit` | 黄金坑 | 1d | 形态/波段 | 02-20 |
| `shadow-lure` | 上下引捉妖 | 1d | 形态/波段 | 02-21 |
| `adaptive-ma-cross` | 动态自适应双均线 | 1d | 趋势跟踪 | 79 |
| `weekday-effect` | 周几效应 | 1d | 日历效应 | 79 |
| `trend-dip` | 长线趋势短线回调低吸 | 1d | 趋势 | 79 |
| `golden-split` | 黄金分割回调买入 | 1d | 趋势 | 79 |
| `donchian-channel` | 唐奇安通道突破 | 1d | 趋势突破 | 66 |
| `keltner-channel` | 肯特纳通道 | 1d | 波动率通道 | 66 |
| `kdj` | KDJ 随机指标 | 1d | 摆动反转 | 66 |
| `cci` | CCI 顺势指标 | 1d | 摆动/趋势 | 66 |
| `williams-r` | 威廉指标 %R | 1d | 摆动反转 | 66 |
| `opening-range` | 开盘区间突破 | 1m | 日内突破 | 66 |
| `dual-thrust` | 双重推力 | 1m | 日内突破 | 66 |
| `vwap-breakout` | VWAP 突破 | 1m | 日内趋势 | 66 |
| `vwap-reversion` | VWAP 均值回归 | 1m | 日内回归 | 66 |
| `intraday-momentum` | 日内动量 | 1m | 日内趋势 | 66 |

> 注：以上 26 个为代码权威清单（`client/services/strategy_loader.py` 的 `_BUILTIN_METAS`，实测 2026-10-19）。02-05 族 8 个指标类策略的详细契约见 `02-05-内置策略族SPEC.md`（2026-09-24 由原 02-05~02-11 七份合并）；spec 66 新增 10 个（经典指标 + 日内突破，库 12→22）、spec 79 新增 4 个（abu 移植，库 22→26）；`macd-divergence` 已于 2026-11-03 实现，内置策略总数 26 → 27。

### 2.3.1 MACD 背离策略（已实现）

> `macd-divergence` 已实现：价格创新低但 DIF 未新低（底背离）买入，价格创新高但 DIF 未新高（顶背离）卖出；`debounce_bars` 抑制重复信号。

| key | 名称 | timeframe | 类型 | 一句话逻辑 | 详细 spec |
|-----|------|-----------|------|-----------|----------|
| `macd-divergence` | MACD 底背离 | 1d | 反转 | 价格新低而 MACD 未新低（底背离）买入；顶背离卖出 | 本 spec §2.3.1 |

> 原列的 3 个海龟策略（`turtle` / `multi_tf_turtle` / `ml_turtle`，指向 02-17 / 02-18）已于 2026-09-21 随功能裁剪归档，见 `archived (已归档)/deprecated (废弃)/`。

#### MACD 底背离策略（`macd-divergence`）

- **逻辑**：动能背离反转——价格创新低但 DIF 未创新低（底背离，下跌动能衰竭）买入；价格创新高但 DIF 未创新高（顶背离）卖出
- **参数初步**：`macd_fast=12`、`macd_slow=26`、`macd_signal=9`、`lookback=60`（背离检测回看窗口）、`min_bars=35`
- **与 `macd-cross` 区别**：非交叉信号，基于背离预判转折（比交叉更早，与 macd-box 的品字形思路互补）

### 2.4 双用途 signal_only

| 用途 | signal_only | `_next_logic()` 行为 | 消费方 |
|------|------------|-------------|--------|
| 回测 | False | `_signal` 真实下单（`self.buy()/self.close()`），由 `AShareBroker` 撮合；同时记录 `bt_signals` 供前端买卖点标注 | `backtrader_engine` |
| 信号评估 | True | 记录 `latest_signal`，不下单 | `signal_runner` |

### 2.5 回测（BacktraderEngine + AShareBroker）

`client/services/backtrader_engine.py` — Cerebro 跑 `bt.Strategy` 类（继承 `ABaseStrategy`），真实下单后由 A 股撮合组件完成成交（02-12 spec）：

- **撮合**：`AShareBroker(bt.broker.BackBroker)` — 市价单**信号下一 bar 开盘价成交**；**T+1**（处理当日有买入成交则卖单拒、挂起次日成交）；**涨停拒买 / 跌停拒卖**（板块阈值：主板 10% / 创业科创 20% / 北交所 30%）
- **手续费**：`AShareCommission` — 佣金万 2.8（最低 5 元）+ 印花税千 0.5（仅卖出）+ 过户费万 0.1（双向，`client/settings.yaml` 可配）
- **仓位**：`AShareSizer` — 按 `qty_pct` / `position_pct`（默认全仓）× 可用资金，整手（100 股）买入
- **绩效**：`bt.analyzers`（TradeAnalyzer / Returns / DrawDown / SharpeRatio / SQN / AnnualReturn / PeriodStats），metrics 共 13 项
- **参数优化**：已于 2026-09-24 删除（`strategy_optimizer.py` 与 `POST /api/local/strategy/optimize` 均不存在；不做过拟合高发区，见 70-SPEC 纪律）

产出 `BacktestResult`（信号 / trades / metrics / nav / 图表叠加数据）：

| 字段 | 说明 |
|------|------|
| `signals / trades / metrics / nav` | 信号序列、成交记录、13 项绩效指标（总收益/胜率/回撤/夏普/SQN/年化/卡尔马/日均收益等）、净值曲线 |
| `macd_data / macd_signals` | MACD 叠加数据（通用） |
| `pin_bars / pin_signals` | macd-box 品字形箱体标注 |
| `ma_data` | ma-crossover 快慢线叠加（`fast_period/slow_period/fast/slow` 序列） |
| `boll_data` | boll-band 布林带叠加（`period/devfactor/mid/upper/lower` 三线序列，总体标准差口径） |
| `bias_data` | bias 乖离率叠加（`period/buy_threshold/sell_threshold/bias` 百分比序列） |
| `roc_data` | momentum 动量叠加（`period/buy_threshold/sell_threshold/roc` 百分比序列） |

### 2.6 信号评估

- **signal_runner**（单股信号）：构造 Cerebro `signal_only=True` 跑策略类，读 `latest_signal` → `Signal` 领域模型
- **strategy_scanner**（批量选股）：**2026-09-24 已重新设计并恢复使用** —— `scan_market()` 以 bt `signal_only` 方式逐只跑策略，`GET/POST /api/local/strategy/scan` 可用，前端「策略选股」tab 已接线（`StrategyScanPanel.vue`）

### 2.7 策略管理（仅内置）

策略系统只含内置策略，**用户自建/导入策略功能已移除**（2026-08-07 删除前端导入入口 + 后端 import/代码编辑/删除 API + 用户策略目录扫描加载）。原因：导入的外部 bt.Strategy 策略易与引擎契约冲突（signal_only 未声明崩溃、`period` 参数被回测级别字符串覆盖），维护成本高，采用内置策略保证契约一致。

- **策略来源**：`client/domain/strategies/*.py`（STRATEGY_META + `class Strategy(ABaseStrategy)`，真实下单由 `_next_logic` 判定、`_signal` 下单），由 `strategy_loader` 启动时 importlib 注册
- **管理 API**（内置策略代码只读）：
  ```
  GET    /api/local/strategy/list               → 策略列表
  GET    /api/local/strategy/<key>              → 策略详情
  GET    /api/local/strategy/<key>/code         → 策略代码（只读）
  GET    /api/local/strategy/<key>/meta         → 元数据
  PUT    /api/local/strategy/<key>/meta         → 更新说明/参数（内存态）
  POST   /api/local/strategy/scan               → 选股（可用，2026-09-24 恢复）
  POST   /api/local/strategy/backtest           → 回测
  POST   /api/local/strategy/optimize           → 参数网格优化（02-12 新增）
  ```
- **安全模型**：弃 AST 沙箱，importlib 直接加载，来源信任（策略仅内置维护）

---

## 3. 未实现 / 规划中

| 项 | 说明 |
|----|------|
| 实盘执行引擎 | **不做**：2026-11-03 产品裁决，下单/撤单仅生成告警；03-交易执行引擎 spec 保持归档 |
| 策略说明与参数网页端编辑 | 已实现：`StrategyInfo.vue`（说明）与 `BacktestParamsDrawer.vue`（按 `default_params` schema 动态表单） |
| 选股结果跳转个股详情 | 已实现：`StrategyScanPanel.vue` 用 `RouterLink` 跳 `/stock/:code` |
| 规划中的内置策略 | 无；`macd-divergence` 已实现并注册 |

---

## 4. 验收标准（以代码为准）

- [x] 内置策略注册为 `bt.Strategy` 类（清单见 §2.3，共 26 个）
- [x] 回测直接跑 `bt.Strategy` 类，产出 BacktestResult（信号/trades/metrics/nav/叠加数据）
- [x] 信号评估由 Backtrader 驱动（`signal_only` 取 latest_signal）；批量选股已于 2026-09-24 以同方式重设计并恢复
- [x] 弃 AST 沙箱，importlib 来源信任加载
- [x] 用户自建/导入策略已移除，策略系统仅含内置策略（前端无导入入口，后端无 import/编辑/删除 API）
- [x] 前端 StrategyPage：策略列表 / 回测面板（K线+资金曲线+买卖点+指标叠加）/ 选股面板 / 代码只读查看
- [x] 交易执行明确移出范围：下单/撤单仅告警（2026-11-03 产品裁决）
- [x] 策略参数编辑器（default_params 动态表单）

---

## 5. 实现锚点

| 模块 | 文件 | 说明 |
|------|------|------|
| 策略加载器 | `client/services/strategy_loader.py` | importlib 加载 bt.Strategy 类 + STRATEGY_META，内置注册 `_BUILTIN_METAS` / `_BUILTIN_MODULE_MAP` |
| 回测引擎 | `client/services/backtrader_engine.py` | Cerebro 跑策略类 + AShareBroker 撮合 + analyzers 绩效 + `_chart_annotations` / `_calc_ma_overlay` 叠加数据 |
| 撮合组件 | `client/services/backtrader/` | `broker.py`（AShareBroker：T+1/涨跌停）、`commission.py`（AShareCommission）、`sizer.py`（AShareSizer） |
| 信号评估 | `client/services/signal_runner.py` | signal_only 取 latest_signal → Signal |
| 批量选股 | `client/services/strategy_scanner.py` | 2026-09-24 重设计：`scan_market()` 以 bt signal_only 方式选股 |
| 内置策略 | `client/domain/strategies/` | 27 个策略模块（清单见 §2.3）+ `indicators.py`（SMA/EMA/MACD/RSI/BOLL/ATR/ADX/ROC/nine_setup/nine_countdown）；`macd_divergence.py` 新增底/顶背离检测 |
| 前端 | `client/ui/src/pages/StrategyPage.vue`、`client/ui/src/components/chart/BacktestChart.vue` | 回测/选股/代码面板、买卖点 + 品柱 + 双均线叠加渲染 |
| 测试 | `tests/test_ma_crossover.py`、`tests/test_macd_cross.py`、`tests/test_rsi14.py`、`tests/test_boll_band.py`、`tests/test_bias.py`、`tests/test_momentum.py`、`tests/test_nine_turn.py`、`tests/test_golden_pit.py`、`tests/test_strategies.py`、`tests/test_strategy_loader.py`、`tests/test_backtest_engine.py` 等 | 策略/加载/回测全链路（`test_strategy_scanner.py` 随选股器退役保留） |

---

## 6. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-24 | 初稿：策略加载/信号评估/AST 沙箱/内置策略（evaluate 时代） |
| 2026-08-06 | 全面 Backtrader 化：策略即 bt.Strategy 类，弃 evaluate/StrategyCtx/AST 沙箱（详见 02-04） |
| 2026-08-06 | 新增内置策略 ma-crossover（双均线金叉/死叉），BacktestResult 增加 ma_data 叠加字段 |
| 2026-08-06 | **本 spec 精简重写为总览**（原 690 行旧架构内容移除），以当前代码为准；保留在 `planned (待实现)/`（核心已实现，实盘执行/参数编辑器待补充） |
| 2026-08-06 | 补充规划中的内置策略清单（§2.3.1）：macd-cross / rsi-14 / bollinger / momentum / macd-divergence 5 个，逻辑与初步参数待用户实现指示后细化 |
| 2026-08-06 | macd-cross（MACD 金叉死叉）实现完成：内置策略 3→4，规划清单移除并迁入 implemented 02-06；全量 459 passed |
| 2026-08-06 | rsi-14（RSI 超买超卖）实现完成：内置策略 4→5，规划清单移除并迁入 implemented 02-07；全量 466 passed |
| 2026-08-06 | boll-band（布林带）实现完成：内置策略 5→6，规划清单 bollinger→boll-band 移除并迁入 implemented 02-08；BacktestResult 增加 boll_data 叠加字段；全量 472 passed |
| 2026-08-06 | bias（乖离率）实现完成：内置策略 6→7，迁入 implemented 02-09；BacktestResult 增加 bias_data 叠加字段；前端新增 BIAS 下方面板（Indicator 扩展 'bias'）；全量 482 passed |
| 2026-08-06 | momentum（动量）实现完成：内置策略 7→8，规划清单移除并迁入 implemented 02-10；BacktestResult 增加 roc_data 叠加字段；indicators 新增 ROC 纯函数；前端新增 ROC 下方面板（Indicator 扩展 'roc'）；全量 489 passed |
| 2026-08-22 | 新增海龟策略规划：turtle（经典海龟）+ multi_tf_turtle（多周期海龟）+ ml_turtle（ML增强海龟），详见 02-17/02-18 spec；规划清单从 1 个扩展到 4 个 |
| 2026-11-03 | 新增 `macd-divergence`：纯函数检测底/顶背离、debounce 抑制重复信号、Backtrader 回测买卖点与纯函数/集成测试；内置策略 26 → 27。实盘执行按产品决策退役 |
| 2026-09-24 | **账实对账修正**：内置策略数 8 → **9**（§2.3 表补 `nine-turn` 行，timeframe=5m）；「详细 spec」列原 02-05~02-10 统一指向 `02-05-内置策略族SPEC.md`；§2.3.1 移除已归档的 3 个海龟策略（2026-09-21 功能裁剪）；§3/§4 移除已归档海龟 3 项；§5 移除已删除的 `strategy_optimizer.py` 行、补 `nine_turn.py` 与 `test_nine_turn.py` |

| 2026-11-26 | 将已经标记为 implemented 的策略总览迁入已实现账本。内置策略、Backtrader 执行约定及实盘边界以现行代码和分项 Spec 为准。 |
