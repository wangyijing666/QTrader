"""runner 的「重排降级」守卫（spec 89 §2.8 / spec 90 的阈值定值纪律）

**为什么需要它**：上游额度或 TPM 限流会让重排**静默**回退 `NoOpReranker`，此时
`rerank_score` 其实是 RRF 融合分（量级 ~0.016），与真实重排分的 `[0,1]` 不是一把尺子。
**2026-10-17 与 2026-10-18 各踩过一次**，两次都是先拿到一份看起来正常的指标、
事后才发现分数被换过。故 runner 必须**在跑的过程中**计数，并在有降级时拒绝出报告。

这里只测「计数与判定」这一层（不连库、不打网络）：`run_mode` 读的是 `ctx["search"]`
注入进来的 evidence，所以用可编程的假 search 就能覆盖。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from tests.eval.rag import runner


def _ctx(reranker_name: str, *, force_noop: bool = False) -> dict:
    """构造最小 ctx：`search` 返回固定 evidence，`trace.reranker` 可控"""

    def fake_search(question, top_k=5, cfg=None, **kw):
        return {"ok": True,
                "items": [{"chunk_id": 1, "doc_id": 1, "text": "t",
                           "score": 0.5, "rerank_score": 0.9}],
                "trace": {"reranker": reranker_name, "provider": "siliconflow"}}

    return {"search": fake_search, "force_noop_reranker": force_noop,
            "raw_cfg": {}, "rerank_extra": {}, "abstention_cfg": None}


def _cases(n: int) -> list[dict]:
    return [{"id": f"c{i}", "question": f"q{i}", "gold_chunk_ids": [1],
             "should_abstain": False} for i in range(n)]


class TestDegradationGuard:
    def test_counts_silent_fallback_to_noop(self):
        """重排只剩 noop（额度/限流降级）→ 逐条计数"""
        r = runner.run_mode("hybrid_rerank", _cases(3), _ctx("noop"))
        assert r["n_reranker_degraded"] == 3

    def test_healthy_reranker_counts_zero(self):
        r = runner.run_mode("hybrid_rerank", _cases(3), _ctx("siliconflow"))
        assert r["n_reranker_degraded"] == 0

    def test_forced_noop_is_not_a_degradation(self):
        """`--reranker noop` 是对照轴（故意为之），不能算降级 —— 否则干净对照跑不了"""
        r = runner.run_mode("hybrid_rerank", _cases(2), _ctx("noop", force_noop=True))
        assert r["n_reranker_degraded"] == 0

    def test_bm25_mode_has_no_reranker_notion(self):
        """bm25 模式本就不重排，不该被算成降级"""
        ctx = {"bm25_search": lambda db, q, k, f: ([], []), "raw_cfg": {}, "db": None}
        r = runner.run_mode("bm25", _cases(2), ctx)
        assert r["n_reranker_degraded"] == 0

    def test_missing_trace_does_not_crash(self):
        """evidence 没有 trace（老调用方）→ 不崩、不算降级"""
        def search(question, top_k=5, cfg=None, **kw):
            return {"ok": True, "items": [], "trace": {}}

        ctx = {"search": search, "raw_cfg": {}, "rerank_extra": {}, "abstention_cfg": None}
        r = runner.run_mode("hybrid_rerank", _cases(1), ctx)
        assert r["n_reranker_degraded"] == 0
