"""Spec 134 机构调研的只读查询条件。"""
from __future__ import annotations

import calendar
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.market_quote_time import BEIJING
from client.services.tdx_file_parser import is_a_share

TOOL = "query_company_ir_activity"
IrView = Literal["list", "detail", "topic", "compare"]
IrType = Literal["research", "site_visit", "earnings_meeting", "roadshow", "call", "online_reception", "other"]
IrField = Literal["schedule", "hosts", "participants", "qas", "opening", "quote"]
IrRecency = Literal["latest", "previous"]

IR_TYPE_NAMES: dict[IrType, str] = {
    "research": "特定对象调研",
    "site_visit": "现场参观",
    "earnings_meeting": "业绩说明会",
    "roadshow": "路演",
    "call": "电话会议",
    "online_reception": "网上集体接待",
    "other": "其他活动",
}


class IrWindow(BaseModel):
    """用户指明的活动日或公开日区间。"""

    model_config = ConfigDict(extra="forbid")
    axis: Literal["activity_date", "published_on"] = "activity_date"
    start: date
    end: date

    @model_validator(mode="after")
    def _ordered(self) -> IrWindow:
        if self.start > self.end:
            raise ValueError("活动查询的开始日不能晚于结束日")
        return self


class IrActivityRef(BaseModel):
    """用活动编号或用户确实给出的日期条件定位一场活动。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    activity_id: str | None = Field(default=None, min_length=1, max_length=220)
    on: date | None = None
    month: str | None = Field(default=None, pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    event_type: IrType | None = None

    @model_validator(mode="after")
    def _valid_reference(self) -> IrActivityRef:
        if not any((self.activity_id, self.on, self.month, self.event_type)):
            raise ValueError("场次引用需要活动编号、日期或形式")
        if self.month:
            date.fromisoformat(f"{self.month}-01")
            if self.on and self.on.strftime("%Y-%m") != self.month:
                raise ValueError("活动日期和月份不一致")
        return self

    def days(self) -> tuple[date, date] | None:
        """日期筛选作用于实际活动日期，月查询包含整月。"""
        if self.on:
            return self.on, self.on
        if self.month:
            start = date.fromisoformat(f"{self.month}-01")
            return start, start.replace(day=calendar.monthrange(start.year, start.month)[1])
        return None


class CompanyIrInput(BaseModel):
    """已确认的沪深 A 股、历史证据截止和机构调研所问字段。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(pattern=r"^[0-9]{6}\.(SH|SZ)$", description="已确认的沪深 A 股代码")
    view: IrView = Field(description="活动清单、详情、主题问答或两场对比")
    known_at: str | None = Field(default=None, description="北京时间日期或带时区的公开截止")
    window: IrWindow | None = Field(default=None, description="指定活动日或公开日的闭区间")
    event_types: list[IrType] | None = Field(default=None, min_length=1, max_length=7, description="所问活动形式")
    activity_refs: list[IrActivityRef] | None = Field(default=None, min_length=1, max_length=2,
                                                    description="用户指认的活动编号、日期或形式")
    topic: str | None = Field(default=None, min_length=1, max_length=180, description="所问事项、产品或问答主题")
    institution: str | None = Field(default=None, min_length=1, max_length=120, description="所查参与机构原名或简称")
    fields: list[IrField] | None = Field(default=None, min_length=1, max_length=6, description="所问时间、名单、问答或短引文")
    recency: IrRecency | None = Field(default=None, description="所指当时最近场次或参照场的上一次")
    local_only: bool = Field(default=False, description="只查截止前已留存的本机证据")

    @field_validator("known_at")
    @classmethod
    def _timestamp(cls, value: str | None) -> str | None:
        if value is not None:
            if len(value) == 10:
                date.fromisoformat(value)
            elif datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError("精确公开截止需要时区")
        return value

    @model_validator(mode="after")
    def _validate_scope(self) -> CompanyIrInput:
        code, market = self.symbol.split(".")
        if not is_a_share(code, market.lower()):
            raise ValueError("首版只查询沪深 A 股")
        if len(self.activity_refs or ()) == 2 and self.view != "compare":
            raise ValueError("两个场次用于对比查询")
        return self

    def cutoff(self, now: datetime) -> datetime:
        """将日期查询解释为北京时间整日，并按本轮时点封顶。"""
        if self.known_at is None:
            return now
        if len(self.known_at) == 10:
            requested = datetime.combine(date.fromisoformat(self.known_at), time.max, BEIJING)
        else:
            requested = datetime.fromisoformat(self.known_at).astimezone(BEIJING)
        return min(now, requested)
