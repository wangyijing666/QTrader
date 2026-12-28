"""LLM 熔断与通用滑动窗口限流（spec 39 P2/P3）。"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)


class CircuitBreakerOpenError(RuntimeError):
    """LLM 熔断器处于 OPEN 状态。"""


def _publish_breaker_state(state: str) -> None:
    try:
        from client.infra.metrics import set_llm_breaker_open
        set_llm_breaker_open(state == "OPEN")
    except Exception:
        pass


class CircuitBreaker:
    """线程安全熔断器：CLOSED → OPEN → HALF_OPEN → CLOSED。"""

    def __init__(self, failure_threshold: int = 5,
                 recovery_seconds: float = 30.0) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_seconds = max(0.0, float(recovery_seconds))
        self._lock = threading.RLock()
        self._state = "CLOSED"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            if self._state == "OPEN" and (
                    time.monotonic() - self._opened_at >= self.recovery_seconds):
                self._state = "HALF_OPEN"
                self._probe_in_flight = False
            return self._state

    def allow_request(self) -> bool:
        with self._lock:
            state = self.state
            if state == "CLOSED":
                return True
            if state == "HALF_OPEN" and not self._probe_in_flight:
                self._probe_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._state = "CLOSED"
            self._failures = 0
            self._probe_in_flight = False
            _publish_breaker_state("CLOSED")
            logger.info("[BREAKER] LLM 熔断器恢复 CLOSED")

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == "HALF_OPEN" or self._failures >= self.failure_threshold:
                previous = self._state
                self._state = "OPEN"
                self._opened_at = time.monotonic()
                self._probe_in_flight = False
                _publish_breaker_state("OPEN")
                logger.info("[BREAKER] LLM 状态 %s → OPEN（失败 %d 次）",
                            previous, self._failures)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"state": self.state, "failures": self._failures,
                    "failure_threshold": self.failure_threshold,
                    "recovery_seconds": self.recovery_seconds,
                    "opened_at": self._opened_at or None}

    def release_probe(self) -> None:
        """本地校验或预算拒绝时允许下一次半开探测。"""
        with self._lock:
            if self._state == "HALF_OPEN":
                self._probe_in_flight = False

    def reset(self) -> None:
        with self._lock:
            self._state = "CLOSED"
            self._failures = 0
            self._opened_at = 0.0
            self._probe_in_flight = False
            _publish_breaker_state("CLOSED")


class RateLimiter:
    """线程安全滑动窗口限流器，支持 "60/minute" 与 "10/second"。"""

    _PERIODS = {"second": 1.0, "minute": 60.0, "hour": 3600.0}

    def __init__(self, rule: str = "60/minute") -> None:
        self.rule = rule
        count_text, period = rule.split("/", 1)
        self.limit = max(1, int(count_text))
        self.window = self._PERIODS.get(period.strip().lower())
        if self.window is None:
            raise ValueError(f"不支持的限流周期: {period}")
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.RLock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            q = self._events.setdefault(str(key), deque())
            cutoff = now - self.window
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def remaining(self, key: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            q = self._events.get(str(key), deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            return max(0, self.limit - len(q))


def _resilience_config() -> dict[str, Any]:
    try:
        from client.services.app_config import load_settings
        agent = load_settings().get("agent") or {}
        value = agent.get("resilience") if isinstance(agent, dict) else {}
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


_llm_breaker: CircuitBreaker | None = None
_breaker_lock = threading.Lock()


def get_llm_breaker() -> CircuitBreaker:
    global _llm_breaker
    with _breaker_lock:
        if _llm_breaker is None:
            cfg = _resilience_config()
            _llm_breaker = CircuitBreaker(
                failure_threshold=int(cfg.get("llm_failure_threshold", 5)),
                recovery_seconds=float(cfg.get("llm_recovery_seconds", 30)),
            )
        return _llm_breaker


def llm_retry_settings() -> tuple[int, float]:
    cfg = _resilience_config()
    return max(0, int(cfg.get("llm_max_retries", 2))), max(
        0.0, float(cfg.get("llm_retry_backoff_seconds", 0.5)))


def tool_rate_limit_rule() -> str:
    return str(_resilience_config().get("tool_rate_limit") or "60/minute")
