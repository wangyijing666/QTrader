"""用原表形状锁定财报解读的数值、说明及版本边界。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from client.services import stock_indicator_report_review as review
from client.services.report_dates import BEIJING
from client.services.stock_indicators import fin_base_stock_indicator_query


def test_review_uses_summary_columns_and_explicit_management_reason() -> None:
    """收益与现金流的差异用同版数据，母公司行和后文广告不进入说明。"""
    pages = [
        "四、主要会计数据和财务指标\n                     2025年      2024年     本年比上年增减   2023年\n"
        "营业收入（元）    803,964,958,000.00 777,102,455,000.00  3.46% 602,315,354,000.00\n"
        "归属于上市公司股东的净利润（元） 32,619,022,000.00 40,254,346,000.00 -18.97% 30,040,811,000.00\n"
        "经营活动产生的现金流量净额（元） 59,135,544,000.00 133,453,873,000.00 -55.69% 169,725,025,000.00",
        "第三节 管理层讨论与分析\n经营活动产生的现金流量净额同比变动-55.69%，主要是购买商品、接受劳务支付的现金增加所致；",
        "第四节 公司治理\n经营活动产生的现金流量净额下降，原因为母公司支付股利。",
    ]
    metrics, explanations = review.extract_review(pages, date(2025, 12, 31))
    assert metrics["revenue"]["current"] == "803964958000.00"
    assert metrics["operating_cashflow"]["prior"] == "133453873000.00"
    assert metrics["operating_cashflow"]["yoy_pct"] == "-55.69"
    assert explanations == [{"metric": "operating_cashflow", "page": 2,
                             "text": "经营活动产生的现金流量净额同比变动-55.69%，主要是购买商品、接受劳务支付的现金增加所致"}]


def test_review_accepts_adjacent_cells_and_carries_the_unit_across_pages() -> None:
    """汇总页延续相同单位，缺少原因时只给可核的数字。"""
    pages = [
        "四、主要会计数据和财务指标\n项目     本报告期     上年同期   本报告期比上年同期增减\n"
        "营业收入（千元）          23,509.9750,648.03  -53.58%",
        "经营活动产生的现金流量净额        31,136.7313,427.93     131.88%",
    ]
    metrics, explanations = review.extract_review(pages, date(2025, 6, 30))
    assert metrics["revenue"]["prior"] == "50648030.00"
    assert metrics["operating_cashflow"]["current"] == "31136730.00"
    assert metrics["operating_cashflow"]["page"] == 2
    assert not explanations


def test_review_recovers_wrapped_labels_and_prefixed_management_reason() -> None:
    """识别正式表格分行的指标名及管理层说明的公司前缀。"""
    pages = [
        "五、主要会计数据和财务指标\n单位：千元\n项目 2025年 2024年 本年比上年增减 2023年\n"
        "归属于上市公司股东 72,201,282 50,744,682 42.28% 44,121,248\n的净利润\n"
        "经营活动产生的现金 133,219,982 96,990,345 37.35% 92,826,124\n流量净额",
        "第三节 管理层讨论与分析\n2025 年，公司经营活动产生的现金流量净额较上年增加 362亿元，上升37.35%，主要是销售回款增加；",
    ]
    metrics, reasons = review.extract_review(pages, date(2025, 12, 31))
    assert metrics["parent_net_profit"]["current"] == "72201282000"
    assert metrics["operating_cashflow"]["yoy_pct"] == "37.35"
    assert len(reasons) == 1 and "销售回款增加" in reasons[0]["text"]


def test_review_rejects_inconsistent_percentage_and_non_operating_revenue() -> None:
    """列错位及营业总收入不会进入营业收入指标。"""
    pages = ["四、主要会计数据及财务指标\n本报告期 上年同期 本报告期比上年同期增减\n"
             "营业总收入（元） 120.00 100.00 20.00%\n"
             "归属于上市公司股东的净利润（元） 10.00 20.00 50.00%"]
    assert review.extract_review(pages, date(2025, 6, 30)) == ({}, [])


@pytest.mark.parametrize("heading", ["单位：美元", "单位：元  币种：港币"])
def test_review_does_not_mix_foreign_currency_in_a_yuan_operand(heading: str) -> None:
    """币种有明确冲突时不把原始数字作为人民币累计算项。"""
    pages = [f"四、主要会计数据和财务指标\n{heading}\n本报告期 上年同期 本报告期比上年同期增减\n"
             "营业收入（元） 120.00 100.00 20.00%"]
    assert review.extract_review(pages, date(2025, 6, 30)) == ({}, [])


def test_review_respects_report_version_and_never_reads_future_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """一条公开工具请求分别按截止前后的同一期版本读取。"""
    original = {"symbol": "000858.SZ", "report_period": "2025-06-30", "date": "2025-08-28",
                "source": "cninfo", "title": "五粮液2025年半年度报告", "url": "https://static.cninfo.com.cn/a.pdf"}
    updated = {**original, "date": "2026-04-30", "published_at": "2026-04-30T18:20:27+08:00",
               "title": "五粮液2025年半年度报告（更新后）", "url": "https://static.cninfo.com.cn/b.pdf"}
    seen: list[str] = []

    def load(filing: dict[str, Any], **_options: Any) -> dict[str, Any]:
        seen.append(filing["url"])
        return {"document_hash": "x", "original_url": filing["url"], "metrics": {},
                "explanations": [], "gaps": ["示例只锁定版本。"]}

    monkeypatch.setattr(review.OperatingSources, "list_filings", lambda *_args, **_kwargs: [original, updated])
    monkeypatch.setattr(review, "_load_review", load)
    group = {"symbols": ["000858.SZ"], "metrics": ["report_review"],
             "time": {"mode": "report_period", "end_date": "2025-06-30"}}
    before, after, unavailable = [
        fin_base_stock_indicator_query([{**group, "known_at": at}])["results"][0]
        for at in ("2026-04-30T15:00:00+08:00", "2026-05-06T15:00:00+08:00", "2025-08-27")
    ]
    assert seen == [original["url"], updated["url"]]
    assert before["value"]["report"]["url"] == original["url"]
    assert after["value"]["report"]["url"] == updated["url"]
    assert unavailable["value"] is None and unavailable["report_period"] == "2025-06-30"


def test_latest_review_selects_the_quarter_only_after_it_is_public(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一问法在公开时点前后分别落到半年报和三季报。"""
    half = {"symbol": "002594.SZ", "report_period": "2026-06-30", "date": "2026-08-28",
            "source": "cninfo", "title": "比亚迪2026年半年度报告", "url": "https://static.cninfo.com.cn/half.pdf"}
    quarter = {**half, "report_period": "2026-09-30", "date": "2026-10-29",
               "published_at": "2026-10-29T20:30:00+08:00", "title": "比亚迪2026年三季度报告",
               "url": "https://static.cninfo.com.cn/quarterly.pdf"}
    queried: list[str] = []

    def load(filing: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        queried.append(filing["report_period"])
        return {"original_url": filing["url"], "metrics": {}, "explanations": [], "gaps": []}

    monkeypatch.setattr(review.OperatingSources, "list_filings", lambda *_args, **_kwargs: [half, quarter])
    monkeypatch.setattr(review, "_load_review", load)
    group = {"symbols": ["002594.SZ"], "metrics": ["report_review"]}
    before, after = [
        fin_base_stock_indicator_query([{**group, "known_at": at}])["results"][0]
        for at in ("2026-10-29T15:00:00+08:00", "2026-10-29T21:00:00+08:00")
    ]
    assert queried == ["2026-06-30", "2026-09-30"]
    assert before["value"]["report"]["report_period"] == "2026-06-30"
    assert after["value"]["report"]["report_period"] == "2026-09-30"


def test_third_quarter_keeps_single_quarter_and_cumulative_columns_separate() -> None:
    """拥挤的同比列、跨行标签及空单季现金流应保持原有口径。"""
    pages = [
        "一、主要财务数据\n（一）主要会计数据和财务指标\n单位：元  币种：人民币\n"
        "项目   本报告期   本报告期比上年同期增减   年初至报告期末   年初至报告期末比上年同期增减\n"
        "营业收入  40,267,482,684.56 3.08130,970,743,649.04  1.96\n"
        "经营活动产生的现金流        不适用   不适用   84,058,979,832.29  120.07\n量净额\n"
        "（二）非经常性损益项目和金额",
        "（三）主要会计数据、财务指标发生变动的情况、原因\n项目名称  变动比例（%）   主要原因\n"
        "经营活动产生的现金流       主要是本期存款到期收回\n量净额   120.07和成员单位存款变动。\n"
        "（四）销售情况\n",
        "合并利润表\n2026年1—9月\n单位：元  币种：人民币\n项目 2026年前三季度 2025年前三季度\n"
        "其中：营业收入   130,970,743,649.04   128,453,707,655.86\n"
        "合并现金流量表\n2026年1-9月\n单位：元  币种：人民币\n项目 2026年前三季度 2025年前三季度\n"
        "经营活动产生的现金流量净额 84,058,979,832.29  38,196,802,155.27",
    ]
    single, single_reasons = review.extract_quarter_review(pages, date(2026, 9, 30), "quarter")
    accumulated, reasons = review.extract_quarter_review(pages, date(2026, 9, 30), "cumulative")
    assert single["revenue"]["current"] == "40267482684.56"
    assert single["revenue"]["yoy_pct"] == "3.08" and single["revenue"]["prior"] is None
    assert "operating_cashflow" not in single and not single_reasons
    assert accumulated["revenue"]["prior"] == "128453707655.86"
    assert accumulated["operating_cashflow"]["yoy_pct"] == "120.07"
    assert len(reasons) == 1 and reasons[0]["metric"] == "operating_cashflow" and reasons[0]["page"] == 2
    assert "成员单位存款变动" in reasons[0]["text"]


@pytest.mark.parametrize("text", [
    "归属于上市公司股东的净利润     (元)   4,416,313,048.41  14,045,473,443.57   -68.56%",
    "归属于上市公司股东的净利润     4,416,313,048.41  14,045,473,443.57   -68.56%\n (元)",
])
def test_first_quarter_keeps_detached_money_units(text: str) -> None:
    """定期报告把金额单位排入相邻文本行时保留归母数值。"""
    pages = [f"（一）主要会计数据和财务指标\n项目 本报告期 上年同期 本报告期比上年同期增减\n{text}"]
    metrics, _ = review.extract_quarter_review(pages, date(2025, 3, 31), "cumulative")
    assert metrics["parent_net_profit"]["current"] == "4416313048.41"


def _archived_fixture(period: str, day: str, code: str, doc_id: str) -> dict[str, Any]:
    """用正式版本的报告期和披露日约束取证顺序。"""
    return {"symbol": code, "report_period": period, "date": day, "source": "cninfo",
            "title": f"{period} 定期报告", "url": f"https://static.cninfo.com.cn/{doc_id}.PDF"}


def _review_values(metrics: dict[str, tuple[str, str | None]], page: int) -> dict[str, Any]:
    """保留财报中本期及比较列的原始元值。"""
    return {key: {"current": amount, "prior": prior, "page": page, "unit": "元"}
            for key, (amount, prior) in metrics.items()}


def test_second_quarter_single_metric_uses_two_published_operands(monkeypatch: pytest.MonkeyPatch) -> None:
    """宁德时代第二季度的现金流只用同口径半年报和一季报。"""
    q1 = _archived_fixture("2026-03-31", "2026-04-16", "300750.SZ", "1225107946")
    half = _archived_fixture("2026-06-30", "2026-07-25", "300750.SZ", "1225441586")
    published = [q1, half]
    observed: list[tuple[str, str]] = []

    def list_filings(_self: Any, _symbol: str, _cutoff: datetime, **options: Any) -> list[dict[str, Any]]:
        assert set(options["keywords"]) == {"年度报告", "季度报告"}
        return published

    def load(filing: dict[str, Any], **options: Any) -> dict[str, Any]:
        is_half = filing["report_period"] == half["report_period"]
        observed.append((filing["report_period"], options["basis"]))
        metrics = ({"revenue": ("276916580000", "178886253000"),
                    "operating_cashflow": ("60216851000", "58687066000")} if is_half else
                   {"revenue": ("129131041000", "84704589000"),
                    "operating_cashflow": ("33680852000", "32868257000")})
        return {"metrics": _review_values(metrics, 7 if is_half else 1), "quarter_metrics": {},
                "original_url": filing["url"], "explanations": [], "gaps": []}

    monkeypatch.setattr(review.OperatingSources, "list_filings", list_filings)
    monkeypatch.setattr(review, "_load_review", load)
    request = {"symbols": ["300750.SZ"], "metrics": ["report_review"], "known_at": "2026-07-26",
               "time": {"mode": "report_period", "end_date": "2026-06-30"}, "report_basis": "quarter",
               "report_metrics": ["operating_cashflow"]}
    result = fin_base_stock_indicator_query([request])["results"][0]

    assert result["status"] == "ok"
    assert observed == [("2026-06-30", "quarter"), ("2026-03-31", "cumulative")]
    assert list(result["value"]["metrics"]) == ["operating_cashflow"]
    cash = result["value"]["metrics"]["operating_cashflow"]
    assert (cash["current"], cash["prior"], cash["yoy_pct"]) == ("26535999000", "25818809000", "2.78")
    assert cash["derivation"] == "cumulative_difference"
    assert {(item["url"], item["page"]) for item in cash["evidence"]} == {(half["url"], 7), (q1["url"], 1)}


def test_fourth_quarter_prefers_disclosed_annual_columns_with_verified_prior(monkeypatch: pytest.MonkeyPatch) -> None:
    """比亚迪四季度原值优先引用年报，并核对上年同期的原值。"""
    annual = _archived_fixture("2025-12-31", "2026-03-28", "002594.SZ", "1225045351")
    prior = _archived_fixture("2024-12-31", "2025-03-25", "002594.SZ", "1222881496")
    nine = _archived_fixture("2025-09-30", "2025-10-31", "002594.SZ", "byd-q3")

    def load(filing: dict[str, Any], **_options: Any) -> dict[str, Any]:
        period = filing["report_period"]
        fields = {"2025-12-31": ("59135544000", "133453873000"),
                  "2025-09-30": ("40845498000", "56273315000"),
                  "2024-12-31": ("133453873000", None)}
        quarter = {"2025-12-31": ("18290046000", None), "2024-12-31": ("77180558000", None)}
        return {"metrics": _review_values({"operating_cashflow": fields[period]}, 10),
                "quarter_metrics": _review_values({"operating_cashflow": quarter[period]}, 12 if period == annual["report_period"] else 11)
                if period in quarter else {},
                "original_url": filing["url"], "gaps": [],
                "explanations": [{"metric": "operating_cashflow", "text": "全年说明", "page": 40}]}

    monkeypatch.setattr(review.OperatingSources, "list_filings", lambda *_args, **_options: [annual, prior, nine])
    monkeypatch.setattr(review, "_load_review", load)
    request = {"symbols": ["002594.SZ"], "metrics": ["report_review"], "known_at": "2026-03-29",
               "time": {"mode": "report_period", "end_date": "2025-12-31"}, "report_basis": "quarter",
               "report_metrics": ["operating_cashflow"]}
    result = fin_base_stock_indicator_query([request])["results"][0]

    assert result["status"] == "ok"
    value = result["value"]
    assert value["explanations"] == []
    cash = value["metrics"]["operating_cashflow"]
    assert (cash["current"], cash["prior"], cash["yoy_pct"]) == ("18290046000", "77180558000", "-76.30")
    assert cash["derivation"] == "disclosed_quarter"
    assert {(item["url"], item["page"]) for item in cash["evidence"]} == {(annual["url"], 12), (prior["url"], 11)}


def test_split_quarter_only_reads_explicit_quarter_reason() -> None:
    """全年和第三季度文字不能作为第四季度变动原因。"""
    pages = ["全年，公司营业收入同比上升，主要由于销量增加。\n"
             "第三季度，营业收入同比下降，主要由于出口延迟。\n"
             "2025年第四季度，公司经营活动产生的现金流量净额同比下降，主要由于本季集中采购。"]
    reasons = review._split_quarter_reasons(pages, date(2025, 12, 31))
    assert len(reasons) == 1 and reasons[0]["metric"] == "operating_cashflow"
    assert reasons[0]["page"] == 1 and "本季集中采购" in reasons[0]["text"]


def test_second_quarter_never_uses_input_published_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """只有一季报已经公开时，不使用随后披露的半年报。"""
    q1 = _archived_fixture("2026-03-31", "2026-04-16", "300750.SZ", "1225107946")
    half = _archived_fixture("2026-06-30", "2026-07-25", "300750.SZ", "1225441586")
    monkeypatch.setattr(review.OperatingSources, "list_filings", lambda *_args, **_options: [q1, half])

    def unexpected(*_args: Any, **_options: Any) -> Any:
        pytest.fail("不应打开截止日后披露的报告或改读其他期间")

    monkeypatch.setattr(review, "_load_review", unexpected)
    request = {"symbols": ["300750.SZ"], "metrics": ["report_review"], "known_at": "2026-07-24",
               "time": {"mode": "report_period", "end_date": "2026-06-30"}, "report_basis": "quarter"}
    result = fin_base_stock_indicator_query([request])["results"][0]

    assert result["status"] == "unavailable"
    assert result["value"] is None and result["report_period"] == "2026-06-30"


def test_review_in_local_mode_does_not_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地缺少同版证据时停止于缺口。"""
    filing = {"symbol": "002594.SZ", "report_period": "2025-12-31", "url": "https://static.cninfo.com.cn/a.pdf"}
    cutoff = datetime(2026, 4, 1, tzinfo=BEIJING)
    monkeypatch.setattr(review, "_read_archived_report", lambda *_args, **_kwargs: None)

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("仅本地时不应下载原文")

    monkeypatch.setattr(review, "_read_document", unexpected)
    with pytest.raises(review.MarketReadError, match="financial_review_not_archived"):
        review._load_review(filing, cutoff=cutoff, local_only=True, dimension=None)
