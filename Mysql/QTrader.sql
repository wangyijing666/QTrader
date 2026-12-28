-- ============================================================
-- 量化交易数据库 QTrader
-- MySQL 8.0 | 统一维护文件
-- ============================================================

-- ************************************************************
-- 行情快照缓存表（新增）
-- 用途：缓存行情页面的各项统计数据，避免重复扫描计算
-- 缓存策略：交易时段按数据类型 30-300 秒 TTL，收盘后当天有效
-- 数据量：每天每种数据类型 1 条记录，极小
-- ************************************************************
CREATE TABLE IF NOT EXISTS market_snapshot_cache (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    cache_key VARCHAR(50) NOT NULL COMMENT '缓存键（limit_up_down/market_sentiment/market_env/sector_rankings/market_overview）',
    trade_date DATE NOT NULL COMMENT '交易日期',
    data_json JSON NOT NULL COMMENT '完整数据（JSON 序列化）',
    data_source VARCHAR(20) DEFAULT 'qmt_http' COMMENT '数据源标识',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    expires_at DATETIME COMMENT '过期时间（交易时段按数据类型 TTL，收盘后当天 23:59:59）',
    UNIQUE KEY idx_snapshot_key_date (cache_key, trade_date),
    INDEX idx_snapshot_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='行情快照缓存（涨跌停/情绪/环境/板块/概览）';

-- ************************************************************
-- 分时图缓存表（新增）
-- 用途：缓存持仓/自选股的分时图数据，避免重复调用 QMT HTTP API
-- 缓存策略：交易时段 30 秒 TTL，收盘后当天有效
-- 数据量：最多几十只股票 × 1 天，存储开销极小
-- ************************************************************
CREATE TABLE IF NOT EXISTS intraday_cache (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    trade_date DATE NOT NULL COMMENT '交易日期',
    prices JSON COMMENT '价格数组（降采样后 ≤60 个点）',
    times JSON COMMENT '时间戳数组（可选，用于恢复完整时间序列）',
    pre_close DECIMAL(10, 2) COMMENT '昨收价',
    data_source VARCHAR(20) DEFAULT 'qmt_http' COMMENT '数据源标识',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    expires_at DATETIME COMMENT '过期时间（交易时段 30 秒后，收盘后当天 23:59:59）',
    UNIQUE KEY idx_intraday_code_date (stock_code, trade_date),
    INDEX idx_intraday_expires (expires_at),
    INDEX idx_intraday_date (trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分时图缓存（1分钟K线降采样）';

-- ************************************************************
-- Charles 数据表
-- ************************************************************

-- 日K线数据表 (核心行情数据，数据量最大)
CREATE TABLE IF NOT EXISTS stock_statement_evidence (
    stock_code VARCHAR(20) NOT NULL,
    report_period DATE NOT NULL,
    published_date DATE NOT NULL,
    url VARCHAR(500) NOT NULL,
    title VARCHAR(240) NOT NULL,
    document_hash CHAR(64) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    facts_json JSON NOT NULL,
    PRIMARY KEY (stock_code,report_period,document_hash,captured_at),
    INDEX idx_statement_visible (stock_code,published_date,captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='保留原始定期报告的合并报表行及首次采集时间';

CREATE TABLE IF NOT EXISTS stock_operating_report_evidence (
    stock_code VARCHAR(20) NOT NULL,
    report_period DATE NOT NULL,
    published_date DATE NOT NULL,
    filing_key CHAR(64) NOT NULL,
    evidence_kind VARCHAR(12) NOT NULL,
    evidence_key CHAR(64) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    payload_json JSON NOT NULL,
    PRIMARY KEY (stock_code,report_period,filing_key,evidence_kind,evidence_key),
    INDEX idx_operating_visible (stock_code,evidence_kind,published_date,captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分部经营公告索引和经正式报告核验的版本事实';

CREATE TABLE IF NOT EXISTS stock_share_capital_evidence (
    stock_code VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    source VARCHAR(16) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    payload_json JSON NOT NULL,
    PRIMARY KEY (stock_code, trade_date, source, captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='按实际观测时点留存指定交易日的合约与股本披露';

CREATE TABLE IF NOT EXISTS stock_daily_quote_snapshot (
    stock_code VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    as_of DATETIME(6) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    quote_json JSON NOT NULL,
    PRIMARY KEY (stock_code, trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='逐股逐日最后收到的有效 QMT 快照';

CREATE TABLE IF NOT EXISTS trade_stock_daily (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    trade_date DATE NOT NULL COMMENT '交易日期',
    open_price DECIMAL(10,2) COMMENT '开盘价',
    high_price DECIMAL(10,2) COMMENT '最高价',
    low_price DECIMAL(10,2) COMMENT '最低价',
    close_price DECIMAL(10,2) COMMENT '收盘价(前复权)',
    volume BIGINT COMMENT '来源成交量，通达信日线为取整的手数',
    amount DECIMAL(20,2) COMMENT '成交额(元)',
    turnover_rate DECIMAL(10,4) COMMENT '换手率',
    data_source VARCHAR(20) NOT NULL DEFAULT 'qmt_http' COMMENT '数据来源',
    available_at DATETIME(6) COMMENT '本次通达信日线入库时间，北京时间',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_stock_daily_code_date (stock_code, trade_date),
    KEY idx_stock_daily_code (stock_code),
    KEY idx_stock_daily_date (trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='日K线数据';

-- 日K连续缺数标记（与目标日行情覆盖分开）
CREATE TABLE IF NOT EXISTS kline_availability (
    stock_code VARCHAR(20) NOT NULL PRIMARY KEY,
    miss_streak INT NOT NULL COMMENT '标记前连续缺数的交易日数',
    last_miss_date DATE NOT NULL COMMENT '最后确认缺数的目标交易日',
    last_probe_date DATE DEFAULT NULL COMMENT '标记后最后一次复探的目标交易日',
    reason VARCHAR(32) NOT NULL COMMENT '最近确认缺数的原因'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='日K缺数标记';

-- 股票基础信息表（代码→名称稳定字典，新闻/行情关联用）
CREATE TABLE IF NOT EXISTS trade_stock (
    stock_code VARCHAR(20) PRIMARY KEY COMMENT '股票代码(含后缀)',
    stock_name VARCHAR(50) COMMENT '股票名称',
    exchange VARCHAR(10) COMMENT '交易所 SH/SZ/BJ',
    industry VARCHAR(50) COMMENT '所属行业(东财)',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='股票基础信息';

-- 新闻事件表
-- 注：唯一键 idx_news_dedup 按 source_url 去重，保证增量采集不重复入库
CREATE TABLE IF NOT EXISTS trade_stock_news (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) COMMENT '股票代码',
    stock_name VARCHAR(50) COMMENT '股票名称',
    sector_code VARCHAR(20) COMMENT '板块代码',
    news_type VARCHAR(20) NOT NULL COMMENT 'announcement/news/report',
    title VARCHAR(500) NOT NULL,
    content TEXT,
    summary TEXT,
    source VARCHAR(50) COMMENT 'eastmoney/cailianshe/kimi',
    source_url VARCHAR(500),
    published_at DATETIME,
    sentiment VARCHAR(20) COMMENT 'positive/negative/neutral',
    sentiment_score DECIMAL(5,2) COMMENT '-1到1',
    sentiment_reason TEXT COMMENT '情感分析理由(LLM)',
    related_stocks TEXT COMMENT '关联股票代码JSON数组(LLM)',
    related_sectors TEXT COMMENT '关联板块名称JSON数组(LLM)',
    is_important TINYINT DEFAULT 0,
    is_read TINYINT DEFAULT 0,
    analyzed_at DATETIME COMMENT 'LLM分析时间',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_news_dedup (source_url),
    KEY idx_stock_news_code (stock_code),
    KEY idx_stock_news_published (published_at),
    KEY idx_stock_news_type (news_type),
    KEY idx_stock_news_code_time (stock_code, published_at),
    FULLTEXT KEY ft_news (title, content, summary) WITH PARSER ngram
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='新闻事件';

-- 同一原文的额外个股归属，首次归属仍保存在新闻事件表
CREATE TABLE IF NOT EXISTS trade_stock_news_link (
    stock_code VARCHAR(20) NOT NULL,
    news_id INT NOT NULL,
    stock_name VARCHAR(50),
    sector_code VARCHAR(20),
    PRIMARY KEY (stock_code, news_id),
    FOREIGN KEY (news_id) REFERENCES trade_stock_news(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='个股新闻的额外股票归属';

-- 全市场个股新闻采集断点
CREATE TABLE IF NOT EXISTS trade_stock_news_collect_progress (
    collection_date DATE NOT NULL COMMENT '15:10 采集班次日期',
    stock_code VARCHAR(20) NOT NULL COMMENT '已完成的股票代码',
    PRIMARY KEY (collection_date, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='全市场个股新闻采集断点';

-- 按发布日期筛选的全市场新闻补采断点
CREATE TABLE IF NOT EXISTS trade_stock_news_range_progress (
    collection_date DATE NOT NULL,
    published_from DATE NOT NULL,
    published_to DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    PRIMARY KEY (collection_date, published_from, published_to, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指定发布日期的全市场新闻补采断点';

-- 持仓和自选股关联的东方财富快讯
CREATE TABLE IF NOT EXISTS trade_fast_news (
    news_id VARCHAR(32) PRIMARY KEY COMMENT '东方财富快讯 ID',
    published_at DATETIME NOT NULL COMMENT '上海时间',
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    stock_codes JSON NOT NULL COMMENT '采集时命中的持仓及自选代码',
    received_at DATETIME NULL COMMENT '实际入库时间',
    INDEX idx_fast_news_time (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 盘中快讯每日游标和待补扫区间
CREATE TABLE IF NOT EXISTS trade_fast_news_progress (
    trade_date DATE PRIMARY KEY,
    head_id VARCHAR(32) NULL,
    pending JSON NOT NULL,
    latest_window JSON NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 公开备源快讯及逐源覆盖
CREATE TABLE IF NOT EXISTS trade_fast_news_backup (
    news_id VARCHAR(32) PRIMARY KEY,
    published_at DATETIME NOT NULL,
    received_at DATETIME NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    url VARCHAR(700) NOT NULL,
    stock_codes JSON NOT NULL,
    fallback_reason VARCHAR(100) NULL,
    INDEX idx_fast_news_backup_time (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_market_feed_status (
    source VARCHAR(24) NOT NULL,
    scope VARCHAR(32) NOT NULL,
    cursor_id VARCHAR(160) NULL,
    covered_from DATETIME NULL,
    covered_to DATETIME NULL,
    checked_at DATETIME NOT NULL,
    status VARCHAR(24) NOT NULL,
    reason VARCHAR(100) NULL,
    PRIMARY KEY (source, scope)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 盘前竞价及 09:25 撮合结果的实际观测
CREATE TABLE IF NOT EXISTS trade_market_auction_observation (
    trade_date DATE NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    observed_at DATETIME(3) NOT NULL,
    source_at DATETIME(3) NULL,
    stage VARCHAR(16) NOT NULL,
    tick_fields JSON NOT NULL,
    PRIMARY KEY (trade_date,stock_code,observed_at),
    INDEX idx_market_auction_source (trade_date,stock_code,source_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 每分钟最后有效的指数源快照，用于期现时间对齐
CREATE TABLE IF NOT EXISTS trade_market_index_minute_quote (
    stock_code VARCHAR(24) NOT NULL,
    minute_at DATETIME NOT NULL,
    source_at DATETIME(3) NOT NULL,
    checked_at DATETIME(3) NOT NULL,
    source VARCHAR(24) NOT NULL,
    price DECIMAL(18,6) NOT NULL,
    PRIMARY KEY (stock_code,minute_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 东方财富资金流金额保留人民币元和原始时点
CREATE TABLE IF NOT EXISTS trade_market_fund_flow (
    kind VARCHAR(16) NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    record_at DATETIME NOT NULL,
    source_at DATETIME NULL,
    source VARCHAR(24) NOT NULL,
    checked_at DATETIME NOT NULL,
    name VARCHAR(80) NULL,
    main_cny DECIMAL(22,2) NULL,
    small_cny DECIMAL(22,2) NULL,
    medium_cny DECIMAL(22,2) NULL,
    large_cny DECIMAL(22,2) NULL,
    super_large_cny DECIMAL(22,2) NULL,
    PRIMARY KEY (kind,symbol,record_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 盘中异动事件和采集覆盖
CREATE TABLE IF NOT EXISTS trade_market_anomaly_scan (
    trade_date DATE PRIMARY KEY,
    checked_at DATETIME(3) NOT NULL,
    covered_from DATETIME(3) NULL,
    scanned INT NOT NULL,
    expected INT NOT NULL,
    missing_limits INT NOT NULL,
    status VARCHAR(24) NOT NULL,
    elapsed_seconds DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_market_anomaly (
    trade_date DATE NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    source_at DATETIME(3) NOT NULL,
    observed_at DATETIME(3) NOT NULL,
    stock_name VARCHAR(80) NOT NULL,
    last_price DECIMAL(18,6) NOT NULL,
    change_pct DOUBLE NOT NULL,
    delta_pct DOUBLE NULL,
    volume_ratio DOUBLE NULL,
    PRIMARY KEY (trade_date,stock_code,event_type,source_at),
    INDEX idx_market_anomaly_date_time (trade_date,observed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 关注证券公告和跨源原文索引
CREATE TABLE IF NOT EXISTS trade_disclosure_document (
    document_hash CHAR(64) PRIMARY KEY,
    title VARCHAR(240) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME NULL,
    received_at DATETIME NOT NULL,
    url VARCHAR(700) NOT NULL,
    INDEX idx_disclosure_document_date (disclosure_date,received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_disclosure_reference (
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    stock_code VARCHAR(24) NOT NULL,
    document_hash CHAR(64) NOT NULL,
    url VARCHAR(700) NOT NULL,
    fallback_reason VARCHAR(100) NULL,
    PRIMARY KEY (source,upstream_id,stock_code),
    INDEX idx_disclosure_reference_stock (stock_code,document_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 上市公司事项的同版原文页文本与可回看的目录覆盖
CREATE TABLE IF NOT EXISTS trade_company_event_document (
    stock_code VARCHAR(24) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    document_hash CHAR(64) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NULL,
    title VARCHAR(240) NOT NULL,
    url VARCHAR(700) NOT NULL,
    pages LONGTEXT NOT NULL,
    verification VARCHAR(32) NOT NULL,
    PRIMARY KEY (stock_code,source,upstream_id,document_hash),
    INDEX idx_company_event_document_day (stock_code,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_company_event_coverage (
    stock_code VARCHAR(24) NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    include_periodic TINYINT NOT NULL,
    source VARCHAR(24) NOT NULL,
    covered_from DATE NOT NULL,
    covered_through DATETIME(6) NOT NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NULL,
    PRIMARY KEY (stock_code,event_type,include_periodic,source,covered_from,covered_through,read_at),
    INDEX idx_company_event_coverage_time (stock_code,event_type,include_periodic,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 机构调研专项发布目录、时间精度及同版原文取证
CREATE TABLE IF NOT EXISTS trade_company_ir_catalog (
    stock_code VARCHAR(24) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    precision_level VARCHAR(8) NOT NULL,
    variant VARCHAR(16) NOT NULL,
    title VARCHAR(240) NOT NULL,
    url VARCHAR(700) NOT NULL,
    directory_url VARCHAR(700) NOT NULL,
    actual_url VARCHAR(700) NULL,
    linked_id VARCHAR(210) NULL,
    edition_of VARCHAR(210) NULL,
    observed_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    PRIMARY KEY (stock_code,source,upstream_id,disclosure_date),
    INDEX idx_company_ir_day (stock_code,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ETF 正式公告、原文页和历史目录覆盖归档
CREATE TABLE IF NOT EXISTS trade_etf_filing_document (
    symbol VARCHAR(12) NOT NULL,
    source VARCHAR(24) NOT NULL,
    upstream_id VARCHAR(180) NOT NULL,
    disclosure_date DATE NOT NULL,
    published_at DATETIME(6) NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    title VARCHAR(300) NOT NULL,
    url VARCHAR(1200) NOT NULL,
    report_kind VARCHAR(24) NOT NULL,
    report_end DATE NULL,
    document_hash CHAR(64) NOT NULL,
    text_sha256 CHAR(64) NOT NULL,
    pages LONGTEXT NOT NULL,
    evidence LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,source,upstream_id,document_hash),
    INDEX idx_etf_filing_document_day (symbol,disclosure_date,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_etf_filing_coverage (
    symbol VARCHAR(12) NOT NULL,
    source VARCHAR(24) NOT NULL,
    covered_from DATE NOT NULL,
    covered_through DATETIME(6) NOT NULL,
    read_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    complete TINYINT NOT NULL,
    entries LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,source,covered_from,covered_through,read_at),
    INDEX idx_etf_filing_coverage_time (symbol,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_etf_product_archive (
    symbol VARCHAR(12) NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    product LONGTEXT NOT NULL,
    PRIMARY KEY (symbol,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 季度财务数据表
-- 字段为 SQLite stock_financial 与旧 trade_stock_financial 合并：
--   SQLite 独有：report_type(Q1-Q4)/bps(每股净资产)/ocfps(每股经营现金流)/fetched_at
--   MySQL 独有：roa/net_margin/current_ratio/operating_cashflow/total_assets/total_equity
-- 采集源：qmt_http(CY_QMT_API 桥接) / qmt(QMT内嵌全市场脚本，仅填主字段)；miniqmt 已废弃下线
CREATE TABLE IF NOT EXISTS trade_stock_financial (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    report_date DATE NOT NULL COMMENT '报告期，如 2024-12-31',
    report_type VARCHAR(10) COMMENT 'Q1/Q2/Q3/Q4(由报告期派生)',
    revenue DECIMAL(20,2) COMMENT '营业收入(元)',
    net_profit DECIMAL(20,2) COMMENT '净利润(元)',
    eps DECIMAL(10,4) COMMENT '每股收益',
    roe DECIMAL(10,4) COMMENT 'ROE(%)',
    roa DECIMAL(10,4) COMMENT 'ROA(%)',
    gross_margin DECIMAL(10,4) COMMENT '毛利率(%)',
    net_margin DECIMAL(10,4) COMMENT '净利率(%)',
    debt_ratio DECIMAL(10,4) COMMENT '资产负债率(%)',
    current_ratio DECIMAL(10,4) COMMENT '流动比率',
    operating_cashflow DECIMAL(20,2) COMMENT '经营现金流(元)',
    total_assets DECIMAL(20,2) COMMENT '总资产(元)',
    total_equity DECIMAL(20,2) COMMENT '净资产(元)',
    bps DECIMAL(10,4) COMMENT '每股净资产',
    ocfps DECIMAL(10,4) COMMENT '每股经营性现金流',
    data_source VARCHAR(20) DEFAULT 'qmt' COMMENT 'qmt_http/qmt/miniqmt(历史存量)',
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP COMMENT '采集时间',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_fina_code_date (stock_code, report_date),
    KEY idx_fina_code (stock_code),
    KEY idx_fina_report_type (report_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='季度财务数据';

-- 研报一致性预期表
-- 双源写入（AkShare）：东财研报列表(eastmoney) + 同花顺盈利预测一致预期(ths_consensus)
--   source_file 存数据源标识（eastmoney / ths_consensus）
--   评级行：broker=机构、rating/target_price、title=报告名称(摘要)、url=东财研报网页地址；
--   一致预期行：broker 固定'一致预期'、report_date=预测年度末(YYYY-12-31)、
--   eps_forecast_current/next/revenue_forecast
CREATE TABLE IF NOT EXISTS trade_report_consensus (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    broker VARCHAR(50) COMMENT '券商(一致预期行固定为"一致预期")',
    report_date DATE COMMENT '评级报告日期；一致预期行=预测年度末',
    rating VARCHAR(20) COMMENT '买入/增持/中性/减持(评级行)',
    target_price DECIMAL(10,2),
    title VARCHAR(500) COMMENT '报告名称(摘要，评级行)',
    url VARCHAR(500) COMMENT '东财研报网页地址 data.eastmoney.com/report/info/{infoCode}.html(评级行)',
    eps_forecast_current DECIMAL(10,4) COMMENT '当年EPS预测均值',
    eps_forecast_next DECIMAL(10,4) COMMENT '次年EPS预测均值',
    revenue_forecast DECIMAL(20,2) COMMENT '当年净利润预测均值',
    source_file VARCHAR(500) COMMENT '数据源标识(eastmoney/ths_consensus)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_consensus_unique (stock_code, broker, report_date),
    KEY idx_consensus_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='研报一致性预期';

-- 研报采集日志表（全市场跳过 7 天控制，独立于 consensus 的 created_at）
CREATE TABLE IF NOT EXISTS trade_report_collect_log (
    stock_code VARCHAR(20) PRIMARY KEY,
    collected_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_log_collected (collected_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='研报采集日志（全市场跳过控制）';

-- 财经日历事件表
CREATE TABLE IF NOT EXISTS trade_calendar_event (
    id INT AUTO_INCREMENT PRIMARY KEY,
    event_date DATE NOT NULL COMMENT '事件日期',
    event_time VARCHAR(10) COMMENT '事件时间(HH:MM)',
    country VARCHAR(10) NOT NULL DEFAULT 'CN' COMMENT 'CN/US/EU/JP/KR',
    category VARCHAR(30) NOT NULL COMMENT 'interest_rate/inflation/employment/pmi/gdp/trade/monetary/housing/retail/industry/other',
    title VARCHAR(200) NOT NULL,
    importance TINYINT DEFAULT 2 COMMENT '1=低 2=中 3=高',
    previous_value VARCHAR(50) COMMENT '前值',
    forecast_value VARCHAR(50) COMMENT '预测值',
    actual_value VARCHAR(50) COMMENT '实际值',
    source VARCHAR(50) COMMENT '数据源: baidu_economic',
    is_recurring TINYINT DEFAULT 0,
    recurrence_rule VARCHAR(100) COMMENT '周期规则，如"每月第一个周五"',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY idx_calendar_date_title (event_date, title),
    KEY idx_calendar_date (event_date),
    KEY idx_calendar_country (country),
    KEY idx_calendar_category (category),
    KEY idx_calendar_importance (importance)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='财经日历事件';

-- 关键催化剂事件表（05 §18.3 / 16-关键催化剂采集SPEC）
-- LLM 联网搜索生成的催化剂事件（政策会议/解禁/业绩预告/国际事件等），独立存储不复用日历表
CREATE TABLE IF NOT EXISTS trade_calendar_catalyst (
    id INT AUTO_INCREMENT PRIMARY KEY,
    event_date DATE NOT NULL COMMENT '事件日期',
    title VARCHAR(200) NOT NULL,
    category VARCHAR(30) NOT NULL DEFAULT 'policy' COMMENT 'policy/earnings/lockup/ipo/economy/industry/international/other',
    importance TINYINT NOT NULL DEFAULT 2 COMMENT '1=低 2=中 3=高',
    impact TEXT COMMENT '对A股市场的预期影响（LLM生成）',
    ai_prompt TEXT COMMENT '事件分析提问 prompt（LLM生成）',
    source VARCHAR(20) NOT NULL DEFAULT 'llm_catalyst',
    source_url VARCHAR(1000) DEFAULT NULL COMMENT '核验事件日期的原文链接',
    retired_at DATETIME DEFAULT NULL COMMENT '来源改期或撤回时归档',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_catalyst_date_title (event_date, title),
    KEY idx_catalyst_date (event_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='关键催化剂事件';


-- AI训练营成绩表（日K/分时回放模拟交易，训练营模块首次调用自动建表，此处统一维护）
CREATE TABLE IF NOT EXISTS training_records (
    id INT AUTO_INCREMENT PRIMARY KEY,
    mode VARCHAR(20) NOT NULL COMMENT 'daily/intraday',
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    stock_name VARCHAR(50) NOT NULL DEFAULT '' COMMENT '股票名称',
    start_date VARCHAR(10) NOT NULL DEFAULT '' COMMENT '回放起始日期 YYYY-MM-DD',
    end_date VARCHAR(10) NOT NULL DEFAULT '' COMMENT '回放结束日期',
    initial_capital DECIMAL(14,2) NOT NULL DEFAULT 100000 COMMENT '初始资金',
    final_assets DECIMAL(14,2) NOT NULL DEFAULT 0 COMMENT '期末总资产',
    return_pct DECIMAL(8,2) NOT NULL DEFAULT 0 COMMENT '收益率(%)',
    trade_count INT NOT NULL DEFAULT 0 COMMENT '成交笔数',
    buy_points TEXT COMMENT '买卖点 JSON [{side, price, qty, day, fee}]',
    created_at DATETIME NOT NULL COMMENT '创建时间',
    KEY idx_mode_created (mode, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI训练营成绩';

-- ************************************************************
-- 业务表（原 SQLite local_db 迁入，2026-08-05 MySQL 化）
-- 读写封装 client/services/local_db.py，与 Python 端 _SCHEMA 保持一致
-- ************************************************************

-- 待执行订单（状态机 pending→submitted）
CREATE TABLE IF NOT EXISTS pending_orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    target_kind VARCHAR(20) NOT NULL,
    strategy_key VARCHAR(50) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    side VARCHAR(10) NOT NULL,
    qty INT,
    signal_price DECIMAL(14,4),
    signal_at DATETIME,
    target_at DATETIME,
    reason VARCHAR(500),
    status VARCHAR(20) DEFAULT 'pending',
    qmt_order_id VARCHAR(50),
    placed_at DATETIME,
    failed_reason VARCHAR(200)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='待执行订单';

-- 模拟盘账户（单行；无现金池，记累计已实现盈亏）
CREATE TABLE IF NOT EXISTS sim_account (
    id INT AUTO_INCREMENT PRIMARY KEY,
    cash DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '已弃用（模拟盘不再用现金池）',
    realized_pnl DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '累计已实现盈亏',
    last_settle_date DATE DEFAULT NULL COMMENT '最近结算日（T+1 解冻幂等标记）',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模拟盘账户';

-- 模拟盘持仓（策略 × 股票，同一股票可挂多策略各持独立仓位）
CREATE TABLE IF NOT EXISTS sim_position (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL DEFAULT '' COMMENT '所属策略（同一股票可挂多策略，各持独立仓位）',
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    qty INT NOT NULL DEFAULT 0,
    can_use_qty INT NOT NULL DEFAULT 0,
    avg_price DECIMAL(14,4) NOT NULL DEFAULT 0,
    last_price DECIMAL(14,4) DEFAULT NULL COMMENT '最近成交价（持仓市值估值用）',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_sim_pos (strategy_key, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模拟盘持仓';

-- 模拟盘每日净值（trade_date 唯一）
CREATE TABLE IF NOT EXISTS sim_daily_nav (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    cash DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '已弃用（模拟盘不再用现金池）',
    market_value DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '持仓市值',
    total_asset DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '总盈亏（已实现+浮动）',
    realized_pnl DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '累计已实现盈亏',
    unrealized_pnl DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '浮动盈亏',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_sim_nav_date (trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模拟盘每日净值';

-- 模拟盘交易策略清单（股票 × 策略；group_key 非空=组合，同组策略共管一仓）
CREATE TABLE IF NOT EXISTS sim_trading_strategy (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50) DEFAULT '',
    strategy_key VARCHAR(50) NOT NULL,
    group_key VARCHAR(40) NOT NULL DEFAULT '' COMMENT '组合标识；空=独立（每策略一仓）',
    combine VARCHAR(8) NOT NULL DEFAULT 'or' COMMENT '组合内信号合并：or/and',
    start_date DATE DEFAULT NULL COMMENT '回放起始日；空=从可得最早交易日',
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    priority INT NOT NULL DEFAULT 5 COMMENT '执行优先级，数字越大越先处理',
    max_position_pct DECIMAL(6,4) NOT NULL DEFAULT 0.1500 COMMENT '单股仓位占总风险资本上限',
    stop_loss_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0800 COMMENT '相对成本价止损比例',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_sim_strategy (stock_code, strategy_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模拟盘交易策略清单（股票×策略；group_key 非空=组合，共管一仓）';

-- 模拟盘条件单及其重试请求编号
CREATE TABLE IF NOT EXISTS trade_sim_condition_order (
    id INT AUTO_INCREMENT PRIMARY KEY,
    request_id CHAR(32) CHARACTER SET ascii UNIQUE NULL,
    stock_code VARCHAR(20) NOT NULL,
    mount_id INT NULL,
    side VARCHAR(8) NOT NULL,
    cond_type VARCHAR(16) NOT NULL,
    trigger_price DECIMAL(12,4) NOT NULL,
    qty_pct DECIMAL(6,4) NOT NULL DEFAULT 1.0,
    status VARCHAR(12) NOT NULL DEFAULT 'pending',
    triggered_at DATETIME NULL,
    triggered_price DECIMAL(12,4) NULL,
    order_ref VARCHAR(64) NULL,
    source VARCHAR(16) NOT NULL DEFAULT 'manual',
    expire_eod TINYINT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_cond_status (status,stock_code),
    KEY idx_cond_mount (mount_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 模拟盘成交流水
CREATE TABLE IF NOT EXISTS sim_trade (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    traded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    trade_time VARCHAR(8) DEFAULT NULL COMMENT '成交日内时刻 HH:MM（分时图定位买卖点用）',
    strategy_key VARCHAR(50) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50) DEFAULT '',
    side VARCHAR(10) NOT NULL,
    price DECIMAL(14,4) NOT NULL,
    qty INT NOT NULL,
    amount DECIMAL(16,4) NOT NULL,
    fees DECIMAL(12,4) NOT NULL DEFAULT 0,
    reason VARCHAR(500) DEFAULT '',
    dedup_key VARCHAR(120) DEFAULT NULL,
    UNIQUE KEY uk_sim_trade_dedup (dedup_key),
    KEY idx_sim_trade_date (trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模拟盘成交流水';

-- 站内通知（铃铛）
CREATE TABLE IF NOT EXISTS app_notification (
    id INT AUTO_INCREMENT PRIMARY KEY,
    level VARCHAR(10) NOT NULL DEFAULT 'info',
    title VARCHAR(200) NOT NULL,
    content VARCHAR(1000) DEFAULT '',
    source VARCHAR(50) DEFAULT '',
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    KEY idx_notification_read (is_read, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='站内通知（铃铛）';

-- 自选股清单（原存浏览器 localStorage，2026-10 迁 MySQL：跨地址/跨浏览器共享）
CREATE TABLE IF NOT EXISTS trade_watchlist (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码(含后缀)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_watchlist_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='自选股清单';

-- Agent 记忆知识库（spec 43）
CREATE TABLE IF NOT EXISTS agent_knowledge (
    id INT AUTO_INCREMENT PRIMARY KEY,
    kind VARCHAR(20) NOT NULL COMMENT 'insight/rule/lesson/summary',
    content TEXT NOT NULL,
    stock_code VARCHAR(20) DEFAULT NULL,
    tags VARCHAR(255) DEFAULT '',
    source_session VARCHAR(64) DEFAULT '',
    source VARCHAR(20) DEFAULT 'manual',
    embedding MEDIUMBLOB DEFAULT NULL COMMENT 'float32 打包的向量（spec 43 §3.3 方案 A）',
    embedding_model VARCHAR(64) DEFAULT '' COMMENT '生成该向量的模型名',
    embedding_dim INT DEFAULT NULL COMMENT '向量维度（换模型后旧维度自动跳过）',
    expires_at DATETIME DEFAULT NULL COMMENT '过期时间；NULL=永不过期',
    fact_scope VARCHAR(32) NOT NULL DEFAULT '' COMMENT '依赖的外部事实域，如 portfolio',
    fact_hash CHAR(64) DEFAULT NULL COMMENT '保存时事实指纹，变化即过期',
    deleted_at DATETIME DEFAULT NULL COMMENT '软删除时间；超过回收期后硬删',
    expire_reason VARCHAR(32) DEFAULT NULL COMMENT 'ttl/fact_changed/manual',
    content_key CHAR(64) DEFAULT NULL COMMENT '归一化内容哈希，用于跨会话去重',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_kind (kind), KEY idx_stock (stock_code), KEY idx_expires (expires_at),
    KEY idx_deleted (deleted_at), KEY idx_content_key (content_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 记忆知识库';

-- 记忆归档会话处理日志（含无产出会话与增量归档指纹）
CREATE TABLE IF NOT EXISTS agent_memory_archive_log (
    session_id VARCHAR(64) PRIMARY KEY,
    outcome VARCHAR(20) NOT NULL COMMENT 'archived/empty/empty_source/failed',
    item_count INT NOT NULL DEFAULT 0,
    source_mtime BIGINT DEFAULT NULL COMMENT '归档时文件 mtime(纳秒)',
    source_size BIGINT DEFAULT NULL COMMENT '归档时文件字节数',
    attempts INT NOT NULL DEFAULT 0 COMMENT '连续失败次数',
    next_retry_at DATETIME DEFAULT NULL COMMENT '失败退避的下次重试时间',
    last_error VARCHAR(255) DEFAULT NULL COMMENT '最近一次失败摘要',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='记忆归档会话处理日志';

-- 归档 LLM 调用记录（spec 136：预算与统计）
CREATE TABLE IF NOT EXISTS agent_memory_archive_call (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    called_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    session_id VARCHAR(64) DEFAULT '',
    outcome VARCHAR(20) DEFAULT '',
    KEY idx_call_time (called_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='记忆归档调用记录';

-- AI 盘后复盘记录
CREATE TABLE IF NOT EXISTS plan_reviews (
    id INT AUTO_INCREMENT PRIMARY KEY,
    review_date DATE,
    stock_code VARCHAR(20),
    stock_name VARCHAR(50),
    verdict VARCHAR(50),
    summary TEXT,
    reasons_json TEXT,
    suggested_action VARCHAR(100),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    versioned_key VARCHAR(48) DEFAULT NULL UNIQUE,
    versions_json JSON DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI计划复盘';

-- 指数日线由通达信盘后导入，供晨报与复盘共用
CREATE TABLE IF NOT EXISTS review_index_daily (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    index_code VARCHAR(20) NOT NULL,
    index_name VARCHAR(50),
    open_price DECIMAL(12,2),
    high_price DECIMAL(12,2),
    low_price DECIMAL(12,2),
    close_price DECIMAL(12,2),
    volume BIGINT,
    amount DECIMAL(20,2),
    data_source VARCHAR(20) NOT NULL DEFAULT 'legacy',
    available_at DATETIME(6) COMMENT '本次通达信日线入库时间，北京时间',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_index_daily (trade_date, index_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指数日线（复盘用）';

-- Spec 112 共享分析：可核验的同批前复权价格证据
CREATE TABLE IF NOT EXISTS report_price_evidence (
    stock_code VARCHAR(20) NOT NULL,
    read_at DATETIME(6) NOT NULL COMMENT '北京时间，本批前复权日线入库时间',
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    closes_json JSON NOT NULL COMMENT '同一证券一次请求所得、按库内精度记录的日期与收盘价',
    bars_json JSON NULL COMMENT '同批前复权四价、原始成交股数和成交额',
    adjustment_date DATE NULL COMMENT '实际参与计算的前复权基准日',
    data_source VARCHAR(20) NOT NULL DEFAULT 'legacy',
    PRIMARY KEY (stock_code, read_at),
    KEY idx_report_price_window (end_date, start_date, read_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Spec 112：保留生成时的复盘口径，历史首次补建只插入
CREATE TABLE IF NOT EXISTS brief_market_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    report_json JSON NOT NULL COMMENT '历史晨报行情回算快照'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS brief_formal_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    published_at DATETIME(6) NOT NULL COMMENT '北京时间，首次正式出刊时间',
    report_json JSON NOT NULL COMMENT '首次正式晨报及其板块观察'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Spec 117：同输入幂等、不同输入保留独立修订的板块轮动日终归档
CREATE TABLE IF NOT EXISTS sector_rotation_concept_pool (
    effective_date DATE PRIMARY KEY, revision INT UNSIGNED NOT NULL, boards_json JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sector_rotation_intraday (
    trade_date DATE NOT NULL, slot CHAR(5) NOT NULL, board_group VARCHAR(16) NOT NULL,
    published_at DATETIME(6) NOT NULL, status VARCHAR(16) NOT NULL, payload_json JSON NOT NULL,
    PRIMARY KEY (trade_date,board_group,slot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sector_rotation_intraday_revision (
    trade_date DATE NOT NULL, slot CHAR(5) NOT NULL, board_group VARCHAR(16) NOT NULL,
    original_at DATETIME(6) NOT NULL, published_at DATETIME(6) NOT NULL,
    input_sha256 CHAR(64) NOT NULL, rule_version VARCHAR(40) NOT NULL, payload_json JSON NOT NULL,
    PRIMARY KEY (trade_date,board_group,slot,original_at,input_sha256,rule_version),
    KEY rotation_slot_revision_cutoff (trade_date,board_group,published_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sector_rotation_daily_archive (
    revision BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    trade_date DATE NOT NULL,
    board_group VARCHAR(16) NOT NULL,
    rule_version VARCHAR(32) NOT NULL,
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    observed_at DATETIME(6) NOT NULL COMMENT '北京时间，行情与入库记录的取证上限',
    published_at DATETIME(6) NOT NULL COMMENT '北京时间，归档正式可读时间',
    status VARCHAR(16) NOT NULL,
    summary_json JSON NOT NULL COMMENT '榜单、排名历史、板块成交额和来源覆盖',
    evidence_json JSON NOT NULL COMMENT '冻结板块映射、各窗行情和比较凭据',
    PRIMARY KEY (revision),
    UNIQUE KEY uq_sector_rotation_input (trade_date, board_group, rule_version, input_hash),
    KEY idx_sector_rotation_publish (board_group, trade_date, observed_at, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Spec 117：独立冻结东方财富板块主力净额与板块池
CREATE TABLE IF NOT EXISTS sector_rotation_fund_daily_archive (
    revision BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    board_group VARCHAR(16) NOT NULL,
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    observed_at DATETIME(6) NOT NULL COMMENT '北京时间，本次获取已验证日终净额的时间',
    published_at DATETIME(6) NULL COMMENT '北京时间，归档正式发布时点',
    payload_json JSON NOT NULL COMMENT '当日板块池、人民币主力资金净额和取证范围',
    UNIQUE KEY uq_rotation_fund_daily_input (trade_date, board_group, input_hash),
    KEY idx_rotation_fund_daily_lookup (board_group, trade_date, observed_at, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS review_daily_archive (
    trade_date DATE NOT NULL PRIMARY KEY,
    report_json JSON NOT NULL COMMENT '复盘生成时的指标、证据和分层状态'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Spec 112：首次可核验的同日盘后持仓独立于市场、计划和个股归档
CREATE TABLE IF NOT EXISTS review_position_daily (
    trade_date DATE NOT NULL PRIMARY KEY,
    account_source VARCHAR(32) NOT NULL,
    account_id VARCHAR(128) NOT NULL,
    read_at DATETIME(6) NOT NULL COMMENT '北京时间，本机读取成功时刻',
    positions_json JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 券商交割单：保留按账户、日期、证券归集的实际成交与费用
CREATE TABLE IF NOT EXISTS broker_settlement_day (
    account_id VARCHAR(64) NOT NULL,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(12) NOT NULL,
    trades_json JSON NOT NULL,
    PRIMARY KEY (account_id, trade_date, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 大盘 + 板块日度复盘（spec 61 Phase 1）：一天一行，trade_date 主键保证幂等覆盖
CREATE TABLE IF NOT EXISTS review_market_daily (
    trade_date DATE PRIMARY KEY,
    indices_json LONGTEXT,
    breadth_json LONGTEXT,
    sentiment_json LONGTEXT,
    sector_json LONGTEXT,
    tone VARCHAR(20),
    tone_reason VARCHAR(500),
    narrative TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='大盘与板块日度复盘';

-- Phase 2（个股日K×分时复盘，spec 61 §2.6）
CREATE TABLE IF NOT EXISTS review_stock_daily (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    industry VARCHAR(50),
    daily_json LONGTEXT,
    intraday_json LONGTEXT,
    levels_json LONGTEXT,
    pattern VARCHAR(30),
    pattern_reason VARCHAR(500),
    plan_verdict VARCHAR(20),
    narrative TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY idx_stock_review (trade_date, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='持仓个股日K×分时复盘';

-- 归档判官操作记录
CREATE TABLE IF NOT EXISTS archivist_actions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    session_id VARCHAR(50),
    msg_anchor VARCHAR(50),
    action_type VARCHAR(50),
    proposal_type VARCHAR(50),
    project_key VARCHAR(50),
    file_name VARCHAR(200),
    file_path VARCHAR(500),
    before_md TEXT,
    after_md TEXT,
    reason VARCHAR(500),
    confidence DECIMAL(6,4),
    status VARCHAR(20) DEFAULT 'applied',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    decided_at DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='归档判官操作';

-- 市场情绪历史快照（§12.3 ECharts 走势曲线）
CREATE TABLE IF NOT EXISTS market_sentiment_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    recorded_at DATETIME NOT NULL,
    composite_score DECIMAL(8,2) NOT NULL,
    composite_label VARCHAR(20),
    KEY idx_sentiment_ts (recorded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='市场情绪历史';

-- 宏观经济指标（§17 AkShare 采集；长表，指标-期间唯一）
CREATE TABLE IF NOT EXISTS macro_indicators (
    id INT AUTO_INCREMENT PRIMARY KEY,
    indicator VARCHAR(30) NOT NULL COMMENT 'cpi/ppi/pmi/m2/social_financing/lpr_1y/lpr_5y/bond_cn_10y/bond_us_10y',
    value DECIMAL(14,4) NOT NULL,
    unit VARCHAR(20) DEFAULT '%',
    period VARCHAR(10) NOT NULL COMMENT '月度指标 YYYY-MM，国债观测日 YYYY-MM-DD',
    published_at DATETIME,
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_macro_indicator_period (indicator, period),
    KEY idx_macro_indicator (indicator)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='宏观经济指标';

-- 策略信号缓存（§19.2 当日批量扫描结果复用，策略-股票-日期-参数指纹 区分）
CREATE TABLE IF NOT EXISTS strategy_signals_cache (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    `signal` VARCHAR(10) NOT NULL COMMENT 'buy/sell/hold',
    reason VARCHAR(500),
    indicator_value DECIMAL(14,4),
    price DECIMAL(12,4),
    scan_date DATE NOT NULL,
    params_hash VARCHAR(64) NOT NULL DEFAULT '' COMMENT '策略参数指纹（缓存按参数隔离）',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_signal_strategy_stock_date (strategy_key, stock_code, scan_date),
    KEY idx_signal_strategy_date (strategy_key, scan_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='策略信号缓存';

-- AI 下单提案（人工确认后执行，§trade.ai_order_mode=confirm）
CREATE TABLE IF NOT EXISTS order_proposals (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    side VARCHAR(10) NOT NULL,
    qty INT NOT NULL,
    price DECIMAL(12,4),
    reason VARCHAR(500),
    status VARCHAR(20) DEFAULT 'pending' COMMENT 'pending/confirmed/canceled',
    created_at DATETIME,
    decided_at DATETIME,
    KEY idx_proposal_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI下单提案';

-- 定时任务执行历史（spec 17，task_history_storage 惰性建表）
-- 执行记录完整生命周期；定时门控未通过时可直接写入 skipped 终态。
CREATE TABLE IF NOT EXISTS task_run_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    task_key VARCHAR(50) NOT NULL COMMENT '任务 key',
    task_name VARCHAR(50) COMMENT '任务名称',
    status VARCHAR(20) NOT NULL COMMENT 'running/completed/cancelled/failed/postponed/skipped',
    started_at DATETIME NOT NULL COMMENT '触发开始时间',
    finished_at DATETIME COMMENT '结束时间',
    result TEXT COMMENT '执行结果 JSON',
    error TEXT COMMENT '错误信息',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    KEY idx_task_history_key (task_key),
    KEY idx_task_history_started (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='定时任务执行历史';

-- AI 信号评审表（05 §19 信号缓存扩展 / 02-15 信号评审 SPEC / 02-16 智能选股）
-- 策略信号 + talib 因子快照 → LLM 结构化强弱判定（strong/weak/reject），
-- 落库支持回测对照（带评审 vs 不带评审的胜率/盈亏比验证）与查询展示；
-- source 区分来源：signal_review（02-15 信号评审）/ candidate_analysis（02-16 候选池AI分析）
CREATE TABLE IF NOT EXISTS trade_signal_review (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL COMMENT '策略标识（candidate_analysis 来源用 candidate）',
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    signal_date DATE NOT NULL COMMENT '信号日期',
    side VARCHAR(10) NOT NULL COMMENT '信号方向 buy/sell',
    price DECIMAL(10,2) COMMENT '信号价格',
    reason VARCHAR(500) COMMENT '策略信号原因',
    verdict VARCHAR(20) NOT NULL COMMENT '评审结论 strong/weak/reject',
    score INT NOT NULL COMMENT '评审评分 0~100',
    evidence TEXT COMMENT '评审证据(JSON数组，引用因子值与分位)',
    snapshot_json TEXT COMMENT '因子快照(JSON，评审时点存档)',
    trade_pnl_pct DECIMAL(10,4) COMMENT '该信号对应交易盈亏百分比(回测对照用)',
    source VARCHAR(30) NOT NULL DEFAULT 'signal_review' COMMENT '来源: signal_review/candidate_analysis',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_review_sig (strategy_key, stock_code, signal_date, side),
    KEY idx_review_date (signal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI信号评审';

-- 持仓操作计划（22-持仓操作计划SPEC + 28-交易计划持续生效整改SPEC）：
-- 真实持仓 + 因子快照 + 大盘环境 + 内置策略信号 → AI 逐股操作建议
-- 仅前端按钮手动触发（POST /api/local/plans/generate）；
-- 每股保留最近一份计划（唯一键 stock_code）：确认后覆盖并重新生效。
-- 到期：确认日之后第 5 个实际交易日 15:00（北京时间）。
-- status_reason：系统自动作废（清仓/加仓/减仓导致持仓偏离计划前提，spec 28 §2.5）
-- 或用户手动流转的原因留痕，便于解释"计划为什么消失了"
CREATE TABLE IF NOT EXISTS trade_plan (
    id INT AUTO_INCREMENT PRIMARY KEY,
    plan_date DATE NOT NULL COMMENT '生成日期（仅展示，不参与有效性）',
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码（唯一：每股一份当前计划）',
    status VARCHAR(20) NOT NULL DEFAULT 'active' COMMENT '计划状态: active生效中/executed已执行/cancelled已作废/expired已过期',
    status_reason VARCHAR(200) DEFAULT NULL COMMENT '状态流转原因（系统自动作废时写偏离详情）',
    stock_name VARCHAR(50) COMMENT '股票名称',
    volume INT COMMENT '持仓数量(股)',
    avg_price DECIMAL(10,2) COMMENT '持仓成本价',
    last_price DECIMAL(10,2) COMMENT '现价',
    market_value DECIMAL(14,2) COMMENT '持仓市值',
    profit_ratio DECIMAL(10,4) COMMENT '盈亏率%',
    position_ratio DECIMAL(10,4) COMMENT '仓位占比%',
    market_env_label VARCHAR(20) COMMENT '大盘环境标签: 趋势市/震荡市/过渡市/未知',
    action VARCHAR(20) NOT NULL COMMENT '建议动作 add/hold/reduce/stop_loss',
    confidence INT NOT NULL COMMENT '置信度 0~100',
    reason TEXT COMMENT '理由',
    risk TEXT COMMENT '风险提示',
    strategy_signals_json TEXT COMMENT '策略批量信号(JSON，非hold信号)',
    snapshot_json TEXT COMMENT '因子快照(JSON，生成时点存档)',
    plan_json TEXT COMMENT '建议明细(JSON：目标仓位/止盈止损/加仓计划)',
    plan_version_id BIGINT UNSIGNED DEFAULT NULL COMMENT '当前记录对应的确认版本；历史无版本时为空',
    confirmed_at DATETIME DEFAULT NULL COMMENT '确认时间（北京时间）',
    expires_at DATETIME DEFAULT NULL COMMENT '计划到期时间（北京时间）',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最近生成/状态变更时间',
    UNIQUE KEY idx_plan_code (stock_code),
    KEY idx_plan_status (status),
    KEY idx_plan_action (action)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='持仓操作计划';

CREATE TABLE IF NOT EXISTS trade_plan_version (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    execution_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '审批执行标识',
    trace_id VARCHAR(64) DEFAULT NULL COMMENT '生成链路标识',
    confirmed_at DATETIME(6) NOT NULL,
    expires_at DATETIME NOT NULL,
    effective_until DATETIME(6) NOT NULL COMMENT '有效区间的排他上界',
    end_reason VARCHAR(20) DEFAULT NULL COMMENT '提前结束原因；到期由时间判断',
    body JSON NOT NULL COMMENT '确认时的计划正文与证据快照',
    UNIQUE KEY idx_plan_version_execution (execution_id),
    KEY idx_plan_version_stock_time (stock_code, confirmed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划确认版本';

CREATE TABLE IF NOT EXISTS trade_plan_approval (
    execution_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    interrupt_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    state ENUM('pending','saved','cancelled','expired','failed') NOT NULL DEFAULT 'pending',
    pending_session VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (IF(state='pending', session_id, NULL)) STORED,
    created_at DATETIME(6) NOT NULL,
    ready_at DATETIME(6) NOT NULL,
    expires_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    trace_id VARCHAR(64) DEFAULT NULL,
    preview JSON NOT NULL COMMENT '服务端生成的预览',
    plan_row JSON NOT NULL COMMENT '持仓基准和证据快照',
    confirmed_payload JSON DEFAULT NULL COMMENT '规范化后的可编辑字段',
    plan_version_id BIGINT UNSIGNED DEFAULT NULL,
    error_kind VARCHAR(32) DEFAULT NULL,
    UNIQUE KEY idx_plan_approval_pending_session (pending_session),
    KEY idx_plan_approval_session (session_id, ready_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划人工审批记录';

-- 交易计划触发告警日志（29-交易计划实时监控SPEC）：盘中价格触达止盈/止损/加仓时落库，
-- 新记录以交易日、计划版本和条件组成唯一标识，旧提醒保留原标识
CREATE TABLE IF NOT EXISTS plan_alert_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    alert_id VARCHAR(80) NOT NULL COMMENT 'day:version:condition',
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50) DEFAULT '',
    plan_date DATE NOT NULL COMMENT '计划生成日（展示）',
    trigger_type VARCHAR(20) NOT NULL COMMENT 'take_profit/stop_loss/add_plan',
    trigger_text TEXT COMMENT '条件原文',
    trigger_price DECIMAL(17,8) COMMENT '触发价格',
    last_price DECIMAL(17,8) COMMENT '触发时现价',
    plan_action TEXT COMMENT '建议动作',
    plan_confidence INT,
    fired_at DATETIME DEFAULT CURRENT_TIMESTAMP COMMENT '触发时间',
    status VARCHAR(20) DEFAULT 'fired' COMMENT 'fired/acked',
    plan_version_id BIGINT UNSIGNED DEFAULT NULL,
    condition_id VARCHAR(32) DEFAULT NULL,
    quote_evidence JSON DEFAULT NULL,
    UNIQUE KEY idx_alert_id (alert_id),
    KEY idx_alert_code (stock_code),
    KEY idx_alert_fired (fired_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划触发告警日志';

-- 持仓分时多因子顺势信号告警（63-持仓分时做T战术层SPEC）：盘中多因子一致触发落库
CREATE TABLE IF NOT EXISTS intraday_tactics_alert (
    alert_id VARCHAR(64) PRIMARY KEY COMMENT 'date:code:bias',
    trade_date DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    bias VARCHAR(10) COMMENT 'strong/weak',
    agree INT COMMENT '一致因子数',
    basis VARCHAR(255) COMMENT '依据摘要',
    last_price DECIMAL(12,3) COMMENT '触发时现价',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_tactics (trade_date, stock_code, bias)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='持仓分时多因子顺势信号告警';

-- 个股分时风格画像（63-SPEC Phase 2）：按 60 日分时风格统计
CREATE TABLE IF NOT EXISTS intraday_style_profile (
    stock_code VARCHAR(20) NOT NULL,
    as_of_date DATE NOT NULL,
    sample_days INT NOT NULL,
    style_counts JSON NOT NULL,
    profile_text VARCHAR(500) NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (stock_code, as_of_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='个股分时风格画像';

-- ************************************************************
-- 分钟K线表（32-ML分时策略SPEC）
-- 用途：ML 分时策略训练数据积累（每日 15:35 定时采集落库）
-- 数据量：所有股票 × 每天 240 根分钟K线
-- ************************************************************
CREATE TABLE IF NOT EXISTS trade_stock_minute (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
    trade_date DATE NOT NULL COMMENT '交易日期',
    trade_time DATETIME NOT NULL COMMENT '分钟时间点',
    period VARCHAR(10) NOT NULL DEFAULT '1m' COMMENT '周期',
    open_price DECIMAL(12,4) COMMENT '开盘价',
    high_price DECIMAL(12,4) COMMENT '最高价',
    low_price DECIMAL(12,4) COMMENT '最低价',
    close_price DECIMAL(12,4) COMMENT '收盘价',
    volume BIGINT COMMENT '成交量(股)',
    amount DECIMAL(20,2) COMMENT '成交额(元)',
    data_source VARCHAR(20) NOT NULL DEFAULT 'qmt_http' COMMENT '数据来源',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_minute_code_period_time (stock_code, period, trade_time),
    INDEX idx_minute_date (trade_date),
    INDEX idx_minute_code_date (stock_code, trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分钟K线数据（QMT/TDX 按需导入）';

-- ************************************************************
-- 多因子缓存表（02-20-多因子库SPEC v4）
-- 用途：预计算的因子值，避免每次选股重算（逐股流式计算后写入本表）
-- 数据量：~6800只 × 23因子 × 每日 ≈ 156,400行/天，保留30天 ≈ 470万行
-- ************************************************************
CREATE TABLE IF NOT EXISTS factor_cache (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(12) NOT NULL COMMENT '股票代码 (600519.SH)',
    calc_date DATE NOT NULL COMMENT '计算截止日',
    factor_key VARCHAR(30) NOT NULL COMMENT '因子键 (mom_20d, rsi_14, ...)',
    factor_value DOUBLE NULL COMMENT '因子值 (NaN存NULL)',
    close_price DOUBLE NULL COMMENT '当日收盘价 (打分/回溯用)',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_code_date_factor (stock_code, calc_date, factor_key),
    INDEX idx_fc_calc_date (calc_date),
    INDEX idx_fc_factor_key_date (factor_key, calc_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='多因子预计算缓存（02-20 SPEC v4）';

-- ************************************************************
-- K线形态雷达扫描缓存表（02-14-K线形态选股雷达SPEC 性能优化，2026-09-21）
-- 用途：形态结果只依赖「目标交易日 + 历史日K」，同一日期算一次即恒定；
--       冷扫全市场 ~13s，落库后命中 ~10ms，服务重启/TTL 过期无需重算。
-- 数据量：每个交易日 1 行（payload 为 zlib 压缩 JSON，约 200KB/行），保留最近 40 个交易日
-- 备注：表由 client/services/pattern_scanner.py 惰性创建（CREATE TABLE IF NOT EXISTS）
-- ************************************************************
CREATE TABLE IF NOT EXISTS pattern_scan_cache (
    trade_date VARCHAR(10) NOT NULL COMMENT '扫描目标交易日 (YYYY-MM-DD)',
    scanned INT NOT NULL DEFAULT 0 COMMENT '参与扫描的股票数',
    payload LONGBLOB NOT NULL COMMENT 'zlib 压缩的原始形态信号 JSON',
    updated_at DATETIME NOT NULL COMMENT '最后计算时间',
    PRIMARY KEY (trade_date),
    KEY idx_updated (updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='K线形态雷达扫描结果缓存（02-14）';

-- ── 实盘/回测净值快照（spec 60）──
CREATE TABLE IF NOT EXISTS trade_pnl_snapshot (
  id INT AUTO_INCREMENT PRIMARY KEY,
  snap_date DATE NOT NULL,
  source VARCHAR(16) NOT NULL,
  strategy_key VARCHAR(64) NOT NULL DEFAULT '',
  stock_code VARCHAR(20) NOT NULL DEFAULT '',
  cash DECIMAL(18,2) NULL,
  market_value DECIMAL(18,2) NULL,
  total_asset DECIMAL(18,2) NOT NULL,
  nav_index DECIMAL(12,6) NOT NULL,
  created_at DATETIME NOT NULL,
  UNIQUE KEY uk_date_source (snap_date, source, strategy_key, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ── 73-SPEC 回测订单特征落库（"回测即训练数据生产"，74-SPEC Ump 训练集）──
CREATE TABLE IF NOT EXISTS trade_backtest_run (
  id INT AUTO_INCREMENT PRIMARY KEY,
  strategy_key VARCHAR(64) NOT NULL,
  stock_code VARCHAR(20) NOT NULL,
  params_json JSON NULL,
  start_date DATE NULL,
  end_date DATE NULL,
  metrics_json JSON NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_run_strategy (strategy_key, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_backtest_order (
  id INT AUTO_INCREMENT PRIMARY KEY,
  run_id INT NOT NULL,
  stock_code VARCHAR(20) NOT NULL,
  entry_date DATE NOT NULL,
  exit_date DATE NULL,
  entry_price DECIMAL(12,4) NOT NULL DEFAULT 0,
  exit_price DECIMAL(12,4) NULL,
  pnl_pct DECIMAL(10,4) NOT NULL DEFAULT 0,
  hold_days INT NOT NULL DEFAULT 0,
  features_json JSON NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_order_run (run_id),
  KEY idx_order_code_entry (stock_code, entry_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ── 74-SPEC Ump 边裁证据（已建库需手动执行：ALTER TABLE trade_signal_review ADD COLUMN edge_evidence_json JSON NULL;）──
ALTER TABLE trade_signal_review ADD COLUMN edge_evidence_json JSON NULL;

-- ── 78-SPEC 相似K线检索缓存（当日有效，写时清理 7 天前旧缓存）──
CREATE TABLE IF NOT EXISTS trade_similar_cache (
  cache_key VARCHAR(128) PRIMARY KEY,
  results_json JSON NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ── 89-SPEC RAG 知识库三张表（Phase 3 语料与索引基建）──
-- embedding 用 MEDIUMBLOB 而非 JSON：MySQL 8.0 无原生 VECTOR；
-- float32 打包后 1024 维占 4096 字节，JSON 文本约 1.9 万字节（体积降约 1/5），
-- 且 np.frombuffer(blob, dtype=np.float32) 零解析直读。
CREATE TABLE IF NOT EXISTS kb_document (
  id INT AUTO_INCREMENT PRIMARY KEY,
  source_type ENUM('report','news','review','catalyst','knowledge') NOT NULL,
  source_id VARCHAR(64) DEFAULT NULL COMMENT '来源表主键(news.id / agent_knowledge.id 等)',
  stock_code VARCHAR(20) DEFAULT NULL COMMENT '如 600519.SH',
  title VARCHAR(500) DEFAULT NULL,
  text MEDIUMTEXT DEFAULT NULL COMMENT '正文（indexer 切分的输入；spec 原文缺此列）',
  published_at DATETIME DEFAULT NULL,
  url VARCHAR(500) DEFAULT NULL,
  meta_json JSON DEFAULT NULL COMMENT '来源私有字段(broker/rating/sentiment 等)',
  content_hash CHAR(64) NOT NULL COMMENT '正文 SHA-256 十六进制(小写)',
  char_len INT NOT NULL DEFAULT 0 COMMENT '正文长度(字符)',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY idx_kb_doc_hash (source_type, content_hash),
  KEY idx_kb_doc_code (stock_code, published_at),
  KEY idx_kb_doc_type (source_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 知识库文档';

-- 已建库（在补 text 列之前创建过 kb_document）需手动执行：
--   ALTER TABLE kb_document ADD COLUMN text MEDIUMTEXT DEFAULT NULL AFTER title;
-- 应用启动时 local_db._migrate_kb_document_text 也会幂等补这一列。

CREATE TABLE IF NOT EXISTS kb_chunk (
  id INT AUTO_INCREMENT PRIMARY KEY,
  doc_id INT NOT NULL,
  seq INT NOT NULL COMMENT '文档内序号，从 0 起',
  text TEXT NOT NULL,
  char_len INT NOT NULL,
  breadcrumb VARCHAR(255) NOT NULL DEFAULT '',
  embedding_model VARCHAR(64) DEFAULT NULL,
  embedding_dim INT DEFAULT NULL,
  embedding MEDIUMBLOB DEFAULT NULL COMMENT 'float32 小端打包(numpy tobytes)',
  indexed_document_hash CHAR(64) DEFAULT NULL COMMENT '实际切分的文档正文 SHA-256',
  char_start INT DEFAULT NULL COMMENT '原文起点，包含',
  char_end INT DEFAULT NULL COMMENT '原文终点，不包含',
  document_chunk_count INT DEFAULT NULL COMMENT '本版本实际切片总数',
  index_run_id INT DEFAULT NULL COMMENT '写入该片段的索引运行',
  updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY idx_kb_chunk_doc_seq (doc_id, seq),
  KEY idx_kb_chunk_doc (doc_id),
  FULLTEXT KEY ft_kb_chunk (text) WITH PARSER ngram
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 知识库切片';

CREATE TABLE IF NOT EXISTS kb_index_run (
  id INT AUTO_INCREMENT PRIMARY KEY,
  started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at DATETIME DEFAULT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'running' COMMENT 'running/finished/failed',
  docs INT NOT NULL DEFAULT 0,
  chunks INT NOT NULL DEFAULT 0,
  embedded INT NOT NULL DEFAULT 0,
  skipped INT NOT NULL DEFAULT 0,
  note VARCHAR(500) NOT NULL DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 索引运行记录';

-- 采集失败记录：**没有它采集永远跑不完** —— 失败的 URL 不进 kb_document，
-- 于是永远留在待采池、每轮被重复请求（实测每个死链已被请求 9 次）。
-- 累计 attempts 达上限后从待采池排除，待采数才能单调收敛到 0。
CREATE TABLE IF NOT EXISTS kb_collect_failure (
  url VARCHAR(500) PRIMARY KEY,
  source_id VARCHAR(64) DEFAULT NULL COMMENT 'trade_report_consensus.id',
  attempts INT NOT NULL DEFAULT 1,
  reason VARCHAR(64) NOT NULL DEFAULT '',
  first_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='RAG 采集失败记录（spec 89）';

-- Agent 调用明细（spec 92 持久化）：指标看板的唯一数据源，进程重启不丢。
-- 一次 LLM 调用一行，按 call_key（response_id）合并 meta/completed/failed 三条事件；
-- 成本在 token 到达时按**当时单价**算好并冻结在行里，之后调价不回写历史。
CREATE TABLE IF NOT EXISTS agent_llm_call (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  call_key VARCHAR(128) NOT NULL COMMENT '去重键：response_id；缺失时为 local-uuid',
  trace_id VARCHAR(64) NOT NULL DEFAULT '',
  session_id VARCHAR(64) NOT NULL DEFAULT '',
  model VARCHAR(64) NOT NULL DEFAULT '',
  duration_ms DECIMAL(12,3) DEFAULT NULL COMMENT '一次请求耗时（毫秒）；无结束事件时为 NULL',
  ttft_ms DECIMAL(12,3) DEFAULT NULL COMMENT '首 token 延迟（毫秒）',
  input_tokens INT DEFAULT NULL,
  output_tokens INT DEFAULT NULL,
  cached_tokens INT DEFAULT NULL,
  reasoning_tokens INT DEFAULT NULL,
  usage_missing TINYINT(1) NOT NULL DEFAULT 0 COMMENT '网关未返回 usage；缺失不是 0',
  success TINYINT(1) NOT NULL DEFAULT 1,
  period VARCHAR(16) NOT NULL DEFAULT '' COMMENT 'peak/off_peak/uniform',
  currency VARCHAR(8) NOT NULL DEFAULT '',
  pricing_status VARCHAR(20) NOT NULL DEFAULT 'pending' COMMENT 'ok/pricing_missing/pending',
  input_cost DECIMAL(20,10) DEFAULT NULL,
  output_cost DECIMAL(20,10) DEFAULT NULL,
  total_cost DECIMAL(20,10) DEFAULT NULL,
  called_at DATETIME NOT NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_llm_call_key (call_key),
  KEY idx_llm_called_at (called_at),
  KEY idx_llm_model_time (model, called_at),
  KEY idx_llm_trace (trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='LLM 调用明细（spec 92）';

CREATE TABLE IF NOT EXISTS agent_tool_call (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  trace_id VARCHAR(64) NOT NULL DEFAULT '',
  session_id VARCHAR(64) NOT NULL DEFAULT '',
  tool_name VARCHAR(64) NOT NULL DEFAULT '',
  duration_ms DECIMAL(12,3) DEFAULT NULL,
  success TINYINT(1) NOT NULL DEFAULT 1,
  result_text MEDIUMTEXT DEFAULT NULL,
  evidence_span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT 'Spec 113 实际执行节点',
  called_at DATETIME NOT NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_tool_evidence_span (evidence_span_id),
  KEY idx_tool_called_at (called_at),
  KEY idx_tool_name_time (tool_name, called_at),
  KEY idx_tool_trace (trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='工具调用明细（spec 92）';

CREATE TABLE IF NOT EXISTS agent_conversation (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  trace_id VARCHAR(64) NOT NULL,
  session_id VARCHAR(64) NOT NULL DEFAULT '',
  duration_ms INT NOT NULL DEFAULT 0,
  llm_calls INT NOT NULL DEFAULT 0,
  tool_calls INT NOT NULL DEFAULT 0,
  outcome VARCHAR(32) NOT NULL DEFAULT '',
  final_chars INT NOT NULL DEFAULT 0,
  started_at DATETIME NOT NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_conv_trace (trace_id),
  KEY idx_conv_started_at (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='对话级指标（spec 92）';

CREATE TABLE IF NOT EXISTS agent_chat_image (
    session_id VARCHAR(64) NOT NULL,
    trace_id CHAR(32) NOT NULL,
    image_index TINYINT UNSIGNED NOT NULL DEFAULT 1,
    filename VARCHAR(255) NOT NULL,
    media_type VARCHAR(16) NOT NULL,
    sha256 CHAR(64) NOT NULL,
    content LONGBLOB NOT NULL,
    PRIMARY KEY (session_id, trace_id, image_index)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='普通聊天各消息上传的图片原件';

CREATE TABLE IF NOT EXISTS agent_chat_request (
    principal CHAR(64) NOT NULL,
    request_id CHAR(32) NOT NULL,
    input_digest CHAR(64) NOT NULL,
    session_id VARCHAR(64) NOT NULL,
    trace_id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (principal, request_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='普通对话幂等回合归属';

CREATE TABLE IF NOT EXISTS agent_budget_day (
    principal CHAR(64) NOT NULL,
    budget_day DATE NOT NULL,
    committed DECIMAL(20,8) NOT NULL DEFAULT 0,
    PRIMARY KEY (principal, budget_day)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户每日模型费用及在途预留';

CREATE TABLE IF NOT EXISTS agent_budget_attempt (
    attempt_id CHAR(32) PRIMARY KEY,
    principal CHAR(64) NOT NULL,
    budget_day DATE NOT NULL,
    trace_id CHAR(32) NOT NULL,
    reserved DECIMAL(20,8) NOT NULL,
    settled DECIMAL(20,8) DEFAULT NULL,
    KEY idx_budget_trace (trace_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='真实供应商尝试的费用预留与结算';

CREATE TABLE IF NOT EXISTS agent_dashboard_state (
  id TINYINT PRIMARY KEY,
  since_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指标看板统计起点（spec 92）';

-- SPEC 113 BEGIN
CREATE TABLE IF NOT EXISTS agent_trace_run (
  trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
  principal CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  entrypoint VARCHAR(64) NOT NULL,
  session_id VARCHAR(160) NULL,
  origin_trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  task_run_id BIGINT NULL,
  index_run_id BIGINT NULL,
  plan_execution_id VARCHAR(128) NULL,
  process_instance CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  process_host CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  process_id INT UNSIGNED NOT NULL,
  process_token VARCHAR(48) NULL,
  code_version VARCHAR(160) NULL,
  config_fingerprint CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  otel_trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  otel_span_id CHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  record_version TINYINT UNSIGNED NOT NULL DEFAULT 2,
  status VARCHAR(20) NOT NULL DEFAULT 'running',
  outcome VARCHAR(24) NULL,
  evidence_state VARCHAR(24) NOT NULL DEFAULT 'recording',
  error_code VARCHAR(96) NULL,
  missing JSON NULL,
  started_at DATETIME(6) NOT NULL,
  heartbeat_at DATETIME(6) NOT NULL,
  finished_at DATETIME(6) NULL,
  KEY idx_trace_principal_time (principal, started_at, trace_id),
  KEY idx_trace_session_time (principal, session_id, started_at, trace_id),
  KEY idx_trace_task_run (principal, task_run_id),
  KEY idx_trace_index_run (principal, index_run_id),
  KEY idx_trace_origin (principal, origin_trace_id),
  KEY idx_trace_process (process_host, status, heartbeat_at),
  KEY idx_trace_instance (process_instance, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='执行根与证据状态（Spec 113）';

CREATE TABLE IF NOT EXISTS agent_trace_span (
  span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
  trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  parent_span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  kind VARCHAR(40) NOT NULL,
  owner VARCHAR(64) NOT NULL,
  name VARCHAR(128) NOT NULL,
  task_id VARCHAR(64) NULL,
  logical_request_id VARCHAR(128) NULL,
  attempt_index INT UNSIGNED NULL,
  response_id VARCHAR(160) NULL,
  otel_trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  otel_span_id CHAR(16) CHARACTER SET ascii COLLATE ascii_bin NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'running',
  error_code VARCHAR(96) NULL,
  response_presence VARCHAR(20) NULL,
  metadata JSON NULL,
  started_at DATETIME(6) NOT NULL,
  finished_at DATETIME(6) NULL,
  duration_ms DECIMAL(16,3) NULL,
  KEY idx_trace_span_parent (trace_id, parent_span_id),
  KEY idx_trace_span_page (trace_id, started_at, span_id),
  KEY idx_trace_span_attempt (trace_id, logical_request_id, attempt_index),
  CONSTRAINT fk_trace_span_run FOREIGN KEY (trace_id) REFERENCES agent_trace_run (trace_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='执行节点与实际请求尝试（Spec 113）';

CREATE TABLE IF NOT EXISTS agent_trace_event (
  seq BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  event_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  event_type VARCHAR(96) NOT NULL,
  payload_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  data JSON NULL,
  clarification_origin_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin GENERATED ALWAYS AS (
    CASE WHEN event_type='clarification.resumed'
      AND CHAR_LENGTH(JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')))=32
      AND REGEXP_LIKE(JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')),'^[0-9a-f]{32}$','c')
    THEN JSON_UNQUOTE(JSON_EXTRACT(data,'$.origin_trace_id')) END
  ) VIRTUAL,
  occurred_at DATETIME(6) NOT NULL,
  committed_at DATETIME(6) NOT NULL,
  UNIQUE KEY uk_trace_event_id (trace_id, event_id),
  KEY idx_trace_event_page (trace_id, seq),
  KEY idx_trace_event_node (trace_id, span_id, seq),
  KEY idx_trace_clarification_origin (clarification_origin_id, seq),
  CONSTRAINT fk_trace_event_run FOREIGN KEY (trace_id) REFERENCES agent_trace_run (trace_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='按提交顺序保存的执行事件（Spec 113）';

CREATE TABLE IF NOT EXISTS agent_trace_payload (
  payload_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
  trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  principal CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  label VARCHAR(64) NOT NULL,
  format VARCHAR(24) NOT NULL,
  original_bytes BIGINT UNSIGNED NOT NULL,
  stored_bytes BIGINT UNSIGNED NOT NULL,
  redacted TINYINT(1) NOT NULL,
  capture_complete TINYINT(1) NOT NULL,
  producer_complete TINYINT(1) NULL,
  sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  chunk_count INT UNSIGNED NOT NULL,
  manifest JSON NULL,
  manifest_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
  source_trace_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  source_payload_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
  created_at DATETIME(6) NOT NULL,
  retained_until DATETIME(6) NULL,
  expired_at DATETIME(6) NULL,
  KEY idx_trace_payloads (trace_id, span_id, payload_id),
  KEY idx_trace_payload_source (source_payload_id, expired_at, retained_until),
  KEY idx_trace_payload_budget (principal, expired_at),
  KEY idx_trace_payload_retention (principal, expired_at, retained_until),
  CONSTRAINT fk_trace_payload_run FOREIGN KEY (trace_id) REFERENCES agent_trace_run (trace_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='受控正文清单及跨执行引用（Spec 113）';

CREATE TABLE IF NOT EXISTS agent_trace_payload_chunk (
  payload_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  chunk_index INT UNSIGNED NOT NULL,
  body MEDIUMBLOB NOT NULL,
  PRIMARY KEY (payload_id, chunk_index),
  CONSTRAINT fk_trace_chunk_payload FOREIGN KEY (payload_id) REFERENCES agent_trace_payload (payload_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='正文 UTF-8 分块（Spec 113）';
-- SPEC 113 END


-- Spec 119 影响因子：公开电报、来源排期及双因子版本归档
CREATE TABLE IF NOT EXISTS impact_news_scan (
    slot_at DATETIME NOT NULL PRIMARY KEY,
    observed_at DATETIME(6) NOT NULL,
    status VARCHAR(16) NOT NULL,
    head_id VARCHAR(32) NULL,
    covered_from DATETIME(6) NULL,
    prior_seen BOOLEAN NOT NULL,
    identity_gaps JSON NOT NULL,
    reason VARCHAR(100) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_news_item (
    news_id VARCHAR(32) PRIMARY KEY,
    published_at DATETIME(6) NOT NULL,
    first_seen_at DATETIME(6) NOT NULL,
    title TEXT NOT NULL,
    body MEDIUMTEXT NOT NULL,
    url VARCHAR(160) NOT NULL,
    KEY impact_news_published (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_news_labels (
    news_id VARCHAR(32) NOT NULL,
    visible_at DATETIME(6) NOT NULL,
    labels_json JSON NOT NULL,
    PRIMARY KEY (news_id,visible_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_schedule_day (
    source VARCHAR(40) NOT NULL,
    event_date DATE NOT NULL,
    visible_at DATETIME(6) NOT NULL,
    events_json JSON NOT NULL,
    PRIMARY KEY (source,event_date,visible_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_run (
    run_id CHAR(32) PRIMARY KEY,
    request_key CHAR(64) NOT NULL,
    active_key CHAR(64) NULL UNIQUE,
    input_hash CHAR(64) NULL,
    reused_run_id CHAR(32) NULL,
    status VARCHAR(16) NOT NULL,
    params_json JSON NOT NULL,
    started_at DATETIME(6) NOT NULL,
    heartbeat_at DATETIME(6) NOT NULL,
    archived_at DATETIME(6) NULL,
    report_json LONGTEXT NULL,
    error VARCHAR(300) NULL,
    UNIQUE KEY impact_report_version (request_key,input_hash),
    KEY impact_report_latest (status,archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_input (
    run_id CHAR(32) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id,stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_day (
    run_id CHAR(32) NOT NULL,
    signal_date DATE NOT NULL,
    summary_json LONGTEXT NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id,signal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_regime_study (
    study_id CHAR(64) PRIMARY KEY,
    archived_at DATETIME(6) NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    KEY impact_regime_latest (archived_at,study_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_close_catalog (
    formula_version VARCHAR(64) PRIMARY KEY,
    definitions JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_close (
    input_version CHAR(64) PRIMARY KEY,
    trade_date DATE NOT NULL,
    published_at DATETIME(6) NOT NULL,
    selected_at DATETIME(6) NOT NULL,
    meta_json JSON NOT NULL,
    stock_count INT NULL,
    KEY impact_close_latest (trade_date,selected_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_factor_close_stock (
    input_version CHAR(64) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    evidence BLOB NOT NULL,
    frozen_input MEDIUMBLOB NOT NULL,
    PRIMARY KEY (input_version,stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_industry_replay (
    run_id CHAR(32) PRIMARY KEY,
    input_version CHAR(64) NOT NULL UNIQUE,
    archived_at DATETIME(6) NOT NULL,
    manifest_json JSON NOT NULL,
    report_json JSON NOT NULL,
    KEY impact_industry_latest (archived_at, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS impact_industry_replay_item (
    run_id CHAR(32) NOT NULL,
    item_key VARCHAR(80) NOT NULL,
    chunk_index SMALLINT UNSIGNED NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id, item_key, chunk_index),
    FOREIGN KEY (run_id) REFERENCES impact_industry_replay(run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
