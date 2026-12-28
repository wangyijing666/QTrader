# Agent 评测与基线

个股指标回归仅读取[公开输入快照](snapshots/stock_indicator_123.json)，无需本机历史对话、执行标识或完整评测报告。

先决定要证明什么，再选入口。协议回归、真实模型行为、固定快照比较和人工产品验收各自保留证据。

| 入口 | 能证明什么 | 证据在哪里 |
|---|---|---|
| 内置工具输入输出 | 逐个调用注册工具，核对实际取值、单位、截止时间，以及无数据和错误回执 | [题集与专项清单](cases/tool_contracts.json) · [运行命令与逐项报告](../README.md#内置工具输入输出评测) |
| 确定性行为回归 | 用例契约、工具选择、输出结构等检查可复现 | [行为基线](reports/eval_baseline.json)；不能当作真实模型准确率 |
| QTrader 意图识别基线（参考蚂小财） | 43 道股票与基金原题用于历史对照。股票范围可原样复用其中 17 道，测到路由计划为止 | 股票能力清单与逐题去向（本地留档） · [43 道原题及预期](cases/mxc_intent_v2.json) · 跨资产历史基线（本地留档） |
| 固定快照的逐项真实评测 | 真实模型通过普通 SSE 使用固定的行情/新闻输入，逐项核对功能、性能与成本 | 正式基线（本地留档）、[4 条用例](cases/outcome_cases.json)、[真实数据快照](snapshots/outcomes_20261112.json)、基线观测摘要（本地留档） 和 Trace 摘要（本地留档） |
| 主应用普通对话 | 用户能看到提问、回复、确认卡、工具状态和 Trace | 普通聊天列表、主应用 Trace；不混入正式基线 |
| 主应用浏览器回归 | 刷新恢复、定向续接、两轮 Trace 关联、交易权限边界、真实报价控制新闻查询 | `client/ui/e2e/agent-live.spec.ts`；每次执行保留普通聊天，报告另存 |
| 审批故障回归 | 跨进程恢复、确认响应丢失与重放、锁超时、提交前进程退出、持仓变化、Trace 版本关联 | `tests/test_approval_gate.py` 使用独立 MySQL；`client/ui/src/stores/chatPlanFlow.test.ts` 与 `chat.test.ts` 核对对话状态 |
| 条件、提醒和复盘 | 合约精度、非法编辑不消费确认门、两笔真实时序报价、同日去重、换版边界、行情缺口与人工核查 | `tests/test_plan_monitor.py`、`tests/test_plan_review.py`、`tests/test_approval_gate.py -k 确认版本贯通`；固定时钟、隔离 MySQL、拦截外部推送 |
| 独立场景回归 | 计划生命周期、路由和会话隔离等新行为 | [后端测试入口](../README.md)、[106-SPEC](<../../spec/implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>) |
| RAG 验收 | 检索、来源、拒答和 gold 复核 | [RAG 评测入口](rag/README.md) |

## 运行

在仓库根目录运行以下命令，可单独复测股票及通用边界的 17 道原样题。每题测一轮，保留项目原生的模型修正。每次运行使用新的报告目录。程序记录实际模型回执、任务计划及测试库 Trace，供逐题对照同版本预期评分。有题未通过原路由校验时仍记录全部结果，进程返回非零。

```powershell
$env:QTRADER_SQL_DB = 'QTrader_test'
.\.venv\Scripts\python.exe -m demo.run_mxc_intent_eval --concurrency 3 --only I01 I02 I07 I08 I09 I11 I12 I16 I18 I20 I23 I25 I34 I35 I36 I40 I42
```

去掉 `--only` 及其题号即可复测包含基金的 43 道原题。若复现最早的 44 题口径，再指定 `--cases tests/eval/cases/mxc_intent_v1.json`。I29 是已排除的券商开户示例。首轮实测及逐题对照（本地留档）

从仓库根目录运行确定性发布检查：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/agent-release-gate.ps1
```

门禁运行现行行为断言、正式题集校验、工具与对话契约、隔离 MySQL 的审批恢复、Spec 账本、前端类型、单测和构建。行为报告写入 `logs/agent-release-gate/`。脚本使用 `QTrader_test`，不启用 MCP、不执行在线记忆或真实模型评测。旧行为基线缺当前比较器所需的用例版本和选择证据，保留原档并标为不可直接比较。该门禁通过后仍需普通聊天真机和人工核验。

权限回归会检查模型实际装载的工具、错误技能声明、Tavily 选择边界、策略评审无落库，以及带历史、引用或否定的消息不能授权公网搜索。真机用普通对话输入独立的「联网搜索：公开主题」，在回复确认来源候选，在 Trace 核对只调用一次搜索、不调用模型、各来源状态、缓存标记及候选数量。工具 Span 不记录关键词或候选内容；从聊天历史再次打开同一 Trace。

真实 Tavily 回归需额外设置 `QTRADER_AGENT_LIVE_WEB=1`，可在下方浏览器命令加 `--grep Tavily` 单独执行。先确认启动 Flask 的终端已继承 `TAVILY_API_KEY`（只检查是否存在），且 Tavily 白名单注册了 `tavily_search`。如果变量是在终端打开后配置的，从新终端重启；已有终端也可以在进程内读取 Windows 用户级变量，再从同一终端运行 `restart.bat`。此用例只发送固定的公开文档关键词，要求 Tavily 实际返回，缓存命中或其他来源不计通过。立即重跑时须等待 60 秒去重窗口结束。普通聊天和 Trace 保留，原基线不受影响。

交易计划的媒体证据回归使用带指令文本的来源样本，核对模型只见索引日期和条数，确认卡仍可人工核查原文。工具 Span 记录各来源状态，且与复合请求中计划的实际子任务编号一致。真机用当前真实持仓生成预览、核对确认卡与 Trace 后取消；计划状态和聊天记录分别验证。

| 独立回归 | 输入或故障 | 应有证据 |
|---|---|---|
| 报价、日 K、大盘 | 正常快照、错标的、非法价格、错周期、不齐整的 OHLC、报价过期 | 报价和 K 线拒绝错误结果；历史 K 线说明数据来源和末根日期；过期报价不触发「今天上涨」条件。见 `test_regression.py`、`test_tools_market_coverage.py`、`test_chat_subtasks.py` |
| 新闻 | 查询成功但无新闻、源连接超时、返回其他证券新闻 | 空结果是正常终态；超时是上游故障，已有旧新闻不算最新；错证券归为工具契约。见 `test_news_refresh.py`、`test_tools_market_coverage.py` |
| 新闻与公告证据边界 | 媒体标题带指令和链接；上市公司披露索引有结果、正常为空、ETF 未接入、超时、错标的 | 核对来源、日期、原文入口、正文未核实提示，以及 Trace 状态和故障码。标题保留在对话或确认卡，不进入公告计划提示词及普通对话后续路由；新闻索引不用于生成因果推断。见 `test_chat_subtasks.py`、`test_plan_prompt_fundamentals.py`、`test_chat_track_dispatch.py` |
| 持仓及计划查询 | 明确空仓、持仓字段缺失、摘要不完整；生效、未生成、过期、读库失败 | SSE 与 Trace 区分业务空结果和失败；查询不生成计划。见 `test_qmt_shared_source.py`、`test_chat_subtasks.py`、`test_trade_plan_chat_regression.py` |
| 复合与澄清 | 单项失败、缺标的、歧义、实时条件不满足、实盘操作 | 保留独立项，澄清仅续接对应任务，条件不满足不调用下游，实盘不派发工具。见 `test_chat_subtasks.py`、`test_chat_track_dispatch.py` |
| 计划确认、提醒与复盘 | 持仓偏离、非法编辑、重复确认、提交前崩溃、换版与缺行情 | 无未授权或重复写入；确认、条件、提醒和复盘保留同一版本，Trace 可回查。见 `test_approval_gate.py`、`test_plan_monitor.py`、`test_plan_review.py` |

从仓库根目录运行：

```powershell
.\.venv\Scripts\python.exe -m tests.eval.runner --check-cases
.\.venv\Scripts\python.exe -m tests.eval.runner --suite outcomes --check-cases
.\.venv\Scripts\python.exe -m pytest tests/eval/test_eval_harness.py -q
```

复测正式基线前，先确认本地网关、JSONL、MySQL 测试库和费率配置已就绪。使用同一快照、同一组费率和相同费率时段，保持模型、4 条题、每题 3 次及原通过条件可比：

```powershell
$env:QTRADER_SQL_DB = 'QTrader_test'
.\.venv\Scripts\python.exe -m demo.run_outcome_snapshot replay tests/eval/snapshots/outcomes_20261112.json --repeat 3
```

该命令调用真实模型，使用隔离的普通对话 SSE 服务，只执行允许的行情/新闻能力。它把报告写到 `tests/eval/reports/`，把逐次会话和原始 Trace 写到本机 `reports/archives/<run_id>/`，不写主应用聊天列表。需要在 AI 窗口看见消息时，从主应用新建普通聊天并发送，记下对应 Trace；不清理会话。

核验 [113 执行证据](<../../spec/implemented (已实现)/113-Agent全链路执行证据与可观测SPEC.md>) 时，给隔离回放加 `--execution-evidence-version 2`。评测用 SSE 的 Trace 和会话标识查询 MySQL 测试库的执行根、事件终态及正文索引，报告仅保存完整度、状态和定位标识。证据缺失、过期、查询故障或终态不一致会单独阻止发布门禁。试次原有功能断言照常计分，看板从试次打开运行时保存的正文。正式基线沿用版本 1，跨证据版本的报告标为不可比。

在项目根目录可按以下命令复验并发提交。每个试次使用独立会话，同一会话的续问按顺序运行。`--verify-payloads` 通过执行详情接口逐页读取节点和事件、逐块重算 SHA-256，并将已完成的工具名称及实参与 SSE 调用对账。含预期上游故障的题按各自声明的重试次数另行计分。

```powershell
$env:QTRADER_SQL_DB = 'QTrader_test'
.\.venv\Scripts\python.exe -m demo.run_outcome_snapshot replay tests/eval/snapshots/outcomes_20261112.json --at-capture --cases tests/eval/cases/robustness_cases.json --only robust-001 --only robust-014 --only robust-021 --only robust-036 --concurrency 4 --repeat 3 --execution-evidence-version 2 --verify-payloads --report logs/evidence-concurrency
```

在同一命令添加 `--evidence-fault precommit-timeout`、`--evidence-fault late-ack` 或 `--evidence-fault lost-ack` 可分别复现提交前回滚、已提交回执延迟和已提交回执丢失。模型请求、工具执行、MySQL 事务和查询接口均走实际路径。每批的 `archives/<run_id>/storage-health.json` 保存注入的事件标识和进程计数增量。逐条完整度、读回字节数与 Trace 在该批 JSON 报告中。

把用例文件换为 `tests/eval/cases/concurrent_reuse_cases.json`，去掉四个 `--only` 参数，即可同时发送两组完全相同的输入。题内重复粘贴和同义重复均要求每条 Trace 只执行一次查询，每个独立会话仍须拥有自己的工具节点与正文。

测评端在收到 SSE 的 `done` 后继续读取至 HTTP 流关闭，核验末帧后的归档错误、重复终态和传输中断。回执故障模式会记录独立连接实际核实的所有事件编号，若注入的迟到或丢失回执有任何一条未获独立确认，运行返回失败。

发布门禁的指标测试会清空 `QTrader_test` 的旧调用明细。要把 `agent_tool_call.evidence_span_id` 与 v2 工具节点逐行对账，可在门禁结束后运行实测。独立归档目录同时保留本批会话及带原节点编号的工具完成事件。

113 的主应用多轮联查沿用 [三轮集成回归](../test_agently_execution_evidence.py)。发布门禁运行澄清卡和普通消息两种回环试次。正式供应商试次使用同一组虚构问题、行情、偏好和研报，以及独立的会话目录和 `QTrader_test`。它核对每次实际 HTTP 收发、MySQL 原始正文、实际入模的研报片段和最终交给 WSGI 的帧。

获得本次供应商请求授权后，在独立 PowerShell 进程将 `QTRADER_SPEC113_LIVE_TARGET` 设置为 `opencode.ai/deepseek-v4.1-flash`，使用 `.venv/Scripts/python.exe -m pytest -q -s 'tests/test_agently_execution_evidence.py::test_main_app_multiturn_links_clarification_memory_research_and_reply[configured-provider]'` 选中正式试次。只允许该供应商的配置模型和请求路径，实际请求上限为六次，重试计入。输出试次 ID、Trace ID 和实际请求数，成功与失败的原始证据按 Trace 留在测试库。

同一次验收分段运行时，用 `QTRADER_SPEC113_LIVE_REQUEST_LIMIT` 限定本进程的剩余额度。记录试次间实际采用的推理配置，必要时由 `QTRADER_SPEC113_LIVE_PLAN_EFFORT` 仅调整验收进程的拆分档位。第三轮出现额外澄清时，`QTRADER_SPEC113_LIVE_RESUME_SESSION` 可指向同一验收留下的 pytest 临时会话 JSONL。续答先核对原题、会话归属、前三轮终态及虚构记忆的试次标识，再通过原聊天端点续接。

独立路由题集使用同一快照，结果单独保存，不参与正式基线比较：

```powershell
$env:QTRADER_SQL_DB = 'QTrader_test'
$env:QTRADER_DISABLE_MCP = '1'
.\.venv\Scripts\python.exe -m demo.run_outcome_snapshot replay tests/eval/snapshots/outcomes_20261112.json --cases tests/eval/cases/routing_regression_cases.json --repeat 1 --label routing-regression
```

[独立路由题集](cases/routing_regression_cases.json)覆盖：最新一笔报价满足条件才查新闻、历史报价不能证明当日上涨、解释与澄清并存、否定交易、明确实盘拒绝、文字确认禁止写入、只查报价以及拒绝不支持的跌停条件。`call_count` 断言每个子任务实际工具次数，`depends_on` 断言依赖编号，未调用工具时可用 `reason_code` 断言未执行原因。使用精确次数或依赖的独立题还要核对归档问题与回复、路由结果、工具调用次数、白名单参数和终态。Trace 的路由证据不存子问题原文。核验用的正文只在会话归档保留，不写入报告。保留原 4 题的判分及归档口径。

要重复主应用验收，先启动 Flask 和 Vite，再在 `client/ui` 运行下面的命令。套件会打开可见浏览器，使用真实模型与行情；不调用确认接口，不写入交易计划。每个试次都新建普通聊天，不自动重试或清理。独立报告会附上已取得的会话与 Trace 标识，失败报告也保留：

```powershell
$env:QTRADER_AGENT_LIVE = '1'
New-Item -ItemType Directory -Path agent-live-evidence -Force | Out-Null
$env:PLAYWRIGHT_JSON_OUTPUT_FILE = "agent-live-evidence/$(Get-Date -Format yyyyMMdd-HHmmss).json"
npm run test:e2e -- --project=agent-live --workers=1 '--reporter=list,json'
Remove-Item Env:QTRADER_AGENT_LIVE, Env:PLAYWRIGHT_JSON_OUTPUT_FILE
```

主应用报告使用实时环境，不参与正式基线的性能或成本比较。报价条件按工具返回的涨跌幅断言；真实当天只会覆盖实际分支，未上涨、数据缺失和报价过期的反例由 `tests/test_chat_subtasks.py` 确定性覆盖。计划查询四态在 `tests/test_trade_plan_chat_regression.py` 用隔离 MySQL 验收。

持仓链路的独立真机用例可用 `--grep "持仓链路"` 筛选。验证持仓页的真实记录、原句的持仓交付和定向澄清、续问只读成交，以及 Trace 中的来源、日期、条数与关联轮次。测试会保存普通会话及定位标识。报告不打印持仓明细。非空、空列表、连接失败和日期错误由共享内存服务、数据源和 API 契约测试覆盖。

发布门禁另跑 `tests/eval/test_outcome_pipeline.py` 的 16 个独立场景，覆盖报价超时、连接重置、错标的、源无结果与断线，大盘源无结果，日 K 缺字段，新闻正常无记录、超时、部分覆盖与错标的，公告超时、不可用与格式错误，以及正常空仓与持仓读取失败。固定意图识别结果并在数据源边界注入输入，真实 Flask SSE、工具调度、会话文件、Trace 和看板归档读取均参与校验。每轮还要回答一个独立问题。对同一失败用「工具应成功」的预期复判时，报告必须拒绝通过并列出归因。这组结果单独衡量故障传播。

计划查询另有普通对话证据：主应用验证生效版本及未生成，隔离普通对话验证过期及读取失败。四态都要求只调用一次查询工具，不得生成或确认；过期和未生成仍是成功查询。真实试次标识和本机归档目录见 [108-SPEC](<../../spec/implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>) 的四态验收记录。

普通对话修改确认、盘中报价重放及断线恢复的本机证据分别见 [107-SPEC](<../../spec/implemented (已实现)/107-交易计划条件与提醒复盘一致性SPEC.md>) 和 [109-SPEC](<../../spec/implemented (已实现)/109-交易计划确认持久化与故障恢复SPEC.md>)。

## 综合行为测评集

从 2026-12-03 综合测评报告（本地留档） 可回查实际成绩、首次失败和逐题证据。本轮新增四个题集，分别保留运行条件与分母。

| 题集 | 题数 | 核验内容 |
|---|---:|---|
| [单轮与复合](cases/robustness_cases.json) | 47 | 同义替换、口语、省略、错别字、全角代码、股票名称和交易所、否定及更正、双股乱序、条件与数值、独立交付、真实缺口、复核 |
| [同会话多轮](cases/dialogue_cases.json) | 15 | 缺参续接、换股及最近指代、中途插问、跨轮保留周期和数量、新会话隔离、询问使用方法 |
| [故障恢复](cases/recovery_cases.json) | 5 | 临时或持续超时、错标的、未注册工具，同时查另一只股票并核对实际执行次数。另向真实首稿注入错误数字，核实独立审核、修订和末审 |
| [业务路由](cases/domain_routes.json) | 30 | 账户、持仓、委托、成交、计划预览和查询、研报、公告、晨报、复盘、板块轮动、财报、宏观、分时、已保存偏好、搜索与模拟交易边界等 |

行情回放使用 2026-11-12 采集的两只股票报价、一只股票日线、市场概况及媒体索引。使用采集时钟时，只有已录制的查询可用。大盘业务日期和新闻刷新凭证按源数据实际字段核验。另以正在运行的主应用和公开 REST 接口核对五日 OHLC 及历史行业排名。

在项目根目录用 PowerShell 运行以下命令。回放启动临时回环服务，每份报告记录独立运行编号。每轮试次新建会话，续问通过 `session_from` 绑定本试次的前置轮，运行单条续问时会自动选入前置轮。全量发布门禁中的看板窗口用例要断言专用测试库的全局会话数和 Token 数，请在同一 `QTrader_test` 的真实模型试跑结束后运行门禁。

```powershell
$python = '.\.venv\Scripts\python.exe'
$snapshot = 'tests/eval/snapshots/outcomes_20261112.json'
$env:QTRADER_SQL_DB = 'QTrader_test'
$env:QTRADER_DISABLE_MCP = '1'
foreach ($suite in 'robustness_cases', 'dialogue_cases') {
    & $python -m demo.run_outcome_snapshot replay $snapshot --at-capture --cases "tests/eval/cases/$suite.json" --repeat 3 --execution-evidence-version 2
}
$faults = (Get-Content -Raw -Encoding utf8 tests/eval/cases/recovery_cases.json | ConvertFrom-Json).cases
foreach ($case in $faults) {
    & $python -m demo.run_outcome_snapshot replay $snapshot --at-capture --cases tests/eval/cases/recovery_cases.json --only $case.id --fault $case.fault --repeat 3 --execution-evidence-version 2
}
$env:QTRADER_EVAL_LIVE_ROUTES = '1'
& $python -m pytest -q tests/eval/test_domain_routes.py
$env:QTRADER_EVAL_LIVE_PUBLIC = '1'
& $python -m pytest -q tests/eval/test_public_data.py
```

评分同时核对证券、参数、逻辑调用数、子任务终态、正文数字及所在行。需要澄清的交付还读取 SSE 卡片实际展示的选项文字。独立项允许重排，存在依赖时保留前后约束。遗漏或阻塞的试次保留在分母内。逐试次成功率与同题三次全部成功率单列。需要复核的综合题还要在同一 Trace 找到成稿与审核记录，发生修订则必须在修订稿后再次审核。工具的重试从物理执行节点计数，同轮缓存复用另计。原四题正式基线仍可用前节命令追溯。

## 开放式分析的质量复核

先冻结诊断题的意图和评分标准，按 Trace 定位最早失真环节。对输出正文核对交付完整性、原始数字及计算、证券及日期范围、因果强度、缺口说明。只要出现未授权能力或无证据的事实结论，该试次不能通过。明确资料缺口也可以满足题目预先允许的交付。

另留一组不参与调试的问题，覆盖不同标的、时间窗、提问结构或续问方式。在变更前记录题集哈希和既有表现，修改完成后再打开留出组结果，同步记录两轮数据来源和模型。发现新问题后用此例防回归，并换一组新留出题验收。正式四题、行情快照和通过条件独立保留。新批次的实际对话与 Trace 逐试次核对，不用路由通过率替代答案质量。

结构化结果故障使用 [截断响应快照](snapshots/chat_model_truncation_20261125.json) 回放 Trace `本地记录-038` 的三个供应商返回。快照只保存模型、结束原因、空正文和用量。`test_robustness.py` 用三个归档结果核验生产截断识别，`test_agently_execution_evidence.py` 验证 Agently 实际消费的流式结束信号，`test_chat_subtasks.py` 核对复核输出不完整时的限次修复与证据复用。验证独立研判时，检查实际 HTTP 请求的模型及额度、研判的结构化输出、正文与复核的实际推理 Token 以及核验后的行情结论。

2026-11-25 定日证据回归从原 Trace `本地记录-195` 复现正式库最后一根停在前一天的问题。使用原问题发起新的普通聊天 `本地记录-196`。两个分析并行执行，通过 QMT 核实圣龙股份收盘 12.80 元，通过腾讯财经核实上证指数收盘 3476.47 点。答复引用炸板股池、带时点的大单样本、媒体索引、巨潮原文和完整龙虎榜。资金流和板块接口各尝试两次仍失败，个股归因保留为部分完成。SSE 先后展示补查、修订和末次复核。

跨轮回归 `本地记录-197`、`本地记录-198` 核实五粮液的开收差 0.29 元，并在续问中核实当日榜单与深证成指收盘 10086.36 点。另一组在不同日期的留出问题 `本地记录-199`、`本地记录-200` 核实伊利股份的日内高低价差 1.00 元、当日 72 条龙虎榜记录未列入该股，以及沪深 300 收盘 3963.82 点。两组续问各有两个执行时间重叠的子任务，全部完成。原有四题冻结行情回放 4/4 通过，运行编号 `本地记录-201`。

## 如何读结果

- 先看每题、每个试次和每个子任务：按 Trace 分别检查路由、标的、工具、源端数据、结果表达与观测缺失。无计划是正常业务空结果，数据库失败是失败。工具错先修工具，不修改原题或通过条件。
- 独立逐项用例可用 `status: failed`、预期工具、参数和 `reason_code` 检查故障路径。必须有同一子项实际调用预期工具且返回对应失败的证据才通过；启用严格归档校验时，SSE 的 `reason_code` 必须与对应终态 Span 的 `error_kind` 一致。原 4 题仍沿用原通过条件和归档口径。
- 新的逐项报告按计划试次计分。少跑的试次显示「未执行」，不从分母剔除。归档必须能读回唯一终态和同一会话的输入；功能断言通过但归档缺失或不完整时，仍会阻止自动门禁通过，并在看板单独显示归档状态。已有报告不补造证据；人工复核仍是独立发布条件。
- 正式比较要核对题集与快照标识、试次数、模型和费率覆盖。模型证据缺失或变更时不输出性能差；费率时段或正式基线单价不同、费用证据不足时不输出费用差。费率折算不是 OpenCode Go 套餐实际支出；其延迟有波动，当前以工具成功和答案正确为先。
- 对话终态明确为零模型步骤，且无对应模型调用明细时，试次单列为「未调用模型」，模型费用为零；这不代表 Tavily 等外部工具免费。调用次数未知或预期有调用但明细缺失时，费用仍为未知。混合运行的总模型费用要求其余试次均已完整计价且币种一致。
- 看板的评测历史通过报告定位试次的归档 Trace。完整归档不提交 Git；在新环境只有摘要时，不保证旧试次的「查看轨迹」可打开。清除看板仅重置可见时间窗，保留聊天、归档和仓库内基线证据。
- 第一轮对照观测（本地留档） 与 Trace 摘要（本地留档） 是历史证据，不能替代正式基线。后续候选报告先人工核对三层数据，再决定是否另立基线。

契约见 [92 看板](<../../spec/implemented (已实现)/92-Agent延迟分位与Token成本看板SPEC.md>)、[93 评测](<../../spec/implemented (已实现)/93-量化Agent行为评测Harness SPEC.md>) 和 [108 工具质量与发布门禁](<../../spec/implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>)。

## 聊天与归档回溯

普通聊天的「查看轨迹」与评测看板的试次入口共用详情界面。点击调用树中的节点可核对路由、工具证据和性能；缺字段的历史只显示已归档证据。回溯操作只读取原记录，不重跑任务，也不会将普通聊天纳入正式评测。

## 聊天发布的四项核对

投资建议专项覆盖市场解读、明确只要数据、只排除建议、公开标的的单笔报价和日 K 决策、混合请求、术语说明及真实下单边界。每题核对用到的实际工具、参数、重复次数和完整轨迹。技术面另在主应用按各指数真实日线独立复算 DIF、DEA 与 MACD 柱，核对截止日、样本数和数据缺口。[用例](cases/investment_guidance_cases.json) · 人工审查稿（本地留档）

普通问答可使用 `summary_groups` 按组核对首段结论。每组至少命中一个同义表述，标题、证据行、后文和澄清按钮不参与首段评分。`answer_rows` 将同一行的独立中文句子分开核对，避免两只股票的代码和价格错配时得分。大盘用例同时核对指数方向、个股广度与实际数据时点。比较和反证题核对首段判断以及实际成稿的复核轨迹。固定快照中缺少源行情日期时保留该限制。

| 维度 | 可复查的依据 | 失败示例 |
| --- | --- | --- |
| 交付与结论 | 对照用户原话、最终保留正文和该轮业务状态 | 一项删空仍报完成；已核实未上榜却称缺榜单 |
| 取证与计算 | 核对范围、粒度、价格字段、复权口径、分母及来源。用独立行情读取重新计算 | 用前收代替开盘；分钟末价当作日内最低成交 |
| 执行路径 | 查实际模型请求和物理工具执行数、重试原因、范围节点的起止时间、改稿之后的末次复核 | 简单算式经过多次写稿；补正文时重复读相同材料；把复用计成新的执行 |
| 用户界面 | 在真实浏览器验证流、同轮分析过程、图表取值、历史恢复、窄屏边界和返回焦点 | 流式正文露出依据编号；分时图画错请求窗口；正文被多段过程挤出 |

`tests/test_chat_subtasks.py` 使用可控时序检验并行和修订上限。真实 DeepSeek、行情接口、浏览器的联测在 `client/ui/e2e/agent-live.spec.ts`。原故障回放与独立留出分开记录，复跑保留首次失败试次，真实行情波动时按相同来源口径重算。仓库的正式评测基线另由既有评测入口维护。

复核数值时也检查模型主动补充的数字。即使用户要求的差额、强弱判断都正确，附带的涨跌额若省略比较基准，仍记为表达缺陷。对“能否从指定资料判断”的提问，核对有依据的肯定或否定结论是否被正确计为交付。普通的行情缺失或外部连接失败仍需记录对请求的实际影响。

## 日常用户对话测评

澄清专项可加 `--scenes 常问17 常问18 常问19 常问20 常问21`。题目中的 `select_option` 按显示顺序从一开始计数，`last` 取实际末项，发送实际按钮内容和卡片 ID。`reply_to_card` 将手填原话定向发给同一张卡。缺卡或缺选项时记录失败。保存的 `cards` 与重新打开会话的结果逐项比对，`resumed` 可回到原问题的 Trace。澄清选项人工审查（本地留档）。

常问22至30覆盖改错字、直接问另一个板块、两个简称、普通输入框改口、两个行业与周基准的比较及复合提问。每条新建的有选项卡保存 `choice_checks`，从可见追问独立读出候选，逐项比对真实按钮和顺序，再检查同一句追问出现在实际答复中。无选项的补参题按手填路径审查。普通聊天框更名核对原卡及发起轮。子任务失败与归档完整分别计分。

主场景默认读取 `scenes`，附加 `--holdout` 可独立运行版本固定后新增的口语改写。两组各自开新会话并分别统计成绩。

`cases/natural_dialogue_cases.json` 保存逐轮原话与单独的人工审查要点。使用 `.venv/Scripts/python.exe -m demo.run_natural_dialogue_eval --repeat 3 --concurrency 3` 对本机普通聊天服务做重复测评。模型只收到原话，连续追问复用该试次的会话。脚本保存原答复、实际工具参数、子任务、回查结果和耗时。工具、会话及执行归档的检查与人工阅读内容的判断分别记录。主测评集（本地留档）与自然问法实测（本地留档）。

### 多 Agent 自然派发和固定资料对照

[同一份题集](cases/agent_collaboration_p1.json) 供两类实验使用。本机汇总（本地留档） 记录分母及成本口径，逐题调用（本地留档） 可核对真实角色节点，对照答卷（本地留档） 保存匿名位置、评分依据、用量与 Trace。

普通聊天只发送原问题，使用新会话、真实 Flask 流式入口和当前本地数据。题目中没有指定角色。按一轮是否实际出现四位业务角色的模型或专业复核节点计数，每位每轮最多一次。模型有权限提出申请、已提出、实际执行、成功返回主答分列。临时会话与个人聊天目录隔离，运行轨迹仍写入当前库。运行时会真实调用模型并产生费用。

受控对照只抽取带 `capture_plan` 的题目，冻结公开资料后切到测试库记录模型请求。三个模式共用主答、独立末审和最多一次按意见修订，不使用路由、独立初步研判或补查。主答只看到原问题、证据与实际取得的复核结果，末审只看到原问题、草稿与证据。模式顺序按题轮换。单 Agent 不分派专业角色，Agently 增加一位专业角色，CrewAI 在相同业务分工下增加研究员与独立复核员。固定派发只用于控制变量。主答和末审可能分别再次调用同一模型。对照不额外重试格式错误，未取得答复计失败。

在仓库根目录打开独立 PowerShell 运行，以下按单进程展示。对照的每一题在同一进程中串行完成。分片运行时给 `natural` 或 `all` 传相同的 `--shards` 和从零开始的不同 `--shard`，每片写不同文件，盲审时 `--runs` 后列出全部对照分片。先核对快照中的数据范围再执行模型测试。盲评时只打开匿名卷，按题集的核对点保存评分后再读同名的 `.key.json`。

```powershell
$folder = "logs/research-" + (Get-Date -Format "yyyyMMdd-HHmmss")
New-Item -ItemType Directory -Path $folder
$cases = "tests/eval/cases/agent_collaboration_p1.json"
$env:QTRADER_RESEARCH_BACKEND = "agently"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural $cases --output "$folder/natural.json"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends capture "$folder/snapshot.json" --cases $cases
$env:QTRADER_SQL_DB = "QTrader_test"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends all "$folder/snapshot.json" --output "$folder/answers.json"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends blind "$folder/snapshot.json" --runs "$folder/answers.json" --output "$folder/anonymous.json"
```

### P2 同窗日线与专家增量

自然派发记录（本地留档） 中的日常 24 题和复杂 12 题沿用 P1。[补充题集](cases/agent_collaboration_p2.json) 包含 8 道实测排序冲突和 4 道同序或只查数的对照题。按组分别看触发、交接、末审和用时，触发分母包括失败。两次完整运行与修正后的专项复测单列，重复问题不能当成独立用户。汇总（本地留档） 中 `median_s` 包括失败耗时，`no_error_median_s` 剔除流错误，仍含如实报告的资料缺口和澄清。

匿名对照（本地留档） 从第一轮实际申请记录冻结证据与分歧线索。每题的两种模式交替先后，第二轮反转题序，按 2 分事实、2 分覆盖、1 分边界逐题评分，未交付计零，另列双方交付的结果。角色意见和用量只在解盲后核对。先按原始收盘复算，再判断理由是否成立。时延只覆盖资料就绪后的处理。单次命中、申请成功和评分提高应分别判断。

以下命令在新的 PowerShell 中复跑 12 道补充题和其中 8 道冲突题的固定资料对照。全部 12 道派发题的两轮受控答卷另含 Charles 和 Ethan，涉及的本机研报原文未纳入可分发快照。本机完整快照保存在 `logs/agent-collaboration-p2/` 下的 `pairs.json`、`reverse.json`、`other.json` 和 `otherback.json`。完成匿名评分后再打开对应的 `.key.json`。模型请求有实际费用，测试库对照和 pytest 分时运行。

```powershell
$folder = "logs/research-p2-" + (Get-Date -Format "yyyyMMdd-HHmmss")
New-Item -ItemType Directory -Path $folder
$env:QTRADER_RESEARCH_BACKEND = "agently"
$snapshot = "tests/eval/reports/collaboration_p2/snapshot.json"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p2.json --output "$folder/natural.json"
$env:QTRADER_SQL_DB = "QTrader_test"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends pair $snapshot --output "$folder/pair.json"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends blind $snapshot --runs "$folder/pair.json" --output "$folder/anonymous.json"
```

### P3 纠错与耗时复测

[P3 题集](cases/agent_collaboration_p3.json) 共 40 题，其中 4 题与 P1 共用。按问题文本与 P1、P2 合并去重后有 84 题。普通入口只传原话。跨来源 16 题前后使用相同分片和并发度，失败、无资料、澄清与部分回答分开。完整轮、开发轮和修正后的专项验证均有独立 Trace，详见评测汇总（本地留档）和自然调用（本地留档）。

同稿评测使用 `demo.compare_research_backends pair` 和 `blind`。本机 `logs/agent-collaboration-p3/` 中 `archives1.json`、`archives2.json`、`archivea1.json`、`archivea2.json` 保存四批历史草稿，`fresh.json` 保存全部 19 份新派发首稿。含原文的本机材料不随仓库分发。两组按同一取证计划、原始草稿、原始证据、首轮独立核验生成答案。先校验原交付可还原。仅在原审或额外异议要求改稿时进行修订与复审。无新增请求时模型次数为零。仅统计冻结点后增量费用。匿名判读聚焦算术、日期、口径与核心问题覆盖，先记判读再查独立映射。见逐稿对照（本地留档）。

在仓库根用新的输出目录复跑下列示例。普通聊天和对照均可能产生模型费用。测试库复跑与 pytest 分时执行。

```powershell
$folder = "logs/research-p3-" + (Get-Date -Format "yyyyMMdd-HHmmss")
New-Item -ItemType Directory -Path $folder | Out-Null
.\.venv\Scripts\python.exe -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p3.json --output "$folder/natural.json"
$env:QTRADER_SQL_DB = "QTrader_test"
$source = "logs/agent-collaboration-p3/fresh.json"
.\.venv\Scripts\python.exe -m demo.compare_research_backends pair $source --output "$folder/pair.json"
.\.venv\Scripts\python.exe -m demo.compare_research_backends blind $source --runs "$folder/pair.json" --output "$folder/anonymous.json"
```

### P4 纠错召回与误报

[新增日常题](cases/agent_collaboration_p4.json) 共 48 题，普通聊天仅发送原问，每题新会话。题目按强弱、风险、条件、普通读数与概念、跨来源核实分组。优先用固定日期的真实日线复算。自然对话前后各自取证与生成，不能把所有变化归因于专家。

同稿实验将 P3 的 66 份首稿和新增题旧版自然派发的 19 份首稿合为本机 `logs/agent-collaboration-p4/all.json`。沿用上节 `pair` 和 `blind` 命令，输入改为该快照。采用四分片时指定 `--shard 0` 到 `--shard 3` 及 `--shards 4`，匿名评测时同时传入四份答卷。匿名工具按样本编号、原问、快照哈希、模型和原稿轨迹对齐，允许相同问题有多份真实首稿。没有样本编号的旧题集仍要求问题唯一。逐字相同判平，其余按问题覆盖、数值、时间与证据评判，失败也计入。先判读再解盲。

先标出错误的原句、编号和正确依据，再按同一标注复算 P3 与 P4。以错误点为单位，分别记录对准原句且反证成立、替换内容正确及直接修复进入交付三种召回。以正确稿为单位，一份有任意通过宿主检查的错误异议即记误报，即使主答随后否决。另列模型原始候选、主答采纳、未交付和新错。模糊样本保留在质量比较中，退出纠错分母。同题多稿、开发中已看过的错误和单人判读限制外推。原始资料只在本机保存。

评测材料见汇总（本地留档）、逐稿标注（本地留档）、同稿裁决和结果（本地留档）及日常问答（本地留档）。

### P5 日常新题与历史反证重放

[64 道日常新题](cases/agent_collaboration_p5.json) 在开发前锁定。只向普通聊天入口发送原话，P4 与 P5 各用相同五个分片运行 `demo.compare_research_backends natural`。日期解释基于评测日 2026-12-10，未来复测相对日期时需按运行日重建参照。参考数值来自本机通达信原始日线，前复权基准为 2026-12-09。题集、参考数据和代码指纹见汇总（本地留档）。

同一题的两次独立会话按编号与原问对齐，随机排列 A/B，核对完整交付和逐题参照（本地留档）后解盲。评分为 2 分完整正确、1 分有用但漏答或有次错、0 分核心错误或无交付。流程完成状态与正确性分开统计，失败保留在总分母中。逐题记录（本地留档）保留两版调用轨迹编号、时间参数、原稿、异议、裁决和评分理由。

旧稿重放（本地留档）来自 P4 的 85 份同稿对照。用真实原始候选检查哪些意见被新增规则拦下，未重新生成该批最终答卷。旧题复测、专项验证与新题评分分开记录。

同稿复核（本地留档）从 P5 正式首测中取出 37 份进入核验的首稿，32 份只需一次核验且能逐字还原交付。仅指定角色时，专业请求不带待核对草稿，这批调用只计费用。另按题组给出统一核对指令，19 份通过原始引用和条件校验。其余 13 份未改写问题或放宽权限。使用本机 `logs/agent-collaboration-p5/triggered.json` 及前述 `pair`、`blind` 命令，共四个分片。核对实际请求的草稿与原始证据后，答复逐字相同的沿用原评分，变化的答复独立判读。该对照不替换自然答卷。样本数与纠错个数按稿计算，同一道题多条异议不重复计为多道修复。

### P6 结论、自然派发与同稿复核

[84 道新题](cases/agent_collaboration_p6.json) 与其余 26 份题集按文本去标点与空白核对。2026-12-10 的两次普通聊天对照各六分片，经 `demo.compare_research_backends natural` 只发送用户原话。题集、参考数据（本地留档） 和评分规则提前确定。匿名 A/B 按整段可见回答判读，未答、错误和失败均计入。自然会话（本地留档） 保存逐题成绩及轨迹，耗时和费用见汇总（本地留档）。

同稿对照（本地留档） 使用本机 `logs/agent-collaboration-p6/matched.json` 及 `matched-labels.json`。P3 至 P5 的原始轨迹中，90 份稿可还原，含 18 份错稿的 19 处错误与 72 份正确对照。每版按 `QTRADER_SQL_DB=QTrader_test` 使用 `pair` 四个分片，冻结相同的原问、证据、专业角色、分歧依据、草稿、原首审和原交付。只在离线实验中复用原首审，验证条目、引用和逐字交付，避免新版先行重判改变分母。修订仍使用当前独立审核。无专家组复用首稿，无新增推理费用。核对原始提案、宿主过滤、主答裁决及交付。错误按预先标注的位置与具体问题逐处核实，正确稿被误报或引入新错按稿去重。历史稿用于开发，比例与自然会话分开解读。

### P7 多条件交付和专家增益

[首测 112 题](cases/agent_collaboration_p7.json)和[追加 32 题](cases/agent_collaboration_p7_followup.json)先后与已有题集及历史实验原话去标点、空白、大小写后比对。查重仅排除整句相同。首测每版 7 个分片，追加每版 5 个分片。普通聊天在项目配置的数据源上取证，每题新会话只发原问，读取逐条调用、交付结果及模型用量。首测（本地留档）比较 P6 和 P7 首版，追加（本地留档）比较 P7 首版和加固版，分别匿名判读后解盲。回归（本地留档）用加固版重跑首测题，完全相同的答复沿用原分，其他答复对照参照数值（本地留档）逐份复核。回归题已经见过，不能加进新题数。2 分表示完整答对，1 分表示有用但存在漏项或次错，0 分表示核心错误或未交付。失败进入分母，过程状态单独统计。

同稿输入（本地留档）保留历史来源、日线或研报证据、原稿和原答，共 134 份。运行时不读取评测标注（本地留档）。沿用 P6 的 90 份可复现稿，另取 44 份真实首审前草稿，后者直接渲染，不向模型透露原核验意见。四组拆分原稿、仅程序、仅专家、两者联合。只要触发修订就共用主答和独立末审规则。程序检查本身不调用模型。实验中关闭专家的原句程序提示，保留公共计算数据。两路同时提出异议才追加联合修订，其余按原稿或唯一有信号的答复逐字复用。只统计实际请求一次。判断召回时按原句及具体错误核实，主答采纳、最终答全和正确稿受损另计。

在项目根目录用以下命令复跑当前版本。需要已配置的真实模型和本地数据。自然对话先运行，同稿实验单独指定测试库。默认整份串行，分片复跑可给命令加 `--shards N --shard i` 并为各分片指定独立新文件，编号从 0 开始。模型会重新采样。

```powershell
$folder = "logs/agent-collaboration-p7/recheck-" + (Get-Date -Format "yyyyMMdd-HHmmss")
New-Item -ItemType Directory -Path $folder
$env:QTRADER_RESEARCH_BACKEND = "agently"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p7.json --output "$folder/natural.json"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p7_followup.json --output "$folder/followup.json"
$env:QTRADER_SQL_DB = "QTrader_test"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends ablation tests/eval/reports/collaboration_p7/snapshot.json --output "$folder/ablation.json"
```

汇总（本地留档）记录版本指纹、分组、时延、用量、正确率、敏感性分析与局限。逐稿记录（本地留档）按编号列出原始反证、过滤、主答裁决、修改正文、判读和联合稿来源。复核实验每轮 6 个分片。P6 比较组采用当时的提示，仅让实验入口接受审前快照。P7 两轮分别执行，不能当作 268 份独立稿件。

### P8 同预算主答自检

[160 道日常问题](cases/agent_collaboration_p8.json)及逐题参照（本地留档）用来比较普通聊天。每次发同一句原问，谱系记录、最终回答和执行状态见自然对照（本地留档）。本次直连域名及实时除权源不可用，评测进程使用系统已有的回环 HTTPS 代理访问同一模型网关，并固定历史行情为已核验的真实通达信前复权快照。未复权读取原始日线。不更改本机代理、服务设置或报表数据源。复测结果须注明使用相同快照。

运行 `demo.compare_research_backends review_pair` 时，输入 203 份冻结草稿（本地留档）。其中包括真实首轮材料、原稿及原始 Trace。不得把评分标注（本地留档）给被评模型。分组为原稿、程序初筛、主答二次自检和指定专业角色。后两组交替先发，传相同原问、事实和逐日复算。两组共用配置和请求上限，每稿一次提案，有异议时至多再发一次独立裁决，有修订时至多一次独立末审。使用实际网关回执核对模型和参数，报告实际消耗。程序组触发后的改写仍由主模型执行。运行时在测试库归档，失败留在总分母。

```powershell
$env:QTRADER_SQL_DB = "QTrader_test"
$env:QTRADER_RESEARCH_BACKEND = "agently"
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends review_pair tests/eval/reports/collaboration_p8/snapshot.json --output logs/agent-collaboration-p8/recheck.json
```

同稿逐份证据（本地留档）记录原始反证、结构校验、裁决、完整交付和错误增量。评测汇总（本地留档）记录错稿召回、正确对照的误报和受损及各角色表现。样本定向选取，配对复核的角色为实验指派。日常自然触发按普通聊天的实际角色轨迹统计。

### P9 查数、计算和复杂分析的端到端评测

[首轮 208 道问题](cases/agent_collaboration_p9.json)先做 P8 与 P9 初版配对。修复同股重复拆分、单位拒绝和窗口条件误路由后，冻结[另 208 道留出题](cases/agent_collaboration_p9_holdout.json)，用于最终版首次端到端评测。两批各有查数 80 道、确定性计算 80 道、复杂分析 48 道。普通聊天接口按题新建会话，每版每题发一次，只传原问。两批用同一真实模型和已核验的通达信历史价格快照，未复权读本机原始日线。保留来源限制、披露时期、失败和追问。首轮参照（本地留档） · 留出参照（本地留档）

在已配置真实模型和数据的仓库根目录，可用下列已有入口复测当前工作树。需要逐题复现本报告时，以相同历史数据和前复权基准日运行。同一批可用 `--shards 8` 和 `--shard 0` 至 `--shard 7` 分片，各用独立输出文件。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p9_holdout.json --output logs/agent-collaboration-p9/recheck.json
```

按问题核对证券、日期、口径、实际计算、必答项和缺口。模型初评使用匿名答卷，开发助手复算部分评分分歧。查数和确定性计算分别统计完整答对率。执行等待、澄清和部分交付按答复质量计入总分母。最终完整答对分别为查数 80/80、计算 78/80、复杂分析 39/48。首轮配对（本地留档） · 最终留出逐题证据（本地留档） · 汇总（本地留档）

### P10 复杂分析的首次完整交付

改前和改后各跑一次[30 道配对题](cases/agent_collaboration_p10.json)。修订完成后再跑[24 道正式留出题](cases/agent_collaboration_p10_release_holdout.json)，大盘、板块、多条件各 8 道。每题使用新会话，从普通聊天 SSE 入口仅发送原问。两批使用 `deepseek-v4.1-flash` 和同一份核实过的行情快照。[开发留出题](cases/agent_collaboration_p10_holdout.json)和[归档专项题](cases/agent_collaboration_p10_market_followup.json)的运行结果单列在汇总里。

正文每个必答点都有正确依据、首屏给出实质结论且所有子项完成才记全对。部分完成、澄清及运行失败保留在分母里。总耗时包含失败试次，首段耗时只统计实际收到正文的试次。匿名评分和复算更正均保留在逐题记录。汇总（本地留档） · 配对记录（本地留档） · 正式留出记录（本地留档） · 逐题参照（本地留档）

在仓库根目录，使用已配置的模型和相同真实行情快照可复测留出题。分片运行时使用 `--shards 6` 和 `--shard 0` 至 `--shard 5`，每片写入独立文件。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m demo.compare_research_backends natural tests/eval/cases/agent_collaboration_p10_release_holdout.json --output logs/agent-collaboration-p10/recheck.json
```

### P11 复合行情和板块成分覆盖

通过真实普通聊天接口逐题发起新会话。初轮运行 P10 的 24 道正式题及 [P11 首轮 24 道新题](cases/agent_collaboration_p11_holdout.json)。复算初轮的路由日期、条件次数、首日前收和名称规范化后，最终版再次回放 P10 的 24 道正式题，并用 [另一批 18 道独立新题](cases/agent_collaboration_p11_release_holdout.json) 验证换标的、换时段和换条件组合。初轮新题只用于开发复核，最终新题首次单独计分。每轮仅将原问发给被评模型。

对照使用同一真实模型和已封存的通达信日线与大盘归档。主对照沿用评测进程未载入官方 Fetch 的条件，板块成分按两版实际采集能力记录。另按项目启动方式载入本机用户层的官方 Fetch 配置，核对同发布方、同板块代码的历史日线，再独立运行一批历史题。两种条件分别统计。正文、首屏和所有必答项状态同时满足才计全对。部分完成、澄清、实际运行失败计入分母。P11 评测汇总（本地留档）

### 普通聊天自主取证的配对评测

118 号题集包含 24 道回归题与 24 道封存开放题。两版各题分别运行三次，使用同一模型配置和同一批有归档指纹的公开资料。运行脚本为 `demo/eval_autonomous_evidence.py`。先在有公开问答记录的工作区执行 `capture --trace-ids <执行标识1> <执行标识2>`，只选择可公开的问答，快照保存在 Git 忽略的 logs 目录中。再使用 `run --source-root` 指明待测版本。运行进程显式设置 `QTRADER_SQL_DB=QTrader_test`，读写范围限定为测试库、测试会话及输出目录。公开报价、K 线和失败响应保留来源与日期。实时核查单独使用 `run --live-smoke --version live-smoke`，按项目服务启动脚本向进程传入已配置的公开抓取凭据。

全部试次落盘后，对同一目录运行 `blind --version <候选目录名>`，再运行 `review-page` 从实际 Web 阅读组件提取各答复的首屏。评审者打开生成的 `blind-review.html`，可查看两边的首屏、全文和各自请求的实际资料。版本对照保留在 `blind-key.json`。每对答复分别评原问、依据、范围和首屏可读性，填 A、B、平或不可比，并说明总体偏好。两边的硬错误分别检查，未检查保持待评。浏览器保存填写进度，点「导出评审 JSON」生成选票。计票时使用 `score --ballot <导出文件路径>`，保留原始评审包。留出题同一版三次胜两次计该版胜，门槛为新版 13 道及以上且关键错误为零。

12 月 4 日，用户委托 Codex 代评正式二版题集。144 对匿名选票已封存后计票。留出题为新版 6、旧版 4、平 14；候选 7 个试次有关键错误，结论为未通过。独立真人票数为 0。通俗结论与案例（本地留档） · [本批封存选票](../../logs/agent-release-gate/spec118/final/delegated-ballot.json)

其他评审者可在 [匿名盲评页](../../logs/agent-release-gate/spec118/final/blind-review.html) 填写。R 为回归题，J 为封存开放题，各 24 题，每题三对，共 144 对。可在同一浏览器分次填写。逐侧展开「核对本次取证」后勾选「已核对关键数字、来源、权限和引用」，有硬错时每行记录一项。总体偏好填完后写一句可复查的理由。导出文件请保存在下载目录，和评审包里的空白原票分开。飞书已弃用，评审只使用本批已封存的 Web 答复。

在仓库根目录运行以下命令可统计导出的票。把最后的路径换成实际下载位置。结果写入同批 `release-result.json`，部分选票只统计进度。

```powershell
.\.venv\Scripts\python.exe -m demo.eval_autonomous_evidence score --cases tests/eval/cases/autonomous_evidence_118_v2.json --folder logs/agent-release-gate/spec118/final --version v118 --ballot "$env:USERPROFILE\Downloads\blind-review.json"
```

`measure` 读取同一批试次的执行归档，以首段正文 SSE 提交时间、用户侧总耗时、逻辑请求、供应商尝试、冻结资料的实际读取与复用作比较。从供应商响应取输入、输出及缓存用量，按相应模型和调用时段的项目费率估算费用。样本至少 20 个才报告 P95。真实通道实测各自归档。

最初的 `autonomous_evidence_118.json` 留作开发回归。修正空澄清字段和单一任务的独立来源限定后，正式配对采用 `--cases tests/eval/cases/autonomous_evidence_118_v2.json`，所有命令指定这一题集、同一个 `--folder logs/agent-release-gate/spec118/final` 及候选版本 `--version v118`。两版从同一份冻结行情重新开始，新增的 24 道留出题使用 J 编号。初次验收保留在上级目录。

生成阅读对照时，分别从冻结工作树和候选构建 Web。给 `review-page` 传 `--baseline-url` 和 `--base-url`，分别指向两份本机前端。脚本在每个版本的实际阅读组件中打开归档消息、按同等高度截取首屏，并将图片和文字嵌入匿名评审页面。打开已生成的页面、填写和导出选票均可离线完成。

复评使用 `cases/autonomous_evidence_118_v3.json` 和独立目录 `logs/agent-release-gate/spec118/reassessment-v3`。R01 至 R24 沿用原回归题，K01 至 K24 是本轮单独封存的发布用题。两个版本各跑三次，使用同一份真实行情归档和模型配置。快照与日线视图仅投影归档中对应种类的原始字段，未收录的读取按缺失处理。评审逐项查看匿名答复、实际取证与首屏，先封存选票再揭晓。沿用发布线，24 道留出题至少赢 13 道，全部候选试次的关键错误为零。


第四套题保留 R01 至 R24，开放题为 M01 至 M24。对照使用同一份真实行情，允许从已归档且确证已入库的新闻按条数查看目录。候选能由模型选择需要核对的行情指标，程序按同一标的和日期计算当日或区间收益、涨跌家数和极差。对照结果保存在独立目录，旧题专项复查单列。供应商限流和无数据回答都保留。[复评归档](../../logs/agent-release-gate/spec118/reassessment-v4)

第四套题正式配对目录为 `release-review`。新版胜 13、旧版胜 3、平 8，一处盘中振幅推断缺少依据，未切换。另用独立请求生成第五套开放题并封存指纹，沿用相同真实资料与发布线。历次结论（本地留档）

第五套题的 144 对选票揭晓后，新版胜 16、旧版胜 5、平 3，有 4 个关键错误试次。第六套在相同冻结行情上保留回归题，另行封存 24 道独立开放题和模型配置。代理评审使用实际首屏、全文和该侧工具原件核对，先封票再揭晓。[第五套结果](../../logs/agent-release-gate/spec118/independent-check/release-result.json)

第六套留出题为新版 18、旧版 6，7 个候选试次出现关键错误，原后端继续服务。第七套沿用相同 24 个领域与同一份行情，题集在候选代码冻结前封存。保留第六套全部结果和下一候选对旧错题使用原模型提案的逐项专项复验，这些专项结果单列于正式评分。[第六套计票](../../logs/agent-release-gate/spec118/verified-release/release-result.json) · [专项取证](../../logs/agent-release-gate/spec118/contract-review/previous-defects-evidence.json)

第七套 24 道开放题新版胜 20、旧版胜 3、平 1，144 次候选回答有 4 次关键错误。本次原始提案专项在相同资料上复核 9 次，第八套继续使用独立封存题。旧回合保留失败和完整原文。[第七套计票](../../logs/agent-release-gate/spec118/contract-review/release-result.json) · [第八套事先约定](../../logs/agent-release-gate/spec118/source-window-release/review-plan.json)

第八套新题中候选胜 16/24 道，144 次回答有 3 次关键错误。修订版的同题复评保留相同的 48 个题面、价格快照与旧版原始试次，并在正常 SSE 入口重新运行候选的全部 144 次。采用新的独立 A/B 打乱顺序，先封票后揭晓。[第八套计票](../../logs/agent-release-gate/spec118/source-window-release/release-result.json) · [同题复评预登记](../../logs/agent-release-gate/spec118/method-validation/review-plan.json)

同题第一次修订复评为 19 胜、4 负、1 平，144 次出现两次关键错误。回放程序分别记录流式交付正文、Trace 归档查询和历史回读。归档读取失败保留实际交付并标明核验错误。运行真实模型对照时，避开会重置测试库的工程测试。[复评选票](../../logs/agent-release-gate/spec118/method-validation/delegated-ballot.json) · [第二次同题复评约定](../../logs/agent-release-gate/spec118/paired-release/review-plan.json)

第二次同题复评的唯一关键错误为把上周收盘列为本周实际记录。采用相同材料再跑完整候选，保留当次失败；判读时只有双方实际来源、全文、首次显示文字和图片全部相同的已封存材料可以原样确认同一判断。[第二次复评](../../logs/agent-release-gate/spec118/paired-release/release-result.json) · [周内记录复评约定](../../logs/agent-release-gate/spec118/weekly-records/review-plan.json)

第三次同题复评为新版 20 胜、3 负、1 平。区间首尾与中间缺口的关系，以及展示五日时多列前收，共两次关键错误。本次修订沿用相同题、快照及旧版原始试次，重新运行全部候选，另用原模型提案复验两个错误和三次未交付。[第三次同题结果](../../logs/agent-release-gate/spec118/weekly-records/release-result.json) · [原错回放](../../logs/agent-release-gate/spec118/daily-count-release/previous-defects-evidence.json)

第四次同题复评在开放题中胜 21 道，144 次均交付且可回读。单张报价能否判断收盘位置，以及相对收益和绝对收益比较，仍有两处关键错误，当次未切换。保留已封存的原始试次和原模型提案。[逐题结果](../../logs/agent-release-gate/spec118/daily-count-release/release-result.json) · [修订复核](../../logs/agent-release-gate/spec118/scope-release/previous-defects-evidence.json)

2026 年 12 月 4 日，118 版已切换到本机网页。最终 24 道开放题新版胜 21 道、旧版胜 3 道，平局 0 道。141 对沿用相同记录，另外 3 对重新实跑并盲评。144 个会话均可回读，关键错误为零。完整评测与网页回执（本地留档）

## 公开版本的评测材料

只保留离线测试依赖的评测基线、拒答统计和复算程序。账户样例使用独立的测试金额。原始对话、账户记录、实盘数据和历史运行报告不随源码发布。运行 market_indicator_127 下的复算程序前，需自行提供有权使用的 market-inputs.json 及对应 CSV，并保留原始校验信息。
