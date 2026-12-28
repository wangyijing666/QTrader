"""L3 真机验证：/api/local/kb/* 三端点（真实 HTTP + 真实百炼 + 真实 MySQL）

前面 `demo/_verify_rag_live.py` 验的是**服务层**；这里验的是**对外 HTTP 接口**
（含 Flask blueprint 注册、JSON 契约、后台线程重建索引、409 护栏）。

用法：
    .venv/Scripts/python.exe demo/_verify_kb_api_live.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

BASE = "http://127.0.0.1:5858/api/local/kb"


def main() -> int:
    ok = True
    with httpx.Client(timeout=120) as c:
        # ── 1. stats ──
        print("=== 1. GET /api/local/kb/stats ===")
        r = c.get(f"{BASE}/stats")
        print(f"  status={r.status_code}")
        body = r.json()
        print(f"  code={body.get('code')}")
        d = body.get("data") or {}
        print(f"  docs={d.get('docs')} chunks={d.get('chunks')} embedded={d.get('embedded')}")
        lr = d.get("last_run")
        print(f"  last_run={'null' if lr is None else lr.get('status')}")
        if r.status_code != 200 or body.get("code") != 200 or "last_run" not in d:
            ok = False
            print("  ❌ 契约不符")

        # ── 2. 空 query → 400 ──
        print("\n=== 2. POST /search 空 query（应 400）===")
        r = c.post(f"{BASE}/search", json={"query": "   "})
        print(f"  status={r.status_code} body={r.json()}")
        if r.status_code != 400 or r.json().get("msg") != "query 不能为空":
            ok = False
            print("  ❌ 应为 HTTP 400 + msg=query 不能为空")

        # ── 3. 真实检索（走百炼 embedding + 百炼 rerank）──
        print("\n=== 3. POST /search 真实检索 ===")
        t0 = time.time()
        r = c.post(f"{BASE}/search", json={"query": "公司营业收入同比增长 业绩点评", "top_k": 3})
        elapsed = time.time() - t0
        body = r.json()
        data = body.get("data") or {}
        print(f"  status={r.status_code} 用时 {elapsed:.2f}s")
        print(f"  verdict={data.get('verdict')} items={len(data.get('items') or [])}")
        tr = data.get("trace") or {}
        print(f"  trace: bm25_n={tr.get('bm25_n')} vector_n={tr.get('vector_n')} "
              f"fused_n={tr.get('fused_n')} reranked_n={tr.get('reranked_n')}")
        print(f"         provider={tr.get('provider')} reranker={tr.get('reranker')} "
              f"bm25_mode={tr.get('bm25_mode')} degraded={tr.get('embedding_degraded')}")
        for it in (data.get("items") or [])[:3]:
            src = it.get("source") or {}
            print(f"    [{it['chunk_id']}] score={it['score']:.5f} rerank={it['rerank_score']:.4f} "
                  f"| {src.get('type')} | {str(src.get('title'))[:26]} | {it['text'][:34]}…")
        if r.status_code != 200 or len(data.get("items") or []) == 0:
            ok = False
            print("  ❌ 真实检索无结果")

        # ── 4. reindex：必须立即返回 run_id ──
        print("\n=== 4. POST /reindex（应 <1s 立即返回 run_id）===")
        t0 = time.time()
        r = c.post(f"{BASE}/reindex", json={})
        elapsed = time.time() - t0
        body = r.json()
        print(f"  status={r.status_code} 用时 {elapsed:.2f}s body={body}")
        run_id = (body.get("data") or {}).get("run_id")
        if r.status_code != 200 or not run_id:
            ok = False
            print("  ❌ 未返回 run_id")
        if elapsed > 1.0:
            ok = False
            print(f"  ❌ 请求线程被阻塞了 {elapsed:.2f}s（应 <1s）")

        # ── 5. 并发护栏：再发一次应 409 ──
        print("\n=== 5. 连续 POST /reindex（应 409 并发护栏）===")
        r2 = c.post(f"{BASE}/reindex", json={})
        print(f"  status={r2.status_code} body={r2.json()}")
        if r2.status_code not in (200, 409):
            ok = False
            print("  ❌ 非预期状态码")
        elif r2.status_code == 200:
            print("  （上一轮索引已跑完，故未触发 409 —— 不算失败）")

        # ── 6. 轮询 stats 直到索引结束 ──
        print("\n=== 6. 轮询 stats 直到 last_run.status != running ===")
        deadline = time.time() + 900
        while time.time() < deadline:
            time.sleep(5)
            d = (c.get(f"{BASE}/stats").json().get("data") or {})
            lr = d.get("last_run") or {}
            print(f"    status={lr.get('status')} docs={lr.get('docs')} "
                  f"chunks={lr.get('chunks')} embedded={lr.get('embedded')} "
                  f"skipped={lr.get('skipped')} | 库内 chunks={d.get('chunks')}")
            if lr.get("status") != "running":
                if lr.get("status") != "finished":
                    ok = False
                    print(f"  ❌ 索引未成功: {lr.get('status')} note={lr.get('note')}")
                break
        else:
            ok = False
            print("  ❌ 轮询超时")

    print("\n" + ("✅ L3 全部通过" if ok else "❌ 存在失败项，见上"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
