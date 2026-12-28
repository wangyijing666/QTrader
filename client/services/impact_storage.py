"""影响因子的 MySQL 归档及统一的证据序列化。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
import json
from typing import Any
from zlib import compress, decompress

from client.services.db_pool import get_conn, transaction
from client.services.report_dates import BEIJING

NEWS_SCANS = """
CREATE TABLE IF NOT EXISTS impact_news_scan (
    slot_at DATETIME NOT NULL PRIMARY KEY,
    observed_at DATETIME(6) NOT NULL,
    status VARCHAR(16) NOT NULL,
    head_id VARCHAR(32) NULL,
    covered_from DATETIME(6) NULL,
    prior_seen BOOLEAN NOT NULL,
    identity_gaps JSON NOT NULL,
    reason VARCHAR(100) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
NEWS_ITEMS = """
CREATE TABLE IF NOT EXISTS impact_news_item (
    news_id VARCHAR(32) PRIMARY KEY,
    published_at DATETIME(6) NOT NULL,
    first_seen_at DATETIME(6) NOT NULL,
    title TEXT NOT NULL,
    body MEDIUMTEXT NOT NULL,
    url VARCHAR(160) NOT NULL,
    KEY impact_news_published (published_at, news_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
NEWS_LABELS = """
CREATE TABLE IF NOT EXISTS impact_news_labels (
    news_id VARCHAR(32) NOT NULL,
    visible_at DATETIME(6) NOT NULL,
    labels_json JSON NOT NULL,
    PRIMARY KEY (news_id,visible_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
SCHEDULE = """
CREATE TABLE IF NOT EXISTS impact_schedule_day (
    source VARCHAR(40) NOT NULL,
    event_date DATE NOT NULL,
    visible_at DATETIME(6) NOT NULL,
    events_json JSON NOT NULL,
    PRIMARY KEY (source,event_date,visible_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
FACTOR_RUN = """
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
FACTOR_INPUT = """
CREATE TABLE IF NOT EXISTS impact_factor_input (
    run_id CHAR(32) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id,stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
FACTOR_DAY = """
CREATE TABLE IF NOT EXISTS impact_factor_day (
    run_id CHAR(32) NOT NULL,
    signal_date DATE NOT NULL,
    summary_json LONGTEXT NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id,signal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

FACTOR_REGIME = """
CREATE TABLE IF NOT EXISTS impact_factor_regime_study (
    study_id CHAR(64) PRIMARY KEY,
    archived_at DATETIME(6) NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    KEY impact_regime_latest (archived_at,study_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


@lru_cache(maxsize=1)
def ensure_impact_storage() -> None:
    """创建影响因子归档表，与主库 DDL 保持一致。"""
    with transaction(get_conn()) as cur:
        for statement in (NEWS_SCANS, NEWS_ITEMS, NEWS_LABELS, SCHEDULE, FACTOR_RUN, FACTOR_INPUT, FACTOR_DAY, FACTOR_REGIME):
            cur.execute(statement)


def naive(stamp: datetime) -> datetime:
    """将带时区证据转成数据库约定的北京时间。"""
    return stamp.astimezone(BEIJING).replace(tzinfo=None)


def local(stamp: datetime) -> datetime:
    """给数据库时间附上北京时间时区。"""
    return stamp.replace(tzinfo=BEIJING)


def _encode(value: Any) -> str | float:
    """将归档中的时间和定点金额转成 JSON 值。"""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"归档字段类型无效：{type(value).__name__}")


def json_text(value: Any) -> str:
    """稳定编码证据，摘要与事务写入共用。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":"), default=_encode)


def digest(value: Any) -> str:
    """计算证据内容标识。"""
    return sha256(json_text(value).encode("utf-8")).hexdigest()


def pack(value: Any) -> bytes:
    """压缩归档明细，保证单行按证券或交易日读取。"""
    return compress(json_text(value).encode("utf-8"), level=3)


def unpack(value: bytes) -> Any:
    """读取原版本的冻结明细。"""
    return json.loads(decompress(value))
