"""全量采集研报摘要（路线 A）—— 可断点续采、可优雅停止

只做**采集**（写 `kb_document`），不做嵌入 —— 嵌入会花百炼的额度，单独一步跑。

- **断点续采**：`collect_pending` 按 `source_id` 跳过已入库的，进程重启不会重头再来
- **优雅停止**：创建文件 `client/logs/rag_collect.stop` 即在本轮结束后退出
  （停止后直接删掉该文件即可再次续采）
- 进度写 `client/logs/rag_collect.log`（gitignored）

用法：
    $env:DASHSCOPE_API_KEY = ...      # 采集不需要，留着给后续嵌入步骤
    .venv/Scripts/python.exe demo/_collect_full_reports.py [每轮条数] [总上限]
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services import report_text_collector as rtc  # noqa: E402
from client.services.local_db import get_db  # noqa: E402

STOP = ROOT / "client" / "logs" / "rag_collect.stop"
DONE = ROOT / "client" / "logs" / "rag_collect.done"


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)


def main() -> int:
    chunk_size = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    cap = int(sys.argv[2]) if len(sys.argv) > 2 else 100000
    db = get_db("live")

    total = {"requested": 0, "ok": 0, "failed": 0, "skipped": 0}
    t_start = time.time()
    log(f"开始全量采集：每轮 {chunk_size} 篇，上限 {cap} 篇；停止请创建 {STOP.name}")
    if STOP.exists():
        STOP.unlink()
        log("已清理上次遗留的停止标记")

    while total["requested"] < cap:
        if STOP.exists():
            log(f"检测到停止标记，优雅退出（本轮结束）")
            break
        stats = rtc.collect_pending(limit=min(chunk_size, cap - total["requested"]), db=db)
        if stats["requested"] == 0:
            log("没有待采研报了 —— 全量完成")
            break
        for k in total:
            total[k] += stats.get(k, 0)
        elapsed = time.time() - t_start
        rate = total["ok"] / elapsed if elapsed else 0
        log(f"本轮 {stats} | 累计 ok={total['ok']} failed={total['failed']} "
            f"skipped={total['skipped']} | {rate:.2f} 篇/秒 | 已用 {elapsed/60:.1f} 分钟")

    row = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(char_len),0) AS chars, "
                     "COALESCE(AVG(char_len),0) AS avg_len FROM kb_document "
                     "WHERE source_type='report'")[0]
    log(f"kb_document(report): {row['n']} 篇 / {int(row['chars']):,} 字符 / "
        f"平均 {float(row['avg_len']):.0f} 字")
    log(f"结束。累计 {total}")

    # **完成标记**：收尾脚本（demo/_finish_rag_embed.py）见到它立刻转入嵌入阶段。
    # 为什么要标记而不是让它轮询判断：采集结束时，最后几轮新发现的死链 attempts 可能
    # 还没到上限，它们会永远留在待采池（没人再重试了）→ pending_urls 不归零。
    # 只靠「停滞 20 分钟」兜底会白等 20 分钟；标记文件是精确信号。
    try:
        DONE.write_text(
            f"finished_at={datetime.now().isoformat(timespec='seconds')}\n"
            f"total={total}\n"
            f"kb_document={row['n']} chars={int(row['chars'])}\n",
            encoding="utf-8")
        log(f"已写完成标记 {DONE.name}")
    except Exception as e:  # noqa: BLE001
        log(f"写完成标记失败（不影响采集结果）: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
