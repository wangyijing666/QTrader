"""记忆向量注入测试 — spec 43 §3.7

验证「每轮对话自动做一次语义检索，把相关记忆注入上下文」这条链路：
纯向量全库扫描（不依赖关键词命中）、阈值过滤、不可用降级、注入文本格式。
"""
import pytest

from client.services.local_db import get_db
from client.services import agent_memory as M


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    M.clear_matrix_cache()
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    M.clear_matrix_cache()


class FakeProvider:
    """dim=2 的确定性替身：按关键词映射向量方向"""
    name = "fake"
    model = "fake-embed"
    dim = 2

    def embed(self, texts):
        out = []
        for t in texts:
            if "仓位" in t or "止损" in t:
                out.append([1.0, 0.0])
            elif "估值" in t or "白酒" in t:
                out.append([0.0, 1.0])
            else:
                out.append([0.5, 0.5])
        return out


def _patch(monkeypatch, provider=None):
    provider = provider or FakeProvider()
    monkeypatch.setattr(
        "client.services.rag.embedding.get_embedding_provider", lambda *a, **k: provider)
    return provider


def _seed():
    """三条知识；返回后调用方需自行向量化，其中 c 会被清空向量以示「无向量」"""
    a = M.save_knowledge("rule", "仓位上限：单只不超过 20%")
    b = M.save_knowledge("insight", "白酒估值偏高，等回调")
    c = M.save_knowledge("lesson", "这条没有被向量化")
    return a, b, c


def _seed_embedded(monkeypatch):
    """向量化 a/b，并把 c 的向量清空（模拟历史数据 / 嵌入失败）"""
    a, b, c = _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET embedding=NULL, embedding_dim=NULL WHERE id=%s", (c,))
    M.clear_matrix_cache()
    return a, b, c


# ── retrieve_memories：纯向量语义检索 ────────────────────────────────

def test_retrieve_ranks_by_cosine(monkeypatch):
    a, b, _ = _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    # query「止损」→ 维度 0 方向，应命中仓位/止损那条
    hits = M.retrieve_memories("止损", top_k=3, min_similarity=0.0)
    assert hits, "有向量时应检索到内容"
    assert hits[0]["id"] == a


def test_retrieve_respects_threshold(monkeypatch):
    _seed_embedded(monkeypatch)

    # 「止损」向量 [1,0]；白酒条目 [0,1]，余弦 0 → 被 0.5 阈值挡掉
    hits = M.retrieve_memories("止损", top_k=5, min_similarity=0.5)
    assert all(h["score"] >= 0.5 for h in hits)
    assert len(hits) == 1


def test_retrieve_respects_top_k(monkeypatch):
    _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    hits = M.retrieve_memories("止损", top_k=1, min_similarity=0.0)
    assert len(hits) == 1


def test_retrieve_skips_rows_without_vector(monkeypatch):
    _, _, c = _seed_embedded(monkeypatch)

    hits = M.retrieve_memories("什么都没关系", top_k=10, min_similarity=0.0)
    ids = {h["id"] for h in hits}
    assert c not in ids, "无向量的条目不应参与纯向量检索"


def test_retrieve_returns_empty_when_embedding_unavailable(monkeypatch):
    _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    def _boom(*a, **k):
        raise RuntimeError("embedding down")

    monkeypatch.setattr("client.services.rag.embedding.get_embedding_provider", _boom)
    assert M.retrieve_memories("止损") == []


def test_retrieve_empty_query(monkeypatch):
    _patch(monkeypatch)
    assert M.retrieve_memories("") == []
    assert M.retrieve_memories("   ") == []


def test_retrieve_empty_library(monkeypatch):
    _patch(monkeypatch)
    assert M.retrieve_memories("止损") == []


def test_retrieve_payload_excludes_blob(monkeypatch):
    _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    hits = M.retrieve_memories("止损", top_k=3, min_similarity=0.0)
    assert hits
    assert "embedding" not in hits[0]
    assert "score" in hits[0]


def test_retrieve_skips_dimension_mismatch(monkeypatch):
    """换过 embedding 模型后旧维度向量不应参与计算"""
    M.save_knowledge("rule", "仓位上限 20%")
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)
    # 伪造一条 3 维旧向量
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET embedding=%s, embedding_dim=3",
        (b"\x00\x00\x80\x3f\x00\x00\x80\x3f\x00\x00\x80\x3f",))
    M.clear_matrix_cache()

    hits = M.retrieve_memories("仓位", top_k=5, min_similarity=0.0)
    assert hits == []


# ── build_memory_context：注入文本 ──────────────────────────────────

def test_context_format(monkeypatch):
    _seed()
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    text = M.build_memory_context("止损", top_k=3, min_similarity=0.5)
    assert text.startswith("[相关记忆")
    assert "仓位上限" in text
    assert "(规则)" in text
    assert "不要照抄" in text


def test_context_includes_stock_code(monkeypatch):
    M.save_knowledge("insight", "茅台估值偏高", "600519.SH")
    _patch(monkeypatch)
    M.embed_pending_knowledge(limit=50)

    text = M.build_memory_context("白酒", top_k=3, min_similarity=0.0)
    assert "600519.SH" in text


def test_context_empty_when_no_hit(monkeypatch):
    _seed_embedded(monkeypatch)

    # 「完全无关」映射到 [0.707, 0.707]，与两条知识余弦均为 0.707；阈值 0.9 挡掉全部
    assert M.build_memory_context("完全无关的话题", min_similarity=0.9) == ""


def test_context_empty_when_embedding_down(monkeypatch):
    _seed()
    monkeypatch.setattr(
        "client.services.rag.embedding.get_embedding_provider",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert M.build_memory_context("止损") == ""


# ── 保存即向量化 ────────────────────────────────────────────────────

def test_save_knowledge_with_vector_embeds_immediately(monkeypatch):
    _patch(monkeypatch)
    kid = M.save_knowledge_with_vector("rule", "仓位上限 20%")

    row = get_db("live").execute(
        "SELECT embedding, embedding_dim FROM agent_knowledge WHERE id=%s", (kid,))[0]
    assert row["embedding"], "手动保存后应立即有向量"
    assert row["embedding_dim"] == 2


def test_save_knowledge_with_vector_tolerates_embedding_down(monkeypatch):
    monkeypatch.setattr(
        "client.services.rag.embedding.get_embedding_provider",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    kid = M.save_knowledge_with_vector("rule", "仓位上限 20%")
    assert kid > 0, "嵌入失败不得阻断保存"
