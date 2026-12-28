"""通知中心（notification）测试"""
import pytest

from client.services.local_db import get_db
from client.services import notification as N


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM app_notification")
    yield
    get_db("live").execute_update("DELETE FROM app_notification")


def test_create_and_list():
    nid = N.create_notification("success", "成交", "买入 600519 1000 股", "sim")
    assert nid > 0
    items = N.list_notifications()
    assert items[0]["id"] == nid
    assert items[0]["title"] == "成交"
    assert items[0]["level"] == "success"
    assert items[0]["is_read"] is False


def test_bad_level_defaults_info():
    N.create_notification("bogus", "t")
    assert N.list_notifications()[0]["level"] == "info"


def test_unread_count_and_mark_read():
    N.create_notification("info", "a")
    N.create_notification("info", "b")
    assert N.unread_count() == 2
    items = N.list_notifications()
    assert N.mark_read(items[0]["id"]) is True
    assert N.unread_count() == 1


def test_mark_all_read():
    N.create_notification("info", "a")
    N.create_notification("info", "b")
    assert N.mark_all_read() == 2
    assert N.unread_count() == 0


def test_unread_only_filter():
    a = N.create_notification("info", "a")
    N.create_notification("info", "b")
    N.mark_read(a)
    only = N.list_notifications(unread_only=True)
    assert len(only) == 1
    assert all(not it["is_read"] for it in only)
