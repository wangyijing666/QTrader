"""串联收尾：等全量采集结束 → 全量向量化嵌入 → 落盘实测数字

为什么单独一个脚本：采集（约 2 小时）与嵌入（约 30 分钟）是**两个阶段**，
用户明确要求「先让采集跑完 + 全量嵌入」。本脚本在后台把两段串起来，
不需要人在场：

  阶段一：轮询 `trade_report_consensus` 里「尚未采集」的 URL 数，等到 0（或超时）
  阶段二：反复调 `index_all()` 直到没有待向量化文档（部分失败也能续跑）

- **可优雅停止**：建 `client/logs/rag_finish.stop` → 阶段一立即转入阶段二
  （即「停止再采，把已采到的先嵌入」）
- 日志 `client/logs/rag_embed_full.log`（gitignored）
- 不需要 TAVILY_API_KEY；**需要 DASHSCOPE_API_KEY**

用法：
    $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable('DASHSCOPE_API_KEY','Machine')
    .venv/Scripts/python.exe demo/_finish_rag_embed.py
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.local_db import get_db  # noqa: E402

STOP = ROOT / "client" / "logs" / "rag_finish.stop"
COLLECT_STOP = ROOT / "client" / "logs" / "rag_collect.stop"
COLLECT_DONE = ROOT / "client" / "logs" / "rag_collect.done"
COLLECT_LOG = ROOT / "client" / "logs" / "rag_collect.log"
WAIT_MAX_MIN = 300          # 阶段一最长等 5 小时
STALL_MIN = 20              # 待采数与采集日志「双双静止」超过这么久 → 视为采集结束
EMBED_MAX_ROUNDS = 40       # 阶段二最多补跑 40 轮


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def pending_urls(db) -> int:
    """尚未采集且**未达失败上限**的 URL 数

    必须与 `report_text_collector._PENDING_SQL` 用同一套排除条件：否则死链永远算作
    「待采」，这个数就永远回不到 0（历史实测：23 个死链各被重复请求 9 次）。
    """
    from client.services.report_text_collector import MAX_ATTEMPTS

    return int(db.execute(
        "SELECT COUNT(*) AS n FROM trade_report_consensus r "
        "LEFT JOIN kb_document d ON d.source_type='report' "
        "AND d.source_id = CAST(r.id AS CHAR) "
        "LEFT JOIN kb_collect_failure f ON f.url = r.url "
        "WHERE r.url IS NOT NULL AND r.url <> '' AND d.id IS NULL "
        "AND COALESCE(f.attempts, 0) < %s", (MAX_ATTEMPTS,))[0]["n"])


def stats(db) -> dict:
    doc = db.execute("SELECT COUNT(*) AS n FROM kb_document")[0]["n"]
    ch = db.execute("SELECT COUNT(*) AS n, COUNT(embedding) AS e FROM kb_chunk")[0]
    pend = db.execute(
        "SELECT COUNT(*) AS n FROM kb_document d LEFT JOIN kb_chunk c ON c.doc_id = d.id "
        "WHERE c.embedding IS NULL")[0]["n"]
    chars = db.execute("SELECT COALESCE(SUM(char_len),0) AS c FROM kb_document")[0]["c"]
    return {"docs": int(doc), "chunks": int(ch["n"]), "embedded": int(ch["e"]),
            "pending_docs": int(pend), "chars": int(chars)}


def main() -> int:
    from client.services.rag import indexer
    from client.services.rag.embedding import embedding_config, get_embedding_provider
    from client.services.rag.vector_store import get_vector_store

    db = get_db("live")
    cfg = embedding_config()
    log(f"配置: provider={cfg['provider']} model={cfg['model']} dim={cfg['dim']} "
        f"batch={cfg['batch']} concurrency={cfg['concurrency']}")
    if cfg["provider"] != "fake" and not cfg["api_key"]:
        log("❌ 缺少 DASHSCOPE_API_KEY，无法做真实嵌入")
        return 2

    # ── 阶段一：等采集结束 ──
    log("=== 阶段一：等全量采集结束 ===")
    log("（注意：失败的 URL 不会写入 kb_document，靠 kb_collect_failure 记到上限后才"
        f"排除；实测去重死链率 0.46%，故「待采数」最终能收敛到 0；"
        f"另设「停滞 {STALL_MIN} 分钟」兜底）")
    t0 = time.time()
    last_report = 0.0
    last_left = -1
    last_change = time.time()
    while time.time() - t0 < WAIT_MAX_MIN * 60:
        if STOP.exists():
            log("检测到 rag_finish.stop → 停止等待，转去嵌入已采到的部分")
            break
        left = pending_urls(db)
        if left == 0:
            log("已无待采研报 URL → 采集完成")
            break
        if COLLECT_DONE.exists():
            # 精确信号：采集器退出时会写它。比停滞启发式快 20 分钟。
            log(f"检测到 {COLLECT_DONE.name}（采集器已退出）→ 转去嵌入"
                f"（剩余 {left} 篇为 attempts 未达上限的死链，不再重试）")
            break
        if left != last_left:
            last_left = left
            last_change = time.time()
        # 采集日志的 mtime 是「采集器还活着」的最可靠信号（每轮 500 篇写一次）
        mtime = COLLECT_LOG.stat().st_mtime if COLLECT_LOG.exists() else 0.0
        quiet = min(time.time() - last_change, time.time() - mtime)
        if quiet > STALL_MIN * 60:
            log(f"待采数已 {STALL_MIN} 分钟不变（{left} 篇，均为采不到的死链/JS 壳）"
                f"且采集日志同样静止 → 视为采集结束，转去嵌入")
            break
        # 每 5 分钟报一次进度
        if time.time() - last_report > 300:
            s = stats(db)
            log(f"待采 {left} 篇 | 已入库 {s['docs']} 篇 / {s['chars']:,} 字符 | "
                f"已等待 {(time.time()-t0)/60:.0f} 分钟")
            last_report = time.time()
        time.sleep(30)
    else:
        log(f"⚠️ 等待超过 {WAIT_MAX_MIN} 分钟，先转去嵌入已采到的部分")

    if COLLECT_STOP.exists():
        log(f"（注意：{COLLECT_STOP.name} 仍存在，采集器会在本轮后退出）")

    # ── 阶段二：全量嵌入 ──
    log("=== 阶段二：全量向量化嵌入 ===")
    provider = get_embedding_provider()
    store = get_vector_store()
    t1 = time.time()
    for rnd in range(1, EMBED_MAX_ROUNDS + 1):
        s = stats(db)
        if s["pending_docs"] == 0:
            log(f"已无待向量化文档（第 {rnd} 轮进入时）")
            break
        log(f"第 {rnd} 轮：待向量化 {s['pending_docs']} 篇，开始 index_all()")
        t = time.time()
        res = indexer.index_all(db=db, provider=provider, store=store)
        el = time.time() - t
        rate = res["embedded"] / el if el else 0
        log(f"  第 {rnd} 轮结束: status={res['status']} docs={res['docs']} "
            f"chunks={res['chunks']} embedded={res['embedded']} skipped={res['skipped']} "
            f"| 用时 {el/60:.1f} 分钟 / {rate:.1f} 条每秒")
        if res["status"] == "failed":
            log("  ⚠️ 本轮 failed（重试已用尽），30s 后继续下一轮续跑")
            time.sleep(30)
        elif res["embedded"] == 0 and res["docs"] == 0:
            log("  本轮无进展，退出循环以免空转")
            break

    # ── 收尾统计 ──
    s = stats(db)
    log("=== 最终实测 ===")
    log(f"  kb_document        {s['docs']} 篇 / {s['chars']:,} 字符")
    log(f"  kb_chunk           {s['chunks']} 条（带向量 {s['embedded']}）")
    log(f"  待向量化文档        {s['pending_docs']} 篇")
    log(f"  还待采 URL          {pending_urls(db)} 篇")
    log(f"  嵌入阶段用时        {(time.time()-t1)/60:.1f} 分钟")
    lr = indexer.last_run(db) or {}
    log(f"  最后一次 kb_index_run: id={lr.get('run_id')} status={lr.get('status')} "
        f"docs={lr.get('docs')} chunks={lr.get('chunks')} embedded={lr.get('embedded')} "
        f"skipped={lr.get('skipped')}")
    log("结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
