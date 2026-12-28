# 多周期K线合成（BarGenerator 契约）SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / strategy
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 目前只有 1 分钟分时与日 K 两级数据：模拟盘历史重演（64-SPEC）用日线信号 + 分时方向门，`intraday_fund_features.py` 各自手写分钟聚合，没有统一的**分钟→X 分钟→小时→日**多周期合成模块。后续要做 5/15/30/60 分钟信号、多周期共振，必须先有单一真源的 K 线合成器。

vnpy `vnpy/trader/utility.py` 的 `BarGenerator`（L173-501）是该领域的成熟契约：三级合成状态机 + 一套防脏数据契约（CHANGELOG 4.5.0 修了三类边界 bug，tests/test_utility.py 18+ 用例）。**目标**：按其**契约**（非代码）实现 QTrader 的纯函数式合成模块，供回测/模拟盘/资金特征共用。

## 2. 契约（对外行为）

### 2.1 模块与接口（`client/services/bar_generator.py`，纯函数式）

```python
def resample_minute_bars(bars_1m: list[dict], window: int) -> list[dict]:
    """1分钟 bar → X 分钟 bar。window ∈ {3,5,6,10,15,20,30,60}，非法值 raise ValueError。
    bar dict: {datetime, open, high, low, close, volume, amount}"""

def resample_daily(bars_1m: list[dict], daily_end: str = "15:00") -> list[dict]:
    """1分钟 bar → 日线。daily_end 收盘时刻收口；datetime 归零到当日 00:00。"""

def merge_minute_window(bars_1m: list[dict], start: str, end: str) -> dict:
    """任意时间窗聚合（资金特征 30/60 分钟窗等场景的通用出口）。"""
```

### 2.2 合成判据（vnpy 契约，逐条落地）

- **X 分钟完成判据**：`(bar.datetime.minute + 1) % window == 0`——因此 window 必须整除 60；窗口 bar 的 datetime 取**窗口首根**分钟 bar 截断。
- **小时线**：分钟 == 59 收口（A 股适配：11:29 收上午口、14:59 收全天口，见 2.4）。
- **日线**：`daily_end` 强制必填（A 股默认 "15:00"），bar 时间 == daily_end 时推入并归零时间。
- **强制推尾 `flush()`**：序列结束/停机时推掉未完成窗口 bar，保证最后一根不丢。

### 2.3 防脏数据契约（vnpy 4.5.0 修复项 + 18-SPEC 占位数据教训）

- 价格 ≤ 0 的脏 bar **丢弃**（对应 vnpy `last_price==0` 丢弃）。
- 量能/成交额用**累计量差分**时 `max(delta, 0)` 防回滚。
- 高低点只吸收"新极值"：`high=max(h1,h2)`、`low=min(l1,l2)`，0/None 不参与。
- open=high=low=close 且 volume=amount=0 的**占位行不参与合成**（直接跳过）。

### 2.4 A 股会话适配

- 上午 9:30-11:30、下午 13:00-15:00；11:30 收的窗口 bar 正常推入（窗口不足也推，标记 `session="am"`）。
- 13:00 后第一根分钟 bar **开启新窗口**（不与上午跨 session 混合）。
- 60 分钟窗口在 A 股实际产出 10:30/11:30/14:00/15:00 四根（docstring 写明）。

### 2.5 实现路线冲突评估（不重复造轮子 + 保留优质方）

- **冲突**：批量聚合用 pandas `resample`（现成、向量化、快）还是照搬 vnpy 逐 bar 状态机（流式、增量）——二选一会顾此失彼。
- **结论**：**双路径合一本模块**——① 批量/历史路径（资金特征、重演切片、未来多周期信号）用 pandas/numpy 向量化；② 模拟盘实时流路径用逐 bar 状态机（`class StreamingBarGen`，`update_bar(bar) -> bar | None`）。两条路径**共用同一套 A 股会话规则函数**（窗口收口判定/占位剔除/量能差分），规则只写一份，批量与流式分别调用——用"同一分时样本两路径产出逐位一致"的对照测试锁定。
- **被收编方**：`intraday_fund_features.py` 现有手写聚合替换为委托本模块（不并存）。

## 3. 验收标准

- [ ] `resample_minute_bars`：window=5/15/30/60 在构造的分时样本上产出正确 OHLCV；窗口 datetime 取首根；非法 window 抛 ValueError。
- [ ] 防脏：价格 0/负、量能回滚、占位行三类脏数据各自用例通过。
- [ ] 跨 session：11:30 与 13:00 边界窗口不混合；60 分钟线产出 A 股四根时刻。
- [ ] `resample_daily`：daily_end 收口 + 时间归零；盘中未收口数据 `flush()` 推尾。
- [x] ~~与 `intraday_fund_features.py` 对照替换~~ **盘点修正（落地时）**：该模块处理的是 240 网格 sparkline 价格序列（资金特征），并无 OHLCV K线聚合——两者是不同数据模型，**不存在重复轮子，无需替换**（若强行收编反而耦合）。原验收项按"冲突评估"纪律撤销。
- [ ] 测试：`tests/test_bar_generator.py` ≥ 15 用例（含跨日、午休、占位、推尾边界）；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`CLAUDE.md`/`AGENTS.md`。

## 4. 风险与前置依赖

- **前置依赖**：`trade_stock_daily`/分钟数据结构、`intraday_fund_features.py`、64-SPEC 历史重演分时窗口。
- **风险等级**：低（纯新增纯函数，唯一动存量是替换 intraday_fund_features 的聚合）。
- **主要风险**：A 股会话边界（午休/集合竞价）与 vnpy 期货场景不同，不能照搬判据全集。
- **缓解**：A 股适配点单独用例锁定；对照测试保证替换不漂移。
- **预计工作量**：1~1.5 人天。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/bar_generator.py`
- 测试：`tests/test_bar_generator.py`

## 6. 兼容性影响

- 纯新增模块；`intraday_fund_features.py`（sparkline 240 网格资金特征）与本模块（OHLCV bar 合成）数据模型不同、互不依赖，保持解耦。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：按 vnpy BarGenerator 契约立 A 股纯函数式合成模块 | — |
| 2026-10-08 | 落地：批量+流式双路径 + 防脏契约 + A股会话适配，22 用例全绿；盘点修正——intraday_fund_features 无 OHLCV 聚合可替换（不同数据模型），撤销该验收项 | — |
