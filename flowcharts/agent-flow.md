# QTrader Agent 完整流程图

本图以已验收的 QTrader Agent 运行版本和 Agently 4.1.4.11 为准。Web 和飞书对话从「接入与外层 TriggerFlow」开始，独立计划页从「交易计划」子图进入。实线表示执行或结果交接，虚线表示事件、执行证据或下一轮重新进入。可在支持 Mermaid 的 Markdown 预览中缩放查看。

`session_id` 标识会话，`trace_id` 标识一轮执行，`clarification_id` 指向待续的子任务。人工确认使用原会话、`execution_id` 和 `interrupt_id` 核对冻结预览及审批回执。

```mermaid
---
config:
  flowchart:
    nodeSpacing: 24
    rankSpacing: 36
    curve: basis
---
flowchart TB
    accTitle: QTrader Agent 完整流程图
    accDescr: 从 Web 和飞书入站，经子任务拆解、工具与分析循环，到交易计划审批、SSE 交付和可追溯记录。
    subgraph INTAKE["接入与外层 TriggerFlow"]
        direction TB
        I_WEB["Web 聊天"] --> I_HTTP["POST /api/agent/chat-stream"]
        I_FEISHU["飞书消息 · 签名桥接"] --> I_HTTP
        I_HTTP --> I_AUTH{"入口身份与参数有效？"}
        I_AUTH -->|"否"| I_REJECT(["拒绝请求"])
        I_AUTH -->|"是"| I_KEY{"幂等键是新请求？"}
        I_KEY -->|"原轮可回放"| I_REPLAY(["重放已保存的 SSE<br/>沿用原 session_id 和 trace_id"])
        I_KEY -->|"同键不同请求"| I_REJECT
        I_KEY -->|"原轮处理中或无可回放结果"| I_ORIGINAL(["409 · 按原会话和 Trace 核对"])
        I_KEY -->|"新请求或无键"| I_SESSION{"会话归属与澄清凭据通过？"}
        I_SESSION -->|"否"| I_REJECT
        I_SESSION -->|"是"| I_LOCK{"该会话有活跃回合？"}
        I_LOCK -->|"有"| I_BUSY(["SSE error → done"])
        I_LOCK -->|"无"| I_ROOT["占用会话 · 建立执行根与 trace_id"]
        I_ROOT --> I_META["SSE meta · 启动后台线程"]
        I_META --> I_CONTEXT["加载历史、已核实引用、待澄清项<br/>符合权限和配置时为专业角色检索记忆"]
        I_CONTEXT --> I_BREAKER{"LLM 熔断器允许执行？"}
        I_REVIEW["专项盘后复盘 · force_roles"] --> I_BREAKER
        I_BREAKER -->|"否"| I_OPEN["整轮熔断 · 返回不可用状态"]
        I_BREAKER -->|"是"| I_SUP["外层 supervisor-flow<br/>创建执行并 async_start"]
        I_SUP --> I_MODE{"有会话且未指定强制角色？"}
        I_MODE -->|"普通 Web 和飞书"| I_TASKS["RUN_TASKS"]
        I_MODE -->|"专项盘后复盘"| I_ROLES["RUN_ROLES · 并行派发指定角色"]
        I_ALL["首批角色完成 · ALL_DONE"] --> I_AGAIN{"有失败或空结果且还可重派？"}
        I_AGAIN -->|"是 · 只重派一次"| I_REDO["汇总节点内重跑失败或空结果的角色"]
        I_AGAIN -->|"否"| I_SUM["多条可用结果由主模型综合<br/>一条直接使用，综合失败时拼接"]
        I_SUM --> I_CLOSE["显式关闭外层执行"]
    end

    subgraph SPLIT["结构化拆解与跨轮澄清"]
        direction TB
        S_INPUT{"本轮输入类型"}
        S_INPUT -->|"单行显式联网搜索"| S_WEB["宿主仅提取公开关键词<br/>构造一个 web 任务"]
        S_INPUT -->|"携带 clarification_id"| S_CARD{"标识对应本会话的待续项？"}
        S_INPUT -->|"普通消息"| S_HISTORY["本轮原话、最近六条路由历史<br/>候选标的、待澄清项、已核实引用"]
        S_CARD -->|"不匹配"| S_REJECT["澄清已结束或不属于当前会话"]
        S_CARD -->|"缺标的"| S_STOCK{"填入一只可精确解析的股票？"}
        S_STOCK -->|"否"| S_KEEP["保留原待澄清项"]
        S_STOCK -->|"是"| S_RESTORE["恢复原任务及可续接的依赖节点"]
        S_CARD -->|"待澄清的是交付意图"| S_TARGET["按原问题、追问和补充重划任务<br/>只允许一个独立请求"]
        S_HISTORY --> S_MODEL["Agently ModelRequest<br/>生成 TurnPlanProposal，路由时限至多 75 秒"]
        S_TARGET --> S_MODEL
        S_MODEL --> S_VALID{"宿主校验类型、字段和有向依赖"}
        S_MODEL -->|"超时、调用失败或预算拒绝"| S_FAIL
        S_VALID -->|"首次可修正的契约冲突"| S_REPAIR["回传错误字段 · 修正一次<br/>保留原问题、标的、权限和依赖"]
        S_REPAIR --> S_MODEL
        S_VALID -->|"参数或依赖仍不合法"| S_FAIL["终止路由 · 本轮未派发"]
        S_VALID -->|"通过 · 最多六项候选"| S_BIND["解析标的、日期及会话引用<br/>普通续问可按 resume_id 续接"]
        S_BIND --> S_SCOPE["恢复尚可使用的上游结果<br/>绑定研报索引或正文能力及证券范围"]
        S_WEB --> S_READY["交付本轮已校验的任务清单"]
        S_SCOPE --> S_READY
        S_RESTORE --> S_READY
        S_WAIT{"有待澄清项？"}
        S_WAIT -->|"有"| S_PENDING["整理原子问题、父子依赖和 origin_trace_id<br/>与本轮回复一起持久化"]
        S_PENDING --> S_ASK["交付澄清提示 · Web 附澄清卡<br/>保留独立项的结果"]
    end

    subgraph TASKS["子任务派发、权限与依赖"]
        direction TB
        T_FAN["为每项启动异步执行<br/>独立项并发，依赖项等待前置 Future"]
        T_FAN --> T_ACL{"主体有账户、计划或角色权限？"}
        T_FAN -->|"单项到本轮截止时间"| T_PART
        T_ACL -->|"拒绝"| T_UNS["unsupported · 该项结束"]
        T_ACL -->|"通过"| T_DEP{"该项的依赖类型"}
        T_DEP -->|"条件新闻"| T_QUOTE{"前置报价有效且上涨？<br/>今日条件需核对 as_of 的日期"}
        T_QUOTE -->|"前置项待补标的"| T_PEND["waiting_clarification · 挂在原问题下"]
        T_QUOTE -->|"报价失败、缺失或过期"| T_FAIL["failed · 条件无法核对"]
        T_QUOTE -->|"未上涨"| T_SKIP["condition_unmet · 不派发条件项"]
        T_QUOTE -->|"上涨"| T_INHERIT["按显式标的或前置报价证券查新闻"]
        T_DEP -->|"分析使用前置结果"| T_BOUND{"前置项完成且有可用标的？<br/>有涨跌条件时先验前置报价"}
        T_BOUND -->|"前置项待补信息"| T_PEND
        T_BOUND -->|"证据不完整"| T_PART["partial · 说明缺口"]
        T_BOUND -->|"涨跌条件不满足"| T_SKIP
        T_BOUND -->|"通过"| T_ANALYSIS["综合分析"]
        T_DEP -->|"无依赖"| T_TYPE{"任务类型"}
        T_TYPE -->|"直接回复"| T_DIRECT["采用拆解交付的正文"]
        T_TYPE -->|"需澄清或缺证券"| T_PEND
        T_TYPE -->|"实盘下单或撤单"| T_UNS
        T_TYPE -->|"计划预览"| T_PLAN{"本轮首个计划项，且有 Web 确认资格？"}
        T_PLAN -->|"否"| T_FAIL
        T_TYPE -->|"专业任务"| T_ROLE{"本轮专业子任务仍在三个以内？"}
        T_ROLE -->|"否"| T_FAIL
        T_TYPE -->|"综合分析"| T_ANALYSIS
        T_TYPE -->|"事实读取"| T_FIXED["宿主选固定工具<br/>报价、大盘、K 线、新闻、公告<br/>账户、持仓、委托、成交、计划查询"]
        T_TYPE -->|"研报索引"| T_INDEX["get_report_data · 机构研报索引"]
        T_TYPE -->|"公开搜索"| T_WEB{"存在用户独立授权的搜索词？"}
        T_WEB -->|"否"| T_UNS
        T_WEB -->|"是"| T_SEARCH["web_search · 仅发送显式公开关键词"]
        T_INHERIT --> T_READ["宿主固定调用"]
        T_FIXED --> T_READ
        T_INDEX --> T_CAP{"研报索引能力已注册？"}
        T_CAP -->|"否"| T_FAIL
        T_CAP -->|"是"| T_READ
        T_SEARCH --> T_READ
        T_STATE["校验结构、来源、标的及业务状态<br/>确定 completed、no_data、failed 或 unsupported"]
        T_STATE --> T_JOIN["等待全部子任务达到终态<br/>保留任务序号与依赖结果"]
        T_UNS --> T_JOIN
        T_PEND --> T_JOIN
        T_FAIL --> T_JOIN
        T_SKIP --> T_JOIN
        T_PART --> T_JOIN
        T_DIRECT --> T_JOIN
        T_REPLY["成功项优先交付 · 整理结果引用和待办"]
    end

    subgraph ROLE_TOOLS["角色 Action 循环与共用工具派发"]
        direction TB
        R_START["数据 Charles · 分析 Zoe · 计划 Ethan · 风险 Kris"]
        R_START --> R_REGISTER["角色 SKILL 与授权工具注册表取交集<br/>普通角色循环默认 20 轮，研报正文限定 1 轮"]
        R_REGISTER --> R_MODEL["本次 AgentExecution 模型轮次<br/>读取上下文和已消费的工具结果"]
        R_MODEL --> R_NEXT{"本次执行事件"}
        R_NEXT -->|"最终结果或框架循环结束"| R_FINAL["取角色正文，必要时读取执行最终结果"]
        R_NEXT -->|"提出工具调用"| R_FENCE{"进入此前未完成过的第 11 种工具？"}
        R_NEXT -->|"角色超时 180 秒或主动取消"| R_CANCEL["取消 ActionFlow 并结清"]
        R_FENCE -->|"是 · 10 种已完成"| R_CUT["停止当前 Action 循环"]
        R_FENCE -->|"否"| R_TURN
        R_TURN["TurnCalls · 校准已登记的工具与实参"] --> R_HIT{"同名同参的只读调用已有结果或在途？"}
        R_HIT -->|"是"| R_CACHE["等待或复用原结果 · 保留原证据引用"]
        R_HIT -->|"否"| R_LIMIT{"本轮 TurnCalls 实际派发少于 24 次？"}
        R_LIMIT -->|"否"| R_DENY["tool_budget_exhausted"]
        R_LIMIT -->|"是"| R_ACTION["实际派发 · 共享预算"]
        R_ACTION -->|"其他工具"| R_RAW["交付业务原始结果或已复用值"]
        R_CACHE --> R_RAW
        R_DENY --> R_RAW
        R_RAW --> R_CALLER{"回到实际调用者"}
        R_CALLER -->|"角色调用"| R_FRAME["按预算生成框架预览 · 记录模型实际消费"]
        R_FRAME --> R_CONTENT{"研报正文必须使用的 Action 已结束？"}
        R_CONTENT -->|"是"| R_MATERIAL["提取实际采用的研报片段与出处"]
        R_CONTENT -->|"否"| R_ERRORS{"同一工具累计失败达到三次？"}
        R_ERRORS -->|"否 · 轮次仍可继续"| R_MODEL
        R_ERRORS -->|"是"| R_CUT
        R_MATERIAL --> R_CUT
        R_CUT --> R_HAVE{"缺最终正文且已有可用材料？"}
        R_HAVE -->|"有"| R_CONCLUDE["新结论请求 · 禁用工具循环<br/>用已取得材料收尾"]
        R_HAVE -->|"无"| R_FINAL
        R_CONCLUDE --> R_FINAL
        R_FINAL --> R_CITE{"正文核验是否执行必需工具且可核对引证？"}
        R_CITE -->|"通过或普通角色"| R_RESULT["角色结果"]
        R_CITE -->|"引证缺失或不符"| R_NODATA["no_data · 缺少可核对的研报结论"]
        R_CITE -->|"必需检索未执行"| R_FAILED["研报任务失败"]
        R_CANCEL --> R_STOPPED["超时或取消终态"]
        R_NODATA --> R_RESULT
        R_FAILED --> R_RESULT
        R_STOPPED --> R_RESULT
    end

    subgraph KNOWLEDGE["研报正文检索及一次重检"]
        direction TB
        K_INPUT["search_research_kb<br/>正文核验时由宿主绑定改写问题、证券与 report 范围"]
        K_INPUT --> K_FETCH["按证券、来源和日期过滤<br/>走关键词及向量检索"]
        K_FETCH --> K_OK{"检索链路可返回结果？"}
        K_OK -->|"故障"| K_ERROR["工具失败 · 保留实际失败原因"]
        K_OK -->|"可用"| K_RANK["片段去重、融合与重排"]
        K_RANK --> K_SCORE{"候选达到证据门槛？"}
        K_SCORE -->|"达到"| K_PACK["返回采用的片段、原始链接及出处"]
        K_SCORE -->|"未达到且允许放宽"| K_RETRY["在同一次 Action 内放宽重检一次"]
        K_RETRY --> K_LAST{"重检结局"}
        K_LAST -->|"证据合格"| K_PACK
        K_LAST -->|"仍缺支持证据"| K_ABSTAIN["abstain · 按证据不足交付"]
        K_LAST -->|"重检链路故障"| K_ERROR
        K_SCORE -->|"未达到且不重检"| K_ABSTAIN
    end

    subgraph ANALYSIS["综合分析 · 分批取证、补查与逐条复核"]
        direction TB
        A_SCOPE["绑定显式标的、已核实的会话引用或上游标的<br/>权限通过后展开持仓和对比基准"]
        A_SCOPE --> A_VALID{"目标范围和日期可核实？"}
        A_VALID -->|"缺标的或区间"| A_ASK["该分析项待澄清"]
        A_VALID -->|"未来日期"| A_EMPTY["no_data · 缺可用证据"]
        A_VALID -->|"可读取"| A_READ["按证据类型和标的并行取数<br/>同轮分析读取最多并发四项"]
        A_BASE["汇合首批数据 · 校验来源、日期、标的与口径<br/>计算持仓比例、收益或同分钟对齐"]
        A_BASE --> A_FOUND{"有支持这项分析的证据？"}
        A_FOUND -->|"无"| A_EMPTY
        A_FOUND -->|"要求收益排名"| A_RANK["宿主计算排序<br/>保存已核实标的和时间区间"]
        A_FOUND -->|"综合判断"| A_EXPERT{"计划需要专业复核？"}
        A_EXPERT -->|"是"| A_REVIEW["当前使用 Agently 结构化专业复核<br/>本轮专业复核最多并发两项，可配置 CrewAI"]
        A_REVIEW -->|"成功或如实登记复核缺口"| A_DRAFT
        A_EXPERT -->|"否"| A_DRAFT["基于核实的证据起草"]
        A_DRAFT -->|"格式失败且共享额度可用"| A_FORMAT["沿用证据修复草稿格式<br/>全轮共享一次格式修复额度"]
        A_FORMAT --> A_DRAFT
        A_DRAFT -->|"草稿有效"| A_AUDIT["独立请求按原始证据逐条核验<br/>核对主张、覆盖和缺口"]
        A_AUDIT -->|"格式失败且共享额度可用"| A_AFORMAT["沿用草稿及证据修复复核结构"]
        A_AFORMAT --> A_AUDIT
        A_AUDIT -->|"复核有效"| A_MORE{"有实质缺口或需修改<br/>并且补查请求通过校验？"}
        A_MORE -->|"是 · 全轮最多一次"| A_LOOK["按获准类型及标的追加真实证据"]
        A_MORE -->|"无补查"| A_REWRITE
        A_ADDED["汇合补查材料 · 更新证据和缺口"] --> A_REWRITE{"新增证据或复核要求修订？"}
        A_REWRITE -->|"否"| A_DELIVER["宿主过滤不获支持的判断<br/>交付结论、依据及缺口"]
        A_REWRITE -->|"是 · 每项最多一次"| A_EDIT["带复核意见重写<br/>共享同一格式修复额度"]
        A_EDIT -->|"格式失败且共享额度可用"| A_EDIT_FORMAT["基于当前材料修复重写格式"]
        A_EDIT_FORMAT --> A_EDIT
        A_EDIT --> A_CHECK["再次独立逐条核验<br/>共用本轮格式修复额度"]
        A_CHECK -->|"格式失败且共享额度可用"| A_CHECK_FORMAT["用原证据修复再核验格式"]
        A_CHECK_FORMAT --> A_CHECK
        A_CHECK -->|"通过"| A_DELIVER
        A_DRAFT -->|"超时或契约仍失败"| A_FAIL["该分析项失败"]
        A_AUDIT -->|"复核契约仍失败"| A_FAIL
        A_EDIT -->|"超时或契约仍失败"| A_FAIL
        A_CHECK -->|"复核契约仍失败"| A_FAIL
        A_RANK --> A_RETURN["completed / partial / no_data"]
        A_DELIVER --> A_RETURN
    end

    subgraph PLAN["交易计划 · 内层 TriggerFlow 与人工确认"]
        direction TB
        P_PAGE["独立计划页<br/>POST /api/agent/trade-plan/flow"] --> P_GATE
        subgraph PLAN_PREP["宿主准备预览"]
            direction TB
            P_GATE{"Web 有计划和账户权限<br/>且本会话无其他待确认计划？"}
            P_GATE -->|"否"| P_PREERROR["权限不足或已有未过期确认门"]
            P_GATE -->|"是"| P_HOLD{"持仓与计划标的状态"}
            P_HOLD -->|"多只持仓且未指明"| P_ASK["澄清要为哪只股票生成计划"]
            P_HOLD -->|"读不到持仓或指定股不在持仓"| P_PREERROR
            P_HOLD -->|"空仓"| P_EMPTY["携带空持仓初始数据"]
            P_HOLD -->|"持仓及标的已核实"| P_EVIDENCE["冻结原持仓和行情<br/>整理策略、市场环境及公告证据"]
            P_EVIDENCE --> P_MODEL["直连模型生成结构化计划预览"]
            P_MODEL -->|"格式或条件校验失败"| P_PREERROR
            P_MODEL -->|"通过"| P_READY["准备好预览与生成时的持仓基准"]
        end

        subgraph PLAN_TRIGGER["内层 trade-plan-flow"]
            direction TB
            P_INNER["以准备好的初始数据启动"]
            P_INNER --> P_HAS{"有持仓？"}
            P_HAS -->|"无"| P_ABORT["ABORT · 无持仓终止"]
            P_HAS -->|"有"| P_PREVIEW["PREVIEW_READY"]
            P_PREVIEW --> P_PAUSE["async_pause_for · approval"]
            P_PAUSE --> P_POLL{"捕获到审批中断？"}
            P_POLL -->|"尚未捕获且仍在 10 秒内"| P_POLL_WAIT["20 毫秒后再检查"]
            P_POLL_WAIT --> P_POLL
            P_POLL -->|"超时"| P_PREERROR
            P_POLL -->|"已捕获"| P_CLOSE["取执行 ID、中断 ID 与预览<br/>关闭本次内层执行实例"]
        end

        P_EMPTY --> P_INNER
        P_READY --> P_INNER
        P_CLOSE --> P_SEAL{"聊天回合在发布前已取消？"}
        P_SEAL -->|"是"| P_PRESTOP["取消预览发布"]
        P_SEAL -->|"否或独立计划页"| P_PUBLISH["MySQL 提交 pending 与冻结预览<br/>会话同一时刻最多一张待确认卡"]
        P_PUBLISH -->|"已提交"| P_CARD["通过 SSE 首次发布确认卡<br/>原请求返回待确认状态"]
        P_PUBLISH -->|"提交结局待核对"| P_GET
        P_CARD --> P_VIEW["Web 显示待确认计划"]
        P_VIEW -->|"刷新或重连"| P_GET["GET /api/agent/trade-plan/pending<br/>按会话查卡或凭原标识查回执"]
        P_GET -->|"仍待确认 · 恢复现有卡"| P_VIEW
        P_GET -->|"已有终态"| P_RECEIPT
        P_VIEW -->|"用户确认、修改后确认或取消"| P_POST["独立 POST /api/agent/trade-plan/confirm"]
        P_POST --> P_KEYS{"主体、会话、执行 ID、中断 ID<br/>及编辑结构合法？"}
        P_KEYS -->|"否"| P_CONFIRM_ERROR["确认请求拒绝"]
        P_KEYS -->|"是"| P_LOCK["MySQL 锁定原审批行<br/>读取冻结预览及到期时间<br/>审批默认有效期 300 秒，可配置"]
        P_LOCK --> P_STATE{"审批当前状态"}
        P_STATE -->|"过期或请求冲突"| P_CONFIRM_ERROR
        P_STATE -->|"已保存或已取消 · 同内容重复提交"| P_RECEIPT["原审批回执及保存状态"]
        P_STATE -->|"待处理且用户取消"| P_CANCELLED["提交 cancelled"]
        P_STATE -->|"待处理且用户确认"| P_ACC{"规范条件并重新核对当前持仓<br/>数量一致且仍在有效期？"}
        P_ACC -->|"否"| P_UNSAVED["记录失败或过期"]
        P_ACC -->|"是"| P_SAVE["同一事务写计划版本、当前指针和审批结果"]
        P_SAVE -->|"已提交"| P_RECEIPT
        P_SAVE -->|"结果未知或回包丢失"| P_GET
        P_CANCELLED --> P_RECEIPT
        P_UNSAVED --> P_RECEIPT
    end

    subgraph OUTPUT["SSE 收尾、取消与执行证据"]
        direction TB
        O_QUEUE{"SSE 队列取到什么事件？"}
        O_QUEUE -->|"工具开始或结果"| O_TOOL["tool / tool_result · 展示实际进度"]
        O_QUEUE -->|"角色汇总正文字块"| O_DELTA["chunk · 流式交付"]
        O_QUEUE -->|"已发布计划预览"| O_CARD["tool_result 携带确认卡"]
        O_TOOL --> O_QUEUE
        O_DELTA --> O_QUEUE
        O_CARD --> O_QUEUE
        O_QUEUE -->|"后台 _end"| O_STATUS{"回合终态"}
        O_STATUS -->|"有逐项结果"| O_REPLY["生成逐项状态、澄清与正文<br/>连接可用时分块发送未交付的正文"]
        O_STATUS -->|"整轮异常、熔断或取消"| O_STOP["保存错误或取消状态<br/>路由历史过滤失败内容"]
        O_REPLY --> O_SAVE["原子保存本轮消息、引用和待澄清项"]
        O_STOP --> O_SAVE
        O_SAVE --> O_CONNECTED{"客户端连接仍在？"}
        O_CONNECTED -->|"是"| O_DONE(["发出 SSE done · 释放会话占用"])
        O_CONNECTED -->|"否"| O_RELEASE(["完成本轮保存及证据收尾<br/>释放会话占用，可按原轮回查"])

        O_DISCONNECT["浏览器中途断开"] --> O_DRAIN["后台继续消费结果并完成收尾"]
        O_DRAIN --> O_STATUS
        O_USER["用户主动停止 · POST /api/agent/turns/cancel"] --> O_IDS{"会话和轨迹标识格式合法？"}
        O_IDS -->|"否"| O_400(["400 · 标识无效"])
        O_IDS -->|"是"| O_CHECK{"同一主体、会话及 trace_id<br/>且回合仍允许取消？"}
        O_CHECK -->|"是"| O_CANCEL["通知后台取消并结清执行"]
        O_CHECK -->|"否"| O_409(["409 · 非匹配回合或当前已无法取消"])
        O_CANCEL --> O_STATUS

        O_HTTP["归档脱敏后的实际 HTTP 请求"] --> O_BUDGET{"本轮仍有预算？<br/>当前配置 420 秒、64 次供应商派发"}
        O_BUDGET -->|"有"| O_SEND["实际发送模型、嵌入或重排请求<br/>响应归档后交上层解析"]
        O_BUDGET -->|"无"| O_DENIED["拒绝本次派发"]
        O_SEND -->|"按配置重试 · 仍消耗本轮预算"| O_HTTP
        O_SEND -.-> O_TRACE["Trace 关联模型收发、工具、证据、消费及交付"]
        O_DENIED -.-> O_TRACE
        O_SAVE -.-> O_TRACE
        O_TRACE --> O_VIEW["聊天查看轨迹 / 指标看板 / 执行证据"]
        O_TRACE -->|"关键证据保存失败"| O_ERROR["停止后续派发<br/>原审批可查已发生的业务效果"]
        O_ERROR --> O_STATUS
    end

    %% 连回真实调用者。虚线表示事件、执行证据和跨轮新请求。
    I_TASKS --> S_INPUT
    I_ROLES --> R_START
    I_REDO --> R_START
    R_RESULT -->|"专项复盘首批 · 等待批次完成"| I_ALL
    R_RESULT -->|"专项复盘重派 · 返回原汇总节点"| I_SUM
    R_RESULT -->|"普通对话专业任务"| T_JOIN

    S_READY --> T_FAN
    S_KEEP --> T_PEND
    S_REJECT --> I_CLOSE
    S_FAIL --> I_CLOSE
    T_JOIN --> S_WAIT
    S_WAIT -->|"无"| T_REPLY
    S_ASK --> T_REPLY
    S_ASK -.->|"Web 下一轮补充 · 可携带澄清 ID"| I_WEB
    S_ASK -.->|"飞书同会话文本续问"| I_FEISHU
    T_REPLY --> I_CLOSE

    T_READ --> R_TURN
    T_ROLE -->|"通过"| R_START
    T_ANALYSIS --> A_SCOPE
    A_READ --> R_TURN
    A_LOOK --> R_TURN
    R_CALLER -->|"固定读取"| T_STATE
    R_CALLER -->|"首次分析取证"| A_BASE
    R_CALLER -->|"分析补查"| A_ADDED
    A_ASK --> T_PEND
    A_EMPTY --> T_JOIN
    A_RETURN --> T_JOIN
    A_FAIL --> T_FAIL

    R_ACTION -->|"研报知识库"| K_INPUT
    K_PACK --> R_RAW
    K_ERROR --> R_RAW
    K_ABSTAIN --> R_RAW

    T_PLAN -->|"通过"| P_GATE
    P_ASK -->|"来自聊天"| T_PEND
    P_PREERROR -->|"来自聊天"| T_FAIL
    P_ABORT -->|"来自聊天"| T_FAIL
    P_CARD -->|"来自聊天 · waiting_confirmation"| T_JOIN
    P_PRESTOP --> O_CANCEL

    I_META -.-> O_QUEUE
    T_READ -.->|"工具进度"| O_QUEUE
    R_FRAME -.->|"实际工具结果"| O_QUEUE
    I_SUM -.->|"汇总正文字块"| O_QUEUE
    P_CARD -.->|"仅聊天预览的确认卡事件"| O_QUEUE
    I_CLOSE -.->|"后台完成发出 _end"| O_QUEUE
    I_OPEN --> O_STATUS

    S_MODEL -.-> O_HTTP
    R_MODEL -.-> O_HTTP
    R_CONCLUDE -.-> O_HTTP
    K_FETCH -.-> O_HTTP
    A_REVIEW -.-> O_HTTP
    A_DRAFT -.-> O_HTTP
    A_AUDIT -.-> O_HTTP
    A_EDIT -.-> O_HTTP
    A_CHECK -.-> O_HTTP
    P_MODEL -.-> O_HTTP
```

## 源码入口

| 查找内容 | 实现位置 |
|---|---|
| 会话、幂等请求、外层调度 | [对话接口](../client/app/chat_api.py) · [Supervisor](../client/app/supervisor.py) |
| 拆解、依赖执行和综合分析 | [子任务执行](../client/services/chat_subtasks.py) · [证据处理与交付](../client/services/chat_analysis.py) |
| 角色工具、同轮复用与正文检索 | [角色注册](../client/app/role_agents.py) · [TurnCalls](../client/tools/turn_calls.py) · [研报检索](../client/services/rag/retriever.py) |
| 内层中断、发布确认卡和审批事务 | [交易计划工作流](../client/workflow/trade_plan_flow.py) · [确认 API](../client/app/plan_flow_api.py) · [审批事务](../client/services/plan_approval.py) |
| SSE、模型尝试预算与 Trace | [对话交付](../client/app/chat_evidence.py) · [模型执行证据](../client/infra/model_evidence.py) · [对话预算](../client/services/chat_limits.py) |

[返回流程图目录](README.md)
