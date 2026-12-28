# 30-分时资金特征分析SPEC（5日分时量价 → 疑似主力行为，注入交易计划）

- **状态**：implemented（2026-08-23 落地）
- **领域（feature-domain）**：market-data / execution / ai-agent
- **更新于**：2026-08-23
- **负责人**：QTrader

## 1. 背景 / 目标

### 1.1 需求与动机

交易计划（22/28-spec）与盘中监控（29-spec）均基于**日线因子**决策（talib 快照 + 9 策略日线信号 + 大盘 ADX）。缺一个维度：**资金行为**。用户希望引入 5 日分时数据，辅助判断"主力是否入场/抛售"。

**数据现实（已核实）**：
- 15588 桥接只有 1 分钟 K 线（close/volume/amount，`get_5day_intraday`）与最新 tick 快照，**无逐笔明细/无主动买卖方向**；
- 因此**交易所级精确大单划分不可行**；本功能采用行业通用**分钟大单估算**（分钟成交额阈值切分 + 阴阳方向），输出一律定性为"**疑似/估算**"。

### 1.2 目标

1. `intraday_fund_features` 纯函数：从近 5 日分钟数据计算量价资金特征（疑似净流入/趋势/尾盘异动/量能模式/出货痕迹）；
2. 特征注入交易计划 prompt（生成链路自动获得），LLM 用"疑似主力"措辞研判；
3. 阈值可配置；数据缺失自动降级（不影响现有计划生成）；
4. 可选 P2：个股详情页"资金特征估算卡片"（D2 资金流向雏形）。

### 1.3 非目标

- 不提供精确"主力净流入"（无逐笔数据，明示估算）；
- 不改动 29-spec 监控判定链路（监控只用实时价）；
- 不做实时资金流推送（仅生成计划时分析与展示）。

---

## 2. 特征计算（`client/services/intraday_fund_features.py`，纯函数）

### 2.1 输入

```
get_5day_intraday(code) 返回：
  { days: [ {date, closes[], volumes[], amounts[], times[]}, ... ] }（≤5 交易日，分钟网格 240）
```

### 2.2 单分钟"疑似大单"判定

```
实施注：get_5day_intraday 返回的 days 仅有 prices/volumes（240 分钟网格，无 amounts/times），
因此分钟成交额用估算值：amt ≈ price × volume(手) × 100。
BIG_AMOUNT_THRESHOLD = 1_000_000  # 元/分钟，可配置（东财大单口径近似：50万~100万）
minute_big = amt >= BIG_AMOUNT_THRESHOLD
minute_dir  = 价格不跌（close[i] >= close[i-1]）→ buy；下跌 → sell（首分钟无前值，跳过）
尾盘窗口 = 每交易日最后 tail_minutes 分钟（默认 30，240 网格 ≈ 14:30 之后）
```

### 2.3 特征集（输出 dict + 中文摘要）

| 特征 | 定义 |
|---|---|
| `flow_5d` | 5 日疑似净流入 = Σ(大额阳 minutes amount) − Σ(大额阴 minutes amount)，单位万元 |
| `flow_direction` | `inflow` / `outflow` / `mixed`：按日净额符号（≥3/5 日同向判持续） |
| `big_buy_days` / `big_sell_days` | 大额阳 / 大额阴 出现的交易日数 |
| `tail_actions` | 尾盘（14:30-15:00）大额分钟数，正=尾盘抢筹、负=尾盘出货（按方向累计） |
| `volume_trend` | 最近 1 日分钟均量 / 前 4 日均量（放量/缩量系数） |
| `distribution_marks` | 放量阴跌痕迹数：当日大额阴分钟 ≥3 且收跌 ≥2% 的天数（疑似出货） |
| `accumulation_marks` | 缩量回调痕迹数：连跌但量能 ≤ 前日均量 0.7 的天数（疑似洗盘） |

摘要行（供 prompt）示例：
> 【分时资金特征·估算】5日疑似净流入 +1800万（持续流入），大额阳4日/阴1日，尾盘抢筹2次，放量阴跌1日（疑似出货痕迹），量能放大1.3x

### 2.4 参数与缓存

```yaml
fund_features:
  enabled: true
  big_amount: 1000000     # 元/分钟大额阈值
  tail_start: "14:30"
```
- 缓存：`get_5day_intraday` 自带 60s 缓存（特征计算轻量，不再叠加 600s 层）；
- 数据不足（<3 个有效交易日 / stock 无分时）→ 返回 None，调用方静默降级。

---

## 3. 注入交易计划 prompt

`trade_plan._build_plan_prompt` 在【大盘环境】之后、【策略信号】之前插入：

```
【分时资金特征（基于分钟量价估算，非交易所精确大单数据）】flow_5d / flow_direction / ...
```

约束（写入 PLAN_SYSTEM_PROMPT / PLAN_PREVIEW_PROMPT 尾部）：
- 引用该特征时一律使用"**疑似主力/资金面迹象**"措辞；
- 估算数据仅作辅助，不得作为唯一决策依据；
- 特征缺失时不提及。

链路自动生效：`generate_trade_plan`（trade_tools）与 `build_plan_preview`（TradePlanFlow）均经 `_build_plan_prompt`，**无需改工具签名**。

---

## 4. 展示（P2，可选）

个股详情页新增"资金特征估算"卡片：5 日疑似净流入 ±值 + 方向徽标（流入红/流出绿）+ 尾盘异动 + 放量阴跌痕迹；脚注"**基于分钟量价估算，仅供参考**"。复用现有行情页卡片样式，不新增页面。

---

## 5. 验收标准

- [x] `intraday_fund_features` 纯函数 15 例：大额阳/阴判定、flow 方向（≥3 日同向判持续）、低于阈值忽略、尾盘窗口计数（末 30 分钟）、量能趋势、放量阴跌痕迹、缩量回调痕迹、<3 天返回 None、None/0 分钟跳过不崩、summary 格式、get_fund_features 正常/无数据/桥接异常三态
- [x] 阈值配置读取（默认 100 万元/分钟、尾盘 30 分钟）；数据层已有 60s 缓存
- [x] `_build_plan_prompt` 特征段落注入（mock 验证：有特征含【分时资金特征·估算】段；None/异常时无该段且 prompt 正常）
- [x] prompt 约束文本含"疑似主力/资金面迹象"措辞要求（两个 plan prompt 均已加）
- [x] `GET /api/local/market/fund-features?code=` 端点（P2 预留，估算口径）
- [x] 全量回归 1038 passed / 7 skipped；文档同步（spec/README、tests/README、CLAUDE.md）
- [x] （P2）详情页"资金特征估算卡片"——本期未做，端点已预留（新增需求触发时实施）

---

## 6. 风险与前置依赖

- **前置依赖**：`get_5day_intraday`（已有，60s 缓存）；trade_plan prompt 链路；无新依赖。
- **风险等级**：低
- **主要风险**：估算误差被 LLM 过度引申 → prompt 措辞约束 + 明示估算口径；分钟数据质量（伪数据已被 5day 接口内部过滤）→ 特征函数再做一次防御校验；性能 → 600s 缓存。
- **预计工作量**：0.6 人天（特征函数 0.3 / prompt 注入 0.1 / 测试 0.1 / P2 卡片 0.1）。

---

## 7. 实施路径（P0–P1/P2 端点已于 2026-08-23 落地；P2 卡片待需求）

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | `intraday_fund_features` + 单测（TDD）✅ | §5 第 1~2 条 |
| P1 | prompt 注入 + prompt 约束 + 测试 ✅ | §5 第 3~4 条 |
| P2 | （可选）详情页估算卡片——端点已预留，卡片待需求 | §5 第 6 条 |
| P3 | 全量回归 + 文档同步 + 30-spec 迁 implemented ✅ | §5 第 5 条 |

## 8. 实现锚点（implemented）

- 特征计算：`client/services/intraday_fund_features.py` — `compute_fund_features` / `get_fund_features`（估算成交额 = 价×量×100，尾盘=末 30 分钟）
- 注入：`client/services/trade_plan.py` — `_build_fund_feature_line`（`_build_plan_prompt` 调用，静默降级）；`PLAN_SYSTEM_PROMPT` / `PLAN_PREVIEW_PROMPT` 措辞约束
- API：`client/app/market_api.py` — `GET /api/local/market/fund-features`
- 测试：`tests/test_fund_features.py`（15 例）+ `tests/test_trade_plan.py`（4 例 prompt 特征）；后端全量 1038 passed

---

## 9. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-08-23 | **落地实施（P0-P1/P2 端点）**：`intraday_fund_features.py`（15 例：大单估算/方向/尾盘/量能/痕迹特征 + 三态降级）→ `_build_plan_prompt` 注入【分时资金特征·估算】+ 两个 prompt 措辞约束 → `/market/fund-features` 端点；实测火炬电子特征（疑似净流入+3.7亿/持续流入/尾盘抢筹68次），真实端点验证通过；全量 1038 passed | 用户确认实施 |
| 2026-08-23 | 初稿：分钟量价大单估算 → 疑似主力行为特征 → 交易计划 prompt 注入（诚实标注口径） | 用户：引入5日分时分析主力是否入场/抛售 |