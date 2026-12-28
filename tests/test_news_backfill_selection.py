"""新闻补采按发布日期和当日已核实关注范围执行。"""
from datetime import date, datetime
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest

from client.services import fast_news, news_storage, task_registry


def test_news_scope_keeps_dates_and_normalizes_stock() -> None:
    """单股、全市场历史和关注快讯的参数不能互相串用。"""
    span = {"news_kind": "articles", "start_date": "2026-12-09", "end_date": "2026-12-10"}
    validate = task_registry._validate_collection_scope
    assert validate("news", {**span, "stock_code": "000858"}) == {**span, "stock_code": "000858.SZ"}
    assert validate("news", span) == span
    watch = {"news_kind": "watch", "trade_date": "2026-12-10"}
    assert validate("news", watch) == watch
    for bad in ({**watch, "stock_code": "600519"}, {**span, "end_date": "2026-12-08"},
                {**span, "start_date": "2026-02-30"}, {**watch, "trade_date": "2099-01-01"}):
        with pytest.raises(ValueError):
            validate("news", bad)


def test_dated_articles_read_past_filtered_pages_and_respect_both_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """首页无匹配仍须翻页，只保存所选日期的原文，未使用近期批次断点。"""
    db = MagicMock()
    monkeypatch.setattr(news_storage, "get_connection", lambda: db)
    monkeypatch.setattr(news_storage, "_ensure_stock_links", lambda: None)
    monkeypatch.setattr(news_storage.news_service, "get_stock_industry", lambda _: "")
    def item(stamp: str) -> dict[str, str]:
        return {"title": "贵州茅台", "url": "https://example.org/" + stamp, "publish_time": stamp}
    def page(stamps: list[str], matches: list[str]) -> dict[str, Any]:
        return {"raw_count": len(stamps), "raw_total": 12, "raw_dates": stamps,
                "raw_urls": ["https://example.org/" + s for s in stamps], "items": [item(s) for s in matches]}
    days = ["2026-12-11 00:00:00", "2026-12-10 23:59:59", "2026-12-09 00:00:00", "2026-12-08 23:59:59"]
    read = MagicMock(side_effect=[page(days[:1], []), page(days[1:], days[1:])])
    monkeypatch.setattr(news_storage.news_service, "fetch_stock_news", read)

    saved = news_storage.fetch_and_store_stock_news("600519.SH", stock_name="贵州茅台",
                published_range=(date(2026, 12, 9), date(2026, 12, 10)))

    assert saved == 2 and read.call_count == 2
    writes = [c.args[1][9] for c in db.cursor.return_value.execute.call_args_list]
    assert writes == [datetime.fromisoformat(day) for day in days[1:3]]
    db.commit.assert_called_once()


def test_watch_backfill_previews_missing_close_and_preserves_receipt_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史收尾只使用原日的关注代码，同时保留本次实际接收时间。"""
    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, 14, tzinfo=fast_news.SHANGHAI)
    prior = fast_news.FastNewsGap("2026-12-10T09:48:00+08:00", ["600519.SH"], "old")
    state = fast_news.FastNewsProgress("old", [], prior)
    monkeypatch.setattr(fast_news, "_load_progress", lambda stamp: state)
    monkeypatch.setattr(fast_news, "public_source_excluded", lambda *args: False)
    read = MagicMock(return_value=fast_news.FastNewsScan("close", (), 1, True))
    save = MagicMock()
    monkeypatch.setattr(fast_news, "scan_fast_news", read)
    monkeypatch.setattr(fast_news, "_save_progress", save)

    coverage = fast_news.watch_backfill_coverage(day, now=now)
    result = fast_news.backfill_watch_day(day, Event(), now=now)

    assert coverage["tail_missing"] and coverage["can_backfill"]
    assert result["remaining_windows"] == 0
    read.assert_called_once_with({"600519.SH"}, datetime(2026, 12, 10, 16, tzinfo=fast_news.SHANGHAI),
                                 "old", cursor="", since=datetime.fromisoformat(prior.cutoff))
    assert save.call_args.kwargs["received_at"] == now
    assert state.head_id == "close"


def test_unknown_watch_scope_remains_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史持仓未确认时保留缺口，不从当前账户取数。"""
    day = date(2026, 12, 9)
    missing = fast_news.FastNewsGap("2026-12-09T16:00:00+08:00", ["600519.SH"], None, scope_verified=False)
    monkeypatch.setattr(fast_news, "_load_progress", lambda stamp: fast_news.FastNewsProgress(None, [missing], missing))
    read = MagicMock()
    monkeypatch.setattr(fast_news, "scan_fast_news", read)
    coverage = fast_news.watch_backfill_coverage(day)
    result = fast_news.backfill_watch_day(day, Event())
    assert coverage["unverified_windows"] == 1 and not coverage["can_backfill"]
    assert result["postponed"] and result["remaining_windows"] == 1
    read.assert_not_called()


def test_range_failure_rolls_back_news_and_leaves_stock_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    """来源重复返回前页时，已写的文章和完成标志均不能提交。"""
    db = MagicMock()
    monkeypatch.setattr(news_storage, "get_connection", lambda: db)
    monkeypatch.setattr(news_storage, "_ensure_stock_links", lambda: None)
    monkeypatch.setattr(news_storage.news_service, "get_stock_industry", lambda _: "")
    stamp = "2026-12-10 10:00:00"
    read = MagicMock(return_value={"raw_count": 1, "raw_total": 5, "raw_dates": [stamp], "raw_urls": ["url"],
                                  "items": [{"title": "贵州茅台", "url": "url", "publish_time": stamp}]})
    monkeypatch.setattr(news_storage.news_service, "fetch_stock_news", read)

    with pytest.raises(ValueError, match="分页重复"):
        news_storage.fetch_and_store_stock_news("600519.SH", stock_name="贵州茅台", collection_date=date(2026, 12, 11),
                                                published_range=(date(2026, 12, 9), date(2026, 12, 10)))

    assert read.call_count == 2 and db.cursor.return_value.execute.call_count == 1
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_range_market_resumes_only_its_own_checkpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """从任务入口传到读写断点的日期区间必须一致，同区间已完成股票跳过。"""
    span = (date(2026, 12, 9), date(2026, 12, 10))
    read = MagicMock(return_value={"600519.SH"})
    fetch = MagicMock(return_value=2)
    monkeypatch.setattr(news_storage, "get_all_stock_codes", lambda: ["600519.SH", "000858.SZ"])
    monkeypatch.setattr(news_storage, "load_completed_news_codes", read)
    monkeypatch.setattr(news_storage, "get_stock_names_batch", lambda codes: {"000858.SZ": "五粮液"})
    monkeypatch.setattr(news_storage, "fetch_and_store_stock_news", fetch)
    ctx = task_registry.TaskContext(params={"scope": {"news_kind": "articles",
                                                      "start_date": span[0].isoformat(), "end_date": span[1].isoformat()}})
    result = task_registry._fn_news(ctx)

    batch = date.fromisoformat(result["collection_date"])
    read.assert_called_once_with(batch, published_range=span)
    fetch.assert_called_once_with("000858.SZ", stock_name="五粮液", collection_date=batch,
                                  published_range=span, cancel=ctx.cancel)
    assert (result["done"], result["resumed"], result["saved"]) == (2, 1, 2)


def test_watch_stalled_cursor_keeps_gap_and_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """无法继续翻页时保留已读位置，结果必须说明尚有缺口。"""
    now = datetime(2026, 12, 11, 14, tzinfo=fast_news.SHANGHAI)
    gap = fast_news.FastNewsGap("2026-12-10T16:00:00+08:00", ["600519.SH"], "old", "cursor")
    state = fast_news.FastNewsProgress("old", [gap], gap)
    monkeypatch.setattr(fast_news, "_load_progress", lambda _: state)
    monkeypatch.setattr(fast_news, "_save_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(fast_news, "public_source_excluded", lambda *args: False)
    scan = MagicMock(return_value=fast_news.FastNewsScan("older", (), 1, False, "cursor"))
    monkeypatch.setattr(fast_news, "scan_fast_news", scan)

    result = fast_news.backfill_watch_day(date(2026, 12, 10), Event(), now=now)

    assert result["postponed"] and result["remaining_windows"] == 1 and "分页" in result["reason"]
    assert state.head_id == "old" and state.pending[0].cursor == "cursor"
    assert scan.call_count == 1


def test_tail_does_not_apply_last_watch_scope_to_earlier_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    """流头缺失时，收尾范围也只能覆盖最后确认关注列表以后的时段。"""
    cutoff = datetime(2026, 12, 10, 16, tzinfo=fast_news.SHANGHAI)
    rows = [{"code": str(number), "showTime": f"2026-12-10 {stamp}", "title": "快讯", "stockList": ["1.600519"]}
            for number, stamp in [(3, "13:00:00"), (2, "10:00:00"), (1, "09:35:00")]]
    monkeypatch.setattr(fast_news, "_fetch_page", lambda *_args: (rows, ""))
    result = fast_news.scan_fast_news({"600519.SH"}, cutoff, since=cutoff.replace(hour=9, minute=48))
    assert result.caught_up and [item.news_id for item in result.items] == ["3", "2"]
