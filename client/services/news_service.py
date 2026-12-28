"""
个股新闻服务 — 从东方财富 search API 实时获取新闻

用法:
    from client.services.news_service import fetch_stock_news
    data = fetch_stock_news("600519.SH", page=1, page_size=50)
"""
from __future__ import annotations
import json
import logging
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from random import uniform
from threading import Condition
from time import monotonic
from typing import Any, Iterator, Optional

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError, ReadTimeoutError

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent

API_URL = "https://search-api-web.eastmoney.com/search/jsonp"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
_TIMEOUT = 8
_COLLECT_TIMEOUT = (8, 20)
_MIN_START_INTERVAL = 1.0
_MIN_INTERVAL = 0.35
_JITTER = 0.20


class NewsRateLimited(RuntimeError):
    """东财返回 429，或仍在其要求的等待期内。"""


class _RequestGate:
    """个股搜索共用请求闸门，同一时刻只放行一次，前台优先。"""

    def __init__(self) -> None:
        self._condition = Condition()
        self._active = False
        self._foreground = 0
        self._next_at = 0.0
        self._retry_at = 0.0

    @contextmanager
    def request(self, *, foreground: bool) -> Iterator[None]:
        """等待发请求；已发出的请求不被抢占。"""
        with self._condition:
            self._foreground += int(foreground)
            try:
                while True:
                    now = monotonic()
                    if now < self._retry_at:
                        raise NewsRateLimited(f"东财搜索暂不可用，剩余等待 {self._retry_at - now:.0f} 秒")
                    if self._active or (not foreground and self._foreground):
                        self._condition.wait()
                        continue
                    delay = self._next_at - now
                    if delay > 0:
                        self._condition.wait(delay)
                        continue
                    self._active = True
                    self._next_at = now + _MIN_START_INTERVAL
                    break
            finally:
                self._foreground -= int(foreground)
                self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._next_at = max(
                    self._next_at, monotonic() + _MIN_INTERVAL + uniform(0, _JITTER),
                )
                self._active = False
                self._condition.notify_all()

    def cooldown(self, retry_after: str) -> float:
        """遵守东财返回的 Retry-After（秒数或 HTTP 日期）。"""
        seconds = 60.0
        if retry_after.isdecimal():
            seconds = float(retry_after)
        elif retry_after:
            try:
                until = parsedate_to_datetime(retry_after)
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                seconds = max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
            except ValueError:
                logger.warning("东财搜索返回无效的 Retry-After")
        with self._condition:
            self._retry_at = max(self._retry_at, monotonic() + seconds)
            self._condition.notify_all()
        return seconds


_request_gate = _RequestGate()


def _clean_code(code: str) -> str:
    """从沪深北标准代码提取六位代码用于搜索与标题匹配。"""
    return code.strip().removesuffix(".SH").removesuffix(".SZ").removesuffix(".BJ")


def get_stock_name_map() -> dict[str, str]:
    """全市场 {代码带后缀: 股票名称} 映射：优先读 MySQL trade_stock 字典表（索引查询快），
    表为空时用 akshare 拉全市场初始化入库。"""
    mapping: dict[str, str] = _read_stock_map_from_db()
    if mapping:
        return mapping
    return _init_stock_map_from_akshare()


def _read_stock_map_from_db() -> dict[str, str]:
    """从 trade_stock 表读取全市场 {代码: 名称} 映射"""
    try:
        sys.path.insert(0, str(ROOT / "qmt_collect"))
        from client.services.db_pool import get_connection
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT stock_code, stock_name FROM trade_stock")
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return {r[0]: r[1] for r in rows if r[1]}
    except Exception as e:
        logger.exception("从MySQL读取股票映射失败: %s", str(e))
        return {}


def _init_stock_map_from_akshare() -> dict[str, str]:
    """akshare 拉全市场代码名称，写入 trade_stock 字典表，返回 {代码: 名称}"""
    import akshare as ak
    df = ak.stock_info_a_code_name()
    mapping: dict[str, str] = {}
    rows_db: list[tuple[str, str, str]] = []
    for _, row in df.iterrows():
        code = str(row.get("code", ""))
        name = str(row.get("name", "")).strip()
        if not code.isdigit() or not name:
            continue
        if code.startswith("6"):
            suffix, exchange = ".SH", "SH"
        elif code.startswith(("4", "8", "92")):
            suffix, exchange = ".BJ", "BJ"
        else:
            suffix, exchange = ".SZ", "SZ"
        full = code + suffix
        mapping[full] = name
        rows_db.append((full, name, exchange))
    try:
        sys.path.insert(0, str(ROOT / "qmt_collect"))
        from client.services.db_pool import get_connection
        conn = get_connection()
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO trade_stock (stock_code, stock_name, exchange) VALUES (%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE stock_name=VALUES(stock_name), exchange=VALUES(exchange)",
            rows_db,
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.exception("初始化股票映射写入MySQL失败: %s", str(e))
        pass
    return mapping


def get_stock_industry(code: str) -> str:
    """查询股票所属行业（trade_stock.industry，索引查）"""
    try:
        sys.path.insert(0, str(ROOT / "qmt_collect"))
        from client.services.db_pool import get_connection
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT industry FROM trade_stock WHERE stock_code=%s", (code,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return row[0] if row and row[0] else ""
    except Exception as e:
        logger.exception("查询股票行业失败 [%s]: %s", code, str(e))
        return ""


def init_stock_industry() -> int:
    """用东财 ulist.np/get(f100) 批量填充 trade_stock.industry（全市场分批，每批 500）

    Returns:
        成功更新的股票数
    """
    sys.path.insert(0, str(ROOT / "qmt_collect"))
    from client.services.db_pool import get_connection
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT stock_code FROM trade_stock")
    codes = [r[0] for r in cur.fetchall()]

    headers: dict[str, str] = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    url = "http://push2.eastmoney.com/api/qt/ulist.np/get"
    updated = 0
    batch_size = 500
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i + batch_size]
        secids: list[str] = []
        code_by_raw: dict[str, str] = {}
        for code in batch:
            raw = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '').strip()
            if not raw.isdigit():
                continue
            market = '1' if raw.startswith('6') else '0'
            secids.append(f"{market}.{raw}")
            code_by_raw[raw] = code
        if not secids:
            continue
        try:
            resp = requests.get(
                url,
                params={'fltt': 2, 'invt': 2, 'fields': 'f12,f100', 'secids': ','.join(secids)},
                headers=headers, timeout=10,
            )
            diff = resp.json().get('data', {}).get('diff') or []
            for item in diff:
                f12 = str(item.get('f12', ''))
                industry = item.get('f100')
                if f12 in code_by_raw and industry:
                    cur.execute("UPDATE trade_stock SET industry=%s WHERE stock_code=%s",
                                (industry, code_by_raw[f12]))
                    updated += 1
            conn.commit()
        except Exception as e:
            logger.exception("东财批量更新行业信息失败 (批次 %d-%d): %s", i, i + batch_size, str(e))
            continue
    cur.close()
    conn.close()
    return updated


def _fetch_stock_name(code: str) -> str:
    """查询股票中文名称（查全市场名称映射缓存）

    不依赖本地数据源连接（数据源离线时仍可采集新闻）。
    """
    return get_stock_name_map().get(code, "")


def resolve_stock_code(code: str) -> str:
    """规范化股票代码：标准格式(600519.SH)原样返回；中文名称用东财 suggest 转成代码

    Raises:
        ValueError: 无法识别为 A 股代码/名称
    """
    code = (code or "").strip()
    m = re.match(r"^(\d{6})\.([A-Za-z]{2})$", code)
    if m:
        return m.group(1) + "." + m.group(2).upper()
    if re.match(r"^\d{6}$", code):
        raise ValueError(f"股票代码 {code} 需带交易所后缀，如 {code}.SH")
    resolved = _suggest_stock_code(code)
    if resolved:
        return resolved
    raise ValueError(f"无法识别股票代码或名称: {code}")


def _suggest_stock_code(query: str) -> str:
    """用东财 suggest 接口按名称查 A 股代码，返回 '600519.SH' 格式；无结果返回空串"""
    url = "https://searchapi.eastmoney.com/api/suggest/get"
    params = {"input": query, "type": "14", "token": "D43BF722C8E33BDC906FB84D85E326E8", "count": "5"}
    try:
        resp = requests.get(url, params=params, headers=_HEADERS, timeout=6)
        table = resp.json().get("QuotationCodeTable", {}).get("Data", [])
        for item in table:
            st = item.get("SecurityTypeName", "")
            code = str(item.get("Code", ""))
            if st == "深A":
                return code + ".SZ"
            if st in ("沪A", "科创板"):
                return code + ".SH"
            if st in ("北A", "北交所", "京A"):
                return code + ".BJ"
    except Exception as e:
        logger.exception("东财suggest接口调用失败 [%s]: %s", query, str(e))
        pass
    return ""


def _strip_html(text: str) -> str:
    """去掉标题中的 <em> 等 HTML 标签"""
    return re.sub(r"<[^>]+>", "", text)


def _parse_response(raw_str: str, *, require_pagination: bool = False) -> Optional[dict[str, Any]]:
    """解析 JSONP 响应为标准化格式"""
    # 去掉 JSONP 包裹：jQuery(...)
    try:
        text = raw_str.strip()
        start = text.index("(") + 1
        end = text.rindex(")")
        data = json.loads(text[start:end])
    except Exception as e:
        logger.exception("JSONP响应解析失败: %s", str(e))
        return None

    if data.get("code") != 0:
        return None

    if require_pagination and ("hitsTotal" not in data or not isinstance(data.get("result"), dict)
                               or not isinstance(data["result"].get("cmsArticleWebOld"), list)):
        raise ValueError("东财搜索缺少分页总数或原始文章列表，无法核对指定日期")
    total = data.get("hitsTotal", 0)
    articles = data.get("result", {}).get("cmsArticleWebOld", []) or []
    items: list[dict[str, Any]] = []
    for a in articles:
        title = _strip_html(a.get("title", ""))
        content = _strip_html(a.get("content", ""))
        items.append({
            "title": title,
            "source": a.get("mediaName", "") or "未知来源",
            "time": a.get("date", ""),
            "url": a.get("url", ""),
            "summary": content[:80],
            "content": content,          # 新闻全文
            "raw_title": a.get("title", ""),
            "publish_time": a.get("date", ""),
        })
    return {"total": total, "items": items}


def _log_stock_news_failure(code: str, page: int, elapsed_ms: float,
                            status: int | None, error: Exception) -> None:
    """记录原始异常链，并区分上游限流、连接超时和读取超时。"""
    chain: list[BaseException] = []
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if any(current is entry for entry in chain):
            continue
        chain.append(current)
        if status is None and isinstance(current, requests.RequestException) and current.response is not None:
            status = current.response.status_code
        related = (current.__cause__, getattr(current, "reason", None), *current.args,
                   None if current.__suppress_context__ else current.__context__)
        pending.extend(entry for entry in reversed(related) if isinstance(entry, BaseException))

    if status == 429:
        kind = "rate_limited"
    elif isinstance(error, NewsRateLimited):
        kind = "cooldown"
    elif any(isinstance(entry, (requests.ConnectTimeout, ConnectTimeoutError))
             and not isinstance(entry, NewConnectionError) for entry in chain):
        kind = "connect_timeout"
    elif any(isinstance(entry, (requests.ReadTimeout, ReadTimeoutError)) for entry in chain):
        kind = "read_timeout"
    else:
        kind = "http_error" if status is not None and status >= 400 else "request_error"

    detail = " ".join(str(chain[-1]).split())[:240]
    logger.warning(
        "东财个股新闻请求失败 code=%s page=%d elapsed_ms=%.1f kind=%s http_status=%s exception=%s detail=%s",
        code, page, elapsed_ms, kind, status if status is not None else "-",
        " -> ".join(type(entry).__name__ for entry in chain), detail,
    )


def fetch_stock_news(code: str, page: int = 1, page_size: int = 10, stock_name: str = "",
                     *, session: requests.Session | None = None,
                     foreground: bool = True, page_evidence: bool = False) -> dict[str, Any]:
    """获取个股新闻（使用东财 search API，按股票名称搜索）

    搜索策略：
    1. 优先用股票中文名称搜索（如"贵州茅台"），精确匹配该股新闻
    2. 获取名称失败时回退到股票代码搜索
    3. 后端进一步过滤：标题不含股票名称的剔除（避免"10只个股大宗交易"类的泛新闻）
    4. 分页和时间倒序由东财资讯子参数控制

    参数：
        code: 股票代码含后缀，如 "600519.SH"
        page: 页码，从 1 开始
        page_size: 每页请求条数，1~50（小于 10 时按 10 请求）
        stock_name: 股票中文名称（批量预取后外部传入，避免逐只查询）；为空则内部查询
        session: 采集使用同一个连接读取最近两页
        foreground: 按需查询优先获取请求许可
        page_evidence: 日期补采需核对未过滤原始页的总数、发布时间和原文链接

    返回：
        { total: int, raw_count: int, items: list[dict[str, Any]] }；请求或解析失败抛出异常
    """
    clean = _clean_code(code)

    # 股票名称：优先用外部传入（批量预取），否则独立东财接口获取，不依赖本地数据源
    stock_name = stock_name or _fetch_stock_name(code)

    keyword = stock_name if stock_name else clean
    param = json.dumps({
        "uid": "",
        "keyword": keyword,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                "searchScope": "default",
                "sort": "time",
                "pageIndex": page,
                "pageSize": max(page_size, 10),
                "preTag": "<em>",
                "postTag": "</em>",
            },
        },
    }, ensure_ascii=False)

    status: int | None = None

    def capture_status(response: requests.Response, **_kwargs: Any) -> None:
        """在读取正文前保存已收到的状态码。"""
        nonlocal status
        if not response.is_redirect:
            status = response.status_code

    hooks = [capture_status, *(session.hooks.get("response", []) if session else [])]
    started_at = monotonic()
    try:
        with _request_gate.request(foreground=foreground):
            get = session.get if session else requests.get
            started_at = monotonic()
            resp = get(
                API_URL,
                headers=_HEADERS,
                params={"cb": "jQuery", "param": param},
                timeout=_TIMEOUT if foreground else _COLLECT_TIMEOUT,
                hooks={"response": hooks},
            )
            status = resp.status_code
            if status == 429:
                wait = _request_gate.cooldown(resp.headers.get("Retry-After", ""))
                raise NewsRateLimited(f"东财搜索返回 HTTP 429，暂停请求 {wait:.0f} 秒")
            resp.raise_for_status()

        data = _parse_response(resp.text, require_pagination=True) if page_evidence else _parse_response(resp.text)
        if data is None:
            raise ValueError(f"东财搜索返回无效资讯响应：{code}，第 {page} 页")
    except Exception as error:
        _log_stock_news_failure(code, page, (monotonic() - started_at) * 1000, status, error)
        raise

    # 过滤：只保留标题中包含股票名称或代码的条目
    clean_code = _clean_code(code)
    items = data["items"]
    data["raw_count"] = len(items)
    if page_evidence:
        # 用未经过标题筛选的原始页判断日期边界，空匹配不等于翻到末页。
        data["raw_total"] = data["total"]
        data["raw_dates"] = [item["publish_time"] for item in items]
        data["raw_urls"] = [item["url"] for item in items]
    filtered: list[dict[str, Any]] = []
    for item in items:
        title = item["title"]
        # 标题包含股票名称或股票代码才保留。
        if (stock_name and stock_name in title) or clean_code in title:
            filtered.append(item)
    data["items"] = filtered
    data["total"] = len(filtered)
    return data
