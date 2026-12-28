"""
统一日志基础设施（25-日志系统SPEC 阶段一）

配置根 logger：RotatingFileHandler 滚动落盘 + StreamHandler 控制台；
级别/路径/大小/备份数从 settings.yaml 新增的 logging 节读取。
幂等：二次调用不重复添加 handler；force=True 清空重建（测试隔离用）。
契约见 spec/planned (待实现)/25-日志系统SPEC.md
"""
import logging
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from client.infra.log_redaction import sanitize_text

ROOT = Path(__file__).resolve().parent.parent.parent
_CONFIG_PATH = ROOT / "client" / "settings.yaml"

_DEFAULT_CFG = {
    "level": "INFO",
    "dir": "client/logs",
    "file": "app.log",
    "max_bytes": 10485760,   # 10MB
    "backup_count": 5,
    "console": True,
}

_LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(threadName)s | %(message)s"
_HANDLER_MARKER = "_qtrader_file_handler"


class _RedactingFormatter(logging.Formatter):
    """格式化后统一脱敏（spec 93 §7.3：app.log 也是落盘出口）

    JSONL 由 `agent_observability._write_jsonl` 脱敏；app.log 走这里。
    两个出口都不能漏——漏一个，凭据仍会落盘。
    """

    def format(self, record: logging.LogRecord) -> str:
        return sanitize_text(super().format(record))

# 控制台静默的 logger 前缀（文件 handler 仍保留完整日志）
_CONSOLE_SILENT_PREFIXES = (
    "apscheduler",
    "client.services.task_scheduler",
    "client.services.plan_monitor",
    "client.services.market_cache",
    "client.services.intraday_cache",
    "client.services.scan_cache",
    "urllib3",
)


class _ConsoleFilter(logging.Filter):
    """过滤控制台输出中的嘈杂 logger（print() 不受影响）"""
    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name or ""
        for prefix in _CONSOLE_SILENT_PREFIXES:
            if name.startswith(prefix):
                return False
        return True


# 文件 handler 中只压制 **INFO 级**噪声的 logger 前缀（六轮 P1-5）。
# 这些 logger 会按固定周期刷屏：apscheduler.executors 每个 job 每次触发都打
# "Running job"+"executed successfully" 两行，plan_monitor 每 10s 一次 →
# 实测曾占 app.log 的 72%。只过滤 levelno < WARNING，因此任务**异常**（ERROR）
# 仍然照常落盘，不会掩盖真正的问题。
_FILE_QUIET_INFO_PREFIXES = (
    "apscheduler.executors",
)


class _FileQuietInfoFilter(logging.Filter):
    """文件 handler 用：丢弃来自高频 logger 的 INFO 记录，保留 WARNING+"""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        name = record.name or ""
        return not any(name.startswith(p) for p in _FILE_QUIET_INFO_PREFIXES)

_lock = threading.Lock()
_log_file: Optional[Path] = None


def _load_yaml_config() -> dict:
    """从 settings.yaml 读取 logging 节，读取失败返回默认值"""
    try:
        import yaml
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return {**_DEFAULT_CFG, **(cfg.get("logging") or {})}
    except Exception:
        return dict(_DEFAULT_CFG)


def _already_configured() -> bool:
    """根 logger 是否已含本模块添加的 RotatingFileHandler"""
    for h in logging.getLogger().handlers:
        if getattr(h, _HANDLER_MARKER, False):
            return True
    return False


def setup_logging(cfg: Optional[dict] = None, force: bool = False) -> Path:
    """配置根 logger（幂等；force=True 清空重建，测试隔离用）。

    cfg 覆盖默认 {level, dir, file, max_bytes, backup_count, console}。
    返回日志文件绝对路径。
    """
    global _log_file
    with _lock:
        if cfg is None:
            cfg = _load_yaml_config()

        level = getattr(logging, str(cfg.get("level", "INFO")).upper(), logging.INFO)
        log_dir = ROOT / cfg.get("dir", _DEFAULT_CFG["dir"])
        log_file = log_dir / cfg.get("file", _DEFAULT_CFG["file"])
        max_bytes = int(cfg.get("max_bytes", _DEFAULT_CFG["max_bytes"]))
        backup_count = int(cfg.get("backup_count", _DEFAULT_CFG["backup_count"]))
        console = bool(cfg.get("console", _DEFAULT_CFG["console"]))

        _log_file = log_file

        root = logging.getLogger()

        if force:
            root.handlers = [h for h in root.handlers if not getattr(h, _HANDLER_MARKER, False)]

        if not force and _already_configured():
            root.setLevel(level)
            return log_file

        # 确保日志目录存在
        log_dir.mkdir(parents=True, exist_ok=True)

        fmt = _RedactingFormatter(_LOG_FORMAT)

        # 文件 handler（标记以便幂等检查）
        fh = RotatingFileHandler(
            str(log_file), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8",
        )
        fh.setFormatter(fmt)
        fh.setLevel(level)
        fh.addFilter(_FileQuietInfoFilter())   # 压制高频 INFO（六轮 P1-5）
        setattr(fh, _HANDLER_MARKER, True)
        root.addHandler(fh)

        # 控制台 handler
        if console:
            ch = logging.StreamHandler()
            ch.setFormatter(fmt)
            ch.setLevel(level)
            ch.addFilter(_ConsoleFilter())  # 过滤嘈杂 logger
            root.addHandler(ch)

        root.setLevel(level)
        return log_file


def get_log_path() -> Path:
    """返回当前日志文件路径（setup_logging 后有效）"""
    if _log_file is None:
        raise RuntimeError("setup_logging 尚未调用")
    return _log_file


def tail_log(after: int = 0, level: str = "", keyword: str = "", limit: int = 500) -> dict:
    """读取当前日志文件，返回过滤后的尾部行。

    after: 客户端已知文件总行数；after > 实际行数（轮转后文件变小）返回 next=0 让前端清屏。
    level: 按行内级别字段过滤（如 ERROR、INFO）；keyword: 子串过滤。
    limit: 最多返回行数。

    返回 {"lines": [...], "next": int, "total": int}。
    """
    log_path = get_log_path()
    if not log_path.exists():
        return {"lines": [], "next": 0, "total": 0}

    from collections import deque

    # 只保留过滤后的尾部 limit 行，避免每次轮询都把整个日志文件装入内存。
    selected: deque[str] = deque(maxlen=max(1, limit))
    total = 0
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for total, raw in enumerate(f, 1):
            if total <= after:
                continue
            line = raw.rstrip("\n")
            if level and f"| {level.upper()} |" not in line:
                continue
            if keyword and keyword.lower() not in line.lower():
                continue
            selected.append(line)

    # 轮转检测：after > 实际行数说明文件已被轮转截断
    if after > 0 and after > total:
        return {"lines": [], "next": 0, "total": total}

    return {"lines": list(selected), "next": total, "total": total}
