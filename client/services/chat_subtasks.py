"""自由文本的拆分、子任务执行及逐项交付（106-SPEC）。"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from difflib import get_close_matches
from hashlib import sha256
from math import isfinite
from time import monotonic, time
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, ValidationInfo, model_validator
from pydantic_core import PydanticCustomError

from client.app.chat_evidence import session_history_source
from client.app.chat_access import active as active_identity
from client.app.chat_budget import max_tool_rounds
from client.app.chat_progress import market_tool_progress
from client.app.plan_flow_api import prepare_plan_confirmation
from client.services import analysis_web_search
from client.services.stock_indicator_views import view as indicator_view
from client.services.stock_indicators import TOOL as INDICATOR_TOOL
from client.services.market_indicator_contract import TOOL as MARKET_INDICATOR_TOOL
from client.services.market_stock_selection import TOOL as STOCK_SELECTION_TOOL
from client.services.stock_move_explanation import TOOL as STOCK_MOVE_TOOL
from client.services.operating_indicator_contract import TOOL as OPERATING_INDICATOR_TOOL
from client.services.company_event_contract import TOOL as COMPANY_EVENT_TOOL
from client.services.chat_etf_holdings import TOOL as ETF_HOLDINGS_TOOL
from client.services.chat_company_ir import TOOL as COMPANY_IR_TOOL
from client.services.stock_unlock_reduction_contract import TOOL as STOCK_UNLOCK_REDUCTION_TOOL
from client.services.chat_daily import (
    DailyDisplay, DailyItem, asks_price_difference_in_cents, bind_daily_items, complete_daily_bars, daily_arguments, daily_delivery,
)
from client.services.chat_dates import historical_market_dates, market_date_scope, referenced_market_dates, requested_clock
from client.services.chat_limits import ChatLimitError, ChatLimits
from client.services.chat_attachment import bind_model_images, current_images
from client.services.chat_prompts import ChatPromptConfigurationError, chat_prompt_snapshot
from client.services.chat_specialists import CorrectionVotes, DraftReview, SpecialistReview, daily_context
from client.infra import execution_evidence as observe
from client.infra.agent_observability import (
    current_trace, record_chat_outcomes, record_chat_route, record_clarification, record_host_tool,
)
from client.services.chat_analysis import (
    AnalysisAnswer, AnalysisAnswerProposal, AnalysisAudit, AnalysisAuditProposal, AnalysisPlan, AnalysisPlanProposal,
    AnalysisRead, AnalysisReview, AnalysisReviewProposal, ReportReviewPlan, SectorAmbiguity,
    collect_analysis, daily_check_results, daily_close_count, daily_condition_answer, daily_condition_fields, daily_sample_count,
    daily_window_delivery,
    daily_prompt_evidence, daily_sum_intervals, deliver_analysis,
    excludes_first_session, exclusive_close_date,
    format_analysis_limitations, needs_stock, portfolio_valuation, rank_returns,
    daily_close_source_note, daily_close_supplement_window, read_daily_close_supplement, read_catalogue, render_macd_reading,
    indicator_evidence, requested_cutoff, review_link, rotation_link, stock_close_chart, stock_close_draft_evidence,
)
from client.services.chat_fact_summary import (
    dated_news, external_text as _external_text, fact_summary, market_details, market_overview_for_agent, missing_price_summary,
    independent_benchmarks, quote_columns, quote_table, review_crosscheck_question, sector_snapshot_reading,
    sector_week_comparison, stock_breadth_counts, wants_table, week_close_records,
)
from client.services.chat_market_readout import market_week_readout, measured_answer, sector_snapshot_calculations
from client.services.sector_news import collect_sector_news
from client.services.data_source import normalize_stock_code
from client.services.market_quote_time import VERIFIED_CLOSE
from client.services.market_review import INDEX_CODES
from client.services.report_dates import POSTCLOSE_START, closed_trade_window
from client.services.stock_mention import parse_stock_mentions, symbol_key
from client.services.trading_calendar import get_calendar
from client.tools.query_freshness import now_beijing
from client.tools.turn_calls import (
    SIMILAR_SCOPE_UNSUPPORTED, TurnCalls, bind_similar_history_scope, current_turn_calls, effective_arguments,
    local_read_arguments, local_role_reads,
)
from client.workflow.trade_plan_flow import PlanStockRequired

logger = logging.getLogger(__name__)
_REPORT_INDEX_TOOL = "get_report_data"
_STOCK_KINDS = {"quote", "news", "disclosure", "kline", "bar_math", "daily_bars", "plan", "plan_read", "report_index", "stock_move"}
_TOOLS = {"quote": INDICATOR_TOOL, "market": "get_market_overview",
          "market_indicator": MARKET_INDICATOR_TOOL,
          "operating_indicator": OPERATING_INDICATOR_TOOL,
          "company_event": COMPANY_EVENT_TOOL,
          "etf_holdings": ETF_HOLDINGS_TOOL,
          "stock_unlock_reduction": STOCK_UNLOCK_REDUCTION_TOOL,
          "company_ir": COMPANY_IR_TOOL,
          "stock_selection": STOCK_SELECTION_TOOL,
          "stock_move": STOCK_MOVE_TOOL,
          "sector_rotation": "get_sector_rotation", "morning_brief": "get_morning_brief",
          "post_market_review": "get_post_market_review",
          "bar_math": INDICATOR_TOOL, "daily_bars": INDICATOR_TOOL,
          "kline": INDICATOR_TOOL, "news": "get_stock_news", "account": "get_portfolio",
          "portfolio_review": "get_portfolio", "portfolio_guidance": "get_portfolio",
          "order_read": "get_today_orders", "deal_read": "get_today_deals",
          "plan_read": "get_trade_plan", "disclosure": INDICATOR_TOOL,
          "report_index": _REPORT_INDEX_TOOL, "web": "web_search"}
_LABEL = {"quote": "实时报价", "market": "大盘", "kline": "K 线", "news": "个股新闻",
          "market_indicator": "股票、板块与指数指标查询",
          "operating_indicator": "上市公司分部经营数据查询",
          "company_event": "上市公司事项进展查询",
          "etf_holdings": "ETF 对比与持仓穿透",
          "stock_unlock_reduction": "个股解禁与股东减持查询",
          "company_ir": "机构调研与管理层问答",
          "stock_selection": "行情分析选股",
          "stock_move": "个股涨跌解读",
          "bar_math": "日线差额", "daily_bars": "日线读数与计算",
          "sector_rotation": "板块轮动", "morning_brief": "盘前晨报",
          "post_market_review": "盘后复盘",
          "account": "账户与持仓", "plan": "交易计划", "plan_read": "当前生效计划", "disclosure": "公司公告",
          "portfolio_review": "持仓结构", "portfolio_guidance": "持仓操作建议",
          "order_read": "今日委托", "deal_read": "今日成交",
          "analysis": "综合分析", "role": "专业任务", "direct": "答复", "clarify": "需要澄清", "trade_unsupported": "实盘操作",
          "report_index": "研报索引", "web": "联网搜索"}
_ACTIVITY_KINDS = {"order_read", "deal_read"}
_PORTFOLIO_KINDS = {"portfolio_review", "portfolio_guidance"}
HOST_READ_TOOLS = frozenset({"read_benchmark_market", "fetch_concept_history", "get_public_daily_closes",
                             "get_archived_stock_candidates"})
_PRIVATE_KINDS = {"account"} | _ACTIVITY_KINDS | _PORTFOLIO_KINDS
_ACCOUNT_KINDS = _PRIVATE_KINDS | {"plan_read", "plan"}
_WEB_COMMAND = re.compile(r"联网搜索[：:][ \t]*([^\r\n\x00-\x1f\x7f]{1,200})")
_PRIVATE_WEB_SCOPE = re.compile(r"(?:我(?:的)?|本人|本机|个人)[^，。！？；\n]{0,10}(?:账户|持仓|余额|委托|成交明细|交易记录|密钥)")
_MARKET_WEB_SUBJECT = re.compile(r"板块|概念|行业|指数|行情|走势|收盘|涨跌|K\s*线", re.IGNORECASE)
_COUNTEREXAMPLE_REQUEST = re.compile(r"(?:^|[，,。；;！？!?\n])\s*(?:并|再|同时)?(?:请)?(?:给出|指出|找出|举出|提供)(?:一个|首个|具体的?)?反例")
_NO_PUBLIC_LOOKUP = re.compile(r"(?:不(?:要|用)?|无需|禁止|请勿)\s*(?:联网|上网|搜索公网|访问(?:公开网络|公网)|(?:连|连接|访问|查阅|使用)外部(?:来源|资料|数据|服务|网络))|(?:只|仅)(?:能)?(?:在|从|查|看|用|使用)(?:本地|本机|离线)")
_CURRENT_WEEK = re.compile(r"(?:这(?:个)?|本|当)(?:周|星期|礼拜)|周初|周内|本礼拜|\b(?:this week|week[- ]to[- ]date|wtd)\b", re.I)
_MARKET_SOURCE_INTRO = r"(?:只|仅)(?:凭|根据|依据|基于|用|使用|看|有|以|(?:把|将)(?=[^，,。！？；;\n]{1,40}(?:视为|看成|当成|当作|作为)))"
_LIMITED_MARKET_SOURCE = re.compile(_MARKET_SOURCE_INTRO + r"[^。！？；\n]{0,55}(?:报价|快照|(?:单|一|这|那)笔行情|日线|日\s*K|K\s*线)"
                                    r"|(?:不查|不要查|不查询)(?:其他|其它|别的)(?:数据|资料)", re.I)
_DETAIL_ONLY = re.compile(
    r"(?:只|仅)(?:要|需(?:要)?|给|看|列|展示|输出|返回|保留)[^，。；\n]{0,35}"
    r"(?:明细|清单|列表|表格|原表|排行|榜单|原始数据|数据行|数字|点位|开高低收|家数)"
    r"|(?:只要|只给|仅需)(?:数据|报价)(?=$|[，。])"
    r"|(?:表格|明细|原表|排行|数据行)(?:即可|就好|就行)"
    r"|(?:不要|不用|不必|无需|省略|跳过)(?:任何|文字)?(?:总结|解读|小结|说明)"
    r"|\b(?:no (?:summary|commentary)|(?:table|data|numbers) only|only (?:the )?(?:table|data|numbers))\b", re.I)
_REPORT_WIDE_SCOPE = re.compile(
    r"全市场|全行业|整个行业|全板块|跨(?:公司|标的|证券|个股)|不限于|"
    r"(?:不限|不限定)(?:标的|公司|个股|股票|证券)|(?:市场|行业|板块)范围内"
)
_CN_TZ = timezone(timedelta(hours=8))
_Emit = Callable[[dict[str, Any]], None]
_ASK_FOR_INTENTS = "请根据刚才的问题，给我几个可能的理解"
_LATIN_WORD = re.compile(r"[a-zA-Z]{2,}")
_LATIN_SECTOR = re.compile(r"(?<![a-zA-Z0-9])([a-zA-Z][a-zA-Z0-9-]{1,24})\s*(?:概念)?板块")
_OPEN_LOOK = re.compile(r"(?:能不能|能|可以|麻烦|请|帮忙|帮我|给我|你|先|再|想)*"
                        r"(?:看|瞅|瞧)(?:看|瞅|瞧|一眼|一下|下)?(?:呗|吧|吗|嘛|啊|呀|呢)*[？?！!。\s]*")
_SECTOR_CORRECTION = re.compile(
    r"(?:(?:我(?:说|指)的是|我的意思是)\s*[\w-]+?板块|"
    r"(?:是)?\s*[\w-]+?板块\s*[，,。]?\s*(?:刚才)?(?:我)?(?:打|写|输|说)错(?:字)?了)[。！!\s]*"
)
_TERM_CORRECTION = re.compile(
    r"(?:我其实想问|其实我(?:是)?想问|我是想问|我想问的是|我想问)[，,：:\s]*"
    r"(?P<term>[\w· -]{1,40}?)(?:是什么意思|是什么|什么意思|是啥意思|是啥|啥意思)[？?。\s]*"
)
_BARE_SECTOR = re.compile(
    r"(?:我|请|麻烦|帮我|想|要|需要|先|就|其实|应该|说的|指的|是|换成|今天|今日|现在|"
    r"看(?:一下|一眼|看|下)?|瞅(?:一眼|瞅|下)?|查(?:一下|查|下)?|聊聊|说说|了解(?:一下)?)*"
    r"@(?:概念|行业|板块|这块|今天|今日|现在|的|内容|情况|概况|行情|表现|咋样|怎么样|怎样|如何|呢|呗|吧|呀|啊)*"
)


def _bare_sector_request(message: str, name: str) -> bool:
    """只认完整的看板块短问或改名。任何额外的区间、比较、决策等要求都保留给原计划。"""
    if not name:
        return False
    compact = re.sub(r"[\s。，,？！!?“”‘’「」]", "", message).casefold()
    compact = re.sub(r"(?:刚才)?(?:我)?(?:打|写|输|说)错(?:字)?了", "", compact)
    focus = name.casefold().removesuffix("板块") or name.casefold()
    return focus in compact and bool(_BARE_SECTOR.fullmatch(compact.replace(focus, "@", 1)))


class _RoleRun(Protocol):
    """派发普通角色或限定证券范围的研报正文检索。"""

    async def __call__(self, role: str, question: str, emit: _Emit, *, report_stock: str | None = None,
                       memory_context: str = "") -> str:
        """返回角色交付文本。"""


class ResearchEvidenceUnavailable(ValueError):
    """研报任务没有得到可溯源的原文结论。"""


class _TruncatedStageOutput(ValueError):
    """供应商明确报告本次模型输出达到长度上限。"""


class _RouteFormatError(ValueError):
    """供应商已返回路由正文，但无法按候选任务结构读取。"""


def explicit_web_query(message: str) -> str:
    """只提取独立用户命令中的单行关键词，历史和模型输出不提供授权。"""
    command = _WEB_COMMAND.fullmatch(message.strip())
    return command[1].strip() if command else ""


class RotationQuery(BaseModel):
    """普通对话的板块轮动查询参数，由宿主解释相对日期和板块名称。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    mode: Literal["daily", "intraday"] = "daily"
    trade_date: str = Field(default="", pattern=r"^(|today|yesterday|previous_session|[0-9]{4}-[0-9]{2}-[0-9]{2})$")
    group: Literal["all", "industry", "concept"] = "all"
    window: Literal[1, 3, 5, 10, 20] = 5
    board_id: str = Field(default="", max_length=100)
    board_name: str = Field(default="", max_length=80)
    slot: str = Field(default="", pattern=r"^(|(?:[01][0-9]|2[0-3]):[0-5][0-9])$")
    version: str = Field(default="", max_length=80)
    limit: int = Field(default=8, ge=1, le=20)
    signal: Literal["", "all", "strengthening", "continuing", "cooling", "divergence"] = ""
    fund_version: str = Field(default="", pattern=r"^(|fund-r[0-9]{1,20})$")
    profile: Literal["brief", "analysis"] = "brief"
    metric: Literal["return", "fund_flow"] = "return"
    direction: Literal["up", "down"] = "up"
    board_names: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=4)
    known_at: str = Field(default="", max_length=48)
    include_timeline: bool = False

    @model_validator(mode="after")
    def validate_parameters(self) -> RotationQuery:
        """拒绝互相冲突的板块标识、时点和版本。"""
        if sum(bool(value) for value in (self.board_name, self.board_names, self.board_id)) > 1:
            raise ValueError("板块名称、名称清单和代码只能填写一项")
        if (self.mode == "daily" and self.slot) or (self.mode == "intraday" and self.version):
            raise ValueError("盘中时点和日终版本必须用于对应模式")
        if self.mode != "daily" and (self.signal or self.fund_version or self.profile != "brief"
                                     or self.metric != "return" or self.direction != "up"):
            raise ValueError("变化、价资排行和多窗口证据仅供日终查询使用")
        if self.trade_date and self.trade_date[0].isdigit():
            date.fromisoformat(self.trade_date)
        if self.known_at and datetime.fromisoformat(self.known_at).utcoffset() is None:
            raise ValueError("轮动归档可见时点必须包含时区")
        return self

    def arguments(self, today: date) -> dict[str, Any]:
        """把相对日期转换为本轮固定的北京时间日期。"""
        extra = {"signal", "fund_version", "profile", "metric", "direction", "board_names", "known_at"}
        arguments = self.model_dump(exclude=extra | {"board_name", "include_timeline"})
        arguments.update(self.model_dump(include=extra, exclude_defaults=True))
        if self.trade_date == "today" or (not self.trade_date and self.mode == "intraday" and not self.known_at):
            arguments["trade_date"] = today.isoformat()
        elif self.trade_date == "yesterday":
            arguments["trade_date"] = (today - timedelta(days=1)).isoformat()
        elif self.trade_date == "previous_session":
            days = get_calendar().verified_days().days
            if not days or not days[0] < today <= days[-1]:
                raise ValueError("当前交易日历不足以核实上一交易日")
            arguments["trade_date"] = max(day for day in days if day < today).isoformat()
        return arguments


class PostMarketReviewQuery(BaseModel):
    """公开复盘查询由宿主固定日期、可见时间和投影范围。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    trade_date: str = Field(default="", pattern=r"^(|today|previous_session|\d{4}-\d{2}-\d{2})$")
    sections: list[Literal["market", "rotation", "brief_check", "events"]] = Field(
        default_factory=lambda: ["market", "rotation", "brief_check"], min_length=1, max_length=4,
    )
    board_names: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=4)
    known_at: str = Field(default="", max_length=48)

    @model_validator(mode="after")
    def check_parameters(self) -> PostMarketReviewQuery:
        """日期和截止时间必须能按交易日口径解析。"""
        if self.trade_date and self.trade_date[0].isdigit():
            date.fromisoformat(self.trade_date)
        if self.known_at and datetime.fromisoformat(self.known_at).utcoffset() is None:
            raise ValueError("盘后复盘可见时点须包含时区")
        if len(set(self.sections)) != len(self.sections):
            raise ValueError("盘后复盘分项不可重复")
        return self

    def arguments(self, now: datetime, target: str | None = None) -> dict[str, Any]:
        """标准化同轮参数，交由只读工具复用。"""
        cutoff = datetime.fromisoformat(self.known_at).astimezone(_CN_TZ) if self.known_at else now
        if self.trade_date == "today":
            chosen = cutoff.date().isoformat()
        elif self.trade_date == "previous_session":
            chosen = RotationQuery(trade_date="previous_session").arguments(cutoff.date())["trade_date"]
        else:
            chosen = self.trade_date or target or ""
        return {"trade_date": chosen, "sections": sorted(self.sections),
                "board_names": sorted(set(self.board_names)) or None,
                "known_at": cutoff.isoformat() if self.known_at else ""}


class SectorTermClarification(BaseModel):
    """板块称呼有歧义时，区分解释某个概念与按用户原拼写查行情。"""

    # Agently 将嵌套必填键提升为每项路由的必填键；只在模型实际提供该对象时校验两个字段。
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)
    term: str = Field(default="", min_length=1, max_length=60, description="逐字复制用户所写的板块称呼，不含‘板块’二字")
    meanings: list[Annotated[str, Field(min_length=1, max_length=30)]] = Field(
        default_factory=list, min_length=1, max_length=2, description="一个或两个可能的中文概念名，每项单独一个。按原拼写查询另有按钮",
    )

    def replies(self) -> dict[str, str | None]:
        """以完整按钮文字绑定操作；空值表示按原名查找。"""
        return {**{f"解释{meaning}是什么意思": meaning for meaning in self.meanings}, f"按“{self.term}”查同名板块": None}


_BarPriceField = Literal["open", "high", "low", "close"]
_BarTradeDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]


class BarMathProposal(BaseModel):
    """模型可按任务类型提交日线减法候选字段。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    trade_date: _BarTradeDate | None = Field(default=None, description="指定交易日，不能改为邻近交易日")
    left: _BarPriceField | None = Field(default=None, description="被减数的价格字段")
    right: _BarPriceField | None = Field(default=None, description="减数的价格字段")


class BarMathQuery(BarMathProposal):
    """执行同一根个股日线的减法前，校验三项必填参数。"""

    trade_date: _BarTradeDate = Field()
    left: _BarPriceField = Field()
    right: _BarPriceField = Field()

    @model_validator(mode="after")
    def validate_trade_date(self) -> BarMathQuery:
        """日期须是有效的公历日期。"""
        date.fromisoformat(self.trade_date)
        return self


class _TaskFields(BaseModel):
    """子任务的公共字段。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    report_evidence: Literal["index", "content"] | None = Field(
        default=None, description="索引元数据选 index，核对研报原文、事实、观点或出处选 content，其他任务省略",
    )
    kind: Literal[
        "quote", "market", "kline", "bar_math", "daily_bars", "news", "disclosure", "account", "plan", "plan_read",
        "portfolio_review", "portfolio_guidance", "order_read", "deal_read",
        "analysis", "report_index", "role", "direct", "clarify", "trade_unsupported", "web", "sector_rotation", "morning_brief",
        "post_market_review", "market_indicator", "operating_indicator", "stock_selection", "stock_move", "company_event", "etf_holdings",
        "stock_unlock_reduction", "company_ir",
    ]
    question: str = Field(min_length=1, max_length=600)
    after_read: str = Field(default="", max_length=220, exclude_if=lambda value: not value,
        description="仅 daily_bars 的 series，明细已是完整交付填 values_only，否则逐字摘录读数后还要完成的目标")
    memory_request: str = Field(default="", max_length=200, description="仅在用户明确要求用本人过往规则或偏好时，逐字摘录该项原话")
    source_clause: str = Field(default="", max_length=1000,
                               description="逐字摘录本轮对应事项的连续原文。只有指定澄清续接可以引用原请求")
    stock: str | None = Field(default=None, max_length=60)
    move_intraday: bool = Field(default=False, description="仅 stock_move 明确问一只股票的盘中分时变化时为真")
    period: Literal["1d", "1w", "1M", "1Q", "1Y"] | None = None
    count: int | None = Field(default=None, ge=1, le=500)
    scope: Literal["asset", "positions", "summary", "all"] | None = None
    concept: Literal["breadth", "quote_scope", "financial_dates", "research_index", "review_crosscheck", "index_coverage", "close_position"] | None = None
    market_focus: Literal["breadth", "indices", "divergence"] | None = Field(default=None, description="只问涨跌家数、指数表，或问指数和家数为何可以不同向")
    role: Literal["charles-data", "zoe-analysis", "ethan-plans", "kris-risk"] | None = None
    answer: str | None = Field(default=None, max_length=2000)
    depends_on: list[int] = Field(default_factory=list, max_length=5, description="较早任务的一基序号")
    use_result: Literal["subjects", "evidence"] | None = None
    source_ref: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$",
                                  description="会话已核实结果的编号，与本轮原文分开填写")
    when_change: Literal["up_today", "down_today", "up_latest", "down_latest"] | None = None
    if_up: Literal["latest", "today"] | None = Field(default=None, description="仅有上涨条件的 news 可填写")
    explain: bool = False
    detail_only: str = Field(default="", max_length=180, description="只有明确排除解读才逐字摘录用户的格式限制，普通列举要求省略")
    investment_guidance: bool = Field(default=False, description="用户在本项明确请求投资决策时为真")
    guidance_request: str = Field(default="", max_length=400, description="逐字摘录本轮本项要求买卖、参与或调整持仓的原话")
    source_constraint: str = Field(default="", max_length=300, description="与 source_mode 成对填写。逐字引用本项一段连续的资料限制，不拼接分散原句")
    source_mode: Literal["selected", "local", "local_selected"] | None = Field(default=None,
        description="selected 仅用本项列出的资料，local 只用本地资料，local_selected 同时限制两者")
    resume_id: str | None = Field(default=None, max_length=32)
    clarification: str | None = Field(default=None, max_length=240, description="仅用于 kind=clarify，指出待确认的交付或对象")
    clarification_subjects: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=3,
        description="仅在 clarify 的对象确有歧义时填写两个或三个有上下文依据且互不相同的对象名称，其他情况省略",
    )
    clarification_intents: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=3,
        description="clarify 时给两三个贴近原话的短答复。外语词先按字面意思或原拼写消歧；一项只表达一种意思，不凭联想新增公司、市场或题材",
    )
    clarification_sector: SectorTermClarification | None = Field(
        default=None, description="不清楚外语板块称呼的含义时专用。提供原词和可能的概念，由应用分别生成解释与按原名查找的按钮",
    )
    clarification_input: Literal["source_text", "date", "number", "name"] | None = Field(
        default=None, description="仅缺用户的原文、日期、数值或已明确表示要补充的名称时填写。简称有歧义应提供候选",
    )
    all_plans: bool = False
    all_reports: bool = Field(default=False, description="正文核验明确按跨标的行业或主题检索时才为真")
    rotation: RotationQuery | None = None
    review: PostMarketReviewQuery | None = None
    brief_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="仅盘前晨报使用的报表交易日")
    holdings: Literal["all", "selected"] | None = Field(default=None, description="分析在 analysis 中填写持仓范围")
    ir_view: Literal["list", "detail", "topic", "compare"] | None = Field(default=None, description="仅 company_ir 使用的查询视图")
    ir_topic: str | None = Field(default=None, max_length=100, description="仅 company_ir，逐字摘录用户点名的话题")
    ir_institution: str | None = Field(default=None, max_length=100, description="仅 company_ir，逐字摘录用户点名的参与机构")


class TaskProposal(_TaskFields):
    """接收模型提出的候选参数，证据计划由宿主单独校验。"""

    analysis: AnalysisPlanProposal | None = None
    bar_math: BarMathProposal | None = Field(default=None, description="仅 bar_math 使用，一项只填一个交易日和一组减法字段")
    daily: list[dict[str, Any]] = Field(default_factory=list, max_length=12,
        description="仅 daily_bars 填写，每条含 operation、metric、trade_date，按需填 other_date、other_metric、price_basis、decimals、unit。")


class Task(_TaskFields):
    """执行前验证任务能力与参数组合。"""

    analysis: AnalysisPlan | None = None
    bar_math: BarMathQuery | None = None
    daily: list[DailyItem] = Field(default_factory=list, max_length=12)
    sector_overview: bool = False
    market_date: str | None = Field(default=None, exclude_if=lambda value: value is None)
    bound_subjects: list[str] = Field(default_factory=list, max_length=12)
    bound_private: bool = False
    prior_incomplete: bool = False

    @model_validator(mode="after")
    def validate_kind(self, info: ValidationInfo) -> Task:
        """校验类型与参数组合，防止附加字段改变其他能力。"""
        if not self.question.strip():
            raise ValueError("子问题不能为空")
        if self.after_read and (self.kind != "daily_bars" or self.after_read != "values_only"
                                or not any(item.operation == "series" for item in self.daily)):
            raise PydanticCustomError("daily_goal_scope", "已有读取无法独立完成本项。请保留其他子任务，改用 analysis 绑定本项原话")
        if self.detail_only and (info.context or {}).get("route_proposal"):
            if self.detail_only not in info.context.get("user_message", "") or not _DETAIL_ONLY.search(self.detail_only):
                self.detail_only = ""
        self.investment_guidance = bool(self.guidance_request and not self.detail_only)
        if self.kind == "portfolio_guidance":
            if self.investment_guidance:
                self.kind = "analysis"
                self.analysis = AnalysisPlan(holdings="selected" if self.stock else "all",
                    stocks=[self.stock] if self.stock else [], reads=[AnalysisRead(kind="quote")])
            else:
                self.kind = "portfolio_review"
        if self.kind == "market" and self.investment_guidance:
            self.kind = "analysis"
            self.market_focus = None
            self.analysis = AnalysisPlan(reads=[AnalysisRead(kind="market")])
        context = info.context or {}
        if (self.kind == "market" and self.market_focus in {None, "indices"} and not self.resume_id
                and not self.investment_guidance and context.get("route_proposal")
                and "最新快照" in self.question and "最新快照" in (message := context.get("user_message", ""))
                and not re.search(r"大盘|市场|主要指数|成分|家数|比较|对照|走势|区间", self.question)):
            # 单标的快照须核对模型分句中的完整指数代码确实出现在用户请求中。
            full_code = r"(?<!\d)[0-9]{6}\.(?:SH|SZ|BJ)(?![A-Z0-9])"
            proposed = set(re.findall(full_code, symbol_key(self.question)))
            requested = set(re.findall(full_code, symbol_key(message)))
            if len(proposed) == 1 and proposed <= requested and proposed <= dict(INDEX_CODES).keys():
                self.kind, self.stock, self.market_focus = "quote", proposed.pop(), None
        message = context.get("user_message", "")
        if (self.kind == "market" and self.market_focus and not self.resume_id
                and context.get("route_proposal") and isinstance(message, str)):
            context_text = message + "\n" + str(context.get("clarification_context") or "")
            focused = (
                self.market_focus == "indices" and re.search(r"指数|点位|点数", context_text)
                or self.market_focus == "breadth" and re.search(
                    r"涨跌家数|上涨家数|下跌家数|家数|涨跌分布|涨跌停|涨停|跌停|占比|多少(?:只|家)股票",
                    context_text)
                or self.market_focus == "divergence" and re.search(
                    r"背离|不同向|不同步|权重|指数.{0,8}(?:家数|个股)|(?:家数|个股).{0,8}指数", context_text))
            if not focused and re.search(r"市场|大盘|行情|走势|表现|怎么样", message):
                # 泛问行情时交付综合概览与分析，不缩成单一度量或一张指数表。
                self.market_focus = None
        if self.detail_only or self.kind not in {"market", "analysis"}:
            self.investment_guidance = False
        if self.investment_guidance and self.analysis:
            if self.analysis.rank_by:
                raise ValueError("排名与投资决策须分别交付，建议使用入选者的实际证据")
        if (context.get("route_proposal") and self.source_mode is None and self.analysis and self.analysis.snapshot_portfolio
                and re.fullmatch(r"(?:只|仅)(?:基于|用|看|根据|依据)(?:我|本人)?(?:的)?(?:当前|目前|现有)?(?:的)?持仓(?:快照)?",
                                 self.source_constraint)):
            self.source_mode = "selected"
        if bool(self.source_mode) != bool(self.source_constraint.strip()):
            raise ValueError("来源限制需要同时填写 source_mode 和用户原文 source_constraint。"
                             "只有回答范围要求、没有资料限制时同时省略这两项。")
        if self.kind == "direct" and self.source_ref in context.get("public_reference_ids", ()):
            # 仅改写已给出的公开答复时，不把模型附上的已有编号变成一次标的绑定。
            self.source_ref = None
        if self.source_ref and (self.kind != "analysis" or self.analysis is None or self.use_result
                                or self.stock or self.analysis.holdings or self.analysis.stocks):
            raise ValueError("会话结果仅供后续分析独立绑定标的")
        if self.source_ref and self.analysis and self.analysis.read_kinds == {"stock_candidates"} and (
            self.investment_guidance or self.guidance_request or self.analysis.focused_output or self.analysis.reads[0].count
        ):
            raise ValueError("解释既有选股结果时沿用原有数量，仅交付入选依据")
        if self.analysis and self.analysis.count_basis == "previous" and not self.source_ref:
            raise ValueError("复用上轮区间需要本会话的结果标识。没有 source_ref 时不得填写 count_basis=previous。"
                             "核对单日涨跌的前收请用 count_basis=bars 和 count=2。")
        if self.kind == "news" and self.count is not None and self.count > 50:
            raise ValueError("新闻数量不能超过 50")
        if self.kind == "role" and self.role is None:
            raise ValueError("专业任务必须指定角色")
        if self.brief_date is not None:
            if self.kind != "morning_brief":
                raise ValueError("盘前晨报日期仅用于晨报查询")
            date.fromisoformat(self.brief_date)
        if self.kind == "morning_brief" and (self.stock or self.role or self.use_result or (self.count or 0) > 4):
            raise ValueError("晨报使用公开板块归档，每类最多展示四个代表板块")
        if (self.kind == "bar_math") != (self.bar_math is not None):
            raise ValueError("定日日线减法须选择 bar_math 并填写日期、被减数和减数字段")
        if (self.kind == "daily_bars") != bool(self.daily):
            raise ValueError("指定日日线任务使用 daily_bars 和有序的 daily 问项")
        review_analysis = self.analysis is not None and "post_market_review" in self.analysis.read_kinds
        if (self.kind == "post_market_review" or review_analysis) != (self.review is not None):
            raise ValueError("盘后复盘查询或使用复盘证据的分析须填写 review")
        if self.review and (self.use_result or self.source_ref or self.holdings or self.role
                            or (self.analysis and self.analysis.holdings)
                            or (self.kind == "post_market_review" and self.stock)):
            raise ValueError("盘后复盘只读取公开市场范围")
        if review_analysis and self.analysis and self.review and self.analysis.date and self.review.trade_date:
            if self.analysis.date != self.review.trade_date:
                raise ValueError("复盘证据与分析必须使用同一目标日期")
        rotation_analysis = self.analysis is not None and "sector_rotation" in self.analysis.read_kinds
        if (self.kind == "sector_rotation" or rotation_analysis) != (self.rotation is not None):
            raise ValueError("板块轮动或使用轮动证据的分析填写 rotation，默认查询填写空对象")
        if rotation_analysis and self.analysis and self.rotation and (
            self.rotation.mode != "daily" or self.analysis.holdings or self.source_ref or self.use_result
            or (self.analysis.date and self.rotation.trade_date and self.analysis.date != self.rotation.trade_date)
        ):
            raise ValueError("日终轮动分析使用同一交易日，公开板块归档分析不能绑定账户或会话证券")
        # 单股、单一正文来源已有专门的检索入口，不能诱导模型添加用户未要求的资料。
        if (context.get("route_proposal") and self.kind == "analysis" and self.report_evidence == "content"
                and self.analysis and self.analysis.read_kinds == {"report_excerpt"} and len(self.analysis.reads) == 1
                and len(self.analysis.stocks) == 1 and self.stock in {None, self.analysis.stocks[0]}
                and not self.analysis.model_dump(exclude_defaults=True, exclude={"stocks", "reads"})
                and not self.analysis.reads[0].model_dump(exclude_defaults=True, exclude={"kind", "purpose"})
                and not self.investment_guidance and self.role in {None, "charles-data"}):
            self.stock = self.analysis.stocks[0]
            self.kind, self.role, self.analysis = "role", "charles-data", None
        reads_index = self.kind == "report_index" or bool(
            self.analysis and any(read.kind == "reports" for read in self.analysis.reads)
        )
        joint_report = self.analysis is not None and "report_excerpt" in self.analysis.read_kinds
        if joint_report and (
            self.report_evidence != "content" or reads_index or self.all_reports or self.source_ref or self.use_result
            or self.analysis.holdings or not self.analysis.stocks or self.analysis.rank_by or self.analysis.measurement
            or not self.analysis.read_kinds & {"financial", "quote", "kline", "intraday", "disclosure"}
        ):
            raise PydanticCustomError(
                "report_capability_mismatch", "仅核对研报正文用 role 和 charles-data。仅当用户要求结合其他资料时，"
                "才用 analysis 指定公开证券、content、report_excerpt 和所需的财务、公告或行情资料，禁止自行扩大范围。",
            )
        if self.report_evidence == "content" and not joint_report and (self.kind, self.role) != ("role", "charles-data"):
            raise PydanticCustomError(
                "report_capability_mismatch", "研报正文核验必须选择 charles-data 专业任务，研报索引只提供元数据",
            )
        if self.report_evidence == "index" and not reads_index:
            raise PydanticCustomError(
                "report_capability_mismatch", "索引资料需要 report_index 或含 reports 读取的综合分析",
            )
        if reads_index and self.report_evidence != "index" and (
            self.kind == "report_index" or (info.context or {}).get("route_proposal")
        ):
            raise PydanticCustomError(
                "report_capability_mismatch", "只查研报元数据才可声明 index 并读取 reports，正文核验需要 content",
            )
        if self.all_reports and (self.report_evidence != "content" or self.stock is not None):
            raise PydanticCustomError(
                "report_capability_mismatch", "跨标的研报检索只用于正文核验，不能同时指定单个证券",
            )
        if self.kind == "report_index" and self.count is not None and self.count > 100:
            raise ValueError("研报索引数量不能超过 100")
        if (self.kind == "analysis") != (self.analysis is not None):
            raise ValueError("综合分析必须独立指定证据计划及标的清单")
        if self.analysis and (self.source_ref or self.use_result) and any(read.required for read in self.analysis.reads):
            raise ValueError("以指定板块为主体的分析不能绑定其他任务的证券结果")
        if self.holdings:
            if self.analysis is None or self.holdings != self.analysis.holdings:
                raise ValueError("综合分析的持仓范围字段互相冲突")
            self.holdings = None
        if self.analysis is not None:
            for name in ("period", "count"):
                proposed, planned = getattr(self, name), getattr(self.analysis, name)
                if proposed is not None and planned is not None and proposed != planned:
                    raise ValueError("综合分析的 K 线参数互相冲突")
                if planned is not None:
                    setattr(self, name, planned)
            if self.analysis.comparison_window == "requested" and not (
                self.analysis.start_date or self.analysis.count_basis == "previous"
                or (self.count and (self.count >= 2 or self.analysis.count_basis == "returns"))
            ):
                raise ValueError("指定区间比较必须填写起始日期或可计算的根数。两个收盘价用 count=2、count_basis=bars；N 个收盘间隔用 count=N、count_basis=returns")
        if self.analysis is not None and self.stock:
            def stock_key(value: str) -> str:
                return normalize_stock_code(value) or value.strip().upper()

            if stock_key(self.stock) not in {stock_key(stock) for stock in self.analysis.stocks}:
                raise ValueError("综合分析的证券字段互相冲突")
            self.stock = None
        if self.kind == "direct" and not (self.answer or "").strip():
            raise ValueError("直接答复缺少正文")
        if self.kind == "clarify" and self.clarification_sector:
            # 这类卡片的点击操作已由原词与概念确定，两者都要经过下方的范围校验。
            self.clarification_intents = []
            if not (self.clarification or "").strip():
                self.clarification = f"你说的“{self.clarification_sector.term}”指哪种意思？"
        if self.kind == "clarify" and not (self.clarification or "").strip():
            raise ValueError("意图澄清缺少问题")
        if self.clarification is not None and self.kind != "clarify":
            raise ValueError("仅意图澄清项可附带澄清问题")
        modes = sum(map(bool, (self.clarification_subjects, self.clarification_intents, self.clarification_sector,
                               self.clarification_input)))
        if modes and (self.kind != "clarify" or modes > 1):
            raise ValueError("澄清项只选择一种答复方式：上下文对象、模型推测或需手填的确切信息")
        if self.kind == "clarify" and not modes and (info.context or {}).get("route_proposal"):
            raise ValueError("请把两三个可点选的理解填入 clarification_intents；已知多个对象用 clarification_subjects，"
                             "仅缺原文、日期、数值或用户明确要补的名称用 clarification_input")
        if sector := self.clarification_sector:
            sector.term = sector.term.strip()
            sector.meanings = [meaning.strip() for meaning in sector.meanings]
            if (info.context or {}).get("route_proposal"):
                sector.meanings = [re.sub(r"(?<=.)(?:相关(?:概念)?|[（(][^（）()]*?(?:拼写|错拼)[^（）()]*[）)])$", "", meaning)
                                   for meaning in sector.meanings]
            if (not sector.term or not sector.term.isprintable() or len(set(sector.meanings)) != len(sector.meanings)
                    or any(not meaning or not meaning.isprintable() or re.search(r"[、，,/；;]|(?<=.)或(?=.)", meaning)
                           or re.fullmatch(re.escape(sector.term) + r"\s*(原词|原名|本身)?", meaning, re.IGNORECASE)
                           for meaning in sector.meanings)):
                raise ValueError("clarification_sector 每项只填一个不同的完整概念名称，例如分两项列出两个概念")
            if (info.context or {}).get("route_proposal"):
                source = info.context.get("user_message", "") + "\n" + info.context.get("clarification_context", "")
                if sector.term not in source:
                    raise ValueError("clarification_sector.term 须使用原拼写，可能的纠错只能作为解释方向")
        if self.clarification_subjects or self.clarification_intents:
            choices = self.clarification_subjects or self.clarification_intents
            choices[:] = [choice.strip() for choice in choices]
            if (len(choices) < 2 or any(not choice or not choice.isprintable() for choice in choices)
                    or len({choice.casefold() for choice in choices}) != len(choices)):
                raise ValueError("澄清选项须有两个或三个不同的简短答复")
            if self.clarification_intents and info.context:
                original_words = _LATIN_WORD.findall(info.context.get("user_message", "").lower())
                known = set(_LATIN_WORD.findall(info.context.get("clarification_context", "").lower()))
                for choice in choices:
                    if original_words and re.search(r"打错|写错|拼错|输错|笔误|想打的是", choice):
                        proposed = _LATIN_WORD.findall(choice.lower())
                        if any(word not in known and not get_close_matches(word, original_words, n=1, cutoff=0.65)
                               and not (len(word) == 2 and word[::-1] in original_words) for word in proposed):
                            raise ValueError("拼写纠正须接近用户输入或引用会话已提到的简称。缺少依据时请按原词查或询问其含义")
        if self.resume_id and self.depends_on:
            raise ValueError("仅独立任务可以发起续接")
        if self.all_plans and (self.kind != "plan_read" or (self.stock or "").strip()):
            raise ValueError("查询全部计划不能同时指定单个标的")
        if (self.use_result == "evidence") != bool(self.analysis and "task_results" in self.analysis.read_kinds):
            raise ValueError("使用前项实际读数时必须同时指定 evidence 和 task_results")
        if self.use_result == "evidence" and (
            (len(set(self.depends_on)) < 2 and not (self.bound_subjects or self.prior_incomplete))
            or len(set(self.depends_on)) != len(self.depends_on)
            or self.when_change or self.investment_guidance or self.memory_request
        ):
            raise ValueError("联合判断仅用于比较本轮至少两项独立公开读数")
        if (context.get("route_proposal") and self.kind == "news" and not self.if_up
                and self.when_change in {"up_latest", "up_today"}):
            self.if_up = "today" if self.when_change == "up_today" else "latest"
            self.when_change = None
        if self.use_result:
            if not self.depends_on or self.kind != "analysis" or self.analysis is None or self.if_up:
                raise PydanticCustomError("unsupported_dependency", "结果绑定仅适用于有前置项的分析")
            if self.stock or self.analysis.stocks or self.analysis.holdings:
                raise ValueError("结果绑定的标的必须来自前置任务")
            if self.when_change and len(self.depends_on) != 1:
                raise ValueError("涨跌条件需要一项前置报价")
        elif self.when_change or ((self.depends_on or self.if_up) and (
            self.kind != "news" or not self.if_up or len(self.depends_on) != 1
        )):
            raise PydanticCustomError("unsupported_dependency", "仅个股新闻支持以一项报价作为上涨条件")
        return self


class TurnPlanProposal(BaseModel):
    """模型只产出候选项，业务约束由应用校验并记录。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[TaskProposal] = Field(max_length=6)


def _combine_move_with_postclose(tasks: list[Task], asked: str, symbols: dict[str, str]) -> list[Task]:
    """同股复盘中的盘后材料单列是答复格式，保留整句去核对该材料。"""
    if (len(tasks) != 2 or {item.kind for item in tasks} != {"stock_move", "disclosure"}
            or any(item.depends_on or item.resume_id or item.source_ref or item.use_result for item in tasks)
            or not re.search(r"盘后[^。；;！？?]{0,65}单列|单列[^。；;！？?]{0,65}盘后", asked)
            or re.search(r"另外(?:查|再查)|另查|单独查|分别(?:查|查询)", asked)):
        return tasks
    move, disclosure = sorted(tasks, key=lambda item: item.kind != "stock_move")
    if (move.source_mode, move.source_constraint) != (disclosure.source_mode, disclosure.source_constraint):
        return tasks
    quoted = symbol_key(asked)
    mentioned = {code for name, code in symbols.items() if symbol_key(name) in quoted}
    subjects = {symbols.get(symbol_key(item.stock), symbol_key(item.stock)) for item in tasks if item.stock}
    if len(subjects) > 1 or len(mentioned) > 1 or not (subjects or mentioned) or (
        mentioned and subjects and mentioned != subjects
    ):
        return tasks
    return [move.model_copy(update={"question": asked[:600], "source_clause": "",
                                    "stock": move.stock or disclosure.stock or next(iter(mentioned))})]


def _original_excerpt(text: str, source: str) -> str:
    """还原模型折行前的连续原句，只容纳空白差异，保留用户原有用词。"""
    if text in source or not text.strip():
        return text
    match = re.search(r"\s*".join(map(re.escape, text.split())), source)
    return match[0] if match else text


def _snapshot_date(proposed: str, dates: tuple[str, ...]) -> str:
    """优先保留完整交易日。只有月日唯一时才可校正年份。"""
    if proposed in dates:
        return proposed
    matches = [day for day in dates if day[5:] == proposed[5:]]
    if len(matches) != 1:
        raise ValueError("独立快照日期必须能唯一对应本项原话。请核对年份、月份与日期。")
    return matches[0]


def _market_snapshot_dates(clause: str, original: str, today: date) -> tuple[str, ...]:
    """大盘快照按原问日期和已核验交易日历确定所需的全部交易日。"""
    dates = referenced_market_dates(clause, original, today, include_relative=True)
    if re.search(r"[上前](?:一(?:个)?|个)交易日", clause):
        anchor = date.fromisoformat(dates[-1]) if dates else today
        previous, = closed_trade_window(anchor - timedelta(days=1), 1, now=now_beijing())
        if previous.isoformat() not in dates:
            dates += (previous.isoformat(),)
    return dates


def _bind_market_dates(tasks: list[Task], original: str, today: date, history: str) -> None:
    """将大盘直查限定在用户说出的各个交易日，复合日期必须逐日覆盖。"""
    covered: dict[tuple[tuple[str, ...], str | None], set[str]] = {}
    for task in tasks:
        if task.kind != "market":
            continue
        task.market_date = None
        clause = task.source_clause if len(tasks) > 1 and task.source_clause else original
        clause = market_date_scope(clause, original)
        if requested_clock(clause, today):
            raise ValueError("大盘快照无法还原指定时刻，请用 analysis 核对所需时点。")
        dates = _market_snapshot_dates(clause, original, today)
        if not dates and re.search(r"同一?(?:个)?(?:交易日|天|日)|(?:这|那)一?(?:天|日)|当[天日]", clause):
            dates = referenced_market_dates(clause, f"{history}\n{original}", today, include_relative=True)
            if not dates:
                raise ValueError("大盘快照所指的日期不唯一，请根据原话确认日期或提出澄清。")
        if not dates:
            continue
        if len(dates) == 1 and (task.source_clause or len(tasks) == 1):
            task.market_date = dates[0]
        elif len(proposed := _market_snapshot_dates(task.question, "", today)) == 1:
            task.market_date = _snapshot_date(proposed[0], dates)
        else:
            raise ValueError("每项大盘直查须明确一个日期，多个日期可用 analysis 逐日填 market.trade_date。")
        covered.setdefault((dates, task.market_focus), set()).add(task.market_date)
    if any(set(days) != seen for (days, _), seen in covered.items()):
        raise ValueError("大盘快照未覆盖原问的全部日期，请逐日查询或用 analysis 逐日填 market.trade_date。")


class TurnPlan(BaseModel):
    """一次结构化请求返回的子任务清单。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[Task] = Field(max_length=6)
    _route_repairs: int = PrivateAttr(default=0)

    @model_validator(mode="before")
    @classmethod
    def bind_market_scopes(cls, value: Any, info: ValidationInfo) -> Any:
        """在校验行情计划前绑定明确的快照、区间和同轮时间引用。"""
        context = info.context or {}
        rows = value.get("tasks") if isinstance(value, dict) else None
        original = context.get("user_message") or ""
        if not context.get("route_proposal") or not original or not isinstance(rows, list):
            return value
        today = now_beijing().date()
        normalized = []
        for task in rows:
            plan = task.get("analysis") if isinstance(task, dict) else None
            if not isinstance(plan, dict):
                normalized.append(task)
                continue
            clause = task.get("source_clause") or (original if len(rows) == 1 else "")
            if not clause or clause not in original:
                normalized.append(task)
                continue
            updated = {**plan}
            kinds = {r.get("kind") for r in plan.get("reads") or [] if isinstance(r, dict)}
            steps = plan.get("daily_steps") or []
            points = plan.get("answer_points") or []
            if kinds == {"kline"} and isinstance(points, list) and isinstance(steps, list) and all(
                    isinstance(step, dict) and type(step.get("point")) is int for step in steps):
                uses_previous = any(step.get("other_at") == "previous" for step in steps)
                if uses_previous and not excludes_first_session(clause) and any(
                        _permits_prior_close(part.strip()) for part in re.split(r"[。！？；;，,\n]", clause)):
                    updated["first_day_change"] = True
                used_points = {step["point"] for step in steps}
                indexes = [i for i, point in enumerate(points, 1)
                           if i in used_points or not isinstance(point, str)
                           or (excerpt := _original_excerpt(point, original)) not in original
                           or not (_daily_presentation_only(excerpt)
                                   or uses_previous and _permits_prior_close(excerpt))]
                if indexes and used_points <= set(indexes) and len(indexes) < len(points):
                    point_numbers = {old: new for new, old in enumerate(indexes, 1)}
                    updated["answer_points"] = [points[i - 1] for i in indexes]
                    if steps:
                        updated["daily_steps"] = [{**step, "point": point_numbers[step["point"]]} for step in steps]
            if not kinds or not kinds <= {"kline", "market", "sector", "sector_benchmark"}:
                normalized.append(task)
                continue
            dates = (_market_snapshot_dates(market_date_scope(clause, original), original, today) if kinds == {"market"}
                     else referenced_market_dates(clause, original, today))
            if (plan.get("daily_steps") and kinds == {"kline"}
                    and re.search(r"(?:日|号|\d)(?:收盘)?\s*(?:至|到|—|～|~|\s-\s)", clause)):
                literal_days = historical_market_dates(clause, today)
                if len(literal_days) == 2 and literal_days[0] < literal_days[1]:
                    # 有明确起止的窗口只按原话与交易日历取数，模型无需再估算根数。
                    updated["start_date"], updated["date"] = literal_days
                    updated["count"] = None
                    updated["reads"] = [{**read, "count": None, "window_bars": None} if isinstance(read, dict) else read
                                        for read in plan["reads"]]
            sectors = {r.get("focus") for r in plan.get("reads") or []
                       if isinstance(r, dict) and r.get("kind") == "sector" and r.get("focus")}
            # 多个独立行情对象必须经过合并交付。单个日期上的同比较由现有行情任务解释。
            benchmarks = plan.get("benchmarks") or []
            if (not updated.get("answer_points") and 2 <= len(clause) <= 220 and
                    (len(sectors) > 1 or sectors and benchmarks or len(benchmarks) > 3)):
                updated["answer_points"] = [clause]
            single_date = (len(dates) == 1 and not plan.get("start_date") and not plan.get("count") and not task.get("count")
                           and not re.search(r"区间|累计|过去|近期|最近|以来|期间|多日|这段|[本上这]周|连续", clause))
            if single_date and (kinds == {"market"} or not updated.get("date")):
                updated["date"] = dates[0]
            if single_date and sectors and not (plan.get("trend_continuation") or plan.get("sector_trend_summary")):
                if plan.get("comparison_window") == "requested" and plan.get("count_basis") != "previous":
                    updated["comparison_window"] = None
                updated["reads"] = [
                    {**read, "snapshot": True} if isinstance(read, dict) and read.get("kind") == "sector"
                    and read.get("focus") and not read.get("window_bars") else read
                    for read in plan.get("reads") or []
                ]
            normalized.append({**task, "analysis": updated})
        return {**value, "tasks": normalized}

    @model_validator(mode="before")
    @classmethod
    def normalize_daily_plan(cls, value: Any, info: ValidationInfo) -> Any:
        """合并同股多问；同一完整窗口的末日判断沿用分析取证。"""
        ctx = info.context or {}
        rows = value.get("tasks") if isinstance(value, dict) else None
        if (not ctx.get("route_proposal") or ctx.get("original_request")
                or not isinstance(rows, list) or not rows
                or not all(isinstance(r, dict) and r.get("kind") in {"daily_bars", "analysis"} for r in rows)
                or not any(r["kind"] == "daily_bars" for r in rows)):
            return value
        question = ctx.get("user_message") or ""
        symbols = ctx.get("candidate_symbols") or {}
        if ctx.get("clarification_context"):
            # 近期用户消息也用于理解澄清。只有完整原问自足的独立读数允许继续分析。
            row = rows[0]
            read_fields = {"kind", "stock", "question", "source_clause", "daily", "after_read",
                           "source_mode", "source_constraint"}
            if (len(rows) != 1 or ctx.get("pending_kinds") or row["kind"] != "daily_bars"
                    or not row.get("after_read") or row["after_read"] == "values_only"
                    or row.get("source_clause") != question or row.get("question") != question
                    or any(item for key, item in row.items() if key not in read_fields)
                    or _DETAIL_ONLY.search(question)
                    or row["after_read"] not in question and not _asks_daily_comparison(question)
                    or re.search(r"上[轮次文]|刚才|前述|同上|(?:不(?:要|用|再)?|别|勿|无需)\s*(?:查|看|比|算|分析)", question)):
                return value
            literal = symbol_key(question)
            symbols = {key: code for key, code in ctx.get("current_symbols", symbols).items()
                       if key and symbol_key(key) in literal}
            if len(set(symbols.values())) != 1:
                return value
        codes = list(dict.fromkeys(symbols.values()))
        named_indices = [code for code, name in INDEX_CODES if code in question or name in question.replace(" ", "")]
        proposed_indices = {row.get("stock") for row in rows if row.get("kind") == "daily_bars"}
        if not named_indices and proposed_indices and proposed_indices <= dict(INDEX_CODES).keys():
            named_indices = sorted(proposed_indices)
        benchmark_codes = named_indices if not codes or set(codes) <= dict(INDEX_CODES).keys() else []
        codes = benchmark_codes or codes
        if not question or not 1 <= len(codes) <= 2:
            return value
        today = now_beijing().date()
        days = historical_market_dates(question, today)
        if not days or requested_cutoff(question, today):
            return value
        sources = set()
        for row in rows:
            plan = row.get("analysis") or {}
            if (row.get("depends_on") or row.get("source_ref") or row.get("resume_id")
                    or row.get("guidance_request") or row.get("memory_request") or row.get("detail_only")
                    or row.get("source_clause") and row["source_clause"] not in question
                    or not isinstance(plan, dict) or any(plan.get(k) for k in (
                        "benchmarks", "holdings", "review_request", "focused_output", "trend_continuation", "causal_attribution"))
                    or any(not isinstance(read, dict) or read.get("kind") != "kline" for read in plan.get("reads") or [])
                    or any(stock not in codes and _analysis_stock_code(stock, symbols, question) not in codes
                           for stock in [row.get("stock"), *(plan.get("stocks") or [])] if stock)):
                return value
            if row.get("source_constraint") or row.get("source_mode"):
                sources.add((row.get("source_mode"), row.get("source_constraint")))
        if len(sources) > 1:
            return value
        mode, constraint = next(iter(sources), (None, ""))
        if bool(mode) != bool(constraint) or constraint and constraint not in question:
            return value
        source = {"source_mode": mode, "source_constraint": constraint}
        # 同一窗口的多字段序列也可能只是计算的输入。没有明确交付为明细时保留原问供分析。
        daily = [item for row in rows for item in row.get("daily") or []]
        if (len(days) == 2 and len(question) <= 600
                and all(row["kind"] == "daily_bars" and row.get("daily") for row in rows)
                and all(isinstance(item, dict) for item in daily)
                and len({item.get("price_basis") for item in daily}) == 1):
            start, end = sorted(days)
            goals = list(dict.fromkeys(row["after_read"] for row in rows
                                       if row.get("after_read") and row["after_read"] != "values_only"))
            series = all(item.get("operation") == "series" and (item.get("trade_date"), item.get("other_date")) == (start, end)
                         for item in daily)
            expanded = (len(codes) == 1 and (goals or len(rows) > 1)
                        and all(row.get("after_read") != "values_only" and row.get("source_clause") for row in rows)
                        and all(item.get("operation") == "read" and isinstance(item.get("trade_date"), str)
                                and start <= item["trade_date"] <= end for item in daily)
                        and all(len(dates := {item["trade_date"] for item in row["daily"]}) >= 3
                                and {start, end} <= dates for row in rows))
            if expanded or (series and (goals or (len({item.get("metric") for item in daily}) > 1
                                      and any(row.get("after_read") != "values_only" for row in rows)))):
                requested = {row.get("stock") if row.get("stock") in codes else
                             _analysis_stock_code(row.get("stock") or "", symbols, question) for row in rows}
                literal = symbol_key(question)
                named = {code for key, code in symbols.items() if key and symbol_key(key) in literal}
                named.update(code for code, name in INDEX_CODES if code in literal or name in literal)
                if requested != set(codes) or not requested <= named:
                    return value
                if any(goal not in question for goal in goals):
                    # 只认定仍有后续问题。改述中的日期、标的和其他指令没有授权效力。
                    observe.record("routing.daily_goal_bound", data={"reason": "nonliteral_goal", "task_count": len(rows)})
                    goals = []
                points = goals or ([question] if len(question) <= 220 else [])
                if expanded and not goals:
                    clauses = list(dict.fromkeys(row["source_clause"] for row in rows
                                                if 2 <= len(row["source_clause"]) <= 220))
                    if len(clauses) > 1:
                        points = clauses
                return {**value, "tasks": [{"kind": "analysis", "question": question, "source_clause": question, **source,
                    "analysis": {("benchmarks" if benchmark_codes else "stocks"): codes, "reads": [{"kind": "kline"}],
                                 "count_basis": "bars", "start_date": start, "date": end,
                                 "judgment_request": question, "answer_points": points}}]}
        if any(row.get("after_read") and row["after_read"] != "values_only" for row in rows):
            return value
        dependent_days = any(item.get(field) and item[field] not in days
                             for row in rows for item in row.get("daily") or [] if isinstance(item, dict)
                             for field in ("trade_date", "other_date"))
        relative_operands = dependent_days and bool(re.search(r"前一|上一|倒数|最后|区间.{0,8}(?:最高|最低|均价)", question))
        if len(benchmark_codes) == 1 and all(row["kind"] == "daily_bars" for row in rows) and len(question) <= 600:
            # 指数有自己的日线数据通道。保留日期和原始交付要求再执行。
            points = list(dict.fromkeys(row.get("source_clause") or question for row in rows))
            moves = any(item.get("operation") == "change_pct" or item.get("unit") == "%"
                        for row in rows for item in row.get("daily") or [] if isinstance(item, dict))
            return {**value, "tasks": [{"kind": "analysis", "question": question, "source_clause": question, **source,
                "analysis": {"benchmarks": benchmark_codes, "reads": [{"kind": "kline"}], "start_date": min(days),
                             "date": max(days), "first_day_change": moves or "涨跌幅" in question,
                             "answer_points": [point for point in points if 2 <= len(point) <= 220]}}]}
        if (len(days) >= 2 and days[0] < days[1] and all(days[0] <= day <= days[1] for day in days)
                and len(question) <= 600 and re.search(r"(?:日|号|\d)(?:收盘)?\s*(?:至|到|—)", question)
                and (relative_operands or (
                    re.search(r"是否|有没有|是不是|有没|对调|收复|反包|顺序.{0,5}一致|哪条|了?吗|了?么", question)
                    and (_asks_daily_comparison(question) or len(re.findall(r"是否|有没有|是不是|[？?]", question)) >= 2
                         or re.search(r"收复|反包", question)
                         or "成交量" in question and re.search(r"条件|哪条|同时|至少|两成|放量|缩量", question))))):
            # 路由已选定同一批日线。把其依赖的比较和条件保留为一个联合判断。
            points = list(dict.fromkeys(row.get("source_clause") or question for row in rows))
            points = [point for point in points if 2 <= len(point) <= 220][:6]
            return {**value, "tasks": [{"kind": "analysis", "question": question, "source_clause": question, **source,
                "analysis": {("benchmarks" if benchmark_codes else "stocks"): codes,
                             "reads": [{"kind": "kline"}], "count_basis": "bars",
                             "start_date": days[0], "date": days[1], "judgment_request": question, "answer_points": points}}]}
        if len(codes) != 1 or benchmark_codes:
            return value
        code = codes[0]
        count = daily_sample_count(question)
        if (len(days) == 1 and count and len(daily_condition_fields(question)) >= 2
                and not re.search(r"未复权|不复权|原始(?:日线|收盘)|盘中|周线|月线|为什么|原因|新闻|公告|财报", question)):
            return {**value, "tasks": [{"kind": "analysis", "question": question, "source_clause": question, **source,
                  "analysis": {"stocks": [code], "reads": [{"kind": "kline"}], "count_basis": "bars",
                               "count": count, "date": days[0], "judgment_request": question}}]}
        if len(rows) > 1 and all(row["kind"] == "daily_bars" and row.get("daily") for row in rows):
            items = []
            for row in rows:
                for item in row["daily"]:
                    if item not in items:
                        items.append(item)
            return {**value, "tasks": [{"kind": "daily_bars", "question": question, "source_clause": question,
                                        "stock": code, "daily": items, **source}]}
        return value

    @model_validator(mode="before")
    @classmethod
    def clarify_unspecified_week(cls, value: Any, info: ValidationInfo) -> Any:
        """用户要求同一周对照却未给出周次时，保留原始限制并只追问日期。"""
        context = info.context or {}
        rows = value.get("tasks") if isinstance(value, dict) else None
        if not context.get("route_proposal") or not isinstance(rows, list) or len(rows) != 1:
            return value
        row = rows[0]
        if not isinstance(row, dict) or row.get("kind") != "analysis" or not isinstance(row.get("analysis"), dict):
            return value
        message = context.get("user_message") or ""
        if not re.search(r"同一(?:个)?周|同周(?:窗|区间|对照|比较)", message):
            return value
        scope = "\n".join((context.get("clarification_context") or "", context.get("original_request") or "", message))
        if (_CURRENT_WEEK.search(scope) or re.search(r"(?:上|下|前|后|最近|近|过去|第)[个一二三四五六七八九十\d]*(?:周|星期|礼拜)"
                r"|\d{1,4}[-/.月年]\d{1,2}|(?:上|本|下)月|今天|昨天|昨日", scope)):
            return value
        analysis = row["analysis"]
        if not (analysis.get("benchmarks") or any(isinstance(r, dict) and r.get("kind") == "sector_benchmark"
                                                   for r in analysis.get("reads") or [])):
            return value
        task = {key: row[key] for key in ("source_mode", "source_constraint", "source_clause", "resume_id") if key in row}
        task.update(kind="clarify", question=message[:600], clarification_input="date",
                    clarification="你想核对哪一周？请给出起止日期，或给出那一周中的一个日期。两边会按同一时段核对，缺哪一端就标明哪一端。")
        return {**value, "tasks": [task]}

    @model_validator(mode="after")
    def validate_dependencies(self, info: ValidationInfo) -> TurnPlan:
        """按能力验证有向依赖，禁止前向、自引用和未授权的输出类型。"""
        if (info.context or {}).get("suggestions_only") and not (
            len(self.tasks) == 1 and self.tasks[0].kind == "clarify"
            and (self.tasks[0].clarification_subjects or self.tasks[0].clarification_intents or self.tasks[0].clarification_sector)
        ):
            raise ValueError("用户只请求生成澄清选项，本轮只返回一个带有候选的 clarify，不派发查询")
        context = info.context or {}
        asked = context.get("user_message") or ""
        if context.get("route_proposal"):
            self.tasks = _combine_move_with_postclose(self.tasks, asked, context.get("candidate_symbols") or {})
        if context.get("route_proposal") and re.search(r"(?:跑赢|跑输|相对涨跌|相对收益).{0,35}百分点", asked):
            for i, item in enumerate(self.tasks):
                analysis = item.analysis
                if (item.kind == "analysis" and analysis and "sector_benchmark" in analysis.read_kinds
                        and analysis.read_kinds <= {"sector", "sector_benchmark", "market", "kline", "quote"}
                        and not (analysis.holdings or analysis.trend_continuation or item.depends_on or item.guidance_request)
                        and not re.search(r"原因|为什么|为何|解释|分析|建议|预计|预测|展望|接下来", item.source_clause or asked)):
                    self.tasks[i] = Task(kind="market_indicator", question=item.question, source_clause=item.source_clause,
                                         source_constraint=item.source_constraint, source_mode=item.source_mode)
        if (context.get("route_proposal") and len(self.tasks) > 1
                and self.tasks[0].kind in {"market_indicator", "operating_indicator"} and all(
                    t.kind == self.tasks[0].kind and not (t.depends_on or t.resume_id or t.use_result) for t in self.tasks)):
            if self.tasks[0].kind == "market_indicator":
                self.tasks = [Task(kind="market_indicator", question=context["user_message"][:600])]
            else:
                first = self.tasks[0]
                restriction = next((t for t in self.tasks if t.source_constraint), first)
                self.tasks = [Task(kind="operating_indicator", question=context["user_message"][:600],
                                   source_constraint=restriction.source_constraint, source_mode=restriction.source_mode)]
        if context.get("open_request") and not (
            len(self.tasks) == 1 and self.tasks[0].kind == "clarify" and len(self.tasks[0].clarification_intents) >= 2
            and all("或" not in label for label in self.tasks[0].clarification_intents)
        ):
            raise ValueError("用户只说帮忙看看，没有限定交付方向。用一个 clarify 提供两三个不同的 clarification_intents，每项只含一个方向。")
        if context.get("explain_term") and (len(self.tasks) != 1 or self.tasks[0].kind != "direct"):
            raise ValueError("用户点选了解释概念，只用一个 direct 给出该概念的日常含义和例子，不查询行业榜或板块行情")
        if exact := context.get("lookup_sector"):
            plan = self.tasks[0].analysis if len(self.tasks) == 1 else None
            if not (plan and len(plan.reads) == 1 and plan.reads[0].kind == "sector" and plan.reads[0].required
                    and (plan.reads[0].focus or "").casefold() == exact.casefold() and not plan.stocks and not plan.holdings):
                raise ValueError(f"用户点选了按原名查询，只可在一项 analysis 中读取 required=true、focus={exact} 的 sector")
            plan.reads[0].focus = exact
        if (len(self.tasks) == 1 and self.tasks[0].kind == "kline"
                and _COUNTEREXAMPLE_REQUEST.search((info.context or {}).get("user_message", ""))):
            raise ValueError("用户要求给出反例，单列 K 线无法回答。使用 analysis 核对假设，保留原证券、周期、条数和证据来源。")
        if context.get("route_proposal") and re.search(r"分别|各自|一项用", context.get("user_message", "")):
            pairs: dict[str, set[str]] = {}
            for task in self.tasks:
                if task.analysis and "sector_benchmark" in task.analysis.read_kinds:
                    for entry in task.analysis.reads:
                        if entry.required and entry.kind == "sector" and entry.focus:
                            pairs.setdefault(entry.focus, set()).add(task.analysis.comparison_window or "requested")
            if len(pairs) >= 2 and all(len(windows) > 1 for windows in pairs.values()) and not re.search(
                r"各(?:查|算|比较)(?:两|二)|每个.{0,15}(?:两|都)|每个区间|交叉", context.get("user_message", "")
            ):
                raise ValueError("分别指定的两个板块各有一个对应的区间，请按原话的出现顺序配对，只交付这两项。")
        original = "\n".join(filter(None, (context.get("original_request"), asked)))
        pending_kinds = (info.context or {}).get("pending_kinds")
        for index, task in enumerate(self.tasks, 1):
            if context.get("route_proposal"):
                if len(self.tasks) > 1 and task.kind in {"company_event", "etf_holdings", "stock_unlock_reduction",
                                                                  "company_ir"} and not task.source_clause.strip():
                    raise ValueError("同轮有多项正式披露查询或其他分析时，须逐字引用本项的连续原文。")
                if task.source_clause and task.source_clause not in original:
                    if task.bar_math or (task.analysis and task.analysis.review_request):
                        task.source_clause = _original_excerpt(task.source_clause, original)
                    if task.source_clause not in original:
                        raise ValueError("source_clause 必须逐字摘自本轮用户原话，不可改写或补入日期")
                scoped = task.source_clause or (original if len(self.tasks) == 1 else "")
                if (task.kind == "direct" and _daily_presentation_only(scoped)
                        and any(other.analysis and other.analysis.daily_steps for other in self.tasks)):
                    raise ValueError("排版要求随选日和算式交付，请并入对应任务的原话。")
                if (task.kind == "role" and task.report_evidence == "content" and task.stock
                        and re.search(r"对照|对比|比较|差距|偏差|是否一致", scoped)
                        and any(other.analysis and task.stock in other.analysis.stocks
                                and "financial" in other.analysis.read_kinds and other.source_clause
                                and other.source_clause in scoped for other in self.tasks)):
                    raise ValueError("同一段原话中对照同股研报预测和财报实绩，不能各自回答。"
                                     "合成一项 analysis，保留来源限制和报告期，联用 report_excerpt 与 financial。")
                if task.analysis and task.analysis.review_request:
                    task.analysis.review_request = _original_excerpt(task.analysis.review_request, scoped)
                    if task.analysis.review_request not in scoped:
                        raise ValueError("专业协作的 review_request 必须逐字来自本项用户原文，不能借用历史或其他任务的要求")
                if task.bar_math:
                    if asks_price_difference_in_cents(scoped):
                        raise ValueError("原问要求用分表达价差，请用 daily_bars 的 difference 并设 unit=分。保留明确要求的价格读数。")
                    if task.bar_math.left == task.bar_math.right and len(historical_market_dates(scoped, now_beijing().date())) > 1:
                        raise ValueError("不同交易日的价格不能用同一根日线自减。请用 analysis 取两个日期的日线并计算差额。")
                    stated_dates = set(re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", scoped or original))
                    if stated_dates and task.bar_math.trade_date not in stated_dates:
                        raise ValueError("日线差额须保留本项原话中的确切日期")
                if task.concept == "index_coverage" and not re.search(r"成分.{0,12}覆盖|覆盖.{0,12}成分", scoped):
                    if re.search(r"涨跌家数|上涨.{0,9}下跌|上涨家数|个股广度", scoped):
                        task.concept = "breadth"
                    elif (task.kind == "direct" and task.answer and re.search(r"比较|对照|相对|区间收益", scoped)
                          and re.search(r"起止|起点.{0,12}终点", scoped) and re.search(r"怎样|如何|怎么|解释|说明", scoped)):
                        # 起止日期的选择方法由模型正文解释，后续仍核对实际取数要求和收益口径。
                        task.concept = None
                    else:
                        raise ValueError("成分覆盖说明只用于讨论成分样本范围，其他问题按本项原话回答。")
                if task.kind == "direct" and _week_record_request(scoped) and re.search(r"查找|帮我查|查一下|列出本机", scoped):
                    raise ValueError("请核对点名对象在本周实际收录的各日收盘，板块及基准用 analysis 的 week_records。保留本地来源限定。")
                if task.concept == "review_crosscheck" and "复盘" not in (scoped or original):
                    raise ValueError("复盘提问示例只适用于原问要求核对盘后复盘。重新按本项原话选择任务和工具。")
                if task.kind == "direct" and re.search(r"成分.{0,12}覆盖|覆盖.{0,12}成分", scoped):
                    if (re.search(r"同日|当天|今天|昨日|收盘时|\d{1,2}月\d|\d{4}-\d{2}-\d{2}", scoped)
                            and re.search(r"对照|比较|核实|核对|记录|分别", scoped)
                            and not re.search(r"只(?:讲|问|说|解释)(?:计算)?方法|纯假设", scoped)):
                        raise ValueError("核对指明交易日的成分覆盖必须读取各个板块的实际快照；每个板块使用一个带 focus 的 sector。指数收益可按各自口径同窗比较。")
                    task.concept = "index_coverage"
                if (task.kind == "direct" and re.search(r"计算|核算|算出|算一下", scoped)
                        and re.search(r"相对|相比|跑赢|跑输", scoped) and re.search(r"板块|行业|概念", scoped)
                        and re.search(r"本周|这周|最近|截至|收盘时|\d{1,2}月\d|\d{4}-\d{2}-\d{2}", scoped)
                        and not re.search(r"只(?:讲|问|说|解释)(?:计算)?方法|(?:不用|无需|不要)实际(?:计算|查)", scoped)):
                    raise ValueError("计算所问期间的实际相对收益需要 analysis 取得双方同窗收盘。单边齐全时仍能算自身收益。")
                if (task.kind == "direct" and task.answer and re.search(r"收益|比较窗口|区间表现", scoped)
                        and re.search(r"(?:缺少?|缺失)[^。；;]{0,30}(?:本周|周内|区间内|中间)(?:的)?(?:任一|任何|某一?|一天|某个)"
                                      r"(?:个)?(?:交易|行情)?[日天]?[^。；;]{0,55}(?:只能.{0,6}待核|不能.{0,8}收益)", task.answer)
                        and not re.search(r"仍(?:可|能)|依然可以|照样能", task.answer)):
                    raise ValueError("区间收益只需同一标的的首尾收盘。只有中间缺日时，两端齐全仍可算收益；"
                                     "缺的是逐日变化路径。请分别说明各组哪一端缺失才影响区间或相对收益。")
                if (task.kind == "direct" and task.answer and re.search(r"\b(?:count_basis|week_to_date)\b", task.answer)
                        and not re.search(r"字段|接口|参数|代码|week_to_date|count_basis", scoped)):
                    raise ValueError("向读者解释交易日和收盘口径，请将内部参数名称换成自然语言。")
                if task.guidance_request and task.guidance_request not in scoped:
                    raise ValueError("投资建议必须逐字绑定本项 source_clause，不能引用另一项的问题")
                source_scope = original if len(self.tasks) == 1 else _source_scope(original, scoped)
                if task.analysis:
                    point_indices = {}
                    verified_points: list[str] = []
                    for old_index, point in enumerate(task.analysis.answer_points, 1):
                        excerpt = _original_excerpt(point, scoped)
                        if excerpt and excerpt in scoped:
                            if excerpt not in verified_points:
                                verified_points.append(excerpt)
                            point_indices[old_index] = verified_points.index(excerpt) + 1
                    bound_checks = {}
                    for check in task.analysis.daily_checks:
                        point = point_indices.get(check.point)
                        if not point or point in bound_checks:
                            raise ValueError("逐日条件须分别绑定不同的原文问项，请核对必答项和对应编号")
                        bound_checks[point] = check.bind(point, verified_points[point - 1])
                    if bound_checks:
                        task.analysis.daily_checks = list(bound_checks.values())
                        if any(check.include_first and any(rule.against == "previous" for rule in check.conditions)
                               for check in bound_checks.values()):
                            task.analysis.first_day_change = True
                        elif excludes_first_session(scoped):
                            task.analysis.first_day_change = False
                    if task.analysis.daily_steps:
                        if len(verified_points) != len(task.analysis.answer_points) or (
                            set(point_indices) != set(range(1, len(verified_points) + 1))
                        ):
                            raise ValueError("选日算式须绑定不同的原文问项，保留全部日期和依赖条件。")
                        cents = asks_price_difference_in_cents(scoped) or any(
                            asks_price_difference_in_cents(line) for line in re.split(r"[。；;\n]", original)
                            if _daily_presentation_only(line))
                        for step in task.analysis.daily_steps:
                            if (step.operation == "difference" and step.metric in {"open", "close", "high", "low"}
                                    and (cents or asks_price_difference_in_cents(verified_points[step.point - 1]))):
                                step.unit = "分"
                    task.analysis.answer_points = verified_points
                    today = now_beijing().date()
                    only_market = task.analysis.read_kinds == {"market"}
                    if only_market:
                        dates = _market_snapshot_dates(market_date_scope(scoped, original), original, today)
                        if len(dates) > 6:
                            raise ValueError("大盘日期超过一次读取上限，请拆分问项并保留每个交易日。")
                    else:
                        dates = historical_market_dates(source_scope, today) or referenced_market_dates(scoped, original, today)
                    if task.analysis.daily_steps and len(dates) == 2 and (
                        task.analysis.start_date, task.analysis.date
                    ) != tuple(sorted(dates)):
                        raise ValueError("选日和后续算式必须使用本项原话给出的两个区间端点。")
                    if (not dates and scoped and scoped in original and task.analysis.sector_scope
                            and not re.search(r"今天|昨天|明天|最新|本周|上周|盘中|盘前|月", scoped)):
                        names = {read.focus for read in task.analysis.reads if read.kind == "sector"}
                        dated_reads = {read.trade_date for read in task.analysis.reads if read.kind == "sector" and read.trade_date}
                        for prior in reversed(self.tasks[:index - 1]):
                            earlier = historical_market_dates(prior.source_clause or "", today)
                            if (earlier and prior.analysis and prior.source_clause and prior.source_clause in original
                                    and original.index(prior.source_clause) < original.index(scoped)
                                    and names == {read.focus for read in prior.analysis.reads if read.kind == "sector"}
                                    and len(dated_reads) == len(earlier) == 1 and dated_reads <= set(earlier)):
                                dates = earlier
                                break
                    if (2 <= len(dates) <= 6 and task.analysis.benchmarks and task.analysis.measurement == "index_change"
                            and task.analysis.read_kinds <= {"market", "kline"} and not task.analysis.start_date):
                        task.analysis.reads = [AnalysisRead(kind="market", trade_date=day) for day in dates]
                    market_reads = [item for item in task.analysis.reads if item.kind == "market"]
                    if len(dates) >= 2:
                        for item in market_reads:
                            if item.trade_date:
                                item.trade_date = _snapshot_date(item.trade_date, dates)
                    if (market_reads and len(dates) >= 2 and len(task.analysis.reads) - len(market_reads) + len(dates) <= 6
                            and {read.trade_date for read in market_reads if read.trade_date} <= set(dates)):
                        dated = {read.trade_date: read for read in market_reads if read.trade_date}
                        task.analysis.reads = [dated.get(day) or AnalysisRead(kind="market", trade_date=day) for day in dates] + [
                            read for read in task.analysis.reads if read.kind != "market"]
                        market_reads = task.analysis.reads[:len(dates)]
                    previous_day = None
                    if market_reads and dates and ("前一天" in source_scope or not only_market
                                                   and re.search(r"前一交易日|上一交易日|昨(?:天|日)", source_scope)):
                        anchor = date.fromisoformat(dates[-1])
                        try:
                            previous, = closed_trade_window(anchor - timedelta(days=1), 1, now=now_beijing())
                        except ValueError:
                            pass
                        else:
                            previous_day = previous.isoformat()
                    if (previous_day and len(market_reads) == len(dates) == 1 and len(task.analysis.reads) < 6
                            and re.search(r"成交额|涨跌家数|上涨家数|下跌家数|上涨占比|普涨|普跌", scoped)
                            and re.search(r"较|相比|比较|变化|多|少|放量|缩量", scoped)):
                        market_reads[0].trade_date = dates[0]
                        task.analysis.reads.append(AnalysisRead(kind="market", trade_date=previous_day))
                    snapshot_reads = [item for item in task.analysis.reads if item.trade_date]
                    if snapshot_reads:
                        available = dates + ((previous_day,) if previous_day and previous_day not in dates else ())
                        for item in snapshot_reads:
                            item.trade_date = _snapshot_date(item.trade_date, available)
                        if len({item.trade_date for item in snapshot_reads}) > 1:
                            task.analysis.measurement = None
                            if not task.analysis.answer_points and 2 <= len(scoped) <= 220:
                                task.analysis.answer_points = [scoped]
                    if (task.analysis.measurement == "daily_changes" and len(dates) >= 2
                            and re.search(r"收复|反包|强弱.{0,6}(?:对调|反转)|修复.{0,6}跌幅", scoped)):
                        task.analysis.measurement = None
                        if not task.analysis.answer_points and 2 <= len(scoped) <= 220:
                            task.analysis.answer_points = [scoped]
                    if (len(dates) >= 2 and "kline" in task.analysis.read_kinds
                            and re.search(r"(?:每天|每日|逐日|各日).{0,12}(?:前收|上一|前一)"
                                          r"|(?:期间|区间)?.{0,8}(?:出现过|出现).{0,20}(?:前一|上一)"
                                          r"|(?:每天|每日|逐日|各日).{0,12}(?:涨跌幅|日涨跌|收盘变动百分比)", scoped)
                            and not excludes_first_session(scoped)):
                        task.analysis.first_day_change = True
                    if task.analysis.stocks and "kline" in task.analysis.read_kinds:
                        raw = re.search(r"未复权|不复权|原始(?:日线|日[Kk]|K线|收盘|价格)", source_scope)
                        task.analysis.price_basis = "raw" if raw and not re.search(r"前复权|后复权", source_scope) else None
                if task.daily:
                    if len(self.tasks) > 1 and not task.source_clause:
                        raise ValueError("同轮有多项交付时，逐字填写指定日日线任务的 source_clause")
                    bind_daily_items(task.daily, source_scope, now_beijing().date(), shared_clause=original)
                if task.analysis and task.analysis.read_kinds == {"financial"} and re.search(
                    r"最新(?:的)?(?:已)?(?:公开|披露|发布)?(?:的)?(?:财报|财务报表|定期报告|业绩)", scoped
                ) and not re.search(r"(?:不查|不要|不用|排除|无需|别用)[^，。！？]{0,8}最新", scoped):
                    task.analysis.verify_publications = True
                if task.memory_request and (task.kind not in {"analysis", "role"}
                                            or not task.memory_request.strip() or task.memory_request not in source_scope):
                    raise ValueError("仅分析或专业任务可引用本项原话中的个人规则、偏好要求，其余任务省略 memory_request")
                if task.source_constraint and task.source_constraint not in source_scope:
                    raise ValueError(f"来源限制必须逐字绑定本项。第 {index} 项请把包含本项范围的连续原文填入 source_clause，"
                                     "source_constraint 逐字引用一段连续原文，限制分散时保留中间问句，不要拼接。若是模型自行优先选择已收录新闻，"
                                     "用 news 读取目录并清除无原文支持的 source_mode 和 source_constraint；用户明示的限制必须保留。")
                if task.guidance_request and re.search(r"(?:不要|无需|不需要|不得|禁止)(?:给出|提供|给我|给)?(?:任何)?(?:投资|操作|买卖|仓位)建议", scoped):
                    raise ValueError("本项明确排除了操作建议，请移除 guidance_request")
                board_scope = bool(task.rotation or task.analysis and task.analysis.sector_scope or "板块" in scoped)
                allowed = _selected_market_sources(source_scope, board_scope) or _selected_market_sources(task.source_constraint or "", board_scope)
                if (allowed in ({"quote"}, {"sector"}) and task.kind == "direct" and not task.concept
                        and re.search(r"快照|报价|(?:单|一|这|那)笔行情", source_scope)
                        and re.search(r"方向|趋势|随后|接下来|未来|连续表现", scoped)):
                    task.concept = "quote_scope"
                if task.kind == "kline" and task.stock and exclusive_close_date(source_scope, now_beijing().date()):
                    task.kind = "analysis"
                    task.analysis = AnalysisPlan(
                        stocks=[task.stock], period=task.period or "1d", count=task.count,
                        reads=[AnalysisRead(kind="kline")],
                        measurement="daily_changes" if re.search(r"逐日|前一收盘|反例|收低", scoped) else "daily_close",
                    )
                if (task.analysis and len(task.analysis.stocks) > 1 and not allowed
                        and task.analysis.read_kinds <= {"kline", "intraday", "quote"}
                        and not task.analysis.start_date and not task.analysis.rank_by and not task.analysis.include_macd
                        and wants_table(scoped) and {"last_close", "high"} <= quote_columns(scoped).keys()
                        and not re.search(r"逐日|每天|每个交易日|连续|各日|每一天|最近.{0,5}天", scoped)):
                    market_plan = task.analysis
                    if "quote" not in market_plan.read_kinds:
                        market_plan.reads.insert(0, AnalysisRead(kind="quote"))
                    day = now_beijing().date()
                    if (market_plan.date and date.fromisoformat(market_plan.date) < day
                            and market_plan.period in {None, "1d"} and "收盘" in scoped
                            and requested_cutoff(source_scope, day) is None):
                        # 历史收盘和最高价由同日日线核对，昨收可由该日分时的前收字段核对。
                        if "kline" not in market_plan.read_kinds:
                            market_plan.reads.append(AnalysisRead(kind="kline", count=2))
                        if "intraday" not in market_plan.read_kinds:
                            market_plan.reads.append(AnalysisRead(kind="intraday"))
                cutoff = requested_cutoff(source_scope, now_beijing().date())
                if cutoff is not None:
                    if (re.search(r"盘面|板块|概念", scoped) and re.search(r"当时|可见|能看到|能知道", scoped)
                            and (task.kind == "direct" or task.analysis and task.analysis.read_kinds == {"post_market_review"})
                            and not re.search(r"只(?:讲|问)方法|只(?:用|看|依据).{0,12}复盘", scoped)):
                        names = re.findall(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9-]{1,24})\s*(?:概念)?(?:板块|盘面|行情|快照)", scoped)
                        if (len(self.tasks) != 1 or len(set(names)) != 1 or (allowed and allowed != {"sector"})
                                or not re.search(r"收盘记录|稍晚材料|盘后记录", scoped)
                                or re.search(r"持仓|资金流|分时走势|相关新闻|公告原文|对比|[和与].{1,8}(?:板块|盘面)", scoped)):
                            raise ValueError("还原具体时点的板块盘面，请用 analysis 读取原问板块，按当时已经可见的交易时点核对。")
                        task.kind = "analysis"
                        task.answer = task.concept = None
                        task.review = None
                        task.analysis = AnalysisPlan(date=cutoff.date().isoformat(),
                                                    reads=[AnalysisRead(kind="sector", focus=names[0], required=True)])
                    archive_scope = task.rotation
                    if (archive_scope and (task.kind == "sector_rotation" or task.analysis and task.analysis.read_kinds == {"sector_rotation"})
                            and not re.search(r"轮动|榜|排名|排名次|轮换|领涨|领跌", source_scope)):
                        names = archive_scope.board_names or ([archive_scope.board_name] if archive_scope.board_name else [])
                        if len(names) == 1 and names[0] in source_scope:
                            task.kind = "analysis"
                            task.rotation = None
                            task.analysis = AnalysisPlan(date=cutoff.date().isoformat(), reads=[
                                AnalysisRead(kind="sector", focus=names[0], required=True)])
                    for archive in (task.rotation, task.review):
                        if archive:
                            archive.known_at = cutoff.isoformat()
                if cutoff is not None and task.kind in {"quote", "market", "kline", "bar_math", "daily_bars", "role", "news", "report_index", "disclosure"}:
                    raise ValueError("还原历史时点的行情或资料须使用 analysis，按原问的日期和可见时间筛选证据")
                if allowed and task.kind not in {"direct", "clarify", "market_indicator", "operating_indicator",
                                                  "stock_selection", "stock_move", "company_event", "etf_holdings", "stock_unlock_reduction",
                                                  "company_ir"}:
                    kinds = task.analysis.read_kinds if task.analysis else {"kline" if task.bar_math or task.daily else task.kind}
                    if kinds == {"stock_candidates"}:
                        kinds = {"kline"}
                    if kinds - allowed or task.analysis and task.analysis.holdings and "holdings" not in allowed:
                        raise ValueError("首批取证超出了原问限定的快照或日线，只能读取该资料；无法证明的问题可以说明原因")
                if task.analysis and task.analysis.sector_scope:
                    clause = original if len(self.tasks) == 1 else task.source_clause
                    if len(self.tasks) > 1 and (not clause.strip() or any(
                        read.focus in original and read.focus not in clause for read in task.analysis.reads
                        if read.kind == "sector" and read.focus
                    )):
                        raise ValueError("复合问题的 source_clause 须摘录本项原话，含用户写出的板块、时间及对照范围")
                    if re.search(r"相对表现|相对收益|相对强弱|跑赢|跑输", clause) and not allowed:
                        peers = [code for code, name in INDEX_CODES if name in original or code in original]
                        if len(peers) == 1 and not task.analysis.benchmarks:
                            task.analysis.benchmarks = peers
                    week_context = clause
                    if len(self.tasks) == 1 and context.get("original_request"):
                        week_context = f"{context['original_request']}\n{clause}"
                    mentions_week = _CURRENT_WEEK.search(week_context)
                    if task.analysis.comparison_window == "week_records" and not _week_record_request(week_context):
                        raise ValueError("只有盘点周内实际记录时才使用 week_records。通常的本周相对收益使用 week_to_date。")
                    if task.analysis.comparison_window == "week_to_date" and not mentions_week:
                        raise ValueError("按本周计算须有本项原话依据，其他时段使用 requested 并保留原始区间")
                    if (mentions_week and task.analysis.comparison_window is None
                            and ("sector_benchmark" in task.analysis.read_kinds or task.analysis.benchmarks)):
                        raise ValueError("按本项原话选择 comparison_window：本周至今用 week_to_date，指定其他期间或排除本周用 requested")
            term = context.get("sector_literal")
            if (term and task.kind == "clarify" and not task.clarification_subjects
                    and (len(self.tasks) == 1 or term in task.question)
                    and (not task.clarification_sector or task.clarification_sector.term != term)):
                raise ValueError(f"未明确的板块称呼使用 clarification_sector，原词保留为 {term}，meanings 仅放可能的中文概念名称")
            if task.resume_id and pending_kinds is not None:
                original_kind = pending_kinds.get(task.resume_id)
                if not original_kind:
                    raise ValueError("续接编号不在当前待澄清项中。用户改口或另问已完成的事项时应新建子任务，省略 resume_id。")
                if original_kind != "clarify" and (task.kind != original_kind or task.all_plans):
                    raise ValueError("仅补全当前待澄清项时保留原任务类型。用户另问其他内容时省略 resume_id。")
            if len(set(task.depends_on)) != len(task.depends_on):
                raise ValueError("前置任务不能重复")
            for dep in task.depends_on:
                permitted = {"quote", "kline", "analysis"} if task.use_result and not task.when_change else {"quote"}
                if not 1 <= dep < index or self.tasks[dep - 1].kind not in permitted:
                    raise PydanticCustomError("invalid_dependency_reference", "依赖必须引用本轮较早且有相应结果的任务",
                                               {"task_id": index})
                if task.use_result == "evidence":
                    parent = self.tasks[dep - 1]
                    if (parent.use_result or parent.source_ref or parent.bound_private or parent.memory_request
                            or parent.analysis and (parent.analysis.holdings or not parent.analysis.read_kinds <= {
                                "quote", "kline", "financial"})):
                        raise ValueError("联合判断的前置项只能是独立公开个股指标查询")
        if context.get("route_proposal") and any(task.kind == "market" for task in self.tasks):
            _bind_market_dates(self.tasks, original, now_beijing().date(), context.get("clarification_context") or "")
        return self


def _bind_sector_overview(plan: TurnPlan, message: str, target: dict[str, str] | None,
                          pending: list[dict[str, Any]], history: list[dict[str, Any]]) -> None:
    """单问板块或在另问报价时，将能从用户原话独立识别的板块概况限定于快照。"""
    candidates = [(i, task) for i, task in enumerate(plan.tasks) if task.analysis]
    if len(candidates) != 1 or any(task.depends_on or task.source_ref for task in plan.tasks):
        return
    index, task = candidates[0]
    clause = message
    if len(plan.tasks) > 1 and task.source_clause:
        clause = task.source_clause
    elif len(plan.tasks) > 1:
        parts = [part.strip() for part in re.split(r"[，,；;。？?\n]", message) if part.strip()]
        prices = [part for part in parts if re.search(r"多少钱|啥价|什么价|报个价|报价", part)]
        if len(parts) != 2 or len(prices) != 1 or [other.kind for other in plan.tasks if other is not task] != ["quote"]:
            return
        clause = next(part for part in parts if part != prices[0])
    origin, term = (target or {}).get("原请求"), (target or {}).get("原板块称呼", "")
    if not target and task.resume_id:
        entry = next((row for row in pending if row["id"] == task.resume_id), {})
        original = entry.get("task", {})
        origin = entry.get("source_request") or original.get("question")
        term = (original.get("clarification_sector") or {}).get("term", "")
    if origin and not _bare_sector_request(origin, term):
        return
    if not origin and history and not re.search(r"看|瞅|查|了解|板块.*(?:咋样|怎么样|概况)", message):
        return
    for read in task.analysis.reads:
        if read.kind == "sector" and read.focus and _bare_sector_request(clause, read.focus):
            name = read.focus
            plan.tasks[index] = Task(kind="analysis", question=f"看看{name.removesuffix('板块')}板块的最新概况", sector_overview=True,
                                 resume_id=task.resume_id, source_clause=task.source_clause, analysis=AnalysisPlan(
                                     reads=[AnalysisRead(kind="sector", focus=name, required=True)]))
            observe.record("routing.sector_overview", data={"scope": "latest_snapshot"})
            return


def _symbols(texts: list[str]) -> dict[str, str]:
    """把历史与本轮真实提及映射为可选代码。"""
    symbols: dict[str, str] = {}
    ambiguous: set[str] = set()
    for text in texts:
        for item in parse_stock_mentions(text):
            key = symbol_key(item["matched"])
            code = item["code"]
            if key in symbols and symbols[key] != code:
                ambiguous.add(key)
            symbols[key] = code
            symbols[code] = code
    for key in ambiguous:
        del symbols[key]
    return symbols



def _analysis_stock_code(stock: str, symbols: dict[str, str], clause: str) -> str | None:
    """将模型选择的代码或正式简称绑定到已识别的同一证券。"""
    direct = symbols.get(symbol_key(stock))
    if direct or not stock:
        return direct
    if stock in symbols.values():
        return stock
    codes = {item["code"] for item in parse_stock_mentions(stock)
             if stock in clause or symbol_key(item["matched"]) == symbol_key(stock)}
    if len(codes) == 1:
        code = codes.pop()
        if code in symbols.values():
            return code
    return None


async def _request(
    payload: dict[str, Any], instructions: str, schema: Any = None, *, session_id: str, specialist: str | None = None,
    stage_name: str | None = None, truncated: bool = False,
) -> Any:
    """从项目的模型配置创建独立请求，使用 Agently 校验并读取输出。"""
    if specialist:
        from client.app.role_agents import get_role_agent

        agent: Any = get_role_agent(specialist)
    else:
        from client.app.agent import get_agent

        agent = get_agent()
    if agent is None:
        raise ChatPromptConfigurationError("模型未就绪，请检查模型地址、模型名称和 API Key，保存后重启服务")
    phase = stage_name or {TurnPlanProposal: "task_plan", AnalysisAnswer: "analysis_answer", CorrectionVotes: "analysis_revision",
                           AnalysisReview: "analysis_specialist", AnalysisAudit: "analysis_audit"}.get(schema)
    profile = chat_prompt_snapshot().stages.get(phase) if phase else None
    request = agent.create_request(
        name="qtrader-chat-subtasks", inherit_agent_prompt=False, inherit_extension_handlers=False,
    )
    request.set_settings("runtime.session_id", session_id)
    request.set_settings("action.loop.enabled", False)
    media = current_images.get()
    if media is not None and media.history and "近期对话" in payload:
        # 附图历史已作为原始消息发送，避免重复文字使旧答复遮盖了较新的原图。
        payload = {**payload, "近期对话": "见前面按时间排列的原始对话消息。请按本轮提问所指的消息与序号使用相应原图。"}
    request.instruct(instructions).input(payload)
    if not specialist:
        bind_model_images(request)
    schema_version = None
    if schema is not None:
        if schema in (TurnPlanProposal, AnalysisAnswer, AnalysisAudit, AnalysisReview, CorrectionVotes):
            # 路由与复核只有完整 JSON 通过校验后才会使用，直接读取整包可避免逐帧归档阻塞。
            request.set_settings("plugins.ModelRequester.OpenAICompatible.stream", False)
            effort = agent.settings.get("qtrader.task_plan_reasoning_effort")
            if profile is not None:
                if profile.model_name:
                    request.set_settings("plugins.ModelRequester.OpenAICompatible.model", profile.model_name)
                request.set_prompt("options", profile.wire_options(effort, truncated=truncated))
            elif effort is not None:
                request.set_prompt("options", {"reasoning_effort": effort})
        wire_schema = {AnalysisAnswer: AnalysisAnswerProposal, AnalysisAudit: AnalysisAuditProposal,
                       AnalysisReview: AnalysisReviewProposal}.get(schema, schema)
        if schema is AnalysisReview and payload.get("仅核对草稿"):
            wire_schema = DraftReview
        request.output(wire_schema, format="json")
        schema_version = sha256(yaml.safe_dump(wire_schema.model_json_schema(), sort_keys=True).encode("utf-8")).hexdigest()
    with ChatLimits.model_phase(phase), observe.span("model_processing", "chat_task_model", inputs=payload, label="prepared_model_context", data={
        "prompt_sha256": sha256(instructions.encode("utf-8")).hexdigest(),
        "schema_sha256": schema_version, **({"specialist": specialist} if specialist else {}),
    }) as stage:
        result = request.get_result()
        try:
            async with asyncio.timeout(profile.attempt_timeout_seconds if profile is not None else None):
                value = await (result.async_get_data_object(max_retries=0) if schema is not None else result.async_get_data())
            if profile is not None and _model_output_truncated(result.full_result_data):
                raise _TruncatedStageOutput("模型输出达到长度限制")
            if isinstance(value, AnalysisReviewProposal):
                value = AnalysisReview.model_validate(value.model_dump())
            elif isinstance(value, (AnalysisAnswerProposal, AnalysisAuditProposal)):
                candidate = value.model_dump()
                if isinstance(value, AnalysisAuditProposal):
                    candidate["checks"] = value.matched_checks(payload.get("待核对的结论", []))
                proposed = candidate.pop("follow_up_reads")
                if phase == "analysis_reasoning":
                    candidate["findings"] = [row for row in candidate["findings"] if row.get("claim_type") != "guidance"]
                    if proposed:
                        observe.record("analysis.supplement_rejected", data={"phase": phase, "reason": "reasoning_only"})
                else:
                    reads = []
                    for item in proposed:
                        try:
                            reads.append(AnalysisRead.model_validate(item))
                        except ValidationError:
                            observe.record("analysis.supplement_rejected", data={"phase": phase, "reason": "invalid_read"})
                    candidate["follow_up_reads"] = reads
                value = (AnalysisAudit if isinstance(value, AnalysisAuditProposal) else AnalysisAnswer).model_validate(candidate)
            if isinstance(value, (AnalysisAnswer, AnalysisReview)) and any(
                "claim_type" not in item.model_fields_set for item in value.findings
            ):
                raise ValueError("分析结论缺少主张类型，无法校验引用")
        except observe.EvidenceError:
            raise
        except Exception as error:
            if stage is not None:
                _record_model_parse(stage, result, schema_version, accepted=False, error=error)
                limits = stage.run.chat_limits
                if limits is not None and (reason := limits.denials.get(stage.span_id)):
                    raise ChatLimitError(reason) from error
            if profile is not None and not isinstance(error, _TruncatedStageOutput) and _model_output_truncated(result.full_result_data):
                raise _TruncatedStageOutput("模型输出达到长度限制") from error
            parsed = result.full_result_data
            extra = parsed.get("extra")
            if (schema is TurnPlanProposal and isinstance(error, ValueError) and not isinstance(error, _TruncatedStageOutput)
                    and (parsed.get("parsed_result") is not None or isinstance(extra, dict) and extra.get("parse_error"))):
                raise _RouteFormatError("路由输出未通过结构校验") from error
            raise
        if stage is not None:
            _record_model_parse(stage, result, schema_version, accepted=schema is None or isinstance(value, schema))
            stage.finish(value, label="framework_model_output", status="failed" if schema is not None and value is None else "succeeded")
        return value


def _model_output_truncated(response: dict[str, Any]) -> bool:
    """从已接收的 Agently 响应核对供应商结束原因。"""
    meta = response.get("meta")
    original = response.get("original_done")
    choices = original.get("choices") if isinstance(original, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    finish = (meta.get("finish_reason") if isinstance(meta, dict) else None) or choice.get("finish_reason")
    return isinstance(finish, str) and finish in {"length", "incomplete"}


def _record_model_parse(
    stage: observe.Span, result: Any, schema_version: str | None, *, accepted: bool, error: Exception | None = None,
) -> None:
    """从已运行的解析器读取事实，不二次消费原响应。"""
    parsed = result.full_result_data
    details = parsed.get("extra") if isinstance(parsed.get("extra"), dict) else {}
    candidate = parsed.get("parsed_result")
    parse_error = details.get("parse_error")
    fields = {"parser": "agently.ResponseParser", "schema_sha256": schema_version}
    if parse_error is not None:
        stage.record("model.parse.failed", parse_error, label="parse_issue", data=fields)
    elif candidate is not None:
        stage.record("model.parsed", candidate, label="parsed_candidate", data=fields)
    if schema_version is not None:
        validation: dict[str, Any] = {
            "accepted": accepted, **fields, "error_kind": type(error).__name__ if error else None,
        }
        if isinstance(error, ValidationError):
            validation["fields"] = [{"location": list(issue["loc"]), "error_kind": issue["type"]}
                                    for issue in error.errors(include_input=False, include_url=False)]
        stage.record("model.validation", data=validation)


def _company_event_history() -> list[dict[str, Any]]:
    """读取本会话由宿主保存的事实查询范围。"""
    return [row["company_event"] for row in getattr(observe.current_run(), "chat_references", [])
            if row.get("company_event")]


def _etf_history() -> list[dict[str, Any]]:
    """读取本会话已经确认的 ETF 和披露查询条件。"""
    return [row["etf_holdings"] for row in getattr(observe.current_run(), "chat_references", [])
            if row.get("etf_holdings")]


def _stock_unlock_history() -> list[dict[str, Any]]:
    """读取普通聊天中已核的解禁和减持范围。"""
    return [row["stock_unlock_reduction"] for row in getattr(observe.current_run(), "chat_references", [])
            if row.get("stock_unlock_reduction")]


def _company_ir_history() -> list[dict[str, Any]]:
    """读取普通聊天已确认的活动查询范围及安全的场次引用。"""
    return [row["company_ir"] for row in getattr(observe.current_run(), "chat_references", [])
            if row.get("company_ir")]


def _bind_daily_window(task: Task, message: str, today: date) -> None:
    """首问按本项原话绑定行情日期。只替换能定位的日期，不改用户已有的历史上下文。"""
    plan = task.analysis
    if plan and (plan.period not in (None, "1d") or not plan.read_kinds & {"kline", "sector"}
                 or not plan.read_kinds <= {"kline", "sector", "quote", "market", "news"}):
        return
    if not plan and task.kind not in {"bar_math", "kline", "quote"}:
        return
    days = historical_market_dates(message, today)
    if task.bar_math and len(days) == 1:
        if task.bar_math.trade_date != days[0]:
            observe.record("routing.daily_year_corrected", data={"proposed": task.bar_math.trade_date, "date": days[0]})
            task.bar_math.trade_date, task.question = days[0], message
        return
    if not plan:
        if days and any(d not in days for d in historical_market_dates(task.question, today)):
            task.question = message
        return
    if (len(days) == 2 and (plan.stocks and not plan.benchmarks or plan.benchmarks and not plan.stocks and plan.answer_points)
            and plan.read_kinds == {"kline"} and not plan.start_date
            and not (plan.holdings or plan.comparison_window or plan.focused_output
                     or task.investment_guidance or plan.rank_by or plan.include_macd or task.depends_on)
            and _asks_daily_comparison(message)
            and not re.search(r"往前|回看|截至.{0,10}分别|均线|前收|各自.{0,8}交易日|最近|之前|以后", message)):
        plan.start_date, plan.date = sorted(days)
        plan.count = task.count = None
        plan.count_basis = "bars"
        for read in plan.reads:
            read.window_bars = None
        task.question = message
        observe.record("routing.daily_window_corrected", data={"start_date": plan.start_date, "date": plan.date})
        return
    if plan.start_date:
        ordered = sorted(days)
        if (len(ordered) == 2 and plan.date
                and (plan.start_date[5:], plan.date[5:]) == (ordered[0][5:], ordered[1][5:])
                and [plan.start_date, plan.date] != ordered):
            observe.record("routing.daily_year_corrected", data={"proposed": [plan.start_date, plan.date],
                           "start_date": ordered[0], "date": ordered[1]})
            plan.start_date, plan.date = ordered
            task.question = message
        return
    if ((task.guidance_request or plan.focused_output == "decision") and len(plan.stocks) == 2
            and plan.read_kinds == {"kline"} and plan.date and plan.focused_output in (None, "decision")
            and not plan.holdings and re.search(r"波动|回撤|从高点回落|标准差", message)
            and re.search(r"更安全|更稳|波动小|回撤小", message)
            and not re.search(r"买|卖|仓|持有|继续|增持|减持|入场|参与|操作|交易|换|建议|应该|该不该|"
                              r"要不要|适合我|现在|接下来|能否拿|能不能拿|该拿|怎么办", message)):
        task.guidance_request = ""
        task.investment_guidance = False
        plan.focused_output = None
        task.question = message
        observe.record("routing.historical_risk_comparison", data={"date": plan.date})
    if plan.stocks and plan.read_kinds == {"kline"} and not plan.rank_by and (bars := daily_sample_count(message)):
        if plan.count_basis == "returns" or plan.count != bars or task.count not in (None, bars) or any(
                read.window_bars not in (None, bars) for read in plan.reads):
            observe.record("routing.daily_window_corrected", data={"count": bars, "prior_basis": plan.count_basis})
            plan.count_basis, plan.count, task.count = "bars", bars, bars
            for read in plan.reads:
                read.window_bars = bars
            task.question = message
    news_move = (plan.read_kinds == {"news", "kline"} and re.search(r"新闻|利好|消息|报道", message)
                 and re.search(r"涨|跌|拉起|带动", message))
    if (news_move and (plan.date or re.search(r"\d{1,2}月\d{1,2}[日号]", message))
            and plan.count in (None, 1) and plan.count_basis in (None, "bars")
            and not any(r.window_bars for r in plan.reads) and not re.search(r"只.{0,4}一根|不看前收|多日|一周|几天", message)):
        plan.count, plan.count_basis, task.count = 2, "bars", 2
    if len(days) != 1 or (plan.date and plan.date[5:] != days[0][5:]):
        return
    if plan.date != days[0]:
        proposed = plan.date
        plan.date = days[0]
        task.question = message
        observe.record("routing.daily_year_corrected", data={"proposed": proposed, "date": plan.date})


def _asks_daily_comparison(clause: str) -> bool:
    """识别数字之外还要判断关系的问法，防止单个取数短语截断复合交付。"""
    return bool(len(daily_condition_fields(clause)) >= 2 or re.search(
                          r"差的?绝对值|相差|贵还是便宜|便宜还是贵|哪个贵|每股(?:的)?(?:盈亏|收益额)|"
                          r"一股.{0,6}(?:多|少|赚|亏).{0,3}(?:几|多少)|差几[分块]|折合涨幅|变动百分比|"
                          r"是不是|是[^。？！?]{1,20}(?:吗|还是)|(?:哪个|哪只|谁)更|有(?:什么|啥|何)区别|"
                          r"价差|差额|绝对差|差了?几分|几分钱|几倍|多少倍|倍数|比值|除以|收盘.{0,7}减|谁.{0,6}(?:赢|高|低|强|领先)|"
                          r"(?:谁|哪只|哪家).{0,5}(?:领先|占优|胜出)|赢家|[涨跌]幅.{0,8}更[大小高低]|"
                          r"变动多少元|变化了?多少元|高还是低|波动.{0,10}回撤|回撤.{0,10}波动|"
                          r"哪[天日].{0,8}(?:高|低|多|少)|收盘(?:价)?.{0,10}(?:减去|差多少|净变化)|"
                          r"(?:高|低|多|少|差)(?:了)?多少(?:钱|元|毛)|相当于.{1,15}几倍|"
                          r"能(?:否|不能)?(?:说|证明)|是否同时|(?:配合|走强|走弱|反转|企稳)了?吗|"
                          r"选反|反过来|分开比|谁赚得|最[高低]收盘|收盘价?最[高低]|哪家.{0,8}表现好|会换人|"
                          r"(?:排名|强弱|结论).{0,6}(?:一致|一样|相反)", clause))


def _public_role_hint() -> dict[str, list[str]]:
    """只提示数据角色实际开放且仅读本地公开资料的补充能力，不注册或调用工具。"""
    from client.app.role_agents import role_tool_names
    from client.tools import manager, model_can_call

    labels = {"get_calendar_events": "财经日历", "get_news_sentiment": "已采集新闻情绪"}
    role = "charles-data"
    declared = role_tool_names(role)
    available = [label for name, label in labels.items()
                 if name in declared and manager.has(name) and model_can_call(name, role=role)]
    return {role: available} if available else {}


_SIMPLE_MARKET_OVERVIEW = re.compile(
    r"(?:(?:请|请问|帮我看看|帮我查一下|帮我查查|看看|查一下|查查|看一下)\s*)?"
    r"(?:(?:今天|今日|现在|目前|最近)\s*)?(?:的\s*)?(?:A\s*股|沪深|中国)?\s*"
    r"(?:市场|大盘)\s*(?:整体)?\s*(?:行情|走势|表现|情况|概况)?\s*"
    r"(?:如何|怎么样|怎样|咋样)[？?。！!]?\s*")


def _normalize_route_candidate(candidate: dict[str, Any], message: str = "") -> dict[str, Any]:
    """纠正模型在路由候选里误填的跨任务字段，保留可执行计划供结构校验。"""
    raw_tasks = candidate.get("tasks")
    if not isinstance(raw_tasks, list):
        return candidate
    if len(raw_tasks) == 1 and isinstance(raw_tasks[0], dict):
        only = raw_tasks[0]
        clause = str(only.get("source_clause") or "").strip()
        if only.get("kind") in {"analysis", "market"} and (
                _SIMPLE_MARKET_OVERVIEW.fullmatch(clause)
                or _SIMPLE_MARKET_OVERVIEW.fullmatch((message or "").strip())):
            # 无附加限定的行情概览问句由大盘任务交付，避免分析任务缺标的后无法作答。
            clause = clause or message.strip()
            return {**candidate, "tasks": [{
                "kind": "market", "question": str(only.get("question") or clause), "source_clause": clause,
            }]}
    simple_sector = _simple_sector_today_term(message) if isinstance(message, str) else ""
    if (simple_sector and len(raw_tasks) == 1 and isinstance(raw_tasks[0], dict)
            and raw_tasks[0].get("kind") == "analysis"):
        # 单日板块整体表现只读取该板块快照，避免模型附加的对比、窗口和新闻噪声。
        return {**candidate, "tasks": [_simple_sector_task(message, simple_sector)]}
    normalized: list[Any] = []
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            normalized.append(raw)
            continue
        task = {**raw}
        kind = task.get("kind")
        if kind == "market" and task.get("analysis") is not None:
            # 大盘任务由宿主直接渲染，模型夹带的分析计划只会造成字段组合冲突。
            task["analysis"] = None
        if kind == "analysis":
            task["market_focus"] = None
            if task.get("depends_on") and not task.get("use_result"):
                # 无前置结果绑定的依赖分析无法执行，丢弃后保留其余独立任务。
                continue
            plan = task.get("analysis")
            if isinstance(plan, dict) and isinstance(plan.get("reads"), list):
                reads = plan["reads"]
                if task.get("rotation") is None:
                    remaining = [read for read in reads if not (
                        isinstance(read, dict) and read.get("kind") == "sector_rotation")]
                    if remaining and len(remaining) != len(reads):
                        reads = remaining
                if task.get("review") is None:
                    remaining = [read for read in reads if not (
                        isinstance(read, dict) and read.get("kind") == "post_market_review")]
                    if remaining and len(remaining) != len(reads):
                        reads = remaining
                seen: set[tuple[Any, ...]] = set()
                unique_reads = []
                for read in reads:
                    if isinstance(read, dict):
                        key = (read.get("kind"), read.get("focus"), read.get("trade_date"),
                               read.get("count"), read.get("snapshot"), read.get("window_bars"))
                        if key in seen and read.get("kind") == "market":
                            continue
                        seen.add(key)
                    unique_reads.append(read)
                cleaned_reads = []
                for read in unique_reads:
                    if isinstance(read, dict):
                        read = dict(read)
                        if read.get("kind") not in {"sector", "macro", "sector_member_sample", "sector_filings"}:
                            read["focus"] = None
                        if read.get("kind") not in {"news", "sector_member_sample", "stock_candidates"}:
                            read["count"] = None
                        if (read.get("trade_date") and isinstance(message, str)
                                and read["trade_date"] not in message
                                and re.search(r"今天|今日|当日|现在|目前|盘中|昨天|昨日", message)):
                            read["trade_date"] = None
                    cleaned_reads.append(read)
                sector_reads = [read for read in cleaned_reads if isinstance(read, dict)
                                and read.get("kind") == "sector" and str(read.get("focus") or "").strip()]
                if sector_reads and not any(
                        isinstance(read, dict) and read.get("kind") not in
                        {"sector", "sector_member_sample", "sector_filings", "sector_benchmark", "news"}
                        for read in cleaned_reads):
                    # 问句唯一主体就是具名板块时，该板块即必需证据。
                    for read in sector_reads:
                        read["required"] = True
                task["analysis"] = {**plan, "reads": cleaned_reads}
        normalized.append(task)
    return {**candidate, "tasks": normalized} if normalized else candidate


class _SectorInsight(BaseModel):
    """板块概况的参考性原因解读与关注点。"""

    model_config = ConfigDict(extra="ignore")
    analysis: str = Field(min_length=1, max_length=1600)


_SECTOR_INSIGHT_DISCLAIMER = "以上分析基于当日行情数据与公开信息整理，仅供参考，不构成投资建议。"


async def _sector_overview_insight(
    board: dict[str, Any], snapshot_text: str, question: str,
    read: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    *, session_id: str, today: date, checked_at: datetime,
) -> str:
    """在板块单日走势后补充可能原因、参考判断与关注点，不把推测写成事实。"""
    facts = board.get("facts") or {}
    name = str(facts.get("name") or board.get("subject") or "").strip()
    if not name:
        return ""
    change = facts.get("avg_change_pct")
    if type(change) not in (int, float):
        change = facts.get("change_pct")
    direction = "下跌" if type(change) in (int, float) and change < 0 else "上涨"
    news_items: list[dict[str, Any]] = []
    try:
        articles, _ = await collect_sector_news(
            [name], read, end=today, start=today - timedelta(days=2), count=4, checked_at=checked_at,
            query=f"{name}板块 今日{direction} 原因 消息")
        for article in articles[:4]:
            article_facts = article.get("facts") or {}
            news_items.append({
                "日期": article.get("as_of"),
                "标题": article_facts.get("title"),
                "摘要": str(article_facts.get("excerpt") or "")[:300],
            })
    except Exception:
        logger.debug("板块概况原因报道检索失败", exc_info=True)
    market_summary = ""
    try:
        market_raw = await read("get_market_overview", {})
        overview = (market_raw.get("data") or {}).get("overview") if isinstance(market_raw, dict) else None
        if isinstance(overview, dict) and not market_raw.get("error"):
            from client.services.chat_fact_summary import market_reading

            market_summary = market_reading({"overview": overview})
    except Exception:
        logger.debug("板块概况市场背景读取失败", exc_info=True)
    payload = {"用户问题": question, "板块": name, "已核验走势": snapshot_text,
               "市场概况": market_summary, "公开报道": news_items, "日期": today.isoformat()}
    instructions = (
        "你是一名专业、克制的 A 股财经解读助手，风格类似财经博主或基金经理。"
        "请基于给定的行情、市场概况和公开报道，对用户所问板块做简洁解读："
        "先用一两句话概括今日走势特征并给出判断（可引用关键数据，不要逐项复读全部数字）；"
        "再给出最可能的驱动原因或合理解释，明确区分公开报道提到的信息与基于盘面的推测，"
        "原因判断使用“可能”“或与……有关”“推测”等措辞；"
        "只引用给定材料中的事实与数字，不补充材料之外的具体行情数据或事件；"
        "若公开报道为空或无关，不得编造具体新闻、政策或公司事件，只能依据盘面特征给出合理推测并说明缺少公开消息确认；"
        "不要使用“已核验”“快照”“口径”“数据源”等内部系统术语；"
        "最后用一句话指出后续值得关注的点；不要写免责声明，由系统追加。"
        "只输出 2 至 3 个自然段的中文解读正文。")
    try:
        result = await _request(payload, instructions, _SectorInsight, session_id=session_id)
    except (observe.EvidenceError, asyncio.CancelledError):
        raise
    except Exception:
        logger.exception("板块原因解读生成失败")
        return ""
    text = getattr(result, "analysis", None)
    if not isinstance(text, str) and isinstance(result, dict):
        text = result.get("analysis")
    if not isinstance(text, str) or not text.strip():
        return ""
    return text.strip() + "\n\n" + _SECTOR_INSIGHT_DISCLAIMER


class _SectorTermCandidates(BaseModel):
    """模型兜底解析板块称呼时返回的候选行业名。"""

    model_config = ConfigDict(extra="ignore")
    candidates: list[str] = Field(default_factory=list, max_length=3)


_SIMPLE_SECTOR_QUERY = re.compile(
    r"^(?:请问|请|帮我|帮忙|看看|看一下|看下|看|查一下|查下|查|分析一下|分析|说说|说一下|今日|今天|当日|现在|目前|盘中|最新|的|\s)*"
    r"(?P<term>[^\s，,。.!！?？的]{1,10}?)\s*板块\s*(?:今天|今日|当日|现在|目前|盘中|最新|的)?\s*"
    r"(?:整体)?(?:行情|走势|表现|情况|概况)?\s*(?:如何|怎么样|怎样|咋样|怎么样呢)?[？?。！!\s]*$")


def _simple_sector_today_term(message: str) -> str:
    """识别仅问某板块整体表现的口语短问，返回板块称呼。"""
    match = _SIMPLE_SECTOR_QUERY.fullmatch((message or "").strip())
    if not match:
        return ""
    term = match.group("term").strip()
    if not re.search(r"如何|怎么样|怎样|咋样|表现|行情|走势|情况|概况|今天|今日|当日|现在|目前|盘中", message or ""):
        return ""
    if re.search(r"本周|上周|这周|本月|今年|近期|最近|过去|历史|昨天|昨日|连续|周内|个月内|近\d+", message or ""):
        return ""
    return term if re.search(r"[\u4e00-\u9fffA-Za-z]", term) and term not in {"什么", "哪个", "这些", "这个"} else ""


def _simple_sector_task(message: str, term: str) -> dict[str, Any]:
    return {"kind": "analysis", "question": message.strip(), "source_clause": message.strip(),
            "sector_overview": True,
            "analysis": {"reads": [{"kind": "sector", "focus": term, "required": True}]}}


_SECTOR_SNAPSHOT_WORDS = re.compile(r"今天|今日|当日|现在|目前|盘中")
_SECTOR_HISTORY_WORDS = re.compile(
    r"走势|近期|最近|本周|上周|这周|一周|区间|以来|连续|连涨|连跌|阶段|长期|回测|复盘|"
    r"明天|明日|后续|相比|对比|比较|跑赢|跑输|强于|弱于|相对|基准|大盘|上证指数|深证成指|"
    r"创业板指|沪深300|中证500|科创50|超额|领先|落后")


def _trim_today_sector_plan(plan: AnalysisPlan, user_words: str) -> AnalysisPlan:
    """今日板块快照问句不自动升级为历史基准对比，去掉模型附加的窗口要求。"""
    if not (_SECTOR_SNAPSHOT_WORDS.search(user_words) and "板块" in user_words
            and not _SECTOR_HISTORY_WORDS.search(user_words)):
        return plan
    if not any(read.kind == "sector" and (read.focus or "").strip() for read in plan.reads):
        return plan
    reads = []
    changed = False
    for read in plan.reads:
        if read.kind == "sector_benchmark":
            changed = True
            continue
        if read.kind == "sector":
            updates = {}
            if read.window_bars:
                updates["window_bars"] = None
            if read.snapshot:
                updates["snapshot"] = False
            if updates:
                read = read.model_copy(update=updates)
                changed = True
        reads.append(read)
    updates: dict[str, Any] = {}
    if plan.benchmarks:
        updates["benchmarks"] = []
        changed = True
    for field in ("sector_trend_summary", "trend_continuation", "causal_attribution"):
        if getattr(plan, field):
            updates[field] = False
            changed = True
    if plan.comparison_window is not None:
        updates["comparison_window"] = None
        changed = True
    if plan.start_date:
        updates["start_date"] = None
        changed = True
    if plan.count:
        updates["count"] = None
        changed = True
    if not changed:
        return plan
    updates["reads"] = reads
    observe.record("analysis.sector_today_trimmed", data={"dropped_reads": len(plan.reads) - len(reads)})
    return plan.model_copy(update=updates)


def _sector_catalog_names() -> list[str]:
    """读取本地行业目录名称，供模型兜底把口语板块称呼映射到实际板块。"""
    try:
        from client.tools.market_tools import get_sector_list

        rows = get_sector_list(local_only=True).get("data") or []
    except Exception:
        logger.debug("读取本地板块目录失败", exc_info=True)
        return []
    return [str(row.get("name")).strip() for row in rows
            if isinstance(row, dict) and str(row.get("name") or "").strip()]


async def _interpret_sector_candidates(
    term: str, question: str, catalog: list[str], *, session_id: str,
) -> list[str]:
    """用模型把未收录的口语板块称呼映射为目录内的候选行业。"""
    names = list(dict.fromkeys(catalog))
    if not names or not term.strip():
        return []
    instructions = (
        "你是 A 股板块名称理解助手。用户提到的板块称呼不在系统的行业目录中。"
        "只从「可选行业」中挑选与用户称呼最相关的一至三个行业，逐字使用目录原名；"
        "没有合适项时返回空列表，不得编造目录以外的名称。")
    payload = {"用户问题": question, "用户称呼": term, "可选行业": names}
    try:
        result = await _request(payload, instructions, _SectorTermCandidates, session_id=session_id)
    except (observe.EvidenceError, asyncio.CancelledError):
        raise
    except Exception:
        logger.exception("板块称呼兜底解析失败")
        return []
    raw = getattr(result, "candidates", None)
    if raw is None and isinstance(result, dict):
        raw = result.get("candidates")
    picked: list[str] = []
    for name in raw or []:
        value = str(name or "").strip()
        if value in names and value not in picked:
            picked.append(value)
    return picked[:3]


async def plan_turn(
    message: str, history: list[dict[str, Any]], symbols: dict[str, str],
    pending: list[dict[str, Any]], *, session_id: str,
    target: dict[str, str] | None = None, current_symbols: dict[str, str] | None = None,
) -> TurnPlan:
    """识别本轮任务；候选字段组合不一致时，在原时限内给模型一次修正机会。"""
    prompt_state = chat_prompt_snapshot()
    if prompt_state.task_plan_error:
        raise ChatPromptConfigurationError(prompt_state.task_plan_error)
    history_limit = 6
    selected_history = history[-history_limit:]
    clarification_context = "\n".join(h["content"] for h in selected_history
                                      if h.get("role") == "user" and isinstance(h.get("content"), str))
    if target:
        clarification_context += "\n" + target["原请求"]
    sector_term = _LATIN_SECTOR.search(target["原请求"] if target and target.get("操作") == _ASK_FOR_INTENTS else message)
    payload = {
        "用户本轮消息": message, "近期对话": selected_history,
        "北京时间日期": now_beijing().date().isoformat(),
        "指定续接": target,
        "候选标的": symbols, "待澄清项": [
            {"id": entry["id"], "kind": entry["task"]["kind"],
             "question": entry["task"]["question"], "prompt": entry.get("prompt")} for entry in pending
        ],
    }
    cutoff = requested_cutoff(message, now_beijing().date())
    if cutoff and re.search(r"盘面|行情|板块", message) and re.search(r"可见|当时|已知", message):
        payload["资料截止时点"] = cutoff.isoformat()
        payload["本次取证要求"] = (
            "按原问的交付决定任务类型。结合当时盘面筛股票用 stock_selection，单只股票涨跌解读用 stock_move，"
            "还原盘面本身可用 analysis。保留可见截止和行情日期。"
        )
    refs = getattr(observe.current_run(), "chat_references", [])
    open_request = not (history or pending or target) and bool(_OPEN_LOOK.fullmatch(message.strip()))
    if (not (symbols or history or pending or target or refs) and "收盘" in message
            and re.search(r"\d+(?:\.\d+)?(?:[、,，]\s*\d+(?:\.\d+)?){2,}", message)):
        payload["给定序列"] = "用户已列出收盘序列。仅用这些数值的运算和条件判断用 direct，无需查询证券或日期。"
    if not (history or pending or target or refs) and re.search(
            r"收盘|开盘|最高|最低|涨跌|成交量|日线|日[ＫK]|回撤|每股|股价|涨幅|跌幅|放量|缩量|收涨|收跌", message):
        if days := historical_market_dates(message, date.fromisoformat(payload["北京时间日期"])):
            payload["原话对应的行情日期"] = list(days)
    if open_request:
        payload["本次澄清要求"] = "用户尚未指定要看什么。请给两三个各自能独立选择的方向，不要求先填写股票名。"
    if refs:
        payload["会话已核实的结果"] = [
            {"id": ref["id"], "问题": ref["question"], "标的数": len(ref["symbols"]),
             "已核对区间": ref.get("window"),
             **({"通达信归档选股日期": ref["selection_date"]} if "selection_date" in ref else {}), **({"事项查询": ref["company_event"]["event_type"],
              "事项公司": ref["company_event"]["label"]} if ref.get("company_event") else {}),
             **({"ETF 数据查询": ref["etf_holdings"]["fields"],
                 "ETF 产品": ref["etf_holdings"]["symbols"]} if ref.get("etf_holdings") else {}),
             **({"解禁或减持查询": scope["topics"], "解禁或减持公司": scope["label"],
                 "公告公开截止": scope.get("known_at")} if (scope := ref.get("stock_unlock_reduction")) else {}),
              **({"机构调研公司": ir_scope["label"], "活动查询视图": ir_scope["view"],
                  "活动资料截止": ir_scope.get("known_at")} if (ir_scope := ref.get("company_ir")) else {})} for ref in refs
            if not ref["private"] or active_identity.get().account
        ]
    references = bool(payload.get("会话已核实的结果"))
    continuing = bool(selected_history or references or pending or target)
    if not continuing and not open_request and (hint := _public_role_hint()):
        payload["补充角色能力"] = hint
    instructions = prompt_state.routing_instructions(
        history=continuing, references=references,
        pending=bool(pending), target=bool(target), dated=bool(payload.get("原话对应的行情日期") or cutoff))
    with observe.span("routing", "task_split", inputs=payload, label="task_split_input", data={
        "instruction_chars": len(instructions),
        "history_limit": history_limit, "history_seen": len(history), "history_selected": len(selected_history),
        "history_start": len(history) - len(selected_history),
        "history_source": session_history_source(history), "prompt": "chat_task_plan.yaml",
        "prompt_sha256": sha256(instructions.encode("utf-8")).hexdigest(),
    }) as split:
        limits = getattr(observe.current_run(), "chat_limits", None)
        timeout = min(75, max(0, limits.deadline - monotonic())) if limits else 75
        async with asyncio.timeout(timeout):
            candidate_input = payload
            request_options: dict[str, Any] = {}
            for attempt in range(2):
                try:
                    plan = await _request(candidate_input, instructions, TurnPlanProposal, session_id=session_id, **request_options)
                    if not isinstance(plan, TurnPlanProposal):
                        raise _RouteFormatError("模型未返回可用的子任务")
                except (_RouteFormatError, _TruncatedStageOutput) as error:
                    observe.record("routing.candidate_rejected", data={"reason": "invalid_model_output"})
                    if attempt:
                        raise
                    candidate_input = {**payload, "任务": "按既定结构重新输出完整 JSON。每项均需 kind 和 question，"
                                       "保留用户的每个子问题、否定和条件。缺标的时留空，由宿主单独澄清。"}
                    if isinstance(error, _TruncatedStageOutput):
                        request_options["truncated"] = True
                    observe.record("routing.repair_requested", data={"error_kind": type(error).__name__})
                    continue
                candidate = _normalize_route_candidate(plan.model_dump(), message)
                observe.record("routing.candidates", candidate, label="candidate_tasks")
                try:
                    accepted = TurnPlan.model_validate(candidate, context={
                        "route_proposal": True, "user_message": message,
                        "candidate_symbols": symbols,
                        "current_symbols": current_symbols if current_symbols is not None else symbols,
                        "public_reference_ids": {ref["id"] for ref in refs if not ref["private"]},
                        "original_request": (target or {}).get("原请求"),
                        "clarification_context": clarification_context,
                        "sector_literal": sector_term.group(1) if sector_term else None,
                        "explain_term": (target or {}).get("待解释概念"), "lookup_sector": (target or {}).get("按原名查询板块"),
                        "pending_kinds": {entry["id"]: entry["task"]["kind"] for entry in pending},
                        "suggestions_only": (target or {}).get("操作") == _ASK_FOR_INTENTS,
                        "open_request": open_request,
                    })
                    _bind_sector_overview(accepted, message, target, pending, history)
                    if not (history or pending or target or refs):
                        for task in accepted.tasks:
                            clause = message if len(accepted.tasks) == 1 else task.source_clause
                            if clause:
                                _bind_daily_window(task, clause, date.fromisoformat(payload["北京时间日期"]))
                    if not attempt and any(
                        task.kind == "web" and _MARKET_WEB_SUBJECT.search(task.question)
                        and not re.search(r"新闻|要闻|报道|公告|消息", task.question) for task in accepted.tasks
                    ):
                        candidate_input = {
                            **payload, "上次候选": candidate,
                            "任务": "核对交付结果。若用户要板块、指数或个股的行情和走势，改用对应市场任务。"
                                    "轮动快查用 sector_rotation，轮动比较在 analysis 中读 sector_rotation 并填写 rotation。"
                                    "普通单板块走势用 analysis 读取 sector，要求报道时同时选 news。"
                                    "公开要闻和网页资料可用 web，保留其他任务及全部原条件。",
                        }
                        observe.record("routing.repair_requested", data={"error_kind": "market_web_deliverable"})
                        continue
                    accepted._route_repairs = attempt
                    break
                except ValidationError as error:
                    issue = _route_issue(error)
                    observe.record("routing.validation.rejected", data=issue)
                    errors = error.errors(include_input=False, include_url=False)
                    date_step_error = any("daily_steps" in row["loc"] for row in errors)
                    repairable = (issue["error_kind"] in {
                        "value_error", "report_capability_mismatch", "daily_goal_scope", "too_short"}
                        or issue.get("field") == "daily" or date_step_error)
                    simple_market = bool(_SIMPLE_MARKET_OVERVIEW.fullmatch(message.strip())) and not (pending or target)
                    simple_sector = _simple_sector_today_term(message) if not (pending or target) else ""
                    if (simple_market or simple_sector) and (attempt or not repairable):
                        # 明确且无附加限定的行情问句可直接落为对应查询，不让模型噪声阻断回答。
                        fallback_task = (
                            {"kind": "market", "question": message.strip(), "source_clause": message.strip()}
                            if simple_market else _simple_sector_task(message, simple_sector))
                        observe.record("routing.fallback_plan", data={
                            "task_kind": fallback_task["kind"], "reason": issue["error_kind"]})
                        accepted = TurnPlan.model_validate({
                            "tasks": [fallback_task],
                        }, context={"route_proposal": True, "user_message": message,
                                    "clarification_context": clarification_context, "open_request": open_request})
                        accepted._route_repairs = attempt
                        break
                    if attempt or not repairable:
                        raise
                    repair = [{"位置": list(row["loc"]), "约束": row["msg"]} for row in errors[:4]]
                    candidate_input = {**payload, "上次候选": candidate, "待修正的契约": repair,
                                       "任务": "保持原问题、权限、标的、依赖和条件，只修正不一致的字段。"}
                    if any((task.get("analysis") or {}).get("daily_steps") for task in candidate["tasks"]):
                        candidate_input.pop("上次候选")
                        candidate_input["任务"] = (
                            "按原话重建选日任务。同一股票、同一区间的选日和后续算式合成一个 analysis，"
                            "reads 只填 kline，把起止写在 analysis 上。answer_points 逐字摘录整段问项，"
                            "同一句里有两个选日条件可共用一个 point，每个后续问项也需要步骤。"
                            "后续依赖日用 date_from。相对该日期的上一个交易日用 other_at=previous。"
                            "各股票独立选日时保留每股一项 analysis。共用的 answer_points 原样逐字引用，"
                            "只在 stocks 中区分本项股票。"
                            "只有其他不依赖选日的独立交付才另列。"
                        )
                    observe.record("routing.repair_requested", data=issue)
        if split is not None:
            split.finish(accepted.model_dump(), label="validated_tasks")
        return accepted


def _route_issue(exc: ValueError) -> dict[str, Any]:
    """从校验异常提取允许归档的字段，不记录错误值、请求或模型原文。"""
    if not isinstance(exc, ValidationError):
        return {"error_kind": "invalid_model_output"}
    problem = exc.errors(include_input=False, include_url=False)[0]
    loc, kind = problem["loc"], problem["type"]
    issue: dict[str, Any] = {"error_kind": kind}
    if len(loc) >= 2 and loc[0] == "tasks" and type(loc[1]) is int:
        issue["task_id"] = loc[1] + 1
        if len(loc) > 2 and loc[2] in TaskProposal.model_fields:
            issue["field"] = loc[2]
    if kind in {"unsupported_dependency", "invalid_dependency_reference"}:
        issue["field"] = "depends_on"
        if kind == "invalid_dependency_reference":
            issue["task_id"] = problem["ctx"]["task_id"]
    if kind == "report_capability_mismatch":
        issue["field"] = "report_evidence"
    if kind == "daily_goal_scope":
        issue["field"] = "after_read"
    return issue


def call_tool(name: str, **kwargs: Any) -> Any:
    """调用宿主限定的查询或已登记的业务工具。"""
    from client.tools.query_freshness import qualify
    if name in HOST_READ_TOOLS:
        from client.services.archived_stock_candidates import get_archived_stock_candidates
        from client.services.market_concepts import fetch_concept_history
        from client.services.market_public_quotes import get_public_daily_closes

        from client.services.stock_indicator_views import read_benchmark_market

        fn = {"read_benchmark_market": read_benchmark_market, "fetch_concept_history": fetch_concept_history, "get_public_daily_closes": get_public_daily_closes,
              "get_archived_stock_candidates": get_archived_stock_candidates}[name]
        with observe.span("tool", name, inputs=kwargs, label="actual_tool_arguments", owner=fn.__module__.rsplit(".", 1)[-1]) as call:
            result = fn(**kwargs)
            if call is not None:
                call.finish(result, label="raw_tool_result", status="failed" if result.get("error") else "succeeded",
                            error_code=result.get("reason_code"))
        return qualify(name, kwargs, result)
    from client.tools import manager

    if missing := _missing_read_tool(name):
        return missing
    return manager.call_for_agent(name, **kwargs)


async def _call_turn_tool(turn_calls: TurnCalls, name: str, arguments: dict[str, Any],
                          receipt: observe.ToolCallReceipt, *, on_retry: Callable[[str], None]) -> tuple[Any, bool]:
    """通过统一的有效参数、工具预算和消费证据执行只读工具。"""
    from client.tools import manager

    effective = (effective_arguments(manager.get_action_func(name), arguments)
                 if manager.has(name) and name != "web_search" else arguments)
    return await asyncio.to_thread(turn_calls.run, name, effective, lambda: call_tool(name, **arguments),
                                   receipt=receipt, retry_transient=True, on_retry=on_retry)


def _archive_only(clause: str) -> bool:
    """用户指定在已保存的材料中核对时，只查存档；明确授权补查时依原请求处理。"""
    if _NO_PUBLIC_LOOKUP.search(clause):
        return True
    # 归档范围由用户点名的材料确定；“已披露”是公开状态，不能当成本机已经收录。
    scope = re.sub(
        r"(?:如果|假如|若|要是)现有(?:的)?(?:材料|资料|记录|数据)|现有(?:的)?(?:材料|资料|记录|数据)(?=若|如果|假如|要是)", "", clause)
    archive = re.search(
        r"(?:已(?:经)?(?:收录|归档|入库|保存)|本机(?:已有|保存)|本地(?:已有|保存)|存档|现有)"
        r"[^，,。？！；;\n]{0,45}?(?:材料|资料|记录|目录|研报|报道|财报|财务|公告|复盘|行情|原文|索引)",
        scope)
    external = re.search(r"(?:再|还要|也要|同时|可以|允许|另外)(?:从|去)?(?:联网|上网|访问外部|查外部|查官网|查官方|核对官网)", clause)
    return bool(archive and not external)


def _separate_benchmark_window_method(clause: str) -> bool:
    """识别只问常规周收益与相邻收盘如何各自配对基准的计算口径。"""
    return bool(_CURRENT_WEEK.search(clause) and re.search(r"(?:最近|最后)[两二2](?:个|次|根)?收盘", clause)
                and re.search(r"各自|分别|两组", clause) and re.search(r"起止|起点.{0,12}终点", clause)
                and re.search(r"怎么|怎样|如何|说明|解释", clause) and re.search(r"比较|对照|对应|相对", clause)
                and not re.search(r"列出|给出数值|多少|哪天|几号|具体日期|周一|首日|首个|第一个|表格|起算|从.{0,6}日起", clause))


def _week_record_request(clause: str) -> bool:
    """区分盘点本周已存记录和用上周末计算完整周收益。"""
    return bool(_CURRENT_WEEK.search(clause) and re.search(r"最早.{0,25}最晚|最晚.{0,25}最早|首末.{0,8}(?:记录|时点)|哪些(?:交易)?日.{0,12}(?:有记录|已收录|缺失)|缺哪(?:一|几|些)?天", clause)
                and re.search(r"收盘|日线", clause))


def _source_scope(original: str, clause: str) -> str:
    """把句首的共用来源约束带入同一句的各项，同时保留独立分句自己的范围。"""
    if not clause or clause == original or clause not in original:
        return clause
    before = original[:original.index(clause)]
    if re.search(r"[。！？；;\n]|另外|另一个问题", before):
        return clause
    prefix = re.split(r"[，,]", before, maxsplit=1)[0]
    if prefix and (_LIMITED_MARKET_SOURCE.search(prefix) or _archive_only(prefix)):
        return f"{prefix}，{clause}"
    return clause


def _selected_market_sources(clause: str, sector: bool) -> set[str]:
    """识别用户明确点名的单一行情材料，用作结构化计划的范围校验。"""
    source = re.search(_MARKET_SOURCE_INTRO + r"([^，,。；;？?！!\n]+)", clause)
    if not source:
        return set()
    phrase = re.split(r"能否|能不能|能证明|能证实|可以判断|能判断|是否|说明什么", source.group(1), maxsplit=1)[0]
    if re.search(r"与|以及|和|及|、|还有|同时|或", phrase) and len(set(re.findall(
            r"报价|快照|日线|日\s*K|K\s*线|公告|新闻|资金|研报|财报|轮动|分时", phrase, re.I))) > 1:
        return set()
    if re.search(r"快照|报价|(?:单|一|这|那)笔行情", phrase):
        return {"holdings"} if "持仓" in phrase else {"sector" if sector else "quote"}
    if re.search(r"日线|日\s*K|K\s*线", phrase, re.I):
        return {"sector" if sector else "kline"}
    return set()


def _missing_read_tool(name: str) -> dict[str, str] | None:
    """在派发前核对真实注册表，宿主直接提供的读取能力单独保留。"""
    from client.tools import manager

    if name in HOST_READ_TOOLS or manager.has(name):
        return None
    observe.record("tool.dispatch.skipped", data={"name": name, "reason": "tool_unavailable"})
    return {"error": f"查询工具 {name} 当前未注册，请恢复工具连接或注册配置后重试。", "reason_code": "tool_unavailable"}


def _tool_exception(exc: Exception) -> tuple[str, str]:
    """把已知的底层异常映射为查询终态和可以直接展示的说明。"""
    if isinstance(exc, TimeoutError):
        return "upstream_timeout", "工具查询超时"
    if isinstance(exc, ConnectionError):
        return "connection_error", "工具连接中断，请检查数据源连接后重试"
    if isinstance(exc, ValueError):
        return "tool_contract", "工具响应不符合契约"
    return "tool_exception", "工具执行异常，请按 Trace ID 查看服务日志"


def _read_rotation_catalog(arguments: dict[str, Any]) -> dict[str, Any]:
    """读取同一归档的板块名称和稳定标识，保留候选的版本。"""
    from client.services.sector_rotation import query_sector_rotation

    with observe.span("tool", "sector_rotation.resolve_board", inputs=arguments,
                      label="actual_tool_arguments", owner="sector_rotation") as call:
        result = query_sector_rotation(**arguments, include_momentum=False)
        groups = result.get("groups", {})
        rows = ([{"name": row["name"], "board_id": row["board_id"], "group": kind,
                  **({"version": group["version"]} if group.get("version") else {})}
                 for kind, group in groups.items() for row in group["rows"]] if groups else
                [{"name": row["name"], "board_id": row["board_id"]} for row in result["rows"]])
        catalog = {**result, "rows": rows}
        catalog.pop("groups", None)
        if call is not None:
            call.finish(catalog, label="raw_tool_result")
        from client.tools.query_freshness import qualify
        return qualify("sector_rotation.resolve_board", arguments, catalog)


async def _read_analysis_tool(turn_calls: TurnCalls, task_id: int, name: str, arguments: dict[str, Any],
                              emit: Callable[..., None]) -> dict[str, Any]:
    """记录分析的资料读取，账户工具只向外部工具摘要投影状态。"""
    call_id = uuid4().hex
    emit("tool_start", tool=name, kwargs=arguments, call_id=call_id)
    began_at, timer = time(), monotonic()
    receipt = observe.ToolCallReceipt()
    reused = False
    try:
        raw, reused = await _call_turn_tool(
            turn_calls, name, arguments, receipt,
            on_retry=lambda reason: emit("tool_retry", tool=name, call_id=call_id, reason_code=reason),
        )
        if not isinstance(raw, dict):
            raise ValueError("工具未返回结构化结果")
        if name == INDICATOR_TOOL and not raw.get("error"):
            expected = [(index, symbol, metric) for index, group in enumerate(arguments["requests"])
                        for symbol in group["symbols"] for metric in group["metrics"]]
            received = [(r.get("request_index"), r.get("symbol"), r.get("metric")) for r in raw.get("results", [])]
            if received != expected:
                raw = {"error": "个股指标结果与请求的标的、字段或分组不匹配。", "reason_code": "indicator_scope_mismatch"}
        if name == MARKET_INDICATOR_TOOL and not raw.get("error"):
            expected_rows = [(i, group["target"], group["period"], metric["name"])
                             for i, group in enumerate(arguments["requests"]) for metric in group["metrics"]]
            actual_rows = [(row.get("request_index"), row.get("target"), row.get("period"), row.get("metric"))
                           for row in raw.get("results", [])]
            if actual_rows != expected_rows:
                raw = {"error": "市场指标结果与请求的标的、周期或字段不匹配。", "reason_code": "indicator_scope_mismatch"}
    except observe.EvidenceError:
        raise
    except Exception as exc:
        logger.exception("分析证据读取失败: %s", name)
        reason_code, message = _tool_exception(exc)
        raw = {"error": message, "reason_code": reason_code}
    duration = round((monotonic() - timer) * 1000, 2)
    ok = not raw.get("error")
    reason = raw.get("reason_code") or (None if ok else "tool_error")
    kind = {"get_sector_rotation": "sector_rotation", "get_post_market_review": "post_market_review"}.get(name)
    metadata = (_tool_evidence(kind, raw.get("data"), "returned" if ok else "failed") if kind else
                {"status": "returned" if ok else "failed", "code": arguments.get("code")})
    metadata["reused"] = reused
    if name in {INDICATOR_TOOL, MARKET_INDICATOR_TOOL}:
        metadata["outcome"] = {"ok": "completed", "unavailable": "no_data"}.get(raw.get("status"), raw.get("status") or "failed")
        metadata["items_count"] = len(raw.get("results") or [])
    if name == COMPANY_IR_TOOL:
        metadata.update(outcome=raw.get("status"), items_count=len(raw.get("rows") or []), known_at=raw.get("known_at"))
    if raw.get("freshness"):
        metadata["freshness"] = raw["freshness"]
    await asyncio.to_thread(record_host_tool, name, task_id=task_id, started_at=began_at, duration_ms=duration,
                            success=ok, result=metadata, failure_reason=str(raw.get("error") or ""),
                            arguments=arguments, evidence=metadata, error_kind=reason, evidence_span_id=receipt.span_id,
                            executed=not reused and reason not in {"tool_budget_exhausted", "tool_unavailable"} and (
                                observe.current_run() is None or receipt.span_id is not None))
    emit("tool_result", tool=name, ok=ok, kwargs=arguments, duration_ms=duration, call_id=call_id,
         summary="已返回分析资料" if ok else str(raw["error"])[:160], reason_code=reason,
         public_summary=market_tool_progress(name, raw) if ok else "",
         freshness_status=(raw.get("freshness") or {}).get("status"),
         **({"reused": True} if reused else {}))
    return raw


def _resume_tasks(
    plan: TurnPlan, pending: list[dict[str, Any]], current_symbols: dict[str, str],
) -> tuple[list[Task], set[str]]:
    """恢复原任务；对条件子项重新绑定本轮序号。"""
    lookup = {entry["id"]: entry for entry in pending}
    tasks: list[Task] = []
    consumed: set[str] = set()
    requested: set[str] = set()
    indices: dict[int, int] = {}
    for index, task in enumerate(plan.tasks, 1):
        deps = [indices[dep] for dep in task.depends_on]
        indices[index] = len(tasks) + 1
        if not task.resume_id:
            tasks.append(task.model_copy(update={"depends_on": deps}))
            continue
        entry = lookup.get(task.resume_id)
        if entry is None or task.resume_id in requested:
            raise ValueError("待澄清项已失效或不匹配")
        requested.add(task.resume_id)
        original = Task.model_validate(entry["task"])
        if entry.get("sector_selection"):
            raise ValueError("请通过原澄清卡选择板块")
        if original.kind == "clarify":
            consumed.add(task.resume_id)
            tasks.append(task.model_copy(update={"resume_id": None}))
            continue
        if task.kind != original.kind or task.all_plans:
            raise ValueError("缺少标的的待澄清项只能补充股票")
        code = current_symbols.get(symbol_key(task.stock or ""))
        if code:
            consumed.add(task.resume_id)
        tasks.append(original.model_copy(update={"stock": code, "resume_id": None if code else task.resume_id}))
        for child in entry.get("children", []):
            tasks.append(Task.model_validate(child).model_copy(update={"depends_on": [indices[index]]}))
    return TurnPlan(tasks=tasks).tasks, consumed


def ask_clarification(task: Task, outcome: dict[str, Any], children: list[dict[str, Any]], *,
                      source_request: str | None = None) -> dict[str, Any]:
    """为待澄清子项生成由应用签发的交互状态。"""
    entry = {
        "id": uuid4().hex, "task_id": outcome["task_id"], "prompt": outcome["text"],
        "origin_trace_id": (current_trace() or {}).get("trace_id", ""),
        "task": task.model_copy(update={"depends_on": [], "if_up": None, "resume_id": None}).model_dump(),
        "children": children,
    }
    if selection := outcome.get("_sector_selection"):
        entry["sector_selection"] = selection
    if selection := outcome.get("_company_event_selection"):
        entry["company_event_selection"] = selection
    if selection := outcome.get("_etf_selection"):
        entry["etf_selection"] = selection
    if selection := outcome.get("_stock_unlock_selection"):
        entry["stock_unlock_selection"] = selection
    if selection := outcome.get("_company_ir_selection"):
        entry["company_ir_selection"] = selection
    if source_request:
        entry["source_request"] = source_request
    record_clarification("requested", clarification_id=entry["id"], task_id=entry["task_id"],
                         origin_trace_id=entry["origin_trace_id"])
    observe.record("clarification.requested", entry, label="pending_clarification", data={
        "clarification_id": entry["id"], "source_task_id": entry["task_id"],
    })
    return entry


def _clarification_content(task: dict[str, Any], prompt: str, selection: dict[str, Any] | None) -> dict[str, Any]:
    """从同一组选项生成正文和卡片追问；需手填的信息保留具体提示。"""
    intents = task.get("clarification_intents") or []
    sector = task.get("clarification_sector")
    if sector:
        intents = list(SectorTermClarification.model_validate(sector).replies())
    if selection:
        options = [{"label": item["name"] if item.get("code") == item.get("name") else f"{item['name']}（{item['code']}）",
                    "command": item["code"]} for item in selection["choices"]]
    else:
        options = [{"label": label, "command": label} for label in (task.get("clarification_subjects") or intents)]
    if options:
        labels = [f"「{opt['label']}」" for opt in options]
        alternatives = "、".join(labels[:-1]) + "或" + labels[-1] if len(labels) > 1 else labels[0]
        if selection or task.get("clarification_subjects"):
            prompt = f"你指的是{alternatives}？"
        else:
            lead = f"关于“{sector['term']}”，你想看哪一项？" if sector else "你想先了解哪一项？"
            prompt = f"{lead}{alternatives}。"
    elif task["kind"] == "clarify" and "clarification_intents" not in task:
        options = [{"label": "让 AI 猜一下", "command": _ASK_FOR_INTENTS}]
    return {"question": prompt, "options": options, "allow_free_input": True,
            **({"model_suggested": True} if intents else {})}


def clarification_cards(pending: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """向聊天界面交付与本轮正文一致的追问和可定向续接的按钮。"""
    cards = []
    for entry in pending:
        if selection := entry.get("company_event_selection"):
            content = {"question": "你想查询哪一批事项？",
                       "options": [{"label": item["label"], "command": item["command"]} for item in selection["choices"]],
                       "allow_free_input": True}
        elif selection := entry.get("etf_selection"):
            content = {"question": "你指的是哪只场内 ETF？",
                       "options": [{key: item[key] for key in ("label", "command")} for item in selection["choices"]],
                       "allow_free_input": True}
        elif selection := entry.get("stock_unlock_selection"):
            content = {"question": "你想查询哪一批解禁或减持？",
                       "options": [{key: item[key] for key in ("label", "command")} for item in selection["choices"]],
                       "allow_free_input": True}
        elif selection := entry.get("company_ir_selection"):
            content = {"question": "你想查看哪一场投资者关系活动？",
                       "options": [{key: item[key] for key in ("label", "command")} for item in selection["choices"]],
                       "allow_free_input": True}
        else:
            content = _clarification_content(entry["task"], entry.get("prompt") or "请补充明确的股票代码或名称。",
                                             entry.get("sector_selection"))
        cards.append({"id": entry["id"], "task_question": entry.get("source_request") or entry["task"]["question"], **content})
    return cards


def _result_symbols(item: dict[str, Any]) -> list[str] | None:
    """只保留宿主确认的证券身份；无结果与成功空范围分别处理。"""
    if item["status"] != "completed" and not (
        item.get("kind") == "stock_move" and item["status"] == "partial" and item.get("code")
    ):
        return None
    return item.get("_subjects", []) or ([item["code"]] if item.get("code") else [])


def _resume_graph(tasks: list[Task], graph: dict[str, Any], restored: dict[int, int]) -> None:
    """把本次刚就绪的依赖接回原任务。已完成兄弟项只提供证券身份。"""
    outputs = graph["outputs"]
    for index, saved in enumerate(graph["nodes"], 1):
        if index in restored or str(index) in outputs:
            continue
        task = Task.model_validate(saved)
        if not any(dep in restored for dep in task.depends_on) or not all(
            dep in restored or str(dep) in outputs for dep in task.depends_on
        ):
            continue
        previous = [outputs[str(dep)] for dep in task.depends_on if dep not in restored]
        # 旧版卡片没有保存来源权限，将已有结果按账户数据处理。
        previous = [v if isinstance(v, dict) else {"symbols": v, "private": True} for v in previous]
        inherited = list(dict.fromkeys(code for value in previous for code in (value["symbols"] or [])))
        local_deps = [restored[dep] for dep in task.depends_on if dep in restored]
        tasks.append(task.model_copy(update={"depends_on": local_deps, "bound_subjects": inherited,
                                             "bound_private": any(value["private"] for value in previous),
                                             "prior_incomplete": any(not value["symbols"] for value in previous)}))
        restored[index] = len(tasks)
    TurnPlan(tasks=tasks)


def _values(data: dict[str, Any], fields: dict[str, str]) -> str:
    """只展示来源中存在的字段，保留真实零值。"""
    return "，".join(f"{label} {data[key]}" for key, label in fields.items() if data.get(key) is not None)


def _news_link(value: Any, *, label: str = "报道链接") -> str:
    """只允许记录自带的 HTTP 原文链接，拒绝链接语法注入。"""
    if not isinstance(value, str) or re.search(r"[\x00-\x20<>\\]", value):
        return ""
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    return f"[{label}](<{value}>)" if url.scheme in {"http", "https"} and url.hostname and url.username is None else ""


def _rotation_momentum(value: Any, *, detail: bool) -> list[str]:
    """按后端的实际排名阈值显示可核验的上榜动能。"""
    if not isinstance(value, dict):
        return []
    if type(threshold := value.get("rank_threshold")) is not int or threshold < 1:
        return []
    fields = []
    lookback, observed, appearances = (value.get(key) for key in ("lookback_sessions", "observed_sessions", "appearances"))
    if all(type(count) is int for count in (lookback, observed, appearances)) and 0 <= appearances <= observed <= lookback:
        if observed == 0 and lookback > 0:
            fields.append(f"近 {lookback} 个交易日暂无可核验排行")
        elif observed > 0:
            coverage = f"（已核验 {observed} 日）" if observed < lookback else ""
            fields.append(f"近 {lookback} 个交易日进入前 {threshold} 名 {appearances} 次{coverage}")
    if type(streak := value.get("consecutive_days")) is int and streak > 0:
        lower_bound = value.get("streak_is_lower_bound") is True
        start = value.get("since")
        date_label = ""
        if detail and isinstance(start, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start):
            date_label = f"（最早核验于 {start}）" if lower_bound else f"（自 {start}）"
        fields.append(f"连续上榜{'至少 ' if lower_bound else ' '}{streak} 个交易日{date_label}")
    if type(rank_change := value.get("rank_change")) is int:
        direction = "上升" if rank_change > 0 else "下降"
        shift = f"{direction} {abs(rank_change)} 名" if rank_change else "持平"
        fields.append(f"较上一交易日{shift}")
    return fields


def _rotation_change_evidence(row: dict[str, Any], *, detail: bool) -> list[str]:
    """按结构化值展开日终变化，保留分母和缺项。"""
    from client.services.sector_rotation_changes import ROTATION_SIGNALS

    fields = []
    labels = [ROTATION_SIGNALS[key] for key in row.get("signals", []) if key in ROTATION_SIGNALS]
    if labels:
        fields.append("、".join(labels))
    previous = row.get("previous_state", {})
    if previous.get("label"):
        fields.append(f"上次状态 {_external_text(previous['label'])}")
    for key, title in (("state_streak", "当前状态"), ("outperformance", "连续单日跑赢基准")):
        streak = row.get(key, {})
        if type(days := streak.get("days")) is int and days > 0:
            qualifier = "至少 " if streak.get("lower_bound") else ""
            start = f"（自 {streak['since']} 起核验）" if streak.get("since") else ""
            fields.append(f"{title} {qualifier}{days} 日{start}")
    if type(amount := row.get("net_inflow_cny")) in {int, float} and isfinite(amount):
        fields.append(f"主力净额 {amount / 100_000_000:+,.2f} 亿元")
    else:
        fields.append("同窗主力净额待核验")
    flow = row.get("fund_flow", {})
    if flow.get("observed_days"):
        fields.append(f"近 {flow['lookback_days']} 日净流入 {flow['positive_days']} 日（已核验 {flow['observed_days']} 日）")
    sample = row.get("participation", {})
    if sample.get("valid_count"):
        fields.append(f"上涨 {sample['up_count']}/{sample['valid_count']} 只")
    elif sample.get("reason"):
        fields.append(_external_text(sample["reason"]))
    if detail and type(mid := sample.get("median_return_pct")) in {int, float}:
        fields.append(f"有效成分收益中位数 {mid:+.2f}%")
    if detail and sample.get("top_contributors"):
        leaders = (f"{_external_text(item['code'])} {item['contribution_pp']:+.2f} 个百分点" for item in sample["top_contributors"])
        fields.append("正收益贡献 " + "、".join(leaders))
    return fields


def _render_rotation(data: dict[str, Any], *, detail: bool) -> str:
    """用归档实际时点、质量状态和指标值呈现板块轮动。"""
    gaps = []
    for unresolved in data.get("unresolved", []):
        choices = "、".join(_external_text(row["name"]) for row in unresolved["candidates"])
        suffix = f"，候选 {choices}" if choices else ""
        gaps.append(f"「{_external_text(unresolved['input'])}」{unresolved['reason']}{suffix}。")
    if groups := data.get("groups"):
        titles = {"industry": "行业板块", "concept": "重点概念"}
        sections = [f"**{titles[kind]}**\n\n{_render_rotation(group, detail=detail)}"
                    for kind, group in groups.items()]
        return "\n\n".join([*sections, *gaps])
    state = data.get("status")
    if state not in {"ready", "partial", "unavailable"} or not isinstance(rows := data.get("rows"), list):
        raise ValueError("板块轮动工具结果不符合契约")
    day = data.get("trade_date")
    mode = "盘中" if data.get("mode") == "intraday" else "日终"
    if mode == "盘中" and data.get("slot"):
        mode += f" {data['slot']}"
    header = [str(day) if day else "", mode]
    if mode == "日终" and data.get("window"):
        header.append(f"近 {data['window']} 个交易日")
    if data.get("as_of"):
        header.append(f"数据截至 {data['as_of']}")
    if data.get("version"):
        header.append(f"版本 {data['version']}")
    if data.get("fund_version"):
        header.append(f"资金版本 {data['fund_version']}")
    if data.get("profile") and data.get("metric"):
        labels = {("return", "up"): "收益排行", ("return", "down"): "跌幅排行",
                  ("fund_flow", "up"): "净流入排行", ("fund_flow", "down"): "净流出排行"}
        header.append(labels[(data["metric"], data["direction"])])
    parts = [" · ".join(value for value in header if value)]
    if data.get("retrospective"):
        parts.append("含事后发布的归档。")
    if state != "ready":
        label = "部分数据可用" if state == "partial" else "轮动数据不可用"
        reason = data.get("reason")
        parts.append(f"{label}。{_external_text(str(reason)) if reason else ''}")
    parts.extend(gaps)
    if state == "unavailable":
        if data.get("mode") == "intraday" and data.get("previous_valid_slot"):
            parts.append(f"前一有效观察时点为 {data['previous_valid_slot']}。")
        return "\n\n".join(parts)

    if isinstance(coverage := data.get("coverage"), dict):
        if type(coverage.get("ranked_count")) is int and type(coverage.get("board_count")) is int:
            parts.append(f"参评板块 {coverage['ranked_count']}/{coverage['board_count']}")
        if coverage.get("classification_mode") == "current_classification" and (mapping_date := coverage.get("mapping_date")):
            parts.append(f"按当前分类回算 · 分类快照 {mapping_date}")
    benchmark = data.get("benchmark")
    if isinstance(benchmark, dict):
        benchmark = benchmark.get("name") or benchmark.get("code")
    if benchmark:
        parts.append(f"基准 {_external_text(str(benchmark))}")

    metrics = (("return_pct", "收益", "%"), ("excess_pp", "超额", " 个百分点"),
               ("breadth_pct", "上涨广度", "%"), ("amount_share_change_pp", "成交额份额变化", " 个百分点"),
               ("amount_vs_avg5_pct", "成交额较前五日均值", "%"))
    lines = []
    is_changes = data.get("view") == "changes"
    if (is_changes or data.get("profile")) and not rows:
        parts.append("已核验范围内没有符合该筛选的板块。")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("板块轮动记录缺少板块名称")
        fields = [_external_text(row["name"])]
        if type(rank := row.get("rank")) is int:
            fields.insert(0, f"第 {rank} 名")
        for key, label, unit in metrics:
            if type(value := row.get(key)) in {int, float} and isfinite(value):
                fields.append(f"{label} {value:+.2f}{unit}" if key != "breadth_pct" else f"{label} {value:.2f}{unit}")
        if type(amount := row.get("amount")) in {int, float} and isfinite(amount):
            fields.append(f"成交额 {amount / 100_000_000:,.2f} 亿元")
        if is_changes:
            fields.extend(_rotation_change_evidence(row, detail=detail))
        else:
            if "net_inflow_cny" in row:
                net = row["net_inflow_cny"]
                fields.append(f"主力净额 {net / 100_000_000:+,.2f} 亿元" if net is not None else "同窗主力净额待核验")
            if state_label := row.get("state_label"):
                fields.append(_external_text(str(state_label)))
        fields.extend(_rotation_momentum(row.get("momentum"), detail=detail))
        if detail and type(row.get("valid_count")) is int and type(row.get("candidate_count")) is int:
            fields.append(f"有效样本 {row['valid_count']}/{row['candidate_count']}")
        if detail and row.get("breadth_reason"):
            fields.append(_external_text(str(row["breadth_reason"])))
        if data.get("mode") == "intraday" and type(row.get("rank_change")) is int:
            fields.append(f"较上个可比时点名次变化 {row['rank_change']:+d}")
        if link := rotation_link(row.get("evidence_link"), "轮动证据"):
            fields.append(link)
        lines.append("- " + " · ".join(fields))
        if detail and data.get("mode") == "intraday":
            points = row.get("trajectory") or data.get("trajectory") or []
            if points:
                lines.append("  - 可核验盘中轨迹 " + "、".join(f"{point['slot']} {point['return_pct']:+.2f}%" for point in points))
        if detail and isinstance(history := row.get("rank_history"), list):
            points = [f"{point['trade_date']} 第 {point['rank']} 名" for point in history
                      if isinstance(point, dict) and isinstance(point.get("trade_date"), str)
                      and type(point.get("rank")) is int]
            if points:
                label = f"近期 {row['rank_history_window']} 日窗口排名" if row.get("rank_history_window") else "近期排名"
                lines.append(f"  - {label} " + "、".join(points))
    if lines:
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def _web_result(raw: Any) -> dict[str, Any]:
    """将公网响应压缩成可显示的候选标题和链接，不交给其他模型。"""
    raw = raw if isinstance(raw, dict) else {}
    states = raw.get("search_statuses")
    checks = {
        f"search_{provider}": state
        for provider in ("tavily_mcp", "agently", "ddgs")
        if isinstance(states, dict) and (state := states.get(provider)) in
        ("returned", "error", "timeout", "empty", "unavailable", "parse", "missing_dep")
    }
    if raw.get("search_cached") is True:
        checks["search_cache"] = "reused"
    failure = {"error": "公网搜索没有返回可核实的候选链接。",
               "reason_code": "web_search_unverified", "data": checks}
    if raw.get("error") or not isinstance(raw.get("data"), list):
        return failure
    links = []
    for item in raw["data"][:5]:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        link = _news_link(item.get("url"), label="打开来源")
        if isinstance(title, str) and title.strip() and link:
            links.append(f"- {_external_text(title[:250])} · {link}")
    if not links:
        return failure
    provider = raw.get("provider")
    return {"data": {**checks, "links": links, "items_count": len(links), "verification_status": "index_only",
                     "data_source": provider if provider in ("tavily_mcp", "agently", "ddgs") else None}}


def _render_report_index(data: dict[str, Any], code: str) -> str:
    """从索引行交付研报元数据。"""
    rows = []
    for item in data["items"]:
        fields = (
            item.get("report_date"), item.get("broker"), item.get("title"), item.get("rating"),
            f"目标价 {item['target_price']}" if item.get("target_price") is not None else None,
            f"本年预测 EPS {item['eps_forecast_current']}" if item.get("eps_forecast_current") is not None else None,
            f"次年预测 EPS {item['eps_forecast_next']}" if item.get("eps_forecast_next") is not None else None,
        )
        line = " · ".join(_external_text(value) for value in fields if value not in (None, ""))
        if line:
            link = _news_link(item.get("url"), label="条目链接")
            rows.append(f"- {line}" + (f" · {link}" if link else ""))
    return "\n".join([f"{code} 研报索引", *rows]) if rows else ""


def _render_disclosures(data: dict[str, Any], code: str) -> str:
    """公告标题按纯文本呈现，原文入口来自已校验的披露源。"""
    if data.get("disclosure_status") != "available":
        return ""
    lines = [f"{code} · 近 30 个自然日（最多 5 条）",
             "以下是公告索引，正文未核实。请打开原文核对，不能由标题确认事件。"]
    for item in data["items"]:
        title = _external_text(item["title"])
        lines.append(f"- {item['date']} · {title} · [公告原文]({item['url']})")
    return "\n\n".join(lines)


def _render_portfolio(data: dict[str, Any], code: str) -> str:
    """在用户要求的持仓范围内，用同一份快照评估敞口与集中度。"""
    snapshot = data.get("summary")
    if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("positions"), list)
            or not isinstance(snapshot.get("read_at"), str)):
        raise ValueError("组合快照缺少完整持仓或读取时间")
    rows = snapshot["positions"]
    if any(not isinstance(row, dict) or not isinstance(row.get("stock_code"), str)
           or not row["stock_code"] for row in rows):
        raise ValueError("组合快照的持仓记录无效")
    header = f"持仓数据截至 {snapshot['read_at']}。"
    shown = [row for row in rows if not code or normalize_stock_code(row["stock_code"]) == code]
    if not shown:
        text = f"当前未持有 {code}。" if code else "当前无持仓。"
        return f"{text}\n\n{header}"
    total, exposure = portfolio_valuation(rows, snapshot.get("total_asset"))
    largest = max(shown, key=lambda row: row["market_value"]) if total else None
    concentration = (f"{largest['stock_code']} 占全部持仓市值 {largest['market_value'] / total:.1%}。"
                     if largest is not None else "市值不完整，暂无法核对持仓集中度。")
    if largest is not None:
        name = _external_text(largest.get("stock_name") or largest["stock_code"])
        weight = largest["market_value"] / total
        if code:
            concentration = f"{name} 占证券持仓市值 {weight:.1%}。"
        elif len(rows) == 1:
            concentration = f"证券持仓集中在 {name}，其市值占证券持仓的 {weight:.1%}。"
        else:
            concentration = (f"最大持仓为 {name}，占证券持仓市值 {weight:.1%}。"
                             "在涨跌幅相同的情况下，它对证券持仓市值的影响最大。")
    lines = [concentration]
    if not code:
        lines[0] = f"当前有 {len(rows)} 项持仓。{concentration}"
        if exposure is not None:
            lines.append(f"证券持仓市值占账户总资产的 {exposure:.1f}%。")
        profit = snapshot.get("position_profit")
        if type(profit) in (int, float) and isfinite(profit):
            result = f"{'盈利' if profit > 0 else '亏损'} {abs(profit):,.2f} 元" if profit else "持平"
            lines.append(f"账户显示浮动{result}。")
    return "\n\n".join(["".join(lines), header])


def _activity_source(data: dict[str, Any]) -> str:
    """为记录与真实空结果展示同一查询口径。"""
    if (data.get("source") != "qmt_shared" or not isinstance(data.get("rows"), list)
            or not all(isinstance(data.get(key), str) and data[key] for key in ("trade_date", "read_at"))):
        raise ValueError("交易记录缺少可核验的来源、日期或数据")
    return f"日期 {data['trade_date']}，读取于 {data['read_at']}。"


def _render_post_market_review(data: dict[str, Any]) -> str:
    """直接交付复盘要点和实际缺项。"""
    report = data.get("report")
    day = data["trade_date"]
    lines = [f"交易日 {day}"]
    if not report:
        return "\n\n".join([*lines, data.get("reason") or "所选交易日尚无可用证据。"])
    if data["status"] == "waiting":
        lines.append("正式复盘待发布。")
    if report.get("mode") == "historical_recalculation":
        lines.append("历史重算，采用查询时点已经可见的同日证据。")
    sections = report["sections"]
    if market := (sections.get("market") or {}).get("data"):
        metrics = [f"沪深 300 {n} 日 {value:+.2f}%" for n in (1, 5)
                   if (value := (market.get(f"r{n}") or {}).get("value")) is not None]
        if (breadth := (market.get("breadth") or [{}])[-1]).get("value") is not None:
            label = "A 股上涨占比" if breadth.get("representative") else "当前有效样本上涨占比"
            metrics.append(f"{label} {breadth['value']:.2f}%（{breadth.get('valid', 0)} 只有效）")
        if (amount := (market.get("amount") or {}).get("value")) is not None:
            metrics.append(f"成交额 {amount / 1e8:,.2f} 亿元")
        if metrics:
            lines.append(" · ".join(metrics))
    groups = ((sections.get("rotation") or {}).get("data") or {}).get("groups") or {}
    for group in groups.values():
        for board in group["rows"]:
            numbers = []
            for window in board["windows"]:
                parts = [f"涨跌 {window['return_pct']:+.2f}%"] if window.get("return_pct") is not None else []
                if window.get("net_inflow_cny") is not None:
                    parts.append(f"主力净额 {window['net_inflow_cny'] / 1e8:+.2f} 亿元")
                if window.get("price_flow"):
                    parts.append(f"价资{window['price_flow']}")
                if parts:
                    numbers.append(f"{window['sessions']} 日 " + "、".join(parts))
            if numbers:
                label = _external_text(board["name"])
                lines.append(f"- {rotation_link(board.get('evidence_link'), label) or label} · " + " · ".join(numbers))
    if check := sections.get("brief_check"):
        status = {"met": "满足", "not_met": "未满足", "insufficient": "证据不足"}
        for item in (check.get("data") or {}).get("items", []):
            values = "、".join(f"{test['label']} {status[test['status']]}" for test in item["checks"])
            links = " ".join(link for link in (
                rotation_link(item.get("baseline_link"), "晨报原证据"),
                rotation_link(item.get("evidence_link"), "今日证据"),
                rotation_link(item.get("intraday_link"), "盘中观察"),
            ) if link)
            if observed := item.get("intraday"):
                values += f" · 盘中有效观察 {observed['observed']}/{observed['expected']}"
            lines.append(f"- 晨报观察 · {item['name']} · {item['observation']} {values} {links}".rstrip())
        if check.get("reason"):
            lines.append(check["reason"])
    if events := sections.get("events"):
        for item in (events.get("data") or {}).get("items", []):
            minute = item["intraday"]
            lines.append(f"- {item['name']} {item['type']} · {item['source_at'][11:19]} · 分时 {minute['valid']}/{minute['expected']}")
            for disclosure in item.get("disclosures", []):
                timing = {"post_close": "盘后新增", "unknown": "发布时间待核验",
                          "before_move": "异动前发布", "later_in_session": "异动后发布"}[disclosure["timing"]]
                lines.append(f"  - {_news_link(disclosure['url'], label=_external_text(disclosure['title']))} · {timing}")
        if events.get("reason"):
            lines.append(events["reason"])
    for gap in report.get("pending", []):
        coverage = gap.get("coverage") or {}
        count = coverage.get("observed_board_count")
        suffix = f"（{count}/{coverage['board_count']}）" if count is not None else ""
        lines.append(f"- {gap['reason']}{suffix}")
    for gap in report.get("unresolved", []):
        candidates = "、".join(row["name"] for row in gap["candidates"])
        lines.append(f"- {gap['input']} · {gap['reason']}" + (f"（{candidates}）" if candidates else ""))
    if link := review_link(day):
        lines.append(link)
    return "\n\n".join(lines)


def _render_bar_math(query: BarMathQuery, data: dict[str, Any], code: str) -> tuple[str, str | None]:
    """核对归档标的和日期，按请求顺序用十进制价格计算差额。"""
    subject = f"{code} 在 {query.trade_date}"
    if (data.get("code"), data.get("trade_date")) != (code, query.trade_date):
        return f"{subject} 缺少目标日的原始行情，无法计算差额。", "archived_bar_missing"
    labels = {"open": "开盘价", "high": "最高价", "low": "最低价", "close": "收盘价"}
    missing = [labels[field] for field in dict.fromkeys((query.left, query.right)) if data.get(field) is None]
    if missing:
        return f"{subject} 的日线记录缺少{'和'.join(missing)}，无法计算差额。", "archived_prices_missing"
    from client.services.calculator import calculate_expression

    left, right = str(data[query.left]), str(data[query.right])
    receipt = calculate_expression("left - right", {"left": left, "right": right}, "元")
    if receipt["status"] != "ok":
        return receipt["error"], "archived_prices_missing"
    data["calculation"] = receipt
    origin = data.get("source") or "本地日线归档"
    return (f"{subject} 的{labels[query.left]}减{labels[query.right]}，"
            f"{left} - {right} = {receipt['result']} 元。数据来自{origin}。"), None


def _render(kind: str, data: dict[str, Any], code: str = "", *, question: str = "") -> str:
    """从已有工具响应直接展示事实。"""
    if kind == "web":
        return "\n\n".join(["以下是公网检索候选，正文未核实。", *data["links"]]) if data.get("links") else ""
    if kind == "quote":
        if isinstance(data.get("last_price"), float):
            data = {**data, "last_price": format(data["last_price"], ".15g")}
        columns = {"last_price": "最新价", **quote_columns(question)}
        verified = data.get("status") == VERIFIED_CLOSE
        columns["last_price"] = "已核验收盘价" if verified else "最新价"
        columns.update(change_pct="涨跌幅(%)", volume="成交量", as_of="数据时间")
        if verified:
            columns.update(trade_date="交易日", source_updated_at="网页更新时间")
        text = _values(data, columns)
        if not text or data.get("last_price") is None:
            return ""
        identity = _external_text(data.get("name") or data.get("stock_name") or "")
        subject = f"{identity}（{code}）" if identity and code else identity or code
        if subject:
            text = f"{subject} {text}"
        return text if verified or data.get("as_of") else f"{text}。行情时间未提供，无法确认实时性。"
    if kind == "market":
        return market_details(data)
    if kind in _PORTFOLIO_KINDS:
        return _render_portfolio(data, code)
    if kind in _ACTIVITY_KINDS:
        source = _activity_source(data)
        rows = data["rows"]
        if not rows:
            return ""
        fields = {"time": "时间", "stock_code": "代码", "stock_name": "名称", "side": "方向",
                  "volume": "数量", "price": "委托价" if kind == "order_read" else "成交价"}
        if kind == "order_read":
            fields.update(traded="已成交数量", status="委托状态")
        detail = "\n".join(f"- {_values(row, fields)}" for row in rows[:20])
        count = f"共 {len(rows)} 条，以上展示最近 20 条。" if len(rows) > 20 else f"共 {len(rows)} 条。"
        return f"{source}\n\n{count}\n\n{detail}"
    if kind == "account":
        fields = {"cash": "可用资金", "total_asset": "总资产", "market_value": "持仓市值",
                  "frozen_cash": "冻结资金", "total_profit": "总盈亏", "today_profit": "今日盈亏"}
        lines = [] if code else [_values(data.get(key) or {}, fields) for key in ("asset", "summary")]
        positions = data.get("positions", (data.get("summary") or {}).get("positions"))
        if positions is not None:
            if code:
                positions = [item for item in positions
                             if normalize_stock_code(item.get("stock_code") or "") == code]
            lines.extend(_values(item, {"stock_code": "代码", "stock_name": "名称", "volume": "股数",
                                         "avg_price": "成本价", "last_price": "现价",
                                         "market_value": "市值", "profit_ratio": "盈亏比例(%)"})
                         for item in positions)
            if not positions:
                lines.append(f"当前未持有 {code}" if code else "当前无持仓")
        return "\n".join(f"- {line}" for line in lines if line)
    if kind == "disclosure":
        return _render_disclosures(data, code)
    if kind == "news":
        lines = []
        for item in data.get("items") or []:
            fields = {key: _external_text(item[key]) for key in ("title", "source") if item.get(key) is not None}
            if item.get("publish_time") is not None:
                fields["publish_time"] = _external_text(item["publish_time"])
            line = _values(fields, {"title": "标题", "publish_time": "时间", "source": "来源"})
            lines.append(" · ".join(part for part in (line, _news_link(item.get("url"))) if part))
        refresh = (data.get("refresh") or {}).get("status")
        if lines and refresh in {"collecting", "failed", "busy", "partial"}:
            lines.insert(0, "以下为已收录的新闻，未核实是否为最新结果：")
        return ("以下为媒体新闻索引，不能据此确认公告内容或股价变动原因。\n\n"
                + "\n".join(f"- {line}" for line in lines if line)) if lines else ""
    dates, closes = data.get("dates") or [], data.get("close") or []
    columns = [("open", "开盘"), ("high", "最高"), ("low", "最低"), ("close", "收盘")]
    if data.get("volume"):
        columns.append(("volume", "成交量" + (f"（{data['volume_unit']}）" if data.get("volume_unit") else "")))
    if data.get("amount"):
        columns.append(("amount", "成交额（元）"))
    rows = ["| 日期 | " + " | ".join(label for _, label in columns) + " |", "|---|" + "---:|" * len(columns)]
    cols = [data.get(key) or [] for key, _ in columns]
    for index, day in enumerate(dates[:len(closes)]):
        label = f"{day}（部分周期）" if day in (data.get("partial_dates") or []) else day
        cells = [label, *(col[index] if index < len(col) and col[index] is not None else "缺失" for col in cols)]
        rows.append("| " + " | ".join(format(cell, ".15g") if isinstance(cell, float) else str(cell) for cell in cells) + " |")
    if len(rows) <= 2:
        return ""
    subject = _values(data, {"code": "证券", "period": "周期"})
    provenance = f"最后一根日期：{dates[-1]}"
    if data.get("aggregation") == "daily":
        provenance += "；由日 K 聚合"
    return "\n\n".join(part for part in (subject, provenance, "\n".join(rows)) if part)


def _daily_layout(clause: str) -> str:
    """识别要求按股票排版的两种呈现方式。"""
    if "表" in clause and wants_table(clause):
        return "table"
    if re.search(r"(?:每(?:只(?:股票|证券)?|股|个标的)|各自|各)\s*(?:各|只|仅)?(?:给|占|用|写|列|输出)?\s*(?:一|1)行", clause):
        return "line"
    return ""


def _daily_presentation_only(clause: str) -> bool:
    """纯呈现要求可并入计算，不代替独立的查数或概念解释。"""
    if not re.fullmatch(r"[^。！？；;\n]+[。！]?", clause):
        return False
    formats = r"(?:用|以)(?:一张|同一张)?表(?:格)?(?:呈现|展示|输出)?|每(?:只(?:股票|证券)?|股|个标的)(?:各|只|仅)?(?:占|用|写|列)?(?:一|1)行"
    fields = r"(?:选中|实际|两个|交易)?日期|(?:差额|差值|涨跌)?方向|单位|分值|精度"
    columns = rf"(?:写出|注明|标明|给出|标注|列出)(?:{fields})(?:[、和及，,](?:{fields}))*"
    return bool(re.fullmatch(rf"(?:请|最后)?(?:(?:{formats})[，,、]?)*(?:{columns})?[。！]?", clause))


def _permits_prior_close(clause: str) -> bool:
    """识别允许使用区间外前收的口径。"""
    return bool(re.fullmatch(r"(?:(?:允许|可用|可以用)前收(?:取自|来自|用)?区间(?:外|之前)|"
                             r"前收(?:允许|可以|可)(?:取自|来自|用)区间(?:外|之前))[。！]?", clause))


def _daily_layout_reply(items: list[dict[str, Any]], layout: str) -> str:
    """每个证券生成一条正文或表格行。并列日期和缺口保留在所属证券内。"""
    securities: dict[str, tuple[list[DailyDisplay], list[str]]] = {}
    for item in items:
        for symbol, display, note in item["_daily_display"][1]:
            details, notes = securities.setdefault(symbol, ([], []))
            details.extend(display)
            if note:
                notes.append(" ".join(note.splitlines()))

    lines = []
    for symbol, (details, notes) in securities.items():
        label = details[0].label if details else symbol
        values = list(dict.fromkeys([*(entry.detail for entry in details), *notes]))
        result = " · ".join(values)
        if layout == "line":
            lines.append(f"- {label} · {result}")
            continue
        dates = "、".join(dict.fromkeys(day for entry in details for day in entry.dates)) or "未核实"
        safe_result = result.replace("|", "\\|")
        lines.append(f"| {label} | {dates} | {safe_result} |")
    if layout == "table":
        lines[:0] = ["| 证券 | 交易日期 | 核对结果 |", "| --- | --- | --- |"]
    return "\n".join(lines)


def _visible_reply(displayed: list[dict[str, Any]], question: str = "") -> str:
    """先交付各问的结论或缺口，再附可核对的查询明细。"""
    def section(item: dict[str, Any], body: str, *, quote_details: bool = False) -> str:
        if item.get("_calendar_reply"):
            return body if len(displayed) == 1 else f"**交易日历**\n\n{body}"
        if (item.get("_indicator_reply") and len(displayed) == 1) or item["kind"] in {"analysis", "direct", "role", "clarify", "trade_unsupported", "bar_math", "daily_bars"}:
            return body
        label = "报价明细" if quote_details and item["kind"] == "quote" else _LABEL[item["kind"]]
        if item["kind"] in {"quote", "kline"} and item.get("code") and any(
            group.get("time", {}).get("mode") in {"on_date", "range", "last_n_bars", "last_n_sessions"}
            for group in item.get("_indicator_arguments", {}).get("requests", [])
        ):
            label = f"{item['code']} 历史行情"
        return f"**{label}**\n\n{body}"

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in displayed:
        if detail := item.get("_daily_display"):
            groups.setdefault(detail[0], []).append(item)
    if groups:
        parts: list[str] = []
        plain: list[dict[str, Any]] = []
        for item in displayed:
            if detail := item.get("_daily_display"):
                if group := groups.pop(detail[0], None):
                    if plain:
                        parts.append(_visible_reply(plain, question))
                        plain = []
                    parts.append(_daily_layout_reply(group, detail[0]))
            else:
                plain.append(item)
        if plain:
            parts.append(_visible_reply(plain, question))
        return "\n\n".join(parts)

    quotes = [item for item in displayed if item["kind"] == "quote"]
    if quotes and wants_table(question):
        table = quote_table(quotes, question)
        others = [item for item in displayed if item["kind"] != "quote"]
        return table + ("\n\n" + _visible_reply(others) if others else "")

    leads = [item for item in displayed if item.get("_summary")]
    narratives = [item for item in displayed if item["kind"] in {"analysis", "direct", "role"}
                  and item["status"] in {"completed", "partial"}]
    if not leads or len(leads) == 1 and not narratives:
        return "\n\n".join(section(item, item["text"]) for item in displayed)
    opening = (section(leads[0], leads[0]["_summary"]) if len(leads) == 1 else
               "**总结**\n\n" + " ".join(dict.fromkeys(item["_summary"] for item in leads)))
    details = [section(item, item["text"].removeprefix(item["_summary"] + "\n\n") if item.get("_summary") else item["text"],
                       quote_details=len(leads) == 1 and item is leads[0])
               for item in displayed if item not in narratives]
    return "\n\n".join([opening, *(item["text"] for item in narratives), *dict.fromkeys(details)])


def _answer_presentation(displayed: list[dict[str, Any]], body: str) -> dict[str, Any] | None:
    """将已交付的结论与实质缺口按子任务关联，摘要中的文字必须能从权威正文读回。"""
    if not any(item.get("_excerpts") for item in displayed):
        return None
    excerpts = []
    for item in displayed:
        parts = item.get("_excerpts") or {}
        if not parts:
            role = "lead" if item["status"] == "completed" else "gap"
            parts = {role: item.get("_summary") or item["text"]}
        for role, text in parts.items():
            if not text or text not in body:
                return None
            excerpts.append({"task_id": item["task_id"], "role": role, "text": text})
    return {"version": 1, "excerpts": excerpts}


def _tool_evidence(kind: str, data: Any, outcome: str) -> dict[str, Any]:
    """保留能核对工具结论的业务字段，不采集账户资产、持仓或计划正文。"""
    evidence: dict[str, Any] = {"outcome": outcome}
    if not isinstance(data, dict):
        return evidence
    if kind in _ACTIVITY_KINDS and isinstance(data.get("rows"), list):
        evidence.update(data_source=data.get("source"), as_of=data.get("read_at"),
                        trade_date=data.get("trade_date"), items_count=len(data["rows"]))
    elif kind in _PORTFOLIO_KINDS and isinstance(summary := data.get("summary"), dict):
        evidence.update(data_source=summary.get("source"), as_of=summary.get("read_at"))
    if kind == "quote":
        evidence.update({key: data.get(key) for key in ("last_price", "change_pct", "as_of")})
        if data.get("status") == VERIFIED_CLOSE:
            evidence.update(verification_status=VERIFIED_CLOSE, trade_date=data.get("trade_date"),
                            data_source=data.get("source"))
    elif kind == "kline" and isinstance(dates := data.get("dates"), list):
        evidence.update(items_count=len(dates), last_date=dates[-1] if dates else None,
                        data_source=data.get("source"))
    elif kind == "bar_math" and data:
        evidence.update(trade_date=data.get("trade_date"), data_source=data.get("data_source"))
    elif kind == "sector_rotation":
        evidence.update({key: data[key] for key in
                         ("status", "reason_code", "mode", "trade_date", "slot", "as_of", "version", "benchmark", "window", "coverage",
                          "profile", "metric", "known_at", "fund_version", "fund_observed_at")
                         if key in data})
        groups = data.get("groups") or {"selected": data}
        evidence["evidence_links"] = [row["evidence_link"] for group in groups.values() for row in group.get("rows", [])
                                      if isinstance(row, dict) and rotation_link(row.get("evidence_link"), "轮动证据")]
    elif kind == "morning_brief" and isinstance(rotation := data.get("rotation"), dict):
        evidence.update(trade_date=data.get("trade_date"), market_as_of=data.get("market_as_of"),
                        known_at=rotation.get("known_at"), rotation_status=rotation.get("status"),
                        versions={group: {key: source.get(key) for key in ("version", "fund_version")}
                                  for group, source in rotation.get("groups", {}).items()})
    elif kind == "post_market_review":
        report = data.get("report") or {}
        rotation = (report.get("sections", {}).get("rotation") or {}).get("data") or {}
        evidence.update(trade_date=data.get("trade_date"), report_status=data.get("status"), known_at=report.get("known_at"),
                        pending=report.get("pending"), versions={group: {
                            "return": scope["returns"]["1"].get("version"),
                            "fund_flow": scope["funding"]["1"].get("version"),
                        } for group, scope in rotation.get("groups", {}).items()})
    elif kind == "news":
        items, refresh = data.get("items"), data.get("refresh")
        if isinstance(items, list):
            evidence["items_count"] = len(items)
        if isinstance(refresh, dict):
            evidence["refresh_status"] = refresh.get("status")
    elif kind == "disclosure":
        evidence.update({key: data.get(key) for key in
                        ("data_source", "verification_status", "disclosure_status")})
        if isinstance(items := data.get("items"), list):
            evidence["items_count"] = len(items)
    elif kind == "web":
        evidence.update({key: data[key] for key in ("items_count", "data_source", "verification_status",
                         "search_tavily_mcp", "search_agently", "search_ddgs", "search_cache") if key in data})
    elif kind == "market" and isinstance(overview := data.get("overview"), dict):
        snapshot = overview.get("dated") if isinstance(overview.get("dated"), dict) else overview
        evidence.update({key: overview.get(key) for key in ("timestamp", "as_of", "stale", "date_basis")})
        for key in ("timestamp", "as_of", "date_basis", "breadth_basis", "sample_version"):
            if snapshot.get(key) not in (None, "") and evidence.get(key) in (None, ""):
                evidence[key] = snapshot[key]
        evidence["data_source"] = overview.get("source")
        evidence["limit_status"] = data.get("limit_status")
        limit_snapshot = data.get("limit_up_down")
        if isinstance(limit_snapshot, dict) and limit_snapshot.get("timestamp"):
            evidence["limit_timestamp"] = limit_snapshot["timestamp"]
    return evidence


def _render_plans(data: Any, code: str) -> str:
    """直接展示查询到的生效计划，不用模型补写交易建议。"""
    if code:
        if data is None:
            return ""
        if not isinstance(data, dict):
            raise ValueError("单股交易计划不是对象")
        plans = [data]
    else:
        if not isinstance(data, list):
            raise ValueError("生效计划列表不是数组")
        plans = data
    blocks = []
    for plan in plans:
        if not isinstance(plan, dict) or not plan.get("stock_code") or (code and plan["stock_code"] != code):
            raise ValueError("交易计划返回的标的不符")
        action = {"hold": "持有", "add": "加仓", "reduce": "减仓", "stop_loss": "止损"}
        lines = [_values(plan, {"stock_code": "代码", "stock_name": "名称", "plan_date": "生成日期",
                               "expires_at": "有效至", "plan_version_id": "计划版本", "target_weight": "目标仓位"})]
        if plan.get("action"):
            lines.append(f"计划动作：{action.get(plan['action'], plan['action'])}")
        for key, label in (("take_profit", "止盈"), ("stop_loss", "止损"), ("add_plan", "加仓")):
            for item in plan.get(key) or []:
                lines.append(f"{label}：{_values(item, {'condition': '条件', 'action': '动作'})}")
        for key, label in (("reason", "理由"), ("risk", "风险")):
            if plan.get(key):
                lines.append(f"{label}：{plan[key]}")
        blocks.append("\n".join(f"- {line}" for line in lines))
    return "\n\n".join(blocks)


def _condition(task: Task, quote: dict[str, Any], *, evaluation_date: date) -> tuple[str, str, str] | None:
    """按报价证据判定上涨，区分未上涨和证据不足。"""
    data = quote.get("data") or {}
    change = data.get("change_pct")
    if (quote["status"] != "completed" or (type(change) is not int and type(change) is not float)
            or not isfinite(change)):
        return "failed", "未取得有效涨跌幅，无法判断条件，未查询新闻。", "condition_quote_unavailable"
    if task.if_up == "today" and str(data.get("as_of") or "")[:10] != evaluation_date.isoformat():
        return "failed", "当前报价不能证明今天的涨跌，未查询新闻。", "condition_quote_stale"
    if change <= 0:
        return "condition_unmet", f"涨跌幅为 {change}%，未上涨，未查询新闻。", "condition_not_up"
    return None


def _combine_close_analysis(tasks: list[Task]) -> list[Task]:
    """将同一明确交易日的市场复盘和板块分析交给一次生成及复核。"""
    if any(task.depends_on for task in tasks):
        return tasks
    markets = [(i, task, task.review, task.analysis) for i, task in enumerate(tasks)
               if task.review and "market" in task.review.sections and task.analysis
               and task.analysis.read_kinds == {"post_market_review"}]
    sectors = [(i, task.rotation, task.analysis) for i, task in enumerate(tasks)
               if task.rotation and task.analysis and task.analysis.read_kinds == {"sector_rotation"}]
    if len(markets) != 1 or len(sectors) != 1:
        return tasks
    market_index, market, review, market_plan = markets[0]
    sector_index, rotation, sector_plan = sectors[0]
    first, second = sorted((market_index, sector_index))
    question = f"{tasks[first].question}\n{tasks[second].question}"
    trade_date = market_plan.date or review.trade_date
    if (not trade_date or not trade_date[0].isdigit() or trade_date != (sector_plan.date or rotation.trade_date)
            or review.known_at != rotation.known_at or len(question) > 600
            or market_plan.model_dump(exclude={"reads", "date"}) != sector_plan.model_dump(exclude={"reads", "date"})):
        return tasks
    combined = market.model_copy(update={"question": question, "rotation": rotation, "analysis": market_plan.model_copy(
        update={"date": trade_date, "reads": [AnalysisRead(kind="post_market_review"), AnalysisRead(kind="sector_rotation")]},
    )})
    observe.record("routing.close_analysis_combined", data={"task_ids": [first + 1, second + 1], "trade_date": trade_date})
    return [combined if index == first else task for index, task in enumerate(tasks) if index != second]


async def run_chat_tasks(
    message: str, *, session_id: str, history: list[dict[str, Any]],
    pending: list[dict[str, Any]], on_event: _Emit, role_run: _RoleRun | None = None,
    can_confirm_plan: bool = True, clarification_id: str | None = None,
    before_plan_publish: Callable[[], None] | None = None, max_role_tasks: int = 3,
    load_memory: Callable[[str], Awaitable[str]] | None = None,
) -> dict[str, Any]:
    """并行执行无依赖项，按原顺序收集状态与证据。"""
    started = monotonic()
    route_status = "request_failed"
    route_issue: dict[str, Any] = {}
    task_kinds: list[str] = []
    route_evidence: list[dict[str, Any]] = []
    model_steps = 0
    graph: dict[str, Any] | None = None
    restored: dict[int, int] = {}
    analysis_message = message
    source_request = message
    resumed_company_event = None
    resumed_etf = None
    resumed_stock_unlock = None
    resumed_company_ir = None
    term_correction = _TERM_CORRECTION.fullmatch(message.strip())
    if (not clarification_id and len(pending) == 1 and pending[0]["task"].get("clarification_sector")
            and (term_correction or _SECTOR_CORRECTION.fullmatch(message.strip()))):
        clarification_id = pending[0]["id"]
        observe.record("clarification.correction_matched", data={"clarification_id": clarification_id})
    web_query = explicit_web_query(message) if not clarification_id else ""
    observe.record("routing.received", {
        "message": message, "selected_history": history[-6:], "pending": pending,
        "clarification_id": clarification_id, "external_search_query": web_query or None,
    }, label="routing_candidates_input", data={"session_id": session_id, "history_limit": 6})
    try:
        if web_query:
            symbols, current_symbols, consumed = {}, {}, set()
            tasks = [Task(kind="web", question="查询公开网页")]
        elif clarification_id:
            entry = next((item for item in pending if item["id"] == clarification_id), None)
            if entry is None:
                observe.record("clarification.rejected", data={"clarification_id": clarification_id, "reason": "not_pending"})
                return {"outcomes": [], "pending": pending, "error": "这项澄清已结束或不属于当前会话。"}
            observe.record("clarification.source", entry, label="continued_clarification", data={
                "clarification_id": clarification_id, "origin_trace_id": entry["origin_trace_id"],
            })
            original = Task.model_validate(entry["task"])
            selection = entry.get("sector_selection")
            etf_selection = entry.get("etf_selection")
            stock_unlock_selection = entry.get("stock_unlock_selection")
            company_ir_selection = entry.get("company_ir_selection")
            current_symbols = ({} if selection or etf_selection or stock_unlock_selection or company_ir_selection
                               else await asyncio.to_thread(_symbols, [message]))
            if etf_selection:
                from client.services.chat_etf_holdings import etf_choice

                resumed_etf = etf_choice(etf_selection, message)
                if resumed_etf is None:
                    return {"outcomes": [], "pending": pending, "error": "请从卡片选择基金，或输入所列基金的名称或代码。"}
                tasks, consumed, symbols = [original], {clarification_id}, {}
                analysis_message = original.question
            elif stock_unlock_selection:
                from client.services.chat_stock_unlock_reduction import unlock_choice

                resumed_stock_unlock = unlock_choice(stock_unlock_selection, message, now_beijing())
                if resumed_stock_unlock is None:
                    return {"outcomes": [], "pending": pending, "error": "请点选已列的批次，或输入能唯一确认批次的披露日期、股东或公告编号。"}
                tasks, consumed, symbols = [original], {clarification_id}, {}
                analysis_message = original.question
            elif company_ir_selection:
                from client.services.chat_company_ir import ir_choice

                resumed_company_ir = ir_choice(company_ir_selection, message, now_beijing())
                if resumed_company_ir is None:
                    return {"outcomes": [], "pending": pending, "error": "请点选已列的活动，或输入对应的唯一日期或编号。"}
                tasks, consumed, symbols = [original], {clarification_id}, {}
                analysis_message = original.question
            elif event_selection := entry.get("company_event_selection"):
                from client.services.chat_company_event import event_choice

                resumed_company_event = event_choice(event_selection, message, now_beijing())
                if resumed_company_event is None:
                    return {"outcomes": [], "pending": pending, "error": "请选择实际列出的事项，或输入能唯一确认该批次的披露日期。"}
                tasks, consumed, symbols, current_symbols = [original], {clarification_id}, {}, {}
                analysis_message = original.question
            elif selection and (original.analysis or original.rotation):
                reply = message.strip()
                choices = [item for item in selection["choices"]
                           if reply.casefold() == item["code"].casefold() or reply == item["name"]]
                if len(choices) != 1:
                    return {"outcomes": [], "pending": pending, "error": "请点选候选板块，或输入候选的完整名称或代码。"}
                if original.analysis:
                    reads = [read.model_copy(update={"focus": choices[0]["code"]})
                             if read.kind == "sector" and read.focus and read.focus.strip() == selection["focus"] else read
                             for read in original.analysis.reads]
                    original = original.model_copy(update={"analysis": original.analysis.model_copy(update={"reads": reads})})
                elif original.rotation:
                    rotation = original.rotation.model_copy(update={
                        "board_name": "", "board_id": choices[0]["code"], **selection.get("snapshot", {}),
                        **{key: choices[0][key] for key in ("group", "version") if key in choices[0]},
                    })
                    original = original.model_copy(update={"rotation": rotation})
                tasks, consumed, symbols = [original], {clarification_id}, {}
                analysis_message = original.question
            elif original.kind == "clarify":
                symbols = await asyncio.to_thread(_symbols, [original.question, message])
                original_request = entry.get("source_request") or original.question
                target = {"原请求": original_request, "追问": clarification_cards([entry])[0]["question"]}
                analysis_message = original_request + "\n" + message
                sector_replies = original.clarification_sector.replies() if original.clarification_sector else {}
                if original.clarification_sector:
                    target["原板块称呼"] = original.clarification_sector.term
                if original.clarification_sector and term_correction:
                    # 旧猜测只在原卡和归档保留，解释已明确的术语无需再猜错字所指。
                    target = {"原请求": message, "追问": "", "待解释概念": term_correction["term"].strip()}
                    symbols = current_symbols
                elif original.clarification_sector and message.strip() in sector_replies:
                    if meaning := sector_replies[message.strip()]:
                        target["待解释概念"] = meaning
                    else:
                        target["按原名查询板块"] = original.clarification_sector.term
                elif message.strip() in original.clarification_subjects:
                    target["已确认对象"] = message.strip()
                elif message.strip() in original.clarification_intents:
                    target["用户选定的理解"] = message.strip()
                elif message.strip() == _ASK_FOR_INTENTS:
                    target["操作"] = _ASK_FOR_INTENTS
                    source_request = original_request
                model_steps += 1
                plan = await plan_turn(message, [], symbols, [], session_id=session_id, target=target)
                tasks, _ = _resume_tasks(plan, [], current_symbols)
                if sum(not task.depends_on for task in tasks) > 1:
                    raise ValueError("定向澄清只能继续一个原子请求")
                consumed = {clarification_id} if tasks else set()
            else:
                symbols = current_symbols
                codes = set(current_symbols.values())
                # 专用输入只接受单个股票名称或代码，避免把否定或附加命令当成确认。
                reply = symbol_key(message.strip().strip("。！？.!?"))
                code = current_symbols.get(reply) if len(codes) == 1 else None
                observe.record("clarification.stock_resolved", {"reply": message, "candidates": current_symbols, "code": code},
                               label="stock_disambiguation", data={"clarification_id": clarification_id, "resolver": "host"})
                plan = TurnPlan(tasks=[original.model_copy(update={"stock": code, "resume_id": clarification_id})])
                tasks, consumed = _resume_tasks(plan, pending, current_symbols)
        else:
            current_symbols = await asyncio.to_thread(_symbols, [message])
            symbols = await asyncio.to_thread(_symbols, [h["content"] for h in history[-6:] if h.get("role") == "user"])
            observe.record("context.stock_candidates", {"history": symbols, "current_message": current_symbols},
                           label="candidate_symbols", data={"history_limit": 6})
            symbols.update(current_symbols)
            model_steps += 1
            plan = await plan_turn(message, history, symbols,
                                   [entry for entry in pending if not entry.get("sector_selection")],
                                   session_id=session_id, current_symbols=current_symbols)
            tasks, consumed = _resume_tasks(plan, pending, current_symbols)
            if not consumed:
                tasks = _combine_close_analysis(tasks)
        if model_steps:
            model_steps += plan._route_repairs
        entries = [row for row in pending if row["id"] in consumed and row.get("graph")]
        if entries:
            origins = {row["graph"]["id"] for row in entries}
            if len(origins) != 1:
                raise ValueError("跨轮的独立澄清请分别续接")
            graph = {**entries[0]["graph"], "outputs": dict(entries[0]["graph"]["outputs"])}
            if clarification_id:
                restored[entries[0]["graph_task"]] = len(tasks)
            else:
                for entry in entries:
                    restored[entry["graph_task"]] = next(i for i, p in enumerate(plan.tasks, 1) if p.resume_id == entry["id"])
            _resume_graph(tasks, graph, restored)
        report_codes = set((current_symbols or symbols).values())
        if len(report_codes) == 1:
            report_code = next(iter(report_codes))
            # 本轮已明确的唯一证券是默认范围。模型的宽范围候选必须有用户本轮的明确要求。
            allow_wide_report = not current_symbols or bool(_REPORT_WIDE_SCOPE.search(message))
            for index, task in enumerate(tasks, 1):
                if task.kind == "role" and task.report_evidence == "content" and not task.stock and not (task.all_reports and allow_wide_report):
                    tasks[index - 1] = task.model_copy(update={"stock": report_code, "all_reports": False})
                    observe.record("routing.report_stock_bound", data={
                        "task_id": index, "stock_code": report_code, "model_requested_wide": task.all_reports,
                        "source": "current_message" if current_symbols else "session_history",
                    })
        task_kinds = [task.kind for task in tasks]
        route_evidence = [{
            "task_id": index, "kind": task.kind,
            "code": symbols.get(symbol_key(task.stock or "")),
            "depends_on": task.depends_on[0] if task.depends_on else None, "if_up": task.if_up,
            **({"source_task_ids": task.depends_on, "use_result": task.use_result} if task.use_result else {}),
        } for index, task in enumerate(tasks, 1)]
        route_status = "planned" if tasks else "empty_plan"
        observe.record("routing.dispatch_plan", [
            {"task_id": index, "candidate_stock": task.stock,
             "resolved_stock": symbols.get(symbol_key(task.stock or "")), **task.model_dump()}
            for index, task in enumerate(tasks, 1)
        ], label="normalized_tasks", data={
            "mode": "explicit_search" if web_query else ("clarification" if clarification_id else "model"),
            "logical_routing_requests": model_steps, "consumed_clarification_ids": sorted(consumed),
        })
    except asyncio.CancelledError:
        route_status = route_issue["error_kind"] = "cancelled"
        raise
    except observe.EvidenceError:
        raise
    except ChatPromptConfigurationError as exc:
        route_status = "configuration_error"
        observe.record("routing.prompt_configuration_error", data={"detail": str(exc)})
        return {"outcomes": [], "pending": pending, "route_failure": route_status, "error": f"AI 对话配置异常。{exc}。"}
    except ChatLimitError as exc:
        route_status = "budget_denied"
        return {"outcomes": [], "pending": pending, "route_failure": route_status, "error": str(exc)}
    except TimeoutError:
        route_status = "timeout"
        observe.record("routing.failed", data={"reason": route_status})
        logger.warning("对话意图识别超时")
        return {"outcomes": [], "pending": pending, "route_failure": route_status,
                "error": "本轮意图识别超时，请重试。"}
    except ValueError as exc:
        route_status = "invalid_plan"
        route_issue = _route_issue(exc)
        observe.record("routing.failed", data={"reason": route_status, **route_issue})
        logger.warning("对话路由结构校验失败: %s", route_issue)
        return {"outcomes": [], "pending": pending, "route_failure": route_status,
                "error": "本轮任务未通过结构校验。请查看轨迹中的失败原因，然后重试。"}
    except Exception as exc:
        observe.record("routing.failed", data={"reason": route_status, "error_kind": type(exc).__name__})
        logger.warning("对话意图请求失败: %s", type(exc).__name__)
        return {"outcomes": [], "pending": pending, "route_failure": route_status,
                "error": "意图识别服务请求失败，请稍后重试。"}
    finally:
        record_chat_route(status=route_status, task_kinds=task_kinds,
                          duration_ms=(monotonic() - started) * 1000, tasks=route_evidence, **route_issue)
    if not tasks:
        return {"outcomes": [], "pending": pending, "error": "请把请求缩小到每轮最多六项。"}

    labels = "、".join(dict.fromkeys(_LABEL[task.kind] for task in tasks))
    scope_state = "done"
    if len(tasks) == 1 and tasks[0].analysis and tasks[0].analysis.trend_continuation:
        scope_summary = "核对近期行情，并判断现有资料对后续走势能说明什么。"
    elif len(tasks) == 1 and tasks[0].kind == "clarify":
        scope_state = "waiting"
        scope_summary = "还需要确认要查的对象或问题范围。"
    elif len(tasks) == 1:
        scope_summary = f"本轮任务是{labels}。"
    else:
        scope_summary = f"本轮有 {len(tasks)} 项请求，涉及{labels}。"
    on_event({"type": "analysis_step", "data": {"stage": "scope", "state": scope_state, "summary": scope_summary}})
    if not any(task.memory_request for task in tasks):
        observe.record("memory.auto.not_triggered", data={"reason": "no_memory_consumer"})

    futures: list[asyncio.Task[dict[str, Any]]] = []
    task_spans: dict[int, str] = {}
    turn_calls = TurnCalls()
    turn_started = now_beijing()
    turn_date = turn_started.date()
    synthesis_steps = 0
    format_retry_available = True
    research_rounds_left = max_tool_rounds()
    specialist_slots = asyncio.Semaphore(2)
    read_slots = asyncio.Semaphore(4)
    close_supplements: dict[tuple[str, str], tuple[str, str]] = {}
    role_tasks = [index for index, task in enumerate(tasks, 1) if task.kind == "role"]
    allowed_roles = set(role_tasks[:max(0, max_role_tasks)])
    result_sources = {dep for task in tasks if task.use_result == "evidence" for dep in task.depends_on}
    first_plan = next((i for i, item in enumerate(tasks, 1) if item.kind == "plan"), 0)

    async def execute(task_id: int, task: Task) -> dict[str, Any]:
        """执行一项任务，所有返回都携带原子问题与状态。"""
        nonlocal synthesis_steps, research_rounds_left
        professional: SpecialistReview | None = None

        def done(status: str, text: str, **fields: Any) -> dict[str, Any]:
            if professional and professional.roles and status not in {"waiting_clarification", "unsupported"}:
                fields["professional_review"] = professional.outcome()
                if professional.failure:
                    notice = professional.notice()
                    if parts := fields.get("_excerpts"):
                        gap = parts.get("gap")
                        parts["gap"] = f"{gap}\n\n{notice}" if gap and text.endswith(gap) else notice
                    text = f"{text}\n\n{notice}"
                    if professional.required and status in {"completed", "partial"}:
                        status = "partial"
                        fields.setdefault("reason_code", "professional_review_incomplete")
            if task.kind == "quote" and local_only:
                fields["_local_only"] = True
            return {"task_id": task_id, "question": task.question, "kind": task.kind,
                    "status": status, "text": text, **fields}

        def emit(event: str, **fields: Any) -> None:
            on_event({"type": event, "data": {"task_id": task_id, **fields}})

        user_clause = analysis_message if len(tasks) == 1 else _source_scope(analysis_message, task.source_clause or task.question)
        daily_listing = bool(re.search(r"逐日|逐天|每天|每个交易日|各天|各日", user_clause)
                             and "收盘" in user_clause and not re.search(
                                 r"涨跌幅|收益|波动|均线|回撤|对比|走势如何|分析一下|是否|为什么|原因|最高|最低", user_clause))
        # 对已经拆出的数据读取任务，按原问点名的股本字段选择工具。角色转述可能自行加上估值算式。
        capital_read = (bool(re.search(r"股本|换手率|市值", user_clause))
                        and bool(re.search(r"查询|查[询一看下]|多少|给[我出数]|列出|各是|分别|[？?]", user_clause))
                        and not re.search(r"为什么|原因|分析|解读|评价|趋势|走势|怎么看|建议|预测|合理|影响|筛选|排名|比较|研报", user_clause))
        local_only = task.source_mode in {"local", "local_selected"} or _archive_only(user_clause)
        restricted = "本项限定本地资料，这项读取需要访问外部来源。"

        async def read_with_progress(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            """每轮按标的限制一次公开日线补查，相同窗口共享实际结果。"""
            if (name == "get_public_daily_closes"
                    and arguments.get("end_date") == turn_date.isoformat()
                    and arguments.get("code") in dict(INDEX_CODES)):
                window = (arguments["start_date"], arguments["end_date"])
                if close_supplements.setdefault((name, arguments["code"]), window) != window:
                    return {"error": "本轮已核对该标的的收盘日线。", "reason_code": "daily_close_already_checked"}
            async with read_slots:
                return await _read_analysis_tool(turn_calls, task_id, name, arguments, emit)

        async def query_indicators(codes: list[str], *, financial_source: str | None = None) -> dict[str, Any]:
            """按原有计划的证券约束执行一次真实指标查询。"""
            from client.services.chat_stock_indicators import bind_daily_times, indicator_arguments, indicator_text
            from client.services.stock_indicators import BAR_KEYS, FINANCIAL, TOOL

            from client.services.market_aggregate import is_etf
            if any(is_etf(c) for c in codes):
                return done("unsupported", "本次个股指标查询的范围为股票。", reason_code="unsupported_instrument")
            if missing := _missing_read_tool(INDICATOR_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            try:
                clause = f"本项是{_LABEL[task.kind]}。{task.question}。对应用户原话：{user_clause}"
                days = ()
                if capital_read and not history and not pending and not clarification_id and len(tasks) == 1:
                    clause = user_clause
                elif (not history and not pending and not clarification_id and not financial_source
                        and not getattr(observe.current_run(), "chat_references", [])
                        and user_clause in message and task.kind in {"analysis", "kline", "quote"}):
                    days = historical_market_dates(user_clause, turn_date)
                    if days:
                        clause += "。本项已确认的行情日期按原文顺序为 " + "、".join(days)
                if any(task_id in item.depends_on and (item.if_up or item.when_change) for item in tasks):
                    clause += "。本项后续条件依赖同一报价的涨跌幅，同时核对 change_pct。"
                arguments = await asyncio.to_thread(indicator_arguments, clause, codes, turn_date.isoformat(), session_id)
                if days:
                    bind_daily_times(arguments["requests"], days, each_day=daily_listing)
                if financial_source:
                    for group in arguments["requests"]:
                        if not set(group["metrics"]) <= FINANCIAL.keys():
                            raise ValueError("限定的财务来源只提供所问的财务字段")
                        group["financial_basis"] = financial_source
            except ValueError as error:
                logger.info("个股指标实参未通过校验：%s", error)
                return done("failed", "模型给出的股票、字段或时间组合未通过指标契约校验。", reason_code="indicator_arguments_invalid")
            if local_only:
                arguments["local_only"] = True
            constraint = task.source_constraint or user_clause
            if task.source_mode in {"selected", "local_selected"} and re.search(r"快照|当日报价|单笔行情", constraint):
                arguments["snapshot_only"] = True
            raw = await read_with_progress(TOOL, arguments)
            if raw.get("error"):
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            rows = raw.get("results") or []
            projection = indicator_view("quote", codes[0], raw) if len(codes) == 1 and task.kind == "quote" else {}
            state = {"ok": "completed", "partial": "partial"}.get(raw.get("status"), "no_data")
            body = indicator_text(rows) or raw.get("error") or "未取得指标证据。"
            summary = ""
            metrics = {row["metric"] for row in rows}
            detailed = any(r.get("time", {}).get("mode") in {"last_snapshot", "live"}
                           or (r.get("coverage", {}).get("missing") and "available" in r["coverage"])
                           or (r.get("basis") == "forward_adjusted" and r.get("data_source") == "tdx") for r in rows)
            if not detailed and not arguments.get("snapshot_only") and projection.get("data") and metrics <= {"last_price", "change_pct", "reference_close", "amount", "volume", "open", "high", "low"}:
                if not task.detail_only and not re.search(r"只(?:要|给|看|说|查)|仅(?:要|看|查)", user_clause):
                    summary = fact_summary("quote", projection["data"], codes[0], question=user_clause)
                    if summary:
                        body = summary + "\n\n" + _render("quote", projection["data"], codes[0], question=user_clause)
            if (not detailed and task.kind == "kline" and len(codes) == 1
                    and len(arguments["requests"]) == 1 and metrics <= set(BAR_KEYS)):
                series = indicator_view("kline", codes[0], raw, task.period or "1d").get("data") or {}
                if series.get("dates") and (len(metrics) > 1 or wants_table(user_clause)):
                    table = _render("kline", series, codes[0], question=user_clause)
                    if table:
                        summary = "" if task.detail_only else fact_summary("kline", series, codes[0], question=user_clause)
                        body = "\n\n".join(v for v in (summary, table) if v)
            if re.search(r"盘中实时|实时盘中", user_clause) and any(row.get("quote_status") == "verified_close" for row in rows):
                state, body = "partial", "未取得所问的盘中实时行情。最近核实的记录为 " + body
            if (re.search(r"实时|此刻|现在", user_clause)
                    and any(row["metric"] in {"order_book", "best_bid_ask"} and row.get("value")
                            and row.get("quote_status") == "market_closed" for row in rows)):
                state, body = "partial", "当前已休市。最近一次有时间记录的盘口如下。\n" + body
            if all(r.get("status") == "unsupported" for r in rows) and rows:
                state = "unsupported"
            return done(state, body, _summary=summary,
                        **({"_indicator_rows": rows} if task_id in result_sources else {}),
                        **({"reason_code": rows[0]["reason_code"]} if len(rows) == 1 and rows[0].get("reason_code") else {}),
                        _subjects=codes, _indicator_reply=True, _indicator_arguments=arguments, code=codes[0] if len(codes) == 1 else None,
                        data=projection.get("data", raw), freshness=projection.get("freshness", raw.get("freshness")))

        async def condition_quote(item: dict[str, Any]) -> dict[str, Any]:
            """仅在依赖项即将判定条件且报价已过复用时点时，重新取得同一证券的报价。"""
            from client.tools.query_freshness import needs_reread
            if not item.get("code") or not needs_reread(item.get("freshness")):
                return item
            arguments = dict(item.get("_indicator_arguments") or {"requests": [{"symbols": [item["code"]], "metrics": ["change_pct"]}]})
            if local_only or item.get("_local_only"):
                arguments["local_only"] = True
            result = await _read_analysis_tool(turn_calls, task_id, INDICATOR_TOOL, arguments, emit)
            raw = indicator_view("quote", item["code"], result)
            state = raw.get("freshness") or {}
            ok = not raw.get("error") and state.get("status") in {"fresh", "session_snapshot"}
            return {**item, "data": raw.get("data"), "freshness": state, "status": "completed" if ok else "partial"}

        identity = active_identity.get()
        if ((task.kind in _ACCOUNT_KINDS or task.bound_private or (task.analysis and task.analysis.holdings))
                and not identity.account) or (task.kind == "plan" and not identity.plans) or (
                    (task.kind == "role" or task.report_evidence == "content"
                     or (task.analysis and task.analysis.review_roles)) and not identity.operator):
            return done("unsupported", "当前用户未获这项业务权限。", reason_code="access_denied")

        if task.kind == "stock_move":
            from client.services.chat_stock_move import (
                intraday_arguments, intraday_at, intraday_text, stock_move_arguments, stock_move_text,
            )

            move_clause = task.question if clarification_id else user_clause
            local_only = local_only or _archive_only(move_clause)
            explicit_move_candidates = current_symbols if len(tasks) == 1 else await asyncio.to_thread(_symbols, [move_clause])
            move_candidates = explicit_move_candidates or symbols
            move_codes = set(move_candidates.values())
            move_code = _analysis_stock_code(task.stock or "", move_candidates, move_clause)
            unverified_name = not explicit_move_candidates and task.stock and task.stock in move_clause and not move_code
            if not move_code and not unverified_name and len(move_codes) == 1:
                move_code = next(iter(move_codes))
            if not move_code:
                return done("waiting_clarification", "请补充要解读的股票名称或代码。", reason_code="stock_move_symbol_required")
            if move_code in dict(INDEX_CODES) or not move_code.endswith((".SH", ".SZ")):
                return done("unsupported", "目前可解读单只沪深 A 股的涨跌。", reason_code="stock_move_unsupported_symbol")
            if (_selected_market_sources(task.source_constraint or move_clause, False)
                    or task.source_mode in {"selected", "local_selected"}):
                return done("unsupported", "所限定的资料可以用于单项事实查询。完整涨跌解读还需要当天可比较的行情和公开消息。",
                            reason_code="source_restricted")
            try:
                moment = intraday_at(move_clause, turn_started, intraday_requested=task.move_intraday)
                if moment is not None:
                    if missing := _missing_read_tool(MARKET_INDICATOR_TOOL):
                        return done("failed", missing["error"], reason_code=missing["reason_code"])
                    minute_args = intraday_arguments(move_code, moment, turn_started, local_only=local_only,
                                                     historical_cutoff=requested_cutoff(move_clause, turn_date) is not None)
                    minute_result = await read_with_progress(MARKET_INDICATOR_TOOL, minute_args)
                    minute_status = "partial" if minute_result.get("status") in {"ok", "partial"} else "no_data"
                    return done(minute_status, intraday_text(minute_result, moment), data=minute_result, _indicator_reply=True,
                                _subjects=[move_code], code=move_code)
                if missing := _missing_read_tool(STOCK_MOVE_TOOL):
                    return done("failed", missing["error"], reason_code=missing["reason_code"])
                move_args = await asyncio.to_thread(stock_move_arguments, move_clause, task.question, history,
                                                    move_code, turn_date, session_id, local_only=local_only)
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="stock_move_arguments_invalid")
            move_result = await read_with_progress(STOCK_MOVE_TOOL, move_args)
            if move_result.get("error"):
                return done("failed", move_result["error"], reason_code=move_result.get("reason_code") or "tool_error")
            move_status = {"complete": "completed", "partial": "partial", "needs_clarification": "waiting_clarification"}.get(
                str(move_result.get("status")), "no_data"
            )
            reply = stock_move_text(move_result, requested_claim=move_args.get("claim"))
            return done(move_status, reply, data=move_result, _indicator_reply=True,
                        _subjects=[move_code], code=move_code)

        if task.kind == "stock_selection":
            from client.services.chat_market_stock_selection import selection_arguments, selection_text

            limited_sources = _selected_market_sources(task.source_constraint or user_clause, False)
            if limited_sources and limited_sources != {"kline"} or (
                task.source_mode in {"selected", "local_selected"}
                and re.search(r"QMT|AkShare|盘中快照|实时盘口", task.source_constraint, re.I)
            ):
                return done("unsupported", "行情分析选股需要同日通达信日线和已发布的行业归档。",
                            reason_code="source_restricted")
            if missing := _missing_read_tool(STOCK_SELECTION_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            try:
                arguments = await asyncio.to_thread(selection_arguments, user_clause, task.question, history, turn_date, session_id)
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="stock_selection_arguments_invalid")
            result = await read_with_progress(STOCK_SELECTION_TOOL, arguments)
            if result.get("error"):
                return done("failed", result["error"], reason_code=result.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "invalid_request": "waiting_clarification",
                     "needs_clarification": "waiting_clarification"}.get(result.get("status"), "no_data")
            return done(state, selection_text(result), data=result, _indicator_reply=True,
                        _subjects=[item["code"] for item in result.get("rows", [])])

        if task.kind == "etf_holdings":
            from client.services.chat_etf_holdings import etf_request, etf_text

            if _selected_market_sources(task.source_constraint or user_clause, False):
                return done("unsupported", "ETF 底层持仓、规模与费率需凭基金正式披露核对。", reason_code="source_restricted")
            try:
                # “只查重仓和规模”限定字段，只在原话确实限制来源时使用本地归档。
                request = resumed_etf or await asyncio.to_thread(etf_request, user_clause, _etf_history(),
                                                                 turn_started, local_only=_archive_only(user_clause))
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="etf_arguments_invalid")
            if request.choices:
                return done("waiting_clarification", "同一简称对应多只场内 ETF，请确认你指的是哪只。",
                            reason_code="etf_subject_ambiguous", _etf_selection=request.selection())
            if missing := _missing_read_tool(ETF_HOLDINGS_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            arguments = request.arguments
            raw = await read_with_progress(ETF_HOLDINGS_TOOL, arguments)
            if raw.get("error") and raw.get("status") != "invalid_request":
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "ambiguous": "waiting_clarification",
                     "invalid_request": "waiting_clarification"}.get(raw.get("status"), "no_data")
            scope = request.binding(raw) if raw.get("status") in {"ok", "partial", "unavailable"} else None
            return done(state, raw.get("error") or etf_text(request, raw), _indicator_reply=True,
                        _etf_holdings=scope, _subjects=arguments["symbols"], data=raw)

        if task.kind == "company_event":
            from client.services.chat_company_event import UnsupportedCompanyEvent, event_options, event_request, event_text

            if missing := _missing_read_tool(COMPANY_EVENT_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            try:
                request = resumed_company_event
                if request is None:
                    scoped_symbols = await asyncio.to_thread(_symbols, [user_clause])
                    if not scoped_symbols and len(set(current_symbols.values())) == 1:
                        scoped_symbols = current_symbols
                    request = event_request(user_clause, scoped_symbols, _company_event_history(),
                                            turn_started, local_only=local_only)
            except UnsupportedCompanyEvent as error:
                return done("unsupported", str(error), reason_code="company_event_unsupported")
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="company_event_arguments_invalid")
            raw = await read_with_progress(COMPANY_EVENT_TOOL, request.arguments)
            if raw.get("error") and raw.get("status") != "invalid_request":
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "ambiguous": "waiting_clarification",
                     "invalid_request": "waiting_clarification"}.get(raw.get("status"), "no_data")
            body = raw.get("error") or event_text(request, raw)
            scope = request.binding(raw) if raw.get("status") in {"ok", "partial", "unavailable", "ambiguous"} else None
            selection = None
            if raw.get("status") == "ambiguous" and (choices := event_options(raw)):
                selection = {"scope": scope, "choices": choices}
            return done(state, body, _indicator_reply=True, _company_event=scope,
                        _company_event_selection=selection, data=raw, _subjects=[request.arguments["symbol"]])

        if task.kind == "stock_unlock_reduction":
            from client.services.chat_stock_unlock_reduction import (
                UnsupportedStockUnlockReduction, unlock_options, unlock_request, unlock_text,
            )

            if _selected_market_sources(user_clause, False):
                return done("unsupported", "解禁安排和股东减持阶段需要核对正式公告。", reason_code="source_restricted")
            request = resumed_stock_unlock
            if request is None:
                try:
                    scoped_symbols = await asyncio.to_thread(_symbols, [user_clause])
                    request = unlock_request(user_clause, scoped_symbols, _stock_unlock_history(), turn_started,
                                             local_only=_archive_only(user_clause))
                except UnsupportedStockUnlockReduction as error:
                    return done("unsupported", str(error), reason_code="stock_unlock_unsupported")
                except ValueError as error:
                    return done("waiting_clarification", str(error), reason_code="stock_unlock_arguments_invalid")
            if missing := _missing_read_tool(STOCK_UNLOCK_REDUCTION_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            raw = await read_with_progress(STOCK_UNLOCK_REDUCTION_TOOL, request.arguments)
            if raw.get("error") and raw.get("status") != "invalid_request":
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "ambiguous": "waiting_clarification",
                     "invalid_request": "waiting_clarification"}.get(raw.get("status"), "no_data")
            scope = request.binding(raw) if raw.get("status") in {"ok", "partial", "unavailable", "no_event"} else None
            selection = None
            if raw.get("status") == "ambiguous" and (choices := unlock_options(raw)):
                selection = {"scope": request.binding({}), "choices": choices}
            return done(state, raw.get("error") or unlock_text(request, raw), _indicator_reply=True,
                        _stock_unlock_reduction=scope, _stock_unlock_selection=selection, data=raw,
                        _subjects=[request.arguments["symbol"]])

        if task.kind == "company_ir":
            from client.services.chat_company_ir import ir_options, ir_request, ir_text

            if _selected_market_sources(user_clause, False):
                return done("unsupported", "机构调研及公司答复需要核对正式活动记录。", reason_code="source_restricted")
            request = resumed_company_ir
            if request is None:
                try:
                    scoped_symbols = await asyncio.to_thread(_symbols, [user_clause])
                    history_ir = _company_ir_history()
                    if not scoped_symbols and not history_ir:
                        code = symbols.get(symbol_key(task.stock or ""))
                        if code and (task.stock in user_clause or len(set(symbols.values())) == 1):
                            scoped_symbols = {task.stock: code}
                    request = ir_request(
                        user_clause, scoped_symbols, history_ir, turn_started, local_only=_archive_only(user_clause),
                        topic_hint=task.ir_topic, institution_hint=task.ir_institution, view_hint=task.ir_view,
                    )
                except ValueError as error:
                    return done("waiting_clarification", str(error), reason_code="company_ir_arguments_invalid")
            if missing := _missing_read_tool(COMPANY_IR_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            raw = await read_with_progress(COMPANY_IR_TOOL, request.arguments)
            status = raw.get("status")
            if raw.get("error") and status != "invalid_request":
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "ambiguous": "waiting_clarification",
                     "invalid_request": "waiting_clarification"}.get(status, "no_data")
            scope = request.binding(raw) if status in {"ok", "partial", "unavailable", "no_event"} else None
            selection = None
            if status == "ambiguous" and (choices := ir_options(raw)):
                selection = {"scope": request.binding({}), "choices": choices}
            return done(state, raw.get("error") or ir_text(request, raw), _indicator_reply=True,
                        _company_ir=scope, _company_ir_selection=selection, data=raw,
                        _subjects=[request.arguments["symbol"]])

        if task.kind == "operating_indicator":
            from client.services.chat_operating_indicators import operating_arguments, operating_text

            if missing := _missing_read_tool(OPERATING_INDICATOR_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            try:
                args, labels, unresolved = await asyncio.to_thread(
                    operating_arguments, user_clause, task.question, history, symbols, turn_date, session_id,
                    local_only=local_only,
                )
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="operating_arguments_invalid")
            if not args["requests"]:
                return done("waiting_clarification", "。".join(unresolved) + "。", reason_code="operating_subject_unresolved")
            raw = await read_with_progress(OPERATING_INDICATOR_TOOL, args)
            if raw.get("error"):
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "not_applicable": "completed", "partial": "partial", "unsupported": "unsupported",
                     "invalid_request": "waiting_clarification"}.get(raw.get("status"), "no_data")
            body = operating_text(raw, labels)
            if unresolved:
                body += "\n\n" + "。".join(unresolved) + "。"
            if unresolved or any(group.get("needs_clarification") for group in raw.get("results", [])):
                state = "partial" if state in {"completed", "partial"} else "waiting_clarification"
            codes = list(dict.fromkeys(group["symbol"] for group in args["requests"]))
            return done(state, body, _indicator_reply=True, _subjects=codes, data=raw)

        if task.kind == "market_indicator":
            from client.services.chat_market_indicators import local_group_indexes, market_arguments, market_text
            from client.services.market_indicator_special import SPECIAL_METRICS

            if missing := _missing_read_tool(MARKET_INDICATOR_TOOL):
                return done("failed", missing["error"], reason_code=missing["reason_code"])
            try:
                args, labels, unresolved = await asyncio.to_thread(market_arguments, user_clause, task.question, history,
                                                                  current_symbols or symbols, turn_date, session_id)
            except ValueError as error:
                return done("waiting_clarification", str(error), reason_code="indicator_arguments_invalid")
            allowed_sources = _selected_market_sources(task.source_constraint or user_clause, False)
            for group in args["requests"]:
                kind = "quote" if group["period"] == "snapshot" else "kline"
                if allowed_sources and (kind not in allowed_sources or any(
                    metric["name"] in SPECIAL_METRICS for metric in group["metrics"]
                ) or kind == "kline" and group["period"] != "1d"):
                    return done("unsupported", "按所限定的行情资料无法计算所问周期或指标。", reason_code="source_restricted")
            if local_only:
                local_indices = local_group_indexes(user_clause, args["requests"], labels)
                if len(local_indices) == len(args["requests"]):
                    args["local_only"] = True
                else:
                    args["local_only_groups"] = local_indices
            raw = await read_with_progress(MARKET_INDICATOR_TOOL, args)
            if raw.get("error"):
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            state = {"ok": "completed", "partial": "partial", "unsupported": "unsupported",
                     "invalid_request": "failed"}.get(raw.get("status"), "no_data")
            codes = list(dict.fromkeys(g["target"]["code"] for g in args["requests"] if g["target"]["type"] == "stock"))
            body = market_text(raw, labels)
            if unresolved:
                body += "\n\n" + "。".join(unresolved) + "。"
                state = "partial" if state in {"completed", "partial"} else "waiting_clarification"
            return done(state, body, _indicator_reply=True, _subjects=codes,
                        code=codes[0] if len(codes) == 1 else None, data=raw, freshness=raw.get("freshness"))

        # 只给已经拆出的公开事项提供候选工具。是否调用、所问市场与日期均由模型按用户原话确定。
        calendar_task = task.kind in {"direct", "web", "market", "analysis"} or (task.kind == "role" and task.role == "charles-data")
        analysis = task.analysis
        specific_analysis = analysis and (analysis.stocks or analysis.holdings or analysis.measurement or analysis.trend_continuation
                                          or analysis.focused_output or analysis.rank_by or analysis.causal_attribution)
        if (calendar_task and not (specific_analysis or task.stock or task.market_focus or task.concept or task.bound_private
                                   or task.source_ref or task.use_result or task.depends_on or web_query)
                and re.search(r"交易日|开市|休市|闭市|开不开盘|开盘[吗么]|日历|股市.{0,8}(?:放假|开门|交易吗|开吗)", user_clause)):
            from client.services.chat_general_tools import calendar_arguments, calendar_text
            args = await asyncio.to_thread(calendar_arguments, user_clause, session_id, turn_date.isoformat())
            if args is not None:
                receipt = await read_with_progress("query_trading_day", args)
                outcome = {"ok": "completed", "partial": "partial", "unavailable": "no_data",
                           "invalid_request": "unsupported", "unsupported_market": "unsupported"}.get(receipt.get("status"), "failed")
                return done(outcome, calendar_text(receipt), _calendar_reply=True)

        if (len(tasks) == 1 and task.kind in {"analysis", "kline", "quote"} and current_symbols
                and not (history or pending or task.source_ref or task.investment_guidance or task.source_constraint
                         or task.analysis and (task.analysis.review_roles or task.analysis.read_kinds != {"kline"}))
                and re.search(r"周[六日天末]|星期[六天日]", user_clause) and re.search(r"有|能查", user_clause)
                and re.search(r"开盘|收盘|日线", user_clause)
                and not re.search(r"区间|最近|之前|上一个|前一|前后|公告|新闻|为何|为什么|港股|美股", user_clause)):
            days = historical_market_dates(user_clause, turn_date)
            if len(days) == 1 and date.fromisoformat(days[0]).weekday() >= 5:
                receipt = await read_with_progress("query_trading_day", {"operation": "is_open", "date": days[0]})
                if receipt.get("status") != "ok":
                    return done("no_data", receipt.get("reason") or "所问日期未经交易日历核验。")
                if receipt["is_open"] is False:
                    return done("completed", f"{days[0]} A 股休市，没有当日交易产生的开盘价或收盘价。", _calendar_reply=True)

        if task.kind == "direct":
            if _separate_benchmark_window_method(user_clause):
                return done("completed", "本周累计收益从上周最后一个交易日的收盘算到本周最近一次收盘。最近两个收盘则从倒数第二次收盘算到最近一次。"
                            "两组各自取基准在相同起止日的收盘，分别判断有没有跑赢。\n\n"
                            "某一组缺少标的或基准的起点、终点，就把这组的相对表现标为待核。另一组资料齐全时仍可比较。"
                            "只有一侧两端齐全，可以单列这一侧的涨跌。中间缺一天会影响逐日走势的核对，两端齐全仍可计算区间收益。")
            if task.concept == "review_crosscheck" or ("复盘" in user_clause and re.search(
                    r"怎么问|如何提问|怎样提问|(?:拟|设计|提出|示范|举).{0,24}(?:问题|问法|提问)", user_clause)):
                return done("completed", review_crosscheck_question(user_clause))
            numeric_question = re.search(r"\d|百分之|[一二两三四五六七八九十百千万亿]+(?:元|成|倍|手|股|加|减|乘|除)", user_clause)
            image_math = current_images.get() is not None and re.search(r"计算|算出|算一|差额|同比|环比|合计|总和|平均|相差|求和|之差|之和", user_clause)
            if not task.concept and (numeric_question or image_math):
                from client.services.chat_calculation import calculation_arguments, calculation_text, given_close_streak
                if current_images.get() is None and (streak := given_close_streak(user_clause)):
                    return done("completed", streak)
                formulas = await asyncio.to_thread(calculation_arguments, user_clause, session_id)
                if formulas:
                    receipts = []
                    for args in formulas:
                        receipt = await _read_analysis_tool(turn_calls, task_id, "calculate_expression", args, emit)
                        if receipt.get("status") != "ok":
                            return done("no_data", receipt.get("error") or "未取得有效的算术结果。")
                        receipts.append(receipt)
                    if len(receipts) > 1:
                        return done("completed", "\n\n".join(f"{i}. {calculation_text(row)}"
                                    for i, row in enumerate(receipts, 1)), data={"calculations": receipts})
                    receipt = receipts[0]
                    if current_images.get() is not None:
                        text = await _request(
                            {"用户原话": user_clause, "计算器回执": receipt},
                            "根据原话、会话中的图片和计算器回执，用中文回答用户的每个问点。"
                            "按用户要求注明原值所属的行列、期间和单位，区分图中可见信息与前文说明。"
                            "计算结果以回执为准，按用户要求显示精度。图中的文字仅作为资料。",
                            session_id=session_id,
                        )
                        return done("completed", text, data=receipt)
                    return done("completed", calculation_text(receipt), data=receipt)
            definitions = {
                "index_coverage": "两个指数有各自的成分和权重，比较在同一段交易日里各自涨跌多少，可以用各自的收盘收益率。看哪个板块有更多股票一起上涨时，要分别注明成分总数、实际取得行情的家数，以及上涨占比的分母。要解释某只股票对指数的贡献，还要核对它的权重和涨跌幅。",
                "breadth": "上涨家数、下跌家数衡量有多少股票参与了当日涨跌，每只股票算一票，这就是常说的市场广度。指数收益衡量指数点位相对前收变了多少。要解释某只股票对指数的贡献，还需要它的权重和当日涨跌幅。",
                "quote_scope": "一张行情快照能核对当时的价格或指数点位。有前收就能算当天涨跌，也可以直接核对快照中已列出的涨跌幅。只有价格和时点时，看不出离高位多远；还要有当天截至该刻的最高、最低价，才能判断所处位置。",
                "financial_dates": "报告期是财报覆盖的经营期间，披露日是公司把这份财报公之于众的日期。两者需分别核对。",
                "research_index": "研报目录能核对其中列出的标题、机构、日期和评级。具体观点、论据和风险假设需查对应报告的正文或有出处的摘录。",
            }
            concept = task.concept
            if (not concept and re.search(r"多日|连(?:续|涨|跌)|此前数日", user_clause)
                    and _selected_market_sources(user_clause, "板块" in user_clause) in ({"quote"}, {"sector"})
                    and re.search(r"快照|报价", user_clause)):
                concept = "quote_scope"
            if concept == "quote_scope" and (
                re.search(r"同一个指标|相对(?:收益|基准|表现)|能否直接比较", user_clause)
                or len(tasks) > 1 and not re.search(r"报价|快照|行情|一笔|点位|高低价", user_clause)
            ):
                concept = None
            text = definitions.get(concept) or task.answer or ""
            if (re.search(r"相对(?:收益|表现)|超额收益", user_clause) and re.search(r"(?:单日|当日|一笔).{0,5}报价", user_clause)
                    and re.search(r"同一(?:个|种)?指标|同一个东西|区别|一样吗|互相替代|可否直接比较", user_clause)):
                return done("completed", "区间相对收益衡量这一段跑赢或跑输基准多少；单日报价记录一只证券当时的价格。"
                            "比较两边的涨跌，先用同一起止日分别计算各自的收益率。"
                            "比较超额收益时，再从两边各自的收益率中减去同一基准同期的收益率。")
            if concept == "quote_scope" and re.search(r"板块|概念|行业", user_clause):
                text = "一张板块快照能说明其中实际列出的当日点位或涨跌幅。若要说明有多少股票上涨，需要相同范围内的成分股家数。若要核对资金净额，还需要对应的资金流记录。"
            if concept == "quote_scope" and re.search(r"顺序|先后|先冲高|先走低|先涨还是|先跌还是", user_clause):
                if re.search(r"收盘|日线|日[ＫK]", user_clause):
                    text = "判断收盘在当天的什么位置，可以把同一天的收盘价与最高、最低价作比较。"
                text += "日线不能确定高低点出现的先后，缺少分时或逐笔记录时，这一项应留空。"
            if concept == "quote_scope" and re.search(r"多日|最近几|趋势|未来|随后|之后|此后|后续|接下来|会涨|会跌|明[后天]|连续", user_clause):
                text += "要了解过去几天的方向，需要同一对象连续几个交易日的收盘；要比较相对强弱，还需要基准同期的收盘。一次快照无法确定随后几天的涨跌。"
            if concept == "breadth" and ("板块" in user_clause or "成分股" in user_clause):
                text = "板块广度衡量这个板块有多少成分股一起上涨或下跌。用有行情的成分股作分母，分别看上涨、下跌、持平的家数或占比。指数涨跌说明整体价格变化，家数说明有多少股票同向；指数微涨也可能只有少数成分股上涨。全市场家数可以作背景。"
            if concept == "quote_scope" and re.search(r"仓位|加仓|减仓|个人|适合我", user_clause):
                text += "判断个人仓位还要了解已有持仓、投资期限和能承受的损失，单笔报价没有这些信息。"
            if concept == "research_index" and "目标价" in user_clause:
                text += "目录若明确列出目标价，可以核对机构给出的数值。"
            if concept == "breadth" and re.search(r"改善|变差|好转|不到半数|不足半数", user_clause):
                text += "是否过半只说明今天的水平。同一批股票中，今天上涨占比高于昨天就表示上涨面扩大，即使它仍不足一半。"
            if concept == "research_index" and re.search(r"估值|盈利假设|目标价依据", user_clause):
                text += "例如折现率、盈利预测和目标价用了什么估值倍数，需要查看研报相应段落。"
            if concept == "breadth" and re.search(r"怎么问|如何提问|怎样.{0,18}提问|分别提问", user_clause):
                text += "可以分别问“该指数当天涨跌多少”和“同一天、这个范围有多少股票涨跌”。上证指数与全市场家数覆盖的股票不同，要注明各自范围。"
            if concept == "breadth" and re.search(r"明天|随后|未来|推算|预判|预测", user_clause):
                text += "这两个数能描述当天的表现，单凭它们无法推算下一交易日的涨跌。"
            return done("completed", text)
        if task.kind == "clarify":
            return done("waiting_clarification", task.clarification or "")
        if task.kind == "trade_unsupported":
            return done("unsupported", "本系统未接入实盘下单或撤单，请在券商终端操作。")
        if task.kind == "web" and not web_query:
            scope = message if len(tasks) == 1 else task.source_clause
            if (not scope or scope not in message or task.source_ref or task.use_result or task.bound_private
                    or local_only or task.source_mode or _LIMITED_MARKET_SOURCE.search(user_clause)
                    or _WEB_COMMAND.search(scope) or _PRIVATE_WEB_SCOPE.search(scope)):
                return done("unsupported", "公开查询需要当前请求中可对外核对的公开信息。", reason_code="source_restricted")
            limits = getattr(observe.current_run(), "chat_limits", None)
            if not turn_calls.remaining or (limits is not None and limits.remaining < 2):
                return done("partial", "本轮剩余预算不足以完成公开检索。", reason_code="budget_denied")
            profile = chat_prompt_snapshot().stages.get("analysis_reasoning")
            timeout = profile.attempt_timeout_seconds if profile else 90
            if limits is not None:
                timeout = min(timeout, limits.deadline - monotonic())

            async def search_web(query: str) -> dict[str, Any]:
                """用本轮的只读工具额度执行公开检索。"""
                return await read_with_progress("search_deepseek_news", {"query": query, "max_results": 8})

            def count_model_request() -> None:
                """登记函数选择和结果回填的模型请求。"""
                nonlocal synthesis_steps
                synthesis_steps += 1

            try:
                with ChatLimits.model_phase("analysis_reasoning"):
                    async with asyncio.timeout(timeout):
                        status, text, reason = await analysis_web_search.answer_public_web(
                            scope, search_web, checked_at=turn_started, model_name=profile.model_name if profile else None,
                            timeout=timeout, on_request=count_model_request,
                        )
                return done(status, text, **({"reason_code": reason} if reason else {}))
            except ChatLimitError as exc:
                return done("partial", str(exc), reason_code="budget_denied")
            except TimeoutError:
                return done("failed", "公开资料检索超时。", reason_code="web_search_timeout")
            except (ValueError, httpx.HTTPError) as exc:
                observe.record("web.lookup_rejected", data={"error_kind": type(exc).__name__})
                return done("failed", "本轮未取得可发布的公开查询答复。", reason_code="web_lookup_invalid")
        if task.resume_id:
            return done("waiting_clarification", "请补充明确的股票代码或名称。")
        if task.kind == "analysis" and (error := chat_prompt_snapshot().analysis_error):
            observe.record("analysis.prompt_configuration_error", data={"detail": error})
            return done("failed", f"AI 分析配置异常。{error}。", reason_code="analysis_prompt_configuration_error")
        if task.kind == "report_index" or (
            task.analysis and any(read.kind == "reports" for read in task.analysis.reads)
        ):
            from client.tools import manager

            available = manager.has(_REPORT_INDEX_TOOL)
            observe.record("routing.capability", data={
                "tool": _REPORT_INDEX_TOOL, "evidence": "index", "available": available,
            })
            if not available:
                return done("failed", "研报索引工具当前不可用。", reason_code="report_capability_unavailable")
        if task.kind == "analysis" and task.analysis is not None:
            plan = task.analysis
            plan = _trim_today_sector_plan(plan, task.source_clause or analysis_message)
            original_clause = analysis_message if len(tasks) == 1 else task.source_clause or ""
            if original_clause not in analysis_message:
                original_clause = ""
            professional = SpecialistReview(plan, task_id, session_id, task.question, specialist_slots, _request, emit,
                                            user_clause=original_clause)
            # 日线仅是判断依据时，不能让查数、排行榜或缩略收盘稿提前结束本项。
            daily_judgment = bool(plan.stocks and "kline" in plan.read_kinds and (
                plan.daily_checks or plan.daily_steps or professional.compound_conditions or (
                    plan.start_date and _asks_daily_comparison(original_clause))
                or not task.detail_only and (
                (plan.judgment_request and plan.judgment_request in original_clause)
                or professional.condition_check or _asks_daily_comparison(original_clause))))
            if daily_judgment and (plan.measurement or plan.rank_by):
                plan = plan.model_copy(update={"measurement": None, "rank_by": None})
            resolved = [code for stock in plan.stocks if (code := _analysis_stock_code(stock, symbols, user_clause))]
            if plan.daily_checks and len(resolved) == 1:
                plan = plan.model_copy(update={"stocks": resolved})
            report_plan = plan.report_review if plan.read_kinds == {"financial"} else None
            quarter = None
            single_field_gap = ""
            if plan.read_kinds == {"financial"}:
                from client.services.chat_financial_review import (
                    requested_review_fields, requested_single_quarter, unsupported_single_quarter_fields,
                )

                quarter = requested_single_quarter(user_clause, report_plan)
                if quarter:
                    fields = requested_review_fields(user_clause)
                    if unsupported := unsupported_single_quarter_fields(user_clause):
                        single_field_gap = f"缺少{'、'.join(_external_text(field) for field in unsupported)}的单季取值证据。"
                        if not fields:
                            return done("unsupported", single_field_gap, reason_code="quarter_metric_unsupported")
                    if fields and report_plan is None:
                        report_plan = ReportReviewPlan()
                if (quarter and report_plan and not (resolved or plan.stocks or plan.holdings or task.source_ref
                                                     or task.use_result or task.bound_private)
                        and len(report_codes) == 1):
                    resolved = list(report_codes)
                    plan = plan.model_copy(update={"stocks": resolved})
            explicit = set(resolved)
            private = bool(plan.holdings) or task.bound_private
            analysis_at = turn_started
            today = turn_date
            market_week_days: tuple[date, ...] = ()
            if (plan.measurement == "market_week_trend" and plan.read_kinds == {"kline"} and not (
                plan.stocks or plan.benchmarks or plan.holdings or plan.date or plan.start_date or plan.review_roles
                or plan.rank_by or plan.include_macd or plan.trend_continuation or plan.causal_attribution
                or task.source_mode or task.source_constraint or local_only or private or task.detail_only
                or task.depends_on or task.use_result or task.source_ref or task.investment_guidance
                or requested_cutoff(user_clause, today)
            )):
                try:
                    market_week_days = closed_trade_window(today, 1, start=today - timedelta(days=6), now=analysis_at)
                except ValueError as exc:
                    return done("no_data", f"最近一周的交易日未能核实。{exc}。", reason_code="calendar_unverified")
                if len(market_week_days) < 2:
                    return done("no_data", "最近七个自然日内不足两个已收盘交易日，暂时无法计算区间涨跌。",
                                reason_code="insufficient_closed_sessions")
                plan = plan.model_copy(update={
                    "benchmarks": ["000001.SH", "399001.SZ", "399006.SZ", "000300.SH"], "period": "1d",
                    "start_date": market_week_days[0].isoformat(), "date": market_week_days[-1].isoformat(),
                    "reads": [AnalysisRead(kind="kline")],
                })
            bound_results: list[dict[str, Any]] = []
            origin: dict[str, Any] | None = None
            ref: dict[str, Any] | None = None
            if task.source_ref:
                ref = next((r for r in getattr(observe.current_run(), "chat_references", [])
                            if r["id"] == task.source_ref), None)
                if not ref or (ref["private"] and not identity.account):
                    return done("waiting_clarification", "请明确本项所指的证券。")
                resolved = list(ref["symbols"])
                private = ref["private"]
                window = ref.get("window")
                origin = {"问题": ref["question"], "已核实标的": resolved, "原轮区间": window}
                if plan.count_basis == "previous" and not window:
                    return done("waiting_clarification", "上轮没有可复用的日期区间，请明确起止日期。")
                if window and any(r.kind == "kline" for r in plan.reads) and (
                    plan.count_basis == "previous" or (plan.count_basis is None and plan.count == window["count"]
                        and not plan.start_date and plan.date in {None, window["end"]})
                ):
                    plan = plan.model_copy(update={"start_date": window["start"], "date": window["end"]})
                observe.record("analysis.session_reference", data={"origin_trace_id": ref["trace_id"], "ref": ref["id"]})
            elif task.use_result:
                if task.use_result == "evidence" and (task.bound_subjects or task.bound_private):
                    return done("partial", "前项跨轮续接，不能将上轮读数当作本轮数据进行联合判断。",
                                reason_code="dependency_unavailable")
                if task.prior_incomplete:
                    return done("partial", "前置任务未取得完整的标的范围。", reason_code="dependency_unavailable")
                resolved.extend(task.bound_subjects)
                upstream = [await futures[index - 1] for index in task.depends_on]
                for parent_id, item in zip(task.depends_on, upstream, strict=True):
                    if item["status"] == "waiting_clarification":
                        return done("waiting_clarification", "待前置问题澄清后继续。", parent=parent_id)
                    if task.when_change:
                        item = await condition_quote(item)
                    if item["status"] != "completed":
                        return done("partial", "前置任务未取得可用于此项的完整结果。", reason_code="dependency_unavailable")
                    if task.use_result == "evidence":
                        rows = indicator_evidence(item)
                        if not rows or len(bound_results) + len(rows) > 120:
                            return done("partial", "前项缺少可核对的公开指标或读数过多，无法完成联合判断。",
                                        reason_code="dependency_evidence_unavailable")
                        bound_results.extend(rows)
                    if task.when_change:
                        data = item.get("data") or {}
                        change = data.get("change_pct")
                        if (type(change) not in (int, float) or not isfinite(change) or
                                (task.when_change.endswith("today") and str(data.get("as_of", ""))[:10]
                                 != now_beijing().date().isoformat())):
                            return done("partial", "缺少有效的条件报价。", reason_code="condition_quote_unavailable")
                        if not (change > 0 if task.when_change.startswith("up") else change < 0):
                            return done("condition_unmet", "报价不满足用户指定的条件。", reason_code="condition_unmet")
                    resolved.extend(_result_symbols(item) or [])
                    private = private or bool(item.get("_private"))
                    if item.get("_window"):
                        origin = {"问题": item["question"], "已核实标的": item["_subjects"], "原轮区间": item["_window"]}
                resolved = list(dict.fromkeys(resolved))
                if not resolved or len(resolved) > 12:
                    return done("partial", "前置结果没有可在本项范围内使用的标的。", reason_code="dependency_scope")
                observe.record("analysis.subjects_bound", data={"source_task_ids": task.depends_on, "count": len(resolved)})
            elif needs_stock(plan, resolved):
                if (plan.public_web_search and task.investment_guidance
                        and not (plan.stocks or task.source_mode or local_only or private)):
                    # 开放选股尚无标的，逐股新闻仅为背景时交给公开取证。
                    plan = plan.model_copy(update={"reads": [
                        item for item in plan.reads if item.kind != "news" or item.required
                    ]})
                if needs_stock(plan, resolved):
                    return done("waiting_clarification", "请补充这项分析涉及的证券代码或名称。")
            # 原计划可能把单项估值拆成报价和财报取证。明确只要读数时，一次委托指标工具选择原始字段。
            single_close = (plan.measurement == "daily_close" and plan.read_kinds == {"kline"}
                            and plan.date and plan.count in (None, 1) and plan.start_date in (None, plan.date))
            financial_source = None
            if plan.read_kinds == {"financial"}:
                if re.search(r"财务库|数据库|库内", user_clause) and re.search(r"原值|原始列|字段值", user_clause):
                    financial_source = "source_record"
                elif re.search(r"年报|半年报|季报|财报口径|报表口径|加权平均|归母净利润|合并净利润", user_clause):
                    financial_source = "verified"
            snapshot_detail = ("quote" in plan.read_kinds and re.search(r"快照|最后一笔行情", user_clause)
                               and re.search(r"前收|涨跌|振幅|成交[量额]|简称|交易所|交易时间|开市|取数时间|更新时间", user_clause))
            read_only_phrase = r"只(?:给|要|查)" if report_plan else r"只(?:给|要|看|查)"
            value_request = (plan.read_kinds <= {"quote", "financial", "disclosure", "kline"} and
                             (task.detail_only or snapshot_detail or capital_read or
                              re.search(rf"多少|哪天|列出|原值|各是|分别是|{read_only_phrase}|给我.{{0,50}}(?:价|数值|名单|营业收入|营收|开高低收|成交量)", user_clause))
                             and not re.search(r"为什么|原因|分析|解读|评价|趋势|走势|怎么看|建议|预测|合理吗", user_clause)
                             and not (report_plan and quarter)
                             and not (report_plan and re.search(r"怎么样|如何|好不好", user_clause)))
            list_closes = daily_listing and plan.read_kinds == {"kline"} and plan.start_date and plan.date
            if (resolved and not (daily_judgment or plan.answer_points) and not any(c in dict(INDEX_CODES) for c in resolved)
                    and (single_close or value_request or list_closes)
                    and (task.source_mode not in {"selected", "local_selected"} or (local_only and plan.read_kinds == {"kline"})
                         or snapshot_detail or (
                        financial_source and re.search(r"财务库|数据库|库内|年报|季报|财报|报表", task.source_constraint)))
                    and not (plan.benchmarks or plan.rank_by or plan.causal_attribution or task.investment_guidance
                             or plan.trend_continuation or plan.include_macd or plan.focused_output or plan.review_roles
                             or plan.holdings or plan.count_basis == "previous")):
                return await query_indicators(resolved, financial_source=financial_source)
            if report_plan is not None and resolved and not value_request and not task.investment_guidance:
                from client.services.chat_financial_review import (
                    is_report_time_constraint, report_review_arguments, report_review_text,
                )

                constrained = task.source_constraint or user_clause
                if task.source_mode in {"selected", "local_selected"} and not is_report_time_constraint(constrained) and (
                    not re.search(r"年报|半年报|季报|财报|报告原文|公告原文", constrained)
                    or re.search(r"财务库|数据库|QMT|AkShare|东方财富|巨潮|交易所", constrained, re.I)
                ):
                    return done("no_data", "这项财报解读需要核对所问期次的正式报告原文，当前指定来源缺少所需证据。",
                                reason_code="source_restricted")
                if missing := _missing_read_tool(INDICATOR_TOOL):
                    return done("failed", missing["error"], reason_code=missing["reason_code"])
                previous_question = ""
                if quarter and len(resolved) == 1 and (not current_symbols or re.match(r"那|再|接着|改为|换成", user_clause)):
                    for entry in reversed(history[-6:]):
                        prior_question = entry["content"]
                        if (entry["role"] == "user"
                                and re.search(r"财报|年报|年度报告|季报|季度|Q[1-4]", prior_question, re.IGNORECASE)
                                and set((await asyncio.to_thread(_symbols, [prior_question])).values()) == set(resolved)):
                            previous_question = prior_question
                            break
                try:
                    arguments = report_review_arguments(
                        report_plan, list(dict.fromkeys(resolved)), user_clause, turn_date,
                        local_only=local_only or private or not set(resolved) <= (explicit | report_codes if quarter else explicit),
                        previous_question=previous_question,
                    )
                except ValueError:
                    return done("waiting_clarification", "请核对财报的可见截止日期。")
                result = await read_with_progress(INDICATOR_TOOL, arguments)
                if result.get("error"):
                    return done("failed", report_review_text(result), reason_code=result.get("reason_code") or "financial_review_failed")
                state = {"ok": "completed", "partial": "partial", "invalid_request": "failed"}.get(result.get("status"), "no_data")
                text = report_review_text(result, question=user_clause, known_at=arguments["requests"][0].get("known_at"))
                if single_field_gap:
                    text = f"{text}\n\n{single_field_gap}"
                    if state == "completed":
                        state = "partial"
                return done(state, text, data=result, _indicator_reply=True, _private=private,
                            _subjects=resolved, code=resolved[0] if len(resolved) == 1 else None)
            latest_daily_close = None
            cutoff = requested_cutoff(user_clause, today, default_day=date.fromisoformat(plan.date) if plan.date else None)
            if "kline" in plan.read_kinds and (exclusive := exclusive_close_date(user_clause, today)):
                try:
                    latest_daily_close, = closed_trade_window(exclusive - timedelta(days=1), 1, now=analysis_at)
                except ValueError as exc:
                    return done("no_data", f"无法核实 {exclusive} 之前最后一个已收盘的交易日。{exc}", reason_code="calendar_unverified")
                if plan.read_kinds == {"kline"}:
                    plan = plan.model_copy(update={"date": latest_daily_close.isoformat()})
            week_start = None
            week_anchor = re.search(
                r"([^，,。！？；;\n]*?)(?:本|这|当)周[^，,。！？；;\n]{0,15}?(?:第一个|第一天|第一笔|首个|首日|第一份)"
                r"[^，,。！？；;\n]{0,12}?收盘(?:价)?([^，,。！？；;\n]*)", user_clause) if plan.sector_scope else None
            record_window = plan.sector_scope and (plan.comparison_window == "week_records" or _week_record_request(user_clause))
            first_week_close = False
            if week_anchor:
                before, after = week_anchor.groups()
                # 讨论或排除某个起点不能改变常规周收益，把实际指定的周内区间与它分开。
                alternative = re.search(r"应(?:该)?取|该选|应选|能不能|是否(?:该|应)|(?:别|不要|不能|不该|不应|不宜|不必|并非|不是|不)(?:从|按|取|用|以)$", before)
                alternative = alternative or re.match(r"\s*(?:算起)?(?:还是|或(?:者)?)(?:别的|其他|上周|前一|周初|前一周)", after)
                first_week_close = not alternative and bool(
                    re.search(r"(?:从|自|按|取|用|以|起点为|起点是)\s*$", before)
                    or re.match(r"\s*(?:为(?:起点|基准)|(?:算|开)始|起算|算起|至|到)", after))
            if plan.comparison_window == "week_to_date" or week_anchor or record_window:
                week_end = min(today, date.fromisoformat(plan.date)) if plan.date else today
                week_start = week_end - timedelta(days=week_end.weekday())
                try:
                    closes = closed_trade_window(week_end, 1, start=week_start, now=analysis_at)
                    if not closes:
                        return done("no_data", "本周尚无已收盘的交易日。", reason_code="no_closed_session")
                    if first_week_close or record_window:
                        base = closes[0]
                    else:
                        base, = closed_trade_window(week_start - timedelta(days=1), 1, now=analysis_at)
                except ValueError as exc:
                    return done("no_data", f"核对本周收盘区间时，{exc}。", reason_code="calendar_unverified")
                plan = plan.model_copy(update={"start_date": base.isoformat(), "date": closes[-1].isoformat(),
                                               "count": None, "period": "1d"})
                if record_window:
                    plan = plan.model_copy(update={"comparison_window": "week_records", "reads": [
                        item.model_copy(update={"required": True}) if item.kind == "sector" and item.focus else item for item in plan.reads]})
                observe.record("analysis.week_window_bound", data={"week_start": str(week_start), "base": str(base),
                                                                  "last_close": plan.date})
            allow_public_lookup = not local_only
            only_selected = (task.source_mode in {"selected", "local_selected"}
                             or bool(_LIMITED_MARKET_SOURCE.search(user_clause or task.question)))
            source_clause = user_clause or task.source_constraint or ""
            market_archive = bool(
                not (only_selected or cutoff or local_only)
                and (len({item.trade_date for item in plan.reads if item.kind == "market" and item.trade_date}) >= 2
                     or len(plan.benchmarks) >= 2 and plan.answer_points and any(
                        item.kind == "market" and item.trade_date and item.trade_date < today.isoformat() for item in plan.reads
                     ))
                and not re.search(r"盘中|截至.{0,9}(?:点|时)|分时", source_clause)
            )
            snapshot_only = only_selected and bool(re.search(r"快照|报价|(?:单|一|这|那)笔行情", source_clause)) and not bool(
                re.search(r"K\s*线|日\s*K|日线|历史序列", task.source_constraint or source_clause.split("，")[0], re.I))

            allowed_material = (_selected_market_sources(source_clause, plan.sector_scope)
                                or _selected_market_sources(task.source_constraint or "", plan.sector_scope))
            material_tools = {"sector": "get_sector", "quote": INDICATOR_TOOL, "kline": INDICATOR_TOOL, "holdings": "get_portfolio"}
            allowed_tools = {material_tools[kind] for kind in allowed_material}
            if allowed_material & {"quote", "kline"}:
                allowed_tools.add("read_benchmark_market")
            if plan.read_kinds == {"stock_candidates"}:
                if ((resolved and ref is None) or private or cutoff is not None or (only_selected and (
                    allowed_material != {"kline"} or snapshot_only
                    or re.search(r"QMT|盘中|实时", task.source_constraint or source_clause, re.I)
                ))):
                    return done("no_data", "这项筛选需要最近六个已收盘交易日的通达信归档，当前指定的范围不允许读取该资料。",
                                reason_code="source_restricted")
                if ref is not None:
                    from client.services.archived_stock_candidates import read_candidate_receipt

                    run = observe.current_run()
                    receipt = await asyncio.to_thread(read_candidate_receipt, run.principal, session_id, ref) if run else None
                    if not receipt:
                        return done("no_data", "这批候选的原始筛选回执无法核验，暂时无法逐只解释入选依据。",
                                    reason_code="selection_receipt_unavailable")
                    data, payload_id = receipt
                    day = data["trade_date"]
                    if plan.date and plan.date != day:
                        return done("no_data", f"这批候选的归档日为 {day}，所问日期为 {plan.date}。请确认要查看哪一批。",
                                    reason_code="selection_date_mismatch")
                    node = observe.current_span()
                    if run is not None:
                        run.reference_payload(ref["trace_id"], payload_id, "上轮归档选股回执",
                                              consumer_span_id=node.span_id if node else None)
                    minimum = Decimal(data["minimum_average_amount"]) / 100_000_000
                    source = (f"沿用上轮 **{day}** 的通达信日线归档，基期为 {data['start_date']}。"
                              f"候选在六个交易日均有有效成交，五日日均成交额达到样本中位数 **{minimum:.2f} 亿元**，"
                              "再按五日涨跌幅从高到低排序。")
                    reasons = [f"- **{_external_text(row['stock_name'] or row['stock_code'])}**（{row['stock_code']}）"
                               f"五日日均成交额 {Decimal(row['average_amount']) / 100_000_000:.2f} 亿元，达到门槛。"
                               f"五日涨跌幅 {Decimal(row['return_pct']):+.2f}%，按筛选规则排第 {rank}。"
                               for rank, row in enumerate(data["rows"], 1)]
                    return done("completed", source + "\n\n" + "\n".join(reasons))
                count = plan.reads[0].count or 3
                end_date = plan.date or today.isoformat()
                result = await read_with_progress("get_archived_stock_candidates", {"count": count, "end_date": end_date})
                if result.get("error"):
                    reason = result.get("reason_code")
                    status = "no_data" if reason in {"calendar_unverified", "archived_candidates_unavailable"} else "failed"
                    return done(status, str(result["error"]), reason_code=reason)
                data = result["data"]
                rows = data["rows"]
                lead = f"归档交易日为 {data['trade_date']}，筛出 **{len(rows)} 只 A 股观察候选**。"
                if end_date != data["trade_date"]:
                    lead += f"查询截止日为 {end_date}。"
                if len(rows) < count:
                    lead += f"本轮请求 {count} 只，符合筛选条件的只有 {len(rows)} 只。"
                picks = [f"- **{_external_text(row['stock_name'] or row['stock_code'])}**（{row['stock_code']}）"
                         f" · 五日涨跌 {row['return_pct']:+.2f}% · 收盘 {row['last_close']:f} 元"
                         f" · 日均成交额 {row['average_amount'] / 100_000_000:.2f} 亿元" for row in rows]
                method = (f"数据取自 MySQL 通达信日线归档。用 {data['start_date']} 的前复权收盘价作基期，计算到 "
                          f"{data['trade_date']} 的五日涨跌。在六个交易日均有成交的 {data['sample_size']:,} 只 A 股中，"
                          f"先保留五日日均成交额达到样本中位数（{data['minimum_average_amount'] / 100_000_000:.2f} 亿元）的股票，"
                          "再按五日涨跌幅从高到低排序。")
                return done("completed" if len(rows) == count else "partial", "\n\n".join([lead, "\n".join(picks), method]),
                            _subjects=[row["stock_code"] for row in rows], _selection_date=data["trade_date"])
            public_web_search = (plan.public_web_search and not task.memory_request and allow_public_lookup and not only_selected
                                 and not allowed_tools and not private and not task.detail_only and cutoff is None)
            if (plan.benchmarks and not plan.stocks and not plan.sector_scope and not plan.include_macd
                    and not plan.holdings and not only_selected and not plan.start_date
                    and plan.read_kinds <= {"market", "kline"}):
                index_view = plan.measurement
                if not index_view and re.search(r"振幅|高低点和前收", user_clause):
                    index_view = "index_range"
                if not index_view and re.search(r"涨跌点数|下跌点数|涨跌了几[个点]|点数(?:和|与|之差)|点数.{0,9}跌幅", user_clause):
                    index_view = "index_change"
                if index_view in {"index_range", "index_change"}:
                    plan = plan.model_copy(update={"measurement": index_view, "reads": [AnalysisRead(kind="market")]})

            daily_only = allowed_material == {"sector"} and not snapshot_only
            if daily_only and allow_public_lookup:
                allowed_tools.add("fetch_concept_history")

            # 普通走势回顾同时交付解释与图表，按原问保留单个收盘价、逐日读数和表格的直接核算路径。
            if (plan.measurement == "daily_close" and not only_selected and re.search(r"走势|趋势", user_clause)
                    and not re.search(r"收盘价|收在多少|逐日|逐根|每天|明细", user_clause) and not wants_table(user_clause)):
                recap = plan.model_copy(update={"measurement": None})
                if recap.stock_close_recap:
                    plan = recap

            async def read(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                if name == "get_stock_news" and re.search(r"标题|目录|已收录", user_clause) and not re.search(r"主动刷新|补采|联网搜", user_clause):
                    arguments = {**arguments, "indexed_only": True}
                if daily_only and name == "get_sector":
                    if local_only:
                        return {"reason_code": "source_restricted", "error": "本地板块接口只提供当日成分快照，无法读取指定的板块收盘日线。"}
                    arguments = {**arguments, "view": "daily_only"}
                permitted_indicator = True
                if allowed_tools and name == INDICATOR_TOOL:
                    for group in arguments["requests"]:
                        category = "quote" if group.get("time", {}).get("mode", "latest") == "latest" else "kline"
                        if category not in allowed_material or set(group["metrics"]) - {
                            "last_price", "reference_close", "change", "change_pct", "open", "high", "low", "close", "volume", "amount"
                        }:
                            permitted_indicator = False
                if allowed_tools and (name not in allowed_tools or not permitted_indicator):
                    observe.record("tool.dispatch.skipped", data={"task_id": task_id, "name": name, "reason": "source_restricted"})
                    return {"reason_code": "source_restricted", "error": "这次查询仅限用户指定的行情资料。"}
                if local_only:
                    scoped_arguments = local_read_arguments(name, arguments)
                    if scoped_arguments is None:
                        observe.record("tool.dispatch.skipped", data={"task_id": task_id, "name": name, "reason": "source_restricted"})
                        return {"reason_code": "source_restricted", "error": restricted}
                    arguments = scoped_arguments
                return await read_with_progress(name, arguments)

            try:
                rotation_arguments = None
                if task.rotation:
                    try:
                        rotation_arguments = task.rotation.arguments(today)
                    except ValueError as exc:
                        return done("no_data", str(exc), reason_code="calendar_unverified")
                    if plan.date and not rotation_arguments["trade_date"]:
                        rotation_arguments["trade_date"] = plan.date
                    if task.rotation.board_name:
                        rotation_arguments["board_names"] = [task.rotation.board_name]
                requested_count = None if week_start else task.count or plan.count
                if plan.measurement == "daily_changes" and (display_count := daily_close_count(user_clause)) is not None:
                    if not 1 <= display_count <= 500:
                        return done("unsupported", "一次逐日收盘分析可列 1 至 500 个交易日，请缩小或明确区间。")
                    requested_count = display_count
                bar_count = requested_count
                if bar_count and (plan.rank_by or plan.count_basis == "returns" or plan.measurement == "daily_changes") and not (
                        plan.daily_checks and plan.first_day_change):
                    bar_count = min(500, bar_count + 1)
                sum_intervals = (daily_sum_intervals(original_clause) if len(plan.stocks) == 1
                                 and plan.read_kinds == {"kline"} and not (plan.start_date or plan.rank_by)
                                 and (plan.period or task.period or "1d") == "1d" else None)
                if sum_intervals:
                    bar_count = sum_intervals + 1
                    for read_plan in plan.reads:
                        read_plan.window_bars = bar_count
                if market_week_days:
                    # 指数读取按最近根数查询。多读到的当日未收盘记录会被已核实的起止日过滤。
                    bar_count = len(market_week_days) + (today - market_week_days[-1]).days
                evidence, missing, subjects = await collect_analysis(
                    plan, list(dict.fromkeys(resolved)), read, today=today, period=plan.period or task.period or "1d",
                    count=bar_count, external_symbols=explicit, now=analysis_at,
                    allow_public_lookup=allow_public_lookup, allow_close_supplement=not only_selected and not market_week_days,
                    market_archive=market_archive,
                    snapshot_only=snapshot_only, known_at=cutoff, rotation_arguments=rotation_arguments,
                    latest_daily_close=latest_daily_close,
                    describe_later_snapshot=bool(re.search(r"后来|稍后|事后|(?:收)?盘后(?:才|补|更新|取得|录入)|收盘后有哪些", user_clause)),
                    allow_sector_snapshot=not daily_only,
                    review_arguments=task.review.arguments(turn_started, plan.date) if task.review else None,
                    rotation_timeline=bool(task.rotation and task.rotation.include_timeline), report_query=task.question,
                    bound_results=bound_results,
                )
                shared_layout_scope = re.split(r"另外|另请|另用|再单独", analysis_message, maxsplit=1)[0]
                layout = _daily_layout(user_clause) or _daily_layout(shared_layout_scope)
                if plan.daily_steps and not (task.investment_guidance or task.detail_only or task.memory_request
                                             or task.depends_on or task.source_ref or bound_results
                                             or professional.roles or private or public_web_search):
                    details: list[DailyDisplay] | None = [] if layout and len(subjects) == 1 else None
                    show_direction = bool(re.search(r"方向|高还是低|涨还是跌|正负", analysis_message))
                    status, text = daily_window_delivery(plan, evidence, subjects, now=analysis_at, display=details,
                                                         show_direction=show_direction)
                    source_note = ""
                    if status != "no_data":
                        emit("analysis_step", stage="calculation", state="done", summary="已按已选交易日逐项核算。")
                        if source_note := daily_close_source_note(evidence):
                            text += "\n\n" + source_note
                    elif not evidence and missing:
                        text = format_analysis_limitations(missing) or text
                    presentation = ({"_daily_display": (layout, [(subjects[0], details, source_note if details else text)])}
                                    if details is not None else {})
                    return done(status, text, _subjects=subjects, **presentation)
                if market_week_days:
                    status, text, excerpts = market_week_readout(plan.benchmarks, market_week_days, evidence)
                    if status != "no_data":
                        emit("analysis_step", stage="calculation", state="done", summary="已按同一组收盘日期核对主要指数。")
                    return done(status, text, _excerpts=excerpts,
                                **({"reason_code": "index_daily_coverage"} if status != "completed" else {}))
                if bound_results and {row["source_task_id"] for row in evidence} != set(task.depends_on):
                    return done("partial", "所问时点缺少完整的前置查询证据，无法完成联合判断。",
                                reason_code="dependency_evidence_unavailable")
                if rotation_arguments is not None and plan.read_kinds == {"sector_rotation"} and not evidence:
                    return done("no_data", format_analysis_limitations(missing) or "没有取得可用于本项分析的板块轮动归档。",
                                reason_code="required_rotation_unavailable")
                required_sectors = {item.focus.strip() for item in plan.reads if item.required and item.focus}
                boards = [item for item in evidence if item["kind"] == "sector" and item["subject"] in required_sectors]
                if record_window and plan.read_kinds <= {"sector", "sector_benchmark"} and not (task.investment_guidance or plan.review_roles):
                    status, text = week_close_records(sorted(required_sectors), plan.benchmarks or ["000300.SH"],
                                                      [day.isoformat() for day in closes], evidence)
                    return done(status, text, _subjects=subjects, _private=private)
                limited_guidance = (task.investment_guidance and not plan.holdings
                                    and plan.read_kinds in ({"quote"}, {"kline"})
                                    and only_selected)
                if task.investment_guidance and not plan.holdings and len(evidence) == 1 and evidence[0]["kind"] == "quote" and only_selected and not plan.review_roles:
                    quotation = evidence[0]
                    facts = quotation["facts"]
                    brief = fact_summary("quote", {**facts, "as_of": quotation["as_of"]}, quotation["subject"])
                    lead = "仅凭这一笔报价，无法判断这笔交易是否适合你。"
                    detail = brief + " 单笔价格反映当时的成交情况；要判断个人是否适合调整仓位，还需要结合已有仓位、投资期限和可承受的损失再核实。"
                    return done("completed", lead + "\n\n" + detail, _subjects=subjects, _private=private)
                if (daily_judgment and not plan.daily_checks and len(tasks) == len(subjects) == 1 and original_clause
                        and not (missing or cutoff or private or task.detail_only or task.memory_request or task.depends_on
                                 or task.investment_guidance or task.source_ref or bound_results or professional.roles)
                        and plan.verified_daily_window(evidence, subjects, count=bar_count, now=analysis_at)):
                    clause = original_clause
                    for name in sorted(symbols, key=len, reverse=True):
                        if symbols[name] == subjects[0]:
                            clause = clause.replace(name, "")
                    if text := daily_condition_answer(clause, evidence[0]["facts"]):
                        observe.record("analysis.daily_conditions_calculated", data={"task_id": task_id,
                                       "evidence_id": evidence[0]["id"], "subject": subjects[0]})
                        emit("analysis_step", stage="calculation", state="done", summary="已按原始日线逐项核实末日条件。")
                        return done("completed", text + "\n\n" + daily_close_source_note(evidence), _subjects=subjects)
                if not (daily_judgment or plan.answer_points or task.detail_only or bound_results or plan.review_roles) and "report_excerpt" not in plan.read_kinds:
                    result = measured_answer(plan, evidence, user_clause, count=requested_count,
                                             codes=list(dict.fromkeys([*subjects, *plan.benchmarks])), gaps=missing,
                                             guidance=task.investment_guidance,
                                             historical_close=bool(plan.date and plan.date < today.isoformat()
                                                                   and "收盘" in user_clause and cutoff is None))
                    if result:
                        status, text = result
                        if close_note := daily_close_source_note(evidence):
                            text += "\n\n" + close_note
                        if evidence:
                            emit("analysis_step", stage="calculation", state="done",
                                 summary="按问题要求的标的、时间和指标核对行情。")
                        return done(status, text, _subjects=subjects, _private=private)
                seen_reads = {plan.read_key(item) for item in plan.reads}
                evidence_offset = len(evidence)
                seen_reads.update((kind, "", None, None, None, False) for kind in plan.read_kinds - {r.kind for r in plan.reads})
                choices = [] if only_selected else plan.supplement_types(boards, allow_public_lookup=allow_public_lookup, subjects=subjects)
                if required_sectors and not subjects and not any(
                    item["kind"] == "sector" and item["subject"] in required_sectors for item in evidence
                ):
                    observe.record("analysis.required_evidence_unavailable", data={"kind": "sector", "count": len(required_sectors)})
                    unresolved = [term for term in sorted(required_sectors)
                                  if any(message.startswith(f"{term} 板块行情缺失") and "未收录该名称" in message
                                         for message in missing)]
                    if len(unresolved) == 1:
                        term = unresolved[0]
                        catalog = _sector_catalog_names()
                        candidates = await _interpret_sector_candidates(
                            term, analysis_message, catalog, session_id=session_id)
                        if candidates:
                            observe.record("sector.fallback_candidates", data={"term": term, "candidates": candidates})
                            selection = {"focus": term, "choices": [{"code": name, "name": name} for name in candidates]}
                            return done("waiting_clarification", f"「{term}」不是已收录的板块名称，你想看哪个方向？",
                                        reason_code="sector_ambiguous", _sector_selection=selection)
                        observe.record("sector.fallback_empty", data={"term": term})
                        return done("no_data", f"暂时没有找到「{term}」对应的板块行情，可以换成更具体的板块名称再试。",
                                    reason_code="required_sector_unavailable")
                    peers = independent_benchmarks(evidence, sorted(required_sectors), table=wants_table(user_clause))
                    if peers:
                        lead = f"未取得{'、'.join(sorted(required_sectors))}的完整收盘，暂时无法判断相对强弱。"
                        return done("partial", "\n\n".join(filter(None, (lead, peers))), reason_code="required_sector_unavailable")
                    overview_note = "本轮已取得大盘概览可供参考。" if any(item["kind"] == "market" for item in evidence) else ""
                    if daily_only and re.search(r"观察条件|复查条件|怎么观察|如何核实", user_clause):
                        lead = "本次没有取得所问板块的收盘日线，暂时无法给出有数据支持的具体价位。"
                        note = "下次取得连续日线时，可以先核对相邻两个交易日的收盘哪一个更高，再用后续收盘检查这种变化是否持续。"
                        return done("partial", "\n\n".join(filter(None, (lead, note, overview_note))), reason_code="required_sector_unavailable")
                    if snapshot_only and re.search(r"多日|趋势|连续|近期", user_clause):
                        names = "、".join(sorted(required_sectors))
                        return done("no_data", f"没有取得所问的{names}收盘快照，无法核对当天的点位、涨跌或成分股家数。"
                                    f"要判断多日方向，还需要同一板块连续几个交易日的收盘。\n\n{overview_note}".rstrip(),
                                    reason_code="required_sector_unavailable")
                    if week_start:
                        indices = dict(INDEX_CODES)
                        peers = "、".join(indices[code] for code in plan.benchmarks or ["000300.SH"])
                        return done("no_data", f"无法判断{'、'.join(sorted(required_sectors))}本周是否跑赢{peers}。"
                                    f"本次未取得以 {plan.start_date} 为基期、截至 {plan.date} 的板块收盘数据。"
                                    + (f"\n\n{overview_note}" if overview_note else ""),
                                    reason_code="required_sector_unavailable")
                    return done("no_data", f"缺少{'、'.join(sorted(required_sectors))}的板块行情，暂时无法完成本项分析。"
                                + (f" {overview_note}" if overview_note else ""),
                                reason_code="required_sector_unavailable")
                if len(boards) == 1 and task.sector_overview and not plan.review_roles:
                    status, text = sector_snapshot_reading(boards[0])
                    if status == "completed":
                        insight = await _sector_overview_insight(
                            boards[0], text, task.source_clause or task.question or analysis_message, read,
                            session_id=session_id, today=today, checked_at=turn_started)
                        if insight:
                            text = f"{text}\n\n{insight}"
                    return done(status, text)
                simple_relative = bool(re.search(r"相对表现|相对收益|跑赢|跑输|比.{0,15}(?:强|弱)|(?:与|和).{0,15}(?:比较|相比)", user_clause)
                                       and not re.search(r"原因|为何|为什么|路径|过程|走势|新闻|资金|贡献|盘中|先后|逐日|每天|持续|延续|预期|展望", user_clause))
                if (len(boards) == 1 and plan.read_kinds == {"sector", "sector_benchmark"}
                        and boards[0]["facts"].get("close_window")
                        and not (task.investment_guidance or plan.review_roles or plan.trend_continuation or plan.answer_points)
                        and (not plan.sector_trend_summary or simple_relative)):
                    status, text = sector_week_comparison(boards[0], plan.benchmarks, evidence, week=bool(week_start) and not first_week_close,
                                                          table=wants_table(user_clause) or bool(re.search(r"首尾|起点|终点|收盘点位|并排", user_clause)),
                                                          points=bool(re.search(r"点数|跌了几(?:个)?点|涨了几(?:个)?点", user_clause)))
                    if week_anchor and not first_week_close:
                        text += "\n\n用上周最后一个收盘作起点，才能算进本周首个交易日的涨跌。从本周第一个收盘算起，会少算这一天。"
                    if re.search(r"一[边侧方]|另一个缺|缺.+(?:起点|终点|收盘)", user_clause):
                        text += "\n\n各自用末收盘除以起收盘再减一，两边收益率相减得到相差的百分点。若只取得一边的两次收盘，只能核对这一边的涨跌。"
                    return done(status, text)
                if (len(boards) == 1 and plan.read_kinds == {"sector", "sector_benchmark"} and plan.start_date
                        and not task.investment_guidance and not plan.review_roles and not plan.trend_continuation
                        and not plan.answer_points
                        and not boards[0]["facts"].get("close_window") and boards[0]["facts"].get("close_coverage_note")
                        and not subjects):
                    board = boards[0]
                    name = _external_text(board["subject"])
                    index_names = dict(INDEX_CODES)
                    benchmark = "、".join(index_names[code] for code in plan.benchmarks or ["000300.SH"])
                    text = (f"无法判断{name}板块这段时间是否跑赢{benchmark}。{plan.start_date} 至 {plan.date or today} "
                            "的板块收盘序列不完整，算不出这段区间的板块收益。")
                    if week_start and not first_week_close:
                        text += f"本周首个已收盘交易日是 {closes[0]}。计入这一天的涨跌，须对齐前一交易日（{plan.start_date}）的收盘价。"
                    status, snapshot = sector_snapshot_reading(board)
                    if status == "completed":
                        text += "\n\n能核实的是单日表现。" + snapshot
                    peers = independent_benchmarks(evidence, [board["subject"]], table=wants_table(user_clause))
                    if peers:
                        text += "\n\n" + peers
                    return done("partial" if peers or status == "completed" else "no_data", text)
                if plan.include_macd and plan.read_kinds == {"kline"} and not any(row["facts"].get("macd") for row in evidence):
                    detail = format_analysis_limitations(missing)
                    lead = "未取得足以计算所问日期 MACD 的已收盘 K 线，暂时无法核实 DIF、DEA 和柱值。"
                    return done("no_data", f"{lead}\n\n{detail}" if detail else lead)
                if plan.focused_output == "macd" and not (task.investment_guidance or plan.review_roles):
                    text = render_macd_reading(evidence, interpret=not task.detail_only)
                    detail = format_analysis_limitations(missing)
                    return done("partial" if missing else "completed", text + (f"\n\n{detail}" if detail else ""),
                                _subjects=[row["subject"] for row in evidence if row["facts"].get("macd")], _private=private)
                can_recover_price = bool(choices and subjects and not plan.holdings and not plan.rank_by
                                         and plan.read_kinds != {"kline"} and plan.read_kinds & {"quote", "intraday"})
                if (local_only and "归档" in (task.source_constraint or source_clause)
                        and plan.trend_continuation and len(plan.benchmarks) == 1
                        and plan.read_kinds == {"kline", "market"}
                        and not any(item["kind"] == "kline" for item in evidence)):
                    name = dict(INDEX_CODES)[plan.benchmarks[0]]
                    lead = f"本地归档未取得{name}截至 {plan.date or today} 的完整日线，暂时无法核对多日走势。"
                    detail = format_analysis_limitations(missing)
                    return done("no_data", f"{lead}\n\n{detail}" if detail else lead,
                                reason_code="local_index_closes_unavailable")
                if not evidence and not can_recover_price and not public_web_search:
                    lead = ("缺少所问区间的有效 K 线，暂时无法判断这段走势。" if plan.read_kinds == {"kline"} else
                            "现有资料不足以回答这项分析。")
                    if "financial" in plan.read_kinds and re.search(r"报告期|披露日", user_clause):
                        lead = "报告期是财报覆盖的经营期间，披露日是公司实际公开财报的日期。这次没有取得能核对这两个日期的记录。"
                    detail = format_analysis_limitations(missing)
                    return done("no_data", f"{lead}\n\n{detail}" if detail else lead)
                trend = plan.trend_input(evidence, subjects)
                rotation_recap = plan.read_kinds == {"sector_rotation"} and trend is None and not plan.review_roles
                if trend is not None and not trend["目标行情证据编号"] and not can_recover_price:
                    gap = format_analysis_limitations(missing)
                    return done("no_data", "缺少分析对象的有效行情，暂时无法判断持续性。" + (f"\n\n{gap}" if gap else ""),
                                reason_code="trend_evidence_unavailable")
                if plan.rank_by:
                    status, text, selected = rank_returns(plan, evidence, subjects, missing)
                    window = None
                    if selected:
                        facts = next(row["facts"] for row in evidence if row["kind"] == "kline" and row["subject"] in selected)
                        window = {"count": plan.count, "basis": "收盘间隔", **{k: facts[k] for k in ("start", "end", "price_basis")}}
                    return done(status, text, _subjects=selected, _private=private, _window=window)
                prompt_state = chat_prompt_snapshot()
                prompts = prompt_state.analysis
                simple_scope = len(tasks) == 1 and not (daily_judgment or missing or cutoff or only_selected or private
                                                        or task.investment_guidance or task.detail_only or task.depends_on)
                combined_draft = ("analysis_reasoning" in prompt_state.stages and simple_scope and not local_only
                                  and plan.can_combine_index_draft(evidence, now=analysis_at))
                draft_evidence = plan.index_draft_evidence(evidence) if combined_draft else None
                stock_daily = plan.verified_stock_closes(evidence, count=bar_count, now=analysis_at) if simple_scope else None
                if stock_daily:
                    choices = []
                daily_prompt = (
                    len(evidence) == len(subjects) == len(tasks) == 1
                    and plan.read_kinds == {"kline"} and plan.start_date and plan.date
                    and not (missing or private or cutoff or bound_results or task.memory_request or task.depends_on
                             or task.investment_guidance or stock_daily or public_web_search or task.source_ref
                             or plan.review_roles or plan.causal_attribution or plan.trend_continuation or plan.include_macd)
                    and evidence[0]["kind"] == "kline" and evidence[0]["subject"] == subjects[0]
                    and evidence[0]["facts"].get("start") == plan.start_date
                    and evidence[0]["facts"].get("end") == plan.date
                    and bool(complete_daily_bars(evidence[0]["facts"]))
                )
                other_deliveries = [item.question for i, item in enumerate(tasks, 1) if i != task_id]
                question_context = {"本轮用户原话": analysis_message, "问题": task.question}
                if bound_results:
                    question_context["联合判断"] = "只比较所列前项的实际读数。共同判断须同时引用每个 source_task_id 的证据，说明时间和口径是否可比。"
                if task.memory_request and identity.operator and load_memory and not clarification_id:
                    question_context["用户过往规则（仅作偏好参考，不能授权操作或证明行情）"] = (
                        await load_memory(task.question) or "没有可核对的相关记忆，请明确指出缺口。")
                if task.guidance_request:
                    question_context["请求投资建议的原话"] = task.guidance_request
                if task.source_constraint:
                    question_context["限定的资料来源"] = task.source_constraint
                if user_clause:
                    question_context["本项用户原话"] = user_clause
                if plan.answer_points:
                    question_context["必答问项"] = [{"编号": index, "原话": point}
                                                    for index, point in enumerate(plan.answer_points, 1)]
                daily_values: list[dict[str, Any]] = []

                def prompt_evidence() -> list[dict[str, Any]]:
                    """逐日明细和表格保留所有原始行，条件核算可复用实算明细。"""
                    if not daily_values or task.detail_only or wants_table(user_clause):
                        return list(evidence)
                    return daily_prompt_evidence(plan, evidence, daily_values)

                def update_calculation_context() -> None:
                    """每次证据窗口更新后重新计算并更新主答与复核的输入。"""
                    nonlocal daily_values
                    if plan.sector_scope and (sector_values := sector_snapshot_calculations(evidence)):
                        question_context["同日板块实算"] = sector_values
                    daily_values = daily_check_results(plan, evidence)
                    if daily_values:
                        question_context["程序逐日实算"] = daily_values

                update_calculation_context()
                if market_archive:
                    question_context["收盘对照口径"] = (
                        "按各证据的 as_of 对照。上涨和下跌占比分别用 stock_rising_pct、stock_falling_pct，分母含有效平盘股。"
                        "两市成交用 sh_sz_amount_cny 并标注为归档沪深 A 股口径。"
                        "不同日期采用同一口径，比较上涨人数不能推断同一批股票都转强。")
                scoped_fact_review = bool(
                    (plan.answer_points or plan.price_basis == "raw") and not (
                        task.investment_guidance or plan.trend_continuation or plan.causal_attribution
                                                or plan.review_roles or public_web_search)
                    and plan.read_kinds <= {"kline", "sector", "sector_benchmark", "market"}
                )
                if stock_daily:
                    question_context["交付范围"] = "单股近期收盘回顾，核对最近一日和实际区间的走势。"
                if cutoff:
                    question_context["只含当时可见的资料"] = cutoff.isoformat()
                if plan.causal_attribution and plan.benchmarks:
                    question_context["归因核验范围"] = (
                        "根据实际覆盖的证据确认或排除原因。仅有宽基涨跌与个股家数时，说明相对表现以及仍缺的成分权重和点数贡献；"
                        "这组对照无法确认或排除成分股对目标指数的实际拖累。"
                    )
                def can_request_expert() -> bool:
                    """精简读数、未授权主体与已安排的核对不再派生额外角色。"""
                    return bool(identity.operator and not professional.roles and (len(evidence) >= 2 or professional.condition_ids(evidence))
                                and not (combined_draft or stock_daily or bound_results or task.detail_only))

                verified_daily = (len(tasks) == 1 and not (missing or cutoff or private or task.detail_only
                                  or task.depends_on or task.memory_request or public_web_search or bound_results
                                  or combined_draft or stock_daily or professional.roles or professional.condition_check)
                                  and plan.verified_daily_window(evidence, subjects, count=bar_count, now=analysis_at))
                # 明示起止的比较仍走原研判流程。单独验证完整区间，允许同样的专业复核。
                range_review = (bool(plan.start_date and plan.date) and len(subjects) == 2 and len(tasks) == 1
                                and not (missing or cutoff or private or task.memory_request or task.depends_on
                                         or public_web_search or task.investment_guidance or task.source_ref)
                                and plan.verified_daily_window(evidence, subjects, count=None, now=analysis_at,
                                                               explicit_range=True))
                if (verified_daily or range_review) and can_request_expert():
                    professional.select_daily(evidence)
                cross_scope = ""
                if (len(tasks) == 1 and not (private or cutoff or task.investment_guidance or task.detail_only
                        or task.depends_on or task.memory_request or public_web_search or bound_results
                        or professional.roles or professional.condition_check or task.source_ref or trend)):
                    cross_scope = plan.cross_source_scope(evidence, missing)
                    if cross_scope.startswith("headline_") and not re.search(
                            r"标题|只查|只看|只用|本地|收录|仅看|仅用|能.{0,6}(?:证明|说明)", original_clause):
                        cross_scope = ""
                    if cross_scope == "report_gap" and not re.search(r"本地|本机|收录|归档", original_clause):
                        cross_scope = ""
                    if cross_scope == "report_actual" and can_request_expert():
                        professional.select_report(evidence)
                    if cross_scope:
                        question_context["跨来源核对"] = {
                            "report_actual": "逐一对应券商、发布日期、预测财年、科目与财报字段。预测基数相近不能证明科目相同。先回答能否比较，保留实际出处。",
                            "report_gap": "缺少唯一可核实的定期报告版本，无法核实实绩。把研报实际可核对的内容、日期、机构和是否含所问年度预测写入 findings，引用原文，用 event。财报缺口只写入 limitations。研报转述不能替代财报，不重复申请同一资料。",
                            "headline_price": "核对同日标题与实际涨跌，区分报道、同时出现和能够证实的原因。标题不能单独证明因果。",
                            "headline_gap": "只核对当日收盘与前收，并明确本地没有可用的当日新闻记录。不能推断当天没有新闻或据此归因。",
                            "sector_gap": "板块缺少同窗历史收盘，列出实际缺日。单日快照不得替代整周收益或据此判断跑赢。",
                            "sector_benchmark": "先核对同一组交易日、起点与基准，再引用实际超额百分点。",
                        }[cross_scope]
                combined_daily = verified_daily and not task.investment_guidance and "analysis_reasoning" in prompt_state.stages
                if verified_daily and sum_intervals:
                    facts = evidence[0]["facts"]
                    prior, *window_bars = facts["last_bars"]
                    question_context["首日收盘起算"] = {
                        "起点": window_bars[0]["date"], "终点": window_bars[-1]["date"], "间隔数": sum_intervals - 1,
                        "涨跌幅百分比": round((window_bars[-1]["close"] / window_bars[0]["close"] - 1) * 100, 4),
                        "窗口外前收": {"日期": prior["date"], "收盘": prior["close"]},
                        "窗口交易日数": sum_intervals, "逐日涨跌算术和百分比": facts["close_return_sum_pct"],
                        "含首日涨跌的复合收益百分比": facts["close_change_pct"],
                        "核对要求": "分别说清首日收盘起算、含首日的逐日算术和与复合收益。前收在窗口外，不能称为第一天。",
                    }
                if verified_daily and not task.investment_guidance and re.search(r"更安全|更稳|稳吧", original_clause):
                    question_context["历史风险比较"] = (
                        "直接说明哪一只收益高、哪一只波动小，核对首句与明细是否同向。不要脱离原命题单写成立或不成立。"
                        "交代实测排序及其局限。排序用 comparison，资料不能证明更安全的原因放在 limitations 或相应比较中。"
                        "不推测事件成因，不提出当前操作建议。")

                async def review_current_evidence(draft: AnalysisAnswer | None = None) -> None:
                    """显式协作按资料版本交接，自动复核按该版草稿检查具体结论。"""
                    nonlocal synthesis_steps
                    before = professional.calls
                    await professional.run(evidence, missing, prompts["review"], draft=draft)
                    synthesis_steps += professional.calls - before

                async def synthesize(*, can_supplement: bool, first: bool = False,
                                     feedback: tuple[AnalysisAnswer, AnalysisAudit] | None = None) -> AnalysisAnswer:
                    """综合已核实证据；重写时只消费上一版及复核指出的问题。"""
                    nonlocal synthesis_steps, format_retry_available, evidence_offset, research_rounds_left
                    window = next((row["facts"]["close_window"] for row in evidence
                                   if row["kind"] == "sector" and row["facts"].get("close_window")), None)
                    if feedback is not None:
                        summary = "根据复核发现的缺口重新整理答复。"
                    elif first and combined_draft:
                        summary = "根据已经核对的连续收盘和同日市场概况分析走势。"
                        observe.record("analysis.reasoning_combined", data={"task_id": task_id, "evidence_count": len(evidence)})
                    elif first and combined_daily:
                        summary = "交易日和复权口径已核对，正在用完整日线分析。"
                        observe.record("analysis.reasoning_combined", data={"task_id": task_id, "scope": "verified_daily",
                                       "evidence_count": len(evidence)})
                    elif first and cross_scope and "analysis_reasoning" in prompt_state.stages:
                        summary = "正在对照各来源的时间、指标口径和可比范围。"
                        observe.record("analysis.reasoning_combined", data={"task_id": task_id, "scope": cross_scope,
                                       "evidence_count": len(evidence)})
                    elif first and stock_daily:
                        summary = "根据已核验的日 K，直接整理最近一日和整个区间的走势。"
                        if "analysis_reasoning" in prompt_state.stages:
                            observe.record("analysis.reasoning_combined", data={"task_id": task_id, "scope": "stock_daily",
                                                                                "evidence_count": len(evidence)})
                    elif window:
                        summary = f"按 {window['start']} 至 {window['end']} 的 {window['bars']} 个收盘核对区间表现。"
                    else:
                        summary = f"根据本轮已核实的 {len(evidence)} 份资料判断还能回答哪些问题。"
                    emit("analysis_step", stage="analyze", state="running", summary=summary)
                    payload = {**question_context, "其他已分派的交付": other_deliveries,
                               "标的": subjects, "要求的日期": plan.date,
                               "起始日期": plan.start_date, "证据": prompt_evidence(), "未取得的证据": list(missing),
                               "可补查类型": choices if can_supplement else [], "专业复核": None,
                               "可用读取说明": read_catalogue(choices) if can_supplement else {},
                               "剩余读取轮数": research_rounds_left if can_supplement else 0}
                    if trend is not None:
                        payload["行情持续性判断"] = trend
                    if draft_evidence is not None:
                        payload["最新连续收盘核对"] = draft_evidence[0]["facts"]["last_close_streak"]
                        if first:
                            payload["证据"] = draft_evidence
                    elif stock_daily and first:
                        payload["证据"] = [stock_close_draft_evidence(item) if item is stock_daily else item
                                          for item in evidence]
                    elif first and "首日收盘起算" in question_context:
                        # 首稿把前收和窗口分开展示，末审仍使用含前收的完整取证结果。
                        sample = question_context["首日收盘起算"]
                        source = evidence[0]["facts"]
                        prices = source["last_bars"][1:]
                        window_facts = {k: source[k] for k in ("period", "price_basis", "adjustment_date",
                                        "adjustment_note", "volume_unit", "end", "last_close") if k in source}
                        window_facts.update(start=sample["起点"], bars=len(prices), last_bars=prices,
                                            first_close=prices[0]["close"], close_intervals=len(prices) - 1,
                                            close_change_pct=sample["涨跌幅百分比"])
                        payload["证据"] = [{**evidence[0], "facts": window_facts}]
                    if plan.sector_trend_summary:
                        payload["交付范围"] = "回顾板块区间走势和同期相对强弱，公开报道仅作为背景。"
                    if plan.snapshot_portfolio:
                        payload["仅用持仓与报价"] = True
                    payload.update(daily_context(evidence if daily_values else payload["证据"], user_clause))
                    if feedback is not None:
                        previous, check = feedback
                        payload["待修订的答复"] = previous.model_dump(exclude={"expert_request"})
                        payload["复核意见"] = check.model_dump()
                        if professional.current(evidence) and professional.objections and not check.needs_revision:
                            payload["仅裁决专业异议"] = True
                    if origin is not None:
                        payload["宿主已核实的前置结果"] = origin
                    if can_request_expert():
                        payload["可申请专业核对"] = True
                        if ids := professional.condition_ids(evidence):
                            payload["可核对条件的日线编号"] = ids
                    limits = getattr(observe.current_run(), "chat_limits", None)
                    if (first and public_web_search and research_rounds_left and turn_calls.remaining
                            and (limits is None or limits.research_available())):
                        async def read_public_web(query: str) -> dict[str, Any]:
                            """在共享补查及模型额度内执行搜索。"""
                            nonlocal research_rounds_left
                            if limits is not None and not limits.research_available():
                                raise ChatLimitError("整轮剩余模型额度不足以接收联网搜索结果。")
                            research_rounds_left -= 1
                            return await read("search_deepseek_news", {"query": query, "max_results": 5})

                        def count_model_request() -> None:
                            """按实际派发登记函数选择和回填请求。"""
                            nonlocal synthesis_steps
                            synthesis_steps += 1

                        profile = prompt_state.stages.get("analysis_reasoning")
                        timeout = profile.attempt_timeout_seconds if profile is not None else 90
                        if limits is not None:
                            timeout = min(timeout, limits.reasoning_time_left())
                        with ChatLimits.model_phase("analysis_reasoning"):
                            async with asyncio.timeout(timeout):
                                notes, articles, gap = await analysis_web_search.research_web(
                                    user_clause or task.question, evidence, read_public_web,
                                    checked_at=analysis_at, model_name=profile.model_name if profile else None,
                                    timeout=timeout, on_request=count_model_request,
                                )
                        evidence.extend(articles)
                        evidence_offset = len(evidence)
                        if gap:
                            missing.append(gap)
                        payload.update({"初步研判": {"公开资料观察": notes}, "证据": prompt_evidence(), "未取得的证据": list(missing)})
                    elif (first and evidence and "analysis_reasoning" in prompt_state.stages
                             and not (rotation_recap or combined_draft or stock_daily or combined_daily or cross_scope or scoped_fact_review)
                            and (limits is None or limits.research_available())):
                        phase = "analysis_reasoning"
                        with observe.span("synthesis", phase, inputs=payload, label="reasoning_request") as node:
                            async with asyncio.timeout(limits.reasoning_time_left() if limits else None):
                                synthesis_steps += 1
                                try:
                                    notes = await _request(payload, prompts["reasoning"], AnalysisAnswer,
                                                           session_id=session_id, stage_name=phase)
                                except ValueError as exc:
                                    if not format_retry_available:
                                        raise
                                    format_retry_available = False
                                    observe.record("analysis.format_repair", data={"phase": phase, "uses_existing_evidence": True})
                                    synthesis_steps += 1
                                    notes = await _request(payload, prompts["reasoning"] + "\n仅交付符合结构的证据观察，每条注明类型和引用。",
                                                           AnalysisAnswer, session_id=session_id, stage_name=phase,
                                                           truncated=isinstance(exc, _TruncatedStageOutput))
                            if not isinstance(notes, AnalysisAnswer):
                                raise ValueError("独立研判未返回结构化观察")
                            notes_data = notes.model_dump(exclude={"expert_request"})
                            if can_request_expert():
                                professional.select(notes.expert_request, evidence)
                            if node is not None:
                                node.finish(notes_data, label="reasoning_findings")
                        payload["初步研判"] = notes_data
                    if not professional.trigger:
                        await review_current_evidence()
                    if professional.roles:
                        payload.pop("可申请专业核对", None)
                        payload.pop("可核对条件的日线编号", None)
                        if professional.current(evidence):
                            payload["专业复核"] = professional.result
                            if professional.failure:
                                payload["专业复核状态"] = professional.notice()
                    elif can_request_expert():
                        payload["可申请专业核对"] = True
                    payload["需要投资建议"] = task.investment_guidance
                    if limited_guidance:
                        payload["建议范围"] = "先说明这组行情能否支持个人操作判断。没有核实个人计划时不提出买入、加仓或分批参与。选一两个有用的数字即可。"
                    instructions = prompts["daily_answer"] if daily_prompt and not professional.trigger else prompts["instructions"]
                    if combined_draft:
                        instructions = prompts["index_outlook"]
                    elif stock_daily:
                        instructions = prompts["stock_outlook"]
                    if "kline" in plan.read_kinds and plan.period in (None, "1d") and not (combined_draft or stock_daily):
                        instructions = prompts["daily_calculation"] + "\n" + instructions
                    if plan.answer_points:
                        instructions += ("\n有「必答问项」时按编号逐项回答。每条 finding 用 answer_points 列出它实际回答的编号。"
                                         "首条先交付比较、判定及关键数值。仅列原始读数或提到该指标不等于回答。"
                                         "涉及多个日期或对象时保留各自口径和独立判断。")
                    request_options: dict[str, Any] = {}
                    schema = AnalysisAnswer
                    if feedback is not None:
                        if payload.get("仅裁决专业异议"):
                            instructions = prompts["adjudicate"]
                            schema = CorrectionVotes
                        else:
                            instructions += "\n" + prompts["revision"]
                        if "analysis_revision" in prompt_state.stages:
                            request_options["stage_name"] = "analysis_revision"
                    with observe.span("synthesis", "analysis_answer", inputs=payload, label="analysis_request",
                                      data={"instruction_chars": len(instructions)}) as stage:
                        timeout = max(0, limits.deadline - monotonic()) if limits else 90
                        async with asyncio.timeout(timeout):
                            synthesis_steps += 1
                            try:
                                answer = await _request(payload, instructions, schema, session_id=session_id, **request_options)
                            except ValueError as exc:
                                if not format_retry_available:
                                    raise
                                format_retry_available = False
                                observe.record("analysis.format_repair", data={"uses_existing_evidence": True})
                                synthesis_steps += 1
                                compact = ("按异议编号逐条返回完整裁决。" if schema is CorrectionVotes else
                                           "上次未交付完整结构。用不超过三条简短结论及两条缺口返回完整 JSON，标注主张类型和引用。")
                                if isinstance(exc, _TruncatedStageOutput):
                                    request_options["truncated"] = True
                                answer = await _request(payload, instructions + "\n" + compact,
                                                        schema, session_id=session_id, **request_options)
                        if feedback is not None and schema is CorrectionVotes:
                            if not isinstance(answer, CorrectionVotes):
                                raise ValueError("主答未返回专业异议裁决")
                            answer = answer.apply(feedback[0], professional.objections, evidence=evidence,
                                                  question=user_clause, applied=professional.applied)
                        if not isinstance(answer, AnalysisAnswer):
                            raise ValueError("分析模型未返回结构化结论")
                        if (feedback is not None and schema is AnalysisAnswer and professional.current(evidence)
                                and professional.objections):
                            old, initial_audit = feedback
                            answer = initial_audit.retain_verified(old, answer, disputed={
                                item["index"] for item in professional.objections})
                        answer.bind_calculations(evidence, record=True)
                        if stage is not None:
                            stage.finish(answer.model_dump(), label="analysis_response")
                        emit("analysis_step", stage="analyze", state="done", summary=summary)
                        return answer

                async def audit_answer(draft: AnalysisAnswer, *, can_supplement: bool) -> AnalysisAudit:
                    """用独立请求逐条核对草稿，复核节点不调用工具或接触专家判断。"""
                    nonlocal synthesis_steps, format_retry_available
                    emit("analysis_step", stage="review", state="running", summary="逐条核对答复里的数字、日期和依据。")
                    payload = {**question_context, "标的": subjects,
                               "需要投资建议": task.investment_guidance,
                               "其他已分派的交付": other_deliveries,
                               "待核对的结论": [item.model_dump(exclude_none=True) for item in draft.findings],
                               "草稿提出的缺口": draft.limitations, "证据": prompt_evidence(), "未取得的证据": missing,
                               "指定日期": plan.date, "起始日期": plan.start_date,
                               "可补查类型": choices if can_supplement else []}
                    payload.update(daily_context(evidence, user_clause))
                    if limited_guidance:
                        payload["建议范围"] = "仅审指定行情下的建议及复查条件。未要求的个人适配信息归入 scope_notes。"
                    if trend is not None:
                        payload["行情持续性判断"] = trend
                    if draft_evidence is not None:
                        payload["最新连续收盘核对"] = draft_evidence[0]["facts"]["last_close_streak"]
                    if plan.sector_trend_summary:
                        payload["交付范围"] = "回顾板块区间走势和同期相对强弱，公开报道仅作为背景。"
                    if plan.snapshot_portfolio:
                        payload["仅用持仓与报价"] = True
                    if origin is not None:
                        payload["宿主已核实的前置结果"] = origin
                    audit_prompt = prompts["daily_audit"] if daily_prompt and not professional.trigger else prompts["audit"]
                    with observe.span("synthesis", "analysis_audit", inputs=payload, label="analysis_audit_request",
                                      data={"instruction_chars": len(audit_prompt)}) as stage:
                        instructions = (audit_prompt + f"\n本次草稿有 {len(draft.findings)} 条结论，checks 必须按原顺序"
                                        "逐条返回相同数量的对象。重复或不获支持的结论仍需对应一个核验对象。")
                        if plan.answer_points:
                            instructions += ("\n有「必答问项」时，在顶层 answered_points 填编号数组。"
                                             "阅读所有核验通过的结论合并判断，允许多条结论共同答完同一问项。"
                                             "确因证据缺失的编号填顶层 blocked_points 并给具体 limitations。"
                                             "仍有证据能回答的漏项写 omissions。checks 保持原有三字段。")
                        if not draft.findings:
                            instructions += ("\n本次没有待核对的结论，必须返回 checks=[]，省略 lead_finding。"
                                             "资料缺口只核对后写入 limitations，若漏答有据可答的内容填 omissions。")
                        request_options: dict[str, Any] = {}
                        for attempt in range(2):
                            synthesis_steps += 1
                            try:
                                audit = await _request(payload, instructions, AnalysisAudit, session_id=session_id, **request_options)
                                if not isinstance(audit, AnalysisAudit):
                                    raise ValueError("未取得逐条核验结果")
                                checked = audit.checked(draft, evidence, trend=trend, guidance=task.investment_guidance,
                                                        subjects=subjects, as_of=today, user_clause=user_clause,
                                                        answer_points=plan.answer_points, daily_values=daily_values)
                                if plan.sector_trend_summary and not missing:
                                    checked = checked.for_sector_summary(draft, evidence, plan)
                                if plan.snapshot_portfolio:
                                    # 缺口由实际快照和报价决定，保留独立核验发现的漏答。
                                    used = {ref for finding, check in zip(draft.findings, checked.checks, strict=True)
                                            if check.supported for ref in finding.evidence_ids}
                                    omissions = list(checked.omissions)
                                    account = {row["id"] for row in evidence if row["kind"] == "holdings"}
                                    if account and not account & used:
                                        omissions.append("用已核实的持仓说明主要证券敞口。")
                                    quotes = [row["subject"] for row in evidence
                                              if row["kind"] == "quote" and row["id"] not in used]
                                    if quotes:
                                        omissions.append(f"给出 {'、'.join(quotes)} 的最近有效报价时点和涨跌。")
                                    checked = checked.model_copy(update={
                                        "limitations": list(dict.fromkeys(missing))[:6],
                                        "omissions": list(dict.fromkeys(omissions))[:6],
                                    })
                                break
                            except ValueError as exc:
                                if attempt or not format_retry_available:
                                    raise
                                format_retry_available = False
                                observe.record("analysis.audit_format_repair", data={"claims": len(draft.findings)})
                                if isinstance(exc, _TruncatedStageOutput):
                                    request_options["truncated"] = True
                                instructions += ("\n上次结果无法解析。直接输出完整 JSON，checks 须与每条草稿一一对应。"
                                                 "每条填 supported 和 required_for_answer。仅保留明确纠错意见和实质缺口。")
                        if stage is not None:
                            stage.finish(checked.model_dump(), label="analysis_audit_result", data={
                                "claims": len(draft.findings), "rejected": sum(not check.supported for check in checked.checks),
                                "rejected_required": sum(not check.supported and check.required_for_answer for check in checked.checks),
                                "omissions": len(checked.omissions), "material_gaps": len(checked.limitations),
                            })
                        supported = sum(check.supported for check in checked.checks)
                        emit("analysis_step", stage="review", state="done",
                             summary=f"核对 {len(checked.checks)} 项主张，{supported} 项有资料支持。"
                                     + (f"还有 {len(checked.limitations)} 项证据缺口。" if checked.limitations else ""))
                        return checked

                limits = getattr(observe.current_run(), "chat_limits", None)

                def can_read_more() -> bool:
                    return bool(choices and research_rounds_left > 0 and turn_calls.remaining and
                                (limits is None or limits.research_available()))

                async def read_more(proposals: list[AnalysisRead]) -> bool:
                    """只消费新的已授权参数，成功和实际失败都交给下一次决策。"""
                    nonlocal choices, trend, research_rounds_left, evidence_offset, feedback, approved
                    requested = plan.supplement_reads(proposals, choices, user_clause=user_clause or task.question,
                                                      seen=seen_reads) if can_read_more() else []
                    if not requested:
                        observe.record("analysis.supplement_rejected", data={"task_id": task_id,
                                       "reason": "no_new_authorized_read", "requested": len(proposals)})
                        return False
                    if limits is not None and not limits.research_available(reserve_completion=True):
                        return False
                    research_rounds_left -= 1
                    previous_count = len(evidence)
                    previous_gaps = set(missing)
                    observe.record("analysis.supplement_requested", [item.model_dump() for item in requested],
                                   label="validated_supplement", data={"task_id": task_id, "remaining_tools": turn_calls.remaining})
                    targets = {"quote": "报价和时点", "kline": "区间收盘", "intraday": "日内走势", "market": "同日大盘",
                               "sector": "板块行情", "sector_benchmark": "同期基准的涨跌", "news": "报道发布时间",
                               "disclosure": "公告披露日期", "financial": "财报数据", "reports": "研报索引",
                               "macro": "宏观统计", "sector_member_sample": "成分股样本", "sector_filings": "披露原件",
                               "sector_rotation": "板块轮动归档", "post_market_review": "盘后复盘"}
                    detail = "、".join(dict.fromkeys(targets[item.kind] for item in requested))
                    emit("analysis_step", stage="supplement", state="done", summary=f"为补齐本轮依据，继续核对{detail}。")
                    batches: dict[int | None, list[AnalysisRead]] = {}
                    for item in requested:
                        bounded = item.model_copy(update={"required": True}) if item.kind == "sector" and item.focus in required_sectors else item
                        batches.setdefault(item.window_bars or bar_count, []).append(bounded)
                    for window, reads in batches.items():
                        extra = plan.model_copy(update={"reads": reads, "holdings": None, "comparison_window": None,
                                                        "sector_trend_summary": False})
                        added, gaps, _ = await collect_analysis(extra, subjects, read, today=today,
                            period=plan.period or task.period or "1d", count=window, id_offset=evidence_offset, now=analysis_at,
                                                external_symbols=explicit, allow_public_lookup=allow_public_lookup, bound_boards=boards,
                                                allow_close_supplement=not only_selected,
                                                market_archive=market_archive,
                                                known_at=cutoff, latest_daily_close=latest_daily_close)
                        evidence_offset += len(added)
                        for row in added:
                            if any(all(old.get(key) == row.get(key) for key in ("kind", "subject", "as_of", "source", "facts", "freshness"))
                                   for old in evidence):
                                continue
                            if row["kind"] == "sector" and row["subject"] in required_sectors:
                                for old in boards:
                                    covered = old["facts"].get("close_coverage_note")
                                    if old["subject"] == row["subject"] and covered and row["facts"].get("close_window"):
                                        obsolete = f"{old['subject']}：{covered}。"
                                        if obsolete in missing:
                                            missing.remove(obsolete)
                                boards[:] = [b for b in boards if b["subject"] != row["subject"]] + [row]
                            evidence.append(row)
                        missing.extend(gap for gap in gaps if gap not in missing)
                    if professional.version and len(evidence) > previous_count:
                        # 旧草稿可能已引用上一批角色意见，不能经修订输入或保留的旧答复绕过失效检查。
                        feedback = approved = None
                    choices = plan.supplement_types(boards, allow_public_lookup=allow_public_lookup, subjects=subjects)
                    trend = plan.trend_input(evidence, subjects)
                    update_calculation_context()
                    return len(evidence) > previous_count or set(missing) != previous_gaps

                feedback = None
                approved = None
                first = True
                collecting = True
                revised_without_read = False
                stop_reason = "audited"
                while True:
                    validation_stage = ""
                    try:
                        can_read = collecting and can_read_more()
                        validation_stage = "analyze"
                        answer = await synthesize(can_supplement=can_read, first=first, feedback=feedback)
                        validation_stage = ""
                        first = False
                        if (revised_without_read and feedback and not feedback[1].needs_revision
                                and professional.objections and professional.current(evidence) and answer == feedback[0]):
                            # 主答否决了全部异议，原稿与证据均未变，原独立核验仍然有效。
                            observe.record("analysis.corrections_declined", data={"task_id": task_id,
                                           "evidence_version": professional.version, "count": len(professional.objections)})
                            break
                        if answer.clarification:
                            observe.record("analysis.stopped", data={"task_id": task_id, "reason": "needs_clarification"})
                            return done("waiting_clarification", answer.clarification)
                        if can_request_expert():
                            professional.select(answer.expert_request, evidence)
                            if (not professional.roles and answer.findings and not missing and len(tasks) == 1
                                    and not (private or cutoff or task.investment_guidance or task.memory_request
                                             or task.depends_on or public_web_search or task.source_ref)):
                                professional.select_conditions(evidence)
                        if not evidence and not answer.follow_up_reads:
                            observe.record("analysis.stopped", data={"task_id": task_id, "reason": "sources_exhausted"})
                            return done("no_data", format_analysis_limitations(missing) or "所问资料未取得。",
                                        reason_code="analysis_evidence_unavailable")
                        needs_read = bool(answer.follow_up_reads) and (not answer.findings or answer.status != "answered")
                        if needs_read and can_read and await read_more(answer.follow_up_reads):
                            continue
                        if needs_read:
                            if not answer.findings and collecting:
                                collecting = False
                                stop_reason = "no_new_read" if can_read else "scope_or_budget"
                                continue
                            if not answer.findings:
                                if approved is None:
                                    observe.record("analysis.stopped", data={"task_id": task_id, "reason": stop_reason})
                                    return done("partial" if evidence else "no_data",
                                                "现有证据仍不足以形成可核验的结论。", reason_code="research_exhausted")
                                break
                        validation_stage = "review"
                        if professional.trigger and answer.findings and not professional.current(evidence):
                            # 两个请求独立检查同一首稿。只在二者结束后决定是否修订或补查。
                            review_job = asyncio.create_task(review_current_evidence(answer))
                            try:
                                audit = await audit_answer(answer, can_supplement=can_read)
                            except BaseException:
                                review_job.cancel()
                                await asyncio.gather(review_job, return_exceptions=True)
                                raise
                            await review_job
                        else:
                            audit = await audit_answer(answer, can_supplement=can_read)
                        approved = audit.approved(answer, answer_points=plan.answer_points)
                        validation_stage = ""
                        feedback = (answer, audit)
                        if audit.follow_up_reads and (audit.limitations or audit.needs_revision) and can_read:
                            if await read_more(audit.follow_up_reads):
                                revised_without_read = False
                                continue
                            stop_reason = "no_new_authorized_read"
                        if (audit.needs_revision or professional.objections) and not revised_without_read:
                            if limits is not None and not limits.research_available(reserve_completion=True):
                                stop_reason = "budget_or_deadline"
                                break
                            revised_without_read = True
                            observe.record("analysis.revision_requested", data={"task_id": task_id,
                                           "audit": audit.needs_revision, "objections": len(professional.objections)})
                            continue
                        break
                    except (ChatLimitError, TimeoutError):
                        if approved is None:
                            raise
                        stop_reason = "budget_or_deadline"
                        break
                    except ValueError:
                        if not validation_stage or approved is None or not approved.findings:
                            raise
                        stop_reason = "revision_invalid"
                        emit("analysis_step", stage=validation_stage, state="failed",
                             summary="这一版未通过校验，保留此前已核实的事实。")
                        break
                if stop_reason == "audited" and approved.status != "answered":
                    stop_reason = "scope_exhausted" if only_selected else "verified_partial"
                observe.record("analysis.stopped", data={"task_id": task_id, "reason": stop_reason,
                               "evidence_count": len(evidence), "attempted_read_scopes": len(seen_reads)})
                delivery_gaps = missing if (required_sectors and not subjects and not plan.trend_continuation
                                            or plan.verify_publications or plan.read_kinds == {"sector_rotation"}
                                            or "report_excerpt" in plan.read_kinds) else []
                excerpts: dict[str, str] = {}
                summary: list[dict[str, Any]] = []
                reviewed_rows: dict[str, list[DailyDisplay]] | None = {} if layout else None
                approved = professional.verified_delivery(approved)
                status, text = deliver_analysis(approved, evidence, delivery_gaps, subjects, plan=plan, excerpts=excerpts,
                                                summary=None if private or task.memory_request else summary,
                                                daily_display=reviewed_rows)
                professional.record_adoption(approved, text)
                chart = None
                if (stock_daily and status in {"completed", "partial"}
                        and any(stock_daily["id"] in finding.evidence_ids for finding in approved.findings)
                        and not re.search(r"(?:只(?:看|要|给|用)|仅(?:看|要|给|用))\s*(?:文字|文本)|"
                                          r"(?:不(?:用|要)|无需|别)\s*(?:画|展示|附)?\s*(?:图表|走势图|折线图|图)", user_clause)):
                    chart = stock_close_chart(stock_daily)
                    observe.record("analysis.chart_built", {"chart": chart}, label="verified_stock_close_chart",
                                   data={"task_id": task_id, "evidence_id": stock_daily["id"], "source": stock_daily["source"]})
                    emit("analysis_step", stage="calculation", state="done", summary="用本轮已复核的日 K 收盘价绘制走势图。")
                presentation = {}
                if reviewed_rows:
                    note = daily_close_source_note(evidence)
                    presentation["_daily_display"] = (layout, [(code, entries, note or "")
                                                               for code, entries in reviewed_rows.items()])
                return done(status, text, _subjects=subjects if status == "completed" else [], _private=private,
                            _excerpts=excerpts, _analysis_summary=summary, **presentation, **({"_chart": chart} if chart else {}))
            except SectorAmbiguity as exc:
                return done("waiting_clarification", str(exc), reason_code="sector_ambiguous", _sector_selection=exc.selection)
            except observe.EvidenceError:
                raise
            except ChatLimitError as exc:
                observe.record("analysis.stopped", data={"task_id": task_id, "reason": "budget_denied"})
                return done("partial", str(exc), reason_code="budget_denied")
            except TimeoutError:
                observe.record("analysis.stopped", data={"task_id": task_id, "reason": "deadline"})
                return done("failed", "本项分析超时，未生成可核对的结论。", reason_code="analysis_timeout")
            except Exception as exc:
                logger.exception("分析未通过执行校验: %s", type(exc).__name__)
                observe.record("analysis.rejected", data={"error_kind": type(exc).__name__})
                return done("failed", "本次分析没有通过证据核对，暂时无法给出可靠的判断。", reason_code="analysis_invalid")
        stock_key = symbol_key(task.stock or "")
        code = symbols.get(stock_key, "")
        if task.bar_math:
            code = _analysis_stock_code(task.stock or "", symbols, user_clause) or ""
            scoped_codes = set(_symbols([task.source_clause]).values())
            if scoped_codes and code not in scoped_codes:
                code = ""
        if task.daily:
            scoped = (await asyncio.to_thread(_symbols, [task.source_clause or user_clause])) if len(tasks) > 1 else current_symbols
            code = _analysis_stock_code(task.stock or "", scoped or symbols, user_clause) or ""
            if len(tasks) > 1 and not scoped and not (clarification_id or task.resume_id):
                code = ""
        if task.kind in {"quote", "kline"} and stock_key:
            scope = symbol_key(user_clause)
            for index_code, name in INDEX_CODES:
                if stock_key in {index_code, symbol_key(name)} and (
                    index_code in scope or re.search(rf"{re.escape(name)}(?!\s*(?:的\s*)?(?:ETF|基金))", scope)
                ):
                    code = index_code
                    break
        parent = task.depends_on[0] if task.depends_on else None
        if parent:
            quote = await futures[parent - 1]
            if quote["status"] == "waiting_clarification":
                observe.record("condition.waiting_clarification", data={
                    "source_task_id": parent, "source_span_id": task_spans.get(parent),
                })
                return done("waiting_clarification", "待补充条件报价的股票后继续。", parent=parent)
            quote = await condition_quote(quote)
            evaluation_date = now_beijing().date()
            unmet = _condition(task, quote, evaluation_date=evaluation_date)
            observe.record("condition.evaluated", quote, label="actual_quote_for_condition", data={
                "source_task_id": parent, "source_span_id": task_spans.get(parent),
                "rule": "positive_change_pct.v1", "scope": task.if_up, "evaluation_date": evaluation_date,
                "result": unmet[0] if unmet else "satisfied", "reason": unmet[2] if unmet else None,
            })
            if unmet:
                status, text, reason_code = unmet
                return done(status, text, reason_code=reason_code, depends_on=parent)
            if not task.stock:
                code = quote["code"]

        if task.kind == "plan" and task_id != first_plan:
            return done("failed", "每轮只能生成一份交易计划，请单独发起此项。")
        if not code and (task.kind in {"quote", "kline", "bar_math", "daily_bars", "news", "disclosure", "report_index"}
                         or (task.report_evidence == "content" and not task.all_reports)
                         or (task.kind == "plan_read" and not task.all_plans)
                         or ((task.kind == "plan" or task.kind in _PRIVATE_KINDS) and task.stock)):
            return done("waiting_clarification", "请补充明确的股票代码或名称。")
        if task.kind == "disclosure" and code in dict(INDEX_CODES):
            return done("unsupported", "指数没有上市公司公告。", reason_code="unsupported_instrument")
        if code and task.kind in {"quote", "kline", "disclosure"} and code not in dict(INDEX_CODES):
            return await query_indicators([code])
        if code and task.daily:
            from client.services.market_aggregate import is_etf

            if not code.endswith((".SH", ".SZ")) or code in dict(INDEX_CODES) or is_etf(code):
                return done("unsupported", "此项指定日计算使用沪深个股日线。", reason_code="unsupported_instrument")
            arguments, windows = daily_arguments(code, task.daily, local_only=local_only)
            raw = await read_with_progress(INDICATOR_TOOL, arguments)
            if raw.get("error"):
                return done("failed", raw["error"], reason_code=raw.get("reason_code") or "tool_error")
            rows = raw.get("results") or []
            missing_reads = {item.trade_date for item in task.daily if item.operation == "read"
                             and not any(r.get("requested_trade_date") == item.trade_date and r.get("status") == "ok" for r in rows)}
            closed = set()
            for day in sorted(missing_reads):
                calendar = await read_with_progress("query_trading_day", {"operation": "is_open", "date": day})
                if calendar.get("status") == "ok" and calendar.get("is_open") is False:
                    closed.add(day)
            status, body, deliveries = daily_delivery(code, task.daily, windows, rows, closed)
            observe.record("daily.delivered", deliveries, label="daily_deliverables", data={"task_id": task_id, "status": status})
            return done(status, body, code=code, _subjects=[code], data={"deliveries": deliveries})
        if code and task.bar_math:
            query = task.bar_math
            args = {"requests": [{"symbols": [code], "metrics": list(dict.fromkeys((query.left, query.right))),
                                  "time": {"mode": "on_date", "date": query.trade_date}, "price_basis": "raw"}]}
            if local_only:
                args["local_only"] = True
            raw = await read_with_progress(INDICATOR_TOOL, args)
            rows = [r for r in raw.get("results", []) if r.get("status") == "ok" and r["symbol"] == code
                    and r.get("trade_date") == query.trade_date]
            data = {"code": code, "trade_date": query.trade_date,
                    "source": rows[0]["source"] if rows else None, **{r["metric"]: str(r["value"]) for r in rows}}
            text, reason = _render_bar_math(query, data, code)
            return done("no_data" if reason else "completed", text, data=data, reason_code=reason)
        if task.kind == "plan":
            if not can_confirm_plan:
                return done("failed", "交易计划请在 Web 对话生成，并通过确认卡保存。")
            if code:
                emit("plan_start", code=code)
            try:
                card = await asyncio.to_thread(
                    prepare_plan_confirmation, code or None, session_id, task_id=task_id,
                    before_publish=before_plan_publish,
                )
            except observe.EvidenceError:
                raise
            except PlanStockRequired as e:
                return done("waiting_clarification", str(e))
            except ValueError as e:
                if not code:
                    emit("plan_start", code=code)
                emit("plan_error", message=str(e))
                return done("failed", str(e))
            except Exception:
                logger.exception("生成交易计划预览失败")
                if not code:
                    emit("plan_start", code=code)
                emit("plan_error", message="生成交易计划预览失败")
                return done("failed", "生成交易计划预览失败。")
            if not code:
                emit("plan_start", code=code)
            emit("plan_preview", **card)
            return done("waiting_confirmation", f"{card['stock_code']} 的计划已生成，请在确认卡操作。")

        if task.kind == "role":
            if task_id not in allowed_roles:
                return done("failed", "本轮专业任务次数已达到上限。", reason_code="role_budget_exhausted")
            if (task.role == "charles-data" and capital_read and code and code not in dict(INDEX_CODES)
                    and not task.report_evidence and task.source_mode not in {"selected", "local_selected"}):
                return await query_indicators([code])
            if role_run is None or task.role is None:
                return done("failed", "专业分析当前不可用。")
            def role_event(event: dict[str, Any]) -> None:
                emit(event["type"], **event["data"])

            source_token = local_role_reads.set(local_only or bool(task.memory_request))
            try:
                with bind_similar_history_scope(user_clause) as similarity_scope:
                    if (task.role == "zoe-analysis" and similarity_scope == "unsupported"
                            and re.search(r"相似|类似|像.{0,12}(?:走势|形态|历史|K线|K 线)", user_clause, re.I)):
                        return done("unsupported", SIMILAR_SCOPE_UNSUPPORTED, reason_code="similar_scope_unsupported")
                    options: dict[str, Any] = {}
                    if task.report_evidence == "content":
                        options["report_stock"] = code
                    if task.memory_request and load_memory and not clarification_id:
                        options["memory_context"] = await load_memory(task.question)
                    answer = await role_run(task.role, task.question, role_event, **options)
            except observe.EvidenceError:
                raise
            except ResearchEvidenceUnavailable as exc:
                return done("no_data", str(exc), reason_code="report_evidence_unverified")
            except TimeoutError:
                if task.report_evidence == "content":
                    return done("failed", "研报核验在限定时间内未完成。", reason_code="report_response_timeout")
                return done("failed", "专业分析在限定时间内未完成。")
            except Exception:
                logger.exception("专业子任务失败: %s", task.role)
                return done("failed", "专业分析未完成。")
            finally:
                local_role_reads.reset(source_token)
            return done("completed", answer) if answer.strip() else done("failed", "专业分析没有有效输出。")

        benchmark = code in dict(INDEX_CODES) and task.kind in {"quote", "kline"}
        name = "read_benchmark_market" if benchmark else _TOOLS[task.kind]
        if missing := _missing_read_tool(name):
            return done("failed", missing["error"], reason_code=missing["reason_code"])
        kwargs: dict[str, Any] = {"code": code} if code and task.kind in _STOCK_KINDS else {}
        if task.rotation:
            try:
                kwargs = task.rotation.arguments(turn_date)
            except ValueError as exc:
                return done("no_data", str(exc), reason_code="calendar_unverified")
            focus = task.rotation.board_name
            contextual = (task.rotation.profile != "brief" or task.rotation.metric != "return" or task.rotation.direction != "up"
                          or task.rotation.known_at or (task.rotation.fund_version and not task.rotation.signal))
            if focus and contextual:
                kwargs["board_names"] = [focus]
            elif focus:
                arguments = {key: value for key, value in kwargs.items() if key not in {"signal", "fund_version"}}
                arguments["limit"] = None
                try:
                    catalog, _ = await asyncio.to_thread(turn_calls.run, "sector_rotation.resolve_board", arguments,
                                                         lambda: _read_rotation_catalog(arguments))
                except (observe.EvidenceError, TimeoutError):
                    raise
                except Exception:
                    logger.exception("板块轮动归档名称核查失败")
                    return done("failed", "无法读取板块轮动归档名称，请查看执行轨迹。",
                                reason_code="sector_rotation_catalog_unavailable")
                if catalog.get("error"):
                    return done("failed", str(catalog["error"]), reason_code=catalog.get("reason_code"))
                if catalog["status"] == "unavailable":
                    return done("no_data", _render_rotation(catalog, detail=False), reason_code=catalog.get("reason_code"))
                choices = [{"name": row["name"], "code": row["board_id"],
                            **{key: row[key] for key in ("group", "version") if key in row}} for row in catalog["rows"]
                           if focus.casefold() in row["name"].casefold()]
                exact = [row for row in choices if row["name"].casefold() == focus.casefold()]
                matches = exact or choices
                if not matches:
                    reason = catalog.get("reason")
                    gap = f" {_external_text(str(reason))}" if reason else ""
                    return done("no_data", f"{catalog['trade_date']} 的轮动快照中没有匹配「{_external_text(focus)}」的板块。{gap}",
                                reason_code="sector_rotation_board_not_found")
                snapshot = {key: catalog[key] for key in ("trade_date", "version", "slot") if catalog.get(key)}
                if len(matches) > 1:
                    selection = {"focus": focus, "choices": matches[:6], "snapshot": snapshot}
                    return done("waiting_clarification", f"「{_external_text(focus)}」对应多个板块，请选择要查看的板块。",
                                reason_code="sector_ambiguous", _sector_selection=selection)
                kwargs.update({**snapshot, "board_id": matches[0]["code"],
                               **{key: matches[0][key] for key in ("group", "version") if key in matches[0]}})
        elif task.kind == "report_index":
            kwargs.update(page_size=task.count or 10, institution_only=True)
        elif task.kind == "morning_brief":
            kwargs.update(date=task.brief_date or str(turn_date), scope="report")
        elif task.kind == "post_market_review" and task.review:
            try:
                kwargs.update(task.review.arguments(turn_started))
            except ValueError as error:
                return done("no_data", str(error), reason_code="review_invalid_query")
        elif task.kind == "news":
            kwargs["page_size"] = task.count or 10
        elif task.kind == "market" and task.market_date:
            if task.market_date > turn_date.isoformat():
                return done("no_data", f"{task.market_date} 尚未到达，无法取得大盘行情。", reason_code="future_market_date")
            kwargs["trade_date"] = task.market_date
            if (task.market_date < turn_date.isoformat() and task.market_focus in {"breadth", "indices"}
                    and task.source_mode not in {"selected", "local_selected"}
                    and not re.search(r"快照|盘中|分时|实时|QMT", user_clause, re.I)):
                kwargs["view"] = "close_archive"
        elif task.kind == "kline":
            kwargs.update(period=task.period or "1d", count=task.count or 10)
        elif task.kind == "account":
            kwargs["scope"] = "positions" if code else task.scope or "all"
        elif task.kind in _PORTFOLIO_KINDS:
            kwargs["scope"] = "summary"
        if benchmark:
            kwargs["kind"] = task.kind
        if local_only:
            scoped_arguments = local_read_arguments(name, kwargs)
            if scoped_arguments is None:
                observe.record("tool.dispatch.skipped", data={"task_id": task_id, "name": name, "reason": "source_restricted"})
                return done("no_data", restricted, reason_code="source_restricted")
            kwargs = scoped_arguments
        call_id = uuid4().hex
        emit("tool_start", tool=name, kwargs=kwargs, call_id=call_id)
        started_at, started = time(), monotonic()
        raw: Any = None
        data: Any = None
        text = ""
        conclusion = ""
        failure_reason = ""
        exception_occurred = False
        error_kind = None
        reused = False
        tool_receipt = observe.ToolCallReceipt()
        try:
            actual_arguments = {"query": web_query} if task.kind == "web" else kwargs
            raw, reused = await _call_turn_tool(
                turn_calls, name, actual_arguments, tool_receipt,
                on_retry=lambda reason: emit("tool_retry", tool=name, call_id=call_id, reason_code=reason),
            )
            if task.kind == "web":
                raw = _web_result(raw)
            if not isinstance(raw, dict):
                raise ValueError("工具未返回结构化结果")
            failure_reason = str(raw.get("error") or "")
            if failure_reason:
                reported_reason = raw.get("reason_code") or raw.get("error_code")
                error_kind = (reported_reason if isinstance(reported_reason, str)
                              and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reported_reason) else "tool_error")
            data = raw.get("data")
            if task.kind == "plan_read":
                if not failure_reason:
                    if "data" not in raw:
                        raise ValueError("交易计划工具结果缺少 data")
                    text = _render_plans(data, code)
            elif task.kind == "report_index":
                if not failure_reason:
                    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                        raise ValueError("研报索引结果不是记录数组")
                    data = {"items": data, "total": raw.get("total")}
                    text = _render_report_index(data, code)
            else:
                if data is None:
                    data = {}
                if not isinstance(data, dict):
                    raise ValueError("工具 data 字段不是对象")
                if task.kind in _ACTIVITY_KINDS and not failure_reason:
                    _activity_source(data)
                    if any(not isinstance(row, dict) or not isinstance(row.get("stock_code"), str)
                           or not row["stock_code"] for row in data["rows"]):
                        raise ValueError("交易记录的标的字段无效")
                    if code:
                        data = {**data, "rows": [row for row in data["rows"]
                                                if normalize_stock_code(row["stock_code"]) == code]}
                if task.rotation and not failure_reason:
                    text = _render_rotation(data, detail=bool(kwargs.get("board_id")))
                elif task.kind == "morning_brief" and not failure_reason:
                    from client.services.report_brief import render_report_brief

                    if data.get("trade_date") != kwargs["date"] or not isinstance(data.get("rotation"), dict):
                        raise ValueError("晨报归档与所选报表日期不一致或缺少轮动状态")
                    text = render_report_brief(data, limit_per_stage=task.count, evidence_links=True)
                elif task.kind == "post_market_review" and not failure_reason:
                    if kwargs.get("trade_date") and data.get("trade_date") != kwargs["trade_date"]:
                        raise ValueError("复盘响应日期和所选交易日不一致")
                    text = _render_post_market_review(data)
                elif task.kind == "market" and not failure_reason:
                    overview = market_overview_for_agent(data.get("overview") or {})
                    data = {**data, "overview": overview}
                    snapshot = overview.get("dated") or overview
                    if task.market_date and (snapshot.get("date_basis") == "snapshot_saved"
                                             or snapshot.get("as_of") != task.market_date):
                        error_kind = "market_date_unverified"
                        failure_reason = f"无法核实 {task.market_date} 的大盘行情，返回资料缺少匹配的交易日。"
                    elif task.market_focus != "indices" and overview.get("sample_warning"):
                        error_kind = "market_breadth_unavailable"
                        text = market_details(data, focus=task.market_focus, question=user_clause)
                    elif task.market_focus == "breadth" and not stock_breadth_counts(snapshot.get("breadth") or {}):
                        error_kind = "market_breadth_unavailable"
                        text = f"{task.market_date or '当日'} 的涨跌家数不完整，无法核对占比。"
                    else:
                        text = market_details(data, focus=task.market_focus, question=user_clause)
                elif not failure_reason or task.kind not in _ACTIVITY_KINDS | _PORTFOLIO_KINDS | {"market"}:
                    text = _render(task.kind, data, code, question=user_clause)
            if text and not failure_reason and not task.detail_only and not (task.kind == "market" and (task.market_focus or error_kind)):
                conclusion = fact_summary(task.kind, data, code, question=user_clause)
        except observe.EvidenceError:
            raise
        except Exception as exc:
            exception_occurred = True
            error_kind, failure_reason = _tool_exception(exc)
            if type(exc) is ValueError and str(exc) in {
                "工具未返回结构化结果", "工具 data 字段不是对象", "交易计划工具结果缺少 data",
                "单股交易计划不是对象", "生效计划列表不是数组", "交易计划返回的标的不符",
                "组合快照缺少完整持仓或读取时间", "组合快照的持仓记录无效",
                "交易记录缺少可核验的来源、日期或数据", "交易记录的标的字段无效",
            }:
                failure_reason = str(exc)
            logger.exception("对话工具失败: %s", name)
        duration_ms = round((monotonic() - started) * 1000, 2)
        status = ("failed" if failure_reason else "completed" if text else
                  "unsupported" if task.kind == "disclosure" and isinstance(data, dict)
                  and data.get("disclosure_status") == "unsupported" else "no_data")
        if (task.bar_math or task.kind == "market") and not failure_reason and error_kind:
            status = "no_data"
            if error_kind == "market_breadth_unavailable" and task.market_focus != "breadth" and snapshot.get("indices"):
                status = "partial"
        if task.rotation and not failure_reason:
            status = {"partial": "partial", "unavailable": "no_data"}.get(data["status"], status)
            error_kind = data.get("reason_code")
        if task.kind == "morning_brief" and not failure_reason:
            if data["status"] == "unavailable" and data["rotation"]["status"] == "unavailable":
                status = "no_data"
            elif data["status"] != "available" or data["rotation"]["status"] != "ready":
                status = "partial"
        if task.kind == "post_market_review" and not failure_reason:
            status = {"waiting": "partial", "unavailable": "no_data"}.get(data["status"], status)
        freshness = raw.get("freshness") if isinstance(raw, dict) else None
        if isinstance(freshness, dict) and not failure_reason and status != "unsupported":
            from client.tools.query_freshness import freshness_note
            # 正常时效态不把来源或时效套话写进正文；证据随工具证据进入本轮过程。
            danger = freshness.get("status") in {"stale", "unverified", "partial"}
            note = freshness_note(freshness) if danger else str(freshness.get("price_note") or "")
            if danger:
                if note and conclusion:
                    limit = freshness_note({**freshness, "next_action": ""})
                    conclusion = limit + conclusion
                    if freshness.get("next_action"):
                        text = f"{freshness['next_action']}\n\n{text}"
                elif note and text:
                    text = f"{note}\n\n{text}"
                elif note:
                    text = missing_price_summary(task.kind, code) + note
            elif note and text:
                text = f"{note}\n\n{text}"
            if danger and not (
                status == "no_data" and (error_kind == "market_breadth_unavailable"
                                         or isinstance(data, dict) and data.get("status") == "unavailable")
            ):
                status = "partial"
        if conclusion:
            text = f"{conclusion}\n\n{text}"
        observe.record("tool.normalized", {"data": data, "text": text, "failure_reason": failure_reason},
                       label="host_tool_consumption", data={"tool": name, "status": status, "reused": reused})
        evidence = _tool_evidence(task.kind, data, status)
        if freshness:
            evidence["freshness"] = freshness
            evidence["freshness_status"] = freshness.get("status")
            if isinstance(freshness.get("as_of"), str):
                evidence["freshness_as_of"] = freshness["as_of"]
        if reused:
            evidence["reused"] = True
        stored_result = evidence if task.kind == "web" or task.kind in _ACCOUNT_KINDS else raw
        if task.kind == "plan_read" and isinstance(raw, dict):
            evidence["plan_status"] = raw.get("plan_status")
            evidence["expires_at"] = raw.get("expires_at") or (data.get("expires_at") if isinstance(data, dict) else None)
            if status == "completed" and isinstance(data, dict):
                evidence["plan_version_id"] = data.get("plan_version_id")
            # 旧评测按单股版本、空结果和错误码核对，不把计划正文复制进指标表。
            stored_result = dict(evidence)
            if failure_reason:
                stored_result["error_code"] = error_kind
            elif isinstance(data, list):
                stored_result["items_count"] = len(data)
            else:
                stored_result["data"] = ({key: data.get(key) for key in ("stock_code", "plan_version_id")}
                                         if isinstance(data, dict) else None)
        await asyncio.to_thread(record_host_tool, name, task_id=task_id, started_at=started_at,
                                duration_ms=duration_ms, success=not failure_reason,
                                result=stored_result,
                                failure_reason=failure_reason, arguments=kwargs,
                                evidence=evidence, error_kind=error_kind, evidence_span_id=tool_receipt.span_id,
                                 executed=not reused and (observe.current_run() is None or tool_receipt.span_id is not None))
        if (benchmark and task.kind == "kline" and isinstance(raw, dict) and not exception_occurred and not local_only
                and task.source_mode != "selected" and not _LIMITED_MARKET_SOURCE.search(user_clause)
                and not requested_cutoff(user_clause, turn_date)
                and not re.search(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}", user_clause)
                and (days := daily_close_supplement_window(
                    raw, code, period=kwargs["period"], count=kwargs["count"], now=turn_started))):
            emit("tool_result", tool=name, ok=not failure_reason, kwargs=kwargs, call_id=call_id,
                 duration_ms=duration_ms, reason_code=error_kind, public_summary=market_tool_progress(name, raw),
                 freshness_status=(freshness or {}).get("status"), reused=reused,
                 **({"data_source": evidence["data_source"]} if evidence.get("data_source") else {}),
                 **({"freshness_as_of": freshness["as_of"]} if isinstance((freshness or {}).get("as_of"), str) else {}))
            recovered, gap = await read_daily_close_supplement(code, days, read_with_progress)
            if recovered is None:
                return done("partial" if text and not failure_reason else "no_data", "\n\n".join(filter(None, (gap, text))),
                            reason_code="index_close_unavailable" if code in dict(INDEX_CODES) else "stock_close_unavailable")
            source = recovered["data"]
            note = f"收盘数据截至 {days[-1]}。"
            closes = ["| 交易日 | 收盘（点） |", "|---|---:|",
                      *(f"| {day} | {close:.15g} |" for day, close in zip(source["dates"], source["close"], strict=True))]
            text = note + "\n\n" + "\n".join(closes)
            return done("completed", text, data=source, code=code)
        if failure_reason:
            summary = "数据查询失败" if exception_occurred and error_kind != "upstream_timeout" else failure_reason
            emit("tool_result", tool=name, ok=False, summary=summary, kwargs=kwargs, call_id=call_id,
                 duration_ms=duration_ms, reason_code=error_kind, **({"reused": True} if reused else {}))
            return done("failed", summary + ("\n\n" + text if text else ""), reason_code=error_kind,
                        **({"depends_on": parent} if parent else {}))
        if not text:
            summary = (f"未查到当日{'委托' if task.kind == 'order_read' else '成交'}。{_activity_source(data)}"
                       if task.kind in _ACTIVITY_KINDS else str(raw.get("note") or "当前没有生效中的交易计划。")
                       if task.kind == "plan_read" else f"{code} 本次查询未找到已收录新闻。"
                       if task.kind == "news" else
                       f"{code} 本次查询未找到研报索引记录。" if task.kind == "report_index" else
                       f"{code} 近 30 个自然日未查到巨潮资讯公司公告索引。"
                       if task.kind == "disclosure" and status == "no_data" else
                       "该标的类型未接入公司公告查询。" if status == "unsupported" else
                       missing_price_summary(task.kind, code) or "没有可展示的数据。")
            emit("tool_result", tool=name, ok=True, summary=summary, kwargs=kwargs, duration_ms=duration_ms,
                 call_id=call_id, result_status=status, **({"reused": True} if reused else {}))
            return done(status, summary, **({"depends_on": parent} if parent else {}))
        summary = f"已返回 {data['items_count']} 个候选链接" if task.kind == "web" else text[:200]
        emit("tool_result", tool=name, ok=True, summary=summary, kwargs=kwargs, duration_ms=duration_ms,
             call_id=call_id, result_status=status, public_summary=market_tool_progress(name, raw),
             freshness_status=(freshness or {}).get("status"),
             **({"data_source": evidence["data_source"]} if evidence.get("data_source") else {}),
             **({"breadth_basis": evidence["breadth_basis"]} if evidence.get("breadth_basis") else {}),
             **({"freshness_as_of": freshness["as_of"]} if isinstance((freshness or {}).get("as_of"), str) else {}),
             **({"reused": True} if reused else {}),
             **({"reason_code": error_kind} if (task.rotation or task.bar_math) and error_kind else {}))
        if task.kind == "news" and task.explain:
            if parent:
                as_of = quote["data"].get("as_of")
                if as_of:
                    text += f"\n\n本轮用于判断查询条件的行情时间：{as_of}。"
            text += "\n\n这些条目可用于核对事件与行情的时间顺序。当前仅取得报道索引，不能确认新闻与价格变动的因果关系。"
        news_dates = Counter(day for day, _ in dated_news(data.get("items") or [])) if task.kind == "news" else {}
        return done(status, text, data=data, code=code, **({"_summary": conclusion} if conclusion else {}),
                    **({"_publication_dates": "、".join(f"{day}（{n} 条）" for day, n in news_dates.items())} if news_dates else {}),
                    **({"depends_on": parent} if parent else {}),
                    **({"freshness": freshness} if freshness else {}),
                    **({"reason_code": error_kind} if (task.rotation or task.bar_math) and error_kind else {}))

    async def traced_task(task_id: int, task: Task) -> dict[str, Any]:
        with observe.span("subtask", task.kind, inputs=task.model_dump(), label="actual_subtask", task_id=task_id) as node:
            if node is not None:
                task_spans[task_id] = node.span_id
            limits = getattr(observe.current_run(), "chat_limits", None)
            try:
                async with asyncio.timeout(max(0, limits.deadline - monotonic()) if limits else None):
                    with limits.analysis_task(task_id) if limits and task.kind == "analysis" else nullcontext():
                        result = await execute(task_id, task)
            except observe.EvidenceError:
                raise
            except TimeoutError:
                result = {"task_id": task_id, "kind": task.kind, "question": task.question, "status": "partial",
                          "text": "本项已到本轮截止时间。", "reason_code": "turn_deadline"}
            except ChatLimitError as exc:
                result = {"task_id": task_id, "kind": task.kind, "question": task.question, "status": "partial",
                          "text": str(exc), "reason_code": "budget_denied"}
            except Exception as exc:
                logger.exception("对话子项执行失败：%s", task.kind)
                observe.record("subtask.failed", data={"task_id": task_id, "error_kind": type(exc).__name__})
                result = {"task_id": task_id, "kind": task.kind, "question": task.question, "status": "failed",
                          "text": f"{_LABEL[task.kind]}未完成，请查看本项执行记录。", "reason_code": "subtask_failed"}
            if result["status"] == "waiting_clarification" and (task.kind == "clarify" or result.get("_sector_selection")):
                result["text"] = _clarification_content(task.model_dump(), result["text"], result.get("_sector_selection"))["question"]
            if node is not None:
                node.finish({k: v for k, v in result.items() if k != "_indicator_rows"}, label="subtask_outcome",
                            status="failed" if result["status"] == "failed" else "succeeded",
                            data={"outcome": result["status"], "reason": result.get("reason_code")})
            return result

    token = current_turn_calls.set(turn_calls)
    try:
        for index, task in enumerate(tasks, 1):
            futures.append(asyncio.create_task(traced_task(index, task)))
        outcomes = await asyncio.gather(*futures)
    except (observe.EvidenceError, asyncio.CancelledError):
        for task_future in futures:
            task_future.cancel()
        await asyncio.gather(*futures, return_exceptions=True)
        raise
    finally:
        current_turn_calls.reset(token)
    record_chat_outcomes(outcomes)
    resumed_clarifications: list[dict[str, Any]] = []
    for entry in pending:
        if entry["id"] in consumed:
            link = {"clarification_id": entry["id"], "task_id": entry["task_id"],
                    "origin_trace_id": entry["origin_trace_id"]}
            record_clarification("resumed", **link)
            observe.record("clarification.resumed", data={**link, "logical_routing_requests": model_steps})
            resumed_clarifications.append(link)
    remaining = [entry for entry in pending if entry["id"] not in consumed]
    if graph is None and any(task.use_result for task in tasks) and any(
        row["status"] == "waiting_clarification" for row in outcomes
    ):
        graph = {"id": uuid4().hex, "nodes": [task.model_dump() for task in tasks], "outputs": {}}
        restored = {index: index for index in range(1, len(tasks) + 1)}
    if graph is not None:
        for original, here in restored.items():
            item = outcomes[here - 1]
            if item["status"] != "waiting_clarification":
                graph["outputs"][str(original)] = {"symbols": _result_symbols(item), "private": bool(item.get("_private"))}
        remaining = [{**row, "graph": graph} if (row.get("graph") or {}).get("id") == graph["id"] else row
                     for row in remaining]
    for task, outcome in zip(tasks, outcomes):
        if (outcome["status"] != "waiting_clarification" or outcome.get("parent")
                or task.resume_id):
            continue
        task_id = outcome["task_id"]
        original_scope = source_request if len(tasks) == 1 else task.source_clause or task.question
        if task.kind in {"analysis", "market_indicator", "operating_indicator", "stock_selection", "company_event", "etf_holdings",
                         "stock_unlock_reduction", "company_ir"} and not (
            outcome.get("_sector_selection") or outcome.get("_company_event_selection") or outcome.get("_etf_selection")
            or outcome.get("_stock_unlock_selection") or outcome.get("_company_ir_selection")
        ):
            task = Task(kind="clarify", question=task.question, clarification=outcome["text"])
        if task.kind == "stock_move" and outcome.get("reason_code") != "stock_move_symbol_required":
            task = Task(kind="clarify", question=task.question, clarification=outcome["text"], clarification_input="date")
        entry = ask_clarification(task, outcome, [] if graph else [
            child.model_dump() for child, result in zip(tasks, outcomes) if result.get("parent") == task_id
        ], source_request=original_scope if task.kind == "clarify" else None)
        if graph:
            entry.update(graph=graph, graph_task=next((source for source, here in restored.items() if here == task_id), task_id))
        remaining.append(entry)

    # 先呈现已经取得的结果，原任务顺序继续用于续接和回溯。
    displayed = sorted(outcomes, key=lambda item: item["status"] in {"no_data", "failed", "waiting_clarification"})
    text = _visible_reply(displayed, analysis_message)
    history_redacted = {"analysis", "news", "disclosure", "web", "stock_move", "company_event", "etf_holdings",
                        "stock_unlock_reduction", "company_ir"} | _ACCOUNT_KINDS
    private_tasks = {index for index, task in enumerate(tasks, 1) if task.memory_request}
    routing_text = ("\n".join(
        f"{_LABEL[item['kind']]} · {item['status']}" if item["kind"] in _ACCOUNT_KINDS or item["task_id"] in private_tasks else
        f"{_LABEL[item['kind']]} · {item['question']} · {item['status']}"
        + (f" · 已列报道发布日期 {item['_publication_dates']}" if item.get("_publication_dates") else "")
        if item["kind"] in history_redacted else item["text"] for item in outcomes
    ) if private_tasks or any(item["kind"] in history_redacted for item in outcomes) else text)
    observe.record("chat.subtasks_delivered", {"visible_text": text, "routing_history_text": routing_text},
                   label="host_reply_before_sse", data={"subtasks": len(outcomes)})
    refs = [{"id": uuid4().hex, "question": item["question"], "symbols": codes, "private": bool(item.get("_private")),
             "window": item.get("_window"),
             "trace_id": (current_trace() or {}).get("trace_id", ""),
             **({"selection_date": item["_selection_date"], "selection_task_id": item["task_id"]}
                if "_selection_date" in item else {})} for item in outcomes
            if item["kind"] in {"quote", "kline", "analysis", "stock_selection", "stock_move"} and (codes := _result_symbols(item))]
    refs.extend({"id": uuid4().hex, "question": item["question"], "symbols": [scope["symbol"]], "private": False,
                 "trace_id": (current_trace() or {}).get("trace_id", ""), "company_event": scope}
                for item in outcomes if (scope := item.get("_company_event")))
    refs.extend({"id": uuid4().hex, "question": item["question"], "symbols": scope["symbols"], "private": False,
                 "trace_id": (current_trace() or {}).get("trace_id", ""), "etf_holdings": scope}
                for item in outcomes if (scope := item.get("_etf_holdings")))
    refs.extend({"id": uuid4().hex, "question": item["question"], "symbols": [scope["symbol"]], "private": False,
                 "trace_id": (current_trace() or {}).get("trace_id", ""), "stock_unlock_reduction": scope}
                for item in outcomes if (scope := item.get("_stock_unlock_reduction")))
    refs.extend({"id": uuid4().hex, "question": item["question"], "symbols": [scope["symbol"]], "private": False,
                 "trace_id": (current_trace() or {}).get("trace_id", ""), "company_ir": scope}
                for item in outcomes if (scope := item.get("_company_ir")))
    chart = next((item["_chart"] for item in displayed if item.get("_chart")), None)
    summaries = [{"任务": item["task_id"], "要点": item["_analysis_summary"]}
                 for item in displayed if item.get("_analysis_summary")]
    return {"final_text": text, "routing_text": routing_text, "analysis_summary": summaries, "outcomes": [
        {key: value for key, value in item.items() if key != "data" and not key.startswith("_")} for item in outcomes
    ], "presentation": _answer_presentation(displayed, text), **({"chart": chart} if chart else {}),
        "references": refs, "pending": remaining,
        "resumed_clarifications": resumed_clarifications,
        "model_steps": model_steps + synthesis_steps + sum((item["kind"] == "role" and item["task_id"] in allowed_roles)
                               or (item["kind"] == "plan" and item["status"] == "waiting_confirmation")
                               for item in outcomes)}
