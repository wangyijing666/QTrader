"""对话后记忆归档钩子测试 — spec 43 §3.5"""
import time

import pytest

from client.app import chat_api


@pytest.fixture(autouse=True)
def reset_lock():
    """确保每个用例结束时锁是释放的（防重入用例会手动 acquire）"""
    yield
    if chat_api._ARCHIVE_LOCK.locked():
        chat_api._ARCHIVE_LOCK.release()


def test_auto_archive_follows_switch(monkeypatch):
    """开关读取 memory.auto_archive；默认由 settings.yaml 决定（2026-12-12 起为 true）"""
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"auto_archive": False} if name == "memory" else {})
    assert chat_api._auto_archive_enabled() is False


def test_auto_archive_enabled_reads_config(monkeypatch):
    monkeypatch.setattr(
        "client.services.app_config.section",
        lambda name: {"auto_archive": True} if name == "memory" else {})
    assert chat_api._auto_archive_enabled() is True


def test_auto_archive_config_error_treated_as_disabled(monkeypatch):
    def _boom(name):
        raise RuntimeError("config broken")

    monkeypatch.setattr("client.services.app_config.section", _boom)
    assert chat_api._auto_archive_enabled() is False


def _wait_unlocked(timeout: float = 2.0) -> None:
    deadline = time.time() + timeout
    while chat_api._ARCHIVE_LOCK.locked() and time.time() < deadline:
        time.sleep(0.01)


def test_auto_archive_runs_archive_then_embed(monkeypatch):
    calls: list = []
    monkeypatch.setattr("client.services.agent_memory.archive_sessions",
                        lambda limit=1, **kwargs: calls.append(("archive", limit, kwargs.get("mode")))
                        or 1)
    monkeypatch.setattr("client.services.agent_memory.embed_pending_knowledge",
                        lambda limit=50: calls.append(("embed", limit)) or 1)
    monkeypatch.setattr("client.services.agent_memory.purge_expired_knowledge",
                        lambda: calls.append(("purge",)) and 0)

    chat_api._auto_archive_async()
    for _ in range(200):
        if len(calls) >= 3:
            break
        time.sleep(0.01)

    assert calls == [("archive", 1, "auto"), ("embed", 50), ("purge",)]
    _wait_unlocked()


def test_auto_archive_skips_embed_when_nothing_archived(monkeypatch):
    calls: list = []
    monkeypatch.setattr("client.services.agent_memory.archive_sessions",
                        lambda limit=1, **kwargs: calls.append("archive") or 0)
    monkeypatch.setattr("client.services.agent_memory.embed_pending_knowledge",
                        lambda limit=50: calls.append("embed") or 0)
    monkeypatch.setattr("client.services.agent_memory.purge_expired_knowledge",
                        lambda: calls.append("purge") or 0)

    chat_api._auto_archive_async()
    for _ in range(200):
        if "purge" in calls:
            break
        time.sleep(0.01)
    assert calls == ["archive", "purge"]
    _wait_unlocked()


def test_auto_archive_is_reentrant_guarded(monkeypatch):
    calls: list = []
    monkeypatch.setattr("client.services.agent_memory.archive_sessions",
                        lambda limit=1, **kwargs: calls.append(1) or 0)
    monkeypatch.setattr("client.services.agent_memory.embed_pending_knowledge",
                        lambda limit=50: 0)

    chat_api._ARCHIVE_LOCK.acquire()
    try:
        chat_api._auto_archive_async()
        time.sleep(0.15)
        assert calls == []
    finally:
        chat_api._ARCHIVE_LOCK.release()


def test_auto_archive_never_raises(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("archive exploded")

    monkeypatch.setattr("client.services.agent_memory.archive_sessions", _boom)
    chat_api._auto_archive_async()
    _wait_unlocked()
    # 锁必须已释放，后续归档仍能执行
    assert chat_api._ARCHIVE_LOCK.locked() is False
