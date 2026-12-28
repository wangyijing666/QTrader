"""Agent 可观测能力探针（覆盖「采集 → 指标 → 看板显示」全链路）

**目的**：在把可观测接入业务之前，先用一次真实对话验证下面每一项是否真的能实现：

1. 模型名：能否从 `request.request_options.model` 取到
2. Token：非流式 / 流式分别能否拿到 usage；流式补 `stream_options.include_usage`
   后是否改善
3. 工具：名称、成败、耗时（action.started → action.completed）
4. 会话关联：trace 上下文能否在 supervisor 后台线程的事件 hook 中读到
5. 指标：事件能否写进 Prometheus，且 `/api/local/metrics/*` 能返回非空数据
6. OTel：span 是否真的被创建（用内存 exporter 断言，不需要外部 collector）
7. 对话级质量代理：LLM 调用数 / 工具调用数 / 失败数 / 零工具直答

**不做的事**：不写业务表、不落用户会话、不修改 settings.yaml。
`stream_options` 实验只在本进程内设置。

运行：

    .venv/Scripts/python.exe demo/_probe_agent_observability.py
    .venv/Scripts/python.exe demo/_probe_agent_observability.py --usage-option
    .venv/Scripts/python.exe demo/_probe_agent_observability.py --message "茅台现在多少钱"

产物：`demo/_probe_out/observability_probe_<ts>.jsonl`
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    try:
        import agently.core.storage.Identity.Catalog as _catalog_module

        _catalog_module._fsync_directory = lambda path: None
    except Exception:
        pass

OUT_DIR = Path(__file__).resolve().parent / "_probe_out"
STREAMING_EVENTS = frozenset({"model.streaming", "model.reasoning.delta",
                              "agent_execution.stream.delta"})


def _clip(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"...<截断 {len(value) - limit} 字>"
    return value


class Capture:
    """实时事件采集（thread-safe），同时驱动正式采集模块"""

    def __init__(self, out_path: Path, use_module: bool):
        self.out_path = out_path
        self.use_module = use_module
        self.lock = threading.Lock()
        self.file = out_path.open("w", encoding="utf-8")
        self.rows: list[dict[str, Any]] = []
        self.raw_events: list[dict[str, Any]] = []
        self.counts: Counter[str] = Counter()
        self.raw_payloads: dict[str, list[dict[str, Any]]] = {}

    async def hook(self, event: Any) -> None:
        try:
            event_type = str(getattr(event, "event_type", "") or "")
            run = getattr(event, "run", None)
            payload = getattr(event, "payload", None)
            row = {
                "ts": getattr(event, "timestamp", None),
                "event_type": event_type,
                "source": getattr(event, "source", None),
                "level": getattr(event, "level", None),
                "run": {
                    "run_id": getattr(run, "run_id", None) if run is not None else None,
                    "root_run_id": getattr(run, "root_run_id", None) if run is not None else None,
                    "parent_run_id": getattr(run, "parent_run_id", None) if run is not None else None,
                    "run_kind": getattr(run, "run_kind", None) if run is not None else None,
                    "agent_name": getattr(run, "agent_name", None) if run is not None else None,
                    "response_id": getattr(run, "response_id", None) if run is not None else None,
                } if run is not None else None,
                "payload": _clip(json.dumps(payload, ensure_ascii=False, default=str), 4000)
                if isinstance(payload, (dict, list)) else _clip(str(payload), 400),
            }
            with self.lock:
                self.rows.append(row)
                self.counts[event_type] += 1
                if isinstance(payload, dict):
                    self.raw_events.append({
                        "event_type": event_type,
                        "ts": row["ts"],
                        "run": row["run"],
                        "payload": payload,
                    })
                    if event_type in ("model.requesting", "model.completed", "model.meta",
                                      "model.status", "action.started", "action.completed",
                                      "action.failed"):
                        self.raw_payloads.setdefault(event_type, []).append(payload)
                if event_type not in STREAMING_EVENTS:
                    self.file.write(json.dumps(row, ensure_ascii=False) + "\n")
                    self.file.flush()
            # 正式模块已通过 install() 自行订阅，探针不再重复驱动
        except Exception as exc:  # noqa: BLE001
            print(f"[probe] hook 异常: {type(exc).__name__}: {exc}", flush=True)

    def close(self) -> None:
        self.file.close()


def _install_memory_tracer():
    """用内存 exporter 接管 OTel tracer，验证 span 是否真的产生"""
    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        import client.infra.tracing as tracing

        provider = TracerProvider()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracing._tracer = provider.get_tracer("qtrader-observability-probe")
        tracing._initialized = True
        return exporter
    except Exception as exc:  # noqa: BLE001
        print(f"[probe] 内存 tracer 不可用: {exc}", flush=True)
        return None


def _patch_trace_context() -> None:
    """在 supervisor 真正执行的那个协程里开启 trace，验证 hook 能否读到

    不能在主线程 set：supervisor 在后台线程 `asyncio.run`，ContextVar 不跨线程。
    """
    import client.app.supervisor as supervisor

    original = supervisor.run_supervisor

    async def wrapped(*args, **kwargs):
        from client.infra.agent_observability import begin_trace, finish_trace

        begin_trace(session_id="probe-session", trace_id="probe-trace")
        try:
            result = await original(*args, **kwargs)
        finally:
            finish_trace(outcome="probe")
        return result

    supervisor.run_supervisor = wrapped


#: 适配层观测到的 usage（用于区分「网关没给」与「Agently 没透出」）
_ADAPTER_USAGES: list[dict[str, Any]] = []


def _patch_response_adapter() -> None:
    """包装 OpenAICompatible 的响应适配器，记录它实际收到的 usage

    如果这里能看到 usage、但 `model.meta` 事件没有，说明是 Agently 上层丢的；
    如果这里也看不到，说明该请求路径本身没拿到。
    """
    try:
        from agently.builtins.plugins.ModelRequester.OpenAICompatible.modules.response_adapter import (
            OpenAICompatibleResponseAdapterMixin,
        )

        original = OpenAICompatibleResponseAdapterMixin.broadcast_response

        async def patched(self, response_generator):
            async for event, message in original(self, response_generator):
                try:
                    if event == "meta" and isinstance(message, dict) and message.get("usage"):
                        _ADAPTER_USAGES.append({"event": "meta", "usage": message["usage"]})
                    elif event == "original_delta" and isinstance(message, str):
                        chunk = json.loads(message)
                        if chunk.get("usage"):
                            _ADAPTER_USAGES.append({"event": "original_delta",
                                                    "usage": chunk["usage"]})
                except Exception:
                    pass
                yield event, message

        OpenAICompatibleResponseAdapterMixin.broadcast_response = patched
        print("[probe] 已包装响应适配器，记录原始 usage", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[probe] 包装响应适配器失败: {exc}", flush=True)


def _probe_model_name(capture: Capture) -> dict[str, Any]:
    """模型名覆盖：request_options 路径是实测的关键"""
    from client.infra.agent_observability import extract_model_name

    vals = []
    opts_samples = []
    for payload in capture.raw_payloads.get("model.requesting", []):
        vals.append(extract_model_name(payload, default_model="<config>"))
        request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
        options = request.get("request_options") if isinstance(request.get("request_options"), dict) else {}
        opts_samples.append({
            "model": options.get("model"),
            "stream": options.get("stream"),
            "stream_options": options.get("stream_options"),
        })
    return {
        "调用次数": len(vals),
        "取到模型名": sum(1 for v in vals if v and v != "unknown"),
        "样本": vals[:3],
        "request_options样本": opts_samples[:3],
    }


def _probe_usage(capture: Capture) -> dict[str, Any]:
    """Token 覆盖：只统计真实模型请求（有 model.requesting 的 response）

    没有 `model.requesting` 的 response 是 action loop 的直答合成事件
    （meta 里 `action_response_delivery=direct`），不是新的 LLM 调用，
    **不能算作 usage 缺失**。
    """
    from client.infra.agent_observability import extract_usage

    stream_by_response: dict[str, Any] = {}
    for payload in capture.raw_payloads.get("model.requesting", []):
        rid = str(payload.get("response_id") or "")
        request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
        options = request.get("request_options") if isinstance(request.get("request_options"), dict) else {}
        if rid:
            stream_by_response[rid] = options.get("stream")

    by_response: dict[str, dict[str, Any]] = {
        rid: {"usage": None, "est": None} for rid in stream_by_response
    }
    synthetic: set[str] = set()
    for event_type in ("model.meta", "model.status", "model.completed"):
        for payload in capture.raw_payloads.get(event_type, []):
            rid = str(payload.get("response_id") or "")
            if not rid:
                continue
            if rid not in by_response:
                synthetic.add(rid)
                continue
            slot = by_response[rid]
            usage = extract_usage(payload)
            if usage:
                slot["usage"] = usage
            summary = (payload.get("model_request_telemetry") or {}).get("usage_summary") or {}
            est = summary.get("estimated_lengths")
            if est and (est.get("input_chars") or est.get("output_chars")):
                slot["est"] = est
    real = sum(1 for v in by_response.values() if v["usage"])
    streaming_missing = sum(
        1 for rid, v in by_response.items()
        if stream_by_response.get(rid) is True and not v["usage"])
    return {
        "模型调用数": len(by_response),
        "有真实 usage": real,
        "缺失": len(by_response) - real,
        "流式缺失": streaming_missing,
        "合成响应数": len(synthetic),
        "明细": [
            {"response": rid[:8], "stream": stream_by_response.get(rid),
             "usage": v["usage"], "est": v["est"]}
            for rid, v in by_response.items()
        ],
    }


def _probe_tools(capture: Capture) -> dict[str, Any]:
    """工具：名称、成败、耗时（用未截断的原始 payload + 事件时间戳）"""
    started: dict[tuple[str, str, int], float] = {}
    results = []
    for ev in capture.raw_events:
        et = ev["event_type"]
        payload = ev["payload"]
        run = ev["run"] or {}
        ts = float(ev["ts"] or 0)
        if et == "action.started":
            name = str(payload.get("action_name") or "")
            key = (str(run.get("root_run_id") or ""), name,
                   int(payload.get("command_index") or 0))
            started[key] = ts
        elif et in ("action.completed", "action.failed"):
            name = str(payload.get("action_name") or "")
            key = (str(run.get("root_run_id") or ""), name,
                   int(payload.get("command_index")
                       or payload.get("record_index") or 0))
            begin = started.pop(key, None)
            record = payload.get("record") or {}
            results.append({
                "name": name,
                "success": record.get("success"),
                "status": record.get("status"),
                "duration_ms": None if begin is None else int(ts - begin),
                "has_command": "command" in payload
                               or any(e["event_type"] == "action.started"
                                      and (e["payload"].get("action_name") == name)
                                      for e in capture.raw_events),
            })
    return {
        "开始事件": sum(1 for e in capture.raw_events if e["event_type"] == "action.started"),
        "完成事件": sum(1 for e in capture.raw_events
                    if e["event_type"] in ("action.completed", "action.failed")),
        "明细": results,
    }


def _probe_trace(capture: Capture) -> dict[str, Any]:
    """trace 上下文是否被事件 hook 读到（由文件内容判断）"""
    # 正式模块的 JSONL 已关闭；这里用模块内部 state 判断
    from client.infra import agent_observability as obs

    return {
        "模块安装": obs.is_installed(),
        "采集统计": obs.stats(),
        "说明": "trace_id 是否写入事件由 agent_observability._write_event 负责；"
                "本探针关闭了它的 JSONL，改用 stats 与下方指标验证",
    }


def _probe_metrics(app) -> dict[str, Any]:
    """看板显示链路：分位与 token 端点是否返回数据"""
    client = app.test_client()
    out: dict[str, Any] = {}
    for metric in ("agent", "llm", "tool"):
        resp = client.get(f"/api/local/metrics/quantiles?metric={metric}")
        data = (resp.get_json() or {}).get("data") or {}
        out[metric] = {
            "status": resp.status_code,
            "count": data.get("count"),
            "p50": data.get("p50"),
            "p95": data.get("p95"),
            "groups": len(data.get("groups") or []),
            "note": data.get("note"),
        }
    token_resp = client.get("/api/local/metrics/tokens")
    token_data = (token_resp.get_json() or {}).get("data") or {}
    totals = token_data.get("totals") or {}
    out["tokens"] = {
        "status": token_resp.status_code,
        "total_input": totals.get("input_tokens"),
        "total_output": totals.get("output_tokens"),
        "models": [m.get("model") for m in (token_data.get("models") or [])][:5],
        "pricing_missing": totals.get("pricing_missing_models"),
        "note": token_data.get("note"),
    }
    # Prometheus 文本诊断：确认每个指标族是否真的出现
    text = client.get("/metrics").data.decode("utf-8", errors="replace")
    out["prometheus"] = {
        name: name in text
        for name in ("qtrader_agent_requests_total",
                     "qtrader_agent_request_duration_seconds_count",
                     "qtrader_agent_tool_calls_total",
                     "qtrader_agent_llm_calls_total",
                     "qtrader_llm_token_usage_total",
                     "qtrader_llm_latency_seconds_count",
                     "qtrader_llm_usage_missing_total",
                     "qtrader_tool_executions_total",
                     "qtrader_tool_execution_duration_seconds_count")
    }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent 可观测能力探针")
    parser.add_argument("--message", default="茅台现在多少钱")
    parser.add_argument("--usage-option", action="store_true",
                        help="给 requester 设置 stream_options.include_usage，验证流式 token")
    parser.add_argument("--no-module", action="store_true",
                        help="不驱动正式采集模块（只验证原始事件）")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    capture = Capture(OUT_DIR / f"observability_probe_{ts}.jsonl", not args.no_module)

    # ── 可选：流式 usage 实验（必须在 create_app 之前 patch，应用会预先初始化 agent）──
    if args.usage_option:
        import client.app.agent as agent_module

        original_get_agent = agent_module.get_agent

        def patched_get_agent():
            agent = original_get_agent()
            if agent is not None:
                agent.settings.set(
                    "plugins.ModelRequester.OpenAICompatible.request_options",
                    {"stream_options": {"include_usage": True}},
                )
            return agent

        agent_module.get_agent = patched_get_agent
        _patch_response_adapter()
        print("[probe] 已启用 stream_options.include_usage 实验", flush=True)

    # ── 创建 Flask app（会初始化 metrics / tracing，并预先初始化 agent）──
    from client.app.server import create_app

    app = create_app()
    exporter = _install_memory_tracer()

    # ── 安装事件 hook（正式模块 + 探针原始采集）──
    if not args.no_module:
        from client.infra import agent_observability as obs

        # 探针不落正式 JSONL，避免污染 client/logs
        obs._config = {"enabled": True, "jsonl": False, "dir": str(OUT_DIR),
                       "default_model": ""}
        print(f"[probe] 正式模块 install = {obs.install()}", flush=True)
        _patch_trace_context()

    from agently.base import event_center

    event_center.register_hook(capture.hook, event_types=None,
                               hook_name="observability_probe",
                               delivery_policy={"mode": "raw", "dispatch": "background"})

    # ── 不落用户会话 ──
    import client.app.chat_api as chat_api

    chat_api._save_session_messages = lambda sid, memo, msgs: None

    print(f"[probe] 发起对话: {args.message!r}", flush=True)
    started = time.monotonic()
    resp = app.test_client().post("/api/agent/chat-stream",
                                  json={"message": args.message, "session_id": ""},
                                  buffered=False)
    sse_types: list[str] = []
    final_text = ""
    sse_meta: dict[str, Any] = {}
    sse_done: dict[str, Any] = {}
    blocks = 0
    for raw in resp.response:
        blocks += 1
        if blocks > 200000:
            break
        block = raw.decode("utf-8", errors="replace")
        etype, data_raw = "", ""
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
            # 不 break：继续消费到流自然结束，才能验证端到端延迟指标的 finally 记录
    elapsed = time.monotonic() - started
    time.sleep(0.6)
    capture.close()

    # ── 结果 ──
    print(f"\n[SSE] HTTP={resp.status_code} 耗时={elapsed:.1f}s", flush=True)
    print(f"[SSE] meta={ {k: sse_meta.get(k) for k in ('session_id', 'is_new')} }", flush=True)
    print(f"[SSE] done={sse_done}", flush=True)
    print(f"[SSE] 最终文本 {len(final_text)} 字: {final_text[:120]!r}", flush=True)

    print("\n[事件计数]", flush=True)
    for et, count in capture.counts.most_common(12):
        print(f"  {et:<36} {count}", flush=True)

    model_name = _probe_model_name(capture)
    usage = _probe_usage(capture)
    tools = _probe_tools(capture)
    trace = _probe_trace(capture)
    metrics = _probe_metrics(app)

    print(f"\n[模型名] {model_name}", flush=True)
    print(f"[Token] 调用={usage['模型调用数']} 有usage={usage['有真实 usage']} "
          f"缺失={usage['缺失']}", flush=True)
    for item in usage["明细"]:
        print(f"  {item}", flush=True)
    print(f"[适配层 usage] {len(_ADAPTER_USAGES)} 条: {_ADAPTER_USAGES[:5]}", flush=True)
    print(f"[工具] 开始={tools['开始事件']} 完成={tools['完成事件']} 明细={tools['明细']}", flush=True)
    print(f"[trace] {trace['采集统计']}", flush=True)
    print(f"[指标显示] {json.dumps(metrics, ensure_ascii=False, indent=1)}", flush=True)

    if exporter is not None:
        spans = exporter.get_finished_spans()
        names = Counter(s.name for s in spans)
        print(f"\n[OTel] 完成 span {len(spans)} 个: {dict(names)}", flush=True)
        for span in spans[:6]:
            attrs = dict(span.attributes or {})
            print(f"  {span.name}: {attrs}", flush=True)

    # ── 结论矩阵 ──
    checks = {
        "模型名可取": model_name["取到模型名"] > 0,
        "非流式 token 可取": usage["有真实 usage"] > 0,
        "流式 token 可取": usage["缺失"] == 0,
        "工具事件可取": tools["完成事件"] > 0,
        "工具耗时可算": any(x.get("duration_ms") is not None for x in tools["明细"]),
        "trace 上下文可关联": trace["采集统计"].get("llm_calls", 0) > 0
                              or trace["采集统计"].get("tool_calls", 0) > 0,
        "LLM 指标有数": (metrics.get("llm") or {}).get("count", 0) > 0,
        "工具指标有数": (metrics.get("tool") or {}).get("count", 0) > 0,
        "Token 看板有数": (metrics.get("tokens") or {}).get("total_input") not in (None, 0),
        "OTel span 已产生": exporter is not None and len(exporter.get_finished_spans()) > 0,
        "对话级轮次可统计": bool(sse_done.get("stats")),
    }
    print("\n[结论矩阵]", flush=True)
    for name, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}", flush=True)

    # 同时落一份摘要，避免长输出被终端截断后无法复核
    summary_path = OUT_DIR / f"observability_probe_{ts}.summary.json"
    summary_path.write_text(json.dumps({
        "model_name": model_name,
        "usage": usage,
        "adapter_usages": _ADAPTER_USAGES,
        "tools": tools,
        "trace_stats": trace["采集统计"],
        "metrics": metrics,
        "checks": checks,
        "sse_done": sse_done,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n产物: {capture.out_path}\n摘要: {summary_path}", flush=True)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
