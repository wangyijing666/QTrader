> **状态：deprecated（2026-09-21）** — 该功能已从代码中移除（裁剪非核心模块：选股工作台 / 缠论 / ML 分时 / 海龟策略 / 模拟盘），本文档仅保留设计决策与历史。

# 33-ML 分时策略 × AI 训练营结合 SPEC

> Status: **implemented**
> Created: 2026-08-25
> Updated: 2026-08-25 (实现完成)
> Implemented: 2026-08-25
> Priority: P1
> Actual: 0.5天

## §0 实现记录

### §0.1 实现锚点

| 文件 | 说明 |
|------|------|
| `client/services/intraday_train_signals.py` | 新增：逐根因果预测 + 因果抑制（build_intraday_df / compute_causal_signals / _causal_suppress） |
| `client/app/training_api.py` | `GET /training/ml-sectors`（已训练板块+带名称股票列表+模型版本）、`POST /training/ml-signals`（逐根因果参考信号） |
| `client/services/qmt_http_source.py` | `get_intraday_by_date` 补传出 high/low（原分钟数据本有，之前丢弃） |
| `client/ui/src/api/training.ts` | `IntradayReplayData` 加 highs/lows；新增 `MlSectorInfo`/`MlSignal` 类型、`getMlSectors`/`getMlSignals` |
| `client/ui/src/components/training/IntradayReplay.vue` | 控制条（ML勾选+板块下拉）/ 板块内随机抽股+重试 / **真·逐根实时**（/ml-bar）/ seek 区间回算（/ml-signals-upto）/ 参考信号面板 |
| `tests/test_training_ml_signals.py` | 特征测试 14 例（build_intraday_df 5 + 因果抑制 5 + compute_causal_signals 4） |

### §0.2 已实现功能

- [x] 分时回放工具栏「ML分时参考」勾选 + 板块下拉（只列已训练板块：当前仅电子半导体，白酒/银行有目录无 latest 不显示）
- [x] 勾选后股票只从板块内随机抽（20 只池 + 名称），抽到无该日分时/日K 自动重试（≤5 次）
- [x] 逐根因果预测：第 i 根只用最近 30 根窗口特征（与回测 `_extract_features` 一致），不偷看未来
- [x] 因果抑制：同向间隔 < 5 分钟抑制（只依赖已显示信号，不做位置跳变替换）；方向切换立即显示
- [x] 播放中买卖点逐根实时出现（v2：已按用户要求改为真·逐根，详见 §0.2 播放逐根实时）
- [x] 播放逐根实时（2026-08-25 v2 重构）：取消"开局全量算 + 播放渐显"（总数 0-7 泄露全天信息，
      用户要求"按时间推进预测"）——改为**真·逐根**：播放推进到第 N 根才调 `/ml-bar` 请求该根
      预测（drawn=已揭示序列，响应只有当前根）；seek 调 `/ml-signals-upto` 只算到播放位置；
      前端不持有任何未来信号，计数只显示"已出现 N 个"，全天信号数播放完毕才可知
- [x] 因果抑制移到前端 handleMlSignal（同向间隔 <5 分钟抑制，只依赖已显示信号；方向切换立即显示）
- [x] 播放结束 msg 显示"ML参考共 N 点"（此时才可知全天数量，不算泄露）
- [x] 纯参考：不参与模拟成交/盈亏/成绩存储（training_records 表结构未变）
- [x] 不勾选 ML：完全走原全市场随机玩法（回归不变）
- [x] 后端接口与前端构建验证通过

### §0.3 验证结果

```
pytest tests/test_training_ml_signals.py + 存量训练营/ML 相关 → 30+ passed
前端 vue-tsc --noEmit + vite build 通过
真实数据端到端（Python UTF-8 客户端）：
  v1.0.7（训练集 8 只，窗口 21 根）：
    002409/603678/002957 训练集股 100% 有信号（日均 4~6）；非训练集股 0~10%
    → 用户"好几只股票都无信号"的根因（窗口错位 + 训练集太小）
  v1.0.8（窗口对齐 30 根，训练集 14 只）：非训练股 17~67%
  v1.0.9（普适性：板块池 60 只、训练集 40 只、114836 样本）：
    跨股票留出验证（5 只全新活跃股完全不进训练）AUC=0.952 / ACC=0.875 / F1=0.52
      —— v1.0.8 的 0.9655 是随机行切分的虚高，0.952 才是真实泛化
    未训练股实测（6 天信号率）：
      688072 拓荆/688347 华虹/688432 有研硅 100%（日均 2.7~8.3）
      688041 海光/603986 兆易 50%（日均 1.3~2.3）——不再是 0
    训练股：002409/603678 100%（日均 3.8~4.7）
```

### §0.4 已知限制

1. **逐根因果不做全天段瘦身**：信号是"到点即出"的实时判定，可能出现在真实波谷前/波峰后
   （用户可以接受：这是实时特性；播放完毕可回看全天落点对比）
2. **15 只深市创业板无分钟数据源**（002475 立讯精密/300115 长盈精密等，QMT HTTP 桥
   count=4560/240 均 no_data，非拉取参数问题）——无法进训练集也无法回放（/intraday 无数据）；
   前端标注 trained=false 且可正常提示"数据源无该股分钟数据"
3. **训练/推理窗口一致性（已修复）**：trainer.build_dataset 21 根窗口 → 30 根（MACD 恢复），
   v1.0.8 起训练与推理 `_extract_features`/`compute_causal_signals` 完全一致
4. **跨股票留出与 trained 标注（已验证）**：meta.stocks 只记实际训练股票（holdout 排除），
   ml-sectors trained 精确反映"模型是否见过该股"；前端全池随机抽取不限制
5. **时间特征有效性问题**（32-SPEC 遗留）：`_time_features` 对 DatetimeIndex 恒 0，
   两侧一致无泄漏但时间维度未生效
6. **8x 快进可能漏根**：逐根模式每根一次 HTTP 请求（/ml-bar），前端 mlBusy 互斥防堆积，
   8x（375ms/根）时响应若未返回则该根跳过（可接受：快进不追求逐根精确）
7. **seek 语义**：拖动进度条调 /ml-signals-upto 只算到播放位置（因果），跳过根无信号

### §0.5 迭代方向

- [x] 训练/推理窗口对齐（21→30 根）重训 v1.0.8（MACD 特征恢复，修复"好多只无信号"）
- [x] ml-sectors 标注 trained 训练集股票 + 面板原因提示（抽到未训练股透明告知）
- [x] **普适性迭代（2026-08-25）**：60 只板块池（行业 TOP 活跃股）+ 训练集 14→45 只 +
      跨股票留出验证（holdout_stocks：5 只全新活跃股完全不进训练，验证真实泛化）+
      前端恢复**全池随机抽取**（trained 仅标注，不限制抽取——"光抽训练股是过拟合"）
- [ ] 15 只深市创业板无分钟数据源（002475/300115 等，QMT 桥无 1m 数据）——待数据源补覆盖
- [ ] 确认延迟显示（预测买点等已揭示的后续反弹确认后再显示，进一步减少"提前买"）
- [ ] 高频数据（分笔 tick）驱动的逐根特征
- [ ] 成绩记录加 ml_sector 字段，统计"带参考 vs 盲练"成绩差异
- [ ] 播放结束后"用户操作 vs ML 参考点"对照统计（平均价差/重合率）
- [ ] 修复时间特征（DatetimeIndex 的 .hour 取值），重训评估

## §0 概述

### §0.1 背景

AI 训练营分时回放（spec 11）目前是全市场随机股票 + 随机历史交易日，用户靠自己的盘感手点买卖、模拟成交。ML 分时策略（spec 32）已按板块训练出模型（当前电子半导体 v1.0.7），能在分钟级识别买卖点。两者结合：在分时回放中可勾选 ML 分时策略，股票锁定为该板块内部股票，播放过程中策略**逐根因果实时给出买卖点**供用户参考，形成"人机对照练习"。

### §0.2 目标

1. **板块锁定**：分时回放勾选 ML 策略后，只从该板块股票池随机抽取训练标的（未训练板块不出现在下拉里）
2. **逐根因果实时买卖点**：播放推进到哪根，该根的 ML 买卖点就在图上出现（预测只用已揭示数据，不等全天、不偷看未来）
3. **少而精准**：同向信号做因果抑制（间隔 < 5 分钟且非更优点 → 不显示），避免"密密麻麻"（沿用 32-SPEC 用户诉求）
4. **纯参考**：ML 信号不参与模拟成交、不算盈亏、不改变成绩记录表结构（用户决策：暂不加 ml_sector 字段）
5. **兼容**：不勾选 ML 时保留原全市场随机玩法 100% 不变

### §0.3 关键设计决策（用户确认 2026-08-25）

| 决策点 | 选择 | 说明 |
|--------|------|------|
| 信号揭示方式 | **逐根因果实时预测** | 特征窗口只用截至当前根的数据（与回测 `_extract_features` 一致），不用未来；**不做全天段瘦身**（那是事后极值优化） |
| 选股方式 | **板块内随机抽取** | 保持"抽签练手"，抽到无该日分时数据自动重抽（最多 5 次） |
| 成绩记录 | **暂不记录 ml_sector** | `training_records` 表结构不变，仅播放时参考 |
| 稀疏性手段 | **因果抑制** | 替换段瘦身：只依据已显示信号，同向间隔 < `signal_min_gap_min` 且不更优 → 抑制；方向切换立即显示 |

> v2 决策（2026-08-25）：初版"一次算完因果预测 + 播放渐显"在预测逻辑上与逐根等价，
> 但前端计数"0-7"泄露了全天信号数——用户明确要求"按时间推进预测"。**已改为真·逐根**：
> 播放到第 N 根才请求第 N 根的预测（/ml-bar），前端不持有任何未来信号，全天数量播放完毕才可知。

## §1 玩法设计

### §1.1 入口与控制条

分时回放 Tab（IntradayReplay.vue）工具栏新增一行：

```
[☑ ML分时参考] 板块: [电子半导体 ▾]   （板块下拉只列已训练板块，未训练不显示）
```

- 未勾选：完全走原逻辑（全市场随机股票 + 随机日期 + 手点买卖），无任何 ML 元素
- 勾选后：
  - 「开始训练」从选中板块股票池随机抽 1 只（排除 ETF/ST 规则沿用）
  - 随机历史交易日不变；按该股该日能否取到分时数据重抽（≤5 次）
  - 播放中：ML 买卖点随播放进度逐根出现（买点↓/卖点↑ + 置信度），右侧面板同步列出可见参考信号
  - 播放结束：逐根已揭示全部信号（此时才可知全天总数），可回看全天落点

### §1.2 播放体验

- 播放到第 i 根：`visibleSignals = signals.filter(s => s.index <= i)`，图上 markPoint 只画可见信号
- 信号到达时该分钟图标浮现（对应"实时给出"），不回溯移动（因果抑制不做位置跳变）
- 用户照常手点 买入/卖出，模拟成交与收益计算完全不变；ML 信号仅作旁路参考

### §1.3 面板信息

参考信号列表每项：

| 字段 | 说明 |
|------|------|
| 时间 | 信号时刻 HH:MM |
| 方向 | 买 / 卖（颜色区分） |
| 价格 | 该分钟收盘价 |
| 置信度 | max(P买, P卖) |
| 概率 | 买概率 / 卖概率 |

## §2 架构

```
浏览器
  └── IntradayReplay.vue（改造）
        ├── 控制条：ML参考勾选 + 板块下拉（ml-sectors）
        ├── 板块内随机抽股（前端从板块股票列表随机）
        ├── 开局：GET /training/intraday（含 highs/lows）→ POST /training/ml-signals
        └── 播放：visibleSignals 渐显（ECharts markPoint）+ 参考面板

  └── Flask
        ├── training_api.py
        │     ├── /training/intraday        ← 返回增加 highs/lows（qmt 原始分钟数据本有，之前丢弃）
        │     ├── GET  /training/ml-sectors  ← 已训练板块 + 股票列表 + 模型版本
        │     └── POST /training/ml-signals  ← 前端回传当日 OHLCV → 逐根因果预测 + 因果抑制
        └── intraday_train_signals.py（新增，纯逻辑，可单测）
              ├── compute_causal_signals(sector, df, ...)
              └── _causal_suppress(signals, gap_min)   ← 只依据已显示信号
```

### §2.1 数据流（同源一致性）

- 前端一次 GET `/training/intraday` 拿到当日 times/prices/volumes/amounts/opens/**highs/lows**（新增）
- 同一份数据 POST 回 `/training/ml-signals`，后端特征提取/预测用**同一 OHLCV**，保证图上价格与信号价格严格对齐
- 后端不做第二次 QMT 下载（避免 download_history 重复耗时），预测纯计算
- 兼容：前端未传 highs/lows 时后端用 `high=max(open,close)` / `low=min(open,close)` 近似并打警告

## §3 后端接口

### §3.1 `POST /api/local/training/ml-signals`

```
body: {
  code: "002409.SZ",
  date: "20260108",
  sector: "电子半导体",
  intraday: { times: ["0930",...], prices: [...], volumes: [...], opens: [...], highs: [...], lows: [...] }
}
→ { code, date, sector, signals: [{index, time, signal, price, confidence, buy_prob, sell_prob}] }
```

- `index`：该分钟在当日序列中的下标（前端按播放进度渐显定位）
- `time`：HH:MM
- `signal`：仅 buy / sell（hold 不外发）
- 校验：数据 < 30 根或板块未训练 → `{code: 400/404, msg}`；sector 未训练返回 404（未训练不添加）
- 阈值（与策略注册一致）：buy_threshold=0.80, sell_threshold=0.75, dominance_delta=0.10, signal_min_gap_min=5

### §3.2 `GET /api/local/training/ml-sectors`

```
→ { code, data: [{ sector, stocks: ["002409.SZ",...], model_version: "1.0.7" }] }
```

- 只返回已训练板块（`models/intraday/<板块>/latest.txt` 存在），与策略注册（strategy_loader `_ML_SECTOR_SLUGS` 循环）同一检查口径
- stocks 来自 `intraday_predictor.SECTOR_STOCKS`

### §3.3 `GET /api/local/training/intraday`（改造）

- 返回增加 `highs`、`lows` 数组（QMT 1m 分钟数据本含 high/low，`get_intraday_by_date` 之前丢弃；补传）

### §3.4 `client/services/intraday_train_signals.py`（新增纯逻辑）

```python
def compute_causal_signals(sector, df, buy_threshold=0.80, sell_threshold=0.75,
                           dominance_delta=0.10, signal_min_gap_min=5, min_bars=30):
    """逐根因果预测 + 因果抑制，返回 [{index, time, signal, price, confidence, buy_prob, sell_prob}]"""
```

处理流程（对第 i 根，i ≥ min_bars）：
1. 窗口 = `df.iloc[max(0, i-29): i+1]`（最多 30 根，与回测 `MLIntradayStrategy._extract_features` 一致）
2. `IntradayFeatureExtractor.extract_features(window)` → 特征字典
3. 板块模型 `predict_signal(features, threshold, sell_threshold, dominance_delta)`（模型加载复用 `IntradayPredictorService._load_predictor`，缓存）
4. 是 buy/sell → 追加原始信号
5. 全程结束后 `_causal_suppress`：同行扫描——同向且距上一条已保留信号 < gap 分钟 → 抑制（除非本信号更优：买点价更低 / 卖点价更高，则替换上一条，即"升级"）
   - 因果性：抑制决策只依赖当前与之前的信号，不依赖未来
   - 「替换升级」语义：若 i 根出现更优点替换了 j<i 根已显示点，播放到 i 时该点才生效——为避免位置跳变，**v1 采用"只抑制不替换"**：同向间隔 < gap 直接抑制；方向切换立即显示

## §4 前端改动

| 文件 | 改动 |
|------|------|
| `api/training.ts` | `IntradayReplayData` 加 `highs/lows`；新增 `MlSectorInfo` 类型、`getMlSectors()`、`getMlSignals(payload)` |
| `components/training/IntradayReplay.vue` | 控制条（勾选+板块下拉）；板块内随机抽股+重抽；**真·逐根**：每推进一根调 /ml-bar 请求当前根预测，seek 调 /ml-signals-upto 只算到播放位置；前端不持有未来信号，计数只显示"已出现 N 个"；markPoint（买↓绿/卖↑红 + 置信度标签）+ 参考信号面板 |
| `api/training.ts`（RandomStock 等） | 不变（板块随机在前端从 ml-sectors 返回的 stocks 里 pick） |

## §5 验收标准

- [ ] 不勾选 ML：分时回放行为与之前完全一致（回归）
- [ ] 勾选后：板块下拉只显示已训练板块（当前只有电子半导体）；股票只从该板块股票池抽，抽到无数据自动重抽
- [ ] 播放中 ML 买/卖点随进度逐根出现（markPoint + 面板同步），播放结束后可见全部
- [ ] 信号稀疏：同向间隔 < 5 分钟被抑制，一天信号数与模型实际强信号量级一致（个位数~十几）
- [ ] ML 信号不参与成交/盈亏/成绩存储（training_records 结构未变）
- [ ] 后端 pytest 新增 `tests/test_training_ml_signals.py` 全绿；既有 `tests/test_training_*` 无回归
- [ ] 前端 `vite build` 通过

## §6 实现锚点

| 文件 | 说明 |
|------|------|
| `client/services/intraday_train_signals.py` | 新增：逐根因果预测 + 因果抑制（纯逻辑） |
| `client/app/training_api.py` | ml-sectors / ml-signals 端点 + intraday 扩展 |
| `client/services/qmt_http_source.py` | `get_intraday_by_date` 补 highs/lows |
| `client/ui/src/api/training.ts` | 类型 + 新接口 |
| `client/ui/src/components/training/IntradayReplay.vue` | 控制条 / 板块抽取 / 渐显 / 面板 |
| `tests/test_training_ml_signals.py` | 新增特征测试 |

## §7 迭代方向

- [ ] 真·逐根 HTTP 实时预测（当前为等价的一次计算 + 渐显）
- [ ] 确认延迟显示：预测买点等已揭示的后续反弹确认后再显示（进一步减小"提前买"）
- [ ] 成绩记录加 ml_sector 字段，统计"带参考 vs 盲练"成绩差异
- [ ] 播放结束后"用户操作 vs ML 参考点"对照统计（平均价差/重合率）
