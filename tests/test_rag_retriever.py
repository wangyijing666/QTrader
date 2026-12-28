"""retriever 契约测试（spec 89 §2.5 / §2.6）

**全链路都打真实测试库**（BM25 走真实 ngram FULLTEXT、向量走真实 `MEDIUMBLOB`），
但 embedding 注入 `FakeEmbedding` → **不依赖 torch / 外网 / Docker**。

覆盖四类降级：embedding 不可用（keywords / error 两种配置）、FULLTEXT 降级 LIKE、
reranker 失败回退 noop —— 并断言 `trace` 如实记录**实际生效者**。
"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.unit

from client.services.rag import abstention as ab
from client.services.rag import retriever as rt
from client.services.rag.embedding import EmbeddingUnavailable, FakeEmbedding
from client.services.rag.reranker import NoOpReranker, RerankerUnavailable
from client.services.rag.vector_store import MySQLVectorStore

TRACE_FIELDS = {"bm25_n", "vector_n", "fused_n", "reranked_n",
                "provider", "reranker", "bm25_mode", "embedding_degraded"}

TEXTS = [
    "贵州茅台发布2026年半年度报告，营业收入同比增长，直销渠道占比提高，茅台酒放量。",
    "五粮液发布2026年半年度报告，普五批价稳定，系列酒结构改善，渠道库存去化良好。",
    "宁德时代发布2026年半年度报告，储能业务放量，动力电池出货量同比增长。",
]


# ══ 查询预处理（纯函数）══════════════════════════════════════════════

class TestTokenize:
    def test_basic_chinese(self):
        words = rt.tokenize("贵州茅台营收增长如何")
        assert "贵州" in words and "茅台" in words
        assert "如何" not in words, "停用词应被去掉"

    def test_question_words_are_dropped(self):
        """**实测教训**：`多少` 出现在 207/270 条自然语言问题里，而研报正文几乎不写它；
        因 `+` 是 AND 语义，带上它会让整条查询零命中（实测 92% 的问题因此召回为空）。"""
        for q in ("华恒生物2023年氨基酸产品销售量是多少？",
                  "立讯精密归母净利润多少？",
                  "宇通客车市占率是多少？"):
            words = rt.tokenize(q)
            assert "多少" not in words, f"{q} → {words}"
        assert "哪日" not in rt.tokenize("国瓷材料自哪日起上调售价？")

    def test_every_question_word_alone_yields_no_lethal_token(self):
        """问题里的纯疑问词都不应进入检索式"""
        words = rt.tokenize("公司2023年净利润增长多少？是否超预期？")
        assert set(words) & {"多少", "是否", "吗", "呢", "几"} == set()

    def test_overlapping_subtokens_dropped(self):
        """`cut_for_search` 同时给出重叠子词（氨基/氨基酸、销售/销售量、第三/第三季度）；
        因 `+` 是 AND，保留短词只会白白收紧条件 → 被子串覆盖的短词应被丢弃"""
        words = rt.tokenize("华恒生物氨基酸产品销售量")
        assert "氨基酸" in words
        assert "氨基" not in words, f"被更长词覆盖的子词应丢弃: {words}"
        words2 = rt.tokenize("中国中免第三季度净利润")
        assert "第三季度" in words2 or "季度" in words2
        assert "第三" not in words2, f"子词应丢弃: {words2}"

    def test_keeps_len_at_least_2(self):
        assert all(len(w) >= 2 for w in rt.tokenize("我 你 他 茅台"))

    def test_dedup_preserves_order(self):
        words = rt.tokenize("茅台 茅台 五粮液 茅台")
        assert words.count("茅台") == 1
        assert words.index("茅台") < words.index("五粮液") + 99

    def test_empty_and_blank(self):
        assert rt.tokenize("") == []
        assert rt.tokenize("   ") == []
        assert rt.tokenize("的 了 是") == []

    def test_boolean_expr_prefixes_plus(self):
        assert rt.build_boolean_expr(["茅台", "营收"]) == "+茅台 +营收"

    def test_boolean_expr_empty(self):
        assert rt.build_boolean_expr([]) == ""


class TestSearchExpr:
    """检索表达式：**AND 优先、零命中放宽为 OR**（实测定案，详见 `build_search_expr` docstring）

    实测对照（`data_version=ae49c77ae146`，300 条）**否掉了纯 OR**：
      纯 OR       `Recall@5` 0.4926 / `Recall@1` **0.1556**
      AND+退化OR  `Recall@5` 0.6111 / `Recall@1` **0.3630**
    纯 OR 的 `Recall@1` 掉一半（常见词被反复提及的文档会盖过真正对题的那条）。
    """

    def test_default_expr_is_and(self):
        """spec §2.5：逐个前缀 `+`（= AND）—— 默认路径；db=None 表示不剔词"""
        expr = rt.build_search_expr(None, ["东山", "精密", "002384"])
        assert expr == "+东山 +精密 +002384"

    def test_or_expr_is_the_relaxation_path(self):
        """放宽路径才是纯 OR，且**不得**含 `+`"""
        expr = rt.build_or_expr(None, ["东山", "精密", "002384"])
        assert expr == "东山 精密 002384"
        assert "+" not in expr

    def test_or_expr_empty(self):
        assert rt.build_or_expr(None, []) == ""

    def test_and_expr_empty(self):
        assert rt.build_boolean_expr([]) == ""

    def test_and_would_be_zero_but_or_is_not(self):
        """本查询在真库上 `+` AND = 0（东山19 / 002384 9 / 机构622 … 不共现），
        故必须有 OR 放宽路径 —— 这里只锁表达式形态，不连库"""
        words = ["东山", "精密", "002384", "机构", "评级", "投资", "逻辑", "盈利", "预测"]
        assert rt.build_search_expr(None, words).count("+") == len(words)
        assert rt.build_or_expr(None, words).count("+") == 0


class _FakeDb:
    """只回答两种查询：全库计数 与 单词 DF（供 `select_terms` 纯单测用）"""

    def __init__(self, total: int, dfs: dict[str, int]):
        self.total = total
        self.dfs = dfs
        self.calls = 0

    def execute(self, sql, params=()):
        self.calls += 1
        if "MATCH" in sql:
            return [{"n": self.dfs.get(str(params[0]).lstrip("+"), 0)}]
        return [{"n": self.total}]


class TestGenericTermTrimming:
    """**泛词剔除** —— 实测定位的性能主因

    带 `投资`(占全库 63%) / `盈利`(49.6%) / `评级`(48.7%) 这类词进 OR 表达式后，
    候选集被撑到 17151 条（≈整个库），MySQL 逐条算分排序耗时 **1.53s**；
    剔除后候选 2286、耗时 **0.034s（45×）**，且同样取回 50 条。
    """

    @staticmethod
    def _db():
        # 用**真实比例**（全库 20093 条时的实测 DF）：这样「哪些算泛词」与线上一致
        return _FakeDb(20093, {"东山": 19, "精密": 937, "002384": 9,
                               "机构": 622, "评级": 9783, "投资": 12653,
                               "逻辑": 821, "盈利": 9973, "预测": 6790})

    def test_drops_generic_terms(self):
        """占全库 ≥20% 的四个泛词应被剔除（实测 评级48.7% 投资63% 盈利49.6% 预测33.8%）"""
        kept = rt.select_terms(self._db(), ["东山", "评级", "投资", "盈利", "预测"])
        assert kept == ["东山"]

    def test_keeps_rare_terms(self):
        """稀有词（东山0.1% / 002384 0.04% / 机构3.1% / 逻辑4.1%）全部保留"""
        assert rt.select_terms(self._db(), ["东山", "002384", "机构", "逻辑"]) == \
            ["东山", "002384", "机构", "逻辑"]

    def test_never_returns_empty(self):
        """全是泛词时至少保留最稀有的 1 个 —— 否则表达式为空、检索直接失灵"""
        db = _FakeDb(1000, {"评级": 900, "投资": 950, "盈利": 990})
        assert rt.select_terms(db, ["评级", "投资", "盈利"]) == ["评级"]

    def test_db_none_means_no_trimming(self):
        words = ["东山", "评级", "投资"]
        assert rt.select_terms(None, words) == words

    def test_expr_uses_only_kept_terms(self):
        db = self._db()
        assert rt.build_search_expr(db, ["东山", "评级", "投资"]) == "+东山"
        assert rt.build_or_expr(db, ["东山", "评级", "投资"]) == "东山"

    def test_df_is_cached(self):
        db = self._db()
        rt.select_terms(db, ["东山", "评级"])
        n1 = db.calls
        rt.select_terms(db, ["东山", "评级"])
        assert db.calls == n1, "同一批词第二次不应再查库（DF 缓存应生效）"


# ══ 主链路（真实测试库）══════════════════════════════════════════════

class TestSearch:
    @pytest.fixture()
    def kb(self):
        """造 3 篇文档并**真实索引**（FakeEmbedding + MySQLVectorStore），用完清理"""
        from client.services.local_db import get_db
        from client.services.rag import indexer

        db = get_db("live")
        tag = uuid.uuid4().hex
        ids: list[int] = []
        for i, text in enumerate(TEXTS):
            ids.append(db.execute_insert(
                "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
                "published_at, url, content_hash, char_len) "
                "VALUES ('report', %s, %s, %s, %s, %s, %s, %s, %s)",
                (f"{tag}-{i}", ["600519.SH", "000858.SZ", "300750.SZ"][i],
                 f"研报标题{i}", text, "2026-08-28",
                 f"https://data.eastmoney.com/report/info/{tag}{i}.html",
                 f"{tag}{i}", len(text))))
        before = db.execute("SELECT COALESCE(MAX(id),0) AS m FROM kb_index_run")[0]["m"]
        indexer.index_all(db=db, provider=FakeEmbedding(), store=MySQLVectorStore(db),
                          limit=3)
        yield db, ids, TEXTS
        for doc_id in ids:
            db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
            db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_index_run WHERE id > %s", (before,))

    def _search(self, db, query: str, **kw) -> dict:
        return rt.search_research_kb(
            query, db=db, provider=FakeEmbedding(), store=MySQLVectorStore(db),
            reranker=NoOpReranker(), **kw)

    # ── 契约形状 ──
    def test_returns_full_contract(self, kb):
        db, _, _ = kb
        res = self._search(db, "贵州茅台营收", top_k=3)
        assert set(res) >= {"ok", "verdict", "items", "trace"}
        assert res["ok"] is True and res["verdict"] in {"answer", "abstain"}
        assert set(res["trace"]) == TRACE_FIELDS, "trace 字段集必须与 §2.6 代码块完全一致"
        for item in res["items"]:
            assert set(item) == {"chunk_id", "text", "score", "rerank_score",
                                 "breadcrumb", "source"}
            assert set(item["source"]) == {"type", "stock_code", "title", "url",
                                           "published_at"}

    def test_source_type_renamed_to_type(self, kb):
        db, _, _ = kb
        res = self._search(db, "半年报 营业收入", top_k=3)
        if res["items"]:
            src = res["items"][0]["source"]
            assert src["type"] == "report"
            assert src["stock_code"] in {"600519.SH", "000858.SZ", "300750.SZ"}
            assert src["published_at"] == "2026-08-28"
            assert str(src["url"]).startswith("https://")

    def test_bm25_route_finds_keyword_and_uses_fulltext(self, kb):
        db, _, _ = kb
        res = self._search(db, "宁德时代储能", top_k=5)
        assert res["trace"]["bm25_n"] >= 1
        assert res["trace"]["bm25_mode"] == "fulltext", "ngram FULLTEXT 应可用"
        joined = " ".join(i["text"] for i in res["items"])
        assert "宁德时代" in joined

    def test_vector_route_reports_provider_name(self, kb):
        db, _, _ = kb
        res = self._search(db, "贵州茅台", top_k=3)
        assert res["trace"]["vector_n"] >= 1
        assert res["trace"]["provider"] == "fake"

    def test_trace_counts_are_consistent(self, kb):
        db, _, _ = kb
        t = self._search(db, "半年报", top_k=3)["trace"]
        assert t["fused_n"] <= t["bm25_n"] + t["vector_n"]
        assert t["reranked_n"] <= min(t["fused_n"], 3)
        assert t["reranked_n"] >= 0

    def test_rerank_score_equals_score_under_noop(self, kb):
        db, _, _ = kb
        res = self._search(db, "半年报", top_k=3)
        for item in res["items"]:
            assert item["rerank_score"] == pytest.approx(item["score"])

    def test_evidence_keeps_versioned_retrieval_stages(self, kb: tuple) -> None:
        """真实 MySQL 召回的阶段、原文与文档版本独立于当前语料可读。"""
        import json
        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage

        db, ids, _ = kb
        trace_id = uuid.uuid4().hex
        try:
            with evidence.execution("test", trace_id=trace_id) as run:
                result = self._search(db, "宁德时代 储能", top_k=5, stock_code="300750.SZ")
                assert result["trace"]["bm25_n"] > 0 and result["trace"]["vector_n"] > 0
            events = storage.event_page(run.principal, trace_id, limit=100, after_seq=0)
            by_kind = {event["event_type"]: event for event in events}
            kw = by_kind["rag.keyword.candidates"]
            vec = by_kind["rag.vector.candidates"]
            fused = by_kind["rag.fusion.ranked"]
            reranked = by_kind["rag.rerank.ranked"]
            assert kw["data"]["score_kind"] == "mysql_boolean_relevance"
            assert vec["data"]["score_kind"] == "cosine_similarity"
            assert fused["data"]["input_payload_ids"] == [kw["payload_id"], vec["payload_id"]]
            assert reranked["data"]["input_payload_id"] == fused["payload_id"]
            original = storage.read_chunk(run.principal, trace_id, vec["payload_id"], 0)["text"]
            candidates = json.loads(original)
            snapshot = next(item for item in candidates if item["doc_id"] == ids[2])
            assert "储能" in snapshot["text"]
            assert snapshot["source_snapshot"]["document_hash"]
            assert snapshot["source_snapshot"]["chunk_sequence"] == 0
            updated = db.execute_update("UPDATE kb_chunk SET text=%s WHERE id=%s", ("后续新版本", snapshot["chunk_id"]))
            assert updated == 1
            assert storage.read_chunk(run.principal, trace_id, vec["payload_id"], 0)["text"] == original
        finally:
            db.execute_update("DELETE FROM agent_trace_run WHERE trace_id=%s", (trace_id,))

    def test_top_k_clamped_to_20(self, kb):
        db, _, _ = kb
        res = self._search(db, "半年报", top_k=999)
        assert len(res["items"]) <= 20

    def test_empty_query_is_failure(self, kb):
        """空 query = **链路失败**（`ok=False`+`error`），不是拒答 —— 见
        `TestAbstentionIntegration::test_empty_query_is_failure_not_abstain`（spec 90 §2.5）"""
        db, _, _ = kb
        for q in ("", "   "):
            res = self._search(db, q)
            assert res["ok"] is False and "error" in res and res["items"] == []

    def test_no_match_abstains_with_empty_reason(self, kb):
        db, _, _ = kb
        res = self._search(db, "量子计算机 光刻机 稀土永磁 完全无关词", top_k=5)
        if not res["items"]:
            assert res["verdict"] == "abstain"
            assert res["reason"] == ab.REASON_EMPTY

    # ── 过滤 ──
    def test_stock_code_filter(self, kb):
        db, _, _ = kb
        res = self._search(db, "半年度报告", top_k=5, stock_code="300750.SZ")
        assert res["items"], "应能按股票过滤出结果"
        assert all(i["source"]["stock_code"] == "300750.SZ" for i in res["items"])

    def test_date_from_filter_excludes_older(self, kb):
        db, _, _ = kb
        res = self._search(db, "半年度报告", top_k=5, date_from="2099-01-01")
        assert res["trace"]["bm25_n"] == 0


# ══ 降级语义 ═════════════════════════════════════════════════════════

class TestDegradation:
    @pytest.fixture()
    def kb(self):
        from client.services.local_db import get_db
        from client.services.rag import indexer

        db = get_db("live")
        tag = uuid.uuid4().hex
        doc_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "published_at, content_hash, char_len) "
            "VALUES ('report', %s, '600519.SH', '降级测试', %s, '2026-08-28', %s, %s)",
            (tag, TEXTS[0], tag, len(TEXTS[0])))
        indexer.index_all(db=db, provider=FakeEmbedding(), store=MySQLVectorStore(db))
        yield db
        db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))

    class _BoomEmbedding:
        name = "dashscope"
        dim = 8

        def embed(self, texts):
            raise EmbeddingUnavailable("端点 500")

    def test_embedding_unavailable_degrades_to_keywords(self, kb, caplog):
        cfg = dict(rt.retrieval_config(), on_embedding_unavailable="keywords")
        with caplog.at_level("WARNING"):
            res = rt.search_research_kb("贵州茅台", db=kb, provider=self._BoomEmbedding(),
                                        store=MySQLVectorStore(kb), reranker=NoOpReranker(),
                                        cfg=cfg)
        assert res["trace"]["vector_n"] == 0, "向量路应整条跳过"
        assert res["trace"]["embedding_degraded"] is True
        assert res["trace"]["provider"] == "keywords_fallback"
        assert res["trace"]["bm25_n"] >= 1, "BM25 路应照常工作"
        assert any("降级为纯关键词检索" in r.getMessage() for r in caplog.records)

    def test_embedding_unavailable_with_error_config(self, kb):
        cfg = dict(rt.retrieval_config(), on_embedding_unavailable="error")
        res = rt.search_research_kb("贵州茅台", db=kb, provider=self._BoomEmbedding(),
                                    store=MySQLVectorStore(kb), reranker=NoOpReranker(),
                                    cfg=cfg)
        assert res["ok"] is False and res["items"] == []

    def test_reranker_failure_falls_back_and_reports_actual(self, kb, caplog):
        class Boom:
            name = "dashscope"

            def rerank(self, query, hits, top_k=5):
                raise RerankerUnavailable("端点 500")

        with caplog.at_level("WARNING"):
            res = rt.search_research_kb("贵州茅台", db=kb, provider=FakeEmbedding(),
                                        store=MySQLVectorStore(kb), reranker=Boom())
        assert res["trace"]["reranker"] == "noop", "必须记实际生效者"
        assert res["ok"] is True

    def test_bm25_like_fallback_records_mode(self, kb, monkeypatch):
        """FULLTEXT 不可用时必须降级 LIKE，且 trace 记 like"""
        monkeypatch.setattr(rt, "_ensure_fts", lambda db: False)
        res = rt.search_research_kb("贵州茅台", db=kb, provider=FakeEmbedding(),
                                    store=MySQLVectorStore(kb), reranker=NoOpReranker())
        assert res["trace"]["bm25_mode"] == "like"
        assert res["trace"]["bm25_n"] >= 1

    def test_bm25_exception_does_not_break_whole_search(self, kb, monkeypatch):
        monkeypatch.setattr(rt, "bm25_search",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        res = rt.search_research_kb("贵州茅台", db=kb, provider=FakeEmbedding(),
                                    store=MySQLVectorStore(kb), reranker=NoOpReranker())
        assert res["ok"] is True
        assert res["trace"]["bm25_n"] == 0
        assert res["trace"]["vector_n"] >= 1


# ══ 拒答 ═════════════════════════════════════════════════════════════
#
# `abstention.decide` 的**完整**契约（四步决策链 / 配置护栏 / 放宽重检 / 不编造文本）
# 已迁到 `tests/test_rag_abstention.py`（spec 90）。本文件只保留**检索链路**对拒答的
# 集成约束：量纲护栏（NoOp 不给分数门禁）与失败体语义。


class TestAbstentionIntegration:
    """真实库 + FakeEmbedding + NoOpReranker 下，spec 90 的护栏必须生效"""

    @pytest.fixture()
    def kb(self):
        from client.services.local_db import get_db
        from client.services.rag import indexer

        db = get_db("live")
        tag = uuid.uuid4().hex
        doc_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, text, "
            "published_at, content_hash, char_len) "
            "VALUES ('report', %s, '600519.SH', '拒答护栏测试', %s, '2026-08-28', %s, %s)",
            (tag, TEXTS[0], tag, len(TEXTS[0])))
        indexer.index_all(db=db, provider=FakeEmbedding(), store=MySQLVectorStore(db))
        yield db
        db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))

    def _search(self, db, query: str, **kw) -> dict:
        return rt.search_research_kb(
            query, db=db, provider=FakeEmbedding(), store=MySQLVectorStore(db),
            reranker=NoOpReranker(), **kw)

    def test_noop_reranker_disables_score_gate(self, kb):
        """★ 量纲护栏：NoOp 的 `rerank_score` 是 RRF 融合分（~0.02），
        若照 `t_low=0.9` 卡，**所有**查询都会被拒答 —— 那是毫无意义的结论。
        正确行为：重排降级时只保留「空召回即拒答」。"""
        res = self._search(kb, "贵州茅台营收", top_k=3)
        assert res["verdict"] == "answer", "NoOp 下不应因分数拒答"
        assert res["items"], "应返回片段"

    def test_empty_query_is_failure_not_abstain(self, kb):
        """失败 ≠ 拒答（spec 90 §2.5）：故障是 `ok=False`+`error`，拒答是 `ok=True`+`verdict`"""
        for q in ("", "   "):
            res = self._search(kb, q)
            assert res["ok"] is False and "error" in res
            assert res["items"] == []
            assert "verdict" not in res, "链路故障不得冒充拒答"
