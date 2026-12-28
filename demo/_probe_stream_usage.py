"""流式 usage 最小对照探针（不经过 Agently，只验证网关能力）

问题：OpenAI 兼容网关在流式响应里是否返回 usage？
- 对照组：普通 stream=True
- 实验组：stream=True + stream_options.include_usage=True

运行：
    .venv/Scripts/python.exe demo/_probe_stream_usage.py

成本：两条「你好」级别的请求，token 极少。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_model_cfg() -> dict:
    import yaml

    cfg = yaml.safe_load((ROOT / "client" / "settings.yaml").read_text(encoding="utf-8")) or {}
    return cfg.get("model", {}) or {}


def _run(include_usage: bool) -> dict:
    import httpx

    from client.services.llm_client import llm_session_id

    cfg = _load_model_cfg()
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    url = f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.get('api_key', '')}",
        "Content-Type": "application/json",
        "x-opencode-session": llm_session_id(),
    }
    body = {
        "model": cfg.get("model_name", ""),
        "messages": [{"role": "user", "content": "只回复两个字：你好"}],
        "stream": True,
        "max_tokens": 16,
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}

    chunks = 0
    usage = None
    last_chunk = None
    with httpx.Client(timeout=60, trust_env=False) as client:
        with client.stream("POST", url, headers=headers, json=body) as resp:
            if resp.status_code >= 400:
                return {"status": resp.status_code, "error": resp.read().decode("utf-8", "replace")[:500]}
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw)
                except Exception:
                    continue
                chunks += 1
                last_chunk = chunk
                if chunk.get("usage"):
                    usage = chunk["usage"]
    return {
        "status": 200,
        "include_usage": include_usage,
        "chunks": chunks,
        "usage": usage,
        "last_chunk_keys": sorted(last_chunk.keys()) if last_chunk else [],
        "last_chunk_usage": (last_chunk or {}).get("usage"),
    }


def main() -> int:
    baseline = _run(include_usage=False)
    experiment = _run(include_usage=True)
    print("[对照组]", json.dumps(baseline, ensure_ascii=False), flush=True)
    print("[实验组]", json.dumps(experiment, ensure_ascii=False), flush=True)

    ok_baseline = baseline.get("usage") is not None
    ok_experiment = experiment.get("usage") is not None
    print("\n[结论]", flush=True)
    print(f"  不传 stream_options 时有 usage: {ok_baseline}", flush=True)
    print(f"  传 include_usage 时有 usage: {ok_experiment}", flush=True)
    if ok_experiment:
        print("  → 网关支持流式 usage，正式采集可在请求参数里开启", flush=True)
    else:
        print("  → 网关不支持流式 usage，只能按 usage_missing + 字符估算处理", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
