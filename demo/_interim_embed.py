"""中间嵌入：把「已采集但未向量化」的文档先向量化一批（带实测吞吐）

为什么要单独跑这一轮（而不是只等收尾脚本的阶段二）：
  1. 它**本身就在推进目标**「全量向量化嵌入」——先做掉一批，最终阶段更短；
  2. 它把最终那次**无人值守**的嵌入先在**真实批量**上走一遍（此前只验过 714 条的 L3），
     把风险提前暴露；
  3. 增量语义保证不会重复嵌入（`_indexed_doc_ids` 一次查出已索引集合跳过）。

与收尾脚本不冲突：收尾脚本此刻在阶段一（等 pending_urls→0）不会同时嵌入；
本脚本只跑一轮 `index_all()` 就退出。

用法：
    $env:DASHSCOPE_API_KEY = ...
    .venv/Scripts/python.exe demo/_interim_embed.py
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.local_db import get_db  # noqa: E402


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def pending_docs(db) -> int:
    return int(db.execute(
        "SELECT COUNT(*) AS n FROM kb_document d LEFT JOIN kb_chunk c ON c.doc_id = d.id "
        "WHERE c.embedding IS NULL")[0]["n"])


def main() -> int:
    from client.services.rag import indexer
    from client.services.rag.embedding import embedding_config, get_embedding_provider
    from client.services.rag.vector_store import get_vector_store

    db = get_db("live")
    cfg = embedding_config()
    before = pending_docs(db)
    log(f"配置 provider={cfg['provider']} model={cfg['model']} dim={cfg['dim']} "
        f"batch={cfg['batch']} concurrency={cfg['concurrency']}")
    log(f"待向量化文档 {before} 篇")
    if before == 0:
        log("没有待向量化的文档，退出")
        return 0

    provider = get_embedding_provider()
    store = get_vector_store()
    t0 = time.time()
    res = indexer.index_all(db=db, provider=provider, store=store)
    el = time.time() - t0

    after = pending_docs(db)
    ch = db.execute("SELECT COUNT(*) AS n, COUNT(embedding) AS e FROM kb_chunk")[0]
    rate = res["embedded"] / el if el else 0
    log("=== 实测 ===")
    log(f"  status={res['status']}  docs={res['docs']}  chunks={res['chunks']}  "
        f"embedded={res['embedded']}  skipped={res['skipped']}")
    log(f"  用时 {el/60:.2f} 分钟  吞吐 {rate:.1f} 条/秒")
    log(f"  待向量化 {before} → {after} 篇")
    log(f"  kb_chunk 累计 {ch['n']} 条（带向量 {ch['e']}）")
    if res["embedded"]:
        log(f"  外推：剩余 {after} 篇 × {res['chunks']/max(res['docs'],1):.2f} chunk/篇 "
            f"÷ {rate:.1f} 条/秒 ≈ {after * res['chunks']/max(res['docs'],1) / rate / 60:.1f} 分钟")
    return 0 if res["status"] == "finished" else 1


if __name__ == "__main__":
    sys.exit(main())
