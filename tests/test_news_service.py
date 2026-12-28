"""
新闻服务层测试

覆盖 client.services.news_service 的逻辑和外部请求契约：
  - _clean_code：代码后缀清理
  - resolve_stock_code：代码/名称规范化（标准代码原样、中文名经 suggest 转代码）
  - _strip_html：标题去 HTML 标签
  - fetch_stock_news：分页参数、时间排序和标题过滤
"""
import json
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from requests import ConnectTimeout, ConnectionError, ReadTimeout, Response
from urllib3.exceptions import NewConnectionError, ReadTimeoutError

pytestmark = pytest.mark.unit

from client.services import news_service as ns


class TestCleanCode:
    """600519.SH → 600519"""

    def test_sh(self):
        assert ns._clean_code("600519.SH") == "600519"

    def test_sz(self):
        assert ns._clean_code("000001.SZ") == "000001"

    def test_bj_unchanged(self):
        """北交所搜索与标题匹配必须使用六位代码。"""
        assert ns._clean_code("920002.BJ") == "920002"

    def test_already_clean(self):
        assert ns._clean_code("600519") == "600519"


class TestResolveStockCode:
    """代码/名称规范化"""

    def test_standard_code(self):
        assert ns.resolve_stock_code("600519.SH") == "600519.SH"

    def test_lowercase_suffix(self):
        """小写后缀统一转大写"""
        assert ns.resolve_stock_code("600519.sh") == "600519.SH"

    def test_6digit_without_suffix_raises(self):
        """纯 6 位数字需带交易所后缀"""
        with pytest.raises(ValueError):
            ns.resolve_stock_code("600519")

    def test_chinese_name_resolves(self, monkeypatch):
        """中文名称经 suggest 转代码"""
        monkeypatch.setattr(ns, "_suggest_stock_code", lambda q: "600519.SH")
        assert ns.resolve_stock_code("贵州茅台") == "600519.SH"

    def test_unknown_raises(self, monkeypatch):
        """无法识别 → ValueError"""
        monkeypatch.setattr(ns, "_suggest_stock_code", lambda q: "")
        with pytest.raises(ValueError):
            ns.resolve_stock_code("不存在的股票")

    def test_empty_raises(self, monkeypatch):
        monkeypatch.setattr(ns, "_suggest_stock_code", lambda q: "")
        with pytest.raises(ValueError):
            ns.resolve_stock_code("")

    def test_none_raises(self, monkeypatch):
        monkeypatch.setattr(ns, "_suggest_stock_code", lambda q: "")
        with pytest.raises(ValueError):
            ns.resolve_stock_code(None)

    def test_whitespace_trimmed(self):
        assert ns.resolve_stock_code("  600519.SH  ") == "600519.SH"


class TestStripHtml:
    """去 HTML 标签"""

    def test_em_tag(self):
        assert ns._strip_html("<em>贵州</em>茅台") == "贵州茅台"

    def test_no_tags(self):
        assert ns._strip_html("贵州茅台发布公告") == "贵州茅台发布公告"

    def test_empty(self):
        assert ns._strip_html("") == ""


def test_fetch_stock_news_paginates_in_publish_time_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """页码和时间排序由资讯子参数传递，原有标题过滤继续生效。"""
    from time import monotonic

    queries: list[dict[str, Any]] = []
    starts: list[float] = []
    timeouts: list[int | tuple[int, int]] = []
    articles = {
        1: [
            {"title": "<em>中兴通讯</em>发布公告", "url": "https://example.com/news/1"},
            {"title": "通信板块走强", "content": "正文提到中兴通讯", "url": "https://example.com/news/2"},
        ],
        2: [{"title": "000063发布业绩说明", "url": "https://example.com/news/3"}],
    }

    def get(_url: str, *, headers: dict[str, str], params: dict[str, str],
            timeout: int | tuple[int, int], hooks: dict[str, Any]) -> SimpleNamespace:
        starts.append(monotonic())
        timeouts.append(timeout)
        request = json.loads(params["param"])
        query = request.get("param", {}).get("cmsArticleWebOld", {})
        queries.append(query)
        data = {"code": 0, "result": {"cmsArticleWebOld": articles[query.get("pageIndex", 1)]}}
        return SimpleNamespace(text=f"jQuery({json.dumps(data)})", status_code=200, raise_for_status=lambda: None)

    monkeypatch.setattr(ns, "_request_gate", ns._RequestGate())
    monkeypatch.setattr(ns.requests, "get", get)

    first = ns.fetch_stock_news("000063.SZ", page=1, page_size=12, stock_name="中兴通讯")
    second = ns.fetch_stock_news("000063.SZ", page=2, page_size=12, stock_name="中兴通讯", foreground=False)

    assert [(q.get("pageIndex"), q.get("pageSize"), q.get("sort")) for q in queries] == [
        (1, 12, "time"), (2, 12, "time"),
    ]
    assert first is not None and second is not None
    assert [item["url"] for item in first["items"]] == ["https://example.com/news/1"]
    assert [item["url"] for item in second["items"]] == ["https://example.com/news/3"]
    assert starts[1] - starts[0] >= 0.99
    assert timeouts == [8, (8, 20)]


@pytest.mark.parametrize(("error", "kind", "exception_name", "detail"), [
    (ConnectTimeout("连接等待超时"), "connect_timeout", "ConnectTimeout", "连接等待超时"),
    (ReadTimeout("读取响应超时"), "read_timeout", "ReadTimeout", "读取响应超时"),
    (ConnectionError(ReadTimeoutError(None, "/search/jsonp", "读取正文超时")),
     "read_timeout", "ConnectionError -> ReadTimeoutError", "读取正文超时"),
    (ConnectionError(NewConnectionError(None, "连接被拒绝")),
     "request_error", "ConnectionError -> NewConnectionError", "连接被拒绝"),
])
def test_stock_news_failure_logs_original_transport_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error: Exception, kind: str, exception_name: str, detail: str,
) -> None:
    """请求异常原样抛出，日志区分连接、读取和非超时网络错误。"""
    send = Mock(side_effect=error)
    monkeypatch.setattr(ns, "_request_gate", ns._RequestGate())
    monkeypatch.setattr(ns.requests, "get", send)

    with pytest.raises(type(error)) as failure:
        ns.fetch_stock_news("600309.SH", page=2, stock_name="万华化学")

    assert failure.value is error
    assert re.search(r"code=600309\.SH page=2 elapsed_ms=\d+\.\d", caplog.text)
    assert f"kind={kind} http_status=- exception={exception_name}" in caplog.text
    assert detail in caplog.text
    send.assert_called_once()


def test_stock_news_body_timeout_keeps_http_status(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """收到响应头后读取正文超时，日志保留已收到的 HTTP 状态码。"""
    def get(_url: str, *, hooks: dict[str, Any], **_kwargs: Any) -> Response:
        response = Response()
        response.status_code = 200
        for hook in hooks["response"]:
            hook(response)
        raise ConnectionError(ReadTimeoutError(None, "/search/jsonp", "读取正文超时"))

    monkeypatch.setattr(ns, "_request_gate", ns._RequestGate())
    monkeypatch.setattr(ns.requests, "get", get)

    with pytest.raises(ConnectionError):
        ns.fetch_stock_news("600309.SH", page=2, stock_name="万华化学")

    assert "kind=read_timeout http_status=200 exception=ConnectionError -> ReadTimeoutError" in caplog.text


def test_rate_limit_cooldown_blocks_following_requests(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """一次 429 后，后台和前台均不得在 Retry-After 期间发送新请求。"""
    send = Mock(return_value=SimpleNamespace(status_code=429, headers={"Retry-After": "30"}))
    monkeypatch.setattr(ns, "_request_gate", ns._RequestGate())
    monkeypatch.setattr(ns.requests, "get", send)

    with pytest.raises(ns.NewsRateLimited, match="HTTP 429"):
        ns.fetch_stock_news("000063.SZ", page=2, stock_name="中兴通讯", foreground=False)
    with pytest.raises(ns.NewsRateLimited, match="剩余等待"):
        ns.fetch_stock_news("000063.SZ", stock_name="中兴通讯")

    send.assert_called_once()
    records = [record.getMessage() for record in caplog.records if record.name == ns.__name__]
    assert len(records) == 2
    assert re.search(r"code=000063\.SZ page=2 elapsed_ms=\d+\.\d", records[0])
    assert "kind=rate_limited http_status=429 exception=NewsRateLimited" in records[0]
    assert "kind=cooldown http_status=- exception=NewsRateLimited" in records[1]


def test_foreground_gets_next_request_when_both_are_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """后台先进入等待也要让位给随后排队的前台请求。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread

    gate = ns._RequestGate()
    background_waiting, foreground_waiting = Event(), Event()
    order: list[str] = []
    original_wait = gate._condition.wait

    def wait(timeout: float | None = None) -> bool:
        event = foreground_waiting if current_thread().name.startswith("foreground") else background_waiting
        event.set()
        return original_wait(timeout)

    def request(name: str) -> None:
        with gate.request(foreground=name == "foreground"):
            order.append(name)

    monkeypatch.setattr(gate._condition, "wait", wait)
    with ThreadPoolExecutor(1, "background") as background, ThreadPoolExecutor(1, "foreground") as foreground:
        with gate.request(foreground=False):
            queued_background = background.submit(request, "background")
            assert background_waiting.wait(2)
            queued_foreground = foreground.submit(request, "foreground")
            assert foreground_waiting.wait(2)
        queued_background.result(3)
        queued_foreground.result(3)

    assert order == ["foreground", "background"]


def test_public_suggest_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    """公共名称查询仅发送搜索词、类型和条数。"""
    response = SimpleNamespace(json=lambda: {"QuotationCodeTable": {"Data": []}})
    getter = Mock(return_value=response)
    monkeypatch.setattr(ns.requests, "get", getter)
    ns._suggest_stock_code("银行")
    assert set(getter.call_args.kwargs["params"]) == {"input", "type", "count"}
