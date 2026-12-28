"""公开行情和共享通道的有界读请求。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from math import isfinite
from datetime import datetime, timezone
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import urlsplit
from typing import Callable, TypeVar

import requests

_T = TypeVar("_T")
_WORKERS = 8
_POOL = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="market-read")
_SLOTS = BoundedSemaphore(_WORKERS)
_PUBLIC_LOCK = Lock()
_PUBLIC_LIMITS: dict[str, float] = {}
_FAILURE_LIMIT = 3
_CAPABILITY_FAILURES: dict[tuple[str, str], int] = {}
_EXCLUDED_CAPABILITIES = frozenset({
    ("bse", "disclosures"), ("sse", "disclosures"), ("sse", "disclosure_pdf"),
    ("eastmoney", "stock_funds"), ("eastmoney", "sector_funds"),
})
_FAILED_READS = frozenset({
    "source_unavailable", "source_timeout", "source_rate_limited", "source_payload_invalid",
    "source_invalid_payload", "intraday_trade_date_mismatch", "disclosure_payload_invalid",
    "disclosure_date_mismatch", "disclosure_pdf_invalid", "disclosure_pdf_unavailable",
})


class MarketReadError(RuntimeError):
    """具有业务错误码及可选限流等待时间的取数失败。"""

    def __init__(self, reason: str, retry_after: float = 0.0, *, attempted: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.attempted = attempted


def public_source_excluded(upstream: str, capability: str) -> bool:
    """查询已排除的来源能力。已验证的其他能力独立使用。"""
    key = (upstream, capability)
    with _PUBLIC_LOCK:
        return key in _EXCLUDED_CAPABILITIES or _CAPABILITY_FAILURES.get(key, 0) >= _FAILURE_LIMIT


def read_public_capability(upstream: str, capability: str, fetch: Callable[[], _T]) -> _T:
    """连续三次实际读取失败后停止本进程的自动访问。"""
    if public_source_excluded(upstream, capability):
        raise MarketReadError("source_excluded", attempted=False)
    key = (upstream, capability)
    try:
        result = fetch()
    except MarketReadError as error:
        if error.attempted and error.reason in _FAILED_READS:
            with _PUBLIC_LOCK:
                failures = _CAPABILITY_FAILURES.get(key, 0) + 1
                _CAPABILITY_FAILURES[key] = min(failures, _FAILURE_LIMIT)
            if failures >= _FAILURE_LIMIT:
                raise MarketReadError("source_excluded") from error
        raise
    with _PUBLIC_LOCK:
        if _CAPABILITY_FAILURES.get(key, 0) >= _FAILURE_LIMIT:
            raise MarketReadError("source_excluded")
        _CAPABILITY_FAILURES.pop(key, None)
    return result


def within_read_budget(fetch: Callable[[], _T], timeout: float) -> _T:
    """限制本次等待及排队规模，超期调用的结果不会进入业务响应。"""
    if timeout <= 0:
        raise MarketReadError("source_timeout", attempted=False)
    if not _SLOTS.acquire(blocking=False):
        raise MarketReadError("source_busy", attempted=False)
    try:
        future = _POOL.submit(fetch)
    except RuntimeError:
        _SLOTS.release()
        raise
    future.add_done_callback(lambda _: _SLOTS.release())
    try:
        return future.result(timeout=timeout)
    except TimeoutError as error:
        raise MarketReadError("source_timeout", attempted=not future.cancel()) from error


def _retry_after(value: str) -> float:
    try:
        seconds = float(value)
        return max(0.0, seconds) if isfinite(seconds) else 0.0
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


def require_public_ready(upstream: str) -> None:
    """在已知限流等待期内跳过请求。"""
    with _PUBLIC_LOCK:
        left = _PUBLIC_LIMITS.get(upstream, 0.0) - monotonic()
    if left > 0:
        raise MarketReadError("source_rate_limited", left, attempted=False)


def check_public_rate_limit(upstream: str, status: int, retry_after: str) -> None:
    """按实际限流响应保存同一公开上游的等待时间。"""
    if status != 429:
        return
    delay = _retry_after(retry_after) or 30
    with _PUBLIC_LOCK:
        _PUBLIC_LIMITS[upstream] = max(_PUBLIC_LIMITS.get(upstream, 0.0), monotonic() + delay)
    raise MarketReadError("source_rate_limited", delay)


def public_response(url: str, timeout: float, *, direct: bool = False,
                    upstream: str | None = None, **kwargs: object) -> requests.Response:
    """同一公开上游共用限流时间，直接返回冷却中的业务状态。"""
    key = upstream or (urlsplit(url).hostname or "")
    require_public_ready(key)
    try:
        limits = (min(timeout, 1.0), timeout)
        if direct:
            with requests.Session() as session:
                session.trust_env = False
                response = session.get(url, timeout=limits, **kwargs)
        else:
            response = requests.get(url, timeout=limits, **kwargs)
        check_public_rate_limit(key, response.status_code, response.headers.get("Retry-After", ""))
        response.raise_for_status()
        return response
    except requests.Timeout as error:
        raise MarketReadError("source_timeout") from error
    except requests.RequestException as error:
        raise MarketReadError("source_unavailable") from error
