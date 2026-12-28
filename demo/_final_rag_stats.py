"""一次性汇总 RAG 全量采集与嵌入的最终实测数字（只读）

用途：全量跑完后**一条命令拿到报告第 5 节要填的全部数字**，避免手工拼凑
（也避免凭印象填表 —— 本项目已因此出过计数错误）。

输出涵盖：语料规模/构成、切片与向量、失败归因、索引运行记录、
采集与嵌入的耗时与吞吐（从日志与 kb_index_run 解析）。

用法：.venv/Scripts/python.exe demo/_final_rag_stats.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.local_db import get_db  # noqa: E402

CLOG = ROOT / "client" / "logs" / "rag_collect.log"
ILOG = ROOT / "client" / "logs" / "rag_interim_embed.log"
DONE = ROOT / "client" / "logs" / "rag_collect.done"

db = get_db("live")


def line(t: str = "") -> None:
    print(t)


def kv(k: str, v) -> None:
    print(f"  {k:<26} {v}")


line("═" * 70)
line("一、语料规模与构成（kb_document）")
line("═" * 70)
r = db.execute(
    "SELECT COUNT(*) AS n, COUNT(DISTINCT stock_code) AS stocks, "
    "COALESCE(SUM(char_len),0) AS chars, COALESCE(AVG(char_len),0) AS avg_len, "
    "MIN(published_at) AS d0, MAX(published_at) AS d1 FROM kb_document")[0]
kv("篇数", r["n"])
kv("覆盖股票数", r["stocks"])
kv("总字符数", f"{int(r['chars']):,}")
kv("平均字数", f"{float(r['avg_len']):.0f}")
kv("发布时间跨度", f"{r['d0']} ~ {r['d1']}")
b = db.execute("SELECT COUNT(DISTINCT JSON_UNQUOTE(JSON_EXTRACT(meta_json,'$.broker'))) "
               "AS n FROM kb_document WHERE meta_json IS NOT NULL")[0]["n"]
kv("券商数", b)

line()
line("═" * 70)
line("二、切片与向量（kb_chunk）")
line("═" * 70)
c = db.execute("SELECT COUNT(*) AS n, COUNT(embedding) AS e, MAX(embedding_dim) AS dim "
               "FROM kb_chunk")[0]
kv("chunk 总数", c["n"])
kv("带向量 chunk", f"{c['e']}（{int(c['e'])/max(int(c['n']),1)*100:.1f}%）")
kv("向量维度", c["dim"])
idx = db.execute("SELECT COUNT(DISTINCT doc_id) AS n FROM kb_chunk")[0]["n"]
kv("已索引文档数", idx)
kv("chunk/文档（分母=已索引）", f"{int(c['n'])/max(int(idx),1):.2f}")
kv("存储估算（1024 维 float32）", f"{int(c['n'])*int(c['dim'] or 1024)*4/1e6:.1f} MB")
for row in db.execute("SELECT embedding_model AS m, COUNT(*) AS n FROM kb_chunk "
                      "GROUP BY embedding_model"):
    kv("模型", f"{row['m']} × {row['n']}")
nz = db.execute("SELECT COUNT(*) AS n FROM kb_document d LEFT JOIN kb_chunk k "
                "ON k.doc_id=d.id WHERE k.embedding IS NULL")[0]["n"]
kv("★ 仍无向量的文档", nz)

line()
line("═" * 70)
line("三、采集失败与死链")
line("═" * 70)
f = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(attempts),0) AS s "
               "FROM kb_collect_failure")[0]
kv("失败 URL 数（去重）", f["n"])
kv("累计失败尝试次数", f["s"])
for row in db.execute("SELECT attempts, COUNT(*) AS n FROM kb_collect_failure "
                      "GROUP BY attempts ORDER BY attempts"):
    kv(f"  attempts={row['attempts']}", f"{row['n']} 个")
total_url = db.execute("SELECT COUNT(*) AS n FROM trade_report_consensus "
                       "WHERE url IS NOT NULL AND url <> ''")[0]["n"]
kv("研报 URL 总数", total_url)
kv("去重成功率", f"{int(r['n'])/max(int(r['n'])+int(f['n']),1)*100:.2f}%")
kv("去重死链率", f"{int(f['n'])/max(int(r['n'])+int(f['n']),1)*100:.2f}%")

line()
line("═" * 70)
line("四、索引运行记录（kb_index_run）+ 端到端吞吐")
line("═" * 70)
line("  吞吐 = embedded / (finished_at - started_at)：这是**端到端**口径（含切分与写库），")
line("  比单纯 embedding 略低，更保守。")
rates_run: list[float] = []
for row in db.execute("SELECT id, status, started_at, finished_at, docs, chunks, "
                      "embedded, skipped, note FROM kb_index_run ORDER BY id"):
    dur_min = 0.0
    if row["started_at"] and row["finished_at"]:
        dur_min = (row["finished_at"] - row["started_at"]).total_seconds() / 60
    rate = int(row["embedded"] or 0) / (dur_min * 60) if dur_min > 0 else 0.0
    if row["status"] == "finished" and rate > 0:
        rates_run.append(rate)
    line(f"  run {row['id']:<2}: {row['status']:<9} docs={row['docs']:<5} "
         f"chunks={row['chunks']:<6} embedded={row['embedded']:<6} "
         f"skipped={row['skipped']:<5} {dur_min:>5.2f} min  {rate:>5.1f} 条/秒"
         f"{'  ' + row['note'][:36] if row['note'] else ''}")
if rates_run:
    kv("成功 run 的吞吐区间", f"{min(rates_run):.1f} ~ {max(rates_run):.1f} 条/秒")
    kv("成功 run 的吞吐中位", f"{sorted(rates_run)[len(rates_run)//2]:.1f} 条/秒")
    kv("成功 run 累计嵌入", sum(int(r["embedded"] or 0) for r in db.execute(
        "SELECT embedded FROM kb_index_run WHERE status='finished'")))

def _read(path: Path) -> str:
    """读日志：**必须先试 utf-8，再退 gb18030**

    后台进程的 stdout 走的是控制台代码页（中文 Windows 上是 GBK），不是 UTF-8；
    若一律按 utf-8 读，日志里的中文会变成乱码，含「用时 / 吞吐 / 篇/秒」的正则会全部失配
    （本脚本第一版就栽在这里：样本数被读成 0）。
    """
    raw = path.read_bytes()
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


line()
line("═" * 70)
line("五、采集耗时与吞吐（从采集日志解析）")
line("═" * 70)
line("  注：采集器每次重启会轮转日志（rag_collect.log / .1 / .2 …），"
     "**累计口径以 live 库为准**，下表按轮转文件分别给出。")
logs = sorted(ROOT.glob("client/logs/rag_collect.log*"))
if not logs:
    line("  （没有采集日志）")
for lf in logs:
    txt = _read(lf)
    rounds = re.findall(r"累计 ok=(\d+) failed=(\d+) skipped=(\d+) \| ([\d.]+) 篇/秒 "
                        r"\| 已用 ([\d.]+) 分钟", txt)
    line(f"\n  ▸ {lf.name}（{len(rounds)} 轮）")
    if not rounds:
        line("      无完整轮次")
        continue
    ok, failed, skipped, rate, mins = rounds[-1]
    line(f"      末轮累计 ok={ok} failed={failed} skipped={skipped} "
         f"{rate} 篇/秒  用时 {mins} 分钟")
for lf in logs:
    line(f"      {lf.name}: {lf.stat().st_size} 字节")
stops = ROOT / "client/logs/rag_collect.stop"
kv("停止标记存在", stops.exists())
kv("完成标记存在", DONE.exists())

line()
line("═" * 70)
line("六、嵌入吞吐样本（中间嵌入日志）")
line("═" * 70)
if ILOG.exists():
    txt = _read(ILOG)
    samples = re.findall(
        r"status=(\w+)\s+docs=(\d+)\s+chunks=(\d+)\s+embedded=(\d+)\s+skipped=(\d+)"
        r".*?用时\s+([\d.]+)\s*分钟\s+吞吐\s+([\d.]+)\s*条/秒", txt, re.S)
    rates: list[float] = []
    for st, d, ch, em, sk, mn, rt_ in samples:
        line(f"  docs={d:<5} chunks={ch:<6} embedded={em:<6} skipped={sk:<6} "
             f"{mn} min  {rt_} 条/秒  status={st}")
        rates.append(float(rt_))
    if rates:
        kv("样本数", len(rates))
        kv("区间", f"{min(rates):.1f} ~ {max(rates):.1f} 条/秒")
        kv("中位", f"{sorted(rates)[len(rates)//2]:.1f} 条/秒")
    else:
        line("  （日志里没解析到样本）")
else:
    line("  （无中间嵌入日志）")

line()
line("═" * 70)
line("七、全量外推对照（实际 vs 早前估算）")
line("═" * 70)
real = int(r["n"])
ratio = int(c["n"]) / max(int(idx), 1)
kv("实际已采", f"{real} 篇（{real/max(total_url,1)*100:.1f}%）")
kv("按实际 chunk/文档 外推总 chunk", f"{real * ratio:.0f}")
kv("按 0.46% 死链率外推最终篇数", f"{total_url * 0.9954:.0f}")
kv("早前估算（Phase 3）", "12,419 篇 / 1,519 万字 / ≈27,400 chunk / ≈112 MB")
