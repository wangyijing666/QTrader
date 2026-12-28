"""拒答决策链测试（`client/services/rag/abstention.py`；spec 90 §2.1~§2.4）

**全部离线**：`decide` 是纯函数，放宽重检的"检索"由测试注入的假 `retry` 提供，
所以这里既不连库也不打网络。

测试锁定四类契约（对应 spec §3 的三条硬验收）：

1. **四步顺序**（§2.1）：空/低分 → 放宽 → 仍低则拒答 → 达标则作答；
   并且 `top1 >= t_low` 时**不得**触发放宽（用"retry 一次都没被调用"来钉死）；
2. **不编造**（§2.4）：拒答时 `items == []`、`note` 是固定常量、`reason` 在闭集内、
   返回体除 `note`/`reason` 外没有任何自然语言字段；
3. **配置护栏**（§2.2）：越界夹取 + 缺失回落，**绝不抛异常**；
4. **量纲护栏**（§2.7-4 与风险 #3）：重排器降级为 NoOp 时禁用分数门禁，
   `rerank_score` 缺失按低分处理。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from client.services.rag import abstention as ab

ROOT = Path(__file__).resolve().parents[1]


def item(score: float | None, cid: int = 1, **extra: Any) -> dict[str, Any]:
    it: dict[str, Any] = {"chunk_id": cid, "text": "t", "score": score,
                          "source": {}, **extra}
    if score is not None:
        it["rerank_score"] = score
    return it


def evidence(items: list[dict[str, Any]], reranker: str = "dashscope") -> dict[str, Any]:
    return {"ok": True, "items": items,
            "trace": {"reranker": reranker, "bm25_n": 1, "vector_n": 1,
                      "fused_n": 1, "reranked_n": len(items), "provider": "p",
                      "bm25_mode": "fulltext", "embedding_degraded": False}}


CFG = ab.AbstentionConfig(enabled=True, t_low=0.9, t_floor=0.7, relax_rounds=1,
                          relax_min_score_step=0.1)

# 真实问题：`relax_queries` 依赖 jieba 分词，退化 query（如 "q"）会分不出检索词，
# 于是放宽根本不会发生 —— 用它测"放宽路径"会测出假通过。
Q = "贵州茅台2024年营业收入是多少"


# ══ 1. 四步决策链 ═════════════════════════════════════════════════════

class TestDecisionChain:
    def test_high_score_answers_without_relax(self):
        """★ 不变量：`top1 >= t_low` 直接作答，**不得**触发放宽重检"""
        calls: list[dict] = []
        res = ab.decide(evidence([item(0.95)]), CFG, query=Q,
                        retry=lambda a: calls.append(a) or evidence([item(0.99)]))
        assert res["verdict"] == "answer" and res["relaxed"] is False
        assert calls == [], "达标结果不得被重检搅乱"
        assert res["best_score"] == pytest.approx(0.95)

    def test_empty_results_abstain(self):
        res = ab.decide(evidence([]), CFG, query=Q, retry=lambda a: evidence([]))
        assert res["verdict"] == "abstain" and res["reason"] == ab.REASON_EMPTY
        assert res["items"] == [] and res["best_score"] is None

    def test_low_score_abstains_when_relax_finds_nothing(self):
        """首轮低分 + 放宽没捞到 → 拒答；`best_score=None`（放宽后的候选集是权威）"""
        res = ab.decide(evidence([item(0.80)]), CFG, query="贵州茅台营收",
                        retry=lambda a: evidence([]))
        assert res["verdict"] == "abstain" and res["reason"] == ab.REASON_BELOW_LOW
        assert res["best_score"] is None and res["items"] == []
        assert res["trace"]["abstain"]["attempts"][0]["top1"] is None

    def test_low_score_but_relax_hits_answers(self):
        """低分 → 放宽重检命中 → 作答（`relaxed=True`）

        注意门槛：`CFG` 的 `t_low=0.9`、`step=0.1` ⇒ 放宽轮门槛
        `max(t_floor, 0.9-0.1)=0.8`，所以放宽后要到 **0.8 以上**才算命中。
        """
        seen: list[dict] = []

        def retry(attempt: dict) -> dict:
            seen.append(attempt)
            return evidence([item(0.85)])

        res = ab.decide(evidence([item(0.80)]), CFG, query="贵州茅台营收", retry=retry)
        assert res["verdict"] == "answer" and res["relaxed"] is True
        assert res["best_score"] == pytest.approx(0.85)
        assert len(seen) == 1 and seen[0]["min_score"] == pytest.approx(0.80)

    def test_relax_hit_below_gate_does_not_answer(self):
        """放宽后仍低于放宽门槛 → 拒答（门槛是 `max(t_floor, t_low-step)`，不是 t_floor）"""
        res = ab.decide(evidence([item(0.80)]), CFG, query="贵州茅台营收",
                        retry=lambda a: evidence([item(0.75)]))
        assert res["verdict"] == "abstain" and res["best_score"] == pytest.approx(0.75)

    def test_relax_tries_rounds_until_hit(self):
        cfg = ab.AbstentionConfig(t_low=0.9, t_floor=0.3, relax_rounds=2,
                                  relax_min_score_step=0.1)
        rounds: list[float] = []

        def retry(attempt: dict) -> dict:
            rounds.append(attempt["min_score"])
            return evidence([]) if len(rounds) == 1 else evidence([item(0.75)])

        res = ab.decide(evidence([item(0.4)]), cfg, query="光库科技 2023", retry=retry)
        assert res["verdict"] == "answer" and len(rounds) == 2
        assert rounds[0] == pytest.approx(0.8) and rounds[1] == pytest.approx(0.7)
        assert "abstain" not in res["trace"], "作答路径不得挂 abstain 子块"

    def test_abstain_after_retry_reports_attempts(self):
        """`trace.abstain` 要能解释"放宽做了什么、为什么还是拒答"（面试可解释性）"""
        res = ab.decide(evidence([item(0.5)]), CFG, query="光库科技2023年营收",
                        retry=lambda a: evidence([]))
        blk = res["trace"]["abstain"]
        assert blk["relax_rounds_used"] == 1 and len(blk["attempts"]) == 1
        assert blk["t_low"] == 0.9 and blk["t_floor"] == 0.7
        assert "strategy" in blk["attempts"][0] and "top1" in blk["attempts"][0]

    def test_relax_rounds_zero_skips_retry(self):
        cfg = ab.AbstentionConfig(t_low=0.9, t_floor=0.7, relax_rounds=0)
        calls: list[Any] = []
        res = ab.decide(evidence([item(0.5)]), cfg, query=Q,
                        retry=lambda a: calls.append(a) or evidence([item(0.99)]))
        assert res["verdict"] == "abstain" and calls == []
        assert res["trace"]["abstain"]["relax_rounds_used"] == 0

    def test_retry_exception_degrades_to_abstain_not_raise(self):
        def boom(_a: dict) -> dict:
            raise RuntimeError("检索炸了")

        res = ab.decide(evidence([item(0.5)]), CFG, query=Q, retry=boom)
        assert res["verdict"] == "abstain" and res["reason"] == ab.REASON_BELOW_LOW

    def test_items_below_floor_after_retry_is_below_floor(self):
        """重检返回了片段但分数低于 `t_floor` → `below_floor`（而不是 below_low）"""
        res = ab.decide(evidence([item(0.80)]), CFG, query=Q,
                        retry=lambda a: evidence([item(0.60)]))
        assert res["verdict"] == "abstain" and res["reason"] == ab.REASON_BELOW_FLOOR


# ══ 2. 不编造 / 返回契约 ══════════════════════════════════════════════

class TestNoFabrication:
    def test_abstain_never_returns_fabricated_text(self):
        res = ab.decide(evidence([]), CFG, query=Q, retry=lambda a: evidence([]))
        assert res["items"] == [] and res["note"] == ab.NOTE_ABSTAIN
        assert res["reason"] in ab.REASONS
        # 除 note / reason 外不得出现任何自然语言字段
        allowed = {"ok", "verdict", "items", "note", "reason", "best_score", "relaxed",
                   "score_scale_warning", "trace"}
        assert set(res) <= allowed

    def test_answer_contract(self):
        res = ab.decide(evidence([item(0.95), item(0.93, cid=2)]), CFG, query=Q)
        assert res["verdict"] == "answer" and res["items"] and res["note"] == ""
        assert res["best_score"] == pytest.approx(max(i["rerank_score"] for i in res["items"]))

    def test_answer_keeps_spec89_keys(self):
        """只增字段：spec 89 的 `ok`/`verdict`/`items`/`trace` 一个都不许少"""
        res = ab.decide(evidence([item(0.95)]), CFG, query=Q)
        assert {"ok", "verdict", "items", "trace"} <= set(res) and res["ok"] is True

    def test_disabled_returns_upstream_result(self):
        """`enabled=false` → 完全不介入（回退路径，§2.7-4）"""
        ev = evidence([item(0.01)])
        res = ab.decide(ev, ab.AbstentionConfig(enabled=False, t_low=0.99), query=Q)
        assert res["verdict"] == "answer" and res["items"] == ev["items"]
        assert res["best_score"] == pytest.approx(0.01) and res["note"] == ""

    def test_missing_score_triggers_low_branch(self):
        """`rerank_score` 缺失 → 视为低分（宁可拒答，不给未评分结果开绿灯）"""
        res = ab.decide(evidence([item(None)]), CFG, query=Q, retry=lambda a: evidence([]))
        assert res["verdict"] == "abstain"
        assert res["trace"]["abstain"]["missing_score"] is True

    def test_unnormalized_score_sets_scale_warning(self):
        """未归一分数（>1）必须被**如实报告**，不得猜测量纲

        这种分数一定 ≥ `t_low`（护栏把 `t_low` 夹在 ≤1），所以走**作答**路径 →
        标志位作为顶层字段回传。`trace.abstain.score_scale_warning` 那条分支在
        `t_low <= 1` 的护栏下**不可达**（任何 >1 的分数都会直接作答），
        代码里仍按 §2.4 保留该字段（见 §7 变更记录的口径澄清）。
        """
        res = ab.decide(evidence([item(7.5)]), ab.AbstentionConfig(t_low=0.9, t_floor=0.7),
                        query=Q, retry=lambda a: evidence([]))
        assert res["verdict"] == "answer" and res["score_scale_warning"] is True

    def test_scale_warning_false_when_normalized(self):
        res = ab.decide(evidence([item(0.95)]), CFG, query=Q)
        assert res["score_scale_warning"] is False

    def test_reason_values_are_closed_set(self):
        """`reason` 不得自造（闭集断言；作答不带 reason）"""
        outs = [
            ab.decide(evidence([]), CFG, query=Q, retry=lambda a: evidence([])),
            ab.decide(evidence([item(0.1)]), CFG, query=Q, retry=lambda a: evidence([])),
            ab.decide(evidence([item(0.8)]), CFG, query=Q,
                      retry=lambda a: evidence([item(0.6)])),
        ]
        assert all(o["verdict"] == "abstain" for o in outs)
        assert all(o["reason"] in ab.REASONS for o in outs)
        assert {o["reason"] for o in outs} == {ab.REASON_EMPTY, ab.REASON_BELOW_LOW,
                                              ab.REASON_BELOW_FLOOR}
        assert "reason" not in ab.decide(evidence([item(0.95)]), CFG, query=Q)


# ══ 3. 量纲护栏（NoOp）═══════════════════════════════════════════════

class TestScaleGuardrail:
    def test_noop_reranker_disables_score_gate(self):
        """★ NoOp 的分数是 RRF 融合分（~0.02）—— 照 t_low=0.9 卡会让**所有**查询拒答"""
        res = ab.decide(evidence([item(0.02)], reranker="noop"), CFG, query=Q)
        assert res["verdict"] == "answer", "重排降级时不得用分数门禁"

    def test_noop_still_abstains_on_empty_recall(self):
        res = ab.decide(evidence([], reranker="noop"), CFG, query=Q,
                        retry=lambda a: evidence([], reranker="noop"))
        assert res["verdict"] == "abstain"
        assert res["trace"]["abstain"]["scale_mismatch"] is True

    def test_real_reranker_applies_score_gate(self):
        res = ab.decide(evidence([item(0.02)], reranker="dashscope"), CFG, query=Q,
                        retry=lambda a: evidence([]))
        assert res["verdict"] == "abstain"
        assert res["trace"]["abstain"]["scale_mismatch"] is False


# ══ 4. 配置护栏（§2.2：越界夹取、缺失回落、绝不抛）══════════════════════

class TestConfigGuards:
    def test_defaults_when_missing(self):
        cfg = ab.load_abstention_config({})
        assert cfg.enabled is True and cfg.t_low == ab.DEFAULTS.t_low
        assert cfg.t_floor == ab.DEFAULTS.t_floor

    @pytest.mark.parametrize("raw,field,expected", [
        ({"t_low": 0.0}, "t_low", 0.01),              # 0 越界 → 夹到 0.01
        ({"t_low": 5.0}, "t_low", 1.0),               # >1 → 夹到 1.0
        ({"t_low": "abc"}, "t_low", ab.DEFAULTS.t_low),   # 非法 → 回落
        ({"relax_rounds": 9}, "relax_rounds", 2),     # 超 2 → 夹取
        ({"relax_rounds": -3}, "relax_rounds", 0),
        ({"relax_min_score_step": 0.9}, "relax_min_score_step", 0.2),
        ({"relax_min_score_step": 0.0}, "relax_min_score_step", 0.001),
    ])
    def test_clamping(self, raw: dict, field: str, expected: Any):
        cfg = ab.load_abstention_config(raw)
        assert getattr(cfg, field) == pytest.approx(expected)

    def test_floor_must_be_below_low(self):
        """★ `t_floor >= t_low` 是配置错误：会让决策链退化成"要么直接作答、要么永远拒答\""""
        cfg = ab.load_abstention_config({"t_low": 0.5, "t_floor": 0.9})
        assert cfg.t_floor < cfg.t_low
        assert cfg.t_floor == pytest.approx(0.49)

    def test_floor_never_negative(self):
        cfg = ab.load_abstention_config({"t_low": 0.01, "t_floor": 0.5})
        assert 0.0 <= cfg.t_floor < cfg.t_low

    @pytest.mark.parametrize("raw,expected", [
        ({}, True), ({"enabled": False}, False), ({"enabled": "false"}, False),
        ({"enabled": "true"}, True), ({"enabled": "嗯"}, True), ({"enabled": None}, True),
    ])
    def test_enabled_parsing(self, raw: dict, expected: bool):
        assert ab.load_abstention_config(raw).enabled is expected

    def test_never_raises_on_garbage(self):
        """任何畸形输入都只降级、不抛（对齐 chat_budget 的降级风格）"""
        for raw in ({"t_low": None, "t_floor": [], "relax_rounds": {}, "enabled": []},
                    {"t_low": "0.5", "t_floor": "0.2"},
                    {"t_low": True, "t_floor": False}):
            cfg = ab.load_abstention_config(raw)
            assert 0.0 <= cfg.t_floor < cfg.t_low <= 1.0
            assert 0 <= cfg.relax_rounds <= 2


# ══ 5. 放宽重检（§2.3）═══════════════════════════════════════════════

class TestRelaxQueries:
    def test_four_strategies_recorded_and_min_score_never_below_floor(self):
        cfg = ab.AbstentionConfig(t_low=0.9, t_floor=0.7, relax_rounds=2,
                                  relax_min_score_step=0.1)
        got = ab.relax_queries("请问 600519 贵州茅台 2024年营收是多少", "600519.SH", cfg,
                               date_from="2025-06-30", vocab=["贵州茅台"])
        assert len(got) == 2
        parts = set(got[0]["strategy"].split("+"))
        assert {"strip_stopwords", "extract_entities", "lower_threshold",
                "widen_window"} <= parts
        assert all(f in ab.STRATEGIES for f in parts), "strategy 分量必须在闭集内"
        for i, a in enumerate(got, 1):
            assert a["min_score"] == pytest.approx(max(0.7, 0.9 - 0.1 * i))
            assert a["min_score"] >= cfg.t_floor, "放宽不得越过 t_floor"
        assert got[0]["date_from"] < "2025-06-30", "窗口应向前扩展"
        assert "600519.SH" in got[0]["query"]

    def test_words_deduped_and_question_words_dropped(self):
        got = ab.relax_queries("光库科技2023年营业收入是多少？", None, CFG, vocab=["光库科技"])
        q = got[0]["query"]
        assert "多少" not in q and "？" not in q
        assert q.split().count("光库科技") == 1

    def test_no_widen_without_date_from(self):
        got = ab.relax_queries("光库科技营收", None, CFG)
        assert "widen_window" not in got[0]["strategy"].split("+")
        assert got[0]["date_from"] is None

    def test_empty_after_strip_is_equivalent_skipped(self):
        """全是停用词 → 放宽后没有一个检索词 → 等价，跳过（不浪费一次检索）"""
        assert ab.relax_queries("请问 是多少 吗", None, CFG) == []

    def test_relax_rounds_zero_produces_nothing(self):
        assert ab.relax_queries("光库科技营收", None,
                                ab.AbstentionConfig(relax_rounds=0)) == []

    def test_code_entity_normalized(self):
        got = ab.relax_queries("600519 的营收", None, CFG)
        assert "600519.SH" in got[0]["query"]

    def test_bad_date_is_not_widened(self):
        got = ab.relax_queries("光库科技营收", None, CFG, date_from="不是日期")
        assert got[0]["date_from"] is None


# ══ 6. 默认值与实测报告一致（§2.2 定值纪律）════════════════════════════

class TestThresholdsComeFromReport:
    def _settings(self) -> dict:
        raw = yaml.safe_load((ROOT / "client" / "settings.yaml").read_text(encoding="utf-8"))
        return raw["rag"]["abstention"]

    def test_default_matches_report(self):
        """`settings.yaml` 的阈值必须等于扫描报告的定稿值（不是拍脑袋）"""
        report = json.loads(
            (ROOT / "tests" / "eval" / "reports" / "abstain_sweep.json").read_text(
                encoding="utf-8"))
        chosen = report.get("chosen") or {}
        assert chosen, "扫描报告里必须有 chosen（定稿阈值）"
        cfg = self._settings()
        assert cfg["t_low"] == pytest.approx(chosen["t_low"]), \
            f"settings t_low={cfg['t_low']} 与报告 {chosen['t_low']} 不一致 —— 改阈值必须重跑扫描"
        assert cfg["t_floor"] == pytest.approx(chosen["t_floor"])

    def test_code_default_matches_settings(self):
        """代码默认值（`AbstentionConfig`）也不许与 settings.yaml 漂移"""
        cfg = self._settings()
        assert ab.DEFAULTS.t_low == pytest.approx(cfg["t_low"])
        assert ab.DEFAULTS.t_floor == pytest.approx(cfg["t_floor"])
        assert ab.DEFAULTS.relax_rounds == cfg["relax_rounds"]
        assert ab.DEFAULTS.relax_min_score_step == pytest.approx(cfg["relax_min_score_step"])

    def test_report_is_two_dimensional_and_has_data_version(self):
        """报告必须带 `data_version` 与**二维**扫描表（一维扫描是 spec 89 的临时产物）"""
        report = json.loads(
            (ROOT / "tests" / "eval" / "reports" / "abstain_sweep.json").read_text(
                encoding="utf-8"))
        assert report["data_version"] == (ROOT / "tests" / "eval" / "rag" /
                                         "data_version.txt").read_text(
            encoding="utf-8").strip()
        assert report.get("two_dimensional_sweep") is True
        assert report.get("grid"), "必须有扫描网格"
        assert report.get("relaxed_probe"), "二维扫描必须包含放宽重检的实测探测"
