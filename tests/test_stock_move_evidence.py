"""个股涨跌的公告及新闻取证契约。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest
from pymysql import OperationalError

from client.services import stock_move_evidence as evidence
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError


def at(day: int, hour: int = 15) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=BEIJING)


def announcement(day: int, title: str, ident: str,
                 hour: int | None = None, source: str = "cninfo", symbol: str = "603232.SH") -> Disclosure:
    venue = "static.cninfo.com.cn" if source == "cninfo" else "disc.static.szse.cn"
    return Disclosure(source, ident, symbol, title, at(day).date(), at(day, hour) if hour is not None else None,
                      f"https://{venue}/notice/{ident}.PDF")


@pytest.fixture(autouse=True)
def without_archive_or_articles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence, "_archived_official", lambda *_: [])
    monkeypatch.setattr(evidence, "_archived_news", lambda *_: [])
    monkeypatch.setattr(evidence, "_public_news", lambda *_: ([], {"status": "partial", "complete": False}, []))


def test_strict_cutoff_blocks_late_material_and_same_day_date_only(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [announcement(5, "股票交易异常波动公告", "065"),
            announcement(7, "当日日期粒度风险提示", "068"),
            announcement(7, "已知盘后提示", "069", 19),
            announcement(8, "后发风险提示", "066")]
    reads: list[str] = []

    def read_doc(url: str) -> evidence.NoticeText:
        reads.append(url)
        return evidence.NoticeText("2026-065", "公司核实了异常波动情况。")

    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: (rows, True))
    monkeypatch.setattr(evidence, "_read_notice", lambda url, _: read_doc(url))

    result = evidence.read_stock_move_evidence("603232.SH", "格尔软件", date(2026, 12, 2), at(7),
                                               now=at(8, 20), known_at=at(7), local_only=False,
                                               claim="2026-066号风险提示")

    assert [item["notice_no"] for item in result["events"]] == ["2026-065"]
    assert reads == [rows[0].url]
    assert result["after_close"] == []
    assert result["excluded"] == {"later": 2, "uncertain": 1}
    assert result["claim_result"]["state"] == "unverified_at_cutoff"
    assert "后发风险提示" not in repr(result) and "已知盘后提示" not in repr(result)


def test_ordinary_review_separates_after_close_without_promoting_unknown_time(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [announcement(7, "股票交易风险提示", "066", 19),
            announcement(7, "会计更正公告", "067")]
    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: (rows, True))
    monkeypatch.setattr(evidence, "_read_notice", lambda *_: evidence.NoticeText(None, "发行人说明。"))

    result = evidence.read_stock_move_evidence("603232.SH", "格尔软件", date(2026, 12, 2), at(7),
                                               now=at(8, 20), known_at=None, local_only=False, claim=None)

    assert [event["timing"] for event in result["events"]] == ["uncertain"]
    assert [event["timing"] for event in result["after_close"]] == ["later"]
    assert result["coverage"]["official"]["complete"] is False


def test_requested_after_close_original_is_confirmed_as_later_only(monkeypatch: pytest.MonkeyPatch) -> None:
    row = announcement(8, "股票交易风险提示公告", "066")
    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: ([row], True))
    monkeypatch.setattr(evidence, "_read_notice", lambda *_: evidence.NoticeText("2026-066", "正式风险提示。"))

    result = evidence.read_stock_move_evidence("603232.SH", "格尔软件", date(2026, 12, 2), at(7),
                                               now=at(8, 20), known_at=None, local_only=False, claim="2026-066")

    assert result["events"] == []
    assert result["after_close"][0]["notice_no"] == "2026-066"
    assert result["claim_result"]["state"] == "after_close"


def test_official_directory_outage_reuses_independent_exchange_original(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = announcement(5, "关于前期会计差错更正的公告", "1225273122", 19, "szse", "000858.SZ")
    called: list[str] = []

    def directory(source: str, *_: Any) -> tuple[list[Disclosure], bool]:
        called.append(source)
        if source == "cninfo":
            raise MarketReadError("source_unavailable")
        return [fallback], True

    monkeypatch.setattr(evidence, "fetch_disclosures", directory)
    monkeypatch.setattr(evidence, "_read_notice", lambda *_: evidence.NoticeText("2026-011", "公司董事会审议通过会计差错更正。"))

    result = evidence.read_stock_move_evidence("000858.SZ", "五粮液", date(2026, 12, 2), at(7),
                                               now=at(8), known_at=None, local_only=False, claim="会计更正")

    assert called == ["cninfo", "szse"]
    assert result["events"][0]["url"] == fallback.url
    assert result["events"][0]["notice_no"] == "2026-011"
    assert result["claim_result"]["state"] == "verified_disclosure"
    assert any(item["source"] == "cninfo" and item["status"] == "unavailable" for item in result["attempts"])


def test_body_outage_requires_same_official_id_for_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    original = announcement(5, "关于前期会计差错更正的公告", "1225273122", 19, "cninfo", "000858.SZ")
    mirror = announcement(5, "关于前期会计差错更正的公告", "1225273122", 19, "szse", "000858.SZ")
    unrelated = announcement(5, "关于前期会计差错更正的公告", "wrong", 19, "szse", "000858.SZ")

    def directory(source: str, *_: Any) -> tuple[list[Disclosure], bool]:
        return ([original] if source == "cninfo" else [unrelated, mirror]), True

    def read_doc(url: str, _: str) -> evidence.NoticeText:
        if url == original.url:
            raise MarketReadError("source_unavailable")
        assert url == mirror.url
        return evidence.NoticeText("2026-011", "公司董事会审议通过会计差错更正。")

    monkeypatch.setattr(evidence, "fetch_disclosures", directory)
    monkeypatch.setattr(evidence, "_read_notice", read_doc)
    result = evidence.read_stock_move_evidence("000858.SZ", "五粮液", date(2026, 12, 2), at(7),
                                               now=at(8), known_at=None, local_only=False, claim="会计更正")

    assert result["events"][0]["url"] == mirror.url
    assert result["events"][0]["verified_body"] is True


def test_index_only_does_not_fabricate_body_or_public_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    local = evidence.MoveSource("official", "cninfo", "股票交易异常波动公告", "https://static.cninfo.com.cn/old.pdf",
                                date(2026, 12, 5), None, at(5, 21))
    monkeypatch.setattr(evidence, "_archived_official", lambda *_: [local])

    def denied(*_: Any) -> Any:
        pytest.fail("仅本机时禁止公开读取")

    monkeypatch.setattr(evidence, "fetch_disclosures", denied)
    monkeypatch.setattr(evidence, "_read_notice", denied)
    monkeypatch.setattr(evidence, "_public_news", denied)
    result = evidence.read_stock_move_evidence("603232.SH", "格尔软件", date(2026, 12, 2), at(7),
                                               now=at(8), known_at=at(7), local_only=True, claim="异常波动")

    assert result["events"][0]["verified_body"] is False
    assert result["coverage"]["official"]["complete"] is False
    assert result["claim_result"]["state"] != "verified_disclosure"


def test_database_errors_leave_public_and_official_evidence_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_: Any) -> Any:
        raise OperationalError(1146, "缺存档")

    monkeypatch.setattr(evidence, "_archived_official", missing)
    monkeypatch.setattr(evidence, "_archived_news", missing)
    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: ([], True))
    result = evidence.read_stock_move_evidence("603232.SH", "格尔软件", date(2026, 12, 2), at(7),
                                               now=at(8), known_at=at(7), local_only=False, claim=None)

    assert result["coverage"]["official"]["complete"] is True
    assert result["coverage"]["news"]["complete"] is False
    assert result["events"] == []


def test_notice_dates_are_bound_to_one_verified_document(monkeypatch: pytest.MonkeyPatch) -> None:
    row = announcement(5, "实施其他风险警示暨股票停复牌的提示性公告", "2", None, symbol="300670.SZ")
    text = ("公司股票自2026年12月7日（星期一）开市起停牌一天，将于2026年12月8日（星期二）开市起复牌。"
            "公司股票自2026年12月8日开市起被实施其他风险警示。")
    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: ([row], True))
    monkeypatch.setattr(evidence, "_read_notice", lambda *_: evidence.NoticeText("2026-051", text))
    result = evidence.read_stock_move_evidence("300670.SZ", "大烨智能", date(2026, 12, 2), at(8),
                                               now=at(8, 20), known_at=None, local_only=False, claim=None)

    assert result["resumption"]["suspended_on"] == "2026-12-07"
    assert result["resumption"]["resumed_on"] == "2026-12-08"
    assert result["resumption"]["evidence_url"] == row.url


@pytest.mark.parametrize("claim", ["重新收购华鲲振宇了", "是华鲲振宇这笔老交易有新消息了吗？", "华鲲振宇这笔交易有新进展吗"])
def test_old_termination_is_claim_context_and_not_new_catalyst(monkeypatch: pytest.MonkeyPatch, claim: str) -> None:
    row = Disclosure("cninfo", "1219675794", "000628.SZ", "关于终止本次发行股份及支付现金购买资产的公告",
                     date(2024, 4, 19), None, "https://static.cninfo.com.cn/1219675794.PDF")
    monkeypatch.setattr(evidence, "fetch_disclosures", lambda *_: ([], True))
    monkeypatch.setattr(evidence, "_target_announcements", lambda *_: [row])
    monkeypatch.setattr(evidence, "_read_notice", lambda *_: evidence.NoticeText(
        "2024-25", "同意公司终止本次发行股份及支付现金购买资产。交易标的为四川华鲲振宇智能科技有限责任公司70%的股权。"))

    result = evidence.read_stock_move_evidence("000628.SZ", "高新发展", date(2026, 12, 2), at(7),
                                               now=at(8), known_at=None, local_only=False, claim=claim)

    assert result["claim_result"]["state"] == "prior_terminated"
    assert result["claim_result"]["evidence_url"] == row.url
    assert result["events"][0]["timing"] == "context"
    assert result["events"][0]["evidence_grade"] == "context"


def test_named_deal_progress_looks_up_original_history_but_generic_news_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[float] = []
    original = announcement(5, "关于终止交易事项的公告", "original", symbol="000628.SZ")

    def scoped_read(_read: Any, budget: float) -> list[Disclosure]:
        calls.append(budget)
        return [original]

    monkeypatch.setattr(evidence, "within_read_budget", scoped_read)
    end = date(2026, 12, 4)

    assert evidence._target_announcements("000628.SZ", "公司有没有新消息", end) == []
    assert calls == []
    assert evidence._target_announcements("000628.SZ", "华鲲振宇这笔老交易有新消息了吗？", end) == [original]
    assert calls == [5.0]


def test_public_news_requires_an_article_url_and_a_publication_header(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.tools import search_tool

    original = "https://www.cnstock.com/commonDetail/839341"
    list_page = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllNewsStock.php?Page=2&symbol=sh603232#1"
    quote_page = "https://www.stcn.com/quotes/index/sh603232.html"
    undated_article = "https://www.stcn.com/article/detail/4365782.html"
    source_header = "# 格尔软件提示风险\n\n来源：上海证券报·中国证券网\n\n2026-12-07 18:12\n\n稿件正文。"
    untimed = "# 格尔软件提示风险\n\n公司在2026-12-07 18:12发布公告。"
    rows = [
        {"title": "格尔软件提示风险", "url": url, "raw_content": body, "published_date": "2026-12-07"}
        for url, body in ((original, source_header), (list_page, source_header), (quote_page, source_header),
                          (undated_article, untimed))
    ]
    monkeypatch.setattr(search_tool, "search_deepseek_news", lambda *_: {"ok": True, "data": {"results": rows}})

    result = evidence._from_public_search("603232.SH", "格尔软件", date(2026, 12, 4), at(8))

    assert [item.url for item in result] == [original]
    assert result[0].published_at == datetime(2026, 12, 7, 18, 12, tzinfo=BEIJING)
