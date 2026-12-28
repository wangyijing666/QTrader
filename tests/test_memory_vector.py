"""记忆知识库向量检索测试 — spec 43 §3.3 方案 A"""
import pytest

from client.services.local_db import get_db
from client.services import agent_memory as M


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")


class FakeProvider:
    """按关键词返回固定向量的替身（dim=2）"""
    name = "fake"
    model = "fake-embed"
    dim = 2

    def __init__(self, calls: list | None = None):
        self.calls = calls if calls is not None else []

    def embed(self, texts):
        self.calls.append(list(texts))
        out = []
        for t in texts:
            if t == "白酒":                       # 查询向量
                out.append([1.0, 0.0])
            elif "估值" in t:                     # 与查询同向，相似度最高
                out.append([1.0, 0.0])
            elif "茅台" in t:                     # 与查询夹角较小，相似度次之
                out.append([0.65, 0.76])
            elif "白酒" in t:
                out.append([0.0, 1.0])
            else:
                out.append([0.5, 0.5])
        return out


def _patch_provider(monkeypatch, provider):
    monkeypatch.setattr(
        "client.services.rag.embedding.get_embedding_provider",
        lambda *a, **k: provider)


def test_embed_pending_fills_vector(monkeypatch):
    kid = M.save_knowledge("insight", "白酒动销良好", "600519.SH")
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)

    assert M.embed_pending_knowledge(limit=10) == 1

    row = get_db("live").execute(
        "SELECT embedding, embedding_model, embedding_dim FROM agent_knowledge WHERE id=%s",
        (kid,))[0]
    assert row["embedding"]
    assert row["embedding_model"] == "fake-embed"
    assert row["embedding_dim"] == 2
    assert provider.calls == [["白酒动销良好"]]


def test_embed_pending_skips_already_embedded(monkeypatch):
    M.save_knowledge("insight", "白酒动销良好")
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)

    assert M.embed_pending_knowledge(limit=10) == 1
    # 第二次没有待补的行，也不应再调 provider
    assert M.embed_pending_knowledge(limit=10) == 0
    assert len(provider.calls) == 1


def test_embed_pending_degrades_when_provider_unavailable(monkeypatch):
    M.save_knowledge("insight", "白酒动销良好")

    def _boom(*args, **kwargs):
        raise RuntimeError("embedding down")

    monkeypatch.setattr("client.services.rag.embedding.get_embedding_provider", _boom)
    assert M.embed_pending_knowledge(limit=10) == 0
    # 知识本身仍在，检索回落到关键词
    assert M.list_knowledge()["total"] == 1
    assert M.search_knowledge("白酒")


def test_search_reranks_by_vector(monkeypatch):
    """两条都命中关键词时，向量相似度更高的排前面"""
    M.save_knowledge("insight", "茅台动销良好，白酒复苏")
    kid_b = M.save_knowledge("insight", "白酒板块整体估值偏高")
    provider = FakeProvider()
    _patch_provider(monkeypatch, provider)
    M.embed_pending_knowledge(limit=10)

    hits = M.search_knowledge("白酒")
    assert hits, "向量可用时不应返回空"
    assert hits[0]["id"] == kid_b


def test_search_falls_back_to_keyword_when_embedding_down(monkeypatch):
    kid_a = M.save_knowledge("insight", "光伏产能过剩")
    M.save_knowledge("insight", "茅台动销良好")
    _patch_provider(monkeypatch, FakeProvider())
    M.embed_pending_knowledge(limit=10)

    def _boom(*args, **kwargs):
        raise RuntimeError("embedding down")

    monkeypatch.setattr("client.services.rag.embedding.get_embedding_provider", _boom)
    hits = M.search_knowledge("光伏")
    assert hits and hits[0]["id"] == kid_a


def test_search_keeps_keyword_order_when_candidates_have_no_vector(monkeypatch):
    """候选没有向量（历史数据）时，保持关键词排序而不是返回空"""
    kid = M.save_knowledge("rule", "止损 8%")
    _patch_provider(monkeypatch, FakeProvider())
    # 故意不调用 embed_pending_knowledge

    hits = M.search_knowledge("止损")
    assert hits and hits[0]["id"] == kid


def test_payload_never_exposes_embedding_blob(monkeypatch):
    """列表与检索结果都不得把 embedding 二进制字段带出去"""
    M.save_knowledge("insight", "白酒动销良好")
    _patch_provider(monkeypatch, FakeProvider())
    M.embed_pending_knowledge(limit=10)

    assert "embedding" not in M.list_knowledge()["items"][0]
    assert "embedding" not in M.search_knowledge("白酒")[0]
