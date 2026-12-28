"""校验原文分季度指标表的金额、顺序及证据页。"""
from __future__ import annotations

import pytest

from client.services.stock_indicator_single_quarter import extract_single_quarter_columns


def test_quarter_columns_cross_the_byd_report_pages() -> None:
    """归母利润的名称跨页，证据页仍指向数字所在页。"""
    pages = [""] * 10 + [
        "八、分季度主要财务指标\n"
        "单位：元\n"
        "                第一季度   第二季度   第三季度   第四季度\n"
        "营业收入  170,360,448,000.00  200,920,500,000.00  194,984,598,000.00  237,699,412,000.00\n"
        "归属于上市公司股东  9,154,985,000.00  6,355,548,000.00  7,822,640,000.00  9,285,849,000.00\n"
        "                                      11\n",
        "比亚迪股份有限公司    2025年年度报告全文\n"
        "的净利润\n"
        "归属于上市公司股东\n"
        "的扣除非经常性损益    8,171,627,000.00  5,428,114,000.00  6,890,751,000.00  8,955,211,000.00\n"
        "的净利润\n"
        "经营活动产生的现金    8,580,961,000.00  23,252,510,000.00  9,012,027,000.00  18,290,046,000.00\n"
        "流量净额\n"
        "上述财务指标或其加总数是否与公司已披露季度报告、半年度报告相关财务指标存在重大差异\n"
        "九、非经常性损益项目及金额",
    ]

    rows = extract_single_quarter_columns(pages, 4)

    assert set(rows) == {"revenue", "parent_net_profit", "operating_cashflow"}
    assert rows["revenue"] == {
        "current": "237699412000.00", "label": "营业收入", "page": 11, "unit": "元", "source_unit": "元",
    }
    assert rows["parent_net_profit"]["current"] == "9285849000.00"
    assert rows["parent_net_profit"]["page"] == 11
    assert rows["operating_cashflow"]["current"] == "18290046000.00"
    assert rows["operating_cashflow"]["page"] == 12


def test_explicit_dashes_and_absent_cells_do_not_shift_the_columns() -> None:
    """只有显式空值才占一列，缺少列的行不采用，零和负值可核对。"""
    pages = [
        "（2）分季度主要会计数据\n"
        "币种：人民币  单位：千元\n"
        "项目 第一季度 第二季度 第三季度 第四季度\n"
        "营业收入  5  6  7\n"
        "归属于上市公司股东的净利润  —  1  0  −1.25\n"
        "经营活动产生的现金流量净额  5  6  7  不适用\n",
    ]

    latest = extract_single_quarter_columns(pages, 4)
    earlier = extract_single_quarter_columns(pages, 3)

    assert set(latest) == {"parent_net_profit"}
    assert latest["parent_net_profit"]["current"] == "-1250.00"
    assert latest["parent_net_profit"]["source_unit"] == "千元"
    assert earlier["parent_net_profit"]["current"] == "0"
    assert earlier["operating_cashflow"]["current"] == "7000"
    assert "revenue" not in earlier


@pytest.mark.parametrize("title, context, columns", [
    ("二、主要会计数据和财务指标", "单位：元", "第一季度 第二季度 第三季度 第四季度"),
    ("分季度主要财务指标", "单位：元", "第一季度 第二季度 前三季度 第四季度"),
    ("分季度主要财务指标", "单位：元", "第二季度 第一季度 第三季度 第四季度"),
    ("分季度主要财务指标", "单位：元", "第一季度 第二季度 第三季度 第四季度 全年"),
    ("母公司分季度主要财务指标", "单位：元", "第一季度 第二季度 第三季度 第四季度"),
    ("分季度主要财务指标", "母公司口径\n单位：元", "第一季度 第二季度 第三季度 第四季度"),
    ("分季度主要财务指标", "单位：元  币种：美元", "第一季度 第二季度 第三季度 第四季度"),
])
def test_unproven_table_and_scope_are_ignored(title: str, context: str, columns: str) -> None:
    """报告正文、累计列和不同口径均不能作为单季证据。"""
    pages = [f"{title}\n{context}\n{columns}\n营业收入  1  2  3  4"]

    rows = extract_single_quarter_columns(pages, 4)

    assert not rows


def test_interim_table_requires_explicit_second_quarter_and_own_unit() -> None:
    """半年报存在独立分季表时保留第二季度，累计段落的值不进入结果。"""
    pages = [
        "分季度主要会计数据\n项目 第一季度 第二季度\n"
        "营业收入（万元）  50.26  51.25\n"
        "二、财务报表\n单位：万元\n项目 本报告期 上年同期\n"
        "经营活动产生的现金流量净额  15  25\n",
    ]

    second = extract_single_quarter_columns(pages, 2)
    fourth = extract_single_quarter_columns(pages, 4)

    assert list(second) == ["revenue"]
    assert second["revenue"]["current"] == "512500.00"
    assert not fourth
