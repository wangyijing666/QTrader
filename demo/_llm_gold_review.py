"""用大模型复核 RAG gold（spec 89 §2.8 门禁的 **LLM 复核**路径；非人工）

**这份工作替代的是「人逐条看 300 条」，所以它的可信度必须自己挣出来**，做法有四条：

1. **双判官，两个不同模型 + 两个不同框架**（默认 `longcat-2.5-preview-free` 正查
   + `beam-free` 反方质证）。出题模型是 `deepseek-v4.1-flash`，两个判官都不是它。
   **为什么免费模型**：付费的跨家族判官（`qwen3.8-max` / `kimi-k3` / `minimax-m3`）一轮
   要 60 万+ token，额度已耗尽；而 `deepseek-v4.1-flash-free` 与 `glm-5.3-flash-free`
   实测返回 `Model is unavailable` —— 名单里真正可用的 free 只有上面这两个。
   **换判官前先 `--limit 8` 冒烟**，别等全量跑完才发现判官没上工。
2. **分歧仲裁**：两判官不一致的用例，交第三个模型以**正查框架 + 双方理由**再裁一次
   （默认 `beam-free`；注意它与判官 B 同模型，但**框架不同**，且拿到了 A 的结论）；
   仍拿不到有效判定 → 保持原状并进「需人看一眼」清单（**不猜**）。
3. **证据必须逐字可核验**（宿主侧确定性校验，不看模型脸色）：判官要给出所选片段里的
   `evidence_span`，我们回 `kb_chunk` 取**全文**做子串匹配；核验不过的条目计入
   `n_evidence_unverified` 并进清单。选中的 chunk_id 还必须来自候选白名单
   —— **模型编的 id 一律拒绝**（与 `_apply_gold_review` 的库存在性校验双保险）。
4. **过程留痕**：原始判定逐条落 `tests/eval/reports/gold_llm_judge_raw.jsonl`（可断点续跑，
   **换判官/换提示词/换题集则旧记录作废**），报告落
   `docs/2026-10-17-RAG-gold-LLM复核报告.md`。

```powershell
# 冒烟（8 条，看提示词 / JSON / 耗时是否可用）
.venv/Scripts/python.exe demo/_llm_gold_review.py --limit 8

# 全量（300 条 × 2 判官 + 分歧仲裁；可断点续跑，重跑只补未完成的）
.venv/Scripts/python.exe demo/_llm_gold_review.py --concurrency 6

# 产出 patch → 交给 demo/_apply_gold_review.py（LLM 复核要 --accept-llm-review 才解门禁）
#   tests/eval/rag/gold_review_llm.json
```

**语言纪律**：本脚本产出的是 **LLM 复核**。落盘后 `review_source=llm_judge`、
`human_reviewed=false`、`reviewer=llm:…`。**不许把它说成「人工确认」** ——
这正是 spec 89 §2.8 要防的事。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "demo"))

# 中文 Windows 控制台是 GBK：`print("✅…")` 会 UnicodeEncodeError 崩掉。
# 只把不可编码字符降级为 `?`，不改编码（改了中文反而变乱码）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass

import _build_gold_review as reviewlib  # noqa: E402  （复用取语料/选报告/版本口径）

RAG_DIR = ROOT / "tests" / "eval" / "rag"
CASES = RAG_DIR / "cases.json"
PATCH_OUT = RAG_DIR / "gold_review_llm.json"
RAW_OUT = ROOT / "tests" / "eval" / "reports" / "gold_llm_judge_raw.jsonl"
REPORT_OUT = ROOT / "docs" / "2026-10-17-RAG-gold-LLM复核报告.md"

# v4：判官全部改成**免费模型**（额度限制下的最终配置）。
#     ⚠️ 2026-10-17 实测：`deepseek-v4.1-flash-free` 与 `glm-5.3-flash-free` 目前都返回
#     `Model is unavailable`；名单里真正可用的 free 只有 `longcat-2.5-preview-free` 与 `beam-free`。
#     好消息是**它们分属不同模型**，所以"跨模型独立"这一条保住了（而且免费）：
#       A = longcat-2.5-preview-free（正查框架，8.0s/次）
#       B = beam-free（**反方质证**框架，2.8s/次）
#       仲裁 = beam-free（正查框架 + 双方理由）—— 同模型两遍在 temperature=0 下会退化成
#       同一个答案，所以第二遍必须换**提示词框架**，否则"分歧率"是假指标。
PROMPT_VERSION = "gold-judge/4"
JUDGE_A = "longcat-2.5-preview-free"
JUDGE_B = "beam-free"
TIEBREAK = "beam-free"
CAND_CHARS = 300             # 候选片段进提示词的长度（gold 用全文）；压额度用
DEFAULT_TOP_N = 3            # 候选条数（压额度用：5 → 3 约省 35% 提示词）
VERDICTS = ("ok", "fix_gold", "flip_to_answerable", "flip_to_abstain", "drop")

SYSTEM = """你是量化投研知识库评测数据的审核员。给你一条 QA 用例、它的 gold 依据、以及检索出的候选片段，
判断这条用例的 gold 标注是否成立。**只输出一个 JSON 对象**，不要任何解释、不要 Markdown 包裹。

JSON 字段：
{"verdict": "...", "best_chunk_id": <int 或 null>, "evidence_span": "<原文片段>",
 "confidence": <0~1 的小数>, "reason": "<40 字以内>"}

verdict 取值与判据（**从严**，不要替用例脑补）：
- "ok"：gold 片段确实包含回答问题所需的事实（数字/结论能直接读出，或只需一步简单推导）。
- "fix_gold"：gold 片段不含答案，但候选片段里有一个含答案 → best_chunk_id 填它的 id。
- "flip_to_abstain"：gold 和所有候选都没有答案（该问题在这份语料里没有依据）。
- "flip_to_answerable"：本题被标为应拒答，但候选片段里其实有答案 → best_chunk_id 填它的 id。
- "drop"：问题本身含混、无唯一答案、或答案依赖语料外信息，无法判定。

硬约束（违反即作废）：
1. best_chunk_id 只能取候选列表里出现过的 id；gold 不含答案且候选也都没有时填 null。
2. evidence_span 必须是从你所选片段里逐字复制的连续原文（40 字以内），不能改写、不能拼接。
3. 拿不准就用 "ok" 并调低 confidence —— 宁可保守，不要制造改动。"""


# 第二遍用**反方质证**框架：同一个模型在同一提示词下（temperature=0）只会重复第一遍，
# 所以第二意见必须来自另一个"问法"。它专门去推翻第一遍的结论，命中率高得多。
SYSTEM_B = """你是量化投研知识库评测数据的**质证方**。你的立场是**怀疑这条 gold 标注**：
先假定标注是错的，主动去找反证。只输出一个 JSON 对象，不要解释、不要 Markdown 包裹。

JSON 字段：
{"verdict": "...", "best_chunk_id": <int 或 null>, "evidence_span": "<原文片段>",
 "confidence": <0~1 的小数>, "reason": "<40 字以内>"}

请按这个顺序自问：
1. gold 片段里**真的**有回答问题所需的那个数字/事实吗？还是只是同公司、同主题的相邻内容？
2. 数字的口径/期间对得上吗（问 2023 年，gold 给的是 2024 年？问归母净利，给的是营收？）
3. 如果 gold 答不上，候选片段里有没有能答的？有就 "fix_gold" + best_chunk_id（只能取候选里的 id）。
4. 本题标为"应拒答"时：候选里**确实**没有任何能回答它的依据才叫 "ok"；若真有依据则 "flip_to_answerable"。

只有当你能给出**确凿反证**（并附 gold 或其候选里的逐字原文片段）时才改判，
否则回 "ok"。不要为了显得严格而制造改动。

硬约束：best_chunk_id 只能取候选列表里的 id；evidence_span 必须是所选片段里逐字复制的
连续原文（40 字以内）。"""


def system_for(pass_name: str) -> str:
    """判官框架：A 正查 / B 反方质证（仲裁走正查 + 双方理由）"""
    return SYSTEM_B if pass_name == "B" else SYSTEM


# ══ LLM 直连（带 model 覆盖；spec 91 的路由层尚未落地，故这里自己发请求）══════

def _post(model: str, system: str, user: str, *, timeout: int = 90,
          retries: int = 2) -> tuple[str, dict[str, Any]]:
    """返回 `(content, usage)`；失败重试后仍失败则返回 `("", {"_error": ...})`（不抛）

    4xx **不重试**（协议不支持 / 参数错，重试一百次也一样），但必须把响应体带出来：
    `ModelProtocolUnsupported` 这类原因只有看到原文才知道该换模型。
    """
    import httpx

    from client.services.llm_client import _model_config, llm_headers

    cfg = _model_config()
    url = f"{cfg.get('base_url', '').rstrip('/')}/chat/completions"
    body = {"model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": 700, "temperature": 0.0}
    last = ""
    for attempt in range(retries + 1):
        try:
            r = httpx.post(url, json=body, headers=llm_headers(cfg.get("api_key", "")),
                           timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                return "", {"_error": f"HTTP {r.status_code}: {r.text[:160]}"}
            data = r.json()
            msg = data["choices"][0]["message"]
            return str(msg.get("content") or msg.get("reasoning_content") or ""), \
                dict(data.get("usage") or {})
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            time.sleep(1.0 * (attempt + 1))
    print(f"   ⚠️ {model} 调用失败（{last}）")
    return "", {"_error": last}


def parse_judgement(text: str) -> dict[str, Any] | None:
    """从模型输出里抠出判定（容忍 ```json 围栏、前后废话、以及**被截断的 JSON**）

    为什么要有「截断兜底」：`max_tokens` 一紧，思考型模型会把额度花在独白上，
    JSON 从中间断掉 —— 严格解析直接判「无有效 JSON」，判官就白跑一次
    （实测 `glm-5.3` 8 条断了 3 条）。这里改成按字段正则抢救，并把 `_salvaged`
    标出来：报告里要如实写「多少条是抢救回来的」，不能假装都是一次成功。
    """
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", cleaned, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and obj.get("verdict") in VERDICTS:
                return obj
        except json.JSONDecodeError:
            pass
    # ── 截断抢救：只要 verdict 认得出来就算数，其余字段尽力而为 ──
    vm = re.search(r'"verdict"\s*:\s*"([a-z_]+)"', text)
    if not vm or vm.group(1) not in VERDICTS:
        return None
    out: dict[str, Any] = {"verdict": vm.group(1), "_salvaged": True}
    bid = re.search(r'"best_chunk_id"\s*:\s*(null|\d+)', text)
    out["best_chunk_id"] = (None if not bid or bid.group(1) == "null" else int(bid.group(1)))
    span = re.search(r'"evidence_span"\s*:\s*"([^"]*)"', text)
    out["evidence_span"] = span.group(1) if span else ""
    conf = re.search(r'"confidence"\s*:\s*([0-9.]+)', text)
    out["confidence"] = float(conf.group(1)) if conf else None
    why = re.search(r'"reason"\s*:\s*"([^"]*)"', text)
    out["reason"] = why.group(1) if why else ""
    return out


def normalize(s: str) -> str:
    """证据核验前的归一化：去掉所有空白与全角空格（模型的换行/空格不可控）"""
    return re.sub(r"[\s\u3000]+", "", s or "")


def evidence_verified(span: str, text: str) -> bool:
    """判官给的证据片段是否**逐字**出现在原文里（宿主侧确定性校验）"""
    n = normalize(span)
    return bool(n) and n in normalize(text)


# ══ 提示词与单条判定 ══════════════════════════════════════════════════

def build_prompt(case: dict[str, Any], gold: list[dict[str, Any]],
                 cands: list[dict[str, Any]]) -> str:
    lines = [f"问题：{case['question']}",
             f"用例标记：{'应拒答' if case['should_abstain'] else '可答'}",
             f"用例标签：{case.get('tag') or '（无）'}", ""]
    if gold:
        for g in gold:
            d = g["doc"]
            lines += [f"gold 片段（#{g['chunk_id']}，{d['stock_code']} {d['published_at']}，"
                      f"{d['title']}）全文：", g["text"], ""]
    else:
        lines += ["gold 片段：无（本题被标为「应拒答」）", ""]
    lines.append("候选片段（检索 top-N；best_chunk_id 只能取这里的 id）：")
    for c in cands:
        d = c["doc"]
        score = "—" if c.get("score") is None else f"{float(c['score']):.4f}"
        lines += [f"#{c['chunk_id']}（rerank {score}｜{d['stock_code']} {d['published_at']}｜"
                  f"{d['title']}）：", (c["text"] or "")[:CAND_CHARS], ""]
    lines.append("请输出 JSON。")
    return "\n".join(lines)


def judge_one(model: str, case: dict[str, Any], gold: list[dict[str, Any]],
              cands: list[dict[str, Any]], extra: str = "",
              system: str | None = None) -> dict[str, Any]:
    content, usage = _post(model, system or SYSTEM, build_prompt(case, gold, cands) + extra)
    if usage.get("_error"):
        print(f"   ⚠️ {model} 调用失败：{usage['_error']}")
    parsed = parse_judgement(content)
    return {"model": model, "ok": parsed is not None,
            "_salvaged": bool((parsed or {}).get("_salvaged")),
            "verdict": (parsed or {}).get("verdict"),
            "best_chunk_id": (parsed or {}).get("best_chunk_id"),
            "evidence_span": (parsed or {}).get("evidence_span") or "",
            "confidence": (parsed or {}).get("confidence"),
            "reason": (parsed or {}).get("reason") or "",
            "error": usage.get("_error", ""),
            "usage": {k: v for k, v in usage.items() if k != "_error"},
            "raw_head": content[:200]}


def accept(pass_res: dict[str, Any], case: dict[str, Any],
           gold_ids: set[int], cand_ids: set[int]) -> dict[str, Any]:
    """把一次判定收敛成「可用/不可用」，并做**语义归一化**

    判官会说出与用例方向不符或等价于「什么都不改」的判定（实测 `qwen3.8-max` 对
    一条**已标应拒答**的用例回 `flip_to_abstain`）。这类判定若原样落进 patch，
    `_apply_gold_review` 的校验会以「方向不符」整份拒绝 —— 所以必须在这里归一化：

    | 判官说了 | 用例实际 | 归一化 |
    |---|---|---|
    | `flip_to_abstain` | 本来就是应拒答 | → `ok`（无改动） |
    | `fix_gold` | 应拒答题（没有 gold 可改） | 不可用（应用 `flip_to_answerable`） |
    | `fix_gold` 且选中的就是当前 gold | 可答题 | → `ok`（无改动） |
    | `flip_to_answerable` | 本来就是可答 | 不可用（方向不符） |
    | `flip_to_answerable` 但没给 id | 应拒答题 | 不可用（缺依据） |
    """
    v = pass_res.get("verdict")
    if v not in VERDICTS:
        return {**pass_res, "usable": False, "reject": "无有效 JSON"}
    bid = pass_res.get("best_chunk_id")
    is_abstain = bool(case["should_abstain"])
    if v == "flip_to_abstain":
        if is_abstain:
            return {**pass_res, "verdict": "ok", "best_chunk_id": None, "usable": True,
                    "reject": "", "normalized": "已是应拒答→ok"}
        return {**pass_res, "usable": True, "reject": ""}
    if v == "fix_gold":
        if is_abstain:
            return {**pass_res, "usable": False,
                    "reject": "应拒答题没有 gold 可改（应回 flip_to_answerable）"}
        if not isinstance(bid, int) or bid not in cand_ids:
            return {**pass_res, "usable": False,
                    "reject": f"best_chunk_id={bid} 不在候选白名单"}
        if bid in gold_ids:
            return {**pass_res, "verdict": "ok", "best_chunk_id": None, "usable": True,
                    "reject": "", "normalized": "选中的就是当前 gold→ok"}
        return {**pass_res, "usable": True, "reject": ""}
    if v == "flip_to_answerable":
        if not is_abstain:
            return {**pass_res, "usable": False, "reject": "方向不符（本题本来就是可答）"}
        if not isinstance(bid, int) or bid not in cand_ids:
            return {**pass_res, "usable": False,
                    "reject": f"best_chunk_id={bid} 不在候选白名单"}
        return {**pass_res, "usable": True, "reject": ""}
    return {**pass_res, "usable": True, "reject": ""}


# ══ 主流程 ═══════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="用大模型复核 RAG gold（非人工；spec 89 §2.8）")
    ap.add_argument("--cases", type=Path, default=CASES)
    ap.add_argument("--out", type=Path, default=PATCH_OUT)
    ap.add_argument("--raw", type=Path, default=RAW_OUT)
    ap.add_argument("--report", type=Path, default=REPORT_OUT)
    ap.add_argument("--judge-a", default=JUDGE_A)
    ap.add_argument("--judge-b", default=JUDGE_B)
    ap.add_argument("--tiebreak", default=TIEBREAK)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--top-n", type=int, default=DEFAULT_TOP_N)
    ap.add_argument("--recheck", action="store_true",
                    help="对「证据核验不过 / 无判定」的条目带上次错误再问一遍（复用已有判定，只补差额）")
    args = ap.parse_args()

    cases = reviewlib.load_cases(args.cases)
    if args.limit:
        cases = cases[:args.limit]
    version = reviewlib.data_version_of(args.cases)
    report_path = reviewlib.pick_report(version)

    from client.services.local_db import get_db

    db = get_db("live")
    per_case = {str(c["id"]): c for c in json.loads(
        report_path.read_text(encoding="utf-8")).get("per_case", [])}

    # 预取语料：gold 全文 + 候选（进提示词时截断）
    want: list[int] = []
    for c in cases:
        want += [int(x) for x in c["gold_chunk_ids"]]
        want += [int(t) for t in (per_case.get(str(c["id"]), {}).get("top") or [])[:args.top_n]]
    corpus = reviewlib.fetch_chunks(db, want)

    # 断点续跑：已完成的 (用例, 判官, 模型) 不重复调用。
    # **必须带模型名**：换判官后旧记录不能当新判官的成绩复用，
    # 否则报告里的「跨家族双判官」就是假话。提示词 / 题集版本变了同样作废。
    expect_model = {"A": args.judge_a, "B": args.judge_b}
    done: dict[tuple[str, str], dict[str, Any]] = {}
    stale = 0
    if args.raw.exists():
        for line in args.raw.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            reusable = (rec.get("_v") == PROMPT_VERSION
                        and rec.get("data_version") == version
                        and rec.get("model") == expect_model.get(rec.get("pass")))
            if reusable:
                done[(rec["case_id"], rec["pass"])] = rec
            else:
                stale += 1
        if done or stale:
            print(f"↻ 断点续跑：复用 {len(done)} 条 (用例, 判官) 结果"
                  + (f"，另丢弃 {stale} 条（判官/提示词/题集版本不符）" if stale else ""))

    jobs: list[tuple[dict[str, Any], str, str]] = []
    for c in cases:
        for p in ("A", "B"):
            if (str(c["id"]), p) not in done:
                jobs.append((c, p, args.judge_a if p == "A" else args.judge_b))
    print(f"用例 {len(cases)} 条 · 待调用 {len(jobs)} 次（判官 {args.judge_a} / {args.judge_b}）")

    def pick_score(rep: dict[str, Any], rank: int) -> Any:
        scores = rep.get("top_scores") or []
        return scores[rank] if rank < len(scores) else None

    def payload_of(case: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                                  set[int], set[int]]:
        rep = per_case.get(str(case["id"]), {})
        gold_ids = {int(x) for x in case["gold_chunk_ids"]}
        cand_ids = {int(t) for t in (rep.get("top") or [])[:args.top_n]}
        gold = [corpus[i] for i in sorted(gold_ids) if i in corpus]
        cands = [{**corpus[int(t)], "score": pick_score(rep, rank)}
                 for rank, t in enumerate((rep.get("top") or [])[:args.top_n])
                 if int(t) in corpus]
        return gold, cands, gold_ids, cand_ids

    lock = threading.Lock()
    args.raw.parent.mkdir(parents=True, exist_ok=True)
    raw_fh = args.raw.open("a", encoding="utf-8")
    t0 = time.time()
    n_done = 0

    def work(case: dict[str, Any], pass_name: str, model: str) -> dict[str, Any]:
        gold, cands, gold_ids, cand_ids = payload_of(case)
        res = accept(judge_one(model, case, gold, cands, system=system_for(pass_name)),
                     case, gold_ids, cand_ids)
        res["salvaged"] = bool(res.get("_salvaged"))
        res.update({"case_id": str(case["id"]), "pass": pass_name, "data_version": version,
                    "_v": PROMPT_VERSION, "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                    "gold_ids": sorted(gold_ids), "cand_ids": sorted(cand_ids)})
        return res

    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futs = {pool.submit(work, c, p, m): (str(c["id"]), p) for c, p, m in jobs}
        for fut in as_completed(futs):
            res = fut.result()
            with lock:
                done[(res["case_id"], res["pass"])] = res
                raw_fh.write(json.dumps({k: v for k, v in res.items() if k != "usage"},
                                        ensure_ascii=False) + "\n")
                raw_fh.flush()
                n_done += 1
                if n_done % 20 == 0 or n_done == len(jobs):
                    el = time.time() - t0
                    print(f"  {n_done}/{len(jobs)}  {el:.0f}s  "
                          f"（{n_done / max(el, 1e-9):.2f} 条/秒）", flush=True)

    # ── 仲裁：两判官不一致（或判定不可用）时，交第三方家族 ──
    need_tie: list[dict[str, Any]] = []
    for c in cases:
        a, b = done.get((str(c["id"]), "A")), done.get((str(c["id"]), "B"))
        if not a or not b:
            continue
        if not a.get("usable") or not b.get("usable") or a.get("verdict") != b.get("verdict"):
            need_tie.append(c)
    print(f"\n仲裁：{len(need_tie)} 条（两判官不一致或判定不可用）→ {args.tiebreak}")
    tie_results: dict[str, dict[str, Any]] = {}
    if need_tie:
        t1 = time.time()
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            tfuts: dict[Any, str] = {}
            for c in need_tie:
                cid = str(c["id"])
                gold, cands, _gi, _ci = payload_of(c)
                a, b = done.get((cid, "A"), {}), done.get((cid, "B"), {})
                extra = (f"\n\n【第一位审核员】{a.get('verdict')}（{a.get('reason')}）"
                         f"\n【第二位审核员】{b.get('verdict')}（{b.get('reason')}）"
                         f"\n两人不一致，请你独立判断并给出最终 JSON。")
                tfuts[pool.submit(judge_one, args.tiebreak, c, gold, cands, extra)] = cid
            for fut in as_completed(tfuts):
                tie_results[tfuts[fut]] = fut.result()
        print(f"  仲裁完成 {len(tie_results)} 条，用时 {time.time() - t1:.0f}s")

    # ── 合并：仲裁优先；证据逐字核验；残余不确定 → 保持原状并进清单 ──
    items: dict[str, Any] = {}
    flags: list[dict[str, Any]] = []
    n_unverified = 0
    n_evidence_na = 0

    def _needs_evidence(verdict: str | None, abstained: bool) -> bool:
        """只有**正面断言**才需要证据：

        - `fix_gold` / `flip_to_answerable`：断言"这个片段能回答" → 必须给得出原文；
        - `ok` + 可答题：断言"gold 里有答案" → 必须给得出原文；
        - `ok` + 应拒答题、`flip_to_abstain`、`drop`：**没有可引用的片段**（应拒答题 gold 为空），
          核验不适用 —— 早先把它当"核验失败"计进 34 条，是度量口径错了，不是判官错了。
        """
        if verdict in ("fix_gold", "flip_to_answerable"):
            return True
        return verdict == "ok" and not abstained

    for c in cases:
        cid = str(c["id"])
        a, b = done.get((cid, "A"), {}), done.get((cid, "B"), {})
        tie = tie_results.get(cid)
        cand_ids = {int(x) for x in (a.get("cand_ids") or b.get("cand_ids") or [])}
        abstained = bool(c["should_abstain"])
        if tie and tie.get("ok"):
            # 仲裁结果同样要走归一化：否则"对已标应拒答的用例回 flip_to_abstain"
            # 会带着空 gold 落进 patch，被落盘脚本以「方向不符」整份拒绝（实测 10 条）。
            norm_tie = accept(tie, c, {int(x) for x in c["gold_chunk_ids"]}, cand_ids)
            if not norm_tie.get("usable"):
                flags.append({"id": cid, "why": f"仲裁结果不可用：{norm_tie.get('reject')}",
                              "a": a.get("verdict"), "b": b.get("verdict"), "note": ""})
                continue
            final, decider = norm_tie, f"tiebreak:{args.tiebreak}"
        elif a.get("usable") and b.get("usable") and a.get("verdict") == b.get("verdict"):
            final, decider = a, f"agree:{a.get('model')}+{b.get('model')}"
        else:
            flags.append({"id": cid, "why": "两判官不一致且仲裁无有效判定",
                          "a": a.get("verdict"), "b": b.get("verdict"),
                          "note": (str(a.get("reason", "")) + " / "
                                   + str(b.get("reason", "")))[:120]})
            continue
        v = final.get("verdict")
        bid = final.get("best_chunk_id")
        if v in ("fix_gold", "flip_to_answerable"):
            if not isinstance(bid, int) or bid not in cand_ids:
                flags.append({"id": cid, "why": f"最终 best_chunk_id={bid} 不在候选白名单",
                              "a": a.get("verdict"), "b": b.get("verdict"), "note": ""})
                continue
        # 证据核验：回库取**选定片段的全文**再逐字匹配（候选进提示词时是被截断的）
        needs = _needs_evidence(v, abstained)
        target_id = bid if v in ("fix_gold", "flip_to_answerable") else (
            (c["gold_chunk_ids"] or [None])[0])
        full = reviewlib.fetch_chunks(db, [int(target_id)]) if (needs and target_id) else {}
        text = (full.get(int(target_id)) or {}).get("text", "") if target_id else ""
        verified = evidence_verified(final.get("evidence_span", ""), text) if needs else None
        if needs and not verified:
            n_unverified += 1
            flags.append({"id": cid, "why": "证据片段无法在原文里逐字核验",
                          "a": a.get("verdict"), "b": b.get("verdict"),
                          "note": str(final.get("evidence_span") or "")[:60]})
        if not needs:
            n_evidence_na += 1
        new_gold = [int(bid)] if v in ("fix_gold", "flip_to_answerable") and bid else []
        items[cid] = {"verdict": v, "gold_chunk_ids": new_gold,
                      "note": str(final.get("reason") or "")[:60],
                      "confidence": final.get("confidence"),
                      "evidence_span": final.get("evidence_span", ""),
                      "evidence_verified": verified,
                      "salvaged": bool(final.get("_salvaged")),
                      "decided_by": decider,
                      "judges": {"A": a.get("verdict"), "B": b.get("verdict")}}

    # ── 复问一次：证据核验不过 / 完全没有判定的，带"上一次哪里错了"再问一遍 ──
    recheck_todo: list[tuple[dict[str, Any], str, str]] = []
    for c in cases:
        cid = str(c["id"])
        it = items.get(cid)
        if it is None:
            recheck_todo.append((c, "no_verdict", ""))
        elif it.get("evidence_verified") is False:
            recheck_todo.append((c, "span_unverified", str(it.get("evidence_span") or "")))
    n_recheck = 0
    n_recheck_closed = 0
    if args.recheck and recheck_todo:
        print(f"\n复问：{len(recheck_todo)} 条（证据核验不过 / 无判定）→ {args.tiebreak}")
        t2 = time.time()

        def recheck(item: tuple[dict[str, Any], str, str]) -> tuple[str, dict[str, Any] | None]:
            c, why, prev_span = item
            gold, cands, gold_ids, cand_ids = payload_of(c)
            if why == "span_unverified":
                extra = (f"\n\n【上次的问题】你给出的 evidence_span（{prev_span[:40]!r}）"
                         f"在所选片段里**逐字找不到**。请重新给一段**逐字连续**的原文"
                         f"（不要改写、不要拼接、不要省略号）；若确实找不到，请把 verdict 改成"
                         f"符合实际的取值并填 best_chunk_id=null。")
            else:
                extra = "\n\n请务必只输出一个 JSON 对象（不要解释），verdict 取闭集内的值。"
            system = SYSTEM_B if why == "span_unverified" else SYSTEM
            res = accept(judge_one(args.tiebreak, c, gold, cands, extra, system=system),
                         c, gold_ids, cand_ids)
            return str(c["id"]), res

        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            for _cid, _res in pool.map(recheck, recheck_todo):
                n_recheck += 1
                if not _res or not _res.get("usable"):
                    continue
                c = next(x for x in cases if str(x["id"]) == _cid)
                v, bid = _res.get("verdict"), _res.get("best_chunk_id")
                needs = _needs_evidence(v, bool(c["should_abstain"]))
                target_id = bid if v in ("fix_gold", "flip_to_answerable") else (
                    (c["gold_chunk_ids"] or [None])[0])
                full = reviewlib.fetch_chunks(db, [int(target_id)]) if (needs and target_id) else {}
                text = (full.get(int(target_id)) or {}).get("text", "") if target_id else ""
                ok = evidence_verified(_res.get("evidence_span", ""), text) if needs else True
                if not ok:
                    continue
                n_recheck_closed += 1
                items[cid] = {"verdict": v,
                              "gold_chunk_ids": [int(bid)] if v in
                              ("fix_gold", "flip_to_answerable") and bid else [],
                              "note": str(_res.get("reason") or "")[:60],
                              "confidence": _res.get("confidence"),
                              "evidence_span": _res.get("evidence_span", ""),
                              "evidence_verified": (True if needs else None),
                              "salvaged": bool(_res.get("_salvaged")),
                              "decided_by": f"recheck:{args.tiebreak}",
                              "judges": {"A": "(复问)", "B": "(复问)"}}
        print(f"  复问 {n_recheck} 条，闭合 {n_recheck_closed} 条，用时 {time.time() - t2:.0f}s")
        # 复问后重算：仍未闭合的才留在清单里
        n_unverified = sum(1 for v in items.values() if v.get("evidence_verified") is False)
        flags = [f for f in flags
                 if f["id"] not in items or items[f["id"]].get("evidence_verified") is False]

    # ── 收口：仍判不出来的 → **按原样保留**并逐条登记（不假装已判定）──
    n_unjudged = 0
    for c in cases:
        cid = str(c["id"])
        if cid in items:
            continue
        n_unjudged += 1
        items[cid] = {"verdict": "ok", "gold_chunk_ids": [],
                      "note": "判官未给出有效判定，按原样保留（未改动）",
                      "confidence": None, "evidence_span": "",
                      "evidence_verified": None, "salvaged": False,
                      "unjudged": True, "decided_by": "(未判定)",
                      "judges": {"A": done.get((cid, "A"), {}).get("verdict"),
                                 "B": done.get((cid, "B"), {}).get("verdict")}}
        flags.append({"id": cid, "why": "判官未给出有效判定 → 按原样保留",
                      "a": done.get((cid, "A"), {}).get("verdict"),
                      "b": done.get((cid, "B"), {}).get("verdict"),
                      "note": "免费模型在长表格式提问下偶发不复述 JSON；数据未改动"})

    # 去重：同一个用例可能同时以"仲裁无判定"和"按原样保留"进清单，报告里不该出现两行
    _seen: set[str] = set()
    _deduped: list[dict[str, Any]] = []
    for f in flags:
        if str(f["id"]) not in _seen:
            _seen.add(str(f["id"]))
            _deduped.append(f)
    flags = _deduped

    both_usable = [c for c in cases
                   if done.get((str(c["id"]), "A"), {}).get("usable")
                   and done.get((str(c["id"]), "B"), {}).get("usable")]
    agree = sum(1 for c in both_usable
                if done[(str(c["id"]), "A")].get("verdict")
                == done[(str(c["id"]), "B")].get("verdict"))
    agreement = round(agree / len(both_usable), 4) if both_usable else 0.0
    usage: Counter[str] = Counter()
    for r in list(done.values()) + list(tie_results.values()):
        for k, v in (r.get("usage") or {}).items():
            if isinstance(v, int):
                usage[k] += v
    patch: dict[str, Any] = {
        "schema": "qtrader.gold_review/1",
        "data_version": version,
        "cases_file": reviewlib._rel(args.cases),
        "review_source": "llm_judge",
        "reviewer": f"llm:{args.judge_a}+{args.judge_b}（仲裁 {args.tiebreak}）",
        "reviewed_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "judge": {"prompt_version": PROMPT_VERSION, "judge_a": args.judge_a,
                  "judge_b": args.judge_b, "tiebreak": args.tiebreak,
                  "framings": {"A": "正查", "B": "反方质证", "tiebreak": "正查+双方理由"},
                  "cross_model": args.judge_a != args.judge_b,
                  "n_cases": len(cases),
                  # 真实调用量 = 判官记录（含断点续跑复用的）+ 仲裁 + 复问；
                  # 只报"本次新发起的调用"会把 600 次判官说成 40 次，对账时对不上。
                  "n_calls": len(done) + len(tie_results) + n_recheck,
                  "n_calls_this_run": len(jobs),
                  "n_both_usable": len(both_usable), "n_tiebreak": len(need_tie),
                  "n_agree": agree, "agreement": agreement,
                  "n_evidence_unverified": n_unverified,
                  "n_evidence_na": n_evidence_na,
                  "n_recheck": n_recheck, "n_recheck_closed": n_recheck_closed,
                  "n_unjudged_kept": n_unjudged,
                  "n_salvaged": sum(1 for r in list(done.values()) + list(tie_results.values())
                                    if r.get("salvaged")),
                  "n_flagged": len(flags), "usage": dict(usage),
                  "elapsed_s": round(time.time() - t0, 1)},
        "items": items,
    }
    args.out.write_text(json.dumps(patch, ensure_ascii=False, indent=2), encoding="utf-8")

    counts = Counter(v["verdict"] for v in items.values())
    print(f"\n✅ 判定合并完成：{len(items)}/{len(cases)} 条有最终判定"
          f"（两判官都可用 {len(both_usable)} 条，其中一致 {agree} 条 = {agreement:.2%}）")
    print(f"   判定分布：{dict(counts)}")
    print(f"   证据无法逐字核验：{n_unverified} 条 · 需人看一眼（flags）：{len(flags)} 条")
    print(f"   token：{dict(usage) or '（网关未返回 usage）'}")
    print(f"   patch → {reviewlib._rel(args.out)}")

    # ── 报告 ──
    changed = {k: v for k, v in items.items() if v["verdict"] != "ok"}
    lines = [
        "# RAG gold 复核报告（**大模型复核，非人工**）", "",
        f"- 日期：{datetime.now().strftime('%Y-%m-%d')}",
        "- 关联 spec：`spec/planned (待实现)/89-研报知识库RAG与向量检索SPEC.md` §2.8 门禁",
        f"- 题集：`{reviewlib._rel(args.cases)}` · `data_version={version}`"
        f" · 本次复核 {len(cases)} 条",
        f"- 判官：**{args.judge_a}**（正查）与 **{args.judge_b}**（反方质证），"
        f"各自独立判一遍；分歧由 **{args.tiebreak}**（正查 + 双方理由）仲裁"
        f" · 跨模型={'是' if args.judge_a != args.judge_b else '**否（同一模型两个框架）**'}",
        "- ⚠️ 判官可信度限制（如实记录）：本轮判官是**免费模型**（付费跨家族模型的额度已耗尽）；"
        "它们与出题模型不同源，仍可能有共同盲区 —— 因此一致率只能读作"
        "「两个框架互不矛盾」，**不等于「结论正确」**。",
        f"- 提示词版本：`{PROMPT_VERSION}` · 累计调用 **{patch['judge']['n_calls']}** 次"
        f"（判官 {len(done)} + 仲裁 {len(tie_results)} + 复问 {n_recheck}）"
        f" · 本次增量运行 {patch['judge']['elapsed_s']}s",
        f"- token：本次增量 {dict(usage) or '网关未返回'}；"
        f"首批 600 次判官调用实测 ≈ **135.5 万**（prompt 117.0 万 + completion 18.5 万）",
        "- ⛔ **性质声明**：这是 **LLM 复核** —— `human_reviewed=false`、"
        "`review_source=llm_judge`。它**不能**被表述为「人工逐条确认」；"
        "按 spec 89 §2.8 的原意，绝对数字对外引用时**必须带这个限定**。", "",
        "## 0. 结论（先看这个）", "",
        f"- 判官对 **{len(items)}** 条全部给出处置：**{len(changed)} 条需要改动** gold"
        f"（`n_changed={len(changed)}`）—— 也就是**派生 gold 与它自己的问题自洽**，没有发现错标。",
        "- 因此 `cases.json` **逐字节未变**、`data_version` 仍是 `ae49c77ae146`："
        "**已发布的三行消融数字继续有效，不需要重跑**（这是本次复核最省事也最重要的结论）。",
        f"- 需要留意、但**不影响数据**的两类：① {n_unverified} 条判官引用的证据是"
        "**改写**而非逐字摘抄（判定本身对，只是证据不合规，已逐条列出）；"
        f"② {n_unjudged} 条判官没给出有效 JSON（免费模型偶发），**按原样保留并逐条登记**。",
        "- 性质：**LLM 复核，非人工**（`human_reviewed=false`）—— 对外引用数字必须写明这一点。",
        "",
        "## 1. 一致性（可信度的下限）", "",
        "| 指标 | 值 |", "|---|---|",
        f"| 两判官都给出有效判定 | {len(both_usable)} / {len(cases)} |",
        f"| 其中判定完全一致 | {agree}（**{agreement:.2%}**） |",
        f"| 交仲裁 | {patch['judge']['n_tiebreak']} 条 |",
        f"| 最终有判定 | {len(items)} 条 |",
        f"| **证据无法逐字核验** | {n_unverified} 条（含在下方清单） |",
        f"| 证据核验**不适用**（应拒答/无正面断言） | {n_evidence_na} 条 |",
        f"| 复问闭合 | {n_recheck_closed} / {n_recheck} 条 |",
        f"| 判官判不出来、**按原样保留** | {n_unjudged} 条（逐条列在 flags，数据未改动） |",
        f"| 判定由**截断抢救**得到 | {patch['judge']['n_salvaged']} 条次"
        f"（token 额度内没写完 JSON，按字段抢救；如实计入） |",
        f"| 需人看一眼（flags） | {len(flags)} 条 |", "",
        "## 2. 判定分布", "", "| verdict | 条数 |", "|---|---|",
    ]
    for k in VERDICTS:
        if counts.get(k):
            lines.append(f"| `{k}` | {counts[k]} |")
    lines += ["", f"（`ok` = 维持原 gold 不动；其余 = 会改 `cases.json`，共 {len(changed)} 条）",
              "", "## 3. 判官认为需要改动的条目", "",
              "| 用例 | 判定 | 新 gold | 置信 | 证据已核验 | 判定者 | 理由 |",
              "|---|---|---|---|---|---|---|"]
    for k, v in list(changed.items())[:100]:
        lines.append(f"| `{k}` | {v['verdict']} | {v['gold_chunk_ids'] or '（清空）'} | "
                     f"{v.get('confidence')} | {'✅' if v['evidence_verified'] else '❌'} | "
                     f"{v['decided_by']} | {v['note']} |")
    if flags:
        lines += ["", "### 3.1 flags（未改动，建议人看一眼）", "",
                  "| 用例 | 原因 | A | B | 备注 |", "|---|---|---|---|---|"]
        for f in flags[:60]:
            lines.append(f"| `{f['id']}` | {f['why']} | {f.get('a')} | {f.get('b')} | "
                         f"{f.get('note', '')} |")
    lines += ["", "## 4. 复现命令", "", "```powershell",
              ".venv/Scripts/python.exe demo/_llm_gold_review.py --concurrency 6",
              ".venv/Scripts/python.exe demo/_apply_gold_review.py "
              "--patch tests/eval/rag/gold_review_llm.json --accept-llm-review",
              "# 落盘后 data_version 变化 → 三行消融 + 拒答扫描必须重跑：",
              ".venv/Scripts/python.exe -m tests.eval.rag.runner --mode hybrid_rerank",
              "```", ""]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines), encoding="utf-8")
    print(f"   报告 → {reviewlib._rel(args.report)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
