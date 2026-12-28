# AI信号评审升级——Ump边裁与证据链 SPEC

- **状态**：implemented（主裁待订单库积累，另立 spec）
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-10-08
- **负责人**：QTrader

## 1. 背景 / 目标

QTrader 的 AI 信号评审（02-15）是"特征快照 → LLM 结构化判定"，LLM 的判断缺一个**统计维度的对照物**：当前信号如果发生在历史上，相似特征的交易通常是什么结果？

abu 的 Ump 裁判系统（`abupy/UmpBu/`）正是这个角色：**边裁**（`ABuUmpEdgeBase.py`）不训练模型——用当前交易的特征向量在**历史带特征订单库**中检索相似交易，按盈亏排序后由相似票"投票"给出风险提示；**主裁**（`ABuUmpMainBase.py`）用 GMM 聚类败因簇训练分类器拦截。**目标**：先做**边裁版**（不需要训练，74 前置的 `trade_backtest_order` 特征库一有数据就能跑），并把检索结果注入 LLM 评审证据链——**LLM 管解释、Ump 管统计拦截，二者互补**。

## 2. 契约（对外行为）

### 2.1 边裁检索服务（`client/services/ump_edge.py`，新模块）

```python
def search_similar_orders(features: dict, top_n: int = 20) -> list[dict]:
    """在 trade_backtest_order 库中检索特征最相似的历史订单。
    特征向量 = 73-SPEC annual 五族（剔除 null 键）；相似度 = 归一化后的皮尔逊相关。
    返回 [{order_id, stock_code, entry_date, pnl_pct, similarity}, ...] 按 similarity 降序。"""

def edge_vote(features: dict, cfg: EdgeConfig | None = None) -> dict:
    """边裁投票：相似订单按盈亏排序取 TOP_WIN / TOP_LOSS 两端（比例 0.236），
    对"当前特征"分别计算赞同比例。返回：
    {similar_count, win_rate, top_win_rate, top_loss_rate,
     vote: 'risk'|'favor'|'neutral', evidence: [...]}"""
```

- **判据（来自 abu，均可配）**：相似度阈值 `sim_threshold=0.91`；TOP 比例 `top_ratio=0.236`；库内相似订单 < `min_count=10` 时返回 `vote='neutral'`（样本不足不下结论）。
- **复用约束（不重复造轮子）**：z-score 归一 + 皮尔逊相关收敛为共享模块 `client/services/similarity_utils.py`（78-SPEC 相似 K 线检索调用同一份实现，两处不许各写一份）；特征向量归一化口径与 73-SPEC 特征生成共用定义。

### 2.2 冲突评估：独立拦截层 vs 证据注入

| 方案 | 优点 | 缺点 |
|------|------|------|
| abu 原样：独立 ML 拦截层（下单前自动否决） | 无 LLM 成本、毫秒级 | 不可解释、与 02-15 评审链路平行成两套、误杀不可申诉 |
| **证据注入（采纳）**：检索结果作为证据进 LLM 评审 prompt | 复用现有评审链路与落库、LLM 可引用证据解释、不改变决策权归属 | 依赖回测订单库样本量（`min_count` 中性返回兜底） |

**结论**：保留 QTrader 证据注入范式（优质方）；abu 的投票判据（0.91/0.236/0.618）保留为可配参数。**不引入**自动拦截。

### 2.3 注入 AI 信号评审证据链（`signal_reviewer.py`）

- `_build_prompt` 新增一段（仅当 `edge_vote.similar_count >= min_count`）：
  > 【历史相似交易统计】当前特征在回测订单库中最相似的 N 笔交易：整体胜率 X%（库均值 Y%）；最像的盈利单相似度 S1、最像的亏损单相似度 S2；相似亏损单的共同特征：…（若有）
- LLM 提示词**只加证据，不下结论**：明确要求 LLM 把该段作为证据之一引用，不作为唯一依据。
- 落库：`trade_signal_review` 行新增 `edge_evidence_json` 列（可空）。

### 2.4 AI 工具（1 个新 Action）

- `get_similar_trades(features|code)`：给定特征快照（或从最近评审快照取），返回 `edge_vote` 结果——供对话中人工追问"历史上这种形态结果如何"。

### 2.5 边界与纪律（与 abu 的差异点）

- **不自动拦截**：QTrader 的 `review_signal` 是离线盘后评审（02-15），本 spec 产物只是**证据增强**，不产生 `ml_reject` 之类的自动否决状态。
- **主裁（GMM 败因聚类）不在本 spec**：等 `trade_backtest_order` 积累 ≥ 2000 笔后另立 spec（abu 主裁需大量订单训练）。
- 训练集只含回测订单：**不用实盘/模拟盘成交**（避免小样本噪声）。

## 3. 验收标准

- [x] `search_similar_orders`：检索排序正确（最相似在前）；缺失特征维度正确剔除
- [x] `edge_vote`：risk/favor/neutral 三态判定正确（两端赞同比 >0.618）；库空/样本不足/DB 异常降级不抛错
- [x] `review_signal` prompt 在样本充足且非 neutral 时含证据段、不足时不含；`edge_evidence` 传出；`save_review` 附加 `edge_evidence_json` 列
- [x] 新 Action `get_similar_trades` 注册（38 个）+ 服务端 TOOL_LABELS / 前端 TOOL_LABELS / ALL_TOOL_NAMES 三处同步
- [x] 测试：`tests/test_ump_edge.py` 14 用例（检索/投票/注入/工具注册）+ 前端 `chat.test.ts` 24 用例；回归全绿
- [x] 文档同步：`spec/README.md`、`Mysql/QTrader.sql`（ALTER 语句）、`CLAUDE.md`/`AGENTS.md` 工具数

## 4. 风险与前置依赖

- **前置依赖**：73-SPEC（`trade_backtest_order` 特征库）、02-15（`signal_reviewer`）、Agently ActionManager。
- **风险等级**：中。
- **主要风险**：① 回测订单库初期样本少 → 中性返回覆盖（已设计）；② 特征归一化口径不一致导致相似度失真；③ 证据段落稀释 LLM 注意力。
- **缓解**：归一化函数与 73-SPEC 特征生成共用一份实现；证据段限长（≤ 300 字）+ 只在样本充足时注入。
- **预计工作量**：2~2.5 人天。**已落地（2026-10-08）**：`similarity_utils.py`（74/78 共享 z-score/pearson/spearman）+ `ump_edge.py`（`search_similar_orders`/`edge_vote`）+ `signal_reviewer`（prompt 注入 + `edge_evidence_json`）+ 工具 38 个。**口径勘误（落地时）**：相似度度量从 abu 的皮尔逊相关改为**标准化欧氏距离**（similarity = 1/(1+dist)）——相关系数在低有效维度（测试 2 维/稀疏特征）下退化为 ±1 方向度量、无梯度不可排序；距离度量对 40+ 维特征向量连续可分且对缺失维度稳健；78-SPEC 的 K 线**形状**相似仍用相关系数（形状相似才是相关系数的正确场景）。

## 5. 实现锚点（implemented 时填）

- 实现：`client/services/ump_edge.py`、`client/services/similarity_utils.py`（74/78 共享）、`client/services/signal_reviewer.py`（prompt 注入 + `edge_evidence_json`）、`client/tools/diagnostic_tools.py`（`get_similar_trades`）、`client/app/chat_api.py`（TOOL_LABELS）、`Mysql/QTrader.sql`（ALTER 语句）
- 前端：`client/ui/src/stores/chat.ts`（TOOL_LABELS）+ `chat.test.ts`（ALL_TOOL_NAMES）
- 测试：`tests/test_ump_edge.py`（14 用例）

## 6. 兼容性影响

- `review_signal` 返回结构新增 `edge_evidence` 键（新增不破坏）；`trade_signal_review` 新列可空（老库需执行 QTrader.sql 中的 ALTER）；工具总数 37 → 38（`tests/test_action_registration.py` 与前端 `ALL_TOOL_NAMES` 已同步）。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-08 | 初稿：Ump 边裁检索投票 + LLM 证据链注入（主裁另立 spec） | — |
| 2026-10-08 | 落地：similarity_utils 共享模块 + ump_edge（距离口径勘误）+ prompt 注入 + 工具 38 个 + 14 用例 | — |
