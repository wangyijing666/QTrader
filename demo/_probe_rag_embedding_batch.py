"""探针：百炼 `qwen3.7-text-embedding-flash` + `qwen3.7-text-rerank` 的批量行为实测

用**已选定的两个模型**回答 Phase 3 索引设计必须知道的四个问题：
  1. 单次请求最多能塞多少条文本？（批量上限 → 决定索引要分多少批）
  2. 批量嵌入的吞吐是多少条/秒？（→ 决定 2.4 万 chunk 要索引多久）
  3. `dimensions` 参数能不能压到 512/256？（→ 决定向量存储 98MB 还是更小）
  4. rerank 一次能排多少文档、耗时多少？（→ 决定 `rerank_top_k` 的候选规模）

文本用**贴近真实语料的 800 字中文**（spec 89 的目标 chunk 长度），不是"测试"两个字
—— 长度直接决定 token 数与限流行为。

用法：
    $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable('DASHSCOPE_API_KEY','Machine')
    .venv/Scripts/python.exe demo/_probe_rag_embedding_batch.py
"""
from __future__ import annotations

import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

EMBED_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
RERANK_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
EMBED_MODEL = "qwen3.7-text-embedding-flash"
RERANK_MODEL = "qwen3.7-text-rerank"

# 贴近真实新闻语料的样本（拼到 ~800 字符，与 spec 89 的目标 chunk 长度一致）
_SAMPLE = (
    "贵州茅台发布2026年半年度报告，报告期内公司实现营业收入同比增长，归属于上市公司股东的"
    "净利润同比提升，主要系产品结构优化与直销渠道占比提高所致。公司表示将继续推进i茅台数字"
    "营销平台建设，深化渠道改革，保持品牌张力。机构研报指出，白酒行业需求端仍处弱复苏阶段，"
    "高端白酒批价保持稳定，次高端竞争加剧。风险提示：宏观经济波动、消费复苏不及预期、行业"
    "政策变化。"
)


def chunk_text(n: int = 800) -> str:
    reps = n // len(_SAMPLE) + 1
    return (_SAMPLE * reps)[:n]


def probe_batches(key: str) -> None:
    print(f"\n=== 1/2. {EMBED_MODEL} 批量上限与吞吐（文本 {len(chunk_text())} 字/条）===")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    text = chunk_text()
    for size in (1, 8, 16, 25, 32, 50):
        body = {"model": EMBED_MODEL, "input": [text] * size}
        t0 = time.time()
        try:
            r = httpx.post(EMBED_URL, headers=headers, json=body, timeout=120)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                data = r.json()
                items = data.get("data") or []
                dim = len(items[0]["embedding"]) if items else 0
                usage = data.get("usage") or {}
                print(f"  ✅ batch={size:>3}  status=200 {ms:>7.0f}ms  "
                      f"返回 {len(items)} 条  dim={dim}  "
                      f"tokens={usage.get('total_tokens','?')}  "
                      f"吞吐={size / (ms / 1000):.1f} 条/秒")
            else:
                print(f"  ❌ batch={size:>3}  status={r.status_code} {ms:>7.0f}ms | "
                      f"{r.text[:180].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ batch={size:>3}  {type(e).__name__}: {e}")


def probe_dimensions(key: str) -> None:
    print(f"\n=== 3. {EMBED_MODEL} 的 dimensions 参数（能否压维度省存储）===")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for dim in (None, 1024, 768, 512, 256):
        body = {"model": EMBED_MODEL, "input": [chunk_text(200)]}
        if dim is not None:
            body["dimensions"] = dim
        # 该模型接受 OpenAI 的 dimensions 别名，两种都试
        try:
            r = httpx.post(EMBED_URL, headers=headers, json=body, timeout=60)
            if r.status_code == 200:
                items = r.json().get("data") or []
                got = len(items[0]["embedding"]) if items else 0
                label = "默认（不传）" if dim is None else f"dimensions={dim}"
                flag = "✅" if (dim is None or got == dim) else "⚠️"
                print(f"  {flag} {label:22} → 实际 dim={got}")
            else:
                print(f"  ❌ dimensions={dim} status={r.status_code} | "
                      f"{r.text[:160].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ dimensions={dim} {type(e).__name__}: {e}")


def probe_rerank(key: str) -> None:
    print(f"\n=== 4. {RERANK_MODEL} 排序规模与耗时 ===")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    docs = [chunk_text(500) + f"（第 {i} 条）" for i in range(60)]
    for n in (2, 10, 30, 50):
        body = {"model": RERANK_MODEL,
                "input": {"query": "贵州茅台半年报营收增长情况", "documents": docs[:n]},
                "parameters": {"top_n": min(5, n), "return_documents": False}}
        t0 = time.time()
        try:
            r = httpx.post(RERANK_URL, headers=headers, json=body, timeout=120)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                out = (r.json().get("output") or {}).get("results") or []
                usage = r.json().get("usage") or {}
                top = out[0].get("relevance_score") if out else None
                print(f"  ✅ docs={n:>3}  status=200 {ms:>7.0f}ms  返回 {len(out)} 条  "
                      f"top_score={top:.4f}  tokens={usage.get('total_tokens','?')}")
            else:
                print(f"  ❌ docs={n:>3}  status={r.status_code} {ms:>7.0f}ms | "
                      f"{r.text[:180].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ docs={n:>3}  {type(e).__name__}: {e}")


def estimate_index(total_chunks: int, key: str) -> None:
    """用实测吞吐推算 2.4 万 chunk 的索引耗时（串行 + 真实并发取样）

    注意批量上限实测为 **20**（25 直接 400 `batch size is invalid, it should not
    be larger than 20.`），所以这里用 20，不用"理想值"。
    """
    print(f"\n=== 5. 推算：索引 {total_chunks:,} chunk 的耗时（batch=20，实测上限）===")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    text = chunk_text()
    batch = 20

    # 串行取样
    times = []
    for _ in range(3):
        t0 = time.time()
        r = httpx.post(EMBED_URL, headers=headers,
                       json={"model": EMBED_MODEL, "input": [text] * batch}, timeout=120)
        if r.status_code == 200:
            times.append((time.time() - t0) * 1000)
    if not times:
        print("  （批量请求失败，无法推算）")
        return
    per_req = statistics.median(times)
    reqs = -(-total_chunks // batch)
    serial_s = reqs * per_req / 1000
    print(f"  串行：{per_req:.0f}ms/请求（3 次取样中位）→ {reqs:,} 次请求"
          f" ≈ {serial_s/60:.1f} 分钟")

    # 真实并发取样（4 线程，8 个请求 = 160 chunk）
    from concurrent.futures import ThreadPoolExecutor

    def _one() -> int:
        rr = httpx.post(EMBED_URL, headers=headers,
                        json={"model": EMBED_MODEL, "input": [text] * batch}, timeout=120)
        return len((rr.json().get("data") or [])) if rr.status_code == 200 else 0

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = sum(pool.map(lambda _: _one(), range(8)))
    wall = time.time() - t0
    if done:
        rate = done / wall
        print(f"  4 并发实测：{done} chunk / {wall:.1f}s = **{rate:.1f} 条/秒**"
              f" → {total_chunks:,} chunk ≈ {total_chunks/rate/60:.1f} 分钟")
        print(f"  （按此速率，含重试余量按 1.5× 计 ≈ {total_chunks/rate/60*1.5:.1f} 分钟）")
    else:
        print("  （并发取样失败）")


def main() -> int:
    key = os.environ.get("DASHSCOPE_API_KEY", "")
    print(f"=== DASHSCOPE_API_KEY: {'有（长度 %d）' % len(key) if key else '**无**'} ===")
    if not key:
        print("请先注入环境变量：")
        print("  $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable("
              "'DASHSCOPE_API_KEY','Machine')")
        return 2
    probe_batches(key)
    probe_dimensions(key)
    probe_rerank(key)
    estimate_index(24000, key)
    print("\n（探针结束；未写入任何文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
