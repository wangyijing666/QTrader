"""探针：复现「真实对话路径里 MCP 调用失败，而顺序调用成功」的上下文差异

背景：`demo/_verify_mcp_live.py` 顺序调用 MCP 工具**成功**；但在真实对话里
（Agently 路径，日志线程名 `AgentlyStageBlocking_0`）失败，只留下
`[MCP] tavily.tavily_search 调用失败: unhandled errors in a TaskGroup (1 sub-exception)`。

本探针在同一进程内依次用几种**调用上下文**调同一个 MCP 工具，定位差异：
  A. 主线程直接调（= 已验证成功的那种）
  B. 普通子线程调
  C. **子线程里已有运行中的 asyncio 事件循环**（贴近 Agently-Stage 的阻塞桥形态）
  D. 在事件循环内通过 `run_in_executor` 调

每种都打印结果与完整 traceback（`mcp_client` 已改成 `exc_info=True`，不再吞子异常）。

用法：
    $env:TAVILY_API_KEY = [Environment]::GetEnvironmentVariable('TAVILY_API_KEY','User')
    .venv/Scripts/python.exe demo/_probe_mcp_from_thread.py
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(levelname)s %(name)s | %(message)s")

from client.services.mcp_client import load_mcp_config  # noqa: E402

if not load_mcp_config().get("enabled"):
    print("mcp.enabled=false，请先打开开关")
    sys.exit(3)

from client.tools import manager  # noqa: E402

TOOL = "mcp_tavily_tavily_search"
ARGS = {"query": "贵州茅台 最新公告", "max_results": 2}


def _call(label: str) -> None:
    print(f"\n===== {label}（线程 {threading.current_thread().name}）=====")
    try:
        r = manager.call(TOOL, **ARGS)
        ok = r.get("ok") if isinstance(r, dict) else None
        print(f"  → ok={ok}")
        if not ok:
            print(f"  → error={str(r.get('error'))[:300] if isinstance(r, dict) else r}")
    except BaseException:  # noqa: BLE001
        print("  → 抛异常：")
        traceback.print_exc()


# ── A. 主线程 ──
_call("A. 主线程直接调")

# ── B. 普通子线程 ──
t = threading.Thread(target=_call, args=("B. 普通子线程",), name="plain-worker")
t.start()
t.join(120)

# ── C. 子线程内已有运行中的事件循环 ──
print("\n===== C. 子线程内运行中的事件循环里调（贴近 Agently-Stage）=====")


def _thread_with_loop() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def _main() -> None:
        # 在"已有一个运行中 loop"的线程里，用同步方式调用（会阻塞该 loop）
        print(f"  loop.is_running()={loop.is_running()}"
              f"  线程={threading.current_thread().name}")
        await asyncio.sleep(0)          # 确认循环确实在跑
        try:
            r = manager.call(TOOL, **ARGS)
            ok = r.get("ok") if isinstance(r, dict) else None
            print(f"  → ok={ok}")
            if not ok:
                print(f"  → error={str(r.get('error'))[:300] if isinstance(r, dict) else r}")
        except BaseException:  # noqa: BLE001
            print("  → 抛异常：")
            traceback.print_exc()

    try:
        loop.run_until_complete(_main())
    finally:
        loop.close()


t2 = threading.Thread(target=_thread_with_loop, name="loop-worker")
t2.start()
t2.join(120)

# ── D. 通过 run_in_executor 调 ──
print("\n===== D. 事件循环内 run_in_executor 调 =====")


async def _via_executor() -> None:
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(None, lambda: manager.call(TOOL, **ARGS))
        ok = r.get("ok") if isinstance(r, dict) else None
        print(f"  → ok={ok}")
        if not ok:
            print(f"  → error={str(r.get('error'))[:300] if isinstance(r, dict) else r}")
    except BaseException:  # noqa: BLE001
        print("  → 抛异常：")
        traceback.print_exc()


asyncio.run(_via_executor())

print("\n（探针结束）")
