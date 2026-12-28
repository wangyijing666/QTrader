"""指标看板端到端冒烟（spec 92 Phase 2 验证用，一次性）

在**进程内**造真实观测（工具延迟 / LLM token），再通过 Flask test_client 打真实接口，
打印真实返回 JSON —— 用于确认「分位与成本确实能算出来」，而不是只跑通单测。

只读外部世界：不写文件、不写库、不改配置。
用法：.venv/Scripts/python demo/_verify_metrics_board.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> None:
    from client.app.server import create_app
    from client.infra import metrics

    metrics.setup_metrics()

    # ── 造真实观测：工具延迟分三档，便于看分位是否有区分度 ──
    for tool, sleeps in (
        ("fin_base_stock_indicator_query", [0.002, 0.003, 0.004]),
        ("scan_strategy", [0.35, 0.42, 0.51, 0.60]),
        ("slow_diagnostic", [1.8, 2.4]),
    ):
        for s in sleeps:
            with metrics.track_tool_duration(tool):
                time.sleep(s)

    # LLM 延迟 + token 用量（含一个未配单价的模型）
    for model, s in (("deepseek-v4.1-flash", 0.6), ("some-unpriced-model", 1.2)):
        with metrics.track_llm_latency(model):
            time.sleep(s)
        metrics.record_llm_request(model)
    metrics.record_llm_tokens("deepseek-v4.1-flash", 12000, 3000)
    metrics.record_llm_tokens("some-unpriced-model", 500, 100)
    with metrics.track_agent_duration():
        time.sleep(0.9)

    app = create_app()
    client = app.test_client()

    print("=" * 72)
    print("① GET /api/local/metrics/quantiles?metric=tool")
    print("=" * 72)
    body = client.get("/api/local/metrics/quantiles?metric=tool").get_json()
    data = body["data"]
    for k in ("metric", "metric_name", "window", "window_semantics", "since",
              "buckets", "group_label", "samples", "count", "sum",
              "p50", "p90", "p95", "p99", "capped", "low_sample", "note"):
        print(f"  {k:<20} = {data.get(k)}")
    print("  groups:")
    for g in data["groups"]:
        print(f"    {g['group_key']:<20} n={g['samples']:<3} p50={g['p50']} p95={g['p95']} "
              f"capped={g['capped']} low_sample={g['low_sample']}")

    print()
    print("=" * 72)
    print("② GET /api/local/metrics/quantiles?metric=agent")
    print("=" * 72)
    a = client.get("/api/local/metrics/quantiles?metric=agent").get_json()["data"]
    print(f"  samples={a['samples']} p50={a['p50']} p95={a['p95']} groups={a['groups']} note={a['note']}")

    print()
    print("=" * 72)
    print("③ GET /api/local/metrics/tokens  （含 1 个未配单价的模型）")
    print("=" * 72)
    print(json.dumps(client.get("/api/local/metrics/tokens").get_json(),
                     ensure_ascii=False, indent=2))

    print()
    print("=" * 72)
    print("④ 错误路径（不得静默降级 / 不得 5xx）")
    print("=" * 72)
    for url in ("/api/local/metrics/quantiles?metric=bogus",
                "/api/local/metrics/quantiles?metric=agent&window=1h",
                "/api/local/metrics/tokens?window=7d"):
        r = client.get(url)
        print(f"  {url}\n    → HTTP {r.status_code} {json.dumps(r.get_json(), ensure_ascii=False)}")


if __name__ == "__main__":
    main()
