# -*- coding: utf-8 -*-
"""QMT 共享内存通道协议层测试（不依赖 QMT）。"""
import binascii
import importlib.util
import json
import os
import struct
import time
from pathlib import Path

import pytest

from client.services import qmt_shared_client as mod
from client.services.qmt_shared_client import (
    SERVICE_VERSION, QmtSharedClient, RequestChannel, build_packet,
    build_service_source, publish, read_new_records, rotate_output,
)


def _memory_name() -> str:
    """每次返回唯一名称，避免同进程内不同用例复用同一共享内存对象。"""
    import uuid
    return "QmtSharedTest_%d_%s" % (os.getpid(), uuid.uuid4().hex[:8])


class TestProcessMutex:
    """跨进程锁：避免多进程同时写请求共享内存相互覆盖。

    测试使用独立命名的互斥量，避免与正在运行的 Flask 争用。
    """

    @staticmethod
    def _mutex():
        from client.services.qmt_shared_client import _ProcessMutex
        return _ProcessMutex(name="Local\\QmtSharedTest_%d" % os.getpid())

    def test_acquire_release(self):
        mutex = self._mutex()
        with mutex:
            pass
        assert mutex.acquired is False

    @pytest.mark.skipif(os.name != "nt", reason="命名互斥量仅 Windows")
    def test_serializes_threads(self):
        import threading

        mutex = self._mutex()
        inside = 0
        peak = 0
        guard = threading.Lock()

        def worker():
            nonlocal inside, peak
            for _ in range(5):
                with mutex:
                    with guard:
                        inside += 1
                        peak = max(peak, inside)
                    time.sleep(0.002)
                    with guard:
                        inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert peak == 1, "同一时刻只应有一个请求事务"


class TestPacket:
    def test_build_packet_fields(self):
        code = "print('hello')".encode("utf-8")
        packet = json.loads(build_packet(code, revision=3, version="v-test"))
        assert packet["abi"] == 1
        assert packet["revision"] == 3
        assert packet["version"] == "v-test"
        assert packet["code_length"] == len(code)
        assert packet["sha256"] == __import__("hashlib").sha256(code).hexdigest()
        import base64
        assert base64.b64decode(packet["code_b64"]) == code

    def test_publish_seqlock_header(self):
        name = _memory_name()
        body = b'{"abi":1}'
        memory = publish(body, memory_name=name)
        try:
            header = bytes(memory[:24])
            magic, version, seq, length, checksum = struct.unpack("<4sIQII", header)
            assert magic == b"SQL1"
            assert version == 1
            assert seq == 2 and seq % 2 == 0
            assert length == len(body)
            assert checksum == binascii.crc32(body) & 0xFFFFFFFF
            assert bytes(memory[24:24 + length]) == body
        finally:
            memory.close()

    def test_publish_rejects_oversize(self):
        with pytest.raises(ValueError):
            publish(b"x" * (mod.LOADER_MEMORY_SIZE + 1), memory_name=_memory_name())


class TestReadNewRecords:
    def test_incremental_and_partial_line(self, tmp_path):
        path = tmp_path / "data.jsonl"
        path.write_text('{"a":1}\n{"b":2', encoding="utf-8")
        records, offset = read_new_records(str(path), 0)
        # 最后一行不完整，留到下次
        assert records == [{"a": 1}]
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("}\n")
        records, _ = read_new_records(str(path), offset)
        assert records == [{"b": 2}]

    def test_skips_bad_json(self, tmp_path):
        path = tmp_path / "data.jsonl"
        path.write_text('not-json\n{"ok":1}\n', encoding="utf-8")
        records, _ = read_new_records(str(path), 0)
        assert records == [{"ok": 1}]


class TestRotateOutput:
    def test_archive_existing(self, tmp_path):
        path = tmp_path / "qmt_shared_data.jsonl"
        path.write_text("old\n", encoding="utf-8")
        archive = rotate_output(path)
        assert archive is not None and archive.exists()
        assert not path.exists()

    def test_missing_returns_none(self, tmp_path):
        assert rotate_output(tmp_path / "none.jsonl") is None

    def test_locked_file_uses_alternate_path(self, tmp_path):
        if os.name != "nt":
            pytest.skip("Windows 文件占用语义")
        path = tmp_path / "qmt_shared_data.jsonl"
        path.write_text("x", encoding="utf-8")
        handle = open(path, "a", encoding="utf-8")
        try:
            client = QmtSharedClient({"data_path": str(path)})
            prepared = client._prepare_data_path()
            assert prepared != path
            assert prepared.name.startswith("qmt_shared_data.")
        finally:
            handle.close()


class TestBuildServiceSource:
    def test_replaces_placeholders(self, tmp_path):
        strategy = tmp_path / "service.py"
        strategy.write_text(
            "_REQUEST_MEMORY = __REQUEST_MEMORY__\n"
            "_RESULT_MEMORY = __RESULT_MEMORY__\n"
            "_DATA_PATH = __DATA_PATH__\n",
            encoding="utf-8")
        source = build_service_source(strategy, "ReqV1", tmp_path / "data.jsonl")
        text = source.decode("utf-8")
        assert "'ReqV1'" in text
        assert "'QmtPickerResV1'" in text
        assert repr(str(tmp_path / "data.jsonl")) in text

    def test_missing_placeholder_raises(self, tmp_path):
        strategy = tmp_path / "service.py"
        strategy.write_text("no placeholders", encoding="utf-8")
        with pytest.raises(ValueError):
            build_service_source(strategy, "ReqV1", tmp_path / "data.jsonl")

    def test_real_service_source_is_valid(self, tmp_path):
        """真实服务脚本替换占位符后可编译，且无残留占位符。"""
        strategy = Path(__file__).resolve().parents[1] / "qmt_collect" / "qmt_shared_service.py"
        source = build_service_source(strategy, "ReqV1", tmp_path / "data.jsonl")
        text = source.decode("utf-8")
        assert "__REQUEST_MEMORY__" not in text
        assert "__RESULT_MEMORY__" not in text
        assert "__DATA_PATH__" not in text
        compile(text, "<service>", "exec")


class TestLoaderProtocolCompatibility:
    """客户端发布的包必须能被 qmt_collect 加载器解析。"""

    def _load_loader(self):
        path = Path(__file__).resolve().parents[1] / "qmt_collect" / "qmt_shared_loader.py"
        spec = importlib.util.spec_from_file_location("qmt_shared_loader_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_parser_accepts_client_packet(self, tmp_path):
        strategy = Path(__file__).resolve().parents[1] / "qmt_collect" / "qmt_shared_service.py"
        source = build_service_source(strategy, "ReqV1", tmp_path / "data.jsonl")
        packet = build_packet(source, revision=2, version="v-e2e")

        loader = self._load_loader()
        parser = loader.StrategyPacketParser(loader.CONFIG["max_code_size"])
        code, metadata = parser.parse(packet)

        assert code == source
        assert metadata == {"version": "v-e2e", "revision": 2}
        compile(code.decode("utf-8"), "<service>", "exec")

    def test_control_file_failure_waits_for_a_new_revision(self, tmp_path: Path) -> None:
        """打不开控制文件时隔离失败修订，下一次发布仍能启动同一个加载器。"""
        loader = self._load_loader()
        messages: list[str] = []
        gateway = loader.GatewayLoaderService(object(), {}, messages.append)
        strategy = Path(__file__).resolve().parents[1] / "qmt_collect" / "qmt_shared_service.py"
        request, result = _memory_name(), _memory_name()
        bad = build_service_source(strategy, request, tmp_path, result)
        path = tmp_path / "fresh.jsonl"
        good = build_service_source(strategy, request, path, result)
        first = {"version": SERVICE_VERSION, "revision": 1}
        try:
            gateway.pending_strategy = (bad, first)
            gateway.process_tick()
            assert not gateway.stop_event.is_set()
            assert not gateway.executor.is_loaded()
            assert any("控制文件" in message and "等待" in message for message in messages)
            count = len(messages)
            gateway.pending_strategy = (bad, first)
            gateway.process_handlebar()
            assert len(messages) == count

            gateway.pending_strategy = (good, {"version": SERVICE_VERSION, "revision": 2})
            gateway.process_tick()
            assert gateway.executor.is_loaded()
            assert json.loads(path.read_text(encoding="utf-8"))["type"] == "ready"
        finally:
            gateway.shutdown()
        assert gateway.stop_event.is_set()
        assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["type"] == "stop"

    @pytest.mark.parametrize("acknowledge", [True, False])
    def test_injection_is_one_shot_even_when_publisher_stays_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acknowledge: bool,
    ) -> None:
        """发布进程常驻时，重启的 QMT 也只能读取下一次新发布的包。"""
        loader = self._load_loader()
        monkeypatch.setattr(mod, "_LOGS_DIR", tmp_path)
        config = {"data_path": str(tmp_path / "control.jsonl"), "loader_memory": _memory_name(),
                  "inject_gate_name": _memory_name(), "request_memory": _memory_name(),
                  "result_memory": _memory_name()}
        client = QmtSharedClient(config)
        gateway = loader.GatewayLoaderService(object(), {})
        reader = loader.SharedMemoryReader(client.loader_memory, mod.LOADER_MEMORY_SIZE)
        publish_packet = client._publish
        revisions: list[int] = []

        def publish_and_read(packet: bytes) -> None:
            publish_packet(packet)
            code, metadata = gateway.parser.parse(reader.read_packet())
            revisions.append(metadata["revision"])
            if acknowledge:
                gateway.pending_strategy = (code, metadata)
                gateway.process_tick()

        monkeypatch.setattr(client, "_publish", publish_and_read)
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now)
        try:
            for _ in range(2):
                assert client.inject(timeout=1 if acknowledge else 0) is acknowledge
                with pytest.raises(loader.GatewayNotReady):
                    reader.read_packet()
                if acknowledge:
                    assert client.health()["ok"]
                    gateway.executor.shutdown()
                assert not client.health()["ok"]
            assert revisions[1] > revisions[0]
        finally:
            gateway.shutdown()
            client.close()

    def test_timeout_does_not_withdraw_another_publication(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """旧发布者超时清理时，保留通道上另一个发布者的新包。"""
        monkeypatch.setattr(mod, "_LOGS_DIR", tmp_path)
        client = QmtSharedClient({"data_path": str(tmp_path / "control.jsonl"),
                                  "loader_memory": _memory_name(), "inject_gate_name": _memory_name()})
        publish_packet = client._publish
        other = build_packet(b"pass", revision=123)

        def replace_packet(packet: bytes) -> None:
            publish_packet(packet)
            publish_packet(other)

        monkeypatch.setattr(client, "_publish", replace_packet)
        reader = self._load_loader().SharedMemoryReader(client.loader_memory, mod.LOADER_MEMORY_SIZE)
        try:
            assert not client.inject(timeout=0)
            assert reader.read_packet() == other
        finally:
            client.close()


class TestHealth:
    def _client(self, tmp_path) -> QmtSharedClient:
        return QmtSharedClient({"data_path": str(tmp_path / "data.jsonl")})

    def test_missing_file(self, tmp_path):
        health = self._client(tmp_path).health()
        assert health["ok"] is False
        assert health["ready"] is False

    def test_ready_and_fresh_heartbeat(self, tmp_path):
        path = tmp_path / "data.jsonl"
        now = time.time()
        records = [
            {"type": "ready", "ts": now, "service_version": SERVICE_VERSION},
            {"type": "heartbeat", "ts": now - 1, "service_version": SERVICE_VERSION},
        ]
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        health = self._client(tmp_path).health()
        assert health["ok"] is True
        assert health["ready"] is True

    def test_fresh_heartbeat_without_ready_is_ready(self, tmp_path):
        """响应文件重建后 QMT 只写 heartbeat，不重写 ready，仍应视为就绪。"""
        path = tmp_path / "data.jsonl"
        path.write_text(
            json.dumps({"type": "heartbeat", "ts": time.time() - 1,
                        "service_version": SERVICE_VERSION}) + "\n",
            encoding="utf-8")
        health = self._client(tmp_path).health()
        assert health["ok"] is True
        assert health["ready"] is True

    def test_old_service_version_requires_reload(self, tmp_path):
        path = tmp_path / "data.jsonl"
        path.write_text(
            json.dumps({"type": "heartbeat", "ts": time.time() - 1}) + "\n",
            encoding="utf-8")
        health = self._client(tmp_path).health()
        # 旧服务仍可用（不阻断业务），只标记需要后台重载
        assert health["ok"] is True
        assert health["version_ok"] is False
        assert health["service_version"] is None
        assert "版本" in health["reason"]

    def test_stale_heartbeat(self, tmp_path):
        path = tmp_path / "data.jsonl"
        records = [
            {"type": "ready", "ts": time.time() - 100,
             "service_version": SERVICE_VERSION},
            {"type": "heartbeat", "ts": time.time() - 100,
             "service_version": SERVICE_VERSION},
        ]
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        health = self._client(tmp_path).health()
        assert health["ok"] is False
        assert health["ready"] is True

    @pytest.mark.parametrize("kind", ["stop", "unrelated"])
    def test_file_mtime_does_not_mean_ready(self, tmp_path: Path, kind: str) -> None:
        path = tmp_path / "data.jsonl"
        path.write_text(json.dumps({"type": kind, "ts": time.time()}) + "\n",
                        encoding="utf-8")

        assert self._client(tmp_path).health()["ok"] is False

    def test_stop_invalidates_recent_heartbeat(self, tmp_path: Path) -> None:
        path = tmp_path / "data.jsonl"
        records = [
            {"type": "heartbeat", "ts": time.time(), "service_version": SERVICE_VERSION},
            {"type": "stop", "ts": time.time()},
        ]
        path.write_text("\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")

        assert self._client(tmp_path).health()["ok"] is False


class TestRequestChannel:
    def test_send_and_read_back(self):
        name = _memory_name() + "_req"
        channel = RequestChannel(name)
        try:
            request = {
                "id": 7, "client": "project", "kind": "query",
                "method": "get_full_tick", "args": [["600000.SH"]],
                "kwargs": {}, "ts": 1.0,
            }
            channel.send(request)
            header = bytes(channel.memory[:24])
            magic, version, seq, length, checksum = struct.unpack("<4sIQII", header)
            assert magic == b"PKR1"
            assert seq % 2 == 0
            body = bytes(channel.memory[24:24 + length])
            assert binascii.crc32(body) & 0xFFFFFFFF == checksum
            assert json.loads(body.decode("utf-8")) == request
        finally:
            channel.close()


class _FakeChannel:
    """发送请求时立即写一条响应记录，模拟 QMT 侧处理。"""

    def __init__(self, path, response_factory):
        self.path = path
        self.response_factory = response_factory

    def send(self, request):
        record = self.response_factory(request)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def close(self):
        pass


class _FakeGate:
    def acquire(self, timeout=0):
        return True

    def release(self):
        pass

    def close(self):
        pass


class _ResultChannelStub:
    """模拟结果共享内存：发送后第一次读取返回工厂生成的记录。"""

    def __init__(self, channel, factory):
        self.channel = channel
        self.factory = factory
        self.returned = False

    def read(self):
        if not self.returned and self.channel.requests:
            self.returned = True
            return self.factory(self.channel.requests[-1])
        return None

    def close(self):
        pass


class TestRequests:
    @staticmethod
    def _client(tmp_path, monkeypatch, factory, timeout=1):
        path = str(tmp_path / "data.jsonl")
        open(path, "a", encoding="utf-8").close()
        client = QmtSharedClient({"data_path": path, "request_timeout": timeout})
        monkeypatch.setattr(client, "health", lambda: {"ok": True, "version_ok": True})
        channel = _FakeResultChannel()
        result = _ResultChannelStub(channel, factory)
        monkeypatch.setattr(client, "_get_channel", lambda: channel)
        monkeypatch.setattr(client, "_get_result", lambda: result)
        monkeypatch.setattr(client, "_get_request_gate", lambda: _FakeGate())
        return client

    def test_bars_returns_payload(self, tmp_path, monkeypatch):
        def factory(request):
            return {
                "type": "data", "id": request["id"], "client": "project",
                "code": request["code"], "period": request["period"],
                "bars": {"index": ["20260105093100"], "fields": {"close": [10.0]}},
                "error": None,
            }

        client = self._client(tmp_path, monkeypatch, factory)
        bars = client.bars("600000.SH", "1m", 5)
        assert bars["fields"]["close"] == [10.0]

    def test_query_error_returns_none(self, tmp_path, monkeypatch):
        def factory(request):
            return {"type": "query", "id": request["id"], "error": "不在白名单"}

        client = self._client(tmp_path, monkeypatch, factory)
        assert client.query("danger", []) is None

    def test_timeout_returns_none(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, factory=lambda r: None,
                              timeout=0.2)
        assert client.bars("600000.SH", "1d", 5) is None
        assert len(client._get_channel().requests) == 1

    def test_offline_never_publishes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        client = self._client(tmp_path, monkeypatch, lambda request: None)
        monkeypatch.setattr(client, "health", lambda: {"ok": False})
        assert client.query("get_full_tick", [["600000.SH"]]) is None
        assert client._get_channel().requests == []

    def test_breaker_admits_only_background_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        ready, release = Event(), Event()

        def factory(request: dict) -> dict:
            ready.set()
            assert release.wait(2)
            return {"type": "query", "id": request["id"], "result": {}}

        client = self._client(tmp_path, monkeypatch, lambda request: None, timeout=0.01)
        assert client.query("get_full_tick") is None
        assert client.query("get_full_tick") is None
        assert len(client._get_channel().requests) == 2
        assert client.query("get_full_tick") is None
        client._retry_at = 0.0
        channel = client._get_channel()
        monkeypatch.setattr(client, "_get_result", lambda: _ResultChannelStub(channel, factory))
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(client._recover_requests)
            try:
                assert ready.wait(1)
                assert pool.submit(client._recover_requests).result(timeout=1) is None
                assert client.query("get_full_tick") is None
                assert len(channel.requests) == 3
            finally:
                release.set()
            first.result(timeout=2)
        assert client.requests_ready()
        assert client.query("get_full_tick", [["600000.SH"]]) == {}
        assert len(channel.requests) == 4

    def test_queue_timeout_does_not_count_as_channel_failure(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, lambda request: None, timeout=0.02)
        with client._lock:
            with pytest.raises(BlockingIOError):
                client.query("get_full_tick", strict=True)
        assert not client._get_channel().requests
        assert client._failures == 0 and client.requests_ready()

    def test_open_failure_retries_only_before_publish(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, lambda request: {
            "id": request["id"], "type": "query", "result": {},
        })
        channel = client._get_channel()
        attempts = 0

        def open_channel():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("共享区暂不可用")
            return channel

        monkeypatch.setattr(client, "_get_channel", open_channel)
        assert client.query("get_full_tick") == {}
        assert attempts == 2 and len(channel.requests) == 1

    def test_unsuccessful_probe_backs_off_and_disabled_never_publishes(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, lambda request: None, timeout=0.02)
        for _ in range(2):
            assert client.query("get_full_tick") is None
        client._retry_at = 0.0
        client._recover_requests()
        assert client._retry_at - time.monotonic() > client.recovery_seconds * 1.5
        assert len(client._get_channel().requests) == 3
        client.enabled = False
        client._retry_at = 0.0
        client._recover_requests()
        assert client.query("get_full_tick") is None
        assert len(client._get_channel().requests) == 3

    def test_recovers_over_real_windows_shared_memory(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        control = tmp_path / "control.jsonl"
        control.write_text(json.dumps({"type": "ready", "ts": time.time(),
                                      "service_version": SERVICE_VERSION}) + "\n", encoding="utf-8")
        request_name, result_name = _memory_name(), _memory_name()
        client = QmtSharedClient({"data_path": str(control), "request_memory": request_name,
                                  "result_memory": result_name, "request_gate_name": f"Local\\{request_name}",
                                  "auto_inject": False, "request_timeout": 0.3})
        request = RequestChannel(request_name)
        result = mod.ResultChannel(result_name)
        listening, issued, released = Event(), Event(), Event()
        served: list[dict] = []

        def peer() -> None:
            previous = mod.read_packet(request.memory, request.size)["id"]
            listening.set()
            sequence = 0
            deadline = time.monotonic() + 3
            while len(served) < 2 and time.monotonic() < deadline:
                packet = mod.read_packet(request.memory, request.size)
                if packet and packet["id"] != previous:
                    previous = packet["id"]
                    served.append(packet)
                    if len(served) == 1:
                        issued.set()
                        assert released.wait(1)
                    body = json.dumps({"type": "query", "id": previous, "result": {}}).encode()
                    sequence = mod.publish_body(result.memory, result.size, body, sequence)
                time.sleep(0.001)

        try:
            monkeypatch.setattr(client, "_active_path", lambda: control)
            for _ in range(2):
                with pytest.raises(TimeoutError):
                    client.query("get_full_tick", strict=True)
            assert not client.requests_ready()
            client._retry_at = time.monotonic() - 1
            with ThreadPoolExecutor(3) as pool:
                worker = pool.submit(peer)
                assert listening.wait(1)
                probe = pool.submit(client._recover_requests)
                try:
                    assert issued.wait(1)
                    assert pool.submit(client._recover_requests).result(1) is None
                    with pytest.raises(ConnectionError):
                        client.query("get_full_tick", [["600000.SH"]], strict=True)
                finally:
                    released.set()
                probe.result(1)
                assert client.requests_ready()
                assert client.query("get_full_tick", [["600000.SH"]], strict=True) == {}
                worker.result(3)
            assert [frame["args"] for frame in served] == [[["000001.SH"]], [["600000.SH"]]]
        finally:
            client.close()
            request.close()
            result.close()

    def test_strict_batch_distinguishes_timeout_and_empty_response(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        timeout = self._client(tmp_path, monkeypatch, factory=lambda r: None, timeout=0.02)
        empty = self._client(tmp_path, monkeypatch, factory=lambda r: {
            "type": "data", "id": r["id"], "bars_map": {}, "strict": r.get("strict"),
        })
        with pytest.raises(TimeoutError):
            timeout.bars_many(["600000.SH"], strict=True)
        assert empty.bars_many(["600000.SH"], strict=True) == {}


class _FakeResultChannel:
    """只记录发送的请求，供结果桩按 id 回包。"""

    def __init__(self):
        self.requests = []

    def sync_sequence(self):
        pass

    def send(self, request):
        self.requests.append(request)

    def close(self):
        pass


class TestPointerAndPrepare:
    def test_prepare_uses_new_timestamp_file(self, tmp_path):
        path = tmp_path / "qmt_shared_data.jsonl"
        path.write_text("", encoding="utf-8")
        client = QmtSharedClient({"data_path": str(path)})
        prepared = client._prepare_data_path()
        assert prepared != path
        assert prepared.name.startswith("qmt_shared_data.")
        assert prepared.parent == path.parent

    def test_pointer_roundtrip(self, tmp_path):
        path = tmp_path / "qmt_shared_data.jsonl"
        client = QmtSharedClient({"data_path": str(path)})
        assert client._active_path() == path
        target = tmp_path / "qmt_shared_data.20260101_010101.jsonl"
        target.write_text("", encoding="utf-8")
        client._write_pointer(target, "digest")
        assert client._active_path() == target

    def test_health_reads_pointer_file(self, tmp_path):
        base = tmp_path / "qmt_shared_data.jsonl"
        active = tmp_path / "qmt_shared_data.20260101_010101.jsonl"
        active.write_text(json.dumps({
            "type": "heartbeat", "ts": time.time(),
            "service_version": SERVICE_VERSION}) + "\n", encoding="utf-8")
        client = QmtSharedClient({"data_path": str(base)})
        client._pointer_path().write_text(str(active), encoding="utf-8")
        assert client.health()["ok"] is True

    def test_successful_inject_is_reused_after_client_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base = tmp_path / "data.jsonl"
        target = tmp_path / "data.20260101_010101.jsonl"
        strategy = tmp_path / "service.py"
        strategy.write_text("request = __REQUEST_MEMORY__\nresult = __RESULT_MEMORY__\n"
                            "path = __DATA_PATH__\n", encoding="utf-8")
        config = {"data_path": str(base), "strategy_path": str(strategy),
                  "loader_memory": _memory_name(), "inject_gate_name": _memory_name()}
        monkeypatch.setattr(mod, "_LOGS_DIR", tmp_path)
        monkeypatch.setattr(mod, "_STRATEGY_DIR", tmp_path)
        client = QmtSharedClient(config)
        monkeypatch.setattr(client, "_prepare_data_path", lambda: target)

        def acknowledge(packet: bytes) -> None:
            target.write_text(json.dumps({"type": "ready", "ts": time.time(),
                                          "service_version": SERVICE_VERSION}) + "\n",
                              encoding="utf-8")

        monkeypatch.setattr(client, "_publish", acknowledge)
        try:
            assert client.inject(timeout=1)
            assert client.data_path == base
        finally:
            client.close()

        restarted = QmtSharedClient(config)
        assert restarted._active_path() == target
        assert restarted._needs_inject() is False
        with strategy.open("a", encoding="utf-8") as handle:
            handle.write("changed = True\n")
        assert restarted._needs_inject() is True


class TestInjectPathSafety:
    """注入前路径校验：配置被改写时不得读取/移动任意文件。"""

    def test_data_path_outside_logs_falls_back(self, tmp_path):
        client = QmtSharedClient({"data_path": str(tmp_path / "evil.jsonl")})
        assert client._safe_inject_paths() is True
        assert str(client.data_path).endswith("client\\logs\\qmt_shared_data.jsonl") or \
            str(client.data_path).endswith("client/logs/qmt_shared_data.jsonl")
        assert str(tmp_path) not in str(client.data_path)

    def test_strategy_path_outside_qmt_collect_rejected(self, tmp_path):
        evil = tmp_path / "evil.py"
        evil.write_text("print('x')", encoding="utf-8")
        client = QmtSharedClient({"strategy_path": str(evil)})
        assert client._safe_inject_paths() is False

    def test_default_paths_pass(self):
        client = QmtSharedClient({})
        assert client._safe_inject_paths() is True
