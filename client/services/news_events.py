"""新闻事件抽取与个股情绪聚合（spec 56）

`trade_stock_news` 有 149,920 条 / 6,480 只，但只有"一条新闻一条情绪"，且实测
**仅约 24% 的新闻有明显情绪**（neutral 114k / positive 23k / negative 13k）。
本模块补两件事：

  1. **规则化事件抽取**（`extract_events`）：回购/减持/中标/立案… 结构化 + 金额/比例，
     **不调用 LLM** —— 可测、零成本、可解释（输出命中原文 `evidence`）；
  2. **个股/窗口聚合**（`stock_sentiment` / `sentiment_ranking`）：把散落的新闻变成
     "这只票最近 7 天情绪如何、有哪些事件"，并**如实暴露 LLM 覆盖率**（`analyzed_ratio`
     + `basis`），不假装每条新闻都被分析过。

用法:
    from client.services.news_events import extract_events, stock_sentiment, sentiment_ranking
    extract_events("公司拟回购不超过 3.5亿元股份")
    stock_sentiment("600519.SH", days=7)
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# 事件表：(规范 type, 中文 label, 方向, 关键词元组)
EVENT_RULES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # ── 利好 ──
    ("earnings_up", "业绩预增", "positive", ("业绩预增", "净利润增长", "净利增长", "扭亏为盈", "扭亏")),
    ("buyback", "股份回购", "positive", ("回购", "拟回购")),
    ("increase_holding", "股东增持", "positive", ("增持", "拟增持")),
    ("win_bid", "中标", "positive", ("中标", "成交公告")),
    ("contract", "签订合同", "positive", ("签订", "签署", "合同", "订单")),
    ("approval", "获批", "positive", ("获批", "批准", "注册批件", "获得批文")),
    ("dividend", "分红派息", "positive", ("分红", "派息", "高送转")),
    ("restructure", "并购重组", "positive", ("重组", "并购", "收购")),
    ("cooperation", "战略合作", "positive", ("战略合作", "合作框架")),
    # 实测补充：最近的非中性新闻大量是"XX在YY的H股好仓比例上升/下降"这类**股权变动**
    # （外资行披露），原词表完全漏召 → 单独成类
    ("stake_up", "股权增持", "positive", ("好仓比例上升", "持股比例上升", "举牌", "增持至")),
    # ── 利空 ──
    ("earnings_down", "业绩预亏", "negative", ("业绩预亏", "净利润下降", "净利下降", "亏损", "预减")),
    ("reduce_holding", "股东减持", "negative", ("减持", "拟减持", "清仓式减持")),
    ("stake_down", "股权减持", "negative", ("好仓比例下降", "持股比例下降", "淡仓比例上升")),
    ("pledge", "股权质押", "negative", ("质押", "补充质押")),
    ("lawsuit", "诉讼仲裁", "negative", ("诉讼", "仲裁")),
    ("penalty", "行政处罚", "negative", ("处罚", "罚款", "警示函")),
    ("violation", "违规立案", "negative", ("违规", "立案", "被调查", "涉嫌")),
    ("inquiry", "问询关注", "negative", ("问询", "关注函", "监管函")),
    ("delisting_risk", "退市风险", "negative", ("退市风险", "暂停上市", "终止上市")),
    ("goodwill", "商誉减值", "negative", ("商誉减值", "计提减值", "资产减值")),
    ("unlock", "限售解禁", "negative", ("解禁", "限售股上市")),
    ("suspension", "停牌", "negative", ("停牌", "临时停盘")),
    ("terminate", "终止事项", "negative", ("终止", "取消", "撤回")),
)

# 金额（万元/亿元 → 亿元）与百分比
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(亿元|亿|万元|万)")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")

MIN_ANALYZED = 3          # 少于该条数的 LLM 分析行 → 退回规则事件口径
LABEL_HIGH = 0.3
LABEL_LOW = 0.1
TOP_EVENTS = 5


# ── 1. 事件抽取（纯函数） ──────────────────────────────────────────


def extract_events(text: Optional[str]) -> list[dict[str, Any]]:
    """从文本抽取结构化事件（spec 56 §2.1）——纯函数，不触库、不抛"""
    if not text:
        return []
    s = str(text)

    amount = None
    m = _AMOUNT_RE.search(s)
    if m:
        val = float(m.group(1))
        amount = round(val / 10000, 4) if m.group(2) in ("万元", "万") else round(val, 4)
    pct = None
    mp = _PCT_RE.search(s)
    if mp:
        pct = float(mp.group(1))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for etype, label, direction, words in EVENT_RULES:
        if etype in seen:
            continue
        for w in words:
            idx = s.find(w)
            if idx < 0:
                continue
            seen.add(etype)
            out.append({
                "type": etype, "label": label, "direction": direction,
                "evidence": s[max(0, idx - 6): idx + len(w) + 8],
                "numbers": {k: v for k, v in (("amount_yi", amount), ("pct", pct))
                            if v is not None},
            })
            break
    return out


# ── 2. 个股情绪聚合 ────────────────────────────────────────────────


def _rows_for(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list(rows or [])


def _window_start(days: int) -> datetime:
    return datetime.now() - timedelta(days=max(int(days), 1))


def _label_of(score: float) -> str:
    if score >= LABEL_HIGH:
        return "bullish"
    if score >= LABEL_LOW:
        return "slightly_bullish"
    if score <= -LABEL_HIGH:
        return "bearish"
    if score <= -LABEL_LOW:
        return "slightly_bearish"
    return "neutral"


def stock_sentiment(code: str, days: int = 7,
                    query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                    ) -> dict[str, Any]:
    """个股情绪聚合（spec 56 §2.1）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    start = _window_start(days)
    try:
        rows = _rows_for(query_fn(
            "SELECT stock_code, stock_name, title, summary, sentiment, sentiment_score, "
            "is_important, published_at FROM trade_stock_news "
            "WHERE stock_code = %s AND published_at >= %s ORDER BY published_at DESC",
            (code, start)))
    except Exception as e:  # noqa: BLE001 — 查询失败如实返回而非抛
        logger.warning("[NEWS] 情绪聚合查询失败 %s: %s", code, e)
        return {"stock_code": code, "error": str(e)}

    return _aggregate(code, rows, days, str(start.date()))


def _aggregate(code: str, rows: list[dict[str, Any]], days: int,
               window_start: str) -> dict[str, Any]:
    name = ""
    pos = neg = neu = analyzed = important = 0
    scores: list[float] = []
    event_counts: dict[str, int] = {}
    events_by_dir = {"positive": 0, "negative": 0}
    top: list[dict[str, Any]] = []

    for r in rows:
        name = name or str(r.get("stock_name") or "")
        s = str(r.get("sentiment") or "neutral")
        if s == "positive":
            pos += 1
        elif s == "negative":
            neg += 1
        else:
            neu += 1
        if r.get("sentiment_score") is not None:
            analyzed += 1
            try:
                scores.append(float(r["sentiment_score"]))
            except (TypeError, ValueError):
                pass
        if int(r.get("is_important") or 0) == 1:
            important += 1

        text = f"{r.get('title') or ''} {r.get('summary') or ''}"
        for ev in extract_events(text):
            event_counts[ev["type"]] = event_counts.get(ev["type"], 0) + 1
            events_by_dir[ev["direction"]] += 1
            if len(top) < TOP_EVENTS:
                top.append({"type": ev["type"], "label": ev["label"],
                            "direction": ev["direction"], "evidence": ev["evidence"],
                            "title": str(r.get("title") or "")[:80],
                            "published_at": str(r.get("published_at") or "")})

    total = len(rows)
    analyzed_ratio = round(analyzed / total, 4) if total else 0.0
    total_events = events_by_dir["positive"] + events_by_dir["negative"]

    # basis 三态：诚实标注分数来自"LLM 已分析行"还是"规则事件"
    if analyzed >= MIN_ANALYZED:
        score, basis = round(sum(scores) / len(scores), 4), "llm_analyzed"
    elif total_events > 0:
        score = round((events_by_dir["positive"] - events_by_dir["negative"]) / total_events, 4)
        basis = "rule_events"
    else:
        score, basis = 0.0, "insufficient_data"

    return {
        "stock_code": code, "stock_name": name, "days": days,
        "window_start": window_start,
        "latest_publication": max((str(r["published_at"]) for r in rows if r.get("published_at")), default=None),
        "news_count": total, "positive": pos, "negative": neg, "neutral": neu,
        "analyzed": analyzed, "analyzed_ratio": analyzed_ratio,
        "important": important,
        "avg_score": round(sum(scores) / len(scores), 4) if scores else None,
        "score": score, "basis": basis, "label": _label_of(score),
        "event_counts": event_counts, "events_by_direction": events_by_dir,
        "top_events": top,
        "note": ("score 来自 LLM 已分析行（basis=llm_analyzed）或规则事件方向比"
                 "（basis=rule_events）；实测全库仅约 24% 新闻有明显情绪，"
                 "analyzed_ratio 即为该窗口的真实覆盖率"),
    }


# ── 3. 榜单 ────────────────────────────────────────────────────────


def sentiment_ranking(days: int = 7, top_n: int = 10, min_news: int = 3,
                      query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                      ) -> dict[str, Any]:
    """全市场情绪榜单（spec 56 §2.1）——`min_news` 门槛防"一条新闻定生死" """
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    start = _window_start(days)
    try:
        rows = _rows_for(query_fn(
            "SELECT stock_code, stock_name, title, summary, sentiment, sentiment_score, "
            "is_important, published_at FROM trade_stock_news "
            "WHERE published_at >= %s", (start,)))
    except Exception as e:  # noqa: BLE001
        logger.warning("[NEWS] 榜单查询失败: %s", e)
        return {"error": str(e), "days": days}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(str(r.get("stock_code") or ""), []).append(r)

    items: list[dict[str, Any]] = []
    skipped = 0
    for code, rs in grouped.items():
        if not code:
            continue
        if len(rs) < max(int(min_news), 1):
            skipped += 1
            continue
        agg = _aggregate(code, rs, days, str(start.date()))
        items.append({"stock_code": code, "stock_name": agg["stock_name"],
                      "score": agg["score"], "label": agg["label"], "basis": agg["basis"],
                      "news_count": agg["news_count"], "analyzed_ratio": agg["analyzed_ratio"],
                      "event_counts": agg["event_counts"]})
    items.sort(key=lambda x: -x["score"])
    n = max(int(top_n), 1)
    return {
        "days": days, "min_news": int(min_news), "counted": len(items), "skipped": skipped,
        "latest_publication": max((str(r["published_at"]) for r in rows if r.get("published_at")), default=None),
        "bullish": items[:n], "bearish": items[-n:][::-1],
        "note": f"只统计窗口内新闻数 ≥ {int(min_news)} 的股票；skipped 即为被门槛排除的股票数",
    }


def stock_events(code: str, days: int = 7,
                 query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                 ) -> dict[str, Any]:
    """个股事件列表（抽自窗口内新闻的标题+摘要）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    start = _window_start(days)
    try:
        rows = _rows_for(query_fn(
            "SELECT title, summary, published_at, is_important FROM trade_stock_news "
            "WHERE stock_code = %s AND published_at >= %s ORDER BY published_at DESC",
            (code, start)))
    except Exception as e:  # noqa: BLE001
        return {"stock_code": code, "error": str(e)}

    out: list[dict[str, Any]] = []
    for r in rows or []:
        for ev in extract_events(f"{r.get('title') or ''} {r.get('summary') or ''}"):
            out.append({**ev, "title": str(r.get("title") or "")[:100],
                        "published_at": str(r.get("published_at") or ""),
                        "is_important": int(r.get("is_important") or 0)})
    counts: dict[str, int] = {}
    for e in out:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    return {"stock_code": code, "days": days, "window_start": str(start.date()),
            "latest_publication": max((str(r["published_at"]) for r in rows if r.get("published_at")), default=None),
            "events": out[:50], "count": len(out), "event_counts": counts,
            "note": "规则抽取（EVENT_RULES），evidence 为命中原文片段，可人工核对"}
