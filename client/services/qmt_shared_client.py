# -*- coding: utf-8 -*-
"""QMT 共享内存通道客户端（协议 v3）

职责（不涉及具体行情字段映射，那部分在 qmt_shared_source.py）：

1. **注入**：把 `qmt_collect/qmt_shared_service.py` 打包写入共享内存，
   QMT 侧 `qmt_shared_loader.py` 读取后执行，注入结束即撤回本次发布；
2. **请求**：把请求写入请求共享内存 `QmtPickerReqV1`，QMT 侧轮询处理；
3. **结果**：从结果共享内存 `QmtPickerResV1`（16 MB）按 id + type 取回结果；
4. **控制**：ready/heartbeat/stop 等控制记录追加到时间戳 JSONL，
   已就绪文件的路径和源码摘要由 `*.current` 指针记录；
5. **健康**：依据心跳与控制文件判断服务是否存活；
6. **自动注入**：后台守护线程按源码哈希 + 版本判断，必要时重新注入。

v3 关键变化（相对 v2）：
- 数据响应不再写 JSONL（QMT 沙箱禁止重复打开同一文件），改走结果共享内存；
- 每次注入使用新的时间戳控制文件，避免 Forbidden FileIO；
- revision 单调递增，避免多实例交替注入导致服务反复热重载；
- 请求/注入分别使用跨进程命名互斥量。
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import logging
import mmap
import os
import shutil
import struct
import threading
import time
from pathlib import Path
from typing import Any, Literal, Optional

logger = logging.getLogger(__name__)

# ── 协议常量（与 qmt_collect/qmt_shared_loader.py、qmt_shared_service.py 对齐） ──
LOADER_MEMORY_DEFAULT = "SentinelQmtLoaderV1"
REQUEST_MEMORY_DEFAULT = "QmtPickerReqV1"
RESULT_MEMORY_DEFAULT = "QmtPickerResV1"
LOADER_MEMORY_SIZE = 1024 * 1024
REQUEST_MEMORY_SIZE = 64 * 1024
RESULT_MEMORY_SIZE = 16 * 1024 * 1024
HEADER_SIZE = 24
HEADER_STRUCT = struct.Struct("<4sIQII")
LOADER_MAGIC = b"SQL1"
REQUEST_MAGIC = b"PKR1"
ABI_VERSION = 1

#: 服务版本。客户端健康检查据此判断是否需要热重载。
SERVICE_VERSION = "qmt-shared-v5"

TAIL_READ_BYTES = 256 * 1024
AUTO_INJECT_INTERVAL_SECONDS = 30.0

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_PATH = "client/logs/qmt_shared_data.jsonl"
_DEFAULT_STRATEGY_PATH = "qmt_collect/qmt_shared_service.py"
_LOGS_DIR = (_PROJECT_ROOT / "client" / "logs").resolve()
_STRATEGY_DIR = (_PROJECT_ROOT / "qmt_collect").resolve()

WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080


def _resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else _PROJECT_ROOT / path


def _within(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(root)
        return True
    except ValueError:
        return False


# ── 帧协议 ──


def _crc32(data: bytes) -> int:
    return binascii.crc32(data) & 0xFFFFFFFF


def _encode_header(magic: bytes, sequence: int, length: int, checksum: int) -> bytes:
    return HEADER_STRUCT.pack(magic, ABI_VERSION, sequence, length, checksum)


def _decode_header(raw: bytes) -> tuple[bytes, int, int, int, int]:
    return HEADER_STRUCT.unpack(raw[:HEADER_SIZE])


def read_packet(memory: Any, size: int, magic: bytes = REQUEST_MAGIC) -> Optional[dict]:
    """读取一帧；未发布/写入中/CRC 不符返回 None，协议不兼容抛 ValueError。"""
    header_before = bytes(memory[:HEADER_SIZE])
    frame_magic, version, sequence, length, checksum = _decode_header(header_before)
    if not sequence or (sequence & 1) or not length:
        return None
    if frame_magic != magic or version != ABI_VERSION:
        raise ValueError("共享内存协议不兼容: magic=%r, version=%s"
                         % (frame_magic, version))
    if not 0 < length <= size - HEADER_SIZE:
        raise ValueError("共享内存数据长度无效: %s" % length)
    body = bytes(memory[HEADER_SIZE:HEADER_SIZE + length])
    if header_before != bytes(memory[:HEADER_SIZE]):
        return None
    if _crc32(body) != checksum:
        return None
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def peek_sequence(memory: Any, size: int, magic: bytes = REQUEST_MAGIC) -> Optional[int]:
    raw = bytes(memory[:HEADER_SIZE])
    frame_magic, version, sequence, length, checksum = _decode_header(raw)
    if not sequence or (sequence & 1) or not length:
        return None
    if frame_magic != magic or version != ABI_VERSION:
        raise ValueError("共享内存协议不兼容")
    if not 0 < length <= size - HEADER_SIZE:
        raise ValueError("共享内存数据长度无效: %s" % length)
    return sequence


def publish_body(memory: Any, size: int, body: bytes, sequence: int,
                 magic: bytes = REQUEST_MAGIC) -> int:
    """写入一帧；sequence 必须为非负偶数，返回新的已发布序号。"""
    if sequence < 0 or sequence & 1:
        raise ValueError("sequence 必须是非负偶数")
    if not body:
        raise ValueError("共享内存数据包为空")
    if len(body) > size - HEADER_SIZE:
        raise ValueError("共享内存数据包过大: %d 字节" % len(body))
    writing = sequence + 1
    published = sequence + 2
    memory[:HEADER_SIZE] = _encode_header(magic, writing, 0, 0)
    memory[HEADER_SIZE:HEADER_SIZE + len(body)] = body
    memory[:HEADER_SIZE] = _encode_header(magic, published, len(body), _crc32(body))
    memory.flush()
    return published


# ── 兼容旧接口（测试与少量调用方使用） ──


def build_packet(code_bytes: bytes, revision: int = 1,
                 version: str = SERVICE_VERSION) -> bytes:
    """构造加载器数据包（JSON）。"""
    return json.dumps({
        "abi": ABI_VERSION,
        "version": version,
        "revision": revision,
        "code_length": len(code_bytes),
        "sha256": hashlib.sha256(code_bytes).hexdigest(),
        "code_b64": base64.b64encode(code_bytes).decode("ascii"),
    }, separators=(",", ":")).encode("utf-8")


def publish(packet: bytes, memory_name: str = LOADER_MEMORY_DEFAULT,
            memory_size: int = LOADER_MEMORY_SIZE) -> mmap.mmap:
    """把加载包发布到共享内存；返回的 mmap 需由调用方持有到 QMT 读取完成。"""
    if not packet:
        raise ValueError("数据包为空")
    if len(packet) > memory_size - HEADER_SIZE:
        raise ValueError("数据包过大: %d 字节" % len(packet))
    memory = mmap.mmap(-1, memory_size, tagname=memory_name)
    memory[:HEADER_SIZE] = _encode_header(LOADER_MAGIC, 1, 0, 0)
    memory[HEADER_SIZE:HEADER_SIZE + len(packet)] = packet
    memory[:HEADER_SIZE] = _encode_header(
        LOADER_MAGIC, 2, len(packet), _crc32(packet))
    memory.flush()
    return memory


def read_new_records(path: str, offset: int) -> tuple[list[dict], int]:
    """从 offset 增量读取 JSONL，返回 (记录列表, 新 offset)。"""
    size = os.path.getsize(path)
    if offset > size:
        offset = 0
    with open(path, "rb") as handle:
        handle.seek(offset)
        chunk = handle.read()
    new_offset = offset + len(chunk)
    parts = chunk.split(b"\n")
    if parts and parts[-1] != b"":
        new_offset -= len(parts[-1])
        parts = parts[:-1]
    records = []
    for raw in parts:
        if not raw.strip():
            continue
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records, new_offset


def read_tail_records(path: str, max_bytes: int = TAIL_READ_BYTES) -> list[dict]:
    """读取文件尾部记录，首行可能被截断则丢弃。"""
    size = os.path.getsize(path)
    start = max(0, size - max_bytes)
    with open(path, "rb") as handle:
        handle.seek(start)
        chunk = handle.read()
    parts = chunk.split(b"\n")
    if start > 0:
        parts = parts[1:]
    records = []
    for raw in parts:
        if not raw.strip():
            continue
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def rotate_output(path: Path) -> Optional[Path]:
    """归档旧响应文件（兼容旧调用方；v3 注入改用时间戳新文件）。"""
    if not path.exists():
        return None
    archive = path.with_name("%s.%s.jsonl" % (path.stem, time.strftime("%Y%m%d_%H%M%S")))
    try:
        shutil.move(str(path), str(archive))
        return archive
    except Exception as exc:  # noqa: BLE001
        logger.warning("旧响应文件无法归档（可能仍被 QMT 占用）: %s", exc)
        return None


def build_service_source(strategy_path: Path, request_memory: str, data_path: Path,
                         result_memory: str = RESULT_MEMORY_DEFAULT) -> bytes:
    """读取服务策略源码并替换占位符。"""
    source = Path(strategy_path).read_text(encoding="utf-8")
    for placeholder in ("__REQUEST_MEMORY__", "__RESULT_MEMORY__", "__DATA_PATH__"):
        if placeholder not in source:
            raise ValueError("服务策略缺少占位符: %s" % placeholder)
    source = source.replace("__REQUEST_MEMORY__", repr(request_memory))
    source = source.replace("__RESULT_MEMORY__", repr(result_memory))
    source = source.replace("__DATA_PATH__", repr(str(data_path)))
    return source.encode("utf-8")


# ── 跨进程互斥量 ──


class _ProcessMutex:
    """跨进程串行化「写请求 → 等响应」或「注入」事务。

    请求共享内存是单写者通道：两个进程同时写会互相覆盖。HTTP 通道退役后，
    Flask 与独立脚本可能同时访问，故在客户端加跨进程锁。
    """

    def __init__(self, name: str = "Local\\QmtPickerReqV1.client") -> None:
        self._name = name
        self._handle = None
        self._kernel32 = None
        self._lock = threading.Lock()
        self.acquired = False
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.ReleaseMutex.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.CreateMutexW(None, False, name)
            if handle:
                self._kernel32 = kernel32
                self._handle = int(handle)
        except Exception as exc:  # noqa: BLE001
            logger.debug("跨进程锁不可用（退化为进程内锁）: %s", exc)

    def acquire(self, timeout: float = 30.0) -> bool:
        if self._kernel32 is not None and self._handle is not None:
            result = int(self._kernel32.WaitForSingleObject(
                self._handle, int(max(0.0, timeout) * 1000)))
            return result in (WAIT_OBJECT_0, WAIT_ABANDONED)
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        if self._kernel32 is not None and self._handle is not None:
            self._kernel32.ReleaseMutex(self._handle)
            return
        with contextlib.suppress(RuntimeError):
            self._lock.release()

    def close(self) -> None:
        if self._kernel32 is not None and self._handle is not None:
            with contextlib.suppress(Exception):
                self._kernel32.CloseHandle(self._handle)
        self._kernel32 = None
        self._handle = None

    def __enter__(self):
        self.acquired = self.acquire(30.0)
        return self

    def __exit__(self, *exc) -> None:
        if self.acquired:
            self.release()
        self.acquired = False


# ── 通道 ──


class RequestChannel:
    """把请求写入共享内存（seqlock：奇数写、偶数发布）。"""

    def __init__(self, name: str = REQUEST_MEMORY_DEFAULT,
                 size: int = REQUEST_MEMORY_SIZE) -> None:
        self.memory = mmap.mmap(-1, size, tagname=name)
        self.size = size
        self.sequence = max(2, (int(time.time()) % 100000) * 2)

    def sync_sequence(self) -> None:
        """在跨进程锁内调用：沿用已发布序号，避免两个进程同种子互相覆盖。"""
        try:
            magic, version, sequence, length, checksum = _decode_header(
                bytes(self.memory[:HEADER_SIZE]))
        except Exception:
            return
        if magic == REQUEST_MAGIC and version == ABI_VERSION and sequence \
                and not (sequence & 1):
            self.sequence = max(self.sequence, sequence)

    def send(self, request: dict) -> None:
        body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.sequence = publish_body(self.memory, self.size, body, self.sequence)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.memory.close()


class ResultChannel:
    """读取 QMT 服务写入的结果共享内存（seqlock：偶数已发布）。"""

    def __init__(self, name: str = RESULT_MEMORY_DEFAULT,
                 size: int = RESULT_MEMORY_SIZE) -> None:
        self.memory = mmap.mmap(-1, size, tagname=name)
        self.size = size
        self.last_sequence = 0

    def read(self) -> Optional[dict]:
        sequence = peek_sequence(self.memory, self.size)
        if sequence is None or sequence == self.last_sequence:
            return None
        packet = read_packet(self.memory, self.size)
        if packet is not None:
            self.last_sequence = sequence
        return packet

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.memory.close()


# ── 客户端 ──


class QmtSharedClient:
    """共享内存通道客户端：请求 + 结果 + 健康 + 注入。"""

    def __init__(self, config: Optional[dict] = None):
        cfg = dict(config or {})
        self.loader_memory = str(cfg.get("loader_memory") or LOADER_MEMORY_DEFAULT)
        self.request_memory = str(cfg.get("request_memory") or REQUEST_MEMORY_DEFAULT)
        self.result_memory = str(cfg.get("result_memory") or RESULT_MEMORY_DEFAULT)
        self.data_path = _resolve_path(cfg.get("data_path") or _DEFAULT_DATA_PATH)
        self.strategy_path = _resolve_path(
            cfg.get("strategy_path") or _DEFAULT_STRATEGY_PATH)
        self.request_timeout = float(cfg.get("request_timeout") or 15.0)
        self.recovery_seconds = max(1.0, float(cfg.get("recovery_seconds", 30)))
        self.inject_timeout = float(cfg.get("inject_timeout") or 15.0)
        self.account_id = str(cfg.get("account_id") or "")
        self.account_type = str(cfg.get("account_type") or "STOCK")
        self.auto_inject = bool(cfg.get("auto_inject", True))
        self.enabled = cfg.get("enabled", True) is not False
        self.request_gate_name = str(
            cfg.get("request_gate_name") or "Local\\QmtPickerReqV1.client.req")
        self.inject_gate_name = str(
            cfg.get("inject_gate_name") or "Local\\QmtPickerReqV1.client.inject")
        self.result_poll_interval = float(
            cfg.get("result_poll_interval") or 0.01)

        self._lock = threading.Lock()
        self._breaker_lock = threading.Lock()
        self._failures = 0
        self._retry_at = 0.0
        self._backoff = self.recovery_seconds
        self._probing = False
        self._channel: Optional[RequestChannel] = None
        self._result: Optional[ResultChannel] = None
        self._loader_memory: Optional[mmap.mmap] = None
        self._request_gate: Optional[_ProcessMutex] = None
        self._inject_gate: Optional[_ProcessMutex] = None
        self._id_counter = max(1, int(time.time())) * 1000
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._thread_guard = threading.Lock()

    # ── 健康 ──
    def health(self, path: Optional[Path] = None) -> dict[str, Any]:
        """检查 QMT 侧服务是否存活（只读控制文件）。"""
        target = Path(path) if path is not None else self._active_path()
        if not target.exists():
            return {"ok": False, "ready": False, "age": None,
                    "reason": "控制文件不存在（QMT 侧未注入或未启动）"}
        try:
            records = read_tail_records(str(target))
        except OSError as exc:
            return {"ok": False, "ready": False, "age": None,
                    "reason": "读取控制文件失败: %s" % exc}

        last_beat = None
        service_version = None
        ready_record = False
        stopped = False
        for record in records:
            kind = record.get("type")
            if kind == "stop":
                last_beat = None
                service_version = None
                ready_record = False
                stopped = True
                continue
            value = record.get("ts")
            if kind not in ("ready", "heartbeat") or not isinstance(value, (int, float)):
                continue
            last_beat = float(value)
            stopped = False
            recorded = record.get("service_version")
            if isinstance(recorded, str):
                service_version = recorded
            if kind == "ready":
                ready_record = True

        age = (time.time() - last_beat) if last_beat is not None else None
        ok = age is not None and 0.0 <= age <= 30.0
        version_ok = service_version == SERVICE_VERSION
        if stopped:
            reason = "QMT 侧共享服务已停止"
        elif not ok:
            reason = "QMT 侧未就绪或心跳超时"
        elif not version_ok:
            reason = "QMT 侧共享服务版本需更新（后台将自动重载）"
        else:
            reason = ""
        return {"ok": ok, "ready": bool(ready_record or ok), "age": age,
                "service_version": service_version,
                "version_ok": version_ok, "reason": reason}

    # ── 请求 ──
    def requests_ready(self) -> bool:
        """检查是否可发业务请求，不尝试恢复。"""
        return (self.enabled and not self._stop_event.is_set() and not self._retry_at
                and not self._probing and bool(self.health().get("ok")))

    def _record_transport(self, ok: bool, *, probe: bool) -> None:
        with self._breaker_lock:
            if ok:
                self._failures = 0
                self._retry_at = 0.0
                self._backoff = self.recovery_seconds
            else:
                self._failures += 1
                if probe or self._failures >= 2:
                    if probe:
                        self._backoff = min(self._backoff * 2, self.recovery_seconds * 4)
                    self._retry_at = time.monotonic() + self._backoff
                    logger.warning("QMT 请求熔断，恢复探测等待 %.0f 秒", self._retry_at - time.monotonic())

    def _request(self, payload: dict, kinds: tuple[str, ...],
                 timeout: Optional[float] = None, *, strict: bool = False,
                 probe: bool = False) -> Optional[dict]:
        def allowed() -> bool:
            if not probe:
                return self.requests_ready()
            return self.enabled and not self._stop_event.is_set() and bool(self.health().get("ok"))

        def fail(exc: Exception) -> None:
            if strict:
                raise exc

        deadline = time.monotonic() + (self.request_timeout if timeout is None else timeout)
        if not allowed():
            fail(ConnectionError("QMT 共享通道不可用"))
            return None
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            fail(BlockingIOError("QMT 请求通道忙"))
            return None
        try:
            if not allowed():
                fail(ConnectionError("QMT 共享通道不可用"))
                return None
            request_id = self._next_id()
            request = dict(payload)
            request["id"] = request_id
            request["client"] = "project"
            request["ts"] = time.time()

            gate = self._get_request_gate()
            if not gate.acquire(max(0.0, deadline - time.monotonic())):
                fail(BlockingIOError("QMT 请求通道忙"))
                return None
            try:
                if time.monotonic() >= deadline or not allowed():
                    fail(BlockingIOError("QMT 排队已超时") if time.monotonic() >= deadline
                         else ConnectionError("QMT 共享通道不可用"))
                    return None
                for attempt in range(2):
                    try:
                        channel = self._get_channel()
                        result = self._get_result()
                        channel.sync_sequence()
                        break
                    except OSError as exc:
                        if attempt == 0 and not probe and deadline - time.monotonic() > 0.05:
                            time.sleep(0.05)
                            continue
                        self._record_transport(False, probe=probe)
                        fail(ConnectionError("打开 QMT 共享内存失败"))
                        logger.warning("打开 QMT 共享内存失败: %s", exc)
                        return None
                if time.monotonic() >= deadline:
                    fail(BlockingIOError("QMT 发出前已超时"))
                    return None
                try:
                    channel.send(request)
                except (OSError, ValueError) as exc:
                    if isinstance(exc, OSError):
                        self._record_transport(False, probe=probe)
                    fail(ConnectionError("发送 QMT 共享请求失败"))
                    return None

                while time.monotonic() < deadline:
                    if self._stop_event.is_set():
                        fail(ConnectionError("QMT 共享通道已停止"))
                        return None
                    try:
                        record = result.read()
                    except (OSError, ValueError):
                        self._record_transport(False, probe=probe)
                        fail(ConnectionError("读取 QMT 共享响应失败"))
                        return None
                    if record and record.get("id") == request_id \
                            and record.get("type") in kinds:
                        self._record_transport(
                            not probe or not record.get("error") and isinstance(record.get("result"), dict),
                            probe=probe,
                        )
                        return record
                    time.sleep(min(max(self.result_poll_interval, 0.001),
                                   max(0.0, deadline - time.monotonic())))
                self._record_transport(False, probe=probe)
                logger.info("QMT 请求超时: kind=%s", payload.get("kind"))
                fail(TimeoutError("QMT 共享请求超时"))
                return None
            finally:
                gate.release()
        finally:
            self._lock.release()

    def _recover_requests(self) -> None:
        """后台独占恢复探测；普通请求在恢复前继续短路。"""
        with self._breaker_lock:
            if (not self.enabled or self._stop_event.is_set() or self._failures < 2 or self._probing
                    or time.monotonic() < self._retry_at or not self.health().get("ok")):
                return
            self._probing = True
        try:
            self._request({"kind": "query", "method": "get_full_tick",
                           "args": [["000001.SH"]], "kwargs": {}},
                          ("query",), min(3.0, self.request_timeout), probe=True)
        finally:
            with self._breaker_lock:
                self._probing = False

    def query(self, method: str, args: Optional[list] = None,
              kwargs: Optional[dict] = None,
              timeout: Optional[float] = None, *, strict: bool = False) -> Optional[Any]:
        payload = {
            "kind": "query", "method": method,
            "args": list(args or []), "kwargs": dict(kwargs or {}),
        }
        record = (self._request(payload, ("query",), timeout, strict=True) if strict
                  else self._request(payload, ("query",), timeout))
        if not record or record.get("error"):
            if record and record.get("error"):
                logger.info("query(%s) 失败: %s", method, record["error"])
            if strict:
                raise ConnectionError(f"QMT 只读查询失败: {method}")
            return None
        return record.get("result")

    def bars(self, code: str, period: str = "1d", count: int = 100,
             dividend_type: str = "front",
             timeout: Optional[float] = None) -> Optional[dict]:
        record = self._request({
            "kind": "data", "code": code, "period": period,
            "count": count, "dividend_type": dividend_type,
        }, ("data",), timeout)
        if not record or record.get("error"):
            return None
        return record.get("bars")

    def bars_many(self, codes: list[str], period: str = "1d", count: int = 100,
                  dividend_type: str = "front",
                  timeout: Optional[float] = None, *, strict: bool = False,
                  check_suspension: bool = False, live_day: str = "") -> dict[str, dict]:
        if not codes:
            return {}
        payload = {
            "kind": "data", "codes": list(codes), "period": period,
            "count": count, "dividend_type": dividend_type,
        }
        if strict:
            payload["strict"] = True
        if check_suspension:
            payload["check_suspension"] = True
        if live_day:
            payload["live_day"] = live_day
        record = (self._request(payload, ("data",), timeout, strict=True) if strict
                  else self._request(payload, ("data",), timeout))
        if not record or record.get("error"):
            if strict:
                raise ConnectionError("QMT 批量行情请求返回错误")
            return {}
        if strict and record.get("strict") is not True:
            raise ConnectionError("QMT 服务尚未加载严格日K取数")
        return record.get("bars_map") or {}

    def names(self, codes: list[str],
              timeout: Optional[float] = None) -> dict[str, str]:
        if not codes:
            return {}
        record = self._request({"kind": "names", "codes": list(codes)},
                               ("names",), timeout)
        if not record or record.get("error"):
            return {}
        return record.get("names") or {}

    def positions(self, account: Optional[str] = None,
                  account_type: Optional[str] = None,
                  timeout: Optional[float] = None) -> Optional[dict]:
        return self._request({
            "kind": "position",
            "account": account or self.account_id,
            "account_type": account_type or self.account_type,
        }, ("position",), timeout)

    def account(self, account: Optional[str] = None,
                account_type: Optional[str] = None,
                timeout: Optional[float] = None) -> Optional[dict]:
        return self._request({
            "kind": "account",
            "account": account or self.account_id,
            "account_type": account_type or self.account_type,
        }, ("account",), timeout)

    def trade_activity(self, kind: Literal["order", "deal"], trade_date: str) -> Optional[dict]:
        """查询配置账户指定自然日的只读委托或成交记录。"""
        if kind not in ("order", "deal"):
            raise ValueError("只能读取委托或成交")
        return self._request({"kind": kind, "account": self.account_id,
                              "account_type": self.account_type, "trade_date": trade_date}, (kind,))

    def _next_id(self) -> str:
        self._id_counter += 1
        return "%d-%d-%d" % (os.getpid(), time.time_ns(), self._id_counter)

    # ── 注入 ──
    def _get_loader_memory(self) -> mmap.mmap:
        if self._loader_memory is None:
            self._loader_memory = mmap.mmap(
                -1, LOADER_MEMORY_SIZE, tagname=self.loader_memory)
        return self._loader_memory

    def _last_loader_revision(self) -> int:
        """读取在途包的修订，或从已撤回的空帧恢复上次修订。"""
        try:
            memory = self._get_loader_memory()
            magic, version, sequence, length, _ = _decode_header(memory[:HEADER_SIZE])
            if magic == LOADER_MAGIC and version == ABI_VERSION and not length and not sequence & 1:
                return sequence // 2
            packet = read_packet(memory, LOADER_MEMORY_SIZE, LOADER_MAGIC)
            return int(packet.get("revision", 0)) if packet else 0
        except (OSError, TypeError, ValueError):
            return 0

    def _withdraw_loader_packet(self, packet: bytes, revision: int) -> None:
        """在注入锁内撤回自己的包，避免 QMT 重启时重新打开旧控制文件。"""
        memory = self._loader_memory
        if memory is None or memory.closed:
            return
        header = _encode_header(LOADER_MAGIC, 2, len(packet), _crc32(packet))
        if memory[:HEADER_SIZE] != header or memory[HEADER_SIZE:HEADER_SIZE + len(packet)] != packet:
            return
        # 长度为零时新旧加载器都等待发布。偶数序号保留修订，支持同秒重发。
        memory[:HEADER_SIZE] = _encode_header(LOADER_MAGIC, revision * 2, 0, 0)
        memory.flush()

    def _needs_inject(self) -> bool:
        active, source_sha256 = self._read_pointer()
        health = self.health(active)
        if not health.get("ok") or not health.get("version_ok"):
            return True
        if not self.strategy_path.exists():
            return False
        try:
            source = build_service_source(
                self.strategy_path, self.request_memory, active, self.result_memory)
        except (OSError, ValueError):
            return True
        return source_sha256 != hashlib.sha256(source).hexdigest()

    def _safe_inject_paths(self) -> bool:
        """注入前校验路径，防止配置被改写后读取/移动任意文件。"""
        if not _within(self.data_path, _LOGS_DIR):
            logger.error("data_path 越界（必须在 client/logs 下），回退默认路径: %s",
                         self.data_path)
            self.data_path = _LOGS_DIR / "qmt_shared_data.jsonl"
        if not _within(self.strategy_path, _STRATEGY_DIR):
            logger.error("strategy_path 越界（必须在 qmt_collect 下），拒绝注入: %s",
                         self.strategy_path)
            return False
        return True

    def inject(self, timeout: Optional[float] = None) -> bool:
        """发布服务策略 → 等待 QMT ready → 写入活动控制文件指针。"""
        if not self.enabled or self._stop_event.is_set():
            return False
        if not self.strategy_path.exists():
            logger.warning("未找到 QMT 服务代码，跳过注入: %s", self.strategy_path)
            return False
        if not self._safe_inject_paths():
            return False
        timeout = self.inject_timeout if timeout is None else timeout

        gate = self._get_inject_gate()
        if not gate.acquire(1.0):
            logger.info("另一个进程正在注入 QMT 服务，跳过本次")
            return False
        published = False
        try:
            if not self._needs_inject():
                return True

            revision = max(int(time.time()), self._last_loader_revision() + 1)

            prepared = self._prepare_data_path()
            try:
                source = build_service_source(
                    self.strategy_path, self.request_memory, prepared,
                    self.result_memory)
                compile(source, "<qmt-service>", "exec")
            except (OSError, SyntaxError, ValueError) as exc:
                logger.error("QMT 服务代码不可用，跳过注入: %s", exc)
                return False

            packet = build_packet(source, revision=revision, version=SERVICE_VERSION)
            try:
                if self._stop_event.is_set():
                    return False
                self._publish(packet)
                published = True
            except (OSError, ValueError) as exc:
                logger.error("发布服务策略到共享内存失败: %s", exc)
                return False
            logger.info("服务策略已发布到共享内存 %s，等待 QMT 加载", self.loader_memory)

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self._stop_event.is_set():
                    return False
                health = self.health(prepared)
                if health.get("ok") and health.get("version_ok"):
                    try:
                        self._write_pointer(prepared, hashlib.sha256(source).hexdigest())
                    except OSError as exc:
                        logger.error("写入控制文件指针失败: %s", exc)
                        return False
                    logger.info("QMT 共享服务已就绪")
                    return True
                time.sleep(0.2)
            logger.warning(
                "等待 QMT 加载修订 %s 超时。请查看 QMT 策略日志，确认加载器已运行。"
                "若旧加载器报 FileIO 后停止监听，请重新启动该加载器。", revision)
            return False
        finally:
            try:
                if published:
                    self._withdraw_loader_packet(packet, revision)
            finally:
                gate.release()

    def _publish(self, packet: bytes) -> None:
        if len(packet) > LOADER_MEMORY_SIZE - HEADER_SIZE:
            raise OSError("数据包过大: %d 字节" % len(packet))
        memory = self._get_loader_memory()
        publish_body(memory, LOADER_MEMORY_SIZE, packet, 0, LOADER_MAGIC)

    def _pointer_path(self) -> Path:
        return self.data_path.with_name("%s.current" % self.data_path.stem)

    def _active_path(self) -> Path:
        return self._read_pointer()[0]

    def _read_pointer(self) -> tuple[Path, Optional[str]]:
        """读取已确认运行的控制文件及源码摘要，兼容旧版纯路径指针。"""
        try:
            value = self._pointer_path().read_text(encoding="utf-8").strip()
        except OSError:
            return self.data_path, None
        if not value.startswith("{"):
            return (Path(value) if value else self.data_path), None
        pointer = json.loads(value)
        return Path(pointer["path"]), pointer["source_sha256"]

    def _write_pointer(self, path: Path, source_sha256: str) -> None:
        target = self._pointer_path()
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps({"path": str(path), "source_sha256": source_sha256},
                                   ensure_ascii=False), encoding="utf-8")
        os.replace(temp, target)

    def _prepare_data_path(self) -> Path:
        """每次注入使用新的时间戳控制文件，避免 QMT 沙箱打开已存在文件失败。"""
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        return self.data_path.with_name(
            "%s.%s_%d.jsonl" % (self.data_path.stem, stamp, time.time_ns()))

    def ensure_auto_inject(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        with self._thread_guard:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._auto_loop, name="qmt-shared-inject", daemon=True)
            self._thread.start()

    def _auto_loop(self) -> None:
        next_inject = 0.0
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                if self.auto_inject and now >= next_inject:
                    next_inject = now + AUTO_INJECT_INTERVAL_SECONDS
                    if self._needs_inject():
                        self.inject()
                self._recover_requests()
            except Exception:  # noqa: BLE001
                logger.exception("QMT 通道后台维护异常")
            self._stop_event.wait(1.0)

    def _get_channel(self) -> RequestChannel:
        if self._channel is None:
            self._channel = RequestChannel(self.request_memory)
        return self._channel

    def _get_result(self) -> ResultChannel:
        if self._result is None:
            self._result = ResultChannel(self.result_memory)
        return self._result

    def _get_request_gate(self) -> _ProcessMutex:
        if self._request_gate is None:
            self._request_gate = _ProcessMutex(self.request_gate_name)
        return self._request_gate

    def _get_inject_gate(self) -> _ProcessMutex:
        if self._inject_gate is None:
            self._inject_gate = _ProcessMutex(self.inject_gate_name)
        return self._inject_gate

    # ── 生命周期 ──
    def close(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        with self._lock:
            for attr in ("_channel", "_result", "_loader_memory", "_request_gate", "_inject_gate"):
                handle = getattr(self, attr, None)
                if handle is not None:
                    with contextlib.suppress(Exception):
                        handle.close()
                    setattr(self, attr, None)
