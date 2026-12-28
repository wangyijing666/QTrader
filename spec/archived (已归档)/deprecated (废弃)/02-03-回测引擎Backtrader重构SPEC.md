# 回测引擎 Backtrader 重构 SPEC

- **状态**：planned
- **领域**：strategy
- **更新于**：2026-08-06
- **关联**：`02-策略系统SPEC.md §2.8`（策略回测契约）、`demo/bt_bridge.py`（已验证原型）

> 本 spec 定义"用 Backtrader 事件驱动引擎重构现有回测"的契约、架构与验收标准。
> 核心原则：**对外行为不变、前端标注不变、撮合口径逐字段对齐**。

---

## 1. 背景 / 目标

### 1.1 现状

`client/services/backtester.py` 实现了单股单策略回测：从数据源拉取 K 线 → 滑动窗口逐根评估 `evaluate(step_data, ctx)` → 自研撮合（T+1 / 涨跌停 / 手续费）→ 产出 `BacktestResult`。

现状是**完全手写的回测引擎**：

- 撮合、资金记账、绩效指标全部自研，与行业标准的 Backtrader 事件驱动引擎隔离
- A 股规则（T+1 次日开盘卖、涨跌停不成交、卖出印花税）手写维护，无法复用 Backtrader 的 Broker / Order / Analyzer / 多数据源能力
- 缺滑点建模、止损止盈、参数寻优等标准能力，后续扩展成本高

### 1.2 目标

用 **Backtrader 事件驱动引擎**替换手写撮合与资金记账，**复用现有 evaluate 纯函数**（桥接器模式，不动策略层与 AST 沙箱），使回测获得标准引擎能力，同时保证：

- `POST /api/local/strategy/backtest` 请求 / 响应契约不变
- 前端买卖点标注（`signals / trades / nav / pin_bars / pin_signals / macd_data`）零回归
- 默认撮合口径与现有 backtester **逐字段一致**（信号序列、成交日期价格、pnl、期末资金）

### 1.3 已验证（demo 原型）

`demo/bt_bridge.py` 已通过实证验证可行性（600519.SH / 240 根 / 100 万，macd-box）：

| 验证点 | 现有 backtester | Backtrader 桥接器(aligned) | 结果 |
|---|---|---|---|
| 信号序列 | 19 条 | 19 条 | 完全一致 |
| 撮合成交 | 6 笔 | 6 笔 | 逐字段一致(日期/价格/pnl_pct/hold_days) |
| 期末资金 | 917,954.89 | 917,954.89 | 分毫不差 |
| pin_signals / pin_bars | 27 / 30 | 27 / 30 | 零丢失 |

> 已规避 backtrader 1.9.78 两个坑：`_runonce` 向量化路径 PandasData 兼容 bug（用 `runonce=False` 走事件循环）、策略内部 `_trades` 属性名冲突（自建属性统一 `bt_` 前缀）。

---

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 API 契约（不变）

`POST /api/local/strategy/backtest`（`client/app/strategy_api.py::strategy_backtest`）

- **请求**：`{"strategy_key", "stock_code", "count"(默认240), "cash"(默认100000), "params"(可选), "engine"(可选, 见 §3.4)}`
- **响应**：`{"code": 200, "data": BacktestResult}`；`{"code": 400/500, "error": str}` 错误语义不变

### 2.2 BacktestResult 结构（全部字段保留）

| 字段 | 类型 | 说明 |
|------|------|------|
| `strategy_key` | str | 策略标识 |
| `stock_code` / `stock_name` | str | 标的代码 / 名称 |
| `period` | {start, end, bars} | 回测区间 |
| `params` | dict | 合并后的策略参数 |
| `period_unit` | "1d" / "1m" | 数据周期（策略 timeframe 决定） |
| `signals` | [{date, signal, reason, price}] | 信号序列（evaluate 全部非 hold 输出） |
| `trades` | [{entry_date, entry_price, exit_date, exit_price, side, qty, pnl, pnl_pct, hold_days, reason}] | 撮合成交对 |
| `metrics` | {total_return, total_return_pct, win_rate, trade_count, max_drawdown, sharpe_ratio, avg_hold_days} | 绩效指标 |
| `nav` | [{date, cash, market_value, total}] | 每日净值 |
| `macd_data` | [{date, dif, dea, hist}] | MACD 叠加（前端图表） |
| `macd_signals` | [{date, signal, reason, price, dif, dea, hist}] | MACD 面板信号标注 |
| `pin_bars` | [{date, type, strength, box_high, box_low}] | 品字形箱体标注（macd-box） |
| `pin_signals` | [{date, type, strength, box_center_date}] | 品字形买卖点标注（macd-box） |

### 2.3 撮合规则（aligned 模式，逐字段对齐现状）

| 规则 | 说明 |
|------|------|
| 买入时机 | 信号当日收盘价成交 |
| T+1 卖出 | 卖出信号次日开盘价成交；末根 bar 以收盘价平仓 |
| 涨跌停 | 买入信号当日涨/跌停 → 不买；卖出次日涨/跌停 → 跳过该信号继续持仓 |
| 手续费 | 买入万 1（最低 5 元）；卖出万 1 + 千 1 印花税 |
| 仓位 | 全仓：`qty = floor((cash - 买入费) / price / 100) × 100`，不足一手(100 股)不买 |
| 连续信号 | 已有持仓时忽略后续买入信号 |
| 空仓忽略 | 无持仓时忽略卖出信号 |
| 期末持仓 | 回测结束仍有持仓 → 按最后收盘价平仓（reason 追加"（期末平仓）"） |

### 2.4 不变量 / 边界

- `evaluate(data, ctx)` 纯函数契约不变（仍是 AST 沙箱内执行的策略接口，见 `02-策略系统SPEC.md §2.4`）
- 滑动窗口构造与现状一致：`step_data = {"close": data[:i+1], "open", "high", "low", "volume", "amount", "trade_date"}`，从 bar 0 开始逐根喂入，`min_bars` 由 evaluate 内部处理
- `ctx` 实例跨 bar 复用（macd-box / intraday-t 的去抖状态 `_last_buy_date` 等由 evaluate 内部维护，重构不得改变）
- 前端对 `btResult` 的字段语义假设不变

### 2.5 已知可疑行为（现状锁住 / 重构修正）

| 项 | 现状 | 是否改动 |
|---|---|---|
| `trades[].pnl_pct` | `(exit/entry - 1 - 0.003) × 100`（含 0.3% 费差估算） | 不改，保持一致 |
| `metrics.sharpe_ratio` | 日收益年化 `×√252`，无风险利率 0 | 不改 |
| `nav` 估值 | 每日按持仓 × 收盘价估值 | 不改 |
| 滑点 | 不设（理想情况） | 不改（可选增强，见 §5.1） |
| **`nav` 卖出信号日** | legacy 在卖出信号日**提前平仓**（信号日即显示次日成交后的现金/mv=0）；engine 按真实 T+1 保留持仓市值到次日成交 | **engine 修正**（更符合真实资金流）。仅影响卖出信号日单根 bar 的 `cash/market_value` 分布，`total` 期末资金分毫不差，`max_drawdown/sharpe` 因 nav 差异略有不同 |

> 重构落地后，legacy 的"信号日提前平仓"瑕疵随旧实现删除，engine 的 T+1 正确行为成为新契约（见 §5 步骤 7）。

---

## 3. 架构设计

### 3.1 桥接器模式（复用 evaluate，不迁策略）

```
现有 evaluate 纯函数（沙箱内，不可信）
        ▲                    │ 返回 {"signal","reason"}
        │ 喂滑动窗口切片      ▼
  BridgeStrategy.next() ──► 撮合（aligned / native）
        ▲
        │ bar 驱动
  Cerebro（Backtrader 引擎）◄── PandasData ◄── DataSource.get_kline()
```

- 策略层（`domain/strategies/` 的 evaluate 函数）与 AST 沙箱（`strategy_loader.py`）**完全不动**
- Backtrader 只承担"bar 事件循环 + 策略框架"，信号仍由 evaluate 产生
- 这样沙箱安全边界保持："策略只能输出信号"，不暴露 Backtrader 的 `self.broker / self.buy()/sell()` 给不可信代码

### 3.2 双撮合模式

| 模式 | 行为 | 用途 |
|------|------|------|
| `aligned`（默认） | 手动撮合，复刻 §2.3 规则，产出与现有 backtester 完全一致 | 生产回测、前端展示 |
| `native` | Backtrader 原生 `self.buy()/self.close()`（默认下一 bar 开盘成交） | 研究对照、验证引擎能力 |

- 引擎级参数 `engine_params={"mode": "native"}` 可切换到 native 研究模式
- 生产默认 `aligned`，保证契约稳定

### 3.3 模块划分

新增 `client/services/backtrader_engine.py`：

```python
class BacktraderEngine:
    """Backtrader 事件驱动回测引擎（桥接器模式）

    与 Backtester 同构：run(strategy_key, stock_code, count, cash, params, mode="aligned") -> BacktestResult
    """
    # 内部：load_kline → _build_df → Cerebro 组装 → BridgeStrategy(next 调 evaluate + 撮合)
    #       → 回测后统一计算 macd_data/macd_signals/pin_bars/pin_signals/metrics
```

### 3.4 Backtester 接入（门面保持，内部分发）

`Backtester.run()` 签名保持，新增 `engine` 参数：

```python
def run(self, strategy_key, stock_code, count=240, cash=100000.0,
        params=None, engine="backtrader") -> dict:
    if engine == "legacy":
        return self._run_legacy(...)          # 现有手写实现（仅重构验收对照期保留）
    return BacktraderEngine().run(...)        # 默认：Backtrader 引擎
```

- API 层 `strategy_backtest` 增加 `engine` 透传（可选）
- **`legacy` 生命周期**：仅用于重构验收期逐字段对照，验收通过后从 `Backtester` 删除，`engine` 参数默认即唯一路径
- 前端无需改动（默认走 `aligned`）

---

## 4. 验收标准（做完了 = 全部满足）

- [ ] 同一标的 / 参数（macd-box 日线）：Backtrader 引擎与 legacy 的**信号序列完全一致**（真实数据 19 条一致）
- [ ] `trades` 逐字段一致：entry_date / exit_date / entry_price / exit_price / qty / pnl / pnl_pct / hold_days / reason 全部相等（真实数据 6 笔 + 合成数据用例）
- [ ] `metrics` 除 max_drawdown/sharpe 外一致（由 nav 卖出信号日差异引起，见 §2.5）；**期末资金分毫不差**（917,954.89）
- [ ] `pin_signals / pin_bars / macd_data / macd_signals` 与 legacy 完全一致（前端买卖点标注零回归）
- [ ] 前端 StrategyPage 回测面板（K 线买卖点 / MACD 面板 / 信号交易合并表 / 参数设置）无功能回归 —— 待前端人工回归
- [ ] 新增 pytest（合成 K 线 fixture，不依赖真实 QMT）14 用例：信号一致性、撮合规则单测、标注完整性、错误处理
- [ ] 类型检查 + 全量测试绿（当前 487 passed / 12 skipped）；`legacy` 在**分钟线支持后**删除
- [ ] `requirements.txt` 含 backtrader；`02-策略系统SPEC.md §2.8` 回测部分同步更新（待补充引擎说明）

---

## 5. 实现步骤

| 步骤 | 内容 | 落点 | 状态 |
|------|------|------|------|
| 1 | 依赖：`backtrader==1.9.78.123` 加入 `requirements.txt` | 已做 | ✅ |
| 2 | 将 demo 的 BridgeStrategy + aligned/native 撮合搬入 `client/services/backtrader_engine.py`，拆出 `load_kline/_build_df/标注计算` 为模块函数 | `backtrader_engine.py` | ✅ |
| 3 | `Backtester.run()` 加 `engine` 参数，分发到 BacktraderEngine；**1m 分钟线策略（intraday-t）暂走 legacy**（分钟线引擎为后续工作项） | `backtester.py` | ✅ |
| 4 | `strategy_api.py` `/backtest` 请求支持可选 `engine` 透传 | `strategy_api.py` | ✅ |
| 5 | pytest 一致性测试（合成 K 线），逐字段对照 legacy 与 BacktraderEngine | `tests/test_backtest_engine.py`（14 用例） | ✅ |
| 6 | 前端两策略（macd-box / intraday-t）回归验证，确认标注不回归 | 人工 + 测试 | ⏳ 待前端人工回归 |
| 7 | 验收通过后删除 legacy 撮合与 `engine="legacy"` 分支 | `backtester.py` | ⏳ 待分钟线支持后 |
| 8 | 同步 `02-策略系统SPEC.md §2.8` 与 `spec/README.md`；spec 移入 implemented | 文档 | ⏳ 待全量验收 |

> 已验证（真实数据 600519.SH / 240 根 / 100 万）：macd-box 默认引擎走 Backtrader(aligned)，信号 19 条、trades 6 笔逐字段一致、期末资金 917,954.89 分毫不差；intraday-t 自动分派 legacy 正常。

### 5.1 后续增强（非本 spec 验收范围，另行评估）

- 绩效指标补齐：年化收益率 / 卡玛比率 / 盈亏比 / 利润因子 / 基准（买入持有）对比——补在指标计算层，两引擎复用
- 滑点建模：`engine_params.slippage_pct`
- 参数寻优（网格搜索）：基于 `params` 透传 + 引擎循环
- 多标的 / 多周期组合回测

---

## 6. 测试计划（TDD）

新增 `tests/test_backtest_engine.py`（合成 K 线 fixture，避免真实 QMT 依赖）：

| 用例 | 断言 |
|------|------|
| 信号序列一致性 | BacktraderEngine vs legacy 的 signals 列表 == |
| trades 逐字段一致性 | 两引擎 trades 每个字段相等（日期/价格/qty/pnl/pnl_pct/hold_days） |
| 期末资金一致性 | 两引擎 nav 最后一条 total == |
| 前端标注完整性 | pin_signals / pin_bars / macd_data / macd_signals 与 legacy 相等 |
| T+1 卖出 | 卖出信号次日开盘价成交 |
| 涨跌停不成交 | 涨/跌停日买入 / 卖出被跳过 |
| 手续费 | 买入万 1（最低 5 元）+ 卖出印花税千 1 正确扣费 |
| 空仓忽略 / 连续信号 | 无持仓 sell 忽略、持仓中 buy 忽略 |
| 不足一手 | 资金不足以买入 1 手时跳过买入 |

> 现有 `tests/` 回归（`test_backtester*` 如有）不得变红；行为不变约束下更新断言。

---

## 7. 兼容性影响

- **公共 API**：`POST /api/local/strategy/backtest` 契约不变；新增可选 `engine` 参数（向后兼容）
- **公共 import**：`client.services.backtester.Backtester` 路径不变，`run()` 签名向后兼容
- **新增依赖**：`backtrader==1.9.78.123`
- **弃用**：`Backtester._simulate_trades / _calc_metrics` 内部实现随 legacy 删除（无外部依赖）；`engine="legacy"` 仅在验收期临时存在

---

## 8. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-06 | 初稿：基于 demo/bt_bridge.py 实证结论成文 | demo 验证通过 |
| 2026-08-06 | 落地：`BacktraderEngine` 实现（桥接器 + aligned/native）+ `Backtester.run` 引擎分发（1m 走 legacy）+ `/backtest` engine 透传 + `test_backtest_engine.py` 14 用例全绿（487 passed / 12 skipped）；真实数据 macd-box 信号/trades/期末资金与 legacy 逐字段一致 | spec 部分实现 |
