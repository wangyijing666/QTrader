"""融合层契约测试（spec 89 §2.5）

重点锁住 RRF 的**准确公式**（`1/(k+rank)`、rank 从 1 起）与「只出现一路不稀释」，
以及 weighted 的 min-max 归一化与退化边界（全同分）。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.rag.fusion import RRF_K, fuse, rrf, weighted
from client.services.rag.vector_store import Hit


def _hit(cid: int, score: float = 0.0, text: str = "") -> Hit:
    return Hit(chunk_id=cid, doc_id=1, text=text or f"t{cid}", score=score)


class TestRRF:
    def test_exact_formula(self):
        """score = 1/(k+rank)，rank 从 1 起 —— 逐值手算核对"""
        a = [_hit(1), _hit(2)]          # 1 名次1, 2 名次2
        b = [_hit(2), _hit(3)]          # 2 名次1, 3 名次2
        out = {h.chunk_id: h.score for h in rrf([a, b], k=60, limit=None)}
        assert out[1] == pytest.approx(1 / 61)
        assert out[3] == pytest.approx(1 / 62)
        assert out[2] == pytest.approx(1 / 62 + 1 / 61)   # 两路都命中 → 累加

    def test_doc_in_both_lists_ranks_higher(self):
        a = [_hit(1), _hit(2)]
        b = [_hit(2), _hit(3)]
        out = rrf([a, b], limit=None)
        assert out[0].chunk_id == 2

    def test_single_route_keeps_its_order(self):
        a = [_hit(7), _hit(8), _hit(9)]
        assert [h.chunk_id for h in rrf([a, []], limit=None)] == [7, 8, 9]

    def test_empty_inputs(self):
        assert rrf([[], []]) == []
        assert rrf([]) == []

    def test_limit_truncates(self):
        a = [_hit(i) for i in range(200)]
        assert len(rrf([a], limit=80)) == 80
        assert len(rrf([a], limit=None)) == 200

    def test_k_must_be_positive(self):
        with pytest.raises(ValueError):
            rrf([[_hit(1)]], k=0)

    def test_dedup_by_chunk_id(self):
        a = [_hit(1), _hit(1), _hit(2)]     # 同一路里重复出现
        out = rrf([a], limit=None)
        assert [h.chunk_id for h in out] == [1, 2]

    def test_tie_broken_by_chunk_id_for_determinism(self):
        """同分时按 chunk_id 升序，保证结果可复现（幂等要求）"""
        a = [_hit(5)]
        b = [_hit(3)]
        assert [h.chunk_id for h in rrf([a, b], limit=None)] == [3, 5]

    def test_preserves_hit_payload_and_resets_rerank_score(self):
        a = [Hit(chunk_id=1, doc_id=9, text="正文", score=0.4, breadcrumb="B",
                 source={"source_type": "report"}, rerank_score=0.7)]
        out = rrf([a], limit=None)[0]
        assert out.text == "正文" and out.breadcrumb == "B"
        assert out.source["source_type"] == "report"
        assert out.doc_id == 9
        assert out.score == pytest.approx(1 / 61)
        assert out.rerank_score == 0.7          # 融合不动 rerank_score


class TestWeighted:
    def test_minmax_then_weight(self):
        a = [_hit(1, score=10.0), _hit(2, score=0.0)]   # 归一化 1.0 / 0.0
        b = [_hit(2, score=5.0), _hit(3, score=0.0)]    # 归一化 1.0 / 0.0
        out = {h.chunk_id: h.score for h in weighted([a, b], alpha=0.5, limit=None)}
        assert out[1] == pytest.approx(0.5 * 1.0)
        assert out[2] == pytest.approx(0.5 * 0.0 + 0.5 * 1.0)
        assert out[3] == pytest.approx(0.5 * 0.0)

    def test_alpha_extremes_put_the_weighted_route_first(self):
        """alpha 取极值时把对应路排在前面

        **注意（有意行为）**：`alpha=1.0` 时只出现在向量路的文档**仍会留在结果里**，
        分数为 `0.0` —— spec 只说「归一化后加权」，没说丢弃 0 分项。
        实际影响可控：0 分项排序垫底，`fused_limit=80` 截断时会被先砍掉。
        """
        a = [_hit(1, score=1.0)]
        b = [_hit(2, score=1.0)]
        out = weighted([a, b], alpha=1.0, limit=None)
        assert [h.chunk_id for h in out] == [1, 2]
        assert out[0].score == pytest.approx(1.0)
        assert out[1].score == pytest.approx(0.0)
        out0 = weighted([a, b], alpha=0.0, limit=None)
        assert [h.chunk_id for h in out0] == [2, 1]

    def test_all_equal_scores_are_treated_as_best(self):
        """全同分时 min-max 分母为 0 → 在列者一律记 1.0（出现即最优）"""
        a = [_hit(1, score=3.0), _hit(2, score=3.0)]
        out = {h.chunk_id: h.score for h in weighted([a, []], alpha=0.5, limit=None)}
        assert out[1] == pytest.approx(0.5) and out[2] == pytest.approx(0.5)

    def test_invalid_alpha_raises(self):
        with pytest.raises(ValueError):
            weighted([[_hit(1)]], alpha=1.5)

    def test_empty(self):
        assert weighted([[], []]) == []


class TestFuse:
    def test_default_is_rrf_k60(self):
        assert RRF_K == 60
        a, b = [_hit(1)], [_hit(2)]
        assert [h.chunk_id for h in fuse([a, b], limit=None)] == [1, 2]

    def test_weighted_mode(self):
        a = [_hit(1, score=1.0)]
        b = [_hit(2, score=1.0)]
        out = fuse([a, b], mode="weighted", alpha=1.0, limit=None)
        assert out[0].chunk_id == 1

    def test_unknown_mode_raises_not_silent(self):
        with pytest.raises(ValueError):
            fuse([[_hit(1)]], mode="bm25_only")

    def test_fused_limit_default(self):
        a = [_hit(i) for i in range(200)]
        assert len(fuse([a])) == 80          # spec: fused_limit = 80
