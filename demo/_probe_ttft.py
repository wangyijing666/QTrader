"""TTFT 事件时序探针（只读）

确认 Agently 的 `model.requesting` 与首个 `model.streaming` 之间能否算出
首 token 延迟（TTFT），以及事件里能否拿到 response_id。

运行：
    .venv/Scripts/python.exe demo/_probe_ttft.py
"""
from __future__ import annotations

import json
import sys
import time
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


def main() -> int:
    from agently.base import event_center

    requests: dict[str, float] = {}
    first_delta: dict[str, float] = {}
    stream_samples: list[dict] = []
    lock = __import__("threading").Lock()

    async def hook(event):
        et = event.event_type
        if et not in ("model.requesting", "model.streaming"):
            return
        run = getattr(event, "run", None)
        payload = event.payload if isinstance(event.payload, dict) else {}
        rid = str(getattr(run, "response_id", None) or payload.get("response_id") or "")
        ts = float(getattr(event, "timestamp", 0) or 0)
        with lock:
            if et == "model.requesting":
                requests.setdefault(rid, ts)
            else:
                if len(stream_samples) < 3:
                    stream_samples.append({
                        "response_id": rid,
                        "payload_keys": sorted(payload.keys()),
                        "run_kind": getattr(run, "run_kind", None),
                        "ts": ts,
                    })
                first_delta.setdefault(rid, ts)

    event_center.register_hook(hook, event_types=None, hook_name="ttft_probe",
                               delivery_policy={"mode": "raw", "dispatch": "background"})

    import client.app.chat_api as chat_api
    chat_api._save_session_messages = lambda sid, memo, msgs: None

    from client.app.server import create_app
    app = create_app()
    print("[probe] 发起短对话…", flush=True)
    started = time.time()
    resp = app.test_client().post(
        "/api/agent/chat-stream",
        json={"message": "只回复两个字：你好", "session_id": ""},
        buffered=False,
    )
    for _ in resp.response:
        pass
    time.sleep(0.8)

    print(f"[probe] 完成，耗时 {time.time()-started:.1f}s", flush=True)
    print("[stream 样本]", json.dumps(stream_samples, ensure_ascii=False, indent=1), flush=True)
    print("[TTFT]", flush=True)
    for rid, req_ts in requests.items():
        delta_ts = first_delta.get(rid)
        if delta_ts is None:
            print(f"  response={rid[:8]} 无 streaming 事件", flush=True)
        else:
            print(f"  response={rid[:8]} TTFT={(delta_ts - req_ts) / 1000.0:.3f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
