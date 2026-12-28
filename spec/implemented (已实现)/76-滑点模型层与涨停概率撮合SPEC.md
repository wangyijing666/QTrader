# 滑点模型层与涨停概率撮合 SPEC

- **状态**：implemented
- **领域（feature-domain）**：execution
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 回测/模拟盘目前**没有滑点建模**：回测一律"次日开盘价成交"，模拟盘"买一/卖一成交"，涨停一律拒绝。真实交易里：① 成交价通常偏离理想价（价差/冲击）；② **涨停板不是绝对买不进**——封板单可能成交也可能排单失败，一刀切拒绝会让回测错过真实可成交的机会、也让模拟盘过于乐观。

abu 的滑点体系（`abupy/SlippageBu/`）：均价带成交（`ABuSlippageBuyMean`）+ **A股涨停板成交概率模型**（`ABuSlippageBuyBase.py` L51-101：封板二项分布抽成交、竞价封板降概率、按概率序列抽成交价）；vnpy paper_account 也有"滑点跳数"参数。**目标**：在 65-SPEC 撮合真源上增加**可插拔滑点层**，默认关闭（行为不变），开启后回测/模拟盘口径一致地更接近真实。

## 2. 契约（对外行为）

### 2.1 滑点模型接口（`client/services/matching.py` 扩展）

```python
class SlippageModel(Protocol):
    def adjust(self, price: float, side: str, bar: dict, pre: SlippageCtx) -> float | None:
        """返回调整后成交价；None = 本 bar 不成交（如概率未中）。pre 携带随机源与状态。"""

MODELS = {"none": NoneModel, "mean_band": MeanBandModel, "limit_up_probability": LimitUpProbModel}
```

| mode | 行为 | 来源 |
|------|------|------|
| `none`（默认） | 恒返回原价——**现状不变** | — |
| `mean_band` | 成交价 = 买入 `min(next_open, (next_high+next_low)/2 + band)`、卖出 `max(next_open, (next_high+next_low)/2 − band)`（对买入方不利方向取整到分）；`band=0` 时即 abu 均值价 | abu `ABuSlippageBuyMean` |
| `limit_up_probability` | 见 2.2 | abu `ABuSlippageBuyBase` L51-101 |

### 2.2 涨停概率模型（对现有"涨停拒买"的可选第二档）

判定与抽取规则（全部可配，abu 同构）：
- 触发面：执行 bar 涨幅 `pct_chg >= limit_pct` 且 `high == close`（封板）。
- 概率：`p = limit_up_deal_chance`（默认 `1.0` = 永远成交，即与现状一致；调低则按**二项分布**抽样是否成交）。
- **竞价封板**（开盘即涨停）：再乘 `0.8`（abu 降 0.2 概率）。
- 抽中成交后：成交价在 `[涨停价 × (1−0.01×k)]` 的概率序列上抽取（排队位置越靠后成交价越差，abu 同构）。
- 跌停对称（`limit_down_deal_chance`），卖出方向同理。
- **随机源可注入**：`SlippageCtx.random`（`random.Random(seed)`）——回测可复现（同 seed 同结果），模拟盘用真随机。

### 2.3 配置与接入点

- `settings.yaml` 新节：
  ```yaml
  slippage:
    mode: none                  # none | mean_band | limit_up_probability
    band_ratio: 0.0005          # mean_band 带宽
    limit_up_deal_chance: 1.0
    limit_down_deal_chance: 1.0
    seed: null                  # 回测复现用
  ```
- 接入：回测 `AShareBroker` 取价后调 `adjust`；模拟盘 `SimEngine` 同样调用（65-SPEC 单一真源原则）。
- **回退**：`limit_up_probability` 模式下"涨停拒买"检查从硬拒绝改为走概率抽取（`mode=none/mean_band` 时保持硬拒绝不变）。

### 2.4 边界与不变量

- 滑点层只改**成交价与可成交性**，不改信号、数量策略、费用（费用按最终成交价重算）。
- `mode=none` 时全链路数值**逐位不变**（对照测试锁定）。
- 一字板（open=high=low=close=涨停）在概率模式下仍可按概率成交（这正是模型的意义），但需 `limit_up_deal_chance < 1` 才体现。

## 3. 验收标准（落地时按盘点修正）

- [x] ~~`mean_band`~~ **盘点修正（落地时）**：回测已有单边比例滑点 `slip_perc`（`AShareBroker` + `slip_open`，六轮 P2-2 修复，settings.yaml `trade.slippage_pct`）——同为"成交价恶化一个量"语义，**保留既有 slip_perc 不新增均值带模型**（70-总纲：不重复造轮子）；既有 `test_ashare_broker.py` TestSlippage 回归锁定
- [x] 概率模型：`chance=1.0` 封板必成交；`chance=0` 必拒；`0<chance<1` 同 seed 可复现 + 30 次统计断言（成交率 ∈ [0.1, 0.55]）
- [x] 竞价封板概率细节：本 Broker 只在开盘成交，`limit_up_chance` 即"竞价封板排到队"的终值（abu 0.8 因子由调用方给值时内含，docstring 已写明）
- [x] 默认 `None`：硬拦截行为不变——`test_ashare_broker.py` + `test_backtest_engine.py` 回归 43 用例全绿
- [x] 被拒订单挂起次日重试为既有语义（测试断言聚焦"封板日当天是否成交"）
- [x] 测试：`tests/test_limit_prob.py` 8 用例（买/卖两向 + 复现 + 统计 + 配置兜底 + 钳制）
- [x] 文档同步：`spec/README.md`、`CLAUDE.md`/`AGENTS.md`

## 4. 风险与前置依赖

- **前置依赖**：65-SPEC `matching.py`、`AShareBroker`、`SimEngine`、`app_config.py`。
- **风险等级**：中高（触及回测核心成交逻辑）。
- **主要风险**：概率成交让回测"变好看了"（把真实中的排队失败变成成交）——模型本意是**双向逼近真实**，参数不当会变成乐观化工具。
- **缓解**：默认 `None` 硬拦截等价现状；文档明示该模式的实验性质；`seed` 可复现保证可审计。
- **预计工作量**：2~2.5 人天。**已落地（2026-10-08）**：`AShareBroker` 增 `limit_up_chance/limit_down_chance/random_seed`；mean_band 按盘点跳过（slip_perc 已覆盖）。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/backtrader/broker.py`（`_chance` + `_prob_fill` + `_try_exec_market` 概率分支 + `__init__` 三参数）
- 测试：`tests/test_limit_prob.py`（8 用例）
- 说明：`SlippageModel` 可插拔层未建——既有 `slip_perc` 已覆盖价格滑点语义，避免双套滑点（评估见 §3 第一条）

## 6. 兼容性影响

- `matching.py` 新增可选层（默认 none 不改变任何既有行为）；`AShareBroker`/`SimEngine` 内部接入，对外 API 不变。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：滑点模型层 + 涨停概率撮合（默认关闭） | — |
