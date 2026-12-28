"""记忆工具（memory_tools）测试 — spec 43 §3.4"""
import pytest

from client.services.local_db import get_db
from client.tools import memory_tools as T


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")


def test_search_memory_empty_query():
    r = T.search_memory("  ")
    assert r["ok"] is False
    assert r["items"] == []


def test_search_memory_hits_saved_knowledge():
    from client.services.agent_memory import save_knowledge
    save_knowledge("rule", "单只股票不超过总仓位 20%", tags="仓位")
    r = T.search_memory("仓位")
    assert r["ok"] is True
    assert r["items"] and "20%" in r["items"][0]["content"]


def test_search_memory_degrades_on_service_error(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("client.services.agent_memory.search_knowledge", _boom)
    r = T.search_memory("仓位")
    assert r["ok"] is False
    assert "db down" in r["error"]


def test_save_memory_empty_content():
    r = T.save_memory("rule", "   ")
    assert r["ok"] is False
    assert "content" in r["error"]


def test_save_memory_persists():
    r = T.save_memory("lesson", "追高买入后三天内回撤 12%", "600519.SH", "追高,教训")
    assert r["ok"] is True and r["id"] > 0

    from client.services.agent_memory import list_knowledge
    items = list_knowledge()["items"]
    assert items[0]["kind"] == "lesson"
    assert items[0]["source"] == "manual"


def test_save_memory_invalid_kind_defaults_summary():
    r = T.save_memory("bogus", "随便一条")
    assert r["ok"] is True
    from client.services.agent_memory import list_knowledge
    assert list_knowledge()["items"][0]["kind"] == "summary"


def test_role_tool_pools() -> None:
    """角色归属：search 四角色可见，save 只由应用调用；归档不是 Action。

    真源是 SKILL frontmatter（`role_agents.role_tool_names`），与运行时同源。
    """
    from client.app.role_agents import ROLE_SKILLS, role_tool_names

    pools = {role: role_tool_names(role) for role in ROLE_SKILLS}
    for pool in pools.values():
        assert "search_memory" in pool
        assert "save_memory" not in pool

    # 归档没有对话内使用场景，不注册为 Action（否则会成为孤儿工具）
    assert not hasattr(T, "run_memory_archive")
    from client.tools import manager
    assert not manager.has("run_memory_archive")
