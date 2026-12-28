"""用已披露财报行和未复权价格核对衍生指标及截止时点。"""
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

import pytest

from client.services.stock_indicator_statements import statement_values
from client.services.plan_disclosures import _REPORT_END, _REPORT_TITLE
from client.services.stock_indicator_filings import visible_reports
from client.services.stock_indicator_finance_math import _valuation, financial_point


@pytest.fixture(scope="module")
def frozen() -> dict[str, Any]:
    """正式聊天对应的价格、股本和报告版本均来自留存原始样本。"""
    path = Path(__file__).parent / "eval/snapshots/stock_indicator_123.json"
    return json.loads(path.read_text(encoding="utf-8"))["calculation_inputs"]


def test_quarter_titles_used_by_shenzhen_issuers() -> None:
    """五粮液中文三季报公告应先于半年报，英文副本和说明会公告不能充当新报告。"""
    for title in ("2026年三季度报告", "贵州茅台2026年第三季度报告"):
        match = _REPORT_TITLE.search(title)
        assert match and _REPORT_END[match[2]] == "09-30"
    assert not _REPORT_TITLE.search("2026年第三季度报告（英文版）")
    assert not _REPORT_TITLE.search("关于召开2026年第三季度业绩说明会的公告")


def test_report_uses_consolidated_current_and_comparative_columns() -> None:
    """原文中的两期数值黏连、科目换行以及母公司附表均见于茅台真实年报。"""
    pages = [
        "公司代码：600519\n贵州茅台酒股份有限公司2025年年度报告",
        "合并资产负债表\n2025年12月31日\n单位：元 币种：人民币\n项目 2025年12月31日 2024年12月31日\n"
        "资产总计 303,834,844,021.44 298,944,579,918.70\n其他权益工具\n其中：优先股\n永续债\n资本公积 38 1,577,095.18 1,374,964,415.72",
        "合并利润表\n2025年1—12月\n单位：元 币种：人民币\n项目 附注 2025年度 2024年度\n"
        "一、营业总收入 172,054,171,890.91 174,144,069,958.25\n其中：营业收入 44 168,838,102,514.79 170,899,152,276.34\n"
        "五、净利润（净亏损以“－”号填列） 85,310,324,833.6789,334,728,025.90\n"
        "1.归属于母公司股东的净利 82,320,067,101.6886,228,146,421.62\n润（净亏损以“-”号填列）\n"
        "母公司利润表\n一、营业收入 4 98,318,530,088.73 94,526,736,836.41",
    ]
    facts = statement_values(pages, "2025-12-31")
    assert facts["net_profit"]["current"] == "85310324833.67"
    assert facts["parent_net_profit"]["prior"] == "86228146421.62"
    assert Decimal(facts["revenue"]["current"]) == Decimal("168838102514.79")
    assert facts["total_assets"]["page"] == 2 and facts["other_equity"]["blank_row"]
    assert "net_profit" not in statement_values(pages, "2026-09-30")


def test_missing_current_column_does_not_promote_prior_amount() -> None:
    """当前列为空或仅有上期值时不得用上期补当期。"""
    pages = ["合并利润表\n2025年1—12月\n单位：元 币种：人民币\n项目 2025年度 2024年度\n"
             "五、净利润（净亏损以“-”号填列） — 89,334,728,025.90"]
    assert "net_profit" not in statement_values(pages, "2025-12-31")


def test_other_equity_requires_empty_child_rows() -> None:
    """原文若列有永续债金额，就不能把上层空白行作为普通股权益的证明。"""
    pages = ["合并资产负债表\n2025年12月31日\n单位：元 币种：人民币\n项目 2025年12月31日 2024年12月31日\n"
             "其他权益工具\n其中：优先股\n永续债 100,000,000.00 100,000,000.00\n资本公积"]
    assert not statement_values(pages, "2025-12-31").get("other_equity", {}).get("blank_row")


@pytest.mark.parametrize(("case", "metric", "expected_period", "rounded"), [
    ("I01", "pe_ttm", "2026-09-30", "23.3229"),
    ("静态市盈率", "pe_static", "2024-12-31", "21.1951"),
    ("市净率", "pb", "2026-09-30", "6.9740"),
    ("亏损PE", "pe_static", "2025-12-31", None),
    ("负净资产PB", "pb", "2026-09-30", None),
])
def test_valuation_at_the_original_close(frozen: dict[str, Any], case: str, metric: str,
                                         expected_period: str, rounded: str | None) -> None:
    """在当日收盘重新筛选报告，使用同一份三季报的比较列，并复算实际聊天出数或不适用状态。"""
    reply = frozen["ordinary_chat_results"][case][0]
    symbol, day = reply["symbol"], reply["trade_date"]
    cutoff = datetime.fromisoformat(day + "T15:00:00+08:00")
    stored = frozen["filings"][symbol]
    reports = visible_reports(list(stored.values()), cutoff)
    cache = {}
    for item in reports.values():
        cache[item["url"]] = {key: {**v, "report_period": item["report_period"],
                               "evidence_ref": f"{item['url']}#page={v['page']}"} for key, v in item["facts"].items()}
    if rounded:
        inputs = {k: reply["calculation"]["inputs"][k] for k in ("price", "total_shares")}
        market_value = Decimal(str(inputs["price"]["value"])) * Decimal(str(inputs["total_shares"]["value"]))
        cap = {"as_of": day, "trade_date": day, "value": market_value, "calculation": {"inputs": inputs}}
    else:
        cap = frozen["negative_valuation_market_cap"]
    result = _valuation(metric, cap, reports, cache, symbol, cutoff, True)
    assert result["report_period"] == expected_period
    proof = result["denominator_calculation"]
    assert proof["tool"] == "calculate_expression" and all(x["evidence_ref"] for x in proof["inputs"].values())
    if metric == "pe_ttm":
        assert proof["inputs"]["prior_ytd"]["column"] == "prior" and proof["result"] == "82160746371.45"
    if rounded is None:
        assert result["status"] == "not_applicable" and result["value"] is None and Decimal(proof["result"]) < 0
    else:
        exact = Decimal(result["calculation"]["result"])
        assert exact.quantize(Decimal("0.0001")) == Decimal(rounded)


def test_financial_denominator_is_the_disclosed_row(frozen: dict[str, Any]) -> None:
    """独立核对营业收入、两种资产分母、金额来源及原文行缺失时的回执。"""
    item = frozen["filings"]["600519.SH"]["2025-12-31"]
    facts = {key: {**v, "document_hash": item["document_hash"], "published_at": item["date"],
                   "evidence_ref": f"{item['url']}#page={v['page']}"} for key, v in item["facts"].items()}
    period = item["report_period"]
    revenue = financial_point("revenue", period, facts, None)
    assert revenue["value"] == 168838102514.79 and "营业收入" in revenue["source_field"]
    net_margin = financial_point("net_margin", period, facts, None)
    assert net_margin["calculation"]["inputs"]["revenue"]["value"] == facts["revenue"]["current"]
    for basis, expected in [("ending_assets", "28.0779"), ("average_assets", "28.3057")]:
        roa = financial_point("roa", period, facts, basis)
        actual = Decimal(roa["calculation"]["result"]).quantize(Decimal("0.0001"))
        assert actual == Decimal(expected)
    del facts["revenue"]
    gap = financial_point("net_margin", period, facts, None)
    assert gap["status"] == "unavailable" and gap["value"] is None
