"""交易计划独立回归：真实 MySQL 查询、已注册工具、对话结果和 Trace。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import pytest

from client.infra import agent_observability as obs
from client.services import chat_subtasks, trade_plan
from client.services.agent_call_storage import fetch_tool_calls_by_trace
from client.services.db_pool import get_connection, rows_as_dicts
from client.services.market_quote_time import BEIJING

pytestmark = pytest.mark.integration


@pytest.fixture
def isolated_plans(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    """同一 MySQL 连接内建立临时表，连接归还前显式删除，不碰持久计划表。"""
    conn = get_connection()
    now = datetime(2026, 11, 13, 15)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE()")
            assert cur.fetchone()[0].lower().endswith("_test")
            sql = Path("Mysql/QTrader.sql").read_text(encoding="utf-8")
            schema = sql.split("CREATE TABLE IF NOT EXISTS trade_plan (", 1)[1].split(";", 1)[0]
            cur.execute("CREATE TEMPORARY TABLE trade_plan (" + schema)
            cur.executemany(
                "INSERT INTO trade_plan (stock_code, action, confidence, plan_date, confirmed_at,"
                " expires_at, status, plan_json, plan_version_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    ("603178.SH", "reduce", 80, now.date(), now, datetime(2026, 11, 20, 15),
                     "active", '{"stop_loss":[{"condition":"跌破 15 元","action":"减仓"}]}', 17),
                    ("002409.SZ", "hold", 70, datetime(2026, 11, 6).date(), datetime(2026, 11, 6, 14),
                     now, "active", '{"target_weight":"10%"}', None),
                ],
            )
        conn.commit()

        def query(sql: str, params: list[Any]) -> list[dict[str, Any]]:
            """使用临时表所在连接执行实际查询。"""
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return rows_as_dicts(cur)

        monkeypatch.setattr(trade_plan, "execute_query", query)
        monkeypatch.setattr(trade_plan, "plan_now", lambda: now)
        monkeypatch.setattr("client.tools.query_freshness.now_beijing", lambda: now.replace(tzinfo=BEIJING))
        monkeypatch.setattr(obs, "_config", {"enabled": True, "jsonl": True, "dir": str(tmp_path)})
        yield conn
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("DROP TEMPORARY TABLE IF EXISTS trade_plan")
        finally:
            conn.close()


@pytest.mark.parametrize(
    "code,case,status,expected,marker",
    [
        ("603178.SH", "active", "completed", True, "跌破 15 元"),
        ("002384.SZ", "not_found", "no_data", True, "未找到已保存"),
        ("002409.SZ", "expired", "no_data", True, "2026-11-13 15:00:00"),
        ("603178.SH", "db_error", "failed", False, "读取交易计划失败"),
    ],
    ids=["active", "never-created", "expired", "database-read-failed"],
)
def test_trade_plan_chat_regression(
    monkeypatch: pytest.MonkeyPatch, isolated_plans: Any, code: str, case: str,
    status: str, expected: bool, marker: str,
) -> None:
    """只固定路由输出，执行真实工具和 Trace；错误来自实际 MySQL 查询。"""
    question = f"查询 {code} 当前有没有生效中的交易计划"

    async def route(*args: Any, session_id: str, **_kwargs: Any) -> chat_subtasks.TurnPlan:
        return chat_subtasks.TurnPlan(tasks=[chat_subtasks.Task(kind="plan_read", question=question, stock=code)])

    monkeypatch.setattr(chat_subtasks, "plan_turn", route)
    if case == "db_error":
        with isolated_plans.cursor() as cur:
            cur.execute("ALTER TABLE trade_plan RENAME COLUMN stock_code TO unavailable_stock_code")

    events: list[dict[str, Any]] = []
    trace_id = obs.begin_trace(session_id=uuid4().hex, is_new=True)
    try:
        result = asyncio.run(chat_subtasks.run_chat_tasks(
            question, session_id="trade-plan-regression", history=[], pending=[], on_event=events.append,
        ))
    finally:
        obs.finish_trace()

    assert [event["data"]["tool"] for event in events if event["type"] == "tool_start"] == ["get_trade_plan"]
    [tool_event] = [event["data"] for event in events if event["type"] == "tool_result"]
    assert tool_event["ok"] is expected
    if case != "active":
        assert marker in tool_event["summary"]
    assert not any(event["type"] == "plan_preview" for event in events)
    assert [item["status"] for item in result["outcomes"]] == [status]
    assert marker in result["final_text"]

    [record] = fetch_tool_calls_by_trace(trace_id)
    assert record["tool_name"] == "get_trade_plan" and bool(record["success"]) is expected
    payload = json.loads(record["result_text"])
    assert "跌破 15 元" not in record["result_text"] and "stop_loss" not in record["result_text"]
    assert code not in result["routing_text"] and "跌破 15 元" not in result["routing_text"]
    [event] = [row for row in obs.load_trace(trace_id)["events"]
               if row.get("event_type") in {"action.completed", "action.failed"}]
    assert event["success"] is expected and event["action_name"] == "get_trade_plan"
    if case == "db_error":
        assert payload["error_code"] == "plan_db_read_failed"
        assert tool_event["reason_code"] == event["error_kind"] == "plan_db_read_failed"
        assert event["event_type"] == "action.failed" and "数据库" in event["failure_reason"]
        assert "Unknown column" not in result["final_text"]
    else:
        assert payload["plan_status"] == case
        assert event["tool_output"]["plan_status"] == case
        if case == "active":
            assert payload["data"]["stock_code"] == code and "2026-11-20 15:00:00" in result["final_text"]
            assert payload["data"]["plan_version_id"] == event["tool_output"]["plan_version_id"] == 17
            assert set(payload["data"]) == {"stock_code", "plan_version_id"}
            assert "计划版本 17" in result["final_text"]
        else:
            assert payload["data"] is None and "目标仓位" not in result["final_text"]
            assert "plan_version_id" not in event["tool_output"]
