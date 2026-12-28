"""
TriggerFlow 交易计划生成 Demo（22-持仓操作计划重构）

目标：验证 Agently TriggerFlow 编排「AI 对话内确定性工具调用链 + 人工确认门 +
可修改后落库」的最小闭环。

图（显式信号驱动，每个 chunk 由 emit 信号触发，确定性串行）：
    start ──POSITIONS_READY──▶ load_market ──MARKET_READY──▶ build_preview
        └────ABORT────▶ terminate
    build_preview ──PREVIEW_READY──▶ request_confirm
    request_confirm ──(pause_for 暂停)──[用户确认/修改]──▶ APPROVED ──▶ persist
    persist ──PERSISTED──▶ report

要点：
    - 工具调用顺序写死在信号图里（确定性），不依赖 LLM 临场选择
    - 数据/LLM/存储经 runtime_resources 注入，chunk 不捕获闭包，可单测
    - 人工确认用 async_pause_for 停住执行；确认载荷由 async_continue_with 以
      resume_to={"event": ...} 事件信号传回，persist 使用用户"修改过"的 JSON
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any

from agently import TriggerFlow

# Windows 兼容补丁：agently 的目录 fsync 在 Windows 上 os.open(目录) 必然抛
# PermissionError（Linux-only 特性）。目录 fsync 仅防目录项元数据丢失，NTFS 由
# 系统持久化保证，跳过无损。正式接入若需跨平台记录存储，另行配置 backend。
if sys.platform == "win32":
    import agently.core.storage.Identity.Catalog as _catalog_module

    def _fsync_directory_win_safe(path) -> None:
        return None

    _catalog_module._fsync_directory = _fsync_directory_win_safe

# ── 依赖注入（demo 用确定性 fake；正式实现注入真实数据源 / LLM / MySQL） ──

class FakePositions:
    def load(self) -> list[dict]:
        return [{
            "stock_code": "600519.SH", "stock_name": "贵州茅台",
            "volume": 100, "avg_price": 1800.0, "last_price": 1850.0,
            "market_value": 185000.0, "profit_ratio": 2.78,
            "weight_pct": 15.0,
        }]


class FakeMarket:
    def get_env(self) -> dict:
        return {"label": "趋势市", "trending_ratio": 0.7, "avg_adx": 28.5}

    def get_quote(self, code: str) -> dict:
        return {"code": code, "price": 1850.0, "change_pct": 0.8}

    def get_kline(self, code: str, count: int = 60) -> dict:
        return {"code": code, "count": count, "close": [1800.0] * count}


class FakeLLM:
    def generate(self, system: str, user: str) -> dict:
        # 确定性输出结构化建议；正式实现替换为真实 LLM（复用 trade_plan 的 prompt）
        return {
            "action": "hold", "confidence": 70,
            "reason": "趋势市，暂持观望", "risk": "回调风险",
            "plan": {
                "target_weight": "15%",
                "take_profit": [{"condition": "浮盈 +8%", "action": "减半仓"}],
                "stop_loss": [{"condition": "浮亏 -8%", "action": "全清"}],
            },
        }


class MemStore:
    """demo 内存落库；正式实现替换为 trade_plan.save_plan → MySQL trade_plan 表"""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def save(self, plan: dict) -> None:
        self.rows.append(plan)


# ── TriggerFlow chunk（每个 stage 一个异步 handler，信号驱动） ──

async def start(data) -> None:
    """入口：获取真实持仓，作为计划种子数据"""
    positions = data.require_resource("positions").load()
    await data.async_set_state("positions", positions)
    if not positions:
        data.emit_nowait("ABORT", {"reason": "当前无持仓，无法生成计划"})
        return
    print(f"[start] 持仓 {len(positions)} 只，选取 {positions[0]['stock_code']}")
    data.emit_nowait("POSITIONS_READY", positions[0]["stock_code"])


async def terminate(data) -> None:
    """终止分支：空持仓"""
    print(f"[terminate] {data.input.get('reason')}")
    await data.async_set_state("aborted", True)


async def load_market(data) -> None:
    """确定性顺序采集大盘环境 + 实时行情 + 60 日 K 线"""
    code = data.input
    market = data.require_resource("market")
    env = market.get_env()
    quote = market.get_quote(code)
    kline = market.get_kline(code, count=60)
    await data.async_set_state("market_bundle", {
        "code": code, "env": env, "quote": quote, "kline": kline,
    })
    print(f"[load_market] {code} 环境={env['label']} 现价={quote['price']} K线60日")
    data.emit_nowait("MARKET_READY", code)


async def build_preview(data) -> None:
    """LLM 生成结构化建议预览（不落库）"""
    llm = data.require_resource("llm")
    pos = data.get_state("positions")[0]
    bundle = data.get_state("market_bundle")
    user_prompt = (
        f"【持仓】{pos['stock_name']}({pos['stock_code']}) 数量{pos['volume']}股"
        f" 成本{pos['avg_price']} 现价{pos['last_price']} 盈亏{pos['profit_ratio']}%\n"
        f"【大盘环境】{bundle['env']['label']}"
    )
    preview = llm.generate(
        "你是 A 股持仓操作顾问，输出结构化建议 JSON。", user_prompt,
    )
    await data.async_set_state("preview", preview)
    print(f"[build_preview] 预览已生成 action={preview['action']} "
          f"confidence={preview['confidence']}")
    data.emit_nowait("PREVIEW_READY", data.input)


async def request_confirm(data) -> None:
    """人工确认门：停住执行，等用户在对话中确认/修改"""
    preview = data.get_state("preview")
    print("[request_confirm] 暂停执行，等待用户确认/修改")
    await data.async_pause_for(
        type="approval",
        channel_id="trade-plan-confirm",
        payload={  # 预览载荷：前端据此渲染"确认写入 / 修改 / 取消"
            "stock_code": data.get_state("market_bundle")["code"],
            "preview": preview,
            "hint": "如不满意请携带修改后的 plan 恢复，再落库",
        },
        resume_to={"event": "APPROVED"},  # 恢复时以确认载荷作为 APPROVED 事件发出
    )
    # pause 后本 chunk 挂起，流程由 resume 的 APPROVED 信号继续，不会走到这里


async def persist(data) -> None:
    """落库：使用用户确认/修改后的载荷（data.input = APPROVED 事件载荷）

    status=cancelled 时不落库；确认/修改后落库，MySQL 幂等 upsert（demo 用内存）。
    """
    store = data.require_resource("store")
    confirmed = data.input if isinstance(data.input, dict) else {}
    if confirmed.get("status") == "cancelled":
        await data.async_set_state("cancelled", True)
        print("[persist] 用户取消，未落库")
        data.emit_nowait("CANCELLED", {"stock_code": data.get_state("market_bundle")["code"]})
        return
    plan = confirmed.get("preview_edited") or confirmed.get("preview") or {}
    row = {
        "stock_code": data.get_state("market_bundle")["code"],
        **plan,
        "status": confirmed.get("status", "confirmed"),
    }
    store.save(row)
    await data.async_set_state("saved_plan", row)
    print(f"[persist] 落库 {row['stock_code']} action={row.get('action')} "
          f"status={row.get('status')}")
    data.emit_nowait("PERSISTED", row)


async def report(data) -> None:
    """汇总回显已落库结果"""
    print(f"[report] 交易计划已生成并落库: {data.input['stock_code']} "
          f"action={data.input['action']} confidence={data.input['confidence']}")


async def report_cancel(data) -> None:
    """回显用户取消"""
    print(f"[report] 已取消，未生成:{data.input['stock_code']}")


def build_flow() -> TriggerFlow:
    flow = TriggerFlow(name="trade-plan-generator")
    flow.to(start)
    flow.when("POSITIONS_READY").to(load_market)
    flow.when("ABORT").to(terminate)
    flow.when("MARKET_READY").to(build_preview)
    flow.when("PREVIEW_READY").to(request_confirm)
    flow.when("APPROVED").to(persist)
    flow.when("PERSISTED").to(report)
    flow.when("CANCELLED").to(report_cancel)
    return flow


# ── 运行入口 ──

def _pick(obj: Any, *keys: str, default: Any = None) -> Any:
    """同时兼容 interrupt 对象属性与 dict 两种形态"""
    for k in keys:
        v = getattr(obj, k, None)
        if v is None and isinstance(obj, dict):
            v = obj.get(k)
        if v is not None:
            return v
    return default


async def run_demo(interactive: bool) -> None:
    flow = build_flow()
    store = MemStore()

    # flow 级注入稳定依赖（数据源/LLM/存储）
    flow.set_runtime_resource("positions", FakePositions())
    flow.set_runtime_resource("market", FakeMarket())
    flow.set_runtime_resource("llm", FakeLLM())
    flow.set_runtime_resource("store", store)

    execution = flow.create_execution(auto_close=False)
    task = asyncio.create_task(execution.async_start(
        {"trigger": "generate", "stock_code": "600519.SH"},
    ))

    # 等待执行走到确认门（轮询挂起中断）
    pending: list[Any] = []
    for _ in range(200):
        await asyncio.sleep(0.1)
        pending = execution.get_pending_interrupts()
        if pending:
            break

    if not pending:
        print("[demo] 未在确认门处停下，执行可能已结束")
        if task.done():
            print("[demo] async_start 异常:", task.exception() if task.exception() else "（无异常）")
        else:
            task.cancel()
        await execution.async_close()
        return

    # get_pending_interrupts() 以 dict（interrupt_id -> 记录）返回，统一转列表
    items: list[Any] = list(pending.values()) if isinstance(pending, dict) else list(pending)
    interrupt = items[0]
    iid = _pick(interrupt, "id", "interrupt_id")
    payload = _pick(interrupt, "payload") or {}
    preview = payload.get("preview", {}) if isinstance(payload, dict) else {}
    print("\n=== 用户确认门 ===")
    print(f"pending interrupt id={iid} type={_pick(interrupt, 'type')}")
    print(f"预览: action={preview.get('action')} "
          f"confidence={preview.get('confidence')} reason={preview.get('reason')}")

    if interactive:
        cmd = input("输入 [c]确认并落库 / [m]修改后落库 / [x]取消: ").strip().lower()
    else:
        cmd = "m"

    if cmd == "x":
        print("[demo] 用户取消，未落库")
        await execution.async_continue_with(
            iid, value={"status": "cancelled"}, actor="user")
    elif cmd == "m":
        # 演示"不满意可修改再落库"：hold → reduce + 下调 confidence，并调整止盈计划
        edited = {**preview, "action": "reduce", "confidence": 55,
                  "reason": "大盘转弱，逢高减仓",
                  "plan": {
                      "target_weight": "8%",
                      "take_profit": [{"condition": "浮盈 +5%", "action": "减半仓"}],
                      "stop_loss": [{"condition": "浮亏 -6%", "action": "全清"}],
                  }}
        print("[demo] 用户修改: action=reduce confidence=55")
        await execution.async_continue_with(
            iid, value={"status": "confirmed", "preview_edited": edited},
            actor="user",
        )
    else:
        print("[demo] 用户确认原样落库")
        await execution.async_continue_with(
            iid, value={"status": "confirmed", "preview": preview},
            actor="user",
        )

    # 等执行完成并关闭
    try:
        await asyncio.wait_for(task, timeout=10)
    except asyncio.TimeoutError:
        print("[demo] 恢复后执行超时")
    snapshot = await execution.async_close()
    print("\n=== 最终状态 ===")
    meta = execution.result.get_meta()
    print(f"execution_id={meta.get('execution_id')} status={meta.get('status')}")
    print(f"已落库记录({len(store.rows)}): {store.rows}")


if __name__ == "__main__":
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(run_demo(interactive="--interactive" in sys.argv))