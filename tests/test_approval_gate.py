"""审批门 TTL 与 eligible 预校验测试（spec 57）

覆盖：
- `new_gate`/`gate_status`/`remaining_seconds`/`expire_if_needed`/`mark` 状态机（含终态不可逆、幂等）
- TTL 环境变量覆盖与非法值回落
- `check_eligibility`：空持仓、已有挂起门、数据停滞（软）、全通过
- `pending_gate_exists`
- API 接线：`/pending` 报 expired、`/confirm` 过期门 409 且不写确认、`/flow/eligibility`、`/flow` 已有门 409
"""
from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from client.services import approval_gate as ag

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 23, 10, 0, 0)


# ── 状态机 ───────────────────────────────────────────


class TestGateState:
    def test_new_gate字段(self):
        g = ag.new_gate("e1", {"id": "i1"}, ttl=120, now=NOW)
        assert g["status"] == "pending" and g["ttl_seconds"] == 120
        assert g["gate_created_at"] == "2026-09-23 10:00:00"
        assert g["expires_at"] == "2026-09-23 10:02:00"
        assert g["interrupt"] == {"id": "i1"}

    def test_未过期为pending(self):
        g = ag.new_gate("e1", ttl=300, now=NOW)
        assert ag.gate_status(g, now=NOW + timedelta(seconds=299)) == "pending"

    def test_到点为expired(self):
        g = ag.new_gate("e1", ttl=300, now=NOW)
        assert ag.gate_status(g, now=NOW + timedelta(seconds=300)) == "expired"

    @pytest.mark.parametrize("terminal", ["confirmed", "cancelled"])
    def test_终态不可被过期覆盖(self, terminal):
        g = ag.new_gate("e1", ttl=0 or 300, now=NOW)
        g["status"] = terminal
        assert ag.gate_status(g, now=NOW + timedelta(days=1)) == terminal

    def test_remaining递减与归零(self):
        g = ag.new_gate("e1", ttl=300, now=NOW)
        assert ag.remaining_seconds(g, now=NOW) == 300
        assert ag.remaining_seconds(g, now=NOW + timedelta(seconds=100)) == 200
        assert ag.remaining_seconds(g, now=NOW + timedelta(seconds=301)) == 0

    def test_终态remaining为0(self):
        g = ag.new_gate("e1", ttl=300, now=NOW)
        g["status"] = "confirmed"
        assert ag.remaining_seconds(g, now=NOW) == 0

    def test_expire幂等(self):
        g = ag.new_gate("e1", ttl=60, now=NOW)
        assert ag.expire_if_needed(g, now=NOW + timedelta(seconds=61)) is True
        assert g["status"] == "expired" and g.get("expired_at")
        assert ag.expire_if_needed(g, now=NOW + timedelta(seconds=999)) is False

    def test_expire不动终态(self):
        g = ag.new_gate("e1", ttl=60, now=NOW)
        g["status"] = "cancelled"
        assert ag.expire_if_needed(g, now=NOW + timedelta(seconds=999)) is False
        assert g["status"] == "cancelled"

    def test_mark写入终态且不可逆(self):
        g = ag.new_gate("e1", now=NOW)
        assert ag.mark(g, "confirmed", now=NOW) is True
        assert g["status"] == "confirmed" and g.get("decided_at")
        assert ag.mark(g, "cancelled", now=NOW) is False      # 不可逆
        assert g["status"] == "confirmed"

    def test_mark非法状态抛错(self):
        with pytest.raises(ValueError):
            ag.mark(ag.new_gate("e1", now=NOW), "pending")

    def test_无expires_at视为pending(self):
        assert ag.gate_status({"status": "pending"}) == "pending"

    def test_环境变量覆盖TTL(self, monkeypatch):
        monkeypatch.setenv("QTRADER_APPROVAL_TTL", "42")
        assert ag.new_gate("e1", now=NOW)["ttl_seconds"] == 42

    @pytest.mark.parametrize("bad", ["abc", "0", "-5"])
    def test_非法TTL回落默认(self, monkeypatch, bad):
        monkeypatch.setenv("QTRADER_APPROVAL_TTL", bad)
        assert ag.new_gate("e1", now=NOW)["ttl_seconds"] == ag.DEFAULT_TTL_SECONDS

    def test_无环境变量用默认(self, monkeypatch):
        monkeypatch.delenv("QTRADER_APPROVAL_TTL", raising=False)
        assert ag.new_gate("e1", now=NOW)["ttl_seconds"] == ag.DEFAULT_TTL_SECONDS


# ── 预校验 ───────────────────────────────────────────


class TestEligibility:
    def test_全通过(self):
        r = ag.check_eligibility(positions_count=3, has_pending_gate=False, now=NOW)
        assert r["eligible"] is True and r["reasons"] == [] and r["warnings"] == []
        assert r["checked_at"] == "2026-09-23 10:00:00"

    def test_空持仓不通过(self):
        r = ag.check_eligibility(positions_count=0, now=NOW)
        assert r["eligible"] is False
        assert any("无持仓" in x for x in r["reasons"])

    def test_已有挂起门不通过(self):
        r = ag.check_eligibility(positions_count=2, has_pending_gate=True, now=NOW)
        assert r["eligible"] is False
        assert any("确认门" in x for x in r["reasons"])

    def test_数据停滞是软条件(self):
        r = ag.check_eligibility(positions_count=2, data_stale=["news", "macro"], now=NOW)
        assert r["eligible"] is True                 # 不阻断
        assert any("news" in x for x in r["warnings"])

    def test_追加warnings合并(self):
        r = ag.check_eligibility(positions_count=1, warnings=["自定提示", ""], now=NOW)
        assert r["warnings"] == ["自定提示"]

    def test_多项不通过时reasons齐全(self):
        r = ag.check_eligibility(positions_count=0, has_pending_gate=True, now=NOW)
        assert len(r["reasons"]) == 2

    def test_pending_gate_exists(self):
        live = ag.new_gate("e1", {"id": "i1"}, ttl=300, now=NOW)
        old = ag.new_gate("e2", {"id": "i2"}, ttl=10, now=NOW)
        entries = {"e1": live, "e2": old}
        assert ag.pending_gate_exists(entries, now=NOW) == "e1"
        # e1 也过期后就没有未过期门了
        assert ag.pending_gate_exists(entries, now=NOW + timedelta(hours=1)) is None

    def test_无interrupt的门不算挂起(self):
        e = ag.new_gate("e1", None, now=NOW)
        assert ag.pending_gate_exists({"e1": e}, now=NOW) is None


BASE = "/api/agent/trade-plan"


@pytest.fixture
def approvals(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, str, str]]:
    """使用 Flask 真路由、TriggerFlow 和隔离 MySQL，仅在采集边界注入固定输入。"""
    from flask import Flask

    from client.app import plan_flow_api as api
    from client.services import plan_approval as approval, trade_plan as tp
    from db_config import DB_CONFIG

    assert DB_CONFIG["database"] == "QTrader_test"
    ddl = (Path(__file__).resolve().parents[1] / "Mysql" / "QTrader.sql").read_text(encoding="utf-8")
    conn = tp.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS trade_plan (" +
                        ddl.split("CREATE TABLE IF NOT EXISTS trade_plan (", 1)[1].split(";", 1)[0])
    finally:
        conn.close()
    monkeypatch.setattr(tp, "plan_expiry", lambda _: datetime(2027, 1, 1, 15))
    code, session = "T" + uuid4().hex[:19], uuid4().hex
    monkeypatch.setattr(api, "collect_preview_data", lambda _, **_kwargs: {
        "code": code, "positions": [{"stock_code": code, "volume": 100}],
        "preview": {"action": "hold", "confidence": 72, "reason": "原预览", "plan": {}},
        "snapshot": {"plan_evidence": {"kline_date": "2026-11-12"}},
        "trace_id": "a" * 32, "plan_date": "2026-11-13", "price_tick": "0.01",
    })
    from types import SimpleNamespace
    monkeypatch.setattr(approval.DataSourceManager, "get_active", lambda _: SimpleNamespace(
        get_positions=lambda: [{"stock_code": code, "volume": 100}],
    ))
    monkeypatch.setattr(approval, "record_plan_approval", lambda *args, **kwargs: None)
    approval.ensure_approval_schema()
    tp.ensure_plan_schema()
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(api.plan_flow_bp)
    try:
        yield app, session, code
    finally:
        tp.execute_query("DELETE FROM trade_plan_approval WHERE session_id=%s", (session,))
        tp.execute_query("DELETE FROM trade_plan WHERE stock_code=%s", (code,))
        tp.execute_query("DELETE FROM trade_plan_version WHERE stock_code=%s", (code,))
        tp.execute_query("DELETE FROM agent_trace_run WHERE session_id IN (%s,%s)", (session, session + "-other"))


def _prepare(session: str, code: str) -> tuple[dict[str, Any], dict[str, str]]:
    """生成确认卡与唯一允许的确认凭据。"""
    from client.app.plan_flow_api import prepare_plan_confirmation

    card = prepare_plan_confirmation(code, session)
    return card, {key: card[key] for key in ("session_id", "execution_id", "interrupt_id")}


@pytest.mark.integration
class TestDurableApproval:
    def test_preview_delivery_and_confirmation_reference_the_committed_source(
        self, approvals: tuple[Any, str, str],
    ) -> None:
        """回读实际预览、校验后修改、原审批来源和幂等确认回执。"""
        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage, trade_plan as tp

        app, session, code = approvals
        client = app.test_client()
        response = client.post(f"{BASE}/flow", json={"session_id": session, "stock_code": code}, buffered=True)
        assert response.status_code == 200
        preview_trace = response.headers["X-QTrader-Trace-Id"]
        frames = response.get_data()
        confirmation = next(frame for frame in frames.split(b"\n\n") if frame.startswith(b"event: confirm\n"))
        card = json.loads(confirmation.split(b"\ndata: ", 1)[1])
        credentials = {key: card[key] for key in ("session_id", "execution_id", "interrupt_id")}
        principal = evidence.default_principal()
        preview = storage.read_trace(principal, preview_trace)
        assert (preview["outcome"], preview["plan_execution_id"]) == ("needs_confirmation", card["execution_id"])
        sent = storage.event_page(principal, preview_trace, limit=100, after_seq=0)
        assert [row["data"]["event_type"] for row in sent if row["event_type"] == "sse.delivery.intent"] == [
            "meta", "stage", "confirm", "done",
        ]
        assert [row["data"]["to"] for row in sent if row["event_type"] == "sse.delivery.handed_off"][-1] == len(frames)

        edited = {"action": card["preview"]["action"], "confidence": card["preview"]["confidence"],
                  "reason": "人工修改理由", "plan": {}}
        payload = {**credentials, "status": "confirmed", "preview_edited": edited}
        denied = client.post(f"{BASE}/confirm", json={**payload, "session_id": session + "-other"})
        assert denied.status_code == 404
        denied_trace = storage.read_trace(principal, denied.headers["X-QTrader-Trace-Id"])
        assert denied_trace["origin_trace_id"] is None and denied_trace["plan_execution_id"] is None
        first = client.post(f"{BASE}/confirm", json=payload)
        reused = client.post(f"{BASE}/confirm", json=payload)
        for result, effect in ((first, "committed"), (reused, "reused")):
            assert result.status_code == 200
            trace_id = result.headers["X-QTrader-Trace-Id"]
            trace = storage.read_trace(principal, trace_id)
            assert trace["origin_trace_id"] == preview_trace and trace["plan_execution_id"] == card["execution_id"]
            events = storage.event_page(principal, trace_id, limit=100, after_seq=0)
            ref = next(row for row in events if row["event_type"] == "payload.referenced")
            source = storage.read_chunk(principal, trace_id, ref["payload_id"], 0)
            assert source["source_trace_id"] == preview_trace
            assert json.loads(source["text"])["preview"]["reason"] == "原预览"
            normalized = next(row for row in events if row["event_type"] == "plan.confirm.normalized")
            assert json.loads(storage.read_chunk(principal, trace_id, normalized["payload_id"], 0)["text"])["reason"] == (
                "人工修改理由"
            )
            receipt = next(row["data"] for row in events if row["event_type"] == "span.finished"
                           and (row["data"] or {}).get("effect_status") == effect)
            assert receipt["plan_version_id"] == result.get_json()["data"]["plan_version_id"]
        [version] = tp.execute_query("SELECT id,body FROM trade_plan_version WHERE stock_code=%s", (code,))
        assert version["id"] == first.get_json()["data"]["plan_version_id"]
        body = json.loads(version["body"])
        assert body["reason"] == "人工修改理由" and "evidence_payload_id" not in body

    def test_stream_disconnect_preserves_pending_approval(self, approvals: tuple[Any, str, str]) -> None:
        """客户端读取首帧即关闭时，已提交预览可恢复，交付范围标未知。"""
        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage

        app, session, code = approvals
        client = app.test_client()
        response = client.post(f"{BASE}/flow", json={"session_id": session, "stock_code": code}, buffered=False)
        trace_id = response.headers["X-QTrader-Trace-Id"]
        response.close()

        principal = evidence.default_principal()
        trace = storage.read_trace(principal, trace_id)
        assert (trace["status"], trace["outcome"]) == ("cancelled", "needs_confirmation")
        events = storage.event_page(principal, trace_id, limit=100, after_seq=0)
        closed = next(row["data"] for row in events if row["event_type"] == "sse.delivery.closed")
        assert 0 == closed["last_confirmed_handoff_to"] < closed["offered_to"]
        assert closed["delivery_state"] == "unknown"
        pending = client.get(f"{BASE}/pending", query_string={"session_id": session}).get_json()["data"]
        assert pending["pending"] and pending["execution_id"] == trace["plan_execution_id"]

    def test_evidence_fault_after_commit_preserves_version_and_readback(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """确认已提交后丢失证据回执，原查询接口仍返回唯一版本。"""
        from client.infra import execution_evidence as evidence
        from client.services import execution_evidence_storage as storage, trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        write = storage.write_event
        client = app.test_client()

        def fail_receipt(*args: Any, **kwargs: Any) -> storage.Receipt:
            if getattr(kwargs.get("payload"), "label", None) == "plan_confirmation_receipt":
                raise OSError("归档写入中断")
            return write(*args, **kwargs)

        monkeypatch.setattr(storage, "write_event", fail_receipt)
        response = client.post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"})

        assert response.status_code == 503
        data = response.get_json()["data"]
        assert data["error_kind"] == evidence.PERSIST_FAILURE
        [receipt] = data["business_effects"]
        assert receipt["effect_status"] == "committed" and receipt["execution_id"] == credentials["execution_id"]
        pending = client.get(f"{BASE}/pending", query_string=credentials).get_json()["data"]
        assert pending["save_status"] == "saved" and pending["plan_version_id"] == receipt["plan_version_id"]
        assert tp.execute_query("SELECT id FROM trade_plan_version WHERE stock_code=%s", (code,)) == [
            {"id": receipt["plan_version_id"]},
        ]
        trace = storage.read_trace(evidence.default_principal(), response.headers["X-QTrader-Trace-Id"])
        assert (trace["outcome"], trace["evidence_state"]) == ("partial", "failed")

    def test_确认版本贯通提醒与复盘且重启去重(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """使用真实 MySQL 与审批路由；固定行情、时钟，拦截外部推送。"""
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest.mock import Mock

        from client.services import plan_monitor as monitor, plan_review as review, trade_plan as tp

        app, session, code = approvals
        now = datetime(2026, 11, 13, 10)
        clock = {"now": now}
        for module in (tp, monitor):
            monkeypatch.setattr(module, "plan_now", lambda: clock["now"])
        monkeypatch.setattr(monitor, "_calendar_status", lambda _: "trading")
        monkeypatch.setattr(monitor, "reconcile_plan_status", Mock())
        # 保留实际订阅 SQL 和锁，隔离本例以外的测试库计划。
        read = monitor.execute_query
        monkeypatch.setattr(monitor, "execute_query", lambda sql, params: [
            row for row in read(sql, params) if row["stock_code"] == code
        ])
        def quotes(codes: list[str]) -> dict:
            stamp = clock["now"].isoformat() + "+08:00"
            return {c: {"as_of": stamp, "source": "qmt_shared", "code": c, "last_price": "20.01"} for c in codes}

        monkeypatch.setattr(monitor.DataSourceManager, "get_active", lambda _: SimpleNamespace(
            get_positions=lambda: [{"stock_code": code, "volume": 100}],
            get_position_volumes=lambda: {code: 100}, get_realtime_quotes=quotes,
        ))
        _, credentials = _prepare(session, code)
        client = app.test_client()
        edited = {"action": "hold", "confidence": 72, "reason": "核对两类条件",
                  "plan": {"take_profit": [{"kind": "price_threshold", "action": "复核",
                                            "direction": "at_or_above", "price": "20.001"}],
                           "stop_loss": [{"kind": "manual_check", "condition": "收盘跌破 19 且放量",
                                          "action": "人工复核"}]}}
        payload = {**credentials, "status": "confirmed", "preview_edited": edited}
        assert client.post(f"{BASE}/confirm", json=payload).status_code == 400
        assert client.get(f"{BASE}/pending", query_string=credentials).get_json()["data"]["pending"]
        edited["plan"]["take_profit"][0]["price"] = "20.00"
        response = client.post(f"{BASE}/confirm", json=payload)
        assert response.status_code == 200
        version_id = response.get_json()["data"]["plan_version_id"]
        assert version_id
        broadcast = Mock()
        monkeypatch.setattr(monitor.PlanTriggerMonitor, "_broadcast", broadcast)
        try:
            first = monitor.PlanTriggerMonitor()
            assert first.check() == []
            clock["now"] += timedelta(seconds=5)
            alerts = first.check()
            assert len(alerts) == 1 and alerts[0]["plan_version_id"] == version_id
            restarted = monitor.PlanTriggerMonitor()
            clock["now"] += timedelta(seconds=5)
            assert restarted.check() == []
            clock["now"] += timedelta(seconds=5)
            assert restarted.check() == []
            broadcast.assert_called_once()

            # 查询真实提醒和版本表，复盘保留同日旧规则记录。
            review._ensure_review_schema()
            tp.execute_query("INSERT INTO plan_reviews (review_date, stock_code, summary) VALUES (%s,%s,%s)",
                             (now.date(), code, "旧记录"))
            def query(sql: str, params: tuple[Any, ...]) -> list[dict]:
                return [row for row in tp.execute_query(sql, params)
                        if row.get("stock_code") == code or row.get("plan_version_id") == version_id]

            result = review.review_day(now.date().isoformat(), query_fn=query, save=False)
            item = result["items"][0]
            version = item["versions"][0]
            assert version["plan_version_id"] == version_id and version["origin_trace_id"] == "a" * 32
            assert [entry["result"] for entry in version["conditions"]] == ["touched", "manual_check"]
            assert len(version["recorded_alerts"][0]["quotes"]) == 2
            assert review.save_reviews([item]) == review.save_reviews([item]) == 1
            rows = tp.execute_query("SELECT summary, versioned_key FROM plan_reviews WHERE stock_code=%s", (code,))
            assert len(rows) == 2 and any(r["summary"] == "旧记录" and r["versioned_key"] is None for r in rows)
        finally:
            tp.execute_query("DELETE FROM plan_alert_log WHERE stock_code=%s", (code,))
            tp.execute_query("DELETE FROM plan_reviews WHERE stock_code=%s", (code,))

    def test_restart_and_replay_keep_same_preview_and_one_version(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """另一个进程读原卡；首个提交响应丢失后回查与并发重试只看到同一版本。"""
        from client.services import plan_approval, trade_plan as tp

        app, session, code = approvals
        events: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(plan_approval, "record_plan_approval", lambda e, **kw: events.append((e, kw)))
        card, credentials = _prepare(session, code)
        program = """
import json, sys
from flask import Flask
from client.app.plan_flow_api import plan_flow_bp
from db_config import DB_CONFIG
assert DB_CONFIG["database"] == "QTrader_test"
app = Flask(__name__)
app.register_blueprint(plan_flow_bp)
r = app.test_client().get("/api/agent/trade-plan/pending", query_string={"session_id":sys.argv[1]})
assert r.status_code == 200
print(json.dumps(r.get_json()["data"]))
"""
        other = subprocess.run([sys.executable, "-X", "utf8", "-c", program, session],
                               capture_output=True, encoding="utf-8", timeout=15, check=True)
        restored = json.loads(other.stdout.splitlines()[-1])
        for key in ("preview", "evidence", "execution_id", "interrupt_id", "expires_at"):
            assert restored[key] == card[key]

        def confirm_once() -> Any:
            return app.test_client().post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"})

        assert confirm_once().status_code == 200  # 模拟客户端丢弃第一次响应
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: confirm_once(), range(2)))
        status = app.test_client().get(f"{BASE}/pending", query_string=credentials).get_json()["data"]
        version_id = status["plan_version_id"]
        assert status["save_status"] == "saved" and version_id
        assert [(r.status_code, r.get_json()["data"]["plan_version_id"]) for r in results] == [(200, version_id)] * 2
        assert tp.query_plans(stock_code=code)[0]["plan_version_id"] == version_id
        assert tp.execute_query("SELECT id FROM trade_plan_version WHERE stock_code=%s", (code,)) == [{"id": version_id}]
        assert {"ready", "requested", "saved", "replayed", "checked"} <= {name for name, _ in events}
        assert all(event["origin_trace_id"] == "a" * 32 for _, event in events)
        assert all(event["execution_id"] == credentials["execution_id"] for _, event in events)

    def test_wrong_credentials_and_payload_do_not_consume(
        self, approvals: tuple[Any, str, str],
    ) -> None:
        """只信任原会话和预览版本，禁止修改预览外字段。"""
        app, session, code = approvals
        _, credentials = _prepare(session, code)
        client = app.test_client()
        payload = {**credentials, "status": "confirmed"}
        for invalid in ({"session_id": "other"}, {"interrupt_id": "other"}):
            assert client.post(f"{BASE}/confirm", json={**payload, **invalid}).status_code == 404
        edited = {"action": "hold", "confidence": 72, "reason": "编辑", "plan": {}, "stock_code": "000001.SZ"}
        assert client.post(f"{BASE}/confirm", json={**payload, "preview_edited": edited}).status_code == 400
        assert client.get(f"{BASE}/pending", query_string=credentials).get_json()["data"]["pending"]
        edited.pop("stock_code")
        confirmed = client.post(f"{BASE}/confirm", json={**payload, "preview_edited": edited})
        assert confirmed.get_json()["data"]["save_status"] == "saved"
        assert client.post(f"{BASE}/confirm", json=payload).status_code == 409
        assert client.post(f"{BASE}/confirm", json={**payload, "status": "cancelled"}).status_code == 409

    def test_trace_archive_connects_preview_commit_and_readback(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        """使用实际 JSONL 采集与回放，验证事件有关联且没有预览正文。"""
        from client.infra import agent_observability as obs
        from client.services import plan_approval

        monkeypatch.setattr(obs, "_config", {**obs._load_config(), "enabled": True, "jsonl": True, "dir": str(tmp_path)})
        monkeypatch.setattr(plan_approval, "record_plan_approval", obs.record_plan_approval)
        app, session, code = approvals
        _, credentials = _prepare(session, code)
        c = app.test_client()
        result = c.post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"}).get_json()["data"]
        c.get(f"{BASE}/pending", query_string=credentials)
        events = obs.load_trace("a" * 32)["events"]
        assert [row["event_type"] for row in events] == [f"plan_approval.{e}" for e in ("ready", "requested", "saved", "checked")]
        assert all(row["execution_id"] == credentials["execution_id"] for row in events)
        assert events[-1]["plan_version_id"] == result["plan_version_id"]
        assert "原预览" not in json.dumps(events, ensure_ascii=False)

    @pytest.mark.parametrize("volumes, expected", [(None, "holding_unavailable"), ([], "holding_changed"),
                                                   ([50], "holding_changed")])
    def test_holding_failure_does_not_write(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
        volumes: list[int] | None, expected: str,
    ) -> None:
        """数据源不可用与真实持仓变化分别呈现，均不新增计划。"""
        from types import SimpleNamespace
        from client.services import plan_approval, trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        monkeypatch.setattr(plan_approval.DataSourceManager, "get_active", lambda _: SimpleNamespace(
            get_positions=lambda: None if volumes is None else [{"stock_code": code, "volume": v} for v in volumes],
        ))
        data = app.test_client().post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"}).get_json()["data"]
        assert (data["save_status"], data["error_kind"]) == ("failed", expected)
        assert tp.query_plans(status="all", stock_code=code) == []

    def test_transaction_error_stays_pending_without_half_write(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """版本已写但审批未提交时发生异常，回查仍待确认且库里无半成品。"""
        from client.services import plan_approval, trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        write = plan_approval.write_plan_version

        def write_then_fail(*args: Any, **kwargs: Any) -> int:
            write(*args, **kwargs)
            raise RuntimeError("模拟事务中断")

        monkeypatch.setattr(plan_approval, "write_plan_version", write_then_fail)
        c = app.test_client()
        r = c.post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"})
        assert r.status_code == 503
        assert c.get(f"{BASE}/pending", query_string=credentials).get_json()["data"]["pending"]
        assert tp.query_plans(status="all", stock_code=code) == []
        assert tp.execute_query("SELECT id FROM trade_plan_version WHERE stock_code=%s", (code,)) == []

    def test_killed_confirmation_process_leaves_no_version(
        self, approvals: tuple[Any, str, str],
    ) -> None:
        """实际退出确认子进程，确认审批、版本和指针都没有半提交。"""
        from client.services import trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        program = """
import json, os, sys
from datetime import datetime
from client.services import plan_approval as a, trade_plan as tp
from db_config import DB_CONFIG
assert DB_CONFIG['database'] == 'QTrader_test'
tp.plan_expiry = lambda _: datetime(2027, 1, 1, 15)
a._holding_error = lambda _: None
a.record_plan_approval = lambda *args, **kwargs: None
original = a.write_plan_version
def interrupted(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(42)
a.write_plan_version = interrupted
a.decide_approval(**json.loads(sys.argv[1]), status='confirmed', edited=None)
"""
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", program, json.dumps(credentials)],
                                capture_output=True, encoding="utf-8", timeout=15, check=False)
        assert result.returncode == 42, result.stderr
        c = app.test_client()
        assert c.get(f"{BASE}/pending", query_string=credentials).get_json()["data"]["pending"]
        assert tp.query_plans(status="all", stock_code=code) == []
        assert tp.execute_query("SELECT id FROM trade_plan_version WHERE stock_code=%s", (code,)) == []
        assert c.post(f"{BASE}/confirm", json={**credentials, "status": "confirmed"}).get_json()["data"]["save_status"] == "saved"

    def test_pending_lock_timeout_returns_unknown(
        self, approvals: tuple[Any, str, str],
    ) -> None:
        """回查不能把锁住的确认错误展示成待确认或失败。"""
        from client.services import trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        conn = tp.get_connection()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT execution_id FROM trade_plan_approval WHERE execution_id=%s FOR UPDATE",
                            (credentials["execution_id"],))
            result = app.test_client().get(f"{BASE}/pending", query_string=credentials)
            assert result.status_code == 503
            assert result.get_json()["data"]["status"] == "unknown"
        finally:
            conn.rollback()
            conn.close()
        assert app.test_client().get(f"{BASE}/pending", query_string=credentials).get_json()["data"]["pending"]

    def test_confirm_and_cancel_race_has_one_terminal_outcome(
        self, approvals: tuple[Any, str, str],
    ) -> None:
        """确认与取消竞态由同一审批锁裁决，查询结果和版本数一致。"""
        from threading import Barrier
        from client.services import trade_plan as tp

        app, session, code = approvals
        _, credentials = _prepare(session, code)
        barrier = Barrier(2)

        def decide(status: str) -> int:
            barrier.wait(timeout=5)
            return app.test_client().post(f"{BASE}/confirm", json={**credentials, "status": status}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(decide, ["confirmed", "cancelled"])) == [200, 409]
        status = app.test_client().get(f"{BASE}/pending", query_string=credentials).get_json()["data"]
        versions = tp.execute_query("SELECT id FROM trade_plan_version WHERE stock_code=%s", (code,))
        assert versions == ([{"id": status["plan_version_id"]}] if status["save_status"] == "saved" else [])
        assert status["status"] in ("confirmed", "cancelled")

    def test_same_session_only_one_concurrent_publication_and_expiry(
        self, approvals: tuple[Any, str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """并发发卡受 MySQL 唯一索引约束；旧卡到期后可发布新卡。"""
        from threading import Barrier
        from client.services import plan_approval as approval

        app, session, code = approvals
        clock = approval.plan_now()
        monkeypatch.setattr(approval, "plan_now", lambda: clock)
        barrier = Barrier(2)

        def publish(_: int) -> str:
            barrier.wait(timeout=5)
            try:
                result = approval.publish_approval(session, uuid4().hex, uuid4().hex,
                    {"action": "hold"}, {"stock_code": code, "volume": 100, "snapshot_json": "{}"}, clock)
            except approval.PlanConfirmationPending:
                return "busy"
            return result["execution_id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(publish, range(2)))
        assert results.count("busy") == 1
        old = app.test_client().get(f"{BASE}/pending", query_string={"session_id": session}).get_json()["data"]
        clock += timedelta(hours=1)
        _, new = _prepare(session, code)
        assert new["execution_id"] != old["execution_id"]
        old_keys = {k: old[k] for k in ("session_id", "execution_id", "interrupt_id")}
        response = app.test_client().post(f"{BASE}/confirm", json={**old_keys, "status": "confirmed"})
        assert response.status_code == 409 and response.get_json()["data"]["status"] == "expired"


def test_approval_routes_registered() -> None:
    """主应用注册确认与回查入口。"""
    from client.app.server import create_app

    routes = {str(rule) for rule in create_app().url_map.iter_rules()}
    assert {f"{BASE}/flow/eligibility", f"{BASE}/pending", f"{BASE}/confirm"} <= routes
