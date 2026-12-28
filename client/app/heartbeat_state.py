"""进程内数据源心跳状态。

独立模块存放，避免 `python -m client.app.server` 运行时 `__main__` 与
`client.app.server` 被分别导入而产生两份状态（设置页保存后写入一份、
健康接口读另一份）。
"""
from typing import Any

heartbeat_status: dict[str, Any] = {
    "connected": False,
    "disabled": False,
    "source": "",
    "account_id": "",
    "last_check": "",
    "error": "",
}
