"""覆盖 Spec 134 活动表、跨页角色和同口径判断的解析契约。"""
from datetime import date, datetime, time

from client.services.company_event_contract import EventDocument
from client.services.company_ir_facts import (
    IRExchange,
    compare_ir_topics,
    match_ir_institution,
    match_ir_topic,
    parse_ir_document,
)
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING


def _document(*pages: str, ident: str = "2026-041", day: int = 8) -> EventDocument:
    """构造保留真实版式特征的隔离活动表。"""
    report_day = date(2026, 9, day)
    observed = datetime(2026, 9, 30, 20, tzinfo=BEIJING)
    article = Disclosure("cninfo", ident, "300001.SZ", "甲公司投资者关系活动记录表",
                         report_day, None, "https://static.cninfo.com.cn/example.pdf")
    return EventDocument(article, pages, "0" * 64, observed)


def _heading(ident: str, *, participants: str = "甲基金；甲资产管理有限公司",
             when: str = "2026 年 9 月 8 日（周二）20:00—21:00") -> str:
    """保留分行表头和明确勾选的活动类型。"""
    return (
        "证券代码：300001\n甲公司投资者关系活动记录表\n"
        f"编号：{ident}\n"
        "投资者关\n系活动类\n别\n□业绩说明会 √特定对象调研 ☑ 其他（电话会议）\n"
        f"参与单位\n名称\n{participants}\n"
        f"时间 {when}\n地点 /\n上市公司接\n待人员姓名\n公司副总裁、董事会秘书 张晓明\n"
        "投资者关系\n活动主要\n内容介绍\n"
    )


def test_ir_record_carries_page_and_speaker_boundaries() -> None:
    """断开的名单及答复可合并，投资者口述数字保留在问题。"""
    parsed = parse_ir_document(_document(
        _heading("2026-041", participants="甲基金；甲集团；甲资产管理有限公司；机构乙；\n参会者")
        + "一、投资者问答环节\nQ1：听说有 2900 万只，泰国工厂有这个数字吗？\n"
        + "A1：请以正式数据为准，公司泰国",
        "产能在扩建中。\n二、会议结束。\n日期 2026 年 9 月 8 日",
    ))

    assert parsed is not None
    row, = parsed.questions
    assert parsed.activity_id == "2026-041"
    assert parsed.start_date == parsed.end_date == date(2026, 9, 8)
    assert parsed.start_time == time(20) and parsed.end_time == time(21)
    assert "call" in parsed.event_types and "业绩说明会" not in parsed.reported_types
    assert parsed.hosts[0].name == "张晓明"
    assert parsed.hosts[0].role == "公司副总裁、董事会秘书"
    assert row.question is not None and "2900" in row.question.text
    assert row.answer.pages == (1, 2)
    assert "泰国产能在扩建中" in row.answer.text and "2900" not in row.answer.text
    assert "会议结束" not in row.answer.text
    assert {x.name for x in match_ir_institution(parsed, "甲")} == {"甲基金", "甲集团", "甲资产管理有限公司"}
    assert match_ir_topic(parsed, "不存在的产品量子传感器") == ()


def test_ir_names_split_across_pages_keep_original_entities() -> None:
    """机构写在不同页或跨页时，都保留真实名称和证据位置。"""
    page = _heading("2026-041", participants="基金甲；无限资产管理有限公司；Morgan\nStanley；乙资产")
    index = page.index("乙资产") + len("乙资产")
    parsed = parse_ir_document(_document(page[:index], "管理有限公司" + page[index:]))

    assert parsed is not None
    assert match_ir_institution(parsed, "乙资产管理")[0].pages == (1, 2)
    assert match_ir_institution(parsed, "Morgan Stanley")[0].name == "Morgan Stanley"
    assert parsed.participant_scope == "named"


def test_ir_embedded_participants_and_multi_day_come_from_pdf() -> None:
    """附表包含独立机构页，活动区间不等于披露日期。"""
    cover = _heading("2026-041", participants="详见附件", when="2026年9月1日~9月6日")
    parsed = parse_ir_document(_document(
        "1\n" + cover.replace("公司副总裁、董事会秘书 张晓明", "公司董事会秘书贾晓女士等")
        + "问题1：什么时候披露？\n答复：以公司公告为准。\n附件\n参与单位名称：\n示例投资有限公司",
        "2\n示例基金管理有限公司",
    ))
    missing = parse_ir_document(_document(cover + "问题1：什么时候披露？\n答复：以公司公告为准。\n"))
    anonymous = parse_ir_document(_document(_heading("2026-042", participants="参与网上集体接待日活动的投资者")))

    assert parsed is not None and missing is not None and anonymous is not None
    assert (parsed.start_date, parsed.end_date) == (date(2026, 9, 1), date(2026, 9, 6))
    assert parsed.hosts[0].name == "贾晓"
    assert parsed.participant_scope == "attachment"
    assert parsed.questions[0].answer.text == "以公司公告为准。"
    assert match_ir_institution(parsed, "示例基金")[0].pages == (2,)
    assert missing.participant_scope == "attachment_missing"
    assert anonymous.participant_scope == "anonymous"
    assert anonymous.participants[0].kind == "group"


def test_ir_comparison_aligns_same_forecast_period_and_separates_structure() -> None:
    """两个行业预测适用同一年度，客户结构不充当需求总量。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041")
        + "Q1：明年 2.6T 需求如何？\n"
        + "A1：2027 年 2.6T 行业总体需求与此前预期基本一致，部分客户结构发生变化。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日21:30—22:30")
        + "一、管理层开场白\n1、2027 年 2.6T 行业总体需求仍在原预测范围内，个别客户存在产品结构调整。\n"
        + "二、投资者问答环节\nQ1：能否介绍具体客户的订单？\n"
        + "A1：客户订单涉及商业秘密，无法逐一回应。",
    ))

    assert earlier is not None and later is not None
    result = compare_ir_topics(earlier, later, "2.6T行业需求，传砍单，改口了吗？")
    assert result["status"] == "same_forecast_scope"
    assert "延续" in result["summary"] and "结构" in result["summary"]
    assert any("2027" in text for text in result["shared_axes"])
    client_answer, = match_ir_topic(later, "具体客户的订单细节")
    assert isinstance(client_answer, IRExchange) and "无法逐一回应" in client_answer.answer.text


def test_ir_comparison_distinguishes_technology_from_production() -> None:
    """同一产品的技术应用与方案成熟无法证明量产提前。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041")
        + "Q1：2.6T 产品的放量节奏？\nA1：2.6T 在研发阶段，预计 2028 年方案成熟。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日")
        + "问题1：硅光技术应用？\n答复：硅光技术覆盖下一代产品，包括 2.6T。\n"
        + "问题2：CPO的落地时间？\n答复：CPO 客户已宣布量产。其他组合包括 2.6T。",
    ))

    assert earlier is not None and later is not None
    result = compare_ir_topics(earlier, later, "2.6T量产时间是否提前")
    assert result["status"] == "different_scope"
    assert "无法判定量产是否提前" in result["summary"]
    assert "技术应用" in result["summary"]


def test_ir_comparison_for_actual_delivery_uses_business_assertions() -> None:
    """已交付和收入加速可并列，未披露的分母与财务比例留缺。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "Q1：2.6T 出货进度？\nA1：2.6T 已批量出货，现阶段持续起量。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") + "一、公司高管介绍季度经营情况\n"
        + "三季度收入增长来自高端产品 2.6T 出货扩大，其中 2.6T 收入进一步加速。\n"
        + "二、投资者问答环节\nQ1：2.6T 收入占比？\nA1：具体比例不方便量化。",
    ))

    assert earlier is not None and later is not None
    result = compare_ir_topics(earlier, later, "2.6T 出货进展")
    assert result["status"] == "actual_progress"
    assert "批量" in result["summary"] and "收入" in result["summary"]
    ratio, = match_ir_topic(later, "2.6T 收入占比")
    assert isinstance(ratio, IRExchange)
    assert ratio.answer.text == "具体比例不方便量化。"


def test_ir_refuses_other_issuer_and_non_activity_body() -> None:
    """普通公告和错配代码均不得产生调研事实。"""
    wrong_issuer = _heading("2026-041").replace("300001", "300002")
    assert parse_ir_document(_document(wrong_issuer)) is None
    assert parse_ir_document(_document("证券代码：300001\n股东大会通知\n时间 2026年9月8日")) is None



def test_ir_lookup_filters_roles_without_dropping_original_context() -> None:
    """只查管理层说明时保留该角色，问答选择则仅呈现问和答。"""
    rows = _heading("2026-041") + (
        "一、管理层开场白\n2.6T 明年行业需求看好。\n"
        "二、投资者问答环节\n问：2.6T 什么时间出货？\n回复：2.6T 已批量交付。\n"
    )
    activity = parse_ir_document(_document(rows))
    assert activity is not None
    assert len(match_ir_topic(activity, "2.6T", ("opening",))) == 1
    query, = match_ir_topic(activity, "2.6T", ("qas",))
    assert isinstance(query, IRExchange) and query.question is not None


def test_ir_forecast_revision_reports_published_direction() -> None:
    """同一产品同一期间的行业预期，只有明确披露方向才确认上修。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "问题1：2.6T行业需求怎样？\n答复：2027年2.6T行业总体需求预期与此前一致。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") +
        "问题1：这个市场最新进展呢？\n答复：2027年2.6T行业总体需求预期由约1000万只上调至约1200万只。",
    ))
    assert earlier is not None and later is not None
    comparison = compare_ir_topics(earlier, later, "2.6T的行业需求有变吗")
    assert comparison["status"] == "same_forecast_scope"
    assert "上调" in comparison["summary"]


def test_ir_inline_attachment_heading_and_company_signature() -> None:
    """嵌入附表的机构名单截止于正式说明和签署行。"""
    cover = _heading("2026-041", participants="详见附表")
    activity = parse_ir_document(_document(cover +
        "问题1：内容何时披露？\n答复：以正式公告为准。\n"
        "附表：参与单位名称：\n甲基金管理有限公司\n乙投资有限责任公司\n"
        "备注：以上为实际出席单位。\n2026年9月1日\n甲公司董事会"
    ))
    assert activity is not None
    assert activity.participant_scope == "attachment"
    assert [party.name for party in activity.participants] == ["甲基金管理有限公司", "乙投资有限责任公司"]



def test_ir_compare_margin_range_without_product_uses_same_forecast_period() -> None:
    """毛利率区间的两端都应来自同一期同口径的公司预计。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "问：公司毛利率？\n答：公司预计明年全年综合毛利率为26%至29%。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") +
        "问：对利润表现有没有更新？\n答：预计2027年公司整体毛利率为28%至31%。",
    ))
    assert earlier is not None and later is not None
    result = compare_ir_topics(earlier, later, "毛利率预期有没有变")
    assert result["status"] == "same_forecast_scope"
    assert "2027 年全年" in result["shared_axes"]
    assert "26%至29%" in result["summary"] and "28%至31%" in result["summary"]
    assert "两端均上移" in result["summary"]


def test_ir_compare_capacity_requires_same_region_and_period() -> None:
    """地区或时段变了时，两侧预测应并列供核对。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "问：投资计划？\n答：公司泰国工厂计划2027年年产能达到400万只。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") +
        "问：投资计划有没有更新？\n答：公司泰国工厂2027年年产能计划下调至300万只。",
    ))
    unrelated = parse_ir_document(_document(
        _heading("2026-043", when="2026年9月10日") +
        "问：投资计划有没有更新？\n答：公司国内工厂2028年年产能计划下调至300万只。",
    ))
    assert earlier is not None and later is not None and unrelated is not None
    same = compare_ir_topics(earlier, later, "产能计划变没变")
    assert same["status"] == "same_forecast_scope"
    assert "泰国" in same["shared_axes"] and "下调" in same["summary"]
    other = compare_ir_topics(earlier, unrelated, "产能计划变没变")
    assert other["status"] == "different_scope"
    assert "地区" in other["summary"] and not other["shared_axes"]



def test_ir_demand_comparison_keeps_client_revisions_out_of_aggregate() -> None:
    """同一回答提到个别客户下调时仍以明确的行业总需求为准。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "问：行业需求？\n答：2027年2.6T行业总体需求与此前预期基本一致。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") +
        "问：行业需求？\n答：2027年2.6T行业总体需求仍在原预测范围内，部分客户订单计划下调。",
    ))
    assert earlier is not None and later is not None
    out = compare_ir_topics(earlier, later, "2.6T行业需求")
    assert out["status"] == "same_forecast_scope"
    assert "预期延续" in out["summary"] and "下调该口径" not in out["summary"]


def test_ir_compare_does_not_attribute_another_products_revenue_to_target() -> None:
    """相邻收入表述只归属答复里明确指向的产品。"""
    earlier = parse_ir_document(_document(
        _heading("2026-041") + "Q：2.6T出货进度？\nA：2.6T已批量出货。",
    ))
    later = parse_ir_document(_document(
        _heading("2026-042", when="2026年9月9日") +
        "Q：2.6T今年出货怎样？\nA：2.6T出货规模扩大，4.0T产品收入进一步加速。",
    ))
    assert earlier is not None and later is not None
    out = compare_ir_topics(earlier, later, "2.6T出货")
    assert out["status"] == "actual_progress"
    assert "2.6T 产品收入" not in out["summary"]
