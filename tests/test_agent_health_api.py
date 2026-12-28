"""Agent 依赖健康接口测试。"""
import pytest
from flask import Flask

from client.app import agent_health_api as api

pytestmark = [pytest.mark.unit, pytest.mark.agent]

def test_agent_health_overall_and_probes(monkeypatch):
    monkeypatch.setattr(api, "_probe_llm", lambda: {"status": "degraded"})
    monkeypatch.setattr(api, "_probe_qmt", lambda: {"status": "ok"})
    monkeypatch.setattr(api, "_probe_mysql", lambda: {"status": "ok"})
    app = Flask(__name__)
    app.register_blueprint(api.agent_health_bp)
    r = app.test_client().get("/api/local/agent/health")
    body = r.get_json()
    assert r.status_code == 200
    assert body["status"] == "degraded"
    assert body["data"]["probes"]["llm"]["status"] == "degraded"


def test_agent_health_error_wins(monkeypatch):
    monkeypatch.setattr(api, "_probe_llm", lambda: {"status": "degraded"})
    monkeypatch.setattr(api, "_probe_qmt", lambda: {"status": "error"})
    monkeypatch.setattr(api, "_probe_mysql", lambda: {"status": "ok"})
    app = Flask(__name__)
    app.register_blueprint(api.agent_health_bp)
    body = app.test_client().get("/api/local/agent/health").get_json()
    assert body["status"] == "error"
