# 记忆归档与时效增强 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-12-12
- **负责人**：QTrader
- **前置**：[43-Agent记忆系统与RAG-SPEC](../implemented%20(已实现)/43-Agent记忆系统与RAG-SPEC.md)（2026-12-12 修订）

## 1. 背景

2026-12-12 的修复解决了三件事：自动归档默认开启、归档不再死盯最新一条、观点/结论按时间与持仓指纹过期。真实流量验证后仍存在以下缺口：

1. **会话只能归档一次**：同一会话续聊追加的新消息永远不会再被沉淀。
2. **队列仍有上限**：只扫描最近 30 个候选，近期全是空产出时更早的未归档会话永远轮不到。
3. **事实过期粒度粗**：持仓指纹是账户级哈希，任意一只股票变动会让全部 portfolio 类结论一起失效，且用户看不到失效原因。
4. **过期即硬删**：事实误判或 TTL 配错不可恢复。
5. **失败无退避**：归档 LLM 失败后每轮重复尝试；空产出则永久跳过，缺少中间状态。
6. **清理依赖对话**：长期不对话时过期数据仍留在库中。
7. **读路径实时调 QMT**：列表/检索会触发持仓查询，QMT 抖动会拖慢接口。

## 2. 目标与非目标

### 2.1 本轮目标（P0 + 选定 P1）

- 会话增量归档：文件修改时间/大小变化后重新进入队列。
- 未归档队列：扫描全部会话文件，按已处理集合过滤后再取 `limit` 个，无固定窗口。
- 标的级事实过期：组合级与个股级指纹分开；记录失效原因。
- 软删除与恢复：过期条目先标记 `deleted_at`，保留 7 天后硬删；提供恢复接口。
- 失败退避：记录 attempts / next_retry_at / last_error，指数退避。
- 指纹短缓存：30 秒进程内缓存，降低 QMT 依赖。
- 每日维护任务：定时清理过期并硬删回收站到期条目。

### 2.2 非目标（本轮不排期）

- 归档成本预算与最小价值门槛（P1-6）。
- 入库去重与置信度门禁（P1-7）。
- 多用户 principal 隔离（P1-10）。
- 记忆生命周期 UI、schema 版本表、时区统一、持久任务队列/分布式锁（P2）。

## 3. 数据契约

### 3.1 `agent_knowledge` 新增列

| 列 | 类型 | 语义 |
|---|---|---|
| `deleted_at` | DATETIME NULL | 软删除时间；NULL=有效 |
| `expire_reason` | VARCHAR(32) NULL | `ttl` / `fact_changed` / `manual` |

既有 `expires_at`、`fact_scope`、`fact_hash` 含义不变。事实指纹口径：

- `fact_scope=portfolio` 且 `stock_code` 非空：该标的的 `(数量, 成本价)` 指纹。
- `fact_scope=portfolio` 且 `stock_code` 为空：账户级指纹 `(全部标的, 数量, 成本价)`。
- 指纹不可用（QMT 离线/空桩）→ 保存时放弃 scope，退化为纯时间过期。

### 3.2 `agent_memory_archive_log` 新增列

| 列 | 类型 | 语义 |
|---|---|---|
| `source_mtime` | BIGINT NULL | 归档时的文件 mtime（纳秒） |
| `source_size` | BIGINT NULL | 归档时的文件字节数 |
| `attempts` | INT NOT NULL DEFAULT 0 | 失败次数 |
| `next_retry_at` | DATETIME NULL | 下次允许重试的时间 |
| `last_error` | VARCHAR(255) NULL | 最近一次失败摘要 |

判定规则：

- 文件 `(mtime, size)` 与日志一致 → 已处理，跳过。
- 任一不一致 → 视为有新内容，重新归档。
- `outcome=empty` 且文件未变 → 跳过；文件变化后重试。
- `outcome=failed` 且 `next_retry_at > NOW()` → 跳过；到期后重试。
- 历史行无 mtime/size → 以知识表 `source_session` 判断是否已归档。

### 3.3 接口

| 接口 | 变更 |
|---|---|
| `GET /api/local/memory` | 只返回 `deleted_at IS NULL` 且未过期 |
| `GET /api/local/memory/search` | 同上 |
| `POST /api/local/memory/archive` | 响应保持 `archived/embedded/purged`；`purged` 为本次软删除条数 |
| `POST /api/local/memory/<id>/restore` | **新增**：恢复 7 天内被自动清理的条目；返回 200/404 |
| `DELETE /api/local/memory/<id>` | 保持硬删除（用户手动删除不可恢复） |

`memory` 配置新增：

- `ttl_days`（已有，默认 30）
- `recycle_days`（默认 7）：软删除保留天数
- `archived_fact_ttl_seconds`（默认 30）：持仓指纹缓存秒数

## 4. 关键流程

### 4.1 归档队列

```text
列出会话目录全部 *.jsonl（按 mtime 倒序）
→ 读取已处理集合（日志表 + 知识表 source_session）
→ 按 limit 选取未处理或源文件已变化的会话
→ 仅加载被选中会话的正文
→ 提取、落库、写日志（含 mtime/size/outcome）
```

失败时写 `outcome=failed`、`attempts+1`、`next_retry_at=now+2^attempts`（上限 24h）。空产出写 `outcome=empty`，同样记录 mtime/size。

### 4.2 事实过期

```text
读取所有活跃 fact_scope 行
→ 按 scope 计算一次指纹映射（组合级 + 各标的级，30s 缓存）
→ 逐行比较：有 stock_code 用标的指纹，否则用组合指纹
→ 不一致：expires_at=NOW(), expire_reason='fact_changed'
```

QMT 不可用 → 使用缓存；无缓存则跳过，不标记。

### 4.3 清理

```text
purge_expired_knowledge():
  刷新事实过期
  UPDATE ... SET deleted_at=NOW(), expire_reason=COALESCE(expire_reason,'ttl')
  WHERE 已过期 AND deleted_at IS NULL
  返回软删除条数

memory_maintenance():
  purge_expired_knowledge()
  DELETE WHERE deleted_at <= NOW() - INTERVAL recycle_days DAY
```

调度器每日 03:30 执行 `memory_maintenance`；手动/自动归档仍调用 purge。

## 5. 验收标准

- [x] 同一会话追加消息后再次归档，新增内容可被提取；未变化时不会重复调用 LLM。
- [x] 构造 40 个已处理/空产出会话 + 1 个有结论会话，归档最终能命中该会话。
- [x] 卖出 A 后：A 相关记忆失效，B 相关记忆保留；组合级仓位结论失效；`expire_reason=fact_changed`。
- [x] QMT 不可用时不清空任何事实型记忆；恢复后下一次刷新正常判定。
- [x] 过期条目列表/检索立即不可见，但在 `recycle_days` 内可恢复；到期后被硬删除。
- [x] LLM 连续失败时按退避间隔重试，不每轮重复调用；错误摘要可在日志表查看。
- [x] 定时任务注册成功，不依赖对话也会执行清理。
- [x] `tests/test_spec_ledger.py`、记忆相关测试与前端类型检查全部通过。

## 5.1 实现锚点

- `client/services/agent_memory.py`：`_recent_sessions` / `_session_needs_archive` / `_log_archive`（增量与退避）、`_portfolio_fingerprints` / `_refresh_fact_expiry`（标的级事实过期）、`purge_expired_knowledge` / `memory_maintenance` / `restore_knowledge`（软删除与维护）。
- `client/services/local_db.py`：`_migrate_agent_memory_enhancements`；`_SCHEMA` 同步列与索引。
- `client/app/memory_api.py`：`POST /api/local/memory/<id>/restore`。
- `client/services/task_scheduler.py`：`memory_maintenance` 每日 03:30。
- 测试：`tests/test_agent_memory.py`、`tests/test_memory_archive.py`、`tests/test_memory_api.py`、`tests/test_task_scheduler.py`。

## 6. 风险与取舍

| 风险 | 缓解 |
|---|---|
| 全目录扫描随会话数增长 | 只读目录元数据；正文仅加载选中的 `limit` 个 |
| 文件变化判定用 mtime/size，可能漏掉同大小改写 | 会话只追加不改写；同时保留 msg_count 作为可选增强 |
| 标的级失效仍可能过度（同名代码换策略） | 保留组合级兜底；失效原因可审计，后续可人工恢复 |
| 软删除让库体积增长 | 7 天硬删；每日维护任务 |
| 失败退避可能延迟有效归档 | 上限 24h；会话变化可立即重新触发 |

## 7. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-12-12 | 初稿：P0 增量归档/队列/标的级事实/软删除 + P1 退避/缓存/定时维护；成本门槛、去重、多用户等列为非目标 |
