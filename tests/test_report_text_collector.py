"""研报摘要采集器契约测试（spec 89 §2.1 路线 A）

- `extract_report_text` 是**纯函数** → 用固定 HTML 覆盖正常/过短/风控/编码/标题回退
- `collect_report_text` 用假 client 覆盖 200 / 404 / 登录跳转 / 网络异常，**一律不抛**
- `collect_pending` 打真实测试库：验证增量跳过与 `INSERT IGNORE` 的幂等

真实网络可达性已由 Gate G3-A 探针证明（10/10），这里**不打外网**。
"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.unit

from client.services import report_text_collector as rtc

_BODY = "公司发布2026年半年度报告，报告期内实现营业收入同比增长，归母净利润同比提升。" * 6


def _html(body: str = _BODY, title: str = "贵州茅台2026Q2点评", h1: bool = True) -> str:
    head = f"<h1>{title}</h1>" if h1 else ""
    return (f"<html><head><title>{title}_东方财富网</title>"
            f'<meta property="article:published_time" content="2026-08-28 09:30:00">'
            f"</head><body>{head}"
            f'<div class="txtinfos"><div id="ctx-content">{body}</div></div>'
            f"</body></html>")


class _Resp:
    def __init__(self, status: int, content: bytes = b"", url: str = "https://x/y") -> None:
        self.status_code = status
        self.content = content
        self.url = url
        self.headers: dict = {}


class _Client:
    def __init__(self, resp=None, exc: Exception | None = None) -> None:
        self._resp, self._exc = resp, exc

    def get(self, *a, **k):
        if self._exc:
            raise self._exc
        return self._resp


# ══ extract_report_text（纯函数）══════════════════════════════════════

class TestExtract:
    def test_happy_path(self):
        got = rtc.extract_report_text(_html(), "https://data.eastmoney.com/report/info/A.html")
        assert got is not None
        assert got["url"].endswith("A.html")
        assert len(got["text"]) > rtc.MIN_TEXT_CHARS
        assert got["published_at"].startswith("2026-08-28")
        assert got["title"] == "贵州茅台2026Q2点评"

    def test_title_falls_back_to_title_tag_without_suffix(self):
        got = rtc.extract_report_text(_html(h1=False))
        assert got is not None
        assert got["title"] == "贵州茅台2026Q2点评"      # 去掉「_东方财富网」

    def test_too_short_is_failure(self):
        assert rtc.extract_report_text(_html(body="太短了。")) is None

    def test_empty_html_is_failure(self):
        assert rtc.extract_report_text("") is None

    @pytest.mark.parametrize("marker", ["访问过于频繁", "人机验证", "验证码", "Access Denied"])
    def test_risk_control_is_failure(self, marker):
        html = "<html><body><div id='ctx-content'>" + marker + _BODY + "</div></body></html>"
        assert rtc.extract_report_text(html) is None

    def test_gbk_encoded_page(self):
        raw = _html().encode("gb18030")
        got = rtc.extract_report_text(rtc.decode_html(raw))
        assert got is not None and len(got["text"]) > rtc.MIN_TEXT_CHARS

    def test_script_and_style_stripped(self):
        html = _html().replace("<body>", "<body><script>var a=1;</script><style>.a{}</style>")
        got = rtc.extract_report_text(html)
        assert got is not None
        assert "var a=1" not in got["text"] and ".a{}" not in got["text"]


# ══ collect_report_text（不抛）════════════════════════════════════════

class TestCollectOne:
    def test_success(self):
        got = rtc.collect_report_text("https://x/y", client=_Client(_Resp(200, _html().encode())))
        assert got and len(got["text"]) > rtc.MIN_TEXT_CHARS

    def test_non_200_returns_none(self):
        assert rtc.collect_report_text("https://x/y", client=_Client(_Resp(404))) is None

    def test_login_redirect_returns_none(self):
        resp = _Resp(200, _html().encode(), url="https://passport.eastmoney.com/login")
        assert rtc.collect_report_text("https://x/y", client=_Client(resp)) is None

    def test_network_error_returns_none_not_raise(self):
        assert rtc.collect_report_text("https://x/y",
                                       client=_Client(exc=OSError("reset"))) is None

    def test_empty_url(self):
        assert rtc.collect_report_text("") is None


# ══ content_hash ═════════════════════════════════════════════════════

class TestContentHash:
    def test_lowercase_hex_64(self):
        h = rtc.content_hash("贵州茅台")
        assert len(h) == 64 and h == h.lower()
        assert all(c in "0123456789abcdef" for c in h)

    def test_whitespace_insensitive(self):
        assert rtc.content_hash("  正文  ") == rtc.content_hash("正文")

    def test_different_text_different_hash(self):
        assert rtc.content_hash("A") != rtc.content_hash("B")


# ══ collect_pending（真实测试库）═════════════════════════════════════

class TestFailureMemory:
    """**没有这套记录，采集永远跑不完**（实测每个死链被重复请求 9 次）

    失败 URL 不写入 kb_document，若不记失败就永远留在待采池 —— 按此模式 12,000 的
    请求上限会在只试过约 8,800 个 URL 时耗尽，漏掉约 29% 可采研报。
    """

    @pytest.fixture()
    def row(self):
        from client.services.local_db import get_db

        db = get_db("live")
        db.execute_update(
            "CREATE TABLE IF NOT EXISTS trade_report_consensus ("
            "id INT AUTO_INCREMENT PRIMARY KEY, stock_code VARCHAR(20), broker VARCHAR(50), "
            "report_date DATE, rating VARCHAR(20), target_price DECIMAL(10,2), "
            "title VARCHAR(500), url VARCHAR(500)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        tag = uuid.uuid4().hex
        url = f"https://data.eastmoney.com/report/info/{tag}.html"
        rid = db.execute_insert(
            "INSERT INTO trade_report_consensus (stock_code, broker, report_date, rating, "
            "target_price, title, url) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("600519.SH", "某券商", "2026-08-28", "买入", 1.0, "死链测试", url))
        yield db, rid, url
        db.execute_update("DELETE FROM kb_collect_failure WHERE url = %s", (url,))
        db.execute_update("DELETE FROM kb_document WHERE url = %s", (url,))
        db.execute_update("DELETE FROM trade_report_consensus WHERE id = %s", (rid,))

    def _pending_hits(self, db, url: str) -> int:
        """该 URL 是否仍会被 `collect_pending` 选中（与 `_PENDING_SQL` 同一套条件）"""
        return int(db.execute(
            "SELECT COUNT(*) AS n FROM trade_report_consensus r "
            "LEFT JOIN kb_document d ON d.source_type='report' "
            "AND d.source_id = CAST(r.id AS CHAR) "
            "LEFT JOIN kb_collect_failure f ON f.url = r.url "
            "WHERE r.url = %s AND d.id IS NULL "
            "AND COALESCE(f.attempts, 0) < %s", (url, rtc.MAX_ATTEMPTS))[0]["n"])

    def test_failure_is_recorded_with_attempts(self, row):
        db, _, url = row
        stats = rtc.collect_pending(limit=500, db=db, fetcher=lambda u: None, sleep=0)
        assert stats["failed"] >= 1
        rec = db.execute("SELECT attempts, reason FROM kb_collect_failure WHERE url = %s",
                         (url,))
        assert rec and int(rec[0]["attempts"]) == 1
        assert rec[0]["reason"] == "no_text"

    def test_attempts_accumulate(self, row):
        db, _, url = row
        for _ in range(rtc.MAX_ATTEMPTS):
            rtc.collect_pending(limit=500, db=db, fetcher=lambda u: None, sleep=0)
        rec = db.execute("SELECT attempts FROM kb_collect_failure WHERE url = %s", (url,))
        assert int(rec[0]["attempts"]) == rtc.MAX_ATTEMPTS

    def test_excluded_after_max_attempts(self, row):
        db, _, url = row
        assert self._pending_hits(db, url) == 1, "未达上限时应仍待采"
        for _ in range(rtc.MAX_ATTEMPTS):
            rtc.collect_pending(limit=500, db=db, fetcher=lambda u: None, sleep=0)
        assert self._pending_hits(db, url) == 0, "达上限后必须从待采池排除"

    def test_excluded_url_not_returned_by_collect_pending(self, row):
        db, _, url = row
        for _ in range(rtc.MAX_ATTEMPTS):
            rtc.collect_pending(limit=500, db=db, fetcher=lambda u: None, sleep=0)
        calls: list[str] = []
        rtc.collect_pending(limit=500, db=db, fetcher=lambda u: calls.append(u), sleep=0)
        assert url not in calls, "被排除的死链不应再被请求"

    def test_transient_failure_can_still_succeed_within_limit(self, row):
        """上限是为了排除死链，不是一次失败就放弃：第 2 次成功仍能入库"""
        db, _, url = row
        rtc.collect_pending(limit=500, db=db, fetcher=lambda u: None, sleep=0)
        stats = rtc.collect_pending(
            limit=500, db=db, sleep=0,
            fetcher=lambda u: {"title": "t", "text": _BODY, "published_at": None, "url": u})
        assert stats["ok"] >= 1
        n = db.execute("SELECT COUNT(*) AS n FROM kb_document WHERE url = %s", (url,))[0]["n"]
        assert int(n) == 1

    def test_success_does_not_record_failure(self, row):
        db, _, url = row
        rtc.collect_pending(
            limit=500, db=db, sleep=0,
            fetcher=lambda u: {"title": "t", "text": _BODY, "published_at": None, "url": u})
        rec = db.execute("SELECT attempts FROM kb_collect_failure WHERE url = %s", (url,))
        assert not rec, "成功采集不应留失败记录"


class TestCollectPending:
    @pytest.fixture()
    def src(self):
        """在测试库造一条待采研报（源表可能不存在 → 建最小结构）"""
        from client.services.local_db import get_db

        db = get_db("live")
        db.execute_update(
            "CREATE TABLE IF NOT EXISTS trade_report_consensus ("
            "id INT AUTO_INCREMENT PRIMARY KEY, stock_code VARCHAR(20), broker VARCHAR(50), "
            "report_date DATE, rating VARCHAR(20), target_price DECIMAL(10,2), "
            "title VARCHAR(500), url VARCHAR(500)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        tag = uuid.uuid4().hex
        url = f"https://data.eastmoney.com/report/info/{tag}.html"
        rid = db.execute_insert(
            "INSERT INTO trade_report_consensus (stock_code, broker, report_date, rating, "
            "target_price, title, url) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("600519.SH", "某券商", "2026-08-28", "买入", 2000.0, "测试研报标题", url))
        yield db, rid, url, tag
        db.execute_update("DELETE FROM kb_document WHERE url = %s", (url,))
        db.execute_update("DELETE FROM trade_report_consensus WHERE id = %s", (rid,))

    def test_fetcher_injected_writes_document(self, src):
        db, rid, url, _ = src
        seen: list[str] = []

        def fake_fetch(u: str):
            seen.append(u)
            return {"title": "页面标题", "text": _BODY, "published_at": None, "url": u}

        stats = rtc.collect_pending(limit=50, db=db, fetcher=fake_fetch, sleep=0)
        assert url in seen
        assert stats["ok"] >= 1
        row = db.execute("SELECT source_type, source_id, title, char_len, content_hash, "
                         "text FROM kb_document WHERE url = %s", (url,))[0]
        assert row["source_type"] == "report"
        assert row["source_id"] == str(rid)
        assert row["char_len"] == len(_BODY)
        assert row["content_hash"] == rtc.content_hash(_BODY)
        assert row["text"] == _BODY                     # 正文必须落库（indexer 的输入）

    def test_index_receives_authorized_source_and_exact_cleanup(self, src: tuple) -> None:
        """采集保存实际 HTML 和清洗前后内容，索引可读取源快照和切片边界。"""
        import json
        from uuid import uuid4

        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage
        from client.services.rag import indexer
        from client.services.rag.embedding import FakeEmbedding
        from client.services.rag.vector_store import MySQLVectorStore

        db, rid, url, _ = src
        html = _html(f"  {_BODY}　 ")
        trace_id = uuid4().hex
        collector_trace = None
        doc_id = None
        run_id = None
        principal = evidence.default_principal()
        try:
            result = rtc.collect_pending(limit=50, db=db, sleep=0,
                                         fetcher=lambda target: rtc.collect_report_text(
                                             target, client=_Client(_Resp(200, html.encode(), url=target))))
            assert result["ok"] == 1
            [doc] = db.execute("SELECT id, text,meta_json FROM kb_document WHERE source_id=%s", (str(rid),))
            doc_id = doc["id"]
            source = json.loads(doc["meta_json"])["capture_source"]
            collector_trace = source["trace_id"]
            events = storage.event_page(principal, collector_trace, limit=100, after_seq=0)
            [fetch] = [event for event in events if event["payload_label"] == "report_source_html"]
            [extract] = [event for event in events if event["payload_label"] == "report_text_extraction"]
            assert storage.read_chunk(principal, collector_trace, fetch["payload_id"], 0)["text"] == html
            cleanup = json.loads(storage.read_chunk(principal, collector_trace, extract["payload_id"], 0)["text"])
            assert cleanup["before_cleanup"] != cleanup["after_cleanup"] == doc["text"]

            indexed = indexer.index_all(source_types=["report"], db=db, provider=FakeEmbedding(),
                                        store=MySQLVectorStore(db), trace_id=trace_id)
            run_id = indexed["run_id"]
            assert indexed["status"] == "finished"
            assert storage.read_trace(principal, trace_id)["index_run_id"] == run_id
            index_events = storage.event_page(principal, trace_id, limit=100, after_seq=0)
            [link] = [event for event in index_events if event["payload_label"] == "collected_document_source"]
            linked = storage.read_chunk(principal, trace_id, link["payload_id"], 0)
            assert linked["source_trace_id"] == collector_trace and linked["source_payload_id"] == source["payload_id"]
            [cut] = [event for event in index_events if event["payload_label"] == "actual_document_chunks"]
            chunks = json.loads(storage.read_chunk(principal, trace_id, cut["payload_id"], 0)["text"])
            assert [doc["text"][item["char_start"]:item["char_end"]] for item in chunks] == [item["text"] for item in chunks]
        finally:
            db.execute_update("DELETE FROM agent_trace_run WHERE trace_id=%s", (trace_id,))
            if collector_trace:
                db.execute_update("DELETE FROM agent_trace_run WHERE trace_id=%s", (collector_trace,))
            if doc_id is not None:
                db.execute_update("DELETE FROM kb_chunk WHERE doc_id=%s", (doc_id,))
            if run_id is not None:
                db.execute_update("DELETE FROM kb_index_run WHERE id=%s", (run_id,))

    def test_second_run_skips_already_collected(self, src):
        db, _, url, _ = src
        calls: list[str] = []

        def fake_fetch(u: str):
            calls.append(u)
            return {"title": "t", "text": _BODY, "published_at": None, "url": u}

        rtc.collect_pending(limit=50, db=db, fetcher=fake_fetch, sleep=0)
        calls.clear()
        stats = rtc.collect_pending(limit=50, db=db, fetcher=fake_fetch, sleep=0)
        assert url not in calls, "已入库的 URL 不应被重复采集"
        assert stats["requested"] == 0

    def test_fetch_failure_counted_not_raised(self, src):
        db, _, _, _ = src
        stats = rtc.collect_pending(limit=50, db=db, fetcher=lambda u: None, sleep=0)
        assert stats["failed"] >= 1 and stats["ok"] == 0

    def test_duplicate_content_is_ignored(self, src):
        """同源同正文只入库一次（(source_type, content_hash) 唯一键）"""
        db, _, url, _ = src
        stats1 = rtc.collect_pending(
            limit=50, db=db, sleep=0,
            fetcher=lambda u: {"title": "t", "text": _BODY, "published_at": None, "url": u})
        assert stats1["ok"] >= 1
        # 删掉 source_id 关联，让同一 URL 再次进入待采；内容哈希相同 → INSERT IGNORE 生效
        db.execute_update("UPDATE kb_document SET source_id = 'other' WHERE url = %s", (url,))
        stats2 = rtc.collect_pending(
            limit=50, db=db, sleep=0,
            fetcher=lambda u: {"title": "t", "text": _BODY, "published_at": None, "url": u})
        assert stats2["skipped"] >= 1 and stats2["ok"] == 0
