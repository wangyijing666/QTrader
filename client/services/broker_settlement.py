"""券商交割单的实收费用、成交对账和持仓成本。"""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO
from itertools import groupby
from pathlib import Path
from typing import Any, Iterable

from pymysql.err import ProgrammingError

from client.services.db_pool import execute_query, execute_write, get_connection

MAX_STATEMENT_BYTES = 5 * 1024 * 1024
QMT_CASH_EVIDENCE = "QMT券商资金流水"
_CENT = Decimal("0.01")
_ZERO = Decimal(0)
_MONEY_FIELDS = ("gross", "fees", "commission", "stamp_tax", "transfer_fee")

CREATE_SETTLEMENT = """
CREATE TABLE IF NOT EXISTS broker_settlement_day (
    account_id VARCHAR(64) NOT NULL,
    trade_date DATE NOT NULL,
    stock_code VARCHAR(12) NOT NULL,
    trades_json JSON NOT NULL,
    PRIMARY KEY (account_id, trade_date, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_SIDES = {"买入": "买入", "证券买入": "买入", "限价买入": "买入", "卖出": "卖出",
          "证券卖出": "卖出", "限价卖出": "卖出", "清仓": "卖出"}
_NON_TRADES = {"合计", "分红", "股息红利", "股息红利税补缴", "利息归本", "银行转证券", "证券转银行"}


@dataclass(frozen=True)
class SettlementTrade:
    """一笔券商交割成交，金额与费用均为已发生的人民币金额。"""

    day: str
    code: str
    name: str
    side: str
    volume: int
    gross: Decimal
    fees: Decimal
    commission: Decimal | None
    stamp_tax: Decimal | None
    transfer_fee: Decimal | None
    clock: str | None
    evidence: str = "交割单"

    def as_deal(self) -> dict[str, Any]:
        """结算成交用于展示及估值核算，保留原始成交金额。"""
        return {"stock_code": self.code, "stock_name": self.name, "side": self.side,
                "volume": self.volume, "price": float(self.gross / self.volume), "time": self.clock,
                "gross_amount": str(self.gross)}


def _money(value: Any) -> Decimal | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
        if amount.is_finite() and abs(amount) < Decimal("1e15"):
            rounded = amount.quantize(_CENT)
            if amount == rounded:
                return rounded
    except InvalidOperation:
        pass
    raise ValueError("金额须为精确到分的数值")


def _trade_day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip().replace("/", "-")
    return datetime.strptime(raw, "%Y%m%d").date() if len(raw) == 8 else date.fromisoformat(raw)


def _trade_time(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, time):
        return value.isoformat(timespec="seconds")
    text = str(value).strip()
    if text.isdigit():
        return datetime.strptime(text.zfill(6), "%H%M%S").time().isoformat()
    return time.fromisoformat(text).isoformat(timespec="seconds")


def _rows(filename: str, payload: bytes) -> Iterable[tuple[Any, ...]]:
    suffix = Path(filename).suffix.lower()
    if suffix not in (".csv", ".tsv", ".txt"):
        raise ValueError("QMT 导出文件须为 CSV、TSV 或 TXT 格式")
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        content = payload.decode("utf-16")
    else:
        try:
            content = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = payload.decode("gb18030")
    delimiter = "\t" if any("\t" in line for line in content.splitlines()[:12]) else ","
    for row in csv.reader(StringIO(content), delimiter=delimiter, strict=True):
        yield tuple(row)


def _decode_trades(payload: str) -> list[SettlementTrade]:
    data = json.loads(payload)
    for row in data:
        for key in _MONEY_FIELDS:
            if row[key] is not None:
                row[key] = Decimal(row[key])
    return [SettlementTrade(**row) for row in data]


def _fills(trades: list[SettlementTrade]) -> Counter[tuple[str, int, Decimal]]:
    return Counter((trade.side, trade.volume, trade.gross) for trade in trades)


def save_trades(account: str, trades: list[SettlementTrade]) -> int:
    """按账户、日期与证券保存交割明细；相同记录可重复保存，已保存成交不会被不完整记录覆盖。"""
    groups: dict[tuple[str, str], list[SettlementTrade]] = defaultdict(list)
    for trade in trades:
        groups[trade.day, trade.code].append(trade)
    execute_write(CREATE_SETTLEMENT)
    conn = get_connection()
    changed = 0
    try:
        with conn.cursor() as cur:
            for (day, code), group in sorted(groups.items()):
                payload = json.dumps([asdict(trade) for trade in group], default=str, ensure_ascii=False)
                keys = (account, day, code)
                cur.execute("SELECT 1 FROM broker_settlement_day WHERE account_id=%s "
                            "AND trade_date=%s AND stock_code=%s", keys)
                existed = cur.fetchone() is not None
                cur.execute("INSERT INTO broker_settlement_day VALUES (%s,%s,%s,%s) "
                            "ON DUPLICATE KEY UPDATE account_id=account_id", (*keys, payload))
                cur.execute("SELECT trades_json FROM broker_settlement_day WHERE account_id=%s "
                            "AND trade_date=%s AND stock_code=%s FOR UPDATE", keys)
                saved = _decode_trades(cur.fetchone()[0])
                if not existed:
                    changed += 1
                automatic = all(trade.evidence == QMT_CASH_EVIDENCE for trade in group)
                saved_automatic = all(trade.evidence == QMT_CASH_EVIDENCE for trade in saved)
                if automatic or saved_automatic:
                    for side in ("买入", "卖出"):
                        old = [trade for trade in saved if trade.side == side]
                        new = [trade for trade in group if trade.side == side]
                        if (sum(trade.volume for trade in old) != sum(trade.volume for trade in new)
                                or sum((trade.gross for trade in old), _ZERO) != sum((trade.gross for trade in new), _ZERO)
                                or sum((trade.fees for trade in old), _ZERO) != sum((trade.fees for trade in new), _ZERO)):
                            raise ValueError(f"{day} {code} 自动实收对账与已留存交割记录不一致")
                    if automatic and not saved_automatic:
                        continue
                elif _fills(saved) - _fills(group):
                    raise ValueError(f"{day} {code} 缺少已留存的成交，请核对该股当日完整实收记录")
                if saved == group:
                    continue
                cur.execute("UPDATE broker_settlement_day SET trades_json=%s WHERE account_id=%s "
                            "AND trade_date=%s AND stock_code=%s", (payload, *keys))
                changed += 1
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def load_trades(account: str, through: str) -> dict[str, list[SettlementTrade]]:
    """读取当前账户截至交易日的已交割成交。"""
    if not account:
        return {}
    try:
        rows = execute_query("SELECT stock_code,trades_json FROM broker_settlement_day "
                             "WHERE account_id=%s AND trade_date<=%s ORDER BY trade_date DESC", (account, through))
    except ProgrammingError as exc:
        if exc.args[0] == 1146:
            return {}
        raise
    result: dict[str, list[SettlementTrade]] = defaultdict(list)
    for row in rows:
        result[row["stock_code"]].extend(_decode_trades(row["trades_json"]))
    return dict(result)


def matches_fills(settled: list[SettlementTrade], live: list[dict[str, Any]]) -> bool:
    """按方向核对实际成交量及成交额，允许券商合并同日分笔结算。"""
    if any(deal["side"] not in ("买入", "卖出") for deal in live):
        return False
    for side in ("买入", "卖出"):
        official = [trade for trade in settled if trade.side == side]
        fills = [deal for deal in live if deal["side"] == side]
        gross = sum((Decimal(str(deal["price"])) * deal["volume"] for deal in fills), _ZERO)
        if (sum(trade.volume for trade in official) != sum(deal["volume"] for deal in fills)
                or sum((trade.gross for trade in official), _ZERO) != gross.quantize(_CENT, ROUND_HALF_UP)):
            return False
    return True


def fee_details(trades: list[SettlementTrade]) -> dict[str, float | None]:
    """汇总实收费用；仅给出了合计时保留费项缺失。"""
    result: dict[str, float | None] = {"total": float(sum((trade.fees for trade in trades), _ZERO))}
    for key in _MONEY_FIELDS[2:]:
        values = [getattr(trade, key) for trade in trades]
        result[key] = None if any(value is None for value in values) else float(sum(values, _ZERO))
    return result


def cumulative_net(trades: list[SettlementTrade], volume: int, market_value: Decimal
                   ) -> tuple[float | None, float | None]:
    """从当前数量倒推至本轮建仓，收益率以本轮实际买入支出为基数。"""
    paid = received = _ZERO
    ordered = sorted(trades, key=lambda trade: (trade.day, trade.clock or ""), reverse=True)
    for _, group in groupby(ordered, key=lambda trade: trade.day):
        today = list(group)
        if len({trade.side for trade in today}) > 1 and (
            any(trade.clock is None for trade in today)
            or any(len({trade.side for trade in same_time}) > 1
                   for _, same_time in groupby(today, key=lambda trade: trade.clock))
        ):
            return None, None
        for trade in today:
            if trade.side == "卖出":
                volume += trade.volume
                received += trade.gross - trade.fees
            else:
                volume -= trade.volume
                paid += trade.gross + trade.fees
                if volume < 0:
                    return None, None
                if volume == 0:
                    profit = market_value + received - paid
                    return float(round(profit, 2)), float(round(profit * 100 / paid, 3))
    return None, None
