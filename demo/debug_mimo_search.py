"""调试 opencode zen/go 的 MiMo-V2.5 联网搜索参数（实验性，验证后删除）

逐个测试 OpenAI 兼容 /v1/chat/completions 与 Anthropic /v1/messages 的联网参数组合，
判断标准：用"必须联网才能回答"的实时问题（2026-08-06 上证指数收盘点位），
响应给出具体点位且非"未联网"即视为联网成功。

运行:
    .venv/Scripts/python.exe demo/debug_mimo_search.py
"""
import sys
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

with open(ROOT / "client" / "settings.yaml", encoding="utf-8") as f:
    cfg = yaml.safe_load(f) or {}
m = cfg.get("catalyst_model") or {}
TOKEN = m.get("api_key", "")
BASE = (m.get("base_url") or "https://opencode.ai/zen/go/v1").rstrip("/")
MODEL = m.get("model_name", "mimo-v2.5")

Q = ("请联网搜索并回答：2026年8月6日（今天）中国上证指数收盘点位是多少？"
     "如果已联网请给出具体点位和日期及来源；如果无法联网请明确说未联网。")

TIMEOUT = 40  # 联网 server tool 可能挂起，超时即记为不可用


def _fmt(content: str) -> str:
    """判断是否联网成功：给出具体点位 vs 明确未联网"""
    c = content[:160].replace("\n", " ")
    if "未联网" in content or "无法" in content and "点位" not in content:
        tag = "未联网"
    elif "点" in content and any(ch.isdigit() for ch in content):
        tag = "可能联网"
    else:
        tag = "?"
    return f"[{tag}] {c}"


def test_openai(label: str, extra: dict) -> None:
    body = {"model": MODEL, "max_tokens": 200, "messages": [{"role": "user", "content": Q}]}
    body.update(extra)
    try:
        with httpx.Client(http2=False, trust_env=False, timeout=TIMEOUT) as c:
            r = c.post(f"{BASE}/chat/completions", json=body,
                       headers={"Authorization": f"Bearer {TOKEN}", "content-type": "application/json"})
        d = r.json()
        if r.status_code == 200 and "choices" in d:
            content = d["choices"][0]["message"].get("content") or ""
            print(f"  [OpenAI] {label}: HTTP 200 | {_fmt(content)}")
        else:
            print(f"  [OpenAI] {label}: HTTP {r.status_code} | {str(d)[:160]}")
    except httpx.TimeoutException:
        print(f"  [OpenAI] {label}: 超时({TIMEOUT}s)，疑似挂起")
    except Exception as e:
        print(f"  [OpenAI] {label}: 异常 {type(e).__name__} {str(e)[:120]}")


def test_anthropic(label: str, extra: dict) -> None:
    body = {"model": MODEL, "max_tokens": 200, "messages": [{"role": "user", "content": Q}]}
    body.update(extra)
    try:
        with httpx.Client(http2=False, trust_env=False, timeout=TIMEOUT) as c:
            r = c.post(f"{BASE}/messages", json=body,
                       headers={"x-api-key": TOKEN, "anthropic-version": "2023-06-01",
                                "content-type": "application/json"})
        d = r.json()
        if r.status_code == 200:
            text = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
            print(f"  [Anth] {label}: HTTP 200 | {_fmt(text)}")
        else:
            print(f"  [Anth] {label}: HTTP {r.status_code} | {str(d)[:160]}")
    except httpx.TimeoutException:
        print(f"  [Anth] {label}: 超时({TIMEOUT}s)，疑似挂起")
    except Exception as e:
        print(f"  [Anth] {label}: 异常 {type(e).__name__} {str(e)[:120]}")


def main() -> None:
    print(f"端点: {BASE}  模型: {MODEL}\n")

    print("== OpenAI 兼容 /chat/completions ==")
    test_openai("基线(无联网参数)", {})
    test_openai("web_search_options.enabled", {"web_search_options": {"enabled": True}})
    test_openai("enable_search", {"enable_search": True, "search_options": {"forced_search": True}})
    test_openai("tools.web_search + webSearchEnabled", {"tools": [{"type": "web_search"}], "webSearchEnabled": True})
    test_openai("tools.web_search + web_search_enabled", {"tools": [{"type": "web_search"}], "web_search_enabled": True})
    test_openai("webSearchEnabled(无tools)", {"webSearchEnabled": True})
    test_openai("web_search_enabled(无tools)", {"web_search_enabled": True})
    test_openai("tools[web_search] 带 max_results", {"tools": [{"type": "web_search", "max_results": 3}], "webSearchEnabled": True})

    print("\n== Anthropic 兼容 /messages ==")
    test_anthropic("web_search_20250305 tool", {"tools": [{"type": "web_search_20250305", "name": "web_search"}]})
    test_anthropic("web_search_20250305 仅type", {"tools": [{"type": "web_search_20250305"}]})


if __name__ == "__main__":
    main()
