"""评测报告读取测试（spec 93 §2.6 前端数据源）"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask
from flask.testing import FlaskClient

pytestmark = pytest.mark.unit

from client.app.metrics_api import metrics_bp
from client.services import eval_report


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _report(**overrides):
    base = {
        "schema_version": 1,
        "mode": "mock",
        "started_at": "2026-10-21T06:30:29+08:00",
        "cases_version": "case-version-1",
        "case_count": 22,
        "assertion_instances": 73,
        "pass_rate": 1.0,
        "by_assertion": {"tool_choice": 1.0},
        "metrics": {"tool_selection_accuracy": 1.0, "hallucination_rate": 0.0,
                    "memory_hit_rate": None},
        "thresholds_met": True,
        "manual_review_required": True,
        "failures": [],
    }
    base.update(overrides)
    return base


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FlaskClient:
    from client.services import agent_call_storage

    # 常规报告用例不依赖共享测试库中上一次浏览器清除的时间点。
    monkeypatch.setattr(agent_call_storage, "read_dashboard_since", lambda: None)
    app = Flask(__name__)
    app.register_blueprint(metrics_bp, url_prefix="/api/local/metrics")
    app.config["TESTING"] = True
    return app.test_client()


class TestPayload:

    def test_no_report_returns_unavailable(self, tmp_path):
        payload = eval_report.build_payload(tmp_path)
        assert payload["available"] is False
        assert payload["note"]

    def test_latest_report_loaded(self, tmp_path):
        _write(tmp_path / "eval_20261020T120000.json", _report(pass_rate=0.8))
        _write(tmp_path / "eval_20261021T063029.json", _report())
        payload = eval_report.build_payload(tmp_path)
        assert payload["available"] is True
        assert payload["report_file"] == "eval_20261021T063029.json"
        assert payload["pass_rate"] == 1.0
        assert payload["mode"] == "mock"
        assert payload["new_failures"] == []

    def test_baseline_diff(self, tmp_path):
        _write(tmp_path / "eval_baseline.json", _report())
        _write(tmp_path / "eval_20261021T070000.json",
               _report(pass_rate=0.9, failures=[
                   {"case_id": "authz-001", "assertion": "role_boundary", "detail": "x"},
               ]))
        payload = eval_report.build_payload(tmp_path)
        assert payload["available"] is True
        assert payload["new_failures"] == [["role_boundary", "authz-001"]]
        assert payload["fixed"] == []
        assert payload["baseline_file"] == "eval_baseline.json"

    def test_broken_report_skipped(self, tmp_path):
        (tmp_path / "eval_20261021T070000.json").write_text("{bad", encoding="utf-8")
        payload = eval_report.build_payload(tmp_path)
        assert payload["available"] is False


class TestEndpoint:

    def test_endpoint_returns_payload(self, client, monkeypatch, tmp_path):
        _write(tmp_path / "eval_20261021T063029.json", _report())
        monkeypatch.setattr(eval_report, "REPORTS_DIR", tmp_path)
        body = client.get("/api/local/metrics/eval").get_json()
        assert body["ok"] is True
        assert body["data"]["available"] is True
        assert body["data"]["case_count"] == 22

    def test_endpoint_unavailable_is_200(self, client, monkeypatch, tmp_path):
        monkeypatch.setattr(eval_report, "REPORTS_DIR", tmp_path)
        body = client.get("/api/local/metrics/eval").get_json()
        assert body["code"] == 200
        assert body["data"]["available"] is False

    def test_history_paginates_and_selects_old_run(self, client, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Path) -> None:
        monkeypatch.setattr(eval_report, "REPORTS_DIR", tmp_path)
        _write(tmp_path / "eval_20261112T100000.json", _report(label="第一次"))
        _write(tmp_path / "eval_20261113T100000.json", _report(label="第二次"))
        _write(tmp_path / "eval_outcomes_baseline.json", _report(is_baseline=True))
        api = "/api/local/metrics/eval"
        first = client.get(f"{api}/history?limit=1").get_json()["data"]
        second = client.get(f"{api}/history?limit=1&offset=1").get_json()["data"]
        assert [row["label"] for row in first["reports"]] == ["第二次"] and first["has_more"]
        assert [row["label"] for row in second["reports"]] == ["第一次"] and not second["has_more"]
        selected = client.get(api, query_string={"report_file": second["reports"][0]["report_file"]})
        assert selected.get_json()["data"]["label"] == "第一次"
        assert client.get(api, query_string={"report_file": "../eval_20261112T100000.json"}).status_code == 404

    @pytest.mark.parametrize("legacy", [True, False])
    def test_archived_trace_uses_run_artifacts_only(self, client, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path, legacy: bool) -> None:
        monkeypatch.setattr(eval_report, "REPORTS_DIR", tmp_path)
        run_id = "a" * 32
        filename = "eval_20261113T100000_live.json"
        fields = {"run_id": run_id, "trials": [{"trace_id": "trace-1", "session_id": "session-1"}]}
        calls = [{"call_key": "response-1", "input_tokens": 6, "output_tokens": 4, "total_cost": "0.01"}]
        if legacy:
            trace = tmp_path / "legacy_trace.jsonl"
            _write(tmp_path / "audit.json", {"run_id": run_id, "trials": [{"trace_id": "trace-1", "call": calls[0]}]})
            fields["baseline_metadata"] = {"trace_path": "tests/eval/reports/legacy_trace.jsonl",
                                           "audit_path": "tests/eval/reports/audit.json"}
        else:
            archive = tmp_path / "archives" / run_id
            (archive / "trace").mkdir(parents=True)
            (archive / "sessions").mkdir()
            trace = archive / "trace" / "events_20200101.jsonl"
            _write(archive / "calls.json", {"trace-1": calls})
            (archive / "sessions" / "session-1.jsonl").write_text(
                '\n'.join(json.dumps(row, ensure_ascii=False) for row in (
                    {"key": "session-1"}, {"role": "user", "content": "查行情"},
                    {"role": "assistant", "content": "真实回复", "tool_results": ["内部数据"]},
                )), encoding="utf-8")
            fields["archive_version"] = 1
        _write(tmp_path / filename, _report(**fields))
        trace.write_text('\n'.join(json.dumps(row) for row in (
            {"trace_id": "trace-1", "ts": 1000, "run_id": "run-1", "event_type": "model.requesting",
             "model": "m1", "payload": {"response_id": "response-1"}},
            {"trace_id": "trace-2", "ts": 1001, "event_type": "foreign"},
            {"trace_id": "trace-1", "ts": 1100, "type": "conversation_summary", "duration_ms": 100},
        )), encoding="utf-8")
        from client.services import agent_call_storage

        cutoff = datetime.fromisoformat("2026-11-13T10:30:00+08:00").astimezone().replace(tzinfo=None)
        monkeypatch.setattr(agent_call_storage, "read_dashboard_since", lambda: cutoff)
        prefix = "/api/local/metrics/eval"
        assert not client.get(prefix).get_json()["data"]["available"]
        assert client.get(f"{prefix}/history").get_json()["data"]["reports"] == []
        assert client.get(prefix, query_string={"report_file": filename}).status_code == 404
        fresh = "eval_20261113T103000_live.json"
        _write(tmp_path / fresh, _report(started_at="2026-11-13T02:30:00+00:00"))
        page = client.get(f"{prefix}/history?limit=1").get_json()["data"]
        assert [row["report_file"] for row in page["reports"]] == [fresh] and not page["has_more"]
        assert client.get(prefix).get_json()["data"]["report_file"] == fresh
        api = f"/api/local/metrics/eval/{filename}/trace"
        payload = client.get(f"{api}/trace-1").get_json()["data"]
        assert payload["trace"]["event_count"] == 2
        assert payload["tree"]["root"]["duration_ms"] == 100
        assert '"cost": 0.01' in json.dumps(payload["tree"])
        assert payload["messages"] == ([] if legacy else [
            {"role": "user", "content": "查行情"}, {"role": "assistant", "content": "真实回复"}])
        assert client.get(f"{api}/trace-2").status_code == 404


class TestModeMismatch:

    def test_live_report_not_compared_with_mock_baseline(self, tmp_path):
        """live 与 mock 基线不可比，不得产出假「新增失败」"""
        _write(tmp_path / "eval_baseline.json", _report(mode="mock"))
        _write(tmp_path / "eval_20261021T070000_live.json",
               _report(mode="live", pass_rate=0.9, failures=[
                   {"case_id": "tool-select-001", "assertion": "tool_choice", "detail": "x"},
               ]))
        payload = eval_report.build_payload(tmp_path)
        assert payload["mode"] == "live"
        assert payload["new_failures"] == []
        assert payload["baseline_file"] is None
        assert "评测模式" in (payload["note"] or "")

    def test_unselected_case_is_not_reported_as_fixed(self) -> None:
        baseline = _report(case_ids=["a", "b"], failures=[
            {"assertion": "tool_choice", "case_id": "b", "detail": "用例失败"},
        ])
        current = _report(case_ids=["a"])

        result = eval_report.compare_reports(current, baseline)

        assert result["comparable"] is False
        assert result["fixed"] == []
