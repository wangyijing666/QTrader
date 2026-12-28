"""生成 RAG 评测集 `tests/eval/rag/cases.json`（spec 89 §2.8）

## 做法与**可信度边界（必须先读）**

- **答得上的 270 条**：从 `kb_chunk` 分层抽样（按股票去重、优先正文较长的 chunk），
  用 LLM **只用该 chunk 的内容**生成一个问题；**gold = 该 chunk**（`gold_doc_ids` = 其 doc）。
  → gold 由**构造**保证正确（问题就是从它生成的），但这是「合成 QA」，不是人工出的题。
- **应当拒答的 30 条**：取 `trade_report_consensus` 里**在语料中不存在**的股票提问。
- **`reviewed: false`**：本脚本**不做人工确认**。spec 89 要求「LLM 生成的问题未人工确认
  gold 的不得入库进入正式报告正文」——所以这批数据在 `cases.meta.json` 里标为
  `gold_source="derived_from_chunk"` + `reviewed=false`，据此算出的**绝对** Recall@5
  只能作参考；**三模式对比是同一 gold 下的相对比较，方向性结论有效**。

`data_version` = `sha256(cases.json 字节)` 前 12 位十六进制，落盘 `data_version.txt`。

用法：
    .venv/Scripts/python.exe demo/_build_rag_cases.py [--n 270] [--abstain 30] [--workers 6]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "tests" / "eval" / "rag"
CASES = OUT_DIR / "cases.json"
META = OUT_DIR / "cases.meta.json"
DV = OUT_DIR / "data_version.txt"

SYSTEM = (
    "你是量化研究员。用户会给你一段券商研报摘要。"
    "请**只根据这段文字**写 1 个中文检索问题（不超过 30 字），"
    "要求：① 答案是这段文字里明确写到的；② 不要照抄原文连续超过 8 个字；"
    "③ 不要出现「这段文字」「上述」等指代；④ **不要输出任何思考过程**，"
    "只输出问题本身这一行，不要解释、不要前缀。"
)

CN = re.compile(r"[\u4e00-\u9fff]")
# 思考型模型的内心独白特征（max_tokens 不足时会把独白当 content 返回）
_THINK_PREFIX = ("我们需要", "用户说", "因此", "所以", "需要回答", "根据要求",
                 "首先", "接下来", "我需", "这里", "输出")


def _clean_question(text: str) -> str:
    """从模型输出里抽出「问题那一行」

    思考型模型（deepseek-v4.x）会先输出内心独白，若 max_tokens 耗尽，
    `content` 里可能只有独白而非答案（`call_llm` 的 docstring 也记了这点）。
    这里逐行过滤：优先取**以问号结尾**的行，其次取最后一条含中文且不以独白前缀开头的行。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    # 1) 优先：以问号结尾的行（取最后一条，模型的最终结论通常在后面）
    qs = [ln for ln in lines if ln.endswith(("？", "?"))]
    if qs:
        return _strip_noise(qs[-1])
    # 2) 次选：最后一条不含独白特征的行
    for ln in reversed(lines):
        if not ln.startswith(_THINK_PREFIX) and CN.search(ln):
            return _strip_noise(ln)
    return ""


def _strip_noise(q: str) -> str:
    q = q.strip().strip("　「」\"'“”*#-·")
    q = re.sub(r"^(问题|问句|提问)[:：]\s*", "", q)
    q = re.sub(r"^\d+[.、)]\s*", "", q)
    return q.strip()[:60]


def _overlaps_too_much(question: str, chunk: str) -> bool:
    """问题里连续 ≥10 字照抄原文 → 太简单（词面完全对齐，检索无难度）"""
    for n in (12, 10):
        for i in range(0, max(0, len(question) - n + 1)):
            if question[i:i + n] in chunk:
                return True
    return False


def sample_chunks(db, n: int) -> list[dict]:
    """分层抽样：按股票去重、每只股票最多 2 条、优先正文较长（信息量足）的 chunk"""
    rows = db.execute(
        "SELECT c.id AS chunk_id, c.doc_id, c.text, c.breadcrumb, d.title, "
        "d.stock_code, d.published_at, "
        "JSON_UNQUOTE(JSON_EXTRACT(d.meta_json,'$.broker')) AS broker "
        "FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id "
        "WHERE c.embedding IS NOT NULL AND CHAR_LENGTH(c.text) >= 300 "
        "AND d.stock_code IS NOT NULL "
        "ORDER BY RAND() LIMIT %s", (n * 12,))
    seen: dict[str, int] = {}
    picked: list[dict] = []
    for r in rows:
        code = r["stock_code"]
        if seen.get(code, 0) >= 2:
            continue
        seen[code] = seen.get(code, 0) + 1
        picked.append(r)
        if len(picked) >= n:
            break
    return picked


def abstain_questions(db, n: int) -> list[str]:
    """取「语料里查不到的股票」，用真实公司名提问 → 应当拒答"""
    rows = db.execute(
        "SELECT DISTINCT r.stock_code, r.title FROM trade_report_consensus r "
        "LEFT JOIN kb_document d ON d.stock_code = r.stock_code "
        "WHERE r.stock_code IS NOT NULL AND d.id IS NULL AND r.url <> '' "
        "LIMIT %s", (n * 6,))
    qs: list[str] = []
    for r in rows:
        code = r["stock_code"]
        name = re.sub(r"[（(].*?[)）]", "", str(r["title"] or "")).strip()[:8]
        if not name or not CN.search(name):
            name = code
        qs.append(f"{name}（{code}）最近一个季度的营业收入增速是多少，"
                  f"券商研报给出的目标价是多少？")
        if len(qs) >= n:
            break
    return qs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=270, help="可答题条数")
    ap.add_argument("--abstain", type=int, default=30, help="应拒答条数（spec 要求 ≥30）")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    from client.services.llm_client import call_llm
    from client.services.local_db import get_db

    db = get_db("live")
    # 采样冗余 3×：问题生成会因「照抄过多/独白未出结论/过短」被丢弃，实测成功率约 50%
    pool = args.n * 3
    print(f"=== 抽样 {pool} 个 chunk（按股票去重，冗余 3×）===")
    chunks = sample_chunks(db, pool)
    print(f"  抽到 {len(chunks)} 条，覆盖 "
          f"{len({c['stock_code'] for c in chunks})} 只股票")

    def gen(item: dict) -> dict | None:
        # max_tokens 给足：该网关是**思考型模型**，太小会把内心独白当答案返回
        q = _clean_question(call_llm(
            SYSTEM, item["text"][:1200], max_tokens=600, temperature=0.3,
            timeout=60, fallback_to_reasoning=False))
        if len(q) < 8 or not CN.search(q):
            return None
        if _overlaps_too_much(q, item["text"]):
            return None
        return {"question": q, "chunk": item}

    print(f"=== LLM 生成问题（{args.workers} 并发）===")
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        results = list(ex.map(gen, chunks))
    ok_all = [r for r in results if r]
    ok = ok_all[:args.n]
    print(f"  成功 {len(ok_all)} / {len(chunks)}（成功率 "
          f"{len(ok_all)/max(len(chunks),1)*100:.0f}%）；取前 {len(ok)} 条")

    cases: list[dict] = []
    for i, r in enumerate(ok, 1):
        c = r["chunk"]
        cases.append({
            "id": f"rag-{i:04d}",
            "question": r["question"],
            "gold_chunk_ids": [int(c["chunk_id"])],
            "gold_doc_ids": [int(c["doc_id"])],
            "should_abstain": False,
            "tag": f"{c['stock_code']}/{(c['breadcrumb'] or c['title'] or '综合')[:30]}",
        })

    print(f"=== 构造 {args.abstain} 条应拒答题 ===")
    for j, q in enumerate(abstain_questions(db, args.abstain), 1):
        cases.append({
            "id": f"rag-a{j:03d}",
            "question": q,
            "gold_chunk_ids": [],
            "gold_doc_ids": [],
            "should_abstain": True,
            "tag": "abstain/语料外股票",
        })

    random.seed(20261017)
    random.shuffle(cases)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CASES.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    dv = hashlib.sha256(CASES.read_bytes()).hexdigest()[:12]
    DV.write_text(dv, encoding="utf-8")

    n_abs = sum(1 for c in cases if c["should_abstain"])
    META.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "n_cases": len(cases),
        "n_abstain": n_abs,
        "data_version": dv,
        "gold_source": "derived_from_chunk",
        "reviewed": False,
        "note": ("gold 由构造保证（问题由该 chunk 生成），但**未做人工逐条确认**。"
                 "据 spec 89 §2.8：LLM 生成且未经人工确认 gold 的数据不得进入正式报告正文；"
                 "绝对 Recall@5 仅作参考，三模式对比在同一 gold 下有效。"),
        "question_model": "client.services.llm_client.call_llm",
        "source": "live 库 kb_chunk / kb_document（8,973 篇 / 20,093 chunk）",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n✅ 写出 {CASES.relative_to(ROOT)}：{len(cases)} 条"
          f"（可答 {len(cases) - n_abs} / 应拒答 {n_abs}）")
    print(f"   data_version = {dv}")
    print(f"   元信息 {META.relative_to(ROOT)}（reviewed=false）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
