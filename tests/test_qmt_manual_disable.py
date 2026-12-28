"""QMT 手动停用（spec 104）后端契约测试（qmt_shared）。"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from flask import Flask
from flask.testing import FlaskClient

import client.app.settings_api as settings_api
from client.services import task_registry

pytestmark = pytest.mark.unit


def _disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    import client.services.data_source as ds_mod
    monkeypatch.setattr(ds_mod, "_load_config",
                        lambda: {"qmt_shared": {"enabled": False}})


def test_financial_task_skips_when_qmt_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _disabled(monkeypatch)
    expected = {"skipped": True, "reason": "QMT 已手动停用"}

    assert task_registry._fn_financial() == expected


class _FakeSource:
    def __init__(self) -> None:
        self._account_id = "TEST_ACCOUNT"
        self.ensure_calls = 0

    def ensure_connected(self) -> bool:
        self.ensure_calls += 1
        return True


class _FakeManager:
    def __init__(self) -> None:
        self.active = "qmt_shared"
        self.source = _FakeSource()

    def switch(self, name: str) -> None:
        self.active = name

    def get_active(self) -> _FakeSource:
        return self.source


def _settings_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True,
) -> tuple[FlaskClient, Path, _FakeManager]:
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "data_source": {
            "active": "qmt_shared",
            "qmt_shared": {
                "enabled": enabled,
                "auto_inject": True,
                "account_id": "123",
            },
        },
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(settings_api, "SETTINGS_PATH", path)

    manager = _FakeManager()
    import client.services.data_source as ds_mod
    monkeypatch.setattr(ds_mod, "DataSourceManager", lambda: manager)

    app = Flask(__name__)
    app.register_blueprint(settings_api.settings_bp, url_prefix="/api/local/settings")
    return app.test_client(), path, manager


def test_data_source_get_exposes_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _path, _manager = _settings_client(tmp_path, monkeypatch)
    data = client.get("/api/local/settings/data-source").get_json()["data"]
    assert data["qmt_shared"]["enabled"] is True
    assert data["active"] == "qmt_shared"
    assert data["available"] == ["qmt_shared"]


def test_disable_persists_and_skips_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, path, manager = _settings_client(tmp_path, monkeypatch)
    body = client.put(
        "/api/local/settings/data-source",
        json={"qmt_shared": {"enabled": False}},
    ).get_json()

    assert body["code"] == 200
    assert body["data"]["disabled"] is True
    assert body["data"]["connected"] is False
    assert manager.source.ensure_calls == 0

    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["data_source"]["qmt_shared"]["enabled"] is False


def test_enable_probes_once_and_clears_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, path, manager = _settings_client(tmp_path, monkeypatch, enabled=False)
    body = client.put(
        "/api/local/settings/data-source",
        json={"qmt_shared": {"enabled": True}},
    ).get_json()

    assert body["code"] == 200
    assert body["data"]["disabled"] is False
    assert body["data"]["connected"] is True
    assert manager.source.ensure_calls == 1

    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["data_source"]["qmt_shared"]["enabled"] is True


def test_heartbeat_disabled_does_not_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    import client.app.server as server

    checked = {"count": 0}

    class _Source:
        def check_connection(self) -> bool:
            checked["count"] += 1
            raise AssertionError("停用时不得探测 QMT")

    class _FakeHeartbeatManager:
        active = "qmt_shared"

        def get_active(self) -> _Source:
            return _Source()

    class _StopHeartbeat(BaseException):
        pass

    def _stop_sleep(_seconds: float) -> None:
        raise _StopHeartbeat()

    import client.services.data_source as ds_mod
    monkeypatch.setattr(ds_mod, "DataSourceManager", lambda: _FakeHeartbeatManager())
    monkeypatch.setattr(ds_mod, "_load_config",
                        lambda: {"qmt_shared": {"enabled": False}})
    status: dict[str, object] = {
        "connected": True, "disabled": False, "source": "", "account_id": "",
        "last_check": "", "error": "",
    }
    monkeypatch.setattr(server, "_heartbeat_status", status)
    monkeypatch.setattr(server.time, "sleep", _stop_sleep)

    with pytest.raises(_StopHeartbeat):
        server._heartbeat_loop()

    assert checked["count"] == 0
    assert status["connected"] is False
    assert status["disabled"] is True
    assert status["source"] == "qmt_shared"
    assert status["error"] == "qmt_shared 已手动停用"


def test_readonly_shared_fields_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """data_path / strategy_path 等只允许配置文件维护，API 不得改写。"""
    client, path, _manager = _settings_client(tmp_path, monkeypatch)
    body = client.put(
        "/api/local/settings/data-source",
        json={"qmt_shared": {
            "enabled": True,
            "data_path": "C:/evil.jsonl",
            "strategy_path": "C:/evil.py",
            "loader_memory": "Evil",
        }},
    ).get_json()

    assert body["code"] == 200
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    shared = saved["data_source"]["qmt_shared"]
    assert shared["enabled"] is True
    assert "data_path" not in shared
    assert "strategy_path" not in shared
    assert "loader_memory" not in shared


def test_enabled_must_be_boolean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, path, _manager = _settings_client(tmp_path, monkeypatch)
    before = path.read_text(encoding="utf-8")

    response = client.put(
        "/api/local/settings/data-source",
        json={"qmt_shared": {"enabled": "false"}},
    )

    assert response.status_code == 400
    assert path.read_text(encoding="utf-8") == before
