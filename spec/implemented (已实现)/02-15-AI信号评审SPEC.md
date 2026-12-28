# 02-15 AI 信号评审 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent / strategy
- **更新于**：2026-08-12
- **负责人**：Claude

## 1. 背景 / 目标

策略会产生大量机械信号（MACD 金叉 / 九转低九 / 动量上穿…），其中不少是假信号（量能不足、位置过高、形态犹豫）。用户诉求：**不新增策略、不写死 talib 硬过滤规则，而是对单只股票做全 talib 因子计算，策略发出信号后由 AI 结合因子综合判断信号强弱，过滤假信号。**

设计定位：**离线盘后批量评审 + 回测对照展示，不参与实时下单决策**（先用历史数据证明 AI 评审区分度，再谈上生产）。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 评审数据流

```
策略产生信号（历史回测 entry / 任意 buy/sell 信号）
        │
        ▼
① feature_extractor.build_snapshot  ── 该股截至信号日最近 K 线 → talib 全量因子
        │     动量(RSI/ROC/MACD/CCI/MOM/ADX/STOCH/TRIX)
        │     + 趋势(SMA/EMA/BOLL/SAR) + 量能(MFI/OBV/量比/AROON)
        │     + 波动(ATR/STDDEV) + 61 种 CDL 形态 + 关键因子近一年分位
        ▼
② signal_reviewer.review_signal  ── 因子快照 + 信号事件 → LLM 结构化判定
        │     {"verdict": strong/weak/reject, "score": 0~100,
        │      "evidence": [3~5条，引用因子值与分位], "summary"}
        ▼
③ save_review → MySQL `trade_signal_review`（幂等更新）
        ▼
④ review_backtest → 回测对照（baseline 全部交易 vs filtered 仅 strong/weak）
```

### 2.2 因子快照 `feature_extractor.build_snapshot(stock_code, date=None, lookback=120, percentile_window=250)`

返回 dict：

```json
{
  "stock_code": "600519.SH", "date": "2026-08-11",
  "close": 1346.5, "change_pct": -0.17, "trend": "up",
  "factors": {
    "rsi": 61.88, "roc": 2.01, "macd_dif": 0.3, "macd_dea": 0.2,
    "macd_hist": 0.24, "cci": 77.3, "mom": 0.5, "adx": 33.19,
    "stoch_k": 60.0, "trix": 0.1,
    "sma20": 1312.1, "sma60": 1256.8, "ema12": ..., "ema26": ...,
    "bias20": 2.62, "price_vs_sma60": 7.1,
    "boll_upper": ..., "boll_mid": ..., "boll_lower": ..., "boll_width": ...,
    "sar": ..., "mfi": 62.49, "obv": ..., "volume_ratio": 0.7,
    "aroon_up": ..., "aroon_down": ..., "atr": ...,
    "atr_pct": 2.17, "natr": ..., "stddev20": ...
  },
  "percentiles": {"rsi": 88, "macd_hist": 52, "mfi": 80, "volume": 19, ...},
  "patterns": {"吞没形态": 100, "十字星": -100}
}
```

- **数据源**：MySQL `trade_stock_daily`（含真实 volume/amount），确定性计算，无 LLM
- **口径（沿用 02-13）**：输入强制 float64 ndarray；`trend` 按 收盘>SMA20>SMA60=up / 倒序=down / 否则 sideways
- **分位数**：关键因子（rsi/roc/macd_hist/cci/mom/adx/stoch_k/mfi/atr_pct/natr/stddev20/bias20/volume）在近一年窗口中的百分位（0~100 整数，末值相对历史位置）
- **容错**：K 线 <30 根抛 `ValueError`；volume 全 0 时量能因子（mfi/obv）置 `None`；因子 NaN 统一转 `None`

### 2.3 评审 `signal_reviewer.review_signal(signal_event, snapshot, llm_call=...)`

- `signal_event`: `{"strategy_key", "stock_code", "date", "signal"(buy/sell), "price", "reason"}`
- 评审 prompt 注入 5 维度：趋势共振 / 量能配合 / 波动风险 / 形态确认 / 位置安全
- LLM 强制 JSON 输出 `verdict/score/evidence/summary`；`llm_call` 可注入（测试 fake），默认走 agent settings + httpx `/chat/completions`（同 chat_api 链路，`temperature=0.1` 保证可复现）
- 校验：`signal` 非 buy/sell、`verdict` 非 strong/weak/reject、`score` 越界或非数字、`evidence` 缺失 → 抛 `ValueError`（不吞异常）

### 2.4 回测对照 `signal_reviewer.review_backtest(result, llm_call=..., save=True)`

对回测 `trades` 的每笔 **entry（买入信号）**：取信号日因子快照 → 逐笔 LLM 评审 → 落库，产出对照统计：

```json
{
  "strategy_key": "macd-cross", "stock_code": "600519.SH",
  "baseline": {"trade_count": 3, "win_rate": 66.67, "total_pnl_pct": 10.0,
               "avg_pnl_pct": 3.33, "profit_factor": 4.33},
  "filtered":  {"trade_count": 2, "win_rate": 100.0, "total_pnl_pct": 13.0,
                "avg_pnl_pct": 6.5, "profit_factor": null},
  "reviews": [{"signal_date": "20260710", "verdict": "strong", "score": 80,
               "evidence": [...], "summary": "...", "trade_pnl_pct": 8.0}, ...]
}
```

- `baseline` = 全部交易；`filtered` = 仅 `verdict ∈ (strong, weak)` 的交易
- 单笔信号日数据不足（build_snapshot 抛 ValueError）跳过该笔，不中断整体
- `profit_factor` 无穷（无亏损）时返回 `null`

### 2.5 存储 `trade_signal_review`

```sql
CREATE TABLE IF NOT EXISTS trade_signal_review (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL,     -- 策略标识
    stock_code VARCHAR(20) NOT NULL,       -- 股票代码
    signal_date DATE NOT NULL,             -- 信号日期
    side VARCHAR(10) NOT NULL,             -- buy/sell
    price DECIMAL(10,2),                   -- 信号价格
    reason VARCHAR(500),                   -- 策略信号原因
    verdict VARCHAR(20) NOT NULL,          -- strong/weak/reject
    score INT NOT NULL,                    -- 0~100
    evidence TEXT,                         -- JSON 数组（证据链）
    snapshot_json TEXT,                    -- 因子快照存档
    trade_pnl_pct DECIMAL(10,4),           -- 对应交易盈亏（回测对照用）
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_review_sig (strategy_key, stock_code, signal_date, side)
)
```

- 幂等：同 策略+股票+日期+方向 更新 verdict/score/evidence/snapshot 而非重复插入
- 查询：`query_reviews(strategy_key=None, stock_code=None, limit=50)` 按信号日期倒序

### 2.6 AI 工具（工具总数 33 → 35）

| 工具名 | 参数 | 用途 |
|--------|------|------|
| `review_signal` | `stock_code`, `strategy_key`, `signal`(buy/sell), `date`(可选), `price`(可选), `reason`(可选) | 只计算单信号的因子快照、强弱评分和证据，适合回答"这个买点信号强不强" |
| `backtest_review` | `strategy_key`, `stock_code`, `count`(可选), `cash`(可选) | 只计算回测全量与过滤后的对照，适合回答"策略信号经过 AI 过滤后效果如何" |

对话工具不写评审记录。业务服务的独立评审保存流程继续使用原接口。

## 3. 实现锚点

| 模块 | 文件 |
|------|------|
| 因子快照 | `client/services/feature_extractor.py` |
| AI 评审器 | `client/services/signal_reviewer.py` |
| AI 工具 | `client/tools/strategy_tools.py`（`review_signal` / `backtest_review`） |
| 表结构 | `Mysql/QTrader.sql`（`trade_signal_review`） |
| 前端标签 | `client/ui/src/stores/chat.ts`（`review_signal`/`backtest_review`） |

## 4. 验收标准

- [x] `build_snapshot` 返回 25+ 因子 + 13 关键因子分位 + 61 CDL 形态，确定性计算
- [x] `review_signal` 强校验 verdict/score/evidence/side，LLM 输出非法即抛错不兜底
- [x] `review_backtest` 逐笔 entry 信号评审 + baseline/filtered 对照统计
- [x] 落库幂等、可查询；建表 SQL 进 `QTrader.sql`
- [x] 工具注册 35 个，前端 TOOL_LABELS 覆盖
- [x] 测试：`tests/test_feature_extractor.py`（18 例）+ `tests/test_signal_reviewer.py`（22 例）+ `test_ai_tools.py` 新增 9 例

## 5. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-08-12 | 创建：feature_extractor 因子快照（talib 全量 + 分位 + 形态）+ signal_reviewer（LLM 结构化评审 + 回测对照 + MySQL 落库）+ 2 个 AI 工具（35 个） |
