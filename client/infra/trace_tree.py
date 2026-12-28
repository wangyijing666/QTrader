"""Trace / Span 调用树（spec 93 §7.1）

把平铺的 JSONL 事件组装成 `run → turn → model/tool` 的树，回答
「哪一步最慢、哪一步最贵、哪一步开始跑偏」。

**口径纪律**：

- **结构**（父子、顺序）来自 JSONL 的 `run_id` / `parent_run_id`；
- **耗时与成本**优先使用实测明细；有完整起止事件时可计算时间差，
  并标明来源，缺失的时间不填零；
- **孤儿事件不丢**：找不到父节点的挂到最近已知祖先，仍找不到则挂 run 并标 `orphan`；
- 深度 / 节点数超限如实标 `truncated`，不假装完整。

本模块是纯函数：不读文件、不连数据库。调用方（`metrics_api`）负责取数。
"""
from __future__ import annotations

from typing import Any, Iterable

#: 节点上限与深度上限（spec 93 §7.1 不变量 3）
DEFAULT_MAX_NODES = 2000
DEFAULT_MAX_DEPTH = 8

_MODEL_DONE_EVENTS = ("model.completed", "model.status", "model.failed",
                      "model.request_failed", "model.parse_failed",
                      "model.validation_failed", "model.validation_error")
_TOOL_DONE_EVENTS = ("action.completed", "action.failed", "action.blocked", "action.approval_required")
_MODEL_FAILURE_EVENTS = _MODEL_DONE_EVENTS[2:]
_INPUT_FIELDS = ("code", "period", "count", "page_size", "scope")
_OUTPUT_FIELDS = ("outcome", "last_price", "change_pct", "as_of", "items_count", "data_source", "reused",
                  "last_date", "refresh_status", "timestamp", "plan_status", "expires_at", "plan_version_id",
                  "disclosure_status", "verification_status", "search_tavily_mcp", "search_agently",
                  "search_ddgs", "search_cache", "financial_status", "research_status", "media_status", "fund_status",
                  "limit_status", "trade_date", "freshness_status", "freshness_as_of",
                  "breadth_basis", "sample_version", "limit_timestamp")


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _ts(row: dict) -> float:
    value = row.get("ts")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _payload(row: dict) -> dict:
    return _mapping(row.get("payload"))


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and value >= 0 else None


def _project(row: dict, fields: tuple[str, ...]) -> dict:
    return {key: row[key] for key in fields
            if type(row.get(key)) in (str, int, float, bool)}


def project_tool_evidence(arguments: Any, evidence: Any) -> tuple[dict, dict]:
    """限制可写入、可展示的工具参数和结果字段。"""
    params = _mapping(arguments)
    public = _project(params, _INPUT_FIELDS)
    if isinstance(params.get("requests"), list):
        from client.services.stock_indicators import IndicatorInput, METRICS
        from pydantic import ValidationError

        try:
            groups = IndicatorInput.model_validate({"requests": params["requests"]}).requests
        except ValidationError:
            groups = []
        if groups:
            public["requests"] = [{"symbols": g.symbols, "metrics": [m for m in g.metrics if m in METRICS],
                                   "time": g.time.model_dump(exclude_none=True), "price_basis": g.price_basis} for g in groups]
    return public, _project(_mapping(evidence), _OUTPUT_FIELDS)


def _detail(row: dict) -> dict:
    """投影排错所需字段，不返回提示词、原始工具载荷或模型原文。"""
    detail = {"type": row.get("event_type") or "conversation_summary",
              "ts": _ts(row) or None, **_project(row, (
                  "source", "agent_name", "task_id", "failure_reason", "error_kind", "field",
                  "clarification_id", "origin_trace_id", "execution_id", "plan_version_id",
                  "state", "outcome", "success", "event_llm_calls", "event_tool_calls",
              ))}
    arguments, evidence = project_tool_evidence(row.get("tool_input"), row.get("tool_output"))
    for target, values in (("input", arguments), ("output", evidence)):
        if values:
            detail[target] = values
    if isinstance(row.get("task_kinds"), list):
        detail["task_kinds"] = [value for value in row["task_kinds"] if isinstance(value, str)]
    if isinstance(row.get("tasks"), list):
        detail["tasks"] = [_project(item, ("task_id", "kind", "code", "depends_on", "if_up", "status", "reason_code"))
                           for item in row["tasks"] if isinstance(item, dict)]
    return detail


def _finish(span: dict, row: dict, duration: float | None = None) -> None:
    span["events"].append(_detail(row))
    end = _ts(row) or None
    span["end_ts"] = end
    if duration is not None:
        span.update(duration_ms=duration, duration_source="measured")
    elif span["duration_ms"] is None and end and span["start_ts"] and end >= span["start_ts"]:
        span.update(duration_ms=end - span["start_ts"], duration_source="timestamps")


def _command_index(row: dict) -> int | None:
    payload = _payload(row)
    value = payload.get("command_index", payload.get("record_index"))
    return value if type(value) is int else None


def _model_name(row: dict) -> str:
    name = row.get("model")
    if isinstance(name, str) and name.strip():
        return name.strip()
    from client.infra.agent_observability import extract_model_name

    return extract_model_name(_payload(row))


def _action_name(row: dict) -> str:
    name = row.get("action_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    name = _payload(row).get("action_name")
    return str(name).strip() if name else ""


def _response_id(row: dict) -> str:
    from client.infra.agent_observability import extract_response_id

    return extract_response_id(None, _payload(row))


def _usage(row: dict) -> tuple[int, int] | None:
    from client.infra.agent_observability import extract_usage

    return extract_usage(_payload(row))


def _span(span_id: str, parent_id: str | None, kind: str, name: str,
          start_ts: float | None) -> dict[str, Any]:
    return {
        "span_id": span_id,
        "parent_id": parent_id,
        "kind": kind,
        "name": name,
        "start_ts": start_ts,
        "end_ts": None,
        "duration_ms": None,
        "duration_source": None,
        "status": "running",
        "tokens": None,
        "cost": None,
        "events": [],
        "children": [],
    }


class _Builder:
    def __init__(self, max_nodes: int, max_depth: int,
                 trace_root_id: str = "") -> None:
        self.max_nodes = max(1, int(max_nodes))
        self.max_depth = max(1, int(max_depth))
        self.trace_root_id = trace_root_id
        self.spans: dict[str, dict] = {}
        self.order: list[str] = []
        self.truncated = False
        self._runs: dict[str, dict] = {}
        self._run_parent: dict[str, str | None] = {}
        self._current_turn: dict[str, dict] = {}
        self._models: dict[str, dict] = {}
        self._tool_queue: dict[tuple[str, str], list[dict]] = {}
        self._turn_index: dict[str, int] = {}
        self.synthetic_ignored = 0

    # ── 节点注册 ──

    def _add(self, span: dict, parent: dict | None) -> dict | None:
        if len(self.spans) >= self.max_nodes:
            self.truncated = True
            return None
        if parent is not None and self._depth(parent) >= self.max_depth:
            self.truncated = True
            return None
        self.spans[span["span_id"]] = span
        self.order.append(span["span_id"])
        if parent is not None:
            span["parent_id"] = parent["span_id"]
            parent["children"].append(span)
        return span

    def _depth(self, span: dict) -> int:
        depth = 1
        current = span
        seen: set[str] = set()
        while current.get("parent_id"):
            parent_id = str(current["parent_id"])
            if parent_id in seen or parent_id not in self.spans:
                break
            seen.add(parent_id)
            current = self.spans[parent_id]
            depth += 1
        return depth

    # ── run ──

    def ensure_run(self, run_id: str, start_ts: float,
                   parent_run_id: str | None = None) -> dict:
        key = run_id or "run"
        if key in self._runs:
            return self._runs[key]
        parent = None
        if parent_run_id and parent_run_id in self._runs:
            parent = self._runs[parent_run_id]
        span = _span(key, parent["span_id"] if parent else None, "run", key, start_ts)
        created = self._add(span, parent)
        self._runs[key] = created or span
        self._run_parent[key] = parent_run_id or None
        return self._runs[key]

    # ── turn / model ──

    def add_model(self, row: dict, run: dict) -> dict:
        run_id = run["span_id"]
        response_id = _response_id(row) or f"model-{self._turn_index.get(run_id, 0)}"
        index = self._turn_index.get(run_id, 0) + 1
        self._turn_index[run_id] = index
        turn = _span(f"turn-{run_id}-{index}", run["span_id"], "turn",
                     f"turn {index}", _ts(row))
        self._add(turn, run)
        self._current_turn[run_id] = turn

        model = _span(response_id, turn["span_id"], "model",
                      _model_name(row), _ts(row))
        self._add(model, turn)
        model["events"].append(_detail(row))
        self._models[response_id] = model
        return model

    def finish_model(self, row: dict, run: dict) -> None:
        failed = row.get("event_type") in _MODEL_FAILURE_EVENTS
        response_id = _response_id(row)
        model = self._models.get(response_id)
        if model is None:
            # 没有 requesting 的模型事件是 supervisor action loop 的**直答合成事件**：
            # 它不是一次 LLM 请求（agent_observability 同样不计指标），树里也不该建 span。
            # 只有「带 usage」的才可能是真调用丢了起点，保留为孤儿便于排查。
            if _usage(row) is None and not failed:
                self.synthetic_ignored += 1
                return
            parent = self._current_turn.get(run["span_id"], run)
            model = _span(response_id or f"orphan-model-{len(self.order)}",
                          parent["span_id"], "model", _model_name(row), None)
            model["orphan"] = True
            self._add(model, parent)
            self._models[response_id or model["span_id"]] = model

        status = str(_payload(row).get("status") or "")
        if failed or status in ("failed", "error"):
            model["status"] = "error"
        elif model["status"] != "error":
            model["status"] = "ok"

        telemetry = _mapping(_payload(row).get("model_request_telemetry"))
        duration = _number(telemetry.get("duration_ms"))
        _finish(model, row, duration if duration is not None else _number(row.get("duration_ms")))

        turn = self.spans.get(str(model.get("parent_id") or ""))
        if turn is not None and turn["kind"] == "turn":
            turn["status"] = model["status"]

    def add_model_meta(self, row: dict) -> None:
        """模型用量事件只挂到同一个请求，不创建额外调用。"""
        model = self._models.get(_response_id(row))
        if model is not None:
            model["events"].append(_detail(row))

    # ── tool ──

    def add_tool(self, row: dict, run: dict) -> None:
        name = _action_name(row)
        if not name:
            return
        command_index = _command_index(row)
        parent = self._current_turn.get(run["span_id"], run)
        span = _span(f"tool-{run['span_id']}-{len(self.order)}",
                     parent["span_id"], "tool", name, _ts(row))
        span["command_index"] = command_index
        span["events"].append(_detail(row))
        self._add(span, parent)
        self._tool_queue.setdefault((run["span_id"], name), []).append(span)

    def finish_tool(self, row: dict, run: dict) -> None:
        name = _action_name(row)
        if not name:
            return
        payload = _payload(row)
        index = _command_index(row)
        run_id = run["span_id"]
        queue = self._tool_queue.get((run_id, name), [])
        candidates = [item for item in queue if index is None or item["command_index"] == index]
        if len(candidates) == 1:
            span = candidates[0]
            queue.remove(span)
        else:
            # 无法唯一关联的完成事件单独保留，不给其他调用分配证据。
            parent = self._current_turn.get(run_id, run)
            span = _span(f"tool-{run_id}-{name}-{len(self.order)}-orphan",
                         parent["span_id"], "tool", name, None)
            span["orphan"] = True
            self._add(span, parent)

        event_type = str(row.get("event_type") or "")
        record = _mapping(payload.get("record"))
        success = row.get("success", payload.get("success", record.get("success", True)))
        span["status"] = "error" if (event_type != "action.completed"
                                     or success is False) else "ok"
        _finish(span, row, _number(row.get("duration_ms")))

    def add_routing(self, row: dict, run: dict) -> None:
        """把实测意图路由耗时与结构化决策放在同一节点。"""
        duration = _number(row.get("duration_ms"))
        end = _ts(row)
        span = _span(f"routing-{run['span_id']}-{len(self.order)}", run["span_id"],
                     "routing", "意图识别与拆分", end - duration if end and duration is not None else None)
        span["status"] = "error" if row.get("success") is False else "ok"
        _finish(span, row, duration)
        self._add(span, run)

    # ── 收尾 ──

    def attach_orphan_runs(self) -> None:
        """parent_run_id 指向没有独立事件的 run 时，挂回 trace 根

        supervisor 的角色 agent 往往只有 model/action 事件、没有自己的
        `agent_execution.started`，此时按 parent_run_id 找不到节点。这类 run
        属于同一次对话，应挂到 root 而不是被当成并列的第二个根。
        """
        for run_id, span in self._runs.items():
            parent_id = self._run_parent.get(run_id)
            if parent_id and parent_id in self._runs and parent_id != run_id:
                parent = self._runs[parent_id]
                if span["parent_id"] != parent_id:
                    span["parent_id"] = parent_id
                    if span not in parent["children"]:
                        parent["children"].append(span)
                continue
            if run_id == self.trace_root_id:
                continue
            root = self._runs.get(self.trace_root_id)
            if root is not None and root is not span:
                span["parent_id"] = root["span_id"]
                if not span.get("synthetic"):
                    span["orphan"] = True  # 父 run 的事件缺失，降级挂到 trace 根
                if span not in root["children"]:
                    root["children"].append(span)
            else:
                span["parent_id"] = None

    def roots(self) -> list[dict]:
        return [span for span in self._runs.values() if not span.get("parent_id")]


def _sort_children(span: dict) -> None:
    span["children"].sort(key=lambda item: (item["start_ts"] or item["end_ts"] or 0, item["span_id"]))
    for child in span["children"]:
        _sort_children(child)


def _close_spans(span: dict) -> None:
    """自底向上补耗时：容器节点 = 子节点最大结束时间 - 开始时间

    容器节点**总是按子节点重算**（不用 finish_model 时设的近似值），
    保证明细回填 model 耗时后，turn / run 与之一致。
    """
    for child in span["children"]:
        _close_spans(child)
    if span["kind"] in ("run", "turn"):
        ends = [child["end_ts"] for child in span["children"] if child["end_ts"] is not None]
        if ends and span["start_ts"]:
            end = max(ends)
            if end >= span["start_ts"]:
                span.update(end_ts=end, duration_ms=end - span["start_ts"], duration_source="child_window")
        if any(child["status"] == "error" for child in span["children"]):
            span["status"] = "error"
        elif span["children"] and all(child["status"] == "ok" for child in span["children"]):
            span["status"] = "ok"


def _enrich(llm_calls: Iterable[dict] | None) -> dict[str, dict]:
    by_key: dict[str, dict] = {}
    for row in llm_calls or []:
        key = str(row.get("call_key") or "")
        if key:
            by_key[key] = row
    return by_key


def _attach_llm_metrics(root: dict, by_key: dict[str, dict]) -> None:
    stack = [root]
    while stack:
        span = stack.pop()
        stack.extend(span.get("children", []))
        if span["kind"] != "model":
            continue
        row = by_key.get(span["span_id"])
        if not row:
            continue
        if not row.get("usage_missing") and row.get("input_tokens") is not None and row.get("output_tokens") is not None:
            span["tokens"] = {
                "input": int(row["input_tokens"]),
                "output": int(row["output_tokens"]),
                "cached": int(row.get("cached_tokens") or 0),
                "reasoning": int(row.get("reasoning_tokens") or 0),
            }
        cost = row.get("total_cost")
        span["cost"] = float(cost) if cost is not None else None
        span["currency"] = row.get("currency")
        span["ttft_ms"] = _number(row.get("ttft_ms"))
        if row.get("duration_ms") is not None:
            span["duration_ms"] = float(row["duration_ms"])
            span["duration_source"] = "measured"
        if not row.get("success", True):
            span["status"] = "error"


def build_tree(trace_id: str, *, events: Iterable[dict] | None = None,
               llm_calls: Iterable[dict] | None = None,
               max_nodes: int = DEFAULT_MAX_NODES,
               max_depth: int = DEFAULT_MAX_DEPTH) -> dict[str, Any]:
    """把平铺事件组装成调用树。

    Args:
        trace_id: 对话标识
        events: JSONL 事件行（含 `conversation_summary`；调用方通常传
            `load_trace(trace_id)["events"]`）
        llm_calls: `agent_llm_call` 明细行，按 `call_key` 回填 token 与成本
        max_nodes / max_depth: 上限，超出标 `truncated`

    Returns:
        `{"trace_id", "event_count", "span_count", "truncated", "root"}`
    """
    rows = [row for row in (events or []) if isinstance(row, dict)]
    root_id = "run"
    for row in rows:
        value = row.get("root_run_id")
        if value:
            root_id = str(value)
            break
    builder = _Builder(max_nodes, max_depth, root_id)

    event_rows = [row for row in rows if row.get("type") != "conversation_summary"]
    event_rows.sort(key=_ts)

    # 第一遍：建立 run 骨架（父 run 可能后到，先记关系）
    run_starts: dict[str, tuple[float, str | None]] = {}
    event_run_ids: set[str] = set()
    for row in event_rows:
        run_id = str(row.get("run_id") or row.get("root_run_id") or root_id)
        event_run_ids.add(run_id)
        parent = row.get("parent_run_id")
        parent = str(parent) if parent else None
        if not parent and run_id != root_id and run_id.startswith("host-"):
            parent = root_id
        current = run_starts.get(run_id)
        ts = _ts(row)
        duration = _number(row.get("duration_ms"))
        if row.get("event_type", "").startswith("routing.") and duration is not None:
            ts -= duration
        if current is None or ts < current[0]:
            run_starts[run_id] = (ts, parent)

    # trace 的根 run 往往没有自己的事件（root_run_id 只作为标签出现），
    # 补一个占位根，避免所有子 run 变成并列的根
    if event_rows and root_id not in run_starts:
        first_ts = min(start for start, _ in run_starts.values())
        run_starts[root_id] = (first_ts, None)

    # 父 run 没有自己的事件（编排层 run）时，按 parent_run_id 补占位节点，
    # 恢复真实层级；占位节点标 synthetic，表示「由 ID 推断、无事件可渲染」
    changed = True
    while changed:
        changed = False
        for run_id, (start, parent) in list(run_starts.items()):
            if not parent or parent == run_id or parent in run_starts:
                continue
            run_starts[parent] = (start, None)
            changed = True

    for run_id, (start, parent) in sorted(run_starts.items(), key=lambda kv: kv[1][0]):
        span = builder.ensure_run(run_id, start, parent)
        if run_id not in event_run_ids:
            span["synthetic"] = True

    # 第二遍：turn / model / tool
    for row in event_rows:
        event_type = str(row.get("event_type") or "")
        run_id = str(row.get("run_id") or row.get("root_run_id") or root_id)
        run = builder.ensure_run(run_id, _ts(row), row.get("parent_run_id"))

        if event_type == "agent_execution.started":
            run["events"].append(_detail(row))
            continue
        if event_type == "model.requesting":
            builder.add_model(row, run)
        elif event_type == "model.meta":
            builder.add_model_meta(row)
        elif event_type in _MODEL_DONE_EVENTS:
            builder.finish_model(row, run)
        elif event_type == "action.started":
            builder.add_tool(row, run)
        elif event_type in _TOOL_DONE_EVENTS:
            builder.finish_tool(row, run)
        elif event_type.startswith("routing.") and event_type != "routing.outcomes":
            builder.add_routing(row, run)
        elif event_type.startswith(("clarification.", "plan_approval.", "routing.")):
            run["events"].append(_detail(row))

    builder.attach_orphan_runs()
    roots = builder.roots()
    if not roots:
        summary_row = next((row for row in rows if row.get("type") == "conversation_summary"), None)
        if summary_row is not None:
            roots = [builder.ensure_run(root_id or "run", _ts(summary_row))]
    if not roots:
        return {
            "trace_id": trace_id, "event_count": len(rows), "span_count": 0,
            "truncated": builder.truncated, "root": None,
            "ignored_synthetic": builder.synthetic_ignored,
        }

    root = roots[0]
    # 多个根时（父子关系没接上）统一挂到最早的那个，标 orphan
    for extra in roots[1:]:
        extra["parent_id"] = root["span_id"]
        extra["orphan"] = True
        root["children"].append(extra)

    _sort_children(root)
    _attach_llm_metrics(root, _enrich(llm_calls))
    _close_spans(root)

    summary = next((row for row in rows
                    if row.get("type") == "conversation_summary"), None)
    if summary is not None:
        duration = _number(summary.get("duration_ms"))
        _finish(root, summary, duration)
        if duration is not None and root["end_ts"] is not None:
            root["start_ts"] = root["end_ts"] - duration
        if summary.get("outcome") in ("error", "partial"):
            root["status"] = "error"
        elif root["status"] == "running":
            root["status"] = "ok"

    return {
        "trace_id": trace_id,
        "event_count": len(rows),
        "span_count": len(builder.spans),
        "truncated": builder.truncated,
        "ignored_synthetic": builder.synthetic_ignored,
        "root": root,
    }


__all__ = ["build_tree", "DEFAULT_MAX_NODES", "DEFAULT_MAX_DEPTH"]
