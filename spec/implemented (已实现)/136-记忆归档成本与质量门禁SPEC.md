# 记忆归档成本与质量门禁 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-12-12
- **负责人**：QTrader
- **前置**：[135-记忆归档与时效增强SPEC](../implemented%20(已实现)/135-记忆归档与时效增强SPEC.md)

## 1. 背景

135 已解决增量归档、队列、事实过期与软删除，但自动归档仍有两个风险：

1. **成本不可控**：每次对话结束都调用一次 LLM，纯数据问答也付费；没有小时/日上限。
2. **质量不可控**：同一结论可从不同会话反复入库；模型可能把低置信度或次要内容永久写入。

本 spec 为自动归档增加价值门槛、预算与质量门禁；手动归档（用户主动点击）保留全量处理能力。

## 2. 目标与非目标

### 2.1 目标

- 自动归档前按「用户轮数 + 文本长度」过滤低价值会话；短文本包含明确的规则/偏好/教训关键词（记住、以后、规则、纪律、教训、必须、不要、止损、仓位、偏好、复盘、结论）时保留。
- 小时/日 LLM 调用预算；超限写 `deferred`，下一窗口重试，不阻塞队列。
- 跨会话精确去重（归一化内容哈希）。
- 提取结果支持 `confidence`，低于阈值不入库。
- 单会话入库条数上限。
- 提供归档统计（调用数、各结果计数、跳过原因），供后续看板接入。

### 2.2 非目标

- 语义近似去重（需额外 embedding 调用；留待有成本数据后再评估）。
- 自动学习阈值（先固定配置，观察统计后调整）。
- 多用户隔离与 P2 可观测 UI。

## 3. 配置

```yaml
memory:
  archive:
    min_user_turns: 1        # 自动归档：至少用户消息数
    min_chars: 80            # 自动归档：会话文本最小字符数
    max_items_per_session: 10
    min_confidence: 40       # 0-100；提取器未给 confidence 时视为通过
    hourly_budget: 30        # 自动归档每小时最多 LLM 调用数
    daily_budget: 200        # 自动归档每日最多 LLM 调用数
```

手动归档（`POST /api/local/memory/archive`）**不受**价值门槛与预算限制，但仍应用去重、置信度与条数上限。

## 4. 数据契约

### 4.1 `agent_knowledge` 新增 `content_key`

`CHAR(64) NULL`，`sha256(" ".join(content.split()))`；新增索引 `idx_content_key`。
历史行允许为 NULL；去重检查同时匹配 `content_key` 与原 `content` 文本，兼容旧数据。

### 4.2 新表 `agent_memory_archive_call`

| 列 | 类型 | 语义 |
|---|---|---|
| `id` | BIGINT PK | 自增 |
| `called_at` | DATETIME | 调用时间，索引 |
| `session_id` | VARCHAR(64) | 来源会话 |
| `outcome` | VARCHAR(20) | 本次提取结果（成功后由日志覆盖，仅作审计） |

维护任务清理 30 天前的调用记录。

### 4.3 归档日志新增结果值

- `deferred`：预算耗尽，`next_retry_at` 指向下一小时；退避判定与 `failed` 相同。
- `skipped_low_value`：未达价值门槛，按「已处理」跳过；文件变化后可重新评估。

## 5. 关键流程

```text
archive_sessions(limit, mode="manual"):
  for session in 未归档/已变化队列:
    if mode == "auto":
        价值门槛不达标 → 记 skipped_low_value(含 mtime/size) → 下一个
        小时/日预算不足 → 记 deferred(next_retry_at=下一小时) → 停止本轮
    记录一次 LLM 调用（agent_memory_archive_call）
    提取
    丢弃 confidence < min_confidence 的条目
    丢弃跨会话重复（content_key 或原文本相同）
    最多保留 max_items_per_session 条
    落库并记 archived/empty
```

`memory_maintenance` 追加：删除 30 天前的 `agent_memory_archive_call`。

## 6. 接口与统计

新增 `GET /api/local/memory/stats?hours=24`：

```json
{"calls": 12, "sessions": {"archived": 3, "empty": 7, "skipped_low_value": 5,
 "deferred": 1, "failed": 0}, "window_hours": 24}
```

统计口径：调用数取 `agent_memory_archive_call`；结果分布取 `agent_memory_archive_log.updated_at` 窗口内的 `outcome`。

## 7. 验收标准

- [x] 自动归档跳过低于门槛的会话，并记录 `skipped_low_value`；手动归档不跳过。
- [x] 预算耗尽时记录 `deferred`，同一小时内不重复调用；下一小时可继续。
- [x] 相同结论在不同会话中只入库一次；同会话增量归档不重复。
- [x] `confidence < min_confidence` 的条目被丢弃并可在执行证据中看到原因。
- [x] 单会话最多入库 `max_items_per_session` 条。
- [x] `archive_stats` 与 API 返回的调用数和结果分布与数据库一致。
- [x] 既有归档/时效测试全部通过，账本校验通过。

## 7.1 实现锚点

- `client/services/agent_memory.py`：`_meets_value_gate`、`archive_budget_available`、`record_archive_call`、`archive_stats`、`content_key`；归档条目循环中的置信度/去重/条数门禁。
- `client/app/memory_api.py`：`GET /api/local/memory/stats`。
- `client/settings.yaml.example`：`memory.archive` 配置。
- 测试：`tests/test_memory_archive.py`（价值门槛、预算、跨会话去重、置信度与条数上限、统计）、`tests/test_memory_api.py`（统计接口）。

## 8. 风险与取舍

| 风险 | 缓解 |
|---|---|
| 价值门槛误伤短而重要的结论 | 手动归档不受限；阈值可配置；先观察跳过样本 |
| 预算耗尽导致归档延迟 | 下一小时重试；手动可立即补跑 |
| 精确去重漏掉同义改写 | 先控制成本；语义去重作为后续独立评估 |
| confidence 依赖模型输出，可能不稳定 | 缺省视为通过，不因新字段阻断旧提取器 |
| 调用表增长 | 维护任务保留 30 天 |

## 9. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-12-12 | 初稿：自动归档价值门槛、小时/日预算、跨会话去重、置信度门禁、条数上限与统计接口 |
