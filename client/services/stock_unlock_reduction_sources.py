"""个股解禁与减持的正式公告目录、同版正文及归档读写。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import re
from typing import Any

import httpx

from client.services.company_event_contract import EventDocument, EventRead
from client.services.company_event_sources import (
    _A_SHARES, _ARCHIVE_ERRORS, _FOREIGN, _PDF_POOL, _DocKey, _attempt, _catalog, _covered, _download,
    _identity, _now, _read_archive, _stamp, _title, _use_archive, _visible, _write_archive,
)
from client.services.market_disclosure_sources import Disclosure, _date
from client.services.market_read_budget import (
    MarketReadError, check_public_rate_limit, read_public_capability, require_public_ready,
)

_UNLOCK = re.compile(
    r"解除(?:股份)?限售|限售(?:股份|股|期).{0,16}(?:上市|流通)|上市流通.{0,12}限售|"
    r"股份锁定|锁定期(?:安排|届满|延长)|(?:向特定对象发行|非公开发行|首次公开发行|配售).{0,32}上市公告书"
)
_REDUCTION = re.compile(
    r"减持(?:股份|股票|计划|数量|时间|提示|情况|期限|届满|结果|进展|实施|承诺)|"
    r"(?:股东|董监高|董事|监事|高级管理人员|股份).{0,22}减持|"
    r"股东.{0,30}权益变动.{0,18}(?:刻度|整数倍|[15]%)"
)
_IGNORE = re.compile(
    r"核查意见|法律意见书|保荐(?:书|工作报告)|股权激励|限制性股票|员工持股计划|股票期权|"
    r"回购(?:专用)?账户|前(?:十|10)(?:名|大)股东"
)
_PATTERNS = {"unlock": _UNLOCK, "reduction": _REDUCTION}
_ISSUER_PREFIX = re.compile(
    r"^[\u3400-\u9fffA-Z0-9()]{2,45}?有限公司(?=关于|20\d{2}|首次公开|向特定对象|非公开|简式|详式)"
)
_ANNOUNCEMENT_NUMBER = re.compile(r"公告编号:?([12]\d{3}[-－—]\d{2,5})(?!\d)")
_LEAD_QUERIES = {
    "unlock": ("RPT_LIFT_STAGE", "FREE_DATE", "FREE_SHARES_TYPE", "解禁日期",
               "https://data.eastmoney.com/dxf/q/{code}.html"),
    "reduction": ("RPT_SHARE_HOLDER_INCREASE", "NOTICE_DATE", "HOLDER_NAME", "第三方公告日期",
                  "https://data.eastmoney.com/stockcalendar/{code}.html"),
}
_FilingKey = tuple[str, date, str]
_Receipt = dict[str, Any]


@dataclass(frozen=True)
class ShareRead(EventRead):
    """正文缺失时同时返回已经核实公开时点的目录条目。"""

    notices: tuple[Disclosure, ...] = ()
    leads: tuple[dict[str, str], ...] = ()


def _topics(article: Disclosure) -> set[str]:
    title = _title(article.title)
    if _IGNORE.search(title) or (_FOREIGN.search(title) and not _A_SHARES.search(title)):
        return set()
    return {topic for topic, pattern in _PATTERNS.items() if pattern.search(title)}


def _filing(article: Disclosure) -> _FilingKey:
    return article.code, article.disclosure_date, _ISSUER_PREFIX.sub("", _title(article.title))


def _formal_heading(doc: EventDocument) -> tuple[bool, str | None]:
    heading = _title(doc.pages[0])[:1500]
    number = _ANNOUNCEMENT_NUMBER.search(heading)
    formal = re.sub(r"[－—]", "-", number[1]) if number else None
    return _filing(doc.article)[2] in heading, formal


def _fetch_share_leads(topic: str, code: str) -> list[dict[str, Any]]:
    """有缺口时查询 AkShare 使用的单股解禁批次或东财单股减持线索。"""
    report, day_key, name_key, _, _ = _LEAD_QUERIES[topic]
    direction = ',DIRECTION' if topic == "reduction" else ""
    selector = '(DIRECTION="减持")' if direction else ""
    query = {
        "reportName": report, "sortColumns": day_key, "sortTypes": "-1", "pageSize": 20, "pageNumber": 1,
        "columns": f"SECURITY_CODE,{day_key},{name_key}{direction}",
        "filter": f'(SECURITY_CODE="{code}"){selector}', "source": "WEB", "client": "WEB",
    }

    def fetch() -> list[dict[str, Any]]:
        require_public_ready("eastmoney")
        try:
            response = httpx.get("https://datacenter-web.eastmoney.com/api/data/v1/get", params=query, timeout=3.0)
            check_public_rate_limit("eastmoney", response.status_code, response.headers.get("Retry-After", ""))
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as error:
            raise MarketReadError("source_unavailable") from error
        except ValueError as error:
            raise MarketReadError("source_payload_invalid") from error
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise MarketReadError("source_payload_invalid")
        result = payload.get("result")
        data = result.get("data") if isinstance(result, dict) else []
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise MarketReadError("source_payload_invalid")
        return data

    return read_public_capability("eastmoney", f"share_{topic}_leads", fetch)


def _share_leads(topic: str, symbol: str, since: date, cutoff: datetime, attempts: list[_Receipt]
                 ) -> list[dict[str, str]]:
    _, day_key, name_key, basis, link = _LEAD_QUERIES[topic]
    code = symbol[:6]
    try:
        rows = _fetch_share_leads(topic, code)
    except MarketReadError as error:
        attempts.append(_attempt("eastmoney", "lead", "failed", reason=error.reason, topic=topic))
        return []
    leads = []
    for row in rows:
        day, name = _date(row.get(day_key)), row.get(name_key)
        if (row.get("SECURITY_CODE") != code or not day or not since <= day <= cutoff.date()
                or not isinstance(name, str) or not name.strip() or _IGNORE.search(name)
                or (topic == "reduction" and row.get("DIRECTION") != "减持")):
            continue
        leads.append({
            "topic": topic, "source": "eastmoney", "url": link.format(code=code), "date": day.isoformat(),
            "date_basis": basis, "name": name.strip()[:180], "verification": "unverified",
        })
    attempts.append(_attempt("eastmoney", "lead", "ok", topic=topic, matches=len(leads)))
    return leads


def _catalog_window(symbol: str, topics: set[str], since: date, cutoff: datetime, explicit: bool,
                    until: date, exchange: str, coverage: list[_Receipt], attempts: list[_Receipt]
                    ) -> list[Disclosure]:
    """取按股筛选的目录，主目录缺页或缺请求类目时补查正式交易所。"""
    main, complete = _catalog("cninfo", symbol, since, until, cutoff, attempts, coverage)
    alternate, covered = [], False
    main_topics = {topic for article in main if _visible(article, since, cutoff, explicit) for topic in _topics(article)}
    if not complete or topics - main_topics:
        alternate, covered = _catalog(exchange, symbol, since, until, cutoff, attempts, coverage)
    elif explicit and until == cutoff.date() and cutoff.time() != time.max and any(
        article.disclosure_date == until and (not article.published_at or article.published_at.time() == time.min)
        and topics & _topics(article) for article in main
    ):
        alternate, _ = _catalog(exchange, symbol, until, until, cutoff, attempts, coverage)
    if not (complete or covered) and since < until and max(len(main), len(alternate)) >= 300:
        middle = since + (until - since) // 2
        return (
            _catalog_window(symbol, topics, since, cutoff, explicit, middle, exchange, coverage, attempts)
            + _catalog_window(symbol, topics, middle + timedelta(days=1), cutoff, explicit, until, exchange,
                              coverage, attempts)
        )
    return [*main, *alternate]


def _same_edition(article: Disclosure, exchange: str, primary: list[Disclosure], alternatives: list[Disclosure],
                  since: date, cutoff: datetime, explicit: bool, coverage: list[_Receipt], attempts: list[_Receipt]
                  ) -> Disclosure | None:
    """要求主备索引中的同一报送均唯一，目录时间先于正文下载校验。"""
    day = article.disclosure_date
    filing = _filing(article)
    scope = min(cutoff, datetime.combine(day, time.max, cutoff.tzinfo))
    for source, rows in ((article.source, primary), (exchange, alternatives)):
        source_coverage = [entry for entry in coverage if entry["source"] == source]
        if not _covered(day, scope, source_coverage):
            found, complete = _catalog(source, article.code, day, day, cutoff, attempts, None)
            if not complete:
                return None
            rows = found
        matches = {row.upstream_id: row for row in rows
                   if _visible(row, since, cutoff, explicit) and _filing(row) == filing}
        if len(matches) != 1 or (source == article.source and article.upstream_id not in matches):
            return None
        if source == exchange:
            return next(iter(matches.values()))
    return None


def _use_same_edition(article: Disclosure, alternate: Disclosure, expected: set[str],
                      archived: EventDocument | None, attempts: list[_Receipt]) -> tuple[EventDocument | None, bool]:
    shared_id = article.upstream_id == alternate.upstream_id
    document, receipt, _ = _download(
        replace(alternate, published_at=article.published_at or alternate.published_at),
        expected, "hash_match" if expected else "catalog_match",
        expected_pages=archived.pages if archived and expected == {archived.document_hash} else (),
    )
    receipt.update(matched_against=article.source, matched_upstream_id=article.upstream_id, matched_url=article.url)
    if document:
        heading_matches, number = _formal_heading(document)
        if not expected and not shared_id and not (heading_matches and number):
            receipt.update(status="failed", reason="disclosure_formal_edition_unverified")
            document = None
        else:
            receipt.update(
                announcement_number=number,
                match_basis="official_filing_id" if shared_id else "unique_official_filing",
                expected_document_hashes=sorted(expected),
            )
    attempts.append(receipt)
    return document, receipt.get("reason") in {"disclosure_pdf_hash_conflict", "disclosure_formal_edition_unverified"}


def _stored_copy(article: Disclosure, candidates: list[EventDocument],
                 hashes: dict[_DocKey, set[str]]) -> EventDocument | None:
    direct = [doc for doc in candidates if _identity(doc.article) == _identity(article)]
    same_id = direct or [doc for doc in candidates if doc.article.upstream_id == article.upstream_id]
    choices = same_id or [doc for doc in candidates if _formal_heading(doc)[0] and _formal_heading(doc)[1]]
    versions = {doc.document_hash for doc in choices}
    if len(versions) == 1 and all(hashes.get(_identity(doc.article), versions) == versions for doc in choices):
        return choices[0]
    return None


def _use_stored(doc: EventDocument, attempts: list[_Receipt]) -> EventDocument:
    kept = _use_archive(doc, attempts)
    attempts[-1].update(original_source=doc.article.source, url=doc.article.url)
    return kept


def read_share_documents(symbol: str, topics: tuple[str, ...], since: date, cutoff: datetime, *,
                         local_only: bool, explicit_cutoff: bool) -> ShareRead:
    """只按标的、主题和公开截止取正式公告，回执保留覆盖和所用原文。"""
    selected = set(topics)
    cutoff = min(_stamp(cutoff), _now())
    if not selected or selected.difference(_PATTERNS):
        raise ValueError("解禁与减持公告主题无效")
    if not re.fullmatch(r"\d{6}\.(?:SH|SZ)", symbol) or since > cutoff.date():
        raise ValueError("公告证券或检索区间无效")

    attempts: list[_Receipt] = []
    held_at = cutoff if local_only and explicit_cutoff else _now()
    stored: dict[_FilingKey, list[EventDocument]] = defaultdict(list)
    archive_coverage: dict[str, list[_Receipt]] = {topic: [] for topic in dict.fromkeys(topics)}
    known_hashes: dict[_DocKey, set[str]] = defaultdict(set)
    for topic in archive_coverage:
        try:
            documents, receipts, hashes = _read_archive(symbol, topic, False, since, cutoff, held_at,
                                                        local_only, explicit_cutoff)
        except _ARCHIVE_ERRORS:
            attempts.append(_attempt("archive", "read", "failed", topic=topic, reason="disclosure_archive_unavailable"))
            continue
        archive_coverage[topic] = [entry | {"topic": topic} for entry in receipts]
        for key, values in hashes.items():
            known_hashes[key].update(values)
        for doc in documents:
            if doc.read_at <= held_at and _visible(doc.article, since, cutoff, explicit_cutoff) and selected & _topics(doc.article):
                stored[_filing(doc.article)].append(doc)

    current: list[_Receipt] = []
    exchange = "sse" if symbol.endswith(".SH") else "szse"
    rows = [] if local_only else _catalog_window(
        symbol, selected, since, cutoff, explicit_cutoff, cutoff.date(), exchange, current, attempts,
    )
    online: dict[_FilingKey, list[Disclosure]] = defaultdict(list)
    for article in dict.fromkeys(rows):
        if _visible(article, since, cutoff, explicit_cutoff) and selected & _topics(article):
            online[_filing(article)].append(article)
    live: list[Disclosure] = []
    archive_only: list[Disclosure] = []
    for group in online.values():
        primary = [a for a in group if a.source == "cninfo"]
        live.extend(primary or group)
    for key in stored.keys() - online.keys():
        archive_only.extend(dict.fromkeys(doc.article for doc in stored[key]))
    live.sort(key=lambda a: (a.disclosure_date, a.upstream_id))
    archive_only.sort(key=lambda a: (a.disclosure_date, a.upstream_id))
    outcomes: dict[str, EventDocument] = {}
    failed_dates: dict[str, set[date]] = defaultdict(set)

    def read_pdf(article: Disclosure) -> tuple[EventDocument | None, _Receipt, str | None]:
        expected = known_hashes.get(_identity(article), set())
        return _download(article, expected)

    for article, (document, attempt, digest) in zip(live, _PDF_POOL.map(read_pdf, live)):
        attempts.append(attempt | {"title": article.title, "disclosure_date": article.disclosure_date.isoformat()})
        conflict = attempt.get("reason") == "disclosure_pdf_hash_conflict"
        if document is None and not conflict:
            copy = _stored_copy(article, stored.get(_filing(article), []), known_hashes)
            if article.source == "cninfo":
                group = online[_filing(article)]
                alternate = _same_edition(
                    article, exchange, [a for a in group if a.source == article.source],
                    [a for a in group if a.source == exchange], since, cutoff, explicit_cutoff, current, attempts,
                )
                if alternate:
                    expected = set(known_hashes.get(_identity(article), ()))
                    expected.update(known_hashes.get(_identity(alternate), ()))
                    if copy:
                        expected.add(copy.document_hash)
                    if digest:
                        expected.add(digest)
                    document, conflict = _use_same_edition(article, alternate, expected, copy, attempts)
                else:
                    attempts.append(_attempt(exchange, "pdf", "skipped", matched_upstream_id=article.upstream_id,
                                             reason="disclosure_catalog_no_exact_match"))
            if document is None and not conflict and copy and (digest is None or digest == copy.document_hash):
                document = _use_stored(copy, attempts)
        if document:
            outcomes.setdefault(document.document_hash, document)
        else:
            for topic in selected & _topics(article):
                failed_dates[topic].add(article.disclosure_date)

    for article in archive_only:
        copy = _stored_copy(article, stored[_filing(article)], known_hashes)
        if copy:
            if copy.document_hash not in outcomes:
                outcomes[copy.document_hash] = _use_stored(copy, attempts)
        else:
            attempts.append(_attempt("archive", "pdf", "failed", upstream_id=article.upstream_id,
                                     reason="disclosure_pdf_hash_conflict"))
            for topic in selected & _topics(article):
                failed_dates[topic].add(article.disclosure_date)

    complete = True
    leads = []
    for topic, saved_coverage in archive_coverage.items():
        failed = failed_dates[topic]
        covered = not failed and _covered(since, cutoff, [*current, *saved_coverage])
        complete &= covered
        if local_only:
            continue
        if not covered and not explicit_cutoff:
            leads.extend(_share_leads(topic, symbol, since, cutoff, attempts))
        verified = [row for row in current if row["complete"] and not any(
            row["from"] <= day.isoformat() <= row["to"] for day in failed
        )]
        docs = [doc for doc in outcomes.values()
                if not doc.verification.startswith("archived:") and topic in _topics(doc.article)]
        try:
            _write_archive(symbol, topic, False, docs, verified)
        except _ARCHIVE_ERRORS:
            attempts.append(_attempt("archive", "write", "failed", topic=topic, reason="disclosure_archive_unavailable"))
    if local_only:
        attempts.append(_attempt("archive", "read", "ok" if complete else "partial", matches=len(outcomes)))
    return ShareRead(tuple(outcomes.values()),
                     tuple([*current, *(entry for receipts in archive_coverage.values() for entry in receipts)]),
                     tuple(attempts), complete, tuple([*live, *archive_only]), tuple(leads))
