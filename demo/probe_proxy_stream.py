"""对照实验：本地代理对 stream=True/False 的兼容性

结论用于决定 ActionRuntime 集成时是否需要调整 OpenAICompatible 配置。
"""
import httpx
import json

BASE = "http://127.0.0.1:15721"
URL = f"{BASE}/chat/completions"
KEY = "PROXY_MANAGED"
BODY = {
    "model": "deepseek-v4-flash",
    "messages": [{"role": "user", "content": "用一句话回答：1+1=?"}],
    "max_tokens": 50,
    "stream": False,
}


def main():
    # 1. stream=False（手动循环现行方式）
    try:
        r = httpx.post(URL, json=BODY, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {KEY}"}, timeout=60)
        print(f"[stream=False] HTTP {r.status_code}")
        if r.status_code == 200:
            content = r.json()["choices"][0]["message"]["content"]
            print(f"  content: {content[:50]!r}")
        else:
            print(f"  body: {r.text[:200]}")
    except Exception as e:
        print(f"[stream=False] EXC: {type(e).__name__}: {e}")

    # 2. stream=True（Agently 默认）
    try:
        body2 = dict(BODY, stream=True)
        with httpx.stream("POST", URL, json=body2, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {KEY}"}, timeout=60) as r:
            print(f"[stream=True] HTTP {r.status_code}")
            if r.status_code == 200:
                chunks = []
                for line in r.iter_lines():
                    if line.startswith("data: ") and line != "data: [DONE]":
                        try:
                            d = json.loads(line[6:])
                            c = d.get("choices", [{}])[0].get("delta", {}).get("content", "")
                            if c:
                                chunks.append(c)
                        except Exception:
                            pass
                print(f"  text: {''.join(chunks)[:50]!r}")
            else:
                print(f"  body: {r.read()[:200]!r}")
    except Exception as e:
        print(f"[stream=True] EXC: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()