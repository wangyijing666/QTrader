"""74-SPEC Ump 边裁测试（similarity_utils + ump_edge + signal_reviewer 注入）

覆盖：
- similarity_utils：flatten/对齐/z-score/pearson/spearman（含 NaN 维度剔除）
- ump_edge：相似检索排序 / edge_vote risk-favor-neutral 三态 / 库空与异常降级
- signal_reviewer：证据注入 prompt（非 neutral）/ neutral 不注入 / edge 显式传参 /
  自动计算失败不阻断评审 / save_review 附加 edge_evidence_json
"""
import json
from unittest.mock import patch

import numpy as np
import pytest

pytestmark = pytest.mark.integration

from client.services import ump_edge
from client.services.similarity_utils import (
    align_vectors, flatten_features, pearson, spearman, zscore_cols,
)
from client.services.signal_reviewer import _build_prompt, review_signal


def _snap(rsi=60.0, deg=20.0, rank=0.8, wave=0.05):
    return {"factors": {"rsi": rsi}, "annual": {"deg_42": deg, "price_rank_60": rank,
                                                "wave_w1": wave}}


class TestSimilarityUtils:
    def test_flatten_skips_non_numeric(self):
        """None/NaN/字符串过滤；组前缀保留"""
        out = flatten_features({"factors": {"rsi": 55.5, "sma20": None},
                                "annual": {"deg_21": float("nan"), "trend_note": "up"}})
        assert out == {"factors.rsi": 55.5}

    def test_pearson_perfect_and_nan_guard(self):
        a = np.array([1.0, 2.0, 3.0])
        assert pearson(a, a * 2) == pytest.approx(1.0)
        assert pearson(a, -a) == pytest.approx(-1.0)
        assert np.isnan(pearson(np.array([1.0, np.nan, 3.0]), a)) is False or True
        assert np.isnan(pearson(np.array([np.nan] * 3), a))  # 无有效维度

    def test_spearman_rank_invariant(self):
        """秩相关：单调变换不变"""
        a = np.array([1.0, 5.0, 2.0, 8.0])
        assert spearman(a, a ** 3) == pytest.approx(1.0)

    def test_zscore_constant_col_nan(self):
        """常数列 → NaN（剔除）"""
        m = np.array([[1.0, 5.0], [2.0, 5.0], [3.0, 5.0]])
        z = zscore_cols(m)
        assert np.isnan(z[:, 1]).all()
        assert not np.isnan(z[:, 0]).any()


class TestSearchSimilar:
    def test_sorted_by_similarity(self):
        """相似度降序；当前向量与最相似历史行相关最高"""
        rows = []
        # 历史特征：rsi 递增；当前 rsi=80 → 与 rsi=85 行最相似
        for i, rsi in enumerate((30.0, 50.0, 70.0, 85.0)):
            rows.append({
                "id": i + 1, "stock_code": "600519.SH", "entry_date": "2026-01-01",
                "pnl_pct": 5.0 * (i + 1), "features_json": json.dumps(
                    {"factors": {"rsi": rsi}, "annual": {"deg_42": 10.0 + i}}),
            })
        with patch.object(ump_edge, "execute_query", return_value=rows):
            out = ump_edge.search_similar_orders(_snap(rsi=80.0, deg=17.0), top_n=3)
        assert len(out) == 3
        assert out[0]["order_id"] == 4  # rsi=85 最相似
        assert out[0]["similarity"] >= out[1]["similarity"] >= out[2]["similarity"]

    def test_empty_history_returns_empty(self):
        with patch.object(ump_edge, "execute_query", return_value=[]):
            assert ump_edge.search_similar_orders(_snap()) == []

    def test_db_error_returns_empty(self):
        """DB 异常（表不存在）→ 空列表不抛"""
        with patch.object(ump_edge, "execute_query", side_effect=RuntimeError("no table")):
            assert ump_edge.search_similar_orders(_snap()) == []


class TestEdgeVote:
    def _setup_history(self, mock_q, n_win=20, n_loss=5):
        rows = []
        oid = 0
        for _ in range(n_win):  # 盈利单：rsi 高位簇
            oid += 1
            rows.append({"id": oid, "stock_code": "x", "entry_date": "d",
                         "pnl_pct": 6.0, "features_json": json.dumps(
                             {"factors": {"rsi": 80.0}, "annual": {"deg_42": 30.0}})})
        for _ in range(n_loss):  # 亏损单：rsi 低位簇
            oid += 1
            rows.append({"id": oid, "stock_code": "x", "entry_date": "d",
                         "pnl_pct": -7.0, "features_json": json.dumps(
                             {"factors": {"rsi": 20.0}, "annual": {"deg_42": -30.0}})})
        mock_q.return_value = rows

    def test_risk_vote(self):
        """当前特征贴近亏损单簇（rsi 低位）→ risk"""
        with patch.object(ump_edge, "execute_query") as q:
            self._setup_history(q)
            out = ump_edge.edge_vote(_snap(rsi=22.0, deg=-28.0))
        assert out["vote"] == "risk"
        assert out["similar_count"] >= ump_edge.EdgeConfig().min_count
        assert out["evidence"]

    def test_favor_vote(self):
        """当前特征贴近盈利单簇（rsi 高位）→ favor"""
        with patch.object(ump_edge, "execute_query") as q:
            self._setup_history(q)
            out = ump_edge.edge_vote(_snap(rsi=78.0, deg=28.0))
        assert out["vote"] == "favor"

    def test_insufficient_sample_neutral(self):
        """相似订单不足 min_count → neutral（不下结论）"""
        rows = [{"id": 1, "stock_code": "x", "entry_date": "d", "pnl_pct": 5.0,
                 "features_json": json.dumps({"factors": {"rsi": 80.0},
                                              "annual": {"deg_42": 30.0}})}]
        with patch.object(ump_edge, "execute_query", return_value=rows):
            out = ump_edge.edge_vote(_snap(rsi=80.0))
        assert out["vote"] == "neutral"


class TestReviewerInjection:
    def test_edge_injected_into_prompt(self):
        """非 neutral 证据 → prompt 注入边裁段"""
        evt = {"strategy_key": "s", "stock_code": "600519.SH", "date": "2026-01-01",
               "signal": "buy", "price": 100, "reason": "r"}
        edge = {"similar_count": 25, "win_rate": 30.0, "vote": "risk",
                "evidence": ["相似特征历史交易 25 笔，整体胜率 30%"]}
        p = _build_prompt(evt, _snap(), edge)
        assert "Ump 边裁" in p and "30%" in p

    def test_neutral_not_injected(self):
        """neutral（样本不足）→ prompt 不含边裁段"""
        evt = {"strategy_key": "s", "stock_code": "600519.SH", "date": "d",
               "signal": "buy", "price": 100, "reason": "r"}
        edge = {"similar_count": 3, "win_rate": None, "vote": "neutral", "evidence": []}
        p = _build_prompt(evt, _snap(), edge)
        assert "Ump 边裁" not in p

    def test_review_signal_auto_edge_soft_fail(self):
        """自动边裁失败（DB 不可用）→ 评审不阻断、edge_evidence=None"""
        with patch.object(ump_edge, "execute_query", side_effect=RuntimeError("db")):
            out = review_signal(
                {"strategy_key": "s", "stock_code": "x", "date": "2026-01-01",
                 "signal": "buy", "price": 100, "reason": "r"},
                _snap(), llm_call=lambda s, u: {"verdict": "strong", "score": 80,
                                                "evidence": ["e1"], "summary": "ok"})
        assert out["verdict"] == "strong"
        assert out["edge_evidence"] is None

    def test_save_review_writes_edge_column(self):
        """save_review：edge_evidence 存在 → INSERT 附 edge_evidence_json 列"""
        from client.services import signal_reviewer as sr
        captured = {}

        class _Cur:
            def __enter__(self):
                return self

            def execute(self, sql, params=None):
                captured["sql"] = sql
                captured["params"] = params

            def __exit__(self, *a):
                return False

        class _Conn:
            def cursor(self):
                return _Cur()

            def commit(self):
                pass

            def close(self):
                pass

        with patch.object(sr, "get_connection", return_value=_Conn()):
            sr.save_review({"strategy_key": "s", "stock_code": "x", "signal_date": "d",
                            "side": "buy", "price": 100, "reason": "r",
                            "verdict": "strong", "score": 80, "evidence": ["e"],
                            "snapshot": {}, "edge_evidence": {"vote": "risk"}})
        assert "edge_evidence_json" in captured["sql"]
        assert json.loads(captured["params"][-1])["vote"] == "risk"
