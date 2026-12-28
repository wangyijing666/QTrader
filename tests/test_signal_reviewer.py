"""
signal_reviewer AI 信号评审测试：LLM 结构化强弱判定 + 回测对照（02-xx spec）

评审器为薄 LLM 封装（llm_call 可注入），测试聚焦：
- _parse_json 容错（纯 JSON / markdown 围栏）
- review_signal 校验（非法 verdict/score/evidence/side 抛 ValueError）
- 结构化结果字段完整
- review_backtest 从 trades 提取 entry 信号 → 逐笔评审 → baseline/filtered 对照统计
- 落库 save_review 调用（mock）；查询过滤（mock execute_query）
"""
import pytest
pytestmark = pytest.mark.integration

import math
from unittest.mock import patch

from client.services.signal_reviewer import (
    review_signal, review_backtest, _parse_json, _stats, _build_prompt,
    save_review, query_reviews,
)


# ── 辅助 ──

def _snapshot() -> dict:
    """固定因子快照"""
    return {
        "stock_code": "600519.SH", "date": "2026-08-11",
        "close": 100.0, "change_pct": 1.2, "trend": "up",
        "factors": {"rsi": 61.88, "macd_hist": 0.235, "mfi": 62.49},
        "percentiles": {"rsi": 88, "macd_hist": 52, "mfi": 80},
        "patterns": {"吞没形态": 100},
    }


def _fake_llm(verdict="strong", score=80, evidence=None, summary="量价配合"):
    """构造固定返回的 fake llm_call（evidence 为 None 时用默认证据）"""
    return lambda system, user: {
        "verdict": verdict, "score": score,
        "evidence": (evidence if evidence is not None
                     else ["MACD 金叉且量能放大", "RSI 处于高位分位"]),
        "summary": summary,
    }


def _signal(**kw) -> dict:
    base = {"strategy_key": "macd-cross", "stock_code": "600519.SH",
            "date": "2026-08-11", "signal": "buy", "price": 100.0,
            "reason": "MACD 金叉"}
    base.update(kw)
    return base


def _backtest_result() -> dict:
    """回测结果（3 笔交易：2 赢 1 亏，验证对照统计）"""
    return {
        "strategy_key": "macd-cross", "stock_code": "600519.SH",
        "trades": [
            {"entry_date": "20260710", "entry_price": 90.0, "pnl_pct": 8.0, "reason": "金叉"},
            {"entry_date": "20260725", "entry_price": 95.0, "pnl_pct": 5.0, "reason": "金叉"},
            {"entry_date": "20260805", "entry_price": 105.0, "pnl_pct": -3.0, "reason": "金叉"},
        ],
    }


# ── 1. _parse_json 容错 ──

class TestParseJson:
    def test_pure_json(self):
        """纯 JSON 直接解析"""
        assert _parse_json('{"verdict": "strong", "score": 80}')["verdict"] == "strong"

    def test_markdown_fence(self):
        """markdown 代码块围栏剥离后解析"""
        text = '```json\n{"verdict": "weak", "score": 50}\n```'
        obj = _parse_json(text)
        assert obj["verdict"] == "weak" and obj["score"] == 50

    def test_surrounding_text(self):
        """前后有杂文本时提取 JSON 对象"""
        text = '以下是评审结果：{"verdict": "reject", "score": 20} 完毕'
        assert _parse_json(text)["verdict"] == "reject"

    def test_invalid_raises(self):
        """非 JSON 抛 ValueError"""
        try:
            _parse_json("完全不是 JSON")
            assert False, "应抛 ValueError"
        except ValueError:
            pass


# ── 2. review_signal 校验与结构 ──

class TestReviewSignal:
    def test_structure(self):
        """返回结构化评审（verdict/score/evidence/summary）"""
        r = review_signal(_signal(), _snapshot(), _fake_llm())
        assert r["verdict"] == "strong"
        assert 0 <= r["score"] <= 100
        assert isinstance(r["evidence"], list) and r["evidence"]
        assert r["summary"] == "量价配合"
        assert r["strategy_key"] == "macd-cross"
        assert r["stock_code"] == "600519.SH"

    def test_llm_receives_factor_context(self):
        """llm_call 收到的 user 文本含因子与分位（评审证据完整）"""
        captured = {}

        def spy(system, user):
            captured["system"] = system
            captured["user"] = user
            return {"verdict": "strong", "score": 80,
                    "evidence": ["e1"], "summary": "s"}

        review_signal(_signal(), _snapshot(), spy)
        assert "rsi" in captured["user"] and "88%" in captured["user"]
        assert "买入" not in captured["system"] or captured["system"]

    def test_invalid_verdict_raises(self):
        """非法 verdict 抛 ValueError"""
        try:
            review_signal(_signal(), _snapshot(), _fake_llm(verdict="bogus"))
            assert False, "应抛 ValueError"
        except ValueError:
            pass

    def test_score_out_of_range_raises(self):
        """score 越界（>100 / <0 / 非数字）抛 ValueError"""
        for bad in (101, -1, "abc"):
            try:
                review_signal(_signal(), _snapshot(), _fake_llm(score=bad))
                assert False, f"score={bad} 应抛 ValueError"
            except ValueError:
                pass

    def test_missing_evidence_raises(self):
        """evidence 缺失/空列表/非列表 抛 ValueError"""
        for ev in (None, [], "not-a-list"):
            fake = (lambda system, user: {
                "verdict": "strong", "score": 80, "evidence": ev, "summary": ""})
            try:
                review_signal(_signal(), _snapshot(), fake)
                assert False, f"evidence={ev} 应抛 ValueError"
            except ValueError:
                pass

    def test_invalid_side_raises(self):
        """signal 方向非法抛 ValueError"""
        try:
            review_signal(_signal(signal="hold"), _snapshot(), _fake_llm())
            assert False, "应抛 ValueError"
        except ValueError:
            pass


# ── 3. _build_prompt 内容 ──

class TestBuildPrompt:
    def test_contains_signal_and_factors(self):
        """prompt 含信号事件 + 因子 + 分位 + 形态"""
        p = _build_prompt(_signal(), _snapshot())
        assert "macd-cross" in p and "600519.SH" in p
        assert "买入" in p or "buy" in p
        assert "rsi" in p and "88%" in p and "吞没形态" in p


# ── 4. review_backtest 回测对照 ──

class TestReviewBacktest:
    def test_extracts_entry_signals(self):
        """每笔交易提取 entry 信号并逐笔评审"""
        calls = []

        def spy(system, user):
            calls.append(user)
            return {"verdict": "strong", "score": 80,
                    "evidence": ["e"], "summary": "s"}

        with patch("client.services.signal_reviewer.build_snapshot",
                   return_value=_snapshot()) as mock_bs, \
             patch("client.services.signal_reviewer.save_review") as mock_save:
            res = review_backtest(_backtest_result(), llm_call=spy, save=True)
        assert mock_bs.call_count == 3
        assert mock_save.call_count == 3
        assert len(calls) == 3
        assert "20260710" in calls[0] and "20260725" in calls[1]

    def test_comparison_stats(self):
        """baseline（全交易）vs filtered（仅 strong/weak）对照统计正确"""
        # 3 笔交易：2 赢 1 亏。fake 前 2 笔 strong、第 3 笔 reject
        seq = iter([{"verdict": "strong", "score": 80, "evidence": ["e"], "summary": ""},
                    {"verdict": "strong", "score": 80, "evidence": ["e"], "summary": ""},
                    {"verdict": "reject", "score": 10, "evidence": ["e"], "summary": ""}])

        def fake(system, user):
            return next(seq)

        with patch("client.services.signal_reviewer.build_snapshot",
                   return_value=_snapshot()):
            res = review_backtest(_backtest_result(), llm_call=fake, save=False)
        b = res["baseline"]
        assert b["trade_count"] == 3
        assert b["win_rate"] == round(2 / 3 * 100, 2)
        assert b["total_pnl_pct"] == round(8 + 5 - 3, 2)
        f = res["filtered"]
        assert f["trade_count"] == 2
        assert f["win_rate"] == 100.0
        assert f["total_pnl_pct"] == round(8 + 5, 2)
        # reject 交易被过滤，pnl 不含 -3
        assert f["avg_pnl_pct"] == round(13 / 2, 2)

    def test_reviews_carried_with_pnl(self):
        """reviews 每项携带 trade_pnl_pct 与 verdict"""
        with patch("client.services.signal_reviewer.build_snapshot",
                   return_value=_snapshot()):
            res = review_backtest(_backtest_result(), llm_call=_fake_llm(), save=False)
        assert len(res["reviews"]) == 3
        assert {r["verdict"] for r in res["reviews"]} == {"strong"}
        assert all(r["trade_pnl_pct"] is not None for r in res["reviews"])

    def test_empty_trades(self):
        """无交易：baseline/filtered 空统计，不调 llm"""
        with patch("client.services.signal_reviewer.build_snapshot") as mock_bs:
            res = review_backtest({"strategy_key": "macd-cross",
                                   "stock_code": "600519.SH", "trades": []},
                                  llm_call=_fake_llm(), save=False)
        mock_bs.assert_not_called()
        assert res["baseline"]["trade_count"] == 0
        assert res["filtered"]["trade_count"] == 0
        assert res["reviews"] == []

    def test_snapshot_failure_skips(self):
        """单笔信号日无数据（build_snapshot 抛 ValueError）：跳过该笔不中断"""
        def flaky_bs(*a, **k):
            raise ValueError("数据不足")

        with patch("client.services.signal_reviewer.build_snapshot",
                   side_effect=flaky_bs):
            res = review_backtest(_backtest_result(), llm_call=_fake_llm(), save=False)
        assert res["reviews"] == []
        assert res["baseline"]["trade_count"] == 3  # baseline 仍统计全交易


# ── 5. _stats 统计 ──

class TestStats:
    def test_empty(self):
        s = _stats([])
        assert s["trade_count"] == 0 and s["win_rate"] == 0.0

    def test_all_win(self):
        """全赢：win_rate 100，profit_factor 无穷 → None"""
        s = _stats([5.0, 3.0])
        assert s["win_rate"] == 100.0
        assert s["profit_factor"] is None
        assert s["total_pnl_pct"] == 8.0

    def test_mixed(self):
        """有输有赢：profit_factor = 总赢 / 总亏绝对值"""
        s = _stats([10.0, -4.0, 2.0])
        assert s["win_rate"] == round(2 / 3 * 100, 2)
        assert s["profit_factor"] == round(12.0 / 4.0, 2)

    def test_all_loss(self):
        """全亏：profit_factor = 0"""
        s = _stats([-1.0, -2.0])
        assert s["profit_factor"] == 0.0


# ── 6. 落库与查询 ──

class TestPersistence:
    def test_save_review_inserts(self):
        """save_review 构造 INSERT ... ON DUPLICATE 更新，含 evidence/source"""
        row = {"strategy_key": "macd-cross", "stock_code": "600519.SH",
               "signal_date": "2026-08-11", "side": "buy", "price": 100.0,
               "reason": "金叉", "verdict": "strong", "score": 80,
               "evidence": ["e1"], "snapshot": {"trend": "up"}}
        fake_conn = _FakeConn()
        with patch("client.services.signal_reviewer.get_connection",
                   return_value=fake_conn):
            save_review(row)
        assert fake_conn.committed
        sql = fake_conn.last_sql
        assert "INSERT INTO trade_signal_review" in sql
        assert "ON DUPLICATE KEY UPDATE" in sql
        assert "source" in sql
        assert '"e1"' in fake_conn.last_params[8]  # evidence JSON
        assert fake_conn.last_params[10] == "signal_review"  # source 默认

    def test_save_review_source_param(self):
        """source 参数透传（candidate_analysis）"""
        row = {"strategy_key": "candidate", "stock_code": "600519.SH",
               "signal_date": "2026-08-11", "side": "buy",
               "reason": "候选池AI分析", "verdict": "strong", "score": 82,
               "evidence": ["e1"], "snapshot": {}}
        fake_conn = _FakeConn()
        with patch("client.services.signal_reviewer.get_connection",
                   return_value=fake_conn):
            save_review(row, source="candidate_analysis")
        assert fake_conn.last_params[10] == "candidate_analysis"

    def test_query_reviews_filters(self):
        """query_reviews 拼接过滤条件（含 source）"""
        rows = [{"id": 1, "verdict": "strong"}]
        with patch("client.services.signal_reviewer.execute_query",
                   return_value=rows) as mock_q:
            res = query_reviews(strategy_key="macd-cross", stock_code="600519.SH",
                                source="candidate_analysis")
        sql, params = mock_q.call_args[0]
        assert "strategy_key=%s" in sql and "stock_code=%s" in sql
        assert "source=%s" in sql
        assert params[:3] == ["macd-cross", "600519.SH", "candidate_analysis"]
        assert res == rows


class _FakeConn:
    """最小化连接 mock（save_review 用）"""

    def __init__(self):
        self.committed = False
        self.last_sql = ""
        self.last_params = ()

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.last_sql = sql
        self.last_params = params or ()

    def commit(self):
        self.committed = True

    def close(self):
        pass
