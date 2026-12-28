"""Reranker 契约测试（spec 89 §2.4.3）

- `NoOpReranker`（默认）：按 `score` 降序截断，`rerank_score == score`
- `DashScopeReranker`：百炼**原生**形状（`input.query` / `input.documents`），
  **不真打网络**（monkeypatch `httpx.post`）
- 不可用 → `RerankerUnavailable`；`safe_rerank` 回退 noop 并**如实返回实际生效者**
"""
from __future__ import annotations

from typing import Any

import pytest

pytestmark = pytest.mark.unit

from client.services.rag import reranker as rr
from client.services.rag.vector_store import Hit


def _hit(cid: int, text: str, score: float) -> Hit:
    return Hit(chunk_id=cid, doc_id=1, text=text, score=score)


class _Resp:
    def __init__(self, status: int, payload: Any = None) -> None:
        self.status_code = status
        self._payload = payload
        self.text = "{}" if payload is not None else "err"

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _ds_results(pairs: list[tuple[int, float]]) -> dict:
    return {"output": {"results": [{"index": i, "relevance_score": s} for i, s in pairs]}}


# ══ NoOpReranker ═════════════════════════════════════════════════════

class TestNoOp:
    def test_orders_and_truncates(self):
        hits = [_hit(1, "c", 0.3), _hit(2, "a", 0.9), _hit(3, "b", 0.6)]
        out = rr.NoOpReranker().rerank("q", hits, top_k=2)
        assert [h.chunk_id for h in out] == [2, 3]

    def test_rerank_score_equals_score(self):
        out = rr.NoOpReranker().rerank("q", [_hit(1, "a", 0.42)], top_k=5)
        assert out[0].rerank_score == 0.42

    def test_empty_returns_empty(self):
        assert rr.NoOpReranker().rerank("q", [], top_k=5) == []

    def test_does_not_mutate_input(self):
        hits = [_hit(1, "a", 0.5)]
        rr.NoOpReranker().rerank("q", hits, top_k=5)
        assert hits[0].rerank_score == 0.0


# ══ DashScopeReranker ════════════════════════════════════════════════

class TestDashScope:
    def _rk(self, **kw) -> rr.DashScopeReranker:
        base = dict(base_url="https://example.invalid/rerank", api_key="sk-test",
                    model="qwen3.7-text-rerank")
        base.update(kw)
        return rr.DashScopeReranker(**base)

    def test_native_payload_shape_and_ordering(self, monkeypatch):
        seen: dict = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            seen.update(json)
            # 故意返回与输入相反的顺序：实现必须按 relevance 重排，而不是沿用返回顺序
            return _Resp(200, _ds_results([(2, 0.1), (1, 0.9), (0, 0.5)]))

        monkeypatch.setattr("httpx.post", fake_post)
        hits = [_hit(10, "甲", 0.1), _hit(11, "乙", 0.2), _hit(12, "丙", 0.3)]
        out = self._rk().rerank("query 文本", hits, top_k=3)

        # 返回的是 index→relevance：hits[1]=乙 0.9、hits[0]=甲 0.5、hits[2]=丙 0.1
        assert [h.chunk_id for h in out] == [11, 10, 12]
        assert [round(h.rerank_score, 3) for h in out] == [0.9, 0.5, 0.1]
        # 原生形状（不是 OpenAI/Cohere 的扁平 query/documents）
        assert seen["model"] == "qwen3.7-text-rerank"
        assert seen["input"]["query"] == "query 文本"
        assert seen["input"]["documents"] == ["甲", "乙", "丙"]
        assert seen["parameters"]["return_documents"] is False

    def test_top_k_limits_output(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(
            200, _ds_results([(0, 0.9), (1, 0.8), (2, 0.7)])))
        out = self._rk().rerank("q", [_hit(i, f"t{i}", 0.0) for i in range(3)], top_k=2)
        assert len(out) == 2

    def test_non_200_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(429))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_empty_results_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(200, {"output": {"results": []}}))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_unmappable_indices_raise(self, monkeypatch):
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: _Resp(200, _ds_results([(99, 0.9)])))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_network_error_raises(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("timeout")

        monkeypatch.setattr("httpx.post", boom)
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_missing_credentials_raises_before_network(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("缺配置时不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        with pytest.raises(rr.RerankerUnavailable):
            self._rk(api_key="").rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_empty_hits_no_request(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("空候选不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        assert self._rk().rerank("q", [], top_k=5) == []


# ══ SiliconFlowReranker（硅基流动 / Jina 风格**扁平**端点）════════════

def _sf_results(pairs: list[tuple[int, float]]) -> dict:
    return {"id": "req-1", "meta": {"tokens": {"input_tokens": 42}},
            "results": [{"index": i, "relevance_score": s} for i, s in pairs]}


class TestSiliconFlow:
    """硅基流动 `/v1/rerank` 用**扁平** body（`query` / `documents` / `top_n`），
    与百炼的 `input.query` 嵌套形状不同 —— 2026-10-18 真机实测确认，
    故不能复用 `DashScopeReranker`。分数已归一化到 `[0, 1]`（spec 90 §2.4 的量纲契约）。
    """

    def _rk(self, **kw) -> rr.SiliconFlowReranker:
        base = dict(base_url="https://api.siliconflow.cn/v1/rerank", api_key="sk-test",
                    model="BAAI/bge-reranker-v2-m3")
        base.update(kw)
        return rr.SiliconFlowReranker(**base)

    def test_flat_payload_shape_and_ordering(self, monkeypatch):
        seen: dict = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            seen.update(json)
            # 故意返回与输入相反的顺序：实现必须按 relevance 重排，而不是沿用返回顺序
            return _Resp(200, _sf_results([(2, 0.1), (1, 0.9), (0, 0.5)]))

        monkeypatch.setattr("httpx.post", fake_post)
        hits = [_hit(10, "甲", 0.1), _hit(11, "乙", 0.2), _hit(12, "丙", 0.3)]
        out = self._rk().rerank("query 文本", hits, top_k=3)

        # 返回的是 index→relevance：hits[1]=乙 0.9、hits[0]=甲 0.5、hits[2]=丙 0.1
        assert [h.chunk_id for h in out] == [11, 10, 12]
        assert [round(h.rerank_score, 3) for h in out] == [0.9, 0.5, 0.1]
        # 扁平形状：**没有** `input` 嵌套层（与百炼的关键差异）
        assert seen["model"] == "BAAI/bge-reranker-v2-m3"
        assert seen["query"] == "query 文本"
        assert seen["documents"] == ["甲", "乙", "丙"]
        assert seen["top_n"] == 3
        assert "input" not in seen

    def test_top_k_limits_output(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(
            200, _sf_results([(0, 0.9), (1, 0.8), (2, 0.7)])))
        out = self._rk().rerank("q", [_hit(i, f"t{i}", 0.0) for i in range(3)], top_k=2)
        assert len(out) == 2

    def test_non_200_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(402))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_empty_results_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp(200, {"results": []}))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_unmappable_indices_raise(self, monkeypatch):
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: _Resp(200, _sf_results([(99, 0.9)])))
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_network_error_raises(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("timeout")

        monkeypatch.setattr("httpx.post", boom)
        with pytest.raises(rr.RerankerUnavailable):
            self._rk().rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_missing_credentials_raises_before_network(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("缺配置时不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        with pytest.raises(rr.RerankerUnavailable):
            self._rk(api_key="").rerank("q", [_hit(1, "a", 0.1)], top_k=1)

    def test_empty_hits_no_request(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("空候选不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        assert self._rk().rerank("q", [], top_k=5) == []

    def test_protocol_conformance(self):
        assert isinstance(self._rk(), rr.Reranker)


# ══ safe_rerank（降级语义）═══════════════════════════════════════════

class TestSafeRerank:
    def test_returns_actual_reranker_name(self):
        out, name = rr.safe_rerank("q", [_hit(1, "a", 0.5)], top_k=1,
                                  reranker=rr.NoOpReranker())
        assert name == "noop"
        assert out[0].rerank_score == 0.5

    def test_falls_back_to_noop_on_unavailable(self, monkeypatch, caplog):
        class Boom:
            name = "dashscope"

            def rerank(self, query, hits, top_k=5):
                raise rr.RerankerUnavailable("端点 500")

        with caplog.at_level("WARNING"):
            out, name = rr.safe_rerank("q", [_hit(1, "a", 0.7), _hit(2, "b", 0.9)],
                                       top_k=2, reranker=Boom())
        assert name == "noop", "必须如实记录实际生效者，而不是配置里那个"
        assert [h.chunk_id for h in out] == [2, 1]
        assert any("回退 noop" in r.getMessage() for r in caplog.records)

    def test_factory_noop_by_default(self, monkeypatch):
        monkeypatch.setattr(rr, "rerank_config", lambda: {"provider": "noop"})
        assert rr.get_reranker().name == "noop"

    def test_factory_siliconflow_from_config(self, monkeypatch):
        """`provider: siliconflow` 必须构造出硅基流动实现（而不是落到未知 provider 分支）"""
        monkeypatch.setattr(rr, "rerank_config", lambda: {
            "provider": "siliconflow",
            "base_url": "https://api.siliconflow.cn/v1/rerank",
            "api_key": "sk-x", "model": "BAAI/bge-reranker-v2-m3", "timeout": 30.0})
        rk = rr.get_reranker()
        assert rk.name == "siliconflow"
        assert getattr(rk, "model") == "BAAI/bge-reranker-v2-m3"

    def test_factory_unknown_raises(self):
        with pytest.raises(rr.RerankerUnavailable):
            rr.get_reranker("cohere")

    def test_factory_local_bge_without_deps_raises(self):
        with pytest.raises(rr.RerankerUnavailable):
            rr.get_reranker("local_bge")

    def test_protocol_conformance(self):
        assert isinstance(rr.NoOpReranker(), rr.Reranker)
