"""在后台发现配置中的 MCP 工具，提供单服务重试与最近一次发现状态。"""
from __future__ import annotations

import logging
from threading import Lock, Thread
from typing import Literal, TypedDict

from client.services.mcp_client import load_mcp_config
from client.tools import manager, mcp_tools

logger = logging.getLogger(__name__)

DiscoveryState = Literal["idle", "connecting", "ready", "failed"]


class ServerStatus(TypedDict):
    """设置页可见的服务状态，只有展示和重试所需的字段。"""

    name: str
    label: str
    status: DiscoveryState
    tool_count: int
    message: str


_states: dict[str, ServerStatus] = {}
_lock = Lock()
_publish_lock = Lock()


def _status(server: dict, status: DiscoveryState, *, tool_count: int = 0,
            message: str = "") -> ServerStatus:
    return ServerStatus(name=server["name"], label=server["label"], status=status,
                        tool_count=tool_count, message=message)


def get_status() -> dict:
    """读取已配置服务的最近一次发现状态，不发起网络连接。"""
    config = load_mcp_config()
    with _lock:
        servers = [_states.get(server["name"], _status(server, "idle"))
                   for server in config["servers"]]
    return {"enabled": config["enabled"], "servers": servers}


def _discover(server: dict) -> None:
    name = server["name"]
    try:
        discovered = mcp_tools.connect_server(server).discover_tools()
        with _publish_lock:
            new_actions, count = mcp_tools.register_discovered_tools(
                manager, discovered, server=server, server_name=name, url=server.get("url", ""),
            )
            if new_actions:
                from client.app.role_agents import invalidate_roles_for_tools

                mcp_tools.sync_labels()
                invalidate_roles_for_tools({action.name for action in new_actions})
        result = _status(server, "ready", tool_count=count)
        logger.info("[MCP] %s 工具发现成功，可用工具 %d 个", name, count)
    except TimeoutError:
        result = _status(server, "failed", message=f"工具发现超时（{server['timeout']} 秒）")
    except ImportError:
        result = _status(server, "failed", message="MCP 客户端依赖缺失或无法导入")
    except Exception as exc:
        # 客户端异常可能包含服务地址和凭据，状态与日志只记录错误类型。
        logger.warning("[MCP] %s 工具发现失败，异常类型 %s", name, type(exc).__name__)
        result = _status(server, "failed", message="连接或工具发现失败")

    if result["status"] == "failed":
        logger.warning("[MCP] %s %s", name, result["message"])
    with _lock:
        _states[name] = result


def _start(server: dict) -> ServerStatus:
    """启动一次发现，同一服务的并发请求共享正在进行的尝试。"""
    name = server["name"]
    with _lock:
        current = _states.get(name)
        if current is not None and current["status"] == "connecting":
            return current
        pending = _status(server, "connecting")
        _states[name] = pending
        try:
            Thread(target=_discover, args=(server,), name=f"mcp-discovery-{name}", daemon=True).start()
        except RuntimeError:
            pending = _status(server, "failed", message="无法启动 MCP 连接任务")
            _states[name] = pending
            logger.warning("[MCP] %s %s", name, pending["message"])
        return pending


def start_discovery() -> None:
    """由启动入口调度所有已启用的服务，立即返回。"""
    for server in load_mcp_config()["servers"]:
        _start(server)


def retry_server(name: str) -> ServerStatus | None:
    """按配置名称重新发现单个服务，未知或已停用的服务不执行。"""
    for server in load_mcp_config()["servers"]:
        if server["name"] == name:
            return _start(server)
    return None
