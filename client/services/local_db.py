"""
本地数据库 — MySQL QTrader 库（pymysql 后端）

项目统一 MySQL 存储：local_db 封装提供与旧版一致的读写接口，
数据落在 QTrader 库（建表 DDL 与 Mysql/QTrader.sql 一致），供市场情绪 /
宏观指标 / 策略信号缓存 / AI 下单提案等业务表读写。

用法:
    from client.services.local_db import get_db
    db = get_db("live")
    rows = db.execute("SELECT * FROM macro_indicators WHERE indicator=%s", ("cpi",))
    db.execute_update("UPDATE ... SET ... WHERE id=%s", (1,))
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Optional

import pymysql

# 连接配置来自 qmt_collect/db_config（QTRADER_SQL_* 环境变量 / .env / 默认值）；
# 连接获取走 client/services/db_pool 连接池（见 spec 19），消除每次查询新建连接的握手开销
from client.services.db_pool import get_conn  # noqa: E402
from client.services.pnl_snapshot import DDL as PNL_SNAPSHOT_DDL
from client.services.report_evidence import CREATE_EVIDENCE
from client.services.stock_quote_archive import CREATE_QUOTE_ARCHIVE

logger = logging.getLogger(__name__)

# 建表 DDL（与 Mysql/QTrader.sql 保持一致；逐条执行，pymysql 不支持多语句）
_SCHEMA = """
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

CREATE TABLE IF NOT EXISTS stock_share_capital_evidence (
    stock_code VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    source VARCHAR(16) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    payload_json JSON NOT NULL,
    PRIMARY KEY (stock_code, trade_date, source, captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='按实际观测时点留存指定交易日的合约与股本披露';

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS plan_reviews (
    id INT AUTO_INCREMENT PRIMARY KEY,
    review_date DATE,
    stock_code VARCHAR(20),
    stock_name VARCHAR(50),
    verdict VARCHAR(50),
    summary TEXT,
    reasons_json TEXT,
    suggested_action VARCHAR(100),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指数日线（复盘用，spec 61）';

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='大盘与板块日度复盘（spec 61）';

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='持仓个股日K×分时复盘（spec 61 Phase 2）';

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS market_sentiment_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    recorded_at DATETIME NOT NULL,
    composite_score DECIMAL(8,2) NOT NULL,
    composite_label VARCHAR(20),
    KEY idx_sentiment_ts (recorded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS macro_indicators (
    id INT AUTO_INCREMENT PRIMARY KEY,
    indicator VARCHAR(30) NOT NULL,
    value DECIMAL(14,4) NOT NULL,
    unit VARCHAR(20) DEFAULT '%',
    period VARCHAR(10) NOT NULL,
    published_at DATETIME,
    fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_macro_indicator_period (indicator, period),
    KEY idx_macro_indicator (indicator)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS strategy_signals_cache (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    `signal` VARCHAR(10) NOT NULL,
    reason VARCHAR(500),
    indicator_value DECIMAL(14,4),
    price DECIMAL(12,4),
    scan_date DATE NOT NULL,
    params_hash VARCHAR(64) NOT NULL DEFAULT '' COMMENT '策略参数指纹（缓存按参数隔离）',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY idx_signal_strategy_stock_date (strategy_key, stock_code, scan_date),
    KEY idx_signal_strategy_date (strategy_key, scan_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS order_proposals (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50),
    side VARCHAR(10) NOT NULL,
    qty INT NOT NULL,
    price DECIMAL(12,4),
    reason VARCHAR(500),
    status VARCHAR(20) DEFAULT 'pending',
    created_at DATETIME,
    decided_at DATETIME,
    KEY idx_proposal_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sim_account (
    id INT AUTO_INCREMENT PRIMARY KEY,
    cash DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '已弃用（模拟盘不再用现金池）',
    realized_pnl DECIMAL(16,4) NOT NULL DEFAULT 0 COMMENT '累计已实现盈亏',
    last_settle_date DATE DEFAULT NULL COMMENT '最近结算日（T+1 解冻幂等标记）',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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

CREATE TABLE IF NOT EXISTS trade_watchlist (
    id INT AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL COMMENT '股票代码(含后缀)',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_watchlist_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='自选股清单（原存浏览器 localStorage，2026-10 迁 MySQL）';

CREATE TABLE IF NOT EXISTS trade_fast_news (
    news_id VARCHAR(32) PRIMARY KEY,
    published_at DATETIME NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    stock_codes JSON NOT NULL,
    INDEX idx_fast_news_time (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_fast_news_progress (
    trade_date DATE PRIMARY KEY,
    head_id VARCHAR(32) NULL,
    pending JSON NOT NULL,
    latest_window JSON NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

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
    expires_at DATETIME DEFAULT NULL COMMENT '过期时间；NULL=永不过期（规则/教训/未设时效）',
    fact_scope VARCHAR(32) NOT NULL DEFAULT '' COMMENT '依赖的外部事实域，如 portfolio；空=不随事实变化失效',
    fact_hash CHAR(64) DEFAULT NULL COMMENT '保存时该事实的指纹，变化即视为过期',
    deleted_at DATETIME DEFAULT NULL COMMENT '软删除时间；NULL=有效，超过回收期后硬删',
    expire_reason VARCHAR(32) DEFAULT NULL COMMENT 'ttl/fact_changed/manual',
    content_key CHAR(64) DEFAULT NULL COMMENT '归一化内容哈希，用于跨会话去重',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_kind (kind), KEY idx_stock (stock_code), KEY idx_expires (expires_at),
    KEY idx_deleted (deleted_at), KEY idx_content_key (content_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 记忆知识库';

-- 会话归档日志：记录每个会话是否被归档判官处理过（含“无产出”），
-- 以及归档时的源文件指纹；文件变化后允许增量重新归档。
CREATE TABLE IF NOT EXISTS agent_memory_archive_log (
    session_id VARCHAR(64) PRIMARY KEY,
    outcome VARCHAR(20) NOT NULL COMMENT 'archived/empty/empty_source/failed',
    item_count INT NOT NULL DEFAULT 0,
    source_mtime BIGINT DEFAULT NULL COMMENT '归档时文件 mtime（纳秒）',
    source_size BIGINT DEFAULT NULL COMMENT '归档时文件字节数',
    attempts INT NOT NULL DEFAULT 0 COMMENT '连续失败次数',
    next_retry_at DATETIME DEFAULT NULL COMMENT '失败退避后的下次重试时间',
    last_error VARCHAR(255) DEFAULT NULL COMMENT '最近一次失败摘要',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='记忆归档会话处理日志';

-- 归档 LLM 调用记录：用于小时/日预算与统计（spec 136）
CREATE TABLE IF NOT EXISTS agent_memory_archive_call (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    called_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    session_id VARCHAR(64) DEFAULT '',
    outcome VARCHAR(20) DEFAULT '',
    KEY idx_call_time (called_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='记忆归档调用记录';

-- ── spec 89：RAG 知识库三张表 ──────────────────────────────────────────
-- embedding 用 MEDIUMBLOB 而非 JSON：float32 打包 1024 维占 4096 字节，
-- JSON 文本形式约 1.9 万字节（体积降到约 1/5），且 np.frombuffer 零解析直读。
-- ⚠️ `text` 列是实现期补的：spec 原文的 kb_document 只有 char_len 没有正文字段，
-- 而 indexer 必须拿到正文才能切分（`trade_report_consensus` 里没有正文），
-- 所以正文必须落在 kb_document 上，否则索引器无米下锅。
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

-- 采集失败记录：**没有它采集永远跑不完**——失败的 URL 不进 kb_document，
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

CREATE TABLE IF NOT EXISTS intraday_style_profile (
    stock_code VARCHAR(20) NOT NULL,
    as_of_date DATE NOT NULL,
    sample_days INT NOT NULL,
    style_counts JSON NOT NULL,
    profile_text VARCHAR(500) NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (stock_code, as_of_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='个股分时风格画像';
"""

_SCHEMA_STATEMENTS = [s.strip() for s in _SCHEMA.split(";") if s.strip()] + [PNL_SNAPSHOT_DDL.strip(), CREATE_QUOTE_ARCHIVE, CREATE_EVIDENCE]


class LocalDB:
    """本地数据库连接管理（MySQL QTrader 库）"""

    def __init__(self, mode: str = "live") -> None:
        # mode 保留以兼容旧接口；MySQL 下业务表全局共享，不按模式隔离
        self.mode = mode

    def _connect(self) -> Any:
        return get_conn()

    def ensure_schema(self) -> None:
        """幂等建表（首次访问时调用，DDL 见 Mysql/QTrader.sql）"""
        from client.services.execution_evidence_storage import install_schema

        conn = self._connect()
        try:
            with conn.cursor() as cur:
                for stmt in _SCHEMA_STATEMENTS:
                    cur.execute(stmt)
                cur.execute("SHOW COLUMNS FROM agent_chat_image LIKE 'image_index'")
                if cur.fetchone() is None:
                    cur.execute("ALTER TABLE agent_chat_image ADD COLUMN image_index TINYINT UNSIGNED NOT NULL DEFAULT 1 "
                                "AFTER trace_id, DROP PRIMARY KEY, ADD PRIMARY KEY(session_id,trace_id,image_index)")
                cur.execute("SHOW COLUMNS FROM report_price_evidence")
                columns = {row[0] for row in cur.fetchall()}
                for name, kind in (("bars_json", "JSON"), ("adjustment_date", "DATE")):
                    if name not in columns:
                        cur.execute(f"ALTER TABLE report_price_evidence ADD COLUMN {name} {kind} NULL")
                install_schema(cur)
                self._migrate_signal_cache_params_hash(cur)
                self._migrate_sim_position_last_price(cur)
                self._migrate_sim_position_strategy_key(cur)
                self._migrate_sim_account_pnl(cur)
                self._migrate_sim_daily_nav_pnl(cur)
                self._migrate_sim_trading_strategy_group(cur)
                self._migrate_sim_trading_strategy_start_date(cur)
                self._migrate_sim_trading_strategy_risk(cur)
                self._migrate_sim_trade_time(cur)
                self._migrate_kb_document_text(cur)
                self._migrate_kb_chunk_provenance(cur)
                self._migrate_agent_knowledge_embedding(cur)
                self._migrate_agent_knowledge_expiry(cur)
                self._migrate_agent_memory_enhancements(cur)
                self._migrate_agent_memory_quality(cur)
                self._migrate_agent_tool_call_result(cur)
                self._migrate_tool_evidence_identity(cur)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _migrate_signal_cache_params_hash(cur: Any) -> None:
        """为已存在的 strategy_signals_cache 表补 params_hash 列（幂等迁移）

        CREATE TABLE IF NOT EXISTS 不会改动既有表。2026-08-06 起信号缓存按
        策略参数指纹隔离（见 strategy_scanner._params_fingerprint），旧库需
        ALTER 补列；列已存在（MySQL errno 1060）时忽略。
        """
        try:
            cur.execute(
                "ALTER TABLE strategy_signals_cache "
                "ADD COLUMN params_hash VARCHAR(64) NOT NULL DEFAULT '' "
                "COMMENT '策略参数指纹（缓存按参数隔离）' AFTER price"
            )
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise

    @staticmethod
    def _migrate_sim_position_last_price(cur: Any) -> None:
        """为已存在的 sim_position 表补 last_price 列（幂等迁移）

        CREATE TABLE IF NOT EXISTS 不会改动既有表。持仓市值需按最近成交价估值
        （SimBroker._market_value 读 last_price），旧库需 ALTER 补列；列已存在
        （MySQL errno 1060）时忽略。补列后把既有持仓行的 last_price 回填为
        avg_price，避免恢复时读到 NULL 导致估值失败。
        """
        try:
            cur.execute(
                "ALTER TABLE sim_position "
                "ADD COLUMN last_price DECIMAL(14,4) DEFAULT NULL "
                "COMMENT '最近成交价（持仓市值估值用）' AFTER avg_price"
            )
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise
        try:
            cur.execute(
                "UPDATE sim_position SET last_price = avg_price WHERE last_price IS NULL"
            )
        except pymysql.err.OperationalError as e:
            # 回填失败不应阻断启动，记录日志（正常情况表已存在不会失败）
            if e.args[0] != 1146:  # 1146: Table doesn't exist
                logger.warning("sim_position last_price 回填失败: %s", e)

    @staticmethod
    def _migrate_sim_position_strategy_key(cur: Any) -> None:
        """为既有 sim_position 表补 strategy_key 列并换唯一键（幂等迁移）

        CREATE TABLE IF NOT EXISTS 不会改动既有表。模拟盘重构后持仓按
        "策略 × 股票"独立记账（同一股票可挂多个策略、各持独立仓位），
        旧库需 ALTER 补列并替换唯一键；列已存在（errno 1060）/唯一键
        已存在（errno 1061）/旧普通索引不存在时忽略。
        """
        try:
            cur.execute(
                "ALTER TABLE sim_position "
                "ADD COLUMN strategy_key VARCHAR(50) NOT NULL DEFAULT '' "
                "COMMENT '所属策略（同一股票可挂多策略，各持独立仓位）' AFTER id"
            )
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise
        try:
            cur.execute("ALTER TABLE sim_position DROP INDEX idx_sim_pos_code")
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1091:  # 1091: Can't DROP ...; check that column/key exists
                raise
        try:
            cur.execute(
                "ALTER TABLE sim_position ADD UNIQUE KEY uk_sim_pos (strategy_key, stock_code)"
            )
        except pymysql.err.OperationalError as e:
            if e.args[0] == 1062:
                # 1062: Duplicate entry——存量数据 (strategy_key, stock_code) 重复，
                # 保留每组最小 id 的行、删除其余，再重建唯一键，避免阻断整库初始化
                cur.execute(
                    "DELETE p1 FROM sim_position p1 JOIN sim_position p2 "
                    "ON p1.strategy_key=p2.strategy_key AND p1.stock_code=p2.stock_code "
                    "AND p1.id>p2.id"
                )
                cur.execute(
                    "ALTER TABLE sim_position ADD UNIQUE KEY uk_sim_pos "
                    "(strategy_key, stock_code)"
                )
            elif e.args[0] != 1061:  # 1061: Duplicate key name
                raise

    @staticmethod
    def _migrate_sim_account_pnl(cur: Any) -> None:
        """为既有 sim_account 表补 realized_pnl / last_settle_date 列（幂等迁移）

        模拟盘改为"无现金池"后，账户单行只记累计已实现盈亏与结算标记；
        旧库需 ALTER 补列，列已存在（errno 1060）时忽略。
        """
        for sql in (
            "ALTER TABLE sim_account ADD COLUMN realized_pnl DECIMAL(16,4) "
            "NOT NULL DEFAULT 0 COMMENT '累计已实现盈亏' AFTER cash",
            "ALTER TABLE sim_account ADD COLUMN last_settle_date DATE DEFAULT NULL "
            "COMMENT '最近结算日（T+1 解冻幂等标记）' AFTER realized_pnl",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise

    @staticmethod
    def _migrate_sim_trade_time(cur: Any) -> None:
        """为既有 sim_trade 表补 trade_time 列（幂等迁移）

        分时图靠日内时刻定位买卖点（同一天买卖在日K上重合）；
        历史行无法追溯真实时刻，保持 NULL，由前端提示重新回放补齐。
        """
        try:
            cur.execute(
                "ALTER TABLE sim_trade ADD COLUMN trade_time VARCHAR(8) DEFAULT NULL "
                "COMMENT '成交日内时刻 HH:MM（分时图定位买卖点用）' AFTER traded_at")
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise

    @staticmethod
    def _migrate_kb_document_text(cur: Any) -> None:
        """为既有 kb_document 补正文字段（幂等迁移）

        实现期发现 spec 89 §2.2 的 `kb_document` 只有 `char_len` 没有正文列，
        而 indexer 必须拿正文才能 `chunk_text`（`trade_report_consensus` 里没有正文）。
        已建库需要这条 ALTER；新建库由 `_SCHEMA` 直接带该列。
        """
        try:
            cur.execute(
                "ALTER TABLE kb_document ADD COLUMN text MEDIUMTEXT DEFAULT NULL "
                "COMMENT '正文（indexer 切分的输入）' AFTER title")
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise
        except pymysql.err.ProgrammingError:
            pass  # 表还不存在（本轮 _SCHEMA 已建，防御性兜底）

    @staticmethod
    def _migrate_kb_chunk_provenance(cur: Any) -> None:
        """标记新索引的文档版本和原文位置。已有切片保留未知值。"""
        cur.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='kb_chunk'"
        )
        existing = {row[0] for row in cur.fetchall()}
        columns = {
            "indexed_document_hash": "CHAR(64) DEFAULT NULL",
            "char_start": "INT DEFAULT NULL",
            "char_end": "INT DEFAULT NULL",
            "document_chunk_count": "INT DEFAULT NULL",
            "index_run_id": "INT DEFAULT NULL",
            "updated_at": "DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)",
        }
        for name, definition in columns.items():
            if name not in existing:
                try:
                    cur.execute(f"ALTER TABLE kb_chunk ADD COLUMN {name} {definition}")
                except pymysql.err.OperationalError as error:
                    if error.args[0] != 1060:
                        raise

    @staticmethod
    def _migrate_agent_knowledge_embedding(cur: Any) -> None:
        """为既有 agent_knowledge 表补向量列（幂等迁移，spec 43 §3.3 方案 A）

        新建库由 `_SCHEMA` 直接带三列；已建库需要这条 ALTER，否则
        `embed_pending_knowledge` 与向量重排都无法工作。
        """
        for sql in (
            "ALTER TABLE agent_knowledge ADD COLUMN embedding MEDIUMBLOB DEFAULT NULL "
            "COMMENT 'float32 打包的向量' AFTER source",
            "ALTER TABLE agent_knowledge ADD COLUMN embedding_model VARCHAR(64) "
            "DEFAULT '' COMMENT '生成该向量的模型名' AFTER embedding",
            "ALTER TABLE agent_knowledge ADD COLUMN embedding_dim INT DEFAULT NULL "
            "COMMENT '向量维度' AFTER embedding_model",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise
            except pymysql.err.ProgrammingError:
                pass  # 表还不存在（本轮 _SCHEMA 已建，防御性兜底）

    @staticmethod
    def _migrate_agent_knowledge_expiry(cur: Any) -> None:
        """为既有 agent_knowledge 补时效列，并按新策略回填历史观点/结论（幂等）。

        新建库由 `_SCHEMA` 直接带列；已建库需要 ALTER。历史 insight/summary
        没有 expires_at，按 created_at + 默认 TTL 回填，让旧时点结论能按期清理；
        rule/lesson 保持永久。回填只针对 expires_at IS NULL 的行，可重复执行。
        """
        for sql in (
            "ALTER TABLE agent_knowledge ADD COLUMN expires_at DATETIME DEFAULT NULL "
            "COMMENT '过期时间；NULL=永不过期' AFTER embedding_dim",
            "ALTER TABLE agent_knowledge ADD COLUMN fact_scope VARCHAR(32) NOT NULL DEFAULT '' "
            "COMMENT '依赖的外部事实域' AFTER expires_at",
            "ALTER TABLE agent_knowledge ADD COLUMN fact_hash CHAR(64) DEFAULT NULL "
            "COMMENT '保存时事实指纹' AFTER fact_scope",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise
            except pymysql.err.ProgrammingError:
                pass  # 表还不存在（本轮 _SCHEMA 已建，防御性兜底）
        try:
            cur.execute("SHOW INDEX FROM agent_knowledge WHERE Key_name='idx_expires'")
            if cur.fetchone() is None:
                cur.execute("ALTER TABLE agent_knowledge ADD KEY idx_expires (expires_at)")
        except pymysql.err.ProgrammingError:
            pass
        try:
            from client.services.agent_memory import memory_ttl_days

            cur.execute(
                "UPDATE agent_knowledge SET expires_at = DATE_ADD(created_at, INTERVAL %s DAY) "
                "WHERE expires_at IS NULL AND kind IN ('insight','summary')",
                (memory_ttl_days(),))
        except pymysql.err.ProgrammingError:
            pass

    @staticmethod
    def _migrate_agent_memory_enhancements(cur: Any) -> None:
        """spec 135：补齐软删除/失效原因与归档日志的增量、退避字段（幂等）。"""
        knowledge_columns = (
            ("deleted_at", "DATETIME DEFAULT NULL COMMENT '软删除时间' AFTER fact_hash"),
            ("expire_reason", "VARCHAR(32) DEFAULT NULL COMMENT 'ttl/fact_changed/manual' AFTER deleted_at"),
        )
        for name, definition in knowledge_columns:
            try:
                cur.execute(f"ALTER TABLE agent_knowledge ADD COLUMN {name} {definition}")
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise
            except pymysql.err.ProgrammingError:
                pass
        log_columns = (
            ("source_mtime", "BIGINT DEFAULT NULL COMMENT '归档时文件 mtime(纳秒)' AFTER item_count"),
            ("source_size", "BIGINT DEFAULT NULL COMMENT '归档时文件字节数' AFTER source_mtime"),
            ("attempts", "INT NOT NULL DEFAULT 0 COMMENT '连续失败次数' AFTER source_size"),
            ("next_retry_at", "DATETIME DEFAULT NULL COMMENT '失败退避的下次重试时间' AFTER attempts"),
            ("last_error", "VARCHAR(255) DEFAULT NULL COMMENT '最近一次失败摘要' AFTER next_retry_at"),
        )
        for name, definition in log_columns:
            try:
                cur.execute(f"ALTER TABLE agent_memory_archive_log ADD COLUMN {name} {definition}")
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:
                    raise
            except pymysql.err.ProgrammingError:
                pass
        try:
            cur.execute("SHOW INDEX FROM agent_knowledge WHERE Key_name='idx_deleted'")
            if cur.fetchone() is None:
                cur.execute("ALTER TABLE agent_knowledge ADD KEY idx_deleted (deleted_at)")
        except pymysql.err.ProgrammingError:
            pass

    @staticmethod
    def _migrate_agent_memory_quality(cur: Any) -> None:
        """spec 136：补内容哈希列与去重索引（调用记录表由 _SCHEMA 创建）。"""
        try:
            cur.execute(
                "ALTER TABLE agent_knowledge ADD COLUMN content_key CHAR(64) DEFAULT NULL "
                "COMMENT '归一化内容哈希' AFTER expire_reason")
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:
                raise
        except pymysql.err.ProgrammingError:
            pass
        try:
            cur.execute("SHOW INDEX FROM agent_knowledge WHERE Key_name='idx_content_key'")
            if cur.fetchone() is None:
                cur.execute("ALTER TABLE agent_knowledge ADD KEY idx_content_key (content_key)")
        except pymysql.err.ProgrammingError:
            pass

    @staticmethod
    def _migrate_agent_tool_call_result(cur: Any) -> None:
        """为既有 agent_tool_call 表补工具返回正文列（幂等迁移，spec 93 §2.5.3）

        新建库由 `_SCHEMA` 直接带该列；已建库缺它就还原不出完整轨迹，
        评测的结构化与数字接地断言只能跳过。
        """
        try:
            cur.execute(
                "ALTER TABLE agent_tool_call ADD COLUMN result_text MEDIUMTEXT "
                "DEFAULT NULL COMMENT '工具返回正文（脱敏+截断，评测还原用）' "
                "AFTER success")
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise
        except pymysql.err.ProgrammingError:
            pass  # 表还不存在（本轮 _SCHEMA 已建，防御性兜底）

    @staticmethod
    def _migrate_tool_evidence_identity(cur: Any) -> None:
        """为新工具明细提供物理执行标识，旧行继续保留原值。"""
        try:
            cur.execute(
                "ALTER TABLE agent_tool_call "
                "ADD COLUMN evidence_span_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL, "
                "ADD UNIQUE KEY uk_tool_evidence_span (evidence_span_id)"
            )
        except pymysql.err.OperationalError as error:
            if error.args[0] != 1060:  # 新库或已完成这次原子迁移。
                raise

    @staticmethod
    def _migrate_sim_daily_nav_pnl(cur: Any) -> None:
        """为既有 sim_daily_nav 表补 realized_pnl / unrealized_pnl 列（幂等迁移）"""
        for sql in (
            "ALTER TABLE sim_daily_nav ADD COLUMN realized_pnl DECIMAL(16,4) "
            "NOT NULL DEFAULT 0 COMMENT '累计已实现盈亏' AFTER total_asset",
            "ALTER TABLE sim_daily_nav ADD COLUMN unrealized_pnl DECIMAL(16,4) "
            "NOT NULL DEFAULT 0 COMMENT '浮动盈亏' AFTER realized_pnl",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise

    @staticmethod
    def _migrate_sim_trading_strategy_group(cur: Any) -> None:
        """为既有 sim_trading_strategy 表补 group_key / combine 列（幂等迁移）

        模拟盘支持"一股票多策略组合"后，同组策略共管一仓；旧库需 ALTER 补列，
        列已存在（errno 1060）时忽略。
        """
        for sql in (
            "ALTER TABLE sim_trading_strategy ADD COLUMN group_key VARCHAR(40) "
            "NOT NULL DEFAULT '' COMMENT '组合标识；空=独立（每策略一仓）' AFTER strategy_key",
            "ALTER TABLE sim_trading_strategy ADD COLUMN combine VARCHAR(8) "
            "NOT NULL DEFAULT 'or' COMMENT '组合内信号合并：or/and' AFTER group_key",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:  # 1060: Duplicate column name
                    raise

    @staticmethod
    def _migrate_sim_trading_strategy_start_date(cur: Any) -> None:
        """为既有 sim_trading_strategy 表补 start_date 列（幂等迁移）

        模拟盘支持"从挂载起始日历史重演"后，挂载项需记录起始日；旧库需 ALTER
        补列，列已存在（errno 1060）时忽略。存量行为 NULL → 回放时按该股可得
        最早交易日处理。
        """
        try:
            cur.execute(
                "ALTER TABLE sim_trading_strategy "
                "ADD COLUMN start_date DATE DEFAULT NULL "
                "COMMENT '回放起始日；空=从可得最早交易日' AFTER combine"
            )
        except pymysql.err.OperationalError as e:
            if e.args[0] != 1060:  # 1060: Duplicate column name
                raise

    @staticmethod
    def _migrate_sim_trading_strategy_risk(cur: Any) -> None:
        """补 priority / max_position_pct / stop_loss_pct 风控列（幂等迁移）。"""
        for sql in (
            "ALTER TABLE sim_trading_strategy ADD COLUMN priority INT NOT NULL DEFAULT 5 "
            "COMMENT '执行优先级，数字越大越先处理' AFTER enabled",
            "ALTER TABLE sim_trading_strategy ADD COLUMN max_position_pct DECIMAL(6,4) "
            "NOT NULL DEFAULT 0.1500 COMMENT '单股仓位占总风险资本上限' AFTER priority",
            "ALTER TABLE sim_trading_strategy ADD COLUMN stop_loss_pct DECIMAL(6,4) "
            "NOT NULL DEFAULT 0.0800 COMMENT '相对成本价止损比例' AFTER max_position_pct",
        ):
            try:
                cur.execute(sql)
            except pymysql.err.OperationalError as e:
                if e.args[0] != 1060:
                    raise

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """查询，返回字典列表（按列名访问）"""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params or ())
                cols: list[str] = [d[0] for d in cur.description] if cur.description else []
                return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()

    def execute_update(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """写入，返回本次语句影响的行数"""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                n = cur.execute(sql, params or ())
            conn.commit()
            return n
        finally:
            conn.close()

    def execute_insert(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """执行 INSERT 并返回**本连接**的 lastrowid

        用 `SELECT id ... ORDER BY id DESC LIMIT 1` 取新建 ID 在并发下会拿到
        别人的行（下单提案场景 = 确认时下错标的/方向）。lastrowid 由连接自身
        维护，天然无竞态。
        """
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params or ())
                new_id = int(cur.lastrowid or 0)
            conn.commit()
            return new_id
        finally:
            conn.close()

    def execute_many(self, sql: str, params_list: list[tuple[Any, ...]]) -> int:
        """批量写入（executemany），返回受影响行数"""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                n = cur.executemany(sql, params_list or [])
            conn.commit()
            return int(n or 0)
        finally:
            conn.close()

    def execute_tx(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        """同一事务内顺序执行多条写语句：全成则 commit，任一失败 rollback

        用于多步写入必须原子生效的场景（如 update_combo 的删/插/改组合行），
        避免逐条 autocommit 在中途失败后留下半更新状态。
        """
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                for sql, params in statements:
                    cur.execute(sql, params or ())
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_conn(self) -> Any:
        """获取一次性的 MySQL 连接（调用方需自行 close）"""
        return self._connect()

    def close(self) -> None:
        """连接即用即关，无需显式关闭（保留接口兼容）"""
        pass


_dbs: dict[str, LocalDB] = {}
_lock = threading.Lock()


def get_db(mode: str = "live") -> LocalDB:
    """获取数据库单例（首次访问时幂等建表）"""
    if mode not in _dbs:
        with _lock:
            if mode not in _dbs:
                db = LocalDB(mode)
                db.ensure_schema()
                _dbs[mode] = db
    return _dbs[mode]
