"""熔断器与限流器测试（spec 39）。"""
import pytest

from client.services.resilience import CircuitBreaker, RateLimiter

pytestmark = [pytest.mark.unit, pytest.mark.agent]


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


def test_breaker_opens_after_threshold(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("client.services.resilience.time.monotonic", clock)
    b = CircuitBreaker(failure_threshold=2, recovery_seconds=30)
    assert b.allow_request() is True
    b.record_failure()
    assert b.state == "CLOSED"
    b.record_failure()
    assert b.state == "OPEN"
    assert b.allow_request() is False


def test_breaker_half_open_probe_and_recovery(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("client.services.resilience.time.monotonic", clock)
    b = CircuitBreaker(failure_threshold=1, recovery_seconds=10)
    b.record_failure()
    clock.value = 11
    assert b.allow_request() is True
    assert b.state == "HALF_OPEN"
    assert b.allow_request() is False
    b.record_success()
    assert b.state == "CLOSED"
    assert b.allow_request() is True


def test_rate_limiter_sliding_window():
    r = RateLimiter("2/minute")
    assert r.allow("tool", now=0) is True
    assert r.allow("tool", now=1) is True
    assert r.allow("tool", now=2) is False
    assert r.allow("tool", now=61) is True
    assert r.remaining("tool", now=61) == 1
    assert r.allow("other", now=61) is True
