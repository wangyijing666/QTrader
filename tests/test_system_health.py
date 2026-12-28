"""系统健康检查测试（spec 53）

覆盖：
- `check_health` 结构与 `overall` 最差等级聚合、summary 计数一致
- 探测点独立兜底（抛异常只影响该项，整体不抛）
- 9 个内置探测点的三态判据（注入假依赖）
- `data` 复用 spec 47 inventory；`alerts` 复用 spec 50 stats
- `startup_health_report`：任意状态均只写日志不告警；手动 `/health/notify` 才推送；自身异常不抛
- API 两端点
"""
from __future__ import annotations

from datetime import datetime

import pytest

from client.services import system_health as sh

pytestmark = pytest.mark.unit


def _p(status: str, value="v", detail=None):
    return lambda: {"status": status, "value": value, "detail": detail}


# ── 结构 / 聚合 ──────────────────────────────────────


class TestCheckHealth:
    def test_结构与摘要一致(self):
        r = sh.check_health(probes={"a": _p("ok"), "b": _p("warn"),
                                    "c": _p("error"), "d": _p("unknown")},
                            now=datetime(2026, 9, 23, 20, 0, 0))
        assert r["checked_at"] == "2026-09-23 20:00:00"
        assert r["summary"] == {"ok": 1, "warn": 1, "error": 1, "unknown": 1}
        assert r["overall"] == "error"
        assert len(r["items"]) == 4
        assert set(r["items"][0]) == {"item", "label", "status", "value", "detail"}

    @pytest.mark.parametrize("statuses,expected", [
        (["ok", "ok"], "ok"),
        (["ok", "warn"], "warn"),
        (["warn", "error"], "error"),
        (["ok", "unknown"], "unknown"),
        ([], "unknown"),
    ])
    def test_overall取最差(self, statuses, expected):
        r = sh.check_health(probes={f"p{i}": _p(s) for i, s in enumerate(statuses)})
        assert r["overall"] == expected

    def test_探测抛异常只影响该项(self):
        def _boom():
            raise RuntimeError("probe exploded")

        r = sh.check_health(probes={"good": _p("ok"), "bad": _boom})
        assert r["overall"] == "error"
        bad = next(i for i in r["items"] if i["item"] == "bad")
        assert bad["status"] == "error" and "probe exploded" in bad["detail"]
        good = next(i for i in r["items"] if i["item"] == "good")
        assert good["status"] == "ok"

    def test_非法状态归为unknown(self):
        r = sh.check_health(probes={"x": lambda: {"status": "bogus"}})
        assert r["items"][0]["status"] == "unknown"

    def test_空返回不抛(self):
        r = sh.check_health(probes={"x": lambda: None})
        assert r["items"][0]["status"] == "unknown"

    def test_空探测表(self):
        r = sh.check_health(probes={})
        assert r["overall"] == "unknown" and r["items"] == []

    def test_内置探测只含在用的九项(self):
        assert set(sh.PROBES) == {"mysql", "qmt", "datasource", "scheduler", "data",
                                  "alerts", "llm", "logs", "ws"}

    def test_标签齐全(self):
        for name in sh.PROBES:
            assert sh._LABELS.get(name), name


# ── 各探测点三态 ─────────────────────────────────────


class TestProbes:
    def test_qmt_disabled_is_warn_without_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import client.services.data_source as ds_mod

        monkeypatch.setattr(ds_mod, "_load_config", lambda: {
            "qmt_shared": {"enabled": False}})
        result = sh._probe_qmt()
        assert result["status"] == "warn"
        assert result["value"] == "已手动停用"

    def test_data复用inventory(self, monkeypatch):
        import client.services.data_inventory as di

        monkeypatch.setattr(di, "build_inventory", lambda **kw: {
            "expected_date": "2026-09-23",
            "summary": {"stale": 1, "warn": 0, "fresh": 6},
            "tasks": [{"task_key": "kline", "fresh": "stale"}]})
        r = sh._probe_data()
        assert r["status"] == "error" and "kline" in r["detail"]

        monkeypatch.setattr(di, "build_inventory", lambda **kw: {
            "expected_date": "2026-09-23",
            "summary": {"stale": 0, "warn": 2, "fresh": 5},
            "tasks": [{"task_key": "news", "fresh": "warn"}]})
        assert sh._probe_data()["status"] == "warn"

        monkeypatch.setattr(di, "build_inventory", lambda **kw: {
            "expected_date": "2026-09-23",
            "summary": {"stale": 0, "warn": 0, "fresh": 7}, "tasks": []})
        assert sh._probe_data()["status"] == "ok"

    def test_alerts复用stats(self, monkeypatch):
        import client.services.alert_router as ar

        monkeypatch.setattr(ar, "get_stats", lambda: {
            "counters": {"failed": 1, "sent": 2, "suppressed": 0}, "pending": [{"t": 1}]})
        assert sh._probe_alerts()["status"] == "error"

        monkeypatch.setattr(ar, "get_stats", lambda: {
            "counters": {"failed": 0, "sent": 2, "suppressed": 1}, "pending": [{"t": 1}]})
        assert sh._probe_alerts()["status"] == "warn"

        monkeypatch.setattr(ar, "get_stats", lambda: {
            "counters": {"failed": 0, "sent": 2, "suppressed": 0}, "pending": []})
        assert sh._probe_alerts()["status"] == "ok"

    def test_llm未就绪为warn(self, monkeypatch):
        """纯观察：模块已加载时读 is_agent_ready；未加载时不触发初始化"""
        import sys

        import client.app.agent as agent       # 确保模块已加载（模拟服务进程）

        monkeypatch.setattr(agent, "is_agent_ready", lambda: False)
        assert sh._probe_llm()["status"] == "warn"
        monkeypatch.setattr(agent, "is_agent_ready", lambda: True)
        assert sh._probe_llm()["status"] == "ok"

    def test_llm未加载时不触发初始化(self, monkeypatch):
        """体检不得有副作用：模块未加载 → 报"未加载"，且不得把它 import 进来"""
        import sys

        saved = sys.modules.pop("client.app.agent", None)
        try:
            r = sh._probe_llm()
            assert r["status"] == "warn" and "未加载" in str(r["value"])
            assert "client.app.agent" not in sys.modules, "探测点不应触发 Agent 初始化"
        finally:
            if saved is not None:
                sys.modules["client.app.agent"] = saved

    def test_scheduler_未启动为error(self, monkeypatch):
        import client.services.task_scheduler as ts

        monkeypatch.setattr(ts, "get_scheduler", lambda: None)
        assert sh._probe_scheduler()["status"] == "error"

        class _Job:
            next_run_time = "2026-09-24 15:30:00"

        class _Sched:
            running = True

            @staticmethod
            def get_jobs():
                return [_Job()]

        monkeypatch.setattr(ts, "get_scheduler", lambda: _Sched())
        r = sh._probe_scheduler()
        assert r["status"] == "ok" and "1 个任务" in r["value"]

    def test_ws未注册为warn(self, monkeypatch):
        import client.services.market_ws as mw

        monkeypatch.setattr(mw, "_WS_REGISTERED", False, raising=False)
        assert sh._probe_ws()["status"] == "warn"
        monkeypatch.setattr(mw, "_WS_REGISTERED", True, raising=False)
        assert sh._probe_ws()["status"] == "ok"

    def test_logs体积接近上限为warn(self, monkeypatch, tmp_path):
        import client.app.logging_setup as ls

        f = tmp_path / "app.log"
        f.write_bytes(b"x" * 100)
        monkeypatch.setattr(ls, "get_log_path", lambda: f)
        monkeypatch.setattr(ls, "_load_yaml_config", lambda: {"max_bytes": 100})
        assert sh._probe_logs()["status"] == "warn"

        monkeypatch.setattr(ls, "_load_yaml_config", lambda: {"max_bytes": 10 * 1024 * 1024})
        assert sh._probe_logs()["status"] == "ok"

    def test_logs未初始化setup时回落默认路径(self, monkeypatch, tmp_path):
        """实测：脚本进程未调用 setup_logging，get_log_path() 会抛错 → 不能因此判 error"""
        import client.app.logging_setup as ls

        def _boom():
            raise RuntimeError("setup_logging 尚未调用")

        monkeypatch.setattr(ls, "get_log_path", _boom)
        r = sh._probe_logs()
        assert r["status"] in ("ok", "warn")     # 回落到默认路径后按体积判定

    def test_datasource_stub为error(self, monkeypatch):
        import client.services.data_source as ds

        class _M:
            active = "_StubSource"

        monkeypatch.setattr(ds, "DataSourceManager", lambda: _M())
        assert sh._probe_datasource()["status"] == "error"

        class _M2:
            active = "qmt_shared"

        monkeypatch.setattr(ds, "DataSourceManager", lambda: _M2())
        assert sh._probe_datasource()["status"] == "ok"

    def test_mysql异常为error(self, monkeypatch):
        import client.services.db_pool as dp

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(dp, "execute_query", _boom)
        r = sh.PROBES["mysql"]()          # 探测表自带兜底（_guarded）
        assert r["status"] == "error" and "db down" in r["detail"]

        monkeypatch.setattr(dp, "execute_query", lambda *a, **k: [{"ok": 1}])
        assert sh.PROBES["mysql"]()["status"] == "ok"

    def test_qmt异常为error(self, monkeypatch):
        import client.services.data_source as ds_mod
        from client.services.qmt_shared_source import QmtSharedSource

        monkeypatch.setattr(ds_mod, "_load_config", lambda: {
            "qmt_shared": {"enabled": True}})
        monkeypatch.setattr(QmtSharedSource, "check_connection", lambda self: False)
        assert sh.PROBES["qmt"]()["status"] == "error"

        monkeypatch.setattr(QmtSharedSource, "check_connection", lambda self: True)
        assert sh._probe_qmt()["status"] == "ok"


# ── 启动期报告 ───────────────────────────────────────


class TestStartupReport:
    def test_有error项只记录启动体检不告警(self, monkeypatch, caplog):
        calls: list = []
        import client.services.alert_router as ar

        monkeypatch.setattr(ar, "alert", lambda *a, **kw: calls.append((a, kw)) or {})
        r = sh.startup_health_report(probes={"mysql": _p("error", "无返回", "连不上"),
                                            "qmt": _p("ok")})
        assert r["overall"] == "error"
        assert calls == [], "启动体检不应自动推送告警"
        assert "总体=error" in caplog.text and "连不上" in caplog.text

    def test_健康时不告警(self, monkeypatch):
        calls: list = []
        import client.services.alert_router as ar

        monkeypatch.setattr(ar, "alert", lambda *a, **kw: calls.append(1))
        r = sh.startup_health_report(probes={"mysql": _p("ok"), "qmt": _p("warn")})
        assert r["overall"] == "warn" and calls == []

    def test_体检自身异常不抛(self, monkeypatch):
        monkeypatch.setattr(sh, "check_health", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        r = sh.startup_health_report()
        assert r["overall"] == "unknown" and "boom" in r["error"]

    def test_日志逐项输出(self, caplog):
        import logging
        with caplog.at_level(logging.INFO):
            sh.emit_health_report(sh.check_health(probes={"mysql": _p("ok", "1ms"),
                                                          "qmt": _p("error", "未连接", "桥接不可达")}))
        assert "[HEALTH]" in caplog.text
        assert "总体=error" in caplog.text
        assert "桥接不可达" in caplog.text


# ── 真实环境 ─────────────────────────────────────────


class TestRealEnv:
    def test_真实体检跑通且包含九项(self):
        r = sh.check_health()
        assert len(r["items"]) == 9
        assert r["overall"] in ("ok", "warn", "error", "unknown")
        assert sum(r["summary"].values()) == 9
        for it in r["items"]:
            assert it["status"] in ("ok", "warn", "error", "unknown")

    def test_真实体检耗时(self):
        import time
        t0 = time.monotonic()
        sh.check_health()
        assert time.monotonic() - t0 < 15, "体检耗时过长（探测点引入慢调用）"


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.system_api import system_bp
        app = Flask(__name__)
        app.register_blueprint(system_bp, url_prefix="/api/local/system")
        app.config["TESTING"] = True
        return app.test_client()

    def test_health端点(self, client, monkeypatch):
        monkeypatch.setattr(sh, "check_health",
                            lambda **kw: {"checked_at": "t", "overall": "ok",
                                          "summary": {"ok": 1}, "items": []})
        resp = client.get("/api/local/system/health")
        assert resp.status_code == 200
        d = resp.get_json()["data"]
        assert d["overall"] == "ok"

    def test_notify端点在异常时标记已推送(self, client, monkeypatch):
        monkeypatch.setattr(sh, "check_health",
                            lambda **kw: {"checked_at": "t", "overall": "error",
                                          "summary": {"error": 1},
                                          "items": [{"item": "mysql", "label": "MySQL",
                                                     "status": "error", "value": "x",
                                                     "detail": "d"}]})
        import client.services.alert_router as ar
        calls: list = []
        monkeypatch.setattr(ar, "alert", lambda *a, **kw: calls.append((a, kw)) or {})
        resp = client.post("/api/local/system/health/notify")
        assert resp.status_code == 200
        d = resp.get_json()["data"]
        assert d["notified"] is True and d["error_items"] == ["mysql"]
        assert calls and "系统体检异常" in calls[0][0][1]

    def test_notify端点在健康时不推送(self, client, monkeypatch):
        monkeypatch.setattr(sh, "check_health",
                            lambda **kw: {"checked_at": "t", "overall": "ok",
                                          "summary": {"ok": 1}, "items": []})
        d = client.post("/api/local/system/health/notify").get_json()["data"]
        assert d["notified"] is False
