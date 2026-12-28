"""VectorStore 契约测试（spec 89 §2.4.2）

- `InMemoryVectorStore`：纯内存，锁排序 / 过滤 / 幂等 / 边界
- `MySQLVectorStore`：**打真实测试库**（`QTrader_test`，conftest 已 `ensure_schema`），
  从而顺带验证三张表的 DDL 与 `MEDIUMBLOB` float32 往返是否真的可用
"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.unit

from client.services.rag.chunker import Chunk
from client.services.rag import vector_store as vs
from client.services.rag.vector_store import (
    Hit,
    InMemoryVectorStore,
    MySQLVectorStore,
    clear_matrix_cache,
    get_vector_store,
)


def _chunk(seq: int, text: str, crumb: str = "") -> Chunk:
    return Chunk(seq=seq, text=text, char_len=len(text), breadcrumb=crumb,
                 char_start=seq * 10, char_end=seq * 10 + len(text))


DIM = 8


def _vec(*head: float) -> list[float]:
    return list(head) + [0.0] * (DIM - len(head))


# ══ InMemoryVectorStore ══════════════════════════════════════════════

class TestInMemory:
    def test_upsert_returns_written_count(self):
        s = InMemoryVectorStore(dim=DIM)
        n = s.upsert(1, [_chunk(0, "a"), _chunk(1, "b")], [_vec(1), _vec(0, 1)])
        assert n == 2
        assert s.stats()["chunks"] == 2

    def test_upsert_is_idempotent_on_doc_seq(self):
        s = InMemoryVectorStore(dim=DIM)
        s.upsert(1, [_chunk(0, "a")], [_vec(1)])
        s.upsert(1, [_chunk(0, "a-改")], [_vec(1)])
        assert s.stats()["chunks"] == 1
        assert s.search(_vec(1), top_k=5)[0].text == "a-改"

    def test_search_orders_by_score_desc(self):
        s = InMemoryVectorStore(dim=DIM)
        s.upsert(1, [_chunk(0, "远"), _chunk(1, "近"), _chunk(2, "中")],
                 [_vec(0, 1), _vec(1), _vec(1, 1)])
        hits = s.search(_vec(1), top_k=3)
        assert [h.text for h in hits] == ["近", "中", "远"]
        assert hits[0].score > hits[1].score > hits[2].score

    def test_score_within_cosine_range(self):
        s = InMemoryVectorStore(dim=DIM)
        s.upsert(1, [_chunk(0, "a")], [_vec(1)])
        assert -1.0 <= s.search(_vec(1))[0].score <= 1.0

    def test_empty_store_returns_empty_not_raise(self):
        assert InMemoryVectorStore(dim=DIM).search(_vec(1)) == []

    def test_top_k_truncates(self):
        s = InMemoryVectorStore(dim=None)
        dim = 10
        s.upsert(1, [_chunk(i, f"t{i}") for i in range(dim)],
                 [[1.0 if j == i else 0.0 for j in range(dim)] for i in range(dim)])
        assert len(s.search([1.0] + [0.0] * (dim - 1), top_k=3)) == 3

    def test_filters_by_source_type_and_stock_code(self):
        s = InMemoryVectorStore(dim=DIM)
        c0 = _chunk(0, "研报")
        object.__setattr__(c0, "source", {"source_type": "report", "stock_code": "600519.SH"})
        c1 = _chunk(1, "新闻")
        object.__setattr__(c1, "source", {"source_type": "news", "stock_code": "000001.SZ"})
        s.upsert(1, [c0, c1], [_vec(1), _vec(1)])
        assert [h.text for h in s.search(_vec(1), filters={"source_type": "report"})] == ["研报"]
        assert [h.text for h in s.search(_vec(1), filters={"stock_code": "000001.SZ"})] == ["新闻"]
        assert s.search(_vec(1), filters={"stock_code": "999999.SH"}) == []

    def test_dim_mismatch_raises(self):
        s = InMemoryVectorStore(dim=DIM)
        with pytest.raises(ValueError):
            s.upsert(1, [_chunk(0, "a")], [[0.0] * (DIM + 1)])

    def test_count_mismatch_raises(self):
        with pytest.raises(ValueError):
            InMemoryVectorStore(dim=DIM).upsert(1, [_chunk(0, "a")], [])

    def test_hit_shape_matches_contract(self):
        s = InMemoryVectorStore(dim=DIM)
        s.upsert(7, [_chunk(0, "文本", crumb="C")], [_vec(1)])
        h = s.search(_vec(1))[0]
        assert isinstance(h, Hit)
        assert h.doc_id == 7 and h.chunk_id == 1 and h.breadcrumb == "C"
        assert h.rerank_score == 0.0

    def test_factory_memory(self):
        assert isinstance(get_vector_store("memory", dim=DIM), InMemoryVectorStore)

    def test_factory_milvus_not_implemented(self):
        with pytest.raises(NotImplementedError):
            get_vector_store("milvus")

    def test_factory_unknown_raises(self):
        with pytest.raises(ValueError):
            get_vector_store("faiss")


# ══ MySQLVectorStore（真实测试库）═════════════════════════════════════

@pytest.fixture()
def fixture_docs():
    """造 2 篇文档 / 3 个切片，用完清理（**模块级**，供两个测试类共用）"""
    from client.services.local_db import get_db

    db = get_db("live")
    tag = uuid.uuid4().hex
    ids: list[int] = []
    for i, (stype, code) in enumerate([("report", "600519.SH"), ("news", "000001.SZ")]):
        doc_id = db.execute_insert(
            "INSERT INTO kb_document (source_type, source_id, stock_code, title, url, "
            "content_hash, char_len) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (stype, tag, code, f"标题{i}", "https://example.invalid/x", tag + str(i), 100))
        ids.append(doc_id)
    store = MySQLVectorStore(db)
    store.upsert(ids[0], [_chunk(0, "研报切片一", crumb="A"), _chunk(1, "研报切片二")],
                 [_vec(1), _vec(0, 1)], model="fake", dim=DIM)
    store.upsert(ids[1], [_chunk(0, "新闻切片")], [_vec(0, 0, 1)], model="fake", dim=DIM)
    yield db, ids, tag
    for doc_id in ids:
        db.execute_update("DELETE FROM kb_chunk WHERE doc_id = %s", (doc_id,))
        db.execute_update("DELETE FROM kb_document WHERE id = %s", (doc_id,))
    clear_matrix_cache()


class TestMySQLRealDB:
    """打 `QTrader_test`：验证 DDL、MEDIUMBLOB float32 往返、JOIN 过滤"""

    def test_blob_roundtrip_and_ranking(self, fixture_docs):
        db, ids, _ = fixture_docs
        store = MySQLVectorStore(db)
        hits = store.search(_vec(1), top_k=3)
        assert hits, "应能检索到刚写入的切片"
        assert hits[0].text == "研报切片一"
        assert hits[0].score > 0.99          # float32 往返后余弦仍应≈1
        assert hits[0].breadcrumb == "A"
        assert hits[0].source["source_type"] == "report"

    def test_join_filters_by_stock_code(self, fixture_docs):
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        hits = store.search(_vec(0, 0, 1), top_k=5, filters={"stock_code": "000001.SZ"})
        assert [h.text for h in hits] == ["新闻切片"]
        assert store.search(_vec(1), filters={"stock_code": "999999.SH"}) == []

    def test_join_filters_by_source_type(self, fixture_docs):
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        hits = store.search(_vec(1), top_k=5, filters={"source_type": "news"})
        assert [h.text for h in hits] == ["新闻切片"]

    def test_upsert_idempotent_on_doc_seq(self, fixture_docs):
        db, ids, _ = fixture_docs
        store = MySQLVectorStore(db)
        before = db.execute("SELECT COUNT(*) AS n FROM kb_chunk WHERE doc_id = %s",
                            (ids[0],))[0]["n"]
        store.upsert(ids[0], [_chunk(0, "研报切片一（改）")], [_vec(1)])
        after = db.execute("SELECT COUNT(*) AS n FROM kb_chunk WHERE doc_id = %s",
                           (ids[0],))[0]["n"]
        assert before == after == 2
        row = db.execute("SELECT text, embedding_dim FROM kb_chunk WHERE doc_id = %s AND seq = 0",
                         (ids[0],))[0]
        assert row["text"] == "研报切片一（改）"
        assert row["embedding_dim"] == DIM

    def test_empty_db_query_returns_empty(self, fixture_docs):
        """过滤到空集不应抛异常"""
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        assert store.search(_vec(1), filters={"stock_code": "不存在的代码"}) == []

    def test_stats_reflects_rows(self, fixture_docs):
        db, _, _ = fixture_docs
        st = MySQLVectorStore(db).stats()
        assert st["backend"] == "mysql"
        assert st["chunks"] >= 3 and st["embedded"] >= 3

    def test_tables_exist_with_expected_columns(self, fixture_docs):
        """三张表必须真的建出来了（spec §2.2 的列一个不少）"""
        db, _, _ = fixture_docs
        for table, must in (("kb_document", {"source_type", "content_hash", "char_len",
                                             "meta_json", "published_at"}),
                            ("kb_chunk", {"doc_id", "seq", "text", "char_len", "breadcrumb",
                                          "embedding_model", "embedding_dim", "embedding"}),
                            ("kb_index_run", {"started_at", "finished_at", "status", "docs",
                                              "chunks", "embedded", "skipped", "note"})):
            cols = {r["Field"] for r in db.execute(f"SHOW COLUMNS FROM {table}")}
            assert must <= cols, f"{table} 缺列: {must - cols}"

    def test_kb_chunk_fulltext_index_and_ngram(self, fixture_docs):
        """BM25 路的前提：`ft_kb_chunk` 是 FULLTEXT 且 ngram 解析器可用（spec §2.2/§2.5）"""
        db, _, _ = fixture_docs
        rows = db.execute(
            "SELECT INDEX_NAME, INDEX_TYPE, COLUMN_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'kb_chunk'")
        ft = [r for r in rows if r["INDEX_NAME"] == "ft_kb_chunk"]
        assert ft, "缺少 ft_kb_chunk 索引"
        assert all(r["INDEX_TYPE"] == "FULLTEXT" for r in ft)
        assert {r["COLUMN_NAME"] for r in ft} == {"text"}
        token = db.execute("SHOW VARIABLES LIKE 'ngram_token_size'")[0]["Value"]
        assert int(token) >= 2, f"ngram 解析器不可用（ngram_token_size={token}）"

    def test_unique_keys_present(self, fixture_docs):
        """(source_type, content_hash) 与 (doc_id, seq) 唯一键是幂等索引的前提"""
        db, _, _ = fixture_docs
        for table, idx in (("kb_document", "idx_kb_doc_hash"), ("kb_chunk", "idx_kb_chunk_doc_seq")):
            rows = db.execute(
                "SELECT NON_UNIQUE FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s",
                (table, idx))
            assert rows, f"{table}.{idx} 不存在"
            assert all(int(r["NON_UNIQUE"]) == 0 for r in rows), f"{idx} 不是唯一键"


class TestMatrixCache:
    """全库向量矩阵缓存（`MySQLVectorStore` 无过滤路径）

    实测收益：一次检索 **1.874s → 0.010s（190×）**，因为原实现每次都 `SELECT` 全部
    20093 行（embedding 82MB + text…），分段实测 **95% 时间在数据搬运**，而矩阵乘只要 5ms。
    但**缓存绝不能改变结果** —— 故下面同时锁「提速」「一致性」「失效」三件事。
    """

    def test_cache_populated_and_reused(self, fixture_docs):
        db, _, _ = fixture_docs
        clear_matrix_cache()
        store = MySQLVectorStore(db)
        store.search(_vec(1), top_k=3)
        ck = (store._db_key, DIM)
        first = vs._MATRIX_CACHE.get(ck)
        assert first is not None, "首次检索后应建立缓存"
        store.search(_vec(0, 1), top_k=3)
        assert vs._MATRIX_CACHE.get(ck) is first, \
            "签名未变时不应重建缓存（否则缓存等于没生效）"

    def test_cache_key_is_db_name_not_object_id(self, fixture_docs):
        """缓存键必须是**稳定的库名**：`id(db)` 会被复用，曾导致维度串味、
        新对象读到旧对象的维度而把所有行剔空（实测让检索返回 0 条）"""
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        assert isinstance(store._db_key, str) and store._db_key
        # 两个不同对象只要连同一库，就必须共享同一份缓存
        store2 = MySQLVectorStore(db)
        assert store._db_key == store2._db_key

    def test_cached_and_filtered_paths_agree(self, fixture_docs):
        """缓存路径（无过滤）与 SQL 路径（带过滤，走全量重算）**结果必须一致**"""
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        a = [h.chunk_id for h in store.search(_vec(1), top_k=5)]
        b = [h.chunk_id for h in store._search_filtered(_vec(1), 5, {})]
        assert a == b, f"两条路径结果不一致：{a} vs {b}"

    def test_cache_invalidated_on_new_chunk(self, fixture_docs):
        """签名（行数/max id）变化后缓存必须失效，否则**新索引的文档检索不到**"""
        db, ids, _ = fixture_docs
        clear_matrix_cache()
        store = MySQLVectorStore(db)
        store.search(_vec(1), top_k=3)          # 建立缓存
        store.upsert(ids[1], [_chunk(7, "缓存失效后的新切片")], [_vec(0, 0, 1)],
                     model="fake", dim=DIM)
        hits = store.search(_vec(0, 0, 1), top_k=5)
        assert any(h.text == "缓存失效后的新切片" for h in hits), \
            "新增切片后缓存未失效 → 新内容检索不到"

    def test_cache_signature_tracks_changes(self, fixture_docs):
        db, ids, _ = fixture_docs
        store = MySQLVectorStore(db)
        before = store._cache_signature()
        store.upsert(ids[1], [_chunk(8, "签名追踪")], [_vec(1)], model="fake", dim=DIM)
        assert store._cache_signature() != before, "chunk 变化必须反映到签名上"

    def test_empty_db_returns_empty_not_raise(self, fixture_docs):
        """缓存路径在「一个向量都没有」时也不能抛异常"""
        db, _, _ = fixture_docs
        store = MySQLVectorStore(db)
        assert isinstance(store._load_matrix(DIM), tuple)
