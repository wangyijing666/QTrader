"""概念板块身份、交易日和成分数据的取证契约。"""

import json
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

from unittest.mock import Mock

import httpx
import pytest

from client.services import market_concepts as concepts
from client.services.market_quote_time import BEIJING


def _board(code: str, name: str, kind: str = "BK") -> dict[str, str]:
    return {"Code": code, "Name": name, "Classify": kind, "QuoteID": f"90.{code}"}


@pytest.mark.parametrize("defect", ["", "symbol", "date", "duplicate", "price"])
def test_public_closes_verify_requested_security_and_dates(monkeypatch: pytest.MonkeyPatch, defect: str) -> None:
    from client.services import market_public_quotes as quotes

    rows = [["2026-11-24", "100", "101"], ["2026-11-25", "101", "102"]]
    if defect == "date":
        rows[-1][0] = "2026-11-26"
    if defect == "duplicate":
        rows[-1][0] = rows[0][0]
    if defect == "price":
        rows[-1][2] = "nan"

    def respond(url: str, timeout: float, *, upstream: str, params: dict[str, str]) -> httpx.Response:
        assert upstream == "tencent" and params["param"] == "sh000300,day,2026-11-24,2026-11-25,500,qfq"
        return httpx.Response(200, json={"code": 0, "data": {"sh000300": {
            "qt": {"sh000300": ["1", "沪深300", "000001" if defect == "symbol" else "000300"]}, "day": rows,
        }}})

    monkeypatch.setattr(quotes, "public_response", respond)
    data = quotes.get_public_daily_closes("000300.SH", "2026-11-24", "2026-11-25")
    if defect:
        assert data["reason_code"] == "source_invalid_payload"
    else:
        assert data["data"]["close"] == [101, 102] and data["data"]["code"] == "000300.SH"


def test_filing_requires_dated_disclosure_document_and_relevant_body() -> None:
    from client.services.sector_news import _articles

    hit = {"title": "储能系统项目公告", "published_date": "2026-11-24", "content": "搜索摘要",
           "url": "https://static.cninfo.com.cn/finalpage/a.pdf", "raw_content": "原件披露该公司储能系统项目进展。"}
    invalid = [{**hit, "url": url} for url in ("https://news.example.com/a.pdf", "https://cninfo.com.cn.example.com/a.pdf",
                                                "https://www.cninfo.com.cn/index.html")]
    items = _articles([*invalid, {**hit, "raw_content": ""}, {**hit, "raw_content": "与主题无关的披露材料"},
                       {**hit, "published_date": "2026-11-25"}, hit], board="储能概念", source="DeepSeek",
                      since=date(2026, 11, 20), end=date(2026, 11, 24), count=3, filings_only=True)
    assert len(items) == 1 and items[0]["kind"] == "sector_filings"
    assert items[0]["facts"]["excerpt"] == hit["raw_content"] and items[0]["facts"]["url"] == hit["url"]


def test_filing_uses_disclosure_archive_date_over_search_index_date() -> None:
    from client.services.sector_news import _articles

    hit = {"title": "储能项目进展", "content": "搜索摘要", "raw_content": "原件列示储能项目进展。",
           "published_date": "2026-11-26"}
    root = "https://static.cninfo.com.cn/finalpage/"
    rows = [{**hit, "url": root + "2026-08-28/old.PDF"},
            {**hit, "url": root + "2026-11-28/current.PDF", "published_date": "2026-11-24"}]
    items = _articles(rows, board="储能概念", source="Tavily", since=date(2026, 11, 25),
                      end=date(2026, 12, 1), count=3, filings_only=True)
    assert [(item["as_of"], item["facts"]["url"]) for item in items] == [("2026-11-28", rows[1]["url"])]


def test_sector_closed_window_respects_session_and_filing_cutoff() -> None:
    from client.services.report_dates import BEIJING, closed_trade_window
    from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

    days = tuple(date(2026, 11, d) for d in (25, 26, 27, 30)) + (date(2026, 12, 1), date(2026, 12, 2))
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, days)
    morning = datetime(2026, 12, 1, 10, tzinfo=BEIJING)
    assert closed_trade_window(days[-2], 2, now=morning, calendar=calendar) == (days[2], days[3])
    assert closed_trade_window(days[-2], 2, now=morning.replace(hour=15), calendar=calendar) == days[3:5]
    assert closed_trade_window(date(2026, 11, 29), 2, now=morning, calendar=calendar) == days[1:3]
    with pytest.raises(ValueError, match="日历"):
        closed_trade_window(date(2026, 11, 1), 2, now=morning, calendar=calendar)


@pytest.mark.parametrize("public", [True, False])
@pytest.mark.parametrize("missing_day", ["2026-11-27", "2026-12-01"])
def test_equal_length_old_sector_history_is_rechecked(
    monkeypatch: pytest.MonkeyPatch, public: bool, missing_day: str,
) -> None:
    import asyncio
    from client.services.chat_analysis import AnalysisPlan, collect_analysis
    from client.services import report_dates, trading_calendar
    from client.services.report_dates import BEIJING

    expected = ["2026-11-27", "2026-11-30", "2026-12-01"]
    initial = ["2026-11-26", *(day for day in expected if day != missing_day)]
    days = tuple(date.fromisoformat(day) for day in ["2026-11-26", *expected])
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, days)
    monkeypatch.setattr(report_dates, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: verified))
    board = {"code": "BK1128", "name": "CPO概念"}
    calls: list[str] = []
    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append(name)
        dates = initial if name == "get_sector" else expected
        return {"source": "eastmoney", "concept_identity": board, "matched_focus": "CPO", "as_of": dates[-1],
                "data": {**board, "type": "concept", "as_of": dates[-1], "history_read_via": "东方财富",
                         "daily": [{"date": day, "close": n + 10} for n, day in enumerate(dates)]}}
    now = datetime(2026, 12, 1, 16, tzinfo=BEIJING)
    plan = AnalysisPlan.model_validate({"count": 3, "reads": [{"kind": "sector", "focus": "CPO", "required": True}]})
    rows, gaps, _ = asyncio.run(collect_analysis(plan, [], read, today=now.date(), now=now, count=3,
                                                period="1d", allow_public_lookup=public))
    assert calls == (["get_sector", "fetch_concept_history"] if public else ["get_sector"])
    assert rows[0]["as_of"] == (expected[-1] if public else initial[-1])
    if public:
        assert not gaps and rows[0]["facts"]["close_window"]["end"] == expected[-1]
    else:
        assert "close_window" not in rows[0]["facts"]
        assert any(f"当前收盘数据截至 {initial[-1]}" in line and f"缺少 {missing_day}" in line for line in gaps)


def test_explicit_today_before_close_accepts_previous_close_without_a_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from client.services import report_dates, trading_calendar
    from client.services.chat_analysis import AnalysisPlan, collect_analysis

    now = datetime(2026, 12, 1, 10, tzinfo=BEIJING)
    days = [date(2026, 11, 27), date(2026, 11, 30), now.date()]
    verified = trading_calendar.VerifiedTradingDays(trading_calendar.VERIFIED_SOURCE, tuple(days))
    monkeypatch.setattr(report_dates, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: verified))
    plan = AnalysisPlan.model_validate({"count": 2, "date": str(now.date()),
                                        "reads": [{"kind": "sector", "focus": "储能", "required": True}]})
    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert name == "get_sector"
        return {"source": "eastmoney", "matched_focus": "储能", "data": {"code": "BK0989", "name": "储能概念",
                "as_of": str(days[1]), "daily": [{"date": str(day), "close": 100} for day in days[:2]]}}
    rows, gaps, _ = asyncio.run(collect_analysis(plan, [], read, today=now.date(), now=now, period="1d", count=2))
    assert not gaps and rows[0]["facts"]["close_window"]["end"] == "2026-11-30"


def test_news_uses_actual_publication_time_at_the_query_cutoff() -> None:
    from client.services.sector_news import _articles

    cutoff = datetime(2026, 12, 1, 12, tzinfo=BEIJING)
    rows = [{"title": "行业动态", "content": "报道片段", "url": f"https://news.example.com/{hour}",
             "published_date": f"2026-12-01T{hour:02}:00:00Z"} for hour in (3, 5)]
    results = _articles(rows, board="储能概念", source="DeepSeek", since=cutoff.date(), end=cutoff.date(),
                        count=3, checked_at=cutoff)
    assert [item["facts"]["url"] for item in results] == [rows[0]["url"]]


@pytest.mark.parametrize(("term", "matches", "expected"), [
    ("ＣＰＯ板块", [_board("BK1128", "CPO概念")], ["BK1128"]),
    ("共封装光学", [_board("BK1128", "CPO概念")], ["BK1128"]),
    ("储能", [_board("BK0989", "储能概念"), _board("BK2000", "储能产业")], ["BK0989"]),
    ("低空", [_board("BK1166", "低空经济")], ["BK1166"]),
    ("卫星", [_board("BK0629", "卫星导航"), _board("BK0921", "卫星互联网")], ["BK0629", "BK0921"]),
    ("机器人", [_board("300024", "机器人", "AStock"), _board("BK1408", "机器人")], ["BK1408"]),
    ("光模块", [_board("BK1128", "CPO概念")], []),
])
def test_resolves_only_real_distinct_boards(
    monkeypatch: pytest.MonkeyPatch, term: str, matches: list[dict[str, str]], expected: list[str],
) -> None:
    monkeypatch.setattr(concepts, "_suggest", lambda _: matches)

    resolved = concepts.resolve_concepts(term)

    assert [item.code for item in resolved] == expected


@pytest.mark.parametrize(("stamp", "accepted"), [("2026-12-03T15:39:57+08:00", True),
                                                 ("2026-12-02T15:39:57+08:00", False),
                                                 ("2026-12-03T10:00:00+08:00", False)])
def test_previous_close_snapshot_binds_to_requested_session(monkeypatch: pytest.MonkeyPatch, stamp: str, accepted: bool) -> None:
    """跨过自然日后，精确对日的收盘快照仍可描述该日，但不能生成历史序列。"""
    board = concepts.ConceptSector("BK1128", "CPO概念")
    monkeypatch.setattr(concepts, "latest_started_trade_date", lambda *_: date(2026, 12, 3))
    monkeypatch.setattr(concepts, "_daily_bars", lambda *args, **kwargs: [])
    monkeypatch.setattr(concepts, "_board_snapshot", lambda *_: {"as_of": stamp, "close": 6643.45,
                        "price_basis": "盘中快照" if "T10" in stamp else "收盘后快照"})
    result = concepts.concept_performance(board, trade_date=date(2026, 12, 3),
                                          now=datetime(2026, 12, 4, 0, 30, tzinfo=BEIJING))
    if accepted:
        assert result["data"]["as_of"] == stamp and result["data"]["close"] == 6643.45
        assert result["data"]["daily"] == [] and "daily_gap" in result["data"]
    else:
        assert result.get("error") and "data" not in result


def test_historical_board_keeps_only_requested_days(monkeypatch: pytest.MonkeyPatch) -> None:
    board = concepts.ConceptSector("BK0989", "储能概念")
    requests: list[dict[str, Any]] = []

    def read_history(url: str, params: dict[str, str | int]) -> dict[str, Any]:
        requests.append(params)
        return {"data": {"code": board.code, "name": board.name, "klines": [
            "2026-11-24,99,100,102,98,1000,1200000,4,1,1,0.2",
            "2026-11-25,100,102,103,99,1000,1500000,4,2,2,0.4",
            "2026-11-26,102,103,104,101,1000,1600000,3,1,1,0.5",
        ]}}

    monkeypatch.setattr(concepts, "_json_get", read_history)

    result = concepts.concept_performance(
        board, trade_date=date(2026, 11, 25), start_date=date(2026, 11, 24),
        now=datetime(2026, 11, 26, 11, tzinfo=BEIJING),
    )

    assert requests[0]["end"] == "20261125"
    assert len(requests) == 1
    assert result["as_of"] == "2026-11-25"
    assert result["data"]["change_pct"] == 2
    assert result["data"]["price_basis"] == "收盘日线"
    assert [bar["date"] for bar in result["data"]["daily"]] == ["2026-11-24", "2026-11-25"]


@pytest.mark.parametrize("start", [None, date(2026, 12, 2)])
def test_short_history_reads_one_page_and_delivers_only_requested_closes(start: date | None) -> None:
    board = concepts.ConceptSector("BK1036", "半导体")
    days = ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]
    requests: list[dict[str, str | int]] = []

    def read_page(url: str, params: dict[str, str | int]) -> dict[str, Any]:
        requests.append(params)
        return {"data": {"code": board.code, "name": board.name,
                         "klines": [f"{day},99,100,102,98,1000,1200000,4,1,1,0.2" for day in days]}}

    bars = concepts._daily_bars(board, date(2026, 12, 3), start, 2, get_payload=read_page)

    assert len(requests) == 1 and requests[0]["lmt"] == 5 and "beg" not in requests[0]
    assert requests[0]["end"] == "20261203"
    assert [bar["date"] for bar in bars] == days[-2:]


@pytest.mark.parametrize("second_page", ["valid", "repeat", "wrong_date"])
def test_member_snapshot_paginates_and_preserves_same_day_coverage(monkeypatch: pytest.MonkeyPatch, second_page: str) -> None:
    """读取所有页并按同日证券身份去重，缺页或错日不能输出全板块统计。"""
    now = datetime(2026, 11, 26, 15, 10, tzinfo=BEIJING)
    board = concepts.ConceptSector("BK1166", "低空经济")
    calls: list[int] = []

    def page(url: str, params: dict[str, str | int]) -> dict[str, Any]:
        index = int(params["pn"])
        calls.append(index)
        codes = range(600000, 600100) if index == 1 else range(600100, 600102)
        if index == 2 and second_page == "repeat":
            codes = range(600000, 600002)
        stamp = now.timestamp() - (86400 if index == 2 and second_page == "wrong_date" else 0)
        return {"data": {"total": 102, "diff": [
            {"f12": str(code), "f14": f"证券{code}", "f2": 10, "f3": (-1 if code % 2 else 1), "f124": stamp}
            for code in codes]}}

    monkeypatch.setattr(concepts, "_json_get", page)

    result = concepts.read_concept_close_members(board, now.date(), now=now)

    assert calls == [1, 2] and result["member_count"] == 102
    if second_page == "valid":
        assert result["dated_member_count"] == len(result["close_members"]) == 102
        assert result["up_count"] == result["down_count"] == 51
    else:
        assert result["dated_member_count"] == 100 and "member_gap" in result
        assert "up_count" not in result


def test_snapshot_only_never_dispatches_daily_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """只取快照时不向历史通道发请求，真实快照不符指定日期时明确返回缺口。"""
    board = concepts.ConceptSector("BK1166", "低空经济")
    now = datetime(2026, 11, 26, 15, tzinfo=BEIJING)
    monkeypatch.setattr(concepts, "_daily_bars", lambda *args: pytest.fail("单快照派发了日线"))
    monkeypatch.setattr(concepts, "_board_snapshot", lambda *args: {"close": 123.45, "as_of": now.isoformat()})
    monkeypatch.setattr(concepts, "_member_snapshot", lambda *args: {"up_count": 1})
    result = concepts.concept_performance(board, trade_date=now.date(), now=now, snapshot_only=True)
    assert result["data"]["close"] == 123.45 and "daily" not in result["data"]
    result = concepts.concept_performance(board, trade_date=date(2026, 11, 25), now=now, snapshot_only=True)
    assert "error" in result and "data" not in result


def test_daily_only_does_not_request_board_or_member_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    """限定日线时板块报价和成分股都不访问，涨跌来源只能是历史日线。"""
    board = concepts.ConceptSector("BK1166", "低空经济")
    now = datetime(2026, 11, 26, 16, tzinfo=BEIJING)
    monkeypatch.setattr(concepts, "_board_snapshot", lambda *args: pytest.fail("日线模式读取了报价"))
    monkeypatch.setattr(concepts, "_member_snapshot", lambda *args: pytest.fail("日线模式读取了成分"))
    bars = [{"date": "2026-11-26", "close": 123.45, "amount": 45, "change_pct": -0.3}]
    monkeypatch.setattr(concepts, "_daily_bars", lambda *args: bars)
    result = concepts.concept_performance(board, now=now, daily_only=True)
    assert result["data"]["daily"] == bars and result["data"]["price_basis"] == "收盘日线"
    assert "up_count" not in result["data"]


def test_single_snapshot_does_not_claim_a_daily_series(monkeypatch: pytest.MonkeyPatch) -> None:
    board = concepts.ConceptSector("BK1166", "低空经济")
    now = datetime(2026, 11, 26, 11, tzinfo=BEIJING)

    def fetch(url: str, params: dict[str, str | int]) -> dict[str, Any]:
        if url == concepts._QUOTE_URL:
            return {"data": {"f57": board.code, "f58": board.name, "f43": 123.45, "f48": 10000,
                             "f170": 0.3, "f86": now.timestamp()}}
        if url == concepts._DAILY_URL:
            raise concepts.MarketReadError("source_unavailable")
        return {"data": {"total": 2, "diff": [
            {"f12": "600000", "f14": "同日成分", "f2": 10, "f3": 1, "f124": now.timestamp()},
            {"f12": "600001", "f14": "过期成分", "f2": 10, "f3": -1, "f124": now.timestamp() - 86400},
        ]}}

    monkeypatch.setattr(concepts, "_json_get", fetch)

    result = concepts.concept_performance(board, now=now)

    assert result["data"]["price_basis"] == "盘中快照"
    assert result["data"]["daily"] == [] and "daily_gap" in result["data"]
    assert result["data"]["dated_member_count"] == 1 and "down_count" not in result["data"]


def test_fetch_reads_same_board_and_excludes_today_open_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    board = concepts.ConceptSector("BK1166", "低空经济")
    now = datetime(2026, 11, 26, 11, tzinfo=BEIJING)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-search-key")

    def post(url: str, *, headers: dict[str, str], json: dict[str, str], timeout: float) -> httpx.Response:
        assert url == "https://api.deepseek.com/v1/tools/fetch"
        assert headers["Authorization"] == "Bearer test-search-key"
        target = urlsplit(json["url"])
        assert target.hostname == "push2his.eastmoney.com"
        assert parse_qs(target.query)["secid"] == ["90.BK1166"]
        assert parse_qs(target.query)["end"] == ["20261125"]
        return httpx.Response(200, json={"content": content})

    content = json.dumps({"rc": 0, "data": {"code": board.code, "name": board.name, "klines": [
        "2026-11-24,99,100,102,98,1000,1200000,4,1,1,0.2",
        "2026-11-25,100,102,103,99,1000,1500000,4,2,2,0.4",
        "2026-11-26,102,103,104,101,1000,1600000,3,1,1,0.5",
    ]}})
    monkeypatch.setattr(httpx, "post", post)
    result = concepts.fetch_concept_history(board.code, board.name, "2026-11-26", count=3, now=now)

    assert result["as_of"] == "2026-11-25"
    assert result["data"]["price_basis"] == "收盘日线"
    assert [bar["date"] for bar in result["data"]["daily"]] == ["2026-11-24", "2026-11-25"]


def test_public_suggest_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    """公共名称查询仅发送搜索词、类型和条数。"""
    response = {"QuotationCodeTable": {"Data": []}}
    getter = Mock(return_value=response)
    monkeypatch.setattr(concepts, "_json_get", getter)
    concepts._suggest("银行")
    assert set(getter.call_args.args[1]) == {"input", "type", "count"}
