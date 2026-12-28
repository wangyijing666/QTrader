# 持仓分时做 T 战术层 SPEC（分时风格识别 → 个股画像 → 走势质地 → 市场联动 → 做T建议）

- **状态**：deferred（2026-11-26 用户决定归档做 T 研究）
- **领域（feature-domain）**：strategy / execution（战术层）
- **更新于**：2026-10-05
- **负责人**：QTrader
- **来源**：用户反馈链——「交易计划是日K级别的，但实际买卖是实时的」「能结合我的持仓实时分析买卖点、降低持仓成本或做T套利」「先分析具体股票是什么分时风格（高开低走/冲高回落），而不是死板套战略」「能否结合其他股票（大盘/板块一致性）判断」

## 当前产品口径

个股详情的分时辅助使用 [07 个股详情](<../../implemented (已实现)/07-个股详情页SPEC.md>) 的 ML 拐点。做 T 的盘中自动任务已退出调度，既有回放、画像、分析代码和历史记录供研究回查。

2026-11-26 按既有回放契约核验 600519.SH，60 日请求有 33 个有效样本，产生 0 次交易。训练和留出收益均不可判定。以下内容保留原试验设计及历史样本，当期验收以本段为准。

## 0. 为什么做（问题诊断）

### 0.1 粒度错配

现有交易计划（28/29-SPEC）是**日K级战略**：回答"方向、关键位、仓位"。用户的**买卖动作是分钟级**的：
"现在 14:23 价格砸到 13.42 了，我按不按下去？" 日K计划回答不了。中间缺一层把日线战略翻译成实时战术的判断层。

### 0.2 现有分时资产的不足（勘察结论，全部为真）

| 资产 | 现状 | 不足 |
|------|------|------|
| `domain/strategies/intraday_t.py` | 三重验证（量价+MACD红绿柱+形态）八信号投票，可回测 | 纯指标投票，**不结合持仓成本**；不识别日内风格；阈值硬编码 |
| `services/stock_review.py::intraday_metrics` | 已算开盘方式/高低点时间与幅度/VWAP/尾盘方向/量能分布/成交密集区 | `path` 仅 6 种粗型（高开低走/高开高走/低开高走/低开低走/平开上行/平开震荡），**无冲高回落/探底回升/尾盘异动** |
| `services/stock_review.py::combo_pattern` | 日K×分时结合矩阵 | 输出**日线定性**（派发嫌疑/顶部预警…），不是纯日内风格 |
| `services/intraday_fund_features.py` | "疑似主力净流入"估算 | 判定"大单"=某分钟成交额≥100万，**分钟聚合已把大单拆散**，实际识别不了大单，更分不出资金性质 |

### 0.3 用户的三条立场（本 SPEC 的设计前提）

1. **先认型、再应对**：先识别这只股当日走出什么分时风格，据此给建议，而非拿固定策略硬套。
2. **刻画走势质地，而非猜"是谁"**：A股行情数据没有交易主体标签，无法确证机构/量化/游资。放弃"猜主体"，改为刻画"这波涨跌是什么质地"（匀速/脉冲、量能分布、大单结构、联动性）——可统计、可验证，且对做T更有用。
3. **结合持仓**：同一形态，浮盈 8% 与套牢 5% 的动作完全不同。所有信号必须过一遍持仓成本与可用底仓。

### 0.4 不可逾越的底线：可验证

分时样本量是日线的 **240 倍**（一年约 5.7 万根分钟K），意味着 edge 可以直接统计出来。**任何特征/信号，未在历史分钟数据上验证对后续走势有信息量之前，不得进入实时决策。** 这条对本文每一层一视同仁——否则就是换了个地方拍脑袋。

### 0.5 标定实证结论（2026-10-05）—— 核心假设被证伪

已用 **100 只**（持仓相关 4 行业：汽车零部件/半导体/IT服务Ⅱ/电池）× **125 个交易日**（2026-04-01~09-30，共 11701 只日、429459 个时点样本）做**无前视回放 + 环境分层 + train/test 分离**。结论：

| 检验 | 结果 |
|---|---|
| 环境关联 | **中证500（000905.SH）** 是这批股最相关环境（相关度 0.52~0.72）；行业 ETF 多数弱于宽基，仅电池 ETF（159755）与中证500 打平 |
| 环境定义 | 必须用**动量（方向）**，不能用绝对涨幅——后者把"指数在低位"误当"弱势环境"（指数跌破 -0.5% 后个股平均反而反弹） |
| 全样本方向 | 探底回升（低吸）超额为正、冲高回落（高抛）超额为负——**方向一致** |
| **train/test 分离** | **探底回升 train 超额 -0.006~-0.367、test +0.133~+0.463，符号相反**；冲高回落 train≈0、test -0.08~-0.30，幅度对不上 |
| 幅度 vs 成本 | 所有 \|超额\| **< 0.1%**，而做T往返成本 ≈ **0.11%**（按当前费率：佣金万2.8×2 + 印花税千0.5〔卖出〕+ 过户费万0.1×2；立项时误按万1+千1 计为 0.12%） |
| 短期 vs 长期 | 41 天时"下行低吸 +0.350"，扩到 125 天后**只剩 +0.068**（短期极端样本撑起） |
| **多因子一致性（方向 C）** | 4 因子"≥2 同向"显著提升稳定性：逆势口径 train/test 仍不稳；**顺势口径（≥2看跌=买 / ≥2看涨=卖）train/test 同号**——买 +0.090/+0.122、卖 -0.038/-0.115（相对无条件基准）→ 日内偏**动量延续** |

**结论：纯分时形态（"探底回升""冲高回落"）不构成跨期稳定的可交易信号**——全样本看着有效，一按时间切开就符号相反；且 edge 比交易成本还薄。因此：

- 本文的**五层架构仍成立**（数据 → 风格 → 画像 → 联动 → 动作），但 **"单一形态给信号"必须替换为"多因子一致性 + regime 门控 + 标的筛选"**（见 §18 方向 A/C/E）。
- 任何进入动作层的信号，**必须通过 train/test（或 purged CV）符号一致 + 覆盖成本的检验**，不成立者只展示、不动作（§0.4 底线的落地形式）。
- **方向修正（方向 C 实证）**：样本期内日内呈**动量延续**，做T应以**顺势**为主（强势→持有/买、弱势→减/卖），原"高抛低吸"逆势方向被数据否定。≥2 因子版本多因子顺势超额 +0.107%，略低于做T成本 ≈0.11%——方向对但因子强度不足；**后续 ≥3 因子 + 宽阈值版本实测 +0.169%（`client/services/intraday_tactics.py` 文件头），已覆盖成本**，该版本即当前落地实现。

> 复现脚本：`demo/intraday_calib_fetch2.py`（批量取数）、`demo/intraday_calib.py`（无前视回放）、`demo/intraday_calib_env.py`（环境分层）、`demo/intraday_calib_tune.py`（train/test 阈值扫描）、`demo/intraday_calib_link.py`（环境关联）。

## 1. 目标与非目标

### 1.1 目标

- 对**持仓股**，盘中持续产出：当日分时风格 + 该股历史画像 + 走势质地 + 市场/板块联动 → 结合持仓成本与可用底仓 → **做T建议**（高抛/低吸/持有，含价位与数量）。
- 建议主动推送给用户（飞书/前端弹窗，复用 50-告警路由 + 29-监控链路）。
- 全链路**先在历史分钟数据上回测**，证明有正期望再接实时。
- **前置（§0.5）**：任何信号先过 train/test（或 purged CV）符号一致 + 覆盖交易成本的检验；不成立者只展示、不动作。

### 1.2 非目标（明确排除，防止范围蔓延）

- **不做自动下单**：只提醒，下单仍由用户手动确认（用户 2026-10-05 选定"主动提醒"）。
- **不做方向预测黑箱**：LLM 不产生买卖点。
- **不猜交易主体**：不做"机构 vs 量化"判定（数据不支持），只做走势质地。
- **不扫全市场**：只作用于**当前持仓股**（复杂度可控、直接有用）。
- **不替代日K战略**：本层是战术，日线计划仍是战略真源。
- 不接入龙虎榜/逐笔委托等当前拿不到的数据源。

## 2. 整体架构

```
                 ┌─────────────────────────────────────────────┐
   输入           │  分钟数据(intraday_cache/QMT) + 日K + 持仓    │
                 │  + 大盘/板块(快照聚合)                        │
                 └───────────────────┬─────────────────────────┘
                                     ▼
   第一层  分时风格识别   recognize_style(intra, daily) -> StyleResult
                                     ▼
   第二层  个股画像       load_profile(code) / build_profile(code) -> Profile
                                     ▼
   第三层  走势质地       assess_texture(intra) -> Texture
                                     ▼
   第四层  市场板块联动   assess_linkage(code, intra, market) -> Linkage
                                     ▼
   第五层  动作层         build_advice(style,profile,texture,linkage,position) -> Advice
                                     ▼
   AI 解释层   narrate_advice(advice, ctx) -> str   （LLM 只写人话，禁改数字）
                                     ▼
   输出        飞书/弹窗推送 + 前端卡片 + 落库
```

**数字与叙述分离**（沿用 61-SPEC §0.2 口径）：第一~五层全部规则计算、可复现、可测试、不调 LLM；LLM 只在最后把数字串成人话。

### 2.1 策略流程（含全部分支）

```mermaid
flowchart TD
    IN["输入（截至当前分钟 t，无前视）<br/>· 分钟K p[0..t]：prices / avg / amounts<br/>· 前收 = 前一交易日分时末价（自洽口径）<br/>· 持仓：成本 / 可卖底仓<br/>· 环境：中证500 分钟数据"]

    IN --> ENV["第四层 环境动量<br/>中证500 近 30min 变化%"]
    ENV --> ENVD{"环境方向"}
    ENVD -->|"≥ +0.2%"| UP["上行"]
    ENVD -->|"≤ -0.2%"| DN["下行"]
    ENVD -->|"其余"| FL["走平"]

    UP --> STY
    DN --> STY
    FL --> STY

    STY["第一层 风格识别<br/>classify(只用 p[0..t])"] --> STYD{"风格"}
    STYD -->|"冲高回落"| C_HI["高抛候选"]
    STYD -->|"探底回升"| C_LO["低吸候选"]
    STYD -->|"单边上涨/单边下跌/高开低走/<br/>低开高走/横盘震荡/尾盘异动/平开震荡"| NONE["无做T动作"]

    C_HI --> Q1{"可卖底仓 sellable > 0 ？"}
    Q1 -->|"否"| X1["放弃：T+1 无仓可卖"]
    Q1 -->|"是"| Q2{"现价 ≥ 成本 × (1 + 最小做T幅度) ？"}
    Q2 -->|"否"| X2["放弃：价差不足（不覆盖手续费）"]
    Q2 -->|"是"| Q3{"环境 = 下行 ？"}
    Q3 -->|"是"| X3["放弃：下行环境不做高抛"]
    Q3 -->|"否（走平/上行）"| SIG_HI["高抛信号"]

    C_LO --> Q4{"第三层质地 = 脉冲型 ？"}
    Q4 -->|"是"| X4["放弃：脉冲型不低吸"]
    Q4 -->|"否"| Q5{"价差 ≥ 最小做T幅度 ？"}
    Q5 -->|"否"| X5["放弃：价差不足"]
    Q5 -->|"是"| SIG_LO["低吸信号"]

    SIG_HI --> DEDUP{"当日去重 & 每日上限未达 ？"}
    SIG_LO --> DEDUP
    DEDUP -->|"否"| DROP["抑制：不打扰"]
    DEDUP -->|"是"| AI["AI 解释层 narrate_advice<br/>（LLM 只写人话，禁改数字；不可用则降级 reason）"]
    AI --> OUT["输出：飞书 + 前端弹窗 + 落库 intraday_t_advice"]

    NONE --> END1["无输出"]
    X1 --> END1
    X2 --> END1
    X3 --> END1
    X4 --> END1
    X5 --> END1
    DROP --> END1
```

> 图注：
> - **无前视**：第一层的 `classify` 只吃 `p[0..t]`；第四层环境只看截至 t 的中证500 变化；后续走势仅用于事后评估，不进入判定。
> - **环境用动量（方向），不用绝对水平**：标定实测「指数绝对涨幅」会把"指数在低位"误当"弱势环境"（指数跌破 -0.5% 后个股平均反而反弹）；改为近 30min 变化后，三个指数结论首次一致。
> - **低吸/高抛分支不对称**：标定显示「探底回升（低吸）」稳定有效、各环境超额为正且下行最强；「冲高回落（高抛）」仅走平/上行市弱效、下行市失效 → 故高抛多一道"环境非下行"的闸。
> - **两道硬约束**：`sellable`（T+1 可卖底仓）与「最小做T幅度」（覆盖佣金+印花税+过户费），任一不满足直接放弃。
> - 第二层个股画像（各风格频率 + 该股后续走势）与第四层联动（相对强度 `rs_intraday`、同步性 `sync_corr`）作为 `build_advice` 的上下文，用于生成 `reason` 与调整置信，不单独设分支。

## 3. 数据基础（输入契约，全部已存在）

| 用途 | 来源 | 说明 |
|------|------|------|
| 当日分钟K | `get_intraday_batch(codes, use_db_cache=...)`（qmt_quote_api.py:922）/ `get_intraday_by_date(code, date)`（:1099）/ `get_5day_intraday(code)`（:1183，含 5 日） | 240 网格；历史可回溯至 2026-04-01（61-SPEC 实测） |
| 日K关键位 | `stock_review.daily_metrics(bars)` / `key_levels(daily, intra, bar)` / `intraday_metrics(intra)` | 现成，直接复用 |
| 持仓 | `get_portfolio_summary()`（qmt_trade_api.py:306）→ positions（含 avg_price/volume/profit_ratio/weight_pct） | 现成 |
| 大盘/板块 | 全市场快照聚合（`get_market_overview()`）+ 板块聚合（market_service.py）+ 情绪 | 现成 |
| 指数 | `get_kline(code, period)`（reviews 也用） | 现成 |

> 注意：`get_intraday_batch` 内部按 `now()` 过滤日期，请求历史日会静默回落到最近交易日（61-SPEC 实测）。历史回测取数：批量先取，**逐只按日校验，不匹配回退 `get_intraday_by_date`**，仍不匹配则丢弃。

## 4. 第一层：分时风格识别（`recognize_style`）

> **标定警示（§0.5）**：风格标签本身可算，但**单靠风格给买卖信号已被证伪**（train/test 符号相反、edge < 成本）。本层只产出"风格标签"；能否动作由 §5-8 的多因子一致性 + regime 门控决定。

### 4.1 输入

`intraday_metrics(intra) -> dict`（stock_review.py:204）现有字段，全部可用：

`open_chg, high, high_time, high_chg, low, low_time, low_chg, vwap, close_vs_vwap, tail_dir, head_amt_ratio, tail_amt_ratio, path, dense_zone, bars, pre_close, open, close`

**补充派生量**（本 SPEC 新增，纯函数内计算，不入库）：
- `hi_frac = high_index / n`（高点出现位置，0=开盘、1=收盘）
- `lo_frac = low_index / n`
- `drawdown = (high - close) / high * 100`（自高点回撤%）
- `rebound = (close - low) / low * 100`（自低点回升%）
- `amplitude = (high - low) / pre_close * 100`（振幅%）

### 4.2 风格清单与判据（常量集中，便于调参与测试）

| 风格 | 判据（全部为布尔"与"） | 对做 T 的含义 |
|------|----------------------|--------------|
| 冲高回落 | `high_chg >= HI_CHG` 且 `hi_frac <= HI_EARLY` 且 `drawdown >= PULLBACK` | **高抛**信号（卖 T 仓） |
| 探底回升 | `low_chg <= -LO_CHG` 且 `lo_frac <= LO_EARLY` 且 `rebound >= REBOUND` | **低吸**信号（买回 T 仓） |
| 高开低走 | `open_chg >= OPEN_GAP` 且 `close < open` 且 `tail_dir < 0` | 弱势，反弹即减，别追 |
| 低开高走 | `open_chg <= -OPEN_GAP` 且 `close > open` 且 `close_vs_vwap > VWAP_STRONG` | 强势，回踩可低吸 |
| 单边上扬 | `lo_frac <= EARLY` 且 `drawdown <= TIGHT` 且 `close > pre_close` | 持有，别急着高抛 |
| 单边下跌 | `hi_frac <= EARLY` 且 `rebound <= TIGHT` 且 `close < pre_close` | 谨慎，别抄底 |
| 横盘震荡 | `amplitude <= FLAT_AMP` | 区间来回做 T |
| 尾盘异动 | `abs(tail_dir) >= TAIL_MOVE` 且 `tail_amt_ratio >= TAIL_AMT` | 判次日溢价/低开风险 |

**判定优先级**（互斥，先命中先返回；顺序即优先级）：
`单边下跌 → 单边上扬 → 冲高回落 → 探底回升 → 高开低走 → 低开高走 → 尾盘异动 → 横盘震荡 → 平开震荡(兜底)`

初始常量建议（**待回测校准**，写死在模块顶部，集中管理）：
```
HI_CHG=1.5  LO_CHG=1.5  HI_EARLY=0.5  LO_EARLY=0.5
PULLBACK=1.0  REBOUND=1.0  OPEN_GAP=1.0
VWAP_STRONG=0.5  EARLY=0.3  TIGHT=0.3
FLAT_AMP=1.0  TAIL_MOVE=0.8  TAIL_AMT=0.15
```

### 4.3 随时间演化（本质是状态机，不是一天一个结论）

早盘数据不足，无法判"冲高回落"（要等高点过后）。设计三级：
- `PHASE_EARLY`（< EARLY_BARS，如 <30 分钟）：只给"高开/低开/平开 + 开盘方向"，`confidence` 低
- `PHASE_MID`：可给冲高回落/探底回升等
- `PHASE_FULL`（>80% 交易日）：全部风格

输出带 `confidence`（= 已过数据量占比），实时循环每 tick 更新。

### 4.4 输出 schema

```python
StyleResult = {
    "style": str,             # 风格名，见 4.2
    "confidence": float,      # 0~1，数据充分度
    "phase": str,             # early/mid/full
    "evidence": dict,         # {open_chg, high_chg, hi_frac, drawdown, ...} 命中的关键数字
    "as_of": str,             # 计算时点 YYYY-MM-DD HH:MM
}
```

## 5. 第二层：个股画像（`build_profile` / `load_profile`）

### 5.1 目的

同一只股有自己的"分时脾气"。规则做不到，统计能做到——这是"不死板套战略"的关键。

### 5.2 统计定义

对每只持仓股，取近 `PROFILE_DAYS=60` 个交易日，逐日跑 `recognize_style`（收盘口径），累计：

| 输出字段 | 含义 |
|----------|------|
| `style_freq` | `{风格: 出现次数}` |
| `next_day_return` | `{风格: [次日涨跌幅列表]}` → 均值/中位数/收阴率 |
| `same_day_tail` | `{风格: [当日尾盘涨跌幅列表]}` |
| `profile_text` | 例："近60日冲高回落14次，其中10次次日收阴（71%），平均次日 -1.2%" |

### 5.3 生成与存储

- **生成**：离线批量（历史回填），落库，供实时查询。
- **存储**：表 `intraday_style_profile`（见 §10），每股一行，`UPDATE` 幂等覆盖。
- **实时**：实时循环只 `load_profile(code)` 读缓存，不重算。

## 6. 第三层：走势质地（`assess_texture`）

刻画"这波涨跌是什么质地"，**不猜主体**。全部由当日分钟数据计算。

| 特征 | 算法 | 含义 |
|------|------|------|
| 路径匀速度 `smoothness` | 对 price 序列做线性拟合，取 R²（0~1） | 高=R²大→匀速算法式推进；低=锯齿脉冲 |
| 量能集中度 `vol_entropy` | 分钟成交额分布的归一化熵（0~1） | 低=量能集中（脉冲/偷袭）；高=全天均匀 |
| 头尾量占比 `head_amt_ratio` / `tail_amt_ratio` | 现有 intraday_metrics 字段 | 高=开盘/尾盘堆积（散户/调仓特征） |
| 脉冲次数 `pulse_cnt` | 分钟收益 |Δp| 超过 `PULSE_SIGMA` 倍当日波动率的次数 | 多=急拉急回（情绪） |
| 单边持续性 `trend_persist` | 同向分钟数 / 总分钟数 | 高=单向持续（资金持续） |
| 尾盘规律 `tail_regularity` | 尾盘 30 分钟成交额的自相关 | 高=规律性调仓 |

**派生标签**（规则组合）：
- `匀速推进`：`smoothness >= 0.7` 且 `vol_entropy >= 0.6`
- `脉冲型`：`pulse_cnt >= PULSE_CNT` 且 `vol_entropy <= 0.4`
- `尾盘偷袭`：`tail_amt_ratio >= TAIL_AMT` 且 `abs(tail_dir) >= TAIL_MOVE`
- `常态`：其余

输出 schema：`{"label": str, "features": {...}, "note": str}`。

## 7. 第四层：市场/板块联动（`assess_linkage`）

### 7.1 参照系选择（不能一律拿上证指数比）

按股票代码前缀选基准指数：

| 前缀 | 指数 |
|------|------|
| 60 / 00 | 沪深300（000300.SH） |
| 30 | 创业板指（399006.SZ） |
| 68 | 科创50（000688.SH） |
| 8 / 4（北交所） | 北证50 |

外加**所属行业板块**（`trade_stock.industry` + 板块聚合）。

### 7.2 计算

- `rs_intraday = 个股当日涨幅 - 参照涨幅`（相对强度）
- `sync_corr = corr(个股分钟收益, 参照分钟收益)`（当日同步性，0~1）
- `beta_like = cov(个股, 参照) / var(参照)`（当日贝塔近似）

### 7.3 对做 T 的价值（关键：拆解"个股回落"的两种含义）

| 情形 | 判断 | 做 T 含义 |
|------|------|----------|
| 个股回落 且 大盘/板块同步跌 | `sync_corr` 高、`rs_intraday ≈ 0` | **系统性**，别急高抛，大概率跟回 |
| 个股回落 且 大盘/板块平稳 | `sync_corr` 低、`rs_intraday << 0` | **个股独立走弱** → 该高抛/减仓 |
| 个股拉升 且 板块同步 | `sync_corr` 高 | **板块效应**，强度打折，别追 |
| 个股拉升 且 板块不动 | `sync_corr` 低、`rs_intraday >> 0` | **独立行情**，信号更真实 |

输出 schema：`{"rs_intraday": float, "sync_corr": float, "beta_like": float, "sync_label": str, "ref": {"index": str, "industry": str}}`。

## 8. 第五层：动作层（`build_advice`）

> **标定警示（§0.5）**：下面基于"冲高回落→高抛 / 探底回升→低吸"的规则**已被 train/test 证伪**（符号相反、edge < 成本）。落地时须按 §18 方向 D 处理：或加严（冲高 + 缩量 + 触及压力位三者齐备），或放弃独立高抛；并强制并入"多因子一致性门槛"（§18 方向 C5），单一形态不得单独触发动作。

### 8.1 持仓上下文（`PositionCtx`，A股 T+1 是硬约束）

```python
PositionCtx = {
    "code": str, "name": str,
    "avg_price": float,        # 持仓成本
    "volume": int,             # 总持仓股数
    "sellable": int,           # 可卖底仓（T+1：当日买入不可卖，需从成交记录推算）
    "profit_ratio": float,     # 盈亏率%
    "weight_pct": float,       # 仓位占比%
}
```

> **T+1 约束**：A股当天买入不可当天卖出。做 T 只能"**先卖后买**"——卖出的是既有底仓（`sellable`），低点再买回。**`sellable == 0` 时禁止给高抛信号**。

### 8.2 信号规则（规则产出，非 LLM）

```
高抛信号  = style ∈ {冲高回落, 高开低走}
            且 last_price >= avg_price * (1 + min_spread)   # 相对成本有足够浮盈
            且 last_price 接近日线压力位(key_levels.resistance)
            且 linkage 非系统性下跌(sync_corr 低 或 rs_intraday >= 0)
            且 sellable > 0

低吸信号  = style ∈ {探底回升, 低开高走}
            且 (last_price <= avg_price 或 last_price 接近支撑位)
            且 texture 非"脉冲型"
            且 尚有可买资金（由用户自行判断，系统给出价位即可）
```

### 8.3 成本覆盖（否则做 T 是给券商打工）

```
round_trip_cost% = 佣金*2(万1, 单笔最低5元) + 印花税(卖出千1) + 过户费(按交易所)
min_spread%      = round_trip_cost% + TARGET_PROFIT%(默认 0.5)
```

**价差不足 `min_spread%` 的一律不给信号**（小幅波动频繁做T必然亏）。成本口径复用 `settings.yaml` 费率配置。

### 8.4 数量建议

```
建议量 = round_down( sellable * T_RATIO , 100 )   # T_RATIO 默认 1/3，整手
```

### 8.5 输出 schema

```python
Advice = {
    "code": str, "action": "high_sell" | "low_buy" | "hold",
    "qty": int, "price_zone": [float, float],
    "reason": str,                  # 规则生成的机读理由
    "inputs": {style, texture, linkage, position, levels},
    "as_of": str,
}
```

## 9. AI 落点（`narrate_advice`，LLM 只做解释层）

- **输入**：`Advice` 全部 + 画像 `profile_text` + 持仓上下文。
- **输出**：一句话建议 + 风险提示。例：
  > 600519 14:23 现价 13.42，高于你成本 5.2%、高于日内均价 2.1%；今日冲高回落型，该股近 60 日冲高回落 14 次、次日收阴 71%；板块平稳而个股独立走弱 → 建议卖出 T 仓 300 股，回落至 13.10 附近买回。
- **约束**（写进 prompt）：
  - 必须引用给定的数字，**禁止改动任何数字**；
  - 禁止新增系统未给出的判断；
  - 若数据缺失（如无分时），明确说明而非编造；
  - LLM 不可用/超时 → 降级为规则生成的 `reason` 文本（页面/推送仍可用）。

## 10. 数据结构 / 表（`Mysql/QTrader.sql` + `local_db.py` 建表）

```sql
-- 个股分时画像（每股一行，离线批量生成，幂等覆盖）
CREATE TABLE IF NOT EXISTS intraday_style_profile (
    stock_code   VARCHAR(20) PRIMARY KEY,
    as_of_date   DATE NOT NULL,          -- 画像更新到的交易日
    day_count    INT,                    -- 参与统计的交易日数
    style_json   LONGTEXT,               -- {风格: {freq, next_day_mean, next_day_down_rate, tail_mean}}
    profile_text VARCHAR(500),           -- 人读摘要
    updated_at   DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) COMMENT='个股分时风格画像';

-- 做T建议历史（可回溯、可评估）
CREATE TABLE IF NOT EXISTS intraday_t_advice (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    as_of      DATETIME NOT NULL,
    style      VARCHAR(20),
    texture    VARCHAR(20),
    linkage_json LONGTEXT,
    action     VARCHAR(10),              -- high_sell / low_buy / hold
    qty        INT,
    price_lo   DECIMAL(12,3),
    price_hi   DECIMAL(12,3),
    reason     TEXT,
    narrative  TEXT,                     -- LLM 叙述（可空）
    fired      TINYINT DEFAULT 0,        -- 是否已推送（去重）
    outcome    VARCHAR(20),              -- 事后回填：win/loss/flat（回测或事后评估）
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_advice (trade_date, stock_code, as_of, action)
) COMMENT='持仓分时做T建议';
```

## 11. 接口与函数签名

新建 `client/services/intraday_tactics.py`（战术层主体，纯规则、可单测）：

```python
# ── 常量（阈值集中，便于测试与校准）──
STYLE_* / TEXTURE_* / LINKAGE_* / COST_*

# ── 第一层 ──
def recognize_style(intra: dict, daily: dict | None = None,
                    now: str | None = None) -> StyleResult: ...

# ── 第二层 ──
def build_profile(code: str, days: int = 60, fetch=None) -> dict: ...
def load_profile(code: str, query_fn=None) -> dict | None: ...

# ── 第三层 ──
def assess_texture(intra: dict) -> dict: ...

# ── 第四层 ──
def assess_linkage(code: str, intra: dict, market: dict | None = None) -> dict: ...

# ── 第五层 ──
def build_advice(code: str, style: dict, texture: dict, linkage: dict,
                 position: dict, levels: dict,
                 last_price: float, costs: dict | None = None) -> Advice: ...

# ── AI 解释层 ──
def narrate_advice(advice: dict, profile: dict | None = None, llm=None) -> str: ...

# ── 组合入口（实时循环调用）──
def evaluate_position(code: str, last_price: float, position: dict,
                      intra: dict | None = None, daily: dict | None = None,
                      market: dict | None = None) -> dict: ...
```

API 端点（`client/app/`，新增）：

| 方法 | 路径 | 作用 |
|------|------|------|
| GET | `/api/local/intraday-tactics/advice?code=` | 取某持仓股当前做T建议 |
| GET | `/api/local/intraday-tactics/profile?code=` | 取个股分时画像 |
| POST | `/api/local/intraday-tactics/backfill?code=&from=&to=` | 历史回填画像/回测 |

实时循环：挂到 `PlanTriggerMonitor`（plan_monitor.py:221，10s tick）之后——本层只扫持仓股，命中高抛/低吸信号 → 去重（复用 `_alert_key` 思路）→ 经 `alert_router` 推飞书 + `_broadcast` 推弹窗。

## 12. 回测 / 验证方案（本 SPEC 的落地前提）

### 12.1 数据

历史分钟数据：`get_intraday_by_date`（可回溯 2026-04-01 起）+ 落库快照。对每只持仓股、每个历史交易日**逐分钟回放**。

### 12.2 逐层验证

| 层 | 验证问题 | 指标 |
|----|---------|------|
| 第一层 认型 | 风格判得稳吗 | 同一日不同时点判型的一致率；人工抽样核对 |
| 第二层 画像 | 画像有信息量吗 | 各风格后次日收益是否显著区别于无条件均值（t 检验/胜率差） |
| 第三层 质地 | 质地标签有信息量吗 | 脉冲型 vs 匀速型 的当日波动/次日收益差异 |
| 第四层 联动 | 联动有信息量吗 | 个股独立走弱 vs 系统性回落 的后续走势差异 |
| 第五层 动作 | **做 T 到底降不降成本** | 信号数、做T成功率、单次平均降低成本、踏空率、被套率、累计（覆盖成本后）净收益 |

### 12.3 通过标准

- 第五层：**覆盖交易成本后，历史做 T 有正期望**，且被套率可接受；
- 低层任一无显著信息量 → 该层**降级为"仅展示、不参与动作"**，不得凭"听起来合理"进决策。

## 13. 分阶段实施

| Phase | 内容 | 产出 | 依赖 |
|-------|------|------|------|
| 1 | 分时风格识别器（纯函数） | `recognize_style` + 单测 + 历史回填认型核对 | intraday_metrics |
| 2 | 个股画像 + 走势质地 + 联动 | `build_profile`/`assess_texture`/`assess_linkage` + 画像表 | Phase 1、日K、快照 |
| 3 | 动作层 + 回测 | `build_advice` + 历史回测报告（§12.3 判定） | Phase 2、费率 |
| 4 | 实时循环 + 推送 + AI 叙述 | 挂 plan_monitor + 飞书/弹窗 + `narrate_advice` | Phase 3 通过、29/50 链路 |

**先做 Phase 1-3（可回测验证），验证通过才做 Phase 4（实时）。**

## 14. 验收标准

- [ ] Phase 1：`recognize_style` 对 8 种风格有单测覆盖（含边界：无分时、数据不足、开盘首分钟）；对历史某日人工抽样认型一致（**未实现**：无 `recognize_style`，风格画像与质地/联动均未落地）
- [ ] Phase 2：画像表可生成、`profile_text` 可读；质地/联动输出 schema 稳定（**未实现**）
- [ ] Phase 3：回测脚本产出 §12.2 全部指标；**覆盖成本后正期望**方可进入 Phase 4（部分：多因子顺势版本已实测 +0.169% > 成本 0.11%，但无独立回测脚本产出全部指标）
- [x] Phase 4：实时循环只扫持仓（`check_holdings_tactics` + 60s tick）；T+1/成本覆盖约束有测试
- [x] 推送去重生效（同日同股同向不重复打扰，`test_check_holdings_tactics_triggers_and_dedups`）
- [ ] LLM 叙述**不改数字**、不可用时可降级
- [x] 类型检查 + pytest 全绿；遵循 TDD（先写测试）
- [x] 相关文档 / `spec/README.md` 同步

## 15. 风险与前置依赖

- **前置依赖**：`get_intraday_batch`/`get_intraday_by_date`（已实现）、`stock_review.intraday_metrics`/`key_levels`（已实现）、`get_portfolio_summary`（已实现）、板块/情绪聚合（已实现）、`alert_router` + `plan_monitor`（已实现）。**无新增外部依赖。**
- **风险等级**：中
- **主要风险**：
  1. **T+1 可卖底仓推算**：`sellable` 需从当日成交记录推算，成交数据不可靠时会误判 → 不可靠时**不出高抛信号**（保守）。
  2. **历史分时回溯深度有限**（2026-04-01 起）→ 画像/回测样本受限，需落库快照持续累积。
  3. **风格阈值未校准** → 全部集中常量，回测阶段校准。
  4. **日内噪音大、易过度交易** → 成本覆盖 + 去重 + 每日信号上限强制约束。
- **缓解措施**：先 Phase 1-3 离线验证，Phase 4 只做提醒不下单；层与层解耦，可单独降级。

## 16. 实现锚点（2026-10-05 落地）

**已落地（Phase 1-3：核心 + 只读 API/前端 + 实时提醒 + AI 工具）**
- 核心服务：`client/services/intraday_tactics.py`
  - `compute_factors` / `tactical_signal`（纯函数：4 因子一致性 ≥3 → 顺势倾向 strong/weak/neutral）
  - `get_tactical_advice`（薄取数包装，取数失败降级返回 `error`）
  - `check_holdings_tactics`（盘中循环：扫持仓 → 当日去重 → 落库 + 推送）
- API：`client/app/market_api.py::intraday_tactics_advice` → `GET /api/local/market/intraday-tactics/advice?code=`
- 调度：`client/services/task_scheduler.py::_intraday_tactics_tick`（interval 60s，`id=intraday_tactics`）
- 落库：`intraday_tactics_alert`（`Mysql/QTrader.sql`）
- AI 工具：`client/tools/market_tools.py::get_intraday_tactics`（工具数 36→37；已同步 `TOOL_LABELS`）
- 详情页于 2026-11-20 切换为分时 ML 拐点，见 [07 个股详情页 §5.1](<../../implemented (已实现)/07-个股详情页SPEC.md>)。
- 测试：`tests/test_intraday_tactics.py`。

**已落地（分时图买卖点标记，2026-10-05 追加）**
- 核心：`intraday_tactics.py::compute_intraday_markers`（逐分钟 walk-forward，对第 k 分钟只用 `prices[:k]` → 无前视；方向翻转且新方向 ∈ {strong, weak} 记点）/ `get_tactical_markers`
- API：`market_api.py::intraday_tactics_markers` → `GET /api/local/market/intraday-tactics/markers?code=`
- 图表标记及提示能力在 `IntradayChart.vue`，个股详情页当前使用 07-SPEC 的 ML 拐点结果。
- 口径：顺势（偏强 → B / 持有加仓，偏弱 → S / 减仓），**每次方向翻转都标**；`tests/test_intraday_tactics.py` 增 5 例（含无前视：前缀相同则前缀内标记不变）

**待办（Phase 4 及 §18 方向 A/E）**：标的筛选（振幅/流动性门槛）、ADX regime 门控、purged CV 复核、个股画像层落库。

## 17. 兼容性影响

- **公共 import / API 路径**：新增模块与端点，**不修改**现有 `intraday_metrics`/`combo_pattern`/`key_levels` 签名（只读复用）。
- **弃用**：无。`intraday_t.py` 的指标信号作为**输入特征**之一复用，不废弃。
- **数据**：新增 2 张表，不改动现有表结构。

## 18. 研究依据与优化方向（联网检索 + 标定实证）

### 18.1 检索要点（与本研究直接相关）

| 来源 | 要点 | 对本 spec 的意义 |
|---|---|---|
| 券商 T0 算法实务（中新经纬/新浪财经，2025） | 有人 3 个月 +5.6%，也有人「低抛高吸、给券商赚手续费」；券商自认「振幅小、流动性差、换手低的标的胜率低，易做反或价差覆盖不了成本」 | 印证 §8.3 成本覆盖与标的筛选是硬约束；**做T不是普适** |
| 做T实务（雪球 / 东财 / DeepSeek 攻略） | 方法围绕：均价线(VWAP)、量价背离、MACD 背离、时间窗口(早/午/尾盘)、板块联动；纪律：单次≤底仓 30%、日内≤2 次、止损 1–2% | 支撑「多因子验证」；补「次数上限/止损」进 §8 |
| 量化理论（Price Action Lab / Quantt / Hudson & Thames） | **均值回归适合震荡市、动量适合趋势市，策略必须匹配 regime**；regime 切换点用**非对称滞回**防 whipsaw | 我们的「环境门控」即 regime detection，方向对但实现太朴素（→ 方向 A） |
| 过拟合防护（López de Prado；arXiv 2512.12924；`purgedcv`） | Purged/Embargo K-Fold、CPCV、Deflated Sharpe Ratio、PBO 是标准；CPCV 优于普通 walk-forward | 扫 24 组阈值 = 多重检验，必须校正（→ 方向 B） |
| 订单流 / VWAP（Bookmap / LuxAlgo / NinjaTrader） | VWAP 偏离带、volume profile(HVN/LVN)、order flow imbalance 提升日内择时；OFI 仅在特定 regime 有效 | 补特征（→ 方向 C）；但 level-2 拿不到，需分钟量价近似 |

### 18.2 优化方向与多重解法

**方向 A — 环境识别：从「朴素动量」升级为「regime 分类」**（依据：文献核心）
- A1 **ADX regime 门控**（复用 26-SPEC `market_env.py`）：ADX>25 且连续 2 次确认 = 趋势；ADX<20 且连续 3 次 = 震荡；其余减仓/不交易。**非对称滞回**是防 whipsaw 的关键。
- A2 **波动率 regime**：已实现波动率分位（高波动=趋势/恐慌，低波动=震荡），与动量正交。
- A3 **联动状态**：`sync_corr` 高 = 系统性行情（低吸/高抛都打折），低 = 个股独立行情（信号更真）。
- A4 HMM 自动 regime（重，需长历史，远期）。

**方向 B — 验证方法：升级为防过拟合标准**（依据：López de Prado）
- B1 **Purged / Embargo K-Fold**：按标签窗口 purge + embargo，消除重叠标签泄露（现仅简单 train/test）。
- B2 **CPCV**（Combinatorial Purged CV）：多组合训练/测试路径，优于单次 walk-forward。
- B3 **Deflated Sharpe Ratio / PBO**：修正「扫 N 组阈值挑最优」的选择偏差。
- B4 **参数平原优先**：选「邻域稳定」的参数，而非单点最高值。
- 落地：标定脚本改用 `purgedcv` 或自实现 purge+embargo。

**方向 C — 信号：从「单一形态」扩为「多因子一致性」**（依据：实务多因子 + 订单流）
- C1 **VWAP 偏离带**：现价相对 VWAP 的 σ 倍数（现有 `vwap`/`close_vs_vwap` 升级为带）。
- C2 **成交密集区（volume profile）**：已有 `dense_zone`，作支撑/压力。
- C3 **量价背离 + MACD 背离**：复用 `intraday_t.py` 的顶/底背离。
- C4 **分钟量价大单近似**（`intraday_fund_features`）：估算买卖压力（仅「大致方向」，非精确大单）。
- C5 **一致性门槛**：仅当 ≥2 个独立维度同向才出信号（降假信号）。

**方向 D — 低吸/高抛不对称**（依据：标定实证：低吸稳健、高抛弱）
- D1 高抛加严：冲高 + 缩量 + 触及压力位，三者齐备才出。
- D2 高抛「回补保护」：先卖后须在更低买回，否则尾盘强制回补（防卖飞）。
- D3 或**放弃独立高抛**：减仓交给日线战略，本层只做低吸。

**方向 E — 执行与风控现实化**（依据：券商实务）
- E1 **标的筛选**：日成交额、振幅、换手门槛（「振幅小/流动性差」的票直接排除）。
- E2 **不可交易过滤**：涨跌停 / 一字板 / 停牌。
- E3 **成本 + 滑点建模**：回测按现实费率 + 滑点。
- E4 **纪律护栏**：日内次数上限、连亏熔断、做T失败止损（顺T后跌 1–2%）。
- E5 **仓位**：单次 ≤ 底仓 30%。

**方向 F — 数据/特征补强**
- F1 日内时间窗口特征（早/午/尾盘；已有高低点出现时间）。
- F2 板块/ETF 联动（已有；标定显示行业 ETF 日内容联动弱于宽基，慎用）。
- F3 长历史取样（进行中，125 交易日）。

### 18.3 优先级建议

1. **B（验证）+ A（regime）** —— 决定结论可不可信，先做；
2. **E（风控/执行）** —— 做T生死线；
3. **C / D（信号）** —— 在 A/B 之上迭代；
4. **F（数据）** —— 持续。

## 19. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-05 | 初稿：五层战术层设计（风格识别/画像/质地/联动/动作）+ 回测方案 | - |
| 2026-10-05 | 补 §2.1 mermaid 流程图（含全部分支）；新增 §18 研究依据与优化方向（联网检索 + 标定实证，六方向 + 多重解法） | - |
| 2026-10-05 | 新增 §0.5 标定实证结论（100只×125天无前视回放，train/test 证伪"纯分时形态给信号"）；§1.1/§4 加验证前置与警示 | - |
| 2026-10-05 | 分时图买卖点标记：`compute_intraday_markers`（逐分钟 walk-forward，无前视）+ `/intraday-tactics/markers` + 详情页「战术信号」开关；顺势口径、每次翻转都标 | - |
