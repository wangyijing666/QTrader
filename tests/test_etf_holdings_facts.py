"""Spec 132 的正式 ETF 报告和费率原文解析用例。"""
from dataclasses import replace
from datetime import date, datetime

import pytest

from client.services.etf_disclosure_sources import EtfDocument
from client.services.etf_holdings_facts import parse_etf_fees, parse_etf_product, parse_etf_report
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

_SYMBOL = "588410.SH"
_NAME = "鹏华中证科创创业人工智能交易型开放式指数证券投资基金"
_END = date(2026, 9, 30)


def _document(pages: tuple[str, ...], title: str, code: str = _SYMBOL) -> EtfDocument:
    """按正式正文读对象固定来源回执。"""
    return EtfDocument(
        Disclosure("sse", "1234", code, title, date(2026, 10, 26), None, "https://www.sse.com.cn/report.pdf"),
        pages, "test-sha", datetime(2026, 10, 28, 14, 30, tzinfo=BEIJING), "content_match", "test-text-sha",
        {"url": "https://www.sse.com.cn/official-report.pdf", "revision": "original"},
    )


@pytest.fixture
def report() -> EtfDocument:
    """组合跨页的定期报告表，保留可校验的独立投资范围。"""
    cover = f"{_NAME}\n2026年第3季度报告\n2026 年 9 月 30 日\n基金管理人：鹏华基金管理有限公司"
    product = "§2 基金产品概况\n基金主代码 588410\n业绩比较基准 中证科创创业人工智能指数收益率"
    finance = "§3 主要财务指标\n3.1 主要财务指标\n单位：人民币元\n4.期末基金资产净值 126,108,038.92"
    index = (
        "5.2.1 报告期末指数投资按行业分类的境内股票投资组合\n"
        "代码 行业类别 公允价值（元） 占基金资产净值比例(%)\n"
        "A 农、林、牧、渔业 - -\nC 制造业 72,159,175.43 57.22\nI\n"
        "信息传输、软件和信息技术\n服务业 50,471,193.67 40.02\n合计 122,630,369.10 97.24\n"
        "5.3.1 报告期末指数投资按公允价值占基金资产净值比例大小排序的前十名股票投\n"
    )
    active_heading = (
        "5.3.2 报告期末积极投资按公允价值占基金资产净值比例大小排序的前五名股票投\n"
        "资明细"
    )
    rows = "\n".join(
        f"{rank} {688000 + rank:06d} 股票{rank} 100 {101 - rank:,.2f} {11 - rank}.00"
        for rank in range(1, 11)
    )
    holdings = (
        "第 5 页共 7 页\n资明细\n序号 股票代码 股票名称 数量（股） 公允价值（元） "
        "占基金资产净值比\n例（%）\n" + rows + "\n" + active_heading
    )
    more = (
        "序号 股票代码 股票名称 数量 公允价值（元） 占基金资产净值比例(%)\n"
        "1 301666 大普微-UW 1 72,188.52 0.06\n"
        "2 688001 股票1 1 1.00 0.01\n3 300442 股票3 1 1.00 0.01\n"
        "4 688802 股票4 1 1.00 0.01\n5 688828 股票五 1 1.00 0.01\n"
        "5.4 报告期末按债券品种分类的债券投资组合"
    )
    return _document((cover, product, finance, index, holdings, more), f"{_NAME}2026年第3季度报告")


def test_split_holdings_industry_and_field_evidence(report: EtfDocument) -> None:
    facts = parse_etf_report(report, symbol=_SYMBOL, report_end=_END)

    assert facts["product"]["index_name"]["value"] == "中证科创创业人工智能指数"
    assert facts["product"]["index_code"]["value"] == "932456"
    assert facts["product"]["name"]["value"] == _NAME
    assert facts["product"]["exchange"]["value"] == "上海证券交易所"
    assert facts["net_assets"]["value"] == "126108038.92"
    assert facts["net_assets"]["evidence"]["page"] == 3
    assert facts["net_assets"]["evidence"]["report_end"] == "2026-09-30"
    assert facts["net_assets"]["evidence"]["verification"] == "content_match"
    assert facts["net_assets"]["evidence"]["text_sha256"] == "test-text-sha"
    assert facts["net_assets"]["evidence"]["url"] == "https://www.sse.com.cn/official-report.pdf"
    assert facts["net_assets"]["evidence"]["catalog_url"] == "https://www.sse.com.cn/report.pdf"

    index, active = facts["holding_lists"]
    assert (index["scope"], index["limit"], index["complete"], index["basis"]) == ("index", 10, True, "fund_nav")
    assert index["weight_sum_pct"] == "55.00"
    assert index["rows"][0]["evidence"]["page"] == 5
    assert index["rows"][0]["symbol"] == "688001.SH"
    assert index["rows"][0]["raw_weight"] == "10.00"
    assert active["scope"] == "active"
    assert [row["symbol"] for row in active["rows"]][:2] == ["301666.SZ", "688001.SH"]
    assert active["rows"][0]["evidence"]["page"] == 6

    industry = facts["industries"][0]
    assert industry["scope"] == "index"
    assert industry["rows"][1]["name"] == "信息传输、软件和信息技术服务业"
    assert industry["rows"][1]["weight_pct"] == "40.02"


def test_wrong_code_or_period_never_generates_facts(report: EtfDocument) -> None:
    with pytest.raises(ValueError):
        parse_etf_report(report, symbol="588000.SH", report_end=_END)
    with pytest.raises(ValueError):
        parse_etf_report(report, symbol=_SYMBOL, report_end=date(2026, 6, 30))

    pages = (*report.pages[:1], report.pages[1].replace("588410", "588000"), *report.pages[2:])
    with pytest.raises(ValueError):
        parse_etf_report(replace(report, pages=pages), symbol=_SYMBOL, report_end=_END)


def test_malformed_rank_and_non_nav_basis_keep_verifiable_names(report: EtfDocument) -> None:
    pages = (*report.pages[:4], report.pages[4]
             .replace("占基金资产净值比", "占基金总资产比")
             .replace("9 688009 股票9 100 92.00 2.00", "9 688009 股票9 未能读取"), report.pages[5])

    table = parse_etf_report(replace(report, pages=pages), symbol=_SYMBOL, report_end=_END)["holding_lists"][0]

    assert table["complete"] is False
    assert table["basis"] is None
    assert table["rows"][0]["weight_pct"] is None
    assert table["rows"][0]["name"] == "股票1"
    assert table["rows"][0]["raw_weight"] == "10.00"
    assert table["weight_sum_pct"] is None


def test_duplicate_stock_fails_full_coverage_without_merging_rows(report: EtfDocument) -> None:
    changed = report.pages[4].replace("2 688002 股票2", "2 688001 股票1")
    pages = (*report.pages[:4], changed, report.pages[5])

    table = parse_etf_report(replace(report, pages=pages), symbol=_SYMBOL, report_end=_END)["holding_lists"][0]

    assert table["complete"] is False
    assert table["weight_sum_pct"] is None
    assert [row["symbol"] for row in table["rows"][:2]] == ["688001.SH", "688001.SH"]


def test_holdings_support_a_shares_listed_on_beijing_exchange(report: EtfDocument) -> None:
    changed = report.pages[4].replace("1 688001 股票1", "1 920001 京市样本")
    pages = (*report.pages[:4], changed, report.pages[5])

    table = parse_etf_report(replace(report, pages=pages), symbol=_SYMBOL, report_end=_END)["holding_lists"][0]

    assert table["complete"] is True
    assert table["rows"][0]["symbol"] == "920001.BJ"


def test_full_table_reports_first_ten_at_the_original_scope(report: EtfDocument) -> None:
    pages = (
        report.pages[0].replace("第3季度", "中期").replace("9 月 30", "6 月 30"),
        report.pages[1],
        "§3 主要会计数据和财务指标\n3.1 主要会计数据和财务指标\n金额单位：人民币元\n"
        "3.1.1 期间数据和指标\n3.1.2 期末数据和指标 报告期末(2026年6月30日)\n"
        "期末基金资产净值 159,955,710.20",
        "7.3 期末按公允价值占基金资产净值比例大小排序的所有股票投资明细",
        report.pages[4].split("5.3.2", 1)[0] + "\n11 688980 股票十一 50 89.00 0.01\n7.4 报告期内股票组合的重大变动",
    )

    facts = parse_etf_report(
        replace(report, article=replace(report.article, title=f"{_NAME}2026年中期报告"), pages=pages),
        symbol=_SYMBOL, report_end=date(2026, 6, 30),
    )

    assert facts["net_assets"]["value"] == "159955710.20"
    assert facts["net_assets"]["raw_unit"] == "人民币元"
    assert len(facts["holding_lists"]) == 1
    table = facts["holding_lists"][0]
    assert table["scope"] == "all"
    assert table["complete"] is True
    assert table["disclosure_range"] == "all_reported"
    assert len(table["rows"]) == 10


def test_official_fee_adjustment_applies_only_to_its_funds() -> None:
    title = "华夏基金管理有限公司关于调低旗下8只基金管理费率、托管费率并修订基金合同的公告"
    document = _document((
        f"{title}\n基金管理人决定自2024 年 11 月 20 日起，调低旗下部分公募基金的管理费率、托管费率。\n"
        "一、基金范围\n序号 基金全称 基金简称 基金代码/基金主代码\n"
        "3 华夏上证科创板50成份交易型开放式指数证券投资基金\n华夏科创50ETF\n588000\n"
        "二、调低基金费率情况\n调低费率类型 调整前（年费率） 调整后（年费率）\n"
        "管理费率 0.50% 0.15%\n托管费率 0.10% 0.05%",
        "修订内容自 2024 年 11 月 20 日起生效。",
    ), title, "588000.SH")

    fee, = parse_etf_fees(document, symbol="588000.SH")

    assert fee["kind"] == "adjustment"
    assert fee["effective_on"] == "2024-11-20"
    assert fee["effective_on_evidence"]["page"] == 1
    assert fee["management_fee_pct"]["value"] == "0.15"
    assert fee["custody_fee_pct"]["value"] == "0.05"
    assert fee["previous_management_fee_pct"]["value"] == "0.50"
    assert fee["previous_custody_fee_pct"]["value"] == "0.10"
    assert fee["management_fee_pct"]["evidence"]["page"] == 1
    mismatched = replace(document, article=replace(document.article, code="588080.SH"))
    assert parse_etf_fees(mismatched, symbol="588080.SH") == []


def test_product_summary_separates_contract_fees_from_trading_fees() -> None:
    title = f"{_NAME}基金产品资料概要（更新）"
    document = _document((
        f"{title}\n送出日期：2026年9月4日\n一、产品概况\n"
        "基金简称 鹏华ETF 基金代码 588410\n基金管理人 鹏华基金管理有限公司\n"
        "本基金的标的指数为中证科创创业人工智能指数，投资目标为紧密跟踪。",
        "三、投资本基金涉及的费用\n基金申购佣金 0.80%\n"
        "（二）基金运作相关费用\n费用类别 收费方式/年费率或金额 收取方\n"
        "管理费 0.50% 基金管理人\n托管费 0.10% 基金托管人",
    ), title)

    fee, = parse_etf_fees(document, symbol=_SYMBOL)
    product = parse_etf_product(document, symbol=_SYMBOL)

    assert fee["kind"] == "summary"
    assert fee["effective_on"] is None
    assert fee["management_fee_pct"]["value"] == "0.50"
    assert fee["custody_fee_pct"]["value"] == "0.10"
    assert fee["custody_fee_pct"]["evidence"]["url"] == "https://www.sse.com.cn/official-report.pdf"
    assert product["manager"]["value"] == "鹏华基金管理有限公司"
    assert product["index_code"]["value"] == "932456"


def test_prospectus_rates_retain_document_page_and_annual_formula() -> None:
    title = f"{_NAME}招募说明书"
    document = _document((
        f"{title}\n基金代码：588410",
        "基金的费用\n本基金的管理费按前一日基金资产净值的0.50%年\n"
        "费率计提。\n本基金的托管费按照前一日的基金资产净值0.10%的年费率计提。",
    ), title)

    fee, = parse_etf_fees(document, symbol=_SYMBOL)

    assert fee["kind"] == "prospectus"
    assert fee["management_fee_pct"]["value"] == "0.50"
    assert fee["management_fee_pct"]["evidence"]["page"] == 2
    assert fee["custody_fee_pct"]["value"] == "0.10"


def test_tracking_sentence_identifies_shenzhen_etf_index_and_original_page() -> None:
    name = "易方达创业板交易型开放式指数证券投资基金"
    title = f"{name}2026年第3季度报告"
    document = _document((
        f"{name}\n2026年第3季度报告\n2026年9月30日\n基金管理人：易方达基金管理有限公司",
        "§2 基金产品概况\n基金主代码 159915",
        "业绩比较基准 本基金业绩比较基准为标的指数收益率，即创业\n板指数收益率。",
        "", "", "", "本基金跟踪的标的指数，具体详见基金合同。",
        "本基金跟踪创业板指数，该指数由深圳证券交易所创业板中市值大、流动性好的证券组成。",
    ), title, "159915.SZ")

    product = parse_etf_report(document, symbol="159915.SZ", report_end=_END)["product"]

    assert product["index_name"]["value"] == "创业板指数"
    assert product["index_name"]["evidence"]["page"] == 8
    assert product["exchange"]["value"] == "深圳证券交易所"
