"""行业轮动使用的全日停牌和摘牌证据。"""

from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from io import BytesIO
from time import monotonic
from typing import Any, Literal
from zipfile import BadZipFile

from client.services.market_read_budget import MarketReadError, public_response

_HALTS = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_SZSE = "https://www.szse.cn/api/report/ShowReport"
_SSE = "https://query.sse.com.cn/commonQuery.do"


@dataclass(frozen=True)
class TradeState:
    """只表示有明确生效日期和出处的非交易事实。"""

    kind: Literal["suspended", "delisted"]
    first: date
    last: date | None
    source: str

    def as_evidence(self) -> dict[str, str | None]:
        """保留可随收益窗口回看的来源与有效期。"""
        return {"status": self.kind, "start_date": str(self.first),
                "end_date": str(self.last) if self.last else None, "source": self.source}


def full_day_suspension(row: dict[str, Any]) -> TradeState | None:
    """只接收覆盖完整交易时段的停牌日期，盘中临停仍需真实日线。"""
    try:
        start = datetime.fromisoformat(row.get("SUSPEND_START_TIME") or "")
        end = datetime.fromisoformat(row.get("SUSPEND_END_TIME") or "")
    except (TypeError, ValueError):
        return None
    first = start.date() + timedelta(days=int(start.time() > time(9, 30)))
    last = end.date() - timedelta(days=int(end.time() < time(15)))
    return TradeState("suspended", first, last, "eastmoney") if first <= last else None


@lru_cache(maxsize=90)
def _read_suspensions(day: date, _period: int) -> dict[str, TradeState]:
    """按指定日期读取完整停复牌列表，再用实际起止日期筛选。"""
    params = {"reportName": "RPT_CUSTOM_SUSPEND_DATA_INTERFACE", "columns": "ALL", "source": "WEB",
              "client": "WEB", "sortColumns": "SUSPEND_START_DATE", "sortTypes": "-1", "pageSize": 500,
              "filter": f"(MARKET=\"全部\")(DATETIME='{day}')"}
    result: dict[str, TradeState] = {}
    page = 1
    while True:
        body = public_response(_HALTS, 5, params={**params, "pageNumber": page}).json()
        if not isinstance(body, dict) or not body.get("success"):
            raise MarketReadError("source_payload_invalid")
        data = body.get("result") or {}
        if not isinstance(data, dict):
            raise MarketReadError("source_payload_invalid")
        rows, pages = data.get("data") or [], data.get("pages") or 0
        if not isinstance(rows, list) or not isinstance(pages, int):
            raise MarketReadError("source_payload_invalid")
        for row in rows:
            if not isinstance(row, dict):
                raise MarketReadError("source_payload_invalid")
            code = row.get("SECUCODE")
            state = full_day_suspension(row)
            if isinstance(code, str) and state and state.last is not None and state.first <= day <= state.last:
                result[code] = state
        if page >= pages:
            return result
        page += 1


@lru_cache(maxsize=8)
def _read_delistings(market: str, _period: int) -> dict[str, TradeState]:
    """读取交易所的终止上市名单，按实际摘牌日期生效。"""
    if market == "SZ":
        import pandas as pd

        params = {"SHOWTYPE": "xlsx", "CATALOGID": "1793_ssgs", "TABKEY": "tab2"}
        response = public_response(_SZSE, 5, params=params)
        records = pd.read_excel(BytesIO(response.content), dtype={"证券代码": str}).to_dict("records")
        fields = "证券代码", "终止上市日期"
    else:
        params = {"sqlId": "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L", "isPagination": "true", "STOCK_CODE": "",
                  "STOCK_TYPE": "1,2,8", "COMPANY_STATUS": "3", "type": "inParams", "pageHelp.pageSize": 500,
                  "pageHelp.pageNo": 1, "pageHelp.beginPage": 1, "pageHelp.endPage": 1}
        response = public_response(_SSE, 5, params=params, headers={"Referer": "https://www.sse.com.cn/"})
        records = response.json()["result"]
        fields = "COMPANY_CODE", "DELIST_DATE"
    if not isinstance(records, list) or not records:
        raise MarketReadError("source_payload_invalid")
    result = {}
    for row in records:
        digits = str(row[fields[0]]).zfill(6)
        raw = str(row[fields[1]] or "")[:10]
        if not digits.isdigit() or not raw or raw in {"-", "NaT", "None"}:
            continue
        day = date.fromisoformat(raw)
        code = f"{digits}.{market}"
        prior = result.get(code)
        if not prior or prior.first < day:
            result[code] = TradeState("delisted", day, None, "szse" if market == "SZ" else "sse")
    return result


def read_trade_states(gaps: dict[str, set[date]], *, log: Callable[[str], None],
                      cancel: Callable[[], bool] | None = None) -> dict[str, dict[date, TradeState]]:
    """按缺口日期核对证据；仅将明确命中的证券和交易日交给轮动。"""
    if not gaps or (cancel is not None and cancel()):
        return {}
    period = int(monotonic() // 1800)
    by_day: dict[date, set[str]] = defaultdict(set)
    for code, dates in gaps.items():
        for day in dates:
            by_day[day].add(code)
    markets = {code.rsplit(".", 1)[-1] for code in gaps} & {"SH", "SZ"}
    observed: dict[date, dict[str, TradeState]] = {}
    delistings: dict[str, TradeState] = {}
    errors: set[str] = set()
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="rotation-trade-status") as pool:
        delisted = {market: pool.submit(_read_delistings, market, period) for market in sorted(markets)}
        suspended = {day: pool.submit(_read_suspensions, day, period) for day in sorted(by_day)}
        for market, future in delisted.items():
            try:
                delistings.update(future.result())
            except (MarketReadError, BadZipFile, KeyError, OSError, TypeError, ValueError) as error:
                errors.add(f"{market} 摘牌名单 {type(error).__name__}")
        for day, future in suspended.items():
            if cancel is not None and cancel():
                pool.shutdown(cancel_futures=True)
                return {}
            try:
                observed[day] = future.result()
            except (MarketReadError, KeyError, OSError, TypeError, ValueError) as error:
                errors.add(f"东方财富停牌记录 {type(error).__name__}")
    if errors:
        log("部分交易状态未核验：" + "、".join(sorted(errors)))

    result: dict[str, dict[date, TradeState]] = defaultdict(dict)
    for day, codes in by_day.items():
        for code in codes:
            delisting = delistings.get(code)
            state = delisting if delisting and day >= delisting.first else observed.get(day, {}).get(code)
            if state:
                result[code][day] = state
    return dict(result)
