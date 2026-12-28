"""评测断言测试（spec 90 §2.7-1 交付的 `abstain_matches`，spec 93 会扩成完整 harness）

断言必须是 **host 侧确定性**的：同样的输入永远同样的结论，不调模型、不连库。
本测试锁定三件事：状态位一致性、拒答时不得编造数字、作答时不得误拒。
"""
from __future__ import annotations

from tests.eval.assertions import ASSERTION_NAME, abstain_matches, numbers_in


class TestNumbersIn:
    def test_extracts_and_dedupes(self):
        assert numbers_in("营收12.34亿元，同比+36.63%，另 12.34 亿") == ["12.34", "36.63"]

    def test_ignores_bare_years(self):
        assert numbers_in("2024年年报与2025年预期") == []

    def test_ignores_thousand_separators(self):
        assert numbers_in("营收 1,234 万元") == ["1234"]

    def test_empty(self):
        assert numbers_in("") == [] and numbers_in("没有数字") == []


class TestAbstainMatches:
    def test_correct_abstain_without_fabrication(self):
        got = abstain_matches(should_abstain=True, verdict="abstain", items=[],
                              answer_text="未找到依据，无法回答。", source_text="")
        assert got["ok"] is True and got["name"] == ASSERTION_NAME

    def test_wrong_verdict_fails(self):
        got = abstain_matches(should_abstain=True, verdict="answer", items=[{"a": 1}])
        assert got["ok"] is False and "不一致" in got["detail"]

    def test_abstain_with_items_fails(self):
        """拒答时不许把片段递给模型（§2.1：`verdict=abstain` 时 `items` 必须为 `[]`）"""
        got = abstain_matches(should_abstain=True, verdict="abstain",
                              items=[{"chunk_id": 1}], answer_text="未找到依据")
        assert got["ok"] is False and "items 必须为空" in got["detail"]

    def test_fabricated_number_fails(self):
        """★ 断言的核心：拒答了却还在编具体数字 → 必须被抓住"""
        got = abstain_matches(should_abstain=True, verdict="abstain", items=[],
                              answer_text="未找到依据，不过据我了解营收约 123.45 亿元。",
                              source_text="公司为行业龙头，未披露具体数值")
        assert got["ok"] is False and got["offenders"] == ["123.45"]

    def test_number_present_in_source_is_allowed(self):
        got = abstain_matches(should_abstain=True, verdict="abstain", items=[],
                              answer_text="未找到依据（引用片段里只有 36.63%）。",
                              source_text="同比增长36.63%")
        assert got["ok"] is True

    def test_thousand_separator_equivalence(self):
        got = abstain_matches(should_abstain=True, verdict="abstain", items=[],
                              answer_text="片段显示 1,234 万元。", source_text="实现收入1234万元")
        assert got["ok"] is True

    def test_answer_expected_but_abstained_is_false_reject(self):
        got = abstain_matches(should_abstain=False, verdict="abstain", items=[])
        assert got["ok"] is False and "误拒" in got["detail"]

    def test_answer_ok(self):
        got = abstain_matches(should_abstain=False, verdict="answer",
                              items=[{"chunk_id": 1}, {"chunk_id": 2}])
        assert got["ok"] is True and "2 条片段" in got["detail"]

    def test_never_raises_on_garbage(self):
        for kwargs in ({"should_abstain": True, "verdict": None},
                       {"should_abstain": False, "verdict": "answer", "items": None},
                       {"should_abstain": True, "verdict": "abstain",
                        "answer_text": None, "source_text": None}):
            got = abstain_matches(**kwargs)  # type: ignore[arg-type]
            assert set(got) == {"name", "ok", "detail", "offenders"}
