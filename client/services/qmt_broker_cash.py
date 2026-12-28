"""读取 QMT 原生导出文件，对账券商实收证券买卖款。"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Iterator

from client.services.broker_settlement import (
    MAX_STATEMENT_BYTES, QMT_CASH_EVIDENCE, SettlementTrade,
    _CENT, _NON_TRADES, _SIDES, _money, _rows, _trade_day, _trade_time, save_trades,
)
from client.services.data_source import _load_config, normalize_stock_code
from client.services.report_dates import BEIJING

logger = logging.getLogger(__name__)
EXPORT_DIRECTORY = Path(__file__).resolve().parents[1] / "logs" / "qmt-broker-exports"
_DEAL_COLUMNS = {
    "资金账号", "证券市场", "证券代码", "证券名称", "成交编号", "操作",
    "成交日期", "成交时间", "成交价格", "成交数量", "成交金额",
}
_CASH_COLUMNS = {"资金账号", "发生日期", "发生时间", "流水序号", "业务名称", "发生金额", "剩余金额", "币种"}
_STOCK_MARKETS = {"SH", "SZ", "BJ"}


@dataclass(frozen=True)
class _Fill:
    """普通股票账户中一笔按成交编号识别的实际成交。"""

    code: str
    name: str
    side: str
    clock: str
    volume: int
    gross: Decimal


def _export_rows(path: Path, required: set[str]) -> Iterator[dict[str, str]]:
    """读取已写完的原生 CSV 或文本表格，校验记录完整。"""
    before = path.stat()
    with path.open("rb") as file:
        payload = file.read(MAX_STATEMENT_BYTES + 1)
    after = path.stat()
    if (before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size
            or len(payload) != after.st_size or len(payload) > MAX_STATEMENT_BYTES):
        raise ValueError("QMT 导出文件写入中或超过 5 MB")
    rows = iter(_rows(path.name, payload))
    names = [str(cell).strip() for cell in next(rows, ())]
    if not required <= set(names):
        raise ValueError("QMT 导出缺少对账字段")
    for row in rows:
        if not any(str(value).strip() for value in row):
            continue
        if len(row) != len(names):
            raise ValueError("QMT 导出含不完整记录")
        yield {key: str(value).strip() for key, value in zip(names, row)}


def _read_fills(paths: list[Path], account: str, through: date) -> tuple[dict[date, list[_Fill]], set[date]]:
    """合并重叠的成交快照，同一成交编号必须一致。"""
    found: dict[tuple[date, str, str], _Fill] = {}
    blocked: set[date] = set()
    for path in paths:
        for row in _export_rows(path, _DEAL_COLUMNS):
            if row["资金账号"] != account:
                continue
            day = _trade_day(row["成交日期"])
            if day > through:
                continue
            market, symbol = row["证券市场"].upper(), row["证券代码"]
            side = _SIDES.get(row["操作"])
            if market not in _STOCK_MARKETS or len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit() or side is None:
                blocked.add(day)
                continue
            clock = _trade_time(row["成交时间"])
            trade_id = row["成交编号"]
            quantity = _money(row["成交数量"])
            gross = _money(row["成交金额"])
            price = Decimal(row["成交价格"])
            if (not clock or not trade_id or quantity is None or not 0 < quantity <= 10**9
                    or quantity != int(quantity) or gross is None or gross <= 0
                    or not price.is_finite() or price <= 0
                    or (price * quantity).quantize(_CENT, ROUND_HALF_UP) != gross):
                raise ValueError("QMT 成交编号、数量、价格或金额不完整")
            key = (day, market, trade_id)
            fill = _Fill(f"{symbol}.{market}", row["证券名称"], side, clock, int(quantity), gross)
            if key in found and found[key] != fill:
                blocked.add(day)
            found[key] = fill
    by_day: dict[date, list[_Fill]] = defaultdict(list)
    for (day, _, _), fill in found.items():
        by_day[day].append(fill)
    return by_day, blocked


def _read_cash(paths: list[Path], account: str, through: date) -> tuple[
    dict[tuple[date, str], list[tuple[str, Decimal]]], set[date],
]:
    """只接受已清算的证券买卖款，重叠导出按流水号去重。"""
    found: dict[tuple[date, str], tuple[str, str, Decimal]] = {}
    blocked: set[date] = set()
    for path in paths:
        previous_balance: Decimal | None = None
        rows = [row for row in _export_rows(path, _CASH_COLUMNS)
                if row["资金账号"] == account and row["币种"] in {"人民币", "CNY", "RMB"}]
        rows.sort(key=lambda row: (_trade_day(row["发生日期"]), _trade_time(row["发生时间"]) or "", row["流水序号"]))
        for row in rows:
            day = _trade_day(row["发生日期"])
            if day > through:
                break
            before = previous_balance
            previous_balance = _money(row["剩余金额"])
            label = row["业务名称"]
            if label in _NON_TRADES:
                continue
            side = {"证券买入": "买入", "证券卖出": "卖出"}.get(label)
            clock = _trade_time(row["发生时间"])
            serial = row["流水序号"]
            amount = _money(row["发生金额"])
            raw_code = row.get("证券代码") or row.get("股票代码", "")
            code = normalize_stock_code(raw_code) if raw_code else ""
            if (side is None or not clock or clock < "15:00:00" or not serial or amount is None
                    or raw_code and not code):
                blocked.add(day)
                continue
            if side == "买入" and amount > 0 and before is not None and previous_balance is not None:
                # 国金版部分买入行显示正数，以余额下降确认付款方向。
                if before - previous_balance == amount:
                    amount = -amount
            if (side == "买入" and amount >= 0) or (side == "卖出" and amount <= 0):
                blocked.add(day)
                continue
            entry = (side, code, amount)
            if (day, serial) in found and found[day, serial] != entry:
                blocked.add(day)
            found[day, serial] = entry
    grouped: dict[tuple[date, str], list[tuple[str, Decimal]]] = defaultdict(list)
    for (day, _), (side, code, amount) in found.items():
        grouped[day, side].append((code, amount))
    return grouped, blocked


def reconcile_exports(directory: Path, account: str, through: date) -> int:
    """对账已完成的交易日，按证券同时验证该日全部买卖及实收金额。"""
    if not account:
        raise ValueError("QMT 流水对账缺少资金账号")
    funds = sorted({*directory.glob("FundFlow.txt"), *directory.glob("*_stkFundFlow.csv"),
                    *directory.glob("*_stkFundFlow.txt")})
    deals = sorted((directory / "Stock").glob("Deal*.csv"))
    if not funds or not deals:
        return 0
    days, blocked_deals = _read_fills(deals, account, through)
    cash, blocked_cash = _read_cash(funds, account, through)
    trades: list[SettlementTrade] = []
    for day, fills in sorted(days.items()):
        if day in blocked_deals or day in blocked_cash:
            continue
        expected: dict[str, set[str]] = defaultdict(set)
        matched: dict[str, list[SettlementTrade]] = defaultdict(list)
        by_side: dict[str, dict[str, list[_Fill]]] = defaultdict(lambda: defaultdict(list))
        for fill in fills:
            by_side[fill.side][fill.code].append(fill)
            expected[fill.code].add(fill.side)
        for side, codes in by_side.items():
            posted = cash.get((day, side), [])
            posted_codes = {code for code, _ in posted}
            if posted_codes == {""} and len(codes) == 1:
                posted = [(next(iter(codes)), amount) for _, amount in posted]
            elif posted_codes != set(codes):
                continue
            for code, fills_for_code in codes.items():
                net = sum((amount for symbol, amount in posted if symbol == code), Decimal(0))
                gross = sum((fill.gross for fill in fills_for_code), Decimal(0))
                fees = net.copy_abs() - gross if side == "买入" else gross - net
                if fees < 0:
                    continue
                sample = fills_for_code[0]
                volume = sum(fill.volume for fill in fills_for_code)
                clock = sample.clock if len(fills_for_code) == 1 else None
                matched[code].append(SettlementTrade(day.isoformat(), code, sample.name, side, volume, gross,
                                                      fees, None, None, None, clock, QMT_CASH_EVIDENCE))
        for code, group in matched.items():
            if {trade.side for trade in group} == expected[code]:
                trades.extend(group)
    return save_trades(account, trades) if trades else 0


def sync_qmt_cash() -> None:
    """后台读取 QMT 盘后文件并刷新持仓摘要。"""
    config = _load_config()
    qmt = config.get("qmt_shared", {})
    account = str(qmt.get("account_id") or "")
    if (config.get("active", "qmt_shared") != "qmt_shared" or not qmt.get("enabled")
            or str(qmt.get("account_type", "STOCK")).upper() != "STOCK" or not account):
        return
    changed = reconcile_exports(EXPORT_DIRECTORY, account, datetime.now(BEIJING).date())
    if changed:
        from client.app.account_api import invalidate_cache

        invalidate_cache("summary")
        logger.info("QMT 券商流水实收对账更新 %d 条证券日记录", changed)
