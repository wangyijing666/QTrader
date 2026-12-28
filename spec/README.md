# Spec 索引 — QTrader 量化交易软件

- **更新于**：2026-12-12
- **规模**：governance 5 · planned 7 · implemented 122 · archived 28

> 本文件是 `spec/` 的**状态账本索引**，不是变更日志。**变更历史见各 spec 文件末尾的「变更记录」章节与 `git log`**——2026-09-24 整合时，此前堆积在本文件顶部的 64 条倒序 `Updated:` 记录（占原文 55% 体积）已删除，目录树（与下方清单重复且常失真）亦一并移除。

---

## 用途

`spec/` 是本项目架构与契约的**状态账本**：所有"对外行为、接口、架构边界"的设计与落地状态都记在这里，由 coding agent 在每次相关改动时持续对账。它不是一篇大文档，而是一棵分状态的目录树。

| 当前问题 | 契约入口 |
|---|---|
| **股票工具改造当前先做什么** | [123 个股基础指标查询](<planned (待实现)/123-个股基础指标查询工具SPEC.md>)维护个股指标清单。[124 通用计算](<implemented (已实现)/124-通用计算工具SPEC.md>)提供纯算术和指标内部复算。[125 A 股交易日历](<implemented (已实现)/125-A股交易日历工具SPEC.md>)提供指定日开休市、相邻交易日和区间开市日。 |
| 怎样查股票、板块和指数的技术指标 | 按标的、周期和时点选取 QMT、AkShare 或本地归档，查询 MACD、相对强弱、量价及板块成分指标。[127 股票、板块与指数指标查询](<planned (待实现)/127-股票、板块与指数指标查询工具SPEC.md>) |
| 怎样查上市公司产品、行业、地区和渠道的收入与毛利 | 普通聊天按报告期及披露版本查询分项，支持同版来源切换和跨公司逐项比较。[128 上市公司分部经营数据查询](<implemented (已实现)/128-上市公司分部经营数据查询工具SPEC.md>) |
| 怎样看行情并挑几只值得观察的 A 股 | 普通聊天用收盘行情判断普涨、轮动或普跌，给候选及依据，也可限定行业和历史可见时点。[129 行情分析选股](<implemented (已实现)/129-行情分析选股工具SPEC.md>) |
| 怎样弄清一只股票为什么涨跌 | 普通聊天同窗比较个股、大盘和同行，核对公告与新闻的出处和时间。[130 个股涨跌解读](<implemented (已实现)/130-个股涨跌解读工具SPEC.md>) |
| 怎样查一轮回购做到哪一步、一次分红哪天实施 | 普通聊天按同一事项关联方案、进展和结果，按披露截止回看。[131 上市公司事项进展](<implemented (已实现)/131-上市公司事项进展查询工具SPEC.md>)。[131 本地草稿](<planned (待实现)/131-上市公司事项进展查询工具SPEC.md>) |
| 怎样比较两只 ETF、看看是否买重复 | 普通聊天按可见基金报告核对跟踪指数、前十大持仓、同期期末规模、费率与共同重仓。[132 ETF 对比与持仓穿透](<implemented (已实现)/132-ETF对比与持仓穿透工具SPEC.md>) |
| 怎样查一只股票何时解禁、股东拟减持和实际减持多少 | 在普通聊天按公开截止核对解禁批次、减持计划、进展和全轮结果，支持同版公告切换及股东追问。[133 个股解禁与股东减持](<implemented (已实现)/133-个股解禁与股东减持查询工具SPEC.md>) |
| 怎样查机构来过哪场交流、公司前后怎么说 | 普通聊天按公开截止查调研记录、参与机构和管理层问答，按同一主题对照两场原文。[134 A 股机构调研与管理层问答](<implemented (已实现)/134-A股机构调研与管理层问答工具SPEC.md>) |
| 普通聊天怎样发图并追问 | 每条消息可粘贴或选择最多 5 张，后续消息可继续添加。原图参与普通对话和计算。[126 普通聊天图片上下文](<implemented (已实现)/126-普通聊天图片上下文SPEC.md>) |
| 何时需要改金融对话的共用规则 | [121 金融对话通用流程](<planned (待实现)/121-金融对话通用流程重构SPEC.md>)。涉及意图、澄清、取证、计算或答复的共用行为时查这里。查找原 120、122 时见[资料去向](#参考文档)。 |
| 应用总体架构、行情和模拟盘 | [01-01 系统架构](<implemented (已实现)/01-01-系统架构V2-SPEC.md>)、[105 QMT 只读数据源](<implemented (已实现)/105-QMT共享内存数据源SPEC.md>)、[64 模拟盘](<implemented (已实现)/64-分钟级实时模拟盘SPEC.md>) |
| 当前运行版本的 AI 对话如何路由和执行 | 模型候选、澄清卡点选与手填定向续接见 [106 子任务与确认](<implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>)、[Agent 架构导读](../docs/Agent架构导读.md)。97 保留历史设计和显式角色编排参考。普通聊天的取证、阅读和本机发布验收见 [118 自主取证与分析交付](<implemented (已实现)/118-Agent自主取证与分析交付SPEC.md>) |
| QMT 断线时还能查什么 | [111 离线行情与工具韧性](<implemented (已实现)/111-QMT离线行情与Agent工具韧性SPEC.md>) |
| 如何用免费渠道补强和兜底实时数据 | [114 免费实时数据与时效校验](<planned (待实现)/114-免费实时数据接入与时效校验SPEC.md>) |
| 板块轮动怎么查询、回看和补全 | [117 板块轮动与盘中跟踪](<planned (待实现)/117-板块轮动与盘中跟踪SPEC.md>) |
| 如何观察 A 股市场驱动和检验日频影响因子 | [119 A 股影响因子](<planned (待实现)/119-影响因子与市场催化观察SPEC.md>) |
| 哪天的日 K 可用、导入和复盘补归档的结果 | [47 数据中心与日 K 完整度月历](<implemented (已实现)/47-数据完整性看板SPEC.md#27-数据中心日-k-完整度月历>) |
| 计划何时有效、如何提醒与复盘 | [106 预览证据与确认](<implemented (已实现)/106-Agent子任务执行与计划确认SPEC.md>)、[107 条件与版本](<implemented (已实现)/107-交易计划条件与提醒复盘一致性SPEC.md>)、[109 确认与恢复](<implemented (已实现)/109-交易计划确认持久化与故障恢复SPEC.md>) |
| 晨报怎样使用公开轮动归档，复盘如何给页面和模型提供同日证据 | [112 晨报、公开复盘及按日归档](<implemented (已实现)/112-盘前晨报与盘后复盘重构SPEC.md>) |
| 个股分时拐点、原做 T 研究 | [07 个股详情](<implemented (已实现)/07-个股详情页SPEC.md#分时-ml-拐点>)、[63 做 T 研究](<archived (已归档)/deferred (推迟)/63-持仓分时做T战术层SPEC.md>) |
| 如何比较真实账户与回测净值 | [60 按共同交易日比较净值](<implemented (已实现)/60-实盘与回测净值快照SPEC.md>) |
| 看板、归档 Trace 和正式基线 | [92 指标看板](<implemented (已实现)/92-Agent延迟分位与Token成本看板SPEC.md>)、[93 评测](<implemented (已实现)/93-量化Agent行为评测Harness SPEC.md>)、[执行和证据入口](../tests/eval/README.md) |
| 本地候选如何安装、验收和回滚 | [开源安装与回归](../README.md#开发与验证)、 [108 评测门禁](<implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>)、[110 本地发布与验收](<implemented (已实现)/110-QTrader本地发布与项目验收SPEC.md>) |
| 模型原始输入输出、拆分、上下文、记忆与 RAG 全程回溯 | [113 全链路执行证据与可观测](<implemented (已实现)/113-Agent全链路执行证据与可观测SPEC.md>)（隔离回归和真实供应商联查已通过） |
| 公开文档与历史材料范围 | [文档目录](../docs/README.md) |

## 四类文档

- `governance (治理)/`：**持续生效**的规则（测试口径、发布 / 版本、兼容策略、架构边界），与 planned / implemented 状态无关。
- `planned (待实现)/`：已设计、尚未完全落地的契约或未来工作。
- `implemented (已实现)/`：已落地的契约 + 指向实现的锚点（文件 / 函数 / 测试），作参考架构。
- `archived (已归档)/`：搁置 / 废弃的设计，留下决策、不再是实现入口。

## 生命周期

1. 新的设计型改动 → 在 `planned (待实现)/` 写一条 spec（用 [SPEC模板.md](SPEC模板.md)）。
2. 代码 / 测试证明它落地 → 把 spec 移到 `implemented (已实现)/`，补实现锚点，**同一工作项里更新本 README**。
3. 只部分落地 → 留在 `planned (待实现)/`，记录已实现 / 推迟 / 剩余验收标准。
4. 不再需要 → 移到 `archived (已归档)/`，保留决策摘要。

---

## 当前 spec 清单

### governance（持续生效）· 5 份

| 文档 | 一句话 |
|------|--------|
| `governance (治理)/测试治理SPEC.md` | 测试口径与门禁（TDD/回归/测试文档同步） |
| `governance (治理)/前端测试治理SPEC.md` | 前端四层防线（TS 静态分析 → vitest 组件测试 → Playwright E2E）+ 覆盖率门禁 + ECharts/SSE mock 规范 |
| `governance (治理)/Agent开发规范SPEC.md` | Agent 开发规范与纪律 |
| `governance (治理)/LLM应用选型规范SPEC.md` | LLM 应用形态选型阶梯（L1 单次调用 → L2 固定工作流 → L3 自主 Agent）+ 判例 |
| `governance (治理)/代码质量审查SPEC.md` | 全量代码审查记录：首审 → 六轮 2026-09-23（47 发现 / 7 P0，评分 8.0 → 6.5） |

### planned（待实现 / 部分实现）· 7 份

本表按编号排列。股票工具选定后，每个对模型开放的工具建立一份实施 Spec。字段、数据缺口和验收进度归该工具，跨工具的对话规则归 121。新增契约时从全部目录核对编号。

| 文档 | 一句话 |
|------|--------|
| `planned (待实现)/114-免费实时数据接入与时效校验SPEC.md` | 报价、分时、主备切换、公告、快讯、后台异动、竞价采样及期现联动已验收。11 月 30 日实采已核对分源延迟与分钟首见，12 月 5 日在 QMT 断连时核对了腾讯报价与同日通达信收盘归档。国金终端竞价字段及虚拟数量单位的同刻对照仍待验收。 |
| `planned (待实现)/117-板块轮动与盘中跟踪SPEC.md` | 行业与重点概念的日终排行、资金、持续性及补全接入 AI、晨报与复盘。设置页维护次日概念池，后台采集五分钟观察点，页面、工具、数据中心与晨报核验共用盘中归档。待三个实际交易日、行情 P95 对照、盘前至盘后全链路和后续 1 / 3 / 5 日回放样本。 |
| `planned (待实现)/119-影响因子与市场催化观察SPEC.md` | 本机运行版包含强势行业选股、十因子预设与 17 项目录，以及市场观察和财联社采集。个股诊断、自选变化、持仓风险及行业成分确认复用同日因子。行业 1,920 组结果已复算，个人账户非零暴露待同期持仓补证。因子研究可回读四段历史复验、两套强势行业组合的 Top 5、同池超额和逐股证据，并从 MySQL 冻结输入重跑。行情适用性已复核八段、176 个样本外信号日和 17 项因子的三个持有期及五分组。新增四段含 74 个下跌日，可对照原样本剔除两日的结果。新增段有三段的 5 日反转持有 5 日为正，成交额「5 日正向、10 日反向」复现 0 / 4。检验默认勾选 14 日低区间波动，选股从空组合进入。只读工具可比较最新十七因子归档、指定报告及最新任务。QMT 历史成交指标已通过独立空库回放，北交所同批盘中行情和财联社逐轮覆盖待补证，随后验收事件行情对照及真实对话。 |
| `planned (待实现)/121-金融对话通用流程重构SPEC.md` | 已接入换股追问、研报与财务联合复核、复合读数比较、按项记忆、条件复查和同窗日线分歧复核。P9 实现指定日读取和逐问实算。P10 加入多日大盘对照、板块取证、复杂问项末审和首屏交付。P11 增加同轮日期绑定、逐日条件实算、同日板块比较和成分分页。五类意图、提醒及整体验收仍按本契约推进。 |
| `planned (待实现)/123-个股基础指标查询工具SPEC.md` | 单一个股工具提供基础指标查询及年报、半年报、一季报和三季报解读。支持按披露截止查最新报告、各季度单季及累计，二、四季度可按同口径累计原值计算并核对更正公告。公司事件正文、跨股类市值和其余财报口径继续按字段验收。 |
| `planned (待实现)/127-股票、板块与指数指标查询工具SPEC.md` | 普通聊天已接通股票、板块与宽基的独立指标查询。已实测个股分钟与周线、两只东方财富板块指数、宽基日线、行业广度、资金及两融。盘中连续更新、时效和其余板块覆盖仍按组合验收。 |
| `planned (待实现)/131-上市公司事项进展查询工具SPEC.md` | 本地原草稿。首版覆盖沪深 A 股集中竞价回购和现金分红，定义批次、公开截止、同版来源兜底与茅台、宁德时代的真实验收。 |

### implemented（已实现）· 122 份

| 文档 | 一句话 |
|------|--------|
| `136-记忆归档成本与质量门禁SPEC.md` | 自动归档按价值门槛与小时/日预算限流；跨会话去重、置信度门槛、单会话条数上限；提供归档统计接口。 |
| `135-记忆归档与时效增强SPEC.md` | 会话变化后增量归档、无饿死队列；观点/结论按时间与标的级持仓事实过期；过期软删除可恢复并每日维护；失败退避。 |
| `130-个股涨跌解读工具SPEC.md` | 普通聊天同窗比较个股、沪深 300 和同行，核对公司公告新闻与可见时点。八组真实网页案例通过，含停复牌、盘后披露、缺证答复及行情与公告的真实来源切换。 |
| `132-ETF对比与持仓穿透工具SPEC.md` | 普通聊天查询沪深股票型 ETF 持仓、规模及费率，复算同一期披露的共同持仓和金额。三只真实 ETF 完成 7 组网页验收，核对盘中可见截止、正式同版切换和原文归档。 |
| `133-个股解禁与股东减持查询工具SPEC.md` | 普通聊天查询沪深 A 股解禁公告及减持计划、进展和结果。用寒武纪、中复神鹰验收 9 组真实网页用例，另验官方同版切换、精确历史截止和深市公告。 |
| `134-A股机构调研与管理层问答工具SPEC.md` | 普通聊天按公开时点查活动、机构名单和管理层问答，支持前后同口径对照、追问换场和正式同版取证。中际旭创 9 组真实网页用例及两条来源故障路径通过。 |
| `131-上市公司事项进展查询工具SPEC.md` | 普通聊天查询同一轮回购或分红，支持历史公开截止、同版原文切换和本地归档。茅台与宁德时代 9 组真实网页验收完成。 |
| `129-行情分析选股工具SPEC.md` | 普通聊天根据 A 股收盘行情与行业强弱筛选观察候选，逐股展示同行对比与成交额。已完成六轮真实网页验收及同源复算。 |
| `128-上市公司分部经营数据查询工具SPEC.md` | 普通聊天查年报、半年报的四维八项经营指标，支持同版归档、正式原文与结构化数据核验、跨公司逐项比较。十项真实验收完成，科力股份通过北交所准入。 |
| `126-普通聊天图片上下文SPEC.md` | 普通聊天每条消息可附 1～5 张 PNG、JPEG、WebP。原图和文字进入同一模型请求，支持跨轮追问和调用既有工具。 |
| `125-A股交易日历工具SPEC.md` | 普通聊天用 `query_trading_day` 查询 A 股指定日开休市、严格前后交易日及含首尾区间。13 道真实模型原问各调用一次，涵盖调休、跨节和超出覆盖。 |
| `124-通用计算工具SPEC.md` | 普通聊天按给定数值做十进制计算。纯文本支持按原问顺序执行最多三个独立算式，图片保持单项。回本涨幅和按比例收费均有真实模型回执。 |
| `118-Agent自主取证与分析交付SPEC.md` | 已在本机网页启用。普通聊天由模型按需选取资料，查询范围、字段和区间收益由宿主核对。支持根据实质证据分歧追加专业核对，资料更新后失效重核。24 道开放题新版胜 21 道、旧版胜 3 道，平局 0 道，144 个会话回读一致。飞书已弃用。 |
| `108-Agent工具质量与评测发布门禁SPEC.md` | 固定快照、语义变体与复杂问句、多轮续接、故障注入、独立业务路由及真实数据源对账。核对工具参数、物理重试、末稿复核与正文数字。 |
| `110-QTrader本地发布与项目验收SPEC.md` | Windows 本地候选可复装，干净启停、真机业务抽查、隔离故障恢复及脱敏演示有验收证据。 |
| `112-盘前晨报与盘后复盘重构SPEC.md` | 晨报首次出刊留存原观察。公开复盘核对同日行情、轮动、资金及晨报观察，按门槛归档并向模型提供只读分项证据。交易计划独立核对，历史重算支持预览。 |
| `60-实盘与回测净值快照SPEC.md` | 真实账户与回测净值快照，按共同日期计算差异；回测页可保存和比较。 |
| `02-策略系统SPEC.md` | 内置策略总览、Backtrader 注册与策略参数，实盘执行移出产品范围。 |
| `05-01-行情深度挖掘实现计划SPEC.md` | 同日市场广度、股票与 ETF 分组、涨跌停和异动、市场情绪按时采样与历史查询。 |
| `06-01-风控系统SPEC.md` | 回测撮合与 ADX，模拟盘单股仓位、成本止损、组合买入闸门和优先级排序。 |
| `44-Agent协作与评测体系SPEC.md` | 多 Agent 与评测沿用现行 Spec；按交易日执行有证据的持仓反思，教训写入记忆并去重。 |
| `98-数据采集完整性与中断恢复SPEC.md` | 财务采集幂等与任务历史过滤；现行日 K 采集见 103，保留早期事故复盘。 |
| `113-Agent全链路执行证据与可观测SPEC.md` | MySQL v2 执行归档记录实际模型收发、拆分、上下文补充、记忆、研报 RAG 和最终交付。执行详情可沿 Trace 回读，隔离回归和真实供应商三轮联查已通过。 |
| `103-通达信本地文件导入与MySQL备源SPEC.md` | 交易日 17:00 检查本机日线，覆盖不足时自动下载，核验后增量入库。数据中心也可按月及选日补录并查看进度。盘后分钟列出最近五个已收盘交易日的库内缺口，可按日补齐。 |
| `104-QMT手动停用与离线模式SPEC.md` | **QMT 手动停用与离线模式**。持久化 `qmt_shared.enabled`，停用后共享通道请求在发出前短路，心跳、系统体检和财务采集跳过 QMT 调用。`/api/health` 与 `account/health` 返回 `disabled`，设置页和全局提示可区分手动停用与普通断线。 |
| `105-QMT共享内存数据源SPEC.md` | **共享内存成为唯一 QMT 通道**：行情、财务、持仓、账户和真实委托与成交只读查询。持仓净盈亏及清仓记录保留至下一交易日 9:30，展开区复用七周期行情图并原位刷新，已移除手动交割单上传，QMT 原生文件自动对账已实现，流水无人操作采集待真机验收 |
| `106-Agent子任务执行与计划确认SPEC.md` | 复合任务、跨轮指代与依赖续接。同一交付并行取证、合稿与审后覆盖核对，定日日线算式由宿主计算，支持定日日线与市场事件交叉核对、绑定范围的复核补查。概念板块按别名或代码取数，实际名称有歧义时定向续答，Tavily 报道与行情进入同轮分析。行情持续性先交付判断、观察时点与条件，复核核心答复和对象引用。拆分、研判、生成、修订、复核按节点配置、定向修复及预留预算。支持多角色顺序交接与未完成状态、可选 CrewAI 专家、主体隔离、派发预算、幂等重连及 Web 计划确认 |
| `111-QMT离线行情与Agent工具韧性SPEC.md` | 离线行情、共享通道熔断、Agent 分数据类型时效核验、过期处置与同轮重查 |
| `107-交易计划条件与提醒复盘一致性SPEC.md` | 确认、提醒和复盘使用同一计划版本；双报价确认、人工核查、证据不足与旧计划分别展示 |
| `109-交易计划确认持久化与故障恢复SPEC.md` | MySQL 审批与版本原子保存；通过刷新和跨进程恢复、未知结果回查、并发及重复提交验收 |
| `102-模型清单与价格自动获取SPEC.md` | **设置页模型名一键获取 + 价格自动填充（2026-10-22）**：起因是手填 `deepseek-v4.1-flash-free` 后整条对话链 400（该模型在上游 `Model is unavailable.`，控制台却列着）。上游 `/models` 只给 id（实测 37 个）、models.dev 给美元价（约 6MB），故拆成两条通道：列表以上游为准，价格取 registry 再按 `DEFAULT_USD_CNY_RATE=7.2` 换算成 CNY 写入统一价。取不到一律 `ok=false + reason` 并回退手填，绝不编价（沿用 spec 92 立场）；`cache_read` 缺失不填 0。新增 `services/model_catalog.py` + 两个只读端点 + 卡片两个按钮一个下拉；测试 24 + 7 + 6 条，前端 80 文件/792 例全绿，5858 真机验证 37 模型与 `0.3USD→2.16CNY` |
| `101-文档与代码一致性审查修复SPEC.md` | **文档-代码账本修复（2026-10-21）**：修正 7 份 implemented 状态行、7 份该迁未迁（04/07/37/43/45/70/93）、38 并入 45；纠正工具数 43 / 前端 80 文件 784 例 / 定时任务 10；06-01 风控假阳性降级；新增 `tests/test_spec_ledger.py` |
| `100-Agent成本峰谷计价SPEC.md` | **成本按调用时段逐次计价（2026-10-20）**：DeepSeek 高峰/空闲两套价（工作日 09:00-12:00、14:00-18:00 为高峰，周末/法定节假日空闲），输入拆缓存命中/未命中；`TradingCalendar.is_degraded` 标注日历降级；窗口样本逐条计价，累计口径标 `approximate`。实测空闲时段 `¥0.035677`。前端 Token 卡恢复成本、高峰/空闲拆分，表格改 `DataTable` 分页 + 固定高度；设置页「模型与成本」卡片可编辑模型本体与价格（API Key 脱敏，保存重写 settings.yaml 注释） |
| `99-Agent可观测看板二期SPEC.md` | **时间窗口 + 指标扩展 + 追踪抽屉（2026-10-20）**：新增 `metrics_window` 进程内样本（5m/1h/24h/7d/all）、TTFT、趋势、质量代理（失败率/零工具直答率/平均轮次/usage_missing）与 `trace_id` 回放；前端重设计为 KPI + 延迟 + 趋势 + Token + 质量 + 最近对话，统一四级字号与指标 tooltip。后端 124 条指标测试、前端 78 文件/758 例全绿，浏览器实测五个窗口与抽屉可用。窗口数据与单价表问题已由 spec 92 于 2026-10-21 收口（明细落库、峰谷价已配） |
| `93-量化Agent行为评测Harness SPEC.md` | Trace/Span 调用树、成本归因、日志脱敏、相对变化告警和行为评测。33 条旧行为门禁；逐项真实套件以同一 trace 关联功能、端到端性能与模型用量，并支持可比基线和看板回查 |
| `92-Agent延迟分位与Token成本看板SPEC.md` | **指标持久化完成（2026-10-21，partially → implemented）**：新增三张 MySQL 明细表（`agent_llm_call` / `agent_tool_call` / `agent_conversation`）与 `services/agent_call_storage.py`，`metrics_window` 改为按窗口从库聚合——**进程重启不再归零**（实测重启后 `window=all` 仍返回 `count=1` / `total_tokens=38169` / `¥0.002655`）。分位改用原始样本 nearest-rank，桶截断与插值偏差随之消除；成本在 token 到达时按调用时段计价并**冻结在行内**，调价不回写历史。成本基线契约已按用户决策删除（原依赖方 spec 91 整体删除）。全量回归 `23 failed / 3343 passed`，失败集合与改动前完全一致 |
| `01-01-系统架构V2-SPEC.md` | 系统架构 V2：Vue 3 + Flask + MySQL 统一存储 + APScheduler + WebSocket |
| `02-01-MACD顶部削节箱体策略SPEC.md` | MACD 品字形箱体突破/跌破（形态类策略）+ 回测图表 |
| `02-02-分时做T系统策略SPEC.md` | 分时做T：量价 + MACD 红绿柱 + 形态三重验证（demo 级，回测待实现） |
| `02-04-策略系统Backtrader化SPEC.md` | 策略全面 Backtrader 化：策略即 bt.Strategy 类；弃 evaluate / StrategyCtx / AST 沙箱 |
| `02-05-内置策略族SPEC.md` | **7 个指标类内置策略**（双均线 / MACD 金叉 / RSI / 布林带 / 乖离率 / 动量 / 神奇九转）——由原 02-05 ~ 02-11 合并 |
| `02-12-策略撮合Backtrader原生化与参数优化SPEC.md` | 撮合迁入 bt Broker/CommInfo/Sizer/Analyzers；evaluate_signal/选股器退役（~~参数优化~~ 2026-09-24 已删） |
| `02-13-TA-Lib技术指标库接入SPEC.md` | TA-Lib 统一接入：158 指标 + 61 K 线形态（CDL_*），数组级 / bt.talib 双形态 |
| `02-14-K线形态选股雷达SPEC.md` | 形态选股雷达：全市场 CDL 形态扫描 + 聚合统计 + 前端形态雷达页 |
| `02-15-AI信号评审SPEC.md` | AI 信号评审：talib 全因子快照 → LLM 强弱判定 → MySQL 落库 + 回测对照 |
| `02-20-黄金坑战法策略SPEC.md` | 黄金坑战法（B站 BV1Cuuq6PErv）：买卖点已确定（收盘上穿 MA20 买 / 收盘跌破 MA20 卖，止损止盈合一）+ 日线形态过滤（拉升/横盘/放量长上影）+ 分时真假坑判据（`classify_intraday_wash`）；`tests/test_golden_pit.py` 16 用例 |
| `02-21-上下引捉妖法策略SPEC.md` | 上下引捉妖法（B站 BV1KFMQ6CE8B，与黄金坑同 UP 主）：小市值+低价+涨停后缩量调整前提（**流通市值由成交额÷换手率反推**，无需补表）+ 放量长上影回踩（买点一）/ 带量长下影震仓（买点二）+ MA20 生命线持有纪律；`tests/test_shadow_lure.py` 35 用例；全市场选股实测命中 53 只 |
| `02-22-MACD箱体量能位置过滤策略SPEC.md` | `macd-box-v2`：在 02-01 基础上**仅买点**追加「量能趋势≥1.2 + 低位(60日分位≤30)」过滤（全市场实测买点前瞻10日 +1.107%→+4.953%、胜率 49.1%→63.2%）；三条链路（回测/图表标注/选股）同口径；反例记录"加均线趋势过滤反而有害"（均值回归型策略）；`tests/test_macd_box_v2.py` 19 用例 |
| `04-AI智能体系统SPEC.md` | 对话系统总览；现行路由、会话隔离和计划确认见 106。运行工具以注册表及角色 SKILL 为准；实盘下单和撤单不启用 |
| `04-01-Agent系统实现计划SPEC.md` | Agent Phase 1+2 实现记录（工具集 / Skills / 会话 / SSE） |
| `06-02-数据持久化SPEC.md` | MySQL QTrader 库统一存储（SQLite 已退役）；20+ 业务表 |
| `07-个股详情页SPEC.md` | **个股详情页（2026-10-21 迁入）**：K线 / 分时静默刷新与 ML 拐点（含训练池外概率）/ 新闻 / 研报 / 财务 / 新闻全文搜索（FULLTEXT ngram），入口 `StockDetailPage.vue` + `/stock/:code`；遗留增强：研报关键词搜索、AI 对话内跳转 |
| `07-01-分时图MACDFS按钮SPEC.md` | 分时图叠加分钟级 MACD（DIF/DEA/柱状图） |
| `07-02-分时走势分析SPEC.md` | 分时 tab 的 AI 走势解读：复用指标引擎提炼 + LLM 四段叙述（含偏多偏空倾向）+ 盘中/收盘口径区分；REST + AI 工具 `analyze_intraday` 共用同一 service |
| `08-前端Vue重构SPEC.md` | Vue 3、Pinia 和路由，页面入口与响应式布局，全局请求及页面生命周期 |
| `09-02-新闻采集MySQL方案SPEC.md` | 新闻方案：按单股或全市场、发布日期补采文章，按交易日查看和补采关注快讯缺口，盘中采集、盘后续扫与分层精析 |
| `09-03-QMT不可用时的MySQL兜底SPEC.md` | QMT 不可用（或取数为空）时门面层回落 MySQL 真实历史数据：日K→`trade_stock_daily`、代码/名称→已有表；结果标 `source`/`as_of`/`stale`；分钟级与实时/账户明确不兜底（不伪造） |
| `10-AI工具集SPEC.md` | 55 个内置工具的 11 个业务分类、策略查询合并契约及工具架构。动态 MCP 另计，内置数量由注册测试核对。 |
| `11-AI训练营SPEC.md` | 日K/分时回放模拟交易（全仓买卖 + 手续费 + T+1） |
| `12-研报数据采集SPEC.md` | 交易日按东财近 7 天发布清单采集评级及 EPS，按年度采集同花顺净利润；手动采集在数据中心 |
| `13-财务数据采集SPEC.md` | QMT 共享内存财务采集：沪深北 A 股，每次 50 只，事务写入与同日断点，交易日周一 07:00；手动在数据中心，区分整轮跳过、写入及报告期变化 |
| `14-财经日历数据采集SPEC.md` | 百度财经日历区间分页及公布值，交易日 09:00；数据中心采集 + 行情页查询 + AI 工具 |
| `15-宏观数据采集SPEC.md` | 央行社融及 AkShare 宏观指标；交易日 18:30，手动采集和指标明细迁入数据中心 |
| `16-关键催化剂采集SPEC.md` | 直接采发布机构未来 180 天可核实排期；保留原文，交易日周一 09:10，手动入口在数据中心 |
| `17-定时任务中心SPEC.md` | 统一任务注册表与历史。数据中心管理采集及通达信只读检测任务，支持后台进度与手动停止；晨报和复盘由后台调度，已退役的 QMT 日 K 任务保留历史。 |
| `18-全市场日K采集SPEC.md` | 历史采集迁移及 `kline_quality.py` 日级闸门；现行全市场入库见 103，旧任务历史见 98。 |
| `19-DB连接池优化SPEC.md` | SQLAlchemy QueuePool + pool_pre_ping 池化 client 侧 MySQL 读写 |
| `20-定时任务调度统一SPEC.md` | APScheduler 集中管理采集、复盘和交易计划监控。交易日 17:00 检查通达信日线，缺数自动下载并入库。 |
| `21-行情实时WebSocket推送SPEC.md` | `/ws/market` 订阅 / 推送 / 心跳，替代前端 30s 轮询 |
| `23-分时图缓存SPEC.md` | MySQL `intraday_cache` 三层缓存（批量 ~3000ms → ~0ms）；占位数据拦截 + 后台补下载 |
| `24-行情快照缓存SPEC.md` | MySQL `market_snapshot_cache` 三层缓存（~25s → ~0.05s） |
| `25-日志系统SPEC.md` | 统一日志：滚动落盘 + `[API]` 访问日志 + errorhandler 异常兜底 + 链路埋点 + 前端日志页 |
| `26-市场环境判定与策略ADX门控SPEC.md` | 全市场 ADX 分布判定 + ABaseStrategy `adx_env` 门控 + `/market/env` |
| `27-性能优化SPEC.md` | 浏览器与 QMT 缓存、数据库连接池、WebSocket 和按业务路径实测的性能优化 |
| `28-交易计划持续生效整改SPEC.md` | 每股最近一份计划，确认后第 5 个交易日收盘到期；持仓偏离自动作废；AI 查询无生效计划时返回正常空结果 |
| `29-交易计划实时监控SPEC.md` | 盘中触发提醒、当日补弹与已读确认，按账户切换边界隔离提醒。订阅表只含仍持仓的 |
| `30-分时资金特征分析SPEC.md` | 分钟量价大单估算 → 疑似主力特征 → 注入交易计划 prompt |
| `34-对话历史批量管理SPEC.md` | 按最近活动时间列出本人会话，批量管理、部分完成与身份核验 |
| `35-AI工具集ActionManager迁移SPEC.md` | AI 工具迁移到 ActionManager（`@action` 注册 + 统一 get_info/call）*（编号与 `35-流式Markdown输出SPEC.md` 重号）* |
| `35-流式Markdown输出SPEC.md` | markstream-vue 增量状态机解析（替代 marked 全量重渲染），零闪烁 |
| `36-底部操作状态栏SPEC.md` | `stores/operation.ts` + `StatusBar.vue`，后台操作进度 / 结果 / 历史集中展示 |
| `37-AI工具集精简合并SPEC.md` | **工具集五组合并（2026-10-21 迁入）**：`get_portfolio` / `get_sector` / `get_market_status` / `get_market_overview` / `scan_market_patterns` 落地，旧工具无残留注册；文件工具移出默认集一项未落实 |
| `41-AI工具集描述优化SPEC.md` | Action description 优化（提升模型选工具准确率） |
| `42-AI对话思考过程流式输出SPEC.md` | 结论优先、内联执行记录与工具详情、可选图表、历史及重放 |
| `43-Agent记忆系统与RAG-SPEC.md` | 明确需要个人规则或偏好的分析和专业任务使用补全后的问题按项检索。保留纯向量检索、矩阵缓存、保存即向量化、归档判官、`search_memory`、`save_memory` 和记忆管理页。 |
| `45-全量审查修复SPEC.md` | **六轮审查修复（2026-10-21 迁入）**：7 P0 + 结构性 + 文档批次全部完成；并入 38-SPEC 的 4 条遗留（静默异常分类、`constants.py`、超大文件拆分、覆盖率复核）；剩余为人工凭据轮换 |
| `46-数据补充告警SPEC.md` | 重启自检漏采数据 → 启动窗口 + `[ALERT]` + 前端全局弹窗；**只告知、不自动补采、不自动推飞书** |
| `47-数据完整性看板SPEC.md` | 数据中心总览展示采集状态、库存和整轮成功时间。日 K 月历提供按日或按月补录、写入进度和逐日结果。晨报和复盘支持按交易日查看及补全近 30 天的缺口 |
| `48-Agent技能规范与渐进式加载SPEC.md` | SKILL.md frontmatter + 目录常驻 / 命中注入（提示体积降至 42%~64%） |
| `49-回测复权口径统一SPEC.md` | K 线口径单一真源 `DIVIDEND_TYPE="front"`（回测/信号/WS/落库一致） |
| `50-分级告警路由SPEC.md` | 本机四级告警和指纹去重。显式注册的外部通道失败才会进入待重推队列 |
| `52-Brinson单期归因SPEC.md` | BHB 单期三因子（配置/选股/交互）；基准 = 全市场等权 |
| `53-系统健康检查SPEC.md` | 10 项组件体检 + overall 最差；启动只写日志，手动体检才推送告警；探测点纯观察 |
| `54-盘前晨报SPEC.md` | 市场概览 + 行业强度 + 行业中性化多因子关注池；第 8 个任务（08:45）+ 侧边栏 `/brief` |
| `55-盘后复盘SPEC.md` | 盘后复盘入库（计划四态 verdict + 建议）；第 9 个任务（15:50）+ 侧边栏 `/review` |
| `56-新闻事件抽取与个股情绪聚合SPEC.md` | 规则化事件抽取（23 类）+ 个股情绪聚合（basis 三态）+ 情绪榜单 |
| `57-审批门TTL与eligible预校验SPEC.md` | 确认门 TTL、`expired` 与 `GET /flow/eligibility`；持久化和回查见 109。 |
| `59-对话上下文预算SPEC.md` | 工具结果上限 / 轮次预算可配（env 可调 + 护栏）+ 用量可观测 |
| `61-盘后复盘三层重构SPEC.md` | **市场 → 板块 → 个股**三层复盘（Phase 1 `market_review.py` + Phase 2 `stock_review.py`） |
| `62-AI工具集扩展SPEC.md` | 近期能力工具化：4 个纯读聚合工具（`get_morning_brief` / `get_news_sentiment` / `get_data_health` / `get_system_health`） |
| `64-分钟级实时模拟盘SPEC.md` | 分钟级实时模拟盘：挂"股票×策略"清单、盘中 60s/日线 15:10 自动跑策略、买一/卖一撮合、T+1、无现金池（固定约 1 万元/笔）；组合挂载 + 自动分层 + **历史重演**（`start_date` 起始日、T→T+1 反前视、409 并发互斥、`replay_intraday_days=60` 封顶） |
| `65-统一撮合口径SPEC.md` | 单一真源撮合契约（`matching.py`）：费用/涨跌停/停牌/T+1/数量/取价策略，回测与模拟盘共用（对标 Lean 同源引擎思想） |
| `66-策略库扩充SPEC.md` | 经典指标 + 日内突破 10 策略：日K 5（唐奇安通道/肯特纳通道/KDJ/CCI/威廉%R）+ 分时 5（开盘区间突破/DualThrust/VWAP突破/VWAP回归/日内动量）；策略库 12 → 22 |
| `67-模拟盘AI策略匹配SPEC.md` | 模拟盘 AI 判别股票适合哪些策略：`strategy_matcher.recommend_strategies`（复用 `build_snapshot` 特征 + `signal_reviewer` 的 LLM 范式）+ `POST /api/local/sim/recommend` + SimPage「AI 策略推荐」卡片（AI 定性 + 仅展示） |
| `68-策略条件清单实时展示SPEC.md` | 模拟盘通过 `GET /api/local/sim/conditions` 查看 27 个内置策略的实时条件，涵盖 MACD 底背离、顶背离和信号间隔。 |
| `69-自选股MySQL存储迁移SPEC.md` | 自选股从 localStorage 迁 MySQL `trade_watchlist`：4 端点（查/增/删/批量导入，始终返回全量 codes）+ 前端模块级单例 composable + 旧 localStorage 首次加载自动合并迁移（修复"换端口访问自选股消失"） |
| `70-abu与vnpy能力引入总纲SPEC.md` | **能力引入总纲（2026-10-21 迁入）**：四批路线与纪律条款；子 spec 71~80 全部落地；迭代四方向清单（多因子 ML、组合式策略、AI 策略生成、拆单、图像特征等）保留为 backlog |
| `75-仓位管理策略族SPEC.md` | kelly/pt 两模式并入 `resolve_qty` + AShareSizer + 引擎 `sizing_mode` 接线（atr_position 按盘点跳过——既有 atr 模式覆盖；pt 公式勘误：低位重仓）+ 14 用例；**前端 sizing 面板待做** |
| `71-通用止盈止损族SPEC.md` | abu 卖出因子族收编为 ABaseStrategy 通用出场参数（ATR止损/暴跌止损/利润回撤止盈/N日到期/N日跌破，默认全关行为不变，与 exit_levels 串联同 bar 单执行）+ 回测面板「通用出场」独立分组 |
| `72-多周期K线合成SPEC.md` | vnpy BarGenerator 契约的 A 股合成模块：批量向量化 + 流式状态机双路径合一、防脏数据契约、午休/跨日/60分钟四根适配、flush 推尾、两路径对照等值（`bar_generator.py`，22 用例） |
| `73-交易特征工程与回测订单落库SPEC.md` | abu 五族年度特征进 `feature_extractor`（annual 组：deg/price_rank/wave/jump；atr_std 按盘点沿用 atr_pct）+ 回测订单附特征落 MySQL `trade_backtest_run/order`（74 的训练集前置）+ `/backtest` 返回 `run_id` |
| `80-撮合与订单口径收敛SPEC.md` | 逐项冲突评估后收敛：`round_to_tick` Decimal 价格合法化 + `order_key` 复合订单键 + 宽严双口径代码规范化边界锁定；今昨仓（保留 can_use_qty 模型）/活跃态（暂缓待订单状态机）/合约规则表（保留 limit_pct）三条评估结论 |
| `76-滑点模型层与涨停概率撮合SPEC.md` | 涨停概率成交（可选第二档）：`AShareBroker` 增 limit_up/down_chance + random_seed（默认 None=硬拦截行为不变、settings `trade.limit_*_deal_chance` 兜底、seed 可复现）；mean_band 按盘点跳过（既有 slip_perc 已覆盖） |
| `74-AI信号评审升级-Ump边裁与证据链SPEC.md` | Ump 边裁：`ump_edge.py` 相似订单检索投票（**标准化欧氏距离口径勘误**——皮尔逊低维退化±1）+ `similarity_utils.py` 74/78 共享 + 证据注入 LLM 评审 prompt + `get_similar_trades` 工具（38 个）+ `edge_evidence_json` 落库；主裁待订单库积累另立 |
| `78-相似K线检索SPEC.md` | 全市场相似K线段检索：`similar_search.py`（复用 pattern_scanner `_load_all_arrays` 快通道；z-score+皮尔逊形状相关、重叠段剔除、前向 5/10/20 日收益分布）+ 当日缓存表 `trade_similar_cache` + AI 工具 `get_similar_history`（39 个）；前端相似走势卡可选待做 |
| `79-策略移植批次一SPEC.md` | abu 四策略移植入库（`adaptive-ma-cross` 自适应双均线 / `weekday-effect` 周几效应 / `trend-dip` 长趋势短回调 / `golden-split` 黄金分割回踩）+ `poly_fit_deg` 单一真源收敛（73 委托）+ `poly_env` 个股角度门控（大盘版待基准 feed 通道）+ 基准对齐撤销（单标的回测无场景）；策略库 22→26 |
| `77-条件触发单与本地停止单SPEC.md` | 模拟盘条件单：`sim_condition_orders.py`（止损/止盈/突破/跌破四类，触及即触发，被拦截保持 pending）+ 复用 29-SPEC 文本解析（`from_text`）+ 引擎 run_cycle 接线 + 三端点 + 前端 `ConditionOrders.vue` 挂载行子表；11+5 用例（sim 回归 121 全绿） |
| `81-日K缓存自动补齐与就绪探测SPEC.md` | 原 QMT 日 K 缓存补齐与探测方案。`kline_probe` 和 `kline` 任务已退役，当前全市场日 K 调度见 Spec 103。 |
| `88-MCP联网搜索接入SPEC.md` | **落地 35-SPEC §3.7 的 MCP 工具注册**。默认关闭，开启后各服务独立在后台发现工具，启动无需等待连接。设置页可查看状态并单独重试，恢复的白名单工具对后续角色请求生效。`web_search` 三级链路与 `[search-fallback]` 事件见 §2.6。历史真机 Tavily 发现、调用和浏览器工具卡片证据见 `docs/metrics/phase1_mcp_live_20261017.txt`、`docs/2026-10-17-MCP联网搜索真机验证记录.md`。 |
| `89-研报知识库RAG与向量检索SPEC.md` | **Phase 3/4/5 全部落地并真机验证（2026-10-17）**：语义 Chunk（800 字/15% 重叠）→ Embedding（百炼 `qwen3.7-text-embedding-flash`，1024 维）→ 向量库（MySQL 先行、Milvus 后接）→ BM25+向量 RRF 混合 → 百炼 `qwen3.7-text-rerank` → 引用溯源，**全链路可用**（页面 `/knowledge` + AI 工具 `search_research_kb`）。**实测**：语料 **8,973 篇 / 20,093 chunk（100% 带向量，82.3 MB）**；300 条 QA 消融 `Recall@5`：BM25 **0.6111** / 向量 **0.7444** / 混合仅RRF **0.7667** / **混合+重排 0.8481**（`data_version=ae49c77ae146`）；拒答阈值扫描候选 `t_low=0.91`（**一维口径**，准确率 0.9667 / 误拒率 0.0074）；RAG 后端测试 **202 条**；检索延迟待优化（7.5~10.3s，其中向量段 2.9s 已定位为可修）。**⚠️ 数字口径**：gold 为合成，经 **LLM 复核（非人工逐条确认）** —— `reviewed=true` / `review_source=llm_judge` / `human_reviewed=false`（用户 2026-10-17 明确授权），**对外引用必须带此限定**。② 「类型检查 + 测试全绿」**故意不勾**（既有 12 条基线失败 / vue-tsc 2 条 / mypy 427 条均为既有问题，新增文件 0 条）。**后续**：拒答完整版**已由 90-SPEC 补齐**（阈值二维扫描定稿 `t_low=0.96` / `t_floor=0.95`，拒答准确率 1.0000 / 误拒率 0.0296；「重排降级 → 永远拒答」护栏已落地）。**（2026-10-17 晚）门禁已按 LLM 复核解除**：`demo/_llm_gold_review.py`（跨模型双判官 + 反方质证 + 第三方仲裁 + **证据回库逐字核验**，累计 652 次调用）复核 300 条 → **全部维持原 gold（`n_changed=0`）**，故 `cases.json` 逐字节未变、`data_version` 仍是 `ae49c77ae146`、**三行消融无需重跑**；遗留 4 条证据改写引用（判定正确）+ 若干条判官未出 JSON（按原样保留并登记），报告 `docs/2026-10-17-RAG-gold-LLM复核报告.md`。人工工作台路径保留（`demo/_build_gold_review.py` + `--write`）以备升级为「人工确认」 |
| `90-检索拒答与低置信度边界SPEC.md` | **拒答落成可测契约（2026-10-18 定稿）**：四步决策链（空/低分 → 放宽重检 → 仍低则**拒答而非硬编**）+ `verdict=abstain` 作为一等状态在工具/API/前端三处如实透传 + **阈值由 300 条 QA 评测集二维扫描反推**。**阈值定稿** `t_low=0.96` / `t_floor=0.95`（765 格点二维扫描最优）：拒答准确率 **1.0000**（30/30）、误拒率 **0.0296**（8/270），两项达标；`t_floor` 是该决策链的 **binding 约束**（放宽门槛低于 0.95 时，放宽会把应拒答样本捞回来，拒答准确率跌到 0.53~0.93）。**降级护栏**：重排降级为 NoOp 时跳过分数门禁、只保留「空召回即拒答」—— 消除「一次重排额度耗尽 = 一次全面拒答线上故障」（2026-10-17 真实发生过）。**前端**：`KnowledgePage.vue` 拒答态卡片（「未找到依据」，与错误态文案/样式类可区分，空数据不崩）。**断言**：`tests/eval/assertions.py::abstain_matches`（spec 93 的拒答断言维度，host 侧确定性；拒答了却编具体数字会被抓住；用例文件 `agent_cases.json` 属 spec 93 交付物）。**测试**：`test_rag_abstention.py` + 工具层 + API + 前端用例全绿（74 pytest + 19 vitest）。**待优化（本次未改定稿）**：放宽重检的 `lower_threshold` 在本评测集上是净负收益（误拒率 0.0074 → 0.0296，换来少漏拒 1 条），任何改动须重跑全套扫描。报告 `docs/2026-10-17-RAG拒答实测报告.md`；原始数据 `tests/eval/reports/abstain_sweep.json` + `abstain_relax_probe.json` |
| `97-Supervisor多Agent重构SPEC.md` | **现行普通对话路由及交易计划确认见 106-SPEC。** **Phase 4/5 全部完成（2026-10-19），对话执行统一到 supervisor**：主 agent 按确定性关键词路由派发 4 个角色子 agent（各自独立 prompt / 工具集 / 模型，工具按 SKILL `tools:` 隔离），经 TriggerFlow 并行编排后汇总为一段回复。本轮先补齐了原先缺失的对话能力（**否则直接切默认是功能倒退**）：工具返回内容透传 + **交易计划确认卡 `plan_preview`**、多轮历史、工具调用持久化、运行时上下文注入、**真流式汇总**、`done` 事件带 `stats`；交易计划经对话工具路径落地（前端零改动），盘后复盘叙述改走完整编排。**旧轨道退役**：删除 `action_runtime` / `manual` 两条轨道（`chat_api.py` 1978 → 940 行），`CHAT_EXECUTION_TRACK` 开关废弃；`get_agent()` 等因被 supervisor 及多模块共用而保留。**遗留治理**：检索止损 prompt + 工具调用硬上限（10 次）、异常自动降级为主 agent 直答、复盘成本先测量后决策。**取代 44-SPEC §2.1**；Jev 仍为 §2.3 条件触发候选（不引入，不新增依赖）。**2026-10-20 增补**：路由改为「关键词快路径（单角色高置信度不调模型）+ 模糊时一次 LLM 复核」，可发 `clarify` 澄清卡（候选方向 + 自由输入）；执行层新增工具额度按工具名去重、同一工具失败 3 次熔断后强制基于已采集数据收尾作答、材料不充分再分配 1 次、汇总阶段禁用工具 |

### archived（已归档）· 28 份

| 文档 | 一句话 |
|------|--------|
| `deferred (推迟)/63-持仓分时做T战术层SPEC.md` | 做 T 研究归档并退出自动提醒，个股详情使用 07 的分时 ML 拐点。 |
| `deprecated (废弃)/23-交易计划Workflow重构SPEC.md` | 旧交易计划工作流方案。现行确认、条件提醒和恢复按 106、107、109。 |
| `deprecated (废弃)/40-飞书IM接入SPEC.md` | 2026-12-04 弃用。Web 聊天、本机告警和晨报归档继续运行。 |
| `deprecated (废弃)/39-AI-Agent生产级优化SPEC.md` | 早期 Agent 生产化方案。请求保护和观测见 106、113，评测和本地发布见 108、110。 |
| `deprecated (废弃)/01-系统总体架构SPEC.md` | 旧 Vue 2 + layout.html + SQLite 架构，被 `01-01-系统架构V2-SPEC.md` 替代 |
| `deprecated (废弃)/02-03-回测引擎Backtrader重构SPEC.md` | 桥接器方案（回测复用 evaluate），被 `02-04` 全面替代 |
| `deprecated (废弃)/02-16-智能选股工作台SPEC.md` | 选股工作台（候选池/挂载/AI 综合分析），2026-09-21 裁剪删除 |
| `deprecated (废弃)/02-17-经典海龟交易策略SPEC.md` | 经典海龟，2026-09-21 裁剪删除 |
| `deprecated (废弃)/02-18-海龟策略增强模块SPEC.md` | 多周期 / ML 海龟，2026-09-21 裁剪删除 |
| `deprecated (废弃)/02-19-海龟策略前端展示SPEC.md` | 海龟前端叠加，2026-09-21 裁剪删除 |
| `deprecated (废弃)/03-01-模拟盘执行引擎SPEC.md` | 模拟盘执行引擎（SimBroker/SimEngine/SimScheduler），2026-09-21 裁剪删除 |
| `deprecated (废弃)/03-交易执行引擎SPEC.md` | 架构已重构，被 17 / 22 / 23 等 spec 拆分替代 |
| `deprecated (废弃)/05-行情数据与交易计划SPEC.md` | 已拆分到 14 / 15 / 16 / 22 / 28 / 05-01 等独立 spec |
| `deprecated (废弃)/06-风控与数据持久化SPEC.md` | 拆分为 `06-01-风控系统SPEC.md` + `06-02-数据持久化SPEC.md` |
| `deprecated (废弃)/09-个股新闻模块SPEC.md` | 旧版 SQLite 新闻方案，被 `09-02-新闻采集MySQL方案SPEC.md` 替代 |
| `deprecated (废弃)/09-QMT HTTP API数据源接入SPEC.md` | QMT HTTP 桥接数据源，2026-11-02 归档：HTTP 通道已删除，由 `105-QMT共享内存数据源SPEC.md` 全量替换 |
| `deprecated (废弃)/22-持仓操作计划SPEC.md` | 旧 **Markdown 文件式**交易计划方案（写文件 / 文件锁 / 路径穿越），被 `28-交易计划持续生效整改SPEC.md` 的 MySQL `trade_plan` 方案取代；2026-09-24 归档 |
| `deprecated (废弃)/10-01-AI工具集Agently原生Action迁移SPEC.md` | Agently ActionRuntime 迁移，2026-09-02 废弃（4.1.4.7 存在根本缺陷）；2026-09-24 从 planned 归位 |
| `deprecated (废弃)/19-市场环境判定与策略ADX门控SPEC.md` | 编号冲突修复，重新编号为 `26-市场环境判定与策略ADX门控SPEC.md` |
| `deprecated (废弃)/19-性能优化SPEC.md` | 编号冲突修复，重新编号为 `27-性能优化SPEC.md` |
| `deprecated (废弃)/31-缠论量化策略集成SPEC.md` | 缠论（chan.py + 三买/一买），2026-09-21 裁剪删除 |
| `deprecated (废弃)/32-ML分时策略SPEC.md` | ML 分时策略（LightGBM 板块模型），2026-09-21 裁剪删除 |
| `deprecated (废弃)/33-ML分时策略AI训练营结合SPEC.md` | 训练营 × ML 分时参考，2026-09-21 裁剪删除 |
| `deprecated (废弃)/38-代码质量修复与架构优化SPEC.md` | 2026-08-26 的代码质量清单，2026-10-21 并入 `45-全量审查修复SPEC.md` 后归档：两份「全量审查 → 修复清单」并行已产生状态漂移；仍未完成的 4 条在 45 中跟踪 |
| `deprecated (废弃)/miniQMT数据源接入测试SPEC.md` | miniQMT 直连已下线（券商停供），唯一数据源 qmt_http |
| `deprecated (废弃)/95-QMT不可用熔断与失败快速化SPEC.md` | QMT HTTP 熔断与快速失败，2026-11-02 归档：熔断器随 HTTP 通道删除，共享通道健康判定见 105-SPEC |
| `deprecated (废弃)/94-Docker Compose容器化部署SPEC.md` | Docker Compose 编排（Flask + MySQL(ngram) + Milvus standalone），2026-10-18 废弃：用户明确「该项目是自用，不需要部署」—— 容器化的收益（一条命令起全栈 / 环境可复现 / 可交付）对单人本地场景不成立，代价（镜像体积、Docker Desktop 常驻、与本地 `<MySQL安装目录>` 双份数据）却是实打实的。**未实现任何一行代码**（仓库至今无 `Dockerfile` / `docker-compose.yml` / `.dockerignore`）；若要恢复，原文的前置依赖核对与实测数据仍有效 |
| `deferred (推迟)/96-通达信第二数据源接入SPEC.md` | 通达信第二数据源（QMT 之外的日K/财务备份源），2026-10-18 推迟。**已打通**：日K可走文件通道自动下载（`get_report_file` 取 `.day`，无需手动盘后下载，沪/深/创业板/科创板/北交所四市场实测齐全）、前复权走在线 xdxr、季度财务走 gpcw 包；代码与测试曾完整落地全绿。**推迟原因**：拿不到实时行情与分钟线（项目硬需求）、登录券商账号不解锁数据。工作区已回退，公开版本不包含历史附件 `96-附件/`（含恢复用 `CHANGES.patch`、能力盘点与 6 条踩坑 README） |

---

## 实现锚点参考（非 spec 文档）

> 以下为项目关键实现文件锚点，**不是 spec 契约**，供定位代码时参考。

| 文件 | 说明 |
|------|------|
| `qmt_collect/qmt_shared_loader.py` | 共享内存加载器（**活跃**，在 QMT 策略编辑器挂载运行） |
| `qmt_collect/qmt_shared_service.py` | QMT 内数据服务（由 loader 注入执行；行情/财务/账户只读查询）；`qmt_collect/archived/` 为退役采集脚本 |
| `client/services/news_storage.py` | MySQL 新闻存储读写封装（`trade_stock_news`，按 `source_url` 去重） |
| `client/services/news_collector.py`、`client/services/collection_schedule.py` | 新闻采集；当前调度时段以统一调度定义为准 |
| `client/services/news_analyzer.py` | 分层精析：关键词打标全量 + LLM 只精析持仓/重要新闻 |
| `client/services/financial_storage.py` | MySQL 财务存储读写封装（`trade_stock_financial`，幂等入库） |
| `client/services/qmt_shared_source.py` | QMT 只读通道；真实下单和撤单不启用 |
| `client/services/market_service.py` | 行情 / 板块聚合 / 涨跌停 / 情绪 |
| `client/ui/src/components/chart/IntradayChart.vue` | 分时图（游标 / 价格浮层） |

## 核心模块索引

| 领域 | 核心模块 | API 端点 |
|------|---------|----------|
| 系统架构 | `app/server.py`、`app/logging_setup.py`、`app/access_log.py`、`services/task_scheduler.py` | `/api/health`、`/metrics`、`/`、`/<path>`（SPA fallback）、`/ws/market` |
| 策略系统 | `services/strategy_loader.py`、`services/signal_runner.py`、`services/backtrader_engine.py`、`services/backtrader/{broker,commission,sizer}.py`、`domain/strategies/` | `/api/local/strategy/*`（list/detail/backtest/counts/meta） |
| 交易执行（已退役） | `tools/trade_tools.py`（仅告警）、`app/account_api.py`（查询） | 下单/撤单不执行；持仓页与 AI 只展示人工处理告警 |
| AI Agent | `app/chat_api.py`、`app/supervisor.py`、`services/chat_subtasks.py`、`tools/action_manager.py`、`prompts/skills/`、`feishu/` | `/api/agent/chat-stream`、`/api/agent/sessions` |
| 交易计划 | `app/plan_flow_api.py`、`workflow/trade_plan_flow.py`、`services/{trade_plan,plan_monitor,plan_review}.py` | 预览及确认、有效计划查询、监控和复盘 |
| 可观测性 | `infra/{tracing,metrics,agent_observability}.py`、`app/metrics_api.py`、`services/eval_report.py` | `/metrics`、`/api/local/metrics/*`、`/api/local/logs` |
| 行情数据 | `services/qmt_shared_source.py`、`services/qmt_shared_client.py`、`services/market_aggregate.py`、`services/market_service.py`、`services/market_env.py`、缓存层 `services/{market_cache,intraday_cache,scan_cache}.py` | `/api/local/market/*` |
| 行情深度挖掘 | services/market_aggregate.py、services/market_monitor.py、行情页 | 见 [05-01](<implemented (已实现)/05-01-行情深度挖掘实现计划SPEC.md>) |
| 个股详情 | `app/market_api.py`、`ui/src/pages/StockDetailPage.vue`、`services/{news,report,financial}_storage.py` | `/api/local/market/{quote,kline,intraday,news,report/consensus,financial}` |
| 数据存储 | `services/local_db.py`、`services/db_pool.py`（SQLAlchemy QueuePool）、`Mysql/QTrader.sql` | MySQL `QTrader` 库 |
| 风控与撮合 | services/backtrader、services/portfolio_rules.py、services/sim_engine.py | 见 [06-01](<implemented (已实现)/06-01-风控系统SPEC.md>) |

## 参考文档

- 股票工具改造的原始资料和选型记录已收在 `docs/`。[原 120 · 蚂小财原图整理](<../docs/蚂小财原图整理.md>) · [原 122 · 股票能力、工具及测评对照](<../docs/QTrader与蚂小财工具及Skill对照.md>)
- [SPEC模板.md](SPEC模板.md) — 新 spec 的写法模板
- [六轮全量审查报告](../docs/2026-09-23-全量审查报告.md) — 对应 [45 修复契约](<implemented (已实现)/45-全量审查修复SPEC.md>)

---

## 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-09-24 | **索引整合**：删除顶部 64 条倒序 `Updated:` 记录（50KB，占原文 55%）与目录树（与清单重复）；清单改为严格按目录分节并按编号排序；补录漏列的两份（`42-AI对话思考过程流式输出`、`37-AI工具集精简合并`）；修正 `planned` 表中混放的 implemented 条目；工具数统一为 34；另：`10-01-AI工具集Agently原生Action迁移` 从 planned 归位到 deprecated | — |
| 2026-09-24 | **策略 spec 合并**：原 02-05 ~ 02-11 七份同构 spec 合并为 `02-05-内置策略族SPEC.md`（详见该文件变更记录） | — |
| 2026-09-24 | macd-box 调优 / 分时占位修复等当日改动，历史见各 spec 的「变更记录」与 `git log` | — |
| 2026-10-07 | **模拟盘历史重演**：`64-SPEC` 补 §2.10 挂载起始日/编辑 + §2.11 历史重演（T→T+1 反前视、409 互斥、60 日封顶）；**自选股迁 MySQL**：新增 `69-SPEC`；`23-SPEC` 补节假日/盘后批量分时最近交易日回源修复 | — |
| 2026-10-16 | **新增「简历能力补齐」系列 spec 88~94**（88 MCP 联网搜索 / 89 研报知识库 RAG / 90 检索拒答 / 91 多模型路由 / 92 延迟分位与成本看板 / 93 评测 harness / 94 Docker Compose），施工依据 `docs/2026-10-16-简历能力补齐SPEC修改方案.md`（12 阶段、含事实核对表与 Gate 决策门）。同期**索引更正**：`planned` 计数 14→22、`implemented` 标题 64→78；把已迁 implemented 的 **75/78** 移出 planned 表（75 补入 implemented 表）；`70-SPEC` §2.2 补编号顺延说明（81 已被占用，后续从 95 起） | 简历能力补齐 |
| 2026-10-16 | **`92-SPEC` 落地（状态 planned → partially）**：Phase 2 延迟分位与 Token 成本看板的后端（`infra/quantile.py` / `services/llm_cost.py` / `app/metrics_api.py`）与前端（`MetricsPage.vue` + 路由 + 侧边栏）已完成，60 pytest + 14 vitest 用例全绿，全量回归零回归（13→12 failed / 2378→2438 passed）；**剩余一项**：成本基线采集（阻塞于人工填 `model.pricing`）；实测记录见 `docs/2026-10-16-指标看板Phase2实测记录.md` | 方案 Phase 2 |
| 2026-10-17 | **新增 `95-SPEC`**（QMT 不可用熔断与失败快速化）：用户实测「未启动 QMT 暴露很多问题」→ 系统化调试得出**根因不是连不上、而是连不上之后没有熔断**（单次失败 6.73s、31 个方法未熔断、overview 35s、sim_conditions 54s、失败放大到 102 次/分、`/api/health` 仍报 ok）；审查报告 `docs/2026-10-17-QMT不可用行为审查报告.md`（6 个问题 + 全部实测数据 + 1 处自我更正）。`planned` 计数 22→23 | QMT 不可用行为审查 |
| 2026-10-17 | **`88-SPEC` 落地（planned → implemented）**：MCP 联网搜索接入（`services/mcp_client.py` + `tools/mcp_tools.py` + `action_manager` 纯增 2 方法 + `search_tool` 三级降级链），148 条新 pytest，回归 `13 failed / 2613 passed`（＝基线 13，零回归）。Tavily 真机 `POST https://mcp.tavily.com/mcp/` 200/202、动态发现 5 工具、真实 `call_tool` 成功、三级降级链与 `[search-fallback]` 事件实测可见；证据 `docs/metrics/phase1_mcp_live_20261017.txt`。**勘误**：§2.4 按 `mcp` 1.x 写的三个 HTTP 传输细节与 snake_case 字段名均已按实测更正（详见该 spec §5）。`planned` 计数 23→22、`implemented` 标题 78→79 | 简历能力补齐 · 方案 Phase 1 |
| 2026-10-17 | **`88-SPEC` 补做 L4（浏览器）验证并修 3 个真 bug**：用 `playwright-cli` 驱动真实浏览器跑「发消息 → 模型调用 MCP 工具 → 卡片显示」，抓到 **L1~L3 全绿、只有真机对话才暴露**的 3 个缺陷 —— ① spec §2.3 的「`type` 缺失补 `"string"`」砸坏 `anyOf` 复合 schema（Tavily 校验拒绝整次调用）② 合成签名未标「可省」→ 模型给 enum 参数传 `""` 被拒 ③ Agently 路径不下发 `label` → 卡片显示英文原名。均已修 + 补回归测试（测试 148→170 条），回归 `13 failed / 2635 passed`（仍＝基线 13）。**派生产出：方案 §0.4 硬规则 12 的「L4 尚无能力」更正为「能力已建立」**。证据 `docs/2026-10-17-MCP联网搜索真机验证记录.md` §3 | L4 验证 |
| 2026-10-17 | **数字更正**：`95-SPEC` 行原写「回归 `13 failed / 2460 passed`」，与本次实测不符 —— Phase 1 落地后为 `2613 passed`、减去新增 148 条 = **2465 passed**，故更正为 `13 failed / 2465 passed`（失败项与基线逐条同名不变） | 数字对账 |
| 2026-10-17 | **`89-SPEC` 状态 planned → partially**（**不移入 implemented**，按本 README 规则「只部分落地 → 留在 planned 并记录剩余验收标准」）：Phase 3/4/5 全部落地并真机验证 —— 语料 **8,973 篇 / 20,093 chunk（100% 带向量，82.3 MB）**、全链路可用（`/knowledge` 页 + AI 工具 `search_research_kb`）、300 条 QA 消融 `Recall@5` **BM25 0.6111 / 向量 0.7444 / 混合仅RRF 0.7667 / 混合+重排 0.8481**、拒答阈值扫描候选 `t_low=0.91`（准确率 0.9667 / 误拒率 0.0074）、RAG 后端测试 **202 条**。**剩余 2 项验收**：① 300 条 QA 的 **gold 需人工逐条确认**（`reviewed=false`，按 spec §2.8 绝对数字不得回填简历）② 「类型检查+测试全绿」故意不勾（既有问题：12 条基线失败 / vue-tsc 2 / mypy 427；新增文件 0）。`planned`/`implemented` 计数不变（22/79） | 简历能力补齐 · 方案 Phase 3/4/5 |
| 2026-10-17 | **`43-SPEC` 行补注**：原文「向量检索待做（改由 89-SPEC 提供基建）」→ 补注该基建已于同日落地可用，43 可直接复用 | 索引联动 |
| 2026-10-17 | **`89-SPEC` 状态 partially → implemented（`planned` 22 → 21、`implemented` 79 → 80）**：§2.8 的 gold 门禁按 **LLM 复核**解除。用户明确授权「我不想人工判断，请你使用大模型把我进行判断」，故新增 `demo/_llm_gold_review.py`：**跨模型双判官**（`longcat-2.5-preview-free` 正查 + `beam-free` 反方质证）+ 分歧第三方框架仲裁 + **证据片段回 `kb_chunk` 取全文逐字核验** + `best_chunk_id` 候选白名单，累计 **652 次调用**，结论 **300 条全部维持原 gold（`n_changed=0`）**。**因零改动，`cases.json` 逐字节未变、`data_version` 仍是 `ae49c77ae146`、三行消融与拒答阈值无需重跑**；遗留 4 条判官**改写引用**（判定正确）+ 若干条判官未出有效 JSON（按原样保留并逐条登记 `n_unjudged_kept`）。落盘 `reviewed=true` / `review_source=llm_judge` / `human_reviewed=false` / `gold_source=llm_reviewed`，**引用数字必须写明「LLM 复核、未经人工逐条确认」**。判官选型踩坑与三处真机缺陷（方向不符的判定、仲裁绕过归一化、应拒答题被误计为核验失败）全部留痕在 spec §7 与 `demo/_llm_gold_review.py` 文件头 | 简历能力补齐 · 方案 Phase 5 收口 |
| 2026-10-17 | **89 的 gold 复核工作台落地**（解法是**工具**不是改数）：新增 `demo/_build_gold_review.py`（300 条用例 → 单文件离线 HTML：问题 + gold 原文 + 当前检索 top-5，键盘 `1/2/4/5` 逐条过、进度存 localStorage、可导出/导入）与 `demo/_apply_gold_review.py`（默认 dry-run，`--write` 才改 `cases.json`/`cases.meta.json`/`data_version.txt` 并追加 `gold_review_log.jsonl`）；`tests/test_rag_gold_review.py` **36 条**全绿。**契约**：`data_version` 必须同源（幂等重放例外）、覆盖率默认 100%、`reviewed=true` 需「全覆盖 + 无待定 + 有复核人」、gold chunk 回 `kb_chunk` 真查、`drop` 不自动删、**沿用文件现有 CRLF**（否则 3481 行全变 diff）。**L4 真机**（`playwright-cli`）抓到 2 个只有浏览器才暴露的缺陷：按钮把快捷键当 verdict（统计恒 0）、`reviewed_at` 记成 UTC；另修「复核人名输入框聚焦时快捷键被静默吃掉」的 UX 陷阱。真库+真 300 条副本演练：`gold_doc_ids` 由 DB 派生、CRLF 保持、仓库文件未被触碰 | 89 门禁工具链 |
| 2026-10-18 | **`90-SPEC` 落地（planned → implemented，`planned` 21 → 20、`implemented` 80 → 81）**：检索拒答从「提示词约定」落成**可测契约** —— 四步决策链（空/低分 → 放宽重检 → 仍低则拒答）+ `verdict=abstain` 在工具层 / API / 前端三处如实透传。**阈值定稿 `t_low=0.96` / `t_floor=0.95`**（765 格点二维扫描最优；拒答准确率 **1.0000** / 误拒率 **0.0296**，两项达标），其中 `t_floor` 是该决策链的 **binding 约束**（放宽门槛低于 0.95 时放宽会把应拒答样本捞回，拒答准确率跌至 0.53~0.93）。**降级护栏**：重排降级为 NoOp 时跳过分数门禁、只保留「空召回即拒答」，消除 2026-10-17 实测到的「一次重排额度耗尽 = 一次全面拒答线上故障」。测试：`test_rag_abstention.py` + 工具层 + API + 前端共 74 pytest + 19 vitest 全绿（`mcp.enabled=true` 引发的 16 条工具计数类失败为**既有基线**，与本 spec 无关）。**遗留待优化**：放宽重检的 `lower_threshold` 在本评测集上是净负收益（误拒率 0.0074 → 0.0296，换来少漏拒 1 条），本次未改定稿，改动须重跑全套扫描。报告 `docs/2026-10-17-RAG拒答实测报告.md` | 简历能力补齐 · 方案 Phase 5/6 |
| 2026-10-18 | **`91-SPEC` 前半落地（planned → partially，`planned`/`implemented` 计数不变）**：多模型路由与主备降级 —— 新增 `client/services/llm_router.py`（`classify_tier` 七行确定性规则 / `enabled` 只认严格布尔 `true` / 密钥只认整值 `${ENV}` 占位符 / 串行候选链 / `recent_events` 环形缓冲）、`llm_client.call_llm` 追加 4 个默认 `None` 的关键字参数并新增 `last_error()`（`threading.local()`）、`metrics` 新增 `qtrader_llm_fallback_total`。**默认关闭**，默认路径由**先行写的**回归用例 `test_default_path_byte_identical` 锁成与改造前**逐字节相同**，既有 3 个调用方与原有 4 条用例一字未改；新增 38 条测试。**剩余 = Token 成本对比**（阻塞于 spec 92 的 token 基线与 `model.pricing` 单价表，且需可用的 tier/备用模型密钥）—— 按 spec 自身规定此刻**不得输出任何下降百分比**，故留在 `planned/` 不转 implemented | 简历能力补齐 · 方案 Phase 2 |
| 2026-10-18 | **`94-SPEC` 废弃（planned → deprecated；`planned` 20 → 19、`archived` 19 → 20）**：Docker Compose 容器化部署。用户明确「该项目是自用，不需要部署」—— 容器化的三项收益（一条命令起全栈 / 环境可复现 / 可交付）对**单人本地自用**都不成立，而代价（`.venv` 822 MB + `client/ui` 385 MB + `demo` 247 MB 的镜像层、Docker Desktop 常驻、与本地 `<MySQL安装目录>` 并存的**双份数据**）是实打实的。**该 spec 未实现任何一行代码**：仓库至今无 `Dockerfile` / `docker-compose.yml` / `.dockerignore`。移到 `archived (已归档)/deprecated (废弃)/` 并保留原文 —— 其中重资产体积清单、Milvus 自带的 etcd + minio 依赖、`QTrader.sql` **无 `CREATE DATABASE`** 这几条实测结论仍然有效，将来若真要对外交付可直接复用 | 用户决策：自用不部署 |
| 2026-10-18 | **`96-SPEC` 推迟（planned → `archived (已归档)/deferred (推迟)/`）**：通达信第二数据源接入。诉求是「QMT 常维护、后续可能不可用，需要不依赖 QMT 的日K/财务来源」，技术路径已打通 —— **日K可走文件通道**（`get_report_file("vipdoc/sh/lday/sh600519.day")` 直接下载标准 `.day`，**无需手动盘后下载**；沪/深/创业板/科创板/北交所四市场实测齐全）、前复权走在线 `get_xdxr_info`、季度财务走 gpcw 包；代码曾完整落地且新增测试 38+25 例全绿。**推迟原因**：① 通达信**拿不到实时行情与分钟线**，而这是项目硬需求（分钟级模拟盘、做T战术层）② 登录券商账号并不能解锁数据（实测与匿名用户能力一致）③ 端到端验证受阻于本机 `vipdoc` 目录为空。**工作区已回退到接入前状态**（`git diff` 仅剩 `.gitignore` 两条通用忽略规则），全部产物存 `96-附件/`：`CHANGES.patch`（排除 `.gitignore` 后可完整应用）+ 4 个服务模块改动版 + 2 组测试 + 16 个预研 demo + `README.md`（双通道技术结论、各数据项能力盘点、6 条踩坑、恢复步骤）。**唯一未回退项**：生产库与测试库的 `trade_stock_daily.data_source` 列（加列是 INSTANT 操作、默认 `qmt_http`，不影响任何现有功能；回退需 `DROP COLUMN`，属破坏性操作未执行）。`planned` 19（96 原就未列入索引表，移出后计数不变）、`archived` 20 → 21 | 用户决策：限制偏多，暂缓 |
| 2026-10-19 | **索引对账（文档 ↔ 代码）**：修正三处过期数字与一处错误路径 —— 策略数 9/11 → **26**（`strategy_loader._BUILTIN_MODULE_MAP` 实测）、工具数 35 → **40**（`tests/test_action_registration.py:33` 基线，`mcp.enabled=true` 时含 MCP 工具为 41+）、`IntradayChart.vue` 路径 `components/common/` → `components/chart/`；风控行「组合级风控 / 熔断 / 认证**均未实现**」更正为「组合级风控（`services/portfolio_rules.py`）/ QMT 熔断（`services/qmt_http_client.py`）**已实现**；认证**未实现**」（旧声明与 06-01、95-SPEC 自述相矛盾）；`60-SPEC` 行「真实环境实测未通过（表内 0 行）」更正为「**已通过**（real 源 4 行：2026-09-24 / 09-29 / 10-04 / 10-09）」；`planned` 分节标题计数 19 → 20（与目录实况及顶部规模行对齐）。同时修正 implemented 表 89/90 两行错位为三列、清理打断表格的冗余空行 | 文档 ↔ 代码对账 |
| 2026-10-19 | **清理无效中间产物（43 个文件，用户确认）**：删除已完成使命或零引用的产物 —— ① **过期文档**：`docs/阶段三拆分计划.md`（阶段三已完成，`qmt_http_source.py` 2282→125 行）、`docs/PERFORMANCE_DIAGNOSIS.md` + `PERFORMANCE_OPTIMIZATION_SUMMARY.md`（被 2026-08-25 `性能瓶颈诊断.md` 取代）、`docs/01~05-*.html` 五个旧架构图、`docs/38-SPEC补充说明.md`、`docs/2026-08-26/09-25/09-28` 三份历史审查报告（09-23 报告因被 45-SPEC 等引用而保留）；② **demo 产物**：`sim_engine_demo.py`（引用已删的 `client.live_trading`，必然 ImportError）、`expanded_40.json`、3 个 `*.png` 调试图、`agently-guide.html`、`mockups/backtest_redesign.html`、`archived_scripts/`（23 个一次性探针）；③ **`spec/ROADMAP.md`**（最后更新 2026-08-22，F4/G1/G2/G3/G4 等状态标记几乎全部过期，索引职能已由本 README 承担） | 文档清理 |
| 2026-10-19 | **`97-SPEC` 落地（planned → implemented，`planned` 20 → 19、`implemented` 81 → 82）**：Supervisor 多 Agent 重构 Phase 4/5 全部完成 —— 对话执行**统一到 supervisor 唯一轨道**（`CHAT_EXECUTION_TRACK` 开关与 `action_runtime` / `manual` 两条旧轨道一并退役，`chat_api.py` 1978 → 940 行）。**关键前提**：先补齐了 supervisor 原缺失的对话能力，否则「切默认」实为**功能倒退** —— 其中**工具返回内容透传**是资金链路的硬伤（`_parse_stream_item` 原丢弃 `record.result` → `tool_result.summary` 恒空、**交易计划确认卡不出现**）。盘后复盘叙述改走完整编排（`force_roles` + `summary_instruction`，失败回落单次受约束调用）。`tests/test_action_runtime_contract.py` 经核实**保留**（锁的是 `agent.py` 协议与全局 prompt 规则，非旧轨道本身）。全量 `pytest tests/` 失败项全部落在既有基线，无新增 | 用户决策「全面落地」 |
| 2026-10-21 | **`91-SPEC` 删除（planned → 移除，`planned` 20 → 19）**：多模型路由与主备降级。用户明确「91 可以删除，我不需要这个」。删除依据是实测：`call_llm` 的 `model_name` / `base_url` / `api_key` / `tier` 四个参数**没有任何业务调用方**，`last_error()` 只被 `llm_router` 自身读取，`model.routing.enabled` 恒为 `false` —— 整套能力自落地起从未启用，属无契约、无调用方的休眠代码。删除 `client/services/llm_router.py`（265 行）、`tests/test_llm_router.py`（284 行）、`metrics` 的 `qtrader_llm_fallback_total` 与 `record_llm_fallback`、`settings.yaml` 的 `model.routing` 键、`llm_client` 的四个预留参数与 `last_error()`。**连带影响**：其「Token 成本对比」未完成项随 spec 一并消失，`docs/2026-MM-DD-Token成本基线.md` 不再是任何 spec 的分母 | 用户决策：不需要多模型路由 |
| 2026-10-21 | **文档-代码一致性全量审查与修复（101-SPEC）**：新增 101-SPEC 并落为 implemented；迁移 04/07/37/43/45/70/93 到 implemented（`planned` 18 → 10、`implemented` 85 → 93）、38 并入 45 后归档（`archived` 21 → 22）；修正 7 份 implemented 的状态行（10 / 35×2 / 74 / 75 / 76 / 77）与 36 的自指路径；06-01 风控 Layer 1 假阳性（仓位上限/止损仅字段定义未接线）降级；工具数 40 → 43、前端用例 69 文件/707 例 → 80/784、定时任务 9 → 10；新增 `tests/test_spec_ledger.py` 账本校验 | 用户反馈：planned 越来越多，文档同步跟不上代码 |
| 2026-10-24 | **`104-SPEC` 落地（planned → implemented，`planned` 12 → 11、`implemented` 94 → 95）**：QMT 手动停用开关接入请求出口、心跳、体检、任务、设置页与全局提示；运行态发现并修复 `python -m` 启动下 `settings_api` 与主服务持有两份心跳状态的问题 | 用户请求：避免 QMT 长期不可用时频繁调用接口 |
| 2026-10-24 | **`95-SPEC` 落地（planned → implemented，`planned` 11 → 10、`implemented` 95 → 96）**：补账户/持仓离线明确提示，完成提示条、历史徽标、QMT 核心文件 mypy 验证与全量回归 | spec 95 |
| 2026-10-24 | **`103-SPEC` 落地（planned → implemented，`planned` 10 → 9、`implemented` 96 → 97）**：通达信本地文件扫描、日K增量、分钟按需导入、分时兜底、任务与 health 完成；真实数据导入至 2026-10-23 | spec 103 |
