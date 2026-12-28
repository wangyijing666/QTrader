"""核对解禁与股东减持公告原文、主体、期间和证据页。"""
from __future__ import annotations

from datetime import datetime

from client.services.company_event_contract import EventDocument
from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING
from client.services.stock_unlock_reduction_facts import parse_share_disclosure


def _doc(code: str, when: str, title: str, *pages: str) -> EventDocument:
    stamp = datetime.fromisoformat(when).replace(tzinfo=BEIJING)
    article = Disclosure("cninfo", when, code, title, stamp.date(), None, "https://example.org/notice.pdf")
    return EventDocument(article, pages, "notice-sha256", stamp)


def test_issuance_and_listing_share_registration_anchor() -> None:
    issuance = _doc(
        "688256", "2025-10-21", "2025年度向特定对象发行A股股票上市公告书",
        "2025年度向特定对象发行A股股票上市公告书。"
        "发行数量：3,334,946 股。发行对象认购的本次发行的股票自发行结束之日起6个月内不得转让。",
        "根据中国证券登记结算有限责任公司上海分公司于2025年10月16日出具的《证券变更登记证明》。",
    )
    listing = _doc(
        "688256", "2026-04-09", "关于向特定对象发行限售股上市流通的公告",
        "公告编号：2026-015\n本次股票上市流通总数为3,334,946股。上市流通日期为2026年4月16日。"
        "2025年10月16日，公司向特定对象发行人民币普通股3,334,946股，已办理完成登记托管及限售手续。"
        "占目前公司总股本（421,685,170股）的0.79%，共涉及限售股股东数量2名。",
        "（三）限售股上市流通明细清单\n序号 股东名称 持有限售股数量 持有限售股占公司总股本比例 "
        "本次上市流通数量 剩余限售股数量\n1 广发基金管理有限公司 3,000,000 0.71% 3,000,000 0\n"
        "2 UBS AG 334,946 0.08%",
        "2\n334,946 0\n合计 3,334,946 0.79% 3,334,946 0",
    )

    [original] = parse_share_disclosure(issuance)
    [notice] = parse_share_disclosure(listing)

    assert original["kind"] == "lockup"
    assert original["facts"]["issued_shares"]["value"] == 3334946
    assert original["facts"]["lock_months"]["value"] == "6"
    assert "listing_date" not in original["facts"]
    assert original["facts"]["issue_key"]["value"] == notice["facts"]["issue_key"]["value"]
    assert notice["facts"]["listing_date"]["value"] == "2026-04-16"
    assert notice["facts"]["total_share_ratio"]["value"] == "0.79"
    assert notice["facts"]["total_shares"]["value"] == 421685170
    rows = notice["facts"]["holders"]["value"]
    assert [(row["name"], row["listed_shares"]) for row in rows] == [
        ("广发基金管理有限公司", 3000000), ("UBS AG", 334946),
    ]
    assert rows[1]["remaining_restricted_shares"] == 0
    assert rows[1]["evidence"]["page"] == 2


def test_plan_keeps_exact_holder_and_method_caps() -> None:
    doc = _doc(
        "688295", "2026-08-15", "关于持股5%以上股东减持股份计划的公告",
        "公告编号：2026-039\n股东连云港鹰游科技有限公司（曾用名：海南鹰游科技有限公司，以下简称“鹰游科技”）"
        "持有公司股份200,000,000股。\n股东及其一致行动人过去12个月内减持股份情况\n"
        "连云港鹰游纺机集团有限公司 减持9,000,000股。\n二、减持计划的主要内容",
        "股东名称 连云港鹰游科技有限公司\n计划减持数量 不超过：11,700,000股\n"
        "计划减持比例 不超过：1.3%\n减持方式及对应减持数量\n"
        "集中竞价减持，不超过：9,000,000股\n大宗交易减持，不超过：11,700,000股\n"
        "减持期间 2026年9月5日～2026年12月4日\n拟减持股份来源 协议转让取得\n",
    )

    [result] = parse_share_disclosure(doc)

    assert result["holder"] == "连云港鹰游科技有限公司"
    assert set(result["aliases"]) == {"海南鹰游科技有限公司", "鹰游科技"}
    assert result["plan_no"] == "2026-039"
    assert result["facts"]["plan_shares"]["value"] == 11700000
    assert result["facts"]["plan_methods"]["value"] == {"集中竞价": "9000000", "大宗交易": "11700000"}
    assert result["facts"]["plan_start"]["value"] == "2026-09-05"
    assert "actual_shares" not in result["facts"]


def test_progress_keeps_only_direct_holder_and_explicit_segment() -> None:
    doc = _doc(
        "688295", "2026-05-09", "关于股东权益变动触及1%刻度的提示性公告",
        "公告编号：2026-024\n本次权益变动为公司控股股东履行此前披露的减持股份计划，"
        "具体内容详见公司于2026年2月9日披露的《减持股份计划的公告》（公告编号：2026-006），"
        "截至本公告披露日，上述减持计划尚未实施完毕。",
        "2026年5月8日，公司收到中建材联合投资有限公司（以下简称“中联投资”）《关于股份减持的告知函》。"
        "2026年3月27日至2026年5月7日期间，中联投资通过集中竞价交易的方式，"
        "减持股份6,640,800股，占公司总股本的0.7379%；通过大宗交易的方式，"
        "减持股份2,486,600股，占公司总股本的0.2763%。\n"
        "发生直接持股变动的主体\n中建材联合投资有限公司 296,040,082 32.8933 286,912,682 31.8792\n"
        "未发生直接持股变动的主体\n中国复合材料集团有限公司 138,585,176 15.3984 138,585,176 15.3984",
    )

    [result] = parse_share_disclosure(doc)

    assert (result["topic"], result["kind"], result["holder"], result["role"]) == (
        "reduction", "progress", "中建材联合投资有限公司", "控股股东",
    )
    assert result["plan_no"] == "2026-006"
    assert result["plan_disclosed_on"] == "2026-02-09"
    assert result["cumulative"] is False
    facts = result["facts"]
    assert facts["actual_shares"]["value"] == 9127400
    assert facts["actual_methods"]["value"] == {"集中竞价": "6640800", "大宗交易": "2486600"}
    assert facts["actual_start"]["value"] == "2026-03-27"
    assert facts["actual_through"]["value"] == "2026-05-07"
    assert facts["notice_received_on"]["value"] == "2026-05-08"
    assert facts["holding_before"]["value"] == 296040082
    assert facts["holding_after"]["value"] == 286912682


def test_result_reads_cumulative_quantity_and_fields_across_pages() -> None:
    doc = _doc(
        "688295", "2026-06-10", "关于控股股东减持股份结果公告",
        "公告编号：2026-027\n公司于2026年2月9日披露了《控股股东减持计划公告》（公告编号：2026-006）。",
        "二、减持计划的实施结果\n股东因披露的减持时间区间届满\n"
        "股东名称 中建材联合投资有限公司\n减持计划首次披露日期 2026年2月9日\n"
        "减持数量 13,972,000股\n减持期间 2026年3月26日～2026年6月3日\n"
        "减持方式 集中竞价减持，9,000,000股\n大宗交易减持，4,972,000股\n"
        "减持价格区间 46.10～61.18元/股\n减持总金额 781,988,419.97元\n"
        "减持完成情况 未完成：13,028,000股\n减持比例 1.5524%\n原计划减持比例 不超过：3%",
        "2\n当前持股数量 284,427,282股\n当前持股比例 31.6030%\n是否提前终止减持计划 □是 √否",
    )

    [result] = parse_share_disclosure(doc)

    assert result["plan_no"] == "2026-006"
    assert result["end_reason"] == "expired"
    assert result["cumulative"] is True
    facts = result["facts"]
    assert facts["actual_shares"]["value"] == 13972000
    assert facts["remaining_shares"]["value"] == 13028000
    assert facts["actual_ratio"]["value"] == "1.5524"
    assert facts["actual_amount"]["value"] == "781988419.97"
    assert (facts["price_min"]["value"], facts["price_max"]["value"]) == ("46.10", "61.18")
    assert facts["holding_after_ratio"]["value"] == "31.6030"
    assert facts["holding_after"]["evidence"]["page"] == 3


def test_parallel_plans_and_confirmed_zero_are_kept_separate() -> None:
    plan = _doc(
        "688295", "2026-07-10", "关于股东减持股份计划的公告",
        "公告编号：2026-035\n二、减持计划的主要内容\n"
        "股东名称 甲投资有限公司\n计划减持数量 不超过：5万股\n"
        "股东名称 乙投资有限公司\n计划减持数量 不超过：2万股\n",
    )
    finished = _doc(
        "688295", "2026-11-10", "关于股东减持股份结果公告",
        "公告编号：2026-050\n二、减持计划的实施结果\n"
        "股东名称 乙投资有限公司\n减持计划首次披露日期 2026年7月10日\n"
        "减持数量 0股\n减持比例 0%\n减持完成情况 未实施",
    )

    plans = parse_share_disclosure(plan)
    [ending] = parse_share_disclosure(finished)

    assert [(item["holder"], item["facts"]["plan_shares"]["value"]) for item in plans] == [
        ("甲投资有限公司", 50000), ("乙投资有限公司", 20000),
    ]
    assert ending["holder"] == "乙投资有限公司"
    assert ending["end_reason"] == "not_executed"
    assert ending["facts"]["actual_shares"]["value"] == 0


def test_passive_change_and_shareholder_inquiry_are_excluded() -> None:
    passive = _doc(
        "688295", "2026-05-09", "关于股东权益变动触及1%刻度的提示性公告",
        "本次权益变动由公司总股本增加引起，股东持股数量未发生变化。"
        "此前披露的减持股份计划尚未实施完毕。",
    )
    adviser = _doc(
        "688295", "2026-05-09", "保荐机构关于首次公开发行部分限售股上市流通的核查意见",
        "本次股票上市流通日期为2026年5月19日。",
    )

    assert parse_share_disclosure(passive) == []
    assert parse_share_disclosure(adviser) == []


def test_horizontal_unlock_table_preserves_release_and_actual_listing() -> None:
    doc = _doc(
        "001391", "2025-12-27", "关于首次公开发行战略配售限售股上市流通公告",
        "公告编号：2025-065\n本次上市流通的限售股份为公司首次公开发行战略配售股份。"
        "本次解除限售股份数量为102,249,488股，占公司总股本的21.88%，"
        "本次实际可上市流通数量为500,000股，占公司总股本的0.11%。"
        "本次解除限售股份上市流通日期为2025年12月30日。\n"
        "本次申请解除股份限售的股东人数为1名。",
        "4.本次股份解除限售及上市流通具体情况如下：\n"
        "序号 姓名 所持限售股份总数 本次申请解除限售股份数量 实际可上市流通的股份数量\n"
        "1 谢晓华 102,249,488 102,249,488 500,000\n合计 102,249,488 102,249,488 500,000",
    )

    [result] = parse_share_disclosure(doc)

    facts = result["facts"]
    assert facts["listing_date"]["value"] == "2025-12-30"
    assert facts["unlock_shares"]["value"] == 102249488
    assert facts["listed_shares"]["value"] == 500000
    assert facts["total_share_ratio"]["value"] == "21.88"
    assert facts["listed_total_share_ratio"]["value"] == "0.11"
    [holder] = facts["holders"]["value"]
    assert holder["name"] == "谢晓华"
    assert holder["released_shares"] == 102249488
    assert holder["listed_shares"] == 500000


def test_horizontal_result_preserves_plan_end_and_actual_dates() -> None:
    doc = _doc(
        "001391", "2026-05-14", "关于股东减持股份实施情况暨期限届满的公告",
        "公告编号：2026-027\n公司于2026年1月24日披露了《关于股东减持股份计划预披露公告》"
        "（公告编号：2026-002），公司股东国风投创新投资基金股份有限公司（以下简称“国风投创新基金”）"
        "计划在三个月内（即2026年2月14日至2026年5月13日）以集中竞价及大宗交易方式"
        "减持公司股份不超过124,498,447股（占公司股份总数的1.02%）。",
        "股东名称 减持方式 减持期间 减持价格区间（元/股） 减持均价（元/股） "
        "减持股数（股） 减持比例（%） 减持股份来源\n"
        "国风投\n创新基\n金\n集中\n竞价\n交易\n2026年2月25日\n至\n2026年5月8日\n"
        "5.16-6.00 5.39 68,765,289 0.56\n战略\n配售\n大宗\n交易\n-- -- -- -- -- -- "
        "合计 -- -- 5.39 68,765,289 0.56 -- 2.股东本次减持前后持股情况\n"
        "本次减持前持有股份 本次减持后持有股份 股数（股） 比例（%） 股数（股） 比例（%）\n"
        "国风投创新基金\n合计持有股份\n124,498,447 1.02 55,733,158 0.46",
        "截至本公告披露日，本次减持计划期限届满，实施情况与此前已披露的减持计划一致。",
    )

    [notice] = parse_share_disclosure(doc)

    assert notice["kind"] == "result"
    assert notice["holder"] == "国风投创新投资基金股份有限公司"
    assert notice["plan_no"] == "2026-002"
    assert notice["end_reason"] == "expired"
    facts = notice["facts"]
    assert facts["plan_end"]["value"] == "2026-05-13"
    assert facts["actual_start"]["value"] == "2026-02-25"
    assert facts["actual_through"]["value"] == "2026-05-08"
    assert facts["actual_shares"]["value"] == 68765289
    assert facts["actual_ratio"]["value"] == "0.56"
    assert facts["holding_after"]["value"] == 55733158
    assert facts["share_origin"]["value"] == "战略配售"


def test_partial_correction_has_reference_and_only_updated_field() -> None:
    doc = _doc(
        "688295", "2026-02-10", "关于控股股东减持股份计划的更正公告",
        "公告编号：2026-007\n公司于2026年2月9日披露了《关于控股股东减持股份计划的公告》"
        "（公告编号：2026-006）。本次更正适用公司控股股东中建材联合投资有限公司（以下简称“中联投资”）。"
        "更正前：计划减持数量不超过27,000,000股，计划减持比例不超过3%。"
        "更正后：计划减持数量不超过26,000,000股。除上述更正外，原公告其他内容不变。",
    )

    [result] = parse_share_disclosure(doc)

    assert result["correction"] is True
    assert result["replaces"] == "2026-006"
    assert result["kind"] == "plan"
    assert result["holder"] == "中建材联合投资有限公司"
    assert result["facts"]["plan_shares"]["value"] == 26000000
    assert "plan_ratio" not in result["facts"]


def test_result_holding_unit_correction_has_no_new_actual_trades() -> None:
    doc = _doc(
        "301050", "2025-10-21", "关于董事、高级管理人员减持股份计划期间届满暨实施情况更正公告",
        "公告编号：2025-038\n公司于2025年10月20日披露了《关于董事、高级管理人员减持股份计划期间届满暨实施情况公告》"
        "（公告编号：2025-037）。更正前：本次减持前持有股份股数（万股）本次减持后持有股份股数（万股）。"
        "更正后：本次减持前持有股份股数（股）本次减持后持有股份股数（股）。原公告其他内容不变。",
    )

    [result] = parse_share_disclosure(doc)

    assert result["kind"] == "result"
    assert result["correction"] is True
    assert result["replaces"] == "2025-037"
    assert result["facts"] == {}
    assert {
        key: (correction["previous_unit"], correction["unit"], correction["evidence"]["page"])
        for key, correction in result["unit_changes"].items()
    } == {"holding_before": ("万股", "股", 1), "holding_after": ("万股", "股", 1)}


def test_explicit_no_trades_on_termination_and_unlock_withdrawal() -> None:
    terminated = _doc(
        "300319", "2026-07-31", "关于控股股东提前终止股份减持计划的公告",
        "公告编号：2026-037\n公司控股股东深圳远致富海电子信息投资企业（有限合伙）"
        "（以下简称“远致富海电子信息”）于2026年5月22日披露了《关于控股股东减持公司股份的预披露公告》"
        "（公告编号：2026-018）。公司收到远致富海电子信息出具的《关于未减持股份并提前终止减持计划的告知函》，"
        "远致富海电子信息决定提前终止股份减持计划。"
        "截至本公告日，远致富海电子信息未通过任何方式减持其持有的公司股份。",
    )
    withdrawn = _doc(
        "688256", "2026-04-10", "关于撤回向特定对象发行限售股上市流通公告的公告",
        "公告编号：2026-010\n公司于2026年4月9日披露《关于向特定对象发行限售股上市流通公告》"
        "（公告编号：2026-009），现决定撤回上述公告。",
    )

    [result] = parse_share_disclosure(terminated)
    [cancelled] = parse_share_disclosure(withdrawn)

    assert (result["kind"], result["plan_no"], result["end_reason"]) == ("result", "2026-018", "not_executed")
    assert result["facts"]["actual_shares"]["value"] == 0
    assert result["holder"] == "深圳远致富海电子信息投资企业(有限合伙)"
    assert cancelled["kind"] == "withdrawal"
    assert cancelled["replaces"] == "2026-009"
    assert "listing_date" not in cancelled["facts"]


def test_original_holding_table_keeps_raw_numbers_and_its_published_unit() -> None:
    doc = _doc(
        "301050", "2025-10-20", "关于董事、高级管理人员减持股份计划期间届满暨实施情况公告",
        "公告编号：2025-037\n公司于2025年6月26日披露了《关于董事、高级管理人员减持股份预披露的公告》。"
        "股东减持股份计划期间于2025年10月17日届满。\n股东名称 减持方式 减持期间 "
        "减持均价（元/股） 减持区间（元/股） 减持股数（股） 减持股份占公司总股本的比例",
        "桂峻 集中竞价 2025年7月31日-2025年8月5日 52.9194 51.49-54.58 98,000 0.0401%\n"
        "刘潇寒 集中竞价 2025年8月29日 56 / 11,700 0.0048%\n"
        "2.股东本次减持前后持股情况\n本次减持前持有股份 本次减持后持有股份\n"
        "股数（万股） 占总股本比例（%） 股数（万股） 占总股本比例（%）\n"
        "桂峻\n合计持有股份 709,920 0.2905% 611,920 0.2504%\n"
        "刘潇寒\n合计持有股份 93,960 0.0384% 82,260 0.0337%",
    )

    [first, second] = parse_share_disclosure(doc)

    assert (first["holder"], second["holder"]) == ("桂峻", "刘潇寒")
    facts = first["facts"]
    assert facts["holding_before"]["raw_value"] == "709,920"
    assert facts["holding_before"]["raw_unit"] == "万股"
    assert facts["holding_before"]["value"] == 7099200000
    assert facts["actual_shares"]["value"] == 98000
    assert "price_min" not in second["facts"]


def test_horizontal_plan_keeps_each_officers_limit_and_relative_dates() -> None:
    doc = _doc(
        "301050", "2025-06-26", "关于董事、高级管理人员减持股份预披露的公告",
        "公告编号：2025-026\n二、本次减持计划的主要内容\n股份来源：公司限制性股票激励计划归属的股份。\n"
        "序号 股东名称 减持方式\n拟减持股份数量（股） 拟减持股份占公司总股本的比例\n"
        "1 桂峻 集中竞价交易 177,480 0.0726%\n",
        "2 刘凤娟 集中竞价交易 27,123 0.0111%\n"
        "4.减持期间：公司关于本次减持股份事项的公告披露之日起15个交易日之后的3个月内。",
    )

    [first, second] = parse_share_disclosure(doc)

    assert (first["holder"], second["holder"]) == ("桂峻", "刘凤娟")
    assert first["facts"]["plan_shares"]["value"] == 177480
    assert second["facts"]["plan_shares"]["value"] == 27123
    assert second["facts"]["plan_methods"]["value"] == {"集中竞价": "27123"}
    assert second["facts"]["plan_shares"]["evidence"]["page"] == 2
    assert "plan_start" not in first["facts"]
