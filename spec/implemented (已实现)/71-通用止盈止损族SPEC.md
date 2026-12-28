# 通用止盈止损族与出场策略 SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 现有 22 个策略的止盈止损**散落在各策略内部**（如 macd-box 自带箱体跌破出场、golden-pit 自带 MA20 生命线），没有统一的、可参数化的出场模块：新策略每写一个就要重写一遍出场逻辑，且各策略出场口径不一（有的用 ATR、有的用固定比例），无法横向比较。

abu 的卖出因子体系（`abupy/FactorSellBu/`）把出场独立成可组合的策略族：N 倍 ATR 止损、单日暴跌止损、利润回撤止盈、N 日到期、N 日跌破——全部由基类统一驱动。**目标**：把这组出场族收编为 `ABaseStrategy` 的通用出场参数，由基类逐 bar 统一执行，**23 个策略皆可挂、默认全关（行为不变）**。

## 2. 契约（对外行为）

### 2.1 新增基类出场参数（`client/domain/strategies/base.py` params）

| 参数 | 类型/默认 | 语义（全部收盘判定，次日由既有撮合语义成交） |
|------|----------|------|
| `stop_loss_atr_n` | float/None（默认 None=关） | **N 倍 ATR 止损**：收盘价 ≤ 买入后任一日起的"入场价 − N×ATR(atr_period)" → 全平 |
| `pre_atr_stop_n` | float/None | **单日暴跌止损**：当日跌幅（昨收→今收）≤ −N×ATR → 全平（防黑天鹅次日继续跌） |
| `close_atr_stop_n` | float/None | **利润回撤止盈**：持有期内最高收盘价回撤 N×ATR 且当前仍有盈利 → 全平（只锁盈、不把浮亏变实亏） |
| `sell_nday` | int/None | **N 日到期**：持有达 N 个交易日 → 全平 |
| `sell_break_n` | int/None | **N 日跌破出场**：收盘价跌破前 N 日最低价 → 全平（趋势跟随式出场；并入自 79 的 abu `ABuFactorSellBreak`） |
| `atr_period` | int/默认 14 | 上述 ATR 族共用的 ATR 周期 |

- 与既有 `exit_levels`（分级出场，02-17）并存：**先执行分级出场（比例平仓），剩余仓位再走本族（全平）**；同一根 bar 内触发多个出场规则时按"止损 > 暴跌 > 回撤止盈 > 跌破 > 到期"优先级只执行最高一个，同 bar 去重（复用 `_exit_levels_done` 模式）。
- **出场不受 `adx_env` 门控**（门控只管开仓，与现状一致）。
- `signal_only=True` 时同样记录 sell 信号（latest_signal + bt_signals），不产生真实订单。

### 2.2 ATR 计算

- 统一用 TA-Lib `ATR`（02-13 已接入，输入 float64 ndarray）；indicator 值逐 bar 缓存（复用 `_adx_cache` 模式），避免重复计算。
- ATR 不足 `atr_period+1` 根 K 线时：相应规则**静默不触发**（预热不足不出信号，呼应 72-SPEC 的 inited 门控）。

### 2.3 边界与不变量

- 出场检查发生在 `_next_logic` **之后**：子类当 bar 产生的买入信号当 bar 不可能同时触发出场（新买仓位从次 bar 起参与出场判定）。
- 分级出场与本族的执行顺序固定，重构不得改动。
- 默认参数全 None：**任何既有策略行为不变**（回测数值逐位一致是验收硬标准）。

## 3. 验收标准

- [ ] `ABaseStrategy` 五个新参数生效：构造参数注入后回测，触发条件逐一命中（用合成 K 线构造单边下跌/暴跌/冲高回落/长期横盘段各一）。
- [ ] 默认参数（全 None）下：22 个既有策略在固定数据段回测结果与改动前**逐位一致**（对照测试锁定）。
- [ ] 同 bar 多规则触发只执行最高优先级一个；分级出场与本族并存时顺序正确。
- [ ] 预热不足（K 线短于 atr_period+1）不触发、不报错。
- [ ] `signal_only` 模式正确记录 sell 信号且不下单。
- [ ] 回测参数面板可配置新参数（前端 BacktestPanel 补参数项 + 组件测试）。
- [ ] 测试：`tests/test_exit_family.py` ≥ 12 用例；既有全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`CLAUDE.md`/`AGENTS.md` 策略系统表。

## 4. 风险与前置依赖

- **前置依赖**：`client/domain/strategies/base.py`、TA-Lib 接入（02-13）、`indicators.py`、回测参数面板 `client/ui/src/pages/strategy/BacktestPanel.vue`。
- **风险等级**：中（触及全部策略基类，但纯增量）。
- **主要风险**：与 `exit_levels` 的执行顺序耦合；MACD 箱体等自带出场逻辑的策略出现"双重出场"语义混乱。
- **缓解**：顺序用对照测试锁死；自带出场的策略默认不启用新参数，文档写明二者关系。
- **预计工作量**：1.5~2 人天。

## 5. 实现锚点（implemented 时填）

- 实现：`client/domain/strategies/base.py`（`_check_exit_family` / `_fire_pre_atr_stop` / `_fire_sell_break` / `_current_atr`；`notify_order` 维护 `_entry_bar_idx`/`_peak_close`）
- 前端：`client/ui/src/pages/strategy/BacktestPanel.vue`（`EXIT_FAMILY_SCHEMAS` + payload 注入）、`BacktestParamsDrawer.vue`（`baseSchemas` 独立分组）
- 测试：`tests/test_exit_family.py`（17 用例）+ `client/ui/src/pages/strategy/__tests__/BacktestPanel.test.ts`（13 用例，含通用出场组 2 例）

## 6. 兼容性影响

- 纯增量参数，默认 None 不改任何既有行为；无公共 API 变化。（实测：策略/引擎/撮合回归 125 用例 + 既有策略测试 28 用例全绿）

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：收编 abu FactorSellBu 五类出场为基类通用参数 | — |
| 2026-10-08 | 落地：基类五出场参数 + 前端通用出场分组 + 17 后端用例/13 前端用例全绿 | — |
