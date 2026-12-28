"""ETF 对比工具的只读查询契约。"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.market_quote_time import BEIJING

TOOL = "query_etf_holdings_comparison"
ETF_CODE = r"(?:5[0-9]{5}\.SH|15[0-9]{4}\.SZ)"
EtfField = Literal["product", "holdings", "scale", "fees", "overlap", "industries"]
EtfReportType = Literal["quarter", "semiannual", "annual"]
EtfSelection = Literal["common", "individual_latest"]


class EtfHoldingsInput(BaseModel):
    """限制为一只场内 ETF 或两只不同的场内 ETF，并保留用户所给的金额精度。"""

    model_config = ConfigDict(extra="forbid")
    symbols: list[str] = Field(min_length=1, max_length=2, description="一个或两个已核实的沪深 ETF 代码")
    fields: list[EtfField] | None = Field(default=None, min_length=1, description="只查用户所问字段")
    known_at: str | None = Field(default=None, description="公开截止日期，或带时区的 ISO 8601 时间")
    report_end: date | None = Field(default=None, description="用户指定的报告期末")
    report_selection: EtfSelection = Field(default="common", description="比较同一报告期，或分别看各自最新报告")
    report_type: EtfReportType | None = Field(default=None, description="可选报告种类：季度、中期、年报")
    amounts: dict[str, str] | None = Field(default=None, description="以 ETF 代码为键的人民币十进制金额")
    local_only: bool = Field(default=False, description="限定仅使用实际归档的本机证据")
    report_refs: dict[str, str] | None = Field(default=None, description="宿主续接时记录的报告正文摘要")

    @field_validator("known_at")
    @classmethod
    def valid_cutoff(cls, value: str | None) -> str | None:
        """区分北京时间日期与带时区的精确时刻。"""
        if value is not None:
            if len(value) == 10:
                date.fromisoformat(value)
            elif datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError("精确截止须带时区")
        return value

    @model_validator(mode="after")
    def valid_scope(self) -> EtfHoldingsInput:
        """金额须同时绑定两只基金，证券范围内不允许重复代码。"""
        if len(set(self.symbols)) != len(self.symbols) or any(
            re.fullmatch(ETF_CODE, item) is None for item in self.symbols
        ):
            raise ValueError("请提供不同的沪深场内 ETF 代码")
        if len(self.symbols) != 2 and (self.amounts is not None or "overlap" in (self.fields or ())):
            raise ValueError("重合与金额估算须提供两只不同的 ETF")
        if self.amounts is not None and (
            self.amounts.keys() != set(self.symbols)
            or any(re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,8})?", amount) is None for amount in self.amounts.values())
        ):
            raise ValueError("请给出两只 ETF 对应的非负人民币金额")
        if self.report_refs is not None and not self.report_refs.keys() <= set(self.symbols):
            raise ValueError("报告引用须属于所问场内 ETF")
        return self

    def cutoff(self, now: datetime) -> tuple[datetime, bool]:
        """计算北京时间可见截止，标记可据本轮在线观测确认的查询。"""
        if self.known_at is None:
            return now, not self.local_only
        if len(self.known_at) == 10:
            requested = datetime.combine(date.fromisoformat(self.known_at), time.max, BEIJING)
            return min(requested, now), requested.date() == now.date() and not self.local_only
        return min(datetime.fromisoformat(self.known_at).astimezone(BEIJING), now), False
