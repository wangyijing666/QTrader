# 审批门 TTL 与 eligible 预校验 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent / workflow
- **更新于**：2026-12-21
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §13（P1）

## 1. 背景 / 目标

交易计划 Workflow（spec 23）的人工确认门**没有时限也没有前置校验**：

| 现状（读代码确认） | 问题 |
|---|---|
| `_EXECUTIONS[execution_id]` 的条目只有 `interrupt/stage/confirm_event/...`，**没有创建时间、没有过期** | 用户不确认，条目与后台 worker 线程**一直挂着**（线程泄漏面）；`/confirm` 对几天前的门照样生效 |
| `status` 只接受 `confirmed` / `cancelled`（"修改"靠 `preview_edited` 表达） | **没有 `expired`**，也无法区分"过期未确认"与"用户取消" |
| 发起前不检查任何前置条件 | 空持仓/已有挂起门/数据停滞时，用户照样发起，走到一半才 ABORT 或落库脏数据 |

参考项目的人工确认门带 TTL 与预校验。本 spec 落同一契约，并**把状态逻辑抽成纯模块**（可测，不依赖异步 workflow）。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 纯逻辑模块 `client/services/approval_gate.py`

```python
DEFAULT_TTL_SECONDS = 300
new_gate(execution_id, interrupt, ttl=DEFAULT_TTL_SECONDS, now=None) -> dict
gate_status(entry, now=None) -> str          # pending | confirmed | cancelled | expired
remaining_seconds(entry, now=None) -> int    # 过期返回 0
expire_if_needed(entry, now=None) -> bool    # 就地标记 expired，返回是否本次刚过期
check_eligibility(positions_count=0, has_pending_gate=False,
                  data_stale=None, warnings=None, now=None) -> dict
```

- 门条目在原有字段上**新增**：`gate_created_at`(str)、`expires_at`(str)、`ttl_seconds`(int)、`status`(str)
- `gate_status`：`status` 为 `confirmed/cancelled` 时**以它为准**（终态不可逆）；否则按 `now ≥ expires_at` 判 `expired`；未过期 → `pending`
- `expire_if_needed`：终态不覆盖；仅把 `pending` 且已过期者标为 `expired`（幂等）
- **时间以字符串 `%Y-%m-%d %H:%M:%S` 落库/返回**（与项目既有风格一致），内部解析用 `datetime`
- `check_eligibility` 输出：
  ```json
  {"eligible": true, "reasons": [], "warnings": ["数据 5 项滞后（采集已停滞，计划可能基于旧数据）"],
   "checked_at": "..."}
  ```
  - **`eligible=false` 的硬条件（`reasons`）**：
    1. `positions_count is None` 表示未能核实账户、证券或持仓完整性，提示检查 QMT 账户与共享服务。
    2. `positions_count <= 0` 表示经核实没有非零持仓，提示当前无持仓。
    3. `has_pending_gate` → "已有未过期的确认门，请先确认或取消（同时只允许一个）"
  - **软条件（`warnings`，不阻断）**：`data_stale` 为真 → 提示数据停滞；调用方传入的额外 `warnings` 合并
  - 纯函数：不触库、不抛；`now` 可注入

### 2.2 接线 `client/app/plan_flow_api.py`（最小侵入）

| 位置 | 改动 |
|---|---|
| `_put(entry)` | 缺 `expires_at` 时用 `new_gate` 补齐 TTL 字段（集中一处，覆盖所有创建路径） |
| `GET /pending` | 返回 `status` / `expires_at` / `remaining_seconds`；已过期 → `pending=false` + `status="expired"` |
| `POST /confirm` | **过期门拒绝**：`409` + `{"code":409,"data":{"status":"expired"}}`，同时把 worker 的 `confirm_value` 置为 `{"status":"cancelled"}` 并唤醒，避免线程继续挂着 |
| `GET /flow/eligibility` | 发起前按 105 和 109 的同一持仓证据核对正股数的证券，区分不可核验和已核实空仓。保留是否已有未过期门和数据新鲜度，返回 §2.1 结构。回归见 `tests/test_account_source_isolation.py`。 |
| `POST /flow` | 预校验不通过 → `409` + `reasons`（不启动 workflow） |

- `expired` 与"用户取消"在**状态上可区分**（`expired` vs `cancelled`），前端可给不同文案
- **`modified` 不新增状态**：沿用现状——`confirmed` + `preview_edited` 表达"修改后确认"，在响应里显式给出 `edited: true|false`

### 2.3 边界

- TTL 可通过 `QTRADER_APPROVAL_TTL` 环境变量覆盖（默认 300s）；非法值回落默认
- 过期的门在 `/pending` 被读取时**惰性清扫**（无需后台定时器）；已清扫的门再次 `/confirm` 仍返回 `expired`
- 早期审批门只存在于进程内。当前审批及 TTL 终态保存在 MySQL，恢复和幂等回查遵循 [109](109-交易计划确认持久化与故障恢复SPEC.md)。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `new_gate` 生成 `gate_created_at/expires_at/ttl_seconds/status=pending`；`ttl` 可注入
- [x] `gate_status`：未过期 `pending`；到点 `expired`；终态（confirmed/cancelled）**不可被过期覆盖**
- [x] `remaining_seconds`：正常递减、过期返回 0、终态返回 0
- [x] `expire_if_needed` 幂等（二次调用返回 False）
- [x] `check_eligibility`：空持仓 → 不通过（含中文原因）；已有挂起门 → 不通过；数据停滞 → 通过但带 warning；全部正常 → `eligible=true` 且 `reasons=[]`
- [x] `/confirm` 对过期门返回 409 + `status=expired`，**且不把用户的确认写入**（不落库）
- [x] `/pending` 对过期门返回 `pending=false` 且 `status=expired`
- [x] `/flow/eligibility` 端点 200 + 结构；`/flow` 在不合格时 409 且**不启动 workflow**
- [x] TTL 环境变量覆盖生效；非法值回落默认
- [x] 真实 HTTP 实测：三种状态（pending / expired / cancelled）可复现
- [x] 文档已同步（spec 索引 + 报告 §13 状态）

## 4. 风险与前置依赖

- **前置依赖**：`client/workflow/trade_plan_flow.py`、`client/app/plan_flow_api.py`（spec 23）、`data_inventory`（47）用于数据新鲜度
- **风险等级**：中
- **主要风险**：① 过期清扫唤醒 worker 时若 loop 已停止 → 需兜底（`call_soon_threadsafe` 包 try）；② 预校验可能与真实持仓变化有小窗口偏差 → 明确它只是**前置提示**，真正的空持仓仍由 Workflow 的 ABORT 兜底；③ TTL 太短会误杀正在思考的用户 → 默认 300s 且可配，前端显示剩余秒数
- **缓解措施**：逻辑抽纯模块 + 可注入 `now`；API 层只做薄接线
- **预计工作量**：1 人天

## 5. 实现锚点

- 实现：`client/services/approval_gate.py`（`new_gate` / `gate_status` / `remaining_seconds` / `expire_if_needed` / `mark` / `check_eligibility` / `pending_gate_exists`）
- 接线：`client/app/plan_flow_api.py`（`_put` 补 TTL；`/pending` 报状态与剩余秒；`/confirm` 过期门 409 + 唤醒 worker；新增 `GET /flow/eligibility`；`/flow` 已有挂起门 409）
- 测试：`tests/test_approval_gate.py`（**35 例**：状态机 12 + 预校验 8 + API 接线 14 + `create_app` 注册断言）

### 实现要点（对应 spec §2.2）

| 场景 | 行为 |
|---|---|
| 门未过期 `/pending` | `pending=true`、`status=pending`、`remaining_seconds>0`、`ttl_seconds` |
| 门已过期 `/pending` | 惰性清扫 → `pending=false`、`status=expired`，并落 `expired_at` |
| 过期门 `/confirm` | **409 + status=expired**；**用户的"确认"不写入**，而是置 `{"status":"cancelled"}` 唤醒 worker（不让线程继续挂着） |
| 正常 `/confirm` | `status=confirmed`、`edited` 反映是否带 `preview_edited`（**"修改"仍表达为 confirmed+edited**，不新增状态） |
| 已有未过期门时 `/flow` | **409** + `reasons`，**不启动 workflow** |
| `GET /flow/eligibility` | 持仓数 + 是否有未过期门 + 数据停滞（软），返回 `eligible/reasons/warnings` |

> 实测踩坑（测试层）：`plan_flow_bp` 的路由前缀在 **Blueprint 构造时**已固定为
> `/api/agent/trade-plan`，测试自建 app 时不能按 `/pending` 直连——已按真实前缀断言，
> 并保留 `create_app` 注册断言。

- 实现：`client/services/approval_gate.py`
- 接线：`client/app/plan_flow_api.py`（`_put` / `/pending` / `/confirm` / `/flow` / 新增 `/flow/eligibility`）
- 测试：`tests/test_approval_gate.py`

## 6. 兼容性影响

- **新增**：`approval_gate` 模块、`GET /api/agent/trade-plan/flow/eligibility`、门条目的 4 个新字段
- **行为变更**：`POST /confirm` 对**过期**门由"照常生效"改为 **409**；`POST /flow` 在空持仓/已有挂起门时 **409**（此前会启动后 ABORT）
- **不改动**：`modified` 语义（仍为 confirmed + preview_edited）、`trade_plan_flow.py` 的流程本身
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自调研报告 §13；状态逻辑抽纯模块、过期门拒绝确认并唤醒 worker、补 eligible 预校验端点） | - |
