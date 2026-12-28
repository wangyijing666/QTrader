"""Spec 112：保存通达信同批前复权日线的价格证据。"""
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from pymysql.err import IntegrityError

from client.infra import execution_evidence as observe
from client.services.db_pool import execute_query, get_connection
from client.services.report_analysis import PriceProof
from client.services.report_dates import BEIJING
from client.services.tdx_file_parser import AdjustedDailySeries

CREATE_EVIDENCE = """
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def decimal_value(value: Any) -> Decimal | None:
    """保留有效的十进制数，拒绝不可解析和无穷值。"""
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _save_observations(conn: Any, cur: Any, values: list[tuple]) -> int:
    """正常导入一次批写；同一观测重试时，锁内合并其日期并校验重叠字段。"""
    insert = ("INSERT INTO report_price_evidence "
              "(stock_code,read_at,start_date,end_date,closes_json,data_source,bars_json,adjustment_date) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)")
    try:
        return cur.executemany(insert, values)
    except IntegrityError as error:
        if error.args[0] != 1062:
            raise
        conn.rollback()
    affected = 0
    for row in values:
        key = row[:2]
        cur.execute("SELECT bars_json,adjustment_date,data_source FROM report_price_evidence "
                    "WHERE stock_code=%s AND read_at=%s FOR UPDATE", key)
        current = cur.fetchone()
        if current is None:
            affected += cur.execute(insert, row)
            continue
        stored, anchor, source = current
        if not stored or source != "tdx" or anchor != row[7]:
            raise ValueError("该观测时间已用于另一份价格证据，请使用本次实际采集时间")
        existing, incoming = json.loads(stored), json.loads(row[6])
        for day in existing.keys() & incoming.keys():
            old, new = existing[day], incoming[day]
            if any(a is not None and b is not None and a != b for a, b in zip(old, new, strict=True)):
                raise ValueError(f"{key[0]} 在同一观测时点的 {day} 日线字段冲突")
            incoming[day] = [b if b is not None else a for a, b in zip(old, new, strict=True)]
        merged = existing | incoming
        if merged != existing:
            closes = {day: str(fields[3]) for day, fields in merged.items()}
            affected += cur.execute("UPDATE report_price_evidence SET start_date=%s,end_date=%s,closes_json=%s,bars_json=%s "
                                    "WHERE stock_code=%s AND read_at=%s",
                                    (min(merged), max(merged), json.dumps(closes), json.dumps(merged, allow_nan=False), *key))
    return affected


def save_proofs(batch: dict[str, AdjustedDailySeries], read_at: datetime) -> int:
    """从同一次复权写入日线及其收盘投影，两者共享入库时间与真实基准。"""
    stamp = read_at.astimezone(BEIJING).replace(tzinfo=None)
    values = []
    for code, series in sorted(batch.items()):
        if not series.bars:
            continue
        if any(day != bar.trade_date or day > series.anchor for day, bar in series.bars.items()):
            raise ValueError("日线交易日与源记录或复权基准日不符")
        bars = {str(day): [*bar.stored_prices(), bar.volume_shares, round(bar.amount, 2)] for day, bar in series.bars.items()}
        closes = {day: str(fields[3]) for day, fields in bars.items()}
        values.append((code, stamp, min(series.bars), max(series.bars), json.dumps(closes), "tdx",
                       json.dumps(bars, allow_nan=False), series.anchor))
    if not values:
        return 0
    with observe.span("business_write", "tdx.mysql.proof_batch", inputs={
        "table": "report_price_evidence", "submitted_rows": len(values), "read_at": read_at,
    }) as write:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                affected = _save_observations(conn, cur, values)
            try:
                conn.commit()
            except Exception as error:
                if write is not None:
                    write.note_effect(status="unknown", operation="tdx.mysql.proof_batch", row_count=len(values))
                    write.finish(status="failed", error_code=type(error).__name__,
                                 data={"effect_status": "unknown", "submitted_rows": len(values)})
                raise
            if write is not None and affected:
                write.note_effect(status="committed", operation="tdx.mysql.proof_batch", row_count=len(values))
        finally:
            conn.close()
        if write is not None:
            write.finish(data={"effect_status": "committed" if affected else "unchanged",
                               "submitted_rows": len(values), "sql_affected_rows": affected})
    return len(values)


def load_proofs(first: date, last: date, *, known_by: datetime | None = None,
                codes: Iterable[str] = (), include_bars: bool = False) -> dict[str, list[PriceProof]]:
    """日线融合读取窗口内可见的逐次观测；报表读取可独立核对整个窗口的收盘凭据。"""
    columns = "stock_code,read_at,closes_json" + (",bars_json,adjustment_date" if include_bars else "")
    filters = "end_date > %s AND start_date < %s"
    params: tuple = (first, last)
    if known_by is not None:
        filters += " AND read_at <= %s"
        params += (known_by.astimezone(BEIJING).replace(tzinfo=None),)
    selected = tuple(codes)
    if selected:
        filters += " AND stock_code IN (" + ",".join(["%s"] * len(selected)) + ")"
        params += selected
    if include_bars:
        # 起止日相同的两次观测也可能各自只覆盖部分交易日或字段。
        query = (f"SELECT {columns} FROM report_price_evidence WHERE data_source='tdx' "
                 f"AND {filters} ORDER BY read_at DESC")
    else:
        # 日期索引含主键，先只取键并按主键顺序回表，避免扫过全表的日线大字段。
        # DISTINCT 保持键集独立，STRAIGHT_JOIN 固定回表顺序；来源筛选在版本排序前完成。
        query = (f"SELECT {columns} FROM (SELECT {columns}, ROW_NUMBER() OVER "
                 f"(PARTITION BY stock_code,start_date,end_date ORDER BY read_at DESC) AS batch_rank "
                 f"FROM (SELECT DISTINCT stock_code,read_at FROM report_price_evidence WHERE {filters} "
                 "AND start_date < end_date ORDER BY stock_code,read_at) AS window_keys "
                 "STRAIGHT_JOIN report_price_evidence USING (stock_code,read_at) "
                 "WHERE data_source='tdx') AS batches WHERE batch_rank=1 ORDER BY read_at DESC")
    result: dict[str, list[PriceProof]] = defaultdict(list)
    for row in execute_query(query, params):
        values = json.loads(row["closes_json"])
        stamp = row["read_at"].replace(tzinfo=BEIJING)
        bars = {date.fromisoformat(d): v for d, v in json.loads(row["bars_json"]).items()} if row.get("bars_json") else {}
        result[row["stock_code"]].append(PriceProof(stamp, {date.fromisoformat(d): Decimal(v) for d, v in values.items()},
                                                   bars, row.get("adjustment_date")))
    return dict(result)
