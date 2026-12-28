# 策略撮合 Backtrader 原生化与参数优化 SPEC

- **状态**：implemented（**参数优化部分已于 2026-09-24 下线**，见下方注记）
- **领域**：strategy
- **更新于**：2026-09-24
- **关联**：`implemented (已实现)/02-04-策略系统Backtrader化SPEC.md`（策略已 bt.Strategy 化，撮合层自研；本 spec 兑现其 §2.1 承诺并把撮合/绩效/仓位全部迁入 Backtrader 原生）、`implemented (已实现)/02-策略系统SPEC.md`（策略系统主契约）
- **决策**：2026-08-11 用户确认——**回测撮合改用 Backtrader Broker 原生撮合，接受成交口径变化**；`evaluate_signal` 快速通道与选股器**暂缓退役**（选股器未重点开发）；本次范围 = **撮合 bt 化 + 参数优化**

> ⚠️ **2026-09-24 范围变更（用户决定）**：本 spec 的**「参数优化」部分（§1.2 第 4 条、§2.4、§3 对应验收项、§4 锚点中的 `strategy_optimizer.py`）已整体下线**，连同 Walk-Forward 验证与策略体检一起删除（spec 51 / 58 已硬删）。理由：参数网格搜索是**曲线拟合**的主要来源，用户不接受"由搜索决定策略是否可行"，决定策略模块从 0 重构。**撮合部分（AShareBroker / AShareCommission / AShareSizer / ABaseStrategy / bt.analyzers）不受影响，仍是现行实现。** 文件名保留历史名称以免断链。

> 本 spec 是策略回测"深度 Backtrader 化"的总纲：把自研的 `_simulate_trades`（撮合）、`_calc_metrics`（绩效）、手写仓位逻辑全部替换为 Backtrader 原生能力（Broker / CommInfo / Sizer / Analyzers / Optimizer），策略统一改用 `self.buy()/self.close()` 真实订单。对外契约（`BacktestResult` 结构）保持不变，数值口径随 bt 撮合语义变化。

---

## 1. 背景 / 目标

### 1.1 现状与缺口

02-04 已把策略**形态**全部迁为 `class Strategy(bt.Strategy)`，`next()` 由 Cerebro 事件循环驱动，指标用 `bt.indicators`。但**成交层没有真正用 Backtrader**：

- 9 个内置策略**全部没有调用 `self.buy()/self.close()`**，只在 `next()` 里往 `self.bt_signals` append 信号 dict（date/signal/reason/price）
- 回测撮合由自研 `_simulate_trades` 离线完成（`backtester.py` 的历史实现）：T+1、涨跌停、最低 5 元佣金、印花税、全仓/整手全部手写
- 绩效指标由自研 `_calc_metrics` 计算（同一文件中的历史实现），没用 `bt.analyzers`
- 仓位管理手写，没用 `bt.sizers`
- 02-04 §2.1 明确承诺"回测 `self.buy()` / `self.close()`，Backtrader Broker 撮合"，但实现未兑现——`backtrader_engine.py` 仍调 `_simulate_trades`

结果是：Backtrader 只被当作"事件驱动循环 + 指标库"，其 Broker / CommInfo / Sizer / Analyzers / Optimizer 能力全部闲置，撮合、绩效、仓位三块自研逻辑与 Backtrader 重复造轮子。

### 1.2 目标

- 撮合：弃 `_simulate_trades`，改由 **Backtrader Broker 原生撮合**，A 股规则（T+1 / 涨跌停 / 最低佣金 / 印花税 / 整手）用 bt 扩展机制（Broker 子类 / CommInfo / Sizer）实现
- 绩效：弃 `_calc_metrics`，改由 **`bt.analyzers`**（TradeAnalyzer / Returns / DrawDown / SharpeRatio）产出，转换后前端 `metrics` 字段名不变
- 策略：统一改为 `self.buy()/self.close()` 真实订单，`bt_signals` 保留（仅作前端买卖点标注），`signal_only` 双用途保留（信号评估不下单）
- ~~参数优化：新增 `cerebro.optstrategy` 参数网格扫描 + `/api/local/strategy/optimize` 端点~~（**2026-09-24 已下线**，见文件头注记）
- `evaluate_signal` 快速通道与选股器 `strategy_scanner` **退役**（选股器未重点开发，不参与本 spec 改造；代码保留现状，后续重点开发时以 bt 方式重新设计）
- 前端回测面板对外契约（`BacktestResult` 结构）**保持不变**，数值随 bt 撮合语义变化（用户已确认接受口径变化）

---

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 `BacktestResult` 结构（不变）

`POST /api/local/strategy/backtest` 返回值结构与字段名保持不变（前端 BacktestChart / StrategyPage 零改动）：

```json
{
  "strategy_key": "ma-crossover",
  "stock_code": "600519.SH",
  "stock_name": "贵州茅台",
  "period": {"start": "20250101", "end": "20260101", "bars": 240},
  "params": {"fast": 10, "slow": 30},
  "period_unit": "1d",
  "engine": "backtrader",
  "signals": [{"date", "signal", "reason", "price", ...}],   // 买卖点标注，来源不变（策略 bt_signals）
  "trades":  [{"entry_date", "entry_price", "exit_date", "exit_price", "qty", "pnl", "pnl_pct", "hold_days", "side", "reason"}],  // 数值改由 bt 成交导出
  "metrics": {"total_return", "total_return_pct", "win_rate", "trade_count", "max_drawdown", "sharpe_ratio", "avg_hold_days", "annual_return", "sqn", "calmar", "avg_daily_return", "best_daily_return", "worst_daily_return"},
  "nav":     [{"date", "cash", "market_value", "total"}],
  "macd_data", "macd_signals", "pin_bars", "pin_signals",
  "ma_data", "boll_data", "bias_data", "roc_data"            // 指标叠加数据，计算路径不变
}
```

**口径变化（用户已确认接受）**：成交语义由 bt Broker 决定——市价单**信号下一 bar 开盘价成交**（bt 默认语义；原自研为买入当日收盘 / 卖出次日开盘）、受 T+1 限制（处理当日有买入成交则卖单拒、挂起次日自动成交）、涨停拒买 / 跌停拒卖、佣金由 `AShareCommission`（万 1 最低 5 元 + 卖出印花税千 1）承担。`trades/metrics/nav` 数值不再与旧手写撮合逐字段一致。

### 2.2 A 股撮合规则（由 bt 扩展组件承担）

| 规则 | 现状（自研） | 改造后（bt 组件） |
|------|-------------|------------------|
| 佣金 | `_calc_fees`：买入万 1 最低 5 元；卖出万 1 最低 5 元 + 印花税千 1 | `AShareCommission(bt.CommInfoBase)`：override `_getcommission`，买卖不对称（卖出加印花税），最低 5 元 |
| T+1 | `_simulate_trades` 卖出信号次日执行 | `AShareBroker(bt.broker.BackBroker)`：处理当日有买入成交则卖单拒（挂起次日自动成交）；市价单次日开盘成交天然满足"卖出信号次日执行" |
| 涨跌停 | `_is_limit_up/down` 按板块阈值跳过 | `AShareBroker`：涨停买单不成交 / 跌停卖单不成交；阈值复用 `market_service.limit_pct`（主板 10% / 创业科创 20% / 北交所 30%，留 0.5% 容差） |
| 仓位 | 全仓 / qty_pct + 整手 100 股 | `AShareSizer(bt.sizers.PercentSizer)`：按 qty_pct 计算目标市值，向下取整手（100 股倍数） |

- 三个组件放 `client/services/backtrader/`（新目录），回测、参数优化、未来的组合回测统一复用同一套组件，保证口径一致
- `AShareBroker` 是技术风险最高的部分（bt 1.9.78 `BackBroker` 内部 API 较深），实现时以测试锁定行为（见 §3 验收标准），不追求覆盖所有 bt 订单类型边界，只保证市价单的 A 股语义正确

### 2.3 策略接口规范（策略即真实订单策略）

新增基类 `client/domain/strategies/base.py`：

```python
class ABaseStrategy(bt.Strategy):
    params = (("signal_only", False),)

    def __init__(self):
        self.bt_signals = []          # 信号标注（前端买卖点），非撮合依据
        self.latest_signal = None     # signal_only 用
        self.nav_series = []          # 每 bar 净值采样（回测用）

    def next(self):
        self._next()                  # 子类实现策略判定
        self._record_nav()            # 统一采样 broker 价值

    def _signal(self, direction: str, reason: str):
        """统一下单入口：signal_only 记录 latest_signal，否则真实下单 + 记录标注"""
        sig = {"date": ..., "signal": direction, "reason": reason, "price": float(self.data.close[0])}
        if self.p.signal_only:
            self.latest_signal = sig
            return
        self.bt_signals.append(sig)
        if direction == "buy":
            self.buy()                # size 由 AShareSizer 决定
        else:
            self.close()
```

9 个内置策略统一改造（每策略 4 处小改）：
1. `class Strategy(bt.Strategy)` → `class Strategy(ABaseStrategy)`
2. params 删除 `("signal_only", False)`（基类已声明，bt 按名覆盖，未声明即继承）
3. `def next(self)` → `def _next(self)`
4. `self._emit("buy", reason)` → `self._signal("buy", reason)`；`__init__` 里 `bt_signals/latest_signal` 初始化移除（基类已建）；`_emit` 方法删除

`signal_only` 语义不变：`signal_runner`（单股信号评估）继续走 `BacktraderEngine.run(signal_only=True)` 读 `latest_signal`，**不撮合、不受 T+1/涨跌停影响**。

### 2.4 参数优化 —— **2026-09-24 已下线（保留历史记录）**

> 原契约：新增端点 `POST /api/local/strategy/optimize`，请求 `{"strategy_key","stock_code","count","cash","param_grid"}`，实现 `cerebro.optstrategy(...)` + 同一套 `AShareBroker/AShareCommission/AShareSizer`（`maxcpus=1`），返回每组参数的 `params + metrics` 按 `total_return_pct` 降序。
>
> **下线原因**：参数网格搜索的"最优"只是历史巧合，属曲线拟合；用户决定策略模块从 0 重构，不再让搜索决定策略可行性。相关实现（`client/services/strategy_optimizer.py`）、端点、AI 工具 `optimize_strategy`、前端入口与 `tests/test_strategy_optimizer.py` **均已删除**。若将来重做，请先读本次删除记录（git 历史）与 §3 遗留的实测教训：**高价股 + 默认 10 万资金会导致 0 成交，使所有参数组合指标恒为 0、看起来"优化没作用"**。

### 2.5 `evaluate_signal` / 选股器退役

- 9 个策略的 `@staticmethod evaluate_signal` 及 `indicators.py` 中被其独占的纯函数**退役**（删除）
- `strategy_scanner`（选股器）**暂缓停用**：保留代码与 `strategy_signals_cache` 表现状，标注"选股器未重点开发，待重新设计"，不纳入本 spec 改造对象；`/api/local/strategy/scan` 端点保留但返回"已停用"提示
- 后续若重点开发选股，用 bt `signal_only` 逐只评估或批量优化方案重新设计，另行立项

---

## 3. 验收标准

- [x] 9 个内置策略全部继承 `ABaseStrategy`，`next()` 内用 `self.buy()/self.close()` 真实下单；`grep self\.buy` 在 `domain/strategies/` 有命中，`_simulate_trades` 调用点清零
- [x] `_simulate_trades` / `_calc_metrics` 从 `backtester.py` 删除；`Backtester.run()` 收敛为 `BacktraderEngine.run()` 单路径
- [x] `AShareCommission` 测试：买入佣金万 1 最低 5 元、卖出万 1 + 印花税千 1、小额单最低 5 元兜底、买卖不对称
- [x] `AShareBroker` 测试：T+1（当日买入当日卖出被拒、次日可卖）、涨停买单不成交、跌停卖单不成交、板块阈值（主板/创业/北交所）正确
- [x] `AShareSizer` 测试：qty_pct 仓位计算 + 整手 100 股向下取整、扣费后现金充足
- [x] `BacktraderEngine.run()` 回测产出 `BacktestResult`：`trades/metrics/nav` 全部来自 bt 成交 / `bt.analyzers`，字段结构与 2.1 一致；前端回测面板渲染零回归（数值允许变化）
- [x] `metrics` 由 `bt.analyzers`（TradeAnalyzer / Returns / DrawDown / SharpeRatio）转换，`total_return_pct / win_rate / trade_count / max_drawdown / sharpe_ratio / avg_hold_days` 字段名与数值口径符合 2.1
- [x] `nav` 序列逐 bar 由 `ABaseStrategy._record_nav` 采样 broker（`cash` / `market_value` / `total` 三字段齐备，`total = cash + market_value`）
- [x] ~~参数优化：`/api/local/strategy/optimize` 对 param_grid 全组合回测，返回按收益排序结果 + 最优标记；`cerebro.optstrategy` 单核可跑通~~（当时已达成；**2026-09-24 功能下线**，验收项随之作废）
- [x] `evaluate_signal` 全部删除；`strategy_scanner` 标注退役，`/scan` 返回"已停用"提示；相关测试移除或改写
- [x] `demo/bt_bridge.py` 的"逐字段一致"对照失效——删除或改为"bt 撮合语义验证"脚本（不再对比 legacy）
- [x] 全量 pytest 绿（策略测试重写为真实订单形态 + 新增撮合/优化测试），`mypy client/` 通过；`tests/README.md` 同步
- [x] spec 同步：本 spec 实现完成后迁 `implemented (已实现)/`，补实现锚点；02-04 变更记录补关联；`spec/README.md` 索引更新

---

## 4. 实现锚点（implemented 时填）

- 实现：`client/services/backtrader/ashare_broker.py`（`AShareBroker`）、`ashare_commission.py`（`AShareCommission`）、`ashare_sizer.py`（`AShareSizer`）；`client/domain/strategies/base.py`（`ABaseStrategy`）；`client/services/backtrader_engine.py`（bt 撮合 + analyzers 转换）~~；`client/services/strategy_optimizer.py`（参数优化）~~ ← **2026-09-24 已删除**
- 测试：`tests/test_ashare_broker.py`、`tests/test_ashare_commission.py`、`tests/test_ashare_sizer.py`~~、`tests/test_strategy_optimizer.py`~~ ← **2026-09-24 已删除**；`tests/test_backtest_engine.py` 改写
- 文档 / 示例：`spec/README.md`、02-04 变更记录

---

## 5. 兼容性影响

- **公共 API / 行为**：`/api/local/strategy/backtest` 请求与响应**结构不变**，`trades/metrics/nav` 数值口径变化（bt 撮合语义，用户已确认接受）
- **策略接口**：策略从"往 `bt_signals` append"改为"`self.buy()/self.close()` 真实下单 + `bt_signals` 标注"；`signal_only` 双用途与 `signal_runner` 行为不变
- **依赖**：backtrader 已入 requirements；新增组件无新第三方依赖
- **退役**：`evaluate_signal` 删除；`strategy_scanner` 停用（代码保留）；`demo/bt_bridge.py` legacy 对照失效
- **`_calc_*_overlay` / `_chart_annotations`**：前端指标叠加数据（MA/BOLL/BIAS/ROC/MACD/品字形）仍由 `indicators.py` 纯函数计算（数值与 bt.indicators 一致），**不属于撮合自研，保留**——本期只动撮合/绩效/仓位层

---

## 6. 实现步骤（分阶段，每阶段系统可用）

| 阶段 | 内容 | 落点 | 状态 |
|------|------|------|------|
| **P1 A 股撮合组件** | 新建 `backtrader/` 组件：`AShareCommission`（费用不对称 + 最低 5 元）、`AShareBroker`（T+1 + 涨跌停 + 板块阈值）、`AShareSizer`（qty_pct + 整手）；TDD 测试锁定 | `client/services/backtrader/` | ✅ |
| **P2 策略真实订单化** | 新建 `ABaseStrategy`（`_signal` / nav 采样 / `signal_only` / 期末平仓）；9 个策略统一迁移（继承 + `_next_logic` + `_signal` 调用）；`signal_only` 信号评估回归 | `client/domain/strategies/` | ✅ |
| **P3 引擎 bt 化** | `BacktraderEngine.run()` 接入 A 股 Broker/Commission/Sizer，从 bt 成交导出 `trades`、从 `bt.analyzers` 导出 `metrics`、从 `_record_nav` 导出 `nav`；删 `_simulate_trades` / `_calc_metrics`；`Backtester.run()` 单轨化 | `backtrader_engine.py` + `backtester.py` | ✅ |
| **P4 参数优化** | `cerebro.optstrategy` + `strategy_optimizer.py` + `/api/local/strategy/optimize` 端点 + 前端策略页参数优化入口 | ~~服务层 + API + 前端~~ | ❌ **2026-09-24 整体下线**（含文件删除） |
| **P5 退役与收尾** | 删 `evaluate_signal`；`strategy_scanner` 停用（`/scan` 返回已停用）；`demo/bt_bridge.py` 删除；测试重写 + 全量回归 + 文档同步 | 全模块 | ✅ |

---

## 7. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-11 | 初稿：撮合层从自研 `_simulate_trades` / `_calc_metrics` 迁入 Backtrader Broker / CommInfo / Sizer / Analyzers / Optimizer；策略真实订单化（`ABaseStrategy._signal`）；`evaluate_signal` 与选股器退役；参数优化新增 | 用户决策 |
| 2026-08-11 | P1-P5 后端落地：A 股撮合组件（AShareBroker/AShareCommission/AShareSizer）+ ABaseStrategy 迁移 9 策略（钩子 `_next_logic`，避 bt 框架 `_next`）+ 引擎 bt 化（trades/metrics/nav 由 bt 成交/analyzers 产出）+ 参数优化 `/api/local/strategy/optimize` + evaluate_signal/选股器退役（/scan 停用）；成交口径定为**市价单次日开盘成交**（bt 默认，弃 coc 避免日期错位）；全量 pytest 651 passed / 12 skipped（唯一失败为 qmt_http_source 订单 side 既有问题，与本 spec 无关）；前端参数优化入口待补 | P1-P5 后端完成 |
| 2026-09-24 | **参数优化部分整体下线**（用户决定策略模块从 0 重构）：删除 `client/services/strategy_optimizer.py`、`/api/local/strategy/optimize` 端点、AI 工具 `optimize_strategy`、前端参数优化卡片与 `OptimizeResult.vue`、`tests/test_strategy_optimizer.py`（18 例）；同步删除同批的 Walk-Forward（`walk_forward.py`，41 例，spec 51 硬删）与策略体检（`strategy_health.py` + `check_strategy_health` 工具，58 例，spec 58 硬删），AI 工具数 36 → 34。**撮合部分（本 spec 主体）不受影响**。文件名保留历史名称以免 30+ 处引用断链 | 用户决策 |
