"""Agent 记忆工具（spec 43 §3.4）

与 `knowledge_tools.py` 的分工：

- 本模块：用户**自己的**历史结论 / 规则 / 教训（表 `agent_knowledge`）；
- `knowledge_tools.py`：**外部**研报与资讯（spec 89 的 RAG 知识库）。

两者语义不同，混在一个文件会让角色权限与工具描述难以维护，故分开。

设计约束：

- 入参一律走 `as_str` / `as_int` 兜底（模型会传字符串数字或 `null`）；
- 工具层异常不抛给模型，返回 `{ok: False, error}`；
- `save_memory` 是写操作，描述中明确「用户认可后再调用」。

**归档不作为 Action**：`run_memory_archive` 没有对话内的使用场景（模型不应自行
触发），且注册成 Action 会成为「无角色归属的孤儿工具」。归档入口只有
`POST /api/local/memory/archive`，直接调服务层。
"""
from __future__ import annotations

import logging
from typing import Annotated, Any

from client.infra import execution_evidence as observe
from client.tools.deps import as_int, as_str

logger = logging.getLogger(__name__)

TOP_K_MIN, TOP_K_MAX = 1, 20


def search_memory(
    query: Annotated[str, "检索问题（自然语言），如「我之前对茅台的判断」", "required"] = "",
    top_k: Annotated[int, "返回条数 1~20，默认 5"] = 5,
    stock_code: Annotated[str, "限定单只股票，如 600519.SH；留空为全部"] = "",
) -> dict:
    """检索用户自己沉淀的历史结论、交易规则与复盘教训

    适用：用户问「我以前怎么说的」「我之前定的规则是什么」「上次那笔为什么亏」。
    返回内容来自用户历史对话与手工保存的记忆，**不是**券商研报（研报用 search_research_kb）。
    """
    q = as_str(query)
    if not q:
        return {"ok": False, "error": "query 不能为空", "items": []}

    k = max(TOP_K_MIN, min(TOP_K_MAX, as_int(top_k, 5)))
    try:
        from client.services.agent_memory import search_knowledge

        items = search_knowledge(q, top_k=k, stock_code=as_str(stock_code))
        return {"ok": True, "items": items}
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 工具层绝不把异常抛给模型
        logger.exception("[memory] 检索失败")
        return {"ok": False, "error": f"检索失败：{type(e).__name__}: {e}", "items": []}


def save_memory(
    kind: Annotated[str, "类型：insight(观点)/rule(规则)/lesson(教训)/summary(结论)"] = "summary",
    content: Annotated[str, "要沉淀的内容，一句话说清", "required"] = "",
    stock_code: Annotated[str, "关联股票，如 600519.SH；可留空"] = "",
    tags: Annotated[str, "逗号分隔的关键词，便于以后检索"] = "",
) -> dict:
    """把用户明确认可的结论保存到长期记忆

    适用：用户说「记住这个」「以后就按这个来」时调用。
    约束：**只在用户明确认可后调用**，不要自作主张保存；`content` 必须是用户认可的原意。
    """
    text = as_str(content)
    if not text:
        return {"ok": False, "error": "content 不能为空"}

    try:
        from client.services.agent_memory import save_knowledge_with_vector

        kid = save_knowledge_with_vector(
            as_str(kind) or "summary", text,
            stock_code=as_str(stock_code), tags=as_str(tags), source="manual")
        return {"ok": True, "id": kid}
    except observe.EvidenceError:
        raise
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        logger.exception("[memory] 保存失败")
        return {"ok": False, "error": f"保存失败：{type(e).__name__}: {e}"}


def register(manager: Any) -> int:
    """注册进全局 ActionManager（由 `client/tools/__init__.py` 调用）"""
    manager.register(search_memory, category="files_memory", tags=["memory", "knowledge"])
    manager.register(save_memory, category="files_memory", tags=["memory", "knowledge"])
    return 2
