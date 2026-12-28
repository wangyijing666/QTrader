"""Reflexion 盘后反思（spec 44 §2.3）

交易日复盘完成后，将「历史观点/规则」与「当日实际表现」对照，单轮提炼教训并
写入 agent_knowledge(kind='lesson')。下一轮对话可由记忆检索自动引用。

边界：
- 只做单轮反思，不做多轮自演化；
- 只有存在该股历史知识时才调用 LLM，避免无上下文时生成空泛内容；
- LLM 输出必须是 JSON 数组；解析失败不落库并返回错误；
- 同一 (交易日, 股票) 通过 source_session 幂等，任务重跑不会重复写入。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

_SYSTEM = (
    "你是量化交易复盘助手。请对照用户历史观点/规则与当日实际持仓表现，"
    "只提炼可复用的经验教训。输出 JSON 数组，每项是一个中文字符串；"
    "不要复述行情，不要编造未提供的数据，不要给确定性收益承诺。"
)

KnowledgeFn = Callable[[str], list[dict[str, Any]]]
QuoteFn = Callable[[str], Optional[dict[str, Any]]]
LlmFn = Callable[[str, str], str]
SaveFn = Callable[..., int]
ExistsFn = Callable[[str], bool]


def _as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _parse_lessons(raw: str) -> list[str]:
    """从 LLM 输出中提取 JSON 字符串数组。失败返回空列表。"""
    text = (raw or "").strip()
    if not text:
        return []
    if "```" in text:
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        text = text.replace("json", "", 1).strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip() for x in data if isinstance(x, (str, int, float)) and str(x).strip()]


def _day(day: Optional[str]) -> str:
    return str(day or date.today().isoformat())


def _lesson_exists(source_session: str) -> bool:
    try:
        from client.services.local_db import get_db
        return bool(get_db("live").execute(
            "SELECT 1 AS hit FROM agent_knowledge WHERE source_session=%s LIMIT 1",
            (source_session,)))
    except Exception as e:  # noqa: BLE001
        logger.warning("Reflexion 幂等检查失败: %s", e)
        return False


def _load_knowledge(code: str) -> list[dict[str, Any]]:
    try:
        from client.services.agent_memory import list_knowledge
        result = list_knowledge(stock_code=code, page_size=20)
        return [x for x in result.get("items", [])
                if x.get("kind") in ("insight", "rule", "lesson")]
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("Reflexion 读取知识失败(%s): %s", code, e)
        return []


def _load_positions() -> list[dict[str, Any]]:
    try:
        from client.services.data_source import DataSourceManager
        summary = DataSourceManager().get_active().get_portfolio_summary()
        return (summary or {}).get("positions") or []
    except Exception as e:  # noqa: BLE001
        logger.warning("Reflexion 读取持仓失败: %s", e)
        return []


def _quote(code: str) -> Optional[dict[str, Any]]:
    try:
        from client.services.data_source import DataSourceManager
        return DataSourceManager().get_active().get_quote(code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Reflexion 读取行情失败(%s): %s", code, e)
        return None


def _llm(system: str, user: str) -> str:
    from client.services.llm_client import call_llm
    return call_llm(system, user, max_tokens=1024, temperature=0.2)


def _save(kind: str, content: str, stock_code: str, tags: str,
          source_session: str, source: str) -> int:
    from client.services.agent_memory import save_knowledge_with_vector
    return save_knowledge_with_vector(
        kind, content, stock_code=stock_code, tags=tags,
        source_session=source_session, source=source,
    )


def run_daily_review(
    *,
    review_date: Optional[str] = None,
    positions: Optional[list[dict[str, Any]]] = None,
    knowledge_fn: Optional[KnowledgeFn] = None,
    quote_fn: Optional[QuoteFn] = None,
    llm_fn: Optional[LlmFn] = None,
    save_fn: Optional[SaveFn] = None,
    exists_fn: Optional[ExistsFn] = None,
) -> dict[str, Any]:
    """执行单轮 Reflexion。

    Returns:
        {date, positions_reviewed, lessons_created, skipped_lessons, errors}
    """
    day = _day(review_date)
    rows = positions if positions is not None else _load_positions()
    if not rows:
        return {"date": day, "positions_reviewed": 0, "lessons_created": 0,
                "skipped_lessons": 0, "errors": [], "skipped": "no_positions"}

    load_knowledge = knowledge_fn or _load_knowledge
    load_quote = quote_fn or _quote
    call = llm_fn or _llm
    save = save_fn or _save
    exists = exists_fn or _lesson_exists

    reviewed = created = skipped = 0
    errors: list[str] = []
    for pos in rows:
        code = str(pos.get("stock_code") or "").strip()
        if not code:
            continue
        reviewed += 1
        with observe.span("memory_retrieval", "reflexion.history", inputs={"stock_code": code}) as history:
            knowledge = load_knowledge(code)
            if history is not None:
                history.finish(knowledge, label="reflexion_historical_knowledge")
        if not knowledge:
            observe.record("reflexion.skipped", data={"stock_code": code, "reason": "no_historical_knowledge"})
            continue

        with observe.span("tool", "reflexion.quote", inputs={"stock_code": code}) as quotes:
            actual_quote = load_quote(code)
            if quotes is not None:
                quotes.finish(actual_quote, label="reflexion_quote_result")
        quote = actual_quote or {}
        actual = {
            "stock_code": code,
            "stock_name": pos.get("stock_name") or quote.get("name") or "",
            "volume": pos.get("volume"),
            "avg_price": _as_float(pos.get("avg_price")),
            "last_price": _as_float(quote.get("last_price") or pos.get("last_price")),
            "profit": _as_float(pos.get("profit")),
            "profit_ratio": _as_float(pos.get("profit_ratio")),
            "change_pct": _as_float(quote.get("change_pct")),
        }
        context = {
            "review_date": day,
            "historical_knowledge": [
                {"kind": k.get("kind"), "content": k.get("content")}
                for k in knowledge
            ],
            "actual_performance": actual,
        }
        user = json.dumps(context, ensure_ascii=False)

        try:
            with observe.span("model_consumer", "reflexion.lesson", inputs=context, label="reflexion_context") as extraction:
                lessons = _parse_lessons(call(_SYSTEM, user))
                if extraction is not None:
                    if lessons:
                        extraction.finish(lessons, label="parsed_reflexion_lessons")
                    else:
                        extraction.finish(status="failed", error_code="no_valid_lesson")
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 记录错误，不影响其他股票
            errors.append(f"{code}: {type(e).__name__}: {e}")
            logger.warning("Reflexion LLM 调用失败(%s): %s", code, e)
            continue
        if not lessons:
            errors.append(f"{code}: LLM 未返回可解析的 lesson")
            continue

        for lesson in lessons:
            source_session = f"reflexion:{day}:{code}"
            if exists(source_session):
                skipped += 1
                observe.record("reflexion.lesson.reused", data={"source_session": source_session, "stock_code": code})
                continue
            try:
                save("lesson", lesson, stock_code=code, tags="reflexion,复盘",
                     source_session=source_session, source="reflexion")
                created += 1
            except observe.EvidenceError:
                raise
            except Exception as e:  # noqa: BLE001
                errors.append(f"{code}: 保存失败 {type(e).__name__}: {e}")
                logger.warning("Reflexion 保存失败(%s): %s", code, e)

    return {"date": day, "positions_reviewed": reviewed,
            "lessons_created": created, "skipped_lessons": skipped,
            "errors": errors}
