"""
新闻精析 — Charles 按需分析个股新闻

采集入库的新闻默认只有关键词打标（sentiment/score/important，免费）。
本模块提供**按需精析**：用户进入个股详情页（/news/fetch 采集后）或 AI 对话
查询该股新闻（get_stock_news 工具）时，触发对该股未精析新闻的 LLM 精析，
用 LLM 结果覆盖情感并补充摘要/关联股票/关联板块，写回 MySQL trade_stock_news。

用法:
    from client.services.news_analyzer import trigger_analyze_stock
    trigger_analyze_stock("600519.SH")   # 异步精析该股未分析新闻
"""
import json
import logging
import re
import threading
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from client.infra import execution_evidence as observe
from client.infra.model_evidence import direct_chat_json, take_chat_message

ROOT = Path(__file__).resolve().parent.parent.parent
SETTINGS_PATH = ROOT / "client" / "settings.yaml"
SKILL_PATH = ROOT / "client" / "prompts" / "skills" / "charles-data" / "SKILL.md"

logger = logging.getLogger("news_analyzer")

_BATCH_SIZE = 5  # 每次最多分析5条新闻（减少等待时间）

# LLM 结果(bullish/bearish/neutral) → MySQL 存储值/分数
_SENT_TO_MYSQL = {'bullish': 'positive', 'bearish': 'negative', 'neutral': 'neutral'}
_SENT_SCORE = {'bullish': 1.0, 'bearish': -1.0, 'neutral': 0.0}

_analyzing_lock = threading.Lock()
_analyzing = set()  # 正在精析的股票代码（防重入）


def is_analyzing_stock(stock_code: str) -> bool:
    """查询该股是否正在后台精析。"""
    with _analyzing_lock:
        return stock_code in _analyzing


def trigger_analyze_stock(stock_code: str, *, origin_trace_id: str | None = None) -> None:
    """异步触发该股未精析新闻的 LLM 精析（后台线程，防重入）

    同一股票精析进行中时重复调用直接返回，不重复启动线程。
    """
    origin = observe.current_run()
    if origin is not None:
        observe.record("news.analysis.requested", {"stock_code": stock_code}, label="news_analysis_request")
        origin_trace_id = origin.trace_id
    with _analyzing_lock:
        if stock_code in _analyzing:
            return
        _analyzing.add(stock_code)

    def _run() -> None:
        """为真正启动的后台分析建立自己的执行根。"""
        try:
            analyze_pending_for_stock(stock_code, origin_trace_id=origin_trace_id)
        except Exception as e:
            logger.error("精析 %s 失败，错误类型 %s", stock_code, type(e).__name__)
        finally:
            with _analyzing_lock:
                _analyzing.discard(stock_code)

    try:
        threading.Thread(target=_run, daemon=True).start()
    except RuntimeError:
        with _analyzing_lock:
            _analyzing.discard(stock_code)
        raise


def _parse_json_from_llm(text: str) -> dict[str, Any] | None:
    """从 LLM 返回文本中提取 JSON"""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        text = m.group(1)
    text = text.strip()
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    m = re.search(r"(\{.*\})", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    return None


def _parse_json_array_from_llm(text: str) -> list[dict]:
    """从 LLM 返回文本中提取 JSON 数组"""
    if not text:
        return []

    # 尝试提取 ```json ... ``` 代码块
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
    if m:
        text = m.group(1)
    text = text.strip()

    # 尝试直接解析数组
    if text.startswith("["):
        try:
            result = json.loads(text)
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            pass

    # 尝试提取 [...] 部分
    m = re.search(r"(\[.*\])", text, re.DOTALL)
    if m:
        try:
            result = json.loads(m.group(1))
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            # 尝试修复JSON格式（键没有引号的情况）
            json_str = m.group(1)
            # 替换键没有引号的情况：{key: value} -> {"key": "value"}
            json_str = re.sub(r'(\w+):', r'"\1":', json_str)
            # 替换值没有引号的情况：": value" -> ": "value""
            json_str = re.sub(r': "([^"]*?)"', r': "\1"', json_str)
            try:
                result = json.loads(json_str)
                if isinstance(result, list):
                    return result
            except json.JSONDecodeError:
                pass

    return []


def _call_llm(system: str, user_prompt: str, *, logical_request_id: str | None = None) -> tuple[str, str | None]:
    """调用新闻精析模型并返回实际消费字段和正文引用。"""
    import httpx

    if not SETTINGS_PATH.exists():
        observe.record("news.analysis.request_skipped", data={"reason": "settings_missing"})
        return "", None
    with open(SETTINGS_PATH, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    model_cfg = config.get("model", {})
    api_key = model_cfg.get("api_key", "")
    base_url = model_cfg.get("base_url", "")
    model_name = model_cfg.get("model_name", "")

    if not api_key or not base_url or not model_name:
        observe.record("news.analysis.request_skipped", data={"reason": "model_config_missing"})
        return "", None

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_prompt},
    ]
    body_dict = {
        "model": model_name,
        "messages": messages,
        "max_tokens": 1024,  # 减少token数量，加快响应
        "temperature": 0.1,
    }

    from client.services.llm_client import llm_headers

    api_url = f"{base_url.rstrip('/')}/chat/completions"
    headers = llm_headers(api_key)

    with httpx.Client(timeout=60) as client, direct_chat_json(
        client, api_url, body=body_dict, headers=headers, name="news.analysis.model",
        logical_request_id=logical_request_id,
    ) as (payload, node, payload_id):
        message, message_id = take_chat_message(payload, node, payload_id)
        field = "content" if message.get("content") else "reasoning_content"
        content = message.get(field) or ""
        selected = node.finish({field: content}, label="selected_news_message", data={
            "source_payload_id": message_id, "selected_field": field,
        })
        return content, selected


def _build_analyze_prompt(title: str, source: str, stock_code: str) -> tuple[str, str]:
    """构建分析用的 system prompt 和 user prompt

    返回: (system, user_prompt)
    """
    # 最简洁的system prompt
    system = "你是财经分析师。直接分析新闻情绪，不需要工具。"

    # 最简洁的user prompt
    user_prompt = f"分析{stock_code}新闻：{title}。判断bullish/bearish/neutral，一句话理由，30字摘要。返回JSON：{{\"sentiment\":\"bullish\",\"reason\":\"...\",\"summary\":\"...\"}}"
    return system, user_prompt


def _unavailable(title: str) -> dict[str, Any]:
    """延用未分析结果的业务状态，调用者据此保留待分析记录。"""
    return {"sentiment": "neutral", "reason": "分析暂不可用", "summary": title[:30],
            "stocks": "[]", "sectors": "[]"}


def _analyze_one(stock_code: str, title: str, source: str) -> dict[str, Any]:
    """用 LLM（Charles 角色）分析单条新闻（带重试机制）"""
    system, user_prompt = _build_analyze_prompt(title, source, stock_code)
    max_attempts = 2
    logical_id = uuid4().hex
    for attempt in range(max_attempts):
        try:
            raw, source_payload_id = _call_llm(system, user_prompt, logical_request_id=logical_id)
        except observe.EvidenceError:
            raise
        except Exception as e:
            if attempt + 1 == max_attempts:
                logger.warning("新闻精析请求失败 %s，尝试 %d 次，错误类型 %s", stock_code, max_attempts, type(e).__name__)
                return _unavailable(title)
            time.sleep(1)
            continue
        else:
            break

    parser = {"source_payload_id": source_payload_id, "parser": "news.article.json.v1"}
    parsed = _parse_json_from_llm(raw) if isinstance(raw, str) else None
    if parsed is None:
        observe.record("news.analysis.parse_failed", data=parser)
        return _unavailable(title)
    parsed_id = observe.record("news.analysis.parsed", parsed, label="parsed_news_analysis", data=parser)
    expected_types = {"reason": str, "summary": str, "stocks": list, "sectors": list}
    invalid = [key for key, kind in expected_types.items() if key in parsed and not isinstance(parsed[key], kind)]
    if parsed.get("sentiment") not in ("bullish", "bearish", "neutral"):
        invalid.append("sentiment")
    schema = {"source_payload_id": parsed_id, "schema": "news.article.v1"}
    if invalid:
        observe.record("news.analysis.validation_failed", data={**schema, "fields": invalid})
        return _unavailable(title)
    normalized = {
        "sentiment": parsed["sentiment"],
        "reason": parsed.get("reason", ""),
        "summary": parsed.get("summary", title[:30]),
        "stocks": json.dumps(parsed.get("stocks", []), ensure_ascii=False),
        "sectors": json.dumps(parsed.get("sectors", []), ensure_ascii=False),
    }
    observe.record("news.analysis.validated", normalized, label="normalized_news_analysis", data=schema)
    return normalized


def _update_news(row_id: int, result: dict[str, Any], conn: Any = None) -> int | None:
    """写入分析结果，返回 SQL 影响行数；失败与未改变分别记录。

    Args:
        row_id: 新闻行 id
        result: LLM 分析结果（sentiment/reason/summary/stocks/sectors）
        conn: 可选复用连接；None 时自建连接并在结束/异常时 finally 关闭（H10 防泄漏）
    """
    from client.services.news_storage import get_connection
    values = (_SENT_TO_MYSQL[result["sentiment"]], _SENT_SCORE[result["sentiment"]], result["reason"],
              result["summary"], result["stocks"], result["sectors"], row_id)
    with observe.span("business_write", "news.analysis.update", inputs=values, label="news_update_parameters") as write:
        own_conn = conn is None
        if own_conn:
            conn = get_connection()
        cur = conn.cursor()
        commit_requested = False
        try:
            affected = cur.execute(
                "UPDATE trade_stock_news SET sentiment=%s, sentiment_score=%s, "
                "sentiment_reason=%s, summary=%s, related_stocks=%s, related_sectors=%s, "
                "analyzed_at=NOW() WHERE id=%s AND analyzed_at IS NULL", values,
            )
            if own_conn:
                commit_requested = True
                conn.commit()
        except Exception as error:
            if own_conn:
                conn.rollback()
            logger.error("更新精析结果失败，新闻 ID %d，错误类型 %s", row_id, type(error).__name__)
            if write is not None:
                if commit_requested:
                    write.note_effect(status="unknown", operation="news.analysis.commit", row_id=row_id)
                write.finish(status="failed", error_code=type(error).__name__, data={
                    "row_id": row_id, "effect_status": "unknown" if commit_requested else "failed",
                })
            return None
        finally:
            cur.close()
            if own_conn:
                conn.close()
        if write is not None:
            if own_conn and affected:
                write.note_effect(status="committed", operation="news.analysis.commit", row_id=row_id)
            write.finish(data={"row_id": row_id, "affected": affected,
                               "effect_status": ("committed" if own_conn else "staged") if affected else "unchanged"})
        return affected


def analyze_pending_for_stock(stock_code: str, *, origin_trace_id: str | None = None) -> None:
    """精析指定股票可见的未分析新闻，沿用原文的首个股票作为分析上下文。"""
    from client.services.news_storage import _STOCK_NEWS_FROM, _ensure_stock_links, get_connection

    with observe.execution("news.analyze", origin_trace_id=origin_trace_id) as run:
        request = {"stock_code": stock_code, "limit": _BATCH_SIZE}
        observe.record("news.analysis.input", request, label="actual_news_analysis_request")
        _ensure_stock_links()
        conn = get_connection()
        cur = conn.cursor()
        try:
            with observe.span("tool", "news.read_pending", inputs=request) as read:
                cur.execute(
                    f"SELECT n.id, COALESCE(n.stock_code, a.stock_code), n.title, n.source {_STOCK_NEWS_FROM} "
                    "WHERE n.analyzed_at IS NULL ORDER BY n.created_at ASC LIMIT %s",
                    (stock_code, stock_code, _BATCH_SIZE),
                )
                rows = cur.fetchall()
                assert read is not None
                pending_id = read.finish(rows, label="pending_news_rows")
            failed = _analyze_pending_rows(conn, rows, pending_id)
        finally:
            cur.close()
            conn.close()
        if not rows:
            run.finish(outcome="no_data")
        elif failed == len(rows):
            run.finish(status="failed", outcome="failed", error_code="analysis_unavailable")
        elif failed:
            run.finish(outcome="partial")


def _analyze_pending_rows(conn: Any, rows: Sequence[tuple[int, str, str, str]], pending_id: str | None) -> int:
    """同一个事务提交成功分析的行，区分未更新、失败和已提交。"""
    if not rows:
        return 0
    staged: list[int] = []
    failed: list[int] = []
    for row_id, stock_code, title, source in rows:
        with observe.span("news_analysis", "news.analyze_article", inputs={
            "row_id": row_id, "stock_code": stock_code, "title": title, "source": source,
        }, data={"source_payload_id": pending_id}) as item:
            assert item is not None
            result = _analyze_one(stock_code, title, source)
            if result.get("reason") == "分析暂不可用":
                failed.append(row_id)
                item.finish(status="failed", error_code="analysis_unavailable")
                continue
            affected = _update_news(row_id, result, conn=conn)
            if affected is None:
                failed.append(row_id)
                item.finish(status="failed", error_code="news_update_failed")
            else:
                if affected:
                    staged.append(row_id)
                item.finish(result, label="news_article_analysis", data={"affected": affected})

    with observe.span("business_write", "news.analysis.commit", inputs={"row_ids": staged}) as commit:
        assert commit is not None
        try:
            conn.commit()
        except Exception as error:
            if staged:
                commit.note_effect(status="unknown", operation="news.analysis.commit", row_count=len(staged))
            commit.finish(status="failed", error_code=type(error).__name__, data={
                "effect_status": "unknown" if staged else "unchanged", "row_ids": staged,
            })
            raise
        if staged:
            commit.note_effect(status="committed", operation="news.analysis.commit", row_count=len(staged))
        commit.finish({"committed_row_ids": staged, "failed_row_ids": failed}, label="news_commit_receipt",
                      data={"effect_status": "committed" if staged else "unchanged", "row_count": len(staged)})
    return len(failed)


def _analyze_batch(stock_code: str, news_list: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """批量分析多条新闻（一次LLM调用）"""
    if not news_list:
        return []

    # 构建批量分析的prompt（更明确的指令）
    news_items = []
    for i, (title, source) in enumerate(news_list, 1):
        news_items.append(f"{i}. {title}")

    news_text = "\n".join(news_items)

    system = "你是财经分析师。直接分析新闻情绪，不要思考，直接输出JSON。"
    user_prompt = f"""分析{stock_code}的{len(news_list)}条新闻：

{news_text}

返回标准JSON数组（每个键值对都必须有引号）：
[{{"sentiment": "bullish", "reason": "一句话理由", "summary": "30字摘要"}}]

sentiment只能是bullish/bearish/neutral。只返回JSON，不要其他内容。"""

    # 调用LLM
    start_time = time.time()
    try:
        raw, source_payload_id = _call_llm(system, user_prompt)
        elapsed = time.time() - start_time
        logger.debug("批量分析完成: %d条新闻, 耗时%.2f秒", len(news_list), elapsed)

        # 检查LLM返回是否为空
        if not raw:
            logger.warning("LLM返回为空")
            observe.record("news.batch.parse_failed", data={"source_payload_id": source_payload_id, "reason": "empty"})
            return [{
                "sentiment": "neutral",
                "reason": "分析暂不可用",
                "summary": title[:30],
            } for title, _ in news_list]

        # 尝试从末尾提取JSON数组（处理思考模式）
        # 使用贪婪匹配，从最后一个[开始到末尾
        json_match = re.search(r'(\[[\s\S]*\])\s*$', raw)
        if json_match:
            raw = json_match.group(1)
            logger.debug("从响应末尾提取JSON数组")

        # 解析JSON数组
        parsed = _parse_json_array_from_llm(raw)

        # 检查解析结果
        if not parsed:
            logger.warning("批量精析 JSON 解析失败")
            observe.record("news.batch.parse_failed", data={"source_payload_id": source_payload_id})
            return [{
                "sentiment": "neutral",
                "reason": "分析暂不可用",
                "summary": title[:30],
                "stocks": "[]",
                "sectors": "[]",
            } for title, _ in news_list]

        parsed_id = observe.record("news.batch.parsed", parsed, label="parsed_news_batch",
                                   data={"source_payload_id": source_payload_id})
        # 确保返回数量匹配，并添加stocks和sectors字段
        while len(parsed) < len(news_list):
            parsed.append({
                "sentiment": "neutral",
                "reason": "分析暂不可用",
                "summary": news_list[len(parsed)][0][:30],
                "stocks": "[]",
                "sectors": "[]",
            })

        # 确保每个结果都包含stocks和sectors字段
        for item in parsed:
            if "stocks" not in item:
                item["stocks"] = "[]"
            if "sectors" not in item:
                item["sectors"] = "[]"

        delivered = parsed[:len(news_list)]
        observe.record("news.batch.delivered", delivered, label="news_batch_result",
                       data={"source_payload_id": parsed_id})
        return delivered

    except observe.EvidenceError:
        raise
    except Exception as e:
        logger.warning("批量分析失败，错误类型 %s", type(e).__name__)
        return [{
            "sentiment": "neutral",
            "reason": "分析暂不可用",
            "summary": title[:30],
            "stocks": "[]",
            "sectors": "[]",
        } for title, _ in news_list]
