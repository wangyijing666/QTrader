"""上市公司经营表原文的解析和身份校验。"""

import pytest

from client.services.market_read_budget import MarketReadError
from client.services.operating_report_pdf import _prior_comparability, _read_document, parse_operating_pages


def test_跨页收入构成与毛利表保留各列原始证据() -> None:
    pages = [
        "宁德时代新能源科技股份有限公司\n2025年年度报告\n股票代码 300750",
        "（1）营业收入构成\n单位：千元\n营业收入合计 423,701,834 100.00% 362,012,554 100.00% 17.04%\n"
        "分产品\n动力电池系统 316,506,369 74.70% 253,041,337 69.90% 25.08%\n"
        "储能电池系统 62,439,820 14.74% 57,290,460 15.83% 8.99%\n"
        "电池材料及回收 21,860,936 5.16% 28,699,935 7.93% -23.83%",
        "宁德时代新能源科技股份有限公司 2025年年度报告全文\n"
        "电池矿产资源 5,978,096 1.41% 5,493,003 1.52% 8.83%\n"
        "其他业务 16,916,612 3.99% 17,487,818 4.83% -3.27%\n"
        "（2）占公司营业收入或营业利润10%以上的行业、产品、地区、销售模式的情况\n"
        "单位：千元\n分产品\n储能电池系统 62,439,820 45,763,689 26.71% 8.99% 9.18% -0.13%",
    ]

    tables = parse_operating_pages(pages, {"symbol": "300750.SZ", "report_period": "2025-12-31"})

    table = next(table for table in tables if table["dimension"] == "product")
    row = next(row for row in table["rows"] if row["item"] == "储能电池系统")
    assert table["complete"] and len(table["rows"]) == 5
    assert table["total_revenue"] == "423701834000"
    assert row["cost"] == "45763689000"
    assert row["raw_fields"]["revenue"]["page"] == 2
    assert row["raw_fields"]["cost"]["page"] == 3
    assert row["raw_fields"]["cost"]["unit"] == "千元"


def test_错误报告期在抽取经营表前拒绝() -> None:
    pages = ["宁德时代新能源科技股份有限公司\n2025年年度报告\n股票代码 300750"]
    filing = {"symbol": "300750.SZ", "report_period": "2025-06-30"}

    with pytest.raises(ValueError, match="报告期"):
        parse_operating_pages(pages, filing)


def test_收入合计与子产品的分项证据和层级来自各自的原表() -> None:
    pages = [
        "宜宾五粮液股份有限公司\n2025年度报告\n股票代码 000858",
        "1、不同模式、不同产品的营业收入、营业成本、毛利率情况\n单位：元\n产品分类\n"
        "酒类产品 37,103,992,232.59 6,027,808,125.55 83.75% -55.36% -59.24% 1.54%\n"
        "其中：五粮液产品 27,936,099,726.56 2,919,602,981.19 89.55% -58.84% -66.86% 2.53%\n"
        "其他酒产品 9,167,892,506.03 3,108,205,144.36 66.10% -39.89% -47.99% 5.29%",
        "（1）营业收入构成\n单位：元\n"
        "营业收入合计 40,528,509,770.23 100.00% 89,175,178,322.70 100.00% -54.55%\n"
        "分产品\n酒类产品 37,103,992,232.59 91.55% 83,126,834,116.05 93.22% -55.36%\n"
        "非酒类产品 3,424,517,537.64 8.45% 6,048,344,206.65 6.78% -43.38%\n"
        "（2）占公司营业收入或营业利润10%以上的行业、产品、地区、销售模式的情况\n单位：元\n分产品\n"
        "酒类 37,103,992,232.59 6,027,808,125.55 83.75% -55.36% -59.24% 1.54%\n"
        "其中：五粮液产品 27,936,099,726.56 2,919,602,981.19 89.55% -58.84% -66.86% 2.53%\n"
        "其他酒产品 9,167,892,506.03 3,108,205,144.36 66.10% -39.89% -47.99% 5.29%",
    ]

    tables = parse_operating_pages(pages, {"symbol": "000858.SZ", "report_period": "2025-12-31"})

    table = next(table for table in tables if table["primary"] and table["dimension"] == "product")
    assert table["complete"] and table["raw_fields"]["total_revenue"]["page"] == 3
    assert [(row["item"], row.get("parent")) for row in table["rows"]] == [
        ("酒类产品", None), ("五粮液产品", "酒类产品"), ("其他酒产品", "酒类产品"), ("非酒类产品", None),
    ]
    assert table["rows"][1]["raw_fields"]["revenue"]["page"] == 2


def test_母公司附注不得覆盖合并附注且保留变动原文() -> None:
    pages = [
        "贵州茅台酒股份有限公司\n2025年年度报告\n公司代码：600519",
        "主营业务分行业、分产品、分地区、分销售模式情况\n单位：元 币种：人民币\n主营业务分产品情况\n"
        "茅台酒 146,499,906,480.49 9,484,757,825.54 93.53 0.39 9.50 减少 0.53 个百\n分点\n"
        "其他系列酒 22,274,678,707.16 5,321,142,314.05 76.11 -9.76 7.11 减少 3.76 个百\n分点",
        "(1).营业收入和营业成本情况\n单位：元 币种：人民币\n"
        "主营业务 168,774,585,187.65 14,805,900,139.59 170,611,838,052.02 13,629,995,812.89\n"
        "合计 168,838,102,514.79 14,892,277,570.91 170,899,152,276.34 13,789,482,367.98\n"
        "(2).营业收入、营业成本的分解信息\n单位：元 币种：人民币\n合同分类\n合计\n"
        "按销售渠道分类\n批发代理 84,250,755,499.90 10,231,205,421.58\n"
        "直销 84,587,347,014.89 4,661,072,149.33\n合计 168,838,102,514.79 14,892,277,570.91",
        "十八、母公司财务报表主要项目注释\n(2).营业收入、营业成本的分解信息\n单位：元 币种：人民币\n"
        "合同分类\n合计\n按销售渠道分类\n直销 44,315,160.26 81,503,450.92\n合计 44,315,160.26 81,503,450.92",
    ]

    tables = parse_operating_pages(pages, {"symbol": "600519.SH", "report_period": "2025-12-31"})

    product = next(table for table in tables if table["dimension"] == "product")
    channel = next(table for table in tables if table["dimension"] == "channel")
    row = next(row for row in product["rows"] if row["item"] == "茅台酒")
    assert row["gross_margin_yoy_pp"] == "-0.53"
    assert row["raw_fields"]["gross_margin_yoy_pp"]["value"] == "减少 0.53 个百分点"
    assert channel["total_revenue"] == "168838102514.79"
    assert channel["rows"][-1]["revenue"] == "84587347014.89"


def test_北交所同步地址只允许固定披露路径及北交证券() -> None:
    path = "https://dataclouds.cninfo.com.cn/sjother2/bse_onmarket/2026/20260429/f306166e43c311f1a529fa163e296ac0.pdf"

    with pytest.raises(MarketReadError, match="disclosure_pdf_host_invalid"):
        _read_document(path, "300750.SZ")
    with pytest.raises(MarketReadError, match="disclosure_pdf_host_invalid"):
        _read_document(path + "?download=1", "920088.BJ")


def test_统计口径比较只承认同一字段内已勾选的不适用() -> None:
    header = "公司主营业务数据统计口径在报告期发生调整的情况下，公司最近 1 年按报告期末口径调整后的主\n营业务数据"
    unchecked = f"{header}\n\uf052适用 □不适用"
    checked = f"{header}\n□适用 \uf052不适用"
    accounts = "公司是否需追溯调整或重述以前年度会计数据\n□是 \uf052否"

    status = _prior_comparability([accounts, unchecked, checked])

    assert status and status["status"] == "unchanged" and status["page"] == 3 and status["accounting_page"] == 1
    assert _prior_comparability([accounts, unchecked]) is None
