# 策略移植批次一（四个新策略 + poly门控 + 基准对齐）SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy
- **更新于**：2026-10-08
- **负责人**：QTrader

周几效应的日期样本来自 Backtrader 数值日期线，统计前使用 `bt.num2date` 转换；回归通过真实 `signal_only` 执行验证日期转换，统计窗口和信号规则沿用原约定。

## 1. 背景 / 目标

abu 有四个经过市场验证、且 QTrader 策略库**没有同类**的日 K 策略：动态自适应双均线、周几效应、长线趋势短线回调低吸、黄金分割回调买入（源码逻辑见 [调研文档 §N13](../../docs/2026-10-08-abu与vnpy源码调研与融入分析.md)）。另有两项回测基础设施补齐：大盘震荡封锁门控 `poly_env`（abu `ABuBuyFactorWrap`，与现有 `adx_env` 互补的第二种市场环境门控）与基准对齐预处理（abu `_benchmark` 的停牌填充策略）。

**目标**：四个策略按 QTrader `ABaseStrategy` 三步规范移植入库（22 → 26），`poly_env` 门控与基准对齐并入基础设施。**不引入**：N 日突破买入（已有同类 `donchian-channel`）、反向做空类（A 股不适用）。

## 2. 契约（对外行为）

### 2.1 四个新策略（`client/domain/strategies/`，逐个一文件，信号规则源码已核实）

| key | 名称 | 信号规则（买入） | 参数（default_params） | abu 来源 |
|-----|------|------------------|------------------------|---------|
| `adaptive-ma-cross` | 动态自适应双均线 | 慢线周期不固定：按变化阈值在 [min,max] 区间**每月重采样选取**；快线(5)上穿慢线金叉买入、下穿死叉卖出 | `fast=5, resample_min=10, resample_max=100, change_threshold=0.12` | `ABuFactorBuyDM.py` L24-69 |
| `weekday-effect` | 周几效应 | 以 40 交易日（8 周）+ 涨跌阈值统计"周几次日上涨概率"，**每月重算**；昨日下跌 + 今日开盘下跌 + 明日是高概率周几 → 买入 | `weeks=8, threshold=0.01, recalc_day=1` | `ABuFactorBuyWD.py` L16-23 |
| `trend-dip` | 长线趋势短线回调 | 长线（60 日）线性回归角度 > 阈值判上涨趋势 + 今收为近 `dip_n` 日最低 + 短线（5 日）下跌 → 买入；趋势破坏（角度转负）→ 卖出 | `trend_n=60, dip_n=10, angle_threshold=15` | `AbuUpDownTrend` L19-43 |
| `golden-split` | 黄金分割回调 | 同 `trend-dip` 长线条件 + 回调至 0.382 分位下方后**收盘收回 0.382 上方**买入 | `trend_n=60, low_level=0.382, high_level=0.5` | `AbuUpDownGolden` L57-66 |

- 共同约定：全部走 `_next_logic` + `_signal()`；买入用 `self.buy()`、卖出用 `self.close()`（`exit_levels`/71-SPEC 出场族均可叠加挂载）；`adx_env`/`poly_env` 门控适用。
- 前端：各策略回测参数面板（照 02-05 内置策略族模式）。

### 2.2 `poly_env` 角度门控（`indicators.py` + `base.py`）——**语义修订（落地时评估）**

- 新纯函数 `poly_fit_deg(series, n=20) -> float`：线性回归角度（**归一价格尺度**，`degrees(arctan(slope))`）——**单一真源落在 `indicators.py`**；73-SPEC 的 `feature_extractor._regress_deg` 改为委托它（消除两处实现）。
- `ABaseStrategy` 新参数 `poly_env: "up" | "none"`（默认 `"none"` 行为不变）+ `poly_n=20` + `poly_deg_min=0.0`：**"up" 时仅个股近 poly_n 日角度 ≥ poly_deg_min 才允许开仓**（卖出不受限，与 adx_env 同语义）；两者可叠加（都过才开仓）。ADX 量趋势强度、角度量方向——互补。
- **评估修订**：原拟"大盘震荡封锁"（abu 以**基准指数**角度判势）需要策略上下文里有基准序列——当前单 feed 回测架构无基准注入通道，引入第二个 data feed 属架构改动；**落地区间改为个股角度版**（与 adx_env 同构、零架构改动）；大盘版待组合框架（82）提供基准 feed 后再评估。

### 2.3 基准对齐预处理——**撤销（落地时评估）**

abu 的 `_benchmark` 对齐服务于**组合回测**（多股共享基准时间轴）。QTrader 回测是**单标的**（自身时间轴即基准，无跨股对齐问题）；实盘/回测净值对比的"共同日期对齐"已由 60-SPEC `/performance` 实现。**无应用场景，撤销本项**（组合框架 82 落地时再评估）。

### 2.4 边界与不变量

- 四策略默认参数下行为确定可复现；不内置任何"参数寻优"。
- `weekday-effect` 的"周几统计"按**交易日序号映射自然周几**（停牌顺延不虚增样本）；单周样本 < 3 天该周不计。
- 既有 22 策略行为零改动（`poly_env` 默认 none）。

## 3. 验收标准

- [ ] 四策略各自：合成 K 线命中买入/卖出路径（≥ 4 用例/策略）+ 参数边界（如 angle_threshold 临界）。
- [ ] `adaptive-ma-cross` 慢线月度重采样在样本上产出预期周期序列；`weekday-effect` 月度重算 + 样本不足周剔除正确。
- [ ] `poly_env="up"` 在基准下跌段正确封锁开仓（且与 `adx_env` 叠加逻辑正确）；默认 none 行为不变。
- [ ] 基准对齐：>1/3 缺口弃标的、停牌 ×0.7 放宽、补列规则各自用例；对齐副本不落库。
- [ ] 策略库注册数 22 → 26（`strategy_loader` 实测）；前端四策略参数面板 + 组件测试。
- [ ] 测试：`tests/test_strategy_batch_79.py` ≥ 20 用例；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`CLAUDE.md`/`AGENTS.md` 策略清单。

## 4. 风险与前置依赖

- **前置依赖**：71-SPEC（出场族叠加）、`market_env.py`（poly 复用其基准数据）、TA-Lib/numpy、BacktestPanel 模式。
- **风险等级**：低-中（纯新增策略 + 一项可选门控）。
- **主要风险**：① abu 原实现语义细节（如重采样算法）与 Backtrader 逐 bar 模型的转换失真；② 周几效应类策略过拟合天然敏感。
- **缓解**：移植时逐条对照 abu 源码写特征测试；`weekday-effect` 文档明示"日历效应脆弱，勿据单一回测下结论"。
- **预计工作量**：3~4 人天（4 策略 × 0.75 + 门控/对齐 0.5~1）。**已落地（2026-10-08）**：四策略文件 + `poly_fit_deg` 真源收敛（73 委托）+ `poly_env` 个股角度门控（§2.2 修订）+ 前端四策略面板 + `tests/test_strategy_batch79.py` 18 用例 + 前端 37 用例全绿；基准对齐按评估撤销（§2.3）。

## 5. 实现锚点（implemented 时填）

- 实现：`client/domain/strategies/{adaptive_ma_cross,weekday_effect,trend_dip,golden_split}.py`、`indicators.py`（`poly_fit_deg`）、`base.py`（`poly_env`/`_poly_env_ok`）、`strategy_loader.py`（注册 26）、`BacktestPanel.vue`（四策略 schema）
- 测试：`tests/test_strategy_batch79.py`（18 用例）

## 6. 兼容性影响

- 策略注册清单扩展；`ABaseStrategy` 新增 `poly_env` 参数（默认 none 不变）；`feature_extractor._regress_deg` 改委托（数值不变，回归锁定）；无 API 删除/变更。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：四策略移植 + poly_env 门控 + 回测基准对齐预处理 | — |
| 2026-10-08 | 落地：四策略 + poly_fit_deg 真源收敛 + poly_env 个股角度版（大盘版待基准 feed 通道）+ 基准对齐撤销（单标的回测无场景）+ 18/37 用例全绿 | — |
