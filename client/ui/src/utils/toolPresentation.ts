interface ToolPresentation {
  label: string
  purpose: string
}

/** 已登记工具的中文名称和用途，供对话和指标看板共用。 */
export const TOOL_PRESENTATIONS: ReadonlyMap<string, ToolPresentation> = new Map([
  ['query_trading_day', { label: 'A 股交易日历', purpose: '查询指定日开休市、相邻交易日或区间内的开市日。' }],
  ['calculate_expression', { label: '数值计算', purpose: '按公式和给定数值计算，返回结果、精度及单位。' }],
  // 行情 / 数据
  ['fin_base_stock_indicator_query', { label: '个股基础指标', purpose: '按证券、指标和时间查询价格、成交、财报与公告，并给出字段来源。' }],
  ['fin_base_market_indicator_query', { label: '股票、板块与指数指标查询', purpose: '按标的、周期与时点核对技术指标、板块参与度、日终资金和两融。' }],
  ['fin_base_oper_indicator_query', { label: '上市公司分部经营数据查询', purpose: '核对分产品、行业、地区或渠道的财报数据、披露版本和比较口径。' }],
  ['query_company_event_progress', { label: '上市公司事项进展查询', purpose: '按历史截止核对同一轮回购或分红的公告、金额和实施进展。' }],
  ['query_etf_holdings_comparison', { label: 'ETF 对比与持仓穿透', purpose: '核对可见的基金报告、费率和共同重仓。' }],
  ['query_stock_unlock_reduction', { label: '个股解禁与股东减持查询', purpose: '核对解禁安排、减持计划及实际成交。' }],
  ['query_company_ir_activity', { label: '机构调研与管理层问答', purpose: '核对所问时点公开的活动、参与方和管理层发言。' }],
  ['stock_select', { label: '行情分析选股', purpose: '按真实盘面与行业表现筛选观察候选，并逐只核对依据。' }],
  ['explain_stock_move', { label: '个股涨跌解读', purpose: '对照同一时段的大盘、同行和公开消息。' }],
  ['get_market_quote', { label: '实时行情', purpose: '查询单只证券最近一笔报价的价格、涨跌幅、成交量和盘口。' }],
  ['get_kline_data', { label: 'K线数据', purpose: '查询单只证券日线、周线、月线等周期的价格和成交量。' }],
  ['get_archived_daily_prices', { label: 'MySQL 日线归档', purpose: '读取指定股票和交易日的开盘、最高、最低及收盘价。' }],
  ['get_archived_stock_candidates', { label: '归档选股', purpose: '从通达信归档日线按近五日成交额和涨跌幅筛选 A 股。' }],
  ['get_5day_intraday', { label: '5日分时', purpose: '读取近五日分时的分钟价格、均价和成交量。' }],
  ['get_intraday_data', { label: '指定交易日分时', purpose: '查询单只证券某个交易日的分时行情。' }],
  ['get_qmt_daily_bars', { label: 'QMT 定日日线', purpose: '从 QMT 读取指定交易日已收盘的日线行情。' }],
  ['get_index_daily_bars', { label: '公开指数日线', purpose: '查询已登记指数的历史每日点位。' }],
  ['get_limit_break_events', { label: '炸板股池', purpose: '查询指定交易日的炸板股池、首次封板时点和开板次数。' }],
  ['get_leaderboard_record', { label: '龙虎榜', purpose: '核对指定交易日龙虎榜的覆盖情况和个股上榜记录。' }],
  ['get_daily_fund_flow', { label: '全天分类资金流', purpose: '查询指定收盘交易日的大单分类资金金额。' }],
  ['get_sector_intraday', { label: '板块五分钟行情', purpose: '查询指定板块或个股所属行业在某个交易日的五分钟走势。' }],
  ['get_large_trade_samples', { label: '大单成交样本', purpose: '按日期查询个股的大单成交样本和相关价格变化。' }],
  ['get_disclosure_text', { label: '公告原文', purpose: '读取官方公告原文，支持按指定日期或历史截止时间查询。' }],
  ['analyze_intraday', { label: '分时走势分析', purpose: '分析单只证券当日的盘中走势。' }],
  ['get_intraday_tactics', { label: '分时战术信号', purpose: '根据分时量价和走势形态计算盘中强弱信号。' }],
  ['get_market_overview', { label: '市场概览', purpose: '查看同一交易日的主要指数、涨跌分布和涨跌停统计。' }],
  ['get_market_status', { label: '市场状态', purpose: '根据市场情绪和趋势指标查看当前市场状态。' }],
  ['get_stock_news', { label: '个股新闻', purpose: '查询个股相关新闻和情绪分析。' }],
  ['query_plan_disclosures', { label: '公司公告索引', purpose: '查询指定证券近期公告的标题、日期及原文入口。' }],
  // 形态雷达
  ['scan_market_patterns', { label: '形态雷达', purpose: '扫描市场中的 K 线形态并列出匹配的股票。' }],
  // 板块
  ['get_sector', { label: '板块查询', purpose: '查询板块详情或板块排名。' }],
  ['get_sector_rotation', { label: '板块轮动', purpose: '读取板块轮动排行、日终状态变化与价资归档证据。' }],
  ['get_sector_list', { label: '板块列表', purpose: '列出可查询的行业、概念和地域板块。' }],
  ['get_sector_members', { label: '板块成分股', purpose: '查询指定板块包含的股票代码和名称。' }],
  ['get_sector_sentiment', { label: '板块情绪', purpose: '按涨跌幅和上涨股票占比查看板块情绪排名。' }],
  // 宏观 / 财务 / 研报 / 日历 / 催化剂
  ['get_macro_indicators', { label: '宏观指标', purpose: '查询通胀、景气、利率等宏观经济指标。' }],
  ['get_financial_data', { label: '财务数据', purpose: '查询个股营收、净利润和每股收益等财务数据。' }],
  ['get_report_data', { label: '研报数据', purpose: '查询个股研报的标题、机构和发布日期等索引信息。' }],
  ['get_calendar_events', { label: '财经日历', purpose: '查询经济数据公布、央行决议和政策会议等日程。' }],
  ['get_catalyst_events', { label: '催化剂事件', purpose: '查询有发布机构原文可核对的政策与行业活动日程。' }],
  // 交易
  ['get_portfolio', { label: '账户持仓', purpose: '查询当前账户资产与持仓明细。' }],
  ['get_today_orders', { label: '今日委托', purpose: '查询账户当日的委托、已成交数量和委托状态。' }],
  ['get_today_deals', { label: '今日成交', purpose: '查询账户当日已经发生的买卖成交。' }],
  ['place_order', { label: '下单', purpose: '生成下单告警，展示待核对的交易信息。' }],
  ['cancel_order', { label: '撤单', purpose: '生成撤单告警，展示待核对的委托信息。' }],
  ['generate_trade_plan', { label: '生成交易计划', purpose: '汇总相关数据与策略，生成待确认的交易计划预览。' }],
  ['get_trade_plan', { label: '读取交易计划', purpose: '读取正在生效的交易计划及指定股票的计划状态。' }],
  // 策略
  ['query_strategy', { label: '策略查询', purpose: '查询已注册的策略清单或指定策略的配置。' }],
  ['get_strategy_list', { label: '策略列表', purpose: '列出内置策略和用户自建策略。' }],
  ['get_strategy_detail', { label: '策略详情', purpose: '查看单个策略的参数、适用周期和说明。' }],
  ['scan_strategy', { label: '策略选股', purpose: '按选定策略扫描市场，找出近期出现买入信号的股票。' }],
  ['backtest_strategy', { label: '策略回测', purpose: '在单只股票的历史数据上回测策略并返回绩效和买卖信号。' }],
  ['review_signal', { label: '信号评审', purpose: '结合指标和模型判断单个策略信号的强弱。' }],
  ['backtest_review', { label: '回测评审', purpose: '逐笔复核回测信号及对应因子，查看筛选结果。' }],
  // 简报 / 诊断（spec 62）
  ['get_morning_brief', { label: '盘前晨报', purpose: '汇总盘前市场、行业强度、关注池和持仓计划。' }],
  ['get_post_market_review', { label: '盘后复盘', purpose: '读取同日市场、板块轮动、晨报核验和重点异动证据。' }],
  ['get_factor_research_report', { label: '因子研究报告', purpose: '读取已归档的 Rank IC、分组收益、因子相关性和覆盖缺口。' }],
  ['get_news_sentiment', { label: '新闻情绪', purpose: '提取新闻事件并统计个股和全市场的情绪。' }],
  ['get_data_health', { label: '数据体检', purpose: '核对数据采集覆盖、漏采告警和任务历史。' }],
  ['get_system_health', { label: '系统体检', purpose: '查询系统组件的运行状态和告警投递积压。' }],
  ['get_similar_trades', { label: '相似历史交易检索', purpose: '找出与当前因子情况相似的历史交易并查看盈亏分布。' }],
  ['get_similar_history', { label: '相似K线走势检索', purpose: '找出与当前走势相似的历史 K 线片段及后续收益。' }],
  // spec 89：研报知识库 RAG 混合检索（BM25 + 向量 + RRF + 重排）
  ['search_research_kb', { label: '研报知识库检索', purpose: '在本地研报知识库检索可追溯的资料片段。' }],
  // Agent 记忆（spec 43）
  ['search_memory', { label: '记忆检索', purpose: '检索已保存的历史结论、交易规则和复盘记录。' }],
  ['save_memory', { label: '保存记忆', purpose: '保存用户已认可的结论，供后续对话检索。' }],
  // 文件 / 搜索
  ['list_stock_files', { label: '个股文件', purpose: '列出个股项目及其相关文件。' }],
  ['read_stock_file', { label: '读取文件', purpose: '读取个股项目中指定文件的内容。' }],
  ['write_stock_file', { label: '写入文件', purpose: '将个股分析笔记写入对应项目文件。' }],
  ['web_search', { label: '搜索', purpose: '在公开网页查询新闻、公告和行业动态。' }],
  ['search_deepseek_news', { label: '联网搜索（DeepSeek）', purpose: '通过 DeepSeek 官方搜索查找指定板块和日期范围内的公开报道。' }],
  ['fetch_concept_history', { label: '补查板块日线（DeepSeek）', purpose: '通过 DeepSeek 官方抓取读取同一板块的东方财富历史收盘日线。' }],
  ['get_public_daily_closes', { label: '补查同期收盘价', purpose: '核对相同交易日内指数或已知成分股的每日收盘价。' }],
  ['mcp_tavily_search', { label: '联网搜索（Tavily）', purpose: '通过 Tavily 查找可引用的公开报道。' }],
  ['mcp_tavily_tavily_search', { label: '联网搜索（Tavily）', purpose: '通过 Tavily 查找可引用的公开报道。' }],
  // 工作流内部工具与执行节点
  ['read_action_artifact', { label: '读取工具产物', purpose: '按引用读取工具已保存的结果或其中的片段。' }],
  ['collect_strategy_signals', { label: '采集策略信号', purpose: '为交易计划读取标的的策略评估和触发结果。' }],
  ['collect_plan_fundamentals', { label: '采集计划资料', purpose: '为交易计划读取标的的本地财务、研报和新闻资料。' }],
  ['plan_portfolio_source', { label: '读取计划持仓', purpose: '读取生成交易计划时使用的持仓和标的信息。' }],
  ['plan_holding_recheck', { label: '复核计划持仓', purpose: '在确认计划时重新查询所涉标的的持仓。' }],
  ['show_chart', { label: '展示图表', purpose: '在对话中展示经校验的分析图表。' }],
  ['news.read_pending', { label: '读取待分析新闻', purpose: '读取待处理的新闻记录供后续分析。' }],
  ['reflexion.quote', { label: '复盘读取行情', purpose: '为复盘评审读取标的的报价快照。' }],
  ['signal.edge_vote', { label: '信号边裁评估', purpose: '用当前因子快照复核策略信号。' }],
  ['signal.backtest_snapshot', { label: '读取回测因子', purpose: '为回测评审读取对应交易信号的因子快照。' }],
  ['tdx.mysql.verify_coverage', { label: '核验日线入库覆盖', purpose: '核对指定交易日的日线数据在数据库中的覆盖情况。' }],
  ['tdx.minute.import_batch', { label: '批量导入分钟行情', purpose: '把通达信分钟行情分批写入数据库。' }],
  ['tdx.download_minutes', { label: '下载通达信分钟行情', purpose: '下载目标交易日需要补充的分钟数据。' }],
  ['tdx.download_daily', { label: '下载通达信日线', purpose: '下载目标交易日需要补充的日线数据。' }],
  ['tdx.check_daily_files', { label: '检查通达信日线文件', purpose: '核对本地日线文件及其覆盖范围。' }],
])

export const TOOL_LABELS: Record<string, string> = Object.fromEntries(
  Array.from(TOOL_PRESENTATIONS, ([name, { label }]) => [name, label] as const),
)

export function getToolPresentation(name: string): ToolPresentation {
  return TOOL_PRESENTATIONS.get(name) ?? {
    label: name ? '工具用途未登记' : '工具标识未记录',
    purpose: '',
  }
}
