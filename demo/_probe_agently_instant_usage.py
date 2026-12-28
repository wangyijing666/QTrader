"""最小实验：Agently 的 instant 流式路径是否透出 usage

背景：supervisor 汇总阶段用 `execution.get_async_generator(type="instant")`，
实测该次调用没有 usage。本实验用最小 agent 复现，区分：

- 配置在 agent 创建**之前**注入时，请求体是否带 stream_options；
- instant 路径是否仍会发 `model.meta`，以及是否带 usage。

运行：
    .venv/Scripts/python.exe demo/_probe_agently_instant_usage.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    try:
        import agently.core.storage.Identity.Catalog as _catalog_module

        _catalog_module._fsync_directory = lambda path: None
    except Exception:
        pass


def _load_model_cfg() -> dict:
    import yaml

    cfg = yaml.safe_load((ROOT / "client" / "settings.yaml").read_text(encoding="utf-8")) or {}
    return cfg.get("model", {}) or {}


async def main() -> int:
    import agently
    from agently.base import event_center

    from client.services.llm_client import llm_session_id

    cfg = _load_model_cfg()
    events: list[dict] = []

    async def hook(event):
        et = event.event_type
        if et not in ("model.requesting", "model.meta", "model.completed",
                      "model.status", "model.failed"):
            return
        payload = event.payload or {}
        telemetry = payload.get("model_request_telemetry") or {}
        request = payload.get("request") or {}
        options = request.get("request_options") or {}
        events.append({
            "type": et,
            "model": options.get("model"),
            "stream": options.get("stream"),
            "stream_options": options.get("stream_options"),
            "usage": telemetry.get("usage"),
            "duration_ms": telemetry.get("duration_ms"),
        })

    event_center.register_hook(hook, event_types=None, hook_name="instant_probe",
                               delivery_policy={"mode": "raw", "dispatch": "background"})

    agent = agently.Agent()
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.base_url", cfg.get("base_url"))
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.api_key", cfg.get("api_key"))
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.model", cfg.get("model_name"))
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.stream", True)
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.request_options",
                       {"stream_options": {"include_usage": True}})
    agent.settings.set("plugins.ModelRequester.OpenAICompatible.client_options", {
        "trust_env": False,
        "headers": {"x-opencode-session": llm_session_id()},
    })
    agent.activate_model(cfg.get("provider", "openai"))

    execution = agent.create_execution()
    execution.input("只回复两个字：你好")
    text = ""
    async for item in execution.get_async_generator(type="instant"):
        data = item[1] if isinstance(item, tuple) and len(item) == 2 else item
        if getattr(data, "path", "") == "model.delta":
            text += str(getattr(data, "value", "") or "")

    await asyncio.sleep(0.5)
    print("[文本]", repr(text), flush=True)
    print("[事件]", json.dumps(events, ensure_ascii=False, indent=1), flush=True)
    requesting = [e for e in events if e["type"] == "model.requesting"]
    metas = [e for e in events if e["type"] == "model.meta"]
    has_stream_options = any((e.get("stream_options") or {}).get("include_usage")
                             for e in requesting)
    has_usage = any(e.get("usage") for e in metas)
    print(f"\n[结论] stream_options 进入请求={has_stream_options} "
          f"instant 路径有 usage={has_usage}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
