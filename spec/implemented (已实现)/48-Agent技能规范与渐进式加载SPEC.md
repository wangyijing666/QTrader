# Agent 技能规范与渐进式加载 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent
- **更新于**：2026-09-23
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §13.1（P0 第 1 项）

## 1. 背景 / 目标

我方 5 个技能（`client/prompts/skills/*/SKILL.md`）是**角色卡**格式：`# 角色名: 角色` + `## 职责 / ## 能力 / ## 约束 / ## 与 Action 的配合`。存在三个问题：

1. **无机器可读元数据**：没有 `name` / `description(WHAT+WHEN)` / `keywords`，因此**无法按描述选技能**，也无法被工具/评测消费；
2. **全文注入**：`agent.py::_load_skills()` 读全部 SKILL.md，`chat_api._build_system_prompt_with_skills()` 把它们**全部拼进 system prompt**（`[技能]` + `join`）——每轮请求都带上与本次问题无关的技能全文，白付 token；
3. **只给单跳映射**：`## 与 Action 的配合` 只有"问 X → 调 Y"的一跳对应，缺少**场景 → 多步工具序列**（参考项目 `write-report/SKILL.md` 给出 5 种研报场景 × 每场景 3~5 步推荐序列）。

目标：把技能从"角色卡"升级为**可路由的技能库**——目录（name + description + 关键工具）常驻，命中技能才注入全文；同时把"场景 → 多步工具序列"与负向约束（禁止事项）写进技能。

**关键取舍（与参考项目的差异）**：参考项目（nanobot）靠 `read_file` 工具让**模型自己按需读取** SKILL.md。我方**不新增工具**（新增会牵动 31 个工具的计数契约、前端 `ALL_TOOL_NAMES`、多份文档），改用**确定性关键词路由**：由用户消息命中 `keywords` 选出技能全文注入。代价是路由不依赖模型判断（更可测、无失败态），收益是不改工具面。
> 注（2026-09-24）："31 个工具"为当时基线；62-AI工具集扩展SPEC 后为 36。此处的**取舍本身仍成立**——渐进式加载不改工具面，新增的 5 个工具是能力补口，与技能路由无关。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 SKILL.md 格式（frontmatter + 正文结构）

```markdown
---
name: charles-data              # 必须与目录名一致
description: "提供行情/K线/新闻/财务/宏观/板块数据与市场解读。当用户询问股价、走势、数据、消息、板块、大盘时使用。"
keywords: 行情, 股价, 现价, K线, 走势, 分时, 新闻, 消息, 财报, 研报, 宏观, 板块, 涨停, 情绪, 大盘, 数据
tools: get_market_quote, get_kline_data, get_stock_news, get_macro_indicators, get_report_data, get_sector_sentiment, web_search
---

# Charles: 数据官
## 职责
## 适用场景（触发词）
## 能力
## 与 Action 的配合（场景 → 多步工具序列）
## 约束（必须遵守 / 禁止事项）
```

- `description` **必须同时含 WHAT 与 WHEN**，WHEN 用「当…时使用」句式（与参考项目规范一致）
- `keywords`：**中文逗号分隔**，是**路由契约**（`select_skills` 只按 keywords + name 打分，不做分词/语义）
- `tools`：该技能主要使用的 Action 名（供目录常驻展示"意图→工具"映射，避免未命中技能时完全看不到能力边界）
- 正文**必须保留**原有 `职责 / 能力 / 约束` 信息，并新增 `适用场景（触发词）` 与"多步工具序列"

### 2.2 `client/prompts/loader.py` 新增 API

| 函数 | 契约 |
|---|---|
| `parse_frontmatter(text) -> (dict, str)` | 解析 `---` 包裹的 YAML frontmatter；无 frontmatter → `({}, text)`；YAML 非法 → `({}, text)` 不抛 |
| `list_skills(dir=None) -> list[dict]` | 扫描技能目录，按 `name` 升序返回 `{name, description, keywords: list[str], tools: list[str], path}`；目录不存在 → `[]` |
| `load_skill(name) -> str` | 返回该技能**正文**（剥离 frontmatter）；未知 name / 非法 name → `''` |
| `select_skills(message, limit=2) -> list[str]` | 确定性路由：命中 `keywords` 计 3 分/个、命中 `name` 计 4 分；仅返回 score>0 者，按 `(score desc, name asc)` 排序取前 `limit`；空/None 消息 → `[]` |
| `skills_catalog() -> str` | 常驻目录文本，每技能一行：`- name: description（关键工具: a, b）`；无技能 → `''`；**总长 < 3000 字符**（有测试） |

### 2.3 注入策略 `chat_api._build_system_prompt_with_skills(base, message='')`

环境变量 `SKILL_INJECTION` 控制（缺省 `auto`）：

| 模式 | 行为 |
|---|---|
| `auto`（默认） | `[技能目录]`（`skills_catalog()`）+ 命中技能（`select_skills(message, limit=2)`）的**全文**；无命中 → 只给目录 |
| `full` | **等价旧行为**：全部技能全文拼接（回退开关） |
| `catalog` | 只给目录，不给任何全文 |

- 两个调用点（`chat_api.py` 普通对话 / 交易计划确认路径）都要把**当前用户消息**传进去
- 无技能可加载 → 返回 `base`（不追加空块）

### 2.4 不变量 / 边界

- **工具面不变**：不新增 Action（`manager.count()` 仍为 31，`tests/test_action_registration.py` 无需改动）
  > ⚠️ **已被 62-AI工具集扩展SPEC（2026-09-24）有意取代**：该批次为把 spec 46–61 的简报/诊断能力暴露给模型，新增 5 个纯读工具（31 → 36），并同批完成计数契约、前端映射与本文件 §2.4 相关断言的全部同步。**本 spec 真正要守的意图未变**：不引入 `read_file` 类"让模型自己读技能"的工具，渐进式加载靠确定性关键词路由。
- **向后兼容**：`SKILL_INJECTION=full`（或函数传 `mode="full"`）与旧行为逐字等价
- **降级安全**：frontmatter 缺失/非法 → 技能仍在 `list_skills()` 中（`description` 回退为正文首行，`keywords/tools` 为空）→ 不影响加载；此时 `select_skills` 永不命中它（靠目录仍可见）
- **确定性**：同一 `(message, limit)` 结果稳定（无随机、无时间依赖）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 5 个 SKILL.md 均有合法 frontmatter：`name` == 目录名、`description` 含「当…时使用」、`keywords`/`tools` 非空
- [x] 正文保留原 `职责/能力/约束` 全部信息（逐文件锚点断言，比对前剥离 markdown 加粗），且新增 `适用场景`、多步工具序列（`→` 或 第一/二/三步）与禁止事项
- [x] `parse_frontmatter` / `list_skills` / `load_skill` / `select_skills` / `skills_catalog` 全部有测试（含无 frontmatter、非法 YAML、无闭合分隔符、未知 name、路径穿越、空消息、空目录边界）
- [x] `select_skills` 五个角色各命中（数据/策略/下单/风控多例），空消息 → `[]`，多意图 ≤ limit 且顺序稳定；**交易计划类消息专测必命中 `trade-plan`**
- [x] `skills_catalog()` 含全部 name/description/tools，实测 **1159 字符**（< 3000）
- [x] `auto` 模式：命中技能全文注入、**未命中技能正文不注入**（`# 交易计划生成 Skill` 不出现而 `trade-plan` 仍在目录中）
- [x] `full` 模式包含全部技能（回退开关，等价旧行为）；`catalog` 模式不含任何正文
- [x] **体积收益实测**（基础提示 3000 字符时）：auto 模式为 full 的 **42%~64%**（数据 45% / 策略 44% / 下单 43% / 风控 42% / 交易计划 64% / 无命中 33%）
- [x] 工具数不变（31）、既有测试全绿（`test_action_registration`；`test_chat_api_plan_preview` 的 3 例按新契约有意更新并**新增 2 例**）
- [x] **真实 LLM 冒烟**（`demo/smoke_skill_injection.py`）：交易计划消息**只调用 `generate_trade_plan`**（未调任何其他工具）、`ok=True`、输出格式符合技能约定
- [x] 类型检查 + 测试全绿（后端 1208 passed / 12 skipped）；文档已同步

## 4. 风险与前置依赖

- **前置依赖**：`client/prompts/loader.py`（既有 YAML 加载）、`chat_api._build_system_prompt_with_skills`（2 个调用点）、`agent.py::_load_skills`（Agently 路径保持原样）
- **风险等级**：中低（改动 system prompt 组装）
- **主要风险**：① 路由漏命中 → 技能全文缺失、模型看不到详细流程 → 缓解：**目录常驻**（name+description+关键工具始终可见）+ 无命中时仍给目录；② 关键词膨胀导致多技能同时命中 → `limit=2` 上限 + 按分数排序；③ 交易计划技能是**强流程约束**（禁止调用其他工具），若被路由漏掉会走偏 → 测试专门锁定 `交易计划/确认写入` 消息必须命中 `trade-plan`
- **缓解措施**：环境开关 `SKILL_INJECTION=full` 一键回退旧行为；纯函数实现便于单测
- **预计工作量**：1 人天

## 5. 实现锚点

- 实现：
  - `client/prompts/loader.py::parse_frontmatter` / `list_skills` / `load_skill` / `select_skills` / `skills_catalog`（+ `SKILLS_DIR`、`_split_list`）
  - `client/app/chat_api.py::_build_system_prompt_with_skills`（新增 `message` / `mode` 参数，三模式）、`_skill_injection_mode`（读 `SKILL_INJECTION`）
  - 两个调用点均传入当前用户消息：`_build_chat_messages`（`:815`）、`chat_stream.generate`（`:1280`）
- 技能文档：`client/prompts/skills/{charles-data,zoe-analysis,ethan-plans,kris-risk,trade-plan}/SKILL.md`
  （各含 frontmatter `name/description/keywords/tools` + `适用场景（触发词）` + `与 Action 的配合（场景 → 多步工具序列）` + `约束（必须遵守 / 禁止事项）`）
- 测试：
  - `tests/test_skills.py`（43 例：frontmatter 规范 / 正文信息保全 / 五个 API 契约与边界 / 路由 / 三种注入模式 / 体积收益 / 工具面不变）
  - `tests/test_chat_api_plan_preview.py::TestSystemPromptWithSkills`（3 例按新契约更新 + 新增 2 例：未命中不注入正文、full 回退）
- 冒烟脚本：`demo/smoke_skill_injection.py`（真实 LLM 端到端：SSE 事件解析 + 工具序列断言）
- 实测证据（2026-09-23）：
  | 项 | 数值 |
  |---|---|
  | 技能目录常驻体积 | **1159 字符** |
  | auto / full 提示长度（基础 3000 字符） | 数据 5603/12563（45%）、策略 5533/12563（44%）、下单 5372（43%）、风控 5285（42%）、交易计划 8083（64%）、无命中 4168（33%） |
  | 真实 LLM 冒烟 | 「帮我生成交易计划」→ 仅调 `generate_trade_plan`（`ok=True`），输出"已为圣龙股份(600756.SH)生成交易计划预览…"；「茅台现在股价多少」→ 答 `1251.24 元`（真实行情） |
- 文档 / 示例：本 spec；`spec/README.md` 索引；调研报告 §13.1

## 6. 兼容性影响

- **公共 import / API 路径**：`client.prompts.loader` **新增**函数（既有 `load_prompt`/`render_prompt` 不动）；`_build_system_prompt_with_skills` 新增可选参数 `message`（默认值为空 → 行为等于"只给目录"，**注意**：这与旧的"全文注入"不同，故缺省模式由 `SKILL_INJECTION` 决定，默认 `auto`）
- **弃用**：无（`agent.py::_load_skills` 保留给 Agently 注入路径）

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿（源自参考项目调研报告 §13.1 P0） | - |
| 2026-09-23 | 落地：5 个 SKILL.md 补 frontmatter + 场景化多步工具序列 + 禁止事项；loader 新增技能库 API；chat_api 三模式渐进式注入（默认 auto）；43 例新测试 + 真实 LLM 冒烟；提示体积降到 42%~64% | - |
