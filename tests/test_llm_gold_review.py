"""LLM 复核判官测试（`demo/_llm_gold_review.py`；spec 89 §2.8 的 **LLM 复核**路径）

**全部离线**：不调模型（`httpx.post` 一律 monkeypatch 成假响应），只锁四类契约：

1. **输出解析**：完整 JSON / 围栏 / 前后废话 / **被截断的 JSON（抢救）** / 垃圾 → None；
   verdict 必须在闭集内；
2. **语义归一化**（`accept`）：判官会说出方向不符或等价于"什么都不改"的判定
   （实测 `qwen3.8-max` 对一条**已标应拒答**的用例回 `flip_to_abstain`）——
   原样落盘会被 `_apply_gold_review` 以「方向不符」整份拒绝，故必须在此归一化；
3. **证据逐字核验**（宿主侧确定性断言）：空白无关，但改写/拼接/空串一律不过；
4. **调用层**：4xx 不重试（协议不支持重试无意义）且必须带上响应体原因；5xx 才重试。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "demo") not in sys.path:
    sys.path.insert(0, str(ROOT / "demo"))


def _load(name: str, rel: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


judge = _load("_llm_gold_review", "demo/_llm_gold_review.py")
applier = _load("_apply_gold_review", "demo/_apply_gold_review.py")


def _case(cid: str = "rag-0001", *, abstain: bool = False, gold: list[int] | None = None
          ) -> dict[str, Any]:
    return {"id": cid, "question": "甲公司2023年营收是多少？",
            "gold_chunk_ids": gold if gold is not None else ([] if abstain else [11]),
            "gold_doc_ids": [], "should_abstain": abstain, "tag": "600000.SH/A"}


def _judgement(verdict: str, bid: Any = None, **kw: Any) -> dict[str, Any]:
    return {"model": "fake", "ok": True, "verdict": verdict, "best_chunk_id": bid,
            "evidence_span": kw.get("span", "营收 12.34 亿元"), "confidence": 0.9,
            "reason": kw.get("reason", "因为所以")}


# ══ 1. 输出解析 ═══════════════════════════════════════════════════════

class TestParseJudgement:
    def test_plain_json(self):
        got = judge.parse_judgement('{"verdict": "ok", "best_chunk_id": null, '
                                    '"evidence_span": "x", "confidence": 0.9, "reason": "r"}')
        assert got and got["verdict"] == "ok" and "_salvaged" not in got

    def test_fenced_and_surrounded_by_prose(self):
        text = ('好的，我的判断如下：\n```json\n{"verdict": "fix_gold", '
                '"best_chunk_id": 42, "evidence_span": "e", "confidence": 0.8, "reason": "r"}\n```\n以上。')
        got = judge.parse_judgement(text)
        assert got and got["verdict"] == "fix_gold" and got["best_chunk_id"] == 42

    def test_truncated_json_is_salvaged_and_flagged(self):
        """token 额度烧在独白上导致 JSON 断掉时，按字段抢救并**标出来**"""
        text = ('{"verdict": "flip_to_answerable", "best_chunk_id": 77, '
                '"evidence_span": "2023 年营收 12.34 亿元", "confidence": 0.85, "reason": "候选片')
        got = judge.parse_judgement(text)
        assert got and got["verdict"] == "flip_to_answerable"
        assert got["best_chunk_id"] == 77 and got["_salvaged"] is True

    @pytest.mark.parametrize("text", [
        "", "没有任何 JSON", '{"verdict": "maybe_ok"}', '{"verdict": 3}',
        "The gold chunk contains the answer, so I would say it is fine.",
    ])
    def test_unparseable_returns_none(self, text: str):
        assert judge.parse_judgement(text) is None


# ══ 2. 语义归一化 ═════════════════════════════════════════════════════

class TestAcceptNormalization:
    def test_flip_to_abstain_on_abstain_case_becomes_ok(self):
        got = judge.accept(_judgement("flip_to_abstain"), _case(abstain=True),
                           set(), {21, 22})
        assert got["usable"] and got["verdict"] == "ok"
        assert "已是应拒答" in got["normalized"]

    def test_flip_to_abstain_on_answerable_stays(self):
        got = judge.accept(_judgement("flip_to_abstain"), _case(), {11}, {11, 12})
        assert got["usable"] and got["verdict"] == "flip_to_abstain"

    def test_fix_gold_on_abstain_case_is_unusable(self):
        got = judge.accept(_judgement("fix_gold", 22), _case(abstain=True), set(), {21, 22})
        assert not got["usable"] and "flip_to_answerable" in got["reject"]

    def test_fix_gold_picking_current_gold_becomes_ok(self):
        got = judge.accept(_judgement("fix_gold", 11), _case(gold=[11]), {11}, {11, 12})
        assert got["usable"] and got["verdict"] == "ok"

    @pytest.mark.parametrize("bid", [999, None, "11"])
    def test_fix_gold_outside_candidate_whitelist_is_unusable(self, bid: Any):
        got = judge.accept(_judgement("fix_gold", bid), _case(), {11}, {11, 12})
        assert not got["usable"] and "白名单" in got["reject"]

    def test_flip_to_answerable_on_answerable_case_is_unusable(self):
        got = judge.accept(_judgement("flip_to_answerable", 12), _case(), {11}, {11, 12})
        assert not got["usable"] and "方向不符" in got["reject"]

    def test_flip_to_answerable_needs_candidate_id(self):
        got = judge.accept(_judgement("flip_to_answerable", None), _case(abstain=True),
                           set(), {21})
        assert not got["usable"]

    def test_ok_and_drop_are_usable(self):
        assert judge.accept(_judgement("ok"), _case(), {11}, {11})["usable"]
        assert judge.accept(_judgement("drop"), _case(), {11}, {11})["usable"]


# ══ 3. 证据逐字核验 ═══════════════════════════════════════════════════

class TestEvidenceVerified:
    def test_exact_and_whitespace_insensitive(self):
        text = "公司 2023 年实现营收 12.34 亿元；\n同比增长 36.63%。"
        assert judge.evidence_verified("营收 12.34 亿元", text)
        assert judge.evidence_verified("营收12.34亿元", text)          # 空白无关
        assert judge.evidence_verified("同比增长36.63%", text)

    @pytest.mark.parametrize("span", ["", "   　", "营收 99.99 亿元", "12.34亿元营收"])
    def test_rewritten_or_absent_span_fails(self, span: str):
        text = "公司 2023 年实现营收 12.34 亿元；同比增长 36.63%。"
        assert not judge.evidence_verified(span, text)


# ══ 4. 提示词与调用层 ═════════════════════════════════════════════════

class TestPromptAndTransport:
    def _chunk(self, cid: int, text: str, score: float | None = 0.9) -> dict[str, Any]:
        return {"chunk_id": cid, "text": text, "doc_id": 1, "breadcrumb": "",
                "char_len": len(text), "score": score,
                "doc": {"title": "T", "stock_code": "600000.SH",
                        "published_at": "2025-04-01", "url": "", "source_type": "report"}}

    def test_prompt_contains_gold_full_text_and_candidate_ids(self):
        long_text = "甲" * (judge.CAND_CHARS + 200)
        prompt = judge.build_prompt(_case(), [self._chunk(11, "gold " + long_text)],
                                   [self._chunk(11, long_text), self._chunk(12, "候选乙")])
        assert "甲公司2023年营收是多少？" in prompt
        assert "gold " + long_text in prompt                     # gold 用全文，不截断
        assert f"#{12}" in prompt and "rerank 0.9000" in prompt
        assert "候选乙" in prompt
        assert "应拒答" not in prompt.split("用例标记")[1][:12]

    def test_prompt_marks_abstain_case_without_gold(self):
        prompt = judge.build_prompt(_case(abstain=True), [], [self._chunk(21, "无关片段", None)])
        assert "应拒答" in prompt and "gold 片段：无" in prompt

    def test_candidate_text_is_truncated(self, monkeypatch: Any):
        """候选进提示词要截断（gold 不截断）——否则 300 条 × 5 候选会撑爆上下文"""
        long_text = "乙" * (judge.CAND_CHARS + 500)
        prompt = judge.build_prompt(_case(), [], [self._chunk(12, long_text)])
        assert "乙" * judge.CAND_CHARS in prompt
        assert "乙" * (judge.CAND_CHARS + 1) not in prompt

    def test_4xx_is_not_retried_and_carries_body(self, monkeypatch: Any):
        import httpx

        calls = {"n": 0}

        class Resp:
            status_code = 400
            text = '{"error":{"message":"ModelProtocolUnsupported"}}'

        def fake_post(*a: Any, **kw: Any) -> Any:
            calls["n"] += 1
            return Resp()

        monkeypatch.setattr(httpx, "post", fake_post)
        content, usage = judge._post("gpt-6-luna", "s", "u")
        assert content == "" and calls["n"] == 1                  # 只调一次
        assert "ModelProtocolUnsupported" in usage["_error"]      # 原因必须带出来

    def test_5xx_is_retried(self, monkeypatch: Any):
        import httpx

        calls = {"n": 0}
        monkeypatch.setattr(judge.time, "sleep", lambda *_: None)

        class Resp:
            status_code = 503
            text = "upstream busy"

        def fake_post(*a: Any, **kw: Any) -> Any:
            calls["n"] += 1
            return Resp()

        monkeypatch.setattr(httpx, "post", fake_post)
        content, usage = judge._post("x", "s", "u", retries=2)
        assert content == "" and calls["n"] == 3                  # 1 + 2 次重试


class TestJudgeFramings:
    """同模型 + temperature=0 跑两遍只会得到同一个答案 —— 第二意见必须来自**另一个框架**"""

    def test_two_framings_differ_and_b_is_adversarial(self):
        assert judge.SYSTEM != judge.SYSTEM_B
        assert "质证" in judge.SYSTEM_B and "怀疑" in judge.SYSTEM_B
        assert "从严" in judge.SYSTEM and "质证" not in judge.SYSTEM

    def test_system_for_selects_by_pass(self):
        assert judge.system_for("A") == judge.SYSTEM
        assert judge.system_for("B") == judge.SYSTEM_B
        assert judge.system_for("tiebreak") == judge.SYSTEM          # 仲裁走正查框架

    def test_judge_one_uses_given_system(self, monkeypatch: Any):
        """`judge_one` 必须把选定的框架传下去（不是永远用 SYSTEM）"""
        seen: dict[str, str] = {}

        def fake_post(model: str, system: str, user: str, **kw: Any) -> Any:
            seen["system"] = system
            return '{"verdict": "ok", "best_chunk_id": null, "evidence_span": "x", ' \
                   '"confidence": 0.5, "reason": "r"}', {}

        monkeypatch.setattr(judge, "_post", fake_post)
        judge.judge_one("m", _case(), [], [], system=judge.SYSTEM_B)
        assert seen["system"] == judge.SYSTEM_B

    def test_default_budget_is_trimmed(self):
        """压额度：候选条数与片段长度都必须是小值（否则 600 次调用会烧穿免费额度）"""
        assert judge.DEFAULT_TOP_N <= 3 and judge.CAND_CHARS <= 300

    def test_verdict_closed_set_unchanged(self):
        assert judge.VERDICTS == ("ok", "fix_gold", "flip_to_answerable",
                                  "flip_to_abstain", "drop")


# ══ 5. 落盘侧：LLM 复核的门禁语义 ═════════════════════════════════════

def _stats(**over: Any) -> dict[str, Any]:
    base = {"counts": {k: 0 for k in applier.VERDICTS}, "changed": [], "dropped": [],
            "pending": [], "unreviewed": [], "n_cases": 2, "n_abstain": 1}
    base.update(over)
    return base


def _llm_patch() -> dict[str, Any]:
    return {"schema": applier.SCHEMA, "data_version": "v1", "review_source": "llm_judge",
            "reviewer": "llm:qwen3.8-max+kimi-k3（仲裁 minimax-m3）",
            "reviewed_at": "2026-10-17T23:00:00",
            "judge": {"prompt_version": "gold-judge/2", "agreement": 0.97},
            "items": {"rag-0001": {"verdict": "ok"}, "rag-a001": {"verdict": "ok"}}}


class TestLlmReviewGate:
    def test_without_accept_flag_gate_stays_closed(self):
        meta = applier.build_meta({}, _llm_patch(), _stats(), new_version="v2",
                                  allow_partial=False, accept_llm_review=False)
        assert meta["reviewed"] is False
        assert meta["human_reviewed"] is False
        assert meta["review_source"] == "llm_judge"
        assert "--accept-llm-review" in meta["note"]
        assert meta["gold_source"] == "derived_from_chunk"

    def test_with_accept_flag_gate_opens_but_stays_labelled_llm(self):
        meta = applier.build_meta({}, _llm_patch(), _stats(), new_version="v2",
                                  allow_partial=False, accept_llm_review=True)
        assert meta["reviewed"] is True
        assert meta["human_reviewed"] is False          # **不许冒充人工**
        assert meta["review_source"] == "llm_judge"
        assert meta["gold_source"] == "llm_reviewed"
        assert "LLM 复核，非人工" in meta["note"]
        assert meta["review_judge"]["prompt_version"] == "gold-judge/2"

    def test_human_patch_still_marked_human(self):
        patch = {"schema": applier.SCHEMA, "data_version": "v1", "reviewer": "陈",
                 "items": {"rag-0001": {"verdict": "ok"}, "rag-a001": {"verdict": "ok"}}}
        meta = applier.build_meta({}, patch, _stats(), new_version="v2",
                                  allow_partial=False, accept_llm_review=False)
        assert meta["reviewed"] is True and meta["human_reviewed"] is True
        assert meta["review_source"] == "human" and meta["gold_source"] == "human_confirmed"

    def test_partial_llm_review_cannot_open_gate_even_with_flag(self):
        meta = applier.build_meta({}, _llm_patch(), _stats(unreviewed=["rag-0009"]),
                                  new_version="v2", allow_partial=True,
                                  accept_llm_review=True)
        assert meta["reviewed"] is False


class TestLlmPatchEndToEnd:
    def _setup(self, tmp_path: Path) -> Path:
        cases = [{"id": "rag-0001", "question": "q1", "gold_chunk_ids": [11],
                  "gold_doc_ids": [101], "should_abstain": False, "tag": "t1"},
                 {"id": "rag-a001", "question": "q2", "gold_chunk_ids": [],
                  "gold_doc_ids": [], "should_abstain": True, "tag": "t2"}]
        raw = applier.dumps_cases(cases)
        (tmp_path / "cases.json").write_bytes(raw.encode("utf-8"))
        (tmp_path / "cases.meta.json").write_bytes(
            b'{"n_cases": 2, "reviewed": false}')
        (tmp_path / "data_version.txt").write_bytes(
            applier.data_version_of_bytes(raw.encode("utf-8")).encode("utf-8"))
        patch = {"schema": applier.SCHEMA,
                 "data_version": applier.data_version_of_bytes(raw.encode("utf-8")),
                 "review_source": "llm_judge", "reviewer": "llm:A+B",
                 "reviewed_at": "2026-10-17T23:00:00",
                 "judge": {"prompt_version": "gold-judge/2"},
                 "items": {"rag-0001": {"verdict": "ok"},
                           "rag-a001": {"verdict": "flip_to_answerable",
                                        "gold_chunk_ids": [31], "note": "llm 认为有依据"}}}
        (tmp_path / "gold_review_llm.json").write_text(
            __import__("json").dumps(patch, ensure_ascii=False), encoding="utf-8")
        return tmp_path / "gold_review_llm.json"

    def _run(self, tmp_path: Path, patch: Path, *extra: str) -> int:
        argv = ["_apply_gold_review.py", "--cases", str(tmp_path / "cases.json"),
                "--patch", str(patch), "--skip-db-check", "--write", *extra]
        old = sys.argv
        sys.argv = argv
        try:
            return applier.main()
        finally:
            sys.argv = old

    def test_write_records_llm_provenance_in_meta_and_log(self, tmp_path: Path, capsys: Any):
        import json

        patch = self._setup(tmp_path)
        assert self._run(tmp_path, patch, "--accept-llm-review") == 0
        capsys.readouterr()
        meta = json.loads((tmp_path / "cases.meta.json").read_text(encoding="utf-8"))
        assert meta["reviewed"] is True and meta["human_reviewed"] is False
        assert meta["review_source"] == "llm_judge"
        log = json.loads((tmp_path / "gold_review_log.jsonl").read_text(
            encoding="utf-8").strip().split("\n")[-1])
        assert log["review_source"] == "llm_judge" and log["accept_llm_review"] is True
        assert log["reviewed"] is True
        cases = json.loads((tmp_path / "cases.json").read_text(encoding="utf-8"))
        flipped = [c for c in cases if c["id"] == "rag-a001"][0]
        assert flipped["should_abstain"] is False and flipped["gold_chunk_ids"] == [31]
