# 回测复权口径统一 SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy / market-data
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §5（P1）

## 1. 背景 / 目标

参考项目在 `lib/backtest_data.py:13-16` 留下一段教训：

```
为什么不用 MySQL trade_stock_daily 做回测:
    CASE-A 入库 historically 用过后复权 (back), 库里还混有不复权段,
    回测必须价格连续 + 最新价贴近现价 -> 前复权.
```

并因此把复权口径写进缓存键（`_cache_key` 含口径，"避免改口径后命中旧缓存"）。

**我方实测存在同类隐患**：

| 用途 | 口径 | 证据 |
|---|---|---|
| 日K落库 / 形态雷达 / AI 信号评审 | **前复权 front**（显式传参） | `kline_collector.py:14`、`qmt_quote_api.py:155-156` |
| **回测 / 信号评估 / WS 日K推送 / 详情页K线** | **`follow`（跟随 QMT 终端当前设置）** | `backtrader_engine.py:310` → `qmt_quote_api.py:148` 默认值 |

即：**回测 K 线口径由 QMT 终端设置决定**，不可控、不可复现；换机器/改设置即变，而落库与形态/评审用 front——同一只票在不同模块可能是两个价格序列。

目标：把复权口径收敛为**单一真源常量 + 全链路显式传参 + 缓存键带口径**，使回测/信号/图表/落库四路口径一致且可复现。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 单一真源

`client/services/qmt_quote_api.py` 定义模块级常量：

```python
DIVIDEND_TYPE = "front"   # 全项目分析/回测/落库统一前复权
```

**所有** K 线读取（回测、信号评估、WS 推送、图表、周期聚合、日K采集）都必须以该常量为口径；`dividend_type` 参数仍保留可覆盖（`front|back|none|follow`）以便显式请求其它口径。

### 2.2 默认值变更

`QmtQuoteApi.get_kline(code, period="1d", count=100, dividend_type=DIVIDEND_TYPE)` —— **缺省由 `follow` 改为 `front`**。

- 影响：不显式传参的调用方（详情页 K 线、WS 推送、`_aggregate_from_daily` 的日K回退、形态/评审工具）统一为前复权
- 兼容：需要旧行为可显式传 `dividend_type="follow"`

### 2.3 显式传参（契约可见）

以下调用点**必须显式传** `dividend_type=DIVIDEND_TYPE`（不再依赖默认值，防未来默认值被改动）：

| 文件 | 位置 | 用途 |
|---|---|---|
| `client/services/backtrader_engine.py` | `_load_kline`（含代码补全后的重试） | 回测 |
| `client/services/signal_runner.py` | `_get_cached_kline` | 信号评估（持仓计划） |
| `client/services/market_ws.py` | 两处 `get_kline(code, "1d", 240)` | WS 日K推送 |
| `client/services/kline_collector.py` | 日K采集 `get_batch_kline(..., dividend_type=…)` | 落库（原为字面量 `"front"`，改为引用常量） |

### 2.4 缓存键必须带口径

| 缓存 | 位置 | 键 |
|---|---|---|
| 信号评估 K 线短缓存（TTL 10s） | `signal_runner._kline_cache` | `(code, period, count, dividend_type)` |
| 周/月/季/年聚合缓存（TTL 300s） | `qmt_quote_api._kline_agg_cache` | `(code, period, count, dividend_type)` |

信号评估的短缓存沿用四项键，命中时同时校验行情实例和收盘时间窗口。换源、分钟线跨分钟、日线跨日或跨 15:00 收盘均须重新取数。有效期从请求开始计算，较早发起的慢查询不得覆盖后来取得的更新窗口。详见 64 与 `tests/test_signal_runner.py`。

**不变量**：同 `(code, period, count)` 不同口径**不得互相命中**（改口径后必须重新取数）。

### 2.5 边界

- 分钟级（`period="1m"` 等）口径无实际影响（同日无除权），但仍遵循同一契约
- 多日周期（`1w/1M/1Q/1Y`）由日K聚合，**聚合结果必须继承调用方口径**（不是固定 front）
- `kline_collector` 的落库口径不变（仍 front），改为引用常量以免两处漂移

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `DIVIDEND_TYPE == "front"` 且 `get_kline` 的 `dividend_type` **缺省等于该常量**（有测试读签名）
- [x] 回测 / 信号评估 / WS 推送三处调用**显式传 front**（有测试 mock 数据源，断言 kwargs）
- [x] `kline_collector` 采集口径引用同一常量（无 `"front"` 字面量漂移）
- [x] 两个缓存键都含口径：同 code 不同口径 → 各自取数（不互相命中）；同口径 → 命中缓存
- [x] 多日周期聚合继承调用方口径（传 `back` 时聚合出的日K必须用 `back`）
- [x] 既有测试全绿（后端 **1223 passed / 12 skipped**，含 `test_signal_runner` / `test_backtrader_*` / `test_market_ws*`）
- [x] 文档已同步（spec 索引 + 报告 §5 状态）

## 4. 风险与前置依赖

- **前置依赖**：`qmt_quote_api.get_kline`、`kline_collector`、`signal_runner`、`backtrader_engine`、`market_ws`
- **风险等级**：中（默认值变更影响所有 K 线读取）
- **主要风险**：① 详情页 K 线显示价从"跟随终端"变为前复权，若用户终端原本是不复权，数字会变 → 这是**有意统一**（与落库/形态/评审对齐），并在 spec 记录；② 缓存键变化使旧缓存失效 → 仅影响进程内短缓存（TTL 10s/300s），无持久化影响
- **缓解措施**：显式传参 + 测试锁定；`follow` 仍可显式请求
- **预计工作量**：0.5 人天

## 5. 实现锚点

- 实现：
  - `client/services/qmt_quote_api.py`：`DIVIDEND_TYPE = "front"` 常量、`get_kline(dividend_type=DIVIDEND_TYPE)`、`_aggregate_from_daily(..., dividend_type)` + 聚合缓存键带口径
  - `client/services/data_source.py`：`DataSource.get_kline` / `get_batch_kline` / `_StubSource.get_kline` 增加 `dividend_type` 参数（默认 front）
  - `client/services/backtrader_engine.py::_load_kline`（含补全重试）、`client/services/signal_runner.py::_get_cached_kline`（缓存键含口径）、`client/services/market_ws.py`（两处）、`client/services/kline_collector.py`（引用常量，去掉 `"front"` 字面量）
  - 6 处测试替身的 `get_kline` 签名同步（`tests/test_data_source.py` / `test_perf_dedup.py` / `test_signal_runner.py`×3 / `test_training_api.py`）
- 测试：`tests/test_dividend_consistency.py`（15 例）
- 实测证据（2026-09-23，贵州茅台最近 5 根日K）：

  | 口径 | 收盘价（20260923） | 与落库一致性 |
  |---|---|---|
  | 缺省（修复后 = front） | **1251.24** | ✅ 与 `trade_stock_daily` 逐日完全一致 |
  | 显式 `follow`（修复前缺省） | 1251.24 | 本机终端当前设置恰为前复权，故**今日数值相同** |
  | 显式 `back` | **7893.23** | ❌ 与 front 相差 6.3 倍 |

  **诚实结论**：本机当前 QMT 终端设置就是 front，因此本次修复**不改变今天的任何数字**；
  修复消除的是"口径由外部可变设置支配"这一**不可控/不可复现**风险——一旦终端改为
  不复权/后复权或换机器，回测就会与落库/形态/评审静默分叉（`back` 的 6.3 倍差即是量级）。
- 文档：本 spec；`spec/README.md`；调研报告 §5

## 6. 兼容性影响

- **行为变更**：`get_kline` 缺省口径 `follow → front`（影响详情页 K 线/WS 推送/未显式传参的所有调用）
- **公共 import**：新增 `client.services.qmt_quote_api.DIVIDEND_TYPE`（无破坏）
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿 + 落地（源自调研报告 §5 实测发现）：常量单一真源 + 默认值 follow→front + 分析链路显式传参 + 缓存键含口径；15 例新测试；实测缺省口径已与 	rade_stock_daily 逐日一致 | - |
