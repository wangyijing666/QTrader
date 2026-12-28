"""Spec 112：读取完整账户结果并冻结首次可核验的同日盘后持仓。"""
import json
from datetime import date, datetime
from typing import Any

from pymysql.err import IntegrityError, ProgrammingError  # type: ignore[import-untyped]

from client.services.data_source import normalize_stock_code
from client.services.db_pool import execute_query, execute_write
from client.services.report_analysis import Position, PositionSnapshot
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.report_evidence import decimal_value

CREATE_POSITION_SNAPSHOT = """
CREATE TABLE IF NOT EXISTS review_position_daily (
    trade_date DATE NOT NULL PRIMARY KEY,
    account_source VARCHAR(32) NOT NULL,
    account_id VARCHAR(128) NOT NULL,
    read_at DATETIME(6) NOT NULL COMMENT '北京时间，本机读取成功时刻',
    positions_json JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def snapshot_from_response(account: str, record: dict[str, Any], read_at: datetime) -> PositionSnapshot:
    """只接受显式成功且清单完整的响应，未知类型保留给权重判定。"""
    rows = record.get("positions")
    if (not account or record.get("error") or record.get("complete") is not True
            or not isinstance(rows, list) or record.get("count") != len(rows)):
        raise ValueError("QMT 持仓清单不可核验")
    positions = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("code"), str)
                or not row["code"].strip() or type(row.get("volume")) is not int or row["volume"] < 0):
            raise ValueError("QMT 持仓记录格式无效")
        code = normalize_stock_code(row["code"]) or row["code"].strip().upper()
        positions.append(Position(code, row["volume"], decimal_value(row.get("market_value"))))
    return PositionSnapshot(read_at, "QMT", tuple(positions), account)


def save_position_snapshot(day: date, snapshot: PositionSnapshot) -> bool:
    """并发重试只保留首次成功，同日空仓也是有效的截面。"""
    stamp = snapshot.read_at.astimezone(BEIJING)
    if stamp.date() != day or stamp.time() < POSTCLOSE_START or not snapshot.account:
        raise ValueError("只有目标日收盘后成功读取的同日账户结果可以归档")
    execute_write(CREATE_POSITION_SNAPSHOT)
    rows = [{"code": p.code, "volume": p.quantity,
             "market_value": str(p.market_value) if p.market_value is not None else None}
            for p in snapshot.positions]
    try:
        execute_write(
            "INSERT INTO review_position_daily (trade_date,account_source,account_id,read_at,positions_json) "
            "VALUES (%s,%s,%s,%s,%s)",
            (day, snapshot.source, snapshot.account, stamp.replace(tzinfo=None),
             json.dumps(rows, ensure_ascii=False)))
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            return False
        raise
    return True


def load_position_snapshot(day: date) -> PositionSnapshot | None:
    """仅按所选日期回读截面；读取失败交由调用方标识。"""
    try:
        rows = execute_query(
            "SELECT account_source,account_id,read_at,positions_json FROM review_position_daily WHERE trade_date=%s",
            (day,))
    except ProgrammingError as exc:
        if exc.args[0] == 1146:
            return None
        raise
    if not rows:
        return None
    saved = rows[0]
    positions = json.loads(saved["positions_json"])
    return PositionSnapshot(saved["read_at"].replace(tzinfo=BEIJING), saved["account_source"],
                            tuple(Position(row["code"], row["volume"], decimal_value(row["market_value"]))
                                  for row in positions), saved["account_id"])


def capture_position_snapshot(day: date) -> PositionSnapshot:
    """在收盘后的定时任务中保存当日首次核验成功的实时账户快照。"""
    from client.services.data_source import DataSourceManager

    saved = load_position_snapshot(day)
    if saved is not None:
        return saved
    read_snapshot = getattr(DataSourceManager().get_active(), "read_position_snapshot")
    result: PositionSnapshot = read_snapshot()
    if save_position_snapshot(day, result):
        return result
    saved = load_position_snapshot(day)
    if saved is None:
        raise RuntimeError("同日持仓归档写入后读取失败")
    return saved
