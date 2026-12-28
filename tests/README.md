# 测试清单（QTrader）

当前用例数以测试收集结果为准。测试要求见 [后端治理](<../spec/governance (治理)/测试治理SPEC.md>) 和 [前端治理](<../spec/governance (治理)/前端测试治理SPEC.md>)。涉及数据库的回归只使用 `QTrader_test`。

## 运行命令

| 范围 | 命令 |
|------|------|
| Spec 账本 | `.venv/Scripts/python.exe -m pytest tests/test_spec_ledger.py -q` |
| 内置工具输入输出评测 | `.venv/Scripts/python.exe -m tests.eval.tool_contracts --report logs/tool-contracts.json` |
| 后端全量 | `.venv/Scripts/python.exe -m pytest tests/` |
| 后端单文件 | `.venv/Scripts/python.exe -m pytest tests/test_financial_storage.py -v` |
| 前端全量 | `cd client/ui && npm run test:unit` |
| 前端监听 | `cd client/ui && npm run test:watch` |

Agent 真实模型、固定快照与基线见 [评测指南](eval/README.md)。意图路由与会话隔离见 [test_chat_subtasks.py](test_chat_subtasks.py)、[test_chat_track_dispatch.py](test_chat_track_dispatch.py)，交易计划的四种独立回归见本页后文。

## 内置工具输入输出评测

工具评测从注册入口执行 `cases` 中的参数，再运行 `regressions` 按实际工具名关联的专项 pytest。增加或退役内置工具时一同更新清单。每道新题写明判定依据、输入、预期字段和需要隔离的来源。对象核对列出的字段，列表核对长度和逐项顺序，缺失字段与显式空值分别检查。计算结果按十进制字符串判值，浮点数值使用相对和绝对容差 `1e-12`。[工具题集](eval/cases/tool_contracts.json)

本地发布脚本每次保存一份带时间的 JSON 报告。按 `by_tool` 找工具，按 `cases` 找可单独重跑的 pytest 节点及失败阶段和原因。`by_kind` 汇总数值、参数传递、正常空结果、参数错误、不支持的请求、来源缺口、部分交付及已有专项。行情正例回放冻结的上游记录，账户及写入故障在隔离依赖中验证。错误用例以状态码、原因码或明确的错误内容判分，通用服务故障不能冒充指定的参数错误。报告记录缺跑和跳过，全部通过才放行。真实数据源与模型选参沿用普通聊天验收。[发布契约](<../spec/implemented (已实现)/108-Agent工具质量与评测发布门禁SPEC.md>)

## 后端测试（pytest，tests/，130 个 `test_*.py` + `conftest.py`，`--collect-only` 实测 2344 用例）

> 用例数由 `.venv/Scripts/python.exe -m pytest tests/ --collect-only -q` 的最后一行得出（实测 2026-10-08：`2344 tests collected`）。
> 其中 `test_kline_load.py` 标记为 `pytest.mark.integration`，默认收集 0 用例；其余 70 个文件合计 959 用例。

| 测试文件 | 覆盖模块 | 用例 | 依赖类型 |
|---------|---------|:---:|---------|
| `test_strategy_loader.py` | 策略加载器（内置 bt.Strategy 类加载 / 内置注册 / 全局单例） | 14 | 纯逻辑 |
| `test_strategy_adx_gate.py` | ABaseStrategy ADX 环境门控（trend 放行趋势股·拦截震荡股 / range 反向 / none 不过滤 / 阈值可调 / 门控只拦开仓·卖出不受限） | 6 | 纯逻辑 |
| `test_market_service.py` | 行情纯函数（涨跌停价/板块/ETF/搜索/市场情绪/板块聚合/行业映射DB优先） | 32 | 纯函数 + mock 副作用 |
| `test_financial_storage.py` | 财务存储（季度末映射/报表解析/ContextInfo 新旧两版/查询映射/查询期数上限10） | 33 | 纯函数 + MySQL mock |
| `test_calendar_storage.py` | 财经日历存储（幂等写入/COALESCE 更新/查询过滤/未来窗口/event_date JSON 序列化） | 8 | MySQL 测试库 |
| `test_calendar_collector.py` | 财经日历采集（事件分类/单日解析/列名兼容 内容预测/5国过滤/杂项过滤/重要性提升/汇总入库） | 7 | mock akshare |
| `test_catalyst_storage.py` | 催化剂存储（幂等写入/COALESCE 更新 ai_prompt/查询过滤/未来窗口/event_date JSON 序列化） | 8 | MySQL 测试库 |
| `test_catalyst_collector.py` | 催化剂采集（LLM 输出 JSON 解析容错/标题归一化/5天窗口去重/collect 编排/MiMo→Tavily→ddgs 降级） | 15 | mock LLM + MySQL 测试库 |
| `test_macro_collector.py` | 宏观数据采集（月份格式统一/列名匹配/数值转换/全量采集流程/幂等写入/异常处理） | 21 | 纯函数 + mock |
| `test_news_collector.py` | 手动新闻补采（防重入/中断/限流保护/超时重试/续跑仅查未完成股票/断点日期） | 11 | 纯逻辑 + mock |
| `test_data_source.py` | 数据源抽象 / DataSourceManager / 财务方法契约 / 代码规范化（92→.BJ 不被误判 .SH） | 31 | mock settings |
| `test_regression.py` | AI 工具回归（行情/持仓/下单返回结构/提案门/K线周期映射/研报工具） | 28 | mock 数据源 |
| `test_news_service.py` | 新闻服务（代码规范化、HTML 清理、东财分页与时间排序、429 等待、前台优先） | 18 | 模拟名称查询与新闻请求 |
| `test_domain_models.py` | 领域模型 | 15 | 纯逻辑 |
| `test_strategies.py` | 内置策略（indicators 纯函数 + 分时做T `_core_signal` 去抖/滚动窗口日期键 + exit_levels 分级出场） | 12 | 纯逻辑 |
| `test_intraday_t.py` | 分时做T核心信号投票门槛（02-02）：低于 `min_signal_strength` 的弱信号不参与维度投票（弱 N 字不投买票、弱顶背离不投卖票）、过门槛照常买入、单维度不足以成交；注入式桩替换模块内各判定函数 | 5 | 纯逻辑 |
| `test_ma_crossover.py` | 双均线策略（BacktraderEngine 回测 ma_data 叠加数据） | 1 | 纯逻辑 |
| `test_macd_box.py` | MACD 品字形箱体策略（min_strength 强度门槛 / 右侧趋势严格化 right_down≥2×right_up / 去抖 _recent_crossed） | 17 | 纯逻辑 |
| `test_macd_cross.py` | MACD 金叉死叉策略（BacktraderEngine 回测） | 1 | 纯逻辑 |
| `test_rsi14.py` | RSI 超买超卖策略（BacktraderEngine 回测） | 1 | 纯逻辑 |
| `test_boll_band.py` | 布林带策略（BacktraderEngine 回测 boll_data 叠加数据 + 周期级别 period 参数不覆盖 boll_period 回归） | 2 | 纯逻辑 |
| `test_bias.py` | 乖离率策略（BacktraderEngine 回测 bias_data 叠加数据 + 周期级别 period 参数不覆盖 bias_period 回归） | 2 | 纯逻辑 |
| `test_momentum.py` | 动量策略（BacktraderEngine 回测 roc_data 叠加数据 + 周期级别 period 参数不覆盖 momentum_period 回归） | 2 | 纯逻辑 |
| `test_nine_turn.py` | 神奇九转策略（nine_setup/nine_countdown 纯函数计数/归零/完美/非连续/递延 + 双模式 _core_signal：simplified 高九卖低九买 / full 倒计时13 + 过滤 + 回测信号 + 系统保留 period 回归） | 9 | 纯逻辑 |
| `test_strategy_classics.py` | 经典指标类日K策略（唐奇安通道/肯特纳通道/KDJ/CCI/威廉%R：META 齐全 + BacktraderEngine 回测 buy/sell） | 10 | 纯逻辑 |
| `test_intraday_strategies.py` | 日内分时策略（开盘区间/双重推力/VWAP突破/VWAP回归/日内动量：META + 回测信号 + 多日当日状态重置 + VWAP 无偏离不触发） | 12 | 纯逻辑 |
| `test_strategy_matcher.py` | 模拟盘 AI 策略匹配服务（recommend_strategies：score 降序/top_n/name 补齐/非法 key 丢弃/score 钳制/非 JSON 上抛/特征不足上抛，注入 fake llm_call） | 8 | 纯逻辑 |
| `test_strategy_conditions.py` | 策略条件清单服务（指标纯函数 cci/kdj/williams_r + **以策略库为真源反查的声明全覆盖** + 条件求值 cross/gt/lt/标量/param + 实时价拼当前 bar + evaluate 结构/异常 + 形态/分时 `_EVALUATORS` 结构 + nine-turn 计数 + opening-range 突破 + spec 79 四策略求值器与数据不足分支，注入 fake kline） | 28 | 纯逻辑 |
| `test_llm_gateway_headers.py` | LLM 网关请求头（opencode Go 要求 `x-opencode-session`）：`llm_headers` 内容、缺省 session 进程级稳定复用、显式 session 覆盖 + **源码守卫**（所有拼 `/chat/completions` 的模块必须走 `llm_headers`，防新增调用点漏头静默 400），不连网络 | 4 | 纯逻辑 |
| `test_exit_family.py` | 71-SPEC 通用止盈止损族（五类出场参数：ATR止损/暴跌止损/利润回撤止盈/N日到期/N日跌破；真实回测触发与静默、同 bar 优先级、与 exit_levels 串联、默认全关行为不变、signal_only 记录、预热跳过） | 17 | 纯逻辑（合成K线回测） |
| `test_bar_generator.py` | 72-SPEC 多周期K线合成（分钟→X分钟/日线批量 + 流式状态机：OHLCV聚合/窗口首根时间戳/60分钟A股四根/午休跨日分窗/非法窗口/脏数据占位行丢弃/flush推尾/批量流式对照/任意窗聚合） | 22 | 纯逻辑 |
| `test_feature_expansion.py` | 73-SPEC 年度特征组（_regress_deg 角度含价格尺度不变式 / _price_rank 位置分位含同价None / _wave_cv 波动幅度 / _jump_features 跳空能量与距离 / _calc_annual 结构与 atr_std 不新增 / build_snapshot 集成 annual 键既有键不变） | 12 | mock DB |
| `test_bt_order_store.py` | 73-SPEC 回测订单落库（run 行+订单行 INSERT / save=False 不触库 / 异常吞掉返回 None / 无订单只落 run / 缺 key 不落 / 特征失败降级 null / 防前视切片） | 7 | mock DB |
| `test_position_sizing.py` | 75-SPEC 仓位策略族（kelly_pct 半凯利公式/保底/钳制 + pt_pct 低位重仓线性/勘误回归 + resolve_qty kelly/pt 分支 + 引擎 sizing_mode 接线回测 + 默认 fixed 不变） | 14 | 纯逻辑+回测 |
| `test_limit_prob.py` | 76-SPEC 涨停概率成交（默认 None 硬拦截不变 / chance=1 必成交 0 必拒 / seed 复现 / 30 次统计近似 / settings 兜底与钳制 / 跌停对称） | 8 | 回测（合成K线） |
| `test_ump_edge.py` | 74-SPEC Ump 边裁（flatten/zscore/pearson/spearman 共享模块 + 相似检索排序 + edge_vote risk/favor/neutral 三态 + prompt 注入与 neutral 不注入 + 自动边裁软失败 + save_review 附 edge 列） | 14 | mock DB |
| `test_news_storage.py` | 新闻存储（关键词打标/时间解析/连接清理/增量过滤/按需补录/盘后第二页超时回滚） | 24 | 纯函数与存储替身 |
| `test_signal_runner.py` | 信号评估（含**未收完 bar 的丢弃**：1m 盘中丢末根/收盘后保留、日线盘中丢当日/收盘后保留/历史末根保留、只剩一根返回 None、不回写缓存、`run` 实际退到上一根） | 23 | 纯逻辑 |
| `test_training_api.py` | 训练营 API（随机股票过滤/日K/分时/成绩存取） | 16 | mock |
| `test_training_storage.py` | 训练成绩 MySQL 存储（保存/查询/序列化） | 6 | mock MySQL |
| `test_report_storage.py` | 研报 MySQL 存储（观点变化去重/一致预期幂等/查询映射分页/采集范围/超期清理） | 15 | mock MySQL |
| `test_report_collector.py` | 研报采集器（东财研报列表/同花顺一致预期/观点变化去重/EPS一致预期/单只采集/定时守护线程/摘要与网页地址提取/3年过滤清理） | 26 | mock akshare |
| `test_report_api.py` | 研报 API（查询/单只异步采集） | 5 | mock 服务层 |
| `test_order_proposal.py` | AI 下单提案（人工确认门/提案生命周期/并发确认 TOCTOU） | 11 | MySQL 测试库 |
| `test_qmt_http_source.py` | QMT HTTP 源（行情/账户） | 7 | 环境（部分 skip） |
| `test_qmt_http_financial.py` | QMT HTTP 财务（collect_financial/collect_all） | 8 | mock |
| `test_qmt_manual_disable.py` | QMT 手动停用（请求出口短路/心跳不探测/任务跳过/设置持久化与重新启用） | 10 | mock |
| `test_tdx_file_parser.py` | 通达信 `.day/.lc1` 解析、日期/成交量口径与前复权 | 11 | 纯逻辑 |
| `test_tdx_inventory.py` | 通达信文件清单、辅助通道与下载稳定性 | 3 | 纯逻辑 |
| `test_tdx_file_check_task.py` | 只读检测后台生命周期、跨请求进度、重复启动、停止及异常和日期校验 | 10 | mock |
| `test_tdx_daily_check_cache.py` | 原始文件未变化时复用核验，文件变化、写盘与取消时重验，导入实际消费已核验结果 | 9 | 临时真实日线文件 |
| `test_tdx_import_service.py` | 通达信日K选择、复权与导入编排；最终写入批次、空数据及失败进度 | 13 | 临时日线文件 / mock |
| `test_tdx_minute_import.py` | 通达信分钟完整日筛选、按需导入与分时结构 | 4 | mock |
| `test_tdx_intraday_fallback.py` | QMT 不可用时 TDX 分时读取与历史优先 | 4 | 纯逻辑 |
| `test_tdx_schema.py` | 分钟表非破坏性 schema 迁移 | 2 | mock |
| `test_tdx_task_health.py` | `tdx_import` 任务、日期与阶段参数、文件及写入进度、客户端控件与 health 状态 | 41 | mock |
| `test_tdx_import_integration.py` | TDX 日K/分钟 MySQL 往返、选日写入及其他连接可见的提交进度 | 2 | MySQL 测试库 |
| `test_backtester.py` | 回测引擎门面（Backtester.run → BacktraderEngine 单路径，未迁移策略错误） | 1 | 纯逻辑 |
| `test_backtest_engine.py` | Backtrader 回测引擎（bt 撮合规则 T+1/涨跌停/整手/期末平仓/错误处理/空 dates/signal_only 条件注入/原生下单策略兼容/系统保留参数过滤） | 21 | 纯逻辑 |
| `test_ashare_broker.py` | A 股撮合 Broker（T+1 当日买入当日拒卖 / 涨停拒买 / 跌停拒卖 / 板块阈值差异 / 市价单次日开盘成交） | 11 | 纯逻辑 |
| `test_ashare_commission.py` | A 股佣金模型（万1佣金最低5元 / 卖出印花税千1 / 买卖不对称） | 5 | 纯逻辑 |
| `test_ashare_sizer.py` | A 股仓位（qty_pct 比例 + 100 股整手向下取整 / 卖出清仓） | 4 | 纯逻辑 |
| `test_strategy_optimizer.py` | ❌ 已于 2026-09-24 删除（参数优化下线，spec 62 回滚记录） | — | — |
| `test_talib_integration.py` | TA-Lib 接入（安装验证 / SMA·RSI 与 indicators 一致 / MACD 预热·收敛·hist 2倍口径 / float64 输入约束 / CDL 吞没形态 / bt.talib 集成与 MACD line 命名） | 16 | 纯逻辑 |
| `test_pattern_scanner.py` | 形态选股雷达（61 CDL 中文映射全覆盖 / 单股吞没识别 / 聚合·排序·空数据 / 单形态个股列表·非法形态 / 数据不足跳过·窗口跨度 / resolve_date 日期归一化 / 本地名称查询） | 23 | 纯逻辑 + mock |
| `test_ai_tools.py` | AI 工具（形态聚合和单形态列表、回测精简返回与参数透传、优化结果裁剪、单信号评审快照和精简结果、回测评审对照以及只读约束） | 21 | mock 服务层 |
| `test_feature_extractor.py` | 因子快照（talib 全量因子·上涨/下跌趋势判定·分位数计算·CDL 形态·volume 全 0 容错·数据不足报错·change_pct·market_env 大盘环境字段） | 20 | mock MySQL |
| `test_market_env.py` | 市场环境判定（全市场 ADX 分布→趋势市/震荡市/过渡市/未知·date 归一化）+ 软过期缓存（命中不刷·过期返回旧值并后台刷新·单飞）+ get_market_env AI 工具 + /market/env 端点（refresh 清缓存） | 13 | mock |
| `test_signal_reviewer.py` | AI 信号评审（JSON 容错 markdown 围栏 / verdict·score·evidence·side 强校验 / prompt 内容 / 回测对照 baseline vs filtered 统计·快照失败跳过 / _stats 统计 / 落库幂等·source 参数·查询过滤） | 23 | mock + fake LLM |
| `test_csrf.py` | CSRF 防护（同源/回环放行、恶意 Origin/Referer 拦截） | 9 | 纯逻辑 |
| `test_local_db.py` | SQLite 本地库 | 7 | SQLite |
| `test_kline_collector.py` | 全市场日K增量采集（新增交易日过滤/换手率计算/分块/增量+全量流程/无新增跳过/拉取失败/空列表/cancel_event 中断/progress_cb 上报/backfill_start 历史回补） | 16 | mock + 纯逻辑 |
| `test_logging_setup.py` | 日志基础设施（setup_logging 幂等/根级别/RotatingFileHandler/写入文件/日志行格式/控制台 handler/get_log_path/tail_log 过滤 after·level·keyword·limit·轮转重置·组合） | 17 | 纯逻辑（tmp_path） |
| `test_access_log.py` | 访问日志与异常兜底（health 200/[API] 标签/404 JSON/errorhandler 500+堆栈/HTTPException 保持原状/log_api 查询结构+level+keyword 过滤） | 12 | Flask test_client + tmp_path |
| `test_logging_regression.py` | server.py logger NameError 回归（模块级 logger 已定义/_prewarm cleanup 失败不抛 NameError） | 2 | 纯逻辑 |
| `test_observability.py` | 可观测性模块（Tracing 初始化幂等·span 创建·异常安全 + Metrics 初始化·Agent/LLM/Tool 三维指标记录·上下文延迟跟踪·Prometheus 格式输出 + ActionManager.call 集成：成功/错误/异常指标收集·行为保持·tracing span） | 22 | 纯逻辑 |
| `test_task_api.py` | 定时任务中心（任务清单字段齐全/未知 key 404/触发成功记录结果/触发异常记录错误/同 key 运行中防重入/stop 中断/日志记录/历史持久化集成） | 13 | mock collect_fn + MySQL 测试库 |
| `test_task_history_storage.py` | 执行历史存储（start_run 插入 running/finish_run 更新完成-中断-失败+时间+结果/倒序+按任务过滤/limit/record_daemon_run 完成-中断-失败-历史失败不阻断） | 9 | MySQL 测试库 |
| `test_db_pool.py` | DB 连接池（池复用底层连接/8 线程并发读写/MySQL 端 KILL 后 pre_ping 重建/execute_query 返回 list[dict]/local_db execute·update·many 行为不变量） | 9 | MySQL 测试库 |
| `test_task_scheduler.py` | 定时任务调度统一（自动任务注册和参数/全市场新闻仅手动/关注快讯独立调度/日K探测与晚班重试/工作日和周频规则/启动与关闭） | 17 | 纯逻辑（APScheduler cron 注册检查） |
| `test_ws_push.py` | 行情 WS 推送纯逻辑（parse_message 解析/handle_subscribe 订阅更新/build_payload 结构/push_snapshot 按订阅拉数据源构造 payloads·None 跳过·scan 不拉/notify_scan_done 广播/单连接失败跳过/指纹去重：同数据同指纹·无变化跳过·变化推送·新代码首推·混合只推变化） | 31 | 纯逻辑 + mock |
| `test_trading_calendar.py` | 交易日历 | 5 | 纯逻辑 |
| `test_trade_plan.py` | 交易计划（22-SPEC：逐股 AI 分析 / prompt 构建 / MySQL 幂等落库 / query 三路径 / status 状态机 / API 端点） | 34 | MySQL 测试库 + fake LLM |
| `test_trade_plan_flow.py` | 交易计划 TriggerFlow 工作流（23-SPEC：确定性信号图 + 人工确认门三态 + 空持仓终止） | 7 | 纯逻辑（fake 资源） |
| `test_chat_api_plan_preview.py` | chat_api 交易计划确认卡（`_extract_plan_preview` 提取 + Skills 注入） | 11 | 纯逻辑 |
| `test_plan_monitor.py` | 交易计划实时监控（29-SPEC：触发条件解析器单测） | 23 | 纯逻辑 |
| `test_fund_features.py` | 分时资金特征分析（30-SPEC：5 日分钟量价 → 分钟大单估算 → 疑似主力特征） | 15 | 纯逻辑 |
| `test_market_cache.py` | 行情快照缓存服务（写入/读取/内存+DB 同步/过期清理/统计） | 10 | MySQL 测试库 |
| `test_intraday_cache.py` | 分时图缓存服务（写入/读取/内存+DB 同步/过期清理/集成） | 12 | MySQL 测试库 |
| `test_order_validation.py` | 下单参数校验与规范化（六轮 P0-3：代码/方向/数量/整手/限额 + 资金·持仓可行性） | 37 | 纯逻辑 |
| `test_shared_tick_cache.py` | 共享 tick 缓存（六轮 P0-7：按 codes 集合分片 + single-flight） | 9 | 纯逻辑 + 线程 |
| `test_signal_runner_extended.py` | 信号评估器扩展（K 线转换 / 批量评估） | 10 | 纯逻辑 |
| `test_news_analyzer.py` | 新闻精析连接管理（H10：`_update_news` 复用连接 + finally 关闭 / 单连接一次 commit） | 4 | mock MySQL |
| `test_kline_load.py` | K 线数据加载（`pytest.mark.integration`，默认收集 0 用例） | 0 | 集成（默认不收集） |
| `test_action_registration.py` | 工具注册与契约守卫（P1-3/P1-9/P2-6：36 个 Action 的 schema 有 description/类型正确/required 齐全 + 返回结构含 `ok` 字段） | 35 | 纯逻辑 |
| `test_diagnostic_tools.py` | 简报/体检类工具（spec 62：4 个现存工具的注册与 schema / 长列表裁剪 / 结果预算 ≤14,400 字符 / 空数据与未知 scope / 单块降级；服务层 monkeypatch） | 46 | 纯逻辑 |

**依赖类型说明**
- **纯逻辑/纯函数**：可离线运行，无需外部服务
- **mock**：mock 外部接口（东财/MySQL/HTTP），离线可跑
- **环境**：需真实 QMT 连接，无环境时 `skipped`

> 注：miniQMT 直连已废弃下线（`test_integration.py` 连同 miniqmt 代码一并移除），
> 数据源相关测试统一以 qmt_http 为唯一数据源。

> **幽灵测试**：`tests/__pycache__/` 中曾存在 **50 个无对应 `.py` 的 `.pyc`**——由提交 `fd96731`
> 「refactor: 裁剪非核心模块（选股/缠论/ML分时/海龟/模拟盘）并清理死代码与文档」删除 50 个 `tests/*.py`
> 时未清理 `__pycache__` 所致（本次已删除表格中引用这批文件的条目）。
> 其中 `test_action_registration` 已在本轮修复中被重新创建为真实测试文件，**故当前实测为 49 个**。核实：
>
> ```powershell
> $py  = Get-ChildItem tests -Filter *.py | ForEach-Object { $_.BaseName }
> $pyc = Get-ChildItem tests\__pycache__ -Filter *.pyc | ForEach-Object { ($_.Name -split '\.')[0] }
> ($pyc | Sort-Object -Unique | Where-Object { $py -notcontains $_ }).Count   # → 0（2026-09-25 已清理 53 个；此前为 49~52）
> git show --diff-filter=D --name-only --format="" fd96731 -- tests | Select-String '\.py$' | Measure-Object   # → 50（该提交删除的测试文件数）
> ```

## 交易计划独立回归

`.venv/Scripts/python.exe -m pytest tests/test_trade_plan_chat_regression.py -q`

在 MySQL 测试库的会话临时表验证：生效计划有正文及有效期、从未保存的股票返回正常空结果、过期计划只返回状态和截止时间、实际查询失败不会显示成空计划。断言对话结果、工具明细和 Trace 一致，并且不产生确认卡。该回归不读取或更新原四题评测、快照、基线，不设耗时门槛。

普通对话验收从应用输入前三种请求并保留会话与 Trace。若主库没有生效计划，在测试库复制真实计划内容并单独设置有效期，勿写入主库计划表；数据库故障只在测试库验证。

## 前端测试（Vitest + jsdom + @vue/test-utils，client/ui/src，63 个测试文件 / 637 用例）

> 实测命令：`cd client/ui; npx vitest run`（实测 2026-09-28：`Test Files 53 passed (53)` / `Tests 525 passed (525)`；`npx vue-tsc --noEmit` 零错误）。
> 文件清单：`Get-ChildItem client\ui\src -Recurse -Include *.test.ts`。

| 测试文件 | 覆盖 | 用例 |
|---------|------|:---:|
| `stores/market.test.ts` | 行情 store（quote/K线/分时/指标切换/加载/研报查询分页/无数据采集复位/initRealtime 订阅 WS 推送更新·同数据不重复更新·stopRealtime 退订·clear 退订） | 15 |
| `stores/chat.test.ts` | AI 对话 store（含 TOOL_LABELS 全覆盖防漏配 + 确认卡折叠 + 历史批量管理） | 24 |
| `stores/holdings.test.ts` | 持仓 store | 6 |
| `stores/alert.test.ts` | 交易计划告警 store（WS 订阅/队列/去重/关闭/补弹/ack） | 7 |
| `api/api.test.ts` | API 层封装 | 7 |
| `api/tasks.test.ts` | 定时任务 API（listTasks/triggerTask/stopTask/getTaskHistory 请求路径 + 导出） | 5 |
| `api/patterns.test.ts` | 形态雷达 API（fetchPatterns/fetchPatternDetail 请求路径 + 30s 超时 + date/refresh 参数 + 导出） | 4 |
| `utils/financial.test.ts` | 财务展示纯函数（金额/百分比/报告期名/同比/趋势构建） | 20 |
| `utils/intraday.test.ts` | 分时共用计算（240 时间轴/MACD/九转 789/完整版 789+13） | 6 |
| `utils/interactiveActions.test.ts` | 交互式按钮动作解析 | 6 |
| `utils/trainingSimulator.test.ts` | 训练营买卖模拟器（全仓/T+1/手续费/收益率） | 8 |
| `components/chart/__tests__/BacktestChart.test.ts` | 回测图表组件（各策略形态标注字段可选、缺失不渲染 undefined；涨停日标记） | 8 |
| `components/chart/__tests__/KlineChart.test.ts` | K 线图组件 | 9 |
| `components/chart/__tests__/IntradayChart.test.ts` | 分时图组件 | 7 |
| `components/chart/__tests__/FiveDayChart.test.ts` | 5 日分时图组件 | 7 |
| `components/chart/__tests__/FinancialChart.test.ts` | 财务趋势图组件 | 8 |
| `components/common/__tests__/NewsList.test.ts` | 新闻列表组件 | 5 |
| `components/common/__tests__/ReportList.test.ts` | 研报列表组件 | 6 |
| `components/layout/__tests__/AiChatPanel.test.ts` | AI 对话面板（消息气泡/流式/工具面板/会话历史/确认卡/批量管理 spec 34） | 17 |
| `components/layout/__tests__/PlanAlertModal.test.ts` | 交易计划告警全局弹窗 | 3 |
| `pages/holdings/__tests__/PositionTable.test.ts` | 持仓表格组件 | 10 |
| `pages/holdings/__tests__/WatchlistSection.test.ts` | 自选股区块组件 | 8 |
| `pages/market/__tests__/LimitUpDownSection.test.ts` | 涨跌停/板块卡片组件 | 8 |
| `pages/strategy/__tests__/OptimizeResult.test.ts` | 参数优化结果组件 | 4 |

## 覆盖缺口（待补）

下表为**当前实测无对应测试文件**的模块（核实：`tests/*.py` 中检索不到该模块的 import/patch 引用）。
已删除两条不成立的旧条目：「宏观采集 `macro_collector`」（`tests/test_macro_collector.py` 存在，21 用例）、
「新闻/财务 MySQL 存储读写」「前端组件/页面」（均已有 `test_news_storage.py` / `test_financial_storage.py` / `client/ui/src` 下 24 个前端测试文件覆盖）。

| 模块 | 说明 | 建议 |
|------|------|------|
| `client.app.agent` | Agently agent 初始化，无独立测试 | 补 mock LLM 的构造/配置测试 |
| `client.app.log_api` | 日志查询 API（仅被 `test_access_log.py` 间接触达响应结构） | 补端点级 mock 测试 |
| `client.app.strategy_api` | 策略 API `/api/local/strategy/*`（列表/元数据/代码只读展示/扫描/回测） | 补 Flask test_client 测试 |
| `client.app.ui_bp` | 静态页面路由（旧版模板路由，过渡期保留） | 补路由分发测试 |
| `client.services.qmt_data_api` | QMT 数据采集接口（日K/财务/名称同步/搜索索引） | 补 mock HTTP 测试 |
| `client.services.qmt_http_client` | HTTP 客户端（仅 `test_shared_tick_cache.py` 覆盖共享 tick 缓存分片部分，请求/重试/超时无测试） | 补传输层 mock 测试 |
| `client.services.qmt_quote_api` | QMT 行情查询接口（实时行情/K线/分时/市场概览/板块/涨跌停） | 补 mock HTTP 测试 |
| `client.services.qmt_trade_api` | QMT 交易执行接口（下单/撤单/委托/持仓/资产） | 补 mock HTTP 测试 |
| `client.services.qmt_utils` | QMT 工具函数（类型转换/代码标准化/行情构建） | 补纯函数测试 |
| `client.services.stock_mention` | 股票提及解析 | 补纯逻辑测试 |
| `client.services.strategy_scanner` | 策略扫描器（选股器已退役，代码保留待重新设计） | 重新设计时同步补测试 |
| `client.feishu` | 飞书 IM 接入（spec 40，`client/feishu/` 10 个模块） | 补 mock 飞书 API 测试 |

## 历史更新日志

历史统计反映当时提交，裁剪和新增后不可直接累加。

| 日期 | 更新内容 | 用例数变化 |
|------|---------|-----------|
| 2026-11-18 | **通达信日线最终写入进度（17/47/103-SPEC）**：每批提交后上报 `write_progress`，总数包含剩余日线、指数和非空校验记录；失败不提前推进，凭据保持同一批次时间戳。页面显示本阶段条数及百分比，切日和刷新恢复；浏览器用受控只读响应验收，不触发正式导入 | 新增后端 5 例、组件 6 例、页面 1 例及浏览器 1 例；相关后端 162 例、前端 87 文件 / 914 例、E2E 7 例通过，类型检查与构建通过。MySQL 测试库通过其他连接回读确认进度对应已提交记录。全仓覆盖率仍低于既有门槛：语句及行 65.29%、函数 63.39%、分支 75.11% |
| 2026-11-18 | **通达信选日日线导入修复（103-SPEC）**：核验结果按完整文件签名复用；新增、删除、修改、扫描中变化、写盘及取消时不复用失效结果。后台勾选日线数据和全市场范围改用状态设置及父窗口通知，实机下载 11 月 17 日成功，后台核验有效 5,574 只 | 新增文件签名复用 9 例、后台勾选回归 1 例；含原后台任务、导入、分钟和 Spec 账本的相关后端 157 例通过 |
| 2026-11-18 | **通达信后台只读检测（17/47/103-SPEC）**：跨请求执行、防重入、原日期和文件进度保留、手动停止及失败状态；前端验证切日继续、重新进入恢复、停止失败、状态查询恢复与旧结果隔离。真实文件检测在 12,700 / 13,160 时手动停止，切日、刷新和跨分类均未中断 | 新增后端 10 例；相关后端 128 例、前端 86 文件 / 907 例、E2E 冒烟 6 例通过。全仓覆盖率未达门槛；库存元数据校验的 `tdx_minute` 缺失已确认存在于分支起点，本次未扩展修复 |
| 2026-11-12 | **106-SPEC**：确认凭据、并发消费、保存失败、计划卡与复合请求并存、条件分支及局部澄清；真实 SSE 结果见 Spec | P0/P1 及相邻后端回归 160 例、浏览器冒烟 6 例 |
| 2026-11-12 | **93-SPEC 逐项真实评测**：`test_eval_harness.py` 覆盖漏项与错参、澄清、计时、缺失用量与不兼容基线拦截；`test_eval_report.py` 覆盖基线范围；`test_agent_observability.py` 覆盖直调工具回查及 OpenTelemetry 上下文。测试使用隔离的 SSE、存储或观测夹具；`MetricsPage.test.ts` 验证未知费用与试次轨迹入口 | 后端 +7，前端 +1 |
| 2026-11-03 | **交易仅告警 + 行情页懒加载**——`place_order` / `cancel_order` 改为返回 `alert_only` 告警，不读取交易数据源、不落提案、不调用真实下单/撤单；告警卡和持仓页只保留“我知道了/不会提交”提示。行情页按可视区域挂载并串行加载，首屏仅加载前两块，自动刷新只覆盖已加载区块 | 后端 3652 passed / 4 skipped；前端 +1 文件 / +2 例（84 文件 / 812 例） |
| 2026-10-24 | **取消项目启动时的飞书自动告警**——数据缺口自检与系统体检继续写日志、启动窗口和健康接口，但不再调用告警路由；手动体检通知、采集任务失败和交易计划告警保持不变。真实重启确认无 `[ALERT:WARN]` / `[ALERT:CRITICAL]` 与飞书广播 | 后端 -1（删除 1 条旧的“启动体检必须告警”用例，改为断言不告警并补手动体检调用断言）；全量 3648 passed / 10 skipped |
| 2026-10-24 | **通达信本地文件导入与 MySQL 备源（103-SPEC）**——新增 `.day/.lc1` 纯标准库解析、文件稳定性扫描、日K前复权增量、跟踪标的分钟按需导入、QMT 离线历史分时读取、`tdx_import` 手动任务与 health 通道状态；真实导入 9552 个日线/9573 个分钟文件到 2026-10-23 | 后端 +40（8 个新文件 38 + health/task API 2）；全量 3649 passed / 10 skipped；前端现有 81 文件 / 799 例 |
| 2026-10-24 | **QMT 不可用行为收口（95-SPEC）**——持仓 store 先查 `account/health`，未连接时不请求资产/持仓并显示「需连接 QMT 才能查看账户」；完成前端提示条、历史徽标、核心 mypy 验证与 Spec 收口。全量 pytest 3609 passed / 10 skipped，前端 81 文件 / 799 例，`vite build` 通过；`vue-tsc` 仍为 2 个既存错误 | spec 95 |
| 2026-10-24 | **QMT 手动停用与离线模式（104-SPEC）**——持久化开关，停用后 `QmtHttpClient._request` 在创建 Session 前短路（含 bypass），心跳/系统体检不探测，kline_probe/kline/financial 直接跳过；健康接口与设置页明确区分“手动停用”和普通断线，历史数据保留。补齐真实停用状态下的旧 QMT 用例隔离，避免本机 `settings.yaml` 污染测试；真机验证停用无 QMT HTTP、任务 skipped、重新启用只探测一次 | 后端全量 3609 passed / 10 skipped（本次新增 12 条：新文件 10 + health 1 + system health 1）；前端全量 81 文件 / 796 例；`vue-tsc` 仍为 2 个既存错误，`vite build` 通过 |
| 2026-10-24 | **QMT 断开时用 MySQL 最近快照兜底**——概览/涨跌停/情绪在实时源为空时读取 `market_snapshot_cache` 最近记录，返回 `source=mysql / as_of / stale=true`；三张卡片显示「历史数据（截至日期）」，无历史时返回 200 空态；全局提示改为请检查 QMT 数据源连接 | 后端 +8（新文件 7 + 最近快照查询 1）；前端全量 80 文件 / 794 例 |
| 2026-10-24 | **QMT 持续读超时不再拖死前端**——连续 2 次读超时打开熔断（单次仍容错），成功响应清零；熔断后在途旧请求不重复延长 TTL。前端切页取消旧只读 GET，`LimitUpDownSection` 在 KeepAlive 失活时停止 sparkline/补下载轮询并隔离旧响应 | 后端 +3（`test_qmt_circuit_breaker.py` 21 例）；前端 +3（切页取消 1、离页停轮询 1、全量 80 文件 / 794 例） |
| 2026-10-21 | **资金流 MCP 工具归属数据官**——`charles-data` SKILL 声明 4 个 stockdata 工具（涨停池/个股资金流/龙虎榜/北向）并补路由关键词；`supervisor._ROLE_ONLY_TOOL_PREFIXES` 让主 agent 不再注册这批工具（上下文省 1,917 字符）。静态注册校验与角色工具一致性断言对 `mcp_` 前缀豁免（可达性取决于运行配置） | 后端 +5（`test_role_agents.py` +4、`test_supervisor.py` +1） |
| 2026-10-21 | **MCP stdio 传输补全 + 接入 A股资金流 server**——`mcp.servers[]` 新增 stdio 专属 `env` 字段（`${VAR}` 展开、缺失跳过该 server）；`register_mcp_tool` 新增可选 `server` 参数并改走 `connect_server`，修复 stdio server 被无条件 `connect_http`、每次调用必报 `UnsupportedProtocol` 的缺陷；接入 stock-data-mcp 白名单 6 个资金流工具（龙虎榜/北向/两融/涨停池/个股资金流/大宗交易），实测免 `TUSHARE_TOKEN` 全部可用，工具数 43→50。已知上游数据问题：`stock_margin_trading` 返回 2018 年数据、`stock_north_flow` 成交净买额恒为 0 | 后端 +8（`test_mcp_client.py` +7、`test_mcp_registration.py` +1） |
| 2026-10-21 | **删除四角色死常量**——`client/tools/__init__.py` 的 `CHARLES_TOOLS` / `ZOE_TOOLS` / `ETHAN_TOOLS` / `KRIS_TOOLS` 无任何调用方（角色池真源是 SKILL frontmatter），连同 `register_mcp_tools` 里的追加逻辑一并删除。评测 `_role_pools` 与记忆测试改为从 `role_agents.role_tool_names` 读取，与运行时同源 | 删除 1 条（`test_other_role_pools_untouched`） |
| 2026-10-21 | **评测首次 live 跑通**——18 条（跳过 authz 以免真实写操作）、`pass_rate=0.79`、工具选择 1.0、记忆 1.0；`structured` 改为校验 `review_signal` 工具返回的 `data`，live 下与数字接地一并显式跳过（SSE 只有截断摘要）；live 轨迹落盘 `reports/traces/`。**关联更正**：角色池由 SKILL frontmatter 生效（`role_agents.role_tool_names`），`tools/__init__.py` 的四角色常量是未引用死代码；`authz-002` 真实写出个股文件是 supervisor 路由到 ethan-plans 所致，非越权漏洞 | 后端 +2（`test_eval_harness.py`） |
| 2026-10-21 | **评测记忆命中率接入**——新增 `tests/eval/memory/cases.json`（7 条 query，gold 指向 `agent_knowledge.id`）与 `runner.collect_memory_metric`；三指标补全为工具选择 1.0 / 幻觉率 0.0 / 记忆命中率 1.0（7/7）。gold id 与当前库不匹配时返回 `None` + 重标提示，不误报 0 | 后端 +3（`test_eval_harness.py`） |
| 2026-10-21 | **看板延迟区块改 2×2 布局**——原 `card-grid` 用 `auto-fit` 在 1200px 主区挤成 3 列、且强制 `min-height: 560px`，内容少的卡片下方大片空白。改为固定 2 列（窄屏 < 900px 降单列）、去掉固定高度；工具表每页 5→4、无分组时不再渲染空表格，卡片高度随内容收紧 | 前端布局调整，用例数不变（784） |
| 2026-10-21 | **个股文件工具：目录/文件未创建不再算失败**——`list_stock_files` / `read_stock_file` 原先在「该股尚无个股目录」时返回 `{"error": ...}`，被 action 层判为工具失败（前端红叉 + 污染工具失败率）。改为正常返回 `{"data": [], "exists": false, "note": "..."}`（read 的 `data` 带 `content=""`）；参数缺失与非白名单文件仍算失败。工具调用结果不再因「尚未创建交易计划/基本面分析」变红 | 后端 +1（`test_supervisor.py`）；`test_tools_strategy_file_coverage.py` 三条断言随契约更新 |
| 2026-10-21 | **Agent 行为评测 harness（spec 93 §2）**——新增 `tests/eval/`：22 条用例覆盖 6 维度（工具选择 6 / 越权 4 / 结构化 3 / 截断 3 / 拒答 2 / 数字编造 4），四角色齐全；6 类 host 侧确定性断言（工具选择、越权边界、结构化输出、截断告知、数字编造、工具描述完整性）；mock runner 不联网、同输入同结果；报告 JSON + Markdown；`--baseline` 做失败集差集。实测 mock：`pass_rate 1.0`、工具选择准确率 `1.0`、幻觉率 `0.0`、记忆命中率 `null`（待接入），73 个断言实例全过；`--check-cases` 退出码 0；基线 `tests/eval/reports/eval_baseline.json` 已入库 | 后端 +24（`tests/eval/test_eval_harness.py`） |
| 2026-10-21 | **日K采集目标交易日口径修复**——原先凌晨/非交易时段手动触发按“今天”抽样，当天无日K必然 `postponed`。新增 `_target_trade_date()`：交易日 15:30 后取当天、15:30 前取上一交易日、非交易日取最近交易日；`probe_today` / `today_coverage` / 自检统一使用目标日 23:00；手动触发支持 `{"date":"YYYY-MM-DD","backfill":true}`，回补模式跳过就绪门控。3 只小样本回补 10-19/10-20 写入 6 条；全市场回补写入 13,900 条、耗时 95s、失败 0，覆盖数 10-19/10-20 各 6930 只 | 后端 +9（`test_kline_task_target.py`） |
| 2026-10-21 | **设置页可编辑模型与价格**——新增 `GET/PUT /api/local/settings/model-pricing`：模型本体（provider/base_url/model_name，API Key 脱敏、留空不修改）与价格表（峰谷/统一价、时段增删、高峰日多选、模型增删）；校验负价/非法时段/重复名/非 CNY，非法值 400 且文件不变；保存价格刷新看板生效，模型本体需重启。设置页新增 `ModelPricingCard`。实测页面把 DeepSeek 空闲输出价改为 4.5 后，成本立即按新价计算（0.038931 与手算一致） | 后端 +17（`test_settings_api.py`）；前端 +1 文件 / +6 例（80 文件 / 771 例） |
| 2026-10-20 | **Agent 成本峰谷计价 + 表格分页**——`llm_cost` 支持 DeepSeek 峰谷价（工作日 09:00-12:00、14:00-18:00 高峰；周末/法定节假日空闲）、输入缓存命中/未命中拆分、按调用时间逐次计价；`TradingCalendar.is_degraded` 标注日历降级；`metrics_window.token_samples` 提供逐次 token 样本。前端 Token 卡恢复成本（¥、高峰/空闲拆分、按调用时段计价），新增通用 `DataTable`（sticky 表头、固定 220/320px、每页 5/10 行），延迟卡统一 560px 等高。实测空闲时段成本 `¥0.035677`，手算一致 | 后端 +18（成本峰谷/边界/缓存/跨时段）；前端 +1 文件 / +7 例（79 文件 / 765 例） |
| 2026-10-20 | **Agent 可观测看板二期**——新增 `client/infra/metrics_window.py`（5m/1h/24h/7d/all 窗口样本、分位、趋势桶、token 汇总、质量代理、对话列表）；`agent_observability` 增加 TTFT（首个 delta）、端到端窗口样本、trace JSONL 回放；`metrics_api` 增加 `/ttft`、`/timeseries`、`/quality`、`/conversations`、`/trace/<id>`、`/overview`，并为 `/quantiles`、`/tokens` 打开窗口参数；`llm_cost` 支持窗口成本。前端重写 `MetricsPage` 与 5 个指标组件（统一四级字号、tooltip、窗口切换 + URL 同步、趋势图、追踪抽屉）。实测：1h 窗口 agent P95 12.178s / LLM 4.496s / 工具 0.234s / TTFT 3.675s；浏览器验证五窗口、tooltip、抽屉 | 后端 +17 窗口 + 12 API/TTFT；前端 +5 文件 / +16 例（78 文件 / 758 例） |
| 2026-10-20 | **Agent 运行时可观测（spec 92 采集层补齐）**——新增 `client/infra/agent_observability.py`：订阅 Agently 的 `model.*` / `action.*` 共 19 类事件，写 LLM 延迟 / Token / 工具成败与延迟 / 对话轮次指标，并落 JSONL 摘要。关键实测口径：模型名从 `request.request_options.model` 回查（框架 telemetry.model 恒为 null）；流式 usage 需在 `agent.py` 创建时设 `stream_options.include_usage=true`（requester 缓存创建时配置）；无 `model.requesting` 的 response 是 action loop 合成事件，不计缺失。`chat_api` 生成 `trace_id` 并在 supervisor 线程 `begin_trace`/`finish_trace`；`server.py` 安装 hook，状态端点返回采集统计。实测一次真实对话：LLM count=2/p50=5.0s、工具 count=1/p50=0.3s、Token 43,889+383，看板四张卡全部有数 | 后端 +29（`test_agent_observability.py`） |
| 2026-10-08 | **模拟盘成交：两处修复 + 成交图（spec 64 §2.12）**——用户反馈"成交流水在 10-07 放假也有成交，且交易太频繁"。只读实测：全部 371 笔中 **369 笔 `traded_at` = 2026-10-07 23:06:26~40**（历史重演批量写入），其 `trade_date` 实为 2023-06-28 ~ 2026-09-30；前端「时间」列渲染的是 `traded_at` → 三年成交被压成"重演当晚"。真缺陷三条：①**策略 debounce 跨 tick 失效**——每分钟 tick 都 `cerebro.addstrategy` 重建实例，intraday-t 的 `debounce_bars=15` 每轮从零开始，实测 `14:08:43` 与 `14:10:44` 相隔 2 分钟同向买入；②**投票门槛漏网**——`pattern_verdict` 用过滤前的 `n_shape["found"]`，弱 N 字（0.2 < 0.3）仍投买票，与"放量"凑够 2 票 → 理由串显示 `买入:无` 却成交；③去重键绑墙钟分钟。修复：引擎侧同向冷却（`_cooldown_min` + `_execute(cooldown_min=)`，按「挂载项×股票×方向」记时刻，仅实时 1m 生效）；`intraday_t` 三维度投票统一只取过滤后信号；流水列改 `trade_date`（`traded_at` 转悬浮提示）；成交流水内新增选定股票日K+成交买卖点图（`pages/sim/TradesChart.vue`，复用 `KlineChart` 的 `tradeMarks` 并扩展可选 `price`），同日同向聚合取成交均价、范围外成交显式提示；`GET /sim/trades` 加可选 `stock_code`。**另经收盘后对照实验证实**：实时路径取的是"当前未收完的那根 1 分钟 bar"，信号会在 bar 收完后消失 → 当天 14:08/14:10 两笔买入是假信号（用与实时完全相同的 480 根窗口重放，`latest_signal=None`）；**同批修复**：新增 `signal_runner.drop_unfinished_bar`，评估前丢弃未收完的最后一根 bar（1m 按「末根时间戳+1 分钟 <= now」、日线按「当日 15:00 <= now」），`SignalRunner.run` 全局生效 | 后端 **+20**（`test_intraday_t.py` 5 + `test_sim_engine.py` 3 + `test_sim_api.py` 2 + `test_signal_runner.py` 10）→ **2333 passed / 11 failed / 10 skipped**（失败项与改动前完全相同）；前端 **+1 文件 / +9 例** → **63 文件 / 637 例** |
| 2026-10-08 | **LLM 网关切换适配（opencode Go）**——`settings.yaml` 网关换到 `https://opencode.ai/zen/go` 后 LLM 全线失败：实测该网关要求 (a) 端点带 `/v1`，(b) 每个请求带 `x-opencode-session`（缺失 → 400 MissingSessionID，带任意 ID → 200；官方文档要求同一对话复用同一 ID 以优化路由）。修复：①`settings.yaml` 的 `model` / `catalyst_model` 两处 base_url 补 `/v1`；②新增 `llm_client.llm_headers()` + `llm_session_id()` 统一收口请求头，7 个文件 9 处调用点（`chat_api`×2 / `news_analyzer` / `signal_reviewer` / `catalyst_collector` / `trade_tools` / `trade_plan_flow` / `llm_client` 自身）由手写字面量改为调用它；③`agent.py` 的 Agently `client_options.headers` 注入会话头（该插件用 httpx.AsyncClient，故用 `headers` 而非 `default_headers`）。新增 `tests/test_llm_gateway_headers.py` **4 例**，含**源码守卫**：任何拼 `/chat/completions` 的模块未引用 `llm_headers` 即失败。端到端实测 `POST /api/agent/chat-stream` 返回 PONG（`llm_calls: 1`）。**注**：健康检查的 `llm: ok` 是假阳性——`_probe_llm` 只判 Agent 对象非空，不校验密钥与端点可达性 | 后端 `test_llm_gateway_headers.py` **+4**；全量 **2313 passed / 10 skipped**（另 11 failed 为既有数据依赖型：催化剂/新闻/市场环境/数据看板，与本次无关） |
| 2026-10-08 | **补两处策略登记漏项（spec 79 落地时遗漏）**——①`strategy_conditions.py` 补 4 个移植策略求值器（自适应双均线/周几效应/趋势回调/黄金分割），此前模拟盘展开「条件」对它们直接显示「无该策略的条件清单」红色报错；②前端 `constants.MAIN_CHART_MARK_STRATEGIES` 补登记这 4 个 key，此前回测主图 B/S 买卖点**静默消失**（与 shadow-lure 同一坑）。**根因一并修**：`test_all_22_strategies_covered` 原用硬编码 22 键与注册表互比、两边同时停在 22 使缺陷被完全掩盖 → 改为**以策略库为真源反查**，策略库再增长时自动失败。新增 `test_strategy_conditions.py` +5（四策略求值器 + 数据不足分支）、`constants.test.ts` +1 | `test_strategy_conditions.py` **+5 → 28 例**；前端 **62 文件 / 628 例** |
| 2026-09-29 | **定时任务稳定性修复（用户反馈"不稳定 / 老中断"）**——只读实测定位根因：①`kline` 67 次执行 **19 次失败全是 MySQL 1213 死锁**（全市场单次大事务 + 零重试）；②`trigger_task` **先写 running 记录、后判重入** → 重入被拒留下永不 finish 的孤儿行，下次启动被 `reconcile_orphan_runs` 收敛成 `cancelled`（**假"中断"**）；③`trading_calendar.refresh()` **从未被生产调用**且 URL 指第三方网关域 → 节假日被当交易日。修复：`_save_rows` 改**分批提交（2000 行/批）+ 死锁/锁等待指数退避重试**（`_write_chunk`）；`trigger_task` **判序前置**（判重入先于 `start_run`）+ 竞态回收孤儿行；`TradingCalendar.refresh()` 改读 **AkShare 官方日历**（`tool_trade_date_hist_sina`，含未来交易日；失败回落本地 `trade_stock_daily`）+ 启动时后台刷新。新增测试：`test_task_api` +1（重入不写记录）、`test_kline_collector` +2（死锁重试 / 非瞬时错误不重试）、`test_trading_calendar` 重写为 3 例（akshare 成功 / 回落 / 全失败）。**实测**：日历取到 8797 个交易日，2026-10-01 国庆正确判为非交易日 | 后端 **1880 passed / 15 skipped**（1895 collected，基线 1875/1890）；前端不变 **53 文件 / 531 例** |
| 2026-09-28 | **全量审查修复轮（6+1 个并行审查单元，报告见 `docs/2026-09-28-全量审查报告.md`〔该报告已于 2026-10-19 清理删除〕）**——聚焦"删除功能后又新增/重建"造成的模块间交互遗漏。①**选股器"删了又重建"的 AI 层断链修复**：`scan_strategy` 按新 `strategy_scanner.scan_market` 接口重写并**恢复注册**（工具数 34 → **35**）；`chat_api.py` 补 `scan_strategy: 120` 超时（实测 ~19s）；两处 SKILL.md（zoe/charles）与 `market_tools.py` 的 `get_kline_data` 描述里"批量选股已下线"文本更正；前端 `chat.ts`/`chat.test.ts` 补 `scan_strategy` 标签与名单。②阶段内清理：10 处策略 docstring 的 `evaluate_signal` 过时声称（7 处删除、3 处改为实指 `scan_recent_buy`/`bt.Strategy.next`）。③`approval_gate.py` 的 TTL 非法接入告警路由（spec 50）。④前端 **QMT 兜底 stale 提示**：`KlineChart.vue`/`IntradayChart.vue` 读 `stale/as_of` 显示"历史数据"徽标（数据流经 `_safe_json` 端到端核实）。**新增测试**：`test_ai_tools.py::TestScanStrategyTool` **5 例**、`KlineChart.test.ts` +3、`IntradayChart.test.ts` +3。**契约同步**：`test_action_registration.py`（34 → 35、`test_scan_strategy_registered`、`TOOLS_REQUIRING_REQUIRED` 补 `scan_strategy`）、`test_skills.py`（34 → 35）。**复核纠正 3 条 agent 误报**（前端标签齐全 / 晨报 z_pool 已过滤 None / scan_cache 不缓存兜底数据） | 后端 **1875 passed / 15 skipped**（1890 collected，基线 1869/1884）；前端 **53 文件 / 531 例**（基线 525）+ `vue-tsc` 零错误 |
| 2026-09-28 | **形态标注补涨停日 + 修三处静默失败（用户实测反馈）**——①`calc_pattern_marks` 输出 `limit_up_date`（前提条件里的前期涨停日），前端加紫色虚线 + 「涨停」标签，形态明细加日期（此前明细只有后端 `detail` 里的**数组下标**"涨停日 155"，用户看不出是哪一天）；②修 `if kline.get("volume")` 对 **ndarray** 求布尔值抛 `ValueError`——`shadow_lure` 与刚搬移的 `golden_pit.calc_pattern_marks` 同步改为 `is not None`（线上传 list 侥幸未触发）；③前端 `KlineSignalChart` 的买卖点策略白名单**漏登记 shadow-lure** → `trade-marks` 恒为空、图上无 B/S 且不报错，已抽成 `constants.MAIN_CHART_MARK_STRATEGIES` 并加防回归用例 | 后端 **1869 passed / 15 skipped**（1884 collected）；前端 **53 文件 / 525 例** |
| 2026-09-28 | **上下引捉妖法策略（shadow-lure）落地**——新增 `tests/test_shadow_lure.py` **35 例**：前提过滤纯函数（流通市值由`成交额×100÷换手率`反推、涨停回看、缩量调整）、影线几何、放量门槛（**无量上影必须剔除**）、买卖点（上引回踩 / 下引震仓 / 卖出纪律含"带量大阴带长下影不卖"）、选股扫描、注册与端到端回测。配套：`test_tools_strategy_file_coverage` 内置策略计数 10 → **11**；前端 `BacktestChart.test.ts` +3（各策略形态标注字段可选，缺失不渲染 `undefined`） | 后端 **1868 passed / 15 skipped**（1883 collected）；前端 **53 文件 / 521 例** |
| 2026-09-28 | **修复告警补推竞态（spec 50）**——新增 `tests/test_feishu_manager.py` **7 例**：`FeishuBotManager.wait_until_ready` 三态（未启动立即 False / 轮询至就绪 True / 超时 False）+ 已放弃重连立即 False + 等待期间 stop 中止 + `start()` 配置缺失快速失败。背景：补推此前用固定 `sleep(2)`，实测短于飞书 3.4s 建连耗时 → 补推二次落空、体检假报 `alerts: error`；改为轮询真实就绪后重启实测 `alerts: ok` | 后端 **1832 passed / 15 skipped**（1848 collected）；前端不变 **53 文件 / 518 例** |
| 2026-09-25 | **全量代码审查修复轮（10 个并行审查单元，报告见 `docs/review/`〔原 `docs/2026-09-25-全量审查报告.md` 已于 2026-10-19 清理，分域明细保留在 `docs/review/`〕）**——①新增 `tests/test_code_review_fixes.py` **37 例**锁定本轮修复；②`test_order_proposal` 新增"结果未知不得回滚 pending"用例（**变更契约**：未知提交结果落终态 `failed`，防重复下单）；③`test_kline_quality` 的"全 0 行不算占位"改为"**必须判为占位**"（旧契约导致 0 价行绕过日级闸门入库）；④`test_perf_dedup` 的分时缓存断言改用含日期令牌的键；⑤**删除 `tests/test_kline_load.py`**（0 用例、import 期真连 QMT 网络）；⑥`test_qmt_http_source.py` 的 `skipif(True)` 恒跳过改为 `RUN_QMT=1` 开关；⑦`conftest.py` 测试库隔离由**恒等赋值**改为强制 `QTrader_test` + "库名不以 `_test` 结尾即 `pytest.exit`"硬护栏（原实现下 shell 导出生产库名会连生产库并跑 `ensure_schema()` 真实写库）；⑧清理 `tests/__pycache__/` **53 个幽灵 `.pyc`**；⑨前端 `CronPage.test.ts` +1（在途轮询回调不得复活轮询）、`stores/market.test.ts` +1（`clear()` 使在途新闻轮询失效）。另：`requirements.txt` 补 `pymysql==2.2.8`（此前干净克隆必崩） | 后端 **1809 passed / 15 skipped**（1824 collected）；前端 **53 文件 / 518 例** |
| 2026-09-24 | **删除参数优化 + 验证/体检（用户决定策略模块从 0 重构）**——删除 `tests/test_strategy_optimizer.py`（参数优化）、`tests/test_walk_forward.py`（Walk-Forward，41 例）、`tests/test_strategy_health.py`（策略体检，58 例）**共 3 个文件 117 例**；`test_ai_tools.py` 移除 `TestOptimizeStrategy` 5 例与 `_optimize_result` fixture；`test_diagnostic_tools.py` 移除体检用例（57 → **46 例**，`NEW_TOOLS` 5 → **4**）；`test_action_registration.py` 计数 36 → **34** 并从 `TOOLS_REQUIRING_REQUIRED`/`ARRAY_OR_OBJECT_PARAMS` 摘掉 `optimize_strategy`；`test_chat_api_plan_preview.py` 移除 `optimize_strategy` 超时断言；`test_skills.py` 工具面断言 → 34。**新增回归守卫** `test_every_tool_has_server_label`：断言每个注册工具都有服务端中文标签——本次落地曾因只改前端 `chat.ts`、漏改 `chat_api.py` 的 `TOOL_LABELS` 导致对话显示英文原名，该测试让同类漂移在 CI 就红。另：前端删除 `OptimizeResult.test.ts` / `WalkForwardResult.test.ts` 两个组件测试 | 后端全量 **1724 passed / 15 skipped**（回滚前为 1858 passed；差值 ≈ 删除的 117 例 + 工具/体检用例 16 例 - 新增守卫 1 例）；前端 **51 文件 / 502 例**（原 53 / 518） |
| 2026-09-24 | **AI 工具集扩展（62-AI工具集扩展SPEC）**——新增 `tests/test_diagnostic_tools.py` **57 例**：5 个新工具（`get_morning_brief` / `get_news_sentiment` / `get_data_health` / `get_system_health` / `check_strategy_health`）的注册与 schema 契约、参数裁剪（digest 去掉 122 个行业列表）、**结果预算断言**（默认参数 ≤ 14,400 字符，按 `chat_api.py:1109` 的 `ensure_ascii=False` 口径）、空数据/未知 scope/服务层报错透传/单块失败降级；服务层依赖全部 monkeypatch，不碰 MySQL 与网络。同步更新：`test_action_registration.py::EXPECTED_TOOL_COUNT` 31 → **36**、`test_skills.py` 工具面断言 31 → 36（并加注 spec 48 不变量已被 62-spec 有意取代）、前端 `chat.test.ts::ALL_TOOL_NAMES` +5 与 `chat.ts::TOOL_LABELS` +5（含删除陈旧 `scan_strategy` 标签）。另新增真实 LLM 冒烟 `demo/smoke_recent_tools.py`（5 问句 → 对应工具，5/5 命中）——**注：本行数字为当日首次落地时的快照，同日已部分回滚，见上一行** | 后端全量实测 **1858 passed / 15 skipped**（回滚前）；前端实测 **53 文件 / 518 例**（回滚前）+ `vue-tsc` 零错误 |
| 2026-09-23 | **文档对账（45-全量审查修复SPEC 批次四）**——①删除表格中 25 个已不存在测试文件的条目（缠论 6 / 海龟 4 / 模拟盘 7 / 选股 4 / ML·采集器·调度归档 4，`Test-Path` 逐个确认为 MISSING，多数由提交 `fd96731` 裁剪 50 个测试文件所致）；②表格内所有存留用例数按 `pytest tests/ --collect-only -q` 实测重写；③补入 13 个原本漏登记的现有测试文件（trade_plan / trade_plan_flow / plan_monitor / fund_features / market_cache / intraday_cache / order_validation / shared_tick_cache / signal_runner_extended / news_analyzer / chat_api_plan_preview / action_registration / kline_load）；④前端表格按实际 24 个测试文件 / **203** 用例（`npx vitest run`）重写，删除不存在的 `stores/sim.test.ts`、`utils/turtleSignal.test.ts`；⑤覆盖缺口表删除已不成立的「宏观采集」行（`tests/test_macro_collector.py` 存在，21 用例），改为列出真正无测试的模块；⑥记录 `tests/__pycache__/` 的**「幽灵测试」**（`.pyc` 无对应 `.py`，源自 `fd96731` 删除的 50 个测试文件；其中 `test_action_registration.py` 已在本轮修复中被重新创建，故当前实测 49 个） | 后端实测 **959**（`--collect-only`，71 个 `test_*.py`，其中 `test_kline_load.py` 默认收集 0 用例）；前端实测 **203**（24 文件） |
| 2026-08-31 | **可观测性模块测试（39-AI-Agent生产级优化SPEC Phase 1）**——新增 test_observability.py 22 用例：Tracing 6 例（初始化/幂等/span 创建/异常安全/属性序列化）+ Metrics 11 例（初始化/Agent-LLM-Tool 三维指标记录/上下文延迟跟踪/Prometheus 格式输出）+ ActionManager 集成 5 例（成功/错误/异常指标收集/行为保持/tracing span）；conftest.py 修复 _shared_tick_cache ImportError（autouse fixture 健壮化） | 后端 +22（1287 → 1309） |
| 2026-08-27 | **缠论核心库单元测试补充**——新增 test_chan_buysellpoint 28 用例（CBS_Point/BSPointConfig/BSPointList/辅助函数）+ test_chan_zs 18 用例（CZS 属性/合并/突破）+ test_chan_seg 19 用例（CSeg 方向/幅度/指标）+ test_chan_bi 17 用例（CBi 方向/幅度/MACD 指标）+ test_chan_kline 21 用例（KLine_Unit/CTime/CEnum）+ test_chan_math 20 用例（MACD/RSI/func_util）；全部 123 个新测试用例通过 | 后端 +123（1164 → 1287） |
| 2026-08-27 | **ML模块单元测试补充**——新增 test_ml_intraday_model 22 用例（模型训练/预测/导出/加载/特征重要性/评估）+ test_ml_feature_extractor 30 用例（特征提取/标签生成/Zigzag/边界情况）+ test_ml_model_manager 28 用例（版本保存/加载/回滚/删除/列表）+ test_ml_trainer 17 用例（数据集构建/全量训练/增量训练/评估）+ test_ml_train_cli 7 用例（数据加载/参数解析）+ test_intraday_predictor_service 18 用例（板块映射/股票预测/扫描）+ test_signal_runner_extended 10 用例（K线转换/批量评估）；全部 132 个新测试用例通过 | 后端 +132（1032 → 1164） |
| 2026-08-27 | **采集器模块单元测试补充**——新增 test_macro_collector 21 用例（月份格式统一/列名匹配/数值转换/全量采集流程/幂等写入/异常处理）+ test_minute_kline_collector 6 用例（批量采集/历史数据加载/列名转换）+ test_news_collector 13 用例（单股采集/轮次采集防重入/中断/限流保护/定时计算）；全部 40 个新测试用例通过 | 后端 +40（992 → 1032） |
| 2026-08-27 | **代码质量修复（38-SPEC阶段一）**——①异常处理修复：123处→40处（67%改进），所有核心文件的裸异常处理都添加了logger记录（chat_api 8处、qmt_http_source 15+处、API层15处、工具层8处、服务层32处、其他14处）；②chat_stream()拆分：313行→64行（80%改进），拆分为5个职责单一的子函数（_init_chat_session/_build_chat_messages/_execute_single_chat_round/_handle_chat_tool_calls/_process_manual_chat_loop）；③Spec迁移：01-01和06-02从planned迁移到implemented；④验证：112项核心测试通过，无回归 | 无新增（验证现有测试） |
| 2026-08-24 | **告警补弹闭环（29-SPEC 实际使用发现）**——用户上午 10:11 浪潮(600756)止损 14.00 触发、10:55 火炬(603678)止损 46.00 触发均落入 `plan_alert_log` 并广播，但**页面未在线则错过弹窗且刷新不补**；修复：①前端 alertStore.init 拉 `GET /plans/alerts` 补弹当日未 ack 告警（页面后开/刷新不错过）；②「知道了」调新增 `POST /plans/alerts/<alert_id>` 标记 acked（刷新不再重复补弹）；alert.test.ts +3（补弹/去重/ack 调用）、test_trade_plan.py +2（ack 200/404）；端到端：打开页面按时间倒序补弹两条告警→点已知→刷新无弹窗，DB 双双 acked；重启后 monitor.load_fired_today 恢复当日去重不重复触发 | 后端 +2（1038 → 1040），前端 +3（120 → 123） |
| 2026-08-23 | **实现 30-分时资金特征分析SPEC**——`intraday_fund_features.py`：5 日分钟量价（prices/volumes）→ 估算成交额（价×量×100，桥接无金额字段）→ 分钟大单阈值（默认 100 万/分钟）→ 疑似主力特征（flow_5d/方向[≥3 日同向]/尾盘异动[末 30 分钟]/量能趋势/放量阴跌/缩量回调，15 例）+ 数据不足与桥接异常三态降级；`trade_plan._build_plan_prompt` 注入【分时资金特征·估算】段 + 两个 plan prompt 措辞约束（疑似主力/估算口径）；GET /market/fund-features 端点；新增 tests/test_fund_features.py 15 例 + test_trade_plan +2（有特征段/异常静默） | 后端 +17（1021 → 1038），前端不变（120） |
| 2026-08-23 | **实现 29-交易计划实时监控SPEC**——`plan_monitor.py`：①`parse_plan_triggers` 文本条件解析（方向词表/取价规则/指标词标记/结构化字段优先，14 例）；②`PlanTriggerMonitor` 10s tick 状态机（首轮基线 → crossing → pending 双确认 → fired；当日去重；停牌/坏数据±30%/桥接异常跳过；单飞锁；交易时段门 9:30-11:30/13:00-15:00，9 例）+ `plan_alert_log` 表幂等落库 + `load_fired_today` 重启恢复 + `market_ws.broadcast(topic=plan_alert)`；③task_scheduler 注册 interval 10s；④API：GET /plans/alerts、GET /plans/monitor/stats、POST /plans/monitor/tick；⑤前端 alertStore（WS 订阅/队列/去重/关闭，4 例）+ PlanAlertModal 全局弹窗（AppLayout 挂载）；实测 stats watched=4/skipped=1、手动 tick 正常 | 后端 +23（998 → 1021），前端 +4（116 → 120） |
| 2026-08-23 | **交易计划预览去重（确认卡为唯一完整展示）**——用户反馈"两个相同内容"：LLM 回复完整粘贴预览 + 系统确认卡重复；修复：①SKILL 第二步改为只输出一句话引导（"已为X生成预览：建议动作Y（置信度Z%），请看下方确认卡"），第三步按钮 JSON 块仅在工具失败自行分析时输出；②前端兜底：确认卡存在的流，assistant 消息正文标记 collapseBody 默认折叠（占位显示首行引导语，点击展开全文，信息不丢）；③确认卡保持唯一按钮入口；chat.test.ts +2（折叠标记/未抑制不折叠），前端 116 passed；端到端：真实生成火炬电子——一行引导+一张确认卡+无消息内按钮 | 前端 +2（114 → 116），后端不变 |
| 2026-08-23 | **修复 generate_trade_plan 空错误失败（火炬/中兴"{"error":""}"）**——根因：工具执行超时 15s 对重工具太短（内部含因子快照+9策略信号+全市场环境+LLM，正常 ~20s、网关慢时 40-60s），且 `str(TimeoutError())` 为空串导致错误信息空白；修复：chat_api 工具超时分级（`_tool_exec_timeout`：generate_trade_plan 90s / 回测 120s / 默认 30s）+ 异常信息明确化（"工具执行超时(>Xs)：xxx"）；trade_tools 内部 LLM 调用 timeout 60→40s + 502/503/504/连接失败退避重试一次 + 错误带 HTTP 状态码；测试 +3（超时分级映射）；端到端：真实生成火炬电子(603678.SH)成功（减仓 75% 确认卡出现、无双确认框） | 后端 +3（995 → 998） |
| 2026-08-23 | **交易计划确认交互改造（点按钮确认，不再依赖打字）**——①根因修复：chat_api 手写 OpenAI 工具循环此前**未注入 Skills**（`agent.use_skills` 只对 Agently 会话流生效），新增 `_build_system_prompt_with_skills` 把 4 个 SKILL.md 显式拼入 system prompt，LLM 恢复"先调 generate_trade_plan → 展示预览 → 等确认"约定；②`generate_trade_plan` 成功后随 `tool_result` 事件确定性下发 `plan_preview`（`_extract_plan_preview`），前端流尾部渲染**确认卡**（动作/置信度/理由/止盈止损加仓 + 「✓ 确认写入」「✗ 取消」按钮），点击自动发命令；③LLM 请求对 502/上游连接失败**退避重试一次**（此前 502 直接报错）；新增 tests/test_chat_api_plan_preview.py 8 用例（preview 提取 5 + skills 注入 3）；端到端验证：真实生成 603178.SH → 确认卡出现 → 点击确认 → write_trade_plan 覆盖落库成功 | 后端 +8（987 → 995） |
| 2026-08-23 | **实现 28-交易计划持续生效整改SPEC**——`trade_plan` 唯一键 (plan_date, stock_code) → (stock_code) + `status`/`updated_at`（迁移脚本 `demo/migrate_trade_plan_status.py`：备份表 + 去重 + 改键，幂等可重跑）；`save_plan` 覆盖式 upsert（生成即覆盖、status 恒回 active）；`query_plans` 缺省 `status='active'`（每股一份**跨日持续可见**），`plan_date` 按生成日期过滤兼容旧调用；新增 `set_plan_status` + `POST /api/local/plans/<code>/status`（200/400/404）；前端状态徽标（生效中/已执行/已作废）+「生成于 X」+ 标记已执行/作废按钮；test_trade_plan 20→30（+10：query 三路径/非法 status/set_plan_status 三态/API 端点）；真实库 API 8 项流转验证 ALL PASS | 后端 +10（977 → 987） |
| 2026-08-23 | **修复交易计划隔天查询为空（根因：`query_plans` 无参默认查当天，而计划按生成日存储）**——`trade_plan.query_plans` 缺省改为返回最近一次有计划的日期（`MAX(plan_date)`，表空返回 []），显式 `plan_date` 查历史不变；`GET /api/local/plans` 缺省同义；前端 PlansPage 对非今日计划显示"最近计划（非今日生成，建议更新）"提示；test_trade_plan 查询语义化 +2（默认最近日期 / 显式日期 / 空表） | 后端 +2（test_trade_plan 18 → 20） |
| 2026-08-23 | **海龟交易策略三部曲（02-17/02-18 spec）**——①`indicators` 新增 donchian/wildr/atr/donchian_series 纯函数；②经典海龟 `turtle.py`（唐奇安突破入场 + ATR 单位金字塔加仓 max_units 层 + 2N 止损 + exit_levels 分级出场，base.py 新增 `exit_levels` 参数与 `_check_exit_levels`）；③多周期海龟 `multi_tf_turtle.py`（日线信号 + 周线趋势门控，引擎 resampledata 周线重采样 data1，周线未就绪不开仓）；④ML 海龟 `ml_turtle.py`（turtle_features 特征提取 12 维 + turtle_model LogisticRegression 训练/持久化 JSON + 突破概率过滤假突破，threshold 可调）；⑤ABaseStrategy `_signal` 支持指定 qty（ATR 单位整手）与金字塔加仓、notify_order 加仓合并加权成本；⑥ADX 门控改**仅拦开仓不拦卖出**（行情翻转必须能出场），默认阈值 adx_high 25→15；⑦前端：唐奇安通道/止损线主图叠加 + ATR 下方面板（Indicator 扩展 'atr'）+ 周线趋势背景 markArea + ML 过滤灰色三角标记 + 海龟专属指标卡（单位数/平均单位/止损距离）+ 信号表格 BUY/ADD/SELL 类型列 + 三策略参数面板 schema；strategy_optimizer 多周期策略注入周线 resampledata；新增 test_turtle_infra 8 / test_turtle_strategy 12 / test_multi_tf_turtle 11 / test_ml_turtle 11 + test_strategy_adx_gate 卖出放行用例 +2，test_strategies +1（exit_levels 分级出场） | 后端 +45（947 → 992），前端 +9（97 → 106） |
| 2026-08-22 | 日志系统（25-SPEC）——统一日志基础设施 `logging_setup.py`（RotatingFileHandler 滚动落盘 + StreamHandler 控制台，幂等，配置从 settings.yaml 读取）+ 访问日志/异常兜底 `access_log.py`（[API] 请求日志 + errorhandler 500 + threading.excepthook）+ 日志查询 API `log_api.py`（GET /api/local/logs 过滤 + 游标）+ 数据流链路埋点（market_cache/intraday_cache [FLOW] 缓存命中·过期·回源 + task_registry [TASK] 启动·完成·失败 + task_scheduler [JOB] 监听）+ 修复 server.py logger NameError bug；新增 test_logging_setup 17 + test_access_log 9 + test_logging_regression 2 | 后端 +28（919 → 947） |
| 2026-08-21 | 行情快照缓存（24-SPEC）——`market_cache.py` 三层缓存（内存→数据库→扫描计算）+ `market_api.py` 涨跌停/情绪/板块排名接口集成 + 启动时清理过期数据 + MySQL `market_snapshot_cache` 表；新增 test_market_cache.py 10 用例（写入/读取/过期清理/内存缓存/统计/多键） | 后端 +10（932 → 942），前端用例不变（97） |
| 2026-08-21 | 分时图缓存（23-SPEC）——`intraday_cache.py` 三层缓存（内存→数据库→QMT HTTP API）+ `qmt_http_source.get_intraday` 集成 + 启动时清理过期数据 + MySQL `intraday_cache` 表；新增 test_intraday_cache.py 12 用例（写入/读取/过期清理/内存缓存/统计/集成） | 后端 +12（920 → 932），前端用例不变（97） |
| 2026-08-19 | 交易计划 Workflow（23-SPEC）桥接——新增 `client/app/plan_flow_api.py`（POST /api/agent/trade-plan/flow SSE 驱动工作流 + /confirm 确认/修改/取消 + /pending 查询；后台线程常驻 loop 由 worker 协程 `_drive` 驱动，confirm 端点 `call_soon_threadsafe` 唤醒）；`launch_execution` 支持显式 loop 参数；新增 TestBridgeDrive 2 用例（_drive 响应用户确认/取消载荷） | 后端 +2（918 → 920），前端用例不变（97） |
| 2026-08-19 | 新增交易计划 Workflow（23-SPEC）——`client/workflow/trade_plan_flow.py` TriggerFlow 确定性信号图（start→load_market→build_preview→request_confirm→persist→report，空持仓 ABORT 分支）+ **人工确认门三态**（确认/修改/取消，`pause_for`+`resume_to={event:APPROVED}`，修改载荷经 `continue_with` 传回覆盖落库）+ Windows fsync 兼容补丁（§7.1）；`trade_plan` 增 `PLAN_PREVIEW_PROMPT`/`build_plan_preview`（输出含 plan 明细），`trade_plan` 表增 `plan_json` 列；新增 test_trade_plan_flow.py 5 用例（确认原样/修改覆盖/取消不落库/空持仓终止/信号图冒烟） | 后端 +5（913 → 918），前端用例不变（97） |
| 2026-08-17 | 新增交易计划（22-SPEC）——`trade_plan.py` 逐股 AI 分析（持仓 + 因子快照 + 内置策略批量信号 + 大盘环境 → LLM 结构化操作建议）+ `plans_api.py` REST 端点（GET /plans / POST /plans/generate）+ `trade_plan` MySQL 新表（同日同股幂等更新）+ PlansPage.vue 重写（生成按钮 + 日期 + 计划卡片：动作徽标/置信度/理由/风险）；新增 test_trade_plan.py 16 用例（validate/prompt/generate/persistence/api） | 后端 +16（897 → 913），前端用例不变（97） |
| 2026-08-14 | 市场环境**软过期缓存**优化——`market_env` 弃 scan_cached 硬过期改软过期 + 后台刷新（全市场 ADX 计算 ~20s，缓存过期立即返回旧值 + 单飞后台线程重算，用户请求永不阻塞）+ TTL 交易 300s/非交易 1800s（市场环境日级慢变量，原 60s 导致每次进行情页重算 22s）+ 启动预热（task_scheduler._prewarm 后台完成）+ `/market/env?refresh=1` 改清软过期缓存；前端 refresh 超时 60s→120s；test_market_env +3（命中不刷/过期返回旧值并后台刷新/单飞） | 后端 +3（894 → 897），前端用例不变（97） |
| 2026-08-14 | **ADX 市场环境判定**——①`market_env.py` 全市场 ADX(14) 分布判定大盘趋势/震荡（趋势股占比 ADX≥25：>60% 趋势市 / <40% 震荡市 / 中间过渡市），复用 `pattern_scanner._load_all_kline` 批量读 trade_stock_daily + scan_cached TTL；②`ABaseStrategy` 加 `adx_env` 环境门控（trend=仅 ADX≥25 开仓 / range=仅 ADX≤20 开仓 / none 不过滤，逐 bar 缓存纯 numpy `indicators.adx`），strategy_loader 9 策略 default_params 统一注入 `adx_env="none"`；③AI 评审 `build_snapshot` 加 `market_env` 字段，signal_reviewer/pick_analyzer prompt 引用大盘环境；④`/market/env` 端点（refresh 清缓存）+ `get_market_env` AI 工具（36 工具）+ 行情页"市场环境"卡片（趋势市/震荡市标签 + 趋势股占比 + 平均 ADX + 分布条）；新增 test_market_env.py 10 + test_strategy_adx_gate.py 6，test_feature_extractor +2（market_env 字段） | 后端 +18（876 → 894），前端用例不变（97） |
| 2026-08-14 | 5 日分时 TTL 缓存——`qmt_http_source.get_5day_intraday` 加 60s 缓存包装（原实现每次触发 QMT download_history + market_data_ex 拉 15 天分钟数据实测 3-5s；前 4 日不变、当日低频变化，60s 缓存二次访问毫秒级）；原逻辑移 `_fetch_5day_intraday`；**复用 `scan_cached` 统一缓存约定**（锁 + monotonic TTL + None 不缓存，修复首版无锁/墙钟/时间戳提前缺陷），`scan_cache._cache_set` 增加容量上限过期条目清理（修复按 code 缓存无界增长）；实测首次 4.9s → 二次 0.003s；test_qmt_http_source_methods +4（Test5DayCache：命中不拉/未命中拉取并写/过期重拉/None 不缓存） | 后端 +4（872→876） |
| 2026-08-13 | WS 分时推送**指纹去重**——收盘后分时静止不再 3s 重复推送（`market_ws.snapshot_fingerprint`/`filter_changed`：数据指纹相同跳过推送，`snapshot_fingerprint` 排序 key 序列化排除动态字段）；前端 market store `sameData` 兜底（同数据不更新，组件不重绘）；盘中数据变化正常推送 + ECharts merge 平滑过渡；实测收盘 15s 内 intraday 推送从 5 次→1 次（仅首次）；test_ws_push +5（TestDedup）+ market.test.ts +1 | 后端 +5（867→872），前端 +1（96→97） |
| 2026-08-13 | 行情实时 WebSocket 推送（spec 21）——后端 `/ws/market`（flask-sock：订阅/退订/心跳 30s/每 3s 拉数据源推送 quote·intraday·kline）+ `scan_task` 完成广播 `notify_scan_done` + 前端 `ws.ts`（指数退避重连/订阅恢复）+ market store `initRealtime/stopRealtime` + StockDetailPage 去 30s 轮询改 WS 订阅；SPA 路由修复（Flask 内置 static 路由 `/<path:filename>` 抢先匹配 SPA 路由 → 404，改 `static_folder=None` + `vue_fallback` 统一分发静态文件/SPA 回退）；新增 test_ws_push.py 15 用例 + market.test.ts +3 | 后端 +15（852→867），前端 +3（93→96） |
| 2026-08-13 | 个股搜索健壮性修复——搜索索引**软过期**（`qmt_http_source._get_search_index`：文件存在即返回无论新旧 + 后台异步刷新，缓存时间戳用文件 mtime 而非当前时间，过期文件触发刷新不误判新鲜）+ 启动预热搜索索引（`task_scheduler._prewarm`）；修复服务启动后首次名称搜索因索引重建窗口返回空（代码搜索走单只查询不依赖索引，故"代码能搜、名称不能"）；浏览器实测顶栏中文名称搜索正常；新增 `TestSearchIndex` 4 用例 | 后端 +4（848 → 852） |
| 2026-08-13 | 定时任务调度统一（spec 20）——`client/services/task_scheduler.py`（APScheduler BackgroundScheduler）集中注册 7 采集 cron（kline 15:30 / financial 15:40 / news 12:10+15:10 / macro 工作日 09:00 / report 08:00 / calendar 09:00 / catalyst 周一 09:10）+ 模拟盘 tick 60s + 缓存预热 date job，替换 server.py 手写 `while sleep` 守护线程；task_registry 加 `run_task`（=trigger_task）契约，定时/手动触发共用执行路径（防重入 + task_run_history 历史 + misfire_grace_time/coalesce 错失补跑）；删除 7 个 collector 的 `_loop`/`start_xxx_collector` 与 catalyst 本周已采补跑检查；新增 test_task_scheduler.py 12 用例（run_task 别名/7 采集 job 注册/misfire+coalesce/news 双时刻/macro 工作日/catalyst 周一/心跳不入调度/幂等启动/shutdown） | 后端 +12（836 → 848） |
| 2026-08-13 | 新增 DB 连接池（spec 19）——`client/services/db_pool.py`（SQLAlchemy QueuePool + pool_pre_ping 失效重建，`requirements.txt` 无需新增依赖）；`local_db` 与 12 个 storage（news/financial/report/calendar/catalyst/task_history/training/kline_collector/news_service/market_service/feature_extractor/pattern_scanner/strategy_scan/signal_reviewer）从 `db_config` 直连改走池（`get_connection` 别名兼容，函数体零改动），`qmt_collect/db_config.py` 直连保留（QMT 内置 Python 3.6 运行面）；新增 test_db_pool.py 9 用例（池复用/并发/失效重建/execute_query 语义/local_db 行为不变量）；test_kline_collector / test_market_service patch 目标同步 db_pool | 后端 +9（827 → 836） |
| 2026-08-13 | 策略选股只筛买入点（02-16）：`scan_signal_only`/`scan_task` 丢弃 sell 信号（sell_signals 恒空），test_strategy_scan / test_scan_task 用例断言同步（sell 聚合 → 恒空），用例数不变 | 后端 827（不变） |
| 2026-08-12 | 策略扫描加 `signal_window` 近 N 交易日买点窗口过滤（`latest_signal` 旧信号过滤，前端下拉 1/3/5/10 天）；test_strategy_scan +3、test_scan_task +2 | 后端 +5（822 → 827） |
| 2026-08-12 | 新增智能选股工作台（02-16）——挂载检测 mount_checker / 策略扫描复活 strategy_scan（bt signal_only + MySQL `trade_stock_daily` 日K注入，绕开数据源）/ AI 综合分析 pick_analyzer（快照+挂载→LLM 评分·落库 source=candidate_analysis）/ picks_api（analyze·reviews·patterns）/ 异步并发分批扫描 scan_task（ThreadPoolExecutor + progress 轮询）；新增 test_mount_checker 14 + test_strategy_scan 12 + test_pick_analyzer 13 + test_picks_api 10 + test_scan_task 6 + signal_reviewer +1 | 后端 +56（766 → 822） |
| 2026-08-12 | 新增 AI 信号评审——feature_extractor 因子快照（talib 全量因子 + 近一年分位 + 61 CDL 形态，真实 volume）+ signal_reviewer（LLM 结构化评审 strong/weak/reject + 回测对照 + MySQL 落库）+ 2 个 AI 工具（review_signal / backtest_review）；新增 test_feature_extractor.py 18 + test_signal_reviewer.py 22 + test_ai_tools.py +9 | 后端 +49（717 → 766） |
| 2026-08-04 | 全量缺陷修复后补测——新增下单提案、炸板判定、订单富化、K线周期映射等回归用例 | 后端 268 → 288 |
| 2026-08-04 | 今日委托旧版字段回填——`get_orders` 用成交明细补代码/名称/方向/价格 | 后端 +2（288 → 290） |
| 2026-08-04 | 今日清仓收益——`get_portfolio_summary` 将不在当前持仓的成交按卖出清仓计今日收益 | 后端 +3（290 → 293） |
| 2026-08-04 | 涨跌停接口性能修复——全市场逐只取名改批量并发、连板改批量K线本地算（耗时 20s→6s） | 后端 +4（293 → 297） |
| 2026-08-04 | 涨跌停行业列——`get_limit_up_down_stats` 补 sector（东财行业优先、板块类型兜底） | 后端 +2（297 → 299） |
| 2026-08-04 | 行业映射改走本地 MySQL——`_get_industry_map` 优先读 `trade_stock.industry`（零网络），东财仅兜底 | 后端 +3（299 → 302） |
| 2026-08-04 | 新增 AI 训练营——训练模拟核心（收益率/T+1/手续费/全仓）、成绩 MySQL 存储、训练 API、历史分时数据源方法、前端买卖模拟器 | 后端 +43（302 → 345），前端 +8（26 → 34） |
| 2026-08-04 | 历史分时数据源修复——按日期查询前先触发 QMT 端下载（否则 `get_market_data_ex` 对无缓存历史返回占位数据：价格重复、量额全 0） | 后端 +1（345 → 346） |
| 2026-08-05 | 新增研报数据采集——MySQL 存储（观点变化去重/一致预期幂等/查询映射）+ 采集器（AkShare 东财研报列表+同花顺一致预期，mock 采集）+ API 路由 | 后端 +30（346 → 376） |
| 2026-08-05 | 研报定时采集守护线程——每日 15:50 全市场增量采集（`_next_collect_seconds`/防重入），对齐财务/新闻采集器；前端研报 Tab 接通（market store 研报状态 + ReportList 组件） | 后端 +6（376 → 382），前端 +2（34 → 36） |
| 2026-08-05 | 研报展示增强——`trade_report_consensus` 加 `title`/`url` 列（报告摘要 + 跳转地址），`_recommend_rows` 提取报告名称/链接 | 后端 +2（382 → 384） |
| 2026-08-05 | 研报跳转地址改东财研报网页——`_report_url` 从 PDF 直链反推 infoCode 转网页地址（PDF 直链易被拦截） | 后端 +1（384 → 385） |
| 2026-08-05 | 研报前端"采集中"卡死修复——无研报数据股票（如次新股）轮询超时后复位 `reportCollecting`（原逻辑 60s 内等不到 `total>0` 永不复位）；轮询上限 30→15 次，切股时复位采集状态 | 前端 +1（36 → 37） |
| 2026-08-05 | 研报列表分页——后端 `query_stock_report` 改分页查询（page/page_size + 真实 total + 全量 rating_dist 统计），前端研报每页 10 条分页控件 | 前端 +1（37 → 38） |
| 2026-08-05 | 只收录近 3 年研报——采集 `fetch_research_report` 按日期过滤（`report_date >= 今天-3年`）+ 入库后 `delete_old_reports` 清理超期旧评级行（一致预期行不受影响） | 后端 +4（373 → 377） |
| 2026-08-05 | 研报定时采集改每日 **8:00**（盘前更新当日研报，原 15:50） | 后端定时测试 4 用例时间点更新（15:50 → 8:00），用例数不变 |
| 2026-08-05 | 财务展示增强——`query_stock_financial` 查询期数 4→10（供趋势图/明细表多期）；前端 FinancialData 补 6 字段、新增财务纯函数（金额/百分比/报告期名/同比）、ECharts 营收/净利润双轴趋势图、核心指标 12 格 + 明细表（净利润/现金流正红负绿） | 后端 +1（389 → 390），前端 +20（38 → 58） |
| 2026-08-05 | 研报 AI 工具注册——新增 `get_report_data`（包装 `query_stock_report`，返回评级列表 + 一致预期 + 评级分布），财务工具 desc 补全 17 字段、期数描述 4→10 | 后端 +3（390 → 393） |
| 2026-08-05 | 新增财经日历采集——MySQL 存储 `calendar_storage`（幂等写入/COALESCE 更新/查询过滤/惰性建表）+ 采集器 `calendar_collector`（AkShare 百度财经日历，mock 解析/分类/5国过滤/汇总入库） | 后端 +11（394 → 405） |
| 2026-08-06 | 新增催化剂事件采集——MySQL 存储 `catalyst_storage`（幂等写入/COALESCE 更新 ai_prompt/查询过滤/惰性建表）+ 采集器 `catalyst_collector`（LLM 联网搜索生成事件/JSON 解析容错/标题归一化+5天窗口去重/collect 编排/搜索失败降级）+ `get_catalyst_events` AI 工具 + `/catalyst` API 路由 | 后端 +21（405 → 426） |
| 2026-08-06 | 联网多级降级重构——`collect()` 模型轴（MiMo→deepseek）× 联网轴（MiMo 内建→Tavily→ddgs 短超时），MiMo 不稳定时自动降级 deepseek+Tavily（`TAVILY_API_KEY`）；`_call_llm` 加 use_mimo 参数；新增 tavily/ddgs 降级测试 | 后端 +1（426 → 427） |
| 2026-08-06 | AST 沙箱加固（C1）——禁 `__builtins__` 裸名与自省函数（getattr/type/vars/globals/locals 等），exec 注入受限 builtins + `_safe_import` 运行时白名单兜底；新增 `TestSandboxEscape` 16 用例（下标/属性逃逸、运行时 import 拦截、合法策略回归） | 后端 +16（427 → 443） |
| 2026-08-06 | CSRF 防护（C2）——`create_app` 加 before_request 全局 Origin/Referer 校验（写方法 POST/PUT/DELETE/PATCH 拦截跨站请求），main 启动对非回环 host 强警告；顺带修复 `confirm_order_proposal`/`cancel_order_proposal` 400 分支缺 HTTP 状态码；新增 `test_csrf.py` 7 用例 | 后端 +7（443 → 450） |
| 2026-08-06 | demo 测试脚本实盘风险修复（C3）——`demo/qmt_test/test_http_api.py` 删 shutdown 关机炸弹，交易类端点（buy/sell/cancel_all/passorder/order_shares/futures/do_order）移入 `QMT_REAL_TRADE_TEST=1` 门控，默认跳过 | demo 脚本加固，用例数不变 |
| 2026-08-06 | 财务增量逻辑修复（H6）——`collect_all` 由"键存在即跳过"改为"最新报告期落后于目标季度末才重采"；新增 `_latest_quarter_end`/`_select_stocks_to_collect` 纯函数；新增 11 用例 | 后端 +11（450 → 461） |
| 2026-08-06 | 研报"跳过 7 天"失效修复（H7）——新增独立采集日志表 `trade_report_collect_log`（QTrader.sql 同步），`collect_for_stock` 完成即标记、`get_recently_collected` 改查日志表，观点无变化不再导致每天全量重采；新增 3 用例 | 后端 +3（461 → 464） |
| 2026-08-06 | 存储层连接泄漏修复（H8）——`financial_storage` 的 save/save_many/query 改为 try/finally 关闭连接（commit/查询异常不泄漏）；新增 `TestConnectionCleanup` 4 用例 | 后端 +4（464 → 468） |
| 2026-08-06 | news_storage 连接泄漏修复（H9）——`fetch_and_store_stock_news` 限流 raise 前 finally 关连接、单条失败补日志、`_count_by_code` 同步加固；新增 4 用例 | 后端 +4（468 → 472） |
| 2026-08-06 | news_analyzer 连接泄漏修复（H10）——`_update_news` 支持复用连接 + finally 关闭自建连接，`analyze_pending_for_stock` 查询+更新单连接一次 commit（原每条新闻开连接）；新建 test_news_analyzer.py 4 用例 | 后端 +4（472 → 476） |
| 2026-08-06 | 下单提案 TOCTOU 修复（H13）——`confirm_proposal` 先原子认领（`UPDATE ... WHERE status='pending'` affected=1 才下单），下单失败回滚 pending，并发同一提案只下一单；新增并发测试 1 用例 | 后端 +1（476 → 477） |
| 2026-08-06 | 连板数恒 0 修复（H1）——`_compute_consecutive_boards` 对 xtdata 返回的 dict-of-DataFrame/(1,N) ndarray 取首行（新增 `_flatten_kline_close`）；新增 5 用例 | 后端 +5（477 → 482） |
| 2026-08-06 | 策略去重键锁死修复（H2）——intraday_t/macd_box 防重复触发改用 trade_date 日期键（`_bars_since_last`，滚动窗口下不再因绝对下标恒定而锁死），无 trade_date 回退下标；新增 3 用例 | 后端 +3（482 → 485） |
| 2026-08-06 | 回测引擎 Backtrader 重构——新增 `BacktraderEngine`（桥接器复用 evaluate，aligned 模式对齐 legacy 撮合 + native 原生模式）+ `Backtester.run` 引擎分发（默认 backtrader，1m 分钟线策略暂走 legacy）+ `/backtest` 支持 engine 透传；新增 `test_backtest_engine.py` 14 用例（两引擎逐字段一致性/撮合规则/错误处理） | 后端 +14（485 → 499） |
| 2026-08-06 | CSRF 放行本机回环来源——Vite dev(5173) 跨端口经代理访问后端(5858) 的 Origin/Referer 校验失败被 403 拦截，`csrf_protect` 放行 127.0.0.1/localhost/::1 任意端口（保留远程跨站拦截）；test_csrf.py +2 用例 | 后端 +2（499 → 501） |
| 2026-08-06 | 策略系统 Backtrader 化 P2+P3——intraday-t 迁移为 bt.Strategy（修复 qmt_http 1m dates 截断/保留时间戳 + backtrader_engine 按 timeframe 取周期）；signal_runner/scanner/backtester 单轨化；弃 AST 沙箱（strategy_loader 只加载 bt.Strategy + strategy_api 简单校验）；删 ctx.py/evaluate/_run_legacy；test_strategy_loader 重写 34→14、test_strategies 改 evaluate_signal 17、test_backtester 精简 4、test_backtest_engine 重写 10 | 后端 -43（501 → 458） |
| 2026-08-06 | 新增内置策略 ma-crossover——双均线金叉/死叉（参考 Backtrader 教学案例"1-双均线策略.py"）：STRATEGY_META + bt.Strategy（CrossOver 快线上穿买/下穿卖）+ evaluate_signal 快速通道；BacktraderEngine 产出 ma_data 快慢线叠加数据，前端 BacktestChart 金叉/死叉可视化；新增 test_ma_crossover.py 6 用例，test_strategy_loader 内置断言 2→3 | 后端 +6（458 → 464） |
| 2026-08-06 | 新增内置策略 macd-cross——MACD 金叉/死叉（参考 Backtrader 教学案例"2-MACD策略.py"）：STRATEGY_META + bt.Strategy（MACD + CrossOver，DIF 上穿买/下穿卖）+ evaluate_signal 快速通道；前端默认 MACD 面板 + B/S 买卖点；新增 test_macd_cross.py 7 用例，test_strategy_loader 内置断言 3→4 | 后端 +7（464 → 471） |
| 2026-08-06 | 新增内置策略 rsi-14——RSI 超买超卖（参考 Backtrader 教学案例"3-RSI策略.py"）：STRATEGY_META + bt.Strategy（末两根 RSI 穿越判定，下穿超卖线30买入/上穿超买线70卖出）+ evaluate_signal 快速通道；前端默认 RSI 面板 + B/S 买卖点；新增 test_rsi14.py 7 用例，test_strategy_loader 内置断言 4→5 | 后端 +7（471 → 478） |
| 2026-08-06 | 新增内置策略 boll-band——布林带（参考 Backtrader 教学案例"4-布林带策略.py"）：STRATEGY_META + bt.Strategy（末两根收盘价与布林带关系反转判定穿越，下穿下轨20买入/上穿上轨卖出）+ evaluate_signal 快速通道；BacktraderEngine 产出 boll_data 三线叠加（period/devfactor 参数策略通用，与 indicators.bollinger/前端 calcBOLL 总体标准差口径对齐）；前端默认 BOLL 通道 + B/S 买卖点；新增 test_boll_band.py 7 用例，test_strategy_loader 内置断言 5→6 | 后端 +7（478 → 485） |
| 2026-08-06 | boll-band 参数命名修复——中轨周期参数 `period` → `boll_period`（前端回测把 K 线周期级别作为 params.period='1d' 传入，与策略参数重名被字符串覆盖，BollingerBands(period='1d') 报 unsupported operand type(s) for -: 'str' and 'int'）；改名后避开系统占用的 period 字段；新增回归测试 test_period_level_param_ignored 1 用例 | 后端 +1（485 → 486） |
| 2026-08-06 | 新增内置策略 bias——乖离率（参考 Backtrader 教学案例"5-乖离率策略.py"）：STRATEGY_META + bt.Strategy（末两根乖离率与阈值关系反转判定穿越，下穿超跌阈值-6买入/上穿超涨阈值3卖出）+ evaluate_signal 快速通道；BacktraderEngine 产出 bias_data 百分比序列（bias_period 参数策略通用，与 indicators.sma/前端 calcBIAS 简单均线口径对齐）；前端新增 BIAS 下方面板（Indicator 类型扩展 'bias'）；新增 test_bias.py 8 用例，test_strategy_loader 内置断言 6→7 | 后端 +8（486 → 494） |
| 2026-08-06 | 新增内置策略 momentum——动量（参考 Backtrader 教学案例"6-动量策略.py"）：STRATEGY_META + bt.Strategy（末两根 ROC 与阈值关系反转判定穿越，上穿买入阈值5买入/下穿负卖出阈值-5卖出）+ evaluate_signal 快速通道；indicators 新增 roc 纯函数（与 bt.indicators.ROC100 数值一致）；BacktraderEngine 产出 roc_data 百分比序列；前端新增 ROC 下方面板（Indicator 类型扩展 'roc'）；新增 test_momentum.py 8 用例，test_strategy_loader 内置断言 7→8 | 后端 +8（494 → 502） |
| 2026-08-06 | 策略系统代码审查修复——①信号缓存按策略参数指纹隔离（`strategy_signals_cache` 加 `params_hash` 列 + 幂等迁移，不同参数扫描不复用缓存，防参数串味；新增 `_params_fingerprint`）；②6 个策略 `evaluate_signal` 参数校验（非法参数返回 hold+reason，含字符串数字就地规范化）；③ma-crossover `evaluate_signal` 改按 min_bars 预热、scanner min_bars 动态化（meta.min_bars 缺省 30）；④indicators sma/bollinger 前缀和向量化（O(n×period)→O(n)）+ rsi 长度保护 + adx NaN 判断修正；⑤backtrader_engine 空 dates 防御 + signal_only 关键字冲突；⑥signal_runner 排序键改 股票+策略；新增 test_strategies +8（参数校验/rsi 短数据）、test_ma_crossover +1（min_bars 生效）、test_backtest_engine +2（空 dates/signal_only 冲突）、test_strategy_scanner +4（参数指纹/缓存含 hash） | 后端 +15（502 → 517） |
| 2026-08-06 | 财经日历/催化剂接口修复（AI 对话内置数据源"日历空/催化剂报错"根因）——①日历采集列名兼容 `内容`/`预测`（原只匹配 `实际`/`预期`，实际值/预期值存不进库）+ 低价值杂项过滤（持仓/库存/仓单/抵押贷款等每日重复项，AkShare 百度源杂项淹没真实事件）+ 核心事件重要性提升（FOMC/非农/CPI/GDP/LPR→3，原全 1~2 致 AI 用 high 过滤必空）+ 清理历史杂项 754 条；②查询接口 `event_date` 转 str（MySQL DATE 返回 date 对象，AI 对话 chat_api `json.dumps` 无 default 抛"date 类型序列化失败"）+ chat_api 工具结果序列化加 `default=str` 防御；新增 5 用例 | 后端 +5（517 → 522） |
| 2026-08-06 | AI 对话工具调用中文标签——前端 `TOOL_LABELS` 覆盖全部 28 个后端 Action（get_calendar_events→财经日历、get_catalyst_events→催化剂事件、get_market_overview→市场概览 等原缺映射显示英文），AiChatPanel 实时流式/历史会话统一显示中文；chat.test.ts 新增防漏配回归测试 | 前端 +1（58 → 59） |
| 2026-08-07 | 回测引擎兼容未声明 signal_only 的用户策略——`signal_only` 仅注入声明了该参数的策略（未声明则正常实例化，修复外部导入标准 bt.Strategy 时 `unexpected keyword argument 'signal_only'` 崩溃）；原生 `self.buy()/self.close()` 策略不再崩溃（`bt_signals`/`latest_signal` 读取改 getattr 兜底，引擎读不到信号时返回空交易）；test_backtest_engine +2 | 后端 +2（522 → 524） |
| 2026-08-07 | 回测引擎过滤系统保留参数——前端回测请求把回测级别 `period='1d'` 与佣金 `commission` 混入策略 params，若策略声明同名 `period` 参数会被字符串覆盖触发 str-int 崩溃（与 boll-band 同根因）；引擎注入策略前排除 period/commission（周期从 meta.timeframe 取、佣金用常量）；test_backtest_engine +1 | 后端 +1（524 → 525） |
| 2026-08-07 | 删除策略导入功能（前端+后端彻底删）——前端移除新建/导入按钮、用户策略代码编辑与删除入口（StrategyPage.vue + strategies.ts）；后端移除 `/import`、`PUT/DELETE /<key>/code` 路由、`strategy_loader.scan_user_strategies` 用户策略目录扫描；策略系统仅保留 8 个内置策略；test_strategy_loader -4（14→10） | 后端 -4（525 → 521） |
| 2026-08-07 | MACD 品柱判定严格化——方案A `min_strength` 品字形最小强度门槛（默认 0.15，弱峰不识别，0 关闭）+ 方案C 右侧趋势严格化（`right_down ≥ 2×right_up`，滤除右侧回升的伪峰，单步上升拒绝）；`_find_price_box`/`detect_pin_bars`/`evaluate_signal`/图表标注统一口径；新增 test_macd_box.py 10 用例 | 后端 +10（521 → 531） |
| 2026-08-09 | 新增模拟盘执行引擎闭环（03-01 spec）——SimBroker 虚拟撮合（整手/佣金最低5元/印花税千1/T+1冻结/按最近成交价估值）、PendingOrderStore 订单状态机（pending→filled/cancelled/failed）、signal_archive 归档交易计划.md（ps-id 幂等）、SimEngine 每日闭环（submit_signals→fill_due→撮合→归档→record_nav，sim_account/sim_position/sim_daily_nav 三张 MySQL 新表持久化恢复）、SimScheduler 调度（15:30评估/9:30撮合/15:35净值/非交易日跳过/catch-up）+ server.py 挂载；新增 test_sim_broker 17 / test_pending_orders 13 / test_signal_archive 9 / test_sim_engine 10 / test_sim_scheduler 9 | 后端 +46（531 → 577） |
| 2026-08-09 | 新增模拟盘页面只读 API（03-01 §2.7 前端数据契约）——`/api/local/sim/overview|positions|orders|nav` 四端点（账户概览含未开户初始 100 万展示、持仓按最近成交价估值 + 盈亏、订单流仅 target_kind='sim' id 倒序、净值 trade_date 升序），Decimal/date/datetime 显式转换保证测试与生产一致；前端新建 SimPage.vue（概览卡片/净值曲线 ECharts/持仓列表/订单流状态徽标）+ sim store（fetchAll 并行加载）+ /sim 路由 + 侧边栏入口；新增 test_sim_api.py 9 用例 + stores/sim.test.ts 3 用例 | 后端 +9（579 → 588），前端 +3（59 → 62） |
| 2026-08-09 | 模拟盘恢复路径修复——sim_position 补 `last_price` 列（幂等迁移，旧行回填 avg_price），`_load_broker` 恢复持仓带 last_price，避免服务重启后按最近成交价估值 KeyError；test_sim_engine +2（恢复后估值不抛错/last_price 持久化） | 后端 +2（577 → 579） |
| 2026-08-09 | 模拟盘运行配置（03-01 §2.6 信号源 + §2.7 数据契约）——SimProvider（sim_config 单行配置加载/保存/规范化，selectable_strategies 过滤日线策略，provide 买入扫描 + 持仓卖出评估信号源）、GET/PUT `/api/local/sim/config` 端点、scheduler 注入 SimProvider 信号源 + `_collect_signals` 异常保护、前端运行配置卡片（策略/范围/自定义代码/上限/自动开关）；新增 test_sim_provider.py 22 用例 + test_sim_api TestConfig 4 用例 + stores/sim.test.ts 3 用例 | 后端 +26（584 → 610），前端 +3（62 → 65） |
| 2026-08-09 | 模拟盘重构为交易策略清单（03-01 §2.6.1 信号源 + §2.7 数据契约）——弃 sim_config 单行"范围扫描选股"，改 `sim_trading_strategy` 多行"股票 × 策略"清单（同股可挂多策略、每策略独立持仓独立盈亏）；SimProvider 清单 CRUD（add/remove/set_enabled/list，代码大写规范化/非法策略/重复拒绝）+ provide 逐条评估（买入全仓/卖出清仓、该策略该股已持仓忽略买入、只注入该策略名下持仓）；sim_position 加 strategy_key 列 + 唯一键 (strategy_key, stock_code) 幂等迁移；SimBroker/SimEngine 适配策略独立持仓；`/api/local/sim/strategies` CRUD 端点；前端 SimPage 交易策略清单卡片（添加"股票×策略"/启停/删除）+ 持仓列表带策略列；改写 test_sim_broker 20 / test_sim_engine 13 / test_sim_api 17 / test_sim_provider 23 + stores/sim.test.ts 8 用例；顺带修复 test_order_proposal 并发 flaky（patch 提升线程外） | 后端 +13（610 → 623），前端 +2（65 → 67） |
| 2026-08-09 | 模拟盘点击展开 K 线（03-01 §2.7）——新增 `GET /api/local/sim/chart` 单股策略展开图端点（聚合日K + 历史回测 trades/叠加数据 + 实际模拟盘成交，live 成交日期转 8 位对齐 K 线 dates，回测失败 backtest=null 不阻塞展开）；前端交易策略清单行点击展开 K 线（BacktestChart 复用，`tradeMarks` 加 `source='live'` 钻石紫/橙区分实盘成交与回测买卖点）；test_sim_api 新增 TestChart 4 用例（缺参数 400/结构/live 过滤/回测失败容错） | 后端 +4（623 → 627），前端不变（67） |
| 2026-08-09 | 模拟盘股票代码规范化修复——add_strategy 对纯 6 位数字自动补交易所后缀（6→.SH、0/3→.SZ、4/8→.BJ），无法识别格式拒绝；修复用户输入无后缀代码（如 600519）导致展开 K 线取不到数据的问题；test_sim_provider +2 | 后端 +2（627 → 629），前端不变（67） |
| 2026-08-10 | 新增内置策略 nine-turn——神奇九转（原 02-11 spec，2026-09-24 并入 02-05-内置策略族SPEC）：indicators 新增 nine_setup/nine_countdown 纯函数；STRATEGY_META + bt.Strategy（收集数组 + _core_signal 单一来源）+ evaluate_signal 快速通道；**双模式 mode 参数**（simplified=Setup9 同花顺口径 / full=9+13 Countdown）+ perfect_setup / countdown_deferral / trend_filter 可选过滤；前端 Indicator 类型扩展 'nine' + KlineChart/BacktestChart 主图数字叠加（前端自算对齐后端）+ 策略页回测 mode 下拉 + 个股详情页指标按钮；新增 test_nine_turn.py 23 用例，test_strategy_loader 内置断言 8→9 | 后端 +23（649 → 672），前端不变（67） |
| 2026-08-10 | 5 日分时图分时策略叠加——提取分时计算到 utils/intraday.ts（buildFullTimes/calcMACD/calcNineDisplay/calcNineFull，IntradayChart/FiveDayChart 共用）；FiveDayChart 增加 MACDFS 副图 + 九转（789/789+13）+ 买卖点 B/S（date+time 定位，open 用前值近似）；StrategyPage 传 macdOn/nineOn/nineFullOn/5日买卖点，切 5day 保留 MACDFS；新增 intraday.test.ts 6 用例 | 前端 +6（67 → 73） |
| 2026-08-10 | QMT HTTP 委托/今日盈亏修复 + 策略页 macd-box 定制——①委托方向取 m_nDirection（48买/49卖，原 m_nOrderType 为 null 误判全部卖出）；②委托价 m_dPrice 为 null 时用成交明细回填成交价（前端委托显示 0 修复）；③今日盈亏分段计算（昨日持仓按昨收波动 + 今日加仓按买入成本 + 部分卖出补计，原统一 (现价-昨收)×数量 高估/漏计）；④策略页 macd-box K 线图指标只保留 MACD（btIndicatorTabs 按策略过滤） | 后端不变（672），前端不变（73） |
| 2026-08-10 | 新增全市场日K采集器（HTTP 桥接替代 QMT 内嵌 QMT_DAILY_KLINE_COLLECT 策略，解决其与 CY_QMT_API 阻塞冲突）——QmtHttpSource 新增 `get_float_volumes` 批量流通股本、`get_kline/get_batch_kline` 支持 `dividend_type` 前复权参数；新建 `kline_collector.py` 增量/全量采集写 trade_stock_daily（换手率口径对齐 qmt_daily_kline_collect）+ 每日 15:30 daemon + `/api/local/market/kline/collect-all` 手动触发端点；新增 test_kline_collector.py 13 用例 | 后端 +13（672 → 685），前端不变（73） |
| 2026-08-10 | 新增定时任务中心（spec 17）——统一任务注册表 `task_registry`（7 个定时采集任务清单 + 内存状态 + 后台手动触发）+ `GET /api/local/tasks` / `POST /api/local/tasks/<key>/trigger` 端点 + 前端定时任务页（Sidebar"交易计划"与"设置"之间新增"定时任务"，任务卡片状态徽标 + 立即触发按钮，触发后轮询刷新状态）；新增 test_task_api.py 7 用例 + tasks.test.ts 3 用例 | 后端 +7（685 → 692），前端 +3（73 → 76） |
| 2026-08-10 | 定时任务中心增强（执行日志 + 中断）——TaskContext（cancel 事件 + 进度日志），`POST /api/local/tasks/<key>/stop` 协作式中断，kline/financial/news/report/macro/calendar/catalyst 采集器全部接入 `cancel_event`/`progress_cb`（循环内检查提前退出 + 每批上报进度）；前端"停止"按钮 + 执行日志区 + 运行中每 2s 轮询实时刷新；test_task_api 7→11（stop/日志）、test_kline_collector 13→15（cancel/progress 中断）、tasks.test.ts 3→4 | 后端 +6（692 → 698），前端 +1（76 → 77） |
| 2026-08-10 | 采集历史持久化（spec 17）——新增 MySQL `task_run_history` 表（`start_run` 记录触发开始时间 → `finish_run` 更新结束时间与终态 completed/cancelled/failed）+ `GET /api/local/tasks/history` 查询（按任务过滤/id 倒序/result 解析）+ 前端公共面板"采集历史"标签（时间/状态/结果，便于补救中断/失败数据）；历史写入失败不阻断采集；新增 test_task_history_storage.py 5 用例、test_task_api +2（历史集成） | 后端 +7（699 → 706），前端 +1（77 → 78） |
| 2026-08-11 | 采集窗口历史展示增强——任务卡片新增"上次采集 开始~结束+耗时"+"结果中文标签"+"采集历史区（该任务最近 5 次记录）"，task_registry 状态加 `last_started_at`（触发开始时间）随 /tasks 返回 | 前端用例不变（78），后端用例不变（706） |
| 2026-08-11 | **daemon 定时触发接入执行历史**——新增 `task_history_storage.record_daemon_run`（start→执行→finish），kline/financial/news/report/calendar/catalyst/macro 7 个采集器定时守护线程全部接入，每日自动采集也写 `task_run_history`（修复：卡片之前只显示手动触发，daemon 自动触发不可见）；test_task_history_storage +4（record 完成/中断/失败/历史失败不阻断） | 后端 +4（706 → 710），前端不变（78） |
| 2026-08-11 | 新闻采集增量优化——`fetch_and_store_stock_news` 采集前查该股已入库最新发布时间，只入库更新的新闻；某一页全部为旧新闻即停止翻页（无新增股票从拉 2 页降到 1 页、几乎不 INSERT，消除重复拉取与唯一键冲突异常风暴）；test_news_storage +3（增量过滤：只插新的/全旧跳过/无基准全量） | 后端 +3（710 → 713），前端不变（78） |
| 2026-08-11 | **策略撮合 Backtrader 原生化（02-12 spec）**——①A 股撮合组件：`AShareBroker`（T+1 当日买入当日拒卖 / 涨停拒买 / 跌停拒卖 / 板块阈值）、`AShareCommission`（万1佣金最低5元 + 卖出印花税千1）、`AShareSizer`（qty_pct 仓位 + 100 股整手）；②策略统一继承 `ABaseStrategy` 真实下单（`_signal` 双用途 + trades/nav 导出 + 期末平仓），弃 `_emit` 只记信号；③引擎从 bt 成交/analyzers 导出 trades/metrics/nav（删 `_simulate_trades`/`_calc_metrics`），成交口径改**市价单次日开盘成交**；④参数优化 `StrategyOptimizer`（cerebro.optstrategy + `/api/local/strategy/optimize` 端点）；⑤`evaluate_signal`/选股器退役（`/scan` 停用）；新增 test_ashare_broker 6 / test_ashare_commission 5 / test_ashare_sizer 4 / test_strategy_optimizer 4；删 test_strategy_scanner 12 与各策略 evaluate_signal 测试；test_backtester 5→1、test_backtest_engine 15→14、test_strategies 26→12 | 后端 713 → 664（含 12 skipped） |
| 2026-08-11 | **新增 TA-Lib 技术指标库接入（02-13 spec）**——talib 0.7.1 依赖安装（自带 C 库，numpy 2.x 兼容）；数值一致性实证：SMA/RSI 与 indicators 纯函数完全一致（1e-13 级）、MACD 预热 lookback=33、DIF/DEA 收敛后一致 + hist A 股 2 倍口径、输入须 float64 ndarray（list/float32/int64 抛异常）、CDL 形态需足够上下文（吞没≥3 根）、bt.talib 集成（SMA 与 bt.indicators 一致 + MACD line 命名锁定）；新增 test_talib_integration.py 16 用例；**全量遗留 1 个预存失败 test_qmt_http_source_methods::TestGetOrders::test_returns_rich_schema（mock 缺 m_nDirection 字段致 side 空，与本次无关）** | 后端 +16（664 → 680） |
| 2026-08-11 | **新增 K 线形态选股雷达（02-14 spec）**——`pattern_scanner.py`：61 种 CDL 中文映射 + `trade_stock_daily` 批量日K扫描（`_scan_all_raw` 唯一扫描点共享缓存 + `resolve_date` 日期归一化保证缓存 key 一致）+ 聚合统计（看涨/看跌/合计/强信号，方向由信号多数方决定）+ 单形态个股列表（名称走本地 MySQL `trade_stock.stock_name`，实测 1151 只 47s→毫秒级）+ `/api/local/market/patterns` 双端点 + 前端形态雷达页（表格/点击展开/日期回溯/刷新，axios 30s 超时）；新增 test_pattern_scanner.py 22 用例 + patterns.test.ts 4 用例；浏览器验证通过 | 后端 +22（680 → 702），前端 +4（78 → 83） |
| 2026-08-12 | **新增 4 个 AI 工具（补齐 AI 决策闭环）**——形态雷达 `scan_market_patterns`（全市场 CDL 聚合）/ `scan_pattern_stocks`（单形态个股列表+名称填充，非法形态拒调）、策略回测 `backtest_strategy`（Backtrader 撮合指标+信号摘要，nav/trades/图表叠加大数组裁剪）、参数优化 `optimize_strategy`（网格按收益降序+best，results 裁剪 20 行）；新建 tests/test_ai_tools.py 15 用例（参数校验/精简返回/服务透传）；前端 TOOL_LABELS 补 5 个中文标签（含既有漏配 get_5day_intraday）+ chat.test.ts 防漏配列表 +5 | 后端 +15（702 → 717），前端用例不变（83） |

| 2026-09-24 | **持仓偏离 → 交易计划自动作废（spec 28 §2.5）**——用户反馈"盘后的计划居然还出现了老股票的建议，我都已经清仓了"；实测 7 条 active 计划 **executed/cancelled 各 0**（状态机从未被使用），其中 4 条已清仓、1 条加仓过。新增 `tests/test_plan_reconcile.py` 31 例：偏离判定 7（清仓/加仓/减仓/一致/无基线/字符串数字）+ `load_holdings` 的 `None`（不可知）与 `{}`（真空仓）语义区分 4 + `reconcile_plan_status` 7（混合收敛/接口不可用一条不动/真空仓/dry_run/无计划/单条失败不影响/none 报告）+ `prune_reviews` 5（删旧行/空集合保守/异常/`review_day` 计数/不保存不收敛）+ 读取过滤 6（`_load_plans` 持仓过滤/不可知不过滤/volume=0/`review_day` 端到端/`_plan_lines`/`PlanTriggerMonitor.sync` 跳过已清仓与不可知不过滤与收敛异常不影响）+ 留痕 3 + 任务接线 3；既有 `test_trade_plan::test_set_plan_status_success` 与 `test_plan_review::TestApi::test_run端点` 同步更新 | 后端 +37（1702 passed / 15 skipped；collected 1680 → 1717），前端 0（作废计划前端零入口） |
| 2026-09-24 | **盘前晨报 / 盘后复盘 各升为侧边栏独立页（spec 54 §2.5 / spec 55 §2.6）**——用户反馈"盘后复盘只在定时任务里看到能触发、看不见展示"（无头浏览器实测确认卡片行渲染正常，但定时任务页读的是 `task_run_history`，根本不含复盘内容）。后端新增 `plan_review.list_reviews`（筛选后 `by_verdict`/`total` 仍为该日**全量**）/`review_dates`、`morning_brief.recent_trade_dates`，及 `/review/list`、`/review/dates`、`/brief/dates` 三端点（含 `create_app` 注册回归 + 非法 `verdict` 400）。前端新增 `pages/BriefPage.vue`（`/brief`：行业全量双列 + 关注池全量 + 因子覆盖中文映射 + 交易日回溯）与 `pages/ReviewPage.vue`（`/review`：日期切换 + 四态 chip 筛选 + 明细 + 历史趋势 + 立即复盘，明细行跳 `/plans?code=`），两者进侧边栏（紧跟「交易计划」）并加 `KeepAlive include`；`api/brief.ts` 补全后端实际已返回但未声明的字段（`covered`/`min_stocks`/`volatility`/`window`） | 后端 +13（test_plan_review +8、test_morning_brief +3、create_app 注册断言），前端 +18（BriefPage 8 + ReviewPage 10）+ Sidebar/PlansPage 增例；后端 1665 passed / 15 skipped（1680 collected），前端 51 文件 472 用例 + `vue-tsc` exit 0 |

| 2026-09-24 | **修复交易计划页 K 线图「默认进入空白、切页才显示」（spec 22 变更记录 2.2）**——用户反馈「计划里的 K 线图需要切换才能显示，默认进入没加载」。无头浏览器实测复现：默认进入 **0 次** `/kline` 请求、容器 630×400 但无 canvas；侧边栏切走再切回才 `1 次` 请求并画出。根因是 `PlansKlineChart.vue` 只有 `watch(() => [code, planDetail])` 且**没有 immediate**，而该卡是 `v-if="planDetail"` —— 组件正是在"数据到位"那一刻才被创建、props 挂载时已存在，watch 注册后永不触发。修法：首次绘制改由 `onMounted` 负责（与其余 6 个图表组件已有的 `onMounted + watch` 模式对齐）+ 补 `ResizeObserver` 跟随容器尺寸变化。新增 `client/ui/src/components/chart/__tests__/PlansKlineChart.test.ts` **9 例**（含"带着已存在 props 挂载必须立刻请求并绘制"回归断言；**临时去掉修复后 9 例中 7 例失败**，确认是有效护栏） | 前端 +9（472 → 481），`vue-tsc` exit 0 |
| 2026-10-17 | **新增 RAG gold 复核工作台测试（spec 89 §2.8 的人工确认门禁）**——`demo/_build_gold_review.py`（生成自包含 HTML：问题 + gold 原文 + 当前检索 top-5，键盘逐条过）与 `demo/_apply_gold_review.py`（校验并落盘复核结果：改 `cases.json` / `cases.meta.json` / `data_version.txt` + 审计日志）。新增 `tests/test_rag_gold_review.py` **36 例**：payload 组装（gold 全文 / top-N 截断 / gold 缺 chunk 标记 / 不在报告内）+ `</script>` 转义 + `data_version` 与 runner 同口径 + **真实 cases.json 的格式与换行（CRLF）逐字节往返** + 按钮必须携带真 verdict（不是快捷键）的静态断言 + 校验侧（版本 / 覆盖率 / 方向性 / gold 存在性 / 闭集）+ `reviewed` 三条件门禁 + 端到端（dry-run 不写盘 / `--write` 改三文件 + 审计 / **幂等重放不报错** / 部分复核门禁保持关闭 / `--apply-drops`） | 后端 +36（全绿）；真机 L4 由 `playwright-cli` 跑通并抓到 2 个真机才暴露的缺陷（快捷键当 verdict、时间戳记成 UTC） |
| 2026-10-17 | **新增「LLM 复核」判官测试（`tests/test_llm_gold_review.py` 38 例）**——用户不想人工逐条看 300 条，改为**跨模型双判官 + 反方质证框架 + 第三方仲裁**，但复核性质必须可辨：落盘后 `review_source=llm_judge` / `human_reviewed=false`，且不加 `--accept-llm-review` 时 `reviewed` 保持 `false`。测五层契约：① 输出解析（完整/围栏/废话/**截断 JSON 按字段抢救**并标 `_salvaged`/垃圾→None/verdict 闭集）；② **语义归一化**（判官对「已是应拒答」的用例回 `flip_to_abstain` → 归一为 `ok`；`fix_gold` 选中的就是当前 gold → `ok`；方向不符 → 不可用）——不做这层，patch 会被落盘脚本以「方向不符」整份拒绝（真机探针就是这么发现的）；③ **证据逐字核验**（空白无关、改写/拼接/空串一律不过）；④ 调用层（4xx 不重试且必须带响应体原因、5xx 才重试）+ **判官框架选择**（A 正查 / B 反方质证必须真的传下去）；⑤ 门禁语义（LLM 复核加 flag 才开、`human_reviewed` 恒 false、部分复核即使加 flag 也不开） | 后端 +38（全绿）；判官选型踩坑实测记录在 `demo/_llm_gold_review.py` 文件头（`glm-5.3` 应拒答形态无有效 JSON + ReadTimeout、`gpt-6-luna`/`claude-haiku-5-5`/`grok-4.7` 协议不支持、两个 `*-flash-free` 已 `Model is unavailable`，最终用 `longcat-2.5-preview-free` + `beam-free`） |
