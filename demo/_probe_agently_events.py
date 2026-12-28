"""Agently 可观测事件探针（只读，不改业务代码）

**目的**：实测 supervisor 对话过程中 Agently 会发出哪些 RuntimeEvent、字段是否齐全、
run 树（父子关系）能否还原。结论用于决定后续可观测模块能采集到什么程度。

**不做的事**：不写业务表、不落用户会话（`_save_session_messages` 被替换为空操作）、
不修改 settings、不注册任何正式埋点。

运行（必须用 .venv 解释器）：

    .venv/Scripts/python.exe demo/_probe_agently_events.py
    .venv/Scripts/python.exe demo/_probe_agently_events.py --message "茅台现在多少钱"
    .venv/Scripts/python.exe demo/_probe_agently_events.py --include-streaming

产物：`demo/_probe_out/agently_events_<ts>.jsonl`（默认不含流式事件，避免文件过大）。

**成本提示**：会真实调用一次问答（supervisor + 角色 agent），产生少量 token 费用。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Windows 下 Agently 的目录 fsync 在部分环境会报错，沿用现有探针的做法
if sys.platform == "win32":
    try:
        import agently.core.storage.Identity.Catalog as _catalog_module

        _catalog_module._fsync_directory = lambda path: None
    except Exception:
        pass

OUT_DIR = Path(__file__).resolve().parent / "_probe_out"

#: 逐 token 事件，默认不落盘（只计数）
STREAMING_EVENTS = frozenset(
    {"model.streaming", "model.reasoning.delta", "agent_execution.stream.delta"}
)


def _run_dict(run: Any) -> dict[str, Any] | None:
    """把 RunContext 压成只包含血缘字段的 dict（不含 meta，可能很大）"""
    if run is None:
        return None
    return {
        "run_id": getattr(run, "run_id", None),
        "run_kind": getattr(run, "run_kind", None),
        "root_run_id": getattr(run, "root_run_id", None),
        "parent_run_id": getattr(run, "parent_run_id", None),
        "agent_name": getattr(run, "agent_name", None),
        "session_id": getattr(run, "session_id", None),
        "response_id": getattr(run, "response_id", None),
        "execution_id": getattr(run, "execution_id", None),
    }


def _clip(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"...<截断 {len(value) - limit} 字>"
    return value


def _summarize_payload(payload: Any) -> dict[str, Any]:
    """只保留回答探针问题所需字段，**不落完整 prompt / 响应正文**"""
    if not isinstance(payload, dict):
        return {"_type": type(payload).__name__, "_preview": _clip(str(payload))}

    out: dict[str, Any] = {"_keys": sorted(payload.keys())}

    telemetry = payload.get("model_request_telemetry")
    if isinstance(telemetry, dict):
        out["telemetry"] = {
            k: telemetry.get(k)
            for k in ("model", "provider", "duration_ms", "usage", "usage_summary",
                      "agent_name", "response_id", "attempt_index")
            if k in telemetry
        }

    # model.meta 的模型名/usage 可能藏在 payload["meta"] 里，保留关键键而非整块
    meta = payload.get("meta")
    if isinstance(meta, dict):
        out["meta_fields"] = {
            k: _clip(meta.get(k), 400)
            for k in ("model", "model_name", "usage", "provider", "request_url")
            if k in meta
        }
        out["meta_keys"] = sorted(meta.keys())

    if "request" in payload and isinstance(payload["request"], dict):
        request = payload["request"]
        out["request"] = {
            "_keys": sorted(request.keys()),
            "data_keys": sorted(request.get("data", {}).keys())
            if isinstance(request.get("data"), dict) else None,
        }

    for key in ("agent_name", "action_name", "action_type", "command_index",
                "record_index", "attempt_index", "status"):
        if key in payload:
            out[key] = payload[key]

    if "command" in payload:
        out["command"] = _clip(json.dumps(payload["command"], ensure_ascii=False, default=str))
    if "record" in payload and isinstance(payload["record"], dict):
        record = payload["record"]
        out["record"] = {
            k: _clip(record.get(k), 200)
            for k in ("status", "success", "action_id", "tool_name", "error")
            if k in record
        }
        if "result" in record:
            out["record"]["result_preview"] = _clip(
                json.dumps(record["result"], ensure_ascii=False, default=str), 200)

    if "message" in payload:
        out["message"] = _clip(payload["message"])
    return out


class EventCapture:
    """线程安全的事件采集器（Agently 事件可能来自多个工作线程）"""

    def __init__(self, out_path: Path, include_streaming: bool):
        self.out_path = out_path
        self.include_streaming = include_streaming
        self._lock = threading.Lock()
        self._file = out_path.open("w", encoding="utf-8")
        self.total = 0
        self.counts: Counter[str] = Counter()
        self.by_run: dict[str, list[str]] = defaultdict(list)
        self.runs: dict[str, dict[str, Any]] = {}

    async def on_event(self, event: Any) -> None:
        try:
            event_type = str(getattr(event, "event_type", "") or "")
            run = _run_dict(getattr(event, "run", None))
            record = {
                "ts": getattr(event, "timestamp", None),
                "event_type": event_type,
                "source": getattr(event, "source", None),
                "level": getattr(event, "level", None),
                "message": _clip(getattr(event, "message", None)),
                "run": run,
                "payload": _summarize_payload(getattr(event, "payload", None)),
                "error": _clip(str(getattr(event, "error", None)))
                if getattr(event, "error", None) else None,
                "meta": _clip(json.dumps(getattr(event, "meta", {}) or {}, ensure_ascii=False,
                                         default=str), 300),
            }

            with self._lock:
                self.total += 1
                self.counts[event_type] += 1
                if run and run.get("run_id"):
                    self.runs[run["run_id"]] = run
                    self.by_run[run["run_id"]].append(event_type)
                if self.include_streaming or event_type not in STREAMING_EVENTS:
                    self._file.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                    self._file.flush()
        except Exception as exc:  # noqa: BLE001 — 探针自身绝不能影响对话
            print(f"[probe] 事件处理失败: {type(exc).__name__}: {exc}", flush=True)

    def close(self) -> None:
        with self._lock:
            self._file.close()


def _payload_field_stats(records: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    rows = [r for r in records if str(r["event_type"]).startswith(prefix)]
    stats: dict[str, Any] = {"事件数": len(rows)}
    if prefix == "model.":
        completed = [r for r in rows if r["event_type"] == "model.completed"]
        metas = [r for r in rows if r["event_type"] == "model.meta"]
        statuses = [r for r in rows if r["event_type"] == "model.status"]
        stats["completed 数"] = len(completed)
        stats["completed 带 duration_ms"] = sum(
            1 for r in completed
            if r["payload"].get("telemetry", {}).get("duration_ms") is not None)
        stats["meta 数"] = len(metas)
        stats["meta 带 usage"] = sum(
            1 for r in metas if r["payload"].get("telemetry", {}).get("usage"))
        stats["meta 带 model"] = sum(
            1 for r in metas if r["payload"].get("telemetry", {}).get("model"))
        stats["status 数"] = len(statuses)
        stats["status 带 duration_ms"] = sum(
            1 for r in statuses
            if r["payload"].get("telemetry", {}).get("duration_ms") is not None)
    else:
        stats["带 action_name"] = sum(1 for r in rows if r["payload"].get("action_name"))
        stats["带 command"] = sum(1 for r in rows if "command" in r["payload"])
        stats["带 record"] = sum(1 for r in rows if "record" in r["payload"])
    return stats


def _usage_coverage(records: list[dict[str, Any]]) -> None:
    """按 response_id 看 token 覆盖：哪些调用有 usage、哪些只能靠字符数估算"""
    by_response: dict[str, dict[str, Any]] = {}
    for r in records:
        if r["event_type"] not in ("model.meta", "model.status", "model.completed"):
            continue
        telemetry = r["payload"].get("telemetry", {})
        rid = (r.get("run") or {}).get("response_id") or telemetry.get("response_id")
        if not rid:
            continue
        slot = by_response.setdefault(rid, {"usage": None, "estimated": None,
                                            "duration_ms": None})
        if telemetry.get("usage"):
            slot["usage"] = telemetry["usage"]
        summary = telemetry.get("usage_summary") or {}
        if summary.get("estimated_lengths"):
            slot["estimated"] = summary["estimated_lengths"]
        if telemetry.get("duration_ms") is not None:
            slot["duration_ms"] = telemetry["duration_ms"]

    if not by_response:
        print("\n[token 覆盖] 没有可聚合的模型调用", flush=True)
        return
    with_usage = sum(1 for v in by_response.values() if v["usage"])
    print(f"\n[token 覆盖] 模型调用 {len(by_response)} 次，带真实 usage {with_usage} 次，"
          f"仅能估算 {len(by_response) - with_usage} 次", flush=True)
    for rid, slot in by_response.items():
        usage = slot["usage"] or {}
        est = slot["estimated"] or {}
        print(f"  response={rid[:8]} usage="
              f"{usage.get('prompt_tokens')}/{usage.get('completion_tokens')} "
              f"est_chars={est.get('input_chars')}/{est.get('output_chars')} "
              f"duration={slot['duration_ms']}", flush=True)


def _print_run_tree(capture: EventCapture) -> None:
    roots = [rid for rid, run in capture.runs.items()
             if not run.get("parent_run_id") or run["parent_run_id"] not in capture.runs]
    children: dict[str, list[str]] = defaultdict(list)
    for rid, run in capture.runs.items():
        parent = run.get("parent_run_id")
        if parent and parent in capture.runs:
            children[parent].append(rid)

    print(f"\n[run 树] 共 {len(capture.runs)} 个 run，{len(roots)} 个根", flush=True)

    def walk(rid: str, depth: int = 0) -> None:
        run = capture.runs[rid]
        types = counter_types(capture.by_run.get(rid, []))
        print(f"{'  ' * depth}- {run.get('run_kind')} | agent={run.get('agent_name')} "
              f"| run={rid[:8]} | 事件={types}", flush=True)
        for child in children.get(rid, [])[:20]:
            walk(child, depth + 1)

    for rid in roots[:10]:
        walk(rid)


def counter_types(types: list[str]) -> str:
    counts = Counter(types)
    return ", ".join(f"{k}×{v}" for k, v in counts.most_common(6))


def main() -> int:
    parser = argparse.ArgumentParser(description="Agently 事件探针")
    parser.add_argument("--message", default="茅台现在多少钱",
                        help="探针问题（默认只读行情，不触发交易动作）")
    parser.add_argument("--include-streaming", action="store_true",
                        help="把逐 token 流式事件也写入 JSONL（文件会很大）")
    parser.add_argument("--timeout", type=int, default=180,
                        help="整体超时秒数（默认 180）")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    out_path = OUT_DIR / f"agently_events_{ts}.jsonl"
    capture = EventCapture(out_path, args.include_streaming)

    from agently.base import event_center

    event_center.register_hook(
        capture.on_event,
        event_types=None,          # None = 订阅全部事件
        hook_name="probe_capture",
        delivery_policy={"mode": "raw", "dispatch": "background"},
    )
    print(f"[probe] 已注册事件 hook，产物: {out_path}", flush=True)

    # ── 用 Flask test_client 跑一次真实对话（不占端口、不落用户会话）──
    import client.app.chat_api as chat_api

    chat_api._save_session_messages = lambda sid, memo, msgs: None

    from client.app.server import create_app

    app = create_app()
    client = app.test_client()

    started = time.monotonic()
    print(f"[probe] 发起对话: {args.message!r}", flush=True)
    resp = client.post(
        "/api/agent/chat-stream",
        json={"message": args.message, "session_id": ""},
        buffered=False,
    )
    sse_types: list[str] = []
    final_text = ""
    sse_meta: dict[str, Any] = {}
    sse_done: dict[str, Any] = {}
    for raw in resp.response:
        block = raw.decode("utf-8", errors="replace")
        etype = ""
        data_raw = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                etype = line[7:].strip()
            elif line.startswith("data: "):
                data_raw = line[6:]
        if not etype:
            continue
        sse_types.append(etype)
        if etype == "chunk" and data_raw:
            try:
                final_text += json.loads(data_raw).get("content", "")
            except Exception:
                pass
        elif etype == "meta" and data_raw:
            try:
                sse_meta = json.loads(data_raw)
            except Exception:
                pass
        elif etype == "done":
            try:
                sse_done = json.loads(data_raw)
            except Exception:
                pass
            break
    elapsed = time.monotonic() - started
    # 给 background 模式的 hook 一点收尾时间
    time.sleep(0.5)
    capture.close()

    # ── 摘要 ──
    records: list[dict[str, Any]] = []
    with out_path.open(encoding="utf-8") as f:
        for line in f:
            try:
                records.append(json.loads(line))
            except Exception:
                pass

    print(f"\n[SSE] HTTP={resp.status_code} 耗时={elapsed:.1f}s 事件={sse_types}", flush=True)
    print(f"[SSE] meta={sse_meta}", flush=True)
    print(f"[SSE] done={sse_done}", flush=True)
    print(f"[SSE] 最终文本 {len(final_text)} 字: {final_text[:160]!r}", flush=True)

    print(f"\n[事件总量] {capture.total} 条（落盘 {len(records)} 条）", flush=True)
    print("[按类型计数]", flush=True)
    for etype, count in capture.counts.most_common():
        print(f"  {etype:<40} {count}", flush=True)

    print("\n[模型事件字段覆盖]", _payload_field_stats(records, "model."), flush=True)
    print("[工具事件字段覆盖]", _payload_field_stats(records, "action."), flush=True)
    _usage_coverage(records)

    runs_with_session = sum(1 for r in capture.runs.values() if r.get("session_id"))
    runs_with_response = sum(1 for r in capture.runs.values() if r.get("response_id"))
    print(f"\n[血缘] run={len(capture.runs)}，带 session_id={runs_with_session}，"
          f"带 response_id={runs_with_response}，"
          f"带 parent_run_id={sum(1 for r in capture.runs.values() if r.get('parent_run_id'))}",
          flush=True)

    _print_run_tree(capture)

    # ── 判定 ──
    model_completed = [r for r in records if r["event_type"] == "model.completed"]
    model_metas = [r for r in records if r["event_type"] == "model.meta"]
    has_model = any(r["payload"].get("telemetry", {}).get("model")
                    for r in model_completed + model_metas)
    has_usage = any(r["payload"].get("telemetry", {}).get("usage") for r in model_metas)
    has_duration = any(
        r["payload"].get("telemetry", {}).get("duration_ms") is not None for r in model_completed)
    has_action = any(r["event_type"].startswith("action.") for r in records)
    tree_ok = len(capture.runs) > 1 and any(
        r.get("parent_run_id") for r in capture.runs.values())

    checks = {
        "收到 model.completed": bool(model_completed),
        "model.completed 带 duration_ms": has_duration,
        "model.meta 带 usage(token)": has_usage,
        "收到 action.* 工具事件": has_action,
        "run 树有父子关系": tree_ok,
        "telemetry 带模型名（缺则从配置侧补）": has_model,
    }
    print("\n[结论]", flush=True)
    for name, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}", flush=True)

    core_ok = all(checks[name] for name in (
        "收到 model.completed", "model.completed 带 duration_ms",
        "model.meta 带 usage(token)", "run 树有父子关系"))
    print(f"\n探针{'通过' if core_ok else '未通过'}；完整事件见 {out_path}", flush=True)
    return 0 if core_ok else 1


if __name__ == "__main__":
    sys.exit(main())
