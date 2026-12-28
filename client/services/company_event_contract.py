"""Spec 131 的事项查询参数、取证文档与目录覆盖契约。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.market_disclosure_sources import Disclosure
from client.services.market_quote_time import BEIJING

TOOL = "query_company_event_progress"
EventType = Literal["buyback", "cash_dividend"]
EventField = Literal[
    "planned_amount_min", "planned_amount_max", "price_cap", "buyback_deadline", "purpose",
    "purchased_shares", "paid_amount", "share_ratio_pct", "transaction_fee_basis", "progress_through",
    "price_min", "price_max", "disposal_status", "dividend_per_10_shares", "dividend_per_share",
    "dividend_tax_basis", "eligible_shares", "dividend_total", "record_date", "ex_date", "payable_date",
]
EVENT_FIELD_NAMES = {
    "planned_amount_min": "最低计划金额", "planned_amount_max": "最高计划金额",
    "price_cap": "回购价格上限", "buyback_deadline": "回购期限", "purpose": "回购用途",
    "purchased_shares": "累计回购股数", "paid_amount": "累计支付金额",
    "share_ratio_pct": "回购占总股本比例", "transaction_fee_basis": "交易费用口径",
    "progress_through": "回购统计截止日", "price_min": "实际最低成交价", "price_max": "实际最高成交价",
    "disposal_status": "股份处理进展", "dividend_per_10_shares": "每 10 股税前派息",
    "dividend_per_share": "每股税前派息", "dividend_tax_basis": "派息税费口径",
    "eligible_shares": "参与派息股数", "dividend_total": "现金分红总额",
    "record_date": "股权登记日", "ex_date": "除权除息日", "payable_date": "现金红利发放日",
}
_DIVIDEND_FIELDS = {
    "dividend_per_10_shares", "dividend_per_share", "dividend_tax_basis", "eligible_shares",
    "dividend_total", "record_date", "ex_date", "payable_date",
}
EVENT_FIELDS = {"buyback": set(EVENT_FIELD_NAMES) - _DIVIDEND_FIELDS, "cash_dividend": _DIVIDEND_FIELDS}
STAGE_NAMES = {
    "plan_announced": "方案已披露", "authorized": "已审议待实施",
    "in_progress": "实施中", "completed": "实施完成", "terminated": "已终止",
    "implementation_announced": "已公告实施安排", "distributed": "已确认派发",
}


@dataclass(frozen=True)
class EventDocument:
    """保存同版正式公告原文、实际读到的来源及观测时刻。"""

    article: Disclosure
    pages: tuple[str, ...]
    document_hash: str
    read_at: datetime
    verification: str = "official"


@dataclass(frozen=True)
class EventRead:
    """记录本轮可用的正式正文及各公告源的覆盖和尝试。"""

    documents: tuple[EventDocument, ...]
    coverage: tuple[dict[str, Any], ...]
    attempts: tuple[dict[str, Any], ...]
    complete: bool


class EventSelector(BaseModel):
    """锁定用户点名的一批事项或用户指定的选择规则。"""

    model_config = ConfigDict(extra="forbid")
    event_ref: str | None = Field(default=None, min_length=1, max_length=180, description="本会话工具已确认的批次标识")
    announcement_id: str | None = Field(default=None, min_length=1, max_length=80,
                                       description="用户点明的公告标识或发行人的正式公告编号")
    first_disclosed_on: date | None = Field(default=None, description="回购方案首次披露日期 YYYY-MM-DD")
    period: str | None = Field(default=None, min_length=1, max_length=32, description="分红期间，例如 2026H1 或 2025FY")
    recency: Literal["latest_round", "latest_disclosure", "active"] | None = Field(
        default=None, description="用户明确要最新一轮、最近公告或当前实施中的事项")


class CompanyEventInput(BaseModel):
    """已核实沪深 A 股的一项回购或现金分红查询。"""

    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[0-9]{6}\.(SH|SZ)$", description="已核实沪深 A 股代码")
    event_type: EventType = Field(description="事项类型，集中竞价回购或现金分红")
    selector: EventSelector | None = Field(default=None, description="以已核实批次、公告编号或指定期间定位事项")
    known_at: str | None = Field(default=None, description="可见截止，YYYY-MM-DD 或带时区的 ISO 8601 时间")
    fields: list[EventField] | None = Field(default=None, min_length=1, description="用户明确点名的金额、股数、日期等字段")
    activity_month: str | None = Field(default=None, pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$",
                                       description="只查指定回购自然月，YYYY-MM")
    local_only: bool = Field(default=False, description="限定仅使用本机已有证据")

    @field_validator("known_at")
    @classmethod
    def valid_cutoff(cls, value: str | None) -> str | None:
        """历史精确时点必须带时区，日期写为完整年月日。"""
        if value is not None:
            if len(value) == 10:
                date.fromisoformat(value)
            elif datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError("精确截止须带时区")
        return value

    @model_validator(mode="after")
    def valid_fields(self) -> CompanyEventInput:
        """核对字段属于指定的事项类型。"""
        if self.activity_month and self.event_type != "buyback":
            raise ValueError("单月执行情况仅用于查询回购")
        if self.fields and not set(self.fields) <= EVENT_FIELDS[self.event_type]:
            raise ValueError("所问字段与事项类型不匹配")
        return self

    def cutoff(self, now: datetime) -> datetime:
        """按北京时间计算可见截止，日期按日终且不晚于当前。"""
        if self.known_at is None:
            return now
        if len(self.known_at) == 10:
            requested = datetime.combine(date.fromisoformat(self.known_at), time.max, BEIJING)
        else:
            requested = datetime.fromisoformat(self.known_at).astimezone(BEIJING)
        return min(requested, now)
