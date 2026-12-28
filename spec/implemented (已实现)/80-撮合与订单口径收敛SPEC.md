# 撮合与订单口径收敛（今昨仓/复合ID/活跃态/pricetick/合约规则）SPEC

- **状态**：implemented
- **领域（feature-domain）**：execution / risk
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

65-SPEC 统一了撮合**费用/涨跌停/停牌/T+1**，但四处口径仍散落或缺失：
1. **T+1 可卖量**：模拟盘 `can_use_qty` 只按"当日买入冻结"处理，没有独立的**今仓/昨仓**模型，挂单冻结量也从不在活跃平仓单上重算（vnpy `converter.py` 的 `PositionHolding` 是现成契约：多/空 × 今/昨 × 冻结六元组 + 冻结量从活跃平仓单重算 `volume − traded`）。
2. **标的/订单唯一键**：`600519`/`600519.SH`/`SH600519` 等格式在各模块漂移。
3. **订单活跃态**：pending/submitted/part-traded 的"活跃"判定各写各的。
4. **价格合法化**：A 股 0.01 tick 取整用浮点（有精度隐患），且规则硬编码在 `order_validation.py`，没有合约元数据真源（vnpy `ContractData.prictick/min_volume` 是数据驱动范式）。

**目标**：四处全部收敛单一真源。

## 2. 契约（对外行为）——落地时逐项"冲突评估"后的收敛范围

### 2.0 评估结论（70-总纲纪律：保留优质方，不为引入而引入）

| 原计划项 | 评估 | 结论 |
|---|---|---|
| 今昨仓拆分 + 冻结量（vnpy converter 契约） | 模拟盘是**即时成交**（无挂单队列），冻结量恒 0；现有 `can_use_qty` + `settle()` 已正确实现 T+1（`can_use_qty` ≡ 昨仓语义，`settle()` ≡ roll） | **保留现有模型**（更简单、已测试、行为不变）；vnpy 的 td/yd + frozen 服务于挂单引擎，待 77-SPEC 条件单引入真实挂单队列时再评估 |
| 订单活跃态单源 `ACTIVE_STATUSES` | vnpy 的 {SUBMITTING, NOTTRADED, PARTTRADED} 是**订单生命周期**常量；QTrader 当前 `order_proposal` 的 pending/confirmed/canceled/failed 是**提案门生命周期**（另一语义），且"待执行订单状态机"尚未实现——现在加常量无消费者 | **暂缓**：随 02-SPEC §2.5 待执行订单状态机一并落地 |
| 合约规则元数据表 `trade_contract_rules` | 现有 `market_service.limit_pct` 是纯函数（板块前缀推导，零依赖、永不过期）；规则表引入采集任务与新鲜度负担，收益边际 | **暂缓**：保留 limit_pct 为真源；待出现真实需要 per-合约参数（如 per-票 pricetick）的需求再立项 |

### 2.1 价格合法化 `round_to_tick(price, tick=0.01, direction="round") -> float`

Decimal 量化（ROUND_HALF_UP/FLOOR/CEILING），规避浮点误差（`0.1+0.2 → 0.3`）；价格 ≤0/不可解析返回 0.0。下单校验与撮合取价共用的价格真源。

### 2.2 订单复合键 `order_key(gateway, orderid) -> "{gateway}.{orderid}"`

vnpy vt_orderid 同构——来源命名空间 + 本地 ID，多通道（qmt/模拟盘/未来实盘）不冲突。

### 2.3 代码规范化双口径边界（评估结论：并存非重复）

`data_source.normalize_stock_code`（**严格**：仅股票/ETF/转债，非法返回空、指数不加后缀）与 `BacktraderEngine._normalize_stock_code`（**宽松**：指数 399001 也加 .SZ，供回测加载）语义不同——强行统一会破坏指数回测。两侧 docstring 已澄清边界 + 回归用例锁定。


- [ ] 今昨仓：当日买入不可卖、次日可卖、`roll_position` 结转正确；冻结量 = 活跃卖单剩余量之和且 clamp 到持仓；开仓单不产生卖出冻结。
- [ ] 与现行语义对照：同数据段模拟盘回放成交结果一致（重构不改行为的对照测试）。
- [ ] `std_symbol` 全格式单测（≥ 8 种输入）；全库无残留的散装格式化（grep 清单归零）。
- [ ] `is_active` 收敛后三处判定一致；`expired` 终态不可逆。
- [ ] `round_to_tick` 边界（12.345→12.34/12.35 方向正确、0.001 tick 扩展）；既有价格校验用例全绿。
- [ ] `trade_contract_rules` 采集任务注册、缺行回落硬编码。
- [ ] 测试：`tests/test_matching_rules.py` 扩展（15 → 25+ 用例）、`tests/test_position_tdy.py` 新增 ≥ 10 用例；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`Mysql/QTrader.sql`、`CLAUDE.md`/`AGENTS.md`。

## 4. 风险与前置依赖

- **前置依赖**：65-SPEC（`matching.py`）、`sim_ledger.py`、`order_validation.py`、`order_proposal.py`、17-SPEC（任务注册表）。
- **风险等级**：中高（动 T+1 与订单状态两处核心语义）。
- **主要风险**：① 今昨仓重构改变模拟盘既有成交（尤其"当日买入再卖出"路径）；② 复合 ID 全库替换的遗漏引入格式不一致 bug。
- **缓解**：重构前先加**现状对照测试**锁行为，再改内部结构；复合 ID 替换以 grep 清单驱动逐处提交；合约规则表采用"回落硬编码"渐进迁移。
- **预计工作量**：3~4 人天。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/sim_ledger.py`（Position 拆分）、`matching.py`（ACTIVE_STATUSES/round_to_tick）、`qmt_utils.py`（std_symbol）、`order_validation.py`
- 测试：`tests/test_matching_rules.py`、`tests/test_position_tdy.py`

## 6. 兼容性影响

- `sim_ledger` 内部结构变化（对外持仓 API 字段不变，新增 `td_bought/yd_volume` 可选字段）；订单状态枚举新增 `expired` 已在 57-SPEC 存在，本次收敛非新增。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：今昨仓冻结量 + 复合 ID + 活跃态 + pricetick/合约规则四项口径收敛 | — |
