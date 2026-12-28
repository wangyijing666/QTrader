"""归档判官真实路径测试 — spec 43 §2.2 / §4.2

与 `test_agent_memory.py` 的分工：那边用 monkeypatch 绕过 `_recent_sessions`、
注入 `extractor`，只验证落库逻辑；本文件**不绕过任何一处**，直接验证
「读真实 JSONL 会话 → 调 LLM 提取 → 幂等落库」的完整链路。
"""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from client.services.local_db import get_db
from client.services import agent_memory as M


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    get_db("live").execute_update("DELETE FROM agent_memory_archive_log")
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    get_db("live").execute_update("DELETE FROM agent_memory_archive_log")


@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    """把会话目录指向 tmp_path，避免读写真实用户目录"""
    from client.app import chat_api

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    return tmp_path


def _write_session(dir_path, sid: str, messages: list[dict]) -> None:
    meta = {"key": sid, "title": "测试会话",
            "created_at": "2026-10-19T10:00:00", "updated_at": "2026-10-19T10:00:00"}
    lines = [json.dumps(meta, ensure_ascii=False)]
    lines += [json.dumps(m, ensure_ascii=False) for m in messages]
    (dir_path / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fake_llm(payload: str):
    """替身 call_llm：记录调用次数，返回固定 JSON 数组"""
    calls: list[tuple] = []

    def _call(*args, **kwargs):
        calls.append((args, kwargs))
        return payload

    return _call, calls


def test_private_plan_history_never_reaches_memory_extractor(
    session_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排除的资料不进入归档来源或工具关联，同时保留原始消息位置和本机原文。"""
    marker = "archive-private-plan"
    _write_session(session_dir, "private", [
        {"role": "user", "content": marker},
        {"role": "assistant", "content": marker, "trace_id": "1" * 32,
         "completion": {"outcomes": [{"kind": "plan_read"}]}},
        {"role": "user", "content": "公开的名词解释"},
        {"role": "assistant", "content": "公开答复", "trace_id": "2" * 32},
    ])
    original = (session_dir / "private.jsonl").read_bytes()
    captured: list[str] = []
    linked: list[dict] = []
    monkeypatch.setattr("client.app.chat_evidence.link_session_replies", lambda _sid, rows: linked.extend(rows))

    with patch.object(M.observe, "span", wraps=M.observe.span) as spans:
        written = M.archive_sessions(limit=1, extractor=lambda text: captured.append(text) or [])

    assert not written and len(captured) == 1
    assert marker not in captured[0] and "公开答复" in captured[0]
    snapshot, = [item.kwargs["inputs"] for item in spans.call_args_list if item.kwargs.get("label") == "source_session_snapshot"]
    assert marker not in str(snapshot) and marker not in str(linked)
    assert snapshot["messages"][1]["trace_id"] == "1" * 32 and snapshot["messages"][3]["content"] == "公开答复"
    assert [entry["trace_id"] for entry in linked if entry.get("trace_id")] == ["2" * 32]
    assert (session_dir / "private.jsonl").read_bytes() == original


def test_no_archive_charge_when_private_turns_leave_nothing_to_extract(
    session_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无可发送文本不占用模型调用预算，真正启动过的抽取计数一次。"""
    calls: list[str] = []
    extracted: list[str] = []
    monkeypatch.setattr(M, "record_archive_call", calls.append)
    _write_session(session_dir, "private", [
        {"role": "user", "content": "查看账户"},
        {"role": "assistant", "content": "account-marker", "tool_calls": [{"function": {"name": "get_portfolio"}}]},
    ])
    _write_session(session_dir, "public", [{"role": "user", "content": "公开问题"}])

    written = M.archive_sessions(limit=2, extractor=lambda text: extracted.append(text) or [])

    assert not written and calls == ["public"]
    assert len(extracted) == 1 and "公开问题" in extracted[0]


def test_archive_reads_real_jsonl_without_patching(session_dir, monkeypatch):
    """默认路径：真实 JSONL + 真实 _recent_sessions，只有 LLM 是替身"""
    _write_session(session_dir, "sess1", [
        {"role": "user", "content": "茅台现在能买吗"},
        {"role": "assistant", "content": "估值偏高，建议等回调"},
    ])
    fake, calls = _fake_llm(
        '[{"kind":"insight","content":"茅台估值偏高，等回调",'
        '"stock_code":"600519.SH","tags":"白酒"}]')
    monkeypatch.setattr("client.services.llm_client.call_llm", fake)

    assert M.archive_sessions(limit=1) == 1
    assert len(calls) == 1

    item = M.list_knowledge()["items"][0]
    assert item["source"] == "archivist"
    assert item["source_session"] == "sess1"
    assert item["content"] == "茅台估值偏高，等回调"
    assert item["kind"] == "insight"


def test_archive_is_idempotent_per_session(session_dir, monkeypatch):
    """同一会话重复归档不重复入库，也不重复调 LLM"""
    _write_session(session_dir, "sess1", [{"role": "user", "content": "x"}])
    fake, calls = _fake_llm('[{"kind":"rule","content":"不追高"}]')
    monkeypatch.setattr("client.services.llm_client.call_llm", fake)

    assert M.archive_sessions(limit=1) == 1
    assert M.archive_sessions(limit=1) == 0
    assert len(calls) == 1
    assert M.list_knowledge()["total"] == 1


def test_archive_skips_broken_jsonl(session_dir, monkeypatch):
    """坏文件跳过，不影响其余会话"""
    _write_session(session_dir, "good", [{"role": "user", "content": "ok"}])
    (session_dir / "bad.jsonl").write_text("not json\n", encoding="utf-8")
    fake, _ = _fake_llm('[{"kind":"summary","content":"结论"}]')
    monkeypatch.setattr("client.services.llm_client.call_llm", fake)

    assert M.archive_sessions(limit=5) == 1


def test_archive_returns_zero_when_no_sessions(session_dir):
    assert M.archive_sessions(limit=1) == 0


def test_archive_tolerates_llm_failure(session_dir, monkeypatch):
    """LLM 失败只跳过该会话，不抛出"""
    _write_session(session_dir, "sess1", [{"role": "user", "content": "x"}])

    def _boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr("client.services.llm_client.call_llm", _boom)
    assert M.archive_sessions(limit=1) == 0


def test_llm_extract_calls_call_llm(monkeypatch):
    """默认提取器必须走 llm_client.call_llm（不是不存在的 chat_completion）"""
    fake, calls = _fake_llm('[{"kind":"lesson","content":"追高吃亏"}]')
    monkeypatch.setattr("client.services.llm_client.call_llm", fake)

    items = M._llm_extract("用户: 追高吃亏了")
    assert items == [{"kind": "lesson", "content": "追高吃亏"}]
    assert len(calls) == 1
    args, kwargs = calls[0]
    # 第一个位置参数是 system 提示，第二个是用户内容
    assert "知识" in str(args[0])
    assert "追高吃亏" in str(args[1])


def test_empty_extraction_does_not_block_older_session(session_dir, monkeypatch):
    """最新会话抽不出知识也要记为已处理，下一次应轮到更早的未归档会话。

    修复前 `_already_archived` 只在有产出时命中，导致按钮永远重复分析最新一条、
    永远返回 0，更早的会话永远不会被处理。
    """
    import os

    _write_session(session_dir, "old", [{"role": "user", "content": "旧会话内容"}])
    _write_session(session_dir, "new", [{"role": "user", "content": "新会话内容"}])
    old_path = session_dir / "old.jsonl"
    new_path = session_dir / "new.jsonl"
    os.utime(old_path, (1_700_000_000, 1_700_000_000))
    os.utime(new_path, (1_800_000_000, 1_800_000_000))

    seen: list[str] = []

    def extract(text: str) -> list[dict]:
        seen.append(text)
        if "新会话内容" in text:
            return []
        return [{"kind": "rule", "content": "旧会话结论"}]

    assert M.archive_sessions(limit=1, extractor=extract) == 0
    assert M.archive_sessions(limit=1, extractor=extract) == 1
    assert "旧会话内容" in seen[-1]
    assert len(seen) == 2, "已处理过的空产出会话不应被重复分析"
    assert M.list_knowledge()["items"][0]["content"] == "旧会话结论"


def test_archive_log_records_empty_outcome(session_dir, monkeypatch):
    """空产出也要留下一行归档日志，便于下一次跳过。"""
    _write_session(session_dir, "sess1", [{"role": "user", "content": "x"}])
    assert M.archive_sessions(limit=1, extractor=lambda text: []) == 0
    row = get_db("live").execute(
        "SELECT outcome, item_count FROM agent_memory_archive_log WHERE session_id=%s",
        ("sess1",))
    assert row and row[0]["outcome"] == "empty" and row[0]["item_count"] == 0


def test_session_change_triggers_incremental_archive(session_dir, monkeypatch):
    """同一会话追加新消息后应再次归档；未变化时不再调用提取器。"""
    _write_session(session_dir, "sess1", [{"role": "user", "content": "第一轮"}])
    calls: list[str] = []

    def extract(text: str) -> list[dict]:
        calls.append(text)
        return [{"kind": "rule", "content": f"结论{len(calls)}"}]

    assert M.archive_sessions(limit=1, extractor=extract) == 1
    assert M.archive_sessions(limit=1, extractor=extract) == 0
    assert len(calls) == 1

    with open(session_dir / "sess1.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "user", "content": "第二轮"}, ensure_ascii=False) + "\n")

    assert M.archive_sessions(limit=1, extractor=extract) == 1
    assert len(calls) == 2 and "第二轮" in calls[-1]


def test_queue_does_not_starve_older_unarchived_session(session_dir):
    """最近 40 个会话都是空产出/已处理时，更早的未归档会话仍必须被处理。"""
    import os

    _write_session(session_dir, "target", [{"role": "user", "content": "目标结论"}])
    os.utime(session_dir / "target.jsonl", (1_600_000_000, 1_600_000_000))
    for index in range(40):
        sid = f"new{index:02d}"
        _write_session(session_dir, sid, [{"role": "user", "content": "空"}])
        os.utime(session_dir / f"{sid}.jsonl", (1_700_000_000 + index, 1_700_000_000 + index))
        stat = (session_dir / f"{sid}.jsonl").stat()
        M._log_archive(sid, "empty", 0, mtime=stat.st_mtime_ns, size=stat.st_size)

    seen: list[str] = []

    def extract(text: str) -> list[dict]:
        seen.append(text)
        return [{"kind": "rule", "content": "目标结论"}]

    assert M.archive_sessions(limit=1, extractor=extract) == 1
    assert len(seen) == 1 and "目标结论" in seen[0]


def _long_text(tag: str) -> str:
    return f"{tag}" + "用于满足自动归档价值门槛的说明文字。" * 6


def test_auto_mode_skips_low_value_but_manual_does_not(session_dir):
    _write_session(session_dir, "short", [{"role": "user", "content": "?"}])
    calls: list[str] = []

    def extract(text: str) -> list[dict]:
        calls.append(text)
        return [{"kind": "rule", "content": "短会话结论"}]

    assert M.archive_sessions(limit=1, extractor=extract, mode="auto") == 0
    assert calls == []
    row = get_db("live").execute(
        "SELECT outcome FROM agent_memory_archive_log WHERE session_id=%s", ("short",))[0]
    assert row["outcome"] == "skipped_low_value"

    assert M.archive_sessions(limit=1, extractor=extract) == 1
    assert len(calls) == 1


def test_auto_mode_defers_when_budget_exhausted(session_dir, monkeypatch):
    from datetime import datetime as dt

    _write_session(session_dir, "rich", [{"role": "user", "content": _long_text("有价值")}])
    calls: list[str] = []
    monkeypatch.setattr(M, "archive_budget_available", lambda: False)
    monkeypatch.setattr(M, "next_retry_window", lambda: dt(2030, 1, 1, 0, 0, 0))

    assert M.archive_sessions(limit=1, extractor=lambda text: calls.append(text) or [], mode="auto") == 0
    assert calls == []
    row = get_db("live").execute(
        "SELECT outcome, next_retry_at FROM agent_memory_archive_log WHERE session_id=%s", ("rich",))[0]
    assert row["outcome"] == "deferred" and row["next_retry_at"] is not None

    monkeypatch.setattr(M, "archive_budget_available", lambda: True)
    get_db("live").execute_update(
        "UPDATE agent_memory_archive_log SET next_retry_at=NOW() - INTERVAL 1 MINUTE "
        "WHERE session_id=%s", ("rich",))
    assert M.archive_sessions(
        limit=1, extractor=lambda text: [{"kind": "rule", "content": "预算恢复后结论"}],
        mode="auto") == 1


def test_cross_session_duplicate_is_not_stored_twice(session_dir):
    _write_session(session_dir, "a", [{"role": "user", "content": "A"}])
    _write_session(session_dir, "b", [{"role": "user", "content": "B"}])

    def extract(text: str) -> list[dict]:
        return [{"kind": "rule", "content": "同一条结论"}]

    assert M.archive_sessions(limit=2, extractor=extract) == 1
    assert M.list_knowledge()["total"] == 1


def test_confidence_and_item_limit_gates(session_dir):
    _write_session(session_dir, "sess", [{"role": "user", "content": "x"}])
    items = [{"kind": "rule", "content": "低置信", "confidence": 10},
             {"kind": "rule", "content": "高置信", "confidence": 90}]
    items += [{"kind": "rule", "content": f"批量{index}", "confidence": 90} for index in range(12)]

    def extract(text: str) -> list[dict]:
        return items

    assert M.archive_sessions(limit=1, extractor=extract) == 10
    contents = {item["content"] for item in M.list_knowledge(page_size=20)["items"]}
    assert "低置信" not in contents and "高置信" in contents


def test_archive_stats_counts_calls_and_outcomes(session_dir):
    _write_session(session_dir, "sess", [{"role": "user", "content": "x"}])
    assert M.archive_sessions(limit=1, extractor=lambda text: [{"kind": "rule", "content": "统计"}]) == 1
    stats = M.archive_stats(hours=1)
    assert stats["calls"] >= 1
    assert stats["sessions"]["archived"] >= 1


def test_failed_archive_backs_off_then_retries(session_dir):
    """提取失败记录 attempts 与下次重试时间；退避期内不再调用，到期后重试成功。"""
    _write_session(session_dir, "sess1", [{"role": "user", "content": "x"}])
    calls = {"n": 0}

    def boom(text: str) -> list[dict]:
        calls["n"] += 1
        raise RuntimeError("llm down")

    assert M.archive_sessions(limit=1, extractor=boom) == 0
    row = get_db("live").execute(
        "SELECT outcome, attempts, next_retry_at, last_error FROM agent_memory_archive_log "
        "WHERE session_id=%s", ("sess1",))[0]
    assert row["outcome"] == "failed" and row["attempts"] == 1
    assert row["next_retry_at"] is not None and "llm down" in row["last_error"]

    assert M.archive_sessions(limit=1, extractor=boom) == 0
    assert calls["n"] == 1, "退避期内不应再次调用"

    get_db("live").execute_update(
        "UPDATE agent_memory_archive_log SET next_retry_at=NOW() - INTERVAL 1 SECOND "
        "WHERE session_id=%s", ("sess1",))
    assert M.archive_sessions(
        limit=1, extractor=lambda text: [{"kind": "rule", "content": "恢复后结论"}]) == 1
    assert calls["n"] == 1
