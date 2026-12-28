# Agent 成本峰谷计价 SPEC（缓存命中拆分 + 法定节假日）

- **状态**：implemented
- **领域**：infra / ai-agent
- **更新于**：2026-10-20
- **负责人**：QTrader

> **当前一句话**：按调用发生时段逐次计价，DeepSeek 采用高峰/空闲两套价，
> 输入拆成缓存命中/未命中；其他模型统一价。实测一次空闲时段对话成本
> `¥0.035677`，与手算一致。

## 1. 峰谷规则（项目所有者提供的价目表）

- 高峰：北京时间周一至周五（不含中国法定节假日）`09:00–12:00`、`14:00–18:00`
- 空闲：其余时段，包括周末和法定节假日全天
- 价格（元 / 百万 tokens）：

| 项目 | 高峰 | 空闲 |
|---|---:|---:|
| 输入（缓存命中） | 0.04 | 0.02 |
| 输入（缓存未命中） | 2.00 | 1.00 |
| 输出 | 8.00 | 4.00 |

**必须逐次计价**：同一对话跨高峰/空闲时，不能拿总 token 乘当前时段单价。

## 2. 定价配置

`client/settings.yaml`（被 gitignore，示例见 `settings.yaml.example`）：

```yaml
model:
  pricing_currency: CNY
  pricing:
    deepseek-v4.1-flash:
      timezone: Asia/Shanghai
      peak_days: [0, 1, 2, 3, 4]       # Python weekday：0=周一
      peak_periods:
        - { start: "09:00", end: "12:00" }
        - { start: "14:00", end: "18:00" }
      peak:
        input_cache_hit_per_1m: 0.04
        input_cache_miss_per_1m: 2.00
        output_per_1m: 8.00
      off_peak:
        input_cache_hit_per_1m: 0.02
        input_cache_miss_per_1m: 1.00
        output_per_1m: 4.00
    other-model:
      input_cache_hit_per_1m: 0
      input_cache_miss_per_1m: 0
      output_per_1m: 0
```

- 单位 `per_1m`；旧 `input_per_1k` / `output_per_1k` 继续兼容；
- 峰谷时段未命中、缺缓存单价、模型未配置 → `pricing_missing`，不猜价；
- `holidays` 可选手工列表，优先于交易日历。

## 3. 节假日判断

复用 `client/services/trading_calendar.py`：

```text
is_peak =
    周一至周五
    且 is_trading_day(当天)      # 工作日但休市 = 法定节假日
    且 时间在 peak_periods 内
```

- `TradingCalendar.is_degraded()` 新增：日历不可用时返回 True；
- 降级时仍按工作日判断，但响应带 `calendar_degraded=true`，页面提示；
- 周末直接按空闲；调休周六按空闲（不符合「周一至周五」）。

## 4. 成本计算

```text
成本 =
    (input - cached) × 缓存未命中单价
  + cached          × 缓存命中单价
  + output          × 输出单价
```

- `cached` 来自 `usage.prompt_tokens_details.cached_tokens`，记录在 `token_cached` 窗口样本；
- 缓存 token 超过 input 时按 input 截断；
- reasoning token 计入输出价；
- 有缓存 token 但缺缓存单价 → 整个模型 `pricing_missing`（不拿未命中价替代）。

## 5. 窗口与口径

- `5m/1h/24h/7d`：`metrics_window.store.token_samples(window)` 逐条样本计价；
- `all`：优先用窗口样本；进程刚启动无样本时回退 Prometheus 累计（`approximate`）；
- 响应字段：
  - `cost_semantics`: `exact_by_call` / `approximate`
  - `cost_source`: `window_samples` / `prometheus_counter`
  - `pricing_basis`: `peak_offpeak` / `mixed` / `uniform`
  - `calendar_degraded`
  - `peak_tokens` / `off_peak_tokens`（input/cached/output 三项）
  - `pricing_missing_models`

## 6. 前端展示

Token 卡：

```text
Token 用量与估算成本
44,272 tokens
输入 43,889（缓存命中 8,192）· 输出 383
估算成本 ¥ 0.035677 · 按调用时段计价
高峰 0 tokens · 空闲 43,893 tokens
```

- 成本使用 `¥`（CNY）；其他币种显示代码；
- Token 表列：模型、输入、其中缓存命中、输出、成本、状态；
- 表格使用 `DataTable` 分页组件（每页 5 行、固定 220px、sticky 表头）；
- 缺单价成本列 `--`、状态「单价未配置」、卡片提示合计不完整；
- `calendar_degraded` 时提示「交易日历不可用，高峰判定按工作日回退」。

## 6.1 设置页（2026-10-20 增补）

- 位置：设置页「模型与成本」卡片；
- 模型本体：`provider` / `base_url` / `model_name` / `API Key`（脱敏展示，留空或回传脱敏值不修改）；
- 价格表：峰谷价 / 统一价切换、时段增删、高峰日多选、添加/删除模型；
- 接口：`GET/PUT /api/local/settings/model-pricing`；
- 保存语义：价格刷新看板立即生效；模型本体需重启后端；
- **保存会重写 `settings.yaml`，原有注释会丢失**（项目所有者确认接受）；
- 校验：负价、非法时段、空模型名、重复模型名、非 CNY → 400 且文件不变；
- 测试：`tests/test_settings_api.py`（17 条）、`ModelPricingCard.test.ts`（6 条）。

## 7. 实现锚点

- `client/services/llm_cost.py`：`load_pricing` / `_price_block` / `_parse_periods` / `_is_peak` / `estimate_cost_detail` / `build_cost_report_from_window`
- `client/services/trading_calendar.py`：`TradingCalendar.is_degraded` / `is_degraded`
- `client/infra/metrics_window.py`：`record_tokens`（统一 ts）/ `token_samples`
- `client/app/metrics_api.py`：`/tokens` 窗口口径改逐次计价
- `client/ui/src/components/metrics/DataTable.vue`：分页 + 固定高度
- `client/ui/src/pages/MetricsPage.vue`：成本展示、分页表、卡片等高

## 8. 验证

```bash
.venv/Scripts/python -m pytest tests/test_llm_cost.py -q          # 43 passed
.venv/Scripts/python -m pytest tests/test_metrics_api.py \
  tests/test_metrics_window.py tests/test_agent_observability.py -q  # 129 passed
.venv/Scripts/python -m pytest tests/ -q                          # 3352 passed / 23 failed（基线一致）
cd client/ui && npx vue-tsc --noEmit                               # 仅剩 BacktestParamsDrawer 两个既存错误
npx vitest run                                                     # 79 文件 / 765 例
```

真实对话（空闲时段）：

```text
input 43,893（缓存命中 9,984）· output 392
cost = (43893-9984)/1e6*1 + 9984/1e6*0.02 + 392/1e6*4 = 0.035677 元
peak_tokens input=0 · off_peak_tokens input=43,893 · calendar_degraded=false
```

## 9. 已知限制

1. 累计口径（Prometheus）没有时间分布，只能按当前时段近似，标 `approximate`；
2. ~~窗口样本重启归零~~ **2026-10-21 已消除**：样本落 `agent_llm_call` 明细表（见 `spec 92`），重启后仍可查；
3. 交易日历不可用时高峰判定退化为工作日，已显式标注；
4. 其他模型统一价目前为空配置，页面显示「单价未配置」，需按供应商价目表填写；
5. 缓存 token 缺失时按 0 处理，成本会保守高估（当前网关可返回该字段）。

## 10. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-10-20 | 初版：DeepSeek 峰谷价、缓存命中拆分、法定节假日、逐次计价、前端成本展示与分页表格 |