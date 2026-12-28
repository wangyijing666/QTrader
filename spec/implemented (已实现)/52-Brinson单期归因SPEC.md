# Brinson 单期归因 SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy / market-data
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §6（P1）

## 1. 背景 / 目标

我方**完全没有业绩归因**：知道赚了多少（`bt.analyzers` 13 项 metrics / 成交流水），但不知道**为什么赚**——是**行业配置**对了，还是**行业内选股**对了？没有这把尺子，策略改进只能靠猜。

本 spec 落地 **BHB 单期三因子归因**（配置 / 选股 / 交互），并把我方数据现实写进契约：

| 参考项目做法 | 我方现实（实测） | 本 spec 的选择 |
|---|---|---|
| 基准 = 沪深300 + 申万一级 31 行业 | **无指数成分数据**；行业映射是 `trade_stock.industry` = **东财 128 个二级行业** | 基准 = **全市场等权**（行业权重=行业有效股票数占比，行业收益=行业内等权平均），显式标注 `benchmark_basis`，不假装是沪深300 |
| 组合侧 = 成交流水（`Wp=行业累计买入占比`、`Rp=行业损益/行业买入`） | **无历史成交流水表**；可用来源：回测 `trades`、QMT `get_deals()`（**仅今日**） | 组合侧按**成交流水口径**实现，trades 结构与我方回测一致；提供 QMT 今日成交适配器 |
| 多期链接（Carino 等） | 参考项目也没有 | **只做单期**，`multi_period=false` 显式声明 |
| 未映射行业塞进"境外/其他"，`Wb=0` → 全进配置效应 | — | **单独列出、不计入三因子**（避免把选股问题误读成配置问题，这是参考项目踩过的坑） |

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 纯函数核心 `client/services/attribution.py::compute_brinson`

```python
compute_brinson(portfolio: dict[str, tuple[float, float]],
                benchmark: dict[str, tuple[float, float]]) -> dict
```

- 输入：`{行业: (权重, 收益)}`，**权重与收益都是小数**（0.15 = 15%）
- **口径（三次迭代后定稿）**：组合**展开到基准的行业全集**——基准里有、组合未持有的行业按**权重 0** 参与计算（收益取基准收益），因此 `ΣWp = ΣWb = 1`，恒等式精确成立。
  - 逐行业（BHB 单期）：`allocation = (Wp - Wb) * Rb`、`selection = Wb * (Rp - Rb)`、`interaction = (Wp - Wb) * (Rp - Rb)`
  - `by_industry` 只保留"组合持有"或"贡献 ≥1e-4"的行业（全集 122 个行业全量输出无意义），另给 `universe_size`
  - 组合中**不在基准里**的行业无法归因 → `unmapped`，此时组合权重按覆盖度归一化（`renormalized=true`）、`scope="partial"`
- 输出：
  ```json
  {"allocation_effect", "selection_effect", "interaction_effect",
   "portfolio_return", "benchmark_return", "total_excess",
   "by_industry": [{"industry","Wp","Wb","Rp","Rb",
                    "allocation","selection","interaction","total"}],
   "industries": 12, "portfolio_weight_sum": 1.0, "benchmark_weight_sum": 1.0,
   "unmapped": [{"industry","Wp","Rp","cost"}],     // 无基准的行业：单独列出
   "identity_gap": 1e-9,                            // 恒等式残差（自检用）
   "note": "BHB 单期三因子；未映射行业不计入三因子…"}
  ```
- **实测教训（两次返工，务必保留）**：
  1. **只把未映射行业从因子侧剔除、不做处理** → 恒等式残差 **6.3%**（= 基准收益量级），结论无法自证；
  2. **把组合与基准都归一化到交集** → 恒等式成立了，但"100% 押单一行业"的**配置效应恒为 0**，丢掉"超配了多少"这一关键信息（真实案例里应为 -3.14%）。
  最终方案（展开到基准全集）同时满足两者。

- **不变量（有测试）**：
  1. **恒等式**：`allocation + selection + interaction == total_excess`（容差 1e-9）；`total_excess == portfolio_return - benchmark_return`
  2. **未映射隔离**：portfolio 中不存在于 benchmark 的行业（以及 `Wb == 0` 的行业）**不计入三因子**，整条进 `unmapped`，且 `portfolio_return` 仍按其实际权重计入（但在 `note`/`unmapped` 中提示口径影响）
  3. 基准缺失（`benchmark` 空）→ `{"error": "基准为空，无法归因"}`
  4. 权重和为 0 的行业对三因子贡献为 0（不产生 NaN）
  5. 纯函数：不触库、不写文件

### 2.2 基准构建（真实数据）

```python
industry_benchmark(start: str, end: str, min_stocks: int = 5,
                   query_fn=None) -> dict
```

- 行业来源：`trade_stock.industry`（东财二级，实测 128 个）
- 收益来源：`trade_stock_daily` 区间**首末收盘价**（前复权，与 spec 49 口径一致）
- `Rb_ind = 行业内等权平均收益`；`Wb_ind = 行业有效股票数 / 全市场有效股票数`
- **过滤**：区间内有效股票数 < `min_stocks` 的行业**剔除**（避免 1~2 只股票代表一个行业）
- 输出：`{"start","end","industries": {行业: (Wb, Rb)}, "stocks": N, "dropped_industries": [...],
  "benchmark_basis": "market_equal_weight", "note": "基准=全市场等权（无沪深300 成分数据）"}`
- 边界：起始/结束日无数据 → 顺延到区间内最近有数据的日子；区间内无数据 → `error`

### 2.3 组合侧（成交流水口径）

```python
brinson_from_trades(trades: list[dict], start=None, end=None,
                    benchmark=None, industry_of=None, query_fn=None) -> dict
```

- `trades` 项（与我方回测 `ABaseStrategy.trades` 一致）：
  `{stock_code, entry_price, exit_price, qty, pnl, entry_date?, exit_date?}`
- 每只股票：`cost = entry_price * qty`、`ret = pnl / cost`
- 按行业聚合：`Wp_ind = 行业累计成本 / 总成本`、`Rp_ind = 行业损益合计 / 行业成本合计`
- **费用口径显式**：`pnl` 来自 AShareBroker（**已扣佣金/印花税/过户费**）→ 输出 `pnl_basis: "net"`；`note` 写明"含费口径，与归因公式的毛收益口径存在差异，跨口径比较需注意"
- **时间过滤**：给了 `start/end` 时按 `entry_date` 过滤（字符串比较 `YYYYMMDD`）
- 无成交 → `{"error": "无成交记录，无法归因"}`；总成本为 0 → 同上
- 行业映射优先用注入的 `industry_of`，否则查 `trade_stock`

### 2.4 QMT 今日成交适配器

```python
trades_from_qmt_deals(deals: list[dict]) -> list[dict]
```

- 把 `get_deals()` 的成交明细转成 2.3 的 trades 结构；**只覆盖当日成交**（桥接只提供今日），在返回的 `note`/`limitations` 中声明
- 买卖分别成行（无配对持仓期），`pnl` 由 `(price - avg_cost) * qty` 推不出时置 `None` 并在 `unpaired` 中计数

### 2.5 API `client/app/attribution_api.py`

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/local/attribution/brinson` | body：`{trades?, portfolio?, benchmark?, start?, end?}`；给 `trades` 走成交流水口径，给 `portfolio`+`benchmark` 走纯函数口径 |
| GET | `/api/local/attribution/benchmark?start=&end=` | 返回行业基准（行业权重/收益 + 口径声明） |

- 参数缺失 → 400；计算失败 → 200 + `data.error`（与既有 `/optimize` 风格一致）

### 2.6 前端入口

**本 spec 先落算法 + API**；可视化（归因瀑布/行业明细表）随 **盘后复盘页（后续 spec）** 一并交付——避免在没有复盘页承载的情况下先造一个孤立入口。此决策写入 spec，避免被当成遗漏。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 恒等式：三因子之和 == `portfolio_return - benchmark_return`（容差 1e-9），逐行业 `total = allocation+selection+interaction`
- [x] 手工小案例：给定 2 行业已知权重/收益，逐项与手算一致（配置/选股/交互各自可非零）
- [x] 未映射行业**整体**进 `unmapped` 且不参与三因子；`portfolio_weight_sum`/`benchmark_weight_sum` 如实输出
- [x] `benchmark` 为空 → `error`；权重和为 0 的行业不产生 NaN
- [x] `industry_benchmark`：真实库跑通、行业权重和 ≈ 1、`dropped_industries` 记录样本不足的行业、`benchmark_basis="market_equal_weight"`
- [x] `brinson_from_trades`：成交流水口径正确（行业成本占比/行业损益比）；`start/end` 按 `entry_date` 过滤生效；`pnl_basis="net"` 声明存在；无成交/零成本 → `error`
- [x] `trades_from_qmt_deals` 适配器有测试（含买卖方向、缺字段边界）
- [x] API 两端点 200 + 结构；参数缺失 400；失败返回 `data.error`
- [x] 纯函数不触库（源码断言）；全部测试不依赖网络
- [x] 文档已同步（spec 索引 + 报告 §6 状态）

## 4. 风险与前置依赖

- **前置依赖**：`trade_stock`（行业）、`trade_stock_daily`（区间收益）、`db_pool`、回测 `trades` 结构、`qmt_trade_api.get_deals()`
- **风险等级**：中
- **主要风险**：① **基准口径不等于沪深300**（无成分数据）→ 输出 `benchmark_basis` + `note` 明示，结论解读需谨慎；② 未映射/样本不足行业会夸大配置效应（参考项目的坑）→ 一律隔离进 `unmapped`/`dropped_industries`；③ **单期不可加**：跨期把单期效应相加不闭合 → `multi_period=false` 显式声明，多期链接留待后续 spec；④ 含费 vs 毛收益口径混用 → `pnl_basis="net"` 声明
- **缓解措施**：核心为纯函数（注入数据即可测）；DB 查询带 `min_stocks` 过滤与异常兜底
- **预计工作量**：2 人天

## 5. 实现锚点

- 实现：`client/services/attribution.py`（`compute_brinson` / `industry_benchmark` / `brinson_from_trades` / `trades_from_qmt_deals` / `_load_industry_map` / `_period_prices`）
- API：`client/app/attribution_api.py`（`POST /brinson`、`GET /benchmark`）+ `server.py` 注册
- 测试：`tests/test_attribution.py`（33 例 + 1 真实库冒烟；含恒等式/手工对账/未映射隔离/归一化/兜底代码/适配器/API）

### 实测证据（2026-09-23）

**① 行业基准**（2026-06-01~2026-06-30）：122 行业、5178 只有效股票、权重和 **1.000000**、剔除 6 个样本不足行业；
半导体该月区间等权 **+40.32%**、汽车零部件 -9.95%。口径 `market_equal_weight`（明示"非沪深300"）。

**② 真实回测 → 成交流水 → 归因**（平安银行 000001.SZ / ma-crossover / 250 根 / 4 笔成交）：

| 项 | 数值 |
|---|---|
| 配置效应 | **-3.14%**（100% 押在只占市场 **0.82%** 的银行上，错过半导体 +66.96%、元件 +117.76%） |
| 选股效应 | -0.03%（银行行业内选股无贡献） |
| 交互效应 | -4.16%（超配银行 × 银行跑输市场） |
| 组合 / 基准 / 超额 | -1.04% / +6.30% / **-7.34%** |
| 恒等式残差 | **0.00e+00**（精确成立） |
| 覆盖度 / scope | 100% / full（行业全集 122，输出 110 个显著行业） |

**结论可读**："这一年组合主要亏在**行业配置**上（单一行业押注），而非选股。"

- 实现：`client/services/attribution.py`（`compute_brinson` / `industry_benchmark` / `brinson_from_trades` / `trades_from_qmt_deals`）
- API：`client/app/attribution_api.py`（2 端点）+ `server.py` 注册
- 测试：`tests/test_attribution.py`

## 6. 兼容性影响

- **新增**：`client.services.attribution`、`/api/local/attribution/*`（无破坏性变更）
- **不改动**：`bt.analyzers` 13 项 metrics、`/optimize`、`/walk-forward`
- **后续**：前端可视化随盘后复盘页（后续 spec）交付

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §6；按我方数据现实把基准改为全市场等权、未映射行业隔离、只做单期） | - |
