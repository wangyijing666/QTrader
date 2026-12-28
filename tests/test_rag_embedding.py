"""embedding 契约测试（spec 89 §2.4.1）

要点：
- `FakeEmbedding` 的生成规则**逐维**对齐 spec（`digest[i % 32]` 映射 + L2 归一化），
  否则「测试用 fake、生产用真实」两边行为不一致
- `GatewayEmbedding` **不真打网络**：monkeypatch `httpx.post`
- 百炼**批量硬上限 20**（实测 >20 直接 400）必须有锁：配置 25 要被收敛且不静默
- 维度不符 / 非 200 / 缺配置 → 一律 `EmbeddingUnavailable`，**绝不返回零向量**
"""
from __future__ import annotations

import hashlib
import math
from typing import Any

import pytest

pytestmark = pytest.mark.unit

from client.services.rag import embedding as emb


class _Resp:
    def __init__(self, status: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status
        self._payload = payload
        self.text = text or ("{}" if payload is not None else "err")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _ok_payload(n: int, dim: int) -> dict:
    return {"data": [{"embedding": [0.1] * dim} for _ in range(n)],
            "usage": {"total_tokens": 10 * n}}


# ══ FakeEmbedding ════════════════════════════════════════════════════

class TestFakeEmbedding:
    def test_name_and_dim(self):
        f = emb.FakeEmbedding()
        assert f.name == "fake" and f.dim == 64

    def test_deterministic_and_distinct(self):
        f = emb.FakeEmbedding()
        a1, a2 = f.embed(["贵州茅台"])[0], f.embed(["贵州茅台"])[0]
        b = f.embed(["五粮液"])[0]
        assert a1 == a2
        assert a1 != b

    def test_matches_spec_formula_exactly(self):
        """spec 写死：第 i 维取 digest[i % 32]，映射 (b/255)*2-1，再 L2 归一化"""
        text = "贵州茅台发布2026年半年度报告"
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = [(digest[i % 32] / 255.0) * 2.0 - 1.0 for i in range(64)]
        norm = math.sqrt(sum(v * v for v in raw))
        expected = [v / norm for v in raw]
        got = emb.FakeEmbedding().embed([text])[0]
        assert len(got) == 64
        assert all(abs(x - y) < 1e-12 for x, y in zip(got, expected))

    def test_l2_normalized_and_non_zero(self):
        vec = emb.FakeEmbedding().embed(["任意文本"])[0]
        assert abs(math.sqrt(sum(v * v for v in vec)) - 1.0) < 1e-9
        assert any(abs(v) > 1e-9 for v in vec)

    def test_empty_input(self):
        assert emb.FakeEmbedding().embed([]) == []

    def test_many_texts_not_all_identical(self):
        """不变量：不得返回「全同向量」"""
        vecs = emb.FakeEmbedding().embed([f"文本{i}" for i in range(20)])
        assert len({tuple(v) for v in vecs}) == 20


# ══ GatewayEmbedding（不真打网络）════════════════════════════════════

class TestGatewayEmbedding:
    def _provider(self, **kw) -> emb.GatewayEmbedding:
        base = dict(name="dashscope", base_url="https://example.invalid/compatible-mode/v1",
                    api_key="sk-test", model="qwen3.7-text-embedding-flash", dim=1024)
        base.update(kw)
        return emb.GatewayEmbedding(**base)

    def test_happy_path(self, monkeypatch):
        calls: list[dict] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append({"url": url, "body": json})
            return _Resp(200, _ok_payload(len(json["input"]), 1024))

        monkeypatch.setattr("httpx.post", fake_post)
        vecs = self._provider().embed(["a", "b"])
        assert len(vecs) == 2 and len(vecs[0]) == 1024
        assert calls[0]["url"].endswith("/embeddings")
        assert calls[0]["body"]["model"] == "qwen3.7-text-embedding-flash"
        # **不发送** `dimensions`：它是 OpenAI text-embedding-3 系列特有的裁剪参数，
        # 跨 provider 不通用 —— 硅基流动的 bge-m3 收到它会直接 400
        # （code 20015「参数非法」，2026-10-18 真机复现）。`dim` 只作本地维度校验。
        assert "dimensions" not in calls[0]["body"]

    def test_batch_splits_at_20(self, monkeypatch):
        sizes: list[int] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            sizes.append(len(json["input"]))
            return _Resp(200, _ok_payload(len(json["input"]), 8))

        monkeypatch.setattr("httpx.post", fake_post)
        vecs = self._provider(dim=8, batch=20).embed([f"t{i}" for i in range(45)])
        assert len(vecs) == 45
        assert sizes == [20, 20, 5]

    def test_configured_batch_over_limit_warns(self, monkeypatch, caplog):
        """实测硬上限 20：配置 25 必须被收敛，且**不能静默**"""
        monkeypatch.setattr(emb, "load_rag_config",
                            lambda: {"embedding": {"provider": "dashscope", "batch": 25}})
        with caplog.at_level("WARNING"):
            out = emb.embedding_config()
        assert out["batch"] == 20
        assert any("上限" in r.getMessage() for r in caplog.records)

    def test_non_200_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: _Resp(404, None, "no such endpoint"))
        with pytest.raises(emb.EmbeddingUnavailable) as ei:
            self._provider().embed(["a"])
        assert "404" in str(ei.value)

    def test_dim_mismatch_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: _Resp(200, _ok_payload(1, 512)))
        with pytest.raises(emb.EmbeddingUnavailable) as ei:
            self._provider(dim=1024).embed(["a"])
        assert "维度不符" in str(ei.value)

    def test_count_mismatch_raises(self, monkeypatch):
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: _Resp(200, _ok_payload(1, 1024)))
        with pytest.raises(emb.EmbeddingUnavailable):
            self._provider().embed(["a", "b"])

    def test_network_error_raises_unavailable(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("connection reset")

        monkeypatch.setattr("httpx.post", boom)
        with pytest.raises(emb.EmbeddingUnavailable):
            self._provider().embed(["a"])

    def test_missing_credentials_raises_before_network(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("缺配置时不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        with pytest.raises(emb.EmbeddingUnavailable):
            self._provider(api_key="").embed(["a"])

    def test_empty_input_no_request(self, monkeypatch):
        def forbidden(*a, **k):  # pragma: no cover
            raise AssertionError("空输入不应发起请求")

        monkeypatch.setattr("httpx.post", forbidden)
        assert self._provider().embed([]) == []


# ══ 配置与工厂 ═══════════════════════════════════════════════════════

class TestConfigAndFactory:
    def test_env_placeholder_expanded(self, monkeypatch):
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret-value")
        assert emb._expand_env("Bearer ${DASHSCOPE_API_KEY}") == "Bearer sk-secret-value"

    def test_missing_env_becomes_empty(self, monkeypatch):
        monkeypatch.delenv("NOT_SET_XYZ", raising=False)
        assert emb._expand_env("${NOT_SET_XYZ}") == ""

    def test_no_rag_section_yields_defaults(self, monkeypatch):
        monkeypatch.setattr(emb, "load_rag_config", lambda: {})
        cfg = emb.embedding_config()
        assert cfg["provider"] == "fake"
        assert cfg["batch"] == 20 and cfg["dim"] == 1024
        assert cfg["base_url"] == "" and cfg["api_key"] == ""

    def test_batch_over_limit_clamped(self, monkeypatch):
        monkeypatch.setattr(emb, "load_rag_config",
                            lambda: {"embedding": {"provider": "dashscope", "batch": 64}})
        assert emb.embedding_config()["batch"] == 20

    def test_bad_batch_value_falls_back(self, monkeypatch):
        monkeypatch.setattr(emb, "load_rag_config",
                            lambda: {"embedding": {"batch": "abc"}})
        assert emb.embedding_config()["batch"] == 20

    def test_factory_fake_without_config(self, monkeypatch):
        monkeypatch.setattr(emb, "load_rag_config", lambda: {})
        assert emb.get_embedding_provider().name == "fake"

    def test_factory_dashscope_uses_own_base_url(self, monkeypatch):
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-live")
        monkeypatch.setattr(emb, "load_rag_config", lambda: {"embedding": {
            "provider": "dashscope",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "${DASHSCOPE_API_KEY}",
            "model": "qwen3.7-text-embedding-flash", "dim": 1024}})
        p = emb.get_embedding_provider()
        assert isinstance(p, emb.GatewayEmbedding)
        assert p.name == "dashscope"
        assert p.dim == 1024
        assert p.api_key == "sk-live"

    def test_factory_local_bge_without_deps_raises(self):
        with pytest.raises(emb.EmbeddingUnavailable):
            emb.get_embedding_provider("local_bge")

    def test_factory_unknown_provider_raises(self):
        with pytest.raises(emb.EmbeddingUnavailable):
            emb.get_embedding_provider("openai")

    def test_protocol_conformance(self):
        from client.services.rag.embedding import EmbeddingProvider

        assert isinstance(emb.FakeEmbedding(), EmbeddingProvider)
        assert isinstance(emb.GatewayEmbedding(), EmbeddingProvider)
