# 统一撮合口径 SPEC

- **状态**：implemented
- **领域（feature-domain）**：execution / strategy
- **更新于**：2026-10-05
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 目前有**两套互不相干的撮合实现**，口径不一致，导致"回测结果 ≠ 模拟盘结果"，也无法让"回测 / 模拟盘实时 / 模拟盘历史回放"三者对齐：

| 维度 | 回测（Backtrader） | 模拟盘（SimLedger） | 一致？ |
|------|-------------------|---------------------|--------|
| 佣金率 | `AShareCommission`：万 2.8（读 settings.yaml） | `SimLedger.calc_fees`：**万 1**（硬编码） | ✗ |
| 过户费 | 有（1e-5，双向） | **无** | ✗ |
| 印花税 | 千 0.5（卖出） | 0.05%（千 0.5，卖出） | ✓ |
| 最低佣金 | 5 元 | 5 元 | ✓ |
| 建仓数量 | `AShareSizer`：qty_pct 比例 | 固定约 1 万元/笔 | 不同规则 |
| 成交价 | 下一根 bar 开盘价 | 外部传入（实时买一/卖一） | 不同取价 |
| T+1 | 可卖 = 持仓 − 当日买入（允许做 T） | `can_use_qty` 冻结/解冻 | 语义近似 |
| 涨跌停 | 有（前收 × 板块阈值，开盘价判定） | **无** | ✗ |
| 停牌 | 有（成交量 0 不成交） | **无** | ✗ |

**目标**：抽出**单一真源撮合契约模块**（费用 / 涨跌停 / 停牌 / T+1 / 数量规则 / 取价策略），让**回测、模拟盘实时、模拟盘历史回放**三处共用同一套口径；各处只在"取价策略/数量策略"上按场景插拔，而不再各写一份。

## 2. 契约（对外行为）

### 2.1 费用 `calc_fees(price, qty, is_sell) -> float`

单一真源，费率一律从 `client/settings.yaml` 的 `trade` 节读取（`app_config.trade_config()`，键：`commission_rate` / `stamp_tax_rate` / `transfer_fee_rate` / `min_commission`）：

- 买入 = `max(额 × 佣金率, 最低佣金) + 额 × 过户费率`
- 卖出 = `max(额 × 佣金率, 最低佣金) + 额 × 过户费率 + 额 × 印花税率`

**行为变化（需声明）**：模拟盘现用"万 1、无过户费"将改为与回测一致（万 2.8、含过户费）；`AShareCommission` 改为委托本函数，数值不变。

### 2.2 涨跌停 / 停牌 `limit_prices(pre_close, code) -> (up, down)` 与停牌判定

- `matching.limit_prices` 按前收 × (1 ± 板块阈值) 计算常规限价，四舍五入到分，距前收至少一档且价格最低为一分。前收为 1.15 元的主板股票，常规上下限为 1.27 元和 1.04 元。常规阈值复用 `market_service.limit_pct`，主板 10%，创业板及科创板 20%，北交所 30%（含 92 开头的代码）。
- 回测、模拟盘、行情服务及行情聚合使用同一个取整函数。行情快照提供完整有效的实际上下限时，模拟盘实时撮合与涨跌停统计采用实际上下限。只有常规板块规则时，不据此判断越过价格限制的特殊交易日。仅靠代码和前收无法还原新股、风险警示、除权等全部历史状态。
- 涨跌停清单与情绪统计按同一盘口判断，盘中触及涨停后回落才统计炸板。历史连板按前收推算的实际限价逐日核对，当天快照只计一次。缺少对应交易日、前收或足够历史时，`consecutive_count=0` 表示无法确认，不计作首板。
- 取整与最小价位规则见[上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)、[深交所交易知识](https://investor.szse.cn/knowledge/stock/deal/t20180801_553961.html)和[北交所交易规则](https://www.bse.cn/jygl_list/200028217.html)。
- 停牌：执行 bar 成交量 = 0 → 不成交。
- 模拟盘撮合前检查涨停拒买、跌停拒卖和停牌不成交。

### 2.3 T+1 可卖量 `sellable_qty(position_qty, today_bought) -> int`

`max(0, 持仓 − 当日买入)`，允许"有底仓做 T"。回测与模拟盘共用同一判定语义。

### 2.4 数量策略（并存，非"不一致"）

建仓数量是**场景化策略**而非口径：
- `qty_pct`（比例，回测默认）：`floor(现金 × pct% / 价 / 100) × 100`
- `amount`（固定金额约 1 万元，模拟盘默认）：`floor(10000 / 价 / 100) × 100`

由 `resolve_qty(mode, price, ...)` 按十进制计算买入预算和每手成本，再向下取整手。该口径也适用于按凯利或价格位置计算的仓位比例。股价 1.09 元时，预算 108.99 元、109 元和 218 元分别可买 0、100 和 200 股。

### 2.5 取价策略（可插拔）

**不强行统一成交价**（场景本质不同），但统一为同一接口 `PricePolicy`：
- `next_open`：回测用（信号 bar 收盘 → 次 bar 开盘成交，无前视）
- `orderbook`：模拟盘实时用（买一/卖一）
- 回退：无盘口/无次 bar 时用最新价/收盘价

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [ ] 新模块单测覆盖：费用（买卖、最低佣金、过户费、印花税）、涨跌停边界（一字板）、停牌、T+1 可卖量、两种数量策略。
- [ ] 回测（`AShareBroker`/`AShareCommission`/`AShareSizer`）改为委托真源后，**既有回测测试全绿**、同一策略同一数据段的成交与费用**数值不变**。
- [ ] 模拟盘（`SimLedger`/`SimEngine`）改用真源费用 + 加涨跌停/停牌检查后，`tests/test_sim_*.py` 全绿（涉及费率的断言按新口径更新）。
- [ ] 回测与模拟盘在**同一策略、同一段历史数据**上，除"取价策略"差异外，费用与 T+1 语义一致（可用一个对照测试锁定）。
- [ ] 文档同步：`spec/README.md`、`CLAUDE.md`/`AGENTS.md`。
- [ ] 无新增第三方依赖；不引入第二套撮合引擎。

## 4. 风险与前置依赖

- **前置依赖**：`client/services/backtrader/{broker,commission,sizer}.py`、`client/services/sim_ledger.py`、`client/services/market_service.py`（`limit_pct`）、`client/services/app_config.py`（`trade_config`）、`client/settings.yaml`。
- **风险等级**：中高（触及回测核心数值）。
- **主要风险**：
  1. 改费用口径会改变模拟盘既有数值（当前无有效历史数据，影响有限）。
  2. 涨跌停/停牌检查加入模拟盘可能"误拒"某些历史成交（这正是要暴露的真实约束）。
  3. 回测 `AShareBroker` 深度耦合 backtrader 内部钩子（`_try_exec_market`/`_execute`），改造需保持 bt 原生行为。
- **缓解**：先抽真源 + 单测锁定，再逐处替换；每替换一处跑对应全量测试；对照测试锁定"回测 vs 模拟盘"口径一致。
- **预计工作量**：2-3 人天。

## 5. 实现锚点（implemented 时填）

- 真源：`client/services/matching.py`（`calc_fees`/`limit_prices`/`is_suspended`/`sellable_qty`/`resolve_qty`/`pick_price` + 数量/取价策略常量）
- 回测委托：`client/services/backtrader/commission.py`（`AShareCommission._getcommission` → `matching.calc_fees`）、`broker.py`（`limit_prices` → 真源）、`sizer.py`（fixed 分支 → `resolve_qty`）
- 模拟盘委托：`client/services/sim_ledger.py`（`calc_fees` 改为真源 re-export、`_buy_qty` → `resolve_qty`）、`client/services/sim_engine.py`（`_fetch_prices` 预计算涨跌停/停牌，`_execute` 撮合前拦截涨停买/跌停卖/停牌）
- `tests/test_matching_rules.py` 覆盖费用对照、半分钱取整、低价边界、北交所代码、实测限价、异常越界和涨跌停连板。模拟盘限价、成交数量和费用见 `tests/test_sim_engine.py` 与 `tests/test_sim_ledger.py`。

## 6. 兼容性影响

- **公共 import / API 路径**：不新增 REST 端点；`SimLedger.calc_fees` 行为变更（费率统一）。
- **数值影响**：模拟盘费率由"万 1 无过户"变为"万 2.8 含过户"；回测数值应不变。
- **弃用**：`SimLedger` 内硬编码费率常量并入真源。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-05 | 初稿（源自 GitHub 调研的"统一撮合口径"方向，对标 Lean 的同源引擎思想） | - |
| 2026-10-05 | 落地：新增 `matching.py` 单一真源；回测 commission/broker/sizer 与模拟盘 sim_ledger/sim_engine 全部委托真源；模拟盘补涨跌停/停牌拦截；15 项真源测试 + 2 项口径对照测试全绿，回测 298 项 / 全量 2011 项无回归 | - |
