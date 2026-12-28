"""真实 LLM 冒烟：验证 spec 62 新增的 4 个诊断工具能被模型正确选中并调用

用法: python demo/smoke_recent_tools.py
前置: Flask 后端已启动（读 5858），且**已加载 spec 62 代码**（改完 Python 必须重启后端，
     否则注册表里没有这 5 个工具——Python 不热重载）

断言口径：每个问句**必须**命中指定工具（这是本次改动的真正验收点：工具进得了模型
的可选集合、且描述足以让模型选对）；允许模型顺手调用别的只读工具，但**不允许一个
新工具都没调**（那就说明描述没起作用）。
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:5858"
URL = f"{BASE}/api/agent/chat-stream"


def ask(message: str, timeout: int = 240) -> dict:
    """发一条消息，解析 SSE 事件（事件形状同 chat_api 手写工具循环）"""
    body = json.dumps({"message": message, "session_id": ""}).encode()
    req = urllib.request.Request(URL, data=body,
                                 headers={"Content-Type": "application/json"})
    calls: list[str] = []
    results: list[dict] = []
    text_parts: list[str] = []
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                ev = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            if "content" in ev:
                text_parts.append(str(ev["content"]))
            elif "args" in ev and "name" in ev:
                calls.append(str(ev["name"]))
            elif "ok" in ev and "name" in ev:
                results.append({"name": ev.get("name"), "ok": ev.get("ok"),
                                "summary": str(ev.get("summary"))[:200]})
    return {"elapsed": round(time.time() - t0, 1), "calls": calls,
            "results": results, "text": "".join(text_parts)[:200]}


def main() -> int:
    cases = [
        ("数据体检（spec 46/47）", "今天有数据漏采吗？只回答结论，不要展开。", "get_data_health"),
        ("系统体检（spec 53/50）", "系统现在正常吗？只回答结论，不要展开。", "get_system_health"),
        ("新闻情绪（spec 56）", "贵州茅台最近的消息面怎么样？只回答结论，不要展开。", "get_news_sentiment"),
        ("盘前晨报（spec 54）", "今天盘前有什么值得看的？只回答要点，不要展开。", "get_morning_brief"),
    ]
    failed = 0
    for label, msg, expected in cases:
        print(f"\n=== {label} ===\n  问：{msg}")
        try:
            r = ask(msg)
        except Exception as e:  # noqa: BLE001
            print(f"  [ERR] {e}")
            failed += 1
            continue
        print(f"  耗时 {r['elapsed']}s | 工具调用: {r['calls']}")
        for res in r["results"]:
            print(f"    → {res['name']} ok={res['ok']} {res['summary'][:130]}")
        print(f"  回复片段: {r['text'][:140]!r}")
        if expected in r["calls"]:
            print(f"  [OK] 命中了 {expected}")
        else:
            print(f"  [FAIL] 未命中 {expected}（实际 {r['calls'] or '无工具调用'}）")
            failed += 1
    print(f"\n结果：{'全部通过' if failed == 0 else f'{failed} 项失败'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
