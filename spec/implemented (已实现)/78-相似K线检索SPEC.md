# 相似K线检索 SPEC

- **状态**：implemented（后端先行；前端相似走势卡为可选项待做）
- **领域（feature-domain）**：market-data / ai-agent
- **更新于**：2026-12-09
- **负责人**：QTrader

## 1. 背景 / 目标

"现在这走势历史上像哪几段？后来都怎么走了？"——这是复盘与 AI 对话中的高频问题，QTrader 目前完全没有对应能力。abu 的相似度模块（`abupy/SimilarBu/`）提供了成熟做法：多系数相关（pearson/spearman/kendall）+ 相似度缓存（`ABuSimilarCache.py`），配 `ABuPickSimilarNTop` 的"相似选股"用法。**目标**：实现全市场**相似 K 线段检索**服务，挂三处：AI 对话新工具、复盘页"相似走势"卡、（远期）信号评审证据增强。

## 2. 契约（对外行为）

### 2.1 检索服务（`client/services/similar_search.py`，新模块）

```python
def find_similar(code: str, window: int = 60, top_n: int = 10,
                 end_date: str | None = None, scope: str = "all",
                 use_cache: bool = True) -> dict:
    """以 code 在 end_date（默认最新交易日）前 window 根日K收盘为模板，
    在 scope（all / watchlist）内滑窗检索历史相似段（排除模板自身与时间重叠段）。
    返回 {template: {...}, matches: [{stock_code, name, start, end, similarity,
            forward_pct_5/10/20, forward_up_prob}], stats: {...}}"""

def forward_distribution(matches: list[dict], horizon: int = 20) -> dict:
    """相似段后续 horizon 日收益分布：上涨概率 / 中位数 / 分位数表。"""
```

- **归一**：窗口内收盘价 z-score（消除价格量纲）；**相似度** = 皮尔逊相关（主），可选 spearman（`ABuCorrcoef.py` 契约）；`|corr|` 不取——只算正相关（形态相似而非镜像）。
- **复用约束（不重复造轮子）**：z-score + 皮尔逊实现收敛在共享模块 `client/services/similarity_utils.py`（74-SPEC Ump 边裁调用同一份，两处不许各写）；**不引入 scipy**——pearson 用 numpy、spearman 用 rank 后 pearson（依赖纪律）。
- **性能契约**：全市场滑窗检索用 numpy 向量化（步长 = window/2 的重叠滑窗）；全市场首次 ≤ 30s，结果整表缓存。
- **限定范围**：`watchlist` 使用查询开始时的当前自选成分。模板证券在名单外时仍可用作模板，候选只从这份名单中产生。其他范围返回参数错误。
- **缓存**：MySQL `trade_similar_cache` 按模板证券、查询截止日、窗口、范围和 `top_n` 保存结果。自选范围额外使用本次名单的稳定摘要，增删证券会使旧结果失效。省略截止日时先定位最近已归档的交易日，只读取当天写入的缓存。

### 2.2 AI 工具（1 个新 Action）

- `get_similar_history(code, window?, top_n?, end_date?, scope?)` 返回 2.1 的相似段与收益分布。对话从原话绑定明确的自选范围。要求行业、板块、指数成分等不支持的候选池时，说明可用范围，不扩大为全市场。

### 2.3 前端（可选，后端先行）

- 个股详情页新增"相似走势"入口（后端就绪后跟进）：模板段 + top N 相似段小图（ECharts sparkline）+ 后续收益分布表。
- 复盘页联动（远期）：复盘结论卡"查看相似历史"跳转。

### 2.4 边界与不变量

- 数据源：只用 `trade_stock_daily` 日 K（前复权口径 49-SPEC），不碰分钟数据。
- 相似 ≠ 预测：输出必须带"历史上相似 ≠ 未来重演"的措辞约束（AI 工具描述与前端文案）；forward 统计是**分布描述**，不构成买卖建议。
- 新股（K 线 < window×2）不参与检索；停牌段（占位行，18-SPEC）剔除。

## 3. 验收标准

- [x] 检索正确性：z-score 归一量纲无关（排序不受价格尺度影响）；模板自身重叠段剔除
- [ ] z-score 归一后量纲无关（价格翻倍不改变相似度排序）。
- [x] 缓存命中生效（use_cache=False 刷新；写失败降级不影响结果）
- [x] 自选成员变化刷新同日结果，候选范围严格限制在名单内。非法范围及对话中的明确行业限定均被拒绝。
- [ ] forward 分布计算与手算一致；样本 < 5 段时标注"样本不足"。
- [x] 新 Action \get_similar_history\ 注册（工具 38→39，三处标签表同步）
- [ ] 测试：`tests/test_similar_search.py` ≥ 14 用例；全量测试全绿。
- [ ] 文档同步：`spec/README.md`、`Mysql/QTrader.sql`、`CLAUDE.md`/`AGENTS.md` 工具数（+1）。

## 4. 风险与前置依赖

- **前置依赖**：`trade_stock_daily`（全市场日 K，已具备）、`db_pool.py`、Agently ActionManager。
- **风险等级**：低-中。
- **主要风险**：全市场滑窗检索的算力（5000 股 × 数千窗口）；统计被误读为预测。
- **缓解**：向量化 + 当日缓存 + scope 限定；输出强制分布描述措辞；预计工作量前置评估（首次超 60s 则加 scope=watchlist 降档）。
- **预计工作量**：2~2.5 人天（前端另计 1 天）。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/similar_search.py`、`client/tools/market_tools.py`（新 Action）、`market_api.py`
- 测试：`tests/test_similar_search.py`

## 6. 兼容性影响

- 纯新增模块/端点/工具；工具总数 35→36（若 74-SPEC 先落地则 +1 递增）；无既有行为改动。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：全市场相似 K 线段检索 + AI 工具 + 缓存 | — |
