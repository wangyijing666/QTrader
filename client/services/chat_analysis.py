"""普通对话按证据计划读取数据，再回答用户的分析问题。"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import combinations, islice
from math import isfinite
from statistics import StatisticsError, correlation, fmean, pstdev
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

from client.infra import execution_evidence as observe
from client.services.archived_stock_candidates import MAX_STOCK_CANDIDATES
from client.services.chat_daily import DailyCalculation, DailyDisplay, DailyWindowStep, complete_daily_bars
from client.services.chat_dates import requested_cutoff
from client.services.chat_fact_summary import market_overview_for_agent, same_day_limit_counts, stock_breadth_counts
from client.services.data_source import normalize_stock_code
from client.services.market_concepts import sector_name_key
from client.services.market_public_quotes import public_stock_supported
from client.services.market_quote_time import VERIFIED_CLOSE, quote_timestamp
from client.services.market_review import INDEX_CODES
from client.services.stock_indicator_views import read_facts
from client.services.stock_indicators import FINANCIAL, TOOL as INDICATOR_TOOL
from client.services.report_dates import POSTCLOSE_START, closed_trade_window
from client.services.sector_news import collect_sector_news, publication_day
from client.services.stock_review import intraday_metrics

_CN_TZ = timezone(timedelta(hours=8))
_SYMBOL_LIMIT = 12
_DEFAULT_DAILY_BARS = 20
_STOCK_DAILY_SOURCE_LABELS = {"mysql": "MySQL", "mysql/tdx": "MySQL（通达信归档）", "腾讯财经": "腾讯财经",
                              "通达信原始日线及除权记录": "通达信原始日线及除权记录"}
_INLINE_EVIDENCE_ID = re.compile(r"[ \t]*[（(\[【]\s*E\d+(?:\s*[,，、]\s*E\d+)*\s*[）)\]】]")
_CLOSE_CLAIM_DAY = re.compile(r"(?:(\d{4})\s*[-年]\s*)?(\d{1,2})\s*[-月]\s*(\d{1,2})(?:\s*日)?(?!\d)")
_CLOSE_STREAK = re.compile(
    r"(?:连续|一路|逐日|每天|连)(?:[\d一二两三四五六七八九十数多]+(?:个)?(?:交易)?[日天])?"
    r"(?:地)?(上涨|下跌|回升|回落|反弹|走高|走低|收高|收低|收涨|收跌|上行|下行|上升|下降|攀升|抬升|下挫)"
)
_STOCK_VOLUME_SHARES = re.compile(r"成交量[^，；。\d]{0,20}(\d[\d,]*(?:\.\d+)?)\s*([万亿]?)\s*股")
_CLOSE_CHANGE_COUNT = re.compile(
    r"([\d一二两三四五六七八九十]+)\s*个(?:相邻)?收盘(?:间隔(?:[（(][^）)]{1,180}[）)])?)?的?"
    r"(?:收盘变化|涨跌幅|变动幅度)(?:均|都)(?:不足|低于|小于|(?P<inclusive>在))"
    r"\s*(?P<limit>\d+(?:\.\d+)?)\s*[%％](?(inclusive)\s*以内)"
)
_UP_DOWN_DAYS = re.compile(
    r"([\d零一二两三四五六七八九十百]+)\s*(?:天|个?交易日)(?:上涨|收涨)[、,，和及]\s*"
    r"([\d零一二两三四五六七八九十百]+)\s*(?:天|个?交易日)(?:下跌|收跌)"
)
_STOCK_READS = {"quote", "kline", "intraday", "news", "disclosure", "financial", "reports", "report_excerpt"}
_PRICE_READS = {"quote", "kline", "intraday"}
_TREND_PRICE_READS = _PRICE_READS | {"sector", "market", "sector_rotation"}
_ABSOLUTE_SIGNAL_LEVEL = re.compile(r"(\d+(?:\.\d+)?)\s*[%％点元]")
_SINGLE_CLOSE_TRIGGER = re.compile(
    r"(?:若|如果|一旦|待|只有|后续|明日|下一交易日)[^。；！？，\n]{0,30}"
    r"(?:站上|站稳|突破|跌破|守住|高于|低于|收复)\s*(?P<level>\d+(?:\.\d+)?)\s*[点元%％]"
)
_REVIEW_AMOUNT_AS_TURNOVER_RATE = re.compile(r"换手率\s*(?:[：:]|约为|约|为|是)?\s*\d+(?:\.\d+)?\s*倍")
_BREADTH_CLAIM = re.compile(
    r"(?:(?P<short>涨多跌少|跌多涨少|涨少跌多|跌少涨多)|"
    r"(?P<left>上涨|下跌)(?:股票)?家数(?:明显|略|仍|远)?(?P<relation>多于|超过|高于|大于|少于|低于|小于)"
    r"(?P<right>上涨|下跌)(?:股票)?(?:家数)?(?:的?(?P<multiple>\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)倍)?)"
    r"(?:(?:这一?条件)?(?P<negated>不)?成立)?$"
)
_INDEX_WEIGHT_ATTRIBUTION = re.compile(
    r"(?:来自|源于|归因于|由于|主要是|在于|说明|表明|显示)[^，。；！？]{0,18}(?:权重股|权重成分|权重板块)[^，。；！？]{0,12}(?:拖累|拉动|贡献)"
    r"|(?:权重股|权重成分|权重板块)[^，。；！？]{0,12}(?:拖累|拉动|导致|推动)[^，。；！？]{0,8}(?:指数|沪深|大盘|分化)")
_REVIEW_DAY_KLINE_COUNT = re.compile(
    r"(?P<label>日\s*K\s*实际计数|(?:日\s*K\s*)?覆盖基准|基准)\s*(?:[：:]|为|是)?\s*"
    r"(?P<count>[0-9][0-9,，]*)\s*只", re.I,
)
_SUPPLEMENT = ("quote", "kline", "intraday", "market", "sector", "news", "disclosure", "financial", "reports", "macro")
_SECTOR_DETAILS = {"sector_benchmark", "sector_member_sample", "sector_filings"}
_TOOLS = {
    "quote": (INDICATOR_TOOL, "实时报价"), "kline": (INDICATOR_TOOL, "历史 K 线"),
    "intraday": ("get_intraday_data", "分时行情"), "market": ("get_market_overview", "大盘概览"),
    "sector": ("get_sector", "板块行情"), "news": ("get_stock_news", "媒体索引"),
    "sector_rotation": ("get_sector_rotation", "板块轮动归档"),
    "post_market_review": ("get_post_market_review", "盘后复盘"),
    "disclosure": (INDICATOR_TOOL, "公告索引"), "financial": (INDICATOR_TOOL, "财务数据"),
    "reports": ("get_report_data", "券商研报索引"), "macro": ("get_macro_indicators", "宏观指标"),
    "report_excerpt": ("search_research_kb", "研报片段"),
}
_READ_GUIDES = {
    "quote": "单笔报价和数据时间，不能确定多日方向",
    "kline": "所问证券或指数的收盘序列、区间收益，可用 window_bars 指定根数",
    "intraday": "指定交易日的分时路径与实测极值",
    "market": "同日指数、个股广度与市场快照",
    "sector": "按原板块身份取行情，window_bars 指定收盘根数，核实身份后可取同口径历史",
    "news": "已收录的报道索引或获准查询的板块报道，count 为条数",
    "disclosure": "用户点名证券的披露索引，核对发布日期",
    "financial": "指定证券的实际报告期和财务字段",
    "reports": "已登记券商研报的索引和发布日期",
    "macro": "相关统计期内的宏观指标，focus 仅填所问指标",
    "sector_benchmark": "匹配板块同一组收盘日的基准收益和超额百分点",
    "sector_member_sample": "已核实的期末成分样本，count 最多为二",
    "sector_filings": "已核实的公开板块与成员相关披露原件",
}


def read_catalogue(choices: list[str]) -> dict[str, str]:
    """只向决策请求展示当前允许执行的能力及其证据口径。"""
    return {kind: _READ_GUIDES[kind] for kind in choices}


_FIELDS = {
    "quote": "code name last_price last_close open high low change_pct volume amount turnover_rate",
    "sector": "name code type close price_basis avg_change_pct change_pct member_count dated_member_count "
              "member_quote_date member_as_of up_count down_count flat_count total_amount amount history_read_via",
    "news": "title source publish_time available_at",
    "disclosure": "title date",
    "financial": "stock_code report_date report_type published_at data_version " + " ".join(FINANCIAL.values()),
    "reports": "stock_code report_date broker rating target_price title",
    "macro": "indicator value unit period fetched_at",
}
_Read = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
_ReadKind = Literal["quote", "kline", "intraday", "market", "sector", "sector_rotation", "post_market_review", "news", "disclosure", "financial", "reports", "report_excerpt", "macro",
                    "sector_benchmark", "sector_member_sample", "sector_filings", "stock_candidates", "task_results"]


class SectorAmbiguity(ValueError):
    """保存供应商返回的不同板块，供原任务按已选代码继续。"""

    def __init__(self, focus: str, choices: list[dict[str, str]]) -> None:
        super().__init__(f"「{focus}」对应多个板块，请选择要分析的板块。")
        self.selection = {"focus": focus, "choices": choices}


class AnalysisReadProposal(BaseModel):
    """提供给路由模型的证据选择字段。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: _ReadKind | None = None
    focus: str | None = Field(default=None, max_length=60, description="仅板块名称或宏观指标键")
    count: int | None = Field(default=None, ge=1, le=20,
                              description="媒体条数、板块代表成分示例数（一至二个）或开放选股数量（一至十二只）")
    required: bool = Field(default=False, description="仅明确作为分析主体的指定板块填写 true，背景资料省略")
    window_bars: int | None = Field(default=None, ge=2, le=500, description="在本项截止日以内需要核对的日线根数")
    trade_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                                   description="独立快照日期，仅 market 或 sector 的单日快照可填")
    snapshot: bool = Field(default=False, description="仅 sector 中另取同日板块及成分股快照时为真")
    purpose: str = Field(default="", max_length=140, description="这次补读能解决原问题中的哪项事实缺口")


class AnalysisRead(AnalysisReadProposal):
    """由宿主执行的已登记资料类型。"""

    kind: _ReadKind = Field()

    @model_validator(mode="after")
    def validate_snapshot_scope(self) -> AnalysisRead:
        """将独立快照与区间行情的参数区分开。"""
        if self.trade_date:
            date.fromisoformat(self.trade_date)
            if self.kind != "market" and not (self.kind == "sector" and self.snapshot):
                raise ValueError("独立快照日期仅用于大盘或具名板块快照")
        if self.snapshot and (self.kind != "sector" or not self.focus or self.window_bars):
            raise ValueError("板块快照需要指定板块名称，不填写日线根数")
        return self


class ReportReviewPlan(BaseModel):
    """正式财报解读及单季询问的范围。"""

    model_config = ConfigDict(extra="forbid")
    report_period: str | None = Field(default=None, pattern=r"^\d{4}-(03-31|06-30|09-30|12-31)$",
                                     description="明确报告期，和已公开截止日期分开")
    report_type: Literal["Q1", "Q2", "Q3", "Q4"] | None = Field(
        default=None, description="一季报 Q1，半年报 Q2，三季报 Q3，年报 Q4。原问未限定报告类型时省略。")
    basis: Literal["cumulative", "quarter"] | None = Field(
        default=None, description="明确问某一个季度填 quarter。半年报、三季报、年报的累计口径留空。")
    known_at: str | None = Field(default=None, max_length=35, description="只在原问限制可见时间时填写 ISO 日期或带 +08:00 的时刻")
    report_scope: Literal["合并报表", "母公司报表"] | None = None
    dimension: Literal["product", "industry", "region", "channel"] | None = Field(
        default=None, description="仅明确问哪项业务带动增长时填写。未指明时按产品线 product。")


ReviewRole = Literal["charles-data", "zoe-analysis", "kris-risk", "ethan-plans"]


DailyField = Literal["close", "volume", "amount"]
DailyRelation = Literal["gt", "gte", "lt", "lte", "eq"]
DailyScope = Literal["any", "last", "all"]


def excludes_first_session(phrase: str) -> bool:
    """原问明确排除首日时，比较基准只能来自窗口内。"""
    return bool(re.search(r"(?:首日|第一个交易日).{0,8}(?:除外|不计|不算)|[仅只]比区间内相邻", phrase))


class DailyPredicateProposal(BaseModel):
    """日线字段与上一交易日、同窗极值或算术均值的可计算比较。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    field: DailyField | None = None
    relation: DailyRelation | None = None
    against: Literal["previous", "window_min", "window_max", "window_mean"] = "previous"


class DailyPredicate(DailyPredicateProposal):
    """建立运算关系前必须有字段和运算符。"""

    field: DailyField = Field()
    relation: DailyRelation = Field()


class DailyCheckProposal(BaseModel):
    """对同一证券的真实日线检查一个必答判断。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    point: int | None = Field(default=None, ge=1, le=6, description="绑定 analysis.answer_points 中的一基问项编号")
    scope: DailyScope | None = Field(default=None, description="区间曾满足、末日满足、区间每日均满足")
    streak: int = Field(default=1, ge=1, le=60, description="连续满足的交易日数。单次判断用 1")
    include_first: bool = Field(default=False, description="逐日与各自前一交易日比较时包括区间首日。仅比较区间内相邻收盘时省略")
    conditions: list[DailyPredicateProposal] = Field(default_factory=list, max_length=4, description="同一交易日需同时成立的关系")


class DailyCheck(DailyCheckProposal):
    """由宿主执行的已绑定计算。"""

    point: int = Field(ge=1, le=6)
    scope: DailyScope = Field()
    conditions: list[DailyPredicate] = Field(min_length=1, max_length=4)

    def bind(self, point: int, phrase: str) -> DailyCheck:
        """以原文明确给出的连续次数及首日前收口径约束运算。"""
        streak = self.streak
        if amount := re.search(r"连续[^。！？；，]{0,8}?([零一二两三四五六七八九十百\d]+)(?:次|(?:个)?(?:交易日|天|日))", phrase):
            streak = _count_value(amount[1])
            if not 1 <= streak <= 60:
                raise ValueError("逐日条件仅支持连续 1 至 60 次，超出范围请保留原问项并说明限制")
        include_first = self.include_first
        if any(rule.against == "previous" for rule in self.conditions):
            if excludes_first_session(phrase):
                include_first = False
            elif re.search(r"(?:前一|上一)(?:个)?(?:交易日|日|天)|前收", phrase):
                include_first = True
        return self.model_copy(update={"point": point, "streak": streak, "include_first": include_first})


class _AnalysisPlanFields(BaseModel):
    """分析计划的时间范围、标的和复核范围。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    stocks: list[str] = Field(default_factory=list, max_length=_SYMBOL_LIMIT)
    benchmarks: list[Literal["000001.SH", "399001.SZ", "399006.SZ", "000688.SH", "000016.SH", "000300.SH", "000905.SH"]] = Field(
        default_factory=list, max_length=4,
    )
    include_macd: bool = Field(default=False, description="明确询问 MACD、DIF 或 DEA 时填写，按每个目标的 K 线计算")
    focused_output: Literal["decision", "macd"] | None = Field(default=None,
        description="仅需回答投资倾向、依据和复查条件用 decision；仅查或解读 MACD 用 macd；另有解释、走势或比较任务时省略")
    measurement: Literal["sector_day", "breadth", "breadth_change", "daily_close", "daily_changes", "close_position",
                         "index_change", "index_range", "headline_price", "quote_position", "market_week_trend"] | None = Field(default=None,
        description="原问的主要交付可以用实测行情直接核对时，选择匹配的读数，真正开放的研判留空")
    judgment_request: str = Field(default="", max_length=600,
        description="个股日线除读数外还要解释、比较口径或核验规则时，逐字摘录本项要求判断的原话")
    answer_points: list[Annotated[str, Field(min_length=2, max_length=220)]] = Field(
        default_factory=list, max_length=6, description="开放行情分析中的各项必答要求，逐字摘录本项用户原话")
    price_basis: Literal["raw"] | None = Field(default=None, description="个股明确要求未复权或原始价格时填写 raw")
    first_day_change: bool = Field(default=False, description="明确要求或允许用区间首日之前的前收时为真")
    daily_checks: list[DailyCheckProposal] = Field(default_factory=list, max_length=6,
        description="同一只股票可用明确日线操作数核算的必答项。其他问项仍保留在 answer_points")
    daily_steps: list[dict[str, Any]] = Field(default_factory=list, max_length=12,
        description="单股确定区间内的选日算式。必须同时填逐字 answer_points。每步的 point 对应该问项下标（一基）。"
                    "operation 仅 read、difference、change_pct、ratio。先用 read 和 select 选日，后续用 date_from 引用全部所需选日步骤。")
    holdings: Literal["all", "selected"] | None = None
    specialist: Literal["zoe-analysis", "kris-risk"] | None = None
    review_chain: list[ReviewRole] = Field(default_factory=list, max_length=4,
        description="用户明确要求的专业核对顺序。只读同一项证据，不创建计划。")
    review_request: str = Field(default="", max_length=600, description="逐字摘录本项明确要求专业核对的连续原话")
    rank_by: Literal["lowest_return", "highest_return"] | None = None
    trend_continuation: bool = Field(default=False, description="用户询问未来走势是否延续。只标记问题含义，回答形式由证据决定")
    causal_attribution: bool = Field(
        default=False, description="原问明确要求核实涨跌由什么造成时为真；判断趋势、对比盘面数据或说明观察指标时省略",
    )

    @field_validator("trend_continuation", mode="before")
    @classmethod
    def read_stored_outlook(cls, value: Any) -> Any:
        """接续旧会话时保留走势意图，丢弃旧版版式选项。"""
        if value in ("focused", "with_details"):
            return True
        return False if value is None else value
    sector_trend_summary: bool = Field(default=False, description="仅描述指定板块过去一段走势、同期指数及可选报道背景")
    comparison_window: Literal["week_to_date", "requested", "week_records"] | None = Field(default=None,
        description="板块与基准的比较。本周收益用 week_to_date；盘点本周实际收录的首末与缺日用 week_records；指定其他区间用 requested")
    verify_publications: bool = Field(default=False, description="本项明确需要最新财报或近期公开消息，核对发布日期及报告期")
    report_review: ReportReviewPlan | None = Field(
        default=None, description="解读正式财报或明确问单季时只选 financial。研报与实绩联合核对时可填明确的 report_period。")
    public_web_search: bool = Field(default=False, description="本项开放分析可能需要近期公开新闻、公告或事件，可给研判模型提供搜索工具")
    count_basis: Literal["bars", "returns", "previous"] | None = None
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                             description="明确指定的日期或区间截止日；最新行情留空")
    start_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    period: Literal["1d", "1w", "1M", "1Q", "1Y"] | None = None
    count: int | None = Field(default=None, ge=1, le=500)


class AnalysisPlanProposal(_AnalysisPlanFields):
    """模型侧递交计划候选，允许其他子任务不包含分析字段。"""

    reads: list[AnalysisReadProposal] = Field(default_factory=list, max_length=6)


class AnalysisPlan(_AnalysisPlanFields):
    """执行前逐项验证计划，已登记的证据类型至少有一项。"""

    reads: list[AnalysisRead] = Field(min_length=1, max_length=6)
    daily_checks: list[DailyCheck] = Field(default_factory=list, max_length=6)
    daily_steps: list[DailyWindowStep] = Field(default_factory=list, max_length=12)

    @property
    def review_roles(self) -> list[ReviewRole]:
        """保留旧单专家提案和已存的续接任务。"""
        return self.review_chain or ([self.specialist] if self.specialist else [])

    @property
    def snapshot_portfolio(self) -> bool:
        """持仓和最新报价足以回答的计划保持在快照范围内。"""
        return bool(self.holdings and not self.date and not self.start_date
                    and all(read.kind == "quote" for read in self.reads))

    @property
    def sector_scope(self) -> bool:
        """计划以已命名的板块为对象，未要求绑定个股、持仓或证券收益排名。"""
        return not (self.stocks or self.holdings or self.rank_by) and any(
            read.kind == "sector" and (read.focus or "").strip() for read in self.reads
        )

    @property
    def read_kinds(self) -> set[str]:
        """区间走势回顾和明确指定的多日板块基准均绑定一次同期对照。"""
        kinds: set[str] = {read.kind for read in self.reads}
        if self.sector_scope and any(read.required for read in self.reads) and (
            self.sector_trend_summary or self.comparison_window is not None or self.benchmarks
        ):
            kinds.add("sector_benchmark")
        return kinds

    @model_validator(mode="after")
    def validate_window(self) -> AnalysisPlan:
        """拒绝无效日期、倒置的时间窗和超出契约的筛选条件。"""
        if self.daily_steps:
            if {step.point for step in self.daily_steps} != set(range(1, len(self.answer_points) + 1)):
                raise ValueError("daily_steps 必须同时提供逐字 analysis.answer_points。逐条列出独立选日及后续交付，"
                                 "每步 point 指向真实问项。后续 date_from 必须包含该算式需要的全部选日步骤。")
            if (len(self.stocks) != 1 or self.read_kinds != {"kline"} or self.period not in (None, "1d")
                    or not self.start_date or not self.date or self.start_date == self.date
                    or self.holdings or self.benchmarks or self.daily_checks or self.review_roles
                    or self.measurement or self.rank_by or self.trend_continuation or self.causal_attribution
                    or not any(step.date_from for step in self.daily_steps)
                    or any(link >= index for index, step in enumerate(self.daily_steps, 1) for link in step.date_from)):
                raise ValueError("选日算式使用单股、同一明确起止日线窗口；覆盖全部原文问项并只引用较早的步骤。")
        if self.daily_checks:
            points = {check.point for check in self.daily_checks}
            if (len(self.stocks) != 1 or "kline" not in self.read_kinds or self.period not in (None, "1d")
                    or len(points) != len(self.daily_checks) or max(points) > len(self.answer_points)):
                raise ValueError("逐日条件使用同一只股票的日线，每个条件绑定一个不同的必答项")
            if any(check.include_first
                   and any(predicate.against == "previous" for predicate in check.conditions) for check in self.daily_checks):
                self.first_day_change = True
        if len(set(self.review_chain)) != len(self.review_chain):
            raise ValueError("同一专业角色只能核对一次同一批证据")
        if self.specialist and self.review_chain and self.specialist not in self.review_chain:
            raise ValueError("明确分工只填写 review_chain，不得另加 specialist")
        if (self.review_chain or self.review_request) and (not self.review_request.strip() or not self.review_roles):
            raise ValueError("明确要求角色核对时同时填写 review_chain 和用户原文 review_request")
        if self.review_chain and self.rank_by:
            raise ValueError("排名与专业解读应独立交付，后者按排名结果绑定证券")
        end = date.fromisoformat(self.date) if self.date else None
        start = date.fromisoformat(self.start_date) if self.start_date else None
        if start is not None and end is not None and start > end:
            raise ValueError("分析起始日期晚于结束日期")
        if "report_excerpt" in self.read_kinds and self.report_review:
            review = self.report_review
            if ("financial" not in self.read_kinds or not review.report_period or review.basis == "quarter"
                    or review.dimension or review.known_at or review.report_scope
                    or review.report_type and review.report_type != f"Q{int(review.report_period[5:7]) // 3}"):
                raise ValueError("研报联合核对须同时读 financial，在 report_review 中只填累计财报期末 report_period，"
                                 "省略 report_scope、dimension 和 known_at。不得自行假定报表口径。")
        if "task_results" in self.read_kinds and (
            len(self.reads) != 1 or self.model_dump(exclude_defaults=True, exclude={"reads"})
            or self.reads[0].model_dump(exclude_defaults=True, exclude={"kind"})
        ):
            raise ValueError("联合判断只使用本轮指定任务的实际读数，不另设查询范围或补查")
        if "stock_candidates" in self.read_kinds and (
            len(self.reads) != 1 or self.stocks or self.benchmarks or self.holdings or self.rank_by or self.review_roles
            or self.start_date or self.count or self.period not in (None, "1d") or self.measurement
            or self.verify_publications or self.public_web_search or self.causal_attribution or self.trend_continuation
        ):
            raise ValueError("归档选股单独用于未指定标的或其他选股条件的近期量价筛选")
        if self.comparison_window is not None and not self.sector_scope:
            raise ValueError("comparison_window 只用于指名板块与基准的比较，reads 必须含 kind=sector、focus=原板块名、required=true，基准指数填 benchmarks")
        if self.focused_output == "macd":
            self.include_macd = True
            if self.read_kinds != {"kline"} or self.trend_continuation or self.rank_by:
                raise ValueError("单项 MACD 解读仅需所问对象的 K 线")
        if self.include_macd and "kline" not in self.read_kinds:
            raise ValueError("MACD 需要目标证券或指数的 K 线")
        if len(self.benchmarks) > 3 and not (self.include_macd or self.answer_points or "market" in self.read_kinds):
            raise ValueError("普通行情对照最多读取三个基准指数，明确四指数问项按实际交付绑定")
        names = {read.focus.strip().casefold() for read in self.reads
                 if self.sector_scope and read.kind == "sector" and read.required and read.focus}
        if self.sector_scope:
            for read in self.reads:
                if read.kind == "sector_benchmark" and names:
                    # 基准总是对指定板块逐一配对。模型重复标记的必需位不再参与主体筛选。
                    if read.focus:
                        peers = {key.casefold() for code, label in INDEX_CODES if code in self.benchmarks
                                 for key in (code, label)}
                        if read.focus.strip().casefold() in peers or (len(names) == 1 and read.focus.casefold() in names):
                            read.focus = None
                    read.required = False
                if read.kind in _STOCK_READS and read.focus and read.focus.strip().casefold() in names:
                    # 板块标签重复写到证券资料时，保留资料缺口，不把板块当成证券筛选。
                    read.focus = None
        if any(read.focus and read.kind not in {"sector", "macro"} and not (
            read.kind in {"sector_member_sample", "sector_filings"} and read.focus.strip().casefold() in names
        ) for read in self.reads):
            raise ValueError("只有板块和宏观支持按名称筛选。板块补充资料只绑定已经指定的主体")
        if any(read.count and not (read.kind == "news" or (read.kind == "sector_member_sample" and read.count <= 2)
                                   or (read.kind == "stock_candidates" and read.count <= MAX_STOCK_CANDIDATES))
               for read in self.reads):
            raise ValueError("条数仅用于媒体索引、最多两个板块代表成分或最多十二只选股候选，日线根数填 analysis.count，不能填在 kline.count")
        if any(read.required and (read.kind != "sector" or not (read.focus or "").strip() or not self.sector_scope)
               for read in self.reads):
            raise ValueError("只有作为分析主体的指定板块可标为必需证据")
        if any(read.kind in _SECTOR_DETAILS for read in self.reads) and not any(read.required for read in self.reads):
            raise ValueError("板块补充资料必须绑定作为主体的指定板块")
        if self.rank_by and (not any(read.kind == "kline" for read in self.reads)
                             or self.count is None or self.count >= 500 or self.start_date
                             or self.period not in (None, "1d")):
            raise ValueError("区间收益排名需要日线和一至四百九十九个交易日")
        if self.count_basis == "returns" and (not self.count or self.count >= 500):
            raise ValueError("按收盘间隔计算收益须提供一至四百九十九个周期")
        if self.trend_continuation and (self.rank_by or not self.read_kinds & (_TREND_PRICE_READS | {"post_market_review"})):
            raise ValueError("行情持续性分析必须规划行情取证")
        return self

    def trend_evidence_ids(self, evidence: list[dict[str, Any]], symbols: list[str]) -> list[str]:
        """选择本项分析主体的行情引用，剔除新闻和背景板块。"""
        sectors = {read.focus.strip() for read in self.reads if read.required and read.focus}
        if sectors:
            return [row["id"] for row in evidence if row["kind"] == "sector" and row["subject"] in sectors]
        if symbols:
            return [row["id"] for row in evidence if row["kind"] in _PRICE_READS and row["subject"] in symbols]
        if self.benchmarks:
            return [row["id"] for row in evidence if (
                (row["kind"] in _PRICE_READS and row["subject"] in self.benchmarks) or
                (row["kind"] == "market" and any(
                    isinstance(index, dict) and index.get("code") in self.benchmarks
                    for index in row["facts"].get("indices") or []
                ))
            )]
        return [row["id"] for row in evidence if row["kind"] in _TREND_PRICE_READS]

    def trend_input(self, evidence: list[dict[str, Any]], symbols: list[str]) -> dict[str, Any] | None:
        """向作答和核验提供同一分析对象及实际行情覆盖。"""
        if not self.trend_continuation:
            return None
        refs = self.trend_evidence_ids(evidence, symbols)
        has_series = any(
            row["id"] in refs and (
                row["kind"] == "intraday" or row["facts"].get("bars", 0) >= 2 or row["facts"].get("close_window")
                or sum(point.get("return_pct") is not None for point in row["facts"].get("timeline", [])) >= 2
            ) for row in evidence
        )
        return {"目标行情证据编号": refs, "仅用相对变化": not has_series}

    def can_combine_index_draft(self, evidence: list[dict[str, Any]], *, now: datetime) -> bool:
        """核对单指数走势是否已取得连续收盘和同一收盘日的大盘证据。"""
        if (self.causal_attribution or not self.trend_continuation
                or self.read_kinds != {"kline", "market"} or len(self.benchmarks) != 1
                or self.stocks or self.holdings or self.review_roles or self.include_macd or self.start_date
                or self.focused_output or self.measurement or self.verify_publications):
            return False
        by_kind = {item["kind"]: item for item in evidence}
        if len(evidence) != 2 or set(by_kind) != self.read_kinds:
            return False
        daily, market = by_kind["kline"], by_kind["market"]
        code = self.benchmarks[0]
        day = now.astimezone(_CN_TZ).date()
        facts = daily["facts"]
        if (daily["subject"] != code or facts["period"] != "1d" or facts["bars"] < 2
                or _day(daily["as_of"]) != day or _day(market["as_of"]) != day
                or not market["facts"].get("stock_counts")):
            return False

        prices = [index.get("last_price") for index in market["facts"].get("indices") or []
                  if isinstance(index, dict) and index.get("code") == code]
        if (len(prices) != 1 or type(prices[0]) not in (int, float) or not isfinite(prices[0])
                or round(prices[0], 2) != round(facts["last_close"], 2)):
            return False
        try:
            expected = closed_trade_window(day, facts["bars"], now=now)
        except ValueError:
            return False
        return bool(expected and expected[-1] == day
                    and facts["calendar_id"] == _calendar_id([trade_date.isoformat() for trade_date in expected]))

    @property
    def stock_close_recap(self) -> bool:
        """判断计划是否只回顾一只股票的近期收盘及可选报价。"""
        return (len(self.stocks) == 1 and not (self.benchmarks or self.holdings or self.review_roles or self.rank_by
                or self.include_macd or self.focused_output or self.measurement or self.trend_continuation
                or self.causal_attribution or self.verify_publications or self.comparison_window or self.date or self.start_date
                or self.daily_checks)
                and self.period in (None, "1d") and self.count_basis in (None, "bars")
                and self.read_kinds <= {"kline", "quote"} and sum(read.kind == "kline" for read in self.reads) == 1)

    def cross_source_scope(self, evidence: list[dict[str, Any]], missing: list[str]) -> str:
        """只合并边界明确的跨来源核对。板块缺日时仅解释缺口，禁止拿快照补收益。"""
        if (not evidence or self.holdings or self.review_roles or self.public_web_search or self.trend_continuation
                or self.focused_output or self.include_macd or self.rank_by or self.verify_publications):
            return ""
        kinds = {e["kind"] for e in evidence}
        if (self.comparison_window and not self.stocks and not self.causal_attribution
                and self.read_kinds <= {"sector", "sector_benchmark", "kline", "market"}
                and kinds <= {"sector", "sector_benchmark", "kline", "market"}):
            sectors = [e for e in evidence if e["kind"] == "sector"]
            if len(sectors) == 1 and kinds & {"kline", "sector_benchmark"}:
                facts = sectors[0]["facts"]
                if missing and facts.get("close_coverage_note") and not facts.get("close_window"):
                    return "sector_gap"
                if not missing and facts.get("close_window") and "sector_benchmark" in kinds:
                    return "sector_benchmark"
        if (len(self.stocks) != 1 or self.benchmarks or self.period not in (None, "1d")
                or {e["subject"] for e in evidence} != set(self.stocks)):
            return ""
        if (self.report_review and self.report_review.report_period and not self.causal_attribution
                and {"financial", "report_excerpt"} <= self.read_kinds <= {"report_excerpt", "financial", "disclosure"}
                and kinds == {"report_excerpt"} and all(e["facts"].get("text", "").strip()
                    and e["facts"].get("published_at") for e in evidence)
                and any("财务数据缺失：没有唯一可见的定期报告原文版本" in gap for gap in missing)
                and all("财务数据缺失：" in gap or "公告索引缺失：" in gap for gap in missing)):
            return "report_gap"
        if self.read_kinds == kinds == {"report_excerpt", "financial"} and self.report_review and not missing:
            period = self.report_review.report_period
            if (period and not self.causal_attribution and all(
                    bool(e["facts"].get("text", "").strip() and e["facts"].get("published_at"))
                    if e["kind"] == "report_excerpt" else
                    any(row.get("report_date") == period for row in e["facts"].get("items", []))
                    for e in evidence)):
                return "report_actual"
        if (self.date and not self.start_date and self.read_kinds == {"news", "kline"}
                and "kline" in kinds and kinds <= self.read_kinds and len(evidence) == len(kinds)):
            bars = next(e["facts"] for e in evidence if e["kind"] == "kline")
            if (bars.get("period") != "1d" or bars.get("end") != self.date
                    or bars.get("last_close_change_pct") is None):
                return ""
            if "news" not in kinds:
                return "headline_gap" if len(missing) == 1 and "媒体索引缺失：没有可用记录" in missing[0] else ""
            news = next(e for e in evidence if e["kind"] == "news")
            if not missing and news["facts"].get("items") and _day(news.get("as_of")) == date.fromisoformat(self.date):
                return "headline_price"
        return ""

    def verified_daily_window(self, evidence: list[dict[str, Any]], subjects: list[str], *,
                              count: int | None, now: datetime, explicit_range: bool = False) -> bool:
        """验证固定根数或明确起止的公开日线。起止区间仅用于派发复核，不能据此合并研判。"""
        if (self.read_kinds != {"kline"} or len(self.reads) != 1 or self.period not in (None, "1d")
                or self.benchmarks or self.holdings or self.review_roles or self.rank_by or self.include_macd
                or self.focused_output or self.measurement or self.trend_continuation or self.causal_attribution
                or self.verify_publications or self.comparison_window or bool(self.start_date) != explicit_range
                or self.public_web_search
                or self.count_basis == "previous" or not 1 <= len(subjects) <= 2
                or not len(self.stocks) == len(subjects) == len(evidence) == len(set(subjects))
                or {item["subject"] for item in evidence} != set(subjects)):
            return False
        bars = self.reads[0].window_bars or count
        if not explicit_range and (not bars or bars < 3 or (count and bars != count)):
            return False
        end = date.fromisoformat(self.date) if self.date else now.astimezone(_CN_TZ).date()
        try:
            if explicit_range:
                dates = [day.isoformat() for day in closed_trade_window(
                    end, 1, start=date.fromisoformat(self.start_date), now=now)]
                if len(dates) < 3 or dates[0] != self.start_date:
                    return False
                bars = len(dates)
            else:
                dates = [day.isoformat() for day in closed_trade_window(end, bars, now=now)]
        except ValueError:
            return False
        if len(dates) != bars or (self.date and dates[-1] != self.date):
            return False
        first = evidence[0]
        for item in evidence:
            facts = item["facts"]
            if (item["kind"] != "kline" or not public_stock_supported(item["subject"])
                    or item["source"] not in _STOCK_DAILY_SOURCE_LABELS or item["source"] != first["source"]
                    or (item.get("freshness") or {}).get("status") not in {"fresh", "historical"}
                    or facts["period"] != "1d" or facts["price_basis"] not in {"front", "前复权"}
                    or facts.get("adjustment_date") != first["facts"].get("adjustment_date")
                    or "max_close_drawdown" not in facts or facts["bars"] != bars
                    or [row["date"] for row in facts["last_bars"]] != dates):
                return False
        return True

    def verified_stock_closes(self, evidence: list[dict[str, Any]], *, count: int | None,
                              now: datetime) -> dict[str, Any] | None:
        """使用已校验的日历、完整日线及报价口径判断资料是否足以直接起草。"""
        if not self.stock_close_recap:
            return None
        by_kind = {item["kind"]: item for item in evidence}
        daily = by_kind.get("kline")
        if daily is None or len(by_kind) != len(evidence) or not set(by_kind) <= self.read_kinds:
            return None
        code = daily["subject"]
        facts = daily["facts"]
        points = facts.get("daily_closes") or []
        bars = next(read.window_bars for read in self.reads if read.kind == "kline") or count or _DEFAULT_DAILY_BARS
        if (not public_stock_supported(code) or bars < 2 or len(points) != bars
                or daily["source"] not in _STOCK_DAILY_SOURCE_LABELS or facts["price_basis"] not in {"front", "前复权"}
                or (daily.get("freshness") or {}).get("status") != "fresh"):
            return None
        today = now.astimezone(_CN_TZ).date()
        try:
            days = closed_trade_window(today, bars, now=now)
        except ValueError:
            return None
        if [point["date"] for point in points] != [day.isoformat() for day in days]:
            return None
        if quote := by_kind.get("quote"):
            stamp = quote_timestamp(quote["as_of"])
            price = quote["facts"].get("last_price")
            if quote["subject"] != code or stamp is None or type(price) not in (int, float) or not isfinite(price):
                return None
            state = (quote.get("freshness") or {}).get("status")
            same_close = (stamp.date() == days[-1] and stamp.time() >= POSTCLOSE_START
                          and state in {"session_snapshot", "fresh"} and round(price, 2) == round(facts["last_close"], 2))
            separate_live_quote = state == "fresh" and stamp.date() == today and today > days[-1]
            if not (same_close or separate_live_quote):
                return None
        return daily

    def index_draft_evidence(self, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """为已通过核对的单指数首稿提炼收盘、涨跌家数和可复算的近期连续变化。"""
        code = self.benchmarks[0]
        by_kind = {item["kind"]: item for item in evidence}
        daily, market = by_kind["kline"], by_kind["market"]
        closes = [_fields(row, "date close") for row in daily["facts"]["last_bars"]]
        moves = [right["close"] - left["close"] for left, right in zip(closes, closes[1:])]
        latest = moves[-1]
        sessions = 0
        for move in reversed(moves):
            if move * latest <= 0:
                break
            sessions += 1
        summary = _fields(daily["facts"], "start end bars first_close last_close close_change_pct price_basis")
        summary["last_bars"] = closes
        summary["last_close_streak"] = {
            "direction": "上涨" if latest > 0 else "下跌" if latest < 0 else "持平",
            "sessions": sessions,
            "lower_bound": sessions == len(moves),
        }
        index = next(row for row in market["facts"]["indices"] if isinstance(row, dict) and row.get("code") == code)
        snapshot = {"indices": [_fields(index, "code name last_price change_pct")],
                    "market_stock_counts": market["facts"]["stock_counts"]}
        return [{**daily, "facts": summary}, {**market, "facts": snapshot}]

    def supplement_types(self, boards: list[dict[str, Any]], *, allow_public_lookup: bool,
                         subjects: list[str] | None = None) -> list[str]:
        """按已绑定的对象、可用证据和来源限制投影本项可选的只读能力。"""
        if self.snapshot_portfolio or self.read_kinds <= {"sector_rotation", "post_market_review", "task_results"}:
            return []
        choices = [kind for kind in _SUPPLEMENT if (
            kind not in _STOCK_READS or subjects or self.stocks or self.holdings or (self.benchmarks and kind in _PRICE_READS)
        )]
        if not allow_public_lookup or self.holdings:
            choices = [kind for kind in choices if kind != "disclosure"]
        if any(board["facts"].get("close_window") for board in boards):
            choices.append("sector_benchmark")
        if any(_member_sample(board["facts"]) for board in boards):
            choices.append("sector_member_sample")
        if allow_public_lookup and any(_public_board(board) for board in boards):
            if "news" not in choices:
                choices.append("news")
            choices.append("sector_filings")
        return choices

    def supplement_reads(self, requests: list[AnalysisRead], choices: list[str], *,
                         user_clause: str, seen: set[tuple[str, str, int | None, int | None, str | None, bool]]) -> list[AnalysisRead]:
        """绑定原对象与日期，允许有不同参数的同类读取，防止重复派发。"""
        selected: list[AnalysisRead] = []
        for read in requests:
            if read.kind not in choices or read.required or not read.purpose.strip():
                continue
            focus = (read.focus or "").strip()
            if focus and (read.kind not in {"sector", "macro"} or
                          (focus not in user_clause and not any(row.focus == focus for row in self.reads))):
                continue
            if read.kind == "sector" and self.sector_scope and focus not in {r.focus for r in self.reads if r.required}:
                continue
            if read.count and not (read.kind == "news" or read.kind == "sector_member_sample" and read.count <= 2):
                continue
            if read.window_bars and (read.kind not in {"kline", "sector"} or self.start_date
                                     or self.count and read.window_bars > self.count):
                continue
            if read.trade_date and read.trade_date not in {self.date, self.start_date, *(r.trade_date for r in self.reads)}:
                continue
            key = self.read_key(read)
            if key not in seen:
                seen.add(key)
                selected.append(read)
        return selected

    def read_key(self, read: AnalysisRead) -> tuple[str, str, int | None, int | None, str | None, bool]:
        """以实际资料范围去重，模型改写补查理由不能创建新的读取。"""
        bars = (read.window_bars or self.count or 20) if read.kind in {"kline", "sector"} else None
        count = (read.count or 10) if read.kind == "news" else (read.count or 2) if read.kind == "sector_member_sample" else None
        return read.kind, (read.focus or "").strip().casefold(), bars, count, read.trade_date, read.snapshot


class ContinuationConditions(BaseModel):
    """用户可在后续行情中核对的观察时点和两类信号。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    checkpoint: str = Field(min_length=1, max_length=100)
    confirm: str = Field(min_length=1, max_length=160)
    weaken: str = Field(min_length=1, max_length=160)


class AnalysisFinding(BaseModel):
    """每条分析结论引用本轮证据。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=1200)
    evidence_ids: list[str] = Field(min_length=1, max_length=24)
    calculation: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    _resolved_calculation: dict[str, Any] | None = PrivateAttr(default=None)
    _daily_display: list[tuple[str, DailyDisplay]] = PrivateAttr(default_factory=list)
    _calculation_error: str = PrivateAttr(default="")
    _calculation_gap: str = PrivateAttr(default="")
    claim_type: Literal["observation", "price", "comparison", "hypothesis", "cause", "account", "fund_flow",
                        "event", "fundamental", "macro", "continuation", "guidance"] = "observation"
    conditions: ContinuationConditions | None = None
    reconsider_when: str | None = Field(default=None, min_length=1, max_length=220)
    answer_points: list[Annotated[int, Field(ge=1, le=6)]] = Field(default_factory=list, max_length=6,
                                                               exclude_if=lambda points: not points)

    @field_validator("reconsider_when", mode="before")
    @classmethod
    def read_conditions(cls, value: Any) -> Any:
        """保留模型以短句或短句列表给出的复查条件，再按同一长度契约校验。"""
        if isinstance(value, list):
            if not 1 <= len(value) <= 3 or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError("投资建议的复查条件须为一至三条非空短句")
            return " ".join(item.strip() for item in value)
        return value

    @model_validator(mode="after")
    def validate_conditions(self) -> AnalysisFinding:
        """允许独立的走势判断，附加条件只属于对应的主张。"""
        if self.conditions is not None and self.claim_type != "continuation":
            raise ValueError("观察条件须绑定行情判断")
        if self.reconsider_when is not None and (self.claim_type != "guidance" or not self.reconsider_when.strip()):
            raise ValueError("复查条件须绑定投资建议")
        return self


class _AnalysisAnswerFields(BaseModel):
    """综合答复的通用状态字段。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["answered", "partial", "insufficient"]
    expert_request: dict[str, Any] | None = Field(default=None,
        description="仅获准时申请一次证据分歧或已有条件核对，含 role、reason、evidence_ids。其余省略。")
    limitations: list[str] = Field(default_factory=list, max_length=10)
    clarification: str | None = Field(default=None, min_length=2, max_length=200,
                                      description="仅在用户必须补充关键信息时提一个具体问题")

    @field_validator("clarification", mode="before")
    @classmethod
    def optional_question(cls, value: Any) -> Any:
        """空白表示本次无需追问，有内容时按正常提问长度和互斥规则检查。"""
        return (value.strip() or None) if isinstance(value, str) else value


class AnalysisAnswerProposal(_AnalysisAnswerFields):
    """接收可选候选数组，避免解析器将嵌套必填字段当作全局必填。"""

    findings: list[dict[str, Any]] = Field(default_factory=list, max_length=14,
        description="每项含 text、claim_type 和 evidence_ids。日线派生计算另填 calculation。板块净额用 fund_flow，账户结构用 account；投资建议用 guidance 并附 reconsider_when")
    follow_up_reads: list[dict[str, Any]] = Field(default_factory=list, max_length=6, description="按缺口选择本批只读能力，含 kind、purpose 及所需参数")


class AnalysisAnswer(_AnalysisAnswerFields):
    """校验综合答复的结论和补查请求。"""

    findings: list[AnalysisFinding] = Field(default_factory=list, max_length=14)
    follow_up_reads: list[AnalysisRead] = Field(default_factory=list, max_length=6)
    _unresolved_calculation: bool = PrivateAttr(default=False)

    def bind_calculations(self, evidence: list[dict[str, Any]], *, record: bool = False) -> None:
        """将模型选择的算式绑定到本版证据。既不采用草稿中的心算数，也不发布未核实的结果。"""
        by_id = {row["id"]: row for row in evidence}
        for index, finding in enumerate(self.findings):
            finding._resolved_calculation = None
            finding._daily_display = []
            if finding.calculation is None:
                continue
            finding._calculation_error = finding._calculation_gap = ""
            prev = self.findings[index - 1] if index else None
            prior = (prev._resolved_calculation if prev and prev.evidence_ids == finding.evidence_ids
                     and not (prev._calculation_error or prev._calculation_gap) else None)
            if DailyCalculation.references_previous(finding.calculation) and not (prior and prior.get("select")):
                finding._calculation_error = ("选中日期缺少规则。请填写极值方向与排序字段；按相对变动率选日时，"
                                              "同时填写基准字段。依赖该所选日期的计算使用同一选日规则。")
                finding._calculation_gap = "未能核实按哪项指标选出交易日，暂时无法给出可靠的计算结果。"
                finding.text = finding._calculation_gap
                if record:
                    observe.record("analysis.calculation_rejected", data={"reason": "missing_selection",
                                   "position": index + 1})
                continue
            try:
                calculation = DailyCalculation.bind_selection(finding.calculation, prior)
                if finding.claim_type not in {"observation", "price", "comparison"}:
                    raise ValueError("日线算式只交付可复核的读数和比较，其他分析另列")
                if len(by_id) != len(evidence) or not set(finding.evidence_ids) <= by_id.keys():
                    raise ValueError("日线算式必须引用本轮唯一的证据编号")
                rows = [by_id[key] for key in finding.evidence_ids]
                details: list[DailyDisplay] = []
                compare = finding.claim_type == "comparison"
                finding.text, receipts, finding._calculation_gap = calculation.evaluate(
                    rows, compare=compare, display=details if len(rows) == 1 or not compare else None,
                    show_direction=True)
            except ValidationError as exc:
                fields = {field for error in exc.errors() for field in error["loc"] if field in DailyCalculation.model_fields}
                invalid = "、".join(sorted(fields)) or "未声明的参数"
                finding._calculation_error = f"日线算式含无效字段（{invalid}），请按约定重新选择日期、运算和原始字段。"
                finding._calculation_gap = "未能核实这项日线比较的计算口径，暂时无法给出可靠的数值。"
                if record:
                    observe.record("analysis.calculation_rejected", data={"reason": "invalid_parameters",
                                   "fields": sorted(fields), "position": index + 1})
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                finding._calculation_error = str(exc) if isinstance(exc, ValueError) else "日线算式缺少有效的字段或日期"
                if record:
                    observe.record("analysis.calculation_rejected", data={"reason": "unverified_operands",
                                   "position": index + 1})
            else:
                # 草稿和修订保留原始选日引用，展开后的算式仅供本轮核算、回执和最终交付。
                finding._resolved_calculation = calculation.model_dump(exclude_none=True)
                if details and not finding._calculation_gap:
                    finding._daily_display = [(receipt["subject"], entry)
                                              for receipt, entry in zip(receipts, details, strict=True)]
                if record:
                    observe.record("analysis.daily_calculated", {"request": finding._resolved_calculation,
                                   "receipts": receipts}, label="daily_calculation_receipts")
            if finding._calculation_error:
                finding.text = finding._calculation_gap or "未能核实日线算式。" + finding._calculation_error

    @model_validator(mode="after")
    def check_clarification(self) -> AnalysisAnswer:
        """向用户追问与读取、交付草稿互斥。"""
        if self.clarification and (self.findings or self.follow_up_reads):
            raise ValueError("需要用户澄清时仅给出具体问题")
        return self


class AnalysisReviewProposal(BaseModel):
    """接收角色的逐条意见，避免框架将持续性判断的条件强加于所有事实。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    findings: list[dict[str, Any]] = Field(min_length=1, max_length=4,
        description="每项写可核对的 text、claim_type 和 evidence_ids。")
    objections: list[dict[str, Any]] = Field(default_factory=list, max_length=3,
        description="只纠正待核对草稿的实质错误。每项填 index、quote、reason、text、claim_type、evidence_ids，无错误为空数组。")


class AnalysisObjection(AnalysisFinding):
    """异议绑定草稿中的一条原话，text 是可独立引用和复审的替换句。"""

    index: int = Field(ge=1, le=14)
    quote: str = Field(min_length=4, max_length=360)
    reason: str = Field(min_length=4, max_length=360)
    text: str = Field(min_length=6, max_length=400)


def reversed_price_change(text: str) -> str:
    """只校验明确写出同一单位起止数值的升降，避免把日期、涨幅和价格混在一起。"""
    for match in re.finditer(r"(?:从|由)\s*(\d+(?:\.\d+)?)\s*(元|%|点|)\s*(升至|涨至|降至|跌至)"
                             r"\s*(\d+(?:\.\d+)?)(元|%|点|)(?![\d.年月日元%点万亿])", text):
        left, unit, direction, right, end_unit = match.groups()
        if unit == end_unit and (Decimal(right) - Decimal(left)) * (1 if direction in {"升至", "涨至"} else -1) < 0:
            return match[0]
    return ""


def _contradicts_extreme_dates(text: str, sources: list[dict[str, Any]]) -> bool:
    """完整日线能反驳两只证券极值都在首日或末日的说法，并列极值按当日实际取值判断。"""
    if len(sources) != 2 or any(s["kind"] != "kline" for s in sources):
        return False
    for match in re.finditer(r"(?:两股|两只(?:股票|证券)?|两者|二者)的?(?:盘中|日内)(最高|最低)价?"
                             r"(?:均|都)(?:出现|发生)?在(?:窗口)?(首日|末日|第一天|最后一天)", text):
        key, field = ("highest", "high") if match[1] == "最高" else ("lowest", "low")
        index = 0 if match[2] in {"首日", "第一天"} else -1
        for source in sources:
            facts = source["facts"]
            bars = facts.get("last_bars", [])
            if (facts.get("period") == "1d" and len(bars) == facts.get("bars") and bars
                    and not facts.get("partial_dates") and not facts.get("period_coverage")
                    and all(a["date"] < b["date"] for a, b in zip(bars, bars[1:]))
                    and facts.get(key) is not None and bars[index].get(field) is not None
                    and bars[index][field] != facts[key]):
                return True
    return False


def daily_check_results(plan: AnalysisPlan, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一已收盘日线窗口内按结构化条件独立计算范围和命中日期。"""
    if not plan.daily_checks:
        return []
    items = [item for item in evidence if item["kind"] == "kline" and item["subject"] in plan.stocks]
    item = items[0] if len(items) == 1 else {}
    facts = item.get("facts", {})
    bars = complete_daily_bars(facts, allow_single=True)
    prior = facts.get("previous_before_window") or {}
    comparisons = {"gt": Decimal.__gt__, "gte": Decimal.__ge__, "lt": Decimal.__lt__,
                   "lte": Decimal.__le__, "eq": Decimal.__eq__}
    results = []
    for check in plan.daily_checks:
        row = {"point": check.point, "scope": check.scope, "streak": check.streak,
               "evidence": item.get("id"), "result": None, "dates": []}
        results.append(row)
        if not bars:
            continue
        previous = any(rule.against == "previous" for rule in check.conditions)
        begin = 1 if previous and not check.include_first else 0
        if check.scope == "last":
            begin = max(begin, len(bars) - check.streak)
        if len(bars) - begin < check.streak:
            continue
        base = bars[begin - 1] if begin else prior
        if previous and (not _day(base.get("date")) or base["date"] >= bars[begin]["date"]):
            continue
        # 各字段独立验完整性，区间统计只做一次。窗口外前收只作为首日比较基准。
        values = [True] * (len(bars) - begin)
        conditions = []
        directions = []
        for rule in check.conditions:
            points = [base, *bars[begin:]] if rule.against == "previous" else bars
            operands = [bar.get(rule.field) for bar in points]
            if any(type(n) not in (float, int) or not isfinite(n) or n < 0
                   or (rule.field == "close" and n == 0) for n in operands):
                break
            numbers = [Decimal(str(n)) for n in operands]
            compare = comparisons[rule.relation]
            detail = rule.model_dump()
            if rule.against == "previous":
                matches = [compare(current, previous_value) for previous_value, current in zip(numbers, numbers[1:])]
                if len(values) == 1:
                    detail["baseline"] = operands[0]
                    baseline = numbers[0]
            else:
                if rule.against == "window_mean":
                    total = sum(numbers)
                    matches = [compare(n * len(numbers), total) for n in numbers[begin:]]
                    baseline = total / len(numbers)
                else:
                    baseline = max(numbers) if rule.against == "window_max" else min(numbers)
                    matches = [compare(n, baseline) for n in numbers[begin:]]
                detail.update(baseline=float(baseline), sample_count=len(numbers))
            if len(values) == 1:
                detail["observed"] = operands[-1]
                directions.append("高于" if numbers[-1] > baseline else "低于" if numbers[-1] < baseline else "等于")
            conditions.append(detail)
            values = [a and b for a, b in zip(values, matches, strict=True)]
        if len(conditions) != len(check.conditions):
            continue
        row.update(conditions=conditions, evaluated_count=len(values),
                   start_date=bars[begin]["date"], end_date=bars[-1]["date"])
        if directions:
            row["directions"] = directions
        if previous:
            row["previous_session"] = base["date"]
        streak = 0
        hits = []
        for bar, matched in zip(bars[begin:], values, strict=True):
            streak = streak + 1 if matched else 0
            if streak >= check.streak:
                hits.append(bar["date"])
        row["dates"] = hits
        if check.scope == "all":
            row["result"] = all(values) and len(values) >= check.streak
            if check.streak == 1:
                row["failed_dates"] = [b["date"] for b, hit in zip(bars[begin:], values, strict=True) if not hit]
        elif check.scope == "last":
            row["result"] = streak >= check.streak
        else:
            row["result"] = bool(hits)
    return results


def _daily_result_text(row: dict[str, Any], facts: dict[str, Any]) -> str:
    """按已核算的逐日关系表述结论，不从草稿的自由文字反推方向。"""
    fields = {"close": "收盘价", "volume": "成交量", "amount": "成交额"}
    relations = {"gt": "高于", "gte": "不低于", "lt": "低于", "lte": "不高于", "eq": "等于"}
    units = {"close": "元", "volume": facts.get("volume_unit"), "amount": "元"}
    conditions = []
    comparisons = []
    for index, detail in enumerate(row["conditions"]):
        field, reference = detail["field"], detail["against"]
        name = fields[field]
        if reference == "previous":
            baseline = "前一交易日"
        else:
            count = detail["sample_count"]
            count_text = "一二三四五六七八九"[count - 1] if 1 <= count <= 9 else str(count)
            statistic = {"window_mean": "均值", "window_min": "最低值", "window_max": "最高值"}[reference]
            baseline = f"{count_text}日{name.removesuffix('价')}{statistic}"
        conditions.append(f"{name}{relations[detail['relation']]}{baseline}")
        if "observed" in detail and units[field]:
            unit = units[field]
            direction = row["directions"][index]
            comparisons.append(f"{name} {detail['observed']} {unit}，{direction}{baseline} {detail['baseline']} {unit}")
    end = row["end_date"]
    period = end if row["evaluated_count"] == 1 else f"{row['start_date']} 至 {end}"
    if previous := row.get("previous_session"):
        period += f"（首个比较基准日为 {previous}）"
    judgment = "满足" if row["result"] else "未满足"
    streak = f"连续 {row['streak']} 个交易日" if row["streak"] > 1 else ""
    scope = {"last": "截至末日", "all": "每天", "any": "至少一次"}[row["scope"]]
    text = f"{period}，{judgment}“{scope}{streak}{'且'.join(conditions)}”。"
    if comparisons:
        return text + "，".join(comparisons) + "。"
    text += f"共核对 {row['evaluated_count']} 次。"
    days = row.get("failed_dates") or (row["dates"] if row["scope"] == "any" else [])
    if days:
        label = "未满足条件的日期" if not row["result"] else "连续达到条件的结束日" if streak else "满足条件的日期"
        text += f"{label}为{'、'.join(days[:60])}" + (f"等共 {len(days)} 天。" if len(days) > 60 else "。")
    return text


def daily_prompt_evidence(plan: AnalysisPlan, evidence: list[dict[str, Any]],
                          results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """所有问项已用全窗数据核算时只向模型附带末段原始读数，完整证据留给复算和补查。"""
    if (not results or len(results) != len(plan.answer_points) or plan.measurement == "daily_changes"
            or any(row["result"] is None for row in results)):
        return list(evidence)
    checked_ids = {row["evidence"] for row in results}
    inputs = []
    for item in evidence:
        facts = item["facts"]
        if item["id"] in checked_ids and len(facts.get("last_bars") or []) > 12:
            facts = {**facts, "last_bars": facts["last_bars"][-12:]}
            if "dated_close_changes_pct" in facts:
                facts["dated_close_changes_pct"] = facts["dated_close_changes_pct"][-12:]
            item = {**item, "facts": facts}
        inputs.append(item)
    return inputs


def daily_window_delivery(plan: AnalysisPlan, evidence: list[dict[str, Any]],
                          subjects: list[str], *, now: datetime | None = None,
                          display: list[DailyDisplay] | None = None, show_direction: bool = False) -> tuple[str, str]:
    """选日写入本轮收据，后续直接读取收据中的交易日，保持并列及多个依赖日期。"""
    if len(subjects) != 1 or len(evidence) != 1 or evidence[0]["subject"] != subjects[0]:
        return "no_data", "未取得同一标的的完整日线，无法核对所选日期及后续计算。"
    item = evidence[0]
    facts = item["facts"]
    assert plan.start_date is not None and plan.date is not None
    try:
        expected = closed_trade_window(date.fromisoformat(plan.date), 1, now=now or datetime.now(_CN_TZ),
                                       start=date.fromisoformat(plan.start_date))
    except ValueError as exc:
        return "no_data", f"无法核对所问窗口的交易日期。{exc}"
    expected_days = list(map(str, expected))
    actual_days = [bar["date"] for bar in facts.get("last_bars", [])]
    if absent := [day for day in expected_days if day not in actual_days]:
        return "no_data", f"{subjects[0]} 缺少{'、'.join(absent)} 的已收盘日线，无法核实选日及后续算式。"
    if (not expected_days or actual_days != expected_days
            or plan.price_basis == "raw" and facts.get("price_basis") not in {"raw", "不复权", "未复权"}):
        return "no_data", "实际日线起止日期或复权口径与原问不一致，无法核对选日计算。"
    dates: dict[int, tuple[str, ...]] = {}
    results: list[str] = []
    gaps: list[str] = []
    for index, step in enumerate(plan.daily_steps, 1):
        if any(link not in dates for link in step.date_from):
            gaps.append(f"问项 {step.point} 的前置日期未核实。")
            continue
        selected = tuple(dict.fromkeys(stamp for link in step.date_from for stamp in dates[link]))
        step_display: list[DailyDisplay] | None = [] if display is not None else None
        try:
            text, receipts, limitation = step.evaluate([item], compare=False, selected_dates=selected or None,
                                                        display=step_display, show_direction=show_direction)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "缺少有效日线操作数"
            gaps.append(f"问项 {step.point} 未核实。{reason}")
            continue
        if limitation:
            gaps.append(limitation)
            continue
        dates[index] = tuple(dict.fromkeys(row["selected_date"] for row in receipts))
        results.append(text)
        if display is not None and step_display:
            display.extend(step_display)
        observe.record("analysis.daily_calculated", {"point": step.point, "step": index, "date_from": step.date_from,
                       "receipts": receipts}, label="daily_calculation_receipts")
    status = "partial" if results and gaps else "completed" if results else "no_data"
    if display and gaps:
        display.extend(DailyDisplay(display[0].label, (), gap) for gap in dict.fromkeys(gaps))
    return status, "\n\n".join(results + list(dict.fromkeys(gaps)))


def daily_comparison(items: list[dict[str, Any]]) -> dict[str, Any]:
    """同两只股票、同日期、同复权口径时，直接由逐日收盘复算四项排序。"""
    if len(items) != 2 or any(item["kind"] != "kline" for item in items):
        return {}
    left, right = items
    if not left.get("subject") or not right.get("subject") or left["subject"] == right["subject"]:
        return {}
    first, second = left["facts"], right["facts"]
    if not first.get("price_basis") or any(first.get(k) != second.get(k) for k in ("price_basis", "adjustment_date")):
        return {}
    a, b = complete_daily_bars(first), complete_daily_bars(second)
    if not a or [r["date"] for r in a] != [r["date"] for r in b]:
        return {}
    values = {}
    for item, bars in ((left, a), (right, b)):
        prices = [r["close"] for r in bars]
        rates = [(y / x - 1) * 100 for x, y in zip(prices, prices[1:])]
        peak, loss = prices[0], 0.0
        for price in prices:
            peak = max(peak, price)
            loss = max(loss, 1 - price / peak)
        values[item["id"]] = {"首尾收益": round((prices[-1] / prices[0] - 1) * 100, 6),
                              "末日收益": round(rates[-1], 6), "最大收盘回撤": round(loss * 100, 6)}
        if len(rates) > 1:
            values[item["id"]]["日收益总体标准差"] = round(pstdev(rates), 6)
    x, y = left["id"], right["id"]
    ranks = {}
    for field, v in values[x].items():
        w = values[y][field]
        higher = field.endswith("收益")
        key = field + ("较高" if higher else "较小")
        ranks[key] = "相同" if v == w else x if (v > w) == higher else y
    if "相同" not in (ranks["首尾收益较高"], ranks["末日收益较高"]):
        ranks["首尾与末日赢家"] = "同一只" if ranks["首尾收益较高"] == ranks["末日收益较高"] else "不同"
    return {"起止": [a[0]["date"], a[-1]["date"]], "数值百分比": values, "排序": ranks}


_STREAK = re.compile(r"(?:连(?:续)?(?:收)?([涨跌])(?:了)?(?:两|二|2)(?:个交易)?[天日]|"
                     r"(?:连续|最后|末)(?:两|二|2)(?:个交易)?[天日](?:连续|都|收盘|收|上|下)*([涨跌]))")
_VOLUME_CLAUSE = r"放量|缩量|(?:成交)?量(?:能)?(?:还|也|又|要|得|再|有没|比|大|小|更|多|少|放|缩|增|减)|成交量"
_LEVEL = re.compile(r"(严格高于|严格大于|高于|大于|超过|低于|小于|不低于|不超过|至少)\s*(\d+(?:\.\d+)?)\s*(?:元|块)?(?![\d.日天年月%])")
_LAST_PCT_LEVEL = re.compile(
    r"(?:涨跌幅|涨幅)(?:又|也)?(?:是否|有没有)?(至少|不低于|超过|大于|低于|小于|不超过)(\d+(?:\.\d+)?)\s*[%％]"
)
_LAST_TWO_DIRECTIONS = re.compile(r"(?:末尾|最后)两次相邻收盘(?:是|是否)?同一方向")


def daily_condition_fields(question: str) -> set[str]:
    """识别用户要求判断的独立条件，纯列数、规则设计和排除项不派发条件核对。"""
    if (not re.search(r"吗|么|是不是|有没有|是否|算不算|有无|成立|符合|满足|判断|怎么判|大不大|放大没|核对", question)
            or re.search(r"只列|只给数字|不用判断|不看|不考虑|无需|(?:设计|创建|制定|生成|保存|帮我设).{0,8}(?:条件|规则|计划)", question)):
        return set()
    fields = set()
    if moving_average_periods(question):
        fields.add("均线")
    if re.search(_VOLUME_CLAUSE, question):
        fields.add("成交量")
    if _STREAK.search(question) or _LAST_TWO_DIRECTIONS.search(question) or re.search(r"连续.{0,10}[涨跌]|连[涨跌]", question):
        fields.add("连续涨跌")
    if re.search(r"突破|创新[高低]|创.{0,4}新[高低]|最高点|最低点|[最新][高低]吗", question):
        fields.add("收盘极值")
    if _LEVEL.search(question):
        fields.add("价格阈值")
    if (_LAST_PCT_LEVEL.search(question)
            or re.search(r"收[涨跌]|[上下][涨跌]|比.{0,6}[涨跌]了|是[涨跌]的", re.sub(_STREAK, "", question))):
        fields.add("当日涨跌")
    return fields


def daily_condition_values(items: list[dict[str, Any]], question: str) -> dict[str, Any]:
    """逐项复算末日与相邻收盘，严格比较用十进制；缺少的数值不作推断。"""
    if len(items) != 1 or items[0]["kind"] != "kline" or not (fields := daily_condition_fields(question)):
        return {}
    if not (bars := complete_daily_bars(items[0]["facts"])):
        return {}
    closes = [Decimal(str(b["close"])) for b in bars]
    last = closes[-1]
    result: dict[str, Any] = {"末日": bars[-1]["date"], "末日收盘": float(last), "上一收盘": float(closes[-2]),
                              "当日方向": "涨" if last > closes[-2] else "跌" if last < closes[-2] else "平"}
    if "连续涨跌" in fields:
        path = "".join("涨" if b > a else "跌" if b < a else "平" for a, b in zip(closes, closes[1:]))
        result.update({"收盘间隔方向": path, "连续上涨次数": len(path) - len(path.rstrip("涨")),
                       "连续下跌次数": len(path) - len(path.rstrip("跌"))})
    if "成交量" in fields:
        x, y = bars[-2].get("volume"), bars[-1].get("volume")
        if all(type(v) in (float, int) and v >= 0 for v in (x, y)):
            result["末日成交量对前一日"] = "放量" if y > x else "缩量" if y < x else "持平"
    if "价格阈值" in fields:
        for match in _LEVEL.finditer(question):
            op, threshold = match.groups()
            n = Decimal(threshold)
            result[match[0].strip()] = (last >= n if op in {"不低于", "至少"} else last <= n if op == "不超过"
                                          else last < n if op in {"低于", "小于"} else last > n)
    for size in moving_average_periods(question):
        if 2 <= size <= len(closes):
            delta = last * size - sum(closes[-size:])
            result[f"收盘相对{size}日均线"] = "高于" if delta > 0 else "低于" if delta < 0 else "相等"
    return result


def daily_condition_answer(question: str, facts: dict[str, Any]) -> str:
    """仅将完整匹配的末日合取式直接求值。未识别的问项、窗口或运算符仍需研判。"""
    bars = complete_daily_bars(facts)
    if len(bars) < 3 or not re.search(r"吗|么|是否|是不是|有没有|大不大|放量没|成立|满足", question):
        return ""
    # 先消费有数值定义的谓词，剩余部分只能是时间、连接词和问句语气。
    text = re.sub(r"\s+", "", question)
    text = text.replace("是不是", "是否").replace("有没有", "是否")
    direction_question = re.search(r"(?:它)?(?:到底)?(?:是|为)?收涨[、，,或/]收跌(?:还是|或)(?:不变|持平|平盘)", text)
    if direction_question:
        text = text.replace(direction_question[0], "", 1)
    two_directions = _LAST_TWO_DIRECTIONS.search(text)
    if two_directions:
        text = text.replace(two_directions[0], "", 1)
    if re.search(r"没有|未曾|并非|不是|没(?:有)?[涨跌放缩]|不曾|并不|或者|还是", text):
        return ""
    days = re.findall(r"(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]", text)
    end = date.fromisoformat(bars[-1]["date"])
    for day in days:
        parts = [int(v) for v in re.findall(r"\d+", day)]
        if parts != [end.year, end.month, end.day][-len(parts):]:
            return ""
        text = text.replace(day, "")
    closes = [Decimal(str(b["close"])) for b in bars]
    last, prior = closes[-1], closes[-2]
    checks: list[tuple[bool, str]] = []
    descriptions: list[str] = []
    if two_directions:
        previous = closes[-3]
        moves = ["上涨" if b > a else "下跌" if b < a else "持平" for a, b in ((previous, prior), (prior, last))]
        relation = "同向" if moves[0] == moves[1] and moves[0] != "持平" else "未连续同向"
        descriptions.append(f"末三个收盘为{previous}、{prior}、{last}元，两次相邻变化分别为{moves[0]}、{moves[1]}，{relation}。")
    text = re.sub(r"比([二两三四五六七八九十\d]+)日均线([高低])", r"\2于\1日均线", text)
    ma = re.search(r"(高于|低于|高过|低过|超过|站上|站?在)([二两三四五六七八九十\d]+)日均线(上方|下方)?", text)
    if ma:
        n = _count_value(ma[2])
        if not 2 <= n <= len(bars) or ma[1].endswith("在") != bool(ma[3]):
            return ""
        total = sum(closes[-n:])
        relation = "高于" if last * n > total else "低于" if last * n < total else "等于"
        above = ma[1] not in {"低于", "低过"} and ma[3] != "下方"
        checks.append((relation == ("高于" if above else "低于"), f"收盘{last}元{relation}{n}日均线{total / n:.4f}元"))
        text = text.replace(ma[0], "", 1)
    text = text.replace("严格低于", "低于").replace("严格小于", "小于")
    if re.search(r"末日|最后一天|当日|当天", text) and (
        pct := _LAST_PCT_LEVEL.search(text)
    ):
        op, threshold = pct[1], Decimal(pct[2])
        change = (last - prior) / prior * 100
        ok = (change >= threshold if op in {"至少", "不低于"} else change <= threshold if op == "不超过"
              else change < threshold if op in {"低于", "小于"} else change > threshold)
        checks.append((ok, f"前收{prior}元，当日收盘{last}元，涨跌幅{change:.4f}%，要求为“{op}{threshold}%”"))
        text = text.replace(pct[0], "", 1)
    if level := _LEVEL.search(text):
        op, value = level[1], Decimal(level[2])
        ok = (last >= value if op in {"至少", "不低于"} else last <= value if op == "不超过"
              else last < value if op in {"低于", "小于"} else last > value)
        checks.append((ok, f"收盘{last}元，要求为“{op}{value}元”" if op.startswith("不") or op == "至少"
                       else f"收盘{last}元，{'' if ok else '未'}{op}{value}元"))
        text = text.replace(level[0], "", 1)
    text = re.sub(r"(?:最后|末)(?:两|2)(?:天|日|个交易日)(?:是|算)?(?:连续|连)(?:上|下)?([涨跌])", r"连\1两天", text)
    if streak := _STREAK.search(text):
        direction = streak[1] or streak[2]
        ok = closes[-3] < prior < last if direction == "涨" else closes[-3] > prior > last
        checks.append((ok, f"末三个收盘依次为{closes[-3]}、{prior}、{last}元，{'' if ok else '未'}连{direction}两天"))
        text = text.replace(streak[0], "", 1)
    if change := re.search(r"(?:比前收|比昨天)?(?:收涨|收跌|上涨|下跌)", text):
        actual = "收涨" if last > prior else "收跌" if last < prior else "持平"
        checks.append((actual[-1] == change[0][-1], f"前收{prior}元，当日收盘{last}元，{actual}"))
        text = text.replace(change[0], "", 1)
    text = re.sub(r"成交量([高低])于前一天", r"成交量比前一天\1", text)
    if volume := re.search(r"成交量[和与]前一(?:天|日|交易日)比大小|放量|缩量|(?:成交)?量(?:也|有|是否)?(?:比(?:上个交易日|上一个交易日|前一交易日|前一天|前一日|昨天))?"
                           r"(?:大不大|减少|增加|大|高|多|少|小|低)", text):
        x, y = bars[-2].get("volume"), bars[-1].get("volume")
        if facts.get("volume_unit", "股") != "股" or not all(
                type(v) in (int, float) and isfinite(v) and v >= 0 for v in (x, y)):
            return ""
        increase = not re.search(r"缩|低|少|小", volume[0])
        direction = "放量" if y > x else "缩量" if y < x else "持平"
        detail = f"成交量前一日{x}股，末日{y}股，{direction}"
        if volume[0].endswith("比大小"):
            descriptions.append(f"{detail}。")
        else:
            checks.append((y > x if increase else y < x, detail))
        text = text.replace(volume[0], "", 1)
    sizes = {_count_value(w) for w in re.findall(r"([二两三四五六七八九十\d]+)(?:个交易日|根日[线K]|个收盘)", text)}
    if len(sizes) > 1 or any(n < 3 or n > len(bars) for n in sizes):
        return ""
    if extreme := re.search(r"收盘价?(?:是否|是)?(创新高|创新低|最高|最低)", text):
        if not sizes:
            return ""
        n = next(iter(sizes))
        high = extreme[1].endswith("高")
        bound = (max if high else min)(closes[-n:-1])
        ok = last > bound if high else last < bound
        if extreme[1].startswith("最"):
            ok |= last == bound
        checks.append((ok, f"收盘{last}元，前{n - 1}个收盘中{'最高' if high else '最低'}为{bound}元，核对{extreme[1]}条件"))
        text = text.replace(extreme[0], "", 1)
    if len(checks) + len(descriptions) + bool(direction_question) < 2 or not re.fullmatch(
            r"(?:截至|截止|到|为止|最近|近|往回|从|向前取|取|按|看|的|里|最后一天|末日|当[天日]|[那这]天|收市|收盘价?|比前一日|比前一天|"
            r"比上个交易日|[和跟][上前]一天相比|[二两三四五六七八九十\d]+(?:个交易日|根日[线K]|个收盘)|了|是|否|有|吗|么|没|也|还|且|而|并|同时|"
            r"[两三二23][件条个项]事?|都|各|说一下|分别|分开说|再说|这|条件|成立|满足|不要只列价格|[，,。？?、；;])*", text):
        return ""
    conclusion = "同时满足" if all(ok for ok, _ in checks) else "未同时满足"
    lines = [f"{'满足' if ok else '不满足'}，{detail}。" for ok, detail in checks]
    if direction_question:
        actual = "收涨" if last > prior else "收跌" if last < prior else "持平"
        descriptions.append(f"前收{prior}元，当日收盘{last}元，末日{actual}。")
    if descriptions:
        return f"{end} 按前复权日线逐项核对。\n" + "\n".join([*lines, *descriptions])
    return f"{end} 按前复权日线核对，所问条件{conclusion}。\n" + "\n".join(lines)


def daily_risk_relation(question: str, comparison: dict[str, Any]) -> dict[str, Any]:
    """只处理原问明确指定收益较高者、某一风险指标和比较方向的肯否命题。"""
    ranks = comparison.get("排序", {})
    if not ranks or re.search(r"假如|假设|如果|不比|不看|不管|不要|不考虑|不一定|更低的|较低的|是不是不|是否不|是否也不", question):
        return {}
    target = re.search(r"(?:收益率?|涨幅|回报率?)(?:更|较|相对|最)?(?:高|好|大|领先)|涨得(?:更)?多", question)
    if not target:
        return {}
    tail = question[target.end():]
    vol, loss = re.search(r"波动|标准差|更稳", tail), re.search(r"回撤|从收盘高点回落|从高点回落", tail)
    if bool(vol) == bool(loss) or not re.search(r"吗|么|是否|有没有|是不是|会不会", tail):
        return {}
    risk = "最大收盘回撤" if loss else "日收益总体标准差"
    direction = re.search(r"(?:回撤|回落|波动(?:率)?|标准差)(?:会|也|是不是|是否|反而|相对|更|比较|较|要|还|就|有没有|偏|最)*"
                          r"([大小高低浅深多少])|更(稳)", tail)
    if not direction or re.search(r"不[大小高低]|还是|并非|不[会是]|未必|[不没]更", tail):
        return {}
    gain_id, low_id = ranks["首尾收益较高"], ranks.get(risk + "较小")
    if gain_id == "相同" or not low_id or low_id == "相同":
        return {}
    smaller = (direction[1] or direction[2]) in "小低浅少稳"
    return {"收益较高方": gain_id, "风险指标": risk, "该方指标实际": "较小" if gain_id == low_id else "较大",
            "用户问该指标是否": "较小" if smaller else "较大", "应答肯定": (gain_id == low_id) == smaller}


def daily_answer_conflict(text: str, question: str, items: list[dict[str, Any]], *, lead: bool) -> str:
    """将实际交付的肯否句、收益排序、连续次数与同一窗口的序列核对。"""
    comparison = daily_comparison(items)
    if comparison:
        if lead and (relation := daily_risk_relation(question, comparison)):
            word = re.match(r"^[\s*]*(?:结论[：:]\s*)?(是的?|对的?|没错|成立|不是的?|不对|不成立|否|不)(?:[。，,！!\s]|$)", text.strip())
            if word and (word[1] in {"是", "是的", "对", "对的", "没错", "成立"}) != relation["应答肯定"]:
                return f"首句肯否与复算相反。收益较高的{relation['收益较高方']}的{relation['风险指标']}{relation['该方指标实际']}。"
        same = comparison["排序"].get("首尾与末日赢家")
        paired = re.search(r"(?:首尾|区间|整段)\s*(?:与|和|及)\s*(?:末日|最后一[日天]|单日)(?:的)?"
                           r"(?:赢家|领先方|领先者|强弱排序)(?:正好|完全|都)?"
                           r"(不同|不一致|不一样|相反|相同|一致|一样)(?:[。！，：,:\s]|$)", text)
        if paired and same and (paired[1] in {"相同", "一致", "一样"}) != (same == "同一只"):
            return f"同窗复算下，首尾与末日领先者为{same}。请更正两次领先关系的表述。"
        if (lead and same and re.search(r"末日|最后一[天日]|当天", question)
                and re.search(r"首尾|区间|整段", question) and not re.search(r"回撤|波动|风险", question)):
            verdict = re.match(r"^(不是同一只|是同一只|不一致|一致|相同|不同)(?:[。！，：,:\s]|$)", text.strip())
            if verdict and (verdict[1] in {"是同一只", "一致", "相同"}) != (same == "同一只"):
                return f"首尾和末日领先者{same}，请核对首句和两个窗口的收益排名。"
        if (lead and re.search(r"波动|标准差", question) and "回撤" in question
                and re.search(r"一致吗|冲突吗|一样吗|同一只", question)
                and not re.search(r"区间收益|首尾收益|涨幅|回报", question)):
            low_vol = comparison["排序"].get("日收益总体标准差较小")
            low_loss = comparison["排序"].get("最大收盘回撤较小")
            word = re.match(r"^\s*(?:两(?:种|项)(?:标准|指标|排序)(?:选出|得出)?的?(?:结果|结论)?|结论[：:])?\s*"
                            r"(一致|相同|不一致|不同|冲突|不冲突)(?:[。！，：,:\s]|$)", text)
            if (word and low_vol and low_loss and "相同" not in (low_vol, low_loss)
                    and (word[1] in {"一致", "相同", "不冲突"}) != (low_vol == low_loss)):
                return f"同窗低波动为{low_vol}，低回撤为{low_loss}。请核对两项风险排序是否一致。"
        named_winner = re.match(r"^\s*(?:首尾|区间|整段)(?:\d{1,2}日)?(?:累计)?(?:收益率?|涨幅|回报)"
                                r"[：:]\s*([\u4e00-\u9fffA-Za-z0-9.]{2,18})(?:较高|更高|更强|领先|占优)"
                                r"(?:[。，：,:\s]|$)", text)
        winner_id = comparison["排序"]["首尾收益较高"]
        if named_winner and winner_id != "相同":
            from client.services.stock_mention import parse_stock_mentions

            names = parse_stock_mentions(named_winner[1])
            if len(names) == 1:
                winner_codes = {item["subject"] for item in items if item["id"] == winner_id}
                other_codes = {item["subject"] for item in items if item["id"] != winner_id}
                if names[0]["code"] in other_codes and winner_codes:
                    return f"同窗复算后，首尾收益较高的是{winner_id}，请更正领先的证券。"
        winner = re.search(r"(?:首尾|区间)(?:涨幅|收益率?)(?:更|较)高的是[^，。；（）()]{1,18}[（(](?:区间)?(下跌|跌|涨|上涨)?([+-]?\d+(?:\.\d+)?)%", text)
        if winner:
            value = "-" + winner[2].lstrip("+-") if winner[1] in {"跌", "下跌"} else winner[2]
            a, b = sorted(v["首尾收益"] for v in comparison["数值百分比"].values())
            if _matches_display(a, value) and not _matches_display(b, value):
                return f"收益高低按有符号数值比较，{b}% 高于 {a}%，请核对领先者。"
    if len(items) == 1 and (match := _STREAK.search(question)) and not re.search(r"曾经|期间有|中间|历史上|盘中|未来", question):
        values = daily_condition_values(items, question)
        side = match[1] or match[2]
        count = values.get("连续上涨次数" if side == "涨" else "连续下跌次数")
        if count is not None and len(values["收盘间隔方向"]) >= 2:
            for sentence in re.split(r"[。；，,！\n]", text):
                if re.search(r"若|假|是否|无法|不能|需要|条件是|要求|曾|此前|一度|之前|中间", sentence):
                    continue
                for stated in _STREAK.finditer(sentence):
                    prefix = sentence[:stated.start()].rstrip(" \t\"“‘「『")
                    if (stated[1] or stated[2]) != side or re.search(r"(?:恰好|正好|刚好|仅|只有|只|至少)$", prefix):
                        continue
                    denied = bool(re.search(r"(?:没有|并未|未|不是|并非|不构成)(?:出现|形成)?$", prefix))
                    if denied == (count >= 2):
                        return (f"截至末日相邻收盘方向为{values['收盘间隔方向']}，连续{side}{count}次。"
                                f"按至少两个相邻间隔判断，连{side}两天{'成立' if count >= 2 else '不成立'}。")
    return ""


def missing_daily_answers(question: str, text: str, evidence: list[dict[str, Any]]) -> list[str]:
    """只核实行情复合问中明确要求的交付点。声明资料不足也算回应，不能把查数当作完成比较。"""
    if not evidence or any(item["kind"] != "kline" for item in evidence):
        return []
    fields = daily_condition_fields(question)
    patterns = {"均线": r"均线|日线|均值|平均|MA\s*\d", "成交量": r"成交量|缩量|放量|量[能比增减]|万股|万手",
                "连续涨跌": r"连续|连[涨跌]|连收|两[天日]|两个交易日|两个相邻|两连|只[有涨跌]一", "收盘极值": r"最[高低]|新[高低]|突破",
                "当日涨跌": r"[涨跌]|持平|平盘|前收|高于前|低于前", "价格阈值": r"阈值|门槛|等于|严格"}
    missing = []
    if len(evidence) == 2 and daily_comparison(evidence):
        requested = re.sub(r"(?:不要|不用|无需|不必|不看|仅列|只列)[^，。？！,;；]*", "", question)
        risk = {"波动": r"波动|标准差|离散", "回撤": r"回撤|从.{0,5}高点回落"}
        for name, pattern in risk.items():
            if (re.search(pattern, requested) and re.search(r"收益|回报|涨幅|更稳|较稳|谁|哪只|比较|排序|同时", requested)
                    and not re.search(pattern, text)):
                missing.append(f"请回答所问的{name}比较，不能用其他指标替代。")
        if (re.search(r"区间|首尾|首末|累计|整段", requested)
                and re.search(r"末日|最后一(?:个交易)?[日天]|单日", requested)
                and not re.search(r"末日|最后一|单日|当[天日]|末两|前一|上个交易日|两种口径|两者均|均为", text)):
            missing.append("还需核对末日相对前一交易日的涨跌与排序。")
    if len(evidence) == 1 and len(fields) >= 2:
        for name in sorted(fields):
            if name == "价格阈值" and any(m[2] in text for m in _LEVEL.finditer(question)):
                continue
            if not re.search(patterns[name], text, re.I):
                missing.append(f"还需逐项回答{name}是否满足，并列出相应依据。")
    if len(evidence) == 1 and len(complete_daily_bars(evidence[0]["facts"])) >= 2:
        if re.search(r"几倍|多少倍|倍数|比值|除以", question) and not re.search(r"倍|比值|[=＝]|无法|缺少|不足", text):
            missing.append("给出按原问方向计算的倍数及其依据。")
        if (re.search(r"价差|差额|差多少|相差几|(?:高|低|贵|多|少)了?多少(?:元|钱)|几分钱", question)
                and not re.search(r"差|相减|[=＝]|持平|相同|[高低多少贵涨跌]了?\s*\d|无法|缺少|不足", text)):
            missing.append("给出价差和单位，不能只列各自数值。")
        if re.search(r"盈亏|回报|收益率|涨跌幅|百分比|百分之", question) and re.search(
                r"盈亏|每股.{0,6}(?:赚|亏|收益额)|涨跌金额|收盘价差|多少元|几块钱", question):
            if not re.search(r"(?:每股.{0,12}|[赚亏涨跌]|[差增减]额.{0,5}|[=＝]\s*)[+-]?\d+(?:\.\d+)?\s*(?:元|块)"
                             r"|[赚亏涨跌](?:了|损|益)?\s*[+-]?\d+(?:\.\d+)?\s*分|持平|盈亏为零", text):
                missing.append("按起止收盘给出有方向的每股金额。")
            if not re.search(r"\d+(?:\.\d+)?\s*[%％]|百分之|收益率为零|涨跌幅为零", text):
                missing.append("以起点价格为分母，另给出涨跌百分比。")
    return missing


_COMPARISON = re.compile(
    r"(?<![\d.+-])([+-]?\d+(?:\.\d+)?)\s*(元|%|点)\s*[，,]?\s*(?:仍|明显|略|严格)?"
    r"(高于|大于|多于|超过|低于|小于|少于|不足|等于|>|<|=)\s*"
    r"(?:(?:[零一二三四五六七八九十百两\d]+日均?线|前收盘?价?|开盘价?|收盘价?|阈值)(?:的|为)?)?\s*"
    r"([+-]?\d+(?:\.\d+)?)\s*\2(?![个万亿])")
_MA_NUMBER = re.compile(r"(?:([零一二三四五六七八九十百两\d]+)日均?线|MA\s*(\d+)(?!\d))"
                        r"(?:为|约为|约|是|=|[：:])?\s*[（(]?\s*(\d+(?:\.\d+)?)(?![\d.%年月日/-])", re.I)
_ENDPOINT_RETURN = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(元|点)\s*(?:到|[升降涨跌]?至|→)\s*(\d+(?:\.\d+)?)\s*\2"
    r"[，,\s]*(?:变动|涨跌幅|反弹|上升|下降|上涨|下跌)?[约为\s]*([+-]?\d+(?:\.\d+)?)\s*[%％]")


def _matches_display(value: float, shown: str) -> bool:
    """在显示精度的半个最小单位内视为舍入，避免要求输出所有小数位。"""
    number = Decimal(shown)
    return abs(Decimal(str(value)) - number) <= Decimal("0.5").scaleb(number.as_tuple().exponent) + Decimal("1e-10")


def _numeric_mismatch(text: str, items: list[dict[str, Any]]) -> str:
    """对正文、反证、替换句使用同一份原始证据。只否决明确可证伪的断言。"""
    if not any(item["kind"] == "kline" for item in items):
        return ""
    for sentence in re.split(r"[。；！？\n]", text):
        if re.search(r"假设|如果|若|举例|假如|是否|不代表|不意味着|不能说", sentence):
            continue
        if phrase := reversed_price_change(sentence):
            return f"「{phrase}」的升降方向与起止值矛盾，请按数值大小更正。"
        for match in _ENDPOINT_RETURN.finditer(sentence):
            start, unit, end, shown = match.groups()
            a, b = Decimal(start), Decimal(end)
            if a <= 0 or b <= 0:
                continue
            for item in items:
                if item["kind"] != "kline" or (unit == "点") != (item["subject"] in dict(INDEX_CODES)):
                    continue
                bars = complete_daily_bars(item["facts"], allow_single=True)
                prices = {Decimal(str(bar[key])) for bar in bars for key in ("open", "high", "low", "close")
                          if type(bar.get(key)) in (float, int) and isfinite(bar[key])}
                if {a, b} <= prices:
                    change = (b / a - 1) * 100
                    if not _matches_display(change if shown[0] in "+-" else abs(change), shown):
                        return f"从{start}{unit}到{end}{unit}变动{change:.6f}%，请用 calculation 引用日线复算。"
        for match in _COMPARISON.finditer(sentence):
            prefix = sentence[:match.start()].rstrip()
            if prefix.endswith(("并非", "不是")) or (match[3] == "=" and prefix.endswith(("×", "*", "÷", "/"))):
                continue
            a, _, relation, b = match.groups()
            delta = Decimal(a) - Decimal(b)
            if ((delta == 0 and ("严格" in match[0] or relation in {">", "<"}))
                    or (relation in {"等于", "="} and delta != 0)
                    or (relation in {"高于", "大于", "多于", "超过", ">"} and delta < 0)
                    or (relation in {"低于", "小于", "少于", "不足", "<"} and delta > 0)):
                return f"「{match[0]}」大小关系相反，请核实两数和比较方向。"
        if len(items) == 1 and (bars := complete_daily_bars(items[0]["facts"])):
            endpoint = re.search(r"(末日|最后一(?:个交易)?[日天])收盘价?(?:为|约为|是|=)?\s*(\d+(?:\.\d+)?)元", sentence)
            if endpoint and not re.search(r"前[一二三四五六七八九十\d]+[天日]|原稿|原句|假定|目标", sentence):
                bar = bars[-1]
                if not _matches_display(bar["close"], endpoint[2]):
                    return f"{bar['date']}收盘为{bar['close']}元，请核对起止日期和收盘价。"
            for match in _MA_NUMBER.finditer(sentence):
                size = _count_value(match[1] or match[2])
                if not 2 <= size <= len(bars) or re.search(r"剔除|不含|排除|前一|前日|昨日|昨天|上个|截至上", sentence):
                    continue
                dates = re.findall(r"(?<!\d)(?:\d{4}-)?(\d{1,2})[月-](\d{1,2})(?!\d)[日号]?", sentence[:match.start()])
                end = date.fromisoformat(bars[-1]["date"])
                if dates and tuple(map(int, dates[-1])) != (end.month, end.day):
                    continue
                mean = fmean(bar["close"] for bar in bars[-size:])
                if not _matches_display(mean, match[3]):
                    return f"截至{end}仅取末{size}个收盘，算术均值为{mean:.6f}。核对所述均线及触发条件。"
        if len(items) == 2 and (direction := re.search(
                r"(?:两者|两只(?:股票)?|两股|二者)(?:的)?(?:区间|首尾)(?:收益|涨跌)(?:率)?方向(不同|相反|相同|一致)", sentence)):
            values = daily_comparison(items).get("数值百分比", {})
            if values:
                a_return, b_return = (v["首尾收益"] for v in values.values())
                if a_return * b_return != 0 and (a_return * b_return > 0) != (direction[1] in {"相同", "一致"}):
                    return f"两份证据的首尾收益分别为{a_return}%和{b_return}%，请按正负号核对方向。"
        if len(items) == 2 and re.search(r"区间|整段|首尾|首末", sentence) and re.search(r"末日|最后一(?:个交易)?[天日]|单日", sentence):
            relation_match = re.search(r"(?:区间|整段|首尾|首末|末日|最后一(?:个交易)?[天日]|单日)[的与和跟及、]*"
                                       r"(?:赢家|强弱(?:排序|方向)?|领先者|排名|输赢|排序|结论)(?:都|也|仍|完全|方向|正好|保持|发生|会)*"
                                       r"(相反|反转|不同|不一致|不一样|相同|一致|一样|不变)", sentence)
            if not relation_match or re.search(r"波动|离散|回撤|振幅|风险|成交|较前|换手|基准|并非.{0,6}相反", sentence):
                continue
            ranks = daily_comparison(items).get("排序", {})
            first, last = ranks.get("首尾收益较高"), ranks.get("末日收益较高")
            if first and "相同" not in (first, last) and ((first == last) != (relation_match[1] in {"相同", "一致", "一样", "不变"})):
                return f"首尾收益领先的是{first}，末日收益领先的是{last}，请核对两次排序是否改变。"
    return ""


def _counterevidence_error(objection: AnalysisObjection, items: list[dict[str, Any]], user_clause: str) -> str:
    """单独复算专家给出的反证。原句中的错误可能原样出现在引文中，不把引文当成新主张。"""
    reason = objection.reason.replace(objection.quote, "")
    if error := _numeric_mismatch(reason, items):
        return "反证与复算冲突。" + error
    if not all(item["kind"] == "kline" for item in items):
        return ""
    sequences = [complete_daily_bars(item["facts"]) for item in items]
    if not all(sequences) or re.search(r"精确|小数|保留\d+位|不舍入", user_clause):
        return ""
    if len(items) == 1 and re.search(r"均(?:线|值)|多取|多算", reason):
        original = _MA_NUMBER.search(objection.quote)
        changed = _MA_NUMBER.search(objection.text)
        if (original and changed and not re.search(r"昨|前一|不含|排除|截止到|截至", objection.quote)
                and not re.search(r"方向|写反|站上|高低|低于|高于|阈值|日期", reason)):
            size = _count_value(original[1] or original[2])
            if size == _count_value(changed[1] or changed[2]) and 2 <= size <= len(sequences[0]):
                mean = fmean(b["close"] for b in sequences[0][-size:])
                if _matches_display(mean, original[3]) and _matches_display(mean, changed[3]):
                    return "原句和改法均与末日均线复算一致，反证未推翻原数"
    quoted = re.findall(r"(\d+(?:\.\d+)?)%", objection.quote)
    corrected = re.findall(r"(\d+(?:\.\d+)?)%", objection.text)
    if (quoted and corrected and re.search(r"单日|当日|日涨|日跌", objection.quote)
            and re.search(r"舍入|精度|精确|并非|数值|应为|不准确", reason)
            and not re.search(r"写反|方向错|先后|大小关系|排序|标的错|日期错", reason)):
        changes = []
        for bars in sequences:
            for previous, current in zip(bars, bars[1:]):
                delta = (current["close"] / previous["close"] - 1) * 100
                direction = "涨" if delta > 0 else "跌"
                if delta and direction in objection.quote and direction in objection.text:
                    changes.append(abs(delta))
        if all(any(value != shown and _matches_display(change, shown) and _matches_display(change, value)
                   for change in changes for value in corrected) for shown in quoted):
            return "原句和改法均符合相邻收盘收益的显示舍入，未证明数值有误"
    return ""



class AnalysisReview(BaseModel):
    """资料复核节点只提出有引用的观察和风险，不决定最终答复。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    findings: list[AnalysisFinding] = Field(min_length=1, max_length=4)
    objections: list[dict[str, Any]] = Field(default_factory=list, max_length=3)

    def checked(self, evidence: list[dict[str, Any]], *, draft: list[dict[str, Any]] | None = None,
                user_clause: str = "") -> dict[str, Any]:
        """只交付所引用资料在本轮实际存在的复核。"""
        by_id = {item["id"]: item for item in evidence}
        valid = [item for item in self.findings if _citations_valid([item], set(by_id)) and _supports(item, by_id)
                 and not _evidence_mismatch(item, by_id)]
        if not valid:
            raise ValueError("专业复核的引用或结论类型缺少证据支持")
        report: dict[str, Any] = {"findings": [item.model_dump(exclude_none=True) for item in valid]}
        if self.objections and not draft:
            raise ValueError("专业异议未绑定原稿")
        accepted = []
        rejected = []
        for candidate in self.objections:
            # 先校验单项结构再读取编号。一个无效提议不能让同稿的正确异议一并消失。
            try:
                objection = AnalysisObjection.model_validate(candidate)
            except ValidationError:
                index = candidate.get("index")
                rejected.append({"index": index if type(index) is int else None, "reason": "异议字段或类型无效"})
                continue
            refs = set(objection.evidence_ids)
            if (not draft or objection.index > len(draft)
                    or sum(other.get("index") == objection.index for other in self.objections) != 1
                    or not objection.quote.strip() or objection.quote not in draft[objection.index - 1]["text"]
                    or not objection.reason.strip()
                    or len(refs) != len(objection.evidence_ids) or not refs <= by_id.keys()
                    or objection.claim_type in {"guidance", "cause"} or not _supports(objection, by_id)
                    or _evidence_mismatch(objection, by_id)):
                rejected.append({"index": objection.index, "reason": "原句、唯一编号、引用或修正依据未通过核验"})
                continue
            original = draft[objection.index - 1]
            reason = ""
            if objection.text.strip() == original["text"].strip():
                reason = "修正句与原条目相同"
            elif objection.quote in objection.text or any(objection.text in row["text"] for row in draft):
                reason = "修正仍含被质疑原句或重复已有结论"
            elif not refs.intersection(original["evidence_ids"]):
                reason = "修正未引用被核对结论的任何证据"
            elif reversed_price_change(objection.text):
                reason = "修正句数值与升降方向矛盾"
            elif conflict := daily_answer_conflict(objection.text, user_clause, evidence, lead=objection.index == 1):
                reason = conflict
            elif _contradicts_extreme_dates(objection.text, [by_id[key] for key in refs]):
                reason = "修正句对多只证券极值日期的断言与日线不符"
            elif conflict := _counterevidence_error(objection, [by_id[key] for key in objection.evidence_ids], user_clause):
                reason = conflict
            elif (re.search(r"精度不足|只[是有需]?(?:补充|补全|少列|省略)|易误读|容易误解|不应列为|不需[要]?改写", objection.reason)
                  and not re.search(r"精确|保留.{0,3}位|不舍入", user_clause)
                  and not _numeric_mismatch(original["text"], [by_id[key] for key in refs])):
                reason = "仅有精度、补充说明或措辞差异，未给出可证伪的事实冲突"
            elif re.search(r"(?:不构成|并无|并非|没有|不存在|无)(?:实质性?|事实性?|方向)?(?:错误|矛盾|问题)"
                           r"|(?:原句|原文|草稿|该句).{0,14}(?:本身|整体|均)(?:正确|无误)[，,。；]"
                           r"|(?:数值|标准差|原数).{0,32}(?:本身)?正确[，,]但.{0,25}(?:易误读|容易误解|不够清晰)"
                           r"|(?:方向|数值|结论)正确[，,]但(?:措辞|表述)需"
                           r"|(?:原句|原文|草稿|该句)(?:本身|表述|算术|计算|数值)?(?:完全)?(?:无误|正确)[。，；,！! ]*$",
                           objection.reason):
                reason = "反证明确表示原句无错"
            if reason:
                rejected.append({"index": objection.index, "reason": reason})
            else:
                accepted.append(objection.model_dump(exclude_none=True))
        if draft:
            report["objections"] = accepted
        if rejected:
            report["未通过的异议"] = rejected
        if len(valid) < len(self.findings):
            report["未采纳的判断数"] = len(self.findings) - len(valid)
        return report

_AuditText = Annotated[str, Field(min_length=1, max_length=300)]


class AnalysisAuditCheck(BaseModel):
    """单条结论的结构化核验结果，判定与纠错说明分别传递。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    supported: bool
    correction: str = Field(default="", max_length=1200)
    required_for_answer: bool = True


class _AnalysisAuditFields(BaseModel):
    """独立复核发现的漏答和真实缺口。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    lead_finding: int | None = Field(default=None, ge=1, le=14, description="最直接回答原问题且核验通过的结论在原草稿的一基序号")
    omissions: list[_AuditText] = Field(default_factory=list, max_length=6, description="现有资料可答但草稿遗漏的交付")
    limitations: list[_AuditText] = Field(default_factory=list, max_length=6, description="原问题明确需要、仍无法交付的内容及原因")
    scope_notes: list[_AuditText] = Field(default_factory=list, max_length=4, description="已回答内容的适用范围及题外延伸，仅供轨迹复核")
    answered_points: list[Annotated[int, Field(ge=1, le=6)]] | None = Field(default=None, max_length=6,
        exclude_if=lambda points: points is None, description="仅在有必答问项时，从核验通过的全部结论确认实际完整回答的编号")
    blocked_points: list[Annotated[int, Field(ge=1, le=6)]] = Field(default_factory=list, max_length=6,
        exclude_if=lambda points: not points, description="因实际资料不足尚无法作答的问项编号，给出具体 limitations")


class AnalysisAuditProposal(_AnalysisAuditFields):
    """由 Agently 接收候选数组，再由宿主逐项校验对象。"""

    checks: list[dict[str, Any]] = Field(max_length=14, description="按草稿顺序填写 supported、required_for_answer 和 correction")
    follow_up_reads: list[dict[str, Any]] = Field(default_factory=list, max_length=6, description="发现核心缺口时，选择能补上它的已授权只读能力")

    def matched_checks(self, claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """模型附带原句时，只有与该位置原文逐字相同才允许去除重复文本。"""
        checked = []
        for i, row in enumerate(self.checks):
            if "claim" in row and (i >= len(claims) or row["claim"] != claims[i]["text"]):
                raise ValueError("核验回传的原句与对应草稿不一致")
            checked.append({k: v for k, v in row.items() if k != "claim"})
        return checked


class AnalysisAudit(_AnalysisAuditFields):
    """核对草稿中的每条判断，并指出真正影响交付的资料缺口。"""

    checks: list[AnalysisAuditCheck] = Field(max_length=14)
    follow_up_reads: list[AnalysisRead] = Field(default_factory=list, max_length=6)
    _daily_facts: dict[int, str] = PrivateAttr(default_factory=dict)

    @classmethod
    def program_check(cls, draft: AnalysisAnswer, evidence: list[dict[str, Any]], user_clause: str) -> AnalysisAudit:
        """单独执行引用、数值与覆盖检查。未检出矛盾不代表通过语义审核。"""
        ids = {item["id"] for item in evidence}
        checks = [AnalysisAuditCheck(supported=_citations_valid([f], ids)) for f in draft.findings]
        return cls(checks=checks).checked(draft, evidence, user_clause=user_clause)

    def checked(self, draft: AnalysisAnswer, evidence: list[dict[str, Any]], *,
                trend: dict[str, Any] | None = None, guidance: bool = False, subjects: list[str] | None = None,
                as_of: date | None = None, user_clause: str = "", answer_points: list[str] | None = None,
                daily_values: list[dict[str, Any]] | None = None) -> AnalysisAudit:
        """草稿与核验须逐条对应，语义核验不能放行非法引用。"""
        if len(self.checks) != len(draft.findings):
            raise ValueError("答复核验未逐条覆盖草稿")
        draft.bind_calculations(evidence)
        by_id = {item["id"]: item for item in evidence}
        daily_refs = {row["point"]: row["evidence"] for row in daily_values or []}
        unverified = {row["point"] for row in daily_values or [] if row["result"] is None}
        daily_facts = {row["point"]: _daily_result_text(row, by_id[row["evidence"]]["facts"])
                       for row in daily_values or [] if row["result"] is not None
                       and row.get("conditions") and row["evidence"] in by_id}
        all_daily = bool(answer_points and set(daily_refs) == set(range(1, len(answer_points) + 1)))
        trend_refs = trend["目标行情证据编号"] if trend else []
        user_levels = set(re.findall(r"\d+(?:\.\d+)?", user_clause))
        eligible = set()
        if guidance:
            for row in evidence:
                freshness = (row.get("freshness") or {}).get("status")
                current = (freshness in {"fresh", "reference", "session_snapshot"} or
                           (not freshness and as_of is not None and _day(row["as_of"]) == as_of))
                if (current and row["kind"] in _TREND_PRICE_READS and not row["facts"].get("retrospective")
                        and (not subjects or row["subject"] in subjects)):
                    eligible.add(row["id"])
        checks = []
        target_findings: list[int] = []
        for finding, check in zip(draft.findings, self.checks, strict=True):
            levels = {match["level"] for match in _SINGLE_CLOSE_TRIGGER.finditer(finding.text)}
            if finding.conditions:
                levels.update(_ABSOLUTE_SIGNAL_LEVEL.findall(finding.conditions.confirm + " " + finding.conditions.weaken))
            if finding.claim_type == "guidance" and not guidance:
                check = AnalysisAuditCheck(supported=False, correction="本项只交付事实或分析。", required_for_answer=False)
            elif finding.claim_type == "guidance" and eligible.isdisjoint(finding.evidence_ids):
                check = AnalysisAuditCheck(supported=False, correction="当前建议需要引用所问对象有时效依据的行情。")
            elif not _citations_valid([finding], set(by_id)):
                check = AnalysisAuditCheck(supported=False, correction="该结论的引用编号不存在或正文为空。")
            elif finding._calculation_error:
                check = AnalysisAuditCheck(supported=False, correction=finding._calculation_error)
            elif DailyCalculation.references_previous(finding.calculation) and (not checks or not checks[-1].supported):
                check = check.model_copy(update={"supported": False, "correction": "前一项选日依据未通过核对，请重新核实选日及后续计算。"})
            elif all_daily and check.required_for_answer and not finding.answer_points:
                check = AnalysisAuditCheck(supported=False, correction="逐日必答结论须标明对应的问项编号。")
            elif unverified.intersection(finding.answer_points):
                check = AnalysisAuditCheck(supported=False, correction="逐日比较缺少完整操作数，请把无法判断的问项写入资料缺口。")
            elif any(daily_refs[p] not in finding.evidence_ids for p in finding.answer_points if p in daily_refs):
                check = AnalysisAuditCheck(supported=False, correction="逐日比较须引用用于核算该问项的日线证据。")
            elif daily_refs.keys() & set(finding.answer_points) and (
                    not set(finding.answer_points) <= daily_facts.keys()
                    or finding.claim_type not in {"observation", "price", "comparison"}
                    or len(" ".join(daily_facts[p] for p in finding.answer_points)) > 1200):
                check = AnalysisAuditCheck(supported=False, correction="请将逐日判断按问项编号列为独立事实，其他分析另列。")
            elif not _supports(finding, by_id):
                message = "所引用的证据不支持该类主张。"
                if finding.claim_type == "account" and any(by_id[ref]["kind"] == "sector_rotation" for ref in finding.evidence_ids):
                    message = "板块主力净额用 fund_flow 并引用同窗金额。account 只用于账户结构。"
                check = AnalysisAuditCheck(supported=False, correction=message)
            elif finding.claim_type == "continuation" and trend and set(finding.evidence_ids).isdisjoint(trend_refs):
                check = AnalysisAuditCheck(supported=False, correction="持续性判断需要引用分析对象自身的行情。")
            elif trend and trend["仅用相对变化"] and levels - user_levels:
                check = AnalysisAuditCheck(supported=False, correction="只有快照时，用相对强弱变化描述信号，实际数值只写在依据中。")
            elif mismatch := _evidence_mismatch(finding, by_id):
                check = check.model_copy(update={"supported": False, "correction": mismatch, "required_for_answer": True})
            elif user_clause and (conflict := daily_answer_conflict(
                    finding.text, user_clause, evidence, lead=len(checks) + 1 == (self.lead_finding or 1))):
                check = check.model_copy(update={"supported": False, "correction": conflict, "required_for_answer": True})
            checks.append(check)
            if check.supported and not set(finding.evidence_ids).isdisjoint(trend_refs):
                target_findings.append(len(checks))
        omissions = self.omissions
        calculation_gaps = [finding._calculation_gap or f"日线核算未完成。{finding._calculation_error}"
                            for finding in draft.findings if finding._calculation_error or finding._calculation_gap]
        limitations = list(dict.fromkeys([*self.limitations, *calculation_gaps]))[:6]
        if user_clause and not guidance and draft.status == "answered":
            visible = "\n".join(f.text for f, c in zip(draft.findings, checks, strict=True) if c.supported)
            gaps = missing_daily_answers(user_clause, visible, evidence)
            omissions = list(dict.fromkeys([*omissions, *gaps]))[:6]
        calculation_points = {p for item in draft.findings if item.calculation is not None for p in item.answer_points}
        if answer_points:
            covered = set(self.answered_points or ()) if any(check.supported for check in checks) else set()
            unavailable = set(self.blocked_points) if self.limitations else set()
            if daily_refs or calculation_points:
                grounded = {p for finding, check in zip(draft.findings, checks, strict=True)
                            if check.supported for p in finding.answer_points}
                covered -= (daily_refs.keys() | calculation_points) - grounded
                unavailable |= unverified
                gaps = [f"问项{point}未取得完整的逐日比较操作数。" for point in sorted(unverified)]
                limitations = list(dict.fromkeys([*limitations, *gaps]))
            missing_points = [f"尚未回答「{point}」。" for index, point in enumerate(answer_points, 1)
                              if index not in covered | unavailable]
            omissions = list(dict.fromkeys([*omissions, *missing_points]))[:6]
        if guidance and not any(f.claim_type == "guidance" and c.supported
                                for f, c in zip(draft.findings, checks, strict=True)):
            if eligible:
                omissions = list(dict.fromkeys(["结合所问对象的有效行情回答本项操作问题。", *omissions]))[:6]
            else:
                limitations = list(dict.fromkeys(["缺少目标标的可用于当前决策的行情，先核实最新交易日和价格，再评估是否调整仓位。", *limitations]))[:6]
        lead = self.lead_finding
        if trend_refs and not target_findings:
            required = "用所问对象自身的证据回答走势问题，说明现有资料能判断到什么程度。"
            omissions = list(dict.fromkeys([required, *omissions]))[:6]
        elif target_findings and lead not in target_findings:
            lead = next((index for index in target_findings if draft.findings[index - 1].claim_type == "continuation"),
                        target_findings[0])
        updated = {"checks": checks, "omissions": omissions, "limitations": limitations, "lead_finding": lead}
        if answer_points and (daily_refs or calculation_points):
            updated.update(answered_points=sorted(covered - unavailable), blocked_points=sorted(unavailable))
        reviewed = self.model_copy(update=updated)
        reviewed._daily_facts = daily_facts
        return reviewed

    def for_sector_summary(self, draft: AnalysisAnswer, evidence: list[dict[str, Any]], plan: AnalysisPlan) -> AnalysisAudit:
        """仅核对走势回顾约定的板块日线、同期基准和所需报道，已交付的内容按其适用范围归档。"""
        kinds = plan.read_kinds
        if (not plan.sector_trend_summary or plan.trend_continuation or plan.review_roles or not plan.sector_scope
                or not kinds <= {"sector", "sector_benchmark", "news"}):
            return self
        subjects = {read.focus.strip() for read in plan.reads if read.kind == "sector" and read.focus}
        boards = [row for row in evidence if row["kind"] == "sector" and row["subject"] in subjects]
        if not boards or {row["subject"] for row in boards} != subjects:
            return self
        required: list[tuple[str, set[str]]] = []
        for board in boards:
            name = board["facts"].get("name") or board["subject"]
            window = board["facts"].get("close_window") or {}
            if window.get("bars", 0) < max(2, plan.count or 0):
                return self
            required.append((f"说明{name}的区间走势。", {board["id"]}))
            for code in plan.benchmarks or ["000300.SH"]:
                refs = {row["id"] for row in evidence if row["kind"] == "sector_benchmark"
                        and row["subject"] == code and row["facts"]["board"] == name}
                required.append((f"给出{name}与 {code} 的同期强弱。", refs))
            if "news" in kinds:
                required.append((f"引用与{name}有关的同期报道。", {
                    row["id"] for row in evidence if row["kind"] == "sector_news" and row["subject"] == name
                }))
        if not all(refs for _, refs in required):
            return self
        used = {ref for finding, check in zip(draft.findings, self.checks, strict=True)
                if check.supported for ref in finding.evidence_ids}
        omitted = [item for item, refs in required if used.isdisjoint(refs)]
        if omitted:
            return self.model_copy(update={"omissions": list(dict.fromkeys([*omitted, *self.omissions]))[:6]})
        if self.needs_revision or draft.status != "answered":
            return self
        notes = list(dict.fromkeys([*self.scope_notes, *self.limitations]))[:4]
        return self.model_copy(update={"limitations": [], "scope_notes": notes})

    @property
    def needs_revision(self) -> bool:
        """必答结论和漏答进入修订，未通过的补充判断直接省略。"""
        return bool(self.omissions) or any(not check.supported and check.required_for_answer for check in self.checks)

    def retain_verified(self, original: AnalysisAnswer, revised: AnalysisAnswer, *, disputed: set[int]) -> AnalysisAnswer:
        """同一证据版本下，将漏掉的无异议旧条目交给新一轮独立核验。"""
        if revised.clarification:
            return revised
        findings = [item.model_dump() for item in revised.findings]
        adjacent = False
        for index, (item, check) in enumerate(zip(original.findings, self.checks, strict=True), 1):
            if (not check.supported or index in disputed
                    or DailyCalculation.references_previous(item.calculation) and not adjacent):
                adjacent = False
                continue
            row = item.model_dump()
            if row not in findings:
                findings.append(row)
            adjacent = findings[-1] == row
        if len(findings) == len(revised.findings):
            return revised
        return AnalysisAnswer.model_validate({**revised.model_dump(), "findings": findings})

    def approved(self, draft: AnalysisAnswer, *, answer_points: list[str] | None = None) -> AnalysisAnswer:
        """交付核验通过的内容，以核验后的实际缺口确定完成状态。"""
        supported = [(index, finding, check.required_for_answer)
                     for index, (finding, check) in enumerate(zip(draft.findings, self.checks, strict=True), 1)
                     if check.supported]
        supported.sort(key=lambda entry: (entry[0] != self.lead_finding, bool(answer_points) and not entry[2]))
        findings = []
        shown = set()
        for _, finding, _ in supported:
            if finding._resolved_calculation is not None:
                finding = finding.model_copy(update={"calculation": finding._resolved_calculation})
            if self._daily_facts and finding.answer_points and finding.answer_points[0] in self._daily_facts:
                points = [p for p in dict.fromkeys(finding.answer_points) if p not in shown]
                if not points:
                    continue
                shown.update(points)
                text = " ".join(self._daily_facts[p] for p in points)
                finding = finding.model_copy(update={"text": text, "answer_points": points})
            findings.append(finding)
        # 仅当后续实算已展示同一批证据的同一极值，才合并独立读数。保留全部已核验问项。
        for reading in list(findings):
            row = reading.calculation or {}
            metric, unit = row.get("metric"), row.get("unit")
            same_price_unit = metric in {"open", "high", "low", "close"} and unit in {"元", "元/股"}
            if (row.get("operation") != "read" or row.get("at") != "selected" or row.get("relative_to")
                    or (unit and not same_price_unit) or row.get("by", metric) != metric or reading.claim_type != "price"):
                continue
            for index, finding in enumerate(findings):
                calc = finding.calculation or {}
                if (calc.get("operation") not in {"change_pct", "difference", "ratio"} or calc.get("relative_to")
                        or finding.evidence_ids != reading.evidence_ids or calc.get("select") != row.get("select")
                        or calc.get("by", calc["metric"]) != row["metric"]
                        or (row.get("decimals") or 0) > (calc.get("decimals") or 0)):
                    continue
                points = sorted(set(reading.answer_points + finding.answer_points))
                findings[index] = finding.model_copy(update={"answer_points": points})
                findings.remove(reading)
                break
        limitations = [text.strip() for text in self.limitations if text.strip()]
        if any(not check.supported and check.required_for_answer and not finding._calculation_error
               for check, finding in zip(self.checks, draft.findings, strict=True)):
            limitations.append("部分结论未通过原始证据核对。")
        if self.omissions:
            remaining = [text for text in self.omissions if text.startswith("尚未回答「")] if answer_points else []
            limitations.extend(remaining or ["本项仍有交付内容未完成。"])
        if not findings and not limitations:
            limitations.append("现有资料无法支持本项结论。")
        status = ("partial" if limitations else "answered") if findings else "insufficient"
        answer = AnalysisAnswer(status=status, findings=findings, limitations=limitations)
        answer._unresolved_calculation = (not findings and bool(draft.findings)
                                          and all(row.calculation is not None for row in draft.findings))
        return answer


def _day(value: Any) -> date | None:
    """从约定的来源日期或北京时间戳中提取交易日。"""
    if isinstance(value, datetime):
        return value.astimezone(_CN_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            if len(value) > 10 and "-" in value[:10]:
                return _day(datetime.fromisoformat(value))
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def daily_close_count(clause: str) -> int | None:
    """提取原问题点名的最近收盘数，计算首日涨跌所需的前收另取。"""
    match = re.search(r"(?:最近|过去|此前|之前的?|以前的?|前|近)\s*([\d零一二两三四五六七八九十百]+)\s*"
                      r"(?:个|根|次|天)?\s*(?:(?:已收录|已确认|有效|交易日|日线|日[ＫK])的?\s*)*收盘", clause)
    if not match:
        return None
    return _count_value(match[1])


def daily_sum_intervals(clause: str) -> int | None:
    """同时比较首日收盘收益与逐日涨跌和时，逐日口径比首收口径多一个间隔。"""
    if not (re.search(r"(?:第一[天日]|首[天日])(?:的)?收盘", clause)
            and re.search(r"(?:每日|每天|逐日).{0,8}(?:相加|加起来|求和|算术和)", clause)):
        return None
    sizes = {_count_value(n) for n in re.findall(r"([\d零一二两三四五六七八九十百]+)\s*(?:个?交易日|天(?:每日|每天|逐日))", clause)}
    if len(sizes) == 1:
        count = sizes.pop()
        if 2 <= count < 500:
            return count
    return None


def daily_sample_count(clause: str) -> int | None:
    """明确根数、收盘样本或同窗回撤按样本取数，混合窗口和前收要求保留原口径。"""
    number = r"(?<!第)([\d零一二两三四五六七八九十百]+)\s*"
    sample = r"(?:[根天]日[ＫK线]|个收盘价?)"
    explicit = re.search(number + sample, clause) or re.search(r"(?:首末|首尾|第一个|第一天|首日)(?:的)?收盘", clause)
    if explicit and daily_sum_intervals(clause):
        return None
    if re.search(r"间隔|前收|每天.{0,4}均线|逐日.{0,4}均线", clause):
        return None
    periods = re.findall(number + r"日均线", clause)
    if (len(periods) == 1 and re.search(r"收盘价?(?:是否|有没有|有无)?(?:高过|高于|低于|超过|站上|跌破)", clause)
            and not re.search(r"上一个|上一日|昨天|昨日|连续|穿越|上穿|下穿|首次|前一天|累计|区间|回撤|收益|"
                              r"[\d零一二两三四五六七八九十百]+\s*(?:个?交易日|根|天|个收盘)", clause)):
        # 只核验末日均线和当日涨幅时，同一窗口已含前收，多取一天会改变均值。
        period = _count_value(periods[0])
        if 2 <= period <= 500:
            return period
    if not explicit and (not re.search(r"回撤|均线|收盘(?:价)?均值", clause)
                         or re.search(r"累计|收益|涨跌幅|涨幅|跌幅", clause)):
        return None
    sizes = re.findall(number + rf"(?:个?交易日|{sample})", clause)
    if len(sizes) != 1:
        return None
    count = _count_value(sizes[0])
    if explicit and count == 1:
        return None
    if "均线" in clause and {_count_value(n) for n in periods} != {count}:
        return None
    if not 2 <= count <= 500:
        raise ValueError("日线比较需要 2 至 500 个交易日的收盘记录")
    return count


def moving_average_periods(clause: str) -> list[int]:
    """只取原问明示的简单日均线周期，支持中文和数字写法。"""
    periods = re.findall(r"([\d零一二两三四五六七八九十百]{1,4})\s*日均?线", clause)
    periods.extend(re.findall(r"(?<![a-zA-Z])MA\s*(\d{1,3})(?!\d)", clause, re.I))
    return sorted({_count_value(word) for word in periods})


def _count_value(word: str) -> int:
    """解析已匹配的收盘天数或间隔数。"""
    word = word.replace("两", "二")
    if word.isdecimal():
        return int(word)
    total = digit = 0
    for token in word:
        if token in "十百":
            total += (digit or 1) * (10 if token == "十" else 100)
            digit = 0
        else:
            digit = int(token) if token.isdecimal() else "零一二三四五六七八九".index(token)
    return total + digit


def exclusive_close_date(clause: str, day: date) -> date | None:
    """针对完整日线判断指定交易日是否尚未收盘，区分含当日、盘前及盘后。"""
    match = re.search(r"(?:(?P<year>\d{4})[-年])?(?P<month>\d{1,2})[-月/](?P<day>\d{1,2})日?"
                      r"\s*(?:当天|当日)?\s*(?:收盘(?:以|之)?前|开盘(?:以|之)?前|开盘时|盘前|"
                      r"以前|之前|不含当[日天]|[（(]不含当[日天][）)])", clause)
    if match and not re.search(r"(?<!不)含(?:当[日天]|该日)", clause[match.end():match.end()+9]):
        return date(int(match["year"] or day.year), int(match["month"]), int(match["day"]))
    cutoff = requested_cutoff(clause, day)
    return cutoff.date() if cutoff and cutoff.time() < POSTCLOSE_START else None


def evidence_at_cutoff(item: dict[str, Any], cutoff: datetime) -> tuple[dict[str, Any] | None, str]:
    """按资料实际可见时间过滤，日级日期不能证明当天某一分钟已经可见。"""
    def visible(value: Any) -> bool:
        text = str(value or "")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return False
        if len(text) <= 10:
            return moment.date() < cutoff.date()
        return (moment if moment.tzinfo else moment.replace(tzinfo=_CN_TZ)) <= cutoff

    stamp = item.get("as_of")
    when = cutoff.strftime("%Y-%m-%d %H:%M")
    if item["kind"] == "news":
        rows = item["facts"].get("items") or []
        earlier = [row for row in rows if visible(row.get("publish_time")) and
                   (not row.get("available_at") or visible(row["available_at"]))]
        if not earlier or item.get("available_at") and not visible(item["available_at"]):
            return None, f"{item['subject']}未取得在 {when} 之前已发布的报道。"
        published = max(str(row["publish_time"]) for row in earlier)
        return {**item, "as_of": published, "facts": {**item["facts"], "items": earlier}}, (
            f"已剔除无法确认在 {when} 可见的报道。" if len(earlier) != len(rows) else "")
    known = item.get("available_at") or stamp
    if not visible(known) or not visible(stamp):
        return None, f"{item['subject']}资料标时 {known or '未知'}，无法确认在 {when} 已经可见。"
    if item["kind"] != "sector":
        return item, ""
    facts = dict(item["facts"])
    removed = False
    for key in ("top_gainers", "top_losers", "member_samples"):
        if key in facts:
            members = facts[key]
            facts[key] = [row for row in members if visible(row.get("as_of"))]
            removed |= len(members) != len(facts[key])
    if not visible(facts.get("member_as_of") or facts.get("member_quote_date")):
        for key in ("up_count", "down_count", "flat_count", "dated_member_count", "member_quote_date", "member_as_of"):
            removed |= facts.pop(key, None) is not None
    if removed:
        facts.pop("extreme_spread_pct_points", None)
    return {**item, "facts": facts}, (f"{item['subject']}成分资料未能全部核实在 {when} 可见。" if removed else "")


def _fields(row: dict[str, Any], names: str) -> dict[str, Any]:
    """只投影已审定的字段，限制外部文本长度。"""
    return {key: value if type(value) in (int, float, bool) else str(value)[:300]
            for key in names.split() if (value := row.get(key)) is not None}


def portfolio_valuation(rows: list[dict[str, Any]], total_asset: Any) -> tuple[float | None, float | None]:
    """核对全部持仓市值，并计算同一份快照中证券持仓市值占账户总资产的比例。"""
    values = [row.get("market_value") for row in rows]
    if any(type(value) not in (int, float) or not isfinite(value) or value <= 0 for value in values):
        return None, None
    total = sum(values)
    exposure = (round(100 * total / total_asset, 1)
                if type(total_asset) in (int, float) and isfinite(total_asset) and total_asset > 0 else None)
    return total, exposure


def _arguments(read: AnalysisRead, subject: str, *, target: date | None, today: date,
               start: date | None, period: str, count: int) -> dict[str, Any]:
    kind = read.kind
    if kind == "market":
        return {"trade_date": target.isoformat()} if target else {}
    if kind == "sector":
        args: dict[str, Any] = {"sector_name": subject, "dated": True}
        if subject:
            if target:
                args["trade_date"] = target.isoformat()
            if start:
                args["start_date"] = start.isoformat()
            if count != 20:
                args["daily_count"] = count
        return args
    if kind == "macro":
        return {"indicator": subject, "limit": 6}
    args = {"code": subject}
    if kind == "kline":
        requested = count
        if start or (target and target < today):
            # 日线每个自然日至多一根。从今天倒数到历史端点所需的上界即可覆盖原窗口。
            if period == "1d":
                requested = max(count, (today - start).days + 1) if start else count + (today - target).days
            else:
                requested = 500
        args.update(period=period, count=min(requested, 500))
    elif kind == "intraday":
        args["trade_date"] = target.isoformat() if target else ""
    elif kind == "news":
        args.update(page_size=read.count or 10, indexed_only=True)
    elif kind == "disclosure" and target is not None:
        args["as_of_date"] = target.isoformat()
    elif kind == "reports":
        args["institution_only"] = True
    return args


def _calendar_id(dates: list[str]) -> str:
    """用有序交易日序列核对跨来源行情的窗口是否完全相同。"""
    return sha256(",".join(dates).encode("ascii")).hexdigest()[:16]


def _kline(data: dict[str, Any], target: date | None, start: date | None, count: int, *,
           include_macd: bool = False, keep_daily_rows: bool = False,
           keep_close_series: bool = False) -> tuple[Any, dict[str, Any]]:
    indexed = [(i, day) for i, value in enumerate(data.get("dates") or [])
               if (day := _day(value)) is not None and (not target or day <= target)]
    indexed = [(i, day) for i, day in indexed if not start or day >= start]
    indexed = indexed if start else indexed[-count:]
    if not indexed:
        return None, {}
    rows = [{"date": day.isoformat(), **{key: data[key][i] for key in ("open", "high", "low", "close", "volume", "amount")
                                        if isinstance(data.get(key), list) and i < len(data[key]) and data[key][i] is not None}}
            for i, day in indexed]
    closes = [row.get("close") for row in rows]
    if any(type(value) not in (int, float) or not isfinite(value) or value <= 0 for value in closes):
        return None, {}
    anchors = {data["adjustment_dates"].get(row["date"]) for row in rows} if "adjustment_dates" in data else set()
    comparable_prices = len(rows) == 1 or not anchors or (len(anchors) == 1 and None not in anchors)
    comparable_closes = comparable_prices or bool(data.get("close_series_evidence_ref"))
    close_returns = [(right / left - 1) * 100 for left, right in zip(closes, closes[1:])] if comparable_closes else []
    window_change = (closes[-1] / closes[0] - 1) * 100
    facts = {
        "period": data.get("period"), "start": rows[0]["date"], "end": rows[-1]["date"], "bars": len(rows),
        "close_intervals": len(rows) - 1,
        "calendar_id": _calendar_id([row["date"] for row in rows]),
        "price_basis": data.get("adjust") or data.get("dividend_type") or data.get("adj_type"),
        "first_close": closes[0], "last_close": closes[-1],
        "close_change_pct": round(window_change, 4) if close_returns else None,
        "close_return_population_std_pct": round(pstdev(close_returns), 4) if len(close_returns) >= 2 else None,
        "highest": max((row["high"] for row in rows if "high" in row), default=None) if comparable_prices else None,
        "lowest": min((row["low"] for row in rows if "low" in row), default=None) if comparable_prices else None,
        "last_bars": rows if keep_daily_rows else rows[-12:],
    }
    if not comparable_prices:
        facts["price_comparison_note"] = ("收盘序列已由同一份记录核对，跨日高低价缺共同复权基准" if comparable_closes
                                           else "各日库内价格可查，跨日比较缺共同复权基准")
    partial = {_day(value) for value in data.get("partial_dates") or []}
    if data.get("adjustment_date"):
        facts["adjustment_date"] = data["adjustment_date"]
        facts["adjustment_note"] = ("adjustment_date 表示复权基准日。仅凭这个日期无法确定除权事件日期或影响。"
                                    "历史窗口之后的除权事件也可能改变按当前基准计算的前复权价格。")
    coverage = {end: v for end, v in (data.get("period_coverage") or {}).items()
                if v.get("missing") and (not start or start <= _day(end)) and (not target or _day(end) <= target)}
    if coverage:
        facts["period_coverage"] = coverage
    if partial:
        facts["partial_dates"] = sorted(str(d) for d in partial if d and (not start or start <= d) and (not target or d <= target))
    closed = not coverage and not facts.get("partial_dates")
    if (data.get("period") == "1d" and closed and close_returns
            and all(a["date"] < b["date"] for a, b in zip(rows, rows[1:]))):
        # 所有研究角色、主答和末审共用同一收盘口径。全窗极差没有先后顺序，不能充当回撤。
        peak = peak_at_loss = trough = rows[0]
        loss = 0.0
        for row in rows[1:]:
            if row["close"] > peak["close"]:
                peak = row
            decline = 1 - row["close"] / peak["close"]
            if decline > loss:
                loss, peak_at_loss, trough = decline, peak, row
        facts["max_close_drawdown"] = {"pct": round(loss * 100, 4), "peak": _fields(peak_at_loss, "date close"),
                                       "trough": _fields(trough, "date close")}
        facts["close_range"] = {"highest": _fields(peak, "date close"),
                                "lowest": _fields(min(rows, key=lambda row: row["close"]), "date close")}
        facts["close_return_sum_pct"] = round(sum(close_returns), 4)
        facts["last_close_change_pct"] = round(close_returns[-1], 4)
        facts["window_mean_close"] = round(fmean(closes), 6)
    if keep_close_series and data.get("period") == "1d" and closed and close_returns:
        facts["daily_closes"] = [_fields(row, "date close") for row in rows]
        facts["previous_close"] = closes[-2]
        facts["last_close_change_display_pct"] = round(close_returns[-1], 2)
        facts["close_change_display_pct"] = round(window_change, 2)
        facts["rising_sessions"] = sum(change > 0 for change in close_returns)
        facts["falling_sessions"] = sum(change < 0 for change in close_returns)
    if closed and all(
        type(row.get("volume")) in (int, float) and isfinite(row["volume"]) and row["volume"] >= 0 for row in rows
    ):
        smallest = min(rows, key=lambda row: row["volume"])
        largest = max(rows, key=lambda row: row["volume"])
        facts["volume_range"] = {"min": smallest["volume"], "min_date": smallest["date"],
                                 "max": largest["volume"], "max_date": largest["date"]}
    if data.get("volume_unit") in {"手", "股"}:
        facts["volume_unit"] = data["volume_unit"]
    elif (not data.get("volume_unit") and data.get("source") == "mysql" and data.get("data_source") == "tdx"
          and public_stock_supported(str(data.get("code") or ""))):
        facts["volume_unit"] = "手"
    if include_macd:
        dates = [row["date"] for row in rows]
        if (len(rows) >= 34 and all(a < b for a, b in zip(dates, dates[1:]))
                and closed and comparable_closes):
            from numpy import asarray
            from client.domain.strategies.indicators import macd

            dif, dea, histogram = macd(asarray(closes, dtype=float))
            facts["macd"] = {key: round(float(values[-1]), 4)
                             for key, values in (("dif", dif), ("dea", dea), ("histogram", histogram))}
    return rows[-1]["date"], facts


def daily_close_supplement_window(raw: dict[str, Any], code: str, *, period: str, count: int,
                                  now: datetime, target: date | None = None,
                                  start: date | None = None) -> tuple[str, ...]:
    """仅当本地缺少所需的最新收盘时，确定同一标的应补查的交易日窗口。"""
    if period != "1d" or (raw.get("error") and raw.get("reason_code") != "kline_unavailable"):
        return ()
    local = now.astimezone(_CN_TZ)
    today = local.date()
    index = code in dict(INDEX_CODES)
    if index and (target not in (None, today) or local.time() < POSTCLOSE_START):
        return ()
    if not index and not public_stock_supported(code):
        return ()
    data = raw.get("data") or {}
    if not isinstance(data, dict) or (data and (data.get("code") != code or data.get("period") != period)):
        return ()
    if not index and not raw.get("error") and not (data and (raw.get("freshness") or {}).get("status") == "stale"):
        return ()
    try:
        latest = today if index else closed_trade_window(today, 1, now=now)[-1]
        if target not in (None, today, latest):
            return ()
        if latest not in {_day(day) for day in data.get("partial_dates") or []} and any(
            _day(day) == latest and type(close) in (int, float) and isfinite(close) and close > 0
            for day, close in zip(data.get("dates") or [], data.get("close") or [])
        ):
            return ()
        days = closed_trade_window(today, count, now=now, start=start)
    except ValueError:
        return ()
    return tuple(day.isoformat() for day in days) if days and days[-1] == latest and len(days) <= 500 else ()


async def read_daily_close_supplement(code: str, days: tuple[str, ...], read: _Read) -> tuple[dict[str, Any] | None, str]:
    """核对公开读取的标的、复权口径和整段交易日，保留未覆盖时的实际日期。"""
    index_name = dict(INDEX_CODES).get(code)
    if not index_name:
        raise ValueError("公开基准日线只接受已登记的指数")
    result = await read("get_public_daily_closes", {"code": code, "start_date": days[0], "end_date": days[-1]})
    row = result.get("data") or {}
    same_series = (not result.get("error") and isinstance(row, dict) and row.get("code") == code
                   and row.get("source") == "腾讯财经" and row.get("period") == "1d"
                   and row.get("dividend_type") == "原始点位或价格")
    if (same_series and not row.get("partial_dates") and row.get("dates") == list(days)
            and isinstance(closes := row.get("close"), list) and len(closes) == len(days)
            and all(type(price) in (int, float) and isfinite(price) and price > 0 for price in closes)):
        return result, ""
    returned = row.get("dates") if same_series else None
    end = _day(returned[-1]) if isinstance(returned, list) and returned else None
    detail = f"（实际截至 {end}）" if end else ""
    return None, (f"{index_name or code} 本地缺少 {days[-1]} 的有效收盘，"
                  f"腾讯财经补查未取得同区间的完整收盘记录{detail}。")


def daily_close_source_note(items: list[dict[str, Any]]) -> str:
    """为实际采用的日线注明来源和覆盖日期。"""
    clauses = []
    for item in items:
        facts = item["facts"]
        if item["kind"] != "kline" or facts.get("period") != "1d":
            continue
        code, source = item["subject"], item["source"]
        start, end = facts["start"], facts["end"]
        if facts.get("public_close_supplement"):
            window = end if start == end else f"{start} 至 {end}"
            name = dict(INDEX_CODES).get(code)
            clauses.append(f"{name}收盘取自{source}（{window}）" if name else
                           f"{code} 日 K 来自{source}（前复权，{window}）")
        elif public_stock_supported(code) and source in _STOCK_DAILY_SOURCE_LABELS:
            clauses.append(f"{code} 日 K 来自 {_STOCK_DAILY_SOURCE_LABELS[source]}，截至 {end}")
    if clauses:
        for item in items:
            if item["kind"] == "quote" and item["source"] == "qmt_shared" and public_stock_supported(item["subject"]):
                if stamp := quote_timestamp(item["as_of"]):
                    clauses.append(f"{item['subject']} 报价取自 QMT（{stamp.astimezone(_CN_TZ):%Y-%m-%d %H:%M:%S}）")
    return "。".join(dict.fromkeys(clauses)) + "。" if clauses else ""


def stock_close_draft_evidence(item: dict[str, Any]) -> dict[str, Any]:
    """给近期走势首稿提供同一窗口的已计算事实。"""
    facts = item["facts"]
    summary = _fields(facts, "period start end bars price_basis first_close last_close previous_close "
                      "last_close_change_pct close_change_pct last_close_change_display_pct close_change_display_pct "
                      "rising_sessions falling_sessions "
                      "highest lowest close_return_population_std_pct volume_unit adjustment_date adjustment_note "
                      "price_comparison_note period_coverage partial_dates")
    summary["close_range"] = facts["close_range"]
    summary["last_bars"] = facts["last_bars"][-2:]
    return {**item, "facts": summary}


def stock_close_chart(item: dict[str, Any]) -> dict[str, Any]:
    """将复核采用的完整收盘窗口转换为现有聊天折线图数据。"""
    facts = item["facts"]
    points = facts["daily_closes"]
    return {"type": "line", "unit": "元", "title": f"{item['subject']} 日收盘走势", "date": facts["end"],
            "basis": f"前复权收盘价 · {_STOCK_DAILY_SOURCE_LABELS[item['source']]}",
            "labels": [point["date"] for point in points],
            "series": [{"name": "收盘价", "values": [point["close"] for point in points]}]}


def _closed_sector_bars(data: dict[str, Any]) -> list[dict[str, Any]]:
    """读取板块日线中的已收盘记录。"""
    bars = data.get("daily") or []
    return bars[:-1] if data.get("daily_includes_open_session") else bars


def _close_days(data: dict[str, Any]) -> set[str]:
    """只把有有效收盘价的交易日计入覆盖。"""
    return {row["date"] for row in _closed_sector_bars(data)
            if isinstance(row.get("date"), str) and type(row.get("close")) in (int, float)
            and isfinite(row["close"]) and row["close"] > 0}


async def _recover_sector_history(
    raw: dict[str, Any], read: _Read, *, end: date, start: date | None, count: int, minimum: int,
    expected: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """已核实的概念板块日线不足时，补查一次更完整的收盘序列。"""
    identity = raw.get("concept_identity")
    current = raw.get("data") or {}
    current_days = _close_days(current)
    needed = set(expected) if expected is not None else None
    covered = needed <= current_days if needed is not None else len(current_days) >= minimum
    if not identity or covered:
        return raw
    start_date = start.isoformat() if start else ""
    end_date = end.isoformat()
    if expected:
        start_date, end_date = expected[0], expected[-1]
        count = min(len(expected), 500)
    recovered = await read("fetch_concept_history", {
        "code": identity["code"], "board_name": identity["name"],
        "start_date": start_date, "end_date": end_date, "count": count,
    })
    history = recovered.get("data") or {}
    new_days = _close_days(history)
    if needed is not None:
        old_hit, new_hit = needed & current_days, needed & new_days
        if (len(new_hit), max(new_hit, default="")) <= (len(old_hit), max(old_hit, default="")):
            return raw
    elif len(new_days) <= len(current_days):
        return raw
    current_day = _day(current.get("as_of") or raw.get("as_of"))
    recovered_day = _day(history.get("as_of") or recovered.get("as_of"))
    if not current or (current_day and recovered_day and recovered_day > current_day):
        return {**recovered, "matched_focus": raw["matched_focus"], "concept_identity": identity}
    updated = {**current, "daily": history["daily"], "daily_includes_open_session": False,
               "history_read_via": history["history_read_via"]}
    updated.pop("daily_gap", None)
    updated.pop("daily_reason", None)
    return {**raw, "data": updated}


def _evidence(kind: str, subject: str, raw: dict[str, Any], *, target: date | None,
              start: date | None, today: date, count: int, include_macd: bool = False,
              keep_daily_rows: bool = False, keep_close_series: bool = False) -> tuple[dict[str, Any] | None, str]:
    """把不同数据源折叠为带来源和交易日的证据，拒绝范围外的数据。"""
    if raw.get("error"):
        if kind == "sector" and raw.get("reason_code") == "sector_not_found":
            return None, "当前行情源未收录该名称"
        return None, str(raw["error"])[:160]
    from client.tools.query_freshness import freshness_note
    data = raw.get("data")
    row = data if isinstance(data, dict) else {}
    freshness = raw.get("freshness") or {}
    if freshness.get("status") in {"stale", "unverified", "partial"}:
        historical = target is not None and target < today
        archive = historical and kind in {"kline", "news", "reports"}
        if historical and kind == "quote" and freshness["status"] == "stale":
            # 隔日的收盘快照仍能核对那天的价格。明确时刻的可见性另由 evidence_at_cutoff 验证。
            stamp = quote_timestamp(row.get("as_of"))
            archive = bool(stamp and stamp.date() == target and stamp.time() >= POSTCLOSE_START
                           and _day(row.get("trade_date")) == target and quote_timestamp(freshness.get("as_of")) == stamp)
        if not archive:
            return None, freshness_note(freshness)
    source = row.get("source") or raw.get("source") or row.get("data_source") or _TOOLS[kind][1]
    if kind == "kline" and row.get("data_source") and row["data_source"] != source:
        source = f"{source}/{row['data_source']}"
    as_of = row.get("as_of") or raw.get("as_of")
    if kind in {"quote", "kline", "intraday"} and normalize_stock_code(str(row.get("code") or "")) != subject:
        return None, "返回的证券与请求不一致" if row else "没有可用记录"
    if kind == "quote":
        if row.get("status") == VERIFIED_CLOSE and freshness.get("status") == "session_snapshot":
            as_of = row.get("trade_date")
            facts: Any = _fields(row, "last_price status instrument_kind")
        else:
            facts = _fields(row, _FIELDS[kind]) if row.get("last_price") else {}
    elif kind == "kline":
        as_of, facts = _kline(row, target, start, count,
                              include_macd=include_macd and freshness.get("status") != "reference",
                              keep_daily_rows=keep_daily_rows, keep_close_series=keep_close_series)
    elif kind == "intraday":
        prices, times = row.get("prices"), row.get("times")
        as_of = row.get("trade_date") or row.get("date")
        facts = {}
        if isinstance(prices, list) and isinstance(times, list) and len(prices) == len(times) and prices:
            metrics = intraday_metrics(row)
            if metrics.get("close") is not None:
                # 路径标签来自启发式规则；综合分析只使用可核对的实测时点和数值。
                metrics.pop("path", None)
                if any(code == subject for code, _ in INDEX_CODES):
                    # 指数点位与成份股合计成交额、成交量的商没有相同计量单位。
                    for field in ("vwap", "close_vs_vwap"):
                        metrics.pop(field, None)
                facts = {**metrics, "first_minute": times[0], "last_minute": times[-1]}
    elif kind == "market":
        overview = market_overview_for_agent(row.get("overview") or {})
        snapshot = overview.get("dated") or overview
        if snapshot.get("date_basis") == "snapshot_saved":
            return None, "大盘快照只有保存日期，无法核实行情交易日"
        as_of = snapshot.get("as_of")
        source = overview.get("source") or source
        facts = {"indices": snapshot.get("indices"), "breadth": snapshot.get("breadth"),
                 "date_basis": snapshot.get("date_basis")}
        facts.update(_fields(snapshot, "sh_sz_amount_cny breadth_basis amount_basis"))
        facts.update(_fields(overview, "sample_version sample_warning"))
        if counts := stock_breadth_counts(snapshot.get("breadth") or {}):
            facts["stock_counts"] = dict(zip(("up", "down", "flat"), counts, strict=True))
            facts["stock_rising_pct"] = round(counts[0] / sum(counts) * 100, 4)
            facts["stock_falling_pct"] = round(counts[1] / sum(counts) * 100, 4)
            if counts[0]:
                facts["stock_down_to_up_ratio"] = round(counts[1] / counts[0], 6)
            if counts[1]:
                facts["stock_up_to_down_ratio"] = round(counts[0] / counts[1], 6)
        limits = row.get("limit_up_down") or {}
        if limit_counts := same_day_limit_counts(as_of, limits):
            facts["limit_counts"] = limit_counts
            if limits.get("trade_date_warning"):
                facts["limit_trade_date_warning"] = limits["trade_date_warning"]
        elif limits:
            facts["limit_trade_date_warning"] = "涨跌停榜缺少同日可核对的家数，未合并统计。"
        if not (facts["indices"] or facts["breadth"] or facts.get("sh_sz_amount_cny") or facts.get("limit_counts")):
            if facts.get("sample_warning"):
                return None, facts["sample_warning"]
            facts = {}
    elif kind == "sector":
        if subject:
            matched = raw.get("matched_focus") == subject or (
                isinstance(row.get("name"), str) and sector_name_key(row["name"]) == sector_name_key(subject)
            )
            facts = _fields(row, _FIELDS[kind]) if matched else {}
            if facts:
                for field in ("top_gainers", "top_losers", "member_samples"):
                    if isinstance(members := row.get(field), list):
                        facts[field] = [_fields(member, "code name price change_pct as_of")
                                        for member in members[:5] if isinstance(member, dict)]
                gains, losses = facts.get("top_gainers") or [], facts.get("top_losers") or []
                if gains and losses:
                    values = [Decimal(str(value)) for member in [*gains, *losses]
                              if type(value := member.get("change_pct")) in (int, float) and isfinite(value)]
                    if values:
                        facts["extreme_spread_pct_points"] = float(max(values) - min(values))
                if closed := _closed_sector_bars(row):
                    facts["daily_bars"] = len(closed)
                    facts["recent_daily"] = [dict(bar) for bar in closed[-12:]]
                    if len(closed) >= 2:
                        facts["close_window"] = {
                            "basis": "收盘日线", "source": row.get("history_read_via") or source,
                            "start": closed[0]["date"], "end": closed[-1]["date"], "bars": len(closed),
                            "calendar_id": _calendar_id([bar["date"] for bar in closed]),
                            "first_close": closed[0]["close"], "last_close": closed[-1]["close"],
                            "return_intervals": len(closed) - 1,
                            "change_pct": round((closed[-1]["close"] / closed[0]["close"] - 1) * 100, 4),
                        }
                        if len(closed) <= len(facts["recent_daily"]):
                            # 起点的日涨跌使用区间外的前收，仍可单独核对当日表现。
                            start_change = facts["recent_daily"][0].pop("change_pct", None)
                            if start_change is not None:
                                facts["close_window"]["start_day_change_from_previous_close_pct"] = start_change
        else:
            facts = {"strong": [_fields(item, _FIELDS[kind]) for item in data[:6]],
                     "weak": [_fields(item, _FIELDS[kind]) for item in data[-6:]]} if isinstance(data, list) and data else {}
    elif kind == "macro":
        if target and target < today:
            return None, "来源未提供可核对的历史发布版本"
        items = []
        for item in data or []:
            if not isinstance(item, dict) or (subject and item.get("indicator") != subject):
                continue
            period = str(item.get("period") or "")
            day = _day(period + "-01" if len(period) == 7 else period)
            if day and day <= today and (not start or day >= start):
                items.append((period, _fields(item, _FIELDS[kind])))
        if not items:
            return None, "没有可核对统计期的宏观记录"
        return {"kind": kind, "subject": subject or _TOOLS[kind][1], "source": str(source),
                "as_of": max(period for period, _ in items), "facts": {"items": [item for _, item in items[:8]]},
                **({"freshness": freshness} if freshness else {})}, ""
    else:
        items = row.get("items") if kind in {"news", "disclosure"} else data
        field = {"news": "publish_time", "disclosure": "date", "financial": "report_date",
                 "reports": "report_date"}[kind]
        earliest = start or (target if kind == "news" else None)
        dated = [(stamp, item) for item in (items or []) if isinstance(item, dict)
                 and (stamp := _day(item.get(field))) is not None and stamp <= (target or today)
                 and (not earliest or stamp >= earliest)
                 and (kind not in {"financial", "reports"} or item.get("stock_code") == subject)
                 and (kind != "reports" or item.get("broker") != "一致预期")]
        if target and target < today and kind == "financial":
            dated = [(stamp, item) for stamp, item in dated if item.get("url")
                     and (published := _day(item.get("published_at"))) and published <= target
                     and (version := _day(item.get("data_version"))) and version <= target]
            if not dated:
                return None, "来源未提供可核对的历史发布版本"
        as_of = max((stamp for stamp, _ in dated), default=None)
        facts = {"items": [_fields(item, _FIELDS[kind]) for _, item in dated[:8]]} if dated else {}
    observed_day = _day(as_of)
    if not facts:
        return None, "没有可用记录"
    if not observed_day:
        return None, "来源未提供可核对的日期"
    exact = kind in {"quote", "intraday", "market", "sector"} or (kind == "kline" and not start)
    if observed_day > today or (target and exact and observed_day != target):
        return None, f"实际数据日期为 {observed_day}，超出请求范围"
    return {"kind": kind, "subject": subject or _TOOLS[kind][1], "source": str(source),
            "as_of": as_of if isinstance(as_of, str) and len(as_of) > 10 else observed_day.isoformat(), "facts": facts,
            **({"available_at": available} if (available := row.get("available_at") or raw.get("available_at")) else {}),
            **({"freshness": freshness} if freshness else {})}, ""


def _minute_prices(data: dict[str, Any]) -> dict[int, float]:
    """将有效的分时价格按交易所分钟索引，遇到重复时点则不计算相关性。"""
    prices: dict[int, float] = {}
    for stamp, value in zip(data["times"], data["prices"], strict=True):
        text = str(stamp).replace(":", "")
        if len(text) != 4 or not text.isascii() or not text.isdecimal():
            continue
        hour, minute = int(text[:2]), int(text[2:])
        if hour >= 24 or minute >= 60 or type(value) not in (int, float) or not isfinite(value) or value <= 0:
            continue
        key = hour * 60 + minute
        if key in prices:
            return {}
        prices[key] = value
    return prices


def _aligned_intraday(series: dict[str, tuple[dict[str, Any], dict[int, float]]],
                      benchmarks: list[str]) -> list[dict[str, Any]]:
    """比较同日共同分钟收益，排除午间休市和缺失分钟之间的跳跃。"""
    result = []
    for left, right in combinations(series, 2):
        if len(series) > 2 and left not in benchmarks and right not in benchmarks:
            continue
        left_item, left_prices = series[left]
        right_item, right_prices = series[right]
        if left_item["as_of"][:10] != right_item["as_of"][:10]:
            continue
        left_intervals = {minute for minute in left_prices if minute - 1 in left_prices}
        right_intervals = {minute for minute in right_prices if minute - 1 in right_prices}
        ends = sorted(left_intervals & right_intervals)
        if len(ends) < 3:
            continue
        left_returns = [left_prices[m] / left_prices[m - 1] - 1 for m in ends]
        right_returns = [right_prices[m] / right_prices[m - 1] - 1 for m in ends]
        try:
            coefficient = correlation(left_returns, right_returns)
        except StatisticsError:
            continue
        result.append({
            "kind": "intraday_alignment", "subject": f"{left} 与 {right} 分时对照",
            "source": "分时行情 · 宿主计算", "as_of": left_item["as_of"][:10],
            "facts": {
                "left": left, "right": right, "paired_minute_returns": len(ends),
                "left_price_samples": len(left_prices), "right_price_samples": len(right_prices),
                "left_eligible_returns": len(left_intervals), "right_eligible_returns": len(right_intervals),
                "all_eligible_returns_paired": left_intervals == right_intervals,
                "method": "各自仅计算相邻一分钟的价格收益，午休和缺失分钟不连算，再按起止分钟配对。",
                "pearson_return_correlation": round(coefficient, 4),
            },
        })
    return result


def _public_board(board: dict[str, Any]) -> bool:
    """只有已核实代码与标准名称的行情来源可以发起板块公网查询。"""
    return bool(board["source"] in {"eastmoney", "qmt_shared"} and board["facts"].get("code") and board["facts"].get("name"))


def _member_sample(facts: dict[str, Any]) -> dict[str, str]:
    """从区间末日已核实的报价选择最多四个候选，优先覆盖涨跌两端。"""
    end = (facts.get("close_window") or {}).get("end")
    if not end or facts.get("member_quote_date") != end:
        return {}
    result = {}
    groups = [facts.get(key) or [] for key in ("top_gainers", "top_losers", "member_samples")]
    for i in range(4):
        for group in groups:
            if i >= len(group):
                continue
            member = group[i]
            code = normalize_stock_code(str(member.get("code") or ""))
            if code and _day(member.get("as_of")) == date.fromisoformat(end):
                result[code] = str(member.get("name") or code)
                if len(result) == 4:
                    return result
    return result


async def _sector_comparison(
    board: dict[str, Any], kind: str, code: str, name: str, read: _Read, *, today: date, allow_public_lookup: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """读取同一交易日历的完整日线，按同区间首末收盘计算对照。"""
    window = board["facts"]["close_window"]
    start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])

    def aligned(raw: dict[str, Any]) -> dict[str, Any]:
        row = raw.get("data") or {}
        if raw.get("error") or row.get("code") != code or row.get("period") != "1d":
            return {}
        _, facts = _kline(row, end, start, window["bars"])
        return facts if facts.get("calendar_id") == window["calendar_id"] else {}

    count = min(500, window["bars"] + (today - end).days)
    raw = await read_facts("kline", code, read, count=count, start=start, end=end)
    facts = aligned(raw)
    if not facts and allow_public_lookup and code in dict(INDEX_CODES):
        raw = await read("get_public_daily_closes", {"code": code, "start_date": window["start"], "end_date": window["end"]})
        facts = aligned(raw)
    if not facts:
        reason = raw.get("error") or "交易日未完整对齐"
        return [], [f"{board['subject']}与{name}在 {start} 至 {end} 的收盘对照未取得，{reason}。"]
    data = raw["data"]
    source = "/".join(str(value) for value in (data.get("source"), data.get("data_source")) if value)
    change = facts["close_change_pct"]
    comparison = {"board": board["facts"].get("name") or board["subject"], "code": code, "name": name,
                  "start": window["start"], "end": window["end"], "bars": window["bars"],
                  "first_close": facts["first_close"], "last_close": facts["last_close"],
                  "price_basis": facts["price_basis"], "change_pct": change, "sector_change_pct": window["change_pct"]}
    recent = facts["last_bars"]
    comparison["recent_closes"] = [{"date": row["date"], "close": row["close"]} for row in recent]
    comparison["last_day_change_pct"] = round((recent[-1]["close"] / recent[-2]["close"] - 1) * 100, 4)
    if kind == "sector_benchmark":
        comparison["excess_pct_points"] = round(
            (window["last_close"] / window["first_close"] - facts["last_close"] / facts["first_close"]) * 100, 4)
    else:
        comparison.update(membership_as_of=window["end"], scope="期末成分报价中的个股样本，仅说明该股区间表现")
    return [{"kind": kind, "subject": code, "as_of": window["end"], "source": source or "历史 K 线",
             "facts": comparison}], []


async def _collect_member_examples(
    board: dict[str, Any], read: _Read, *, today: date, count: int, allow_public_lookup: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """例证可以由同一份期末名单内其他有完整日线的成员补足。"""
    candidates = iter(_member_sample(board["facts"]).items())
    examples: list[dict[str, Any]] = []
    gaps: list[str] = []
    while len(examples) < count:
        batch = list(islice(candidates, count - len(examples)))
        if not batch:
            break
        for items, missing in await asyncio.gather(*(
            _sector_comparison(board, "sector_member_sample", code, name, read, today=today,
                               allow_public_lookup=allow_public_lookup) for code, name in batch
        )):
            examples.extend(items)
            gaps.extend(missing)
    if len(examples) < count:
        reason = gaps[-1] if gaps else "区间末日的已核实名单没有其他可用样本。"
        return examples, [f"{board['subject']}的同期成分样本取得 {len(examples)} 个，目标 {count} 个。{reason}"]
    return examples, []


async def _latest_financial(
    code: str, read: _Read, *, day: date,
) -> tuple[dict[str, Any], dict[str, str], str]:
    """用巨潮已披露报告期核对本地指标，必要时只读该期 QMT 原始报表。"""
    raw = await read_facts("financial", code, read)
    items = raw.get("data") or []
    if not items:
        return raw, {}, str(raw.get("error") or "未核对到已披露报告及对应财务原值。")
    row = items[0]
    return raw, {"report_period": row["report_date"], "date": row["published_at"], "url": row["url"]}, ""



async def _collect_rotation(read: _Read, arguments: dict[str, Any], today: date) -> tuple[list[dict[str, Any]], list[str]]:
    """用板块轮动 Action 读取证据，并核对比较对象使用同一个交易日。"""
    target = _day(arguments.get("trade_date"))
    if target and target > today:
        return [], ["请求的轮动交易日尚未到达。"]
    tool, label = _TOOLS["sector_rotation"]
    intraday = arguments.get("mode") == "intraday"
    raw = await read(tool, {**arguments, "profile": "brief" if intraday else "analysis"})
    data = raw.get("data")
    if raw.get("error") or not isinstance(data, dict):
        return [], [f"{label}读取失败：{raw.get('error') or '未取得归档'}。"]
    if (freshness := raw.get("freshness") or {}).get("status") in {"stale", "unverified", "partial"}:
        from client.tools.query_freshness import freshness_note
        return [], [f"{label}：{freshness_note(freshness)}"]
    actual = _day(data.get("trade_date"))
    if actual is None or actual > today or (target and target != actual):
        return [], [data.get("reason") or "未取得所要求交易日的板块轮动归档。"]

    items: list[dict[str, Any]] = []
    missing = []
    for gap in data.get("unresolved", []):
        names = [f"{item['name']}（{'行业' if item['group'] == 'industry' else '重点概念'}）" for item in gap["candidates"]]
        candidates = f"，候选 {'、'.join(names)}" if names else ""
        missing.append(f"「{gap['input']}」{gap['reason']}{candidates}。")
    groups = data.get("groups") or {data["group"]: data}
    for group, scope in groups.items():
        name = {"industry": "行业板块", "concept": "重点概念"}.get(group, "所选板块")
        if scope.get("status") == "unavailable" or scope.get("trade_date") != str(actual):
            if not data.get("unresolved"):
                reason = scope.get("reason") or "没有同日归档"
                missing.append(f"{actual} {name}：{reason}。")
            continue
        keys = ("trade_date", "group", "mode", "slot", "window", "metric", "direction", "signal", "status", "known_at", "version", "published_at",
                "fund_version", "fund_observed_at", "retrospective", "benchmark", "coverage", "sources", "matched_count", "returned_count")
        facts = {key: scope[key] for key in keys if key in scope}
        if scope.get("trajectory"):
            facts["trajectory"] = scope["trajectory"]
        source = f"QTrader 板块轮动{'盘中观察' if intraday else '日终归档'} · {name}"
        if intraday and scope.get("reason"):
            missing.append(f"{actual} {name} {scope.get('slot')}：{scope['reason']}。")
        rows = scope.get("rows") or []
        if not rows and not (intraday and arguments.get("board_names")):
            rows = [{"name": name}]
        for row in rows:
            items.append({"kind": "sector_rotation", "subject": row["name"], "source": source,
                          "as_of": scope["as_of"], "facts": {**facts, **row}})
    return items, missing


def rotation_link(value: Any, label: str) -> str:
    """只显示宿主验证过的板块轮动站内归档链接。"""
    if (not isinstance(value, str) or not value.startswith("/sector-rotation?")
            or re.search(r"[\x00-\x20<>\\]", value)):
        return ""
    return f"[{label}](<{value}>)"


def review_link(value: Any) -> str:
    """只为核验过的 ISO 交易日生成站内复盘链接。"""
    day = _day(value)
    return f"[盘后复盘 · {day}](</review?date={day}>)" if day and str(day) == value else ""


def _shared_review_rotation(review: dict[str, Any], rotation: dict[str, Any]) -> set[str]:
    """识别两项取证中日期和名称完全重叠的普通收盘窗口。"""
    names = set(rotation.get("board_names") or [])
    if (rotation.get("mode") == "intraday" or not names or not names <= set(review.get("board_names") or []) or "rotation" not in review.get("sections", [])
            or not review.get("trade_date") or review["trade_date"] != rotation.get("trade_date")
            or review.get("known_at", "") != rotation.get("known_at", "") or rotation.get("window") not in {1, 5}
            or rotation.get("metric", "return") != "return" or rotation.get("direction", "up") != "up"
            or any(rotation.get(field) for field in ("version", "fund_version", "signal", "board_id"))):
        return set()
    return names


def _review_has_rotation(items: list[dict[str, Any]], names: set[str], rotation: dict[str, Any]) -> bool:
    """直接复用确实拿到同对象、同窗口价资事实的复盘证据。"""
    from client.services.market_concepts import sector_name_key

    matched = {
        sector_name_key(item["subject"]).removesuffix("概念")
        for item in items if item["kind"] == "sector_rotation"
        and rotation.get("group", "all") in {"all", item["facts"]["group"]}
        and any(row["sessions"] == rotation["window"] and (
            row.get("return_pct") is not None and row.get("net_inflow_cny") is not None
        ) for row in item["facts"]["windows"])
    }
    return {sector_name_key(name).removesuffix("概念") for name in names} <= matched


async def _collect_post_market_review(
    read: _Read, arguments: dict[str, Any], today: date,
) -> tuple[list[dict[str, Any]], list[str]]:
    """将公开复盘分为可独立引用的来源事实，保持目标日与出稿状态。"""
    tool, label = _TOOLS["post_market_review"]
    raw = await read(tool, arguments)
    result = raw.get("data")
    if raw.get("error") or not isinstance(result, dict):
        return [], [f"{label}：{raw.get('error') or '证据不可用'}。"]
    if (freshness := raw.get("freshness") or {}).get("status") in {"stale", "unverified", "partial"}:
        from client.tools.query_freshness import freshness_note
        return [], [f"{label}：{freshness_note(freshness)}"]
    actual = _day(result.get("trade_date"))
    report = result.get("report")
    if (actual is None or actual > today or (arguments.get("trade_date") and str(actual) != arguments["trade_date"])
            or not isinstance(report, dict) or report.get("trade_date") != str(actual)):
        return [], [result.get("reason") or "未取得指定交易日的公开复盘证据。"]
    kinds = report["sections"]
    items: list[dict[str, Any]] = []
    common = {"trade_date": str(actual), "review_status": result["status"], "known_at": report.get("known_at"),
              "review_mode": report.get("mode"), "review_generated_at": report.get("generated_at")}
    gaps = [f"{item['input']}：{item['reason']}。" for item in report.get("unresolved", [])]
    for gap in report.get("pending", []):
        if gap["section"] in kinds:
            coverage = gap.get("coverage") or {}
            observed = coverage.get("observed_board_count")
            suffix = f"（{observed}/{coverage['board_count']}）" if observed is not None else ""
            gaps.append(f"{actual} {gap['reason']}{suffix}。")

    def add(kind: str, subject: str, source: str, facts: dict[str, Any]) -> None:
        """以本轮编号证据的现有格式登记已按日期校验的条目。"""
        items.append({"kind": kind, "subject": subject, "source": source,
                      "as_of": str(actual), "facts": {**common, **facts}})

    if market := kinds.get("market"):
        metrics = _review_market_metrics(market.get("data") or {})
        indices = market.get("indices") or []
        r1 = metrics.get("r1") or {}
        if not indices and r1.get("value") is not None:
            indices = [{"code": market.get("benchmark") or "000300.SH", "name": "沪深 300",
                        "change_pct": r1["value"]}]
        if indices or any((metrics.get(key) or {}).get("value") is not None for key in ("amount", "r5")) or any(
                item.get("value") is not None for item in metrics.get("breadth", [])):
            coverage = report.get("coverage")
            daily_kline_coverage = {"actual_count": coverage.get("count"), "baseline_count": coverage.get("baseline"),
                                    "ratio": coverage.get("ratio")} if coverage else None
            previous = market.get("previous")
            add("market", "A 股收盘", "QTrader 公共复盘 · 通达信日终行情",
                {"indices": indices, "metrics": metrics, "previous": _review_market_metrics(previous) if previous else previous,
                 "daily_kline_coverage": daily_kline_coverage, "legacy_breadth": market.get("legacy_breadth")})
    if rotation := kinds.get("rotation"):
        for scope in (rotation.get("data") or {}).get("groups", {}).values():
            for row in scope["rows"]:
                if row.get("trade_date") != str(actual) or not any(
                        any(window.get(key) is not None for key in ("return_pct", "net_inflow_cny"))
                        for window in row["windows"]):
                    continue
                add("sector_rotation", row["name"], "QTrader 公共复盘 · 板块轮动日终归档",
                    {**row, "version": scope["returns"]["1"].get("version"),
                     "fund_version": scope["funding"]["1"].get("version"),
                     "fund_observed_at": scope["funding"]["1"].get("observed_at"),
                     "coverage": {"returns": {n: meta["coverage"] for n, meta in scope["returns"].items()}}})
    if brief := kinds.get("brief_check"):
        data = brief.get("data") or {}
        for row in data.get("items", []):
            if row.get("trade_date") == str(actual):
                add("brief_check", row["name"], "QTrader 正式晨报与日终核验",
                    {**row, "published_at": data["published_at"], "intraday_status": data["intraday_status"]})
        if brief.get("reason"):
            gaps.append(brief["reason"])
    if events := kinds.get("events"):
        for row in (events.get("data") or {}).get("items", []):
            if row.get("trade_date") != str(actual):
                continue
            add("review_event", row["code"], row["source"], row)
            for doc in row["disclosures"]:
                add("disclosure", row["code"], "交易所或巨潮公告原文", doc)
        if events.get("reason"):
            gaps.append(events["reason"])
    return items, gaps


def _review_market_metrics(values: dict[str, Any]) -> dict[str, Any]:
    """在模型证据中明确成交额倍数口径，公开报表字段保持兼容。"""
    return {"same_sample_daily_amount_multiple" if key == "turnover_ratio" else key: value for key, value in values.items()}


def indicator_evidence(item: dict[str, Any]) -> list[dict[str, Any]]:
    """同轮联合判断只接收已完成的公开指标、单位、口径和出处，不引用上游回答。"""
    from client.tools.query_freshness import needs_reread

    state = item.get("freshness") or {}
    if (item["status"] != "completed" or item.get("_private") or not item.get("_indicator_rows")
            or state.get("status") in {"stale", "unverified", "partial"} or needs_reread(state)):
        return []
    result = []
    for row in item["_indicator_rows"]:
        if row.get("symbol") not in item["_subjects"] or row.get("status") != "ok":
            return []
        for point in row["value"] if isinstance(row.get("value"), list) else [row]:
            if not isinstance(point, dict):
                return []
            reading = {**row, **point}
            stamp = reading.get("as_of") or reading.get("published_at") or reading.get("trade_date")
            value = reading.get("value")
            if (reading.get("status") != "ok" or type(value) not in (int, float) or not isfinite(value)
                    or not _day(stamp) or not reading.get("source") or not reading.get("unit")
                    or reading["symbol"] != row["symbol"] or reading["metric"] != row["metric"]):
                return []
            facts = _fields(reading, "metric value unit currency basis trade_date report_period report_type "
                            "published_at report_scope financial_basis adjustment_date data_version")
            result.append({"kind": "task_results", "source_task_id": item["task_id"], "subject": row["symbol"],
                           "as_of": str(stamp), "source": str(reading["source"]), "facts": facts})
    return result


async def _collect_report_excerpts(read: _Read, code: str, question: str, start: date | None,
                                   end: date) -> tuple[list[dict[str, Any]], list[str]]:
    """限定证券和研报来源，逐片保留能核对出处和发布时间的检索结果。"""
    from client.tools.knowledge_tools import report_search_scope

    if not code or not question.strip():
        raise ValueError("联合核对研报需要已确认的证券和完整问题")
    with report_search_scope(code, question):
        raw = await read("search_research_kb", {"query": question, "stock_code": code,
                                               **({"date_from": start.isoformat()} if start else {})})
    if raw.get("ok") is not True or raw.get("error"):
        return [], [f"{code} 的研报检索失败，暂时无法核对券商观点。"]
    items = []
    if raw.get("verdict") == "answer":
        for hit in raw.get("items") or []:
            if not isinstance(hit, dict) or not isinstance(source := hit.get("source"), dict):
                continue
            published = source.get("published_at")
            day = _day(published)
            url = source.get("url")
            if (source.get("type") != "report" or source.get("stock_code") != code
                    or type(hit.get("chunk_id")) is not int or hit["chunk_id"] <= 0
                    or not isinstance(hit.get("text"), str) or not hit["text"].strip()
                    or not day or day > end or (start and day < start)
                    or not isinstance(url, str) or re.search(r"[\s<>\\\x00-\x1f\x7f]", url)):
                continue
            try:
                address = urlsplit(url)
                if address.scheme not in {"http", "https"} or not address.hostname or address.username is not None:
                    continue
            except ValueError:
                continue
            stamp = day.isoformat() if re.search(r"[T ]00:00:00(?:\.0+)?(?:\+08:00)?$", str(published)) else str(published)
            facts = {"chunk_id": hit["chunk_id"], "text": hit["text"], "url": url, "published_at": stamp,
                     **_fields(source, "broker title")}
            items.append({"kind": "report_excerpt", "subject": code, "source": "研报知识库",
                          "as_of": stamp, "facts": facts})
    return items, [] if items else [f"{code} 缺少可核对出处和发布时间的研报片段。"]


async def collect_analysis(plan: AnalysisPlan, symbols: list[str], read: _Read, *,
                           today: date, period: str, count: int | None, id_offset: int = 0,
                           now: datetime | None = None,
                           external_symbols: set[str] | None = None,
                           allow_public_lookup: bool = True,
                           allow_close_supplement: bool = True,
                           market_archive: bool = False,
                           snapshot_only: bool = False,
                           known_at: datetime | None = None, latest_daily_close: date | None = None,
                           describe_later_snapshot: bool = False, allow_sector_snapshot: bool = True,
                           bound_boards: list[dict[str, Any]] | None = None,
                           rotation_arguments: dict[str, Any] | None = None,
                           review_arguments: dict[str, Any] | None = None,
                           rotation_timeline: bool = False, report_query: str = "",
                           bound_results: list[dict[str, Any]] | None = None,
                           ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """在当前轮工具预算内并行取证。持仓只用于展开证券及派生比例。"""
    target, start = _day(plan.date), _day(plan.start_date)
    if (target and target > today) or (start and start > today):
        return [], ["请求的日期尚未到达。"], symbols
    missing: list[str] = []
    prior_day = None
    if "kline" in plan.read_kinds and period == "1d" and plan.first_day_change and start and not plan.daily_checks:
        try:
            prior_day, = closed_trade_window(start - timedelta(days=1), 1, now=now or datetime.now(_CN_TZ))
        except ValueError:
            missing.append("无法核对区间首日之前的交易日。")
    evidence: list[dict[str, Any]] = list(bound_results or [])
    explicit_symbols = set(symbols) if external_symbols is None else external_symbols
    sector_windows = {item.window_bars for item in plan.reads if item.kind == "sector" and item.required and item.window_bars}
    if len(sector_windows) == 1 and not (count or plan.count or start):
        count = next(iter(sector_windows))
    bar_count = count or plan.count or (150 if plan.include_macd else _DEFAULT_DAILY_BARS)
    kinds = plan.read_kinds
    sector_needs_history = not snapshot_only and bool(plan.trend_continuation or kinds & {"sector_benchmark", "sector_member_sample"}
                                or (start and start < (target or today)) or ((count or plan.count or 0) > 1))
    minimum_closes = bar_count if (count or plan.count) and bar_count > 1 else 2
    expected: tuple[str, ...] | None = None
    calendar_gap = ""
    if sector_needs_history and any(item.required and not item.snapshot for item in plan.reads):
        try:
            desired = minimum_closes if count or plan.count else 10
            days = closed_trade_window(target or today, desired, now=now or datetime.now(_CN_TZ), start=start)
            expected = tuple(day.isoformat() for day in days)
        except ValueError as exc:
            calendar_gap = str(exc)
    sector_choices: dict[str, list[dict[str, str]]] = {}
    if plan.holdings:
        raw = await read("get_portfolio", {"scope": "summary"})
        summary = (raw.get("data") or {}).get("summary") or {}
        rows = summary.get("positions")
        if raw.get("error") or not isinstance(rows, list) or not _day(summary.get("read_at")):
            missing.append(raw.get("error") or "无法核对当前持仓范围。")
            if plan.holdings == "selected":
                symbols = []
        else:
            holdings = {code: row for row in rows if isinstance(row, dict)
                        and (code := normalize_stock_code(str(row.get("stock_code") or "")))}
            complete = len(holdings) == len(rows)
            if not complete:
                missing.append("部分当前持仓记录无法核对。")
            total, exposure = portfolio_valuation(rows, summary.get("total_asset")) if complete else (None, None)
            if complete and plan.snapshot_portfolio:
                if total is None:
                    missing.append("部分持仓市值不可核对，无法确认证券持仓集中度。")
                elif holdings and plan.holdings == "all" and exposure is None:
                    missing.append("账户总资产缺少有效数据，无法核对持仓占总资产的比例。")
            if plan.holdings == "selected":
                absent = [code for code in symbols if code not in holdings]
                if absent:
                    missing.append(f"当前持仓中未找到 {'、'.join(absent)}。")
                holdings = {code: holdings[code] for code in symbols if code in holdings}
                symbols = list(holdings)
            else:
                symbols = list(dict.fromkeys([*symbols, *holdings]))
            if len(symbols) > _SYMBOL_LIMIT:
                missing.append(f"当前分析最多覆盖 {_SYMBOL_LIMIT} 个标的，另有 {len(symbols) - _SYMBOL_LIMIT} 个标的未读取。")
                symbols = symbols[:_SYMBOL_LIMIT]
            ratios = []
            for code in symbols:
                if code not in holdings:
                    continue
                row = holdings[code]
                ratio = {"stock_code": code}
                if not plan.snapshot_portfolio:
                    ratio.update(_fields(row, "today_profit_ratio today_weight_pct"))
                if isinstance(name := row.get("stock_name"), str) and name.strip():
                    ratio["name"] = name.strip()[:40]
                if total:
                    ratio["weight_pct"] = round(100 * row["market_value"] / total, 1)
                ratios.append(ratio)
            trade_date = _day(summary.get("trade_date"))
            if (ratios or (plan.holdings == "all" and not rows)) and (not target or target == trade_date):
                facts: dict[str, Any] = {"positions": ratios, "trade_date": summary.get("trade_date")}
                if plan.holdings == "all" and complete:
                    facts["holding_count"] = len(holdings)
                    if exposure is not None:
                        facts["account_exposure_pct"] = exposure
                    profit = summary.get("position_profit")
                    if not plan.snapshot_portfolio and type(profit) in (int, float) and isfinite(profit):
                        facts["account_floating_result"] = "盈利" if profit > 0 else "亏损" if profit < 0 else "持平"
                    day_return = summary.get("today_profit_ratio")
                    if (not plan.snapshot_portfolio and trade_date and not summary.get("today_profit_reason")
                            and type(day_return) in (int, float) and isfinite(day_return)):
                        facts["today_profit_ratio"] = day_return
                measured = ("account_floating_result" in facts or "today_profit_ratio" in facts
                            or any({"weight_pct", "today_profit_ratio", "today_weight_pct"} & row.keys() for row in ratios))
                if measured or not rows or plan.snapshot_portfolio:
                    evidence.append({"kind": "holdings", "subject": "当前持仓结构", "source": str(summary.get("source") or "QMT"),
                                     "as_of": str(summary["read_at"]), "facts": facts})

    async def collect(request: AnalysisRead, subject: str) -> tuple[dict[str, Any] | None, str, dict[int, float]]:
        name, label = _TOOLS[request.kind]
        if request.kind == "disclosure" and subject not in explicit_symbols:
            return None, f"{subject} 的外部公告核查需要在问题中明确指定该证券。", {}
        requested_bars = 1 if snapshot_only else request.window_bars or bar_count
        if request.kind == "kline" and plan.measurement == "daily_changes" and not snapshot_only:
            requested_bars = max(requested_bars, bar_count)
        read_target = _day(request.trade_date) or (latest_daily_close if request.kind == "kline" and latest_daily_close else target)
        if read_target and read_target > today:
            return None, f"{read_target} 尚未到达，无法取得{label}。", {}
        baseline_day = prior_day
        window_start = start
        checked_days: tuple[date, ...] = ()
        need_window = (period == "1d" and (plan.answer_points or plan.judgment_request)
                       and (start or plan.count) and plan.read_kinds == {"kline"})
        if (request.kind == "kline" and not snapshot_only
                and (need_window or plan.daily_checks and subject in plan.stocks)):
            checked_at = now or datetime.now(_CN_TZ)
            try:
                checked_days = closed_trade_window(read_target or today, requested_bars, now=checked_at, start=start)
            except ValueError as exc:
                return None, f"{subject} 无法核对逐日条件所需的收盘日期。{exc}", {}
            if not checked_days or (read_target and not start and checked_days[-1] != read_target):
                return None, f"{subject} 指定日期范围没有对应的已收盘交易日。", {}
            window_start, read_target = checked_days[0], checked_days[-1]
            if plan.first_day_change:
                try:
                    baseline_day, = closed_trade_window(window_start - timedelta(days=1), 1, now=checked_at)
                except ValueError:
                    missing.append("无法核对区间首日之前的交易日。")
        history_start = (baseline_day or window_start) if request.kind == "kline" else start
        args = _arguments(request, subject, target=read_target, today=today, start=history_start, period=period, count=requested_bars)
        if request.kind == "market" and market_archive and request.trade_date:
            args["view"] = "close_archive"
        if request.kind == "sector" and subject and (request.snapshot or snapshot_only or known_at) and allow_public_lookup:
            args = {"sector_name": subject, "dated": True, "view": "snapshot",
                    **({"trade_date": read_target.isoformat()} if read_target else {})}
        if request.kind == "sector" and request.required:
            if not allow_public_lookup:
                args["view"] = "local_snapshot"
            elif not request.snapshot and sector_needs_history and not known_at:
                args["view"] = "index_daily"
                if expected:
                    # 首读按截止日和实际开市根数查询，补查按同一组交易日的首末日期查询。
                    args.pop("start_date", None)
                    args.update(trade_date=expected[-1], daily_count=min(len(expected), 500))
        evidence_target = read_target
        if request.kind == "sector" and request.required and not request.snapshot and expected and target and target < today:
            evidence_target = date.fromisoformat(expected[-1])
            args["trade_date"] = expected[-1]
        report_period = (plan.report_review.report_period if request.kind == "financial" and "report_excerpt" in kinds
                         and plan.report_review else None)
        latest_public = plan.verify_publications and target in (None, today) and not report_period
        can_query_issuer = allow_public_lookup and subject in explicit_symbols
        publication: dict[str, str] = {}
        if latest_public and request.kind == "financial" and can_query_issuer:
            raw, publication, gap = await _latest_financial(subject, read, day=today)
            if gap:
                missing.append(gap)
        else:
            if latest_public and request.kind in {"news", "financial"}:
                if can_query_issuer and request.kind == "news":
                    args["indexed_only"] = False
                elif not can_query_issuer:
                    missing.append(f"{subject} 本轮仅使用已收录资料，尚未对外核实最新发布日期。")
            if request.kind in {"quote", "kline", "financial", "disclosure"}:
                tool_count = requested_bars
                if subject in dict(INDEX_CODES) and plan.measurement != "market_week_trend":
                    tool_count = args.get("count", requested_bars)
                raw = await read_facts(request.kind, subject, read, period=period, count=tool_count,
                                       start=history_start, end=read_target, known_at=known_at,
                                       local_only=not allow_public_lookup or (request.kind in {"financial", "disclosure"} and not can_query_issuer),
                                       snapshot_only=snapshot_only, report_period=report_period, price_basis=plan.price_basis)
                if report_period and not raw.get("error"):
                    rows = [row for row in raw.get("data", []) if row.get("report_date") == report_period]
                    if not rows:
                        return None, f"{subject} 缺少报告期为 {report_period} 的财务数据。", {}
                    raw = {**raw, "data": rows}
            else:
                raw = await read(name, args)
        public_close_supplement = False
        if (request.kind == "kline" and allow_public_lookup and allow_close_supplement
                and subject in dict(INDEX_CODES)
                and not known_at and not snapshot_only and (days := daily_close_supplement_window(
                    raw, subject, period=period, count=requested_bars, target=read_target or today, start=start,
                    now=now or datetime.now(_CN_TZ)))):
            recovered, gap = await read_daily_close_supplement(subject, days, read)
            if recovered is not None:
                raw = recovered
                evidence_target = date.fromisoformat(days[-1])
                public_close_supplement = True
            else:
                missing.append(gap)
        if (request.kind == "sector" and request.required and not request.snapshot and allow_sector_snapshot and allow_public_lookup
                and not raw.get("concept_identity") and args.get("view") != "snapshot"
                and raw.get("reason_code") in {"source_unavailable", "snapshot_unavailable", "sector_no_quotes"}
                and target in (None, today)):
            # 按名称核对当前报价与标识；之后仍须单独取得日线才可计算多日收益。
            observed = await read(name, {"sector_name": subject, "dated": True, "view": "snapshot",
                                         **({"trade_date": target.isoformat()} if target else {})})
            if isinstance(observed.get("data"), dict) and observed["data"]:
                raw = observed
        if snapshot_only and request.kind == "sector" and isinstance(raw.get("data"), dict):
            source = raw["data"]
            snapshot_date = _day(source.get("as_of") or raw.get("as_of"))
            if isinstance(source.get("daily"), list):
                bars = [bar for bar in source["daily"] if isinstance(bar, dict) and snapshot_date and _day(bar.get("date")) == snapshot_date]
                raw = {**raw, "data": {**source, "daily": bars[-1:]}}
        if request.required and raw.get("reason_code") == "sector_ambiguous":
            sector_choices[subject] = raw["choices"]
        if (request.kind == "sector" and request.required and not request.snapshot and allow_public_lookup and not snapshot_only and
                (sector_needs_history or (target and raw.get("error"))) and not known_at):
            raw = await _recover_sector_history(
                raw, read, end=target or today, start=start, count=bar_count if count or plan.count else 10,
                minimum=minimum_closes if sector_needs_history else 1, expected=expected,
            )
        if request.kind == "sector" and request.required and not request.snapshot and expected and isinstance(raw.get("data"), dict):
            source = raw["data"]
            closed = _closed_sector_bars(source)
            wanted = set(expected)
            if (target == today and _day(source.get("as_of") or raw.get("as_of")) == date.fromisoformat(expected[-1])):
                evidence_target = date.fromisoformat(expected[-1])
            if closed and wanted <= _close_days(source):
                selected = [bar for bar in closed if bar["date"] in wanted]
                raw = {**raw, "data": {**source, "daily": selected, "daily_includes_open_session": False}}
        evidence_start = None if request.snapshot else window_start
        if checked_days and not raw.get("error") and isinstance(raw.get("data"), dict):
            source = raw["data"]
            actual = tuple(day for value in source.get("dates") or []
                           if (day := _day(value)) and window_start <= day <= read_target)
            if actual != checked_days:
                absent = sorted(str(day) for day in set(checked_days) - set(actual))
                if not absent:
                    return None, f"{subject} 收盘日期序列与交易日历不一致，无法逐日核对。", {}
                missing.append(f"{subject} 缺少 {'、'.join(absent)} 的日线，无法逐日核对。")
                raw = {**raw, "data": {**source, "partial_dates": [*(source.get("partial_dates") or []), *absent]}}
        if latest_public and request.kind == "news" and not raw.get("error"):
            checked_at = now or datetime.now(_CN_TZ)
            evidence_start = start or target or today - timedelta(days=29)
            source = raw.get("data") or {}
            entries = [entry for entry in source.get("items") or [] if isinstance(entry, dict)
                       and (day := publication_day(entry.get("publish_time"), checked_at=checked_at))
                       and evidence_start <= day <= today]
            raw = {**raw, "data": {**source, "items": entries}}
        item, reason = _evidence(request.kind, subject, raw, target=evidence_target, start=evidence_start,
                                 today=today, count=requested_bars, include_macd=plan.include_macd,
                                 keep_daily_rows=plan.measurement == "daily_changes" or bool(checked_days),
                                 keep_close_series=plan.stock_close_recap and not snapshot_only and not known_at)
        if item and request.kind == "kline" and baseline_day:
            prior, _ = _evidence("kline", subject, raw, target=baseline_day, start=baseline_day, today=today, count=1)
            if prior and prior["facts"].get("period") == "1d" and not prior["facts"].get("partial_dates"):
                first = prior["facts"]["last_bars"][0]
                source = raw["data"]
                anchors = source.get("adjustment_dates")
                if anchors and not source.get("close_series_evidence_ref") and (
                        not anchors.get(first["date"]) or anchors[first["date"]] != anchors.get(item["facts"]["start"])):
                    first = {key: first[key] for key in ("date", "volume", "amount") if key in first}
                    missing.append(f"{subject} 区间首日前收与首日收盘缺少共同复权基准，无法计算首日涨跌。")
                item["facts"]["previous_before_window"] = first
                bars = complete_daily_bars(item["facts"], allow_single=True)
                if bars and first.get("close", 0) > 0:
                    item["facts"]["dated_close_changes_pct"] = [
                        {"date": b["date"], "previous_session": a["date"], "change_pct": round((b["close"] / a["close"] - 1) * 100, 6)}
                        for a, b in zip([first, *bars[:-1]], bars, strict=True)
                    ]
            else:
                missing.append(f"{subject} 未取得 {baseline_day} 的区间首日前收。")
        if item and public_close_supplement:
            item["facts"]["public_close_supplement"] = True
        if item and request.kind == "kline" and plan.include_macd and "macd" not in item["facts"]:
            reason = (f"MACD 需要至少 34 根按日期严格递增的已收盘 K 线，"
                      f"本次返回 {item['facts']['bars']} 根，截止 {item['facts']['end']}")
        if latest_public and request.kind == "news" and not raw.get("error") and not item:
            reason = f"{evidence_start} 至 {today} 未取得可核对发布时间的报道"
        if publication:
            if item is None:
                item = {"kind": "financial", "subject": subject, "source": "巨潮资讯", "as_of": publication["date"],
                        "facts": {"items": []}}
                reason = ""
            item["facts"].update(publication=publication, publication_source="巨潮资讯", checked_on=today.isoformat())
        if item and request.kind == "news" and (refresh := (raw.get("data") or {}).get("refresh")):
            item["facts"]["source_checked_at"] = refresh.get("checked_at")
        if item and known_at is not None:
            original_item = item
            item, timing_gap = evidence_at_cutoff(item, known_at)
            if not item and describe_later_snapshot and original_item["kind"] == "sector":
                stamp = str(original_item.get("available_at") or original_item.get("as_of") or "")
                try:
                    later = datetime.fromisoformat(stamp)
                except ValueError:
                    later = None
                if later and len(stamp) > 10 and (later if later.tzinfo else later.replace(tzinfo=_CN_TZ)) > known_at:
                    price = original_item["facts"].get("close")
                    level = f"，记录的点位为 {price:.15g} 点" if type(price) in (int, float) else ""
                    timing_gap += f" 事后对照：{subject}在 {stamp} 有一份稍后取得的快照{level}。"
            if timing_gap:
                missing.append(timing_gap)
        problem = f"{subject + ' ' if subject else ''}{label}缺失：{reason.rstrip('。')}。" if reason else ""
        if item and request.kind == "sector" and subject:
            data = raw["data"]
            if request.snapshot:
                item["facts"]["snapshot"] = True
            elif request.required and sector_needs_history:
                facts = item["facts"]
                closed = _close_days(data)
                absent = [day for day in expected or () if day not in closed]
                if calendar_gap or absent or expected == ():
                    facts.pop("close_window", None)
                    if absent:
                        last = max(closed, default="")
                        detail = f"当前收盘数据截至 {last}" if last else "仅取得单日快照，未取得独立的历史收盘序列"
                        reason = f"应覆盖至 {expected[-1]}，{detail}，缺少 {'、'.join(absent[:5])}"
                    else:
                        reason = calendar_gap or "截至核查时，此范围内尚无已收盘交易日"
                    facts["close_coverage_note"] = reason
                    missing.append(f"{subject}：{reason}。")
                if expected and len(expected) <= 20:
                    # 对齐实际交易日。缺失格保持为空，不能用当日成分均价填作指数收盘。
                    verified = {bar["date"]: bar["close"] for bar in _closed_sector_bars(data)}
                    facts["requested_closes"] = [{"date": day, "close": verified.get(day)} for day in expected]
            if data.get("daily_gap") and not (request.required and sector_needs_history):
                missing.append(f"{subject}：{data['daily_gap']}。")
            only_index_returns = plan.comparison_window is not None and kinds == {"sector", "sector_benchmark"}
            if data.get("member_gap") and request.required and not only_index_returns:
                item["facts"]["member_coverage_note"] = data["member_gap"]
                if not plan.sector_trend_summary and "sector_member_sample" not in kinds:
                    missing.append(f"{subject}：{data['member_gap']}。")
        series = _minute_prices(raw["data"]) if item and request.kind == "intraday" else {}
        if item and plan.snapshot_portfolio and request.kind == "quote":
            item["facts"] = {key: price for key in ("last_price", "last_close", "change_pct")
                             if type(price := item["facts"].get(key)) in (int, float) and isfinite(price)}
            if "change_pct" not in item["facts"]:
                problem = f"{subject} 最近一次报价未提供可核对的涨跌幅。"
        return item, problem, series

    prices = list(dict.fromkeys([*symbols, *plan.benchmarks]))
    requests = {(request.kind, subject, request.trade_date, request.snapshot): request for request in plan.reads
                if request.kind not in _SECTOR_DETAILS | {"sector_rotation", "post_market_review", "report_excerpt", "task_results"} for subject in (
        prices if request.kind in _PRICE_READS else symbols if request.kind in _STOCK_READS else [(request.focus or "").strip()]
    )}
    sector_news = None
    if (plan.sector_scope or bound_boards) and not symbols and allow_public_lookup:
        sector_news = next((item for item in plan.reads if item.kind == "news"), None)
    if plan.sector_scope and not symbols:
        scheduled = {kind for kind, _, _, _ in requests}
        missing.extend(f"板块层面暂未接入{_TOOLS[kind][1]}查询。"
                       for kind in dict.fromkeys(request.kind for request in plan.reads)
                       if kind in _STOCK_READS and kind not in scheduled and kind != "news")
    minutes: dict[str, tuple[dict[str, Any], dict[int, float]]] = {}
    report_codes = dict.fromkeys(symbols) if "report_excerpt" in kinds else {}
    readings, reports = await asyncio.gather(
        asyncio.gather(*(collect(request, subject) for (_, subject, _, _), request in requests.items())),
        asyncio.gather(*(_collect_report_excerpts(read, code, report_query, start, target or today) for code in report_codes)),
    )
    for ((kind, subject, _, _), request), (item, problem, series) in zip(requests.items(), readings, strict=True):
        if kind == "sector" and subject in sector_choices:
            raise SectorAmbiguity(subject, sector_choices[subject])
        if item:
            evidence.append(item)
            if series:
                minutes[subject] = (item, series)
            if kind == "kline" and count is not None and not start and item["facts"]["bars"] < count:
                missing.append(f"{subject} 请求 {count} 根 K 线，实际取得 {item['facts']['bars']} 根。")
            if request.required and not request.snapshot and sector_needs_history:
                bars = item["facts"].get("daily_bars", 0)
                if bars < minimum_closes and not item["facts"].get("close_coverage_note") and not start:
                    missing.append(f"{subject} 取得 {bars} 根板块收盘日线，未覆盖所需的连续行情。")
        if problem:
            missing.append(problem)
    for excerpts, gaps in reports:
        evidence.extend(excerpts)
        missing.extend(gaps)
    evidence.extend(_aligned_intraday(minutes, plan.benchmarks))
    extra_reads: list[Awaitable[tuple[list[dict[str, Any]], list[str]]]] = []
    review_requested = "post_market_review" in kinds and review_arguments is not None
    rotation_requested = "sector_rotation" in kinds
    shared_names = (_shared_review_rotation(review_arguments, rotation_arguments)
                    if review_requested and review_arguments is not None and rotation_requested
                    and rotation_arguments and not rotation_timeline else set())
    if shared_names and review_arguments is not None and rotation_arguments is not None:
        items, gaps = await _collect_post_market_review(read, review_arguments, today)
        evidence.extend(items)
        missing.extend(gaps)
        rotation_requested = not _review_has_rotation(items, shared_names, rotation_arguments)
    elif review_requested and review_arguments is not None:
        extra_reads.append(_collect_post_market_review(read, review_arguments, today))
    if rotation_requested:
        extra_reads.append(_collect_rotation(read, rotation_arguments or {}, today))

    def news_start(board: dict[str, Any]) -> date | None:
        """明确起日优先，滚动交易日问题按已取得的板块收盘窗口限定公开检索。"""
        window = board["facts"].get("close_window") or {}
        return start or (_day(window.get("start") or (expected[0] if expected else None)) if sector_needs_history else None)

    if sector_news:
        boards = {item["facts"]["name"]: item for item in (bound_boards or evidence)
                  if item["kind"] == "sector" and _public_board(item)}
        if boards:
            extra_reads.extend(collect_sector_news([name], read, end=target or today, start=news_start(board),
                                                  count=min(sector_news.count or 5, 5), checked_at=now) for name, board in boards.items())
        else:
            missing.append("板块层面暂未接入媒体索引查询，且本轮未取得可核实的板块身份。")
    required_names = {item.focus.strip() for item in plan.reads if item.required and item.focus}
    detail_boards = bound_boards if bound_boards is not None else [
        item for item in evidence if item["kind"] == "sector" and item["subject"] in required_names
        and not item["facts"].get("snapshot")
    ]
    if kinds & _SECTOR_DETAILS:
        indices = dict(INDEX_CODES)
        if "sector_benchmark" in kinds and expected and (plan.comparison_window == "week_records" or
                not any(row["facts"].get("close_window") for row in detail_boards)):
            # 板块缺收盘时，用户点名的基准仍可独立核对；不能据此计算超额收益。
            for code in plan.benchmarks or ["000300.SH"]:
                end = date.fromisoformat(expected[-1])
                length = min(500, len(expected) + (today - end).days)
                raw = await read_facts("kline", code, read, count=length, start=date.fromisoformat(expected[0]), end=end)
                if plan.comparison_window == "week_records":
                    # 点名要查已收录的收盘时，缺少一天不影响同一证券其他已收盘日。
                    data = raw.get("data") or {}
                    partial = {_day(day) for day in data.get("partial_dates") or []}
                    records = [(day, close) for day, close in zip(data.get("dates") or [], data.get("close") or [])
                               if _day(day) not in partial and type(close) in (int, float) and isfinite(close) and close > 0]
                    raw = {**raw, "data": {**{k: data[k] for k in ("code", "period", "source", "data_source") if k in data},
                                          "dates": [day for day, _ in records], "close": [price for _, price in records]}}
                item, reason = _evidence("kline", code, raw, target=end, start=date.fromisoformat(expected[0]),
                                         today=today, count=length)
                if item and (plan.comparison_window == "week_records" or item["facts"].get("calendar_id") == _calendar_id(list(expected))):
                    evidence.append(item)
                else:
                    missing.append(f"{indices[code]}在 {expected[0]} 至 {expected[-1]} 的完整收盘未取得。")
        for board in detail_boards:
            facts = board["facts"]
            if "sector_filings" in kinds:
                if allow_public_lookup and _public_board(board):
                    extra_reads.append(collect_sector_news([facts["name"]], read, end=target or today,
                                                           start=news_start(board), count=3, filings_only=True, checked_at=now))
                else:
                    missing.append(f"{board['subject']}当前没有可用于定向查询披露原文的公开板块身份或联网授权。")
            if not kinds & {"sector_benchmark", "sector_member_sample"}:
                continue
            if not facts.get("close_window"):
                missing.append(f"{board['subject']}缺少可用于同期对照的板块收盘区间。")
                continue
            if "sector_benchmark" in kinds and plan.comparison_window != "week_records":
                extra_reads.extend(_sector_comparison(board, "sector_benchmark", code, indices[code], read,
                                                      today=today, allow_public_lookup=allow_public_lookup)
                                   for code in plan.benchmarks or ["000300.SH"])
            if "sector_member_sample" in kinds:
                samples = next((item for item in plan.reads if item.kind == "sector_member_sample"
                                and (not item.focus or item.focus.strip().casefold() == board["subject"].casefold())), None)
                if samples:
                    extra_reads.append(_collect_member_examples(board, read, today=today, count=samples.count or 2,
                                                                allow_public_lookup=allow_public_lookup))
    for items, gaps in await asyncio.gather(*extra_reads):
        evidence.extend(items)
        missing.extend(gaps)
    if known_at is not None:
        visible = []
        for item in evidence:
            checked, reason = evidence_at_cutoff(item, known_at)
            if checked is not None:
                visible.append(checked)
            if reason:
                missing.append(reason)
        evidence = visible
    for index, item in enumerate(evidence, id_offset + 1):
        item["id"] = f"E{index}"
    observe.record("analysis.evidence_collected", {"items": evidence, "missing": missing}, label="analysis_evidence")
    return evidence, missing, symbols


def needs_stock(plan: AnalysisPlan, resolved: list[str]) -> bool:
    """需要证券且应用未能完整确认时，只澄清这项分析。"""
    return len(resolved) != len(plan.stocks) or (not resolved and (plan.holdings == "selected" or (
        not plan.holdings and not plan.sector_scope and any(
            read.kind in (_STOCK_READS - _PRICE_READS if plan.benchmarks else _STOCK_READS) for read in plan.reads
        )
    )))


def _citations_valid(findings: list[AnalysisFinding], known: set[str]) -> bool:
    return all(finding.text.strip() and set(finding.evidence_ids) <= known for finding in findings)


def _contradicts_stock_close_streak(clause: str, bars: list[dict[str, Any]]) -> bool:
    """在连续涨跌描述的两个日期之间，逐日查找反向收盘或持平。"""
    direction = _CLOSE_STREAK.search(clause)
    if (direction is None or re.search(r"(?:未|未见|并未|没有|并非|不是|不构成)(?:出现|呈现|形成)?\s*$", clause[:direction.start()])
            or re.match(r"(?:次数|天数|日数|的次数|的天数)", clause[direction.end():])):
        return False
    before = list(_CLOSE_CLAIM_DAY.finditer(clause, 0, direction.start()))
    after = list(_CLOSE_CLAIM_DAY.finditer(clause, direction.end()))
    bounds = before[-1:] + after[:1] if before and after else before[-2:] or after[:2]
    if len(bounds) != 2:
        return False
    days = [date.fromisoformat(bar["date"]) for bar in bars]
    offsets = []
    for bound in bounds:
        year, month, day = bound.groups()
        matches = [i for i, value in enumerate(days) if (value.month, value.day) == (int(month), int(day))
                   and (year is None or value.year == int(year))]
        if len(matches) != 1:
            return False
        offsets.append(matches[0])
    sign = -1 if direction[1] in {"下跌", "回落", "走低", "收低", "收跌", "下行", "下降", "下挫"} else 1
    start, end = offsets
    return any(sign * (right["close"] - left["close"]) <= 0
               for left, right in zip(bars[start:end], bars[start + 1:end + 1]))


def _contradicts_after_first_close(clause: str, facts: list[dict[str, Any]]) -> bool:
    """只有明确的首日收盘价绑定唯一完整窗口时才核对其后连续方向。"""
    anchor = re.search(r"(?:首日|第[一1]天|首个收盘)[^；。，]{0,80}?"
                       r"(\d+(?:\.\d+)?)元(?:/股)?(?:收盘)?\s*[，,]\s*(?:此后|之后|随后)", clause)
    if not anchor or not (streak := _CLOSE_STREAK.match(clause[anchor.end():])):
        return False
    anchors = [bars for fact in facts if (bars := complete_daily_bars(fact))
               and Decimal(str(bars[0]["close"])) == Decimal(anchor[1])]
    if len(anchors) != 1:
        return False
    bars = anchors[0]
    sign = -1 if streak[1] in {"下跌", "回落", "走低", "收低", "收跌", "下行", "下降", "下挫"} else 1
    return any(sign * (right["close"] - left["close"]) <= 0 for left, right in zip(bars, bars[1:]))


def _evidence_mismatch(finding: AnalysisFinding, by_id: dict[str, dict[str, Any]]) -> str:
    """专业交接与独立末审共用可由原始证据直接判定的矛盾检查。"""
    return (_review_market_mismatch(finding, by_id) or _sector_spread_mismatch(finding, by_id)
            or _daily_claim_mismatch(finding, by_id))


def _daily_claim_mismatch(finding: AnalysisFinding, by_id: dict[str, dict[str, Any]]) -> str:
    """只用日线或广度时，剔除需要分时、成分权重或贡献资料的肯定断言。"""
    items = [by_id[key] for key in finding.evidence_ids]
    kinds = {item["kind"] for item in items}
    stock_daily = [item["facts"] for item in items if item["kind"] == "kline"
                   and item["facts"].get("period") == "1d" and public_stock_supported(item["subject"])]
    if (any(item["kind"] == "kline" and item["facts"].get("period") == "1d" for item in items)
            and (conflict := _numeric_mismatch(finding.text, items))):
        return conflict
    comment = finding.text
    if finding.conditions:
        comment += "。" + finding.conditions.confirm + "。" + finding.conditions.weaken
    if (stock_daily and re.match(r"^(?:(?:先给)?结论[：:]\s*)?(?:这个|该|原)?说法成立[。，,]", finding.text)
            and re.search(r"说反了|说法不成立", finding.text) and not re.search(r"若|如果|另一|换成|改用", finding.text)):
        return "同一判断先说成立又否定。请直接说明实际排序，并让第一句与证据和后文一致。"
    if stock_daily and re.search(r"(?:当天|末日|最后一[天日])的?(?:强弱方向|强弱排名|排序)也?(?:相同|一致|一样)"
                                 r"[^。！？]{0,90}(?:与|和)(?:区间|整段)[^。！？]{0,24}(?:相反|反转)", finding.text):
        return "同一句对末日与区间的强弱排序同时给出了相同和相反的判断。请分别核实领先者。"
    for clause in re.split(r"[。；！?？\n]", comment):
        if stock_daily and re.search(r"(?:上涨|下跌|收涨|收跌|涨幅|跌幅)(?:为|约)?\s*[+-]?\d+(?:\.\d+)?\s*[%％]"
                                     r"\s*[，,]?\s*(?:即|也就是|等于)\s*约?\s*[+-]?\d+(?:\.\d+)?\s*个百分点", clause):
            return "单个价格相对前收的涨跌幅用百分比。百分点只表示两个百分比之差，请删除错误的等值换算。"
        if (re.search(r"(?:上涨(?:家数|覆盖|占比)|上涨面)[^。；]{0,16}(?:低于|少于|不足|未及|不到)(?:半数|一半|下跌家数|50%)", clause)
                and re.search(r"未改善|没(?:有)?改善|变差|转弱|更弱", clause)
                and not re.search(r"相比|较前|占比下降|家数减少|即使|不意味着|不能|不等于|未必", clause)):
            return "仍不足半数描述当日水平。改善或转弱要比较前后两次同一成分样本的上涨占比。"
        if re.search(r"无法|不能|不可|不代表|并非|不足以|未(?:知|必|能|证实)|缺少|还需|尚需|是否|有待|可能|假设|例如|比如|若", clause):
            continue
        if _contradicts_after_first_close(clause, stock_daily):
            return "首日收盘之后有反向变动或持平，不能称为此后连续同向收盘。"
        if len(stock_daily) == 1 and (bars := stock_daily[0].get("last_bars")):
            if kinds == {"kline"} and stock_daily[0].get("adjustment_date") and re.search(
                r"(?:未受|不受|没有受|不会受)[^，。]{0,12}(?:除权|除息|复权)[^，。]{0,6}影响|"
                r"(?:除权|除息)(?:事件)?日(?:期)?(?:为|是|在|[：:])\s*\d|复权调整(?:发生)?在(?:该)?窗口之?后", clause
            ):
                return "日线仅给出复权基准日。核对除权事件时间和实际影响还需要除权记录及原始价格。"
            if stock_daily[0].get("volume_unit") == "手" and (quoted := _STOCK_VOLUME_SHARES.search(clause)):
                quantity = float(quoted[1].replace(",", "")) * {"": 1, "万": 10000, "亿": 100000000}[quoted[2]]
                if any(type(volume := bar.get("volume")) in (int, float) and volume > 0
                       and abs(volume - quantity) / volume <= 0.005 for bar in bars):
                    return "行情记录中的该成交量以手为单位。请引用原单位，或先按一手一百股换算。"
            closes = stock_daily[0].get("daily_closes") or bars
            if _contradicts_stock_close_streak(clause, closes):
                return "所述区间内有反向收盘或持平。请按逐日收盘说明总体变化及中间波动。"
        if stock_daily and (len(stock_daily) == 1 or len(stock_daily) == len(items)):
            for up, down in _UP_DOWN_DAYS.findall(clause):
                if (len(stock_daily) == len(items)
                        and all(f.get("bars") and _count_value(up) + _count_value(down) >= f["bars"]
                                and f.get("previous_close") is None for f in stock_daily)):
                    return "窗口内相邻涨跌次数至多为收盘数减一，不能把没有前收的第一天也计入。"
            for match in _CLOSE_CHANGE_COUNT.finditer(clause):
                # 多股同引时不猜测中文简称对应的编号。只有每份完整序列都反驳断言时才否决。
                limit = Decimal(match["limit"])
                for facts in stock_daily:
                    series = facts.get("daily_closes") or facts.get("last_bars", [])
                    if not series or len(series) != facts.get("bars"):
                        break
                    prices = [Decimal(str(bar["close"])) for bar in series]
                    count = sum((abs(b - a) * 100 <= limit * a if match["inclusive"] else abs(b - a) * 100 < limit * a)
                                for a, b in zip(prices, prices[1:]))
                    if count >= _count_value(match[1]):
                        break
                else:
                    relation = "不超过" if match["inclusive"] else "低于"
                    return f"逐日复算后，没有一份所引日线满足所述间隔数的绝对涨跌幅{relation}{limit}%，请核对逐日涨跌。"
        if kinds and kinds <= {"kline", "quote", "sector", "market"}:
            boards = [item for item in items if item["kind"] == "sector"]
            if (boards and all(not row["facts"].get("close_window") and not
                    all(type(row["facts"].get(field)) in (float, int) for field in ("high", "low")) for row in boards)
                    and re.search(r"窄幅震荡|宽幅震荡|日内震荡|波动幅度(?:很小|较小|不大|很大)|全天波动不大", clause)):
                return "当日涨跌只比较两次收盘。描述当日振幅需要板块自己的高低点，判断震荡过程还需分时轨迹。"
            if re.search(r"(?:盘中|日内|尾盘|午后|临近收盘|收盘前)[^，。]{0,11}(?:逐步|一路|一直|持续|没有回落|未(?:再)?回落|收复|跳水|V形|急拉)", clause):
                return "当前资料只核实开高低收。盘中先后或走势过程必须由对应分时或逐笔记录支持。"
            if re.search(r"买(?:方|盘)|卖(?:方|盘)|抛压|承接力|主动买入", clause) and re.search(
                r"占优|占(?:据)?主导|更强|增强|强劲|推动|主导|集中涌入|压倒|减弱", clause
            ):
                return "报价和日线记录的是价格。判断谁在尾段主动买卖及力度，需要相应的逐笔成交或盘口。"
            if _INDEX_WEIGHT_ATTRIBUTION.search(clause) or "按市值加权" in clause and "sector" in kinds:
                return "指数与涨跌家数均可陈述。实际的权重方法、成分贡献或拉动原因需要独立资料。"
            if re.search(r"(?:收盘价|价格)(?:序列|本身)?的?(?:总体)?标准差[^，。]{0,12}%", clause):
                return "证据中的百分比标准差衡量相邻收盘收益率的波动，价格数列的标准差用价格单位。"
    return ""


def _sector_spread_mismatch(finding: AnalysisFinding, by_id: dict[str, dict[str, Any]]) -> str:
    """核对同一成分样本两端的百分点差，同时保留严格不等号和常规四舍五入。"""
    spreads = {Decimal(str(value)) for ref in finding.evidence_ids if by_id[ref]["kind"] == "sector"
               and (value := by_id[ref]["facts"].get("extreme_spread_pct_points")) is not None}
    if len(spreads) != 1:
        return ""
    actual = spreads.pop()
    for match in re.finditer(r"(?:极差|(?:极端|两端|最弱|领跌|涨跌幅)[^，。；\n]{0,14}?(?:相差|差距|差值|差为|之差))"
                             r"\s*(?:为|达|达到|有)?\s*(超过|高于|大于|不足|低于|小于|至少|不低于|约为|约|恰好|正好)?"
                             r"\s*(\d+(?:\.\d+)?)\s*个百分点", finding.text):
        comparison, number = match.groups()
        stated = Decimal(number)
        if comparison in {"超过", "高于", "大于"}:
            valid = actual > stated
        elif comparison in {"不足", "低于", "小于"}:
            valid = actual < stated
        elif comparison in {"至少", "不低于"}:
            valid = actual >= stated
        elif comparison in {"恰好", "正好"}:
            valid = actual == stated
        else:
            valid = abs(actual - stated) <= Decimal(1).scaleb(stated.as_tuple().exponent) / 2
        if not valid:
            return f"这组个股两端的实际涨跌幅相差 {actual} 个百分点，核对数值及比较词。"
    return ""


def _breadth_mismatch(text: str, markets: list[dict[str, Any]]) -> str:
    """仅在日期能唯一对应且比较式完整时按原始家数核算，歧义交给语义复核。"""
    for clause in re.split(r"[，,。；！\n]", text):
        clause = re.sub(r"\s+", "", clause)
        if not re.search(r"全市场|全体股票|全A|市场上|市场整体|A股", clause):
            continue
        match = _BREADTH_CLAIM.search(clause)
        if not match or re.search(r"如果|假设|若|并非|未必|不等于|不能据此|无法判断|并不意味着|可能|是否", clause[:match.start()]):
            continue
        dates = _CLOSE_CLAIM_DAY.findall(clause)
        candidates = markets
        if len(dates) == 1:
            year, month, day = dates[0]
            candidates = [item for item in markets if (stamp := _day(item.get("as_of")))
                          and (stamp.month, stamp.day) == (int(month), int(day)) and (not year or stamp.year == int(year))]
        if len(dates) > 1 or len({item.get("as_of") for item in candidates}) != 1:
            continue
        valid = [item for item in candidates if item["facts"].get("stock_counts")]
        if not valid:
            return candidates[0]["facts"]["sample_warning"]
        if len(valid) != 1:
            continue
        counts = valid[0]["facts"]["stock_counts"]
        if match["short"]:
            rising = match["short"] in {"涨多跌少", "跌少涨多"}
            passed = counts["up"] > counts["down"] if rising else counts["up"] < counts["down"]
        else:
            if match["left"] == match["right"]:
                continue
            factor = match["multiple"] or "1"
            multiple = Decimal(factor) if factor[0].isdecimal() else Decimal(_count_value(factor))
            left, right = (counts["up"], counts["down"]) if match["left"] == "上涨" else (counts["down"], counts["up"])
            passed = left > right * multiple if match["relation"] in {"多于", "超过", "高于", "大于"} else left < right * multiple
        if passed == bool(match["negated"]):
            return (f"{valid[0].get('as_of') or '本次'}股票涨跌分布有 {counts['up']} 家上涨、{counts['down']} 家下跌。"
                    "请按同日原始家数、比较方向和指定倍数核对结论。")
    return ""


def _review_market_mismatch(finding: AnalysisFinding, by_id: dict[str, dict[str, Any]]) -> str:
    """检查市场复盘口径，区分同日对照与需要成分权重支持的指数贡献判断。"""
    markets = [by_id[ref] for ref in finding.evidence_ids if by_id[ref]["kind"] == "market"]
    breadth = [item for item in markets if item["facts"].get("stock_counts") or item["facts"].get("sample_warning")]
    if breadth and (mismatch := _breadth_mismatch(finding.text, breadth)):
        return mismatch
    for item in markets:
        facts = item["facts"]
        if not facts.get("review_status"):
            continue
        if all(by_id[key]["kind"] in {"market", "sector_rotation"} for key in finding.evidence_ids):
            for clause in re.split(r"[，。；！？\n]", finding.text):
                if (_INDEX_WEIGHT_ATTRIBUTION.search(clause)
                        and not re.search(r"无法|不能|不足以|未能|尚无|尚缺|缺少|未证实|是否|有待|可能|假设|若", clause)):
                    return "保留指数涨跌、广度和同日宽基对照。确认权重股实际拖累或贡献需要成分权重及贡献证据。"
        if _REVIEW_AMOUNT_AS_TURNOVER_RATE.search(finding.text):
            return "复盘的倍数是同样本当日成交额相对前五个交易日均值的倍数。换手率使用百分比口径。"
        coverage = facts.get("daily_kline_coverage") or {}
        for match in _REVIEW_DAY_KLINE_COUNT.finditer(finding.text):
            label = match["label"]
            count = int(match["count"].replace(",", "").replace("，", ""))
            # 单写「基准」时，仅拦截把日 K 实际计数写作基准的情况。
            if label == "基准" and count != coverage.get("actual_count"):
                continue
            expected = coverage.get("actual_count" if "实际计数" in label else "baseline_count")
            if expected is not None and count != expected:
                return f"复盘证据的{label}为 {expected} 只，按日 K 覆盖字段分别取实际计数与覆盖基准。"
    return ""


def _review_market_measurements(facts: dict[str, Any]) -> str:
    """使用宿主核验的值和固定口径生成正文数据说明。"""
    lines = []
    multiple = (facts["metrics"].get("same_sample_daily_amount_multiple") or {}).get("value")
    if type(multiple) in (int, float) and isfinite(multiple):
        lines.append(f"同样本当日成交额为前五个交易日均值的 {multiple:.3f} 倍。")
    coverage = facts.get("daily_kline_coverage") or {}
    count, baseline, ratio = coverage.get("actual_count"), coverage.get("baseline_count"), coverage.get("ratio")
    if type(count) is int and type(baseline) is int and baseline > 0:
        result = f"日 K 实际计数 {count} 只，覆盖基准 {baseline} 只"
        if type(ratio) in (int, float) and isfinite(ratio):
            result += f"，覆盖率 {ratio:.2%}"
        lines.append(result + "。")
    return "".join(lines)


def _supports(finding: AnalysisFinding, by_id: dict[str, dict[str, Any]]) -> bool:
    """按原始资料能力校验主张；当前接入的索引与行情均不能确认事件因果。"""
    cited = [by_id[key] for key in finding.evidence_ids]
    kinds = {item["kind"] for item in cited}
    if kinds == {"task_results"}:
        metrics = {item["facts"]["metric"] for item in cited}
        return (finding.claim_type in {"observation", "comparison"}
                or finding.claim_type == "fundamental" and bool(metrics & FINANCIAL.keys())
                or finding.claim_type == "price" and bool(metrics & {"last_price", "open", "close", "high", "low", "change_pct"}))
    if finding.claim_type == "hypothesis":
        return ("sector" in kinds and bool(kinds & {"sector_news", "sector_filings"})) or (
            bool(kinds & _PRICE_READS) and bool(kinds - _PRICE_READS - {"holdings"})
        )
    if finding.claim_type == "fund_flow":
        return any(item["kind"] == "sector_rotation" and any(
            type(window.get("net_inflow_cny")) in (int, float) for window in item["facts"].get("windows", [])
        ) for item in cited)
    # 同一份资料可包含多个可比较值，比较对象和口径由独立核验逐条确认。
    required = {"price": _TREND_PRICE_READS | {"sector_benchmark", "sector_member_sample"},
                "guidance": _TREND_PRICE_READS,
                "continuation": _TREND_PRICE_READS, "account": {"holdings"},
                "event": {"news", "disclosure", "reports", "report_excerpt", "sector_news", "sector_filings", "review_event", "web_search"},
                "fundamental": {"financial"}, "macro": {"macro"}}
    if finding.claim_type == "comparison" and kinds <= {"sector_news", "sector_filings", "web_search", "report_excerpt"}:
        return False
    return finding.claim_type != "cause" and (finding.claim_type not in required or bool(kinds & required[finding.claim_type]))


def rank_returns(plan: AnalysisPlan, evidence: list[dict[str, Any]], symbols: list[str],
                 missing: list[str]) -> tuple[str, str, list[str]]:
    """只有全范围、同来源、同交易窗口的完整收盘序列才可选出后续标的。并列保留。"""
    rows = [item for item in evidence if item["kind"] == "kline" and item["subject"] in symbols]
    windows = {(row["source"], row["facts"]["price_basis"], row["facts"]["period"],
                row["facts"]["calendar_id"]) for row in rows}
    gaps = list(missing)
    for row in rows:
        facts = row["facts"]
        # 同批收盘凭据可单独支持收益，跨日高低价仍可能不可比。
        if facts.get("price_comparison_note") and facts.get("close_change_pct") is None:
            gaps.append(f"{row['subject']} 缺少共同复权基准或同批收盘凭据。")
        if facts.get("partial_dates") or facts.get("period_coverage"):
            gaps.append(f"{row['subject']} 的日线未完整覆盖所问交易日。")
    if (gaps or not symbols or {row["subject"] for row in rows} != set(symbols) or len(windows) != 1
            or any(not row["facts"]["price_basis"] or row["facts"]["period"] != "1d"
                   or row["facts"]["bars"] != (plan.count or 0) + 1 for row in rows)):
        return "partial", "无法比较完整范围内的区间收益。" + " ".join(gaps or ["需要同口径、同交易日的完整日线。"]), []
    values = {row["subject"]: row["facts"]["last_close"] / row["facts"]["first_close"] - 1 for row in rows}
    extreme = (min if plan.rank_by == "lowest_return" else max)(values.values())
    selected = [code for code in symbols if values[code] == extreme]
    facts = rows[0]["facts"]
    detail = "，".join(f"{code} {values[code]:+.2%}" for code in symbols)
    label = "最低" if plan.rank_by == "lowest_return" else "最高"
    return "completed", (f"区间收益{label}的是 {'、'.join(selected)}。"
                         f"比较区间为 {facts['start']} 至 {facts['end']}，"
                         f"按 {plan.count} 个交易日的收盘价变化计算。\n\n"
                         f"{detail}。数据来源 {rows[0]['source']}。"), selected


def format_analysis_limitations(limitations: list[str]) -> str:
    """用短段落说明实际影响结论的资料缺口。"""
    sentences = (_INLINE_EVIDENCE_ID.sub("", line).strip() for line in dict.fromkeys(limitations))
    return " ".join(line if line.endswith(("。", "？", "！")) else f"{line}。" for line in sentences if line)


def render_macd_reading(evidence: list[dict[str, Any]], *, interpret: bool) -> str:
    """逐行绑定标的、交易日和来源，按各自零轴与信号线的位置归纳同向表现。"""
    from client.services.chat_fact_summary import external_text
    from client.services.market_aggregate import INDEX_CODES

    names = dict(INDEX_CODES)
    table = ["| 证券代码 | 截止交易日 | 样本根数 | DIF | DEA | MACD 柱 | 来源 |",
             "| --- | --- | ---: | ---: | ---: | ---: | --- |"]
    groups: dict[str, list[str]] = {}
    for row in evidence:
        facts = row["facts"]
        if row["kind"] != "kline" or not (indicator := facts.get("macd")):
            continue
        code = row["subject"]
        name = names.get(code, code)
        label = f"{name}（{code}）" if code in names else code
        dif, dea, histogram = indicator["dif"], indicator["dea"], indicator["histogram"]
        table.append(f"| {label} | {facts['end']} | {facts['bars']} | {dif:.4f} | {dea:.4f} | "
                     f"{histogram:.4f} | {external_text(row['source'])} |")
        position = ("两线均在零轴下方" if max(dif, dea) < 0 else "两线均在零轴上方" if min(dif, dea) > 0
                    else "两线分处零轴两侧" if dif * dea < 0 else "有线位于零轴")
        relation = "DIF 高于 DEA，柱值为正" if histogram > 0 else "DIF 低于 DEA，柱值为负" if histogram < 0 else "柱值为零"
        groups.setdefault(f"{position}，{relation}", []).append(name)
    if not groups:
        return ""
    paragraphs = []
    if interpret:
        paragraphs.append("。".join(f"{'、'.join(members)}{reading}" for reading, members in groups.items()) + "。")
        paragraphs.append("DIF 的正负反映 12 期均线在 26 期均线之上还是之下。柱值的正负反映当前均线差与其 9 期平滑值的关系。判断交叉发生在哪一天，还要比较前一期。")
    paragraphs.extend(["\n".join(table), "参数为 12、26、9，柱值为 2 ×（DIF − DEA）。"])
    return "\n\n".join(paragraphs)


def _reviewed_daily_rows(findings: list[AnalysisFinding], symbols: list[str]) -> dict[str, list[DailyDisplay]]:
    """用复核通过的算式排版；已有表格只有在各行数值均可由算式覆盖时才合并。"""
    rows: dict[str, list[DailyDisplay]] = {code: [] for code in symbols}
    remaining = []
    for finding in findings:
        if finding._daily_display and all(code in rows for code, _ in finding._daily_display):
            for code, entry in finding._daily_display:
                rows[code].append(entry)
        else:
            remaining.append(finding)
    if not all(rows.values()):
        return {}
    date_or_number = re.compile(r"\d{4}-\d{2}-\d{2}|[−-]?\d+(?:\.\d+)?")

    def values(text: str) -> set[str | Decimal]:
        return {token if token.count("-") == 2 else Decimal(token.replace("−", "-"))
                for token in date_or_number.findall(text)}

    for finding in remaining:
        lines = [line.strip() for line in finding.text.splitlines() if line.strip()]
        if len(lines) < 3 or not all(line.startswith("|") and line.endswith("|") for line in lines):
            return {}
        for line in lines[2:]:
            matches = [code for code in rows if code in line]
            if len(matches) != 1:
                return {}
            code = matches[0]
            if not values(line.replace(code, "")) <= values(" ".join(item.detail for item in rows[code])):
                return {}
    return rows


def deliver_analysis(answer: AnalysisAnswer, evidence: list[dict[str, Any]], missing: list[str],
                     symbols: list[str], *, plan: AnalysisPlan | None = None,
                     excerpts: dict[str, str] | None = None,
                     summary: list[dict[str, Any]] | None = None,
                     daily_display: dict[str, list[DailyDisplay]] | None = None) -> tuple[str, str]:
    """核对引用和证券覆盖，依次展示结论、关键依据和缺口。"""
    by_id = {item["id"]: item for item in evidence}
    if not _citations_valid(answer.findings, set(by_id)):
        raise ValueError("分析引用了未提供的证据，或返回了空结论")
    limitations = list(dict.fromkeys([*(text.strip() for text in answer.limitations if text.strip()), *missing]))
    supported = [item for item in answer.findings if _supports(item, by_id)]
    if (answer._unresolved_calculation and plan and plan.read_kinds == {"kline"} and symbols and not missing
            and set(symbols) <= {row["subject"] for row in evidence if row["kind"] == "kline"
                                 and complete_daily_bars(row["facts"], allow_single=True)}):
        return "no_data", "已取得日线，但没能核实这次比较的日期和计算结果。请重试，或分开询问每一项。"
    if len(supported) != len(answer.findings):
        limitations.append("部分判断缺少能支持该类结论的原始证据，已省略。")
    used = {ref for finding in supported for ref in finding.evidence_ids}
    if plan and plan.read_kinds == {"task_results"}:
        sources = {row["source_task_id"] for row in evidence}
        if not any({by_id[ref]["source_task_id"] for ref in finding.evidence_ids} == sources for finding in supported):
            limitations.append("联合判断尚未同时引用所有前置查询，只能列出已核实的部分。")
    if plan and "report_excerpt" in plan.read_kinds:
        for code in symbols:
            cited = {by_id[ref]["kind"] for ref in used if by_id[ref]["subject"] == code}
            required = plan.read_kinds & _STOCK_READS
            if required <= cited and not any(
                required <= {by_id[ref]["kind"] for ref in finding.evidence_ids if by_id[ref]["subject"] == code}
                for finding in supported
            ):
                limitations.append(f"{code} 的研报和实际数据尚未在同一条判断中交叉核对。")
            for kind in sorted(required - cited):
                if not any(code in gap and _TOOLS[kind][1] in gap for gap in limitations):
                    limitations.append(f"{code} 缺少经复核引用的{_TOOLS[kind][1]}，这部分尚未核实。")
    if plan and plan.trend_continuation and supported and used.isdisjoint(plan.trend_evidence_ids(evidence, symbols)):
        reason = "所问对象的走势尚无通过核验的结论。"
        if excerpts is not None:
            excerpts["gap"] = reason
        return "partial", "\n\n".join(filter(None, (reason, format_analysis_limitations(limitations))))
    if plan and symbols and any(read.kind in _PRICE_READS for read in plan.reads):
        priced = {by_id[ref]["subject"] for ref in used if by_id[ref]["kind"] in _PRICE_READS}
        available_prices = {row["subject"] for row in evidence if row["kind"] in _PRICE_READS}
        uncovered_prices = [code for code in symbols if code not in priced
                            and (not plan.snapshot_portfolio or code in available_prices)]
        if uncovered_prices:
            limitations.append(f"{'、'.join(uncovered_prices)} 的走势尚缺有引用的价格证据，无法解释这部分走势。")
    if not supported:
        if not answer.findings and (answer.status != "insufficient" or not limitations):
            raise ValueError("分析未交付有效结论或证据缺口")
        reason = format_analysis_limitations(limitations)
        return "no_data", f"现有证据不足以回答这项分析。\n\n{reason}"
    covered = {by_id[ref]["subject"] for ref in used}
    for ref in used:
        item = by_id[ref]
        if item["kind"] == "holdings":
            covered.update(row["stock_code"] for row in item["facts"]["positions"])
        elif item["kind"] == "market":
            covered.update(row["code"] for row in item["facts"].get("indices") or []
                           if isinstance(row, dict) and isinstance(row.get("code"), str))
    uncovered = [code for code in symbols if code not in covered]
    if uncovered:
        limitations.append(f"结论未引用 {'、'.join(uncovered)} 的个别证券证据。")
    if answer.status != "answered" and not limitations:
        raise ValueError("部分答复须说明尚未回答的内容")
    if daily_display is not None and not limitations and symbols and plan and plan.read_kinds == {"kline"}:
        daily_display.update(_reviewed_daily_rows(supported, symbols))
    lead_findings: list[AnalysisFinding] = []
    if plan and plan.answer_points:
        lead_findings.append(supported[0])
        covered_points = set(supported[0].answer_points)
        for finding in supported[1:]:
            points = set(finding.answer_points) - covered_points
            if points and len(lead_findings) < 4:
                lead_findings.append(finding)
                covered_points.update(points)
        if len(lead_findings) < 2:
            lead_findings = supported[:3]
        supported = [*lead_findings, *(item for item in supported if item not in lead_findings)]
    paragraphs = []
    lead_count = 1
    rotation_refs: dict[str, None] = {}
    review_refs: dict[str, None] = {}
    review_measurements: dict[str, None] = {}
    pending_review = False
    retrospective_rotation = False
    for index, finding in enumerate(supported, 1):
        paragraph = _INLINE_EVIDENCE_ID.sub("", finding.text).strip()
        if finding.claim_type == "hypothesis":
            paragraph = "以下解释仍待验证。" + paragraph
        if finding.claim_type == "guidance" and finding.reconsider_when:
            paragraph += " " + finding.reconsider_when
        if plan and "report_excerpt" in plan.read_kinds:
            # 研报出处由下方的证据编号生成，避免模型重复附上网址或另填未经核对的链接。
            paragraph = re.sub(r"\[([^\]\n]*)\]\([^\n)]*\)", r"\1", paragraph)
            paragraph = re.sub(r"<?https?://[^\s<>，。；！？、（）]+>?", "见所附来源", paragraph, flags=re.I)
        links = []
        for ref in dict.fromkeys(finding.evidence_ids):
            item = by_id[ref]
            label = _TOOLS[item["kind"]][1] if item["kind"] in _TOOLS else "资料"
            paragraph = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(ref)}(?=(?:同时)?(?:显示|记录|表明|提供|返回|给出|为))",
                               label, paragraph)
            if item["facts"].get("review_status"):
                pending_review |= item["facts"]["review_status"] == "waiting"
                if link := review_link(item["facts"]["trade_date"]):
                    review_refs[link] = None
                if item["kind"] == "market" and (measurements := _review_market_measurements(item["facts"])):
                    review_measurements[measurements] = None
            if item["kind"] == "report_excerpt":
                url = item["facts"]["url"]
                links.append(f"[研报 · {item['as_of']}](<{url}>)")
                observe.record("analysis.report_citation", data={"evidence_id": ref,
                               "chunk_id": item["facts"]["chunk_id"], "stock_code": item["subject"], "url": url})
            elif item["kind"] in {"sector_news", "sector_filings", "web_search"}:
                url = item["facts"]["url"]
                published = item["facts"].get("published_at", item["as_of"])
                links.append(f"[{urlsplit(url).hostname} · {published}]({url})")
            elif item["kind"] == "financial" and (filing := item["facts"].get("publication")):
                links.append(f"[巨潮公告 · {filing['date']}]({filing['url']})")
            elif item["kind"] == "sector_rotation":
                retrospective_rotation |= item["facts"].get("retrospective") is True
                subject = item["subject"].replace("[", "［").replace("]", "］")
                if link := rotation_link(item["facts"].get("evidence_link"), f"板块轮动 · {subject}"):
                    rotation_refs[link] = None
            elif item["kind"] == "brief_check":
                for key, label in (("baseline_link", "晨报原证据"), ("evidence_link", "今日证据"), ("intraday_link", "盘中观察")):
                    if link := rotation_link(item["facts"].get(key), f"{item['subject']} · {label}"):
                        rotation_refs[link] = None
            elif item["kind"] == "disclosure" and item["facts"].get("review_status") and (
                    url := item["facts"].get("url")):
                links.append(f"[公告原文]({url})")
        if summary is not None and index <= 6:
            refs = [by_id[ref] for ref in dict.fromkeys(finding.evidence_ids)]
            if not any(item["kind"] in {"report_excerpt", "web_search", "sector_news", "sector_filings", "news"}
                       for item in refs) and not re.search(r"https?://|[<>]|\]\(", paragraph, re.I):
                summary.append({"序号": index, "结论": " ".join(paragraph.split())[:220], "依据": [
                    {"编号": row["id"], "来源": row["kind"], "对象": row["subject"][:60], "时点": row["as_of"]}
                    for row in refs[:4]]})
        if links:
            paragraph += " " + " · ".join(dict.fromkeys(links))
        paragraphs.append(paragraph)
        if index <= len(lead_findings) and sum(len(part) for part in paragraphs) <= 480:
            lead_count = len(paragraphs)
        if conditions := finding.conditions:
            paragraphs.append(" ".join((conditions.checkpoint, conditions.confirm, conditions.weaken)))
    if plan and plan.include_macd:
        if table := render_macd_reading(evidence, interpret=False):
            paragraphs.append(table)
    if close_note := daily_close_source_note([item for item in evidence if item["id"] in used]):
        paragraphs.append(close_note)
    paragraphs.extend(review_measurements)
    if retrospective_rotation:
        paragraphs.append("引用包含事后发布的日终归档，适用于历史复盘。")
    if rotation_refs:
        paragraphs.append(" · ".join(rotation_refs))
    if pending_review:
        paragraphs.append("以上引用含已核验的同日分项，正式复盘仍待发布。")
    if review_refs:
        paragraphs.append(" · ".join(review_refs))
    if reason := format_analysis_limitations(limitations):
        paragraphs.append(reason)
    public_sources = []
    for item in evidence:
        if item["kind"] == "web_search" and item["id"] not in used:
            title = " ".join(item["facts"]["title"].split()).translate(str.maketrans("[]<>", "［］＜＞"))
            url = item["facts"]["url"]
            published = item["facts"].get("published_at", item["as_of"])
            public_sources.append(f"[{title} · {published}](<{url}>)")
    if public_sources:
        paragraphs.append("本轮查阅的公开资料\n\n" + "\n\n".join(public_sources))
    if excerpts is not None:
        excerpts["lead"] = "\n\n".join(paragraphs[:lead_count])
        if reason:
            excerpts["gap"] = reason
    text = "\n\n".join(paragraphs)
    return ("partial" if answer.status != "answered" or limitations else "completed"), text
