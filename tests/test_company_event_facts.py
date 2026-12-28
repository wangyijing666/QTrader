"""锁定事项批次、公告版本和原文字段的取值口径。"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from client.services.company_event_contract import EventDocument
from client.services.company_event_facts import collect_events
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING


def _doc(
    code: str, publication: str, title: str, identifier: str, *pages: str,
) -> EventDocument:
    """构造同日级精度的公告，正文取自公告中与断言对应的段落。"""
    disclosed = datetime.fromisoformat(publication).replace(tzinfo=BEIJING)
    article = Disclosure(
        source="cninfo", upstream_id=identifier, code=code, title=title,
        disclosure_date=disclosed.date(), published_at=None, url=f"https://example.org/{identifier}.PDF",
    )
    return EventDocument(article, pages, f"hash-{identifier}", disclosed)


def _cutoff(value: str) -> datetime:
    return datetime.fromisoformat(f"{value}T23:59:59").replace(tzinfo=BEIJING)


def test_buyback_follows_same_plan_and_checks_term_effective_date() -> None:
    old = _doc(
        "600519", "2025-06-01", "关于以集中竞价交易方式回购公司股份方案的公告", "older",
        "编号：临2025-015。回购股份价格：不超过1,750元/股。回购方案首次披露日2025年6月1日",
    )
    plan = _doc(
        "600519", "2025-11-06", "关于以集中竞价交易方式回购公司股份方案的公告", "plan",
        "编号：临2025－044\n回购股份资金总额：不低于人民币15亿元（含）且不超过人民币30亿元（含）。"
        "回购股份价格：不超过1,887.63元/股（含）。回购股份用途：本次回购股份将用于注销并减少公司注册资本。"
        "回购股份期限：自公司股东大会审议通过回购方案之日起6个月内。",
        "回购方案首次披露日 2025年11月6日",
    )
    approved = _doc(
        "600519", "2025-11-29", "2025年第一次临时股东大会决议公告", "approval",
        "公告编号：临2025-050。股东大会召开的时间：2025年11月28日。",
        "3.00议案名称：《关于以集中竞价交易方式回购公司股份的方案》 审议结果：通过",
        "会议同意，本次回购股份的价格为不超过1,887.63元/股（含）。",
    )
    adjusted = _doc(
        "600519", "2025-12-25", "关于实施中期权益分派后调整回购股份价格上限的公告", "change",
        "编号：临2025－054\n调整前回购价格上限：1,887.63元/股\n调整后回购价格上限：1,863.67元/股\n"
        "价格上限调整生效日期：2025年12月27日。",
        "《关于以集中竞价交易方式回购公司股份方案的公告》（公告编号：临2025－044）",
    )

    first = collect_events("buyback", [old, plan], _cutoff("2025-11-06"))[0]
    before = collect_events("buyback", [adjusted, old, approved, plan], _cutoff("2025-12-26"))[0]
    after = collect_events("buyback", [adjusted, old, approved, plan], _cutoff("2025-12-27"))[0]

    assert first["event_ref"] == before["event_ref"] == after["event_ref"]
    assert first["stage"] == "plan_announced"
    assert "paid_amount" not in first["facts"]
    assert first["facts"]["planned_amount_min"]["value"] == "1500000000"
    assert first["facts"]["planned_amount_min"]["raw_unit"] == "亿元"
    assert first["facts"]["purpose"]["value"] == "注销并减少注册资本"
    assert before["stage"] == "authorized"
    assert before["stage_date"] == "2025-11-28"
    assert before["facts"]["price_cap"]["value"] == "1887.63"
    assert after["facts"]["price_cap"]["value"] == "1863.67"
    assert after["facts"]["price_cap"]["effective_on"] == "2025-12-27"
    assert after["facts"]["price_cap"]["evidence"]["page"] == 1
    assert "临2025-044" in after["announcement_ids"]
    assert "临2025-015" not in after["announcement_ids"]
    after_deadline = collect_events("buyback", [old, approved, plan], _cutoff("2026-06-01"))[0]
    assert after_deadline["stage"] == "authorized"
    assert any("回购期限已过" in gap for gap in after_deadline["gaps"])


def test_buyback_uses_cumulative_figures_and_links_confirmed_cancellation() -> None:
    progress = _doc(
        "600519", "2026-05-08", "关于回购股份实施进展的公告", "progress",
        "编号：临2026-016。回购方案首次披露日2025/11/6。",
        "2026年4月，公司累计回购股份289,147股，占公司总股本的比例为0.0231%，购买的最高价为"
        "1,454.40元/股、最低价为1,400.52元/股，支付的金额为408,825,124.66元。"
        "截至2026年4月底，公司已累计回购股份1,083,323股，占公司总股本的比例为0.0865%，"
        "购买的最高价为1,499.74元/股、最低价为1,322.60元/股，已支付的总金额为"
        "1,520,943,540.21元（不含交易费用）。",
    )
    result = _doc(
        "600519", "2026-05-28", "关于股份回购实施结果暨股份变动的公告", "result",
        "编号：临2026-021。回购方案首次披露日2025/11/6。",
        "2026年5月27日，公司回购股份实施完成，实际回购公司股份2,188,614股，占公司总股本的0.1748%，"
        "回购最高价格1,499.74元/股，回购最低价格1,252.63元/股，使用资金总额2,999,933,749.57元"
        "（不含交易费用）。",
        "预计公司将于2026年5月28日在中国证券登记结算有限责任公司上海分公司注销本次所回购的股份"
        "2,188,614股，并及时办理变更登记手续。",
    )
    cancellation = _doc(
        "600519", "2026-08-15", "2026年半年度报告", "half",
        *("",) * 22,
        "据公司2026年5月28日披露的《关于回购股份实施结果暨股份变动的公告》（公告编号：临2026-021），"
        "公司累计回购股份2,188,614股，并在中国证券登记结算有限责任公司上海分公司完成注销。",
    )
    other_cancellation = _doc(
        "600519", "2026-07-29", "2026年第一季度报告", "other",
        "据《关于回购股份实施结果暨股份变动的公告》（公告编号：临2026-022），公司完成注销。",
    )

    during = collect_events("buyback", [progress], _cutoff("2026-05-27"))[0]
    completed = collect_events("buyback", [progress, result, other_cancellation], _cutoff("2026-08-01"))[0]
    cancelled = collect_events("buyback", [cancellation, result, progress], _cutoff("2026-08-15"))[0]

    assert during["stage"] == "in_progress"
    assert during["facts"]["progress_through"]["value"] == "2026-04-30"
    assert during["facts"]["purchased_shares"]["value"] == 1083323
    assert during["facts"]["paid_amount"]["value"] == "1520943540.21"
    assert during["facts"]["price_min"]["value"] == "1322.60"
    assert during["facts"]["share_ratio_pct"]["value"] == "0.0865"
    assert during["facts"]["paid_amount"]["as_of"] == "2026-04-30"
    assert during["facts"]["paid_amount"]["evidence"]["page"] == 2
    april = during["monthly_snapshots"]["2026-04"]
    assert april["paid_amount"]["value"] == "408825124.66"
    assert april["purchased_shares"]["value"] == 289147
    assert april["share_ratio_pct"]["value"] == "0.0231"
    assert april["paid_amount"]["period"] == "2026-04"
    assert april["paid_amount"]["evidence"]["page"] == 2
    assert completed["stage"] == cancelled["stage"] == "completed"
    assert completed["stage_date"] == "2026-05-27"
    assert completed["facts"]["paid_amount"]["value"] == "2999933749.57"
    assert completed["facts"]["disposal_status"]["value"] == "拟注销"
    assert cancelled["facts"]["disposal_status"]["value"] == "已完成注销"
    assert cancelled["facts"]["disposal_status"]["shares"] == 2188614
    assert cancelled["facts"]["disposal_status"]["evidence"]["page"] == 23


def test_dividend_uses_a_share_amount_and_schedule_without_inferred_distribution() -> None:
    plan = _doc(
        "300750", "2026-07-25", "关于2026年中期分红方案的公告", "div-plan",
        "公告编号：2026-057 分配比例：每10股派发现金分红人民币14.11元（含税）。股权登记日将在后续发布。"
        "公司于2026年4月3日召开2025年年度股东会，审议通过了《关于授权董事会制定<2026年中期分红方案>的议案》。"
        "公司于2026年7月24日召开第四届董事会第十八次会议，以9票同意的表决结果审议通过了"
        "《关于<2026年中期分红方案>的议案》。本次中期分红方案无需提交股东会审议。",
        "A股股息以人民币支付，H股股息以港币支付，每10股派发现金股息16.29港元。",
    )
    implementation = _doc(
        "300750", "2026-08-04", "2026年中期分红A股实施公告", "div-do",
        "公告编号：2026-068 公司本次A股中期分红派息以本公司现有A股总股本"
        "剔除股份回购专用证券账户中已回购股份28,319,044股后的股本4,380,035,575股为基数，"
        "向全体股东每10股派发现金分红人民币14.11元（含税）。公司本次A股实际派发的现金"
        "分红总额=实际参与分配的总股本*分配比例，即4,380,035,575股*1.411元/股=6,180,230,196.33元。"
        "参考除权除息价时按每10股现金分红14.019358元计算。"
        "本次中期分红派息的股权登记日为2026年8月7日。本次中期分红派息的除权除息日及"
        "现金红利发放日为2026年8月10日。",
    )

    approved = collect_events("cash_dividend", [plan], _cutoff("2026-07-25"))[0]
    scheduled = collect_events("cash_dividend", [plan, implementation], _cutoff("2026-08-11"))[0]

    assert approved["event_ref"] == scheduled["event_ref"]
    assert approved["period"] == "2026H1"
    assert approved["stage"] == "authorized"
    assert approved["stage_date"] == "2026-07-24"
    assert "record_date" not in approved["facts"]
    assert "dividend_total" not in approved["facts"]
    assert scheduled["stage"] == "implementation_announced"
    assert scheduled["facts"]["dividend_per_10_shares"]["value"] == "14.11"
    assert scheduled["facts"]["dividend_per_share"]["value"] == "1.411"
    assert scheduled["facts"]["eligible_shares"]["value"] == 4380035575
    assert scheduled["facts"]["dividend_total"]["value"] == "6180230196.33"
    assert scheduled["facts"]["record_date"]["value"] == "2026-08-07"
    assert scheduled["facts"]["ex_date"]["value"] == scheduled["facts"]["payable_date"]["value"] == "2026-08-10"


def test_ambiguous_conflict_preserves_each_official_version() -> None:
    one = _doc(
        "300750", "2026-07-25", "关于2026年中期分红方案的公告", "one",
        "公告编号：2026-055。每10股派发现金分红人民币14.11元（含税）。",
    )
    two = _doc(
        "300750", "2026-07-25", "关于2026年中期分红方案的公告", "two",
        "公告编号：2026-056。每10股派发现金分红人民币15.00元（含税）。",
    )

    event = collect_events("cash_dividend", [two, one], _cutoff("2026-07-25"))[0]

    assert "dividend_per_10_shares" not in event["facts"]
    assert {item["evidence"]["announcement_id"] for item in event["conflicts"]["dividend_per_10_shares"]} == {
        "2026-055", "2026-056",
    }
    assert event["facts"]["dividend_tax_basis"]["value"] == "含税"
    assert event["gaps"]


def test_special_cash_dividends_in_same_year_keep_distinct_batch_identity() -> None:
    first = _doc(
        "300750", "2026-03-12", "2026年第一次特别现金分红方案的公告", "first",
        "公告编号：2026-005。每股派发现金红利1.20元（含税）。",
    )
    second = _doc(
        "300750", "2026-07-25", "2026年第二次特别现金分红方案的公告", "second",
        "公告编号：2026-055。每10股派发现金分红人民币14.11元（含税）。",
    )
    do_second = _doc(
        "300750", "2026-08-04", "2026年特别现金分红A股实施公告", "do-second",
        "公告编号：2026-058。经审议通过的特别分红方案见公告编号：2026-055。股权登记日为2026年8月7日。"
        "除权除息日及现金红利发放日为2026年8月10日。",
    )

    events = collect_events("cash_dividend", [first, second, do_second], _cutoff("2026-08-04"))

    assert len(events) == 2
    updated, older = events
    assert updated["period"] == older["period"] == "2026SPECIAL"
    assert updated["event_ref"] != older["event_ref"]
    assert updated["stage"] == "implementation_announced"
    assert updated["facts"]["dividend_per_10_shares"]["value"] == "14.11"
    assert older["stage"] == "plan_announced"
    assert older["facts"]["dividend_per_share"]["value"] == "1.20"
    assert "record_date" not in older["facts"]


def test_same_day_dividend_correction_with_link_only_updates_corrected_fields() -> None:
    published = _doc(
        "300750", "2026-08-04", "2026年中期分红A股实施公告", "published",
        "公告编号：2026-068。每股派发现金红利1.411元（含税）。股权登记日为2026年8月7日。"
        "除权除息日及现金红利发放日为2026年8月10日。",
    )
    correction = _doc(
        "300750", "2026-08-04", "2026年中期分红实施公告的更正公告", "correction",
        "公告编号：2026-069。现更正2026年中期分红A股实施公告（公告编号：2026-068）。"
        "更正前：股权登记日为2026年8月7日。更正后：股权登记日为2026年8月9日。",
    )

    event = collect_events("cash_dividend", [correction, published], _cutoff("2026-08-04"))[0]

    assert event["stage"] == "implementation_announced"
    assert event["facts"]["record_date"]["value"] == "2026-08-09"
    assert event["facts"]["record_date"]["evidence"]["announcement_id"] == "2026-069"
    assert event["facts"]["payable_date"]["value"] == "2026-08-10"
    assert "record_date" not in event["conflicts"]


def test_same_day_opposite_terminal_stages_require_ordered_evidence() -> None:
    progress = _doc(
        "600519", "2026-05-08", "关于回购股份实施进展的公告", "progress",
        "编号：临2026-016。回购方案首次披露日2025/11/6。",
        "截至2026年4月底，公司已累计回购股份1,083,323股，已支付的总金额为1,520,943,540.21元。",
    )
    completed = _doc(
        "600519", "2026-05-28", "关于股份回购实施结果暨股份变动的公告", "result",
        "编号：临2026-021。回购方案首次披露日2025/11/6。",
        "2026年5月27日，公司回购股份实施完成，实际回购公司股份2,188,614股。",
    )
    terminated = _doc(
        "600519", "2026-05-28", "关于终止回购股份的公告", "terminated",
        "编号：临2026-022。回购方案首次披露日2025/11/6。2026年5月27日，公司决定终止本次股份回购。",
    )

    unknown_order = collect_events("buyback", [progress, completed, terminated], _cutoff("2026-05-28"))[0]
    ordered = [
        replace(doc, article=replace(doc.article, published_at=datetime(2026, 5, 28, hour, tzinfo=BEIJING)))
        for doc, hour in [(completed, 14), (terminated, 15)]
    ]
    known_order = collect_events("buyback", [progress, *ordered], _cutoff("2026-05-28"))[0]

    assert unknown_order["stage"] == "in_progress"
    assert unknown_order["facts"]["purchased_shares"]["value"] == 1083323
    assert unknown_order["latest_disclosed_date"] == "2026-05-28"
    assert {fact["value"] for fact in unknown_order["stage_conflicts"]} == {"completed", "terminated"}
    assert {fact["evidence"]["announcement_id"] for fact in unknown_order["stage_conflicts"]} == {
        "临2026-021", "临2026-022",
    }
    assert known_order["stage"] == "terminated"
    assert not known_order["stage_conflicts"]


def test_same_day_confirmed_execution_can_follow_published_plan() -> None:
    plan = _doc(
        "600519", "2025-11-06", "关于以集中竞价交易方式回购公司股份方案的公告", "plan",
        "编号：临2025-044。回购方案首次披露日2025/11/6。",
    )
    progress = _doc(
        "600519", "2025-11-06", "关于首次回购股份的公告", "first-execution",
        "编号：临2025-045。回购方案首次披露日2025/11/6。2025年11月6日，公司首次实施回购股份100股。",
    )

    event = collect_events("buyback", [plan, progress], _cutoff("2025-11-06"))[0]

    assert event["stage"] == "in_progress"
    assert not event["stage_conflicts"]
