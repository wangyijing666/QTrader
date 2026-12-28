"""研报知识库检索工具（spec 89 §2.7）

对外只暴露一个 Action：`search_research_kb`。返回值即 §2.6 结果契约
（`items` 带引用溯源、`trace` 记本次实际走的路径）。

**入参一律走 `as_str` / `as_int` 兜底** —— 项目既有教训（`search_tool.py:237-239`）：
模型会传 `"5"` 这种字符串，直接 `max(1, min(20, x))` 会抛 TypeError 并报成
「工具执行异常」，让人以为是工具坏了。
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any

from client.infra import execution_evidence as observe
from client.tools.deps import as_int, as_str

TOP_K_MIN, TOP_K_MAX = 1, 20
ACTION_EVIDENCE_MAX_BYTES = 8000
_REPORT_SCOPE: ContextVar[tuple[str, str] | None] = ContextVar("report_scope", default=None)


@contextmanager
def report_search_scope(stock_code: str, question: str) -> Iterator[None]:
    """限定本项已改写的问题、已核实的证券以及研报来源。"""
    token = _REPORT_SCOPE.set((stock_code, question.strip()))
    try:
        yield
    finally:
        _REPORT_SCOPE.reset(token)


def report_search_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """让检索、证据与同轮复用使用相同的证券和来源条件。"""
    scope = _REPORT_SCOPE.get()
    if scope is None:
        return arguments
    stock_code, query = scope
    return {**arguments, "query": query, "stock_code": stock_code, "source_type": "report"}


def _record_delivery(result: dict[str, Any], data: dict[str, Any] | None = None) -> None:
    """把工具交付连到同一物理检索的采用结果。"""
    tool = observe.current_span()
    if tool is None:
        return
    accepted = tool.run.rag.accepted_payload(tool.span_id)
    payload_id = tool.record("rag.tool.delivered", result, label="rag_delivery",
                             data={"accepted_payload_id": accepted, **(data or {})})
    if payload_id:
        tool.run.rag.deliver(tool.span_id, payload_id, result)


def _bound_action_evidence(result: dict[str, Any]) -> dict[str, Any]:
    """只在超出 Agently 内联预算时减少低排名片段，保留完整原文与来源。"""
    items = result.get("items")
    if result.get("verdict") != "answer" or not items:
        _record_delivery(result)
        return result
    actual_size = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    if actual_size <= ACTION_EVIDENCE_MAX_BYTES:
        _record_delivery(result, {
            "budget_bytes": ACTION_EVIDENCE_MAX_BYTES, "before_bytes": actual_size, "after_bytes": actual_size,
            "omitted_chunk_ids": [],
        })
        return result
    bounded = {**result, "items": items.copy(), "omitted_items": 0}
    while bounded["items"]:
        bounded["items"].pop()
        bounded["omitted_items"] += 1
        bounded_size = len(json.dumps(bounded, ensure_ascii=False).encode("utf-8"))
        if bounded["items"] and bounded_size <= ACTION_EVIDENCE_MAX_BYTES:
            _record_delivery(bounded, {
                "budget_bytes": ACTION_EVIDENCE_MAX_BYTES, "before_bytes": actual_size, "after_bytes": bounded_size,
                "omitted_chunk_ids": [item.get("chunk_id") for item in items[len(bounded["items"]):]],
            })
            return bounded
    observe.record("rag.tool.not_delivered", data={"reason": "first_chunk_exceeds_budget",
                                                  "budget_bytes": ACTION_EVIDENCE_MAX_BYTES,
                                                  "omitted_chunk_ids": [item.get("chunk_id") for item in items]})
    raise ValueError("首条研报证据超过工具正文上限")


def search_research_kb(
    query: Annotated[str, "检索问题（自然语言），如「茅台2026Q2分产品收入结构怎样」", "required"] = "",
    top_k: Annotated[int, "最多返回的片段数，1~20，默认 5；正文过大时保留排名靠前的完整片段"] = 5,
    stock_code: Annotated[str, "限定单只股票，如 600519.SH；留空为全市场"] = "",
    date_from: Annotated[str, "发布时间下界 YYYY-MM-DD；留空不限"] = "",
) -> dict:
    """检索已收录的研报摘要和资讯片段，返回可核对的出处。

    适用：问某机构如何解释业绩、某个观点的依据或来源。只查研报清单、机构和评级时用 get_report_data。
    只引用实际返回的摘要和证据片段，按 source 提供出处。verdict=abstain 表示已有片段不足以回答。
    """
    k = as_int(top_k, TOP_K_MIN)
    arguments = report_search_arguments({
        "query": as_str(query).strip(), "top_k": max(TOP_K_MIN, min(TOP_K_MAX, k or TOP_K_MIN)),
        "stock_code": as_str(stock_code).strip(), "date_from": as_str(date_from).strip(),
    })
    if not arguments["query"]:
        return {"ok": False, "error": "query 不能为空", "items": []}

    from client.services.rag.retriever import search_research_kb as _search

    try:
        # **如实回传**：`verdict` / `note` / `reason` / `best_score` / `relaxed` 原样交给模型，
        # 这里不做任何改写、不追加解释性正文、**没有任何硬编答案分支**
        # （不存在"查不到就返回某某默认文案/默认股票列表"的路径）。
        return _bound_action_evidence(_search(**arguments))
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 工具层绝不把异常抛给模型
        import logging

        logging.getLogger(__name__).exception("[kb] 检索失败")
        # ⚠️ 链路故障**不是拒答**（spec 90 §2.5）：拒答 = `ok=True` + `verdict=abstain`
        # （"检索到了但没依据"）；故障 = `ok=False` + `error`（"检索坏了"）。
        # 把故障报成拒答，会让模型以为语料里真的没有依据。
        return {"ok": False, "error": f"检索失败：{type(e).__name__}: {e}", "items": []}


def register(manager: Any) -> int:
    """注册进全局 ActionManager（由 `client/tools/__init__.py` 调用）"""
    manager.register(search_research_kb, category="news_research", tags=["knowledge", "rag", "report"])
    return 1
