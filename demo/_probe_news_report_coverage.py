"""探针：现有库里的「新闻」与「研报」到底是什么关系（只读）

要回答的问题：
  1. `trade_stock_news` 里装的是**只有新闻**，还是**新闻 + 研报 + 公告**混装？
  2. 研报采集的结果落在哪儿？`trade_report_consensus` 到底有没有**正文**？
  3. 全库还有没有别的表装着研报/公告类长文本？

**只读**：只查 information_schema 与 SELECT，不改任何数据。
用法：.venv/Scripts/python.exe demo/_probe_news_report_coverage.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.local_db import get_db  # noqa: E402

TEXT_TYPES = ("text", "mediumtext", "longtext", "tinytext")
NAME_PATTERNS = ("%news%", "%report%", "%research%", "%announce%",
                 "%notice%", "%knowledge%", "%research%", "%yb%")


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def text_columns(db) -> None:
    section("1. 相关表里所有「可能装长文本」的列")
    cond = " OR ".join(["TABLE_NAME LIKE %s"] * len(NAME_PATTERNS))
    sql = (f"SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH AS maxlen "
           f"FROM information_schema.COLUMNS "
           f"WHERE TABLE_SCHEMA = DATABASE() AND ({cond}) "
           f"ORDER BY TABLE_NAME, ORDINAL_POSITION")
    try:
        rows = db.execute(sql, NAME_PATTERNS)
    except Exception as e:  # noqa: BLE001
        print(f"  查询失败: {type(e).__name__}: {e}")
        return
    if not rows:
        print("  （无匹配表）")
        return
    cur = None
    for r in rows:
        if r["TABLE_NAME"] != cur:
            cur = r["TABLE_NAME"]
            print(f"\n  ▸ {cur}")
        mark = "★长文本" if str(r["DATA_TYPE"]).lower() in TEXT_TYPES else ""
        print(f"      {r['COLUMN_NAME']:28} {r['DATA_TYPE']:12} "
              f"maxlen={r['maxlen']} {mark}")


def news_breakdown(db) -> None:
    section("2. trade_stock_news 的构成（按各候选分类列分组）")
    # 注意：SHOW COLUMNS 返回的键是 Field/Type（information_schema 才是 COLUMN_NAME/DATA_TYPE）
    cols = {r["Field"] for r in db.execute("SHOW COLUMNS FROM trade_stock_news")}
    print(f"  列: {sorted(cols)}")
    candidates = [c for c in ("news_type", "source", "category", "type",
                              "source_type", "kind", "data_type") if c in cols]
    print(f"  候选分类列: {candidates or '（无）'}")

    total = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CHAR_LENGTH(content)),0) AS chars "
        "FROM trade_stock_news")[0]
    print(f"\n  总计: {total['n']:,} 行 / content {int(total['chars']):,} 字符")

    for col in candidates:
        print(f"\n  -- GROUP BY {col} --")
        try:
            rows = db.execute(
                f"SELECT {col} AS v, COUNT(*) AS n, "
                f"COALESCE(SUM(CHAR_LENGTH(content)),0) AS chars, "
                f"COALESCE(SUM(CHAR_LENGTH(COALESCE(summary,''))),0) AS sum_chars "
                f"FROM trade_stock_news GROUP BY {col} ORDER BY n DESC LIMIT 25")
            for r in rows:
                print(f"     {str(r['v'])[:28]:30} rows={r['n']:>7,}  "
                      f"content={int(r['chars']):>12,}  summary={int(r['sum_chars']):>12,}")
        except Exception as e:  # noqa: BLE001
            print(f"     ERR {type(e).__name__}: {e}")


def source_url_breakdown(db) -> None:
    section("3. trade_stock_news 的域名分布（看新闻源 vs 研报源）")
    try:
        rows = db.execute(
            "SELECT SUBSTRING_INDEX(SUBSTRING_INDEX(SUBSTRING_INDEX(source_url,'/',3),'/',-1),"
            "'?',1) AS host, COUNT(*) AS n "
            "FROM trade_stock_news GROUP BY host ORDER BY n DESC LIMIT 30")
        for r in rows:
            print(f"     {str(r['host'])[:46]:48} {r['n']:>7,}")
    except Exception as e:  # noqa: BLE001
        print(f"  ERR {type(e).__name__}: {e}")


def report_tables(db) -> None:
    section("4. 研报相关表：结构 + 能否装正文 + 有没有数据")
    for table in ("trade_report_consensus", "trade_report", "trade_research",
                  "trade_report_text"):
        try:
            cols = db.execute(f"SHOW COLUMNS FROM {table}")
        except Exception:  # noqa: BLE001
            continue
        print(f"\n  ▸ {table}")
        for c in cols:
            mark = "★长文本" if str(c["Type"]).lower().startswith(
                ("text", "mediumtext", "longtext")) else ""
            print(f"      {c['Field']:26} {c['Type']:18} {mark}")
        try:
            n = db.execute(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]
            print(f"      行数 = {n:,}")
            text_cols = [c["Field"] for c in cols
                         if str(c["Type"]).lower().startswith(("text", "mediumtext", "longtext"))]
            if not text_cols:
                print("      ⚠️ **该表没有任何长文本列** → 装不下研报正文")
            else:
                for tc in text_cols:
                    r = db.execute(
                        f"SELECT COUNT(*) AS n, COALESCE(SUM(CHAR_LENGTH({tc})),0) AS chars "
                        f"FROM {table} WHERE {tc} IS NOT NULL AND {tc} <> ''")[0]
                    print(f"      {tc}: 非空 {r['n']:,} 行 / {int(r['chars']):,} 字符")
        except Exception as e:  # noqa: BLE001
            print(f"      行数查询失败: {type(e).__name__}: {e}")


def sample_rows(db) -> None:
    section("5. 抽样：确认 news 表里到底有没有研报内容")
    try:
        rows = db.execute(
            "SELECT id, stock_code, title, news_type, source_url, "
            "CHAR_LENGTH(content) AS clen, published_at "
            "FROM trade_stock_news ORDER BY id DESC LIMIT 8")
        for r in rows:
            print(f"  [{r['news_type']}] {str(r['title'])[:40]}")
            print(f"      code={r['stock_code']} content_len={r['clen']} "
                  f"at={r['published_at']}")
            print(f"      url={str(r['source_url'])[:90]}")
    except Exception as e:  # noqa: BLE001
        print(f"  ERR {type(e).__name__}: {e}")

    print("\n  -- 标题里含「研报/评级/目标价/买入」等研报特征词的行数 --")
    for kw in ("研报", "评级", "目标价", "买入", "增持", "首次覆盖", "深度报告"):
        try:
            n = db.execute(
                "SELECT COUNT(*) AS n FROM trade_stock_news WHERE title LIKE %s",
                (f"%{kw}%",))[0]["n"]
            print(f"     title LIKE '%{kw}%': {n:,}")
        except Exception as e:  # noqa: BLE001
            print(f"     '{kw}' ERR {type(e).__name__}")


def length_distribution(db) -> None:
    section("6. 文本长度分布（决定 chunk 数与向量存储，别用均值代替分布）")
    for col in ("content", "summary"):
        print(f"\n  -- {col} 长度分桶（非空行）--")
        buckets = [(0, 50), (50, 100), (100, 200), (200, 500),
                   (500, 1000), (1000, 3000), (3000, 65535)]
        for lo, hi in buckets:
            r = db.execute(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(CHAR_LENGTH({col})),0) AS chars "
                f"FROM trade_stock_news "
                f"WHERE {col} IS NOT NULL AND {col} <> '' "
                f"AND CHAR_LENGTH({col}) >= %s AND CHAR_LENGTH({col}) < %s",
                (lo, hi))[0]
            print(f"     {lo:>5}~{hi:<6} 字: {r['n']:>7,} 行  "
                  f"合计 {int(r['chars']):>11,} 字符")
        r = db.execute(
            f"SELECT MAX(CHAR_LENGTH({col})) AS mx, AVG(CHAR_LENGTH({col})) AS av "
            f"FROM trade_stock_news WHERE {col} IS NOT NULL AND {col} <> ''")[0]
        print(f"     最长 {r['mx']} 字；平均 {float(r['av']):.1f} 字")

    print("\n  -- 按 spec 89 的 chunk 规则（800 字/15% 重叠）反推 chunk 数 --")
    for lo, label in ((0, "全部非空"), (200, "≥200 字"), (500, "≥500 字")):
        r = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CHAR_LENGTH(content)),0) AS chars "
            "FROM trade_stock_news WHERE content IS NOT NULL AND content <> '' "
            "AND CHAR_LENGTH(content) >= %s", (lo,))[0]
        chars = int(r["chars"])
        # 每行单独 chunk：行内步长 680；每行至少 1 个 chunk
        approx = max(r["n"], chars // 680)
        print(f"     {label:10} {r['n']:>7,} 行 / {chars:>11,} 字符 "
              f"→ 约 {approx:>7,} chunk；1024 维存储约 {approx * 1024 * 4 / 1e6:>6.0f} MB")


def dedupe_potential(db) -> None:
    section("7. 去重空间（快讯里重复极多，直接决定向量存储与索引时间）")
    r = db.execute(
        "SELECT COUNT(*) AS total, COUNT(DISTINCT content) AS d_content, "
        "COUNT(DISTINCT summary) AS d_summary, COUNT(DISTINCT title) AS d_title "
        "FROM trade_stock_news")[0]
    print(f"  总行数            {r['total']:,}")
    print(f"  DISTINCT content  {r['d_content']:,}"
          f"  → 去重后剩 {r['d_content'] / max(r['total'], 1) * 100:.1f}%")
    print(f"  DISTINCT summary  {r['d_summary']:,}"
          f"  → 去重后剩 {r['d_summary'] / max(r['total'], 1) * 100:.1f}%")
    print(f"  DISTINCT title    {r['d_title']:,}"
          f"  → 去重后剩 {r['d_title'] / max(r['total'], 1) * 100:.1f}%")
    imp = db.execute(
        "SELECT COUNT(*) AS n, COUNT(DISTINCT content) AS d FROM trade_stock_news "
        "WHERE is_important = 1")[0]
    print(f"\n  is_important=1: {imp['n']:,} 行（DISTINCT content {imp['d']:,}）")


def report_urls(db) -> None:
    section("8. 研报元数据的可抓性输入（这是 Gate G3-A 路线 A 的输入）")
    try:
        r = db.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN url IS NOT NULL AND url <> '' THEN 1 ELSE 0 END) AS has_url, "
            "COUNT(DISTINCT broker) AS brokers, "
            "COUNT(DISTINCT stock_code) AS stocks, "
            "MIN(report_date) AS d0, MAX(report_date) AS d1 "
            "FROM trade_report_consensus")[0]
        print(f"  总行数 = {r['total']:,}；有 url 的 = {r['has_url']:,}"
              f"（{r['has_url'] / max(r['total'], 1) * 100:.1f}%）")
        print(f"  机构 {r['brokers']} 家 / 覆盖 {r['stocks']:,} 只；"
              f"报告期 {r['d0']} ~ {r['d1']}")
    except Exception as e:  # noqa: BLE001
        print(f"  ERR {type(e).__name__}: {e}")
        return

    print("\n  -- url 的域名分布（决定路线 A 要抓哪家）--")
    try:
        rows = db.execute(
            "SELECT SUBSTRING_INDEX(SUBSTRING_INDEX(url,'/',3),'/',-1) AS host, "
            "COUNT(*) AS n FROM trade_report_consensus "
            "WHERE url IS NOT NULL AND url <> '' GROUP BY host ORDER BY n DESC LIMIT 10")
        for r in rows:
            print(f"     {str(r['host'])[:40]:42} {r['n']:>7,}")
    except Exception as e:  # noqa: BLE001
        print(f"     ERR {type(e).__name__}: {e}")

    print("\n  -- 抽样 5 条完整 url（供路线 A 探针使用）--")
    try:
        rows = db.execute(
            "SELECT stock_code, broker, rating, report_date, title, url "
            "FROM trade_report_consensus WHERE url IS NOT NULL AND url <> '' "
            "ORDER BY report_date DESC LIMIT 5")
        for r in rows:
            print(f"     [{r['report_date']}] {r['broker']} {r['rating']} "
                  f"{str(r['stock_code'])}")
            print(f"        {str(r['title'])[:60]}")
            print(f"        {r['url']}")
    except Exception as e:  # noqa: BLE001
        print(f"     ERR {type(e).__name__}: {e}")


def main() -> int:
    db = get_db("live")
    text_columns(db)
    news_breakdown(db)
    source_url_breakdown(db)
    report_tables(db)
    sample_rows(db)
    length_distribution(db)
    dedupe_potential(db)
    report_urls(db)
    print("\n（全部只读探测，未改动数据库）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
