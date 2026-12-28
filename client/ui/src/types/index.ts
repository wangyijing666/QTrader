/** MySQL 历史兜底数据的时效标注 */
export interface HistoricalDataMeta {
  source?: 'mysql'
  as_of?: string
  stale?: boolean
  date_basis?: 'snapshot_saved'
}

/** 账户资产 */
export interface Asset {
  total_asset: number
  cash: number
  market_value: number
  position_profit?: number | null
}

/** 单条持仓 */
export interface Position {
  stock_code: string
  stock_name: string
  volume: number
  can_use_volume: number
  avg_price: number
  last_price: number
  pre_close?: number
  market_value: number
  profit: number
  profit_ratio: number
  today_profit?: number | null
  today_profit_ratio?: number | null
  today_weight_pct?: number | null
  weight_pct: number
}

/** 当日持仓明细的一行，清仓后数量为零且成本、持仓盈亏可缺失。 */
export interface HoldingRow extends Omit<Position, 'avg_price' | 'last_price' | 'pre_close' | 'profit' | 'profit_ratio'> {
  avg_price: number | null
  last_price: number | null
  pre_close?: number | null
  profit: number | null
  profit_ratio: number | null
  cumulative_profit: number | null
  cumulative_profit_ratio: number | null
  today_net_profit?: number | null
  today_net_profit_ratio?: number | null
  today_net_profit_reason?: string
  cumulative_net_profit?: number | null
  cumulative_net_profit_ratio?: number | null
  cumulative_net_profit_reason?: string
  today_settlement_fees?: { total: number; commission: number | null; stamp_tax: number | null; transfer_fee: number | null } | null
  today_settlement_source?: string
  position_ratio: number | null
  is_closed: boolean
  today_deals: TradeDeal[]
}

/** 组合概要 */
export interface PortfolioSummary {
  total_asset?: number
  cash?: number
  market_value?: number
  position_profit?: number | null
  total_profit: number
  total_profit_ratio: number
  today_profit: number | null
  today_profit_ratio: number | null
  today_profit_reason?: string
  today_net_profit?: number | null
  today_net_profit_ratio?: number | null
  today_net_profit_reason?: string
  holding_count: number
  profit_count: number
  loss_count: number
  today_profit_count: number
  today_loss_count: number
  position_ratio: number
  positions: Position[]
  positions_ok?: boolean
  positions_verified?: boolean
  holding_rows?: HoldingRow[]
  trade_date?: string
  read_at?: string
}

/** 实时行情 — 匹配 API 返回字段 */
export interface Quote {
  instrument_kind?: 'index'
  code: string
  name: string
  as_of?: string | null
  source?: string
  status?: string
  reason_code?: string | null
  source_reason?: string | null
  cached?: boolean
  checked_at?: string
  market_open?: boolean | null
  trade_date?: string | null
  source_updated_at?: string
  close_verification?: { source: string; data_source: string; trade_date: string; close_price: string }
  fallback_from?: string
  fallback_reason?: string
  last_price: number
  open?: number | null
  high?: number | null
  low?: number | null
  last_close?: number | null
  volume?: number | null
  amount?: number | null
  change?: number | null
  change_pct?: number | null
  amplitude?: number | null
  up_stop?: number | null
  down_stop?: number | null
  turnover_rate?: number | null
  market_cap?: number | null
  float_cap?: number | null
  total_volume?: number | null
  float_volume?: number | null
  exchange?: string
  ask_prices?: number[]
  ask_vols?: number[]
  bid_prices?: number[]
  bid_vols?: number[]
}

/** 分时数据 — 匹配 API 返回字段 */
export interface IntradayData {
  code: string
  instrument_kind?: 'index'
  trade_date?: string  // 分时数据对应的交易日，格式 YYYYMMDD
  pre_close: number | null
  pre_close_reason?: string | null
  pre_close_date?: string | null
  times: string[]     // ["0931","0932",...]
  prices: number[]
  avg_prices: (number | null)[]
  volumes: (number | null)[]
  amounts: (number | null)[]
  opens: (number | null)[]
  highs?: (number | null)[]
  lows?: (number | null)[]
  ohlcv_conflicts?: string[]
  seed_prices?: number[]  // 前一天收盘价（约 60 根），给前端 MACD 种子用
  source?: string
  as_of?: string
  stale?: boolean
  point_sources?: string[]
  qmt_latest_available_date?: string
  point_fallback_reasons?: (string | null)[]
  missing_times?: string[]
  fallback_from?: string
  fallback_reason?: string
}

/** 分时 ML 双向概率，接口单位为 0 到 1 */
export interface IntradayMlProbability {
  buy_threshold: number
  sell_threshold: number
  points: Array<{ time: string; buy_prob: number; sell_prob: number }>
}

/** 分时走势分析（07-02-SPEC）：规则提炼 + LLM 自然语言解读 */
export interface IntradayAnalysis {
  code: string
  as_of: string                              // 数据截至 "YYYY-MM-DD HH:MM"
  session: 'intraday' | 'closed'             // 盘中 / 已收盘
  verdict: '偏强' | '偏弱' | '中性' | null   // LLM 强/弱倾向（解析失败为 null）
  text: string                               // 四段解读全文
  available: boolean                         // LLM 是否成功产出
  metrics?: Record<string, any>
  error?: string
}

/** 5 日分时叠加 — 单日数据 */
export interface FiveDayItem {
  date: string          // "0713"
  weekday: string       // "周一"
  prices: (number | null)[]     // 对齐到 240 分钟网格
  avg_prices: (number | null)[]
  volumes: (number | null)[]
}

/** 5 日分时叠加返回 */
export interface FiveDayData {
  code: string
  pre_close: number | null
  days: FiveDayItem[]
  source?: 'tdx_file' | 'qmt_shared'
  as_of?: string
  last_minute_at?: string
  stale?: boolean
}

/** K线数据 — 匹配 API 返回字段 (dates 而非 times) */
export interface KlineData {
  code: string
  period: string
  dates: string[]       // ["20260707", ...]
  close: number[]
  open: number[]
  high: number[]
  low: number[]
  volume: number[]
  amount?: number[]
  // QMT 兜底时带这三个字段（source="mysql" 表示来自 MySQL 历史数据）
  source?: 'mysql' | 'qmt_shared'
  as_of?: string       // 数据截止日期
  stale?: boolean      // true 表示数据已过期
  aggregation?: 'daily'
  partial_dates?: string[]
}

/** 策略元数据 */
export interface StrategyMeta {
  key: string
  name: string
  description: string
  enabled: boolean
  timeframe?: string
  kind?: string
  tags?: string[]
  params?: Record<string, any>
}

/** 策略详情 */
export interface StrategyDetail extends StrategyMeta {
  code?: string
  signal_logic?: string
  created_at?: string
  updated_at?: string
}

/** QMT HTTP 配置 */
/** QMT 共享内存配置 */
export interface QmtSharedConfig {
  enabled: boolean
  auto_inject: boolean
  loader_memory: string
  request_memory: string
  result_memory: string
  data_path: string
  request_timeout: number
  account_type: string
  account_id: string
  account_id_set?: boolean
}

/** 数据源配置（当前仅 QMT 共享内存；接口保留可切换结构） */
export interface DataSourceConfig {
  revision: string
  reload_pending: boolean
  active: 'qmt_shared'
  available: string[]
  qmt_shared: QmtSharedConfig
}

/** 连接状态 */
export interface HealthStatus {
  connected: boolean
  disabled?: boolean
  source?: string
  account_id: string
  last_check: string
  error: string
}

/** API 标准响应（后端错误统一走 msg 字段，如 {"code":400,"msg":"..."}） */
export interface ApiResponse<T = any> {
  code: number
  account_revision?: string
  message?: string
  msg?: string
  /** 部分端点错误走 error 字段（如 picks_api 的 {"code":400,"error":"..."}） */
  error?: string
  data: T
}

/** 盘后复盘单条记录（spec 55，MySQL plan_reviews）

 * verdict 由规则产出（价格路径 × 计划条件），不调用 LLM：
 * triggered=触及计划位 / deviation=未触及但偏离较大 / not_triggered=未触及 / no_data=当日无行情
 */
export interface PlanReviewItem {
  review_date: string
  stock_code: string
  stock_name: string
  verdict: 'triggered' | 'deviation' | 'not_triggered' | 'no_data' | string
  summary: string
  suggested_action: string
  created_at: string
  reasons_json?: string
  legacy?: boolean
  versions?: PlanReviewVersion[]
}

export interface PlanReviewVersion {
  plan_version_id: number
  origin_trace_id: string | null
  confirmed_at: string
  effective_until: string
  legacy: boolean
  minute_coverage: { available: number; expected: number; complete: boolean }
  conditions: (PlanCondition & {
    result: 'touched' | 'not_touched' | 'insufficient_data' | 'manual_check'
    evidence: { kind: 'minute' | 'quote'; source: string; price: string; end_at?: string; as_of?: string } | null
  })[]
  recorded_alerts: { alert_id: string; condition_id: string; fired_at: string
    quotes: { source: string; as_of: string; price: string }[] }[]
}

/** 某日复盘明细（GET /review/list，spec 55 §2.6 独立页面） */
export interface ReviewDay {
  date: string | null
  items: PlanReviewItem[]
  /** 该日**全量**四态计数（不受 verdict 筛选影响） */
  by_verdict: Record<string, number>
  total: number
  filtered: number
  verdict_filter?: string | null
}

/** 有复盘的交易日 + 四态计数（GET /review/dates，日期切换与历史趋势） */
export interface ReviewDateStat {
  date: string
  total: number
  triggered?: number
  deviation?: number
  not_triggered?: number
  no_data?: number
}

// ── 大盘 + 板块复盘（spec 61 Phase 1，MySQL review_market_daily） ──

/** 复盘指数收盘日线。旧归档可能缺来源，缺可信前收时不计算涨跌。 */
export interface ReviewIndexItem {
  code: string
  name: string
  open: number
  high: number
  low: number
  close: number
  volume: number
  amount: number
  prev_date?: string | null
  change_pct: number | null
  source?: string
}

/** 全市场广度（由 trade_stock_daily 全市场日K自算，可回溯） */
export interface ReviewBreadth {
  date?: string
  total?: number
  /** 停牌/新股（无前收）被剔除的数量 */
  excluded?: number
  up?: number
  down?: number
  flat?: number
  up_ratio?: number
  gt5?: number
  lt_minus5?: number
  limit_up?: number
  limit_down?: number
  median_chg?: number
  equal_weight_chg?: number
  amount_total?: number
  amount_ma5?: number
  amount_ratio?: number
}

/** 情绪（涨停/跌停/炸板/连板高度，日K自算口径） */
export interface ReviewSentiment {
  date?: string
  limit_up?: number
  limit_down?: number
  /** 最高触板但收盘未封 */
  broken?: number
  max_streak?: number
  max_streak_code?: string
  prev_limit_up?: number
  trend?: 'up' | 'down' | 'flat' | string
}

/** 单个行业的日度表现 */
export interface ReviewSectorItem {
  industry: string
  n: number
  chg: number
  up_ratio: number
  momentum_5d: number
  leader_code: string
  leader_name: string
  leader_chg: number
  amount: number
}

export interface ReviewSectorRanking {
  date?: string
  n_industries?: number
  ranking?: ReviewSectorItem[]
  top?: ReviewSectorItem[]
  bottom?: ReviewSectorItem[]
}

/** 某日大盘+板块复盘（GET /review/market，spec 61 Phase 1） */
export interface MarketReview {
  date: string | null
  trade_date?: string | null
  indices: ReviewIndexItem[]
  breadth: ReviewBreadth
  sentiment: ReviewSentiment
  sectors: ReviewSectorRanking
  /** 定调：普涨/普跌/结构分化/指数失真/缩量整理 */
  tone: string
  tone_reason: string
  /** LLM 叙述（只解读数字，可为空 = 降级） */
  narrative: string
  created_at?: string | null
  errors?: string[]
}

/** 有市场复盘的交易日 + 定调（GET /review/market/dates） */
export interface MarketReviewDateStat {
  date: string
  tone: string
}

// ── 个股「日K × 分时」复盘（spec 61 Phase 2，MySQL review_stock_daily） ──
//
// ⚠️ 命名边界：本文件里 `MarketBreadth` / `MarketSentiment` 属于**行情页**（OverviewSection
// / SentimentSection 在用），`ReviewBreadth` / `ReviewSentiment` 属于复盘页 —— 两组语义不同、
// 数据源不同（在线扫描 vs 全市场日K自算），**不要合并或改名**，改名会牵连行情页。

/** 次日关键价位的一条：`label` 说明这个价位怎么来的（MA10 / 当日最低 / 分时密集区下沿…）
 *  —— 只给数字用户无法判断可信度，所以标签必须一起展示 */
export interface ReviewLevel {
  price: number
  label: string
}

/** 日K侧指标（后端 `stock_review.daily_metrics`）
 *  字段全部可选是**契约要求**：日K不足 2 根时后端只回 `{ma_state:"数据不足", note}`，
 *  停牌/新股甚至整块 `{}` —— 前端一律按"可能缺"渲染，缺就显示 —（不要补 0） */
export interface ReviewStockDaily {
  as_of?: string
  close?: number
  prev_close?: number
  chg_pct?: number
  ma5?: number | null
  ma10?: number | null
  ma20?: number | null
  ma60?: number | null
  /** 多头排列 / 空头排列 / 缠绕 / 数据不足 */
  ma_state?: string
  /** 收盘站上的均线，如 `["ma20"]` */
  above_ma?: string[]
  /** 60 日位置分位（0=区间最低，100=区间最高） */
  pos_60d?: number | null
  win60_high?: number | null
  win60_low?: number | null
  /** 量比（当日量 / 前 5 日均量） */
  vol_ratio?: number | null
  /** 放量拉升 / 放量滞涨 / 缩量回调 / 缩量整理 / 常态 / 量能基准不足 */
  volume_pattern?: string
  amplitude?: number | null
  body_pct?: number | null
  upper_shadow_pct?: number | null
  lower_shadow_pct?: number | null
  gap_pct?: number | null
  /** 收盘在当日最高最低区间中的位置（0=收在最低，100=收在最高） */
  close_position?: number | null
  trend_5d?: number | null
  trend_20d?: number | null
  note?: string
}

/** 分时侧指标（后端 `stock_review.intraday_metrics`）
 *  无分时时后端给 `path="无分时数据"` + 数值字段 `null` + `dense_zone=[null,null]`；
 *  前端据此显示 —，**不要当成异常**（历史日分时不可回补，这会是常态） */
export interface ReviewStockIntraday {
  bars?: number
  pre_close?: number
  open?: number
  close?: number
  open_chg?: number | null
  high?: number
  /** 日内最高出现时间（HHMM） */
  high_time?: string | null
  low?: number
  low_time?: string | null
  high_chg?: number | null
  low_chg?: number | null
  /** 分时均价线末值（VWAP） */
  vwap?: number | null
  /** 收盘相对均价线偏离（%），正=收在均价上方 */
  close_vs_vwap?: number | null
  /** 尾盘方向（尾段涨跌幅 %） */
  tail_dir?: number | null
  /** 早盘 / 尾盘成交额占比（0~1） */
  head_amt_ratio?: number | null
  tail_amt_ratio?: number | null
  /** 高开低走 / 高开高走 / 低开高走 / 低开低走 / 平开上行 / 平开震荡 / 无分时数据 */
  path?: string
  /** 成交密集区 [下沿, 上沿]；无数据时 `[null, null]` */
  dense_zone?: (number | null)[]
  note?: string
}

/** 单只个股的「日K × 分时」复盘（GET /review/stocks 的 items 元素）
 *  - `pattern` 六态（趋势健康/顶部预警/超跌反弹/派发嫌疑/缩量回调/中性观望，另可能 `无日K数据`）
 *    由后端结合矩阵规则产出；前端**原样显示**未知值（不吞文案，便于后端加态时前端不静默）
 *  - `plan_verdict` 复用 55-SPEC 四态，在 Phase 2 里**降级为个股层的一个字段**（不再是复盘全部）
 */
export interface ReviewStockItem {
  trade_date: string
  stock_code: string
  stock_name: string
  industry: string
  daily: ReviewStockDaily
  intraday: ReviewStockIntraday
  /** 后端 `key_levels` 产出：支撑/压力各最多 3 条（由近到远） */
  levels: { support?: ReviewLevel[]; resistance?: ReviewLevel[]; basis?: string }
  pattern: string
  pattern_reason: string
  plan_verdict: 'triggered' | 'deviation' | 'not_triggered' | 'no_data' | '' | string
  plan_summary?: string
  /** LLM 叙述（可选；失败降级空串，空串不占位） */
  narrative: string
  created_at?: string | null
}

/** 某日个股复盘（GET /review/stocks；无数据返回 `{date:null, items:[], by_pattern:{}}`）
 *  `warnings`/`note` 只在生成端点（`/stocks/run`）返回，读取端点没有 —— 故可选 */
export interface ReviewStockDay {
  date: string | null
  items: ReviewStockItem[]
  /** pattern 计数（卡片抬头汇总用） */
  by_pattern: Record<string, number>
  /** 子项降级留痕（日K缺失 / 分时抓取失败 / 分时日期不匹配…） */
  warnings?: string[]
  note?: string
}

/** 生成个股复盘的结果（POST /review/stocks/run，比 GET 多统计与降级信息） */
export interface ReviewStockRun extends ReviewStockDay {
  reviewed: number
  saved: number
  /** 找不到复盘交易日等整体失败（此时无 items） */
  error?: string
}

/** 定时任务日志条目 */
export interface TaskLogItem {
  ts: string
  msg: string
}

/** 定时任务执行历史条目（task_run_history） */
export interface TaskHistoryItem {
  id: number
  task_key: string
  task_name: string
  status: string // running/completed/cancelled/failed/postponed/skipped
  started_at: string | null
  finished_at: string | null
  result: Record<string, any> | null
  error: string | null
}

export type CollectionScope =
  | { stock_code: string }
  | { news_kind: 'articles'; start_date: string; end_date: string; stock_code?: string }
  | { news_kind: 'watch'; trade_date: string }
  | { indicator: string }
  | { start_date: string; end_date: string }
  | { source: string }
  | { report_kind: 'brief' | 'review' }

export interface CollectionScopeOption {
  value: string
  label: string
}

export interface CollectionProgress {
  phase: string
  unit: '只' | '项' | '天' | '家'
  done: number
  total: number | null
  current: string | null
  batch: string | null
  metrics: Record<string, [number, string]>
}

export interface CollectionStatus {
  key: string
  running: boolean
  cancel_requested: boolean
  scope: CollectionScope | null
  scope_options: CollectionScopeOption[]
  collection_progress?: CollectionProgress | null
  last_attempt: TaskHistoryItem | null
}

/** 定时任务条目（定时任务中心，spec 17） */
export interface TaskItem {
  key: string
  name: string
  desc: string
  schedule: string
  maintenance_only?: boolean
  source: string
  running: boolean
  phase?: KlineImportPhase | null
  file_progress?: KlineFileProgress | null
  write_progress?: KlineWriteProgress | null
  collection_progress?: CollectionProgress | null
  target_date?: string | null
  gap_month?: string | null
  scope?: CollectionScope | null
  scope_options?: CollectionScopeOption[]
  last_started_at: string | null
  last_run_at: string | null
  last_result: Record<string, any> | null
  last_error: string | null
  cancel_requested: boolean
  cancelled: boolean
  log: TaskLogItem[]
}

export type KlineImportPhase =
  | 'checking_mysql' | 'checking_files' | 'downloading' | 'verifying_files'
  | 'importing_mysql' | 'saving_mysql' | 'verifying_mysql'

export interface KlineFileProgress {
  processed: number
  total: number
}

/** 最后写入阶段已经提交的日线、指数和校验记录数。 */
export interface KlineWriteProgress {
  processed: number
  total: number
}

/** 数据中心的日 K 覆盖，与导入任务结果独立。 */
export type KlineCoverageStatus = 'ready' | 'partial' | 'missing' | 'pending' | 'closed' | 'future' | 'unknown'

export interface NewsCalendarDay {
  date: string
  article_count: number | null
  stock_count: number | null
}

export interface NewsCalendar {
  month: string
  today: string
  days: NewsCalendarDay[]
}

export interface KlineCalendarDay {
  date: string
  status: KlineCoverageStatus
  valid_count: number | null
  baseline_count: number | null
  coverage_ratio: number | null
  reason: 'calendar_unverified' | 'missing_baseline' | null
  can_import: boolean
}

export interface KlineCalendar {
  month: string
  today: string
  latest_trade_date: string | null
  checked_at: string
  scheduled_at: string
  coverage_threshold: number
  days: KlineCalendarDay[]
}

/** 所选日的通达信本机日线检测结果。 */
export interface KlineFileCheck {
  date: string
  status: 'ready' | 'partial' | 'missing' | 'writing'
  valid_count: number
  reference_count: number
  latest_date: string | null
  checked_at: string
}

/** 关联日期的日线导入结果，旧批次记录保留批次条数。 */
export interface KlineImportEntry {
  id: number
  status: string
  trigger: 'scheduled' | 'manual' | null
  started_at: string
  finished_at: string | null
  matched_by: 'target' | 'batch' | 'run_day'
  min_date: string | null
  max_date: string | null
  rows_inserted: number | null
  failed_codes: number | null
  reason: string | null
}

/** 数据缺口条目（数据补充告警，spec 46） */
export interface DataGapItem {
  task_key: string
  task_name: string
  /** kline=日K数据落库新鲜度；task=任务最近成功采集时间 */
  kind: 'kline' | 'task'
  last_date: string
  expected_date: string
  missing_days: string[]
  missing_count: number
  truncated?: boolean
  message: string
  suggest: string
}

/** 数据缺口自检报告（GET /api/local/tasks/gaps） */
export interface DataGapReport {
  checked_at: string
  expected_date: string | null
  has_gap: boolean
  gap_count: number
  gaps: DataGapItem[]
  message: string
  error?: string
}

/** 数据完整性看板 — 单张采集表的清单与新鲜度（spec 47） */
export interface DataInventoryTask {
  task_key: string
  task_name: string
  table: string
  date_field: string | null
  entity_field: string | null
  /** trade_day=按数据日期比最近交易日；run=按最近成功采集比应采集日 */
  fresh_mode: 'trade_day' | 'run'
  /** information_schema 估算行数（InnoDB 估算，UI 需标注 ≈） */
  row_count: number
  row_count_estimated: boolean
  entity_count: number | null
  /** 最新日期的行数/标的数（覆盖率，仅 coverage 表返回） */
  latest_date_rows: number | null
  latest_date_stocks: number | null
  data_min_date: string | null
  data_max_date: string | null
  data_max_period: string | null
  macro_latest?: { indicator: string; period: string; value: number; unit: string }[]
  report_summary?: { forecast_year: number | null; forecast_stocks: number; profit_stocks: number }
  fast_news?: {
    row_count: number
    latest_published_at: string | null
    scan_date: string | null
    last_cutoff_at: string | null
    watched_codes: number | null
    pending_windows: number | null
  } | { error: string }
  /** 数据侧最近写入时间（仅 run 模式表返回） */
  last_ingest_at: string | null
  /** task_run_history 最近一次成功采集时间 */
  last_success_at: string | null
  expected_date: string | null
  fresh: 'fresh' | 'warn' | 'stale' | 'idle' | 'unknown' | 'running'
  /** trade_day=缺失交易日数；run=落后日历天数 */
  lag_days: number | null
  note: string | null
  error: string | null
}

/** 数据完整性看板报告（GET /api/local/tasks/inventory） */
export interface DataInventory {
  checked_at: string
  expected_date: string | null
  summary: {
    total: number
    fresh: number
    warn: number
    stale: number
    idle: number
    unknown: number
    [k: string]: number
  }
  tasks: DataInventoryTask[]
}

/** 交互式动作按钮（AI 输出中嵌入，前端渲染为可点击按钮） */
export interface InteractiveAction {
  type: 'button'
  label: string
  command: string
  style: 'primary' | 'secondary'
}

/** 意图澄清的候选方向（点击后原样作为用户消息发出） */
export interface ClarifyOption {
  label: string
  command: string
}

/** 意图澄清请求：问题 + 候选方向；用户也可直接在输入框自由作答 */
export interface ClarifyRequest {
  id?: string
  task_question?: string
  question: string
  options: ClarifyOption[]
  model_suggested?: boolean
  allow_free_input: boolean
}

/** 已消费的澄清及其发起轮，用于在同一会话内回溯。 */
export interface ClarificationLink {
  clarification_id: string
  origin_trace_id: string
  task_id: number
}

/** 本轮执行事实与对用户有意义的来源。 */
export interface ChatAnalysisProcess {
  steps?: string[]
  sources?: string[]
  entries?: ChatProgressEntry[]
}

/** SSE 与会话历史共用的执行记录。 */
export interface ChatProgressEntry {
  id: string
  title: string
  summary?: string
  state: 'running' | 'done' | 'reused' | 'no_data' | 'stale' | 'failed' | 'waiting' | 'stopped' | 'unconfirmed'
  tool?: {
    name: string
    parameters?: Array<{ label: string; value: string }>
    purpose?: string
    duration_ms?: number
    attempts?: number
    data_source?: string
    freshness_status?: string
    freshness_as_of?: string
  }
}

/** 由展示工具固化的当轮行情数据。 */
export interface ChatChart {
  type: 'line' | 'bar'
  title: string
  date: string
  basis: string
  unit: '%' | '元' | '点'
  labels: string[]
  series: Array<{
    name: string
    values: Array<number | null>
    prices?: Array<number | null>
    price_unit?: '元' | '点'
  }>
}

export interface ChatDelivery {
  presentation?: {
    version: 1
    excerpts: Array<{ task_id: number; role: 'lead' | 'gap'; text: string }>
  }
  coverage?: 'completed' | 'partial' | 'no_data' | 'failed' | 'needs_clarification' | 'needs_confirmation'
  outcomes?: Array<{ kind: string; status: string }>
  process?: ChatAnalysisProcess
  chart?: ChatChart
}

/** 服务端对原始图片的回执，原图按会话与原消息定位。 */
export interface ChatImageReceipt {
  image_index?: number
  session_id: string
  source_trace_id: string
  filename: string
  media_type: string
  size_bytes: number
  sha256: string
}

/** 聊天消息 */
export interface ChatMessage {
  images?: ChatImageReceipt[]
  image?: ChatImageReceipt
  role: 'user' | 'assistant'
  content: string
  trace_id?: string
  delivery?: ChatDelivery
  resumed_clarifications?: ClarificationLink[]
  tool_infos?: ToolCallInfo[]
  interactive_actions?: InteractiveAction[]
  /** 本流已生成系统确认卡：正文默认折叠（确认卡为唯一完整展示） */
  collapseBody?: boolean
  /** 本次对话统计（SSE done 事件返回） */
  stats?: {
    llm_calls?: number
    tool_calls?: number
    observed_tool_calls?: number
    total_messages?: number
  }
}

/** 会话摘要（列表用） */
export interface SessionSummary {
  key: string
  title: string
  created_at: string
  updated_at: string
  msg_count: number
}

/** 后端消息记录（含 tool_calls） */
export interface MessageItem {
  images?: ChatImageReceipt[]
  image?: ChatImageReceipt
  role: string
  content: string
  trace_id?: string
  completion?: ChatDelivery
  resumed_clarifications?: ClarificationLink[]
  stats?: ChatMessage['stats'] | null
  tool_results?: Array<{
    tool_call_id: string; content?: string; success?: boolean; task_id?: number; duration_ms?: number
    evidence_span_id?: string; attempts?: number; reason_code?: string; reused?: boolean
  }>
  tool_calls?: any[]
  tool_call_id?: string
  thinking?: string  // 旧版会话字段
}

/** 工具调用信息 */
export interface ToolCallInfo {
  name: string
  task_id?: number
  call_id?: string
  evidence_span_id?: string
  attempts?: number
  reason_code?: string
  reused?: boolean
  label: string
  args: Record<string, any>
  done: boolean
  ok?: boolean
  summary?: string
  steps?: string  // 工具执行步骤描述（中文）
  duration_ms?: number  // 工具执行耗时（毫秒）
}

/** SSE 聊天事件类型 */
export type ChatEventType = 'meta' | 'tool' | 'tool_result' | 'tool_progress' | 'turn_progress' | 'chunk' | 'done' | 'error' | 'circuit_break' | 'clarify'

/** AI 交易告警：只展示风险与人工处理提示，不提供执行入口。 */
export interface OrderProposal {
  alert_type?: 'order' | 'cancel'
  proposal_id?: number
  order_id?: string
  stock_code?: string
  stock_name?: string
  side?: string
  qty?: number
  price?: number
  status?: string
}

/** SSE 聊天事件 */
export interface ChatEvent extends ChatDelivery {
  images?: ChatImageReceipt[]
  image?: ChatImageReceipt
  progress?: ChatProgressEntry
  clarifications?: ClarifyRequest[]
  resumed_clarifications?: ClarificationLink[]
  reason?: string
  session_id?: string
  trace_id?: string
  task_id?: number
  call_id?: string
  evidence_span_id?: string
  stage?: string
  attempt?: number
  attempts?: number
  outcome?: string
  reason_code?: string
  reused?: boolean
  name?: string
  args?: Record<string, any>
  content?: string
  message?: string
  plan_confirmation?: PlanFlowConfirm
  /** 交易告警卡载荷（place_order / cancel_order 返回 alert_only 时出现） */
  order_proposal?: OrderProposal
  // 工具相关字段（tool/tool_result/tool_progress 事件）
  label?: string
  steps?: string
  ok?: boolean
  summary?: string
  step?: string
  detail?: string
  duration_ms?: number
  stats?: ChatMessage['stats']
  // clarify 事件（意图模糊时的澄清请求）
  question?: string
  options?: ClarifyOption[]
  allow_free_input?: boolean
}

/** 交易计划触发告警（29-SPEC：WS plan_alert 广播/当日告警列表） */
export interface PlanAlertMsg {
  alert_id: string
  stock_code: string
  stock_name?: string
  trigger_type: 'take_profit' | 'stop_loss' | 'add_plan' | 'tactics'
  label: string
  trigger_text: string
  price: number | null
  last_price: number | null
  plan_action?: string
  fired_at?: string
}

/** 今日成交的只读投影 */
export interface TradeDeal {
  stock_code: string
  stock_name: string
  side: string
  time?: string | null
  price: number
  volume: number
}

/** 今日委托 */
export interface TradeOrder extends TradeDeal {
  traded: number | null
  status: string
  is_done: boolean | null
}

export type TradeActivityResponse<T> = ApiResponse<T[] | null> & {
  source?: 'qmt_shared'
  trade_date?: string
  read_at?: string
}

export type TradeActivityState<T> =
  | { status: 'idle' | 'loading' }
  | { status: 'unavailable'; message: string }
  | { status: 'ready'; rows: T[]; trade_date: string; read_at: string }

/** 涨跌停汇总统计 */
export interface MarketQuoteExclusions {
  excluded_count?: number
  excluded_reasons?: Record<string, number>
}

export interface LimitUpDownStats extends HistoricalDataMeta, MarketQuoteExclusions {
  sample_count?: number
  universe?: string
  trade_date?: string | null
  trade_date_warning?: string
  timestamp: string
  is_trading_time: boolean
  limit_up: {
    count: number
    stocks: LimitUpDownStock[]
    first_board: number
    consecutive: number
    max_consecutive: number
  }
  limit_down: {
    count: number
    stocks: LimitUpDownStock[]
    first_board: number
    consecutive: number
    max_consecutive: number
  }
  ratio: number | null
  blown_up_count: number
  blown_up_rate: number
  blown_up: {
    count: number
    stocks: LimitUpDownStock[]
  }
  /** 按行业聚合的涨跌停分布（完整全市场列表） */
  sector_distribution?: SectorLimitDistribution[]
}

export interface SectorLimitDistribution {
  sector: string
  limit_up_count: number
  limit_down_count: number
  blown_up_count: number
  total_count: number
  limit_up_ratio: number
  limit_down_ratio: number
  blown_up_ratio: number
  leader_code: string
  leader_name: string
  leader_change_pct: number | null
}

export interface MarketAnomalyEvent {
  type: string
  label: string
  stock_code: string
  stock_name: string
  last_price: number
  change_pct: number
  delta_pct?: number | null
  volume_ratio?: number | null
  detected_at: string
  source_at?: string
  observed_at?: string
}

export interface MarketAnomalies {
  timestamp: string
  checked_at?: string | null
  trade_date?: string
  scanned: number
  expected?: number
  missing_limits?: number
  status?: string
  elapsed_seconds: number
  events: MarketAnomalyEvent[]
  error?: string
}

/** 涨跌停个股 */
export interface LimitUpDownStock {
  code: string
  name: string
  last_price: number
  change_pct: number
  sector?: string
  consecutive_count?: number
  consecutive_truncated?: boolean
  prices?: number[]
}

/** 新闻条目 */
export interface NewsItem {
  id: number
  title: string
  source: string
  url: string
  summary: string
  sentiment: 'bullish' | 'bearish' | 'neutral' | null
  sentiment_reason: string
  related_stocks: string[]
  related_sectors: string[]
  publish_time: string
  fetched_at: string
  analyzed_at: string
}

/** 新闻列表响应 */
export interface NewsResponse {
  total: number
  page: number
  page_size: number
  items: NewsItem[]
}

/** 研报记录（trade_report_consensus，东财评级行 + 同花顺一致预期行） */
export interface ReportItem {
  broker: string
  report_date: string
  rating: string
  target_price: number | null
  title: string
  url: string
  eps_forecast_current: number | null
  eps_forecast_next: number | null
  revenue_forecast: number | null
  source_file: 'eastmoney' | 'ths_consensus'
  created_at: string
}

/** 研报评级分布项（买入/增持/中性/减持/卖出） */
export interface RatingDistItem {
  label: string
  count: number
  pct: number
}

/** 研报列表响应（分页 + 评级分布） */
export interface ReportResponse {
  total: number
  page: number
  page_size: number
  items: ReportItem[]
  rating_dist: RatingDistItem[]
}

/** 策略统计 */
export interface StrategyCounts {
  total: number
  enabled: number
  disabled: number
}

/** 涨跌分布——单个分类的统计（9 区间） */
export interface BreadthCategory {
  le_minus5: number      // <= -5%
  minus5_minus3: number  // -5 ~ -3%
  minus3_minus1: number  // -3 ~ -1%
  minus1_0: number       // -1 ~ 0%
  flat: number           // 0%
  '0_1': number          // 0 ~ 1%
  '1_3': number          // 1 ~ 3%
  '3_5': number          // 3 ~ 5%
  ge_5: number           // >= 5%
}

/** 涨跌分布（个股 + ETF） */
export interface MarketBreadth {
  stocks: BreadthCategory
  etfs: BreadthCategory
  total_stocks: number
  total_etfs: number
}

/** 大盘指数行情（简化版） */
export interface IndexQuote {
  code: string
  name: string
  last_price: number
  change: number
  change_pct: number
  open: number
  high: number
  low: number
  volume: number
  amount: number
}

/** 市场概览响应 */
export interface MarketOverview extends HistoricalDataMeta {
  trade_date_warning?: string
  sample_warning?: string
  universe?: string
  listed_count?: number
  timestamp: string
  indices: IndexQuote[]
  breadth: MarketBreadth
  dated?: MarketQuoteExclusions & {
    as_of: string
    date_basis: 'tick_trade_date'
    indices: IndexQuote[]
    breadth: MarketBreadth | null
  }
}

/** 情绪单项指标（无法计算时 value/signal/score 为 null） */
export interface SentimentIndicator {
  value: number | null
  signal: string | null
  score: number | null
}

/** 市场情绪综合指标（§12.3） */
export interface MarketSentiment extends HistoricalDataMeta, MarketQuoteExclusions {
  trade_date?: string
  sample_count?: number
  universe?: string
  amount_missing?: number
  volume_warning?: string
  history_warning?: string
  latest_as_of?: string
  timestamp: string
  composite_score: number
  composite_label: string
  indicators: {
    up_down_ratio: SentimentIndicator
    up_down_count_ratio: SentimentIndicator
    volume_change: SentimentIndicator
    limit_up_down_ratio: SentimentIndicator
    big_cap_up_ratio: SentimentIndicator
    small_cap_up_ratio: SentimentIndicator
    market_breadth: SentimentIndicator
    yesterday_limit_up_avg: SentimentIndicator
    continue_rate: SentimentIndicator
    new_high_ratio: SentimentIndicator
    new_low_ratio: SentimentIndicator
  }
  market_breadth: number
  trend: string
  total_amount: number | null
}

/** 大盘趋势/震荡环境（全市场 ADX 分布判定） */
export interface MarketEnv {
  window_start?: string | null
  missing_dates?: string[] | null
  calendar_error?: string | null
  date: string
  invalid_count?: number
  universe?: string
  excluded_count?: number
  as_of?: string
  stock_count: number
  trending_ratio: number | null   // ADX>=25 的股票占比
  label: string                   // 趋势市 / 震荡市 / 过渡市 / 未知
  avg_adx: number | null
  breakdown: {
    trend: number
    transition: number
    range: number
  }
}

/** 板块情绪排名项 */
export interface SectorSentiment {
  name: string
  type: string
  score: number
  label: string
  up_count: number
  down_count: number
  change_pct: number
}

/** 情绪走势历史点 */
export interface SentimentHistoryItem {
  recorded_at: string
  composite_score: number
  composite_label: string
}

/** 财经日历事件（trade_calendar_event，AkShare 百度财经日历） */
export interface CatalystEvent {
  event_date: string
  title: string
  source_url: string
}

export interface CalendarEvent {
  event_date: string
  event_time: string | null
  title: string
  country: string
  category: string
  importance: number
  forecast_value: string | null
  actual_value: string | null
  previous_value: string | null
}

/** 个股财务数据（§6.5） */
export interface FinancialData {
  stock_code: string
  report_date: string
  report_type: string
  revenue: number | null
  net_profit: number | null
  roe: number | null
  roa: number | null
  gross_margin: number | null
  net_margin: number | null
  debt_ratio: number | null
  current_ratio: number | null
  operating_cashflow: number | null
  total_assets: number | null
  total_equity: number | null
  eps: number | null
  bps: number | null
  ocfps: number | null
}

/** 模拟盘账户概览（/api/local/sim/overview，未开户按初始 100 万展示） */
export interface SimOverview {
  account_created: boolean
  cash: number
  market_value: number
  total_asset: number
  position_count: number
  latest_nav: { trade_date: string; total_asset: number } | null
}

/** 模拟盘持仓（/api/local/sim/positions，按 last_price 最近成交价估值，带策略归属） */
export interface SimPosition {
  strategy_key: string
  stock_code: string
  qty: number
  can_use_qty: number
  avg_price: number
  last_price: number
  market_value: number
  profit: number
  profit_ratio: number
}

/** 模拟盘订单（/api/local/sim/orders，仅 target_kind='sim'，id 倒序） */
export interface SimOrder {
  id: number
  strategy_key: string
  stock_code: string
  stock_name: string
  side: 'buy' | 'sell'
  qty: number
  signal_price: number
  signal_at: string | null
  target_at: string | null
  reason: string
  status: string
  placed_at: string | null
  failed_reason: string | null
}

/** 模拟盘净值点（/api/local/sim/nav，trade_date 升序） */
export interface SimNavItem {
  trade_date: string
  cash: number
  market_value: number
  total_asset: number
}

/** 模拟盘交易策略清单条目（/api/local/sim/strategies，股票 × 策略，同股可挂多策略） */
export interface SimStrategy {
  id: number
  stock_code: string
  stock_name: string
  strategy_key: string
  enabled: boolean
}

/** 模拟盘交易策略清单响应（含可选策略列表，供添加下拉） */
export interface SimStrategyList {
  items: SimStrategy[]
  available_strategies: string[]
}

/** 模拟盘单股策略展开图（/api/local/sim/chart：日K + 历史回测 + 实盘成交，供点击清单行展开 K 线买卖点） */
export interface SimChartData {
  stock_code: string
  strategy_key: string
  kline: KlineData | null
  backtest: any | null
  live_orders: Array<{ date: string; side: 'buy' | 'sell'; price: number; qty: number }>
}

/** AI 策略推荐单条（/api/local/sim/recommend，spec 67） */
export interface SimStrategyRecommendation {
  strategy_key: string
  name: string
  score: number
  reason: string
}

/** AI 策略推荐响应（对该股判别适合的内置策略，仅展示） */
export interface SimStrategyRecommend {
  stock_code: string
  market_view: string
  recommendations: SimStrategyRecommendation[]
}

/** 单条策略条件（/api/local/sim/conditions，spec 68） */
export interface SimCondition {
  label: string
  side: 'buy' | 'sell' | 'other'
  satisfied: boolean
  detail: string
}

/** 某策略的条件清单求值结果 */
export interface SimStrategyConditions {
  strategy_key: string
  name: string
  conditions: SimCondition[]
  buy_ready: boolean
  sell_ready: boolean
  as_of?: string | null
  realtime_preview?: boolean
  error?: string
}

/** 某挂载项的条件清单（含组内各策略） */
export interface SimConditionsItem {
  position_key: string
  stock_code: string
  stock_name: string
  strategies: SimStrategyConditions[]
}

/** 交易计划单条记录（trade_plan 表字段） */
export interface PlanItem {
  plan_version_id?: number | null
  id: number
  plan_date: string
  stock_code: string
  stock_name: string
  volume: number
  avg_price: number
  last_price: number
  market_value: number
  profit_ratio: number
  position_ratio: number
  market_env_label: string
  action: 'add' | 'hold' | 'reduce' | 'stop_loss'
  confidence: number
  reason: string
  risk: string
  strategy_signals_json: string
  snapshot_json: string
  plan_json: string
  status: 'active' | 'executed' | 'cancelled' | 'expired'
  expires_at?: string | null
  /** 状态流转原因（spec 28 §2.5）：系统自动作废时写持仓偏离详情，手动流转写"用户手动…" */
  status_reason?: string | null
  updated_at?: string
  created_at: string
}

/** 交易计划确认门事件（POST /api/agent/trade-plan/flow 的 confirm 事件） */
export interface PlanFlowConfirm {
  session_id: string
  execution_id: string
  interrupt_id: string
  stock_code?: string
  expires_at?: string
  preview: PlanPreview
  evidence?: {
    kline_date: string
    collected_on: string
    statuses: Record<string, 'available' | 'empty' | 'unavailable' | 'unsupported' |
      'not_approved' | 'not_triggered' | 'insufficient_data'>
    strategy_evaluations?: Array<{
      strategy_key: string
      status: 'triggered' | 'not_triggered' | 'insufficient_data' | 'failed' | 'unknown_strategy' | 'revision_mismatch'
      family: string
      review_ref: string
      revision?: string
      approved_revision: string
      observed_at?: string | null
    }>
    disclosures: Array<{ title: string; date: string; url: string }>
    media_news?: Array<{ title: string; date: string; source: string; url?: string }>
  } | null
}

/** 交易计划预览（action/confidence/reason/risk + plan 明细） */
export interface PlanCondition {
  kind?: 'price_threshold' | 'manual_check'
  condition_id?: string
  direction?: 'at_or_above' | 'at_or_below'
  price?: string
  condition: string
  action: string
  type?: string
}

export interface PlanConditionInput extends Omit<PlanCondition, 'condition' | 'condition_id'> {
  condition?: string
}

export type PlanPreviewEdit = Omit<PlanPreview, 'plan'> & {
  plan?: {
    target_weight?: string
    take_profit?: PlanConditionInput[]
    stop_loss?: PlanConditionInput[]
    add_plan?: PlanConditionInput[]
  }
}

export interface PlanPreview {
  action: 'add' | 'hold' | 'reduce' | 'stop_loss'
  confidence: number
  reason: string
  risk: string
  plan?: {
    conditions_version?: number
    target_weight?: string
    take_profit?: PlanCondition[]
    stop_loss?: PlanCondition[]
    add_plan?: PlanCondition[]
  }
}

/** 交易计划列表响应（GET /api/local/plans） */
export interface PlansResponse {
  code: number
  data: PlanItem[]
  market_env: MarketEnv
}

/** 模拟盘账户概览（GET /api/local/sim/account） */
export interface SimAccount {
  market_value: number
  cost: number
  unrealized_pnl: number
  realized_pnl: number
  total_pnl: number
  position_count: number
}

/** 模拟盘持仓（GET /api/local/sim/positions） */
export interface SimPosition {
  strategy_key: string
  stock_code: string
  stock_name: string
  qty: number
  can_use_qty: number
  avg_price: number
  last_price: number
  market_value: number
  cost: number
  pnl: number
  pnl_pct: number
}

/** 模拟盘成交流水（GET /api/local/sim/trades） */
export interface SimTrade {
  trade_date: string
  traded_at: string
  /** 成交日内时刻 "HH:MM"（分时图定位买卖点用；历史行可能为空） */
  trade_time?: string | null
  strategy_key: string
  stock_code: string
  stock_name: string
  side: 'buy' | 'sell'
  price: number
  qty: number
  amount: number
  fees: number
  reason: string
}

/** 模拟盘每日净值（GET /api/local/sim/nav） */
export interface SimNav {
  trade_date: string
  market_value: number
  total_asset: number
  realized_pnl: number
  unrealized_pnl: number
}

/** 模拟盘策略引用（挂载项内的单个策略） */
export interface SimStrategyRef {
  key: string
  name: string
  /** 策略所属周期（1d=日线 / 1m=分时），用于前端按周期拆列展示 */
  timeframe?: string
}

/** 模拟盘挂载项（GET /api/local/sim/routes）
 *  mode='single'：独立（一策略一仓）；mode='combo'：组合（多策略共管一仓，按 combine 合并）
 */
export interface SimRoute {
  id: number
  position_key: string
  stock_code: string
  stock_name: string
  group_key: string
  combine: 'or' | 'and'
  mode: 'single' | 'combo'
  strategies: SimStrategyRef[]
  timeframe: string
  start_date?: string
  enabled: boolean
  priority?: number
  max_position_pct?: number
  stop_loss_pct?: number
}
