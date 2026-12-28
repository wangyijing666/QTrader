"""Grafana Agent 资产完整性测试（spec 39 P4）。"""
import json
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "client/infra/grafana/dashboards/qtrader-agent.json"
ALERTS = ROOT / "client/infra/grafana/alerts/qtrader-agent.yaml"


def test_dashboard_has_four_core_panels():
    data = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    titles = {p["title"] for p in data["panels"]}
    assert titles == {"Agent QPS", "LLM P95 延迟", "工具成功率", "LLM 熔断状态"}
    assert all(p.get("targets") for p in data["panels"])


def test_alert_rules_include_error_rate_and_breaker():
    data = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))
    rules = data["groups"][0]["rules"]
    names = {r["alert"] for r in rules}
    assert len(rules) == 4
    assert "AgentHighErrorRate" in names
    assert any("> 0.05" in r["expr"] for r in rules)
