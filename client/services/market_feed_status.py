"""公开信息的逐源游标、实际覆盖及失败状态。"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from typing import Any

from client.services.local_db import get_db
from client.services.market_read_budget import public_source_excluded

_CREATE = """CREATE TABLE IF NOT EXISTS trade_market_feed_status (
    source VARCHAR(24) NOT NULL,
    scope VARCHAR(32) NOT NULL,
    cursor_id VARCHAR(160) NULL,
    covered_from DATETIME NULL,
    covered_to DATETIME NULL,
    checked_at DATETIME NOT NULL,
    status VARCHAR(24) NOT NULL,
    reason VARCHAR(100) NULL,
    PRIMARY KEY (source, scope)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

_UPSERT = """INSERT INTO trade_market_feed_status
(source,scope,cursor_id,covered_from,covered_to,checked_at,status,reason)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
cursor_id=COALESCE(VALUES(cursor_id),cursor_id),
covered_from=COALESCE(VALUES(covered_from),covered_from),
covered_to=COALESCE(VALUES(covered_to),covered_to),
checked_at=VALUES(checked_at),status=VALUES(status),reason=VALUES(reason)"""


@lru_cache(maxsize=1)
def ensure_feed_status() -> None:
    """创建逐源覆盖表，兼容已有数据库。"""
    get_db("live").execute_update(_CREATE)


def feed_statement(source: str, scope: str, now: datetime, status: str, *,
                   cursor: str | None = None, covered_from: datetime | None = None,
                   covered_to: datetime | None = None, reason: str | None = None) -> tuple[str, tuple[Any, ...]]:
    """构建可与实际条目同事务提交的游标语句。"""
    return _UPSERT, (source, scope, cursor, covered_from, covered_to, now.replace(tzinfo=None), status, reason)


def read_feed_status(scope: str) -> list[dict]:
    """查询实际覆盖、失败原因及最近检查时间。"""
    ensure_feed_status()
    rows = get_db("live").execute("SELECT * FROM trade_market_feed_status WHERE scope=%s ORDER BY source", (scope,))
    capabilities = ("disclosures", "disclosure_pdf") if scope.startswith("disclosure:") else (scope,)
    result = []
    for row in rows:
        status = {key: value.isoformat(sep=" ") if isinstance(value, datetime) else value
                  for key, value in row.items()}
        if any(public_source_excluded(row["source"], capability) for capability in capabilities):
            status.update(status="source_unavailable", reason="source_excluded", covered_from=None, covered_to=None)
        result.append(status)
    return result
