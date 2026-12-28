# Agent 协作与评测体系 SPEC

- **状态**：implemented（多 Agent 见 97/106，评测见 93/108，盘后反思见本 Spec）
- **领域**：ai-agent
- **更新于**：2026-09-06
- **负责人**：QTrader

## 1. 背景 / 目标

Agent 记忆系统（43-SPEC）解决"记忆"问题后，还需要覆盖 AI Agent 其他核心知识点：**多 Agent 协作编排**、**Agent 评测（Eval）**、**Reflexion 反思闭环**。本 spec 为"广度"要求的最小化落地，各模块以跑通验证为目标，不做重型架构。

**目标**：

1. 多 Agent：4 角色（CHARLES/ZOE/ETHAN/KRIS）真正跑通协作流水线
2. Agent Eval：最小评测集，输出工具选择准确率 / 记忆检索命中率 / 幻觉率指标
3. Reflexion（盘后复盘）：交易日结束 → 反思 → 知识归档 → 下一轮可引用

## 2. 契约

### 2.1 多 Agent 协作

> **本节为历史设计**。显式角色编排见 [97-SPEC](<../implemented (已实现)/97-Supervisor多Agent重构SPEC.md>)，普通对话见 [106-SPEC](<../implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>)；评测从 [评测指南](../../tests/eval/README.md) 进入。本页维护盘后反思的执行契约。

**实现文件**：`demo/multi_agent_demo.py`（demo 级，不入库 client）

**Orchestrator-Worker 流程**：

```
输入: 股票池 [600519.SH, 000858.SZ]
↓
角色 1 (ZOE): 研报分析 → 输出 analysis.json（独立 LLM 调用，system=zoe-analysis SKILL）
↓
角色 2 (ETHAN): 基于 analysis → 制定交易计划（独立 LLM 调用，system=ethan-plans SKILL）
↓
角色 3 (KRIS): 基于计划 → 风控校验（独立 LLM 调用，system=kris-risk SKILL）
↓
输出: 结构化最终报告
```

**不变量**：每个角色一次独立 LLM 调用；前序输出作为后序输入上下文；不强制 TriggerFlow（规避 Windows 下 record store fsync 坑）

**回归验证**：`demo/multi_agent_demo.py` 能完整跑通并输出三阶段结果

### 2.2 Agent 评测（Eval）

**实现文件**：`tests/eval/`（`cases/agent_cases.json` + `assertions.py` + `runner.py` + `report.py`），本 spec 只定指标，落地契约见 `93-量化Agent行为评测Harness SPEC.md` §2。

| 评测指标 | 测试集 | 验证方式 | 期望阈值 |
|---------|--------|---------|---------|
| 记忆检索命中率 | 10 条 seed 知识 + 10 条查询 | pytest，调 `search_knowledge` 断言 top_k 命中 | ≥ 80% |
| 工具选择准确率 | `tool-select-*` 用例（≥ 2 条） | host 侧校验实际 `tool_calls` 与期望集合 | ≥ 70% |
| 幻觉率（代理指标） | 全部用例 | 回答数字与工具结果比对，统计未命中占比 | ≤ 10% |

**执行方式**：`python -m tests.eval.runner --report tests/eval/reports/`（mock 默认，CI 可跑）；`--live` 人工执行；`--baseline` 做退化对比。**不再依赖 `client/services/agent_eval.py`**。

**不变量**：评测数据集外置为数据文件（不再内联硬编码）；6 类断言全部由 host 侧确定性判定，**不引入二次模型评判**；mock 模式不联网。

### 2.3 盘后反思

当天定时复盘在行情就绪后调用 review_worker.run_daily_review。该服务按标的读取已有观点、规则或教训，使用当日证据生成可回查的复盘条目。无持仓或没有相关知识时跳过；输出不可解析时记录错误并保留原有知识。成功条目以 lesson 类型进入记忆库，按来源标识去重。历史报表查询和历史回算不调用定时反思。

## 3. 验收标准

- [x] 多 Agent 协作和普通对话执行已由 97、106 落地。
- [x] 评测由 93 和 108 的 Harness 统一维护。
- [x] 反思覆盖无持仓、无知识、生成写入、重复运行及无效输出。
- [x] 自动反思与业务归档分别留有执行证据。

## 4. 风险与前置依赖

- **前置依赖**：依赖 43-SPEC（记忆系统）提供 `agent_knowledge` 表和存取接口；依赖现有 SKILL.md（zoe-analysis/ethan-plans/kris-risk）
- **风险等级**：低
- **主要风险**：
  1. 多 Agent demo 的 LLM 输出不一致导致流水线中断（JSON 解析容错+重试缓解）
  2. Eval 集数据量小，指标代表性有限
- **缓解措施**：
  1. demo 级允许 LLM 输出异常时用默认空结构继续，记录 warning
  2. 评测指标仅代表门禁，不代表绝对质量
- **预计工作量**：3 天（多 Agent 1 天 + Eval 1 天 + 复盘 1 天）

## 5. 实现锚点（implemented 时填）

- 多 Agent：`client/app/supervisor.py`、`client/app/role_agents.py`（97-SPEC）
- 评测：`tests/eval/runner.py`、`tests/eval/assertions.py`、`tests/eval/cases/agent_cases.json`（93-SPEC）
- Reflexion：client/services/review_worker.py、client/services/task_registry.py、tests/test_review_worker.py。

## 6. 兼容性影响

- **公共 import / API 路由**：无新增 API 端点；demo 级多 Agent 不入库 client
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|------|---------|----------------|
| 2026-09-06 | 初稿：多 Agent 协作 + Eval + Reflexion 最小落地 | Agent 简历项目知识点落地 |
| 2026-10-16 | **§2.2 Agent 评测部分由 `planned (待实现)/93-量化Agent行为评测Harness SPEC.md` 落地细化**：用例数据文件化（`tests/eval/cases/agent_cases.json`）、5 类 host 侧确定性断言、`--baseline` 退化对比；**不引入模型二次评判**的不变量与「主观项只能人工抽检」的代价在该 spec 中写明。§2.1 多 Agent demo 与 §2.3 Reflexion **不在 93-spec 范围内**，仍按本 spec 原样保留。另：简历上「22 用例 / 5 类断言 / pass_rate 0.955」经核实**只属销售项目**，量化侧不得引用该数字 | 简历能力补齐（`docs/2026-10-16-简历能力补齐SPEC修改方案.md` §2.3 / Phase 8） |
| 2026-10-21 | 复核：§2.1 已由 97-SPEC 落地、§2.2 已由 93-SPEC 落地，§5 锚点中的 `agent_eval.py` / `test_agent_eval.py` 不存在；Reflexion 仍未实现，故状态改为 partially | 101-SPEC |

| 2026-11-26 | 核对现行盘后反思与知识写入的用例，统一 93、97、106、108 的入口并迁入已实现。 |
