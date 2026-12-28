"""只读：已采语料的构成分析（供最终证据文档与简历口径使用）

不改任何数据、不干扰正在跑的采集与嵌入。回答：
  1. 覆盖度：篇数 / 股票数 / 字符数 / 时间跨度 / 券商数
  2. 正文长度分桶（校验此前按「均值 ≈1,276 字」做的外推）
  3. 向量化进度与 chunk/文档比（校验「约 2.4~2.6」）
  4. 按当前实测产出外推全量规模
  5. 按年份分布（看时间覆盖是否偏）

注意：`broker` 存在 `meta_json` 里，**不是** `kb_document` 的列。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.local_db import get_db  # noqa: E402

db = get_db("live")


def q(sql: str, params: tuple = ()) -> list[dict]:
    return db.execute(sql, params)


print("=== 1. 覆盖度 ===")
r = q("SELECT COUNT(*) AS n, COUNT(DISTINCT stock_code) AS stocks, "
      "COALESCE(SUM(char_len),0) AS chars, COALESCE(AVG(char_len),0) AS avg_len, "
      "MIN(published_at) AS d0, MAX(published_at) AS d1 FROM kb_document")[0]
print(f"  文档 {r['n']} 篇 / 覆盖 {r['stocks']} 只 / {int(r['chars']):,} 字符")
print(f"  平均 {float(r['avg_len']):.0f} 字；发布时间 {r['d0']} ~ {r['d1']}")
b = q("SELECT COUNT(DISTINCT JSON_UNQUOTE(JSON_EXTRACT(meta_json,'$.broker'))) AS n "
      "FROM kb_document WHERE meta_json IS NOT NULL")[0]
print(f"  券商 {b['n']} 家")

print("\n=== 2. 正文长度分桶 ===")
for lo, hi in ((0, 500), (500, 1000), (1000, 1500), (1500, 2000),
               (2000, 3000), (3000, 100000)):
    n = q("SELECT COUNT(*) AS n FROM kb_document WHERE char_len >= %s AND char_len < %s",
          (lo, hi))[0]["n"]
    print(f"    {lo:>5}~{hi:<6} 字: {n:>6} 篇")

print("\n=== 3. 向量化进度与 chunk 比 ===")
r = q("SELECT COUNT(*) AS docs_total, "
      "SUM(CASE WHEN c.n IS NULL THEN 1 ELSE 0 END) AS no_chunk, "
      "SUM(CASE WHEN c.e = 0 THEN 1 ELSE 0 END) AS no_embed FROM kb_document d "
      "LEFT JOIN (SELECT doc_id, COUNT(*) AS n, COUNT(embedding) AS e FROM kb_chunk "
      "GROUP BY doc_id) c ON c.doc_id = d.id")[0]
c = q("SELECT COUNT(*) AS n, COUNT(embedding) AS e FROM kb_chunk")[0]
print(f"  文档 {r['docs_total']} 篇；无 chunk 的 {r['no_chunk']} 篇；"
      f"有 chunk 无向量的 {r['no_embed']} 篇")
print(f"  kb_chunk {c['n']} 条（带向量 {c['e']}）")
indexed = int(r["docs_total"]) - int(r["no_chunk"] or 0)
# ⚠️ 分母陷阱：未索引的文档 chunk 数为 0，会把「chunk/文档」整体拉低。
# 真实比率只应除以**已索引文档数**，否则外推会严重偏小（实测 1.45 vs 真值 2.28）。
ratio_raw = c["n"] / r["docs_total"] if r["docs_total"] else 0
ratio = c["n"] / indexed if indexed else 0
print(f"  已索引文档 {indexed} 篇")
print(f"  chunk/文档（全部分母）  = {ratio_raw:.2f}  ← **误导值**（含 0 chunk 的未索引文档）")
print(f"  chunk/文档（已索引分母）= {ratio:.2f}  ← **外推应用这个**")

print("\n=== 4. 全量外推 ===")
total_url = q("SELECT COUNT(*) AS n FROM trade_report_consensus "
              "WHERE url IS NOT NULL AND url <> ''")[0]["n"]
collected = int(r["docs_total"])
avg_chars = float(q("SELECT COALESCE(AVG(char_len),0) AS a FROM kb_document")[0]["a"])
dead = q("SELECT COUNT(*) AS n FROM kb_collect_failure")[0]["n"]
final_docs = int(total_url * 0.97)
print(f"  研报 URL 总数 {total_url}；已采 {collected}"
      f"（{collected / max(total_url,1) * 100:.1f}%）；已记失败 {dead} 个 URL")
print(f"  按实测成功率 ~97% 外推最终篇数 ≈ {final_docs}")
print(f"  按均值 {avg_chars:.0f} 字外推字符数 ≈ {int(final_docs * avg_chars):,}")
print(f"  按 chunk/文档 {ratio:.2f}（已索引分母）外推 chunk 数 ≈ "
      f"{int(final_docs * ratio):,}")
print(f"  1024 维 float32 存储 ≈ {final_docs * ratio * 1024 * 4 / 1e6:.0f} MB")

print("\n=== 5. 按年份分布 ===")
for row in q("SELECT YEAR(published_at) AS y, COUNT(*) AS n FROM kb_document "
             "GROUP BY y ORDER BY y"):
    print(f"    {row['y']}: {row['n']:>6} 篇")
