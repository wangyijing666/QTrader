# CLAUDE.md

本项目是一个基于 **活 Spec (Living Spec)** 方法论开发的量化交易软件，用 Claude Code 逐步实现。请先理解这份文件的定位：你读到的 spec 文档不是"过期的参考"，而是**待实现的契约**。

> **注意**：仓库根的 `AGENTS.md` 是本文件的副本（仅替换标题、「Claude Code」→「Codex」与自身文件名），**两者需同步维护**——改完 `CLAUDE.md` 必须把同样的改动同步到 `AGENTS.md`，避免两份工作守则漂移。

---

## 入门：从 spec 出发

- **本仓库 = Spec 状态账本 + 可运行代码**：契约与进度记在 `spec/`（`planned (待实现)/` = 待实现契约，`implemented (已实现)/` = 已落地契约，`archived (已归档)/deprecated (废弃)/` = 已废弃设计），代码在 `client/`（Flask 后端 + Vue3 前端）+ `tests/`。你的工作是把 `spec/planned (待实现)/` 中的契约变成可运行的 Python 代码。
- 每次开始新任务前，先读对应的 spec 文件——它定义了这个模块的契约、接口、验收标准和实现锚点。
- 代码写完后，把对应的 spec 从 `planned (待实现)/` 移到 `implemented (已实现)/`，更新状态和实现锚点，然后更新 `spec/README.md` 索引。
- **实验性代码写在 `demo/` 下**，验证通过后再正式搬到 `client/` 主模块。
- **spec 清单与各条目的当前状态以 [spec/README.md](spec/README.md) 为唯一索引**——本文档不再复制一份 spec 状态表：两处副本必然漂移，此前就出现过"守则说待实现、代码其实已有"的误报（如组合级风控）。

---

## 项目架构概览

### 运行架构（参考）

```
浏览器 :5858
  └── Flask 本地服务 (server.py)
        ├── Vue 前端静态文件
        ├── 本地 REST API (/api/local/*)
        ├── Daemon 线程 (市场快照 / QMT 同步 / 调度 / 归档判官)
        ├── 模型网关 (按本机配置；本地 API 使用回环地址)
        └── QMT 共享内存通道 (qmt_shared_loader.py，QMT 终端内运行：行情+财务+账户)
```

### 关键数据流

```
用户操作 → API → 策略评估或模拟撮合
普通对话 → 意图拆分 → 只读工具或计划预览 → 用户确认后保存 → 提醒与复盘
```

### 数据存储模式

- **MySQL**（`QTrader` 库，`<MySQL安装目录>`）— 统一主存储：行情/财务/新闻/研报/AI训练营成绩 + 业务表（情绪历史/宏观指标/信号缓存/下单提案/待执行订单等），建表见 `Mysql/QTrader.sql`；**新功能/新表一律走 MySQL**
- **JSON**（`routes.json`, `state.json`, `qmt_status.json`）— 配置与运行时状态
- **Markdown** — 研究笔记与历史计划资料；当前生效的计划从 MySQL 读取

---

## AI 框架：Agently v4

本项目 AI 层使用 **Agently**（[github.com/AgentEra/Agently](https://github.com/AgentEra/Agently)）构建，替代原 QTrader 的 LangChain/LangGraph 方案。

### 项目分层（遵循 Agently 推荐结构）

```
client/
├── settings.yaml          # 模型提供方配置 (LLM Gateway / API Key)
├── app/
│   ├── server.py          # Flask 入口 + SSE
│   └── agent.py           # Agently agent 初始化
├── prompts/               # YAML/JSON prompt 模板
├── domain/                # 领域模型与 Schema
├── tools/                 # Agently Action (行情/交易/文件工具)
├── workflow/              # TriggerFlow 工作流 (trade_plan_flow 等)
├── infra/                 # 可观测性基础设施 (tracing.py OTel + metrics.py Prometheus)
├── feishu/                # 已归档的飞书驱动及旧接口停用回执
├── ui/                    # Vue3 前端源码
└── services/              # 业务服务层 (策略/风控/行情/下单校验 order_validation.py)
```

> 参考 Agently SKILL 的 project-framework.md 分层建议。使用 `agently` skill 获取框架指导。当前请求、Action、TriggerFlow、会话与观测的职责见 [Agent 架构导读](docs/Agent架构导读.md)。

---

## 实作流程

### 从 spec 到代码

```
1. 选一条 planned spec
2. 读对应 spec 文件，找"契约"和"验收标准"
3. 评估依赖（先实现无依赖的底层模块）
4. 写特征测试（先写测试，再写实现，TDD）；**所有功能必须配套 pytest 测试（新功能 TDD、存量持续补回归），测试缺失视为未完成**
5. 用 Python 3.11+ 实现（Flask + Vue 3 + Agently）
6. **前端变更同步：每次新增/修改 Vue 组件后，配套编写组件测试（见 `spec/governance (治理)/前端测试治理SPEC.md`）**
7. 满足验收标准后，将 spec 移入 implemented (已实现)/
8. 更新 spec/README.md 索引
```

### 前端测试要求（参见 `spec/governance (治理)/前端测试治理SPEC.md`）

- **新增/修改 Vue 组件必须配套测试**，至少包含：渲染测试（mount 不报错）+ 空数据边界测试（null/[]/undefined 不崩溃）+ 关键用户交互测试
- **新增/修改 store/composable 必须配套测试**
- **提交前验证**：`vue-tsc --noEmit && vitest run` 全部通过
- **覆盖率门禁**：语句 ≥ 70%，分支 ≥ 50%（`npm run test:coverage`）
- **E2E 冒烟**：Playwright 5 条核心路径（`npm run test:e2e`，需 Flask 后端运行）

### Spec 状态对账清单

每次改动后检查：

- [ ] `实现` — 代码跑通了
- [ ] `测试` — 有特征测试锁住当前行为
- [ ] `文档` — API / 配置 / 架构文档同步
- [ ] `spec 状态` — 对应的 spec 在 `planned` / `implemented` 正确位置
- [ ] `迁移四件事` — 迁 spec 时必须同时做：**改目录 + 改状态行 + 勾验收 + 更新 README 计数**（只搬文件会造成状态账本漂移，2026-10-21 审查发现 7 份该迁文件状态行仍写 planned）
- [ ] `账本校验` — 跑 `pytest tests/test_spec_ledger.py`（校验 implemented 状态行、README 清单与目录一一对应、规模行计数）
- [ ] `兼容` — 改了什么公共接口 / 行为，是否影响其他模块

**经验教训：** 每次实现后端 API 后，必须**同步创建前端的用户入口**（页面、路由、组件），"后端做完了" ≠ "功能实现了"。**交易执行明确不做**：下单/撤单入口只展示“系统未接入实盘交易”的告警，不再把真实交易面板列为待办。

---

## 顶层目录

| 路径 | 说明 |
|------|------|
| `spec/` | 状态账本：`planned (待实现)/` 待实现契约、`implemented (已实现)/` 已落地契约、`archived (已归档)/` 废弃设计、`governance (治理)/` 持续生效规则；索引见 `spec/README.md` |
| `client/` | 主程序：`app/` Flask 入口与 SSE、`domain/` 策略与领域模型、`tools/` Agently Action、`services/` 业务服务、`workflow/` TriggerFlow、`infra/` 可观测性、`feishu/` 飞书旧接口停用回执、`prompts/` 提示词与技能、`ui/` Vue3 前端源码 |
| `tests/` | pytest 特征测试（`test_*.py` + `conftest.py`，MySQL 测试库强制 `QTrader_test`） |
| `demo/` | 实验验证代码，验证通过后代码搬到 `client/`、测试搬到 `tests/` |
| `qmt_collect/` | QMT 终端内运行的共享内存加载器与服务（`qmt_shared_loader.py` / `qmt_shared_service.py`，行情/财务/账户只读查询的唯一出口） |
| `docs/` | 审查报告与架构文档（`2026-*-全量审查报告.md`、`review/` 分域报告） |
| `Mysql/QTrader.sql` | MySQL 建表脚本（`QTrader` 库） |
| `requirements.txt` | 依赖清单（Python 3.11+，无 setup.py / pyproject.toml） |

---

## 常用命令（随开发进展补充）

> **重要**：所有 Python 命令必须使用 `.venv` 虚拟环境解释器，**不能**使用系统全局 Python。依赖统一安装在 `.venv` 下（已移除 xtquant/miniQMT SDK 依赖）。

> **⚠️ 终端窗口纪律（2026-09-23 用户明确要求）**：项目已在运行时，**不要反复 `Start-Process cmd /k` 开新窗口**——旧窗口不会自动关闭，会累积成一堆终端。规则：
> 1. **改代码后的验证优先用脚本/测试**（`pytest`、进程内 Python 脚本、HTTP 探测），不必重启服务；服务在跑不等于每次改动都要重启。
> 2. 确需重启后端时：**先杀掉旧进程与旧窗口**，再启动**一个**实例；不要留下多个同类窗口。
> 3. 重启方式优先 `-WindowStyle Hidden`（输出走 `client/logs/app.log`，可在前端「日志」页看），或直接用项目自带的 `restart.bat`。
> 4. 收尾时用 `Get-CimInstance Win32_Process` 按命令行核对，确认同类窗口只剩应有的数量（正常应为 **Flask 1 个 + Vue 1 个**）。

### 项目启动/关闭（推荐使用 bat 脚本）

| 用途 | 命令 | 说明 |
|------|------|------|
| **一键启动** | 双击 `start.bat` | 自动关闭旧进程 → 检查环境 → 启动 Flask(5858) + Vite(5173) |
| **一键关闭** | 双击 `stop.bat` | 按端口杀掉所有 QTrader 进程 |
| **一键重启** | 双击 `restart.bat` | 先 stop 再 start |
| **仅重启后端** | `stop.bat` → `start.bat` | 修改 Python 代码后使用 |
| **仅重启前端** | 重启 Vite 窗口 | 修改 Vue 代码后 Vite 会自动热更新，无需手动重启 |

### 开发命令

| 用途 | 命令 |
|------|------|
| 安装依赖 | `.venv/Scripts/pip install -r requirements.txt` |
| 运行 Flask | `.venv/Scripts/python.exe -m client.app.server` |
| 运行所有测试 | `.venv/Scripts/python pytest tests/` |
| 运行单文件测试 | `.venv/Scripts/python pytest tests/test_xxx.py -v` |
| 类型检查 | `.venv/Scripts/python -m mypy client/` |
| 前端类型检查 | `cd client/ui && npx vue-tsc --noEmit` |
| 前端构建 | `cd client/ui && npx vite build` |
