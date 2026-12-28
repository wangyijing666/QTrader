# QTrader

**在 Windows 上研究 A 股、回测策略、查看 AI 助手的工具调用记录。**

[快速开始](#快速开始) · [界面预览](#界面预览) · [系统架构](#系统架构) · [开发与验证](#开发与验证) · [许可证](#许可证)

QTrader 把持仓、行情、策略和对话放在同一张工作台上。你可以先问「今天哪些持仓波动较高」，核对回答使用的数据和时间，再打开策略页检验自己的判断。生成的交易计划需要本人确认后才会保存。

**QMT 通道只读。** 软件支持模拟撮合，不执行实盘下单或撤单。策略信号、模拟结果和 AI 回复仅供研究，不构成投资建议。

![QTrader 持仓工作台与右侧 AI 助手，输入框中是一条尚未发送的持仓分析问题](docs/images/portfolio.png)

界面来自本地浏览器。持仓和金额使用[视觉回归样例](client/ui/e2e/visual.spec.ts)，右侧问题尚未发送。截图不含个人证券账户或收益实绩。

## 界面预览

### 从策略规则到回测

[策略加载器](client/services/strategy_loader.py) 登记了 27 个内置策略。打开「策略 → 双均线金叉死叉」，在「策略代码」里核对快慢线和信号条件，再切到「策略回测」，输入带交易所后缀的证券代码，确认标的并选择区间。回测需要相应周期的历史行情。

![策略库选中双均线金叉死叉，代码区显示内置策略的实现与默认参数](docs/images/strategy.png)

默认快线为 10 日、慢线为 30 日。可以对照[策略实现](client/domain/strategies/ma_crossover.py)和[回测引擎](client/services/backtrader_engine.py)，检查信号与成交的区别。

### 从一句回答追到工具调用

在聊天回复下点「查看轨迹」，或从「指标看板 → 执行证据记录」打开一次执行。先看请求尝试次数和工具执行次数，再沿执行树展开节点，核对工具返回、模型输入、耗时和错误。一次模型请求可能包含多次尝试，同一个工具结果也可能被多次使用。

<details>
<summary>展开执行追踪截图</summary>

![执行追踪抽屉中的调用计数、拆分用户请求节点和事件详情](docs/images/execution.png)

截图使用[执行证据浏览器用例](client/ui/e2e/execution-evidence.spec.ts)中的固定记录，图中耗时和调用次数仅用于说明界面。

</details>

## 本机模型与图片安全

分时 ML 仅使用自己信任的训练目录，其中包含会执行的 Python 代码。在本机配置的 `intraday_ml` 下填写 `buy_sha256` 和 `sell_sha256`，分别来自可信训练记录中的买入、卖出模型原件。不要从未经核验的下载文件自行生成信任依据。留空、模型链接或摘要不匹配都会阻止首次加载。更新模型和摘要后重启服务。仅使用常规预测，不启用贡献值计算。

聊天仅接收静态 PNG、JPEG、WebP，每张最多 16 MiB、2400 万像素，单边最多 16384 像素。历史图片读取时复核摘要与类型。

## 快速开始

准备 Windows、64 位 Python 3.11.5 或更新的 3.11 补丁版本、MySQL 8.0、Node.js 和 pnpm。前端构建环境可参考 Node.js 24、pnpm 11。下列 PowerShell 命令均从仓库根目录开始。

### 1. 安装依赖

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Push-Location client\ui
pnpm install --frozen-lockfile
Pop-Location
```

前端安装过程会通过 Playwright 安装 Chromium。开发启动时由 Vite 提供页面，无需提前生成静态文件。

### 2. 初始化独立数据库

使用有建库权限的账号登录本机 MySQL，在**全新空库**中执行 [Mysql/QTrader.sql](Mysql/QTrader.sql)。以下命令使用 MySQL 命令行客户端，从项目根目录进入客户端后运行。

```sql
CREATE DATABASE QTrader CHARACTER SET utf8mb4;
USE QTrader;
SOURCE Mysql/QTrader.sql
```

已有同名数据库时请另建空库，并相应修改 `QTRADER_SQL_DB`。脚本含新增字段的 `ALTER TABLE` 语句，重复导入可能报错。升级已有实例前先备份，按版本核对结构变化。

### 3. 填写本机配置

首次安装时复制两份模板。已有配置请保留原文件。

```powershell
if (-not (Test-Path client\settings.yaml)) {
    Copy-Item client\settings.yaml.example client\settings.yaml
}
if (-not (Test-Path qmt_collect\.env)) {
    Copy-Item qmt_collect\.env.example qmt_collect\.env
}
```

在 `qmt_collect/.env` 中填写 MySQL 地址、端口、用户名、密码和库名。建议为本应用单独创建数据库用户，仅授予所用库的必要权限。系统环境中的同名 `QTRADER_SQL_*` 变量优先。真实配置已由 [.gitignore](.gitignore) 排除。

| 要使用的功能 | 在 `client/settings.yaml` 中配置 | 验证方式 |
| --- | --- | --- |
| AI 对话 | 填写 `model.base_url`、`model.model_name` 和 `model.api_key` | 打开 AI 助手，发送查询并查看轨迹 |
| QMT 行情、财务和持仓 | 按[共享内存说明](<spec/implemented (已实现)/105-QMT共享内存数据源SPEC.md>)配置加载器、账户和 `data_source.qmt_shared.enabled` | 在终端已就绪时核对数据源状态和读取时间 |
| 通达信历史行情 | 将 `data_source.tdx.tdx_path` 指向含 `vipdoc` 的安装目录，再开启 `data_source.tdx.enabled` | 从数据中心检查导入进度和日期范围。按根数查询前复权日 K 还需保留原始日线文件，导入后不要移走 `vipdoc` |
| 研报检索、联网搜索 | 按[模板](client/settings.yaml.example)配置 `rag`、`mcp` 和对应服务密钥 | 分别检查索引、工具连接及来源 |

模板默认关闭 QMT 共享通道、自动注入和通达信导入。同一 QMT 加载器只允许一个实例自动注入。没有接入行情和账户数据时，页面不会自动填入截图中的样例。

应用运行在本机，启用外部模型或搜索工具后，请求内容可能发送给相应服务商并发生费用。使用前请核对数据权限、供应商规则和请求范围。

### 4. 启动并检查

```powershell
.\start.bat
```

打开[工作台](http://127.0.0.1:5173) 和[健康检查](http://127.0.0.1:5858/api/health)。先核对服务状态，再按需检查各数据源。想先熟悉界面，可以打开策略库查看源码，无需提供证券账号。

| 遇到的情况 | 排查入口 |
| --- | --- |
| 服务未启动 | 查看 `logs/backend.stderr.log` 和 `logs/frontend.stderr.log`，检查依赖、数据库连接与配置 |
| 端口占用 | 修改 `server.port` 或 `server.frontend_port`，保留本机回环监听 |
| 行情为空、持仓未连接 | 检查终端、共享通道、账户配置及数据时间 |
| 需要重启或停止 | 运行 `restart.bat` 或 `stop.bat`，只管理本目录启动的实例 |

## 系统架构

![QTrader 架构图。Vue 工作台通过 Flask 访问 Agently 和量化服务，底层接入 MySQL、只读 QMT 和通达信文件。](docs/images/architecture.svg)

普通查询和计划保存经过不同的处理路径。以「查茅台现价，再看大盘」为例，[对话入口](client/app/chat_api.py)通过 SSE 返回各子任务的进度和结果。标的或参数缺失时，助手可以请求澄清。生成交易计划时，[计划工作流](client/workflow/trade_plan_flow.py)先给出预览，由用户确认保存。已确认计划默认在确认后的第 5 个交易日收盘到期。

| 从哪里读代码 | 关注什么 |
| --- | --- |
| [Vue 页面](client/ui/src/pages/) · [Flask 入口](client/app/server.py) | 页面交互、接口注册和本机启动 |
| [Agent 架构导读](docs/Agent架构导读.md) · [提示词](client/prompts/) · [工具](client/tools/) | 任务拆分、工具选择、资料来源和执行边界 |
| [内置策略](client/domain/strategies/) · [业务服务](client/services/) | 指标、信号、回测、模拟撮合及风控 |
| [QMT 通道](qmt_collect/) · [数据库结构](Mysql/QTrader.sql) | 终端只读查询、数据存储和本地归档 |
| [执行证据](client/infra/execution_evidence.py) · [流程图](flowcharts/README.md) | 调用记录和功能路径 |

## 开发与验证

若本机已有使用相同账户的安装，请注意普通聊天默认写入当前用户的 `~/.qtrader/users/default/live/agents/sessions`。需要隔离会话时，请用独立的 Windows 用户配置运行。

首次运行回归前，为测试账号授予独立库 `QTrader_test` 的建库、建表及读写权限。后端测试会修改该库。使用未填写外部密钥的配置，保留本地数据库连接。先启动服务，再从仓库根目录运行以下命令。端到端测试默认访问 5858 上的静态页面，因此需要先构建前端。

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest tests/ -rs
.\.venv\Scripts\python.exe -m tests.eval.tool_contracts --report logs/tool-contracts.json
Push-Location client\ui
pnpm run build
pnpm run test:coverage
pnpm run test:e2e --workers=3 --retries=0
Pop-Location
```

用 `-rs` 查看跳过原因。未执行的外部服务用例需单独验收。默认配置下打开 AI 助手发送问题，应提示检查模型配置。启用模型并重启后，可用简单算式核对答复、工具调用、执行轨迹和会话历史。一次提问可能包含多次模型请求。若要控制验收成本，可先将 `memory.auto_archive` 设为 `false`，避免额外的自动归档请求。验证日线回测前，先在数据中心核对目标证券已导入的实际日期范围。

- [测试入口](tests/README.md)和[评测指南](tests/eval/README.md)区分离线行为回归、固定快照和真实模型评测。真实调用需要相应凭据。
- [Spec 账本](spec/README.md)记录已实现、待实现与归档契约。[开发规则](AGENTS.md)和[公开文档范围](docs/README.md)说明维护约定与材料范围。

<details>
<summary>运行监控、告警和只读恢复</summary>

「指标看板」展示 Agent 调用、成本、评测历史与归档轨迹。清除看板数据会重置统计起点并隐藏此前的评测历史，聊天与归档仍保留。

「运行监控」打开独立部署的 Grafana，默认地址为 `http://127.0.0.1:3000/`。可在 `client/ui/.env.local` 中配置 `VITE_QTRADER_GRAFANA_URL` 后重启 Vite 或重新构建。[看板配置](client/infra/grafana/operations/overview.json)使用 UID 为 `qtrader-prometheus` 的数据源。[Prometheus 告警规则](client/infra/grafana/operations/alerts.yml)覆盖交易日 17:00 起的日线覆盖检查和 15:50 起的复盘检查。日线覆盖连续 15 分钟未达标，或日线就绪 10 分钟后仍缺复盘归档时，触发对应告警。

恢复前停止原版本，在独立目录使用已验收的产物，将备份恢复到隔离 MySQL 库，配置仅有 `SELECT` 权限的用户。设置 `server.mode: recovery_read_only`，将 `QTRADER_RECOVERY_DATA_DIR` 指向含 `sessions`、`trace`、`reports` 的绝对备份目录，并显式设置环境变量 `QTRADER_SQL_DB`、`QTRADER_SQL_USERNAME`、`QTRADER_SQL_PASSWORD`。核对隔离库地址和端口，再通过 `start.bat` 核对版本、待确认状态、聊天和归档。详见[本地发布与验收](<spec/implemented (已实现)/110-QTrader本地发布与项目验收SPEC.md>)。

</details>

## 许可证

QTrader 自有代码和文档采用 [MIT 许可证](LICENSE)，允许商业使用、修改和分发。复制或分发软件及其实质性部分时，请保留版权和许可声明。

**第三方依赖保留各自的许可证。** [策略基类](client/domain/strategies/base.py)和[回测引擎](client/services/backtrader_engine.py)直接依赖 [Backtrader 1.9.78.123](https://pypi.org/project/backtrader/1.9.78.123/)（GPL-3.0-or-later）。分发受 GPL 覆盖的组合程序时，须履行相应授权与源码提供义务。项目的 MIT 许可不能单独授予整套组合程序的闭源分发权。详见 [GNU GPL FAQ](https://www.gnu.org/licenses/gpl-faq.html#IfLibraryIsGPL)。

依赖清单见 [Python](requirements.txt) 和 [前端](client/ui/package.json)。券商终端、行情、研报、模型服务和第三方材料的使用及再分发权限由各自权利人决定。
