"""验证同一股票的共用刷新与成功检查状态。"""

from threading import Event

import pytest
from requests.exceptions import ConnectTimeout

from client.services import news_refresh


def test_same_stock_shares_request_and_reuses_recent_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """在途请求只执行一次，完成后普通请求复用，强制刷新允许重新查询。"""
    calls = []
    release = Event()

    def fetch(code: str, *, page_size: int, recent_overlap: bool) -> int:
        calls.append((code, recent_overlap))
        assert release.wait(3)
        return 1

    monkeypatch.setattr(news_refresh, "_states", {})
    monkeypatch.setattr(news_refresh, "fetch_and_store_stock_news", fetch)
    monkeypatch.setattr(news_refresh, "trigger_analyze_stock", lambda _code, **_kwargs: None)
    code = "601318.SH"
    try:
        assert news_refresh.request_stock_news_refresh(code)["status"] == "collecting"
        assert news_refresh.request_stock_news_refresh(code, force=True)["status"] == "collecting"
    finally:
        release.set()
    result = news_refresh.request_stock_news_refresh(code, wait_seconds=3)
    assert result["status"] == "completed" and result["checked_at"] and result["count"] == 1
    assert news_refresh.request_stock_news_refresh(code) == result
    assert calls == [(code, True)]
    assert news_refresh.request_stock_news_refresh(code, force=True, wait_seconds=3)["status"] == "completed"
    assert calls == [(code, True), (code, True)]


def test_failed_search_is_not_successfully_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游报错时不能把该轮记成无新增，也不能前移成功检查时间。"""
    def fetch(_code: str, *, page_size: int, recent_overlap: bool) -> int:
        raise RuntimeError("上游限流")

    monkeypatch.setattr(news_refresh, "_states", {})
    monkeypatch.setattr(news_refresh, "fetch_and_store_stock_news", fetch)
    result = news_refresh.request_stock_news_refresh("600036.SH", wait_seconds=3)
    assert result["status"] == "failed"
    assert result["checked_at"] is None and result["count"] is None


def test_news_connect_timeout_survives_refresh_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """复现东财首次连接超时，状态要能用于上游归因。"""
    def fetch(_code: str, *, page_size: int, recent_overlap: bool) -> int:
        raise ConnectTimeout("连接东财新闻超时")

    monkeypatch.setattr(news_refresh, "_states", {})
    monkeypatch.setattr(news_refresh, "fetch_and_store_stock_news", fetch)
    result = news_refresh.request_stock_news_refresh("600309.SH", wait_seconds=3)
    assert result["status"] == "failed"
    assert result["error_kind"] == "upstream_timeout"
    assert result["checked_at"] is None
