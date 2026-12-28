"""真实 LLM 冒烟：验证技能渐进式加载后交易计划流程仍被正确注入+调用（spec 48）

用法: python demo/smoke_skill_injection.py
前置: Flask 后端已启动（读 5858）
"""
import json
import re
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:5858"
URL = f"{BASE}/api/agent/chat-stream"


def ask(message: str, timeout: int = 240) -> dict:
    """发一条消息，解析 SSE 事件

    真实事件形状（chat_api 手写工具循环）：
      {"session_id","title","is_new"}            会话元信息
      {"stage","detail"}                         进度
      {"name","args","round","label","steps"}    工具调用开始
      {"name","ok","summary","duration_ms"}      工具结果
      {"content"}                                正文增量
      {"reason","stats"}                         结束
    """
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
            except Exception:
                continue
            if "content" in ev:
                text_parts.append(str(ev["content"]))
            elif "args" in ev and "name" in ev:
                calls.append(str(ev["name"]))
            elif "ok" in ev and "name" in ev:
                results.append({"name": ev.get("name"), "ok": ev.get("ok"),
                                "summary": str(ev.get("summary"))[:200]})
    return {
        "elapsed": round(time.time() - t0, 1),
        "calls": calls,
        "results": results,
        "text": "".join(text_parts)[:200],
    }


def main() -> int:
    cases = [
        ("数据问句（应命中 charles-data）", "贵州茅台现在股价多少？只回答价格，不要展开。",
         {"fin_base_stock_indicator_query"}),
        ("交易计划（应命中 trade-plan，且只调 generate_trade_plan）",
         "帮我生成交易计划", {"generate_trade_plan"}),
    ]
    failed = 0
    for label, msg, allowed in cases:
        print(f"\n=== {label} ===\n  问：{msg}")
        try:
            r = ask(msg)
        except Exception as e:  # noqa: BLE001
            print(f"  [ERR] {e}")
            failed += 1
            continue
        print(f"  耗时 {r['elapsed']}s | 工具调用: {r['calls']}")
        for res in r["results"]:
            print(f"    → {res['name']} ok={res['ok']} {res['summary'][:120]}")
        print(f"  回复片段: {r['text'][:120]!r}")

        extra = [c for c in r["calls"] if c not in allowed]
        if extra:
            print(f"  [FAIL] 调用了预期外的工具: {extra}")
            failed += 1
        elif not r["calls"]:
            print("  [WARN] 未调用任何工具（可能模型直接作答）")
        else:
            print(f"  [OK] 工具序列符合技能约定: {r['calls']}")
    print(f"\n结果：{'全部通过' if failed == 0 else f'{failed} 项失败'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
