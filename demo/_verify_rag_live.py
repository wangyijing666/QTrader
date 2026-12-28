"""真机验证：研报摘要「采集 → 切分 → 百炼嵌入 → MySQL 向量检索」全链路

这是 Phase 3 的 L3（真实 HTTP）验证：
  1. 用**真实东财页面**采集 N 篇研报摘要（真网络）
  2. 用**真实百炼** `qwen3.7-text-embedding-flash` 嵌入（真外网 + 真 Key）
  3. 写入**真实 MySQL** `kb_chunk`（MEDIUMBLOB）
  4. 用一条已入库 chunk 的正文回查，验证向量路命中
并打印实测数据（字数、chunk 数、耗时、吞吐）供账本引用。

**不打网络的部分已在 tests/ 覆盖**（注入 FakeEmbedding）；本脚本专门做真机。

用法：
    $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable('DASHSCOPE_API_KEY','Machine')
    .venv/Scripts/python.exe demo/_verify_rag_live.py [篇数]
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services import report_text_collector as rtc  # noqa: E402
from client.services.local_db import get_db  # noqa: E402
from client.services.rag import indexer  # noqa: E402
from client.services.rag.embedding import embedding_config, get_embedding_provider  # noqa: E402
from client.services.rag.vector_store import get_vector_store  # noqa: E402


def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    db = get_db("live")
    cfg = embedding_config()
    print("=== 配置 ===")
    print(f"  provider = {cfg['provider']}  model = {cfg['model']}")
    print(f"  base_url = {cfg['base_url']}")
    print(f"  api_key  = {'有（长度 %d）' % len(cfg['api_key']) if cfg['api_key'] else '**无**'}")
    print(f"  dim = {cfg['dim']}  batch = {cfg['batch']}")
    if not cfg["api_key"]:
        print("\n请先注入 DASHSCOPE_API_KEY（见脚本 docstring）")
        return 2

    # ── 1. 真实采集 ──
    print(f"\n=== 1. 采集 {n} 篇研报摘要（真实东财页面）===")
    t0 = time.time()
    stats = rtc.collect_pending(limit=n, db=db)
    collect_s = time.time() - t0
    print(f"  {stats}  用时 {collect_s:.1f}s"
          f"（{stats['ok'] / collect_s:.2f} 篇/秒）" if collect_s else str(stats))

    rows = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(char_len),0) AS chars, "
        "COALESCE(AVG(char_len),0) AS avg_len FROM kb_document WHERE source_type='report'")
    r = rows[0]
    print(f"  kb_document(report) 累计: {r['n']} 篇 / {int(r['chars']):,} 字符 / "
          f"平均 {float(r['avg_len']):.0f} 字")

    # ── 2. 真实嵌入 + 入库 ──
    print(f"\n=== 2. 索引（真实百炼 {cfg['model']}）===")
    provider = get_embedding_provider()
    store = get_vector_store()
    t0 = time.time()
    res = indexer.index_all(db=db, provider=provider, store=store)
    index_s = time.time() - t0
    print(f"  {res}")
    print(f"  用时 {index_s:.1f}s"
          + (f"（嵌入 {res['embedded']} 条 → {res['embedded'] / index_s:.1f} 条/秒）"
             if index_s and res["embedded"] else ""))

    st = indexer.stats(db)
    print(f"  stats: docs={st['docs']} chunks={st['chunks']} embedded={st['embedded']}")
    print(f"  last_run: {st['last_run']}")

    # ── 3. 向量路回查 ──
    print("\n=== 3. 向量检索回查（用已入库 chunk 原文当查询）===")
    sample = db.execute(
        "SELECT id, doc_id, text, breadcrumb FROM kb_chunk WHERE embedding IS NOT NULL "
        "ORDER BY RAND() LIMIT 1")
    if not sample:
        print("  没有可回查的 chunk")
        return 1
    s = sample[0]
    vec = provider.embed([s["text"]])[0]
    hits = store.search(vec, top_k=3)
    print(f"  查询 chunk id={s['id']} doc={s['doc_id']} 长度={len(s['text'])}")
    for h in hits:
        flag = "★命中自己" if h.chunk_id == s["id"] else ""
        title = (h.source or {}).get("title") or ""
        print(f"    score={h.score:.4f} chunk={h.chunk_id} {flag} "
              f"| {str(title)[:28]} | {h.text[:36]}…")
    ok = bool(hits) and hits[0].chunk_id == s["id"] and hits[0].score > 0.99
    print(f"  {'✅ 向量路可用（余弦≈1 命中自身）' if ok else '❌ 未命中自身，需排查'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
