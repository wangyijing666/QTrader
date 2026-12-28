"""文本切分（spec 89 §2.3，纯函数、无 IO、无随机性）

契约（写死在 spec 里，测试逐条锁住）：

- 目标长度 `target=800` 字符（按 `len()` 计，不按 token）；重叠 `int(800*0.15)=120`
- 切分优先级：**段落边界（`\\n\\n`）→ 句末标点（。！？；）→ 硬切（兜底）**
- 任何 chunk 的 `char_len <= target + overlap = 920`；唯一例外是 **Markdown 表格行
  整行不切分**，单行超长时允许到 `1400` 并记 warning
- 相邻 chunk 重叠落在 `[60, 240]`，**不允许 0 重叠**
- **不得切断 Markdown 表格行**（`|` 开头且 `|` 结尾的行整行归属同一 chunk）
- **层级标题继承为 breadcrumb**（Markdown `#`~`######` 与中文编号 `一、`/`（一）`/`1.`），
  多层用 `" > "` 连接；纯标题行本身不单独成 chunk，合并进其后第一个 chunk
- 空文本 → `[]`，不抛异常
- 幂等：相同入参两次调用结果逐字节相同
- 调用方传入的 `breadcrumb` 作为**前缀**

设计要点：**所有切点都落在行边界或句末**，因此表格行天然不会被切断；重叠也按行首
对齐，避免前缀里出现半截表格行。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# 写死的数字（spec §2.3）
DEFAULT_TARGET = 800
DEFAULT_OVERLAP_RATIO = 0.15
HARD_MAX = 1400          # 表格行整行不切时的上限
BREADCRUMB_MAX = 255     # 与 kb_chunk.breadcrumb VARCHAR(255) 对齐
WARN_OVERLAP_MIN = 60    # 契约下限（overlap 的一半）
WARN_OVERLAP_MAX = 240   # 契约上限（overlap 的两倍）

_SENT_END = "。！？；"
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
# 中文编号标题：一、 / （一） / 1.
_CN_HEADING = re.compile(r"^(?:([一二三四五六七八九十百]+、)|（([一二三四五六七八九十百]+)）|(\d+)\.)\s*")
_HEADING_MAX_CHARS = 30      # 超过这个长度基本是正文而非标题


@dataclass(frozen=True)
class Chunk:
    """一个切片（`seq` 从 0 起；`char_start/char_end` 是源文档内偏移，半开区间）"""

    seq: int
    text: str
    char_len: int
    breadcrumb: str
    char_start: int
    char_end: int
    indexed_document_hash: str | None = None
    document_chunk_count: int | None = None
    index_run_id: int | None = None


# ══ 行级工具 ═════════════════════════════════════════════════════════

def _line_ranges(text: str) -> list[tuple[int, int]]:
    """每行的 [start, end)（end 含换行符，便于直接切片）"""
    out: list[tuple[int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        end = n if nl == -1 else nl + 1
        out.append((pos, end))
        pos = end
    return out


def _is_table_row(line: str) -> bool:
    s = line.strip()
    return len(s) > 1 and s.startswith("|") and s.endswith("|")


def _parse_heading(line: str) -> tuple[int, str] | None:
    """识别标题 → (层级, 标题文本)；不是标题返回 None

    Markdown `#` 层级取 `#` 个数；中文编号按类型分级（一、=1 / （一）=2 / 1.=3）。
    过长或带句末标点的行按正文处理（避免把编号列表项误判为标题）。
    """
    s = line.strip()
    if not s or len(s) > _HEADING_MAX_CHARS:
        return None
    if s[-1] in _SENT_END:
        return None
    m = _MD_HEADING.match(s)
    if m:
        return len(m.group(1)), m.group(2).strip()
    m = _CN_HEADING.match(s)
    if m:
        if m.group(1):
            return 1, s
        if m.group(2):
            return 2, s
        return 3, s
    return None


def _line_containing(ranges: list[tuple[int, int]], pos: int) -> int:
    """返回包含 pos 的行下标（pos == 末行 end 时返回最后一行）"""
    lo, hi = 0, len(ranges) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        start, end = ranges[mid]
        if pos < start:
            hi = mid - 1
        elif pos >= end:
            lo = mid + 1
        else:
            return mid
    return len(ranges) - 1


def _last_sentence_end(text: str, lo: int, end: int) -> int | None:
    for i in range(end - 1, max(lo, 0) - 1, -1):
        if text[i] in _SENT_END:
            return i + 1
    return None


# ══ 主函数 ═══════════════════════════════════════════════════════════

def chunk_text(text: str, *, target: int = DEFAULT_TARGET,
               overlap_ratio: float = DEFAULT_OVERLAP_RATIO,
               breadcrumb: str = "") -> list[Chunk]:
    """把单篇文档切成若干 `Chunk`

    `target` / `overlap_ratio` 可覆盖（默认即 spec 写死的 800 / 0.15）。
    **不跨文档**：调用方对每篇文档各调一次。
    """
    if not text or not text.strip():
        return []
    if target <= 0:
        raise ValueError("target 必须为正整数")

    overlap = max(1, int(target * overlap_ratio))
    max_overlap = overlap * 2
    prefix = breadcrumb.strip()

    ranges = _line_ranges(text)
    # 预计算每个标题行之后的 breadcrumb 链：(位置, crumb)
    crumbs: list[tuple[int, str]] = []
    stack: list[tuple[int, str]] = []
    for start, end in ranges:
        line = text[start:end]
        heading = _parse_heading(line)
        if heading is None:
            continue
        level, title = heading
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        crumbs.append((start, " > ".join(t for _, t in stack)))

    def crumb_at(pos: int) -> str:
        active = ""
        for cpos, ctext in crumbs:
            if cpos <= pos:
                active = ctext
            else:
                break
        merged = " > ".join(x for x in (prefix, active) if x)
        return merged[:BREADCRUMB_MAX]

    chunks: list[Chunk] = []
    n = len(text)
    start = 0
    guard = 0
    while start < n and guard < 100000:      # guard 只为防御死循环
        guard += 1
        end = min(start + target, n)
        if end >= n:
            cut = n
        else:
            lo = start + max(target // 2, 1)
            cut = _choose_cut(text, ranges, lo, end, start)
        chunk = _emit(text, start, cut)
        if chunk is not None:
            s2, e2, body = chunk
            chunks.append(Chunk(seq=len(chunks), text=body, char_len=len(body),
                                breadcrumb=crumb_at(s2), char_start=s2, char_end=e2))
            if e2 >= n:
                break
            nxt = _overlap_start(text, ranges, s2, e2, overlap, max_overlap)
            start = nxt if nxt > start else e2
        elif cut >= n:
            break
        else:
            start = cut if cut > start else start + target

    return chunks


def _choose_cut(text: str, ranges: list[tuple[int, int]], lo: int, end: int,
                chunk_start: int) -> int:
    """在 [lo, end] 内挑一个切点：段落 → 句末 → 硬切；且不落在表格行内部"""
    cut: int | None = None

    # 1) 段落边界：最近的 "\n\n"
    para = text.rfind("\n\n", lo, end)
    if para != -1:
        cut = para + 2
    # 2) 句末标点
    if cut is None:
        cut = _last_sentence_end(text, lo, end)
    # 3) 硬切兜底
    if cut is None or cut <= chunk_start:
        cut = end

    # 4) 表格行保护：切点不得落在某个表格行内部
    idx = _line_containing(ranges, cut)
    row_start, row_end = ranges[idx]
    if _is_table_row(text[row_start:row_end]):
        # 优先切在表格行之前；若会让本 chunk 过短，则整行并入（允许到 HARD_MAX）
        if row_start - chunk_start >= max(lo - chunk_start, 1):
            cut = row_start
        else:
            cut = min(row_end, len(text))
            if cut - chunk_start > HARD_MAX:
                logger.warning("[chunker] 表格行整行不切导致 chunk 长度 %d > %d",
                               cut - chunk_start, HARD_MAX)
    return cut


def _emit(text: str, start: int, cut: int) -> tuple[int, int, str] | None:
    """去掉首尾空白，返回 (真实 start, 真实 end, 正文)；全空白返回 None"""
    raw = text[start:cut]
    if not raw.strip():
        return None
    lead = len(raw) - len(raw.lstrip())
    trail = len(raw) - len(raw.rstrip())
    s2 = start + lead
    e2 = cut - trail
    if e2 <= s2:
        return None
    return s2, e2, text[s2:e2]


def _overlap_start(text: str, ranges: list[tuple[int, int]], chunk_start: int,
                   chunk_end: int, overlap: int, max_overlap: int) -> int:
    """下一段的起点：在 [chunk_end-max_overlap, chunk_end-overlap] 内取**最靠后的行首**

    按行首对齐可保证前缀是完整行，不会出现半截表格行。
    """
    lo = max(chunk_start, chunk_end - max_overlap)
    hi = chunk_end - overlap
    if hi <= lo:
        return max(chunk_start, min(hi, chunk_end - 1))
    nl = text.rfind("\n", lo, hi)
    cand = nl + 1 if nl != -1 else hi
    if cand <= chunk_start:
        cand = hi
    if cand >= chunk_end:
        cand = chunk_end - 1
    return cand
