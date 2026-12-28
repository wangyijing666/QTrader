# MACD 箱体 v2（量能位置过滤）策略 SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy
- **更新于**：2026-09-30
- **负责人**：-

## 1. 背景 / 目标

`macd-box`（MACD 顶部削节箱体与底部承接箱体，spec 02-01）的**卖点有效、买点偏弱**：
用户从图上看"卖点都在顶部，买点不太行"，要求结合成交量排除噪音。

先用全市场实测确定了"加什么条件有效"（`docs/2026-09-29-macd-box买卖点质量研究.md`，
4161 只 / 111,368 个信号，特征与事后收益严格分离）：

| 买点条件 | 保留率 | 前瞻10日收益 | 胜率 |
|---|---:|---:|---:|
| 基线（v1） | 100% | +1.107% | 49.1% |
| **量能趋势≥1.2 且 低位≤30（均衡档）** | 6.6% | **+4.953%** | **63.2%** |
| 量能趋势≥1.5（激进档） | 2.9% | +7.626% | 67.7% |
| ~~站上 MA20~~（**反例**） | 59.8% | +0.747% | 46.9% |

**反例的意义**：加均线趋势过滤会让买点**比基线更差** —— 该策略是均值回归（底部承接）型，
加均线等于只留"已经涨起来"的买点，把抄底变成追高。故 v2 **不加任何均线条件**。

本 spec 把验证过的"均衡档"落成独立策略，与 v1 并列，便于回测对比。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 策略标识

- **key**：`macd-box-v2`
- **name**：`MACD 箱体 v2（量能位置过滤）`
- **timeframe**：`1d`；**category**：`indicator`

### 2.2 与 v1 的关系（不变量）

- **卖出端与 v1 完全一致**（跌破顶部削节箱体下沿 → 卖，无任何附加条件）。
  这样与 v1 对比时差异**只来自买点过滤**，归因干净。
- **v1 的判定逻辑不复制**：v2 `from .macd_box import evaluate_bar` 复用同一纯函数
  （回测与全市场选股的单一判定源），v1 若修正则 v2 自动跟随。
- v1 的全部参数在 v2 中**同名同默认**（`macd_fast/slow/signal`、`min_bars`、
  `debounce_bars`、`box_expiry`、`min_strength`、`min_volume_ratio`）。

### 2.3 买入过滤条件（v2 的唯一差异）

在 v1 判定产出 `buy` 之后、去抖之前，追加两个**当时可知**的条件（AND）：

| 条件 | 计算 | 参数 | 默认 |
|---|---|---|---|
| 量能趋势 | `mean(vol[i-5:i]) / mean(vol[i-20:i])` | `min_vol_trend` | `1.2` |
| 位置分位 | `(close[i]-min(close[i-60:i+1])) / (max-min) * 100` | `max_pos_60d` | `30.0` |

- **条件可关闭**：`min_vol_trend <= 0` / `max_pos_60d >= 100` → 该项不参与判定；
  两项都关闭时行为**等价于 v1**（用于对照实验）。
- **数据不足保守拒绝**：`i+1 < 60` 时不发买信号（位置分位需要 60 根窗口，
  不拿不完整窗口下判断）。
- **价格无振幅**（60 日区间上下沿相等）→ 分位不可判定 → 保守拒绝。

### 2.4 三条产出链路必须同口径（关键）

买点在代码里由**三处独立产出**，v2 三者都要带上过滤，否则会出现
"图上标的买点 ≠ 实际成交的买点"：

| 链路 | 入口 | 用途 |
|---|---|---|
| 回测 / 信号评估 | `macd_box_v2.Strategy._next_logic` | 实际下单与成交 |
| **图表标注** | `macd_box_v2.detect_pin_bars`（比 v1 多一个 `close` 参数） | K 线 B/S 与箱体标注 |
| **全市场选股** | `macd_box_v2.scan_recent_buy` | `scan_market` 扫描 |

`BacktraderEngine._chart_annotations` 按 `strategy_key` 分派到 v2 的版本
（v1 走原路径，行为不变）。

### 2.5 已知可疑行为 / 边界

- `detect_pin_bars` 的买点判定用 `high[j] > box_high*1.005`（**只看价格**），
  而 `evaluate_bar` 用 `close` + 放量确认 —— 两者是**既有差异**（v1 即如此），
  v2 未改动，仅在其上叠加同一套过滤。
- 信号量显著下降（均衡档保留约 6~7% 买点），这是过滤的**预期代价**。

## 3. 验收标准

- [x] `macd-box-v2` 注册进 loader（`is_builtin` 为真、`get_strategy` 返回 bt.Strategy 子类）
- [x] 注册进选股器（`supported_strategies()` 含 `macd-box-v2`）
- [x] 参数默认值三份拷贝一致（`STRATEGY_META` / `Strategy.params` / loader `default_params`）
- [x] v2 继承 v1 全部参数名且默认值相同
- [x] `_buy_filter_ok` 边界：数据不足 / 量能不足 / 位置过高 / 两项都关闭 → 全通过
- [x] 两条件为 AND（量能满足但位置过高 → 拒绝）
- [x] 选股契约面：数据不足与横盘不误报；v2 命中数 ≤ v1（只减不增）
- [x] 前端策略页可选 `macd-box-v2`，参数面板出现 2 个新控件
- [x] `MAIN_CHART_MARK_STRATEGIES` / `BOX_STRATEGIES` 登记（否则 K 线 B/S 静默为空）
- [x] 类型检查 + pytest（1935 passed）+ vitest 全绿；**v1 的既有测试不受影响**
- [x] spec 状态对账：`spec/README.md` 索引已更新

## 4. 实现锚点

- 实现：`client/domain/strategies/macd_box_v2.py`（`STRATEGY_META` / `Strategy` /
  `detect_pin_bars` / `scan_recent_buy` / `_buy_filter_ok`）
- 注册：`client/services/strategy_loader.py`（`_BUILTIN_METAS` + `_BUILTIN_MODULE_MAP`）
- 选股：`client/services/strategy_scanner.py`（`@register_scanner("macd-box-v2")`）
- 图表：`client/services/backtrader_engine.py::_chart_annotations`（按 key 分派）
- 前端：`pages/strategy/constants.ts`（`BOX_STRATEGIES`）、`BacktestPanel.vue`、
  `KlineSignalChart.vue`、`StrategyPage.vue`
- 测试：`tests/test_macd_box_v2.py`（19 例）、`tests/test_tools_strategy_file_coverage.py`（策略数 11→12）
- 前端测试：`pages/strategy/__tests__/{constants,BacktestPanel}.test.ts`
- 依据：`docs/2026-09-29-macd-box买卖点质量研究.md`；实验代码 `demo/macd_box_timing/`

## 5. 兼容性影响

- **新增策略 key**：策略总数 11 → 12（`test_tools_strategy_file_coverage.py` 守卫已同步）。
- **`backtrader_engine._chart_annotations`**：新增 `strategy_key` 参数（有默认值 `""`），
  v1 及所有其他策略走原路径，行为不变。
- **v1 完全不受影响**：v2 是独立模块，仅 import v1 的纯函数（不改动它们）。
- **副作用（预期内）**：v2 注册进 loader 后，`trade_plan._collect_strategy_signals`
  会遍历 `list_strategies()` 自动也跑 v2 → 持仓计划的操作建议会多一路信号。
- **弃用**：无。

## 6. 效果验证（与"信号质量"的区分）

研究证明的是**信号点的前瞻收益**提升（+1.107% → +4.953%）。
**实际回测效果另测**（回测含 T+1 撮合、持有到卖点、手续费，与研究口径不同）。

**600 只股票实测**（`demo/macd_box_timing/compare.py`，仅策略 key 不同）：

| 指标 | v1 | v2 | 变化 |
|---|---:|---:|---|
| 买入信号数 | 17,241 | 1,012 | -94% |
| 成交笔数 | 5,660 | 723 | -87% |
| 胜率% | 52.9 | **59.2** | +6.3pp |
| 盈亏比 | 1.21 | **1.55** | +28% |
| 均单笔收益（元） | 1,575 | **4,080** | +159% |
| 均最大回撤% | 38.0 | **12.3** | 降至 1/3 |
| 净利合计（元） | 8,914,463 | 2,949,955 | **-67%** |

**结论**：**单笔质量与风险特征全面改善，但总收益下降** —— 信号少 94%，
机会减少的幅度超过单笔提升幅度。这是"质量 vs 数量"的取舍。

> **口径不可混比**：§1 的 +4.953% 是固定持有 10 日，回测是持有到卖点（卖点未过滤，
> v2 买点稀疏后持有期可达数月）。两者量的不是同一件事。
>
> **样本量纪律**：50 只样本时 v2 曾显示"更差"（53 笔交易），系统计噪声 ——
> 小样本不得据此判定策略优劣。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-30 | 初稿并落地：均衡档（量能趋势≥1.2 且 低位≤30）实现为独立策略 `macd-box-v2`；三条链路（回测/图表/选股）同口径；前端收敛为 `BOX_STRATEGIES` 集合 | - |
