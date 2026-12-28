"""
MySQL 新闻存储 — trade_stock_news 表的读写封装

提供个股详情页新闻的非阻塞增量采集与查询：
  - fetch_and_store_stock_news: 调东财 API 拉取单股最新新闻，按 source_url 去重增量入库
  - query_stock_news: 查询单股新闻（字段对齐旧版 news 表，前端零改动）

关键词打标：采集入库时对标题做轻量情感/重要度判断（positive/negative/neutral，
-1~1 情感分，重要新闻标记），LLM 深度分析字段由后续 news_analyzer 扩展补充。
"""
from __future__ import annotations

import logging
import re
import sys
from datetime import date, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Event, Lock
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pymysql.err import IntegrityError
import requests

from client.services import news_service

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import get_connection, execute_query  # noqa: E402

# ── 关键词打标词表 ──
POSITIVE_WORDS = ['涨停', '大涨', '利好', '增长', '突破', '新高', '预增', '增持',
                  '盈利', '超预期', '重大突破', '战略合作', '中标']
NEGATIVE_WORDS = ['跌停', '大跌', '利空', '下降', '跌破', '新低', '预减', '减持',
                  '亏损', '违规', '处罚', '退市', '暴雷', '爆仓']
IMPORTANT_WORDS = ['资产重组', '业绩预增', '业绩预减', '高送转', '股权激励',
                   '定向增发', '股东减持', '股东增持', '重大合同', '中标',
                   '收购', '并购', '停牌', '复牌', '退市', '回购']

# 存储值 → 前端展示值（旧版链路用 bullish/bearish/neutral）
_SENT_TO_UI = {'positive': 'bullish', 'negative': 'bearish', 'neutral': 'neutral'}

_PAT_DT = re.compile(r'^\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?')
_PAT_MD = re.compile(r'^\s*(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})')
_PAT_REL = re.compile(r'^\s*(今天|昨天)[ T](\d{1,2}):(\d{2})')


def _source_published_at(raw: str) -> datetime:
    """严格解析文章来源的完整年月日和时间，以北京时间判断补采边界。"""
    if not isinstance(raw, str) or not _PAT_DT.match(raw):
        raise ValueError("来源未提供可核实的完整发布时间")
    stamp = datetime.fromisoformat(raw.strip())
    return stamp.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if stamp.tzinfo else stamp


def _parse_published_at(raw: Any) -> Optional[datetime]:
    """解析东财时间字符串为 datetime；解析失败返回 None

    支持格式：YYYY-MM-DD HH:MM:SS / MM-DD HH:MM / 今天 HH:MM / 昨天 HH:MM
    """
    if not raw:
        return None
    text = str(raw).strip()
    m = _PAT_DT.match(text)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
    m = _PAT_REL.match(text)
    if m:
        base = datetime.now() if m.group(1) == "今天" else datetime.now() - timedelta(days=1)
        return base.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
    if text.startswith('今天'):
        m = _PAT_MD.search(text)
        if m:
            return datetime.now().replace(hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    if text.startswith('昨天'):
        m = _PAT_MD.search(text)
        if m:
            return (datetime.now() - timedelta(days=1)).replace(
                hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    m = _PAT_MD.match(text)
    if m:
        return datetime(datetime.now().year, int(m.group(1)), int(m.group(2)),
                        int(m.group(3)), int(m.group(4)))
    return None


def _keyword_analyze(title: str) -> tuple[str, float, int]:
    """对标题做关键词情感/重要度打标

    Returns:
        (sentiment, sentiment_score, is_important)
        sentiment: positive/negative/neutral
        sentiment_score: 正词数-负词数，钳位到 -1~1
    """
    pos = sum(1 for w in POSITIVE_WORDS if w in title)
    neg = sum(1 for w in NEGATIVE_WORDS if w in title)
    if pos > neg:
        sent = 'positive'
    elif neg > pos:
        sent = 'negative'
    else:
        sent = 'neutral'
    score = max(-1.0, min(1.0, pos - neg))
    important = 1 if any(w in title for w in IMPORTANT_WORDS) else 0
    return sent, score, important


# ── 写入 ──

def get_all_stock_codes() -> list[str]:
    """取日 K 库中的沪深 A 股、北交所现行 920 号段股票，排除非 A 股。"""
    from client.services.db_pool import get_all_stock_codes_cached
    from client.services.tdx_file_parser import is_a_share

    return [code for code in get_all_stock_codes_cached()
            if is_a_share(code[:6], code[7:].lower())
            and (not code.endswith(".BJ") or code.startswith("920"))]


def get_stock_names_batch(codes: list[str]) -> dict[str, str]:
    """批量查询股票名称（从 akshare 全市场名称映射缓存取，一次拉全，避免逐只请求限流）

    Args:
        codes: 股票代码列表（含后缀，如 "600519.SH"）

    Returns:
        {code: name}，查不到名称的代码不出现
    """
    from client.services.news_service import get_stock_name_map
    mapping = get_stock_name_map()
    return {c: mapping[c] for c in codes if mapping.get(c)}


_INSERT_SQL = """
    INSERT INTO trade_stock_news
    (stock_code, stock_name, sector_code, news_type, title, summary, content,
     source, source_url, published_at, sentiment, sentiment_score, is_important)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

_CREATE_STOCK_LINKS = """
CREATE TABLE IF NOT EXISTS trade_stock_news_link (
    stock_code VARCHAR(20) NOT NULL,
    news_id INT NOT NULL,
    stock_name VARCHAR(50),
    sector_code VARCHAR(20),
    PRIMARY KEY (stock_code, news_id),
    FOREIGN KEY (news_id) REFERENCES trade_stock_news(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='个股新闻的额外股票归属'
"""
_stock_links_ready = False
_stock_links_lock = Lock()


def _ensure_stock_links() -> None:
    """为存量库建关联表；原有新闻和首个归属无需迁移。"""
    global _stock_links_ready
    with _stock_links_lock:
        if not _stock_links_ready:
            execute_query(_CREATE_STOCK_LINKS)
            _stock_links_ready = True


def _link_existing_news(cur: Any, source_url: str, code: str, stock_name: str, sector_code: str) -> bool:
    """原文已存在时仅补关联，返回该股是否第一次看到这条新闻。"""
    cur.execute("SELECT id, stock_code FROM trade_stock_news WHERE source_url=%s LOCK IN SHARE MODE",
                (source_url,))
    news_id, original_code = cur.fetchone()
    if original_code == code:
        return False
    try:
        cur.execute(
            "INSERT INTO trade_stock_news_link (stock_code, news_id, stock_name, sector_code) "
            "VALUES (%s, %s, %s, %s)", (code, news_id, stock_name, sector_code),
        )
    except IntegrityError as exc:
        if exc.args[0] != 1062:
            raise
        return False
    return True

_CREATE_COLLECT_PROGRESS = """
CREATE TABLE IF NOT EXISTS trade_stock_news_collect_progress (
    collection_date DATE NOT NULL COMMENT '15:10 采集班次日期',
    stock_code VARCHAR(20) NOT NULL COMMENT '已完成的股票代码',
    PRIMARY KEY (collection_date, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='全市场个股新闻采集断点'
"""


_CREATE_RANGE_PROGRESS = """
CREATE TABLE IF NOT EXISTS trade_stock_news_range_progress (
    collection_date DATE NOT NULL,
    published_from DATE NOT NULL,
    published_to DATE NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    PRIMARY KEY (collection_date, published_from, published_to, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指定发布日期的全市场新闻补采断点'
"""


def load_completed_news_codes(collection_date: date, published_range: tuple[date, date] | None = None) -> set[str]:
    """读取本班次已完成股票，清理两周前的断点。"""
    if published_range is not None:
        execute_query(_CREATE_RANGE_PROGRESS)
        execute_query("DELETE FROM trade_stock_news_range_progress WHERE collection_date < %s",
                      (collection_date - timedelta(days=14),))
        rows = execute_query("SELECT stock_code FROM trade_stock_news_range_progress WHERE collection_date=%s "
                             "AND published_from=%s AND published_to=%s", (collection_date, *published_range))
        return {row["stock_code"] for row in rows}
    execute_query(_CREATE_COLLECT_PROGRESS)
    execute_query("DELETE FROM trade_stock_news_collect_progress WHERE collection_date < %s",
                  (collection_date - timedelta(days=14),))
    rows = execute_query(
        "SELECT stock_code FROM trade_stock_news_collect_progress WHERE collection_date = %s",
        (collection_date,),
    )
    return {row["stock_code"] for row in rows}


class PartialNewsRefresh(RuntimeError):
    """部分搜索页失败，但已获取的新闻成功入库。"""

    def __init__(self, count: int) -> None:
        super().__init__("东方财富个股新闻未完成全部请求页")
        self.count = count


def fetch_and_store_stock_news(code: str, pages: int = 2, page_size: int = 50, stock_name: str = "",
                               *, recent_overlap: bool = False, collection_date: date | None = None,
                               published_range: tuple[date, date] | None = None, cancel: Event | None = None) -> int:
    """采集单只股票最新新闻并增量入库（按 source_url 去重）

    从东财 search API 拉取最近若干页新闻，关键词打标后写入 MySQL。
    增量优化：采集前查该股已入库最新发布时间，只入库**更新**的新闻；
    某一页全部早于/等于已有最新（无新增）即停止翻页，减少无效请求与重复 INSERT。
    近期模式扫描有限的最近几页。指定发布日期时按原始页向前核对到区间起点或来源末尾。
    按需刷新返回该股新增可见条数（含新关联）；全市场计数仍按新入库原文。

    Args:
        code: 股票代码（含交易所后缀，如 "600519.SH"）或中文名称（如 "贵州茅台"，自动转代码）
        pages: 采集翻页数
        page_size: 每页条数
        collection_date: 盘后班次日期，新闻与完成标记同一事务提交

    Returns:
        新增条数

    Raises:
        ValueError: code 无法识别为 A 股代码/名称
    """
    from client.services.news_service import resolve_stock_code
    if published_range and published_range[0] > published_range[1]:
        raise ValueError("开始日期不能晚于结束日期")
    code = resolve_stock_code(code)
    if not stock_name:
        stock_name = news_service._fetch_stock_name(code) or ""
    sector_code = news_service.get_stock_industry(code) or ""
    _ensure_stock_links()
    overlap = recent_overlap or collection_date is not None or published_range is not None
    # 仅存量无断点调用继续用已有最新发布时间作为增量基准。
    before, latest_pub = 0, None
    if not overlap:
        db = get_connection()
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT COUNT(*), MAX(published_at) FROM trade_stock_news WHERE stock_code=%s",
                (code,))
            before, latest_pub = cur.fetchone()
        except Exception as e:
            logger.exception("查询已有新闻数量失败 [%s]: %s", code, str(e))
        finally:
            cur.close()
            db.close()

    db = get_connection()
    cur = db.cursor()
    inserted = 0
    session = requests.Session() if overlap else None
    fetch_kwargs: dict[str, Any] = {"session": session} if session else {}
    if collection_date is not None:
        fetch_kwargs["foreground"] = False
    if published_range:
        fetch_kwargs.update(page_evidence=True, foreground=False)
    seen_urls: set[str] = set()
    previous_oldest: datetime | None = None
    raw_seen = 0
    try:
        for page in (count(1) if published_range else range(1, pages + 1)):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("新闻补采已停止")
            try:
                data = news_service.fetch_stock_news(code, page=page, page_size=page_size,
                                                    stock_name=stock_name, **fetch_kwargs)
                if data is None:
                    raise RuntimeError(f"东财搜索未返回资讯结果：{code}，第 {page} 页")
            except Exception as exc:
                if recent_overlap and collection_date is None and published_range is None and page > 1:
                    db.commit()
                    raise PartialNewsRefresh(inserted) from exc
                if collection_date is not None or published_range or page == 1:
                    raise
                break
            items = data.get("items") or []
            range_finished = False
            if published_range:
                raw_count, raw_total = data["raw_count"], int(data["raw_total"])
                stamps = [_source_published_at(value) for value in data["raw_dates"]]
                if len(stamps) != raw_count or raw_total < raw_seen + raw_count or stamps != sorted(stamps, reverse=True):
                    raise ValueError(f"{code} 来源日期或分页顺序无法核实")
                urls = set(data["raw_urls"])
                if (len(urls) != raw_count or "" in urls or not seen_urls.isdisjoint(urls)
                        or stamps and previous_oldest and stamps[0] > previous_oldest):
                    raise ValueError(f"{code} 来源分页重复或倒序边界变化，未完成日期核对")
                if not raw_count and raw_seen < raw_total:
                    raise ValueError(f"{code} 来源分页提前结束，尚未覆盖所选日期")
                seen_urls.update(urls)
                raw_seen += raw_count
                previous_oldest = stamps[-1] if stamps else None
                range_finished = raw_seen >= raw_total or bool(stamps and stamps[-1].date() < published_range[0])
            if not items and not published_range:
                if overlap and data.get("raw_count"):
                    continue
                break
            page_new = 0
            for item in items:
                title = item.get("title", "")
                if not title:
                    continue
                raw_time = item.get("publish_time") or item.get("time")
                if published_range:
                    pub = _source_published_at(raw_time)
                    if not published_range[0] <= pub.date() <= published_range[1]:
                        continue
                else:
                    pub = _parse_published_at(raw_time)
                # 增量过滤：早于或等于已入库最新时间 → 旧新闻，跳过（避免重复 INSERT 撞唯一键）
                if not overlap and latest_pub and pub and pub <= latest_pub:
                    continue
                sent, score, important = _keyword_analyze(title)
                source_url = item.get("url") or None
                if overlap and not source_url:
                    raise ValueError(f"个股新闻缺少原文链接，无法去重：{code}")
                if collection_date is not None and pub is None:
                    raise ValueError(f"个股新闻缺少有效发布时间：{code}")
                try:
                    try:
                        cur.execute(_INSERT_SQL, (
                            code, stock_name, sector_code, 'news', title,
                            item.get("summary"), item.get("content"), item.get("source"),
                            source_url, pub, sent, score, important,
                        ))
                    except IntegrityError as exc:
                        if exc.args[0] != 1062 or not source_url:
                            raise
                        linked = _link_existing_news(cur, source_url, code, stock_name, sector_code)
                        if collection_date is None and not published_range:
                            page_new += int(linked or not recent_overlap)
                    else:
                        page_new += 1
                except Exception as e:
                    if overlap:
                        raise
                    logger.warning("新闻入库失败 %s [%s]: %s", code, title[:30], e)
                    continue
            inserted += page_new
            # 本页无新增（全是旧新闻）→ 后续页更旧，停止翻页，减少无效请求
            if range_finished or (not overlap and page_new == 0):
                break
        if collection_date is not None and published_range:
            cur.execute("INSERT INTO trade_stock_news_range_progress "
                        "(collection_date,published_from,published_to,stock_code) VALUES (%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE stock_code=stock_code", (collection_date, *published_range, code))
        elif collection_date is not None:
            cur.execute(
                "INSERT INTO trade_stock_news_collect_progress (collection_date, stock_code) "
                "VALUES (%s, %s) ON DUPLICATE KEY UPDATE stock_code=stock_code",
                (collection_date, code),
            )
        db.commit()
    except Exception:
        if collection_date is not None or published_range:
            db.rollback()
        raise
    finally:
        if session is not None:
            session.close()
        cur.close()
        db.close()
    return inserted if overlap else _count_by_code(code) - before


def _count_by_code(code: str) -> int:
    """统计某股在 MySQL 中的新闻条数"""
    db = get_connection()
    cur = db.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM trade_stock_news WHERE stock_code=%s", (code,))
        return cur.fetchone()[0]
    finally:
        cur.close()
        db.close()


# ── 查询 ──

_news_index_ensured = False


def _ensure_news_index() -> None:
    """幂等补复合索引 (stock_code, published_at)：单股新闻按时间倒序分页免 filesort

    存量库无此索引时 ALTER 一次（重复执行报 1061 Duplicate key 忽略）；
    新建库由 Mysql/QTrader.sql 直接建好，此处走 try/except 不报错。
    """
    global _news_index_ensured
    if _news_index_ensured:
        return
    _news_index_ensured = True
    try:
        db = get_connection()
        try:
            with db.cursor() as cur:
                # 先检查索引是否已存在
                cur.execute("""
                    SELECT COUNT(*) as cnt
                    FROM information_schema.statistics
                    WHERE table_schema = DATABASE()
                    AND table_name = 'trade_stock_news'
                    AND index_name = 'idx_stock_news_code_time'
                """)
                result = cur.fetchone()
                if result and result[0] > 0:
                    logger.debug("索引 idx_stock_news_code_time 已存在，跳过创建")
                    return

                # 索引不存在，创建它
                cur.execute(
                    "ALTER TABLE trade_stock_news ADD INDEX "
                    "idx_stock_news_code_time (stock_code, published_at)")
            db.commit()
            logger.info("成功创建索引 idx_stock_news_code_time")
        finally:
            db.close()
    except Exception as e:
        logger.warning("创建新闻表索引失败: %s", str(e))


_STOCK_ASSIGNMENTS = """
    SELECT id AS news_id, stock_code, stock_name, sector_code FROM trade_stock_news WHERE stock_code=%s
    UNION ALL
    SELECT news_id, stock_code, stock_name, sector_code FROM trade_stock_news_link WHERE stock_code=%s
"""
_STOCK_NEWS_FROM = f"FROM ({_STOCK_ASSIGNMENTS}) AS a JOIN trade_stock_news AS n ON n.id=a.news_id"
_ARTICLE_COLUMNS = ("n.title, n.content, n.source, n.source_url, n.summary, n.sentiment, "
                    "n.sentiment_reason, n.related_stocks, n.related_sectors, "
                    "n.published_at, n.created_at, n.analyzed_at")
_STOCK_COLUMNS = f"n.id, a.stock_code, a.stock_name, a.sector_code, {_ARTICLE_COLUMNS}"
_ARTICLE_ORDER = "ORDER BY COALESCE(n.published_at, n.created_at) DESC, n.id DESC"
_QUERY_SQL = f"SELECT {_STOCK_COLUMNS} {_STOCK_NEWS_FROM} {_ARTICLE_ORDER} LIMIT %s OFFSET %s"


def _row_to_item(r: Any) -> dict[str, Any]:
    """数据库行 → 前端 item（字段对齐 query_stock_news）"""
    return {
        "id": r[0], "stock_code": r[1], "stock_name": r[2], "sector_code": r[3],
        "title": r[4], "content": r[5], "source": r[6], "url": r[7], "summary": r[8],
        "sentiment": _SENT_TO_UI.get(r[9]), "sentiment_reason": r[10],
        "related_stocks": _loads_json(r[11]), "related_sectors": _loads_json(r[12]),
        "publish_time": r[13].strftime('%Y-%m-%d %H:%M:%S') if r[13] else None,
        "fetched_at": r[14].strftime('%Y-%m-%d %H:%M:%S') if r[14] else None,
        "analyzed_at": r[15].strftime('%Y-%m-%d %H:%M:%S') if r[15] else None,
    }


#: 新闻 FULLTEXT 可用性缓存（None=未探测）
_news_fts_ok: Optional[bool] = None


def _ensure_news_fts() -> bool:
    """幂等建立 FULLTEXT(title, content, summary) WITH PARSER ngram；失败降级 LIKE。

    Returns:
        True = FULLTEXT 可用；False = 不可用（调用方降级 LIKE）
    """
    global _news_fts_ok
    if _news_fts_ok is not None:
        return _news_fts_ok
    try:
        db = get_connection()
        try:
            with db.cursor() as cur:
                cur.execute("""
                    SELECT COUNT(*) FROM information_schema.statistics
                    WHERE table_schema = DATABASE()
                    AND table_name = 'trade_stock_news'
                    AND index_name = 'ft_news'
                """)
                row = cur.fetchone()
                if row and row[0] > 0:
                    _news_fts_ok = True
                    return True
                cur.execute(
                    "ALTER TABLE trade_stock_news ADD FULLTEXT INDEX "
                    "ft_news (title, content, summary) WITH PARSER ngram")
            db.commit()
            logger.info("成功创建新闻 FULLTEXT 索引 ft_news")
            _news_fts_ok = True
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001 — 无 ngram 解析器/权限不足 → 降级 LIKE
        logger.warning("新闻 FULLTEXT 索引不可用，降级 LIKE 搜索: %s", e)
        _news_fts_ok = False
    return bool(_news_fts_ok)


def search_news(keyword: str, stock_code: str = "", limit: int = 20) -> dict[str, Any]:
    """全文搜索新闻（FULLTEXT ngram；不可用时降级 LIKE 关键词包含）。

    Args:
        keyword: 搜索词（BOOLEAN MODE，空格为多词；LIKE 降级时按整串包含匹配）
        stock_code: 可选，限定单股
        limit: 返回条数（夹取 1~100）

    Returns:
        {"keyword": str, "total": int, "items": [item, ...]}（item 字段同 query_stock_news）
    """
    kw = (keyword or "").strip()
    limit = min(max(int(limit or 20), 1), 100)
    if not kw:
        return {"keyword": "", "total": 0, "items": []}
    if stock_code:
        _ensure_stock_links()
        source = f"SELECT {_STOCK_COLUMNS} {_STOCK_NEWS_FROM}"
        params: list[Any] = [stock_code, stock_code]
    else:
        source = (f"SELECT n.id, n.stock_code, n.stock_name, n.sector_code, {_ARTICLE_COLUMNS} "
                  "FROM trade_stock_news AS n")
        params = []
    if _ensure_news_fts():
        where = "MATCH(n.title, n.content, n.summary) AGAINST(%s IN BOOLEAN MODE)"
        params.append(kw)
    else:
        like = f"%{kw}%"
        where = "(n.title LIKE %s OR n.content LIKE %s OR n.summary LIKE %s)"
        params.extend([like, like, like])
    sql = f"{source} WHERE {where} {_ARTICLE_ORDER} LIMIT %s"
    params.append(limit)
    db = get_connection()
    try:
        cur = db.cursor()
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        cur.close()
    finally:
        db.close()
    items = [_row_to_item(r) for r in rows]
    return {"keyword": kw, "total": len(items), "items": items}


def query_stock_news(code: str, page: int = 1, page_size: int = 10) -> dict[str, Any]:
    """查询单股新闻（字段对齐旧版 news 表，前端零改动）

    **分页参数强校验/夹取**：`page<=0` 会算出负 OFFSET、`page_size<=0` 会生成
    `LIMIT -1`，两者都是 MySQL 1064 语法错误 —— 而调用链把异常原文回给了前端
    （HTTP 200 + SQL 文本），既暴露 SQL 又让页面显示"SQL 语法错误"。存储层统一
    收敛到合法区间，所有调用方自动受保护。

    Returns:
        {"total": int, "page": int, "page_size": int, "items": [dict, ...]}
        item 字段: id/title/source/url/summary/sentiment/sentiment_reason/
                   related_stocks/related_sectors/publish_time/fetched_at/analyzed_at
        sentiment 已映射回前端展示值 bullish/bearish/neutral
    """
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 10), 1), 100)
    _ensure_stock_links()
    _ensure_news_index()
    db = get_connection()
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT (SELECT COUNT(*) FROM trade_stock_news WHERE stock_code=%s) + "
                "(SELECT COUNT(*) FROM trade_stock_news_link WHERE stock_code=%s)", (code, code),
            )
            total = cur.fetchone()[0]
            cur.execute(_QUERY_SQL, (code, code, page_size, (page - 1) * page_size))
            rows = cur.fetchall()
    finally:
        db.close()

    items = [_row_to_item(r) for r in rows]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _loads_json(raw: Any) -> list[str]:
    """解析 JSON 字符串字段；非 JSON 原样返回"""
    if raw is None:
        return []
    try:
        import json
        return json.loads(raw)
    except Exception as e:
        logger.debug("JSON解析失败，原样返回: %s", str(e))
        return raw  # type: ignore[return-value]
