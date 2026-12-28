"""RAG gold 复核工作台 —— 生成自包含 HTML（spec 89 §2.8 的人工确认门禁）

**为什么需要它**：`tests/eval/rag/cases.json` 的 300 条 QA 里，`gold_chunk_ids` 是
"用该 chunk 反推出问题"构造出来的（`gold_source=derived_from_chunk`），**从未人工逐条确认**。
spec 89 §2.8 规定：未经人工确认 gold 的数据不得进入正式报告正文 —— 于是消融的四个绝对数字
（`Recall@5` 0.6111 / 0.7444 / 0.7667 / 0.8481）与 spec 90 的阈值定稿全部卡在这一步。

本脚本把复核成本压到最低：把每条用例的**问题 + gold chunk 原文 + 当前检索 top-N 原文**
排在一张卡片上，键盘 `1/2/3/4` 逐条过；复核结果导出 JSON 后交给
`demo/_apply_gold_review.py` 落盘（改 cases.json + 解除 `reviewed=false` 门禁）。

```powershell
# ① 生成工作台（默认取最新一次"真重排"报告作为 top-N 来源）
.venv/Scripts/python.exe demo/_build_gold_review.py

# ② 浏览器打开 tests/eval/rag/gold_review_sheet.html，键盘过完 300 条，点「导出复核结果 JSON」
#    把下载到的文件放到 tests/eval/rag/gold_review.json

# ③ 落盘（改 cases.json / meta / data_version，并打印必须重跑的消融命令）
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json
```

**契约（本脚本只读，不改任何仓库状态）**：

1. 只读 `cases.json` / 评测报告 / MySQL `kb_chunk`+`kb_document`，产出**一个 HTML 文件**；
2. `data_version` 必须与 `cases.json` 当前字节一致 —— 报告与用例集不同源时直接失败
   （否则复核的是一份旧题集）；
3. gold chunk 在库里找不到时**不静默**：该条打 `gold_missing` 标记并在卡片上红字提示，
   复核者可据此判 `fix_gold` / `drop`（数据漂移必须被看见，而不是被隐藏）；
4. 页面**不联网**（无 CDN、无 fetch），语料正文全部内嵌；复核进度存 `localStorage`，
   刷新不丢。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 中文 Windows 的控制台代码页是 GBK，`print("✅…")` 会直接 UnicodeEncodeError 崩掉
# （本脚本第一版就是这样挂的）。这里**不改编码**（改了中文会变乱码），只把不可编码字符
# 降级为 `?` —— 报告里的话必须打得出来。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — 老环境没有 reconfigure 就算了
        pass

CASES = ROOT / "tests" / "eval" / "rag" / "cases.json"
META = ROOT / "tests" / "eval" / "rag" / "cases.meta.json"
DEFAULT_OUT = ROOT / "tests" / "eval" / "rag" / "gold_review_sheet.html"
REPORT_DIR = ROOT / "tests" / "eval" / "reports"

TOP_N = 5
EXCERPT = 240          # top-N 片段截断长度（gold 原文不截断）
RENDER_LIMIT = 6000    # gold 原文按此长度硬切（kb_chunk 实测 max 800，仅防御）


# ══ 读取与版本 ═══════════════════════════════════════════════════════

def data_version_of(path: Path) -> str:
    """`sha256(文件字节)` 前 12 位 —— 与 `tests/eval/rag/runner.py::data_version` 同口径"""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def load_cases(path: Path = CASES) -> list[dict[str, Any]]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"❌ {path} 不是非空数组")
    for c in cases:
        for key in ("id", "question", "gold_chunk_ids", "should_abstain"):
            if key not in c:
                raise SystemExit(f"❌ 用例 {c.get('id')} 缺字段 {key}")
    return cases


def pick_report(cases_version: str, explicit: Path | None = None) -> Path:
    """选 top-N 来源报告：默认最新一次 `rag_hybrid_rerank_*`（排除 noop 对照与 HARNESS_ONLY）

    **必须校验 `data_version`**：报告与用例集不同源时 top-N 的 chunk_id 无意义。
    """
    if explicit is not None:
        cands = [explicit]
    else:
        cands = [p for p in sorted(REPORT_DIR.glob("rag_hybrid_rerank_*.json"))
                 if "nooprerank" not in p.name]
    if not cands:
        raise SystemExit(f"❌ {REPORT_DIR} 下没有 rag_hybrid_rerank_*.json；先跑 "
                         "`.venv/Scripts/python -m tests.eval.rag.runner --mode hybrid_rerank`")
    for path in reversed(cands):
        rep = json.loads(path.read_text(encoding="utf-8"))
        if rep.get("data_version") != cases_version:
            print(f"  ⚠️ 跳过 {path.name}：data_version={rep.get('data_version')} "
                  f"≠ cases {cases_version}")
            continue
        if rep.get("harness_only"):
            print(f"  ⚠️ 跳过 {path.name}：HARNESS_ONLY（FakeEmbedding，不能出数）")
            continue
        return path
    raise SystemExit("❌ 没有 data_version 与 cases.json 一致的评测报告；"
                     "top-N 必须来自同源报告，先重跑 runner")


def fetch_chunks(db: Any, ids: list[int]) -> dict[int, dict[str, Any]]:
    """`kb_chunk` + `kb_document` 联查（返回 `{chunk_id: {text, doc{...}}}`）

    纯读；id 不存在就不在返回字典里（由调用方标 `gold_missing`）。
    """
    uniq = sorted({int(i) for i in ids})
    if not uniq:
        return {}
    placeholders = ",".join(["%s"] * len(uniq))
    rows = db.execute(
        "SELECT c.id AS chunk_id, c.text AS text, c.char_len AS char_len, "
        "       c.breadcrumb AS breadcrumb, c.doc_id AS doc_id, "
        "       d.title AS title, d.stock_code AS stock_code, "
        "       d.published_at AS published_at, d.url AS url, d.source_type AS source_type "
        f"FROM kb_chunk c JOIN kb_document d ON d.id = c.doc_id WHERE c.id IN ({placeholders})",
        tuple(uniq),
    )
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        published = r.get("published_at")
        out[int(r["chunk_id"])] = {
            "chunk_id": int(r["chunk_id"]),
            "text": (r.get("text") or "")[:RENDER_LIMIT],
            "char_len": int(r.get("char_len") or 0),
            "breadcrumb": r.get("breadcrumb") or "",
            "doc_id": int(r.get("doc_id") or 0),
            "doc": {
                "title": r.get("title") or "",
                "stock_code": r.get("stock_code") or "",
                "published_at": published.strftime("%Y-%m-%d") if hasattr(published, "strftime")
                else (str(published) if published else ""),
                "url": r.get("url") or "",
                "source_type": r.get("source_type") or "",
            },
        }
    return out


# ══ 组装 payload（纯函数，便于测试注入假语料）═════════════════════════

def build_payload(cases: list[dict[str, Any]], report: dict[str, Any],
                  lookup: Callable[[list[int]], dict[int, dict[str, Any]]],
                  *, cases_file: str, report_file: str, data_version: str,
                  top_n: int = TOP_N, excerpt: int = EXCERPT) -> dict[str, Any]:
    """把用例集 + 报告 + 语料正文拼成页面 payload

    `lookup(ids) -> {chunk_id: chunk}` 由调用方注入（生产=MySQL；测试=假数据），
    因此本函数**不碰 IO**，可离线单测。
    """
    per_case = {str(c["id"]): c for c in report.get("per_case", [])}

    wanted: list[int] = []
    for c in cases:
        wanted += [int(i) for i in c["gold_chunk_ids"]]
        wanted += [int(i) for i in (per_case.get(str(c["id"]), {}).get("top") or [])[:top_n]]
    corpus = lookup(wanted)

    def _chunk(cid: int, *, full: bool) -> dict[str, Any] | None:
        ch = corpus.get(int(cid))
        if ch is None:
            return None
        return {**ch, "text": ch["text"] if full else ch["text"][:excerpt]}

    out_cases: list[dict[str, Any]] = []
    for c in cases:
        cid = str(c["id"])
        rep = per_case.get(cid, {})
        gold_ids = [int(i) for i in c["gold_chunk_ids"]]
        gold = [g for g in (_chunk(i, full=True) for i in gold_ids) if g]
        missing = [i for i in gold_ids if i not in corpus]
        tops_raw = rep.get("top") or []
        scores = rep.get("top_scores") or []
        tops: list[dict[str, Any]] = []
        for rank, tid in enumerate([int(t) for t in tops_raw[:top_n]]):
            ch = _chunk(tid, full=False)
            if ch is None:
                continue
            tops.append({**ch, "rank": rank + 1,
                         "score": float(scores[rank]) if rank < len(scores) else None,
                         "is_gold": int(tid) in gold_ids})
        out_cases.append({
            "id": cid,
            "question": c["question"],
            "should_abstain": bool(c["should_abstain"]),
            "tag": c.get("tag") or "",
            "gold": gold,
            "gold_ids": gold_ids,
            "gold_missing": missing,
            "top": tops,
            "best_score": rep.get("best_score"),
            "in_report": bool(rep),
        })

    return {
        "schema": "qtrader.gold_review_payload/1",
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "cases_file": cases_file,
        "report_file": report_file,
        "data_version": data_version,
        "top_n": top_n,
        "n_cases": len(out_cases),
        "n_abstain": sum(1 for c in out_cases if c["should_abstain"]),
        "n_gold_missing": sum(1 for c in out_cases if c["gold_missing"]),
        "cases": out_cases,
    }


# ══ 渲染 ═════════════════════════════════════════════════════════════

def render_html(payload: dict[str, Any]) -> str:
    """把 payload 内嵌进单文件 HTML（**不联网**：无 CDN / 无 fetch）

    `</` 在 `<script>` 内必须先转义，否则语料正文里出现 `</script>` 会截断脚本
    （真实研报正文里有 HTML 片段，这不是假想风险）。
    """
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return _TEMPLATE.replace("/*__PAYLOAD__*/null", blob)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 RAG gold 复核工作台（spec 89 §2.8）")
    ap.add_argument("--cases", type=Path, default=CASES)
    ap.add_argument("--report", type=Path, default=None, help="top-N 来源报告（默认自动挑选）")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--top-n", type=int, default=TOP_N)
    ap.add_argument("--excerpt", type=int, default=EXCERPT)
    args = ap.parse_args()

    cases = load_cases(args.cases)
    version = data_version_of(args.cases)
    report_path = pick_report(version, args.report)
    report = json.loads(report_path.read_text(encoding="utf-8"))

    from client.services.local_db import get_db

    db = get_db("live")

    def lookup(ids: list[int]) -> dict[int, dict[str, Any]]:
        return fetch_chunks(db, ids)

    payload = build_payload(cases, report, lookup,
                            cases_file=_rel(args.cases), report_file=_rel(report_path),
                            data_version=version, top_n=args.top_n, excerpt=args.excerpt)
    html = render_html(payload)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")

    size_mb = len(html.encode("utf-8")) / 1024 / 1024      # 落盘字节数（不是字符数：
    print(f"✅ 复核工作台已生成：{_rel(args.out)}  ({size_mb:.2f} MB)")   # 中文 3 字节/字)
    print(f"   用例 {payload['n_cases']} 条（应拒答 {payload['n_abstain']}）"
          f" · data_version={version}")
    print(f"   top-N 来源：{_rel(report_path)}（reranker={report.get('reranker_forced') or 'default'}）")
    if payload["n_gold_missing"]:
        print(f"   ⚠️ {payload['n_gold_missing']} 条的 gold chunk 在库里已不存在"
              "（卡片上会红字标出，请判 fix_gold 或 drop）")
    print("   下一步：浏览器打开该 HTML → 键盘过完 → 导出复核结果 JSON → "
          ".venv/Scripts/python.exe demo/_apply_gold_review.py --patch <导出的 JSON>")
    return 0


def _rel(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(p)


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>RAG gold 复核工作台 · spec 89</title>
<style>
  :root {
    --bg:#0f1216; --panel:#171c22; --panel2:#1e242c; --line:#2a323c;
    --fg:#e6edf3; --dim:#9aa7b4; --ok:#2ea043; --warn:#d29922; --bad:#f85149;
    --fix:#388bfd; --accent:#f39c12;
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--fg);
         font:14px/1.65 "Segoe UI","Microsoft YaHei",system-ui,sans-serif; }
  header { position:sticky; top:0; z-index:9; background:var(--panel);
           border-bottom:1px solid var(--line); padding:10px 16px; }
  .row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  h1 { font-size:15px; margin:0 12px 0 0; font-weight:600; }
  .pill { background:var(--panel2); border:1px solid var(--line); border-radius:999px;
          padding:2px 10px; font-size:12px; color:var(--dim); }
  .bar { height:6px; background:var(--panel2); border-radius:3px; overflow:hidden;
         flex:1; min-width:140px; }
  .bar > i { display:block; height:100%; background:var(--ok); width:0; }
  button { background:var(--panel2); color:var(--fg); border:1px solid var(--line);
           border-radius:6px; padding:6px 12px; cursor:pointer; font-size:13px; }
  button:hover { border-color:#4a5766; }
  button.primary { background:var(--fix); border-color:var(--fix); color:#fff; }
  button.ok { background:var(--ok); border-color:var(--ok); color:#fff; }
  button.warn { background:var(--warn); border-color:var(--warn); color:#1b1b1b; }
  button.bad { background:var(--bad); border-color:var(--bad); color:#fff; }
  button.ghost { background:transparent; }
  button small { opacity:.75; }
  main { padding:16px; max-width:1180px; margin:0 auto; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:10px;
          padding:16px; }
  .q { font-size:19px; font-weight:600; line-height:1.5; margin:6px 0 10px; }
  .meta { color:var(--dim); font-size:12.5px; display:flex; gap:14px; flex-wrap:wrap; }
  .chip { border-radius:4px; padding:1px 8px; font-size:12px; }
  .chip.abstain { background:#3d2a12; color:#f0b429; border:1px solid #6b4a12; }
  .chip.answer { background:#12331d; color:#4ac26b; border:1px solid #1f5b31; }
  section { margin-top:16px; }
  section > h2 { font-size:13px; text-transform:uppercase; letter-spacing:.06em;
                 color:var(--dim); margin:0 0 8px; font-weight:600; }
  .chunk { background:var(--panel2); border:1px solid var(--line); border-radius:8px;
           padding:10px 12px; margin-bottom:8px; }
  .chunk.gold { border-left:3px solid var(--ok); }
  .chunk.top { border-left:3px solid var(--line); }
  .chunk.top.goldhit { border-left-color:var(--warn); }
  .chunk .head { display:flex; gap:10px; align-items:baseline; flex-wrap:wrap;
                 color:var(--dim); font-size:12.5px; margin-bottom:6px; }
  .chunk .head b { color:var(--fg); font-weight:600; }
  .text { white-space:pre-wrap; word-break:break-word; font-size:13.5px;
          max-height:260px; overflow:auto; }
  .text.collapsed { max-height:88px; overflow:hidden;
                    mask-image:linear-gradient(#000 60%,transparent); }
  .missing { color:var(--bad); font-weight:600; }
  .actions { display:flex; gap:8px; flex-wrap:wrap; margin-top:14px;
             border-top:1px solid var(--line); padding-top:12px; }
  .kbd { display:inline-block; min-width:16px; text-align:center; background:#0b0e12;
         border:1px solid var(--line); border-bottom-width:2px; border-radius:4px;
         padding:0 4px; font-size:11px; color:var(--dim); margin-right:4px; }
  textarea, input[type=text] { background:#0b0e12; color:var(--fg);
        border:1px solid var(--line); border-radius:6px; padding:6px 8px; font:inherit;
        width:100%; }
  .picker { display:flex; gap:6px; align-items:center; flex-wrap:wrap;
            background:#101820; border:1px dashed var(--line); border-radius:8px;
            padding:8px; margin-top:8px; }
  .picker button { padding:3px 9px; font-size:12px; }
  .status { font-size:12px; padding:2px 8px; border-radius:4px; }
  .status.none { background:#2a323c; color:var(--dim); }
  .status.ok { background:#12331d; color:#4ac26b; }
  .status.fix { background:#102a45; color:#58a6ff; }
  .status.pending { background:#3d2a12; color:#f0b429; }
  .status.drop { background:#3d1418; color:#ff7b72; }
  .hint { color:var(--dim); font-size:12.5px; }
  .toast { position:fixed; right:16px; bottom:16px; background:var(--panel2);
           border:1px solid var(--line); border-radius:8px; padding:10px 14px;
           box-shadow:0 8px 24px #0008; display:none; }
  .next { background:#101820; border:1px solid var(--line); border-radius:8px;
          padding:10px 12px; margin-top:14px; font-size:12.5px; color:var(--dim); }
  code { background:#0b0e12; border:1px solid var(--line); border-radius:4px;
         padding:1px 5px; font-size:12px; color:#79c0ff; }
  dialog { background:var(--panel); color:var(--fg); border:1px solid var(--line);
           border-radius:10px; max-width:760px; }
  details summary { cursor:pointer; color:var(--dim); font-size:12.5px; }
</style>
</head>
<body>
<header>
  <div class="row">
    <h1>RAG gold 复核工作台</h1>
    <span class="pill" id="p-progress">—</span>
    <div class="bar"><i id="p-bar"></i></div>
    <span class="pill" id="p-stats">—</span>
    <button class="ghost" id="btn-jump">跳转 <span class="kbd">g</span></button>
    <button class="ghost" id="btn-prev">上一条 <span class="kbd">←</span></button>
    <button class="ghost" id="btn-next">下一条 <span class="kbd">→</span></button>
    <button class="ghost" id="btn-next-un">下一条待复核 <span class="kbd">u</span></button>
    <button id="btn-export" class="primary">导出复核结果 JSON</button>
    <button class="ghost" id="btn-import">导入</button>
    <input type="file" id="file-import" accept="application/json" style="display:none">
  </div>
  <div class="row" style="margin-top:8px">
    <span class="hint">复核人：</span>
    <input type="text" id="reviewer" placeholder="填你的名字（写进 cases.meta.json）"
           style="width:240px">
    <label class="hint"><input type="checkbox" id="autonext" checked> 判定后自动跳下一条</label>
    <label class="hint"><input type="checkbox" id="only-un"> 只在待复核里循环</label>
    <span class="hint" id="p-source"></span>
    <span class="pill" id="kb-hint" style="display:none;border-color:#6b4a12;color:#f0b429">
      ⌨ 快捷键已暂停（输入框聚焦中）—— 按 Enter / Esc 回到键盘流</span>
  </div>
</header>

<main>
  <div class="card" id="card">载入中…</div>
  <div class="next" id="nextstep"></div>
</main>

<div class="toast" id="toast"></div>

<dialog id="dlg-jump">
  <form method="dialog" style="min-width:320px">
    <h3 style="margin-top:0">跳到用例</h3>
    <input type="text" id="jump-id" placeholder="如 rag-0257 / rag-a003">
    <div class="row" style="margin-top:10px; justify-content:flex-end">
      <button value="ok" class="primary">跳转</button>
    </div>
  </form>
</dialog>

<script id="payload" type="application/json">/*__PAYLOAD__*/null</script>
<script>
(function () {
  const DATA = JSON.parse(document.getElementById('payload').textContent);
  const LS = 'qtrader.gold_review.v1:' + DATA.data_version;
  const VERDICTS = { ok:'正确', fix_gold:'改 gold', flip_to_answerable:'改为可答',
                     flip_to_abstain:'改为应拒答', drop:'建议剔除', pending:'待定' };
  let st = { reviewer:'', items:{} };
  let idx = 0;
  let cur = null;   // 当前选中的候选 chunk（fix_gold 用）

  try {
    const raw = localStorage.getItem(LS);
    if (raw) st = JSON.parse(raw);
  } catch (e) { /* 坏数据就当没存过 */ }

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s)
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
      .replace(/"/g,'&quot;');
  const save = () => { try { localStorage.setItem(LS, JSON.stringify(st)); } catch (e) {} };

  /** 本地时间的 ISO 串（**不用 toISOString**：那是 UTC，会把 22:18 记成 14:18） */
  function localStamp() {
    const d = new Date(), p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
         + `T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function setTyping(on) {
    const el = $('kb-hint');
    if (el) el.style.display = on ? '' : 'none';
  }
  document.addEventListener('focusin', (e) => {
    const t = (e.target.tagName || '').toLowerCase();
    setTyping(t === 'input' || t === 'textarea');
  });
  document.addEventListener('focusout', () => setTimeout(() => {
    const t = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
    setTyping(t === 'input' || t === 'textarea');
  }, 0));

  function toast(msg) {
    const t = $('toast'); t.textContent = msg; t.style.display = 'block';
    clearTimeout(t._h); t._h = setTimeout(() => { t.style.display = 'none'; }, 2600);
  }
  function itemOf(id) { return st.items[id] || { verdict: '', gold_chunk_ids: [], note: '' }; }
  function reviewedCount() {
    return Object.values(st.items).filter(v => v && VERDICTS[v.verdict]).length;
  }
  function stats() {
    const v = Object.values(st.items);
    const g = (k) => v.filter(x => x.verdict === k).length;
    return { ok:g('ok'), fix:g('fix_gold'), ans:g('flip_to_answerable'),
             abs:g('flip_to_abstain'), drop:g('drop'), pending:g('pending') };
  }
  function refreshHeader() {
    const n = reviewedCount(), total = DATA.n_cases, s = stats();
    $('p-progress').textContent = `已复核 ${n} / ${total}`;
    $('p-bar').style.width = (total ? (n / total * 100) : 0) + '%';
    $('p-stats').textContent = `正确 ${s.ok} · 改gold ${s.fix} · 改可答 ${s.ans} · `
      + `改应拒答 ${s.abs} · 剔除 ${s.drop} · 待定 ${s.pending}`;
    $('p-source').textContent = `data_version=${DATA.data_version} · top-N 来源 `
      + `${DATA.report_file}`;
  }

  function order() {
    if (!$('only-un').checked) return DATA.cases.map((c, i) => i);
    return DATA.cases.map((c, i) => i).filter(i => {
      const it = itemOf(DATA.cases[i].id);
      return !it.verdict || it.verdict === 'pending';
    });
  }

  function chunkHtml(ch, kind) {
    const d = ch.doc || {};
    const score = (ch.score == null) ? '' : ` · rerank ${ch.score.toFixed(4)}`;
    const head = kind === 'gold'
      ? `<b>gold #${ch.chunk_id}</b>`
      : `<b>#${ch.rank} · chunk ${ch.chunk_id}</b>${score}` +
        (ch.is_gold ? ' <span class="chip answer">已是 gold</span>' : '');
    return `<div class="chunk ${kind} ${kind === 'gold' ? '' : (ch.is_gold ? 'goldhit' : 'top')}"
                 data-cid="${ch.chunk_id}">
      <div class="head">${head}
        <span>${esc(d.stock_code || '—')}</span>
        <span>${esc(d.published_at || '')}</span>
        <span>${esc(ch.breadcrumb || '')}</span>
        <span>${ch.char_len} 字</span>
        <span>doc ${ch.doc_id}</span>
      </div>
      <div class="head"><b>${esc(d.title || '(无标题)')}</b></div>
      <div class="text collapsed" data-role="text">${esc(ch.text)}</div>
      <div class="row" style="margin-top:6px">
        <button class="ghost" data-act="toggle">展开全文</button>
        ${kind === 'top' ? `<button data-act="pick">设为 gold</button>` : ''}
        ${d.url ? `<a class="hint" href="${esc(d.url)}" target="_blank" rel="noopener">原文链接</a>` : ''}
      </div>
    </div>`;
  }

  function render() {
    const list = order();
    if (!list.length) { $('card').innerHTML = '<h2>待复核队列已空 🎉</h2>'
      + '<p class="hint">导出复核结果后，用 <code>demo/_apply_gold_review.py</code> 落盘。</p>';
      refreshHeader(); return; }
    if (!list.includes(idx)) idx = list[0];
    const c = DATA.cases[idx];
    const it = itemOf(c.id);
    const isAbstain = c.should_abstain;
    const goldBlock = c.gold.length
      ? c.gold.map(ch => chunkHtml(ch, 'gold')).join('')
      : '<p class="hint">（本题标记为「应拒答」，无 gold；若你在下面的检索结果里找到了能回答它的片段，请判「改为可答」并指定 chunk）</p>';
    const missing = c.gold_missing && c.gold_missing.length
      ? `<p class="missing">⚠️ gold chunk ${c.gold_missing.join(', ')} 在库里已不存在
         （语料漂移）—— 请判「改 gold」或「建议剔除」</p>` : '';
    const noteVal = esc(it.note || '');
    const picked = (it.gold_chunk_ids || []).join(', ');

    $('card').innerHTML = `
      <div class="row" style="justify-content:space-between">
        <div class="meta">
          <span><b>${esc(c.id)}</b></span>
          <span class="chip ${isAbstain ? 'abstain' : 'answer'}">
            ${isAbstain ? '标为应拒答' : '标为可答'}</span>
          <span>${esc(c.tag)}</span>
          <span>${c.in_report ? ('best_score ' + (c.best_score == null ? '—' : Number(c.best_score).toFixed(4))) : '<span class="missing">不在本次报告内</span>'}</span>
        </div>
        <span class="status ${({ok:'ok', fix_gold:'fix', flip_to_answerable:'fix',
                               flip_to_abstain:'fix', drop:'drop', pending:'pending'}[it.verdict]) || 'none'}">
          当前判定：${it.verdict ? VERDICTS[it.verdict] : '未复核'}</span>
      </div>
      <div class="q">${esc(c.question)}</div>
      <details><summary>复核判据（点开）</summary>
        <ul class="hint">
          <li><b>可答题</b>：gold 原文里必须真的含答案（数字/事实）。原文答不上 → 在下面 top-N 里找对的片段，判「改 gold」。</li>
          <li><b>应拒答题</b>：语料里确实没有依据才算对（错的是"题本身有答案却被标成拒答"）。</li>
          <li>问题本身含混、重复、或答案依赖语料外信息 → 判「建议剔除」（不会自动删，落盘时单列给你决定）。</li>
          <li>时间敏感（"上周末公告"这类）→ 只要 gold 原文能答就算对。</li>
        </ul>
      </details>
      ${missing}
      <section><h2>gold 依据（${c.gold.length} 条）</h2>${goldBlock}</section>
      <section><h2>当前检索 top-${DATA.top_n}（改 gold 的候选来源）</h2>
        ${c.top.map(t => chunkHtml(t, 'top')).join('') || '<p class="hint">无检索结果</p>'}
      </section>
      <div class="picker">
        <span class="hint">已选 chunk：</span>
        <input type="text" id="picked" value="${esc(picked)}" placeholder="点上面「设为 gold」，或手填 chunk_id（逗号分隔）" style="flex:1;min-width:220px">
        <button class="ghost" data-act="clear-pick">清空</button>
      </div>
      <textarea id="note" rows="2" placeholder="备注（改 gold 的原因 / 为什么该拒答 / 建议剔除的理由）">${noteVal}</textarea>
      <div class="actions" data-role="actions"></div>`;

    renderActions(c, it, isAbstain);
    refreshHeader();
    window.scrollTo({ top: 0 });
  }

  function renderActions(c, it, isAbstain) {
    const box = $('card').querySelector('[data-role=actions]');
    // [快捷键, 样式, 文案, 提示, verdict]
    // ⚠️ `data-verdict` 必须是**闭集里的 verdict 字面量**，`data-key` 才是快捷键。
    //    第一版把快捷键 '1'..'5' 直接写进了 `data-verdict`，于是落库的 verdict 全是 "1"，
    //    统计恒为 0、状态永远显示"未复核" —— 单测查不到，真浏览器一按就现形。
    const actions = isAbstain
      ? [['1', 'ok', '确实无依据', '', 'ok'],
         ['2', 'primary', '改为可答', '（先在上面选 chunk）', 'flip_to_answerable'],
         ['4', 'ghost', '待定', '', 'pending'],
         ['5', 'warn', '建议剔除', '', 'drop']]
      : [['1', 'ok', 'gold 正确', '', 'ok'],
         ['2', 'primary', '改 gold', '（先在下面选 chunk）', 'fix_gold'],
         ['3', 'bad', '改为应拒答', '（语料无依据）', 'flip_to_abstain'],
         ['4', 'ghost', '待定', '', 'pending'],
         ['5', 'warn', '建议剔除', '', 'drop']];
    box.innerHTML = actions.map(([key, cls, label, hint, verdict]) =>
      `<button class="${cls}" data-key="${key}" data-verdict="${verdict}">`
      + `<span class="kbd">${key}</span>${label}`
      + (hint ? ` <small>${hint}</small>` : '') + `</button>`).join('')
      + `<button class="ghost" data-verdict="clear">清除本条判定</button>`;
  }

  function commit(verdict) {
    const c = DATA.cases[idx];
    const it = itemOf(c.id);
    if (verdict === 'clear') { delete st.items[c.id]; save(); render(); return; }
    if (!VERDICTS[verdict]) { toast('内部错误：未知判定 ' + verdict); return; }
    if (verdict === 'fix_gold' || verdict === 'flip_to_answerable') {
      const raw = ($('picked') && $('picked').value || '').trim();
      const ids = raw.split(',').map(s => parseInt(s.trim(), 10)).filter(n => !isNaN(n));
      if (!ids.length) { toast('先在 top-N 里点「设为 gold」，或手填 chunk_id'); return; }
      it.gold_chunk_ids = ids;
    } else {
      it.gold_chunk_ids = [];
    }
    it.verdict = verdict;
    it.note = ($('note') && $('note').value || '').trim();
    st.items[c.id] = it;
    save();
    if ($('autonext').checked) move(1); else render();
  }

  function move(step) {
    const list = order();
    if (!list.length) { render(); return; }
    let pos = list.indexOf(idx);
    if (pos < 0) pos = 0;
    idx = list[(pos + step + list.length) % list.length];
    render();
  }

  function nextUnreviewed() {
    const list = order();
    const pos = list.indexOf(idx);
    const after = list.slice(pos + 1).concat(list.slice(0, pos + 1));
    const hit = after.find(i => {
      const it = itemOf(DATA.cases[i].id);
      return !it.verdict || it.verdict === 'pending';
    });
    if (hit == null) { toast('没有待复核的用例了'); return; }
    idx = hit; render();
  }

  // ── 事件（委托）──
  $('card').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-act]');
    if (btn) {
      const chunk = btn.closest('.chunk');
      if (btn.dataset.act === 'toggle') {
        const t = chunk.querySelector('[data-role=text]');
        t.classList.toggle('collapsed');
        btn.textContent = t.classList.contains('collapsed') ? '展开全文' : '收起';
      } else if (btn.dataset.act === 'pick') {
        const cid = parseInt(chunk.dataset.cid, 10);
        const box = $('picked');
        const ids = box.value.split(',').map(s => parseInt(s.trim(), 10)).filter(n => !isNaN(n));
        if (!ids.includes(cid)) ids.push(cid);
        box.value = ids.join(', ');
        toast('已选 chunk ' + cid);
      } else if (btn.dataset.act === 'clear-pick') {
        $('picked').value = '';
      }
      return;
    }
    const v = e.target.closest('button[data-verdict]');
    if (v) commit(v.dataset.verdict);
  });

  document.addEventListener('keydown', (e) => {
    const tag = (e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea') {
      // 输入框里打字**绝不能**触发判定（备注里写 "1" 不能把题判成"正确"）；
      // 但 Enter / Esc 要能回到键盘流 —— 否则用户填完复核人名后，
      // 前几次按键会被静默吃进输入框（2026-10-17 真机验证就是这么踩到的）。
      if (e.key === 'Enter' || e.key === 'Escape') { e.target.blur(); e.preventDefault(); }
      return;
    }
    if (e.key === 'ArrowRight' || e.key === 'j') { move(1); e.preventDefault(); }
    else if (e.key === 'ArrowLeft' || e.key === 'k') { move(-1); e.preventDefault(); }
    else if (e.key === 'u') { nextUnreviewed(); e.preventDefault(); }
    else if (e.key === 'g') { $('dlg-jump').showModal(); $('jump-id').focus(); e.preventDefault(); }
    else if (/^[1-5]$/.test(e.key)) {
      const btn = $('card').querySelector(`button[data-key="${e.key}"]`);
      if (btn) { commit(btn.dataset.verdict); e.preventDefault(); }
    }
  });

  $('btn-prev').onclick = () => move(-1);
  $('btn-next').onclick = () => move(1);
  $('btn-next-un').onclick = nextUnreviewed;
  $('only-un').onchange = render;
  $('reviewer').value = st.reviewer || '';
  $('reviewer').oninput = (e) => { st.reviewer = e.target.value; save(); };
  $('btn-jump').onclick = () => { $('dlg-jump').showModal(); $('jump-id').focus(); };
  $('jump-id').onkeydown = (e) => {
    if (e.key !== 'Enter') return;
    const want = e.target.value.trim();
    const i = DATA.cases.findIndex(c => c.id === want);
    if (i < 0) { toast('找不到用例 ' + want); return; }
    idx = i; $('dlg-jump').close(); render();
  };

  function download(name, text) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
    a.download = name; document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 0);
  }

  function buildPatch() {
    return {
      schema: 'qtrader.gold_review/1',
      data_version: DATA.data_version,
      cases_file: DATA.cases_file,
      reviewer: st.reviewer || '',
      reviewed_at: localStamp(),
      items: st.items,
    };
  }

  $('btn-export').onclick = () => {
    const total = DATA.n_cases, done = reviewedCount();
    if (done < total && !confirm(`还有 ${total - done} 条未复核。仍要导出吗？`)) return;
    download(`gold_review_${DATA.data_version}.json`,
             JSON.stringify(buildPatch(), null, 2));
    toast('已导出；把它放到 tests/eval/rag/gold_review.json 后跑 _apply_gold_review.py');
  };

  $('btn-import').onclick = () => $('file-import').click();
  $('file-import').onchange = (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = () => {
      try {
        const patch = JSON.parse(r.result);
        if (patch.data_version !== DATA.data_version) {
          alert('data_version 不一致：该文件属于 ' + patch.data_version
                + '，当前 ' + DATA.data_version); return;
        }
        st.items = Object.assign({}, st.items, patch.items || {});
        st.reviewer = patch.reviewer || st.reviewer;
        $('reviewer').value = st.reviewer || '';
        save(); render(); toast('已导入 ' + Object.keys(patch.items || {}).length + ' 条判定');
      } catch (err) { alert('解析失败：' + err.message); }
    };
    r.readAsText(f, 'utf-8');
  };

  // ── 自动化验证钩子（playwright-cli 演练用；导出的仍是上面同一个 buildPatch）──
  //    存在的理由：导出按钮走 `buildPatch()`，验证也走同一个函数，
  //    避免"验的是一套、按钮导出的是另一套"。
  window.__goldReview = {
    dataVersion: DATA.data_version,
    nCases: DATA.n_cases,
    state: () => st,
    buildPatch: buildPatch,
    setVerdict: (id, verdict, gold) => {
      st.items[id] = { verdict: verdict, gold_chunk_ids: gold || [], note: 'auto-verify' };
      save();
      return st.items[id];
    },
    goTo: (id) => {
      const i = DATA.cases.findIndex(c => c.id === id);
      if (i >= 0) { idx = i; render(); }
      return i;
    },
    current: () => DATA.cases[idx].id,
  };

  $('nextstep').innerHTML =
    `<b>下一步</b>：复核完点右上「导出复核结果 JSON」，把文件存成
     <code>tests/eval/rag/gold_review.json</code>，然后运行：
     <code>.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json</code>
     —— 它会先 <b>--dry-run 式校验</b>；确认无误再加 <code>--write</code> 落盘
     （改 <code>cases.json</code> / <code>cases.meta.json</code> / <code>data_version.txt</code>），
     随后按提示重跑消融。`;

  render();
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
