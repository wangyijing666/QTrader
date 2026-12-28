# 策略系统 Backtrader 化 SPEC

- **状态**：implemented
- **领域**：strategy
- **更新于**：2026-08-06
- **关联**：`02-策略系统SPEC.md`（策略系统主契约）、`02-03-回测引擎Backtrader重构SPEC.md`（已被本 spec 覆盖，归档）
- **决策**：2026-08-06 用户确认——**全系统 Backtrader 化 + 弃 AST 沙箱**

> 本 spec 是策略系统全面 Backtrader 化的总纲：策略格式、加载、信号评估、批量扫描、回测统一由 Backtrader 驱动，evaluate / StrategyCtx / AST 沙箱退役。回测引擎的对外契约见 02-03。

---

## 1. 背景 / 目标

### 1.1 背景与问题（重构前架构，已全部移除）

> 本节描述的是重构前的旧架构。evaluate / StrategyCtx / AST 沙箱 / 桥接器相关代码已全部删除，仅作为重构动机的历史记录保留。

重构前策略系统以 **evaluate 纯函数 + StrategyCtx + AST 沙箱** 为核心：

- 内置策略（macd-box / intraday-t）暴露 `evaluate(data, ctx) -> {"signal","reason"}`
- 回测经**桥接器**把滑动窗口切片喂给 evaluate（`next() → evaluate` 层层嵌套，用户明确反对此形态）
- 信号评估 `signal_runner`、批量扫描 `strategy_scanner` 均依赖 evaluate
- 用户策略经 AST 白名单沙箱执行

问题：策略不是 Backtrader 原生形态，无法直接使用 Backtrader 的指标库 / Broker / 止损止盈 / 多数据源；桥接器每次 next() 全量重算 MACD，性能差；形态与行业标准（Backtrader 教程）脱节。

### 1.2 目标

- 策略**直接写成 `class Strategy(bt.Strategy)`**（Backtrader 原生形态），回测 / 信号评估 / 批量扫描统一由 Backtrader 驱动
- `evaluate`、`StrategyCtx`、AST 沙箱**彻底退役**
- 前端回测面板对外契约（`BacktestResult` 结构）与买卖点标注**保持不变**
- 内置策略的核心形态纯函数（品字形 / 箱体检测）**复用**，不重写算法

---

## 2. 策略新规范（策略即 bt.Strategy 类）

每个策略一个文件，遵循 Backtrader 教程的"三步规范" + 项目扩展：

```python
# strategies/macd_box.py
import backtrader as bt

STRATEGY_META = {
    "name": "MACD 顶部削节箱体与底部承接箱体",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
               "min_bars": 30, "debounce_bars": 8, "box_expiry": 7},
    "params_desc": {"macd_fast": "MACD 快线周期", ...},
    "logic": "红柱品字形跌破箱体下沿卖出; 绿柱品字形放量突破上沿买入",
}

class Strategy(bt.Strategy):
    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("min_bars", 30), ("debounce_bars", 8), ("box_expiry", 7),
        ("signal_only", False),   # 双用途开关, 见 §2.1
    )

    def __init__(self):
        # 声明指标 / 初始化实例状态(去抖、hist 收集)
        self.bt_signals = []          # 信号序列(回测用)
        self.latest_signal = None     # 最新信号(signal_only 用)

    def next(self):
        # 核心交易逻辑: 维护数组 → 调纯函数(品字形/箱体) → 触发 buy/sell
        ...
```

### 2.1 双用途：signal_only

| 用途 | signal_only | next() 行为 | 消费方 |
|------|------------|-------------|--------|
| 回测 | False | `self.buy()` / `self.close()`，Backtrader Broker 撮合 | `backtrader_engine` |
| 信号评估 | True | 记录 `self.latest_signal = {"signal","reason","price"}`，**不下单** | `signal_runner` / `strategy_scanner` |

### 2.2 内置策略核心纯函数复用

macd-box 的 `_find_price_box` / `_check_breakout` / `detect_pin_bars`、indicators 模块的 `macd` 等**基于 numpy 的纯函数保留**，策略类的 `next()` 维护 `close/high/low/hist` 数组并调用它们。算法不重写，只改"被谁调用"。

### 2.3 去抖 / 状态迁移

evaluate 里的 `ctx["_last_buy_date"]` 等去抖状态迁移为策略实例属性（`self._last_buy_date` 等），随策略实例生命周期存在。`StrategyCtx` 退役。

---

## 3. 架构改造

> 下表改造已全部落地。"现状"列指重构前旧架构（相关代码均已删除），"改造后"列即当前实现。

| 模块 | 现状（已移除） | 改造后 |
|------|------|--------|
| `domain/strategies/macd_box.py` / `intraday_t.py` | `evaluate(data, ctx)` 函数 | `class Strategy(bt.Strategy)` + `STRATEGY_META`（纯函数保留复用） |
| `domain/strategies/ctx.py` | `StrategyCtx` | **删除**（状态迁移到策略实例） |
| `services/strategy_loader.py` | AST 沙箱提取 evaluate | importlib 加载内置 `bt.Strategy` 类和元数据。注册完成后才发布全局加载器，冷启动并发请求共用完整目录。保留 `get_meta / list_strategies / is_builtin` 等查询接口。 |
| `services/signal_runner.py` | `evaluate_with_timeout(evaluate_fn, data, ctx)` | 构造 Cerebro 跑策略类 `signal_only=True`，读 `latest_signal` |
| `services/strategy_scanner.py` | 批量调 evaluate | 批量 Backtrader 跑（signal_only），写 `strategy_signals_cache` |
| `services/backtrader_engine.py` | 桥接器（evaluate + aligned/native 撮合） | **直接跑 `bt.Strategy` 类**；撮合由 `AShareBroker` 承担（02-12 兑现 Broker 承诺，弃 aligned 自研撮合）；产出 `BacktestResult`（契约不变） |
| `services/backtester.py` | `_run_legacy`（evaluate 手写撮合） | 全面迁移后**删除**；`run()` 收敛为 BacktraderEngine 单路径 |
| 前端 StrategyPage | 策略代码模板为 evaluate 函数 | 模板改为 `bt.Strategy` 类；回测面板 `btResult` 契约不变 |

### 3.1 信号评估（signal_runner）Backtrader 化

```python
def _run_signal(strategy_cls, kline, meta, params, signal_only=True) -> Optional[dict]:
    cerebro = bt.Cerebro()
    cerebro.addstrategy(strategy_cls, signal_only=True, **params)
    cerebro.adddata(PandasData(df))          # 截至当前的全部 K 线
    strat = cerebro.run(runonce=False)[0]
    return strat.latest_signal               # 最后一根 bar 的信号
```

- 每次评估跑一遍截至当前的 K 线（日线 120 / 分钟 480），取最后信号；频率低（日扫/按需），性能可接受
- 持仓/参数通过策略 `params` 注入（`qty_pct`、`position_pct` 等）

### 3.2 弃沙箱的信任模型

AST 沙箱退役后，内置策略经 importlib 直接加载为 `bt.Strategy` 类。**策略代码可访问系统全部能力**（import 任意模块、读文件、联网）。安全边界从"沙箱拦截"改为"来源信任"（策略仅内置维护）。用户自建/导入策略功能已于 2026-08-07 移除（前端无导入入口，后端无 import/代码编辑/删除 API 与用户目录扫描）。若未来需要面向不可信来源，另行评估（容器隔离等），不在本 spec 范围。

---

## 4. 验收标准

- [x] 内置策略 macd-box / intraday-t 重写为 `bt.Strategy` 类，算法结果与旧 evaluate 一致（同一 K 线信号序列逐条一致）
- [x] 新增内置策略 `ma-crossover`（双均线金叉/死叉，参考 Backtrader 教学案例）：bt.Strategy(CrossOver) + evaluate_signal 快速通道；BacktraderEngine 产出 `ma_data` 快慢线叠加数据，前端 BacktestChart 金叉/死叉交叉点可视化
- [x] 回测直接跑 `bt.Strategy`（不再经 evaluate 桥接），`BacktestResult` 结构与旧实现逐字段一致（信号/trades/metrics/nav/pin 标注）
- [x] `signal_runner` / `strategy_scanner` 用 Backtrader 取信号，产出 Signal 与旧 evaluate 一致
- [x] `evaluate` / `StrategyCtx` / AST 沙箱相关代码与测试已移除
- [x] 前端 StrategyPage：策略代码模板为 `bt.Strategy`，回测面板买卖点标注零回归
- [x] 全量 pytest 绿（策略系统测试重写为 bt.Strategy 形态），类型检查通过
- [x] spec 同步：02-03 更新方向、02-04 迁 implemented、README 索引更新

---

## 5. 实现步骤（分阶段，每阶段系统可用）

| 阶段 | 内容 | 落点 | 状态 |
|------|------|------|------|
| **P1 策略原生 + 回测直跑** | macd-box 迁移为 `bt.Strategy` 类（复用纯函数，`signal_only` 双用途）；`backtrader_engine` 直接跑策略类（去桥接器）；`strategy_loader` 增加 `get_strategy`；`Backtester.run` 分派（有类→新引擎，未迁→legacy）；测试重写为 bt.Strategy 形态 | 策略 + 引擎 + 加载器 | ✅ |
| **P2 信号评估/扫描迁移** | `signal_runner` 用 Backtrader 驱动（signal_only，含持仓注入）；`strategy_scanner` 走 `Strategy.evaluate_signal` 快速通道（~1ms/只，避免逐只构造 Cerebro）；**intraday-t 迁移为 bt.Strategy（含 1m 时间戳修复）** | 服务层 | ✅ |
| **P3 弃沙箱 + 收尾** | 删 `ctx.py` / AST 沙箱 / `_run_legacy` / evaluate；`strategy_loader` 只加载 bt.Strategy 类（importlib，来源信任）；`strategy_api` 弃 AST 验证（简单校验 STRATEGY_META + class Strategy）；signal_runner/scanner/backtester 单轨化 | 全模块 | ✅ |
| **P4 前端 + 文档** | 前端策略代码模板改为 bt.Strategy 类；spec 同步 | 前端 + 测试 | ✅ |

> 已验证：
> - P1：macd-box 的 bt.Strategy 类与旧 evaluate 信号序列 19 条完全一致；BacktraderEngine 直跑 trades 6 笔逐字段一致、期末资金 917,954.89 分毫不差。
> - P2：signal_runner 用 Backtrader 驱动；`evaluate_signal` 与旧 evaluate 一致；**修复 qmt_http_source 1m dates 截断 bug**（保留 14 位时间戳，分钟级唯一索引）；**修复 backtrader_engine _load_kline 硬编码 1d**；intraday-t 迁移为 bt.Strategy。
> - P3：全链路单轨 Backtrader（无 evaluate/StrategyCtx/沙箱），全量测试 446 passed / 12 skipped。
> - P4：前端策略模板 bt.Strategy 类；前端单元测试 58 passed。

---

## 6. 兼容性影响

- **前端回测面板**：`BacktestResult` 契约不变，买卖点标注零回归（核心约束）
- **策略加载器查询接口**：`get_meta / list_strategies / is_builtin / get_evaluate`——`get_evaluate` 退役，其余保留；前端策略库展示不变
- **用户策略格式**：从 `evaluate` 函数改为 `bt.Strategy` 类（破坏性变更，文档同步）
- **依赖**：backtrader 已入 requirements；不再需要沙箱相关测试
- **`_run_legacy`**：已删除（P1 期间保留作对照，P3 移除）

---

## 7. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-06 | 初稿：方向从"回测桥接器复用 evaluate"升级为"全系统 Backtrader 化 + 弃沙箱" | 用户决策 |
| 2026-08-06 | P1 落地：macd-box 迁移为 bt.Strategy 类（复用纯函数）+ STRATEGY_META；strategy_loader 增 get_strategy；backtrader_engine 直接跑策略类（去桥接器，撮合复用 legacy）；Backtester.run 分派；test_backtest_engine 重写为 bt.Strategy 形态；真实数据与 legacy 逐字段一致 | P1 完成 |
| 2026-08-06 | P2 部分落地：signal_runner 用 Backtrader 驱动（signal_only + 持仓注入）；strategy_scanner 走 Strategy.evaluate_signal 快速通道（避免 Backtrader 逐只 ~240ms 性能瓶颈）；evaluate_signal 与旧 evaluate 信号/reason 完全一致；signal_runner/scanner 测试适配（get_strategy=None 走旧路径 + 合法日期） | P2 部分完成 |
| 2026-08-06 | P2 收尾 + P3 落地：intraday-t 迁移为 bt.Strategy（修复 qmt_http 1m dates 截断 + backtrader_engine _load_kline 硬编码 1d）；弃 AST 沙箱（strategy_loader 只加载 bt.Strategy + strategy_api 简单校验）；删 ctx.py / evaluate / _run_legacy；signal_runner/scanner/backtester 单轨化；测试重写（沙箱/evaluate 测试移除），全量 446 passed | P2+P3 完成 |
| 2026-08-06 | P4 落地：前端策略代码模板改为 bt.Strategy 类；前端单元测试 58 passed；spec 迁入 implemented；02-03 归档（桥接器方案被覆盖） | P4 完成，spec 落地 |
| 2026-08-06 | 修复 P3 遗漏：`strategy_api /backtest` 删除 `engine` 透传（Backtester.run 已单轨化、engine 参数已删，残留导致前端回测报 `unexpected keyword argument 'engine'`） | 修复 |
| 2026-08-06 | 文档同步：重构前旧架构（evaluate / StrategyCtx / AST 沙箱 / 桥接器 / _run_legacy）在文中统一标注为"已移除/历史"，验收标准勾选为完成态 | 文档 |
| 2026-08-06 | 新增内置策略 ma-crossover——双均线金叉/死叉（参考 Backtrader 教学案例"1-双均线策略.py"）：STRATEGY_META + bt.Strategy(CrossOver 快线上穿买/下穿卖) + evaluate_signal 快速通道；BacktraderEngine 产出 `ma_data`（快慢线 SMA 序列 + 周期，fast/slow 参数策略通用）；前端 BacktestChart 以快慢线替换默认 MA 并标注金叉/死叉交叉点；test_ma_crossover.py 6 用例，全量 452 passed | 双均线策略 |
| 2026-08-11 | 撮合层兑现 02-12 spec：弃 aligned 自研撮合（`_simulate_trades`/`_calc_metrics`），改 `AShareBroker`（T+1/涨跌停）/`AShareCommission`/`AShareSizer` + bt.analyzers 绩效（metrics 13 项）；策略统一继承 `ABaseStrategy` 真实下单（`_next_logic` + `_signal`），§2.1 承诺的 Backtrader Broker 撮合落地；`evaluate_signal` 快速通道与选股器退役（02-12 详述） | 撮合 bt 原生化 |
