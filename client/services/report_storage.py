"""研报数据 MySQL 存储 — trade_report_consensus 读写封装

提供券商评级（东方财富）与一致预期（同花顺）的入库与查询：
  - save_recommend_records: 评级入库，观点变化去重（库内增量）
  - save_consensus_record: 一致预期入库（同股票同预测年度幂等）
  - query_stock_report: 查询单股研报（评级 + 一致预期）
  - get_recently_collected / get_all_stock_codes: 采集范围控制

字段约定（见 spec/planned/12-研报数据采集SPEC.md）：
  - source_file 存数据源标识: 'eastmoney'（评级）/ 'ths_consensus'（一致预期）
  - 一致预期行 broker 固定 '一致预期'，report_date=预测年度末（YYYY-12-31），
    同一预测年度唯一，ON DUPLICATE 更新为最新，避免逐日新增膨胀。
"""
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import get_connection, execute_query  # noqa: E402

CONSENSUS_BROKER = "一致预期"
SOURCE_RECOMMEND = "eastmoney"
SOURCE_CONSENSUS = "ths_consensus"


def _to_float(value):
    """DECIMAL/字符串安全转 float；None/不可转返回 None"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ── 写入：评级 ──────────────────────────────────────

def _latest_opinions(stock_code: str) -> dict:
    """查询该股各券商最新观点（按 report_date 降序取每券商最新一条）

    Returns:
        {broker: {"rating": str|None, "target_price": float|None}}
    """
    rows = execute_query(
        "SELECT broker, rating, target_price, report_date FROM trade_report_consensus "
        "WHERE stock_code=%s AND source_file=%s ORDER BY report_date DESC, id DESC",
        (stock_code, SOURCE_RECOMMEND),
    )
    existing: dict = {}
    for r in rows:
        broker = r["broker"]
        if broker not in existing:
            existing[broker] = {
                "rating": r["rating"],
                "target_price": _to_float(r["target_price"]),
                "report_date": r["report_date"],
            }
    return existing


_INSERT_RECOMMEND_SQL = """
    INSERT INTO trade_report_consensus
    (stock_code, broker, report_date, rating, target_price, title, url, source_file)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE rating=VALUES(rating), target_price=VALUES(target_price),
                            title=VALUES(title), url=VALUES(url)
"""


def save_recommend_records(stock_code: str, rows: list[dict]) -> int:
    """评级记录入库（观点变化去重）

    对每只股票先查库中各机构最新观点，若该机构已存相同评级则跳过
    （观点未变化），否则 INSERT ... ON DUPLICATE 更新（含报告名称/PDF 链接）。

    Args:
        stock_code: 股票代码（含后缀，如 "600519.SH"）
        rows: [{"broker", "report_date"|None, "rating"|None, "target_price"|None,
                "title"|None, "url"|None}, ...]

    Returns:
        新增/更新的条数
    """
    if not rows:
        return 0
    existing = _latest_opinions(stock_code)
    db = get_connection()
    try:
        cur = db.cursor()
        try:
            count = 0
            for row in rows:
                broker = str(row["broker"])[:50]
                rating = str(row["rating"])[:20] if row.get("rating") is not None else None
                target_price = _to_float(row.get("target_price"))
                prev = existing.get(broker)
                day = str(row["report_date"])
                if prev and (day <= str(prev["report_date"]) or prev["rating"] == rating):
                    continue  # 不回放已知历史，也不重复写入相同观点。
                cur.execute(_INSERT_RECOMMEND_SQL, (
                    stock_code, broker, row.get("report_date"), rating, target_price,
                    (row.get("title") or "")[:500] or None,
                    (row.get("url") or "")[:500] or None,
                    SOURCE_RECOMMEND,
                ))
                count += int(cur.rowcount > 0)
                existing[broker] = {"rating": rating, "target_price": target_price, "report_date": day}
            db.commit()
        finally:
            cur.close()
    finally:
        db.close()
    return count


# ── 写入：一致预期 ──────────────────────────────────

_INSERT_CONSENSUS_SQL = """
    INSERT INTO trade_report_consensus
    (stock_code, broker, report_date, eps_forecast_current, eps_forecast_next,
     revenue_forecast, source_file)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
    created_at=CURRENT_TIMESTAMP,
    eps_forecast_current=VALUES(eps_forecast_current),
    eps_forecast_next=VALUES(eps_forecast_next),
    revenue_forecast=VALUES(revenue_forecast)
"""


def save_consensus_record(stock_code: str, eps_current: float | None, eps_next: float | None,
                          profit_current: float | None,
                          forecast_year: int) -> int:
    """一致预期入库（同股票同预测年度幂等，更新为最新）

    broker 固定 '一致预期'，report_date=预测年度末（YYYY-12-31），
    唯一键 (stock_code, broker, report_date) 保证同一预测年度只保留一行。

    Args:
        stock_code: 股票代码（含后缀）
        eps_current: 当年 EPS 预测均值（元）
        eps_next: 次年 EPS 预测均值（元）
        profit_current: 当年净利润预测均值（单位与数据源一致）
        forecast_year: 预测年度（如 2026）

    Returns:
        1（实际写入或值发生变化）；无变化或两个 EPS 均为空时返回 0。
    """
    if eps_current is None and eps_next is None:
        return 0
    report_date = f"{int(forecast_year)}-12-31"
    values = tuple(Decimal(str(value)).quantize(scale, rounding=ROUND_HALF_UP)
                   if value is not None else None
                   for value, scale in zip((eps_current, eps_next, profit_current),
                                           (Decimal("0.0001"), Decimal("0.0001"), Decimal("0.01"))))
    db = get_connection()
    try:
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT eps_forecast_current, eps_forecast_next, revenue_forecast "
                "FROM trade_report_consensus WHERE stock_code=%s AND broker=%s AND report_date=%s FOR UPDATE",
                (stock_code, CONSENSUS_BROKER, report_date),
            )
            previous = cur.fetchone()
            if previous is not None:
                values = tuple(old if new is None else new for new, old in zip(values, previous))
                if previous == values:
                    db.commit()
                    return 0
            cur.execute(_INSERT_CONSENSUS_SQL, (
                stock_code, CONSENSUS_BROKER, report_date, *values, SOURCE_CONSENSUS,
            ))
            db.commit()
        finally:
            cur.close()
    finally:
        db.close()
    return 1


# ── 查询 ────────────────────────────────────────────

_QUERY_SQL = """
    SELECT stock_code, broker, report_date, rating, target_price, title, url,
           eps_forecast_current, eps_forecast_next, revenue_forecast,
           source_file, created_at
    FROM trade_report_consensus
    WHERE {scope}
    ORDER BY report_date DESC, id DESC
    LIMIT %s OFFSET %s
"""

# 评级分布档位（与前端 ReportList 颜色约定一致）
_RATING_KEYS = ["买入", "增持", "中性", "减持", "卖出"]


def _rating_distribution(stock_code: str) -> list:
    """统计该股全部评级行的评级分布（不随分页变化，供柱状图）

    按评级关键词归类（买入/增持/中性/减持/卖出），返回各档机构数与占比。

    Returns:
        [{"label", "count", "pct"}, ...]（pct 为整数百分比，0~100）
    """
    rows = execute_query(
        "SELECT rating FROM trade_report_consensus "
        "WHERE stock_code=%s AND source_file=%s AND rating IS NOT NULL",
        (stock_code, SOURCE_RECOMMEND),
    )
    counts = {k: 0 for k in _RATING_KEYS}
    for r in rows:
        rating = str(r["rating"]) or ""
        for k in _RATING_KEYS:
            if k in rating:
                counts[k] += 1
                break
    total = sum(counts.values())
    return [{"label": k, "count": counts[k],
             "pct": round(counts[k] / total * 100) if total else 0} for k in _RATING_KEYS]


def query_stock_report(
    stock_code: str, page: int = 1, page_size: int = 10, *, institution_only: bool = False,
) -> dict:
    """分页查询单股研报，机构范围在统计与分页前统一过滤。

    Args:
        stock_code: 股票代码（含后缀）
        page: 页码（从 1 开始）
        page_size: 每页条数（默认 10，最多 100）
        institution_only: 仅查询机构研报，排除一致预期行。

    Returns:
        {"total": int, "page": int, "page_size": int,
         "items": [dict, ...], "rating_dist": [{"label","count","pct"}, ...]}
        item 字段: stock_code/broker/report_date/rating/target_price/title/url/
                   eps_forecast_current/eps_forecast_next/revenue_forecast/
                   source_file/created_at（DECIMAL 已转 float、日期转字符串）
    """
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 100)
    offset = (page - 1) * page_size
    scope = "stock_code=%s"
    params = (stock_code,)
    if institution_only:
        scope += " AND broker <> %s AND (source_file IS NULL OR source_file <> %s)"
        params += ("一致预期", SOURCE_CONSENSUS)
    cnt = execute_query(f"SELECT COUNT(*) AS c FROM trade_report_consensus WHERE {scope}", params)
    total = cnt[0]["c"] if cnt else 0
    rows = execute_query(_QUERY_SQL.format(scope=scope), (*params, page_size, offset))
    items = []
    for r in rows:
        items.append({
            "stock_code": r["stock_code"],
            "broker": r["broker"],
            "report_date": r["report_date"].strftime("%Y-%m-%d") if r["report_date"] else None,
            "rating": r["rating"],
            "target_price": _to_float(r["target_price"]),
            "title": r["title"],
            "url": r["url"],
            "eps_forecast_current": _to_float(r["eps_forecast_current"]),
            "eps_forecast_next": _to_float(r["eps_forecast_next"]),
            "revenue_forecast": _to_float(r["revenue_forecast"]),
            "source_file": r["source_file"],
            "created_at": r["created_at"].strftime("%Y-%m-%d %H:%M:%S") if r["created_at"] else None,
        })
    return {
        "total": total, "page": page, "page_size": page_size,
        "items": items, "rating_dist": _rating_distribution(stock_code),
    }


# ── 采集范围控制 ────────────────────────────────────

def delete_old_reports(stock_code: str, cutoff_date) -> int:
    """删除某股早于截止日期的研报（只保留近 N 年，评级行）

    用于采集后清理超出保留年限的旧评级记录，避免历史研报无限累积。
    一致预期行（report_date=预测年度末，如 2026-12-31）不删除。

    Args:
        stock_code: 股票代码（含后缀）
        cutoff_date: 截止日期（date/str "YYYY-MM-DD"），早于它的评级行删除

    Returns:
        删除的条数
    """
    db = get_connection()
    try:
        cur = db.cursor()
        try:
            cur.execute(
                "DELETE FROM trade_report_consensus "
                "WHERE stock_code=%s AND source_file=%s AND report_date < %s",
                (stock_code, SOURCE_RECOMMEND, str(cutoff_date)),
            )
            deleted = cur.rowcount
            db.commit()
        finally:
            cur.close()
    finally:
        db.close()
    return deleted


# ── 采集日志（H7：跳过 7 天控制） ────────────────────

_COLLECT_LOG_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS trade_report_collect_log (
        stock_code VARCHAR(20) PRIMARY KEY,
        collected_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        KEY idx_log_collected (collected_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='研报采集日志（全市场跳过控制）'
"""
"""研报采集日志表：记录每只股票最近一次采集时间

背景：旧方案用 trade_report_consensus.created_at 判断"近 7 天已采集"，
但观点无变化的股票不写库/不刷新 created_at，导致每天 8:00 全市场重采。
独立日志表保证无论本轮是否产生新数据都刷新采集时间。
"""


_collect_log_table_ready = False


def _ensure_collect_log_table() -> None:
    """惰性建采集日志表（幂等，进程内只建一次）"""
    global _collect_log_table_ready
    if _collect_log_table_ready:
        return
    db = get_connection()
    try:
        cur = db.cursor()
        cur.execute(_COLLECT_LOG_CREATE_SQL)
        db.commit()
        cur.close()
    finally:
        db.close()
    _collect_log_table_ready = True


def mark_collected(stock_code: str) -> None:
    """记录该股票本轮已完成研报采集（刷新采集日志时间）"""
    _ensure_collect_log_table()
    db = get_connection()
    try:
        cur = db.cursor()
        try:
            cur.execute(
                "INSERT INTO trade_report_collect_log (stock_code) VALUES (%s) "
                "ON DUPLICATE KEY UPDATE collected_at=NOW()",
                (stock_code,),
            )
            db.commit()
        finally:
            cur.close()
    finally:
        db.close()


def get_recently_collected(days: int = 7) -> set:
    """近 N 天内已采集研报的股票代码集合（基于独立采集日志表）"""
    _ensure_collect_log_table()
    rows = execute_query(
        "SELECT stock_code FROM trade_report_collect_log "
        "WHERE collected_at >= DATE_SUB(CURDATE(), INTERVAL %s DAY)",
        (int(days),),
    )
    return {r["stock_code"] for r in rows}


def get_all_stock_codes() -> list:
    """全市场股票代码列表（trade_stock_daily DISTINCT，进程级 5 分钟缓存）"""
    from client.services.db_pool import get_all_stock_codes_cached
    return get_all_stock_codes_cached()
