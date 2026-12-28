"""页面与 Agent 共用的单股按需新闻刷新。"""

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from datetime import datetime
import logging
from threading import Lock
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from requests.exceptions import Timeout as RequestTimeout

from client.infra import execution_evidence as observe
from client.services.news_analyzer import is_analyzing_stock, trigger_analyze_stock
from client.services.news_storage import PartialNewsRefresh, fetch_and_store_stock_news

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
NEWS_FRESH_SECONDS = 300
_MAX_PENDING = 16
_lock = Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stock-news")


@dataclass
class _Refresh:
    """单股刷新状态；完成采集与完成精析分开。"""

    status: str = "idle"
    checked_at: str | None = None
    checked_monotonic: float = 0.0
    count: int | None = None
    error_kind: str | None = None
    future: Future[None] | None = None


_states: dict[str, _Refresh] = {}


def _snapshot(code: str, state: _Refresh) -> dict[str, Any]:
    return {"status": state.status, "checked_at": state.checked_at, "count": state.count,
            "error_kind": state.error_kind,
            "analyzing": is_analyzing_stock(code), "collecting": state.status == "collecting"}


def stock_news_refresh_status(code: str) -> dict[str, Any]:
    """返回该股本进程中的采集状态，查询本身不触发采集。"""
    with _lock:
        return _snapshot(code, _states.get(code) or _Refresh())


def _collect(code: str, state: _Refresh, origin_trace_id: str | None) -> None:
    status = "completed"
    error_kind = None
    try:
        count = fetch_and_store_stock_news(code, page_size=10, recent_overlap=True)
    except PartialNewsRefresh as exc:
        status, count = "partial", exc.count
        error_kind = ("upstream_timeout" if isinstance(exc.__cause__, (TimeoutError, RequestTimeout))
                      else "news_refresh_partial")
        logger.warning("个股新闻按需采集未完成全部请求页：%s，已入库 %d 条", code, count)
    except Exception as exc:
        logger.exception("个股新闻按需采集失败：%s", code)
        with _lock:
            state.status, state.count = "failed", None
            state.error_kind = ("upstream_timeout" if isinstance(exc, (TimeoutError, RequestTimeout))
                                else "news_refresh_failed")
        return

    try:
        trigger_analyze_stock(code, origin_trace_id=origin_trace_id)
    except Exception:
        logger.exception("个股新闻精析启动失败：%s", code)
    with _lock:
        state.status, state.count = status, count
        state.error_kind = error_kind
        if status == "completed":
            state.checked_at = datetime.now(_SHANGHAI).isoformat(timespec="seconds")
            state.checked_monotonic = monotonic()


def request_stock_news_refresh(code: str, *, force: bool = False,
                               wait_seconds: float = 0) -> dict[str, Any]:
    """复用同股在途采集和五分钟内的成功检查，可限时等待。"""
    origin = observe.current_run()
    if origin is not None:
        observe.record("news.refresh.requested", {"stock_code": code, "force": force}, label="news_refresh_request")
    with _lock:
        state = _states.setdefault(code, _Refresh())
        if state.status == "collecting":
            future = state.future
        elif not force and state.status == "completed" and monotonic() - state.checked_monotonic < NEWS_FRESH_SECONDS:
            return _snapshot(code, state)
        elif sum(s.status == "collecting" for s in _states.values()) >= _MAX_PENDING:
            state.status, state.count = "busy", None
            state.error_kind = "news_refresh_busy"
            return _snapshot(code, state)
        else:
            state.status, state.count = "collecting", None
            state.error_kind = None
            future = state.future = _pool.submit(_collect, code, state, origin.trace_id if origin is not None else None)
    if wait_seconds and future is not None:
        try:
            future.result(timeout=wait_seconds)
        except TimeoutError:
            pass
    return stock_news_refresh_status(code)
