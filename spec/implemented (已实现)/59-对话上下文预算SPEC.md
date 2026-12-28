# 对话上下文预算 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23_参考项目调研报告-CASE-AI量化系统.md` §16（P2）

## 1. 背景 / 目标

手写工具循环（spec 42 以来的 `chat_api.py`）有两处**硬编码**的上下文预算，读代码确认：

| 现状 | 位置 | 问题 |
|---|---|---|
| `TOOL_RESULT_MAX_CHARS = 8000` | `chat_api.py:344` | 单条工具结果上限**写死在代码里**，无法按部署调整；实测多只股票批量工具（如全市场扫描、形态雷达）**轻易超过 8k**，被截断后模型看不到后半段数据 |
| 最大轮次**写死两处**：手动循环 `max_rounds = 20`（撞上限时**已**提示"工具调用次数过多"）；可选 Agently 轨道 `action_loop(max_rounds=10)` | `chat_api.py:1192` / `:632` | 两处**不可配**（改一处漏一处）；手动循环虽已提示但无用量可观测（本轮跑了几轮、累计多少字符） |

参考项目把这两项做成可配预算。本 spec 落同一契约，并补**可观测**：本轮已用字符数、是否触达轮次上限，都在 SSE 与日志里可见。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 预算配置 `client/app/chat_budget.py`（新模块，纯配置 + 纯函数）

```python
DEFAULT_TOOL_RESULT_MAX_CHARS = 14400      # 12–16k 区间取中（原 8000）
DEFAULT_MAX_TOOL_ROUNDS = 20               # 与**手动循环**旧行为一致（原 20；Agently 轨道原为 10，接入后统一为 20）
HARD_CEILING_CHARS = 32000                 # 上限护栏：再大就失去"预算"意义
MIN_CHARS = 2000
MAX_ROUNDS_CEILING = 30

tool_result_limit() -> int          # 环境变量 QTRADER_TOOL_RESULT_MAX_CHARS
max_tool_rounds() -> int            # 环境变量 QTRADER_MAX_TOOL_ROUNDS
budget_snapshot() -> dict           # {"tool_result_max_chars", "max_tool_rounds", "source"}
```

- **环境变量覆盖**，非法值/越界值**回落默认**并记 warning（不抛）
- 护栏：`MIN_CHARS ≤ 值 ≤ HARD_CEILING_CHARS`；轮次 `1 ≤ 值 ≤ MAX_ROUNDS_CEILING`
- `budget_snapshot()` 额外返回 `source`（`default` / `env`），便于"为什么这次能返回 14k"的排查

### 2.2 接线 `client/app/chat_api.py`（最小侵入）

| 位置 | 改动 |
|---|---|
| `TOOL_RESULT_MAX_CHARS` | 保留常量名（兼容既有测试/引用），值改为 `tool_result_limit()` 的**求值结果**？ → 否：改为**默认值来源** `DEFAULT_TOOL_RESULT_MAX_CHARS`，`_truncate_tool_result` 的默认参数改为**运行时**取 `tool_result_limit()`（这样 env 生效、且可注入测试） |
| `_truncate_tool_result(text, limit=None)` | `limit` 缺省 → `tool_result_limit()`；**截断时保持既有 `_truncated` 结构**（不破坏 spec 41/42 的既有契约） |
| 工具循环轮次 | 手动循环（`:1192`）与 Agently `action_loop`（`:632`）**统一**改用 `max_tool_rounds()`（默认 20，保持手动循环旧行为；Agently 轨道 10→20，需在响应/文档说明） |
| 新增计数 | 每轮累计工具结果字符数；结束时把 `{"tool_chars_total", "rounds_used", "budget"}` 写日志（DEBUG/INFO） |

- **既有 SSE 事件形状不变**（spec 42 的 `{stage,detail}`/`{name,ok,summary}`/`{content}`/`{reason,stats}` 全部保留）
- 触达轮次上限属于"**如实告知**"：不让用户以为模型自己停了

### 2.3 不做的事

- **不做工具级差异化预算**（如"行情 32k / 新闻 8k"）：先统一可配；等真实数据说明哪类工具更需要额度再加（避免过早复杂化）
- **不做上下文压缩/摘要**（那是 RAG/Memory 的范畴，属 spec 43/44）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `tool_result_limit()` / `max_tool_rounds()`：无 env → 默认（14400 / 10）
- [x] env 覆盖生效；非法（非数字/0/负数）→ 回落默认
- [x] 越界（> 32000 / < 2000 / 轮次 > 30）→ 被夹到护栏内（或回落默认，行为需在测试中固定下来）
- [x] `budget_snapshot()` 的 `source` 正确反映 default/env
- [x] `_truncate_tool_result`：不超限原样返回；超限**保持 JSON 结构与 `_truncated` 字段**；`limit` 可注入
- [x] 默认上限**从 8000 提升到 14400**（有测试锁定，防止回归）
- [x] 触达轮次上限时会告知（响应/SSE 或日志至少一处，有测试）
- [x] 既有 chat 相关测试全绿（SSE 事件形状未变）
- [x] 文档已同步（spec 索引 + 报告 §16 状态）

## 4. 风险与前置依赖

- **前置依赖**：`client/app/chat_api.py`（spec 42 手写工具循环）、`settings.yaml`（可选）
- **风险等级**：低
- **主要风险**：① 提高单条上限会**增加 token 消耗与延迟** → 上限有护栏、可配、默认只从 8k 提到 14.4k（+80%，不是无限制）；② 触达轮次上限的语义变化可能影响既有测试 → 只**新增**字段与事件，不改既有形状
- **缓解措施**：纯配置模块便于测试；接线处保持向后兼容
- **预计工作量**：0.5 人天

## 5. 实现锚点

- 实现：`client/app/chat_budget.py`（`tool_result_limit` / `max_tool_rounds` / `budget_snapshot` / 护栏常量）
- 接线：`client/app/chat_api.py`（`_truncate_tool_result` 默认 limit 运行时取预算；手动循环 `:1196` 与 Agently `action_loop` `:633` **统一**用 `max_tool_rounds()`；`done` 统计新增 `tool_chars_total`/`rounds_used`/`budget`；每轮结束记用量日志）
- 测试：`tests/test_chat_budget.py`（**21 例**）+ 既有 chat 回归保持绿

### 实测证据（2026-09-23）

`budget_snapshot()` 默认输出：
```json
{"tool_result_max_chars": 14400, "max_tool_rounds": 20,
 "source": {"tool_result_max_chars": "default", "max_tool_rounds": "default"},
 "guards": {"min_chars": 2000, "hard_ceiling_chars": 32000, "max_rounds_ceiling": 30}}
```

**行为变化已锁测试**：14000 字符的工具结果在旧上限（8000）下会被截断、按新默认（14400）**完整返回**。

### 落地时对 spec 初稿的**自我更正**

初稿写"最大轮次硬编码 10，且没有任何提示" —— 读代码后发现**不准确**：
- 手动循环（默认轨道）其实是 `max_rounds = 20`，且撞上限时**已经**提示"（工具调用次数过多，请简化问题）"；
- `max_rounds=10` 是**可选 Agently 轨道**的 `action_loop`。
因此默认轮次取 **20**（保持手动循环旧行为），并把两处**统一**到预算模块（Agently 轨道 10→20，属行为变更，已在 spec 说明）；同时在 `done` 统计中补 `rounds_used`/`tool_chars_total`/`budget`，让"跑了几轮、用了多少额度"可观测。

- 实现：`client/app/chat_budget.py`
- 接线：`client/app/chat_api.py`（`_truncate_tool_result` 默认 limit、轮次上界、触顶告知、用量日志）
- 测试：`tests/test_chat_budget.py`（+ `tests/test_chat_api_plan_preview.py` 相关回归保持绿）

## 6. 兼容性影响

- **新增**：`chat_budget` 模块、两个环境变量、`truncated_by_rounds` 字段（响应）、用量日志
- **行为变更**：默认单条工具结果上限 **8000 → 14400**
- **不改动**：SSE 事件形状、`_truncated` 结构与语义、工具循环的其它逻辑
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §16；把硬编码 8000/10 改为可配 + 触顶如实告知 + 用量可观测） | - |
