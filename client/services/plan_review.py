"""按确认版本复盘当日的交易计划，区分价格证据与已记录提醒。"""
from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from datetime import date as Day, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Optional

from pymysql.err import OperationalError

from client.infra import execution_evidence as observe
from client.services.db_pool import execute_query, get_connection
from client.services.plan_conditions import confirmed_conditions, positive_decimal, price_matches
from client.services.plan_monitor import TRADING_SESSIONS, _BEIJING, ensure_alert_schema
from client.services.trade_plan import ensure_plan_schema, plan_now

logger = logging.getLogger(__name__)
CONTEXT_LIMIT = 5
SUMMARY_MAX_CHARS = 60
VERDICT_LABEL = {"triggered": "触及", "deviation": "偏离",
                 "not_triggered": "未触及", "no_data": "证据不足或需核查"}
MINUTE = timedelta(minutes=1)
Query = Callable[..., list[dict[str, Any]]]
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False


def _window(version: dict[str, Any], day: Day) -> list[tuple[datetime, datetime]]:
    """只取确认区间与当日连续交易段的交集。"""
    return [(start, end) for morning, close in TRADING_SESSIONS
            if (start := max(datetime.combine(day, morning), version["confirmed_at"]))
            < (end := min(datetime.combine(day, close), version["effective_until"]))]


def _minute_ranges(intervals: list[tuple[datetime, datetime]]) -> tuple[set[datetime], bool]:
    """生成完全落入有效区间的分钟结束标签，并标记边界是否为整分钟。"""
    expected: set[datetime] = set()
    aligned = True
    for start, end in intervals:
        cursor = start.replace(second=0, microsecond=0)
        if start != cursor:
            cursor += MINUTE
        aligned &= start.second == start.microsecond == end.second == end.microsecond == 0
        cursor += MINUTE
        while cursor <= end:
            expected.add(cursor)
            cursor += MINUTE
    return expected, aligned


def _minute_evidence(rows: list[dict[str, Any]], expected: set[datetime]) -> dict[datetime, tuple[Decimal, Decimal]]:
    """只使用通达信原始分钟文件内有真实成交的价量行。"""
    result = {}
    for row in rows:
        end = row["trade_time"]
        if end not in expected or row["data_source"] != "tdx":
            continue
        high, low, op, close = (positive_decimal(row.get(f"{key}_price"))
                                for key in ("high", "low", "open", "close"))
        if (high is not None and low is not None and op is not None and close is not None
                and low <= op <= high and low <= close <= high
                and positive_decimal(row["volume"]) and positive_decimal(row["amount"])):
            result[end] = (high, low)
    return result


def _quote_hit(quotes: list[dict[str, Any]], intervals: list[tuple[datetime, datetime]],
               direction: str, threshold: Decimal) -> dict[str, Any] | None:
    """从归档报价找实际触达证据，不推断推送是否送达。"""
    for quote in quotes:
        stamp = datetime.fromisoformat(quote["as_of"])
        if stamp.tzinfo is None or quote["source"] != "qmt_shared":
            continue
        local = stamp.astimezone(_BEIJING).replace(tzinfo=None)
        price = positive_decimal(quote["price"])
        if (any(start <= local < end for start, end in intervals)
                and price is not None and price_matches(direction, price, threshold)):
            return {"kind": "quote", **quote}
    return None


def review_plan(version: dict[str, Any], day: Day, bars: list[dict[str, Any]],
                alerts: list[dict[str, Any]]) -> dict[str, Any]:
    """为一个曾生效的版本生成逐条件复盘；历史文本没有可执行语义。"""
    body = json.loads(version["body"])
    conditions = confirmed_conditions(body.get("plan_json"))
    intervals = _window(version, day)
    expected, aligned = _minute_ranges(intervals)
    tick = positive_decimal(body.get("price_tick"))
    evidence = _minute_evidence(bars, expected) if tick and tick % Decimal("0.0001") == 0 else {}
    complete = bool(expected) and aligned and expected == evidence.keys()
    items = []
    for group, condition in conditions or []:
        item = {**condition, "group": group, "evidence": None}
        if item["kind"] == "manual_check":
            item["result"] = "manual_check"
        else:
            direction = condition["direction"]
            threshold = Decimal(condition["price"])
            for end, (high, low) in sorted(evidence.items()):
                price = high if direction == "at_or_above" else low
                if price_matches(direction, price, threshold):
                    item["evidence"] = {"kind": "minute", "source": "tdx", "end_at": end.isoformat(),
                                        "price": format(price, "f")}
                    break
            if item["evidence"] is None:
                quotes = [q for alert in alerts if alert["condition_id"] == condition["condition_id"]
                          for q in alert["quotes"]]
                item["evidence"] = _quote_hit(quotes, intervals, direction, threshold)
            item["result"] = ("touched" if item["evidence"] else
                              "not_touched" if complete else "insufficient_data")
        items.append(item)
    return {"plan_version_id": version["id"], "origin_trace_id": version["trace_id"],
            "stock_name": body.get("stock_name", ""), "legacy": conditions is None,
            "confirmed_at": version["confirmed_at"].isoformat(), "effective_until": version["effective_until"].isoformat(),
            "minute_coverage": {"available": len(evidence), "expected": len(expected), "complete": complete},
            "conditions": items, "recorded_alerts": alerts}


def _summary(day: str, code: str, versions: list[dict[str, Any]]) -> dict[str, Any]:
    name = versions[-1]["stock_name"]
    results = [item["result"] for v in versions for item in v["conditions"]]
    if "touched" in results:
        verdict = "triggered"
        action = "核对触及条件"
    elif results and all(r == "not_touched" for r in results) and not any(v["legacy"] for v in versions):
        verdict = "not_triggered"
        action = "维持观察"
    else:
        verdict = "no_data"
        action = "查看证据或人工核查"
    labels = {"touched": "已触及", "not_touched": "未触及",
              "insufficient_data": "证据不足", "manual_check": "需人工核查"}
    detail = "、".join(f"{label} {results.count(key)} 条" for key, label in labels.items() if key in results)
    if any(v["legacy"] for v in versions):
        detail = "、".join(filter(None, [detail, "旧计划无结构化条件"]))
    if not detail:
        detail = "无可复盘条件"
    return {"review_date": day, "stock_code": code, "stock_name": name, "verdict": verdict,
            "summary": f"{code} {name}：{detail}", "suggested_action": action, "reasons_json": "[]",
            "versions": versions}


def _ensure_review_schema() -> None:
    """为新规则补齐独立写入键，旧记录保持原样。"""
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW COLUMNS FROM plan_reviews")
                columns = {row[0] for row in cur.fetchall()}
                for name, definition in (("versioned_key", "VARCHAR(48) DEFAULT NULL UNIQUE"),
                                         ("versions_json", "JSON DEFAULT NULL")):
                    if name not in columns:
                        try:
                            cur.execute(f"ALTER TABLE plan_reviews ADD COLUMN {name} {definition}")
                        except OperationalError as exc:
                            if exc.args[0] != 1060:
                                raise
            conn.commit()
            _SCHEMA_READY = True
        finally:
            conn.close()


def review_day(date: Optional[str] = None, query_fn: Optional[Query] = None,
               save: bool = True) -> dict[str, Any]:
    """按当日实际生效区间复盘，不用当前持仓过滤历史。"""
    q = query_fn or execute_query
    if date is None:
        rows = q("SELECT MAX(trade_date) AS d FROM trade_stock_daily WHERE data_source='tdx'")
        date = str(rows[0]["d"]) if rows and rows[0].get("d") else None
    if not date:
        return {"error": "找不到复盘交易日（trade_stock_daily 为空）"}
    day = Day.fromisoformat(date)
    open_at = datetime.combine(day, TRADING_SESSIONS[0][0])
    close_at = datetime.combine(day, TRADING_SESSIONS[-1][1])
    if plan_now() < close_at:
        return {"error": "该交易日尚未收盘，不能生成盘后复盘", "date": date}
    if query_fn is None:
        ensure_plan_schema()
    versions = [v for v in q(
        "SELECT id, stock_code, trace_id, confirmed_at, effective_until, body FROM trade_plan_version"
        " WHERE confirmed_at<%s AND effective_until>%s ORDER BY confirmed_at, id", (close_at, open_at),
    ) if _window(v, day)]
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    minute_by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
    alert_by_version: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if versions:
        if query_fn is None:
            ensure_alert_schema()
        codes = sorted({v["stock_code"] for v in versions})
        placeholders = ",".join(["%s"] * len(codes))
        for row in q(
            "SELECT stock_code, trade_time, data_source, open_price, high_price, low_price, close_price,"
            " volume, amount FROM trade_stock_minute WHERE trade_date=%s AND period='1m' AND data_source='tdx'"
            f" AND stock_code IN ({placeholders})", (date, *codes),
        ):
            minute_by_code[row["stock_code"]].append(row)
        ids = [v["id"] for v in versions]
        placeholders = ",".join(["%s"] * len(ids))
        for row in q(
            "SELECT alert_id, plan_version_id, condition_id, fired_at, quote_evidence"
            " FROM plan_alert_log WHERE fired_at>=%s AND fired_at<%s"
            f" AND plan_version_id IN ({placeholders}) ORDER BY fired_at, id", (open_at, close_at, *ids),
        ):
            alert_by_version[row["plan_version_id"]].append(
                {"alert_id": row["alert_id"], "condition_id": row["condition_id"],
                 "fired_at": row["fired_at"].isoformat(), "quotes": json.loads(row["quote_evidence"])}
            )
        for version in versions:
            code = version["stock_code"]
            grouped[code].append(review_plan(version, day, minute_by_code[code], alert_by_version[version["id"]]))
    items = [_summary(date, code, records) for code, records in sorted(grouped.items())]
    by_verdict: dict[str, int] = defaultdict(int)
    for item in items:
        by_verdict[item["verdict"]] += 1
    return {"date": date, "reviewed": len(items), "saved": save_reviews(items) if save and items else 0,
            "pruned": 0, "by_verdict": dict(by_verdict), "items": items,
            "note": "按生效区间核对真实行情，提醒记录单独列示；不调用 LLM。"}


def save_reviews(reviews: list[dict[str, Any]]) -> int:
    """在一笔事务内更新新规则复盘，原有历史行不删除。"""
    if not reviews:
        return 0
    with observe.span("business_write", "plan.review.save_versions", inputs=reviews,
                      label="actual_plan_review_rows") as write:
        _ensure_review_schema()
        conn = get_connection()
        try:
            conn.begin()
            with conn.cursor() as cur:
                affected = cur.executemany(
                    "INSERT INTO plan_reviews (review_date, stock_code, stock_name, verdict, summary, reasons_json,"
                    " suggested_action, created_at, versioned_key, versions_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " ON DUPLICATE KEY UPDATE stock_name=VALUES(stock_name), verdict=VALUES(verdict),"
                    " summary=VALUES(summary), suggested_action=VALUES(suggested_action),"
                    " created_at=VALUES(created_at), versions_json=VALUES(versions_json)",
                    [(r["review_date"], r["stock_code"], r["stock_name"], r["verdict"], r["summary"], r["reasons_json"],
                      r["suggested_action"], plan_now(), f'{r["review_date"]}:{r["stock_code"]}',
                      json.dumps(r["versions"], ensure_ascii=False)) for r in reviews],
                )
            try:
                conn.commit()
            except Exception as error:
                if write is not None:
                    write.note_effect(status="unknown", operation="plan.review.save_versions", row_count=len(reviews))
                    write.finish(status="failed", error_code=type(error).__name__, data={"effect_status": "unknown"})
                raise
            if write is not None and affected:
                write.note_effect(status="committed", operation="plan.review.save_versions", row_count=len(reviews))
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if write is not None:
            write.finish(data={"effect_status": "committed" if affected else "unchanged",
                               "submitted_rows": len(reviews), "sql_affected_rows": affected})
        return len(reviews)


def recent_reviews(limit: int = 20,
                   query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                   ) -> list[dict[str, Any]]:
    """最近复盘记录（按日期/时间倒序）"""
    if query_fn is None:
        _ensure_review_schema()
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    try:
        rows = query_fn(
            "SELECT review_date, stock_code, stock_name, verdict, summary, "
            "suggested_action, created_at, versions_json FROM plan_reviews "
            "ORDER BY review_date DESC, id DESC LIMIT %s", (int(limit),))
        out = []
        for r in rows or []:
            row = _public_review(r)
            for k in ("review_date", "created_at"):
                if row.get(k) is not None:
                    row[k] = str(row[k])
            out.append(row)
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("[REVIEW] 读取 plan_reviews 失败: %s", e)
        return []


def list_reviews(date: Optional[str] = None, verdict: Optional[str] = None,
                 limit: int = 200,
                 query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                 ) -> dict[str, Any]:
    """某个交易日的复盘明细（spec 55 §2.6 独立页面用）

    Args:
        date: 复盘日；缺省取库内**最新**复盘日（不是最新交易日）
        verdict: 四态筛选，非法值忽略
        limit: 明细上限

    Returns:
        {date, items, by_verdict, total, filtered}
        `by_verdict` 恒为该日**全量**四态计数（筛选用），`total` 同理；
        `items` 才是筛选后的明细，`filtered` = len(items)。
    """
    if query_fn is None:
        _ensure_review_schema()
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    try:
        if not date:
            rows = query_fn("SELECT MAX(review_date) AS d FROM plan_reviews")
            date = str(rows[0]["d"]) if rows and rows[0].get("d") else None
        if not date:
            return {"date": None, "items": [], "by_verdict": {}, "total": 0, "filtered": 0}

        rows = query_fn(
            "SELECT review_date, stock_code, stock_name, verdict, summary, "
            "suggested_action, reasons_json, created_at, versions_json FROM plan_reviews "
            "WHERE review_date = %s ORDER BY verdict, stock_code LIMIT %s",
            (date, max(int(limit), 1)))
        items = []
        for r in rows or []:
            row = _public_review(r)
            for k in ("review_date", "created_at"):
                if row.get(k) is not None:
                    row[k] = str(row[k])
            items.append(row)

        by_verdict: dict[str, int] = {}
        for it in items:
            k = str(it.get("verdict"))
            by_verdict[k] = by_verdict.get(k, 0) + 1

        shown = [it for it in items if not verdict or it.get("verdict") == verdict]
        return {"date": date, "items": shown, "by_verdict": by_verdict,
                "total": len(items), "filtered": len(shown),
                "verdict_filter": verdict or None}
    except Exception as e:  # noqa: BLE001 — 读失败不炸页面，返回空结构
        logger.warning("[REVIEW] 读取复盘明细失败: %s", e)
        return {"date": date, "items": [], "by_verdict": {}, "total": 0, "filtered": 0}


def _public_review(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    raw = data.pop("versions_json", None)
    data["versions"] = json.loads(raw) if raw else []
    data["legacy"] = not raw
    return data


def review_dates(limit: int = 30,
                 query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                 ) -> list[dict[str, Any]]:
    """有复盘的交易日 + 该日四态计数（倒序）—— 独立页面的日期切换与历史趋势用"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    try:
        rows = query_fn("SELECT DISTINCT review_date FROM plan_reviews "
                        "WHERE review_date IS NOT NULL "
                        "ORDER BY review_date DESC LIMIT %s", (max(int(limit), 1),))
        days = [str(r["review_date"]) for r in (rows or []) if r.get("review_date")]
        if not days:
            return []
        counts = query_fn("SELECT review_date, verdict, COUNT(*) AS n FROM plan_reviews "
                          "WHERE review_date >= %s GROUP BY review_date, verdict", (min(days),))
        agg: dict[str, dict[str, int]] = {}
        for r in counts or []:
            d = str(r.get("review_date"))
            agg.setdefault(d, {})[str(r.get("verdict"))] = int(r.get("n") or 0)
        out = []
        for d in days:
            c = agg.get(d, {})
            out.append({"date": d, "total": sum(c.values()), **c})
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("[REVIEW] 读取复盘日期失败: %s", e)
        return []


def review_context_for_ai(limit: int = CONTEXT_LIMIT,
                          query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
                          ) -> str:
    """复盘摘要（注入对话上下文用）；**无数据返回空串**"""
    rows = recent_reviews(limit=max(limit, 1) * 4, query_fn=query_fn)
    rows = [row for row in rows if not row.get("legacy")]
    if not rows:
        return ""
    day = rows[0].get("review_date") or ""
    same_day = [r for r in rows if r.get("review_date") == day]
    counts: dict[str, int] = {}
    for r in same_day:
        counts[str(r.get("verdict"))] = counts.get(str(r.get("verdict")), 0) + 1
    head = f"【最近复盘】{day}：" + " / ".join(
        f"{VERDICT_LABEL.get(k, k)} {v}" for k, v in counts.items())
    lines = [head]
    for r in same_day[:limit]:
        s = str(r.get("summary") or "")
        if len(s) > SUMMARY_MAX_CHARS * 2:
            s = s[:SUMMARY_MAX_CHARS * 2] + "…"
        lines.append(f"- {s} → 建议 {r.get('suggested_action') or '-'}")
    return "\n".join(lines)
