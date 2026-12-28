# 交易特征工程扩充与回测订单落库 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent / strategy
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 的 AI 信号评审（02-15）已有全因子快照（TA-Lib 因子 + 61 CDL 形态 + 近一年分位），但特征视角集中在**技术指标当值**，缺"年度视角"的结构化特征（趋势角度/长期价格分位/波动结构/跳空能量）；同时回测产出的成交记录只落 trades 列表（前端展示），**没有带特征的订单库**——后续 Ump 裁判（74-SPEC）需要"带特征的回测订单"作训练集。

abu 的做法（`abupy/TradeBu/ABuMLFeature.py`）：每笔买卖单成交前构造特征 dict 随单记录，回测结束解包成列——**"回测即训练数据生产"**。**目标**：① 把 abu 五族年度特征移植进 `feature_extractor`；② 回测引擎导出订单时附特征并落 MySQL，形成可累积的训练集。

本地库首次使用时自动创建回测摘要表和订单表。回测摘要和全部平仓订单共用一个事务。回测接口返回已提交的 `run_id`；归档失败时保留回测结果，返回空编号和 `storage_error`。摘要的 `metrics_json.snapshot` 保存原始末日净值与区间，供净值快照按运行编号读取。

## 2. 契约（对外行为）

### 2.1 特征扩充（`client/services/feature_extractor.py`）

`build_snapshot` 新增 `annual` 特征组（全部基于日 K，TA-Lib/numpy 实现，来源 abu `ABuMLFeature.py`）：

| 特征键 | 语义 | abu 来源 |
|--------|------|---------|
| `annual.deg_21/42/60/252` | 对应周期收盘价**线性回归拟合角度**（`np.polyfit` 斜率 → `degrees(arctan(slope))`，归一到 (-90, 90]） | `AbuFeatureDeg` L132 |
| `annual.price_rank_60/90/120/252` | 当前收盘在对应周期高低点间的分位 [0,1] | `AbuFeaturePrice` L184 |
| `annual.wave_w1/w2/w3` | 一年内 3 个 42 日窗口的波动 score（窗口内 std/mean 变异系数） | `AbuFeatureWave` L254 |
| `annual.atr_std` | ATR(14)/收盘价 的标准化波动 | `AbuFeatureAtr` L308 |
| `annual.jump_up_days/jump_up_energy/jump_down_*` | 最近一次向上/向下跳空（缺口 > 1%）：距今天数 + 缺口幅度 | `AbuFeatureJump` L360 |

- 不变量：数据不足的周期对应特征输出 `null`（不抛错、不产出 0 假值）；现有特征组（momentum/trend/volume/volatility/CDL）**逐键不变**。

**重复键盘点前置（不重复造轮子）**：动工前先 dump 现有 `build_snapshot` 全部键——02-15 已含"近一年分位"，若与 `price_rank_252` 语义相同则**沿用现键不新增**，`annual` 组只补缺失周期与缺失族；盘点结论（新增/沿用/不改的键清单）写入实现 PR 描述。

### 2.2 回测订单特征落库（`backtrader_engine.py` + 新存储）

- 新表 `trade_backtest_run`：`id, strategy_key, params_json, start_date, end_date, metrics_json, created_at`。
- 新表 `trade_backtest_order`：`id, run_id FK, stock_code, entry_date, exit_date, entry_price, exit_price, pnl_pct, hold_days, features_json, created_at`——每笔**已平仓**成交一行，`features_json` 为**入场 bar** 的 `build_snapshot` 输出（不重复算，直接序列化）。
- 引擎导出：回测结束后批量落库（`save=True` 默认；`/backtest` 响应回 `run_id`）；特征计算失败降级为 `features_json=null` 且不阻断回测。
- 建表 SQL 增补 `Mysql/QTrader.sql`；入库走 `db_pool` 共享连接。

### 2.3 边界与不变量

- 特征计算是**纯函数**（输入日 K 序列，输出 dict），不访问数据源。
- 回测失败/中断（无平仓单）只落 `trade_backtest_run` 空行或回滚，不产生半批订单行。
- **纪律**：本表只作 AI 评审/统计的训练数据，**不**作为"策略可用性判定"依据（呼应 2026-09-24 纪律）。

## 3. 验收标准

- [ ] 五族特征数值正确：对构造序列手算角度/分位/波动/跳空对照（≥ 5 断言/族）。
- [ ] 数据不足时对应键为 null；既有快照键不变（对照测试锁定）。
- [ ] 回测一次 → `trade_backtest_run` 1 行 + `trade_backtest_order` N 行，features_json 可反序列化为完整快照 dict。
- [ ] 特征计算异常时回测不失败、订单行 features_json=null。
- [ ] 测试：`tests/test_feature_expansion.py` + `tests/test_bt_order_store.py` ≥ 16 用例；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`Mysql/QTrader.sql`、`CLAUDE.md`/`AGENTS.md`。

## 4. 风险与前置依赖

- **前置依赖**：`feature_extractor.build_snapshot`（02-15）、`backtrader_engine.py`、`db_pool.py`、MySQL。
- **风险等级**：低-中。
- **主要风险**：252 日特征在数据尾部（次新股）大量为 null；回测批量落库的写放大。
- **缓解**：null 语义明确（不产假值）；订单落库单事务批量提交。
- **预计工作量**：1.5~2 人天。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/feature_extractor.py`（`_calc_annual`/`_regress_deg`/`_price_rank`/`_wave_cv`/`_jump_features`，`ANNUAL_WINDOW=252`）+ `client/services/backtest_order_store.py`（`save_backtest`）+ `client/app/strategy_api.py`（`/backtest` 返回 `run_id`）+ `Mysql/QTrader.sql`（两张表）
- 测试：`tests/test_feature_expansion.py`（12 用例）+ `tests/test_bt_order_store.py`（7 用例）+ 既有 feature_extractor/signal_reviewer 回归（合计 65 用例全绿）

## 6. 兼容性影响

- `build_snapshot` 返回新增 `annual` 键（新增不破坏）；消费方（signal_reviewer prompt、strategy_matcher）按需消费。
- 新增两张 MySQL 表（`trade_backtest_run`/`trade_backtest_order`），无既有表改动；`/backtest` 响应新增 `run_id` 字段。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：abu 五族年度特征移植 + 回测订单特征落库（74-SPEC 训练集前置） | — |
| 2026-10-08 | 落地：annual 四族（atr_std 按盘点纪律沿用 factors.atr_pct 不新增）+ 回测订单落库 + 19 用例全绿 | — |
