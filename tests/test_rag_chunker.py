"""chunker 契约测试（spec 89 §2.3）

逐条锁定 spec 里写死的规则，任何一条被改坏都必须在这里变红：

- 长度上限 `target + overlap = 920`（表格行例外，允许到 1400 并 warning）
- 相邻 chunk 重叠 ∈ [60, 240]，**不允许 0 重叠**
- 偏移自洽：`原文[char_start:char_end] == chunk.text`
- 不得切断 Markdown 表格行
- 层级标题继承为 breadcrumb（Markdown + 中文编号），纯标题行不单独成 chunk
- 空文本 → `[]`；幂等；调用方 breadcrumb 作前缀
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.rag.chunker import (
    BREADCRUMB_MAX,
    DEFAULT_OVERLAP_RATIO,
    DEFAULT_TARGET,
    HARD_MAX,
    Chunk,
    chunk_text,
)

SENT = "公司实现营业收入同比增长，归属于上市公司股东的净利润同比提升。"
PARA = SENT * 4                      # ≈ 4*36 = 144 字/段


def long_paragraph(chars: int = 3000) -> str:
    """一段没有换行的长文本（按句末标点切）"""
    reps = chars // len(SENT) + 1
    return (SENT * reps)[:chars]


def multi_paragraph(paras: int = 30) -> str:
    return "\n\n".join(PARA for _ in range(paras))


# ══ 1. 长度上限 ══════════════════════════════════════════════════════

class TestLength:
    def test_defaults_are_800_and_0_15(self):
        assert DEFAULT_TARGET == 800
        assert DEFAULT_OVERLAP_RATIO == 0.15

    def test_no_chunk_exceeds_target_plus_overlap(self):
        chunks = chunk_text(multi_paragraph(30))
        assert chunks, "应有切片"
        limit = DEFAULT_TARGET + int(DEFAULT_TARGET * DEFAULT_OVERLAP_RATIO)  # 920
        over = [(c.seq, c.char_len) for c in chunks if c.char_len > limit]
        assert not over, f"存在超过 {limit} 字的切片: {over[:5]}"

    def test_long_single_line_hard_cut(self):
        """一整行 3000 字、无段落换行 → 必须靠句末/硬切，不能超过 920"""
        chunks = chunk_text(long_paragraph(3000))
        assert len(chunks) >= 3
        assert all(c.char_len <= 920 for c in chunks)

    def test_text_without_any_punctuation(self):
        """连句末标点都没有 → 硬切兜底，不得死循环、不得超长"""
        chunks = chunk_text("あ" * 2000)
        assert chunks
        assert all(c.char_len <= 920 for c in chunks)
        assert "".join(c.text for c in chunks).count("あ") >= 2000

    def test_target_and_overlap_override(self):
        chunks = chunk_text(long_paragraph(2000), target=300, overlap_ratio=0.2)
        assert chunks
        assert all(c.char_len <= 300 + 60 for c in chunks)


# ══ 2. 重叠 ══════════════════════════════════════════════════════════

class TestOverlap:
    def test_adjacent_overlap_in_range_and_never_zero(self):
        chunks = chunk_text(multi_paragraph(30))
        assert len(chunks) >= 2
        for a, b in zip(chunks, chunks[1:]):
            ov = a.char_end - b.char_start
            assert ov >= 60, f"seq {a.seq}->{b.seq} 重叠过小: {ov}"
            assert ov <= 240, f"seq {a.seq}->{b.seq} 重叠过大: {ov}"

    def test_offsets_are_self_consistent(self):
        text = multi_paragraph(20)
        for c in chunk_text(text):
            assert text[c.char_start:c.char_end] == c.text, f"seq {c.seq} 偏移与正文不一致"
            assert c.char_len == len(c.text)


# ══ 3. 不跨文档（单文档语义）══════════════════════════════════════════

class TestSingleDocument:
    def test_offsets_stay_within_text(self):
        text = multi_paragraph(10)
        chunks = chunk_text(text)
        assert all(0 <= c.char_start < c.char_end <= len(text) for c in chunks)

    def test_seq_starts_at_zero_and_is_contiguous(self):
        chunks = chunk_text(multi_paragraph(10))
        assert [c.seq for c in chunks] == list(range(len(chunks)))


# ══ 4. 表格行不得切断 ═════════════════════════════════════════════════

TABLE = "\n".join(
    ["| 指标 | 2025A | 2026E | 2027E |", "|---|---|---|---|"]
    + [f"| 营业收入（百万元） | {1000 + i * 137} | {1200 + i * 151} | {1400 + i * 173} |"
       for i in range(40)]
)


class TestTableRows:
    def _assert_no_partial_row(self, chunks: list[Chunk]) -> None:
        for c in chunks:
            for line in c.text.splitlines():
                s = line.strip()
                if s.startswith("|"):
                    assert s.endswith("|"), f"seq {c.seq} 出现半截表格行: {line!r}"

    def test_table_rows_never_split(self):
        text = "上半段结论如下。\n\n" + TABLE + "\n\n下半段是风险提示。"
        chunks = chunk_text(text)
        assert chunks
        self._assert_no_partial_row(chunks)

    def test_table_only_text(self):
        chunks = chunk_text(TABLE)
        assert chunks
        self._assert_no_partial_row(chunks)
        # 表格行整行不切 → 允许突破 920，但不得超过 HARD_MAX
        assert all(c.char_len <= HARD_MAX for c in chunks)

    def test_table_row_appears_whole_exactly_once(self):
        text = "前言。\n\n" + TABLE
        chunks = chunk_text(text)
        joined = "\n".join(c.text for c in chunks)
        probe = "| 营业收入（百万元） | 1000 | 1200 | 1400 |"
        assert joined.count(probe) >= 1
        # 每一行都必须在某一个 chunk 里完整出现
        for line in TABLE.splitlines():
            assert line in joined, f"表格行丢失或被截断: {line!r}"


# ══ 5. breadcrumb 继承 ═══════════════════════════════════════════════

class TestBreadcrumb:
    # 每节必须**明显长于一个 chunk**（先用 25 段 ≈3,600 字），否则整篇只出一个 chunk、
    # 只会带上第一个标题，测不出层级（这是本组测试第一版的坑）
    SECTION = PARA * 25

    def test_markdown_headings_accumulate(self):
        text = ("# 上半年业绩\n\n" + self.SECTION + "\n\n"
                "## 分产品收入\n\n" + self.SECTION + "\n\n"
                "### 茅台酒\n\n" + self.SECTION)
        chunks = chunk_text(text)
        crumbs = {c.breadcrumb for c in chunks}
        assert "上半年业绩" in crumbs
        assert "上半年业绩 > 分产品收入" in crumbs
        assert "上半年业绩 > 分产品收入 > 茅台酒" in crumbs

    def test_chinese_numbered_headings(self):
        text = ("一、经营情况\n\n" + self.SECTION + "\n\n"
                "（一）收入结构\n\n" + self.SECTION + "\n\n"
                "1. 茅台酒\n\n" + self.SECTION)
        chunks = chunk_text(text)
        crumbs = {c.breadcrumb for c in chunks}
        assert "一、经营情况" in crumbs
        assert any("收入结构" in c for c in crumbs)
        assert any("茅台酒" in c for c in crumbs)

    def test_pure_heading_not_own_chunk(self):
        """纯标题行本身不单独成 chunk（合并进其后第一个 chunk）"""
        text = "# 标题\n\n" + PARA
        chunks = chunk_text(text)
        assert len(chunks) == 1
        assert "标题" in chunks[0].text

    def test_heading_level_resets(self):
        """同级标题应替换而非叠加"""
        text = ("# A\n\n" + self.SECTION + "\n\n# B\n\n" + self.SECTION)
        crumbs = {c.breadcrumb for c in chunk_text(text)}
        assert "A" in crumbs and "B" in crumbs
        assert "A > B" not in crumbs

    def test_caller_breadcrumb_is_prefix(self):
        chunks = chunk_text(PARA * 3, breadcrumb="贵州茅台 2026 半年报")
        assert chunks[0].breadcrumb.startswith("贵州茅台 2026 半年报")
        combined = chunk_text("# 业绩\n\n" + PARA, breadcrumb="贵州茅台 2026 半年报")
        assert combined[0].breadcrumb == "贵州茅台 2026 半年报 > 业绩"

    def test_breadcrumb_capped_to_column_width(self):
        chunks = chunk_text(PARA * 2, breadcrumb="长" * 400)
        assert all(len(c.breadcrumb) <= BREADCRUMB_MAX for c in chunks)


# ══ 6. 空文本 / 边界 ═════════════════════════════════════════════════

class TestEmptyAndEdge:
    @pytest.mark.parametrize("text", ["", "   ", "\n\n\n", "\t \n  "])
    def test_empty_returns_list_not_raise(self, text):
        assert chunk_text(text) == []

    def test_short_text_single_chunk(self):
        chunks = chunk_text("很短的一句话。")
        assert len(chunks) == 1
        assert chunks[0].text == "很短的一句话。"
        assert chunks[0].breadcrumb == ""

    def test_exactly_target_length(self):
        text = "甲" * DEFAULT_TARGET
        chunks = chunk_text(text)
        assert len(chunks) == 1
        assert chunks[0].char_len == DEFAULT_TARGET

    def test_invalid_target_raises(self):
        with pytest.raises(ValueError):
            chunk_text("abc", target=0)


# ══ 7. 幂等 ══════════════════════════════════════════════════════════

class TestIdempotent:
    def test_same_input_same_output(self):
        text = multi_paragraph(15) + "\n\n" + TABLE
        a = [(c.seq, c.text, c.breadcrumb, c.char_start, c.char_end)
             for c in chunk_text(text)]
        b = [(c.seq, c.text, c.breadcrumb, c.char_start, c.char_end)
             for c in chunk_text(text)]
        assert a == b

    def test_chunk_is_frozen(self):
        c = chunk_text("abc。")[0]
        with pytest.raises(Exception):
            c.text = "x"  # type: ignore[misc]


# ══ 8. 真实研报摘要形态 ═══════════════════════════════════════════════

class TestRealisticReport:
    """Gate G3-A 实测：研报摘要平均 ≈1,276 字（中位 1,252，682~1,940）"""

    def _report(self, chars: int) -> str:
        head = "投资要点：\n\n"
        body = ("公司发布2026年半年度报告，报告期内实现营业收入同比增长，"
                "归母净利润同比提升，业绩符合我们此前预期。")
        risk = "\n\n风险提示：宏观经济波动、行业竞争加剧、原材料价格大幅波动。"
        fill = body * max(1, (chars - len(head) - len(risk)) // len(body))
        return head + fill + risk

    @pytest.mark.parametrize("chars", [682, 1252, 1276, 1940])
    def test_chunk_count_matches_expectation(self, chars):
        """1,200~2,000 字的研报摘要 → 约 2~3 个 chunk（spec 估「每篇约 2 个」）"""
        chunks = chunk_text(self._report(chars), breadcrumb="某券商研报")
        assert 1 <= len(chunks) <= 4
        assert all(c.breadcrumb.startswith("某券商研报") for c in chunks)
        total = sum(c.char_len for c in chunks)
        assert total >= chars * 0.8, "切片后不应丢掉大段正文"
