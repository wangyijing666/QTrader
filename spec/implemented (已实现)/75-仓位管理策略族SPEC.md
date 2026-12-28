# 仓位管理策略族 SPEC

- **状态**：implemented（前端 sizing 面板待做）
- **领域（feature-domain）**：strategy / execution
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 的建仓数量目前只有两种口径（65-SPEC `resolve_qty`）：回测 `qty_pct`（固定比例）、模拟盘 `fixed_amount`（固定约 1 万元/笔）。**仓位大小与个股波动、历史胜率、价格位置无关**——高波动的 ST 与低波动的银行股用同一个比例，明显不合理。

abu 把仓位管理独立为**策略族**（`abupy/BetaBu/`）：ATR 仓位（波动反比）、凯利仓位（按胜率/盈亏比算最优比例）、价格位置仓位（低位多买高位少买）+ 全局上限。**目标**：把"仓位管理"从常数升级为**可插拔策略**，纳入 65-SPEC 的数量策略单一入口。

## 2. 契约（对外行为）

### 2.1 数量策略扩展（`client/services/backtrader/sizer.py` + `matching.py`）

`resolve_qty(policy, ...)` 新增三种 policy（与既有 `qty_pct`/`fixed_amount` 并列，均为"策略"而非"口径"）：

| policy | 公式（源自 abu） | 参数 |
|--------|------------------|------|
| ~~atr_position~~ | **盘点修正（落地时）**：既有 `AShareSizer mode="atr"`（海龟单位 = 价值×risk_pct/ATR，02-17）已覆盖"波动反比仓位"语义且更成熟——**不重复实现，跳过**（70-总纲纪律） | 既有参数不变 |
| `kelly_position` | `f = p − (1−p)/b`（p=胜率、b=盈亏比）；比例 = `kelly_scale × f`，clamp 到 `[min_pct, pos_max]`；f≤0 / 输入非法 → `min_pct` 保底 | `kelly_scale=0.5`（半凯利）、`min_pct=5%`、`pos_max=75%` |
| `pt_position` | 价格位置：`pos = (year_high − price) / (year_high − year_low)` ∈ [0,1]（**1 = 贴一年低点**）；比例 = `min_pct + (pos_max − min_pct) × pos`（低位重仓、高位底仓）。**勘误（落地时）**：初稿公式乘 `(1 − pos)` 与"低位多买"意图相反，已随实现修正 | `min_pct=5%`、`pos_max=75%` |

- ATR 基准：`benchmark_atr` 用沪深300 指数日 K 的 ATR/收盘价（数据取自既有指数行情）。
- **整手规则不变**：最终 qty 一律 `floor(qty/100)×100`（复用既有实现）。
- 模拟盘 `fixed_amount` **保留为默认**；三族新策略先在回测可用，模拟盘开放靠 settings 切换。

### 2.2 配置与入口

- `settings.yaml` 新节：
  ```yaml
  sizing:
    mode: qty_pct          # qty_pct | fixed_amount | atr_position | kelly_position | pt_position
    pos_max: 0.75
    base_pct: 0.1
    kelly_scale: 0.5
  ```
- `AShareSizer` 构造时读 `sizing` 节；回测参数面板可覆盖 mode（策略级参数优先于全局）。
- 凯利所需的胜率/盈亏比取数：`trade_backtest_run` 中**同 strategy_key 最近一次**回测的 `metrics_json`；查不到 → 回落 `qty_pct` 并记 `[SIZING]` 日志。

### 2.3 边界与不变量

- 仓位策略只影响**建仓数量**，不影响信号判定、出场族（71）、撮合口径。
- `pos_max` 对所有策略生效（单笔仓位硬上限）；不足 100 股 → 0（不买）。
- 既有 `qty_pct`/`fixed_amount` 数值行为**逐位不变**。

## 3. 验收标准

- [x] kelly/pt 两 policy 数值正确（手算对照 + 整手取整 + 非法输入保底 + 位置钳制）；~~atr_position~~ 按 70-总纲纪律跳过（既有 atr 模式覆盖）
- [x] clamp 生效：极端胜率/极端位置时比例不越 `[min_pct, pos_max]`；凯利 f≤0 回落保底
- [x] 默认（不传 sizing 参数）下：既有回测行为**逐位不变**（fixed 模式回归测试锁定）
- [x] 凯利查无回测记录时（参数未传）回落保底 + 不抛错
- [x] 回测参数面板新增「仓位模式」独立分组（select：fixed/atr/kelly/pt + 7 参数项，非默认值才上抛）+ 组件测试（14 用例）
- [ ] 测试：`tests/test_position_sizing.py` ≥ 14 用例；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`settings.yaml` 注释、`CLAUDE.md`/`AGENTS.md`。

## 4. 风险与前置依赖

- **前置依赖**：65-SPEC（`resolve_qty` 单一入口）、`AShareSizer`、73-SPEC（凯利取数依赖回测 metrics 落库；未落地前凯利策略回落 qty_pct）、`app_config.py`。
- **风险等级**：中。
- **主要风险**：凯利公式的输入（历史胜率）滞后且非稳态，可能误导仓位放大。
- **缓解**：半凯利（scale=0.5）+ pos_max 硬顶 + 查无数据回落；spec 明示"凯利仅作仓位参考，非收益承诺"。
- **预计工作量**：1.5~2 人天。**后端已落地（2026-10-08）**：`matching.py`（`kelly_pct`/`pt_pct`/`resolve_qty` kelly/pt 分支）+ `AShareSizer`（mode=kelly/pt + 7 个 sizing 参数）+ 引擎 `sizing_mode` 接线 + `tests/test_position_sizing.py` 14 用例全绿（sizer/matching/engine 回归 61 用例）；前端「仓位模式」分组已落地（BacktestPanel SIZING_SCHEMAS + Drawer sizingSchemas prop，非默认值才上抛）；75 全部验收项完成。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/backtrader/sizer.py`（三策略分支）、`client/services/matching.py`（`resolve_qty` 扩展）
- 测试：`tests/test_position_sizing.py`

## 6. 兼容性影响

- `resolve_qty` 的 `policy` 参数取值域扩展（新增值，既有值不变）；`settings.yaml` 新节向后兼容（缺省 = 现状）。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：ATR/凯利/价格位置三族仓位策略并入数量策略单一入口 | — |
