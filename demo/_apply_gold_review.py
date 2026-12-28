"""落盘 RAG gold 人工复核结果（spec 89 §2.8 门禁的解铃人）

输入 = `demo/_build_gold_review.py` 生成的 HTML 里导出的复核结果 JSON；
输出 = 改好的 `cases.json` + `cases.meta.json`（`reviewed: true`）+ 新的 `data_version.txt`
+ 一行审计日志 `gold_review_log.jsonl`。

```powershell
# 默认 dry-run：只校验 + 打印将要发生的事，不动任何文件
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json

# 确认后落盘
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json --write
```

**契约（写死，全部有测试）**：

1. **默认不动文件**：只有显式 `--write` 才写；dry-run 与写盘走同一条 `plan_changes`，
   不允许"打印一套、写另一套"；
2. **`data_version` 必须对得上**：patch 是就着某版 `cases.json` 复核的，题集变了就不能套用；
   例外是**幂等重放**（同一 patch 再跑一次、结果字节完全相同）→ 报"无需改动"而不是报错；
3. **覆盖率**：默认要求 patch 覆盖全部用例（少一条就拒），`--allow-partial` 才放宽
   —— 放宽时 `reviewed` 保持 `false`（半份复核不能解门禁）；
4. **`reviewed: true` 的三个条件**（缺一不可）：全覆盖 + 无 `pending` + 复核人名非空；
   **外加来源条件**：`review_source=llm_judge` 的 patch 还必须显式 `--accept-llm-review`
   —— LLM 复核可以落盘，但**不许冒充人工确认**（`human_reviewed` 会被写死为 false）；
5. **gold 必须真实存在**：`fix_gold` / `flip_to_answerable` 给的 chunk_id 一律到 `kb_chunk`
   查在不在，不在就拒（`--skip-db-check` 只给离线跑测试用，会打 warning）；
6. **方向性校验**：`flip_to_answerable` 只能用在当前 `should_abstain=true` 的题上，
   `flip_to_abstain` 反之 —— 方向不对说明复核的是另一版题集，拒绝；
7. **`drop` 不自动删**：只统计并列出，要真删得显式 `--apply-drops`
   （删数据是不可逆动作，不能顺带做）；
8. 写盘顺序：先写 `cases.json`，再用**新字节**算出的 `data_version` 写 `data_version.txt`
   与 `cases.meta.json` —— 顺序反了会让版本号与实际内容不一致。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 中文 Windows 控制台是 GBK：`print("✅…")` 会 UnicodeEncodeError 崩掉。
# 只把不可编码字符降级为 `?`，不改编码（改了中文反而变乱码）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass

RAG_DIR = ROOT / "tests" / "eval" / "rag"
CASES = RAG_DIR / "cases.json"
META = RAG_DIR / "cases.meta.json"
VERSION_FILE = RAG_DIR / "data_version.txt"
LOG = RAG_DIR / "gold_review_log.jsonl"

SCHEMA = "qtrader.gold_review/1"
NEEDS_GOLD = ("fix_gold", "flip_to_answerable")
NO_GOLD = ("ok", "pending", "drop", "flip_to_abstain")
VERDICTS = ("ok", "fix_gold", "flip_to_answerable", "flip_to_abstain", "drop", "pending")


# ══ 纯函数部分（可离线单测）═══════════════════════════════════════════

def data_version_of_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:12]


def detect_newline(raw: bytes) -> str:
    """沿用**文件现有**的换行风格

    这些评测产物是在 Windows 上用 `Path.write_text` 生成的（`cases.json` 实测 CRLF），
    若统一按 LF 重写，一次复核会把 3481 行全部标成改动 —— 不是内容变化却让 diff 失去意义。
    """
    return "\r\n" if b"\r\n" in raw else "\n"


def dumps_cases(cases: list[dict[str, Any]], *, newline: str = "\n") -> str:
    """与既有 `cases.json` 同格式（`indent=2` / 中文不转义 / 无尾随换行）+ 指定换行风格"""
    text = json.dumps(cases, ensure_ascii=False, indent=2)
    return text.replace("\n", newline) if newline != "\n" else text


def validate_patch(patch: dict[str, Any], cases: list[dict[str, Any]], *,
                   current_version: str, chunk_docs: dict[int, int] | None,
                   allow_partial: bool) -> list[str]:
    """返回错误列表（空 = 通过）。`chunk_docs=None` 表示跳过库校验。"""
    errs: list[str] = []
    if patch.get("schema") != SCHEMA:
        errs.append(f"schema 不是 {SCHEMA}（实际 {patch.get('schema')!r}）")
    if patch.get("data_version") != current_version:
        errs.append(f"data_version 不匹配：patch={patch.get('data_version')!r}，"
                    f"当前 cases.json={current_version!r}（题集变了，必须重新生成工作台）")
    items = patch.get("items")
    if not isinstance(items, dict):
        return errs + ["items 不是对象"]

    by_id = {str(c["id"]): c for c in cases}
    unknown = [k for k in items if k not in by_id]
    if unknown:
        errs.append(f"patch 含 {len(unknown)} 个未知用例 id：{unknown[:5]}")

    for cid, it in items.items():
        c = by_id.get(cid)
        if c is None:
            continue
        if not isinstance(it, dict):
            errs.append(f"{cid}: 判定不是对象"); continue
        v = it.get("verdict")
        if v not in VERDICTS:
            errs.append(f"{cid}: verdict 非法 {v!r}（闭集 {VERDICTS}）"); continue
        gold = it.get("gold_chunk_ids") or []
        if v in NEEDS_GOLD:
            ids = [int(x) for x in gold] if isinstance(gold, list) else []
            if not ids:
                errs.append(f"{cid}: {v} 必须给出 gold_chunk_ids")
            if v == "flip_to_answerable" and not c["should_abstain"]:
                errs.append(f"{cid}: flip_to_answerable 但当前标记已是「可答」（方向不符）")
            if v == "fix_gold" and c["should_abstain"]:
                errs.append(f"{cid}: fix_gold 用在「应拒答」题上；改用 flip_to_answerable")
            if ids and chunk_docs is not None:
                missing = [i for i in ids if i not in chunk_docs]
                if missing:
                    errs.append(f"{cid}: chunk {missing} 在 kb_chunk 里不存在")
        elif v in NO_GOLD:
            if gold:
                errs.append(f"{cid}: verdict={v} 不应携带 gold_chunk_ids（{gold}）")
            if v == "flip_to_abstain" and c["should_abstain"]:
                errs.append(f"{cid}: flip_to_abstain 但当前标记已是「应拒答」（方向不符）")

    if not allow_partial:
        missing_ids = [str(c["id"]) for c in cases if str(c["id"]) not in items]
        if missing_ids:
            errs.append(f"覆盖率不足：{len(missing_ids)} 条未复核（如 {missing_ids[:5]}）；"
                        "确要部分落盘请加 --allow-partial")
    return errs


def plan_changes(cases: list[dict[str, Any]], patch: dict[str, Any],
                 chunk_docs: dict[int, int] | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """算出新的 cases 列表（不改入参）与统计信息

    只有 `fix_gold` / `flip_to_answerable` / `flip_to_abstain` 会改数据；
    `ok` / `pending` / `drop` 一律不动（drop 要删得走 `--apply-drops`）。
    """
    items = patch.get("items") or {}
    out: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    counts = {k: 0 for k in VERDICTS}
    for c in cases:
        cid = str(c["id"])
        it = items.get(cid) or {}
        v = it.get("verdict")
        if v in counts:
            counts[v] += 1
        new_ids = [int(x) for x in c["gold_chunk_ids"]]
        new_abstain = bool(c["should_abstain"])
        if v == "fix_gold":
            new_ids = [int(x) for x in (it.get("gold_chunk_ids") or [])]
        elif v == "flip_to_answerable":
            new_ids = [int(x) for x in (it.get("gold_chunk_ids") or [])]
            new_abstain = False
        elif v == "flip_to_abstain":
            new_ids = []
            new_abstain = True
        row = {
            "id": cid,
            "question": c["question"],
            "gold_chunk_ids": new_ids,
            "gold_doc_ids": _derive_doc_ids(new_ids, c, chunk_docs),
            "should_abstain": new_abstain,
            "tag": c.get("tag") or "",
        }
        out.append(row)
        if (new_ids != [int(x) for x in c["gold_chunk_ids"]]
                or new_abstain != bool(c["should_abstain"])):
            changed.append({
                "id": cid, "verdict": v, "note": it.get("note") or "",
                "old_gold": [int(x) for x in c["gold_chunk_ids"]],
                "new_gold": new_ids,
                "old_abstain": bool(c["should_abstain"]), "new_abstain": new_abstain,
            })
    stats = {
        "counts": counts,
        "changed": changed,
        "dropped": [str(c["id"]) for c in cases
                    if (items.get(str(c["id"])) or {}).get("verdict") == "drop"],
        "pending": [str(c["id"]) for c in cases
                    if (items.get(str(c["id"])) or {}).get("verdict") == "pending"],
        # LLM 复核特有：判官判不出来、按原样保留的条目。**不阻断落盘**（数据没改），
        # 但必须进 meta / 报告 —— 否则「300 条都复核过」就是一句含混话。
        "unjudged": [str(c["id"]) for c in cases
                     if (items.get(str(c["id"])) or {}).get("unjudged")],
        "unreviewed": [str(c["id"]) for c in cases if str(c["id"]) not in items],
        "n_cases": len(out),
        "n_abstain": sum(1 for r in out if r["should_abstain"]),
    }
    return out, stats


def _derive_doc_ids(new_ids: list[int], old: dict[str, Any],
                    chunk_docs: dict[int, int] | None) -> list[int]:
    """gold_doc_ids 从 gold_chunk_ids 派生；查不到库时**保留旧值里仍有效的那部分**

    （不猜：能算出就算，算不出就不动，绝不给一个假 doc_id。）
    """
    if not new_ids:
        return []
    if chunk_docs is None:
        olds = {int(x) for x in old.get("gold_doc_ids") or []}
        return sorted(olds) if olds else []
    docs = sorted({chunk_docs[i] for i in new_ids if i in chunk_docs})
    return docs or sorted({int(x) for x in old.get("gold_doc_ids") or []})


def build_meta(old_meta: dict[str, Any], patch: dict[str, Any], stats: dict[str, Any], *,
               new_version: str, allow_partial: bool,
               accept_llm_review: bool = False) -> dict[str, Any]:
    """更新 `cases.meta.json`：`reviewed=true` 只在「全覆盖 + 无 pending + 有人名」时给出

    **`review_source` 语义（不许混）**：
    - `human`（缺省）：人工逐条确认 → 满足三条件即可 `reviewed=true`；
    - `llm_judge`：大模型复核 → 数据可以落盘（判定本来就有价值），但 **`reviewed=true`
      必须显式 `--accept-llm-review`**，且同时写死 `human_reviewed=false` +
      `review_source=llm_judge`，报告里必须带「LLM 复核、非人工」的限定。
      **不允许把 LLM 复核说成人工确认** —— 这正是 spec 89 §2.8 要防的事。
    """
    reviewer = str(patch.get("reviewer") or "").strip()
    source = str(patch.get("review_source") or "human")
    ok_gate = (not allow_partial and not stats["pending"] and not stats["unreviewed"]
               and bool(reviewer))
    if source == "llm_judge" and not accept_llm_review:
        ok_gate = False
    meta = dict(old_meta)
    meta.update({
        "n_cases": stats["n_cases"],
        "n_abstain": stats["n_abstain"],
        "data_version": new_version,
        "reviewed": ok_gate,
        "review_source": source,
        "human_reviewed": bool(ok_gate and source == "human"),
        "reviewed_at": str(patch.get("reviewed_at") or ""),
        "reviewer": reviewer or old_meta.get("reviewer", ""),
        "review_stats": {k: v for k, v in stats["counts"].items()},
        "n_changed": len(stats["changed"]),
        "n_dropped_suggested": len(stats["dropped"]),
        "n_unjudged_kept": len(stats.get("unjudged") or []),
        "gold_source": ("human_confirmed" if (ok_gate and source == "human")
                        else ("llm_reviewed" if ok_gate else
                              old_meta.get("gold_source", "derived_from_chunk"))),
    })
    if patch.get("judge"):
        meta["review_judge"] = patch["judge"]
    if ok_gate and source == "human":
        meta["note"] = (
            f"300 条 QA 已人工逐条复核（复核人 {reviewer}，"
            f"{patch.get('reviewed_at') or '未记时间'}）："
            f"改 gold {stats['counts']['fix_gold']} 条、改判可答 "
            f"{stats['counts']['flip_to_answerable']} 条、改判应拒答 "
            f"{stats['counts']['flip_to_abstain']} 条、建议剔除 "
            f"{stats['counts']['drop']} 条。gold 已人工确认，"
            "绝对指标可进入正式报告正文（spec 89 §2.8 门禁已解除）。"
        )
    elif ok_gate:      # LLM 复核 + 显式接受
        meta["note"] = (
            f"⚠️ **LLM 复核，非人工**（{reviewer}，{patch.get('reviewed_at') or '未记时间'}）："
            f"改 gold {stats['counts']['fix_gold']} 条、改判可答 "
            f"{stats['counts']['flip_to_answerable']} 条、改判应拒答 "
            f"{stats['counts']['flip_to_abstain']} 条。门禁按 `--accept-llm-review` 解除，"
            "**对外引用数字时必须写明「LLM 复核、未经人工逐条确认」**；"
            "如需写成「人工确认」，必须由人再过一遍工作台。"
        )
    else:
        meta["note"] = (
            f"⚠️ 尚未解除门禁：不满足「全覆盖 + 无待定 + 有复核人」或未接受 LLM 复核"
            f"（未复核 {len(stats['unreviewed'])} 条 / 待定 {len(stats['pending'])} 条 / "
            f"复核人 {'已填' if reviewer else '未填'} / 来源 {source}"
            f"{'（LLM 复核需 --accept-llm-review 才解门禁）' if source == 'llm_judge' else ''}）。"
            "按 spec 89 §2.8，绝对指标仍不得进入正式报告正文。"
        )
    return meta


# ══ IO 部分 ═══════════════════════════════════════════════════════════

def fetch_chunk_docs(db: Any, ids: list[int]) -> dict[int, int]:
    uniq = sorted({int(i) for i in ids})
    if not uniq:
        return {}
    ph = ",".join(["%s"] * len(uniq))
    rows = db.execute(f"SELECT id, doc_id FROM kb_chunk WHERE id IN ({ph})", tuple(uniq))
    return {int(r["id"]): int(r["doc_id"]) for r in rows}


def _rel(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(p)


def main() -> int:
    ap = argparse.ArgumentParser(description="落盘 RAG gold 人工复核结果（spec 89 §2.8）")
    ap.add_argument("--patch", type=Path, required=True, help="工作台导出的复核结果 JSON")
    ap.add_argument("--cases", type=Path, default=CASES)
    ap.add_argument("--meta", type=Path, default=None,
                    help="默认 <cases 同目录>/cases.meta.json")
    ap.add_argument("--log", type=Path, default=None,
                    help="默认 <cases 同目录>/gold_review_log.jsonl")
    ap.add_argument("--write", action="store_true", help="真的写盘（默认只 dry-run）")
    ap.add_argument("--allow-partial", action="store_true", help="允许部分复核（reviewed 保持 false）")
    ap.add_argument("--skip-db-check", action="store_true", help="跳过 kb_chunk 存在性校验（离线用）")
    ap.add_argument("--apply-drops", action="store_true", help="真的删除被建议剔除的用例")
    ap.add_argument("--accept-llm-review", action="store_true",
                    help="把 `review_source=llm_judge` 的复核结果接受为门禁（reviewed=true，"
                         "但 human_reviewed=false；对外引用必须带「LLM 复核」限定）")
    args = ap.parse_args()

    # 三个伴生文件一律**跟着 --cases 走**（而不是写死仓库路径）：
    # 否则测试/演练会在真实仓库里留下痕迹，写盘顺序也无法自洽。
    version_file = args.cases.parent / VERSION_FILE.name
    meta_file = args.meta or (args.cases.parent / META.name)
    log_file = args.log or (args.cases.parent / LOG.name)

    raw_cases = args.cases.read_bytes()
    current_version = data_version_of_bytes(raw_cases)
    newline = detect_newline(raw_cases)
    cases = json.loads(raw_cases.decode("utf-8"))
    patch = json.loads(args.patch.read_text(encoding="utf-8"))
    old_meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}

    chunk_docs: dict[int, int] | None = None
    if not args.skip_db_check:
        wanted: list[int] = []
        for it in (patch.get("items") or {}).values():
            wanted += [int(x) for x in (it.get("gold_chunk_ids") or [])]
        from client.services.local_db import get_db

        chunk_docs = fetch_chunk_docs(get_db("live"), wanted)
    else:
        print("⚠️ --skip-db-check：未校验 gold chunk 是否真实存在")

    errs = validate_patch(patch, cases, current_version=current_version,
                          chunk_docs=chunk_docs, allow_partial=args.allow_partial)
    if errs and any(e.startswith("data_version 不匹配") for e in errs):
        # 契约 2 的例外：**幂等重放**。patch 标记的版本虽然对不上，但把它套到当前题集上
        # 得到的字节与现文件完全相同 → 说明这份复核结果早已落盘过，报"无需改动"而不是报错。
        probe, _ = plan_changes(cases, patch, chunk_docs)
        if dumps_cases(probe, newline=newline) == raw_cases.decode("utf-8"):
            print("✅ 幂等重放：该 patch 的结果与当前 cases.json 逐字节相同，无需任何改动")
            return 0
    if errs:
        print("❌ 校验未通过：")
        for e in errs:
            print("   -", e)
        return 2

    new_cases, stats = plan_changes(cases, patch, chunk_docs)
    if args.apply_drops and stats["dropped"]:
        drop = set(stats["dropped"])
        new_cases = [c for c in new_cases if c["id"] not in drop]
        stats["n_cases"] = len(new_cases)
        stats["n_abstain"] = sum(1 for c in new_cases if c["should_abstain"])

    new_text = dumps_cases(new_cases, newline=newline)
    new_version = data_version_of_bytes(new_text.encode("utf-8"))
    meta = build_meta(old_meta, patch, stats, new_version=new_version,
                      allow_partial=args.allow_partial,
                      accept_llm_review=args.accept_llm_review)

    print(f"数据版本：{current_version} → {new_version}"
          + ("（内容未变）" if new_version == current_version else ""))
    print(f"判定统计：{stats['counts']}")
    print(f"实际改动：{len(stats['changed'])} 条"
          + (f" · 建议剔除 {len(stats['dropped'])} 条"
             + ("（已删）" if args.apply_drops else "（未删，加 --apply-drops 才删）")
             if stats["dropped"] else ""))
    for ch in stats["changed"][:20]:
        flag = "可答→应拒答" if (ch["old_abstain"], ch["new_abstain"]) == (False, True) else (
            "应拒答→可答" if (ch["old_abstain"], ch["new_abstain"]) == (True, False) else "gold")
        print(f"   - {ch['id']} [{ch['verdict']}/{flag}] {ch['old_gold']} → {ch['new_gold']}"
              + (f"  «{ch['note']}»" if ch["note"] else ""))
    if len(stats["changed"]) > 20:
        print(f"   … 另有 {len(stats['changed']) - 20} 条")
    print(f"门禁：reviewed={meta['reviewed']}"
          + (f"（复核人 {meta.get('reviewer')}）" if meta["reviewed"]
             else f"（未复核 {len(stats['unreviewed'])} / 待定 {len(stats['pending'])}）"))

    if not args.write:
        print("\n（dry-run：未写任何文件。确认无误后加 --write）")
        return 0

    style = "CRLF" if newline == "\r\n" else "LF"
    if new_text.encode("utf-8") == raw_cases:
        print("\n内容与现有 cases.json 逐字节相同 → 幂等重放，不重复写盘。")
    else:
        args.cases.write_bytes(new_text.encode("utf-8"))
        print(f"\n✅ 已写 {_rel(args.cases)}（换行风格 {style} 保持不变）")
    version_file.write_bytes(new_version.encode("utf-8"))
    meta_newline = detect_newline(meta_file.read_bytes()) if meta_file.exists() else newline
    meta_text = json.dumps(meta, ensure_ascii=False, indent=2).replace("\n", meta_newline)
    meta_file.write_bytes(meta_text.encode("utf-8"))
    print(f"✅ 已写 {_rel(version_file)} / {_rel(meta_file)}")

    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "patch": str(args.patch),
            "patch_sha256": hashlib.sha256(args.patch.read_bytes()).hexdigest()[:16],
            "reviewer": meta.get("reviewer", ""),
            "review_source": meta.get("review_source", "human"),
            "accept_llm_review": bool(args.accept_llm_review),
            "counts": stats["counts"],
            "n_changed": len(stats["changed"]),
            "n_dropped": len(stats["dropped"]),
            "apply_drops": bool(args.apply_drops),
            "data_version_before": current_version,
            "data_version_after": new_version,
            "reviewed": meta["reviewed"],
        }, ensure_ascii=False) + "\n")
    print(f"✅ 已追加审计日志 {_rel(log_file)}")

    print("\n下一步（数字已全部作废，必须重跑）：")
    print("  .venv/Scripts/python.exe -m tests.eval.rag.runner --mode bm25")
    print("  .venv/Scripts/python.exe -m tests.eval.rag.runner --mode vector")
    print("  .venv/Scripts/python.exe -m tests.eval.rag.runner --mode hybrid_rerank")
    print("  .venv/Scripts/python.exe demo/_sweep_abstention.py --target 0.95")
    print("  然后更新 docs/2026-10-17-RAG检索消融实测报告.md 与 spec 89 §3/§5、"
          "spec/README.md 索引")
    if not meta["reviewed"]:
        print("  ⚠️ 门禁未解除：把剩余用例复核完（重新导出 patch）后重跑本脚本")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
