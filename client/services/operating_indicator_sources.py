"""上市公司经营分项查询的正式披露索引、原文取证和版本归档。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from hashlib import sha256
import html
import json
import re
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx
from pymysql import MySQLError, OperationalError, ProgrammingError
import requests

from client.services import db_pool
from client.services.market_disclosure_sources import Disclosure, fetch_disclosures, parse_cninfo_rows
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, read_public_capability, require_public_ready, within_read_budget,
)
from client.services.plan_disclosures import _REFERER, read_cninfo_issuer
from client.services.report_dates import BEIJING
from client.services.stock_indicator_filings import archive_index

_REPORT_TITLE = re.compile(
    r"(20\d{2})年?(半年度报告|年度报告|第?[一三](?:季度报告|季报))(?:全文)?"
    r"(?:[（(]?(修订版|修订稿|更正后|更正版|更新版|更新后|修订后|修正后|重述版|重述后|更新前|更正前|修订前)[）)]?)?$"
)
_CNINFO_PATH = re.compile(r"/finalpage/\d{4}-\d{2}-\d{2}/(\d+)\.pdf", re.IGNORECASE)
_FORMAL_HOSTS = {
    "static.cninfo.com.cn": "cninfo",
    "disc.static.szse.cn": "szse",
    "www.sse.com.cn": "sse",
    "static.sse.com.cn": "sse",
    "www.bse.cn": "bse",
    "dataclouds.cninfo.com.cn": "cninfo",
}
_DIMENSIONS = {"按行业分类": "industry", "按产品分类": "product", "按地区分类": "region"}
_F10_PAGE = "https://emweb.securities.eastmoney.com/PC_HSF10/BusinessAnalysis/Index?type=web&code="
_SCHEMA = """CREATE TABLE IF NOT EXISTS stock_operating_report_evidence (
    stock_code VARCHAR(20) NOT NULL,
    report_period DATE NOT NULL,
    published_date DATE NOT NULL,
    filing_key CHAR(64) NOT NULL,
    evidence_kind VARCHAR(12) NOT NULL,
    evidence_key CHAR(64) NOT NULL,
    captured_at DATETIME(6) NOT NULL,
    payload_json JSON NOT NULL,
    PRIMARY KEY (stock_code,report_period,filing_key,evidence_kind,evidence_key),
    INDEX idx_operating_visible (stock_code,evidence_kind,published_date,captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分部经营公告索引和经正式报告核验的版本事实'"""


class OperatingSourceError(MarketReadError):
    """取证缺口及已执行的来源查询，供调用方直接展示。"""

    def __init__(self, reason: str, attempts: list[dict[str, Any]]) -> None:
        super().__init__(reason, attempted=any(item["attempted"] for item in attempts))
        self.attempts = attempts


def _stamp(raw: object) -> datetime | None:
    if raw is None:
        return None
    try:
        stamp = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=BEIJING)
    stamp = stamp.astimezone(BEIJING)
    return None if stamp.time() == time.min else stamp


def _title(raw: object) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", "", str(raw or ""))).split())


def _filing(symbol: str, item: dict[str, Any]) -> dict[str, Any] | None:
    """根据正式披露标题及源证券身份识别定期报告原文。"""
    title = _title(item.get("title"))
    match = _REPORT_TITLE.search(title)
    if match is None or title[:match.start()].lstrip().startswith(("关于", "更正", "修订")):
        return None
    report_kind = match[2].removeprefix("第")
    period_end = {"半年度报告": "06-30", "年度报告": "12-31",
                  "一季度报告": "03-31", "一季报": "03-31", "三季度报告": "09-30", "三季报": "09-30"}
    period = f"{match[1]}-{period_end[report_kind]}"
    day = str(item["date"])
    url = str(item["url"])
    parsed = urlsplit(url)
    source = _FORMAL_HOSTS.get(parsed.hostname or "")
    if day <= period or source is None or parsed.scheme != "https" or not parsed.path.lower().endswith(".pdf"):
        return None
    stamp = _stamp(item.get("published_at"))
    qualifier = match[3] or ""
    if stamp is not None and stamp.date().isoformat() != day:
        stamp = None
    ident = item.get("announcement_id")
    if not ident and (path := _CNINFO_PATH.fullmatch(parsed.path)):
        ident = path[1]
    return {
        "symbol": symbol, "report_period": period, "title": title, "date": day, "url": url, "source": source,
        "published_at": stamp.isoformat() if stamp else None, "published_at_precision": "datetime" if stamp else "date",
        "announcement_id": str(ident) if ident else None,
        "revision": "before" if qualifier.endswith("前") else "after" if qualifier else None,
        **({"document_hash": item["document_hash"]} if item.get("document_hash") else {}),
    }


def _from_disclosure(row: Disclosure) -> dict[str, Any] | None:
    return _filing(row.code, {"title": row.title, "date": row.disclosure_date, "url": row.url,
                              "published_at": row.published_at, "announcement_id": row.upstream_id})


def _identity(filing: dict[str, Any]) -> str:
    ident = filing.get("announcement_id")
    if ident and str(ident).isdigit() and filing.get("source") in {"cninfo", "szse"}:
        return f"announcement:{ident}"
    if filing.get("document_hash"):
        return f"sha256:{filing['document_hash']}"
    return str(filing["url"])


def select_filings(filings: list[dict[str, Any]], cutoff: datetime) -> dict[str, dict[str, Any]]:
    """逐期锁定已公开的最新版本，无法证明同日先后时保留冲突候选。"""
    cutoff = cutoff.astimezone(BEIJING)
    grouped: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
    for filing in sorted(filings, key=lambda entry: entry.get("source") != "cninfo"):
        day = date.fromisoformat(filing["date"])
        stamp = _stamp(filing.get("published_at"))
        if stamp is None or stamp.date() != day:
            stamp = datetime.combine(day, time(23, 59, 59), tzinfo=BEIJING)
        if stamp > cutoff:
            continue
        versions = grouped[filing["report_period"]]
        identity = (filing["date"], _identity(filing))
        primary = next((item for item in versions.values() if item["url"] == filing["url"]), None)
        if primary is None:
            primary = versions.get(identity)
        if primary is None:
            versions[identity] = dict(filing)
            continue
        mirrors = list(dict.fromkeys([*primary.get("mirrors", []), filing["url"], *filing.get("mirrors", [])]))
        primary["mirrors"] = [url for url in mirrors if url != primary["url"]]
        for key in ("published_at", "revision", "audit_url"):
            if not primary.get(key) and filing.get(key):
                primary[key] = filing[key]
                if key == "published_at":
                    primary["published_at_precision"] = "datetime"

    picked: dict[str, dict[str, Any]] = {}
    for period, versions in grouped.items():
        newest_day = max(day for day, _ in versions)
        candidates = [value for (day, _), value in versions.items() if day == newest_day]
        for candidate in candidates:
            identifier = f"{candidate['date']}:{_identity(candidate)}"
            candidate.update(version=identifier, report_version=identifier)
            candidate.setdefault("published_at_precision", "datetime" if _stamp(candidate.get("published_at")) else "date")
        if len(candidates) > 1:
            exact = [_stamp(value.get("published_at")) for value in candidates]
            if all(exact):
                latest = max(stamp for stamp in exact if stamp is not None)
                candidates = [value for value, stamp in zip(candidates, exact, strict=True) if stamp == latest]
            revised = [value for value in candidates if value.get("revision") == "after"]
            if len(revised) == 1 and all(value in revised or value.get("revision") == "before" for value in candidates):
                candidates = revised
        picked[period] = candidates[0] if len(candidates) == 1 else {
            **candidates[0], "conflict": True, "conflicting_versions": candidates,
        }
    return picked


def _receipt(source: str, started: float, status: str, **fields: Any) -> dict[str, Any]:
    return {"source": source, "status": status, "attempted": True,
            "elapsed_ms": round((monotonic() - started) * 1_000), **fields}


def _cninfo_filings(symbol: str, since: date, end: date, keywords: tuple[str, ...] = ("年度报告",)) -> list[dict[str, Any]]:
    """只检索调用方所需类型的正式定期报告及修订件。"""
    require_public_ready("cninfo")
    filings: list[dict[str, Any]] = []
    with httpx.Client(base_url="https://www.cninfo.com.cn", timeout=6, headers={"Referer": _REFERER}) as client:
        issuer = read_cninfo_issuer(client, symbol[:6])
        for keyword in keywords:
            for page in range(1, 13):
                response = client.post("/new/hisAnnouncement/query", data={
                    "pageNum": page, "pageSize": 40, "tabName": "fulltext", "stock": f"{symbol[:6]},{issuer}",
                    "seDate": f"{since}~{end}", "searchkey": keyword, "sortName": "time", "sortType": "desc",
                })
                check_public_rate_limit("cninfo", response.status_code, response.headers.get("Retry-After", ""))
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise MarketReadError("disclosure_payload_invalid")
                rows, total = payload.get("announcements") or [], payload.get("totalAnnouncement")
                if not isinstance(rows, list) or type(total) is not int or total < 0:
                    raise MarketReadError("disclosure_payload_invalid")
                candidates = [row for row in rows if isinstance(row, dict)
                              and _REPORT_TITLE.search(_title(row.get("announcementTitle")))]
                filings.extend(filing for row in parse_cninfo_rows(symbol, since, end, candidates)
                               if (filing := _from_disclosure(row)) is not None)
                if (page - 1) * 40 + len(rows) >= total:
                    break
                if not rows:
                    raise MarketReadError("operating_filing_index_incomplete")
            else:
                raise MarketReadError("operating_filing_index_incomplete")
    return filings


def _discover_filings(symbol: str, since: date, end: date, keywords: tuple[str, ...] = ("年度报告",)
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取定期报告公告索引，深市在巨潮索引故障时可使用交易所目录。"""
    attempts: list[dict[str, Any]] = []
    began = monotonic()
    try:
        filings = read_public_capability("cninfo", "operating_report_index", lambda: _cninfo_filings(symbol, since, end, keywords))
        return filings, [_receipt("cninfo_index", began, "used", coverage=len(filings))]
    except (httpx.HTTPError, ValueError, MarketReadError) as error:
        reason = error.reason if isinstance(error, MarketReadError) else "disclosure_upstream_unavailable"
        attempts.append(_receipt("cninfo_index", began, "unavailable", reason=reason,
                                 attempted=getattr(error, "attempted", True)))
    if symbol.endswith(".SZ"):
        began = monotonic()
        try:
            rows, complete = fetch_disclosures("szse", symbol, since, end)
            if not complete:
                raise MarketReadError("operating_filing_index_incomplete")
            filings = [filing for row in rows if (filing := _from_disclosure(row)) is not None]
            return filings, [*attempts, _receipt("szse_index", began, "used", coverage=len(filings))]
        except MarketReadError as error:
            attempts.append(_receipt("szse_index", began, "unavailable", reason=error.reason,
                                     attempted=error.attempted))
    raise OperatingSourceError("operating_filing_index_unavailable", attempts)


def _discover_mirrors(filing: dict[str, Any], attempts: list[dict[str, Any]]) -> list[str]:
    """仅凭两个官方目录共用的同版公告 ID 定位深市原文镜像。"""
    source = filing.get("source")
    ident = filing.get("announcement_id")
    if source not in {"cninfo", "szse"} or not ident or not filing["symbol"].endswith(".SZ"):
        return []
    day = date.fromisoformat(filing["date"])
    vendor = "szse" if source == "cninfo" else "cninfo"
    began = monotonic()
    try:
        rows, complete = fetch_disclosures(vendor, filing["symbol"], day, day)
        urls = [row.url for row in rows if row.upstream_id == ident and (
            match := _from_disclosure(row)) is not None and match["report_period"] == filing["report_period"]]
        attempts.append(_receipt(f"{vendor}_index", began, "used" if urls else "insufficient",
                                 coverage=len(urls), **({} if urls else {"reason": "same_version_mirror_missing"})))
        return urls if complete or len(urls) == 1 else []
    except MarketReadError as error:
        attempts.append(_receipt(f"{vendor}_index", began, "unavailable", reason=error.reason,
                                 attempted=error.attempted))
        return []


def _audit_url(filing: dict[str, Any], attempts: list[dict[str, Any]]) -> str | None:
    """从同日同行的正式目录定位北交所年度审计附件。"""
    if filing.get("audit_url"):
        return str(filing["audit_url"])
    if (not filing["symbol"].endswith(".BJ") or not filing["report_period"].endswith("-12-31")
            or filing.get("revision")):
        return None
    day = date.fromisoformat(filing["date"])
    year = filing["report_period"][:4]
    began = monotonic()
    try:
        rows, complete = fetch_disclosures("cninfo", filing["symbol"], day, day)
        urls = [row.url for row in rows if re.fullmatch(
            rf"(?:{year}年?(?:年度|度)?)?审计报告", row.title.strip())]
        if complete and len(urls) == 1:
            attempts.append(_receipt("cninfo_audit_index", began, "used", coverage=1, url=urls[0]))
            return urls[0]
        attempts.append(_receipt("cninfo_audit_index", began, "insufficient", reason="official_audit_attachment_missing"))
    except MarketReadError as error:
        attempts.append(_receipt("cninfo_audit_index", began, "unavailable", reason=error.reason,
                                 attempted=error.attempted))
    return None


def _serialize(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _filing_key(filing: dict[str, Any]) -> str:
    return _hash(f"{filing['date']}:{_identity(filing)}")


@lru_cache(maxsize=1)
def _ensure_archive() -> None:
    db_pool.execute_write(_SCHEMA)


def _read_evidence(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    try:
        return db_pool.execute_query(sql, params)
    except (OperationalError, ProgrammingError) as error:
        if error.args[0] == 1146:
            return []
        raise


def _read_catalog(symbol: str, since: date, end: date, held_at: datetime | None) -> list[dict[str, Any]]:
    """合并分部版本索引与项目原有公告索引，按实际留存时刻截断。"""
    local_at = (held_at or datetime.now(BEIJING)).astimezone(BEIJING).replace(tzinfo=None)
    rows = _read_evidence(
        "SELECT payload_json FROM stock_operating_report_evidence WHERE stock_code=%s "
        "AND evidence_kind='filing' AND published_date BETWEEN %s AND %s AND captured_at<=%s "
        "ORDER BY captured_at",
        (symbol, since, end, local_at),
    )
    result = [json.loads(row["payload_json"]) for row in rows]
    try:
        existing = archive_index(symbol, since, end, local_at)
    except (OperationalError, ProgrammingError) as error:
        if error.args[0] != 1146:
            raise
    else:
        result.extend(value for item in existing if (value := _filing(symbol, item)) is not None)
    return result


def _report_identity(value: dict[str, Any]) -> dict[str, Any]:
    """相同文档和核对结果重复入库时忽略每次的实际耗时及时间戳。"""
    tables = []
    for table in value["tables"]:
        rows = []
        for row in table["rows"]:
            if structured := row.get("structured_evidence"):
                row = {**row, "structured_evidence": {key: data for key, data in structured.items() if key != "fetched_at"}}
            rows.append(row)
        tables.append({**table, "rows": rows})
    return {"document_hash": value["document_hash"], "original_url": value["original_url"], "tables": tables,
            "prior_comparability": value.get("prior_comparability")}


def _save_evidence(filing: dict[str, Any], kind: str, value: dict[str, Any]) -> datetime:
    """按同一公告和事实内容幂等留存，返回最早实际入库时间。"""
    _ensure_archive()
    data = _serialize(value)
    identity = _report_identity(value) if kind == "report" else value
    captured_at = datetime.now(BEIJING)
    key = _hash(_serialize(identity))
    filing_key = _filing_key(filing)
    with db_pool.transaction(db_pool.get_conn()) as cursor:
        cursor.execute(
            "INSERT INTO stock_operating_report_evidence (stock_code,report_period,published_date,filing_key,"
            "evidence_kind,evidence_key,captured_at,payload_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE captured_at=captured_at",
            (filing["symbol"], filing["report_period"], filing["date"], filing_key, kind, key,
             captured_at.replace(tzinfo=None), data),
        )
        cursor.execute(
            "SELECT captured_at FROM stock_operating_report_evidence WHERE stock_code=%s AND report_period=%s "
            "AND filing_key=%s AND evidence_kind=%s AND evidence_key=%s",
            (filing["symbol"], filing["report_period"], filing_key, kind, key),
        )
        return cursor.fetchone()[0].replace(tzinfo=BEIJING)


def _read_archived_report(filing: dict[str, Any], held_at: datetime | None, *, kind: str = "report") -> dict[str, Any] | None:
    """精确读取锁定公告的留存事实，保留实际取证版本。"""
    visible_at = (held_at or datetime.now(BEIJING)).astimezone(BEIJING).replace(tzinfo=None)
    rows = _read_evidence(
        "SELECT captured_at,payload_json FROM stock_operating_report_evidence WHERE stock_code=%s "
        "AND report_period=%s AND filing_key=%s AND evidence_kind=%s AND captured_at<=%s "
        "ORDER BY captured_at DESC",
        (filing["symbol"], filing["report_period"], _filing_key(filing), kind, visible_at),
    )
    if not rows:
        return None
    payloads = [json.loads(row["payload_json"]) for row in rows]
    hashes: dict[str, set[str]] = defaultdict(set)
    for payload in payloads:
        hashes[payload["original_url"]].add(payload["document_hash"])
    if any(len(values) > 1 for values in hashes.values()):
        raise MarketReadError("operating_report_archived_hash_conflict")
    return {**payloads[0], "archived_at": rows[0]["captured_at"].replace(tzinfo=BEIJING).isoformat()}


def _number(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _structured_rows(symbol: str) -> list[dict[str, Any]]:
    """调用 AkShare 主营构成，限定证券身份并规范金额和百分比。"""
    import akshare as ak

    code, market = symbol.split(".")
    try:
        raw = within_read_budget(lambda: ak.stock_zygc_em(symbol=f"{market}{code}"), 5.0)
        rows = raw.to_dict("records")
    except requests.Timeout as error:
        raise MarketReadError("source_timeout") from error
    except requests.RequestException as error:
        raise MarketReadError("source_unavailable") from error
    except (KeyError, ValueError, TypeError) as error:
        raise MarketReadError("source_payload_invalid") from error
    fields = {"主营收入": "revenue", "主营成本": "cost", "收入比例": "revenue_share_pct", "毛利率": "gross_margin_pct"}
    result: list[dict[str, Any]] = []
    for row in rows:
        if row.get("股票代码") != code:
            raise MarketReadError("source_security_mismatch")
        dimension = _DIMENSIONS.get(row.get("分类类型"))
        if dimension is None:
            continue
        try:
            period = date.fromisoformat(str(row["报告日期"])[:10]).isoformat()
            item = str(row["主营构成"]).strip()
        except (KeyError, ValueError) as error:
            raise MarketReadError("source_payload_invalid") from error
        record: dict[str, Any] = {"period": period, "dimension": dimension, "item": item}
        raw_fields: dict[str, Any] = {}
        for original, key in fields.items():
            number = _number(row.get(original))
            ratio = key.endswith("_pct")
            record[key] = format(number * (100 if ratio else 1), "f") if number is not None else None
            if number is not None:
                raw_fields[key] = {"value": str(row[original]), "unit": "比例" if ratio else "元",
                                   "source_field": original}
        record.update(raw_fields=raw_fields, url=_F10_PAGE + f"{market}{code}")
        result.append(record)
    return result


def _item_key(item: str) -> str:
    return re.sub(r"\s+", "", item.removesuffix("(补充)").removesuffix("（补充）"))


def _reconcile(
    formal: dict[str, Any], rows: list[dict[str, Any]], dimensions: set[str], fetched_at: str,
) -> dict[str, dict[str, Any]]:
    """对照正式表的范围、分项与金额，未证实的结构化字段不会进入事实。"""
    coverage: dict[str, dict[str, Any]] = {}
    for dimension in sorted(dimensions):
        pending = [row for row in rows if row["dimension"] == dimension]
        known: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in pending:
            known[_item_key(record["item"])].append(record)
        matched_items: set[str] = set()
        complete = False
        for table in formal["tables"]:
            if table["dimension"] != dimension or formal.get("currency") != "CNY":
                continue
            verified = 0
            business = [row for row in table["rows"] if not row.get("is_total")]
            total = _number(table.get("total_revenue"))
            raw_sum = sum((_number(row.get("revenue")) or Decimal(0) for row in pending), Decimal(0))
            same_total = bool(total and total > 0 and total == raw_sum)
            for row in business:
                candidates = known.get(_item_key(row["item"]), [])
                if row.get("parent") or row.get("filters") or len(candidates) != 1:
                    continue
                record = candidates[0]
                amount = _number(row.get("revenue"))
                if amount is None or amount != _number(record.get("revenue")):
                    continue
                cost = _number(row.get("cost"))
                fields = {"revenue": record["revenue"]}
                if cost is not None:
                    if cost != _number(record.get("cost")):
                        continue
                    fields["cost"] = record["cost"]
                for key in ("gross_margin_pct", "revenue_share_pct"):
                    if key == "revenue_share_pct" and not same_total:
                        continue
                    raw_pct = _number(record.get(key))
                    if raw_pct is not None and _rounded_matches(raw_pct, row.get(key)):
                        fields[key] = record[key]
                row["structured_evidence"] = {
                    "source": "akshare_eastmoney", "item": record["item"], "fields": fields, "fetched_at": fetched_at,
                    "url": record.get("url"),
                    "raw_fields": {key: value for key, value in record.get("raw_fields", {}).items() if key in fields},
                }
                matched_items.add(record["item"])
                verified += 1
            if same_total and table.get("complete") and verified == len(business) == len(pending) and verified:
                table["structured_verified"] = True
                complete = True
        coverage[dimension] = {"returned_items": [row["item"] for row in pending],
                               "verified_items": sorted(matched_items), "complete": complete}
    return coverage


def _read_pdf(filing: dict[str, Any]) -> dict[str, Any]:
    from client.services.operating_report_pdf import OperatingReportReadError, read_operating_pdf

    try:
        return read_operating_pdf(filing)
    except OperatingReportReadError as error:
        last = error.delivery_attempts[-1] if error.delivery_attempts else {}
        reason = str(last.get("reason", ""))
        if not re.fullmatch(r"[a-z][a-z_0-9]*", reason):
            reason = "operating_formal_report_unverified"
        raise MarketReadError(reason, attempted=last.get("attempted", True)) from error


def _covers(bundle: dict[str, Any], dimensions: set[str]) -> bool:
    return dimensions <= {table["dimension"] for table in bundle["tables"] if table.get("complete")}


def _prior_candidate(row: dict[str, Any]) -> bool:
    return (row.get("revenue_yoy_pct") is not None and row.get("gross_margin_yoy_pp") is not None
            and any(row.get(key) is None for key in ("prior_revenue", "prior_cost", "prior_gross_margin_pct")))


def _rounded_matches(value: Decimal, reported: object) -> bool:
    disclosed = _number(reported)
    return disclosed is not None and value.quantize(
        Decimal(1).scaleb(int(disclosed.as_tuple().exponent)), ROUND_HALF_UP,
    ) == disclosed


def _prior_scope_matches(current: dict[str, Any], previous: dict[str, Any]) -> bool:
    """收入、成本及毛利率的跨期核对必须与本期明示的同比口径吻合。"""
    new_revenue, new_cost = _number(current.get("revenue")), _number(current.get("cost"))
    prior_revenue, prior_cost = _number(previous.get("revenue")), _number(previous.get("cost"))
    if (new_revenue is None or new_revenue <= 0 or new_cost is None
            or prior_revenue is None or prior_revenue <= 0 or prior_cost is None):
        return False
    revenue_yoy = (new_revenue / prior_revenue - 1) * 100
    new_margin = (1 - new_cost / new_revenue) * 100
    prior_margin = (1 - prior_cost / prior_revenue) * 100
    if not (_rounded_matches(revenue_yoy, current["revenue_yoy_pct"])
            and _rounded_matches(new_margin - prior_margin, current["gross_margin_yoy_pp"])):
        return False
    if previous.get("gross_margin_pct") is not None and not _rounded_matches(prior_margin, previous["gross_margin_pct"]):
        return False
    disclosed_cost_yoy = current.get("cost_yoy_pct")
    return disclosed_cost_yoy is None or (
        prior_cost > 0 and _rounded_matches((new_cost / prior_cost - 1) * 100, disclosed_cost_yoy)
    )


def _verified_prior(
    formal: dict[str, Any], filing: dict[str, Any], earlier: dict[str, Any], dimensions: set[str],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """用发行人未调整统计口径的证据和同比复算确认上年经营分项。"""
    scope = formal.get("prior_comparability") or {}
    if scope.get("status") != "unchanged" or formal.get("currency") != earlier.get("currency"):
        return formal, {}
    scope_proof = {**scope, "url": formal["original_url"], "document_hash": formal["document_hash"]}
    previous = {(table["dimension"], table["scope"]): table for table in earlier["tables"]}
    coverage: dict[str, list[str]] = defaultdict(list)
    tables = []
    for table in formal["tables"]:
        dimension = table["dimension"]
        baseline = previous.get((dimension, table["scope"])) if dimension in dimensions else None
        if not baseline or table["scope"] not in {"main_business", "consolidated_operating_revenue"}:
            tables.append(table)
            continue
        rows = []
        for current in table["rows"]:
            candidates = [row for row in baseline["rows"] if row["item"] == current["item"]
                          and row.get("parent") == current.get("parent")
                          and (row.get("filters") or {}) == (current.get("filters") or {})
                          and bool(row.get("is_subtotal")) == bool(current.get("is_subtotal"))]
            if not _prior_candidate(current) or len(candidates) != 1 or not _prior_scope_matches(current, candidates[0]):
                rows.append(current)
                continue
            old = candidates[0]
            previous_fields = {f"prior_{key}": key for key in ("revenue", "cost", "gross_margin_pct")
                               if current.get(f"prior_{key}") is None and old.get(key) is not None}
            refs = {
                key: {
                    **old.get("raw_fields", {}).get(original, {}),
                    "source": earlier.get("source") if earlier.get("source") != "mysql" else "已归档正式原文",
                    "url": earlier["original_url"], "document_hash": earlier["document_hash"],
                    "page": old.get("raw_fields", {}).get(original, {}).get("page") or old.get("page") or baseline["page"],
                    "table": baseline.get("table"), "report_period": filing["report_period"],
                    "report_version": filing.get("report_version"),
                    "published_at": filing.get("published_at") or filing["date"],
                    "published_at_precision": filing.get("published_at_precision"),
                    "current_scope_proof": scope_proof,
                }
                for key, original in previous_fields.items()
            }
            rows.append({**current, **{key: old[original] for key, original in previous_fields.items()},
                         "raw_fields": {**current.get("raw_fields", {}), **refs},
                         "sources": {**current.get("sources", {}), **{key: [ref] for key, ref in refs.items()}}})
            coverage[dimension].append(current["item"])
        tables.append({**table, "rows": rows})
    return {**formal, "tables": tables}, dict(coverage)


class OperatingSources:
    """在一次查询内共享证券公告目录、结构化批次及报告原文。"""

    def __init__(self) -> None:
        self.index_attempts: dict[str, list[dict[str, Any]]] = {}
        self._filings: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        self._reports: dict[tuple[Any, ...], dict[str, Any] | OperatingSourceError] = {}
        self._structure: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {}

    def list_filings(
        self, symbol: str, cutoff: datetime, *, local_only: bool, historical: bool, start: date | None = None,
        keywords: tuple[str, ...] = ("年度报告",),
    ) -> list[dict[str, Any]]:
        """读取该证券的可证公告候选，先留存正式目录，再由调用方锁定报告。"""
        end = cutoff.astimezone(BEIJING).date()
        since = min(start or end, date(end.year - 3, 1, 1))
        label = (symbol, since, cutoff, local_only, historical, keywords)
        if label in self._filings:
            return self._filings[label]
        attempts: list[dict[str, Any]] = []
        self.index_attempts[symbol] = attempts
        began = monotonic()
        try:
            local = _read_catalog(symbol, since, end, cutoff if local_only and historical else None)
            attempts.append(_receipt("mysql_index", began, "used" if local else "empty", coverage=len(local)))
        except (MySQLError, ValueError) as error:
            attempts.append(_receipt("mysql_index", began, "unavailable", reason="operating_archive_unavailable"))
            if local_only:
                raise OperatingSourceError("operating_archive_unavailable", attempts) from error
            local = []
        public: list[dict[str, Any]] = []
        if not local_only:
            try:
                public, public_attempts = _discover_filings(symbol, since, end, keywords)
                attempts.extend(public_attempts)
            except OperatingSourceError as error:
                attempts.extend(error.attempts)
                if not local:
                    raise OperatingSourceError(error.reason, attempts) from error
            if public:
                began = monotonic()
                try:
                    for filing in public:
                        _save_evidence(filing, "filing", filing)
                except (MySQLError, ValueError):
                    attempts.append(_receipt("mysql_index_archive", began, "unavailable",
                                             reason="operating_archive_unavailable"))
        items = [{**filing, "index_attempts": attempts} for filing in (*public, *local)
                 if ("季度报告" if filing["report_period"][5:] in {"03-31", "09-30"} else "年度报告") in keywords]
        self._filings[label] = items
        return items

    def _read_structure(self, symbol: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if symbol not in self._structure:
            began = monotonic()
            try:
                rows = _structured_rows(symbol)
                log = _receipt("akshare_eastmoney", began, "unchecked", coverage=len(rows),
                               fetched_at=datetime.now(BEIJING).isoformat())
            except MarketReadError as error:
                rows = []
                log = _receipt("akshare_eastmoney", began, "unavailable", reason=error.reason,
                               attempted=error.attempted)
            self._structure[symbol] = rows, log
            return rows, dict(log)
        rows, receipt = self._structure[symbol]
        return rows, {**receipt, "attempted": False, "elapsed_ms": 0, "reused": True}

    def _formal_report(
        self, filing: dict[str, Any], dimensions: set[str], attempts: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, str]:
        audit = _audit_url(filing, attempts)
        urls = list(dict.fromkeys([url for url in [audit, filing["url"], *filing.get("mirrors", [])] if url]))
        best = None
        reason = "operating_formal_report_unavailable"
        index = 0
        looked_up_mirrors = bool(filing.get("mirrors"))
        while index < len(urls):
            url = urls[index]
            index += 1
            document_kind = "audit" if audit == url else "report"
            source = _FORMAL_HOSTS.get(urlsplit(url).hostname or "", "official_pdf")
            began = monotonic()
            try:
                # 此层逐个调度已经确认同版的地址，由此记录实际成功的原文和页面。
                bundle = _read_pdf({**filing, "url": url, "mirrors": [], "document_kind": document_kind})
            except MarketReadError as error:
                reason = error.reason
                attempts.append(_receipt(f"{source}_pdf", began, "unavailable", url=url, reason=reason,
                                         attempted=error.attempted))
                if index == len(urls) and best is None and not looked_up_mirrors:
                    looked_up_mirrors = True
                    urls.extend(mirror for mirror in _discover_mirrors(filing, attempts) if mirror not in urls)
                continue
            attempts.append(_receipt(f"{source}_pdf", began, "used", url=url,
                                     coverage=sorted({table["dimension"] for table in bundle["tables"]}),
                                     document_hash=bundle["document_hash"], document_kind=document_kind))
            best = {**bundle, "source": f"{source}_pdf", "original_url": url, "document_kind": document_kind,
                    "fetched_at": datetime.now(BEIJING).isoformat()}
            if document_kind == "report" or _covers(best, dimensions):
                break
        return best, reason

    def _load(
        self, filing: dict[str, Any], cutoff: datetime, local_only: bool, historical: bool, dimensions: set[str],
        prior_dimensions: set[str],
    ) -> dict[str, Any]:
        attempts: list[dict[str, Any]] = []
        if filing.get("conflict"):
            raise OperatingSourceError("operating_filing_version_conflict", attempts)
        began = monotonic()
        try:
            archived = _read_archived_report(filing, cutoff if local_only and historical else None)
            attempts.append(_receipt("mysql", began, "used" if archived else "empty",
                                     **({} if archived else {"reason": "operating_report_not_archived"})))
        except MarketReadError as error:
            attempts.append(_receipt("mysql", began, "unavailable", reason=error.reason, attempted=error.attempted))
            raise OperatingSourceError(error.reason, attempts) from error
        except (MySQLError, ValueError) as error:
            attempts.append(_receipt("mysql", began, "unavailable", reason="operating_archive_unavailable"))
            if local_only:
                raise OperatingSourceError("operating_archive_unavailable", attempts) from error
            archived = None
        if archived and (local_only or (
            _covers(archived, dimensions) and (not prior_dimensions or "prior_comparability" in archived)
        )):
            return {**archived, "archived_attempts": archived.get("attempts", []), "source": "mysql", "attempts": attempts}
        if local_only:
            raise OperatingSourceError("operating_report_not_archived", attempts)

        supported = dimensions & set(_DIMENSIONS.values())
        structure: list[dict[str, Any]] = []
        structure_attempt: dict[str, Any] | None = None
        title = _REPORT_TITLE.search(filing["title"])
        if supported and not (filing.get("revision") or (title and title[3])):
            structure, structure_attempt = self._read_structure(filing["symbol"])
            attempts.append(structure_attempt)
        formal, reason = self._formal_report(filing, dimensions, attempts)
        if formal is None:
            if structure_attempt and structure_attempt["status"] == "unchecked":
                structure_attempt.update(status="insufficient", reason="structured_version_unproved")
            if archived:
                return {**archived, "archived_attempts": archived.get("attempts", []),
                        "source": "mysql", "attempts": attempts}
            raise OperatingSourceError(reason, attempts)

        if structure_attempt and structure_attempt["status"] == "unchecked":
            period_rows = [row for row in structure if row["period"] == filing["report_period"]]
            coverage = _reconcile(formal, period_rows, supported, structure_attempt["fetched_at"])
            complete = all(entry["complete"] for entry in coverage.values())
            structure_attempt.update(status="verified" if complete else "insufficient", coverage=coverage)
            if not complete:
                structure_attempt["reason"] = "structured_details_missing" if period_rows else "structured_period_missing"
        result = {**formal, "attempts": attempts}
        began = monotonic()
        try:
            saved = _save_evidence(filing, "report", result)
        except (MySQLError, ValueError) as error:
            attempts.append(_receipt("mysql_archive", began, "unavailable", reason="operating_archive_unavailable"))
            if isinstance(error, ValueError):
                raise OperatingSourceError("operating_report_payload_invalid", attempts) from error
        else:
            if saved:
                result["archived_at"] = saved.isoformat()
        return result

    def _with_prior(
        self, filing: dict[str, Any], result: dict[str, Any], cutoff: datetime, local_only: bool,
        historical: bool, dimensions: set[str],
    ) -> dict[str, Any]:
        """同文件没有绝对基期值时，按可比口径及历史可见性补取上一份正式报告。"""
        comparable = result.get("prior_comparability") or {}
        if comparable.get("status") != "unchanged" or not any(
            table["dimension"] in dimensions and any(_prior_candidate(row) for row in table["rows"])
            for table in result["tables"]
        ):
            return result
        period = filing["report_period"]
        earlier_period = f"{int(period[:4]) - 1}{period[4:]}"
        published = _stamp(filing.get("published_at")) or datetime.combine(
            date.fromisoformat(filing["date"]), time(23, 59, 59), tzinfo=BEIJING,
        )
        began = monotonic()
        attempts = list(result["attempts"])
        try:
            filings = self.list_filings(filing["symbol"], cutoff, local_only=local_only, historical=historical)
            baseline = select_filings(filings, min(cutoff, published)).get(earlier_period)
            if not baseline or baseline.get("conflict"):
                raise OperatingSourceError("operating_prior_version_unconfirmed", [])
            previous = self.load_report(baseline, cutoff, local_only=local_only, historical=historical, dimensions=set())
        except OperatingSourceError as error:
            attempts.extend({**attempt, "phase": "prior", "report_period": earlier_period} for attempt in error.attempts)
            attempts.append(_receipt("prior_operating_report", began, "unavailable", reason=error.reason,
                                     report_period=earlier_period, attempted=error.attempted))
            return {**result, "attempts": attempts}

        attempts.extend({**attempt, "phase": "prior", "report_period": earlier_period}
                        for attempt in previous["attempts"])
        enriched, verified = _verified_prior(result, baseline, previous, dimensions)
        receipt = _receipt("prior_operating_report", began, "verified" if verified else "insufficient",
                           report_period=earlier_period, coverage=verified, url=previous["original_url"],
                           published_at=baseline.get("published_at") or baseline["date"],
                           report_version=baseline.get("report_version"), document_hash=previous["document_hash"])
        if not verified:
            receipt["reason"] = "operating_prior_values_unreconciled"
        attempts.append(receipt)
        return {**enriched, "attempts": attempts}

    def load_report(
        self, filing: dict[str, Any], cutoff: datetime, *, local_only: bool, historical: bool, dimensions: set[str],
        prior_dimensions: set[str] | None = None,
    ) -> dict[str, Any]:
        """读取已选定的正式报告版本，记录取证来源及真实归档时点。"""
        key = (filing["symbol"], filing["report_period"], _filing_key(filing), local_only,
               cutoff if local_only and historical else None)
        if key not in self._reports:
            try:
                self._reports[key] = self._load(filing, cutoff, local_only, historical, dimensions, prior_dimensions or set())
            except OperatingSourceError as error:
                self._reports[key] = error
        result = self._reports[key]
        if isinstance(result, OperatingSourceError):
            raise result
        if prior_dimensions:
            result = self._with_prior(filing, result, cutoff, local_only, historical, prior_dimensions)
        fetched = _stamp(result.get("fetched_at"))
        if historical and fetched and fetched > cutoff:
            return {**result, "reconstructed_at": fetched.isoformat()}
        return result
