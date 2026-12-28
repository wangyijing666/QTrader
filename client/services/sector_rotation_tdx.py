"""补齐已经入库的通达信前复权日线所缺的同批价格凭据。"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic, time_ns
from typing import Any

from pymysql.err import OperationalError  # type: ignore[import-untyped]

from client.services.db_pool import fetch_records, get_connection
from client.services.report_analysis import PriceProof, security_kind
from client.services.report_dates import BEIJING, POSTCLOSE_START
from client.services.report_evidence import load_proofs, save_proofs
from client.services.sector_rotation_analysis import WINDOWS
from client.services.tdx_file_parser import AdjustedDailySeries, DailyBar, apply_qfq, parse_day_file
from client.services.tdx_import_service import TdxImportService, _XdxrSession, load_tdx_config
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

logger = logging.getLogger(__name__)
_BATCH_SIZE = 200
_REAL_PRICE = "data_source='tdx' AND close_price>0 AND volume>0"


def _marks(length: int) -> str:
    return ",".join(["%s"] * length)


def _stored_prices(days: tuple[date, ...], *, known_by: datetime) -> dict[str, dict[date, Decimal]]:
    """一次取齐目标窗口内可用的通达信行业行情。"""
    _, rows = fetch_records(
        "SELECT k.stock_code,k.trade_date,k.close_price FROM trade_stock_daily k "
        "JOIN trade_stock s ON s.stock_code=k.stock_code "
        f"WHERE {_REAL_PRICE} AND k.trade_date IN ({_marks(len(days))}) "
        "AND COALESCE(k.available_at,k.created_at)<=%s AND s.industry IS NOT NULL AND TRIM(s.industry)<>''",
        (*days, known_by.astimezone(BEIJING).replace(tzinfo=None)),
    )
    prices: dict[str, dict[date, Decimal]] = defaultdict(dict)
    for code, day, close in rows:
        if security_kind(code) == "a_share":
            prices[code][day] = close
    return dict(prices)


def _stable_bars(path: Path, market: str, stable_seconds: int) -> list[DailyBar]:
    """文件须已稳定落盘，读取前后检查长度和修改时间。"""
    initial = path.stat()
    if time_ns() - initial.st_mtime_ns < stable_seconds * 1_000_000_000:
        return []
    bars = parse_day_file(path, market)
    final = path.stat()
    return bars if (initial.st_size, initial.st_mtime_ns) == (final.st_size, final.st_mtime_ns) else []


def _confirmed_proofs(raw: dict[date, DailyBar], records: list[dict[str, Any]],
                      prices: dict[date, Decimal], windows: list[tuple[date, ...]],
                      *, current_anchor: date) -> dict[date, tuple[dict[date, DailyBar], int]]:
    """仅接受原有两种前复权截止口径，完整逐点吻合才生成对应窗口的证据。"""
    grouped: dict[date, tuple[dict[date, DailyBar], int]] = {}
    by_anchor: dict[date, dict[date, DailyBar]] = {}
    for window in windows:
        for anchor in dict.fromkeys((current_anchor, window[-1])):
            if anchor not in by_anchor:
                adjusted = apply_qfq(list(raw.values()), records, as_of=anchor)
                by_anchor[anchor] = {b.trade_date: b for b in adjusted if TdxImportService._traded(b)}
            bars = by_anchor[anchor]
            if all(day in bars and Decimal(str(round(bars[day].close_price, 2))) == prices[day] for day in window):
                existing, count = grouped.get(anchor, ({}, 0))
                existing.update((day, bars[day]) for day in window)
                grouped[anchor] = existing, count + 1
                break
    return grouped


def _save_current_proofs(batch: dict[str, AdjustedDailySeries]) -> set[str]:
    """在写凭据期间锁定核对过的库内日线，避免同期导入更改其口径。"""
    codes = tuple(sorted(batch))
    days = tuple(sorted({day for series in batch.values() for day in series.bars}))
    locked = get_connection()
    try:
        locked.begin()
        with locked.cursor() as cur:
            cur.execute(
                "SELECT stock_code,trade_date,close_price FROM trade_stock_daily "
                f"WHERE stock_code IN ({_marks(len(codes))}) AND trade_date IN ({_marks(len(days))}) "
                f"AND {_REAL_PRICE} FOR SHARE NOWAIT", (*codes, *days),
            )
            current = {(code, day): price for code, day, price in cur.fetchall()}
        checked = {code: series for code, series in batch.items()
                   if all(current.get((code, day)) == price for day, price in series.closes.items())}
        if checked:
            save_proofs(checked, datetime.now(BEIJING))
        return set(checked)
    finally:
        try:
            locked.rollback()
        finally:
            locked.close()


def repair_rotation_price_proofs(plan: dict[date, tuple[int, ...]], calendar: VerifiedTradingDays, *,
                                 now: datetime, cancel: Callable[[], bool], log: Callable[[str], None],
                                 progress: Callable[[int, int, int], None] | None = None) -> dict[str, Any]:
    """只补目标窗口可重新取证且库内价格逐点一致的证券，盘后归档读取真实新增凭据。"""
    if now.tzinfo is None or calendar.source != VERIFIED_SOURCE:
        raise ValueError("同批价格补证需要可信交易日历和带时区的时间")
    local = now.astimezone(BEIJING)
    closed_through = local.date() - timedelta(days=int(local.time() < POSTCLOSE_START))
    windows = []
    missing_calendar_windows = 0
    for end, lengths in sorted(plan.items()):
        valid_days = calendar.through(end)
        if end > closed_through or any(length not in WINDOWS for length in lengths):
            raise ValueError("同批价格补证只支持已收盘的轮动窗口")
        for length in sorted(set(lengths), reverse=True):
            if len(valid_days) > length:
                windows.append(valid_days[-(length + 1):])
            else:
                missing_calendar_windows += 1
    summary: dict[str, Any] = {"proof_codes": 0, "proof_rows": 0, "proof_windows": 0, "candidate_codes": 0,
                               "already_verified_windows": 0, "missing_bar_windows": 0, "processed_codes": 0,
                               "missing_calendar_windows": missing_calendar_windows, "status": "completed"}
    if cancel():
        return {**summary, "status": "cancelled"}
    if not windows:
        return {**summary, "status": "skipped", "reason": "没有可核对的已收盘轮动窗口"} if missing_calendar_windows else summary
    config = load_tdx_config()
    if not config.enabled or not config.online or not config.fetch_xdxr_online:
        return {**summary, "status": "skipped", "reason": "通达信前复权查询未启用"}

    started = monotonic()
    days = tuple(sorted({day for window in windows for day in window}))
    log(f"核对 {len(windows)} 个轮动窗口的库内日线和同批前复权凭据")
    prices = _stored_prices(days, known_by=local)
    proofs: dict[str, list[PriceProof]] = load_proofs(days[0], days[-1], known_by=local)
    windows_by_code = {}
    for code, closes in prices.items():
        targets = []
        for window in windows:
            if not any(day in closes for day in window):
                continue
            if not all(day in closes for day in window):
                summary["missing_bar_windows"] += 1
                continue
            if any(all(proof.closes.get(day) == closes[day] for day in window) for proof in proofs.get(code, ())):
                summary["already_verified_windows"] += 1
            else:
                targets.append(window)
        if targets:
            windows_by_code[code] = targets
    summary["candidate_codes"] = len(windows_by_code)
    log(f"需要重核同批凭据的证券 {len(windows_by_code)} 只")
    if progress:
        progress(0, len(windows_by_code), 0)
    if not windows_by_code:
        return summary
    files = {code: (market, path) for code, market, path in TdxImportService(config)._daily_files() if code in windows_by_code}
    stored_codes: set[str] = set()
    skipped: Counter[str] = Counter()
    codes = sorted(windows_by_code)
    connection_lost = False
    session = _XdxrSession()
    try:
        for offset in range(0, len(codes), _BATCH_SIZE):
            if cancel():
                break
            pending: dict[date, dict[str, tuple[dict[date, DailyBar], int]]] = defaultdict(dict)
            batch_codes = codes[offset:offset + _BATCH_SIZE]
            for code in batch_codes:
                if cancel():
                    break
                summary["processed_codes"] += 1
                if code not in files:
                    skipped["local_file_missing"] += 1
                    continue
                market, path = files[code]
                try:
                    bars = _stable_bars(path, market, config.stable_seconds)
                except (OSError, ValueError):
                    skipped["local_file_unreadable"] += 1
                    continue
                if not bars:
                    skipped["local_file_unstable_or_empty"] += 1
                    continue
                needed = {day for window in windows_by_code[code] for day in window}
                raw = {bar.trade_date: bar for bar in bars if bar.trade_date in needed and TdxImportService._traded(bar)}
                available = [window for window in windows_by_code[code] if all(day in raw for day in window)]
                if not available:
                    skipped["local_bars_missing"] += 1
                    continue
                try:
                    records = session.read(path.stem[2:], market)
                    confirmed = _confirmed_proofs(raw, records, prices[code], available,
                                                  current_anchor=min(bars[-1].trade_date, closed_through))
                except ConnectionError:
                    logger.warning("通达信轮动补证除权主站不可用，未继续向其他证券请求")
                    skipped["xdxr_unavailable"] += 1
                    connection_lost = True
                    break
                except (TypeError, ValueError):
                    logger.warning("通达信轮动补证未取得可核对的除权数据 %s", code)
                    skipped["xdxr_unavailable"] += 1
                    continue
                for anchor, proof in confirmed.items():
                    pending[anchor][code] = proof
                if sum(count for _, count in confirmed.values()) < len(windows_by_code[code]):
                    skipped["closes_mismatch_or_local_gap"] += 1
            for anchor, batch in pending.items():
                if cancel():
                    break
                try:
                    saved = _save_current_proofs({code: AdjustedDailySeries(anchor, row[0]) for code, row in batch.items()})
                except OperationalError as exc:
                    if not exc.args or exc.args[0] != 3572:
                        raise
                    skipped["prices_busy"] += len(batch)
                    continue
                stored_codes.update(saved)
                summary["proof_rows"] += len(saved)
                summary["proof_windows"] += sum(batch[code][1] for code in saved)
                skipped["closes_changed_before_write"] += len(batch) - len(saved)
            log(f"同批凭据已核对 {summary['processed_codes']}/{len(codes)} 只，已补 {len(stored_codes)} 只")
            if progress:
                progress(summary["processed_codes"], len(codes), len(stored_codes))
            if connection_lost:
                break
    finally:
        session.close()
    summary.update(proof_codes=len(stored_codes), skipped_reasons={reason: n for reason, n in skipped.items() if n},
                   elapsed_ms=round((monotonic() - started) * 1000),
                   status="cancelled" if cancel() else "partial" if any(skipped.values()) else "completed")
    return summary
