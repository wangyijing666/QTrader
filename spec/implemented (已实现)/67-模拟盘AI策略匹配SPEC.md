# 模拟盘 AI 策略匹配 SPEC

- **状态**:implemented
- **领域(feature-domain)**:execution
- **更新于**:2026-10-06
- **负责人**:QTrader

## 1. 背景 / 目标

策略库已扩充到 22 个(spec 66),人工从 22 个里挑策略挂到某只股票上,成本高且依赖经验。本 spec 在模拟盘页 `/sim` 提供「**AI 判别该股适合哪些策略**」:对该股取技术特征快照,由 LLM 结合策略库风格标签挑出适配策略,降低"挂错策略"的概率。

**设计取向(用户确认)**:**AI 定性判别**(不做回测实证)+ **仅展示**(不回填挂载表单、不落库)。

复用既有能力:`feature_extractor.build_snapshot`(股票特征)、`signal_reviewer._default_llm_call`(服务层同步 LLM 取 JSON 范式)。

## 2. 契约(对外行为)

### 2.1 服务层 `client/services/strategy_matcher.py`

```python
def recommend_strategies(stock_code, *, top_n=5, llm_call=_default_llm_call) -> dict
```

- 规范化代码(复用 `sim_engine._normalize_code`;无法识别 → `ValueError`)。
- `snapshot = build_snapshot(code)` 取特征(K 线不足 30 根 → `ValueError`)。
- 候选策略 = `get_strategy_loader().list_strategies()` 中 `timeframe in ("1d","1m")`(与模拟盘可挂载口径一致,排除 5m)。
- system prompt 内嵌 JSON 结构 `{"market_view", "recommended": [{"strategy_key","score","reason"}]}` + 匹配原则(趋势/突破↔趋势股、摆动/回归↔震荡股…);user prompt 拼候选清单(key/name/description)+ 特征快照(因子/分位/形态/大盘环境)+ "最多 N 个"。
- 归一化:`strategy_key` 不在候选集 → 丢弃;`score` 非数 → 丢弃、越界 → 钳制 0-100;按 score 降序取 `top_n`;补中文 `name`。
- 返回:`{"stock_code", "market_view", "recommendations":[{"strategy_key","name","score","reason"}]}`。
- 失败:`build_snapshot` 的 `ValueError` 直接上抛;LLM 输出非 JSON → `ValueError`;agent 未初始化 → `RuntimeError`。

### 2.2 API `POST /api/local/sim/recommend`

- body `{stock_code}`;缺代码 → 400;`ValueError` → 400、`RuntimeError` → 500(均带 `msg`);成功 → `{"code":200,"data": <服务层返回>}`。

### 2.3 前端 `/sim` 页「AI 策略推荐」卡片

推荐进行中，按钮、回车和 store 调用共用请求状态。重复操作不会重复触发模型，发起新请求时清除上一次的结果和错误。

- 独立输入框(placeholder「股票代码（AI 判别）」)+「AI 推荐」按钮(loading 禁用);结果区展示一句 `market_view` + 推荐列表(策略名/评分/理由);错误提示;**不回填**挂载表单。
- `stores/sim.ts`:state `recoLoading`/`recoResult`/`recoError` + action `recommend(stockCode)`;`api/sim.ts`:`recommendStrategies`(timeout 120s)。

### 2.4 不变量 / 边界

- 不改既有 sim API/清单 CRUD;`recommend_strategies` 为独立纯函数,可注入 `llm_call`。
- **不加 AI 工具**(对话场景),避免改动工具集与既存工具数断言。
- 候选限定 `1d`/`1m`;纯 AI 输出的不确定性由页面文案"仅供参考"提示。

## 3. 验收标准

- [ ] `tests/test_strategy_matcher.py`(7):score 降序/top_n 截断/name 补齐、非法 key 丢弃、score 钳制与转换、空 recommended、非 JSON 上抛、特征不足上抛、prompt 含候选清单与特征。
- [ ] `tests/test_sim_api.py`(+3):缺代码 400、mock 服务成功 200、服务抛 ValueError → 400。
- [ ] 前端 `stores/sim.test.ts`(+2)、`pages/__tests__/SimPage.test.ts`(+2):recommend action、卡片渲染与按钮交互。
- [ ] 后端 `pytest` 全绿(基线 2069 + 10);前端 `vue-tsc --noEmit && vitest run` 全绿(基线 581 + 4)。

## 4. 风险与前置依赖

- **前置依赖**:`feature_extractor.build_snapshot`(日K 来自 MySQL `trade_stock_daily`)、`signal_reviewer._default_llm_call`(agent settings + httpx)、`sim_engine._normalize_code`、`strategy_loader`。
- **风险等级**:低。
- **主要风险**:LLM 不可用/未初始化 → 页面显示错误(不崩溃);**reasoning 模型**(如 `deepseek-v4-flash`)在长策略清单下把大量预算花在 `reasoning_content`(实测约 1.6 万字符),`max_tokens` 过小致 `content` 为空 → 本实现默认 `max_tokens=8192, timeout=120`(`_default_llm_call` 加可选 `max_tokens` 参数,向后兼容);单次调用耗时可达数十秒 → 前端 loading + 120s 超时。
- **预计工作量**:0.5 人天。

## 5. 实现锚点

- 服务:`client/services/strategy_matcher.py`(`recommend_strategies`/`_normalize_recommendations`/`_build_match_prompt`/`MATCH_SYSTEM_PROMPT`)
- API:`client/app/sim_api.py`(`POST /recommend`)
- 前端:`client/ui/src/pages/SimPage.vue`(AI 策略推荐卡片)、`stores/sim.ts`、`api/sim.ts`、`types/index.ts`(`SimStrategyRecommend`)
- 测试:`tests/test_strategy_matcher.py`、`tests/test_sim_api.py`

## 6. 兼容性影响

- 新增 `/api/local/sim/recommend` 端点,不改既有端点。
- 表结构:无。
- 弃用:无。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-06 | 初稿:模拟盘 AI 策略匹配(服务 + API + 前端卡片 + 测试),AI 定性 + 仅展示 | - |
