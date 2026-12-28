"""后台独占的五分钟采样。共享异动扫描批次，两类板块独立验收并保存。"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
from threading import Lock
from typing import Any

from client.services.data_source import DataSourceManager
from client.services.db_pool import execute_query, execute_write
from client.services.market_concepts import ConceptSector, _MEMBERS_URL, _json_get
from client.services.market_read_budget import MarketReadError, read_public_capability
from client.services.qmt_shared_source import QmtSharedSource
from client.services.report_analysis import BENCHMARK, security_kind
from client.services.report_dates import BEIJING
from client.services.sector_rotation_intraday import CREATE_INTRADAY, SLOTS, concept_sample, industry_sample, save_slot, slot_benchmark
from client.services.sector_rotation_pool import pools_for_days
from client.services.trading_calendar import get_calendar

logger = logging.getLogger(__name__)
_COLLECTING = Lock()
_LAST_BATCH: tuple[QmtSharedSource, datetime, list[str], dict[str, dict]] | None = None
_BATCH_URL = "https://push2.eastmoney.com/webguest/api/qt/ulist.np/get"


@lru_cache(maxsize=2)
def _universe(source: QmtSharedSource, day: date) -> list[str]:
    """按交易日冻结沪深北 A 股分母。"""
    return [code for code in source.get_kline_stock_codes() if security_kind(code) == "a_share"]


def monitor_batch(source: QmtSharedSource, codes: list[str], now: datetime) -> dict[str, dict]:
    """在观察点前最后一轮原有扫描中同时带上北交所和基准，复用一次批量读取。"""
    global _LAST_BATCH
    if now.minute % 5 != 4 or now.second < 35 or (now + timedelta(minutes=1)).strftime("%H:%M") not in SLOTS:
        return source.get_market_ticks(codes)
    try:
        market = _universe(source, now.date())
    except (ConnectionError, TimeoutError, ValueError) as exc:
        logger.warning("轮动名录暂不可用：%s", exc)
        return source.get_market_ticks(codes)
    ticks = source.get_market_ticks(list(dict.fromkeys([*codes, *market, BENCHMARK])))
    if ticks and BENCHMARK in ticks:
        _LAST_BATCH = source, now, market, ticks
    return ticks


def _market_batch(slot: datetime, source: QmtSharedSource | None = None) -> tuple[list[str], dict[str, dict], str | None]:
    active = source if source is not None else DataSourceManager().get_active()
    if not isinstance(active, QmtSharedSource) or not active.quote_enabled:
        return [], {}, "QMT 全市场报价未启用"
    batch = _LAST_BATCH
    if (batch and batch[0] is active and timedelta(0) <= slot - batch[1] <= timedelta(seconds=45)):
        return batch[2], batch[3], None
    try:
        market = _universe(active, slot.date())
        ticks = active.get_market_ticks([*market, BENCHMARK], strict=True)
        return market, ticks, None
    except (ValueError, TimeoutError, ConnectionError, RuntimeError) as exc:
        return [], {}, f"QMT 同批行情不可用（{exc}）"


def _concept_quotes(pool: tuple[ConceptSector, ...]) -> tuple[dict[str, dict], list[str]]:
    """按代码批量读取概念指数，小批独立限流及校验身份。"""
    quotes: dict[str, dict] = {}
    errors = []
    for offset in range(0, len(pool), 50):
        codes = {board.code for board in pool[offset:offset + 50]}
        params = {"secids": ",".join(f"90.{code}" for code in sorted(codes)), "fltt": 2, "invt": 2,
                  "fields": "f2,f6,f12,f14,f18,f104,f105,f106,f124"}
        def fetch() -> dict[str, dict]:
            data = _json_get(_BATCH_URL, params).get("data")
            if not isinstance(data, dict) or not isinstance(data.get("diff"), list):
                raise MarketReadError("source_invalid_payload")
            found: dict[str, dict] = {}
            for row in data["diff"]:
                if not isinstance(row, dict) or row.get("f12") not in codes or row["f12"] in found:
                    raise MarketReadError("source_invalid_payload")
                found[row["f12"]] = row
            return found
        try:
            quotes.update(read_public_capability("eastmoney", "rotation_intraday_quotes", fetch))
        except MarketReadError as exc:
            errors.append(exc.reason)
    return quotes, sorted(set(errors))


def _member_count(code: str) -> tuple[str, int | None]:
    def fetch() -> int:
        data = _json_get(_MEMBERS_URL, {"pn": 1, "pz": 1, "np": 1, "fs": f"b:{code}", "fields": "f12"}).get("data")
        if not isinstance(data, dict) or type(value := data.get("total")) is not int or value <= 0:
            raise MarketReadError("source_invalid_payload")
        return value
    try:
        return code, read_public_capability("eastmoney", "rotation_intraday_members", fetch)
    except MarketReadError:
        return code, None


def collect_rotation_slot(*, now: datetime | None = None, source: QmtSharedSource | None = None,
                          include_concept: bool = True) -> None:
    """仅调度到点运行。休市、午休及错过的时点均不以当前行情补采。"""
    local = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    slot = local.replace(second=0, microsecond=0)
    key, day = slot.strftime("%H:%M"), slot.date()
    if key not in SLOTS or local - slot > timedelta(seconds=15) or day not in get_calendar().verified_days().days:
        return
    if not _COLLECTING.acquire(blocking=False):
        return
    try:
        execute_write(CREATE_INTRADAY)
        existing = {row["board_group"] for row in execute_query("SELECT board_group FROM sector_rotation_intraday "
                    "WHERE trade_date=%s AND slot=%s", (day, key))}
        pending = ({"industry", "concept"} if include_concept else {"industry"}) - existing
        if not pending:
            return
        execute_write("DELETE FROM sector_rotation_intraday WHERE trade_date<%s", (day - timedelta(days=29),))
        pool = pools_for_days((day,))[day] if "concept" in pending else ()
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="rotation-concept") as workers:
            concept_read = workers.submit(_concept_quotes, pool) if pool else None
            market, ticks, reason = _market_batch(slot, source)
            if ticks and not reason:
                from client.services.stock_quote_archive import save_market_ticks

                save_market_ticks({code: ticks[code] for code in market if code in ticks}, datetime.now(BEIJING))
            benchmark = slot_benchmark(slot, ticks)
            if "industry" in pending:
                rows = execute_query("SELECT stock_code,industry FROM trade_stock WHERE industry IS NOT NULL AND industry<>''")
                sample = industry_sample(slot, market, ticks, {r["stock_code"]: r["industry"] for r in rows})
                if reason:
                    sample["reason"] = reason
                save_slot(day, key, "industry", sample, datetime.now(BEIJING))
            if concept_read:
                quotes, errors = concept_read.result()
                valid = concept_sample(slot, pool, quotes, {}, benchmark)
                codes = [row["board_id"].removeprefix("concept-") for row in valid["boards"].values() if row["return_pct"] is not None]
                totals = {code: count for code, count in workers.map(_member_count, codes) if count is not None}
                sample = concept_sample(slot, pool, quotes, totals, benchmark)
                if errors:
                    sample["coverage"]["source_errors"] = errors
                    if not quotes:
                        sample["reason"] = "东方财富概念报价未取得（" + "、".join(errors) + "）"
                save_slot(day, key, "concept", sample, datetime.now(BEIJING))
    finally:
        _COLLECTING.release()
