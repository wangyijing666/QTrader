"""Spec 113 进程身份、执行心跳、中断核对与正文留存。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from hashlib import sha256
import logging
import os
from pathlib import Path
import sys
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from client.services import execution_evidence_storage as storage

if TYPE_CHECKING:
    from client.infra.execution_evidence import CaptureConfig

logger = logging.getLogger(__name__)
_instance = uuid4().hex
_lock = Lock()
_running_traces: set[str] = set()
_thread: Thread | None = None
_health: dict[str, Any] = {"last_success_at": None, "error_count": 0, "interrupted": 0, "expired": 0}


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    """用于区分同一主机上被系统循环分配的进程编号。"""

    instance: str
    host: str
    pid: int
    token: str | None


def _system_id() -> str | None:
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            return str(winreg.QueryValueEx(key, "MachineGuid")[0])
    if sys.platform.startswith("linux"):
        return Path("/etc/machine-id").read_text(encoding="utf-8").strip()
    return None


def inspect_process(pid: int) -> tuple[bool | None, str | None]:
    """返回已确认的进程存活和启动标记，权限不足时保留未知。"""
    if os.name == "nt":
        import win32api
        import win32con
        import win32event
        import win32process
        import winerror

        try:
            rights = win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_LIMITED_INFORMATION
            handle = win32api.OpenProcess(rights, False, pid)
        except win32api.error as error:
            return (False if error.winerror == winerror.ERROR_INVALID_PARAMETER else None), None
        try:
            state = win32event.WaitForSingleObject(handle, 0)
            if state == win32event.WAIT_OBJECT_0:
                return False, None
            if state != win32event.WAIT_TIMEOUT:
                return None, None
            created = win32process.GetProcessTimes(handle)["CreationTime"].isoformat()
            return True, f"win32:{created}"
        except win32api.error:
            return None, None
        finally:
            handle.Close()

    if sys.platform.startswith("linux") and Path("/proc/self/stat").exists():
        try:
            state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if state[0] in {"Z", "X"}:
                return False, None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
            digest = sha256(f"{boot}:{state[19]}".encode()).hexdigest()
            return True, f"linux:{digest[:32]}"
        except FileNotFoundError:
            # 区分进程已退出与系统无法提供启动标记。
            return (None if Path(f"/proc/{pid}").exists() else False), None
        except (OSError, ValueError, IndexError):
            return None, None
    return None, None


@cache
def process_identity() -> ProcessIdentity:
    """读取实际系统身份，无法取得主机标记时只允许确认本实例。"""
    pid = os.getpid()
    _, token = inspect_process(pid)
    try:
        system = _system_id()
    except OSError:
        system = None
    host = sha256((system if system else f"unknown:{_instance}").encode("utf-8")).hexdigest()
    return ProcessIdentity(_instance, host, pid, token)


def reconcile_interrupted(*, timeout_ms: int) -> int:
    """只将经系统确认已经退出的执行所有者标记为中断。"""
    identity = process_identity()
    known: dict[int, tuple[bool | None, str | None]] = {}
    interrupted = 0
    after = ""
    while True:
        rows = storage.running_on_host(identity.host, identity.instance, after=after, limit=100)
        for row in rows:
            pid = row["process_id"]
            if pid not in known:
                known[pid] = inspect_process(pid)
            alive, token = known[pid]
            recorded = row["process_token"]
            if alive is not False and not (recorded is not None and token is not None and recorded != token):
                continue
            try:
                storage.mark_process_interrupted(
                    row["principal"], row["trace_id"], deadline=monotonic() + timeout_ms / 1000,
                )
            except (storage.EvidenceConflict, storage.EvidenceNotFound):
                # 其他查询当前记录的进程可能已完成同一次收敛。
                continue
            interrupted += 1
        if len(rows) < 100:
            return interrupted
        after = rows[-1]["trace_id"]


def _service(config: CaptureConfig) -> None:
    interval = Event()
    startup_pending = True
    while True:
        interrupted = expired = 0
        try:
            if startup_pending:
                storage.ensure_schema(deadline=monotonic() + config.persist_timeout_ms / 1000)
                interrupted = reconcile_interrupted(timeout_ms=config.persist_timeout_ms)
                startup_pending = False
            with _lock:
                tracked = tuple(sorted(_running_traces))
            if tracked:
                storage.heartbeat_traces(_instance, tracked, deadline=monotonic() + config.persist_timeout_ms / 1000)
            if config.payload_retention_days is not None:
                expired = storage.expire_payloads(None, deadline=monotonic() + config.persist_timeout_ms / 1000)
            with _lock:
                _health["last_success_at"] = storage.utc_now()
                _health["interrupted"] += interrupted
                _health["expired"] += expired
        except Exception as error:
            with _lock:
                _health["error_count"] += 1
            logger.warning("执行证据维护失败 type=%s", type(error).__name__)
        interval.wait(config.heartbeat_seconds)


def start_maintenance(config: CaptureConfig) -> None:
    """按进程启动一个维护线程，异常由健康接口和日志显示。"""
    global _thread
    with _lock:
        if _thread is None:
            _thread = Thread(target=_service, args=(config,), name="agent-evidence-heartbeat", daemon=True)
            _thread.start()


def track(trace_id: str) -> None:
    """使已提交根记录在其业务执行期间得到心跳。"""
    with _lock:
        _running_traces.add(trace_id)


def untrack(trace_id: str) -> None:
    """结束本进程对该执行的心跳。"""
    with _lock:
        _running_traces.discard(trace_id)


def maintenance_health() -> dict[str, Any]:
    """提供维护状态和已确认的回收计数。"""
    with _lock:
        return dict(_health)
