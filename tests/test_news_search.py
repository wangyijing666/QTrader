"""新闻全文搜索测试（spec 07 §6.1，FULLTEXT ngram / 降级 LIKE）"""
import pytest

from client.services.local_db import get_db
from client.services import news_storage
from client.services.news_storage import search_news


@pytest.fixture
def seeded():
    db = get_db("live")
    # 测试库建表（trade_stock_news 不在 local_db._SCHEMA，生产由 Mysql/QTrader.sql 建）
    db.execute_update(
        "CREATE TABLE IF NOT EXISTS trade_stock_news ("
        "id INT AUTO_INCREMENT PRIMARY KEY, stock_code VARCHAR(20), stock_name VARCHAR(50), "
        "sector_code VARCHAR(20), news_type VARCHAR(20) NOT NULL, title VARCHAR(500) NOT NULL, "
        "content TEXT, summary TEXT, source VARCHAR(50), source_url VARCHAR(500), "
        "published_at DATETIME, sentiment VARCHAR(20), sentiment_score DECIMAL(5,2), "
        "sentiment_reason TEXT, related_stocks TEXT, related_sectors TEXT, "
        "is_important TINYINT DEFAULT 0, is_read TINYINT DEFAULT 0, analyzed_at DATETIME, "
        "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
        "UNIQUE KEY idx_news_dedup (source_url)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    db.execute_update("DELETE FROM trade_stock_news WHERE source_url LIKE %s", ("test://%",))
    rows = [
        ("600438.SH", "通威股份", "光伏产能过剩加剧，硅料价格下行"),
        ("600519.SH", "贵州茅台", "贵州茅台上半年营收保持增长"),
        ("000001.SZ", "平安银行", "银行板块估值修复行情"),
    ]
    for i, (code, name, title) in enumerate(rows):
        db.execute_update(
            "INSERT INTO trade_stock_news "
            "(stock_code, stock_name, news_type, title, content, summary, source_url, published_at) "
            "VALUES (%s,%s,'news',%s,%s,%s,%s,NOW())",
            (code, name, title, title, title, f"test://{i}"))
    news_storage._news_fts_ok = None   # 重置探测，触发建索引 / 降级
    yield
    db.execute_update("DELETE FROM trade_stock_news WHERE source_url LIKE %s", ("test://%",))
    news_storage._news_fts_ok = None


def test_search_by_keyword(seeded):
    r = search_news("光伏")
    assert r["total"] >= 1
    assert any("光伏" in it["title"] for it in r["items"])


def test_search_with_stock_filter(seeded):
    r = search_news("银行", stock_code="000001.SZ")
    assert r["items"]
    assert all(it["stock_code"] == "000001.SZ" for it in r["items"])


def test_duplicate_article_visible_for_both_stocks(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """相同原文写入另一股票时只补关联，重复采集不增加新闻或关联。"""
    db = get_db("live")
    source_url = "test://0"
    original = db.execute("SELECT id, title FROM trade_stock_news WHERE source_url=%s", (source_url,))[0]
    monkeypatch.setattr(news_storage.news_service, "get_stock_industry", lambda _code: "测试板块")
    monkeypatch.setattr(news_storage.news_service, "fetch_stock_news", lambda *args, **kwargs: {
        "items": [{"title": original["title"], "url": source_url}],
    })

    first = news_storage.fetch_and_store_stock_news("600519.SH", pages=1, stock_name="贵州茅台", recent_overlap=True)
    repeated = news_storage.fetch_and_store_stock_news("600519.SH", pages=1, stock_name="贵州茅台", recent_overlap=True)

    assert (first, repeated) == (1, 0)
    assert db.execute("SELECT id, stock_code FROM trade_stock_news WHERE source_url=%s", (source_url,)) == [
        {"id": original["id"], "stock_code": "600438.SH"},
    ]
    for code, name in [("600438.SH", "通威股份"), ("600519.SH", "贵州茅台")]:
        news = news_storage.query_stock_news(code, page_size=100)
        matches = [item for item in news["items"] if item["url"] == source_url]
        assert [(item["id"], item["stock_code"], item["stock_name"]) for item in matches] == [
            (original["id"], code, name),
        ]
        assert any(item["id"] == original["id"] for item in search_news("光伏", stock_code=code)["items"])
    assert [item["id"] for item in search_news("光伏")["items"]].count(original["id"]) == 1


def test_search_returns_item_shape(seeded):
    r = search_news("茅台")
    assert r["items"]
    it = r["items"][0]
    for k in ("id", "stock_code", "title", "url", "sentiment", "publish_time"):
        assert k in it


def test_search_empty_keyword():
    assert search_news("") == {"keyword": "", "total": 0, "items": []}


def test_search_limit(seeded):
    r = search_news("", limit=1)   # 空词直接返回
    assert r["items"] == []
    r2 = search_news("板块", limit=1)
    assert len(r2["items"]) <= 1
