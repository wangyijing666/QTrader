"""用已核实的公开板块名检索同轮可引用的报道线索。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

from client.services.market_quote_time import BEIJING


def tavily_news_tool() -> str | None:
    """仅使用已登记的 Tavily 工具。"""
    from client.tools.search_tool import _pick_mcp_search_tool, mcp_chain_enabled

    return _pick_mcp_search_tool() if mcp_chain_enabled() else None


def publication_time(value: Any) -> datetime | None:
    """将来源给出的日期或时间转换为北京时间。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None
    return parsed.astimezone(BEIJING) if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)


def publication_day(value: Any, *, checked_at: datetime | None = None) -> date | None:
    """核对来源给出的发布日期，排除查询之后才发布的文章。"""
    local = publication_time(value)
    if local is None:
        return None
    return None if checked_at and local > checked_at else local.date()


def _source_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 1000 or re.search(r"""[\s\\<>()\[\]"']""", value):
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return ""
    if (parts.scheme not in {"http", "https"} or parts.username or parts.password
            or not host or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)):
        return ""
    return parts._replace(fragment="").geturl()


def _articles(
    rows: list[Any], *, board: str, source: str, since: date, end: date, count: int, filings_only: bool = False,
    checked_at: datetime | None = None, allow_undated: bool = False,
) -> list[dict[str, Any]]:
    """标明正文或摘要的来源；披露取证还需核对站点、文件及主题。"""
    articles: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = publication_day(row.get("published_date"), checked_at=checked_at)
        url = _source_url(row.get("url"))
        title, snippet = row.get("title"), row.get("content")
        raw_text = row.get("raw_content")
        body = raw_text.strip() if isinstance(raw_text, str) else ""
        excerpt = body or snippet
        if (not url or url in articles
                or not isinstance(title, str) or not title.strip()
                or not isinstance(excerpt, str) or not excerpt.strip()):
            continue
        kind, scope = "sector_news", "公开报道正文摘录" if body else "公开报道片段"
        if filings_only:
            parts = urlsplit(url)
            host = parts.hostname or ""
            topic = board.removesuffix("概念").strip()
            at = body.casefold().find(topic.casefold())
            if (not body or not parts.path.lower().endswith(".pdf")
                    or not any(host == site or host.endswith("." + site) for site in ("cninfo.com.cn", "sse.com.cn", "szse.cn", "bse.cn"))
                    or not topic or at < 0):
                continue
            # 披露平台的原件有明确归档日期时，以原件核对搜索服务的索引日期。
            archive_day = re.search(r"/(\d{4}-\d{2}-\d{2})/", parts.path)
            if archive_day:
                day = publication_day(archive_day[1], checked_at=checked_at)
            kind, scope = "sector_filings", "披露平台 PDF 正文摘录"
            excerpt = body[max(0, at - 280):]
        if day is None and (filings_only or not allow_undated or row.get("published_date")):
            continue
        if day is not None and not since <= day <= end:
            continue
        articles[url] = {"kind": kind, "subject": board, "source": source,
                         "as_of": day.isoformat() if day else "日期未标注", "facts": {
                             "title": " ".join(title.split())[:160], "url": url,
                             "excerpt": " ".join(excerpt.split())[:1200 if body else 480], "scope": scope,
                             **({"search_summary": " ".join(snippet.split())[:480]} if body and isinstance(snippet, str) and snippet.strip() else {}),
                         }}
        if len(articles) == count:
            break
    return list(articles.values())


async def collect_sector_news(
    boards: list[str], read: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    *, end: date, start: date | None, count: int, filings_only: bool = False, checked_at: datetime | None = None,
    query: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """先用 DeepSeek 官方搜索取证，缺少可用报道时再查 Tavily。"""
    from client.tools.search_tool import tavily_result_rows

    since = start or end - timedelta(days=30)
    checked_at = checked_at or datetime.now(BEIJING)
    after = (since - timedelta(days=1)).isoformat()
    before = (end + timedelta(days=1)).isoformat()

    async def search(board: str) -> tuple[list[dict[str, Any]], str]:
        search_text = query or (f"{board.removesuffix('概念')} 公告 site:cninfo.com.cn" if filings_only
                               else f"{board} A股 行业动态 公告")
        primary = await read("search_deepseek_news", {
            "query": f"{search_text} after:{after} before:{before}", "max_results": count,
        })
        if primary.get("ok"):
            articles = _articles(primary["data"]["results"], board=board, source="DeepSeek",
                                 since=since, end=end, count=count, filings_only=filings_only, checked_at=checked_at)
            if articles:
                return articles, ""

        tool = tavily_news_tool()
        if tool is None:
            return [], f"{board} 的 DeepSeek 官方搜索未取得可核对的{'披露原文' if filings_only else '报道'}，Tavily 未就绪。"
        result = await read(tool, {
            "query": search_text, "topic": "general" if filings_only else "news", "max_results": count,
            **({"include_raw_content": True} if filings_only else {}),
            "start_date": since.isoformat(), "end_date": before,
            "include_published_date": True, "filter_by_published_date": True,
        })
        if (rows := tavily_result_rows(result)) is None:
            return [], f"{board} 的两路联网搜索均未取得可核对的{'披露原文' if filings_only else '报道'}。"
        articles = _articles(rows, board=board, source="Tavily", since=since, end=end, count=count,
                             filings_only=filings_only, checked_at=checked_at)
        return articles, "" if articles else f"{board} 在该日期范围内没有通过校验的{'披露原文' if filings_only else '公开报道'}。"

    results = await asyncio.gather(*(search(board) for board in boards))
    return [item for articles, _ in results for item in articles], [gap for _, gap in results if gap]
