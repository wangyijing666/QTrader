"""研报摘要采集器（spec 89 §2.1 路线 A）

Gate G3-A 实测（2026-10-17，`demo/probe_report_text_feasibility.py`）结论：
`trade_report_consensus.url` 指向的东财研报页 **10/10 可采**、HTTP 200、
正文命中同一容器 **`#ctx-content`**、零风控、零登录跳转、摘要中位 **1,252** 字。

**⚠️ 拿到的是研报「摘要」，不是全文**：`pdf.dfcfw.com` 的 PDF 链接返回
`content-type: application/pdf` 但实收 986 字节的 `<script>` 混淆反爬挑战
（首字节非 `%PDF`，`demo/_probe_report_pdf_check.py` 实测）。要全文需 headless
解 JS 挑战，**本 Phase 不做**。因此对外表述只能是「研报摘要/观点知识库」。

对齐项目既有立场：**失败降级不抛**（`collect_*` 失败返回 `None` / 计入 `failed` 并打 warning），
调用方按需重试，不阻断整批采集。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Callable

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEFAULT_TIMEOUT = 15
REQ_INTERVAL = 0.5          # 限速，避免把对方打急
MIN_TEXT_CHARS = 200        # 低于此长度视为抽取失败
# 同一 URL 允许失败几次后从待采池排除。
# **为什么必须有这个上限**：失败 URL 不写入 kb_document，若不记录失败就会永远留在
# 待采池、每轮重复请求（实测每个死链已被请求 9 次）。实测**去重死链率 0.46%**
# （≈57 个），按旧 cap=12,000 推演，24 轮只能试到约 11,389 个去重 URL →
# **漏掉约 1,030 篇可采研报（8.3%）**，且进程会自行退出、待采数永远回不到 0。
# 取 3 是兼顾「瞬时网络抖动要重试」（实测确有 ConnectTimeout）与「死链要尽快退出」。
#
# ⚠️ 口径提醒：不要用「请求级失败率」评估影响 —— 旧 run 的 2.5%（100/4000）里有 77 次
# 是对同一批 23 个死链的重复请求，被放大了约 4 倍。评估总量损失必须用**去重**口径。
MAX_ATTEMPTS = 3

# 正文容器：实测 `#ctx-content` 10/10 命中，其余为兜底
BODY_SELECTORS = ("#ctx-content", ".ctx-content", ".txtinfos", ".report-content",
                  ".article-body", "article")
RISK_RE = re.compile(
    r"验证码|人机验证|安全验证|访问过于频繁|访问频繁|请登录后|登录后查看|"
    r"captcha|Access Denied|Forbidden|blocked", re.I)
LOGIN_HINTS = ("login", "passport", "signin", "/sso/", "reg.eastmoney")


def decode_html(raw: bytes) -> str:
    """东财页面有 UTF-8 也有 GBK，按顺序兜底（不要用 `resp.text` 赌编码）"""
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean(text: str) -> str:
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def extract_report_text(html: str, url: str = "") -> dict | None:
    """从东财研报页 HTML 抽 `{title, text, published_at, url}`；抽取失败返回 `None`

    **纯函数**（不碰网络），便于用固定 HTML 做单元测试。
    """
    if not html or RISK_RE.search(html[:20000]):
        observe.record("rag.collect.extract.rejected", data={"reason": "empty_page" if not html else "access_page"})
        return None
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    title = ""
    h1 = soup.find("h1")
    if h1 is not None:
        title = _clean(h1.get_text(" "))
    if not title and soup.title is not None:
        title = _clean(soup.title.get_text(" "))
    title = re.sub(r"[_\-|]\s*(东方财富网|东方财富|数据中心).*$", "", title).strip()

    for tag in soup(["script", "style", "noscript", "iframe", "nav", "footer", "header"]):
        tag.decompose()
    text = raw_text = ""
    selector = None
    for sel in BODY_SELECTORS:
        node = soup.select_one(sel)
        if node is None:
            continue
        raw = node.get_text("\n")
        cand = _clean(raw)
        if len(cand) > len(text):
            text = cand
            raw_text = raw
            selector = sel
        if len(text) >= MIN_TEXT_CHARS:      # 命中足够的就停，别继续覆盖
            break

    observe.record("rag.collect.extract.selected", {"before_cleanup": raw_text, "after_cleanup": text},
                   label="report_text_extraction", data={"selector": selector, "rule": "report_html.v1",
                                                         "content_kind": "report_abstract"})
    if len(text) < MIN_TEXT_CHARS:
        observe.record("rag.collect.extract.rejected", data={"reason": "short_body", "actual_chars": len(text),
                                                             "minimum_chars": MIN_TEXT_CHARS})
        logger.warning("[report] 抽取正文过短(%d 字)，判为失败: %s", len(text), url)
        return None

    published = None
    meta = soup.find("meta", attrs={"name": "weibo: article:create_at"}) or \
        soup.find("meta", attrs={"property": "article:published_time"})
    if meta is not None and meta.get("content"):
        published = str(meta["content"]).strip()[:19]
    return {"title": title, "text": text, "published_at": published, "url": url}


def collect_report_text(url: str, timeout: int = DEFAULT_TIMEOUT,
                        *, client: Any = None) -> dict | None:
    """采集单篇研报摘要；任何失败都返回 `None` 并 warning（**不抛**）"""
    if not url:
        return None
    import httpx

    with observe.span("rag_collection", "fetch_report", inputs={"url": url, "method": "GET", "timeout": timeout},
                      label="report_fetch_request") as fetch:
        try:
            get = client.get if client is not None else httpx.get
            resp = get(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                       timeout=timeout, follow_redirects=True)
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 源站网络异常按采集失败处理
            logger.warning("[report] 请求失败 %s: %s", url, type(e).__name__)
            if fetch is not None:
                fetch.finish(status="failed", error_code=type(e).__name__, response_presence="none")
            return None

        html = decode_html(resp.content)
        source_ref = observe.record("rag.collect.fetched", html, label="report_source_html",
                                    data={"status": resp.status_code, "url": str(resp.url),
                                          "received_bytes": len(resp.content),
                                          "source_bytes_sha256": hashlib.sha256(resp.content).hexdigest()})
        if resp.status_code != 200:
            logger.warning("[report] HTTP %s: %s", resp.status_code, url)
            if fetch is not None:
                fetch.finish(status="failed", error_code="http_status", response_presence="complete",
                             data={"source_payload_id": source_ref})
            return None
        if any(h in str(resp.url).lower() for h in LOGIN_HINTS):
            logger.warning("[report] 被重定向到登录页: %s", url)
            if fetch is not None:
                fetch.finish(status="failed", error_code="login_redirect", response_presence="complete",
                             data={"source_payload_id": source_ref})
            return None
        picked = extract_report_text(html, url)
        if fetch is not None:
            if picked is None:
                fetch.finish(status="failed", error_code="extraction_rejected", response_presence="complete",
                             data={"source_payload_id": source_ref})
            else:
                fetch.finish(picked, label="report_extracted_text", response_presence="complete",
                             data={"source_payload_id": source_ref, "content_kind": "report_abstract"})
        return picked


def content_hash(text: str) -> str:
    """`kb_document.content_hash`：SHA-256 小写十六进制（去首尾空白后计算）"""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


# ══ 批量入库 ═════════════════════════════════════════════════════════

_PENDING_SQL = (
    "SELECT r.id, r.url, r.stock_code, r.title, r.broker, r.rating, r.target_price, "
    "r.report_date FROM trade_report_consensus r "
    "LEFT JOIN kb_document d ON d.source_type = 'report' "
    "AND d.source_id = CAST(r.id AS CHAR) "
    "LEFT JOIN kb_collect_failure f ON f.url = r.url "
    "WHERE r.url IS NOT NULL AND r.url <> '' AND d.id IS NULL "
    "AND COALESCE(f.attempts, 0) < %s "
    "{since} ORDER BY r.report_date DESC, r.id DESC LIMIT %s")


def _record_failure(db: Any, url: str, source_id: Any, reason: str) -> None:
    """记一次采集失败（attempts 累加）；达 `MAX_ATTEMPTS` 后不再进入待采池"""
    try:
        db.execute_update(
            "INSERT INTO kb_collect_failure (url, source_id, attempts, reason) "
            "VALUES (%s, %s, 1, %s) "
            "ON DUPLICATE KEY UPDATE attempts = attempts + 1, "
            "reason = VALUES(reason), source_id = VALUES(source_id)",
            (url[:500], str(source_id)[:64], reason[:64]))
    except Exception as e:  # noqa: BLE001 — 记失败不该反向影响采集主流程
        logger.warning("[report] 记录失败信息出错（忽略）: %s: %s", type(e).__name__, e)


def collect_pending(limit: int = 100, since: str | None = None, *,
                    db: Any = None, fetcher: Callable[[str], dict | None] | None = None,
                    sleep: float = REQ_INTERVAL, progress_cb: Callable[[dict], None] | None = None,
                    cancel_event: Any = None) -> dict:
    """批量采集「尚未入库」的研报摘要，写入 `kb_document`（`source_type='report'`）

    返回 `{"requested", "ok", "failed", "skipped"}`。
    `fetcher` 可注入（测试用），默认即 `collect_report_text`。
    """
    from client.services.local_db import get_db

    db = db or get_db("live")
    origin = observe.current_run()
    with observe.execution("rag.collect_reports", origin_trace_id=origin.trace_id if origin else None) as run:
        return _collect_pending(run, db, fetcher or collect_report_text, limit, since, sleep, progress_cb, cancel_event)


def _collect_pending(
    run: observe.Execution, db: Any, fetch: Callable[[str], dict | None], limit: int, since: str | None,
    interval: float, progress_cb: Callable[[dict], None] | None, cancel_event: Any,
) -> dict[str, int]:
    """按现有采集顺序保存实际候选、正文和数据库回执。"""
    since_sql = "AND r.report_date >= %s " if since else ""
    params: tuple[Any, ...] = ((MAX_ATTEMPTS,) + ((since,) if since else ())
                               + (int(limit),))
    observe.record("rag.collect.request", {"limit": limit, "since": since, "max_attempts": MAX_ATTEMPTS},
                   label="report_collection_query")
    rows = db.execute(_PENDING_SQL.format(since=since_sql), params)
    observe.record("rag.collect.candidates", rows, label="report_collection_candidates")

    stats = {"requested": len(rows), "ok": 0, "failed": 0, "skipped": 0}
    cancelled = False
    for i, row in enumerate(rows, 1):
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            logger.info("[report] 采集被取消，已完成 %d/%d", i - 1, len(rows))
            observe.record("rag.collect.cancelled", data={"started_count": i - 1, "candidate_count": len(rows)})
            cancelled = True
            break
        with observe.span("rag_collection", "collect_document", inputs=row, label="report_source_metadata") as document:
            assert document is not None
            picked = fetch(row["url"])
            if not picked or not picked.get("text"):
                stats["failed"] += 1
                document.record("rag.collect.failure", data={"source_id": str(row["id"]), "reason": "no_text"})
                _record_failure(db, row["url"], row.get("id"), "no_text")
                document.finish(status="failed", error_code="no_text")
                continue
            affected = _write_document(run, document, db, row, picked)
        if affected:
            stats["ok"] += 1
        else:
            stats["skipped"] += 1        # content_hash 撞车（同源同正文只入库一次）
        if progress_cb is not None and (i % 10 == 0 or i == len(rows)):
            progress_cb(dict(stats, done=i, total=len(rows)))
        if interval:
            time.sleep(interval)
    observe.record("rag.collect.completed", data=stats)
    if cancelled:
        run.finish(status="cancelled", outcome="partial" if stats["ok"] else "no_data")
    elif stats["failed"] and not stats["ok"]:
        run.finish(status="failed", outcome="failed", error_code="reports_unavailable")
    elif stats["failed"]:
        run.finish(outcome="partial")
    else:
        run.finish(outcome="completed" if rows else "no_data")
    logger.info("[report] 采集完成: %s", stats)
    return stats


def _write_document(
    run: observe.Execution, node: observe.Span, db: Any, row: dict[str, Any], picked: dict[str, Any],
) -> int:
    """保存原业务去重的写入结果，并为后续索引保留本次正文来源。"""
    from client.services.db_pool import rows_as_dicts

    text = picked["text"]
    version = hashlib.sha256(text.encode("utf-8")).hexdigest()
    fields = {
        "source_id": str(row["id"]), "stock_code": row.get("stock_code"),
        "title": (row.get("title") or picked.get("title") or "")[:500], "text": text,
        "published_at": picked.get("published_at") or row.get("report_date"), "url": row["url"],
    }
    payload_id = node.record("rag.collect.document.ready", fields, label="collected_report_document",
                             data={"content_kind": "report_abstract", "document_hash": version})
    meta = {"broker": row.get("broker"), "rating": row.get("rating"),
            "target_price": float(row["target_price"]) if row.get("target_price") is not None else None,
            "capture_source": {"trace_id": run.trace_id, "payload_id": payload_id,
                               "document_hash": version, "content_kind": "report_abstract"}}
    digest = content_hash(text)
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            affected = int(cur.execute(
                "INSERT IGNORE INTO kb_document (source_type, source_id, stock_code, title, "
                "text, published_at, url, meta_json, content_hash, char_len) "
                "VALUES ('report', %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (*fields.values(), json.dumps(meta, ensure_ascii=False), digest, len(text)),
            ))
            cur.execute(
                "SELECT id AS doc_id, source_id, content_hash, stock_code, title, published_at, url, "
                "char_len, SHA2(text,256) AS text_sha256 FROM kb_document "
                "WHERE source_type='report' AND content_hash=%s", (digest,),
            )
            [receipt] = rows_as_dicts(cur)
        try:
            conn.commit()
        except Exception:
            if affected:
                node.note_effect(status="unknown", operation="rag.collect.write", doc_id=receipt["doc_id"])
            raise
    finally:
        conn.close()
    try:
        node.finish(receipt, label="collected_document_receipt",
                    data={"doc_id": receipt["doc_id"], "document_hash": version, "document_payload_id": payload_id,
                          "effect_status": "committed" if affected else "deduplicated"})
    except observe.EvidenceError:
        if affected:
            node.note_effect(status="committed", operation="rag.collect.write", doc_id=receipt["doc_id"])
        raise
    return affected
