"""RAG 检索消融 Runner（spec 89 §2.8）

三组对比，**同一份 cases.json、同一份语料、同一套指标**：

    .venv/Scripts/python -m tests.eval.rag.runner --mode bm25
    .venv/Scripts/python -m tests.eval.rag.runner --mode vector
    .venv/Scripts/python -m tests.eval.rag.runner --mode hybrid_rerank

指标：`Recall@5`（主）、`Recall@1`、`MRR@10`、`拒答准确率`、`误拒率`。
输出：`tests/eval/reports/rag_<mode>_<timestamp>.json` + 一行 Markdown。

**三条口径纪律**（都写进报告，避免数字被误用）：
1. 报告头部必须写 `provider=<name>` 与 `data_version`；
2. `FakeEmbedding` **只能验通路、不能出数** —— `vector` / `hybrid_rerank` 出数必须用真实
   provider（本 runner 会拒绝 `fake`，除非显式 `--allow-fake`，且此时输出标 `HARNESS_ONLY`）；
3. 检索**不加 `stock_code` 过滤**（全库检索，比加过滤更难也更真实）。

**检索深度统一 top-10**：`Recall@5` 取前 5，`MRR@10` 取前 10。
`hybrid_rerank` 走服务层完整链路（BM25+向量+RRF+重排），因此它本身就是端到端口径。

**spec 90 起有两个 Recall 口径**（写清楚，别混用）：

| 口径 | 含义 | 用途 |
|---|---|---|
| `recall@5` | 拒答**之前**的原始排名 | 三行消融的对比基线（与历史数字可比） |
| `recall@5_end2end` | `abstention.decide` 之后的 `items` | **用户实际拿到的**（拒答即 0 召回）|

拒答指标（`abstain_accuracy` / `false_reject_rate`）自 spec 90 起由 `abstention.decide`
真实产出（此前是"召回为空"的占位口径）；`bm25` / `vector` 两轴不接入拒答模块，
以免把"拒答率"混进检索能力对比。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from client.services.rag import abstention  # noqa: E402  （模块级：run_mode 也要用）

EVAL_DIR = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "tests" / "eval" / "reports"
MODES = ("bm25", "vector", "hybrid_rerank")
TOP_K = 10


# ══ 评测集读取 ═══════════════════════════════════════════════════════

def load_cases(limit: int | None = None) -> list[dict]:
    path = EVAL_DIR / "cases.json"
    if not path.exists():
        raise SystemExit(f"缺少评测集 {path}；先跑 demo/_build_rag_cases.py 生成")
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"{path} 不是非空数组")
    for c in cases:
        for key in ("id", "question", "gold_chunk_ids", "should_abstain"):
            if key not in c:
                raise SystemExit(f"case {c.get('id')} 缺字段 {key}")
    return cases[:limit] if limit else cases


def data_version() -> str:
    """`sha256(cases.json 字节)` 的前 12 位十六进制"""
    path = EVAL_DIR / "cases.json"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


# ══ 三路检索 ═════════════════════════════════════════════════════════

def retrieve(mode: str, question: str, ctx: dict) -> tuple[list[int], list[float], dict | None]:
    """返回 `(按相关性降序的 chunk_id, 同序的分数, 证据 dict|None)`

    **分数的量纲**：`hybrid_rerank` 用 `rerank_score`（spec 90 的阈值就定义在它上面，
    且要求归一化到 `[0,1]`）；`bm25` / `vector` 没有重排，用各自的 `score`。
    拒答阈值扫描只对 `hybrid_rerank` 有意义 —— 它是生产链路（`search_research_kb`）的形态。

    **为什么 hybrid 要显式关掉拒答**（spec 90 §2.7-2 的"单一真源"）：
    消融要测的是**检索能力**，而拒答会把低分片段清成 `items=[]` —— 那会让 `Recall@5`
    混进"拒答率"这一无关变量。所以这里用 `AbstentionConfig(enabled=False)` 取**原始排名**，
    再由 `run_mode` 单独调 `abstention.decide` 得出生产口径（含端到端 Recall 与拒答指标）。
    历史基线（t_low=0 的最小版本）与"关掉拒答"逐字节等价，故三行消融数字仍可比。

    `ctx["force_noop_reranker"]` 为真时强制 `NoOpReranker`，用于把「RRF 融合」与
    「Rerank」的贡献**干净分离**（否则重排额度耗尽会让这一轴悄悄退化成同一件事，
    2026-10-17 就发生过：`AllocationQuota.FreeTierOnly` → 静默 noop）。
    """
    if mode == "bm25":
        hits, _ = ctx["bm25_search"](ctx["db"], question, TOP_K, None)
        return ([int(h.chunk_id) for h in hits],
                [float(getattr(h, "score", 0.0) or 0.0) for h in hits], None)
    if mode == "vector":
        vec = ctx["provider"].embed([question])[0]
        hits = ctx["store"].search(vec, top_k=TOP_K, filters=None)
        return ([int(h.chunk_id) for h in hits],
                [float(getattr(h, "score", 0.0) or 0.0) for h in hits], None)
    if mode == "hybrid_rerank":
        extra = {}
        if ctx.get("force_noop_reranker"):
            from client.services.rag.reranker import NoOpReranker
            extra["reranker"] = NoOpReranker()
        res = ctx["search"](question, top_k=TOP_K, cfg=ctx["raw_cfg"], **extra)
        items = res.get("items") or []
        return ([int(it["chunk_id"]) for it in items],
                [float(it.get("rerank_score") or 0.0) for it in items], res)
    raise ValueError(f"未知 mode: {mode}")


# ══ 指标 ═════════════════════════════════════════════════════════════

def case_metrics(gold: set[int], ranked: list[int]) -> dict:
    top1, top5, top10 = ranked[:1], ranked[:5], ranked[:TOP_K]
    hit1 = len(gold & set(top1))
    hit5 = len(gold & set(top5))
    mrr = 0.0
    for i, cid in enumerate(top10, start=1):
        if cid in gold:
            mrr = 1.0 / i
            break
    return {
        "recall@1": hit1 / len(gold) if gold else 0.0,
        "recall@5": hit5 / len(gold) if gold else 0.0,
        "mrr@10": mrr,
        "returned": len(ranked),
    }


def run_mode(mode: str, cases: list[dict], ctx: dict, *, delay: float = 0.0) -> dict:
    per_case: list[dict] = []
    t0 = time.time()
    ab_cfg = ctx.get("abstention_cfg")
    n_degraded = 0
    for i, case in enumerate(cases, 1):
        if i > 1 and delay > 0:
            # 限速：上游免费额度有 **TPM（每分钟 token）** 上限，跑满即 429；而重排失败是
            # **静默降级**（回退 noop），症状只是"分数整体变低"，不看着跑就会把融合分
            # 当成重排分去定阈值。注意 `decide` 的放宽重检会让部分用例**再跑一次**
            # 完整检索 + 重排，实际 TPM 消耗高于"条数 × 单次"。
            time.sleep(delay)
        ranked, scores, evidence = retrieve(mode, case["question"], ctx)
        # ★ 降级检测（2026-10-17 与 2026-10-18 各踩过一次）：重排失败会静默回退 noop，
        # 此时 `rerank_score` 是 RRF 融合分（~0.016）而非 [0,1] 重排分，两把尺子。
        # 只在**非故意**强制 noop 时计数（`--reranker noop` 是对照轴，不算降级）。
        if mode == "hybrid_rerank" and not ctx.get("force_noop_reranker"):
            if ((evidence or {}).get("trace") or {}).get("reranker") == "noop":
                n_degraded += 1
        abstain_expected = bool(case["should_abstain"])
        dec: dict | None = None
        if evidence is not None and ab_cfg is not None:
            # 生产口径：**单一真源** —— 复用 `abstention.decide`，不在 runner 里另写阈值判断；
            # 放宽重检通过注入的 retry 真跑（这样端到端指标与实现完全一致）。
            def _retry(attempt: dict) -> dict:
                res2 = ctx["search"](attempt.get("query") or case["question"], top_k=TOP_K,
                                     date_from=attempt.get("date_from") or "",
                                     cfg=ctx["raw_cfg"], **dict(ctx.get("rerank_extra") or {}))
                floor = float(attempt.get("min_score") or 0.0)
                keep = [it for it in (res2.get("items") or [])
                        if float(it.get("rerank_score") or 0.0) >= floor]
                return {**res2, "items": keep}

            dec = abstention.decide(evidence, ab_cfg, query=case["question"], retry=_retry)
        verdict = (dec or {}).get("verdict")
        if verdict is not None:
            abstained = verdict == "abstain"
            e2e = [int(it["chunk_id"]) for it in ((dec or {}).get("items") or [])]
        else:                                  # bm25 / vector：无拒答模块
            abstained = len(ranked) == 0
            e2e = ranked
        best = max(scores) if scores else 0.0
        if abstain_expected:
            m = {"abstain_correct": abstained}
        else:
            m = case_metrics(set(int(x) for x in case["gold_chunk_ids"]), ranked)
            m["false_reject"] = abstained
            m["recall@5_e2e"] = case_metrics(
                set(int(x) for x in case["gold_chunk_ids"]), e2e)["recall@5"]
        m.update({"id": case["id"], "question": case["question"],
                  "gold_n": len(case["gold_chunk_ids"]), "top": ranked[:5],
                  # ↓ 供 spec 90 的拒答阈值扫描使用（单一真源：分数来自同一次检索）
                  "best_score": round(best, 6),
                  "top_scores": [round(s, 6) for s in scores[:5]],
                  "should_abstain": abstain_expected,
                  "verdict": verdict or ("abstain" if abstained else "answer"),
                  "note": (dec or {}).get("note", ""),
                  "reason": (dec or {}).get("reason", ""),
                  "relaxed": bool((dec or {}).get("relaxed"))})
        per_case.append(m)
        if i % 20 == 0 or i == len(cases):
            print(f"  [{mode}] {i}/{len(cases)} …", flush=True)

    ans = [c for c in per_case if not c["should_abstain"]]
    absn = [c for c in per_case if c["should_abstain"]]

    def _mean(key: str, rows: list[dict]) -> float:
        vals = [float(r[key]) for r in rows if key in r]
        return statistics.fmean(vals) if vals else 0.0

    return {
        "mode": mode,
        "n_cases": len(per_case),
        "n_answerable": len(ans),
        "n_abstain": len(absn),
        "recall@5": round(_mean("recall@5", ans), 4),
        "recall@1": round(_mean("recall@1", ans), 4),
        "mrr@10": round(_mean("mrr@10", ans), 4),
        # 端到端口径（拒答后 items 才算数）：拒答会把低分片段清空，故 ≤ 上面的原始 Recall
        "recall@5_end2end": round(_mean("recall@5_e2e", ans), 4),
        "abstain_accuracy": round(_mean("abstain_correct", absn), 4),
        "false_reject_rate": round(_mean("false_reject", ans), 4),
        "elapsed_s": round(time.time() - t0, 1),
        # >0 表示有若干条的重排静默降级成了 noop —— 这批数据**不能**用于定阈值
        "n_reranker_degraded": n_degraded,
        "per_case": per_case,
    }


# ══ 主入口 ═══════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="RAG 检索消融 runner（spec 89 §2.8）")
    ap.add_argument("--mode", required=True, choices=MODES)
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 条（冒烟用）")
    ap.add_argument("--allow-fake", action="store_true",
                    help="允许 FakeEmbedding（只验通路，输出会标 HARNESS_ONLY）")
    ap.add_argument("--reranker", choices=("default", "noop"), default="default",
                    help="强制 NoOpReranker（把 RRF 融合与 Rerank 的贡献干净分离）")
    ap.add_argument("--delay", type=float, default=0.0,
                    help="每条之间的间隔秒数。上游有 TPM 限流，跑满会 429 并让重排"
                         "**静默降级**成 noop（那样的数据不能用于定阈值）")
    args = ap.parse_args()

    from client.services.local_db import get_db
    from client.services.rag.embedding import embedding_config, get_embedding_provider
    from client.services.rag.retriever import bm25_search, retrieval_config, search_research_kb
    from client.services.rag.vector_store import get_vector_store

    cfg = embedding_config()
    provider = get_embedding_provider()
    is_fake = getattr(provider, "name", "") == "fake"
    if is_fake and not args.allow_fake:
        raise SystemExit(
            "❌ FakeEmbedding 只能验通路、不能出数（spec 89 §2.8）。\n"
            "   请配置真实 provider（`rag.embedding` 的 provider / base_url / api_key / model，\n"
            "   其中 api_key 走 `${ENV_VAR}` 占位符、需在环境变量里真有值），\n"
            "   或加 --allow-fake 只做通路验证（输出会标 HARNESS_ONLY，不得回填报告正文/简历）。")
    if args.mode in ("vector", "hybrid_rerank") and is_fake and not args.allow_fake:
        raise SystemExit("❌ vector/hybrid_rerank 出数必须用真实 embedding provider")

    cases = load_cases(args.limit)
    dv = data_version()
    print(f"=== RAG 消融: mode={args.mode} ===")
    print(f"  cases={len(cases)}  data_version={dv}")
    print(f"  embedding provider={getattr(provider, 'name', '?')} "
          f"model={cfg.get('model')} dim={cfg.get('dim')}")
    if is_fake:
        print("  ⚠️ HARNESS_ONLY：FakeEmbedding 下的数字只证明通路，不得当作评测结论")

    # 原始链路配置（**拒答关闭**）：消融只看检索能力；拒答由 decide 单独施加
    raw_cfg = dict(retrieval_config())
    raw_cfg["abstention"] = abstention.AbstentionConfig(enabled=False)
    ab_cfg = abstention.load_abstention_config()
    rerank_extra: dict = {}
    if args.reranker == "noop":
        from client.services.rag.reranker import NoOpReranker

        rerank_extra["reranker"] = NoOpReranker()
    ctx = {"db": get_db("live"), "provider": provider, "store": get_vector_store(),
           "bm25_search": bm25_search, "search": search_research_kb,
           "raw_cfg": raw_cfg, "abstention_cfg": ab_cfg,
           "rerank_extra": rerank_extra,
           "force_noop_reranker": args.reranker == "noop"}
    print(f"  拒答: enabled={ab_cfg.enabled} t_low={ab_cfg.t_low} t_floor={ab_cfg.t_floor} "
          f"relax_rounds={ab_cfg.relax_rounds}（只作用于 hybrid_rerank 口径）")
    if args.reranker == "noop" and args.mode != "hybrid_rerank":
        print("  （--reranker 只影响 hybrid_rerank，其它模式本就不重排）")
    result = run_mode(args.mode, cases, ctx, delay=args.delay)

    n_deg = int(result.get("n_reranker_degraded") or 0)
    if n_deg:
        # 宁可白跑一轮，也不把「融合分冒充重排分」的数据写进 reports/ ——
        # 那份文件会被阈值扫描按「最新 hybrid 报告」取走（见写文件处的 tag 注释）。
        print(f"\n❌ 重排降级：{n_deg}/{result['n_cases']} 条回退到了 noop。\n"
              f"   降级时 `rerank_score` 是 RRF 融合分（量级 ~0.016），与真实重排分的\n"
              f"   [0,1] **不是一把尺子** —— 这批数据不能用于定拒答阈值，故不写报告。\n"
              f"   多半是上游 TPM 限流；用 `--delay 4`（或更大）降速后重跑。", flush=True)
        return 2

    out = {
        "mode": result["mode"],
        "reranker_forced": args.reranker,
        "provider": getattr(provider, "name", ""),
        "provider_model": cfg.get("model", ""),
        "provider_dim": cfg.get("dim"),
        "data_version": dv,
        "cases_file": "tests/eval/rag/cases.json",
        "top_k": TOP_K,
        "stock_code_filter": None,
        "harness_only": is_fake,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "command": f"python -m tests.eval.rag.runner --mode {args.mode}"
                   + (f" --limit {args.limit}" if args.limit else "")
                   + (" --allow-fake" if args.allow_fake else "")
                   + (f" --reranker {args.reranker}" if args.reranker != "default" else "")
                   + (f" --delay {args.delay}" if args.delay else ""),
        "metrics": {k: v for k, v in result.items() if k != "per_case"},
        "per_case": result["per_case"],
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    # 强制 noop 的运行必须能从文件名一眼区分 —— 否则拒答阈值扫描（它按文件名取最新
    # hybrid 报告）会误取到「量纲是融合分」的那一份，从而扫出错误阈值。
    tag = "_nooprerank" if args.reranker == "noop" else ""
    path = REPORT_DIR / f"rag_{args.mode}{tag}_{stamp}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 结果 ===")
    for k in ("n_cases", "n_answerable", "n_abstain", "recall@5", "recall@5_end2end",
              "recall@1", "mrr@10", "abstain_accuracy", "false_reject_rate", "elapsed_s"):
        print(f"  {k:<20} {result[k]}")
    print(f"\n  已写 {path.relative_to(ROOT)}")
    print(f"\n| `{args.mode}` | {result['recall@5']} | {result['recall@1']} | "
          f"{result['mrr@10']} | provider={out['provider']} | "
          f"data_version={dv} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
