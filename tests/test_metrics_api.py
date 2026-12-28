"""指标查询 API 契约测试（spec 92 §2.4 / §2.7）

用裸 Flask + 只注册 `metrics_bp`（与 tests/test_report_api.py 同风格），
不依赖 MySQL、不依赖真实 REGISTRY（monkeypatch 底层函数）。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask
from flask.testing import FlaskClient

pytestmark = pytest.mark.unit

from client.app.metrics_api import metrics_bp


@pytest.fixture
def metrics_client() -> FlaskClient:
    app = Flask(__name__)
    app.register_blueprint(metrics_bp, url_prefix="/api/local/metrics")
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def client(metrics_client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> FlaskClient:
    from client.services import agent_call_storage

    # 单元契约不读取共享测试库中上一次验收的统计起点。
    monkeypatch.setattr(agent_call_storage, "read_dashboard_since", lambda: None)
    return metrics_client


@pytest.mark.parametrize("endpoint", [
    "overview", "tokens", "ttft", "quality", "conversations", "attribution", "alerts",
    "quantiles?metric=tool", "timeseries?metric=tokens",
])
def test_dashboard_database_read_failure_is_not_empty(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, endpoint: str,
) -> None:
    """统计起点正常、明细 SQL 失败时不能把故障报成零调用、无告警或无样本。"""
    from client.services import agent_call_storage as storage

    db = Mock()
    db.execute.side_effect = OSError("内部连接详情")
    monkeypatch.setattr(storage, "_db", lambda: db)

    response = client.get(f"/api/local/metrics/{endpoint}")

    assert response.status_code == 500
    body = response.get_json()
    assert body["code"] == 500 and body["ok"] is False and body["data"] is None
    assert body["msg"] and "内部连接详情" not in body["msg"]


def test_overview_reuses_one_window_without_crossing_requests(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一轮概览三张表各读一次。空表仍是成功，下一轮不复用上次数据。"""
    from client.services import agent_call_storage as storage

    db = Mock()
    db.execute.return_value = []
    monkeypatch.setattr(storage, "_db", lambda: db)

    results = [client.get("/api/local/metrics/overview?window=24h") for _ in range(2)]

    for result in results:
        assert result.status_code == 200
        overview = result.get_json()["data"]
        assert overview["kpi"]["llm_calls"] == 0
        starts = {section["since_ts"] for section in overview["quantiles"].values()}
        assert starts == {overview["tokens"]["since_ts"]}
    tables = [call.args[0].split(" FROM ")[1].split()[0] for call in db.execute.call_args_list]
    assert Counter(tables) == {"agent_conversation": 2, "agent_llm_call": 2, "agent_tool_call": 2}
    assert len({call.args[1] for call in db.execute.call_args_list[:3]}) == 1


def test_token_trend_reuses_reads_but_adjacent_alerts_are_distinct(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """输入输出共用一批原始调用，相邻告警窗口保留独立过滤条件。"""
    from client.services import agent_call_storage as storage

    db = Mock()
    db.execute.return_value = []
    monkeypatch.setattr(storage, "_db", lambda: db)

    trend = client.get("/api/local/metrics/timeseries?metric=tokens&window=5m")
    alerts = client.get("/api/local/metrics/alerts?window=5m")

    assert trend.status_code == alerts.status_code == 200
    assert db.execute.call_count == 7
    ranges = [call.args[1] for call in db.execute.call_args_list[1:]]
    assert ranges[0] == ranges[1] == ranges[2]
    assert ranges[3] == ranges[4] == ranges[5]
    assert ranges[0] != ranges[3]


# ── /quantiles ──

class TestQuantilesEndpoint:

    def test_default_metric_is_agent(self, client):
        r = client.get("/api/local/metrics/quantiles")
        body = r.get_json()
        assert r.status_code == 200
        assert body["code"] == 200 and body["ok"] is True
        assert body["data"]["metric"] == "agent"
        assert body["data"]["window"] == "all"
        assert body["data"]["window_semantics"] == "cumulative_all_time"

    @pytest.mark.parametrize("metric", ["agent", "llm", "tool"])
    def test_all_three_metrics_reachable(self, client, metric):
        body = client.get(f"/api/local/metrics/quantiles?metric={metric}").get_json()
        assert body["code"] == 200
        assert body["data"]["metric"] == metric
        assert body["data"]["unit"] == "seconds"
        assert isinstance(body["data"]["buckets"], list)

    def test_payload_has_all_contract_fields(self, client):
        """§2.4 逐字段写死的键一个都不能少"""
        data = client.get("/api/local/metrics/quantiles?metric=tool").get_json()["data"]
        expected = {
            "metric", "metric_name", "window", "window_semantics", "since", "since_ts",
            "unit", "buckets", "group_label", "groups_by", "samples", "count", "sum",
            "p50", "p90", "p95", "p99", "capped", "low_sample",
            "min_samples_recommended", "groups", "note",
        }
        assert expected <= set(data)

    def test_invalid_metric_returns_400(self, client):
        r = client.get("/api/local/metrics/quantiles?metric=bogus")
        body = r.get_json()
        assert r.status_code == 400
        assert body["code"] == 400 and body["ok"] is False
        assert body["msg"] == "metric 必须是 agent|llm|tool"
        assert body["data"] is None

    @pytest.mark.parametrize("window", ["2h", "30m", "8d", "anything"])
    def test_invalid_window_returns_400_not_silent_downgrade(self, client, window):
        """非法 window 必须 400 且文案含「滑动窗口」——禁止静默降级为 all"""
        r = client.get(f"/api/local/metrics/quantiles?metric=agent&window={window}")
        body = r.get_json()
        assert r.status_code == 400
        assert "滑动窗口" in body["msg"]

    def test_error_shape_is_not_5xx(self, client):
        """错误一律 400 形状，不返回 5xx"""
        r = client.get("/api/local/metrics/quantiles?metric=bogus")
        assert r.status_code == 400

    def test_empty_data_returns_200_with_null_quantiles(self, client, monkeypatch):
        """无样本时必须 200 + p95=null + count=0，**不得报错**"""
        from client.infra import quantile as q

        monkeypatch.setattr(q, "quantiles", lambda metric, window="all": {
            "metric": metric, "metric_name": q.SUPPORTED_METRICS[metric], "window": window,
            "window_semantics": "cumulative_since_start", "since": None, "since_ts": None,
            "unit": "seconds", "buckets": [0.5, 1, 2, 5, 10, 30], "group_label": "model",
            "groups_by": "model", "samples": 0, "count": 0, "sum": 0.0,
            "p50": None, "p90": None, "p95": None, "p99": None,
            "capped": False, "low_sample": True,
            "min_samples_recommended": q.MIN_SAMPLES_RECOMMENDED,
            "groups": [], "note": "无样本",
        })
        r = client.get("/api/local/metrics/quantiles?metric=llm")
        body = r.get_json()
        assert r.status_code == 200
        assert body["data"]["p95"] is None and body["data"]["count"] == 0
        assert body["data"]["note"] == "无样本"

    def test_underlying_failure_degrades_to_500_error_body(self, client, monkeypatch):
        """底层意外异常 → 500 错误体（不是未捕获堆栈）"""
        from client.infra import quantile as q

        def _boom(metric, window="all"):
            raise RuntimeError("kaboom")
        monkeypatch.setattr(q, "quantiles", _boom)
        r = client.get("/api/local/metrics/quantiles?metric=agent")
        assert r.status_code == 500
        assert r.get_json()["ok"] is False


# ── /tokens ──

class TestTokensEndpoint:

    @pytest.fixture
    def empty_token_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """单独验证未清除的空窗口，不依赖测试库是否残留调用。"""
        from client.services import llm_cost

        monkeypatch.setattr(llm_cost, "build_cost_report_from_window", lambda _window: {"models": []})

    def test_ok_shape(self, client: FlaskClient, empty_token_window: None) -> None:
        data = client.get("/api/local/metrics/tokens").get_json()["data"]
        assert data["window"] == "all"
        assert data["window_semantics"] == "cumulative_since_start"
        assert set(data["totals"]) == {
            "input_tokens", "output_tokens", "total_tokens", "total_cost",
            "pricing_missing_models",
        }
        assert isinstance(data["models"], list)
        assert "currency" in data and "note" in data

    @pytest.mark.parametrize("window", ["5m", "1h", "24h", "7d"])
    def test_rolling_window_reachable(self, client, window):
        r = client.get(f"/api/local/metrics/tokens?window={window}")
        assert r.status_code == 200
        data = r.get_json()["data"]
        assert data["window"] == window
        assert data["window_semantics"] == "rolling_window"

    def test_invalid_window_returns_400(self, client):
        r = client.get("/api/local/metrics/tokens?window=2h")
        assert r.status_code == 400
        assert "滑动窗口" in r.get_json()["msg"]

    def test_point_in_time_fields_present(self, client):
        """必须带 since / since_ts（调用方据此知道不是最近 N 分钟）"""
        data = client.get("/api/local/metrics/tokens").get_json()["data"]
        assert "since" in data and "since_ts" in data

    def test_underlying_failure_degrades(self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
                                         empty_token_window: None) -> None:
        from client.services import llm_cost

        def _boom() -> None:
            raise RuntimeError("kaboom")
        monkeypatch.setattr(llm_cost, "build_cost_report", _boom)
        r = client.get("/api/local/metrics/tokens")
        assert r.status_code == 500
        assert r.get_json()["ok"] is False


# ── 路由与既有 /metrics 不冲突 ──

def test_prefix_does_not_shadow_prometheus_metrics_route():
    """`/api/local/metrics/*` 与根路径 `/metrics` 前缀不同，互不遮蔽"""
    app = Flask(__name__)
    app.register_blueprint(metrics_bp, url_prefix="/api/local/metrics")
    rules = {str(r) for r in app.url_map.iter_rules()}
    assert "/api/local/metrics/quantiles" in rules
    assert "/api/local/metrics/tokens" in rules
    assert "/api/local/metrics/timeseries" in rules
    assert "/api/local/metrics/ttft" in rules
    assert "/api/local/metrics/quality" in rules
    assert "/api/local/metrics/conversations" in rules
    assert "/api/local/metrics/overview" in rules
    assert "/metrics" not in rules


def test_reset_only_changes_dashboard_scope(
    metrics_client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """以真实测试库验证统计清除后，新旧记录和证据正文仍可按原 ID 回查。"""
    from datetime import datetime
    from json import dumps
    from uuid import uuid4

    from client.app.observability_api import observability_bp
    from client.infra import agent_observability, execution_evidence as evidence
    from client.infra.metrics_window import store
    from client.services import agent_call_storage as storage
    from client.services import llm_cost
    from client.services.local_db import get_db

    client = metrics_client
    store.clear()
    db = get_db("live")
    prefix = "/api/local/metrics"
    trace_id = uuid4().hex
    legacy_id = uuid4().hex
    legacy_url = f"{prefix}/trace/{legacy_id}/review"
    evidence_url = f"/api/local/observability/executions/{trace_id}"
    base_url = "http://127.0.0.1:5858"
    client.application.config["EXECUTION_EVIDENCE_PORTS"] = (5858, 5173)
    client.application.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    old = datetime.now().timestamp() - 10
    historic = tmp_path / "events_20260101.jsonl"
    historic.write_text(dumps({
        "type": "conversation_summary", "trace_id": legacy_id, "ts": int(old * 1000),
        "outcome": "completed", "duration_ms": 500, "llm_calls": 1, "tool_calls": 1,
    }) + "\n", encoding="utf-8")
    monkeypatch.setattr(agent_observability, "_load_config", lambda: {"dir": str(tmp_path)})
    try:
        store.record_llm_call(call_key="old", trace_id=legacy_id, model="m", at=old,
                              duration_ms=200, ttft_ms=50, input_tokens=10, output_tokens=5)
        store.record_tool_call(trace_id=legacy_id, tool_name="查询", at=old, success=False,
                               duration_ms=10, result_text="原工具摘要")
        store.record_conversation(trace_id=legacy_id, at=old, duration_ms=500, llm_calls=1, tool_calls=1)
        before_legacy = client.get(legacy_url)
        assert before_legacy.status_code == 200
        assert before_legacy.get_json()["data"]["trace"]["summary"]["duration_ms"] == 500
        assert client.get(f"{prefix}/overview").get_json()["data"]["kpi"]["tool_failures"] == 1
        with evidence.execution("validation.metrics_reset", trace_id=trace_id):
            payload_id = evidence.record("test.payload", "可回查的测试正文", label="fixture")
        assert payload_id is not None
        body_url = f"{evidence_url}/payloads/{payload_id}"
        before = client.get(body_url, base_url=base_url)
        assert before.status_code == 200 and before.get_json()["data"]["text"] == "可回查的测试正文"

        response = client.post(f"{prefix}/reset")
        assert response.status_code == 200
        since = response.get_json()["data"]["dashboard_since"]
        def unexpected_cumulative_read() -> None:
            pytest.fail("清除后的成本窗口不能回读累计指标")

        monkeypatch.setattr(llm_cost, "build_cost_report", unexpected_cumulative_read)
        for window in ("all", "5m"):
            overview = client.get(f"{prefix}/overview?window={window}").get_json()["data"]
            assert overview["dashboard_since"] == since
            assert overview["kpi"]["conversations"] == overview["kpi"]["llm_calls"] == 0
            assert overview["kpi"]["tool_calls"] == 0
            assert overview["quantiles"]["agent"]["count"] == 0
            assert overview["tokens"]["models"] == []
            assert client.get(f"{prefix}/ttft?window={window}").get_json()["data"]["count"] == 0
            assert client.get(f"{prefix}/conversations?window={window}").get_json()["data"]["conversations"] == []
            points = client.get(f"{prefix}/timeseries?window={window}").get_json()["data"]["points"]
            assert all(point["count"] == 0 for point in points)
        assert storage.fetch_llm_calls(trace_id=legacy_id)[0]["input_tokens"] == 10
        [old_tool] = storage.fetch_tool_calls_by_trace(legacy_id)
        assert old_tool["result_text"] == "原工具摘要"
        assert len(storage.fetch_conversations()) == 1
        assert client.get(legacy_url).get_json() == before_legacy.get_json()
        old_v2 = client.get(f"/api/local/observability/executions/{legacy_id}", base_url=base_url)
        assert old_v2.status_code == 404 and old_v2.get_json()["msg"] == "执行不存在"
        assert client.get(evidence_url, base_url=base_url).get_json()["data"]["record_version"] == 2
        assert client.get(body_url, base_url=base_url).get_json() == before.get_json()

        start = datetime.fromisoformat(since).timestamp()
        store.record_conversation(trace_id="new", at=start, duration_ms=200)
        rows = client.get(f"{prefix}/conversations").get_json()["data"]["conversations"]
        assert [row["trace_id"] for row in rows] == ["new"]
    finally:
        db.execute_update("DELETE FROM agent_trace_run WHERE trace_id = %s", (trace_id,))
        db.execute_update("DELETE FROM agent_dashboard_state WHERE id = 1")
        store.clear()


# ── 二期：趋势 / 质量 / 对话 / trace / 概览 ──

class TestWindowEndpoints:

    def _store(self):
        from client.infra.metrics_window import store
        store.clear()
        return store

    def test_timeseries_contract(self, client):
        store = self._store()
        store.record_llm_call(call_key="k1", model="m", duration_ms=100)
        data = client.get(
            "/api/local/metrics/timeseries?metric=llm_calls&window=5m"
        ).get_json()["data"]
        assert data["metric"] == "llm_calls"
        assert data["window"] == "5m"
        assert data["points"]
        assert "ts_iso" in data["points"][-1]
        store.clear()

    def test_timeseries_requests_maps_to_llm_calls(self, client):
        """前端「请求数」读 llm_calls（窗口存储没有 requests 指标）"""
        store = self._store()
        store.record_llm_call(call_key="k2", model="m", duration_ms=100)
        data = client.get(
            "/api/local/metrics/timeseries?metric=requests&window=5m"
        ).get_json()["data"]
        assert sum(point["count"] for point in data["points"]) == 1
        store.clear()

    def test_timeseries_tokens_merges_input_and_output(self, client):
        store = self._store()
        store.record_llm_call(call_key="k3", model="m",
                              input_tokens=10, output_tokens=2)
        data = client.get(
            "/api/local/metrics/timeseries?metric=tokens&window=5m"
        ).get_json()["data"]
        assert sum(point["sum"] for point in data["points"]) == 12
        store.clear()

    def test_timeseries_invalid_metric_returns_400(self, client):
        r = client.get("/api/local/metrics/timeseries?metric=bogus")
        assert r.status_code == 400
        assert "metric 必须是" in r.get_json()["msg"]

    def test_ttft_contract(self, client):
        store = self._store()
        store.record_llm_call(call_key="k4", model="m", ttft_ms=1200)
        data = client.get("/api/local/metrics/ttft?window=5m").get_json()["data"]
        assert data["count"] == 1
        assert data["p95"] == 1.2
        assert data["metric_name"] == "qtrader_llm_ttft_seconds"
        store.clear()

    def test_quality_contract(self, client):
        store = self._store()
        store.record_conversation(duration_ms=100, llm_calls=2, tool_calls=0,
                                  trace_id="t1")
        store.record_tool_call(tool_name="a", duration_ms=5, success=False)
        data = client.get("/api/local/metrics/quality?window=5m").get_json()["data"]
        assert data["conversations"] == 1
        assert data["zero_tool_rate"] == 1.0
        assert data["tool_failure_rate"] == 1.0
        assert data["top_failed_tools"][0]["tool_name"] == "a"
        store.clear()

    def test_conversations_contract(self, client):
        store = self._store()
        store.record_conversation(duration_ms=100, llm_calls=2, tool_calls=1,
                                  trace_id="t1", session_id="s1")
        data = client.get(
            "/api/local/metrics/conversations?window=5m"
        ).get_json()["data"]
        assert data["conversations"][0]["trace_id"] == "t1"
        assert data["conversations"][0]["session_id"] == "s1"
        store.clear()

    def test_trace_not_found_returns_empty_not_500(self, client):
        body = client.get("/api/local/metrics/trace/nope").get_json()
        assert body["ok"] is True
        assert body["data"]["event_count"] == 0
        assert body["data"]["events"] == []

    def test_overview_contract(self, client):
        store = self._store()
        store.record_conversation(duration_ms=100, llm_calls=2, tool_calls=1,
                                  trace_id="t1")
        data = client.get("/api/local/metrics/overview?window=5m").get_json()["data"]
        assert set(data["quantiles"]) == {"agent", "llm", "tool"}
        assert set(data["kpi"]) >= {
            "conversations", "llm_calls", "tool_calls", "tool_failures",
            "tool_failure_rate",
        }
        assert data["kpi"]["conversations"] == 1
        assert "tokens" in data and "quality" in data
        store.clear()

    @pytest.mark.parametrize("path", [
        "/timeseries?metric=llm_calls&window=2h",
        "/quality?window=2h",
        "/conversations?window=2h",
        "/overview?window=2h",
    ])
    def test_invalid_window_on_new_endpoints(self, client, path):
        assert client.get("/api/local/metrics" + path).status_code == 400


class TestTraceTreeEndpoint:
    """Trace / Span 调用树（spec 93 §7.1）"""

    def _patch(self, monkeypatch, events, calls):
        from client.infra import agent_observability
        from client.services import agent_call_storage

        monkeypatch.setattr(agent_observability, "load_trace",
                            lambda *a, **k: {"events": events})
        monkeypatch.setattr(agent_call_storage, "fetch_llm_calls",
                            lambda *a, **k: calls)

    def test_empty_trace_returns_null_root(self, client, monkeypatch):
        self._patch(monkeypatch, [], [])
        body = client.get("/api/local/metrics/trace/nope/tree").get_json()
        assert body["ok"] is True
        assert body["data"]["root"] is None
        assert body["data"]["event_count"] == 0
        assert body["data"]["truncated"] is False

    def test_tree_shape_and_enrichment(self, client, monkeypatch):
        events = [
            {"type": "event", "ts": 1000, "event_type": "model.requesting",
             "trace_id": "t1", "run_id": "r1", "root_run_id": "r1",
             "payload": {"response_id": "resp1",
                         "request": {"request_options": {"model": "m1"}}}},
            {"type": "event", "ts": 2500, "event_type": "model.completed",
             "trace_id": "t1", "run_id": "r1", "root_run_id": "r1",
             "payload": {"response_id": "resp1",
                         "model_request_telemetry": {"duration_ms": 1500}}},
        ]
        calls = [{"call_key": "resp1", "input_tokens": 10, "output_tokens": 2,
                  "cached_tokens": 0, "reasoning_tokens": 0,
                  "total_cost": 0.01, "success": 1, "duration_ms": 1500}]
        self._patch(monkeypatch, events, calls)
        data = client.get("/api/local/metrics/trace/t1/tree").get_json()["data"]
        assert data["root"]["kind"] == "run"
        model = data["root"]["children"][0]["children"][0]
        assert model["kind"] == "model"
        assert model["tokens"]["input"] == 10
        assert model["cost"] == 0.01

    def test_broken_storage_returns_empty_tree(self, client, monkeypatch):
        from client.infra import agent_observability

        def _boom(*_a, **_k):
            raise RuntimeError("storage exploded")

        monkeypatch.setattr(agent_observability, "load_trace", _boom)
        body = client.get("/api/local/metrics/trace/t1/tree").get_json()
        assert body["ok"] is False
        assert body["code"] == 500


def test_trace_review_reads_retained_events_outside_dashboard_window(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """复盘读取旧文件和按 Trace 关联的计量，隐藏旧版原始载荷。"""
    import json
    import time

    from client.infra import agent_observability
    from client.services import agent_call_storage

    old = int((time.time() - 12 * 86400) * 1000)
    rows = [
        {"trace_id": "old", "ts": old, "event_type": "model.requesting", "run_id": "r1", "root_run_id": "r1",
         "payload": {"response_id": "resp1", "raw": "仅供测试的原始载荷"}},
        {"trace_id": "old", "ts": old + 123, "event_type": "model.completed", "run_id": "r1", "root_run_id": "r1",
         "payload": {"response_id": "resp1"}},
        {"trace_id": "old", "ts": old + 124, "type": "conversation_summary", "outcome": "stop"},
    ]
    (tmp_path / "events_20261001.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    monkeypatch.setattr(agent_observability, "_config", {"dir": str(tmp_path)})

    def read_calls(*, trace_id: str) -> list[dict]:
        assert trace_id == "old"
        assert agent_call_storage.dashboard_since.get() is None
        return [{"call_key": "resp1", "input_tokens": 11, "output_tokens": 2, "total_cost": 0.01}]

    monkeypatch.setattr(agent_call_storage, "fetch_llm_calls", read_calls)
    prefix = "/api/local/metrics/trace/old"
    assert client.get(prefix).get_json()["data"]["event_count"] == 0
    response = client.get(f"{prefix}/review")
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["trace"]["event_count"] == data["tree"]["event_count"] == 3
    assert "payload" not in data["trace"]["events"][0]
    model = data["tree"]["root"]["children"][0]["children"][0]
    assert model["duration_ms"] == 123
    assert model["tokens"]["input"] == 11
    assert model["cost"] == 0.01


class TestAttributionEndpoint:
    """成本归因（spec 93 §7.2）"""

    def _patch(self, monkeypatch, llm, tools):
        from client.services import agent_call_storage

        monkeypatch.setattr(agent_call_storage, "fetch_llm_calls",
                            lambda *a, **k: llm)
        monkeypatch.setattr(agent_call_storage, "fetch_tool_calls",
                            lambda *a, **k: tools)

    def test_empty_payload(self, client, monkeypatch):
        self._patch(monkeypatch, [], [])
        data = client.get("/api/local/metrics/attribution?window=all").get_json()["data"]
        assert data["by_trace"] == []
        assert data["total_cost"] == 0.0
        assert data["note"] == "无样本"

    def test_shape_and_reconcile(self, client, monkeypatch):
        self._patch(monkeypatch, [
            {"trace_id": "t1", "call_key": "a", "total_cost": 0.1,
             "input_tokens": 100, "output_tokens": 10, "called_at": 100},
            {"trace_id": "t1", "call_key": "b", "total_cost": 0.2,
             "input_tokens": 200, "output_tokens": 20, "called_at": 200},
        ], [{"trace_id": "t1", "tool_name": "get_market_quote", "called_at": 150}])
        data = client.get("/api/local/metrics/attribution?window=1h").get_json()["data"]
        assert set(data) >= {"by_trace", "by_tool", "by_round", "resend_cost",
                             "total_cost", "unattributed_cost", "note"}
        attributed = sum(r["downstream_cost"] for r in data["by_tool"])
        assert attributed + data["unattributed_cost"] == pytest.approx(0.3)

    def test_invalid_window_returns_400(self, client):
        assert client.get("/api/local/metrics/attribution?window=2h").status_code == 400

    def test_storage_failure_returns_500(self, client, monkeypatch):
        from client.services import agent_call_storage

        def _boom(*_a, **_k):
            raise RuntimeError("db down")

        monkeypatch.setattr(agent_call_storage, "fetch_llm_calls", _boom)
        body = client.get("/api/local/metrics/attribution").get_json()
        assert body["code"] == 500


class TestAlertsEndpoint:
    """相对变化告警（spec 93 §7.4）"""

    def test_insufficient_data_on_empty(self, client):
        body = client.get("/api/local/metrics/alerts?window=24h").get_json()
        assert body["ok"] is True
        assert body["data"]["insufficient_data"] is True
        assert body["data"]["alerts"] == []

    def test_alerts_when_metrics_degrade(self, client, monkeypatch):
        from client.app import metrics_api

        def fake_stats(seconds, offset=0):
            if offset == 0:
                return {"conversations": 30, "tool_calls": 100, "tool_failures": 25,
                        "avg_llm_calls": 3.4, "cost_per_conversation": 0.1,
                        "usage_missing": 0}
            return {"conversations": 30, "tool_calls": 100, "tool_failures": 10,
                    "avg_llm_calls": 2.0, "cost_per_conversation": 0.05,
                    "usage_missing": 0}

        monkeypatch.setattr(metrics_api, "_alert_stats", fake_stats)
        data = client.get("/api/local/metrics/alerts?window=24h").get_json()["data"]
        metrics = {a["metric"] for a in data["alerts"]}
        assert data["insufficient_data"] is False
        assert metrics == {"tool_failure_rate", "avg_llm_calls", "cost_per_conversation"}

    def test_invalid_window_returns_400(self, client):
        assert client.get("/api/local/metrics/alerts?window=2h").status_code == 400

    def test_storage_failure_returns_500(self, client, monkeypatch):
        from client.app import metrics_api

        def _boom(*_a, **_k):
            raise RuntimeError("db down")

        monkeypatch.setattr(metrics_api, "_alert_stats", _boom)
        body = client.get("/api/local/metrics/alerts").get_json()
        assert body["code"] == 500
