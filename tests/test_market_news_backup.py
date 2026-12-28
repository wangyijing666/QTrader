"""财联社真实时间、目标证券和备源覆盖口径。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from client.services.market_news_backup import parse_cls_public
from client.services.market_quote_time import BEIJING


def test_cls_public_has_independent_coverage_and_exact_security_matches() -> None:
    now = datetime(2026, 11, 26, 14, 0, tzinfo=BEIJING)
    rows = [
        {"id": 90, "ctime": int(now.timestamp()), "title": "公司公告", "stock_list": [{"stock_code": "sh600519"}]},
        {"id": 80, "ctime": int((now - timedelta(minutes=10)).timestamp()),
         "brief": "宏观快讯", "stock_list": [{"stock_code": "600519"}]},
    ]
    payload = {"props": {"initialState": {"roll_data": rows}}}
    html = "<script>__NEXT_DATA__ = " + json.dumps(payload) + ";</script>"
    feed = parse_cls_public(html, {"600519.SH"}, now)
    assert feed.cursor == "90"
    assert feed.items[0]["stock_codes"] == ["600519.SH"]
    assert feed.items[1]["stock_codes"] == []
    assert feed.items[0]["url"] == "https://www.cls.cn/detail/90"
    assert feed.covered_from == now.replace(tzinfo=None) - timedelta(minutes=10)


@pytest.mark.parametrize("offset, expected_status", [
    (timedelta(hours=-1), "partial"),
    (timedelta(hours=1), "empty"),
])
def test_valid_page_outside_requested_news_window_does_not_retire_source(
    monkeypatch: pytest.MonkeyPatch, offset: timedelta, expected_status: str,
) -> None:
    """真实列表没落在目标窗口时，按覆盖或无新增记录。"""
    from client.services import market_news_backup, market_read_budget

    started = datetime.now(BEIJING).replace(tzinfo=None)
    article_time = datetime(2026, 11, 26, 12, tzinfo=BEIJING)
    cutoff = article_time + offset
    since = cutoff - timedelta(minutes=2)
    payload = {"props": {"initialState": {"roll_data": [
        {"id": 90, "ctime": int(article_time.timestamp()), "title": "新闻样本"},
    ]}}}
    html = "<script>__NEXT_DATA__ = " + json.dumps(payload) + ";</script>"
    requests = []
    statements = []

    def fetch(url: str, timeout: float) -> SimpleNamespace:
        requests.append(url)
        return SimpleNamespace(content=html.encode("utf-8"))

    monkeypatch.setattr(market_read_budget, "_CAPABILITY_FAILURES", {})
    monkeypatch.setattr(market_news_backup, "ensure_news_backup", lambda: None)
    monkeypatch.setattr(market_news_backup, "public_response", fetch)
    monkeypatch.setattr(market_news_backup, "get_db", lambda _mode: SimpleNamespace(execute_tx=statements.extend))

    for _ in range(4):
        assert market_news_backup.collect_cls_news(set(), cutoff, since) == 0

    assert len(requests) == len(statements) == 4
    assert not market_read_budget.public_source_excluded("cls", "fast_news")
    reason = "source_coverage_partial" if expected_status == "partial" else None
    assert all(values[-2:] == (expected_status, reason) for _, values in statements)
    finished = datetime.now(BEIJING).replace(tzinfo=None)
    assert all(started <= values[5] <= finished for _, values in statements)


def test_same_original_merges_sources_and_same_title_with_another_original_stays_separate() -> None:
    """同一原文只出现一次，独立原文即使标题相同也继续显示。"""
    from client.services import fast_news, market_news_backup
    from client.services.db_pool import DB_CONFIG

    assert str(DB_CONFIG["database"]).endswith("_test")
    news_id = str(uuid4().int)[:24]
    title = "快讯原文去重 " + news_id
    code = "001998.SZ"
    now = datetime(2026, 11, 26, 15, tzinfo=BEIJING)
    saved_at = now.replace(tzinfo=None)
    original = f"https://finance.eastmoney.com/a/{news_id}.html"
    duplicate = f"cls:{news_id}"
    separate = f"cls:{int(news_id) + 1}"
    db = fast_news.get_db("live")

    fast_news._ensure_receipts()
    market_news_backup.ensure_news_backup()
    try:
        primary = fast_news.FastNews(news_id, saved_at, title, "", (code,))
        db.execute_tx([
            (fast_news._INSERT, fast_news._insert_args(primary, now)),
            (market_news_backup._INSERT, (duplicate, saved_at, saved_at, title, "", original,
                                         json.dumps([code]), "source_unavailable")),
            (market_news_backup._INSERT, (separate, saved_at, saved_at, title, "",
                                         f"https://www.cls.cn/detail/{int(news_id) + 1}",
                                         json.dumps([code]), "source_unavailable")),
        ])
        items = [item for item in fast_news.query_fast_news(code) if item["title"] == title]
        assert len(items) == 2
        assert {item["news_id"]: item["sources"] for item in items} == {
            news_id: ["eastmoney", "cls"], separate: ["cls"],
        }
    finally:
        db.execute_update("DELETE FROM trade_fast_news WHERE news_id=%s", (news_id,))
        db.execute_update("DELETE FROM trade_fast_news_backup WHERE news_id IN (%s,%s)", (duplicate, separate))
