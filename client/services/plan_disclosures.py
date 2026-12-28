"""从巨潮资讯查询交易计划标的的公告索引，不解析公告正文。"""
from __future__ import annotations

import html
import logging
import re
from datetime import date, timedelta
from typing import Any

import httpx

_DISCLOSURE_PATH = re.compile(r"finalpage/(\d{4}-\d{2}-\d{2})/\d+\.pdf", re.IGNORECASE)
_REPORT_TITLE = re.compile(r"(20\d{2})年?(第?一季度|半年度|第?三季度|年度)报告(?:全文)?(?:[（(](?:修订版|修订稿|更正后|更新版)[）)])?$")
_REPORT_END = {"一季度": "03-31", "第一季度": "03-31", "半年度": "06-30", "三季度": "09-30", "第三季度": "09-30", "年度": "12-31"}
_REFERER = "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search"
DISCLOSURE_SOURCE = "巨潮资讯"
logger = logging.getLogger(__name__)


class DisclosureLookupUnsupported(ValueError):
    """当前公告来源未提供该类型标的的精确检索。"""


def read_cninfo_issuer(client: httpx.Client, symbol: str) -> str:
    """按精确证券代码取得巨潮公告检索标识。"""
    lookup = client.post("/new/information/topSearch/query", data={"keyWord": symbol, "maxNum": 10})
    lookup.raise_for_status()
    securities = lookup.json()
    if not isinstance(securities, list):
        raise ValueError("巨潮证券检索返回格式异常")
    security = next((s for s in securities if isinstance(s, dict) and s.get("code") == symbol), None)
    if not security or not security.get("orgId"):
        raise ValueError("巨潮资讯未返回该证券的公告检索标识")
    return str(security["orgId"])


def query_plan_disclosures(stock_code: str, as_of: date, *, regular_reports: bool = False) -> list[dict[str, str]]:
    """按公开证券代码和披露日期取公告；核查最新财报时定向查询一年多的定期报告。"""
    from client.services.market_aggregate import is_etf

    if is_etf(stock_code):
        raise DisclosureLookupUnsupported("当前仅支持上市公司公告，未接入 ETF 基金披露")
    symbol = stock_code.split(".", 1)[0]
    if not re.fullmatch(r"[0-9]{6}", symbol):
        raise ValueError("公告检索需要六位证券代码")
    since = as_of - timedelta(days=450 if regular_reports else 29)
    with httpx.Client(base_url="https://www.cninfo.com.cn", timeout=6,
                      headers={"Referer": _REFERER}) as client:
        issuer = read_cninfo_issuer(client, symbol)
        response = client.post("/new/hisAnnouncement/query", data={
            "pageNum": 1, "pageSize": 30 if regular_reports else 10, "tabName": "fulltext",
            "stock": f"{symbol},{issuer}", "seDate": f"{since}~{as_of}",
            **({"category": "category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh",
                "sortName": "time", "sortType": "desc"} if regular_reports else {}),
        })
        response.raise_for_status()
        result: Any = response.json()
    if not isinstance(result, dict):
        raise ValueError("巨潮公告检索返回格式异常")
    rows = result.get("announcements")
    if rows in (None, []) and result.get("totalAnnouncement") == 0:
        return []
    if not isinstance(rows, list) or not rows:
        raise ValueError("巨潮公告检索返回格式异常")
    items: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("secCode") != symbol:
            continue
        path = str(row.get("adjunctUrl") or "")
        match = _DISCLOSURE_PATH.fullmatch(path)
        if not match or not since.isoformat() <= match[1] <= as_of.isoformat():
            continue
        title = html.unescape(re.sub(r"<[^>]*>", "", str(row.get("announcementTitle") or "")))
        title = " ".join(title.split())[:180]
        if title:
            period = ""
            if regular_reports:
                report = _REPORT_TITLE.search(title)
                if not report:
                    continue
                period = f"{report[1]}-{_REPORT_END[report[2]]}"
                if period > match[1]:
                    continue
            url = f"https://static.cninfo.com.cn/{path}"
            items[url] = {"title": title, "date": match[1], "url": url, **({"report_period": period} if period else {})}
    if rows and not items:
        raise ValueError("巨潮公告结果未通过标的、日期和原文链接校验")
    return sorted(items.values(), key=lambda item: (item.get("report_period", ""), item["date"]), reverse=True)[:5]


def lookup_disclosure_index(code: str, as_of: date, *, regular_reports: bool = False) -> dict[str, Any]:
    """返回公告索引与核查范围，区分业务空态、未覆盖和数据源故障。"""
    data: dict[str, Any] = {"items": [], "data_source": DISCLOSURE_SOURCE,
                            "verification_status": "index_only"}
    result: dict[str, Any] = {"data": data}
    try:
        data["items"] = query_plan_disclosures(code, as_of, regular_reports=True) if regular_reports else query_plan_disclosures(code, as_of)
        data["disclosure_status"] = "available" if data["items"] else "empty"
    except DisclosureLookupUnsupported:
        data["disclosure_status"] = "unsupported"
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("公告索引查询失败：%s %s", code, type(exc).__name__)
        data["disclosure_status"] = "unavailable"
        if isinstance(exc, httpx.TimeoutException):
            result.update(error="巨潮资讯公告查询超时", reason_code="upstream_timeout")
        elif isinstance(exc, httpx.HTTPError):
            result.update(error="巨潮资讯公告接口不可用", reason_code="disclosure_upstream_unavailable")
        else:
            result.update(error="巨潮资讯返回结果未通过证券或响应格式校验", reason_code="disclosure_payload_invalid")
    return result
