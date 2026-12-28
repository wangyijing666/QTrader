"""会话摘要的访问边界、最近更新顺序与目录扫描成本。"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from typing import Any

import pytest
from flask import Flask

from client.app import chat_access, chat_api


def _header(root: Path, sid: str, **extra: Any) -> None:
    """以实际首行格式保存最小摘要，消息不参与列表排序。"""
    data = {"key": sid, "title": sid, "msg_count": 0, **extra}
    (root / f"{sid}.jsonl").write_text(json.dumps(data) + "\n", encoding="utf-8")


def _list() -> list[dict[str, Any]]:
    with Flask(__name__).app_context():
        return chat_api.list_sessions().get_json()["data"]


def test_recent_sessions_use_last_activity_before_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """近期续问的旧会话不能被按创建时间截掉。"""
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    for i in range(52):
        _header(tmp_path, f"row{i}", created_at=f"2026-11-01T00:00:{i:02}")
    _header(tmp_path, "continued", created_at="2026-10-01", updated_at="2026-12-01")
    _header(tmp_path, "other", updated_at="2026-12-05", principal="other")

    rows = _list()

    assert len(rows) == 50
    assert [row["key"] for row in rows[:2]] == ["continued", "row51"]
    assert rows[-1]["key"] == "row3"


def test_scan_checks_identity_on_each_read_without_per_file_resolve(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """相同大小与时间戳的原子替换也不能沿用旧标题或旧调用者权限。"""
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    _header(tmp_path, "mine", principal="first")
    for i in range(8):
        _header(tmp_path, f"private{i}", principal="other")
    calls: list[Path] = []
    resolve = Path.resolve

    def counted(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path == tmp_path or path.parent == tmp_path:
            calls.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    token = chat_access.active.set(chat_access.Identity("first", False, False))
    try:
        assert [row["key"] for row in _list()] == ["mine"]
        assert len(calls) <= 1
        path = tmp_path / "mine.jsonl"
        before = path.stat()
        _header(tmp_path, "temp", principal="other")
        replacement = tmp_path / "temp.jsonl"
        replacement.write_bytes(replacement.read_bytes().replace(b"temp", b"mine"))
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(path)
        assert path.stat().st_size == before.st_size
        assert _list() == []
    finally:
        chat_access.active.reset(token)


def test_summary_rejects_broken_or_unsafe_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    _header(tmp_path, "valid")
    _header(tmp_path, "space name")
    (tmp_path / "dir.jsonl").mkdir()
    (tmp_path / "bad.jsonl").write_text("{", encoding="utf-8")
    (tmp_path / "mismatch.jsonl").write_text('{"key":"elsewhere"}', encoding="utf-8")
    _header(tmp_path, "wrong_type", created_at={"value": 1})

    assert [row["key"] for row in _list()] == ["valid"]


def test_session_list_ignores_links_and_does_not_remove_target(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    directory = tmp_path / "sessions"
    directory.mkdir()
    monkeypatch.setattr(chat_api, "_SESSION_DIR", directory)
    _header(tmp_path, "linked")
    target = tmp_path / "linked.jsonl"
    try:
        (directory / "linked.jsonl").symlink_to(target)
    except OSError:
        pytest.skip("当前系统未授权创建符号链接")
    with Flask(__name__).app_context():
        assert _list() == []
        assert chat_api.clear_all_sessions().status_code == 200
    assert target.is_file()


def test_live_file_identity_is_verified_before_reading_header(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """枚举后、打开前发生替换时，不允许已打开的其他文件充当原首行。"""
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    _header(tmp_path, "mine")
    _header(tmp_path, "different")
    path = tmp_path / "mine.jsonl"
    prior = path.stat()
    replacement = tmp_path / "different.jsonl"
    replacement.write_bytes(replacement.read_bytes().replace(b"different", b"mine"))
    replacement.replace(path)
    assert chat_api._read_header(path, "mine", expected=prior) is None
    assert [row["key"] for row in _list()] == ["mine"]


def _history_app(monkeypatch: pytest.MonkeyPatch, directory: Path) -> Flask:
    """所有请求只接触临时会话目录，不连接模型和图片数据库。"""
    monkeypatch.setattr(chat_api, "_SESSION_DIR", directory)
    monkeypatch.setattr(chat_api, "_ACTIVE_SESSION_TURNS", {})
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    return app


@pytest.mark.parametrize("body", ['{"role":"assistant"', "null", "[]", "{}", "", '{"role":"assistant","images":"x"}',
                                  '{"role":"assistant","stats":{"elapsed":NaN}}'])
def test_corrupt_message_does_not_look_like_complete_history(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> None:
    """损坏的尾行既不能返回前半段作为完整记录，也不能使接口抛出非 JSON 页面。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "mine", msg_count=2)
    path = tmp_path / "mine.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write('{"role":"user","content":"不应返回片段"}\n' + body + "\n")
    before = path.read_bytes()

    result = app.test_client().get("/api/agent/sessions/mine/messages")

    assert result.status_code == 500 and result.get_json()["code"] == 500
    assert result.get_json()["error"] and "data" not in result.get_json()
    assert path.read_bytes() == before


def test_clear_preflights_all_sessions_and_honors_active_owner(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """本人活动会话阻止整批清空，另一主体正在回复不妨碍清理本人的历史。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "a")
    _header(tmp_path, "z")
    _header(tmp_path, "private", principal="another")
    chat_api._ACTIVE_SESSION_TURNS.update({"z": object(), "private": object()})
    client = app.test_client()

    conflict = client.post("/api/agent/sessions/clear")

    assert conflict.status_code == 409
    assert conflict.get_json()["deletedKeys"] == [] and conflict.get_json()["failedCount"] == 2
    assert {p.stem for p in tmp_path.iterdir()} == {"a", "z", "private"}
    chat_api._ACTIVE_SESSION_TURNS.pop("z")
    assert client.post("/api/agent/sessions/clear").status_code == 200
    assert {p.stem for p in tmp_path.iterdir()} == {"private"}


@pytest.mark.parametrize("failure", ["open", "unlink", "images"])
def test_clear_reports_only_confirmed_deletions_and_keeps_intact_failed_session(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str) -> None:
    """读、删、图片库任一环节失败，保留失败项和别人的会话，继续处理同一批其他记录。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "a")
    _header(tmp_path, "busy", has_images=True)
    _header(tmp_path, "private", principal="another", has_images=True)
    _header(tmp_path, "z")
    path = tmp_path / "busy.jsonl"
    before = path.read_bytes()
    images = []
    original_open, original_unlink = Path.open, Path.unlink

    def open_path(file: Path, *args: Any, **kwargs: Any) -> Any:
        if failure == "open" and file == path:
            raise PermissionError("文件繁忙")
        return original_open(file, *args, **kwargs)

    def unlink_path(file: Path, *args: Any, **kwargs: Any) -> None:
        if failure == "unlink" and file.parent == tmp_path and "busy" in file.name:
            raise PermissionError("文件繁忙")
        original_unlink(file, *args, **kwargs)

    def remove_images(sid: str) -> None:
        images.append(sid)
        if failure == "images":
            raise RuntimeError("图片库未完成删除")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_path)
        patch.setattr(Path, "unlink", unlink_path)
        patch.setattr(chat_api, "delete_images", remove_images)
        result = app.test_client().post("/api/agent/sessions/clear")

    assert result.status_code == 500 and result.is_json
    payload = result.get_json()
    assert payload["code"] == 500 and payload["error"] and payload["failedCount"] == 1
    assert sorted(payload["deletedKeys"]) == ["a", "z"] and "private" not in result.text
    assert {p.stem for p in tmp_path.iterdir()} == {"busy", "private"}
    assert path.read_bytes() == before
    assert images == (["busy"] if failure == "images" else [])


def test_delete_restores_session_if_image_removal_fails(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """单条删除与批量清空共享图片保护，失败后能再次打开原会话。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "mine", has_images=True)
    calls = []

    def unavailable(sid: str) -> None:
        calls.append(sid)
        raise RuntimeError("图片库暂不可用")

    monkeypatch.setattr(chat_api, "delete_images", unavailable)
    client = app.test_client()
    result = client.delete("/api/agent/sessions/mine")

    assert result.status_code == 500 and result.is_json and result.get_json()["error"]
    assert calls == ["mine"] and client.get("/api/agent/sessions/mine/messages").status_code == 200


def test_clear_rechecks_owner_after_preflight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """预检后原子更换的会话不再属于当前用户，不得删除新文件或其中的图片。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "first")
    _header(tmp_path, "later")
    remove = chat_api._remove_session_file
    images = []

    def replace_after_scan(sid: str) -> Any:
        if sid == "later":
            _header(tmp_path, "later", principal="another", has_images=True)
        return remove(sid)

    monkeypatch.setattr(chat_api, "_remove_session_file", replace_after_scan)
    monkeypatch.setattr(chat_api, "delete_images", images.append)
    result = app.test_client().post("/api/agent/sessions/clear")

    assert (tmp_path / "later.jsonl").is_file() and not images
    assert result.status_code != 200 and result.get_json()["deletedKeys"] == ["first"]
    assert result.get_json()["failedCount"] == 1 and "later" not in result.text


def test_clear_absent_directory_keeps_empty_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    directory = tmp_path / "missing"
    app = _history_app(monkeypatch, directory)

    result = app.test_client().post("/api/agent/sessions/clear")

    assert result.status_code == 200 and not directory.exists()


def test_unreadable_history_directory_never_looks_empty(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """目录权限临时不可用，列举和清空均需提示失败，并保持目录原状。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "mine")
    original = Path.iterdir

    def blocked(file: Path) -> Any:
        if file == tmp_path:
            raise PermissionError("目录繁忙")
        return original(file)

    monkeypatch.setattr(Path, "iterdir", blocked)
    client = app.test_client()
    listing = client.get("/api/agent/sessions")
    clearing = client.post("/api/agent/sessions/clear")

    for reply in (listing, clearing):
        assert reply.status_code == 500 and reply.is_json and reply.get_json()["error"]
    assert clearing.get_json()["deletedKeys"] == [] and clearing.get_json()["failedCount"] == 0
    assert (tmp_path / "mine.jsonl").is_file()


def test_image_backup_failure_does_not_delete_original(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """即使暂存空间不足，也要保留原文件和图片，不得先删后补。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "mine", has_images=True)
    path = tmp_path / "mine.jsonl"
    before = path.read_bytes()
    deleted = []
    write = Path.write_bytes

    def no_space(file: Path, data: bytes) -> int:
        if file.parent == tmp_path:
            raise OSError("空间不足")
        return write(file, data)

    monkeypatch.setattr(Path, "write_bytes", no_space)
    monkeypatch.setattr(chat_api, "delete_images", deleted.append)
    reply = app.test_client().delete("/api/agent/sessions/mine")

    assert reply.status_code == 500 and reply.is_json
    assert not deleted and path.read_bytes() == before


def test_unreadable_active_session_stops_clear_before_any_removal(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """活跃会话即使读头失败，仍可依靠已登记的回合主体阻止清空。"""
    app = _history_app(monkeypatch, tmp_path)
    _header(tmp_path, "ready")
    (tmp_path / "busy.jsonl").write_text("{", encoding="utf-8")
    chat_api._ACTIVE_SESSION_TURNS["busy"] = chat_api._ActiveTurn("current")

    reply = app.test_client().post("/api/agent/sessions/clear")

    assert reply.status_code == 409 and reply.get_json()["deletedKeys"] == []
    assert (tmp_path / "ready.jsonl").is_file()


def test_concurrent_large_scans_keep_caller_permissions_and_bound_workers(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """多个客户端共享受限读取线程，归属核验必须在持有本次身份的调用方完成。"""
    _history_app(monkeypatch, tmp_path)
    for owner in ("first", "second"):
        for i in range(64):
            _header(tmp_path, f"{owner}{i:02}", principal=owner, updated_at=f"2026-10-{1 + i // 24:02}T{i % 24:02}:00:00")
    _header(tmp_path, "local")
    readers: set[int] = set()
    callers: set[int] = set()
    read = chat_api._read_header

    def record(path: Path, session_id: str, *, expected: os.stat_result | None = None) -> dict[str, Any] | None:
        readers.add(threading.get_ident())
        assert expected is not None
        return read(path, session_id, expected=expected)

    def identities(owner: str) -> list[str]:
        callers.add(threading.get_ident())
        token = chat_access.active.set(chat_access.Identity(owner, False, False))
        try:
            return [row["key"] for row in _list()]
        finally:
            chat_access.active.reset(token)

    monkeypatch.setattr(chat_api, "_read_header", record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(identities, ["first", "second"]))

    assert readers.isdisjoint(callers) and 1 <= len(readers) <= 4
    for owner, rows in zip(("first", "second"), results, strict=True):
        assert rows == [f"{owner}{i:02}" for i in range(63, 13, -1)]
