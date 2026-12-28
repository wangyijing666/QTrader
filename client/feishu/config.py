"""已弃用的飞书驱动在读取本机凭据之前终止。"""
from . import RETIRED_REASON


def load_feishu_config() -> dict[str, str]:
    """旧调用直接获得停用原因。"""
    raise RuntimeError(RETIRED_REASON)
