"""联网搜索 Action 工具集（spec 88 §2.6）

三级降级链（顺序写死；2026-10-19 调整过顺序并给二级补超时）：

    一级 Tavily MCP（仅已登记的 Tavily 搜索工具；独立通道，通常最快）
      → 二级 Agently 内建联网（Agently `Search`；硬超时 10s）
      → 三级 ddgs 短超时兜底（硬超时 5s）

**顺序调整的理由**：原顺序把 Agently 内建放一级，但它的 `backend="auto"`
底层仍是 ddgs 的多引擎串行（yahoo / brave / duckduckgo / google / startpage /
mojeek），网络不通时逐引擎超时叠加（实测单引擎 ~21s、六引擎累计 3 分 14 秒），
把整个角色拖到 180s 上限；而它与三级 ddgs **同源**，一级失败时三级几乎必然
也失败。Tavily MCP 是独立通道，实测 2s 内返回。故把它提前，并给同源的
Agently 加硬超时，避免再次出现"时间全花在重试上"。

**开关唯一**：`mcp.enabled`（经 `mcp_chain_enabled()` 读取）。
默认关闭 → **跳过一级、只跑内建**；开启 → 三级全开。
回退 = 把开关置回 `false`。

同步↔异步：内建级的调用形态仍是 `await __SEARCH_INSTANCE.search(...)`，
但驱动方式改为 spec 88 §2.4 的桥接（独占后台事件循环），
**调用线程内不再出现 asyncio 的 run 入口**（那会与既有事件循环打架）。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import json
import logging
import os
import threading
import time
from typing import Annotated, Any, Callable

import httpx
from agently.builtins.actions import Search

from client.tools.deps import as_int, as_str

logger = logging.getLogger(__name__)

__SEARCH_INSTANCE = Search(backend="auto")

# 三级入口（模块级可替换）：None → 惰性 import 真实 ddgs；
# 测试注入 fake，保证单测不打外网。
__DDGS_SEARCH__: Callable[[str, int], list[dict]] | None = None

DDGS_TIMEOUT = 5

# 内建联网（Agently Search）的硬超时：其 `backend="auto"` 底层是 ddgs 的
# 多引擎串行，网络不通时逐引擎超时叠加（实测 6 引擎累计 3 分 14 秒），
# 必须设围栏——超时即降级到下一级，而不是把整个角色拖到超时上限。
AGENTLY_TIMEOUT = 10

# ══ 同质搜索去重（2026-10-19）═══════════════════════════════════════
# 模型在「搜不到满意答案」时会反复重试；同一 query 在窗口内直接复用上次结果，
# 消除完全重复的检索开销。**只去重，不改变单次结果语义**（返回体形状不变）。
#
# 实测背景：一次对话里模型连调 web_search 十余次、撞满 120s 直答超时仍不收敛。

DEDUP_TTL = 60.0          # 秒：窗口内同 query（且同 max_results）复用上次结果
DEDUP_MAX_ENTRIES = 64    # 条目上限，防止无界增长

_dedup_store: dict[str, tuple[float, dict]] = {}
_dedup_lock = threading.Lock()


def _dedup_key(query: str, max_results: int) -> str:
    return f"{max_results}\x00{query}"


def _dedup_get(key: str) -> dict | None:
    now = time.monotonic()
    with _dedup_lock:
        hit = _dedup_store.get(key)
        if hit is None:
            return None
        ts, body = hit
        if now - ts >= DEDUP_TTL:
            _dedup_store.pop(key, None)
            return None
        return copy.deepcopy(body)


def _dedup_put(key: str, body: dict) -> None:
    now = time.monotonic()
    with _dedup_lock:
        if len(_dedup_store) >= DEDUP_MAX_ENTRIES:
            for stale in [k for k, (ts, _) in _dedup_store.items()
                          if now - ts >= DEDUP_TTL]:
                _dedup_store.pop(stale, None)
            while len(_dedup_store) >= DEDUP_MAX_ENTRIES:
                oldest = min(_dedup_store.items(), key=lambda kv: kv[1][0])[0]
                _dedup_store.pop(oldest, None)
        _dedup_store[key] = (now, copy.deepcopy(body))


def clear_dedup_cache() -> None:
    """清空去重缓存（测试隔离用；生产无调用方）"""
    with _dedup_lock:
        _dedup_store.clear()

# provider / reason 取值域是契约（spec 88 §2.6）—— spec 92 看板以此为采集源
PROVIDER_AGENTLY = "agently"
PROVIDER_MCP = "tavily_mcp"
PROVIDER_DDGS = "ddgs"
PROVIDER_NONE = "none"

REASON_ERROR = "error"
REASON_TIMEOUT = "timeout"
REASON_EMPTY = "empty"
REASON_UNAVAILABLE = "unavailable"
REASON_PARSE = "parse"
REASON_MISSING_DEP = "missing_dep"


def mcp_chain_enabled() -> bool:
    """链路开关的**唯一**判定入口；读失败 → `False`（= 回到一级-only）

    独立成函数是为了给测试一个可 monkeypatch 的接缝：开发机把
    `mcp.enabled` 打开时，默认路径的既有用例仍能显式锁定「关闭态」。
    """
    try:
        from client.services.mcp_client import mcp_enabled

        return bool(mcp_enabled())
    except Exception:  # noqa: BLE001 — 配置/依赖异常一律按关闭处理
        return False


def _emit_fallback(from_provider: str, to_provider: str, reason: str) -> None:
    """降级事件（事件形状是契约，spec 92 以此为采集源）"""
    logger.warning("[search-fallback] from=%s to=%s reason=%s",
                   from_provider, to_provider, reason)


def _reason_of(exc: BaseException) -> str:
    if isinstance(exc, (asyncio.TimeoutError, concurrent.futures.TimeoutError,
                        TimeoutError)):
        return REASON_TIMEOUT
    return REASON_ERROR


def _run_in_bridge(async_fn: Callable[[], Any], timeout: float | None = None) -> Any:
    """同步→异步：走桥接线程的独占事件循环（§2.4 不变量 1/2）

    `timeout=None` = 无期限等待，与改造前的同步行为等价。
    """
    from client.services.mcp_client import MCPBridge

    return MCPBridge.instance().run(async_fn, timeout)


def _item(raw: Any) -> dict:
    """归一化 Agently 的搜索结果，包括底层 DDGS 的 href 和 body。"""
    if not isinstance(raw, dict):
        return {"title": "", "url": "", "snippet": ""}
    return {"title": str(raw.get("title") or ""),
            "url": str(raw.get("url") or raw.get("href") or ""),
            "snippet": str(raw.get("snippet") or raw.get("body") or "")}


def _result(items: list[dict], provider: str, chain: bool) -> dict:
    """「有结果」分支的返回体

    `provider` **只在链路开启时附加**：默认关闭时返回体与改造前逐字段等价
    搜索阶段状态统一由调用方附加。
    """
    body: dict[str, Any] = {"data": items, "total": len(items)}
    if chain:
        body["provider"] = provider
    return body


# ══ 一级：模型内建联网 ═══════════════════════════════════════════════

def _agently_search(query: str, max_results: int) -> Any:
    """调用形态保持 `await __SEARCH_INSTANCE.search(query, max_results=...)` 不变

    包一层 `async def` 是为了给出确凿的协程工厂（`loop.create_task` 只认协程，
    不接受任意 Awaitable），同时仍然在桥接线程内创建并 await。

    **带硬超时 `AGENTLY_TIMEOUT`**：超时由桥接抛 `concurrent.futures.TimeoutError`
    （`_reason_of` 已把它归为 `timeout`），并取消桥接线程内的 task；调用方据此降级。
    """
    async def _call() -> Any:
        return await __SEARCH_INSTANCE.search(query, max_results=max_results)

    return _run_in_bridge(_call, AGENTLY_TIMEOUT)


# ══ 二级：Tavily MCP ═════════════════════════════════════════════════

def _pick_mcp_search_tool() -> str | None:
    """只选择配置中名为 tavily 的搜索工具，其他 MCP 不接收公网关键词。"""
    from client.tools import manager

    for name in ("mcp_tavily_search", "mcp_tavily_tavily_search"):
        if manager.has(name):
            return name
    return None


def _mcp_search(query: str, max_results: int) -> Any:
    """调二级工具；`None` = 无可用的 MCP 搜索工具（`reason=unavailable`）"""
    tool_name = _pick_mcp_search_tool()
    if tool_name is None:
        return None
    from client.tools import manager

    return manager.call(tool_name, query=query, max_results=max_results)


def tavily_result_rows(payload: Any) -> list[Any] | None:
    """提取 Tavily 的原始条目，由各调用场景决定可消费的字段。"""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    structured = data.get("structuredContent")
    if isinstance(structured, dict) and isinstance(structured.get("results"), list):
        return structured["results"]
    for block in data.get("content") or []:
        if not (isinstance(block, dict) and block.get("type") == "text"):
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            continue
        results = parsed.get("results") if isinstance(parsed, dict) else None
        if isinstance(results, list):
            return results
    return None


def _map_mcp_payload(payload: Any) -> list[dict] | None:
    """通用搜索只需要标题、链接和片段。"""
    rows = tavily_result_rows(payload)
    return [_mcp_item(row) for row in rows] if rows is not None else None


def _mcp_item(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {"title": "", "url": "", "snippet": ""}
    return {"title": str(raw.get("title") or ""),
            "url": str(raw.get("url") or ""),
            "snippet": str(raw.get("content") or raw.get("snippet") or "")}


# ══ 三级：ddgs 短超时兜底 ════════════════════════════════════════════

def _ddgs_call(query: str, max_results: int) -> list[dict]:
    impl = __DDGS_SEARCH__
    if impl is not None:
        return list(impl(query, max_results) or [])
    from ddgs import DDGS  # 惰性依赖：缺包 → ImportError → 跳过三级

    with DDGS(timeout=DDGS_TIMEOUT) as client:
        return list(client.text(query, max_results=max_results) or [])


def _ddgs_search(query: str, max_results: int) -> list[dict]:
    """三级：**硬超时 5 秒**（ddgs 自身挂死时也必须在 5s 内放弃，不拖长工具轮次）"""
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = _ddgs_call(query, max_results)
        except BaseException as e:  # noqa: BLE001 — 异常带回调用线程重抛
            box["error"] = e

    worker = threading.Thread(target=_target, daemon=True, name="ddgs-search")
    worker.start()
    worker.join(DDGS_TIMEOUT)
    if worker.is_alive():
        raise TimeoutError(f"ddgs 搜索超时（{DDGS_TIMEOUT}s）")
    if "error" in box:
        raise box["error"]
    return [_item(r) for r in box.get("result") or []]


# ══ Action ═══════════════════════════════════════════════════════════

def web_search(
    query: Annotated[str, "搜索关键词", "required"] = "",
    max_results: Annotated[int, "返回结果数量（1~10）"] = 5,
) -> dict:
    """联网搜索获取实时信息，用于查询新闻、公告、行业动态等"""
    # 六轮 P2-6：先校验 query 再做数值处理，且数值统一走 as_int —— 原实现
    # `max(1, min(10, max_results))` 在 query 校验**之前**执行，模型传
    # `max_results="5"`（字符串）时抛 TypeError 崩掉，报成"工具执行异常"。
    query = as_str(query)
    if not query:
        return {"error": "缺少参数: query"}
    max_results = as_int(max_results, default=5, lo=1, hi=10)

    key = _dedup_key(query, max_results)
    cached = _dedup_get(key)
    if cached is not None:
        return {**cached, "search_cached": True}

    result = _search_chain(query, max_results)
    _dedup_put(key, result)
    return result


def _search_chain(query: str, max_results: int) -> dict:
    """三级降级链本体（顺序：Tavily MCP → Agently 内建 → ddgs）；去重在调用方"""
    chain = mcp_chain_enabled()
    statuses: dict[str, str] = {}

    def report(body: dict, provider: str, status: str) -> dict:
        statuses[provider] = status
        return {**body, "search_statuses": statuses}

    def advance(provider: str, target: str, reason: str) -> None:
        statuses[provider] = reason
        _emit_fallback(provider, target, reason)

    # ── 一级：Tavily MCP（独立通道，通常最快；链路关闭时整级跳过）──
    if chain:
        try:
            payload = _mcp_search(query, max_results)
        except Exception as e:  # noqa: BLE001
            advance(PROVIDER_MCP, PROVIDER_AGENTLY, _reason_of(e))
        else:
            if payload is None:
                advance(PROVIDER_MCP, PROVIDER_AGENTLY, REASON_UNAVAILABLE)
            else:
                items = _map_mcp_payload(payload)
                if items:
                    return report(_result(items, PROVIDER_MCP, chain), PROVIDER_MCP, "returned")
                if items is None:
                    advance(PROVIDER_MCP, PROVIDER_AGENTLY,
                            REASON_PARSE if payload.get("ok") else REASON_ERROR)
                else:
                    advance(PROVIDER_MCP, PROVIDER_AGENTLY, REASON_EMPTY)

    # ── 二级：Agently 内建联网（硬超时 AGENTLY_TIMEOUT）──
    try:
        raw = _agently_search(query, max_results)
        if raw:
            return report(_result([_item(r) for r in raw], PROVIDER_AGENTLY, chain), PROVIDER_AGENTLY, "returned")
        if not chain:
            return report({"error": "公网搜索没有返回候选。"}, PROVIDER_AGENTLY, REASON_EMPTY)
        advance(PROVIDER_AGENTLY, PROVIDER_DDGS, REASON_EMPTY)
    except Exception as e:  # noqa: BLE001 — 链路关闭时文案逐字符不变
        if not chain:
            return report({"error": "公网搜索失败。"}, PROVIDER_AGENTLY, _reason_of(e))
        advance(PROVIDER_AGENTLY, PROVIDER_DDGS, _reason_of(e))

    # ── 三级 ──
    try:
        raw = _ddgs_search(query, max_results)
    except ImportError:
        _emit_fallback(PROVIDER_DDGS, PROVIDER_NONE, REASON_MISSING_DEP)
        return report({"error": "公网搜索没有返回候选。"}, PROVIDER_DDGS, REASON_MISSING_DEP)
    except Exception as e:  # noqa: BLE001 — 诊断信息由降级事件承载
        _emit_fallback(PROVIDER_DDGS, PROVIDER_NONE, _reason_of(e))
        return report({"error": "公网搜索没有返回候选。"}, PROVIDER_DDGS, _reason_of(e))

    if raw:
        return report(_result(raw, PROVIDER_DDGS, chain), PROVIDER_DDGS, "returned")
    _emit_fallback(PROVIDER_DDGS, PROVIDER_NONE, REASON_EMPTY)
    return report({"error": "公网搜索没有返回候选。"}, PROVIDER_DDGS, REASON_EMPTY)


def search_deepseek_news(
    query: Annotated[str, "由宿主按公开板块名和日期构造的搜索词", "required"],
    max_results: Annotated[int, "最多返回的公开报道数量"] = 5,
) -> dict[str, Any]:
    """调用 DeepSeek 官方搜索，同时取回链接、日期、摘要及来源可提供的正文摘录。"""
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        return {"error": "未配置 DeepSeek 官方搜索密钥。", "reason_code": "deepseek_search_unavailable"}
    try:
        response = httpx.post(
            "https://api.deepseek.com/v1/tools/search",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"query": query, "count": max_results, "need_content": True},
            timeout=8.0,
        )
    except httpx.RequestError:
        return {"error": "DeepSeek 官方搜索连接失败或超时。", "reason_code": "deepseek_search_unavailable"}
    if response.status_code != 200:
        return {"error": f"DeepSeek 官方搜索返回 HTTP {response.status_code}。",
                "reason_code": "deepseek_search_unavailable"}
    try:
        payload = response.json()
    except ValueError:
        payload = None
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {"error": "DeepSeek 官方搜索未返回结构化结果。", "reason_code": "deepseek_search_invalid_response"}

    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        score = row.get("rerank_score")
        if type(score) in (int, float) and score >= 1.5:
            body = row.get("content")
            results.append({"title": row.get("title"), "url": row.get("url"),
                            "published_date": row.get("date"), "content": row.get("summary") or row.get("snippet"),
                            "raw_content": body[:4000] if isinstance(body, str) else ""})
    return {"ok": True, "data": {"results": results}}


def register(manager: Any) -> int:
    """将本模块的 Action 注册到 ActionManager"""
    manager.register(web_search, category="news_research")
    manager.register(search_deepseek_news, category="news_research")
    return 2
