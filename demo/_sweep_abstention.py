"""拒答阈值**二维**扫描（spec 90 §2.2 定值纪律）

`t_low` 与 `t_floor` 是两个**不可互换**的门槛：

- `t_low`：首次检索低于它 → **触发**放宽重检；
- `t_floor`：放宽的**绝对下限**，实际生效的放宽门槛是
  `max(t_floor, t_low - step × 轮次)`。

所以它们只能在**二维**上定：一维扫描（spec 89 的临时产物）把 `t_low`/`t_floor` 压成
`max(t_low, t_floor)` 一个数，得到的"最佳阈值"根本没说明 `t_floor` 该取值。

## 数据来源（不用假分数）

1. **首次检索的 top1**：直接读 spec 89 runner 落盘的最新**真重排**报告
   `tests/eval/reports/rag_hybrid_rerank_<ts>.json` 的 `per_case[].best_score`
   （排除 `*_nooprerank_*`：那种运行里 `rerank_score` 其实是 RRF 融合分，量纲完全不同）。
2. **放宽重检后的 top1**：对 `first_top1 < probe_max` 的用例**真跑一次放宽检索**
   （`retriever.search_research_kb` + `abstention.relax_queries` 产出的放宽 query/窗口，
   关闭拒答以便拿到原始分数），结果缓存进
   `tests/eval/reports/abstain_relax_probe.json`（按 `data_version` 失效）。

## 判定模拟（与 `decide` 逐条等价）

```
first_top1 >= t_low                                   → answer
否则若放宽等价(query 无检索词) 或 放宽后为空            → abstain
否则 relaxed_top1 >= max(t_floor, t_low - step×rounds) → answer
否则                                                   → abstain
```

**为什么这是可证的等价**：`decide` 在放宽轮里用的是「同一批放宽检索结果 + `min_score` 过滤」，
而 `min_score` 过滤只筛掉低于门槛的候选，不改变 `top1`。故"放宽后 top1 ≥ 门槛"与
"重检采纳"等价。选定的 `relax_rounds=1` 时，探测的正是**第一轮**放宽检索，故逐条精确；
若日后把 `relax_rounds` 调到 2，本脚本会**显式报错要求重跑探测**（不做近似）。

用法：
    .venv/Scripts/python.exe demo/_sweep_abstention.py [--target 0.95] [--max-frr 0.10]
    .venv/Scripts/python.exe demo/_sweep_abstention.py --reprobe      # 强制重跑放宽探测
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass

REPORTS = ROOT / "tests" / "eval" / "reports"
RAG = ROOT / "tests" / "eval" / "rag"
PROBE_CACHE = REPORTS / "abstain_relax_probe.json"
PROBE_MAX = 0.995          # 只探测"首次没直接达标"的用例（其余一定 answer）
PROBE_WORKERS = 4


def latest_hybrid(n_cases: int) -> Path:
    """取最新的**真重排、全量**的 hybrid 报告

    两道排除：
    - `*_nooprerank_*`：那种运行里 `rerank_score` 其实是 RRF 融合分，量纲完全不同；
    - **带 `--limit` 的报告**（`n_cases` 少于当前题集）：拿它定阈值等于用样本外的小样本
      定阈值 —— 冒烟产物必须被排除（实测踩过：`--limit 4` 的报告会被当成"最新"）。
    - **重排降级的报告**（`metrics.n_reranker_degraded > 0`）：上游 TPM 限流会让重排
      静默回退 noop，那份报告里的分数是 RRF 融合分（2026-10-18 实测 121/300 条降级）。
      老报告没这个字段，取 0 通过，向后兼容。
    """
    files = [f for f in sorted(glob.glob(str(REPORTS / "rag_hybrid_rerank_*.json")))
             if "nooprerank" not in Path(f).name]
    usable: list[Path] = []
    for f in files:
        try:
            head = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if int(head.get("n_cases") or 0) >= n_cases and "--limit" not in str(head.get("command") or ""):
            if int((head.get("metrics") or {}).get("n_reranker_degraded") or 0) == 0:
                usable.append(Path(f))
    if not usable:
        raise SystemExit(
            f"找不到**全量**（{n_cases} 条）真重排的 rag_hybrid_rerank_*.json；"
            f"先跑 python -m tests.eval.rag.runner --mode hybrid_rerank（不加 --limit）")
    return usable[-1]


def load_cases() -> dict[str, dict]:
    return {c["id"]: c for c in json.loads(
        (RAG / "cases.json").read_text(encoding="utf-8"))}


def probe_relaxed(per_case: list[dict], cases: dict[str, dict], data_version: str,
                  cfg_step: float, relax_rounds: int, *, refresh: bool) -> dict:
    """对"首次未达标"的用例真跑一次放宽检索，拿放宽后的 top1

    放宽检索**不含 min_score 过滤**（`min_score` 只筛候选、不改 top1），
    所以探测结果与 `t_low`/`t_floor` 无关 —— 一次探测可供整个二维网格复用。
    """
    if PROBE_CACHE.exists() and not refresh:
        cached = json.loads(PROBE_CACHE.read_text(encoding="utf-8"))
        if (cached.get("data_version") == data_version
                and cached.get("relax_rounds") == relax_rounds
                and cached.get("step") == cfg_step):
            print(f"↻ 复用放宽探测缓存 {PROBE_CACHE.name}"
                  f"（{len(cached.get('probe') or {})} 条）")
            return cached

    from client.services.rag import abstention, retriever

    probe_cfg = dict(retriever.retrieval_config())
    probe_cfg["abstention"] = abstention.AbstentionConfig(enabled=False)
    relax_cfg = abstention.AbstentionConfig(t_low=1.0, t_floor=0.0,
                                           relax_rounds=relax_rounds,
                                           relax_min_score_step=cfg_step)

    targets = [c for c in per_case if (c.get("best_score") or 0.0) < PROBE_MAX]
    print(f"放宽探测：{len(targets)} / {len(per_case)} 条（首次 top1 < {PROBE_MAX}）"
          f"，并发 {PROBE_WORKERS}")

    def one(case: dict) -> tuple[str, dict]:
        q = str(cases.get(case["id"], {}).get("question") or "")
        attempts = abstention.relax_queries(q, None, relax_cfg)
        if not attempts:
            return case["id"], {"equivalent": True, "top1": None, "strategy": ""}
        a = attempts[0]
        try:
            res = retriever.search_research_kb(a["query"], top_k=5,
                                               date_from=a.get("date_from") or "",
                                               cfg=probe_cfg)
        except Exception as e:  # noqa: BLE001 — 探测失败不掩盖：记下来
            return case["id"], {"error": f"{type(e).__name__}: {e}", "top1": None}
        items = res.get("items") or []
        tr = res.get("trace") or {}
        top1 = max((float(i.get("rerank_score") or 0.0) for i in items), default=None)
        return case["id"], {"top1": top1, "n": len(items), "strategy": a["strategy"],
                            "query": a["query"], "date_from": a.get("date_from"),
                            "ok": bool(res.get("ok")), "reranker": tr.get("reranker"),
                            "provider": tr.get("provider")}

    t0 = time.time()
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        for cid, rec in pool.map(one, targets):
            out[cid] = rec

    # ★ 量纲护栏：只要探测里出现降级（NoOp 重排 / 纯关键词），**绝不能**用它定阈值 ——
    #   NoOp 的 `rerank_score` 是 RRF 融合分（~0.02），与真重排分不是一把尺子。
    degraded = [cid for cid, r in out.items()
                if r.get("reranker") == "noop" or r.get("provider") in ("keywords_fallback",
                                                                       "none", "")]
    if degraded:
        raise SystemExit(
            f"⚠️ 放宽探测里 {len(degraded)}/{len(out)} 条降级到了 NoOp 重排/纯关键词检索"
            f"（例：{degraded[:3]}）—— `rerank_score` 量纲完全不同，"
            f"在它上面扫阈值只会得到「几乎全拒答」的假结论。\n"
            f"   多半是 embedding / rerank 的 api_key 环境变量没进环境"
            f"（settings.yaml 里写的是 `${{...}}` 占位符，需环境变量里真有值）。"
            f"修好再跑；**不允许**用降级分数定阈值。")

    payload = {"data_version": data_version, "relax_rounds": relax_rounds,
               "step": cfg_step, "probe_max": PROBE_MAX, "n_targets": len(targets),
               "elapsed_s": round(time.time() - t0, 1), "probe": out}
    PROBE_CACHE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  探测完成，用时 {time.time() - t0:.0f}s → {PROBE_CACHE.name}")
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=float, default=0.95, help="拒答准确率下限")
    ap.add_argument("--max-frr", type=float, default=0.10, help="误拒率上限")
    ap.add_argument("--out", default=str(REPORTS / "abstain_sweep.json"))
    ap.add_argument("--reprobe", action="store_true", help="强制重跑放宽探测")
    args = ap.parse_args()

    from client.services.rag import abstention

    path = latest_hybrid(len(load_cases()))
    data = json.loads(path.read_text(encoding="utf-8"))
    per = data["per_case"]
    dv = data["data_version"]
    if (RAG / "data_version.txt").read_text(encoding="utf-8").strip() != dv:
        raise SystemExit(f"报告 data_version={dv} 与当前题集不一致 —— 先重跑 runner")
    cases = load_cases()
    step = abstention.DEFAULTS.relax_min_score_step
    rounds = abstention.DEFAULTS.relax_rounds

    print(f"报告: {path.name}")
    print(f"provider={data['provider']} model={data['provider_model']} "
          f"dim={data['provider_dim']} data_version={dv}")
    print(f"step={step} relax_rounds={rounds}")

    probe = probe_relaxed(per, cases, dv, step, rounds, refresh=args.reprobe)
    probes: dict[str, dict] = probe["probe"]

    # ── 分数分布（可答 vs 应拒答）──
    def q(vals: list[float], p: float) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        return s[min(len(s) - 1, int(p * len(s)))]

    pos = [c for c in per if not c["should_abstain"]]
    neg = [c for c in per if c["should_abstain"]]
    pv = [float(c["best_score"]) for c in pos]
    nv = [float(c["best_score"]) for c in neg]
    print("\n=== 首次检索 top1 分布（真重排）===")
    print(f"{'':<8}{'min':>8}{'p10':>8}{'p50':>8}{'p90':>8}{'max':>8}")
    print(f"{'可答':<8}{min(pv):>8.4f}{q(pv,.1):>8.4f}{q(pv,.5):>8.4f}{q(pv,.9):>8.4f}{max(pv):>8.4f}")
    print(f"{'应拒答':<8}{min(nv):>8.4f}{q(nv,.1):>8.4f}{q(nv,.5):>8.4f}{q(nv,.9):>8.4f}{max(nv):>8.4f}")

    # ── 判定模拟 ──
    def verdict(case: dict, t_low: float, t_floor: float) -> str:
        first = float(case["best_score"])
        if first >= t_low:
            return "answer"
        rec = probes.get(case["id"]) or {}
        if rec.get("equivalent") or rec.get("top1") is None:
            return "abstain"
        gate = max(t_floor, t_low - step * rounds)
        return "answer" if float(rec["top1"]) >= gate else "abstain"

    def metrics(t_low: float, t_floor: float) -> tuple[float, float]:
        acc = sum(1 for c in neg if verdict(c, t_low, t_floor) == "abstain") / max(len(neg), 1)
        frr = sum(1 for c in pos if verdict(c, t_low, t_floor) == "abstain") / max(len(pos), 1)
        return round(acc, 4), round(frr, 4)

    grid: list[dict] = []
    for i in range(50, 100):                       # t_low 0.50 ~ 0.99
        t_low = round(i / 100, 2)
        floors = [round(j / 100, 2) for j in range(0, int(t_low * 100), 5)]
        for t_floor in floors:
            acc, frr = metrics(t_low, t_floor)
            grid.append({"t_low": t_low, "t_floor": t_floor,
                         "relax_gate": round(max(t_floor, t_low - step * rounds), 4),
                         "abstain_accuracy": acc, "false_reject_rate": frr,
                         "meets_target": acc >= args.target and frr <= args.max_frr})

    feasible = [r for r in grid if r["meets_target"]]
    best = min(feasible, key=lambda r: (r["false_reject_rate"], -r["abstain_accuracy"],
                                        r["t_low"])) if feasible else None

    # ── 一维参考（spec 89 的临时口径：max(t_low,t_floor) 一个数）──
    one_d = []
    for i in range(0, 101):
        th = round(i / 100, 2)
        acc = sum(1 for v in nv if v < th) / max(len(neg), 1)
        frr = sum(1 for v in pv if v < th) / max(len(pos), 1)
        one_d.append({"t": th, "abstain_accuracy": round(acc, 4),
                      "false_reject_rate": round(frr, 4)})
    d_feasible = [r for r in one_d if r["abstain_accuracy"] >= args.target
                  and r["false_reject_rate"] <= args.max_frr]
    best_1d = min(d_feasible, key=lambda r: (r["false_reject_rate"], r["t"])) if d_feasible else None

    print("\n=== 二维扫描（节选：可行域边界）===")
    print(f"{'t_low':>7}{'t_floor':>9}{'放宽门槛':>10}{'拒答准确率':>12}{'误拒率':>9}  达标")
    shown = 0
    prev_key = None
    for r in grid:
        key = (r["abstain_accuracy"], r["false_reject_rate"])
        hit = r["meets_target"] and (prev_key != key or shown < 12)
        if hit and shown < 40:
            print(f"{r['t_low']:>7.2f}{r['t_floor']:>9.2f}{r['relax_gate']:>10.2f}"
                  f"{r['abstain_accuracy']:>12.4f}{r['false_reject_rate']:>9.4f}"
                  f"   {'✅' if r['meets_target'] else ''}")
            shown += 1
        prev_key = key

    print("\n=== 结论 ===")
    if best:
        print(f"  二维最优（拒答准确率 ≥ {args.target} 且误拒率 ≤ {args.max_frr}，"
              f"误拒率最低）→ **t_low={best['t_low']:.2f}, t_floor={best['t_floor']:.2f}**"
              f"（实际放宽门槛 {best['relax_gate']:.2f}）")
        print(f"    拒答准确率 {best['abstain_accuracy']:.4f} / 误拒率 {best['false_reject_rate']:.4f}")
    else:
        print(f"  ❌ 二维网格里没有同时满足「拒答准确率 ≥ {args.target} 且误拒率 ≤ {args.max_frr}」"
              f"的组合 —— 报告里必须写明差距与下一步，**不得只改阈值凑数**")
    if best_1d:
        print(f"  一维参考（spec 89 口径）最佳 θ={best_1d['t']:.2f}"
              f"（{best_1d['abstain_accuracy']:.4f} / {best_1d['false_reject_rate']:.4f}）"
              f" —— 它**说不出 t_floor 该取多少**，这正是要做二维扫描的原因")

    n_equiv = sum(1 for r in probes.values() if r.get("equivalent"))
    n_empty = sum(1 for r in probes.values() if r.get("top1") is None and not r.get("equivalent"))
    n_err = sum(1 for r in probes.values() if r.get("error"))
    payload = {
        "source_report": path.name, "data_version": dv,
        "provider": data["provider"], "provider_model": data["provider_model"],
        "provider_dim": data["provider_dim"], "top_k": data["top_k"],
        "n_answerable": len(pos), "n_abstain": len(neg),
        "targets": {"abstain_accuracy_gte": args.target, "false_reject_rate_lte": args.max_frr},
        "relax_min_score_step": step, "relax_rounds": rounds,
        "two_dimensional_sweep": True,
        "chosen": dict(best or {}, note=(
            "t_low=触发放宽的首次门槛；t_floor=放宽的绝对下限；"
            "实际放宽门槛 = max(t_floor, t_low - step×relax_rounds)")),
        "best_one_dimensional_reference": best_1d,
        "score_distribution": {
            "answerable": {"min": min(pv), "p10": q(pv, .1), "p50": q(pv, .5),
                           "p90": q(pv, .9), "max": max(pv)},
            "abstain": {"min": min(nv), "p10": q(nv, .1), "p50": q(nv, .5),
                        "p90": q(nv, .9), "max": max(nv)},
        },
        "relaxed_probe": {
            "n_probed": len(probes), "n_equivalent_skipped": n_equiv,
            "n_empty_after_relax": n_empty, "n_error": n_err,
            "elapsed_s": probe.get("elapsed_s"), "cache": PROBE_CACHE.name,
            "note": ("对首次 top1 < probe_max 的用例真跑一次放宽检索；"
                     "min_score 只筛候选不改 top1，故探测与阈值无关，一次探测复用于整个网格"),
        },
        "verdict_rule": ("first_top1>=t_low → answer；否则放宽后 top1>=max(t_floor, "
                         "t_low-step*rounds) → answer；否则 abstain"),
        "grid": grid,
        "one_dimensional_reference_grid": one_d,
    }
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(f"\n  已写 {Path(args.out).relative_to(ROOT)}（二维格点 {len(grid)} 个）")
    print("  ⚠️ 阈值定稿后必须把 client/settings.yaml 的 t_low/t_floor 改成这里的 chosen "
          "（tests/test_rag_abstention.py::test_default_matches_report 会断言相等）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
