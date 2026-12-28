"""RAG 引入可行性证据探针（一次性诊断，结论见对话/report）

回答四个问题，全部只读（不改库、不建索引）：
  1. 候选语料有哪些、各自体量多大？        → 该对什么做 RAG
  2. LLM 网关支不支持 /embeddings？          → 能不能做向量 RAG
  3. news 全文检索能力实况？                → 现状离 RAG 差几步
  4. Agent 现有工具是否已有检索能力？        → 缺的是哪一块

用法：.venv/Scripts/python demo/probe_rag_feasibility.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ── 1. 候选语料体量 ────────────────────────────────────────────────

TABLES = ["trade_stock_news", "agent_knowledge", "plan_reviews", "review_stock_daily",
          "trade_report_consensus", "trade_signal_review", "trade_calendar_catalyst",
          "trade_stock_financial", "trade_plan"]

TEXT_COLS = [
    ("trade_stock_news", "content"),
    ("trade_stock_news", "summary"),
    ("agent_knowledge", "content"),
    ("plan_reviews", "summary"),
    ("review_stock_daily", "narrative"),
    ("trade_calendar_catalyst", "impact"),
]


def corpus(db) -> None:
    print("=== 1. 候选语料：行数 + 可检索文本量 ===")
    for t in TABLES:
        try:
            n = db.execute(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
        except Exception as e:  # noqa: BLE001
            n = f"ERR {type(e).__name__}"
        print(f"  {t:26} rows={n}")

    print("\n  -- 文本字符数 --")
    for table, col in TEXT_COLS:
        try:
            r = db.execute(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(CHAR_LENGTH({col})),0) AS chars "
                f"FROM {table} WHERE {col} IS NOT NULL AND {col} <> ''")[0]
            print(f"  {table}.{col:16} rows={r['n']:<8} chars={int(r['chars']):,}")
        except Exception as e:  # noqa: BLE001
            print(f"  {table}.{col:16} ERR {type(e).__name__}: {e}")

    # 元数据覆盖度（能否当 RAG 过滤键）
    print("\n  -- news 元数据覆盖度（RAG 过滤键候选）--")
    n_all = db.execute("SELECT COUNT(*) AS n FROM trade_stock_news")[0]["n"] or 1
    for label, cond in [
        ("summary 非空", "summary IS NOT NULL AND summary <> ''"),
        ("sentiment 已标注", "sentiment IS NOT NULL AND sentiment <> ''"),
        ("sector_code 非空", "sector_code IS NOT NULL AND sector_code <> ''"),
        ("related_stocks 非空", "related_stocks IS NOT NULL AND related_stocks NOT IN ('','[]')"),
        ("related_sectors 非空", "related_sectors IS NOT NULL AND related_sectors NOT IN ('','[]')"),
        ("is_important=1", "is_important = 1"),
    ]:
        n = db.execute(f"SELECT COUNT(*) AS n FROM trade_stock_news WHERE {cond}")[0]["n"]
        print(f"    {label:22} {n:>7} / {n_all}  ({n / n_all * 100:.1f}%)")

    r = db.execute("SELECT MIN(published_at) AS a, MAX(published_at) AS b, "
                   "COUNT(DISTINCT stock_code) AS s FROM trade_stock_news")[0]
    print(f"\n  news 时间跨度 {r['a']} ~ {r['b']}，覆盖 {r['s']} 只股票")


# ── 2. embedding 端点可用性 ───────────────────────────────────────

def embeddings() -> None:
    print("\n=== 2. LLM 网关 embedding 能力 ===")
    import httpx
    import yaml

    cfg = (yaml.safe_load((ROOT / "client" / "settings.yaml").read_text(encoding="utf-8"))
           or {}).get("model", {})
    base = str(cfg.get("base_url", "")).rstrip("/")
    headers = {"Authorization": f"Bearer {cfg.get('api_key', '')}",
               "Content-Type": "application/json"}
    print(f"  base_url = {base}")
    try:
        r = httpx.get(f"{base}/models", headers=headers, timeout=30)
        ids = [m["id"] for m in r.json().get("data", [])]
        emb = [i for i in ids if "embed" in i.lower()]
        print(f"  /models 可用模型 {len(ids)} 个；名称含 embed 的: {emb or '（无）'}")
    except Exception as e:  # noqa: BLE001
        print(f"  /models ERR {type(e).__name__}: {e}")
    for payload in ({"model": cfg.get("model_name", ""), "input": "测试"},
                    {"model": "text-embedding-3-small", "input": "测试"}):
        try:
            r = httpx.post(f"{base}/embeddings", headers=headers, json=payload, timeout=30)
            print(f"  POST /embeddings ({payload['model']}) → status={r.status_code}")
        except Exception as e:  # noqa: BLE001
            print(f"  POST /embeddings ERR {type(e).__name__}: {e}")


# ── 3. 现有全文检索实况 ───────────────────────────────────────────

def fts(db) -> None:
    print("\n=== 3. news 全文检索实况 ===")
    idx = db.execute("SHOW INDEX FROM trade_stock_news")
    print("  实际索引：")
    for r in idx:
        print(f"    {r['Key_name']:24} col={r['Column_name']:14} type={r['Index_type']}")
    has_ft = any(str(r["Index_type"]).upper() == "FULLTEXT" for r in idx)
    print(f"  → ft_news 是否存在: {has_ft}"
          f"{'（QTrader.sql 有声明，但 live 表未建）' if not has_ft else ''}")

    rows = db.execute("SELECT PLUGIN_NAME FROM information_schema.PLUGINS")
    print(f"  → ngram 解析器: {'ngram' in [r['PLUGIN_NAME'] for r in rows]}")

    print("  现有 LIKE 路径耗时（LIMIT 20，热缓存）：")
    for kw in ("固态电池", "白酒"):
        t0 = time.time()
        db.execute("SELECT id FROM trade_stock_news WHERE title LIKE %s OR content LIKE %s "
                   "OR summary LIKE %s LIMIT 20", (f"%{kw}%", f"%{kw}%", f"%{kw}%"))
        print(f"    LIKE '{kw}': {time.time() - t0:.2f}s")


# ── 4. Agent 工具清单 ─────────────────────────────────────────────

def tools() -> None:
    print("\n=== 4. Agent 现有 Action（是否已有检索工具）===")
    import importlib

    from client.tools.action_manager import ActionManager

    mgr = ActionManager()
    for m in ["market_tools", "trade_tools", "strategy_tools", "stock_file_tools",
              "search_tool", "diagnostic_tools"]:
        try:
            fn = getattr(importlib.import_module(f"client.tools.{m}"), "register", None)
            if callable(fn):
                fn(mgr)
        except Exception as e:  # noqa: BLE001
            print(f"  [FAIL] {m}: {type(e).__name__}: {e}")

    names = sorted(mgr.names())
    print(f"  共 {len(names)} 个 Action")
    kw = ("search", "query", "news", "knowledge", "memory", "find", "similar")
    hits = [n for n in names if any(k in n.lower() for k in kw)]
    print(f"  检索/搜索相关: {hits}")
    print("  说明：get_stock_news 仅按 code 分页；get_news_sentiment 是情绪聚合；"
          "web_search 是站外；无跨股主题文本检索。")


def main() -> None:
    from client.services.local_db import get_db

    db = get_db("live")
    corpus(db)
    embeddings()
    fts(db)
    tools()
    print("\n（全部为只读探测，未改动数据库）")


if __name__ == "__main__":
    main()
