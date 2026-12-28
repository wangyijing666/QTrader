"""ActionManager 元数据与限流测试。"""
from client.tools.action_manager import ActionManager


def test_action_metadata_defaults_and_rate_limit():
    manager = ActionManager(rate_limit="2/minute")

    def ping() -> dict:
        return {"data": "pong"}

    manager.register(ping, tags=["diagnostic"], version="1.2.3", timeout_seconds=5)
    meta = manager.get_metadata("ping")
    assert meta["version"] == "1.2.3"
    assert meta["category"] == "diagnostic"
    assert meta["timeout_seconds"] == 5
    assert manager.call("ping") == {"data": "pong"}
    assert manager.call("ping") == {"data": "pong"}
    assert manager.call("ping") == {"error": "工具 [ping] 调用频率超限"}
