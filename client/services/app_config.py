"""统一配置读取入口（六轮 P2-2）

背景：审查发现 **11 个模块各自实现「读 client/settings.yaml」**（`server.py`、
`settings_api.py`、`agent.py`、`chat_api.py`、`logging_setup.py`、`data_source.py`、
`news_analyzer.py`、`order_proposal.py`、`qmt_shared_client.py`、`catalyst_collector.py`、
`task_scheduler.py`），且缺失时的行为各不相同（有的 print、有的 raise、有的静默
返回 `{}`）。更严重的是 `trade` 节的费率配置（`commission_rate` / `stamp_tax_rate` /
`transfer_fee_rate`）在 `client/` 中**零引用** —— 属于"死配置"，回测里跑的是
另一套硬编码费率。

本模块提供唯一的读取入口；调用方仍各自决定缺失时的降级策略，但至少**路径与
解析逻辑只有一份**。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# client/services/app_config.py → parents[2] = 仓库根
_SETTINGS_PATH = Path(__file__).resolve().parents[2] / "client" / "settings.yaml"

_cache: dict[str, Any] = {}
_cache_loaded = False
_load_error: str | None = None


def settings_path() -> Path:
    """settings.yaml 的绝对路径（便于测试替换/断言）"""
    return _SETTINGS_PATH


def mask_secret(secret: Any) -> str:
    """凭据只展示少量首尾字符，短值全遮，未配置时返回空串。"""
    s = str(secret or "")
    if not s:
        return ""
    if len(s) <= 6:
        return "*" * len(s)
    return f"{s[:3]}{'*' * max(len(s) - 5, 3)}{s[-2:]}"


def load_settings(force: bool = False) -> dict[str, Any]:
    """读取并缓存 settings.yaml（解析失败返回空 dict，不抛异常）

    进程内缓存：配置在运行期不热更新（改配置需重启），避免每处调用都读盘。
    """
    global _cache, _cache_loaded, _load_error
    if _cache_loaded and not force:
        return _cache
    cfg: dict[str, Any] = {}
    _load_error = None
    try:
        import yaml
        if _SETTINGS_PATH.exists():
            with open(_SETTINGS_PATH, encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if isinstance(loaded, dict):
                cfg = loaded
            else:
                _load_error = "配置文件必须是映射"
    except Exception as e:  # noqa: BLE001 — 配置不可读时各调用方走自身默认值
        _load_error = "无法解析配置文件"
        logger.warning("[配置] 读取 settings.yaml 失败，使用各模块默认值: %s", e)
    _cache = cfg
    _cache_loaded = True
    return _cache


def section(name: str) -> dict[str, Any]:
    """取顶层配置节（非 dict 时返回空 dict）"""
    val = load_settings().get(name)
    return val if isinstance(val, dict) else {}


def checked_section(name: str) -> dict[str, Any]:
    """权限与预算配置解析失败时停止派发，兼容未配置这些节的本机安装。"""
    val = load_settings().get(name, {})
    if _load_error or not isinstance(val, dict):
        raise ValueError(f"{name} 配置无效")
    return val


def trade_config() -> dict[str, Any]:
    """`trade` 节：费率与下单限额的统一来源"""
    return section("trade")


def reset_cache() -> None:
    """清空配置缓存（测试隔离用）"""
    global _cache, _cache_loaded
    _cache = {}
    _cache_loaded = False
