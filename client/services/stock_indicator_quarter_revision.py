"""以正式更正公告核对累计算项是否属于同一版本。"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import re
from typing import Any
from unicodedata import normalize

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from client.services.market_disclosure_sources import disclosure_pdf, fetch_disclosures
from client.services.market_read_budget import MarketReadError
from client.services.operating_indicator_sources import _filing_key, _read_archived_report, _save_evidence, _stamp
from client.services.report_dates import BEIJING


_NOTICE_KIND = "qtr_revision"
_PROOF_SCHEMA = 1
_NOTICE_TITLE = re.compile(r"(?:[^:]+:)?关于.{0,12}会计差错更正的公告")
_PERIOD_TEXT = {"03-31": r"第?一季度", "06-30": r"半年(?:度)?", "09-30": r"第?三季度", "12-31": r"年度"}
_AMOUNT = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}")
_UNIT_SCALE = {"元": 1, "千元": 1000, "万元": 10000, "亿元": 100000000}
_LABELS = {
    "其中:营业收入": "revenue",
    "营业收入": "revenue",
    "归属于母公司股东的净利润": "parent_net_profit",
    "归属于母公司所有者的净利润": "parent_net_profit",
}
_SECTION = re.compile(r"^(?:\([一二三四五六七八九十]+\))?对20\d{2}年")
_LINE_NUMBER = re.compile(r"^(?:\([一二三四五六七八九十]+\))?(?:\d+[.、]|[一二三四五六七八九十]+、)?")


def _compact(text: str) -> str:
    """统一正文符号，并移除 PDF 排版空白。"""
    return re.sub(r"\s+", "", normalize("NFKC", text).replace("−", "-"))


def _publication(day: date, timestamp: datetime | str | None) -> datetime | None:
    """仅日期时沿用正式目录的日终可见性。"""
    stamp = _stamp(timestamp)
    if stamp is None:
        return datetime.combine(day, time(23, 59, 59), tzinfo=BEIJING)
    return stamp if stamp.date() == day else None


def _notice_pages(url: str) -> tuple[list[str], str]:
    """通过正式披露接口读取公告原文并留存摘要。"""
    raw = disclosure_pdf(url)
    try:
        reader = PdfReader(BytesIO(raw))
        pages = [page.extract_text(extraction_mode="layout") for page in reader.pages[:20]]
    except (OSError, PdfReadError, ValueError) as exc:
        raise MarketReadError("quarter_revision_notice_invalid") from exc
    return pages, sha256(raw).hexdigest()


def _revision_rows(pages: list[str], symbol: str, periods: tuple[str, str]) -> tuple[dict[str, Any], int | None]:
    """识别对应合并利润表重述金额及明确披露的现金流不受影响说明。"""
    first_page = _compact(pages[0]) if pages else ""
    if not re.search(rf"证券代码:?{symbol[:6]}(?!\d)", first_page) or "会计差错更正" not in first_page:
        return {}, None
    headings = {
        period: re.compile(rf"对{period[:4]}年{_PERIOD_TEXT[period[5:]]}合并财务报表的影响$")
        for period in periods
    }
    changes: dict[str, dict[str, Any]] = {}
    period = ""
    in_statement = False
    has_columns = False
    scale = None
    cashflow_page = None
    for page, text in enumerate(pages, 1):
        compact_page = _compact(text)
        for clause in re.findall(r"会计差错更正[^。；]{0,180}不影响现金流量表(?:的)?列示", compact_page):
            if "合并" in clause and all(
                    period[:4] + "年" in clause and re.search(_PERIOD_TEXT[period[5:]], clause) for period in periods):
                cashflow_page = page
                break
        lines = [_compact(line) for line in text.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if _SECTION.match(line):
                period = next((key for key, expr in headings.items() if expr.search(line)), "")
                in_statement = has_columns = False
                if period:
                    changes.setdefault(period, {})
            elif period and _LINE_NUMBER.sub("", line) == "合并利润表":
                in_statement = True
                has_columns = False
                scale = None
            elif in_statement and line.startswith("单位:"):
                scale = _UNIT_SCALE.get(line.removeprefix("单位:").removeprefix("人民币"))
            elif in_statement and all(label in line for label in ("原列报金额", "调整金额", "重述后金额")):
                has_columns = True
            elif has_columns and scale is not None and len(numbers := list(_AMOUNT.finditer(line))) == 3:
                label = _LINE_NUMBER.sub("", line[:numbers[0].start()])
                if label in {"归属于母公司股东的", "归属于母公司所有者的",
                             "归属于母公司股东的净", "归属于母公司所有者的净"}:
                    continuation = "利润" if label.endswith("净") else "净利润"
                    if index + 1 < len(lines) and lines[index + 1] == continuation:
                        label += continuation
                if name := _LABELS.get(label):
                    before, adjustment, adjusted = [Decimal(number.group().replace(",", "")) for number in numbers]
                    if before + adjustment == adjusted:
                        value = {"current": format(adjusted * scale, "f"), "page": page}
                        existing = changes[period].setdefault(name, value)
                        if existing is not None and existing["current"] != value["current"]:
                            changes[period][name] = None
    return changes, cashflow_page


def _matched_evidence(proof: dict[str, Any], end_period: str, start_period: str,
                      end_metrics: dict[str, Any], start_metrics: dict[str, Any],
                      metrics: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    """金额须与两份已锁定报告的重述列逐项吻合。"""
    scopes = proof["changes"]
    if end_period not in scopes or start_period not in scopes:
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    url = proof["original_url"]
    for name in metrics:
        if name == "operating_cashflow" and (page := proof["cashflow_page"]):
            result[name] = [{"url": url, "page": page, "label": "更正公告确认现金流量表未调整"}]
            continue
        refs = []
        for period, facts in ((end_period, end_metrics), (start_period, start_metrics)):
            row = scopes[period].get(name)
            if not row or Decimal(row["current"]) != Decimal(facts[name]["current"]):
                break
            refs.append({"url": url, "page": row["page"], "label": f"{period}合并利润表重述后金额",
                         "current": row["current"]})
        if len(refs) == 2:
            result[name] = refs
    return result


def quarter_revision_evidence(end_filing: dict[str, Any], start_filing: dict[str, Any],
                              end_metrics: dict[str, Any], start_metrics: dict[str, Any],
                              cutoff: datetime, *, local_only: bool) -> dict[str, list[dict[str, Any]]]:
    """返回允许相减的指标及其更正凭据，缺少键时不计算该项。"""
    end_period, start_period = (filing["report_period"] for filing in (end_filing, start_filing))
    symbol = end_filing["symbol"]
    if (symbol != start_filing["symbol"] or end_period[:4] != start_period[:4]
            or (end_period[5:], start_period[5:]) not in {("06-30", "03-31"), ("12-31", "09-30")}):
        return {}
    days = tuple(date.fromisoformat(filing["date"]) for filing in (end_filing, start_filing))
    for day, filing in zip(days, (end_filing, start_filing), strict=True):
        available = _publication(day, filing.get("published_at"))
        if available is None or available > cutoff or filing.get("conflict"):
            return {}
    metrics = tuple(name for name, fact in end_metrics.items()
                    if name in start_metrics and fact.get("unit") == start_metrics[name].get("unit") == "元"
                    and fact.get("current") is not None and start_metrics[name].get("current") is not None)
    ending, opening = (filing.get("revision") for filing in (end_filing, start_filing))
    if ending in {None, "before"} and opening in {None, "before"}:
        return {name: [] for name in metrics}
    if not metrics or ending != "after" or opening != "after" or days[0] != days[1]:
        return {}

    start_key = _filing_key(start_filing)
    cached = _read_archived_report(end_filing, cutoff if local_only else None, kind=_NOTICE_KIND)
    if (cached and cached.get("schema") == _PROOF_SCHEMA and cached["start_key"] == start_key
            and datetime.fromisoformat(cached["published_at"]) <= cutoff):
        return _matched_evidence(cached, end_period, start_period, end_metrics, start_metrics, metrics)
    if local_only:
        return {}

    day = days[0]
    vendor = "szse" if end_filing.get("source") == "szse" else "cninfo"
    entries, complete = fetch_disclosures(vendor, symbol, day, day)
    if not complete:
        return {}
    matches = []
    for entry in entries:
        published = _publication(entry.disclosure_date, entry.published_at)
        if (entry.code != symbol or entry.disclosure_date != day or published is None or published > cutoff
                or not _NOTICE_TITLE.fullmatch(_compact(entry.title))):
            continue
        pages, digest = _notice_pages(entry.url)
        changes, cashflow_page = _revision_rows(pages, symbol, (end_period, start_period))
        proof = {"schema": _PROOF_SCHEMA, "start_key": start_key, "published_at": published.isoformat(),
                 "original_url": entry.url,
                 "document_hash": digest, "changes": changes, "cashflow_page": cashflow_page}
        if evidence := _matched_evidence(proof, end_period, start_period, end_metrics, start_metrics, metrics):
            matches.append((evidence, proof))
    if len(matches) != 1:
        return {}
    evidence, proof = matches[0]
    _save_evidence(end_filing, _NOTICE_KIND, proof)
    return evidence
