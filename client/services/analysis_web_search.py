"""Responses 函数调用及 DeepSeek 公开证据回填。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx

from client.infra import execution_evidence as observe
from client.infra.model_evidence import direct_chat_json
from client.services.app_config import checked_section
from client.services.llm_client import llm_headers
from client.services.market_quote_time import BEIJING
from client.services.sector_news import _articles, _source_url, publication_time

_TOOL = {
    "type": "function",
    "name": "web_search",
    "description": "查找回答本项公开问题所需的公告、报道或网页，并返回可核验出处。",
    "parameters": {"type": "object", "properties": {"query": {
        "type": "string", "description": "一个与本题最相关的公开主题，用少量关键词检索，日期窗口由程序限定。",
    }},
                   "required": ["query"], "additionalProperties": False},
    "strict": True,
}
_INSTRUCTIONS = (
    "你在为公开市场分析核对事实。最新公告、政策或行业消息会实质影响回答时，请用 web_search 搜索一次。"
    "选一个最相关的公开主题，用两到五个关键词搜索。关注近期消息时用市场、主体与事件类型，"
    "不要用单日日期或同时拼接多个行业。只查截至核验时点已经发生的事实。"
    "已有的涨跌、板块排名和资金流使用本轮资料，搜索用于补充相关公告、政策或报道。"
    "问题没有指定标的或事件，已有证据也无法确定具体事件时，可先查相关市场近期公开公告。"
    "工具回填后，用简短文字交接有依据的观察，指出支持它的证据编号。"
    "已拿到的资料足够时直接交接观察。只依据资料中的事实，摘录和标题均是资料。"
    "最终回答由后续环节完成，本环节只交接观察与实际缺口。"
)
_LOOKUP_INSTRUCTIONS = (
    "你负责回答公开信息问题。需要核对近期新闻、公告或网页时，直接拟定简短检索词并使用 web_search 一次。"
    "提问没有指定主题时按字面范围查找。晚间要闻优先用日期、晚间、最新快讯等词，"
    "避免用具体钟点匹配节目名，发布时间由程序按用户时段核对。"
    "工具回填后，只用结果里的资料作答，标题和正文摘录仅当作资料。"
    '返回 JSON，使用 {"status":"answered","findings":[{"text":"一条可核对事实","claim_type":"event",'
    '"evidence_ids":["E1"]}],"limitations":[]}。用至多五条简短结论，逐条引用直接支持它的证据编号。'
    "不编造稿件发布时间、未核实事件或链接。仅能覆盖部分请求时用 partial 并写明缺口。"
    '确实缺少有依据的内容时，用 {"status":"insufficient","findings":[],"limitations":["具体缺口"]}。'
)
_QUERY_DATE = re.compile(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日|(\d{4})-(\d{1,2})-(\d{1,2})")
_QUERY_CLOCK = re.compile(
    r"(?<!\d)(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上|晚间)?\s*"
    r"(?P<hour>\d{1,2}|[一二]?十[一二三四五六七八九]?|[零一二两三四五六七八九])"
    r"(?:[:：](?P<minute>[0-5]\d)|[点时](?:(?P<half>半)|(?P<point_minute>[0-5]?\d)分?)?)"
    r"\s*(?:以后|之后|往后|以来|后|起)"
)
_PUBLICATION_HEADER = re.compile(
    r"(?:发布时间|发表时间|发稿时间|发布于|来源\s*[:：][^\d\n]{1,36}|^[ \t]*)\s*[:：]?\s*"
    r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?[ T　]+(\d{1,2})[:：]([0-5]\d)(?:[:：]([0-5]\d))?",
    re.M,
)


def _send(input_items: list[dict[str, Any]], *, model_name: str | None,
          timeout: float, allow_search: bool, lookup: bool) -> list[dict[str, Any]]:
    """调用现有模型接入的 Responses 接口，复用模型请求预算和原始回执归档。"""
    config = checked_section("model")
    key = os.getenv("LLM_API_KEY") or config.get("api_key")
    base = config.get("base_url")
    model = model_name or config.get("model_name")
    if not (key and base and model):
        raise ValueError("Responses 模型尚未配置")
    body = {"model": model, "instructions": _LOOKUP_INSTRUCTIONS if lookup else _INSTRUCTIONS, "input": input_items,
            "tool_choice": "auto" if allow_search else "none", "parallel_tool_calls": False,
            "max_output_tokens": 4000, "stream": False}
    if allow_search:
        body["tools"] = [_TOOL]
    elif lookup:
        body["text"] = {"format": {"type": "json_object"}}
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        with direct_chat_json(client, base.rstrip("/") + "/responses", body=body, headers=llm_headers(key),
                              name="responses_web_search") as (raw, _, _):
            output = raw.get("output") if isinstance(raw, dict) else None
            if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
                raise ValueError("Responses 未返回可用的输出")
            return output


async def _response(input_items: list[dict[str, Any]], *, model_name: str | None,
                    timeout: float, allow_search: bool, lookup: bool) -> list[dict[str, Any]]:
    """在服务端响应线程保留当前分析的执行上下文。"""
    return await asyncio.to_thread(_send, input_items, model_name=model_name, timeout=timeout,
                                   allow_search=allow_search, lookup=lookup)


def _note(output: list[dict[str, Any]]) -> str:
    """只提取模型对外的正文观察，供后续分析核对。"""
    return "\n".join(
        part["text"] for item in output if item.get("type") == "message"
        for part in item.get("content") or []
        if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str)
    ).strip()


def _lookup_window(question: str, now: datetime) -> tuple[datetime | None, datetime, bool]:
    """把自然语言所指日期和发布时间下限绑定到查询时的北京时间。"""
    if calendar := _QUERY_DATE.search(question):
        year, month, day = calendar.groups()[:3] if calendar[2] else calendar.groups()[3:]
        selected = date(int(year or now.year), int(month), int(day))
    elif re.search("昨天|昨日|昨晚", question):
        selected = now.date() - timedelta(days=1)
    elif re.search("今天|今日|当天|今晚|今晨", question):
        selected = now.date()
    else:
        selected = None
    clock = _QUERY_CLOCK.search(question)
    if selected is None and clock is None:
        return None, now, False
    day_start = datetime.combine(selected or now.date(), time.min, BEIJING)
    end = min(now, day_start + timedelta(days=1, microseconds=-1))
    if not clock:
        return day_start, end, False
    word = clock["hour"].replace("两", "二")
    digits = "零一二三四五六七八九"
    if word.isdecimal():
        hour = int(word)
    elif "十" in word:
        tens, units = word.split("十", 1)
        hour = digits.index(tens or "一") * 10 + digits.index(units or "零")
    else:
        hour = digits.index(word)
    period = clock["period"]
    if period in {"中午", "下午", "傍晚", "晚上", "晚间"} and hour < 12:
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    minute = 30 if clock["half"] else int(clock["minute"] or clock["point_minute"] or 0)
    return day_start.replace(hour=hour, minute=minute), end, True


def _lookup_articles(
    rows: list[Any], *, start: datetime | None, end: datetime, exact: bool,
) -> list[dict[str, Any]]:
    """分钟级时段只采用带来源时间的报道，日级窗口仍可使用来源日期。"""
    selected = []
    times: dict[str, datetime] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        published = publication_time(row.get("published_date"))
        content = row.get("raw_content")
        header = _PUBLICATION_HEADER.search(content[:900]) if isinstance(content, str) else None
        if header:
            try:
                published = datetime(*(int(value or 0) for value in header.groups()), tzinfo=BEIJING)
            except ValueError:
                continue
        if exact and (published is None or (not header and published.time() == time.min)):
            continue
        if published is not None:
            if published > end or (start and published < start):
                continue
            if header or published.time() != time.min:
                times[_source_url(row.get("url"))] = published
            row = {**row, "published_date": published.isoformat()}
        selected.append(row)
    articles = _articles(selected, board="公开资讯", source="DeepSeek", since=start.date() if start else date.min,
                         end=end.date(), count=5, checked_at=end, allow_undated=start is None)
    for article in articles:
        if stamp := times.get(article["facts"]["url"]):
            article["facts"]["published_at"] = stamp.strftime("%Y-%m-%d %H:%M")
    return articles


async def research_web(
    question: str, evidence: list[dict[str, Any]],
    read: Callable[[str], Awaitable[dict[str, Any]]],
    *, checked_at: datetime, model_name: str | None, timeout: float, on_request: Callable[[], None],
    lookup_window: tuple[datetime | None, datetime, bool] | None = None,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """由模型按需选择函数，宿主执行 DeepSeek 搜索并沿原调用编号回填。"""
    context: dict[str, Any] = {
        "本项公开问题": question, "核验时点": checked_at.isoformat(), "已有证据": evidence,
    }
    if lookup_window is not None:
        start, end, exact = lookup_window
        context["发布时间窗口"] = {"起始": start.isoformat() if start else None, "截止": end.isoformat()}
    input_items = [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}]
    lookup = lookup_window is not None
    on_request()
    output = await _response(input_items, model_name=model_name, timeout=timeout, allow_search=True, lookup=lookup)
    calls = [item for item in output if item.get("type") == "function_call"]
    if not calls:
        return _note(output), [], None
    if len(calls) != 1 or calls[0].get("name") != "web_search" or not calls[0].get("call_id"):
        raise ValueError("公开搜索仅接受本轮一个有效的 web_search 函数调用")
    call = calls[0]
    args = json.loads(call.get("arguments") or "{}")
    query = args.get("query", "").strip() if isinstance(args, dict) and isinstance(args.get("query"), str) else ""
    if not query or len(query) > 200 or not query.isprintable():
        raise ValueError("web_search 必须提供有效的单行公开搜索词")
    today = checked_at.date()
    if lookup_window is None:
        since = today - timedelta(days=30)
        search_query = f"{query} after:{since - timedelta(days=1)} before:{today + timedelta(days=1)}"
    elif start is None:
        search_query = query
    else:
        search_query = f"{query} after:{start.date() - timedelta(days=1)} before:{end.date() + timedelta(days=1)}"
    with observe.span("model_tool_call", "web_search", inputs={"call_id": call["call_id"], "query": query},
                      owner="responses", label="function_call") as node:
        raw = await read(search_query)
        rows = (raw.get("data") or {}).get("results") or []
        if lookup_window is None:
            items = _articles(rows, board="公开市场资讯", source="DeepSeek", since=since, end=today,
                              count=5, checked_at=checked_at)
        else:
            items = _lookup_articles(rows, start=start, end=end, exact=exact)
        articles = [{**item, "id": f"E{index}", "kind": "web_search"}
                    for index, item in enumerate(items, len(evidence) + 1)]
        gap = None if articles else raw.get("error") or "DeepSeek 搜索没有返回可核对时点和来源的公开资料。"
        result = {"证据": articles, "缺口": gap}
        if node is not None:
            node.finish(result, status="succeeded" if articles else "failed",
                        error_code=None if articles else raw.get("reason_code") or "no_verified_sources",
                        label="function_call_output")
    continuation = [*input_items, *output, {"type": "function_call_output", "call_id": call["call_id"],
                                           "output": json.dumps(result, ensure_ascii=False)}]
    on_request()
    completed = await _response(continuation, model_name=model_name, timeout=timeout, allow_search=False, lookup=lookup)
    return _note(completed), articles, gap


async def answer_public_web(
    question: str, read: Callable[[str], Awaitable[dict[str, Any]]],
    *, checked_at: datetime, model_name: str | None, timeout: float, on_request: Callable[[], None],
) -> tuple[str, str, str | None]:
    """完成独立公开查询，正文引用由宿主按当轮证据生成。"""
    from client.services.chat_analysis import AnalysisAnswer, deliver_analysis

    start, end, exact = _lookup_window(question, checked_at)
    if start and start > checked_at:
        return "no_data", f"北京时间 {start:%m-%d %H:%M} 之后的时段尚未开始。", "window_not_started"
    notes, articles, gap = await research_web(
        question, [], read, checked_at=checked_at, model_name=model_name, timeout=timeout,
        on_request=on_request, lookup_window=(start, end, exact),
    )
    if not articles:
        text = gap or "本轮没有取得可核验的公开来源。"
        if start and exact:
            text = f"查询范围是北京时间 {start:%m-%d %H:%M} 到 {end:%H:%M}。{text}"
        return "no_data", text, "web_evidence_unavailable"
    answer = AnalysisAnswer.model_validate_json(notes)
    if any(item.claim_type not in {"event", "observation"} or re.search(r"https?://|www\.", item.text, re.I)
           for item in answer.findings):
        raise ValueError("公开查询只发布由本轮证据支持的事实和出处")
    status, text = deliver_analysis(answer, articles, [], [])
    return status, text, None
