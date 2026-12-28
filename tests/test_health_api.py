"""`/api/health` 契约测试（spec 95 §2.5）

守护点：
  1. 既有 `status` / `python` 字段**不删不变**（该端点扁平结构，非 `{code,data}` 信封）；
  2. 新增 `data_source.{source,connected,degraded,reason,checked_at}`；
  3. **`status` 不因数据源断开而变 error** —— 这是关键语义：
     「QMT 没启动」不等于「服务故障」，否则容器健康检查会误判；
  4. 数据源状态读取异常时端点仍返回 200（自身绝不 500）。
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask.testing import FlaskClient

from client.app import server
from client.app.server import create_app

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10"])
def test_main_rejects_non_loopback_before_initialization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str,
) -> None:
    """非回环配置须在启用日志、Agent 或调度前拒绝。"""
    from client.app import logging_setup

    settings = tmp_path / "settings.yaml"
    settings.write_text(f"server:\n  host: '{host}'\n  port: 5858\n", encoding="utf-8")
    monkeypatch.setattr(server, "SETTINGS_PATH", settings)

    def unexpected_start() -> None:
        pytest.fail("不允许在配置拒绝前初始化运行服务")

    monkeypatch.setattr(logging_setup, "setup_logging", unexpected_start)
    with pytest.raises(ValueError, match="只允许回环地址"):
        server.main()


def test_local_endpoints_share_validated_ports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """一键启动使用同一份端口配置，拒绝前后端端口冲突。"""
    settings = tmp_path / "settings.yaml"
    monkeypatch.setattr(server, "SETTINGS_PATH", settings)
    settings.write_text(
        "server:\n  host: localhost\n  port: 15858\n  frontend_port: 15173\n",
        encoding="utf-8",
    )
    assert server._local_endpoints() == ("127.0.0.1", 15858, 15173)

    settings.write_text("server:\n  port: 15858\n  frontend_port: 15858\n", encoding="utf-8")
    with pytest.raises(ValueError, match="server.frontend_port"):
        server._local_endpoints()


def test_recovery_bypasses_normal_initialization_and_rejects_mutations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """恢复实例在普通应用初始化之前分流，旧写入路径统一被拦截。"""
    from flask import Flask

    settings = tmp_path / "settings.yaml"
    settings.write_text("server:\n  mode: recovery_read_only\n  port: 15858\n", encoding="utf-8")
    for folder in ("sessions", "trace", "reports"):
        (tmp_path / folder).mkdir()
    monkeypatch.setattr(server, "SETTINGS_PATH", settings)
    monkeypatch.setenv("QTRADER_RECOVERY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QTRADER_SQL_DB", "isolated_recovery_test")
    monkeypatch.setenv("QTRADER_SQL_USERNAME", "recovery_reader")
    monkeypatch.setenv("QTRADER_SQL_PASSWORD", "test-only")

    def unexpected_start() -> Flask:
        pytest.fail("恢复模式不能创建普通应用或启动调度")

    def observe(app: Flask, **kwargs: object) -> None:
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 15858
        with app.test_client() as client:
            assert client.get("/api/health").json["mode"] == "recovery_read_only"
            assert client.get("/").status_code == 200
            for path in ("/api/agent/chat-stream", "/api/agent/trade-plan/confirm", "/api/local/plans/monitor/tick",
                         "/api/local/plans/generate", "/api/local/metrics/reset", "/api/agent/sessions/clear"):
                assert client.post(path).status_code == 403
            assert client.get("/api/local/plans/alerts").status_code == 404
            assert client.get("/api/agent/trade-plan/pending").status_code == 404

    monkeypatch.setattr(server, "create_app", unexpected_start)
    monkeypatch.setattr(server, "_start_heartbeat", unexpected_start)
    monkeypatch.setattr(server, "_prewarm_scan_cache", unexpected_start)
    monkeypatch.setattr(Flask, "run", observe)
    server.main()

    monkeypatch.setenv("QTRADER_SQL_USERNAME", "root")
    with pytest.raises(ValueError, match="不能使用 root"):
        server.main()


@pytest.mark.parametrize("mode", ["read_only", "recovery_read_only"])
def test_recovery_configuration_does_not_fall_back_to_normal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str,
) -> None:
    """未知模式或没有备份目录时，启动直接失败。"""
    settings = tmp_path / "settings.yaml"
    settings.write_text(f"server:\n  mode: {mode}\n", encoding="utf-8")
    monkeypatch.setattr(server, "SETTINGS_PATH", settings)
    monkeypatch.delenv("QTRADER_RECOVERY_DATA_DIR", raising=False)
    with pytest.raises(ValueError, match="server.mode" if mode == "read_only" else "QTRADER_RECOVERY_DATA_DIR"):
        server.main()


def test_recovery_artifact_rejects_normal_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """已打包的恢复产物不能因为漏配置而初始化普通服务。"""
    (tmp_path / "RECOVERY_ONLY").touch()
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SETTINGS_PATH", tmp_path / "missing.yaml")
    with pytest.raises(ValueError, match="只允许显式启动"):
        server.main()


def _patch_enabled(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> None:
    from client.services import data_source, qmt_shared_source

    def load_test_config() -> dict:
        return {"active": "qmt_shared", "qmt_shared": {"enabled": enabled, "auto_inject": False}}

    monkeypatch.setattr(data_source, "_load_config", load_test_config)
    monkeypatch.setattr(qmt_shared_source, "_load_config", load_test_config)


@pytest.fixture(autouse=True)
def _qmt_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """健康测试隔离管理器和后台注入，避免读取真实终端状态或账户。"""
    from client.services import data_source, qmt_shared_source

    _patch_enabled(monkeypatch, True)
    monkeypatch.setattr(data_source, "_manager_instance", None)
    monkeypatch.setattr(qmt_shared_source.QmtSharedSource, "start_auto_inject", lambda self: None)
    monkeypatch.setattr(qmt_shared_source.QmtSharedSource, "check_connection", lambda self: False)
    yield


@pytest.fixture(scope="module")
def client():
    app = create_app()
    return app.test_client()


class TestHealthEndpoint:

    def test_keeps_legacy_fields(self, client):
        """既有字段不得删除（外部监控 / Docker HEALTHCHECK 依赖）"""
        body = client.get("/api/health").get_json()
        assert body["status"] == "ok"
        assert body["python"]

    def test_has_data_source_block(self, client):
        """新增数据源块，字段齐全"""
        ds = client.get("/api/health").get_json()["data_source"]
        assert set(ds) == {
            "source", "connected", "disabled", "degraded", "reason", "checked_at",
            "fallbacks",
        }
        assert isinstance(ds["connected"], bool)
        assert isinstance(ds["degraded"], bool)

    def test_status_stays_ok_when_data_source_down(self, client, monkeypatch):
        """**核心语义**：数据源断开时 status 仍为 ok，只体现在 degraded"""
        from client.services.qmt_shared_source import QmtSharedSource

        monkeypatch.setattr(QmtSharedSource, "check_connection", lambda self: False)
        body = client.get("/api/health").get_json()
        assert body["status"] == "ok", "数据源断开不得把服务健康状态改成 error"
        assert body["data_source"]["connected"] is False
        assert body["data_source"]["degraded"] is True

    def test_manual_disable_visible_without_probe(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from client.services.qmt_shared_source import QmtSharedSource

        _patch_enabled(monkeypatch, False)

        def _boom(self):
            raise AssertionError("停用时不得探测数据源")

        monkeypatch.setattr(QmtSharedSource, "check_connection", _boom)
        ds = client.get("/api/health").get_json()["data_source"]
        assert ds["disabled"] is True
        assert ds["connected"] is False
        assert ds["degraded"] is True
        assert ds["source"] == "qmt_shared"
        assert ds["reason"] == "qmt_shared 已手动停用"
        assert ds["checked_at"]

    def test_account_health_reflects_manual_disable_without_probe(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from client.app import server
        from client.services.qmt_shared_source import QmtSharedSource

        monkeypatch.setattr(server, "_heartbeat_status", {
            "connected": True, "disabled": False, "source": "qmt_shared",
            "account_id": "TEST", "last_check": "20:00:00", "error": "",
        })
        _patch_enabled(monkeypatch, False)
        monkeypatch.setattr(server.time, "strftime", lambda _fmt: "20:01:02")

        data = client.get("/api/local/account/health").get_json()["data"]
        assert data["connected"] is False
        assert data["disabled"] is True
        assert data["source"] == "qmt_shared"
        assert data["error"] == "qmt_shared 已手动停用"
        assert data["last_check"] == "20:01:02"

    @pytest.mark.parametrize(("current", "expected"), [
        ("demo_account", "dem*******nt"), ("short", "*****"), ("", ""), (None, ""),
    ])
    def test_only_masked_current_account_in_health(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, current: str | None, expected: str,
    ) -> None:
        """心跳旧账户不可回显，服务存活接口也不应暴露资金账号。"""
        from client.services import data_source

        source = SimpleNamespace(_account_id=current, check_connection=lambda: True)
        manager = SimpleNamespace(get_active=lambda: source)
        monkeypatch.setattr(data_source, "DataSourceManager", lambda: manager)
        monkeypatch.setattr(server, "_heartbeat_status", {"account_id": "old_account"})

        response = client.get("/api/local/account/health")
        status = client.get("/api/health")

        assert response.get_json()["data"]["account_id"] == expected
        assert response.cache_control.no_store
        assert "account_id" not in status.get_json()["data_source"]
        assert "old_account" not in status.get_data(as_text=True)

    def test_state_read_error_does_not_echo_account(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """通道错误可能带账号，不得写入响应或健康日志。"""
        from client.services import data_source

        def fail() -> bool:
            raise RuntimeError("读取 demo_account 失败")

        source = SimpleNamespace(_account_id="demo_account", check_connection=fail)
        monkeypatch.setattr(data_source, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))

        status = client.get("/api/health")
        account = client.get("/api/local/account/health")

        assert status.get_json()["data_source"]["degraded"] is True
        assert account.get_json()["code"] == 503 and account.get_json()["data"] is None
        assert "demo_account" not in status.get_data(as_text=True) + account.get_data(as_text=True) + caplog.text

    def test_tdx_detail_is_not_queried_by_liveness(self, client, monkeypatch):
        from client.services import tdx_import_service

        called = False

        def _unexpected():
            nonlocal called
            called = True
            raise AssertionError("/api/health 不得查询 TDX 业务表")

        monkeypatch.setattr(tdx_import_service, "get_tdx_health_status", _unexpected)
        r = client.get("/api/health")
        assert r.status_code == 200
        assert called is False
        assert r.get_json()["data_source"]["fallbacks"]["tdx"]["detail_deferred"] is True

    def test_connected_true_when_service_ready(self, client, monkeypatch):
        from client.services.qmt_shared_source import QmtSharedSource

        monkeypatch.setattr(QmtSharedSource, "check_connection", lambda self: True)
        ds = client.get("/api/health").get_json()["data_source"]
        assert ds["connected"] is True
        assert ds["degraded"] is False

    def test_never_raises_when_state_unreadable(self, client, monkeypatch):
        """状态读取异常 → 仍 200，且如实标 degraded（健康端点自身绝不 500）"""
        from client.services.qmt_shared_source import QmtSharedSource

        def _boom(self):
            raise RuntimeError("shared state exploded")

        monkeypatch.setattr(QmtSharedSource, "check_connection", _boom)
        r = client.get("/api/health")
        assert r.status_code == 200
        ds = r.get_json()["data_source"]
        assert ds["degraded"] is True
        assert "状态读取失败" in ds["reason"]
