"""定义上市公司分部经营工具的公开入参与比较契约。"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, field_validator, model_validator


TOOL = "fin_base_oper_indicator_query"
NAMES = {
    "revenue": "营业收入",
    "cost": "对应营业成本",
    "gross_profit": "毛利",
    "gross_margin_pct": "毛利率",
    "revenue_share_pct": "收入占比",
    "revenue_yoy_pct": "营业收入同比",
    "revenue_change_amount": "营业收入同比增减额",
    "gross_margin_yoy_pp": "毛利率同比变化",
}
Dimension = Literal["product", "industry", "region", "channel"]
RevenueScope = Literal["reported", "main_business", "consolidated_operating_revenue"]
ReportType = Literal["annual", "semiannual", "quarterly"]
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Pair = Annotated[list[StrictInt], Field(min_length=2, max_length=2)]
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ENDS = {"03-31", "06-30", "09-30", "12-31"}


class OperatingGroup(BaseModel):
    """每组固定一个证券、一个报告期、一个主要维度及其披露范围。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    symbol: str = Field(description="已确认的六位证券代码，带 .SH、.SZ 或 .BJ 后缀")
    report_period: str | None = Field(default=None, description="显式报告期末，年报为 YYYY-12-31，半年报为 YYYY-06-30")
    report_type: ReportType | None = Field(default=None, description="年报、半年报或季报类型。省略时考虑年报和半年报")
    known_at: str | None = Field(default=None, description="可见截止日期，或带时区精确时点")
    dimension: Dimension = Field(description="产品、行业、地区或销售渠道")
    revenue_scope: RevenueScope = Field(default="reported", description="经营披露主表、主营业务或合并营业收入")
    items: list[_Name] | None = Field(default=None, min_length=1, description="所问分项原名。省略时读取完整披露表")
    filters: dict[Dimension, _Name] = Field(default_factory=dict, description="原表同一行须同时满足的其他维度原名")
    metrics: list[_Name] = Field(min_length=1, description="请求指标。" + "，".join(f"{key} {name}" for key, name in NAMES.items()))
    include_total: StrictBool = Field(default=False, description="同时返回同范围营业收入及其同比期基数和增减额")

    @field_validator("symbol")
    @classmethod
    def validate_symbol(cls, value: str) -> str:
        """保证证券代码包含可用于核验发布主体的交易所身份。"""
        symbol = value.upper()
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)|[0-9]{5,6}\.HK|[A-Z][A-Z0-9.\-]{0,12}\.US", symbol):
            raise ValueError("证券代码需带有效的市场后缀，A 股使用六位代码加 .SH、.SZ 或 .BJ")
        return symbol

    @field_validator("report_period")
    @classmethod
    def validate_period(cls, value: str | None) -> str | None:
        """校验真实日历日期和合法的报告期末，同时保留合法季末。"""
        if value is None:
            return value
        if not _DATE.fullmatch(value) or value[5:] not in _ENDS:
            raise ValueError("报告期末需使用 YYYY-MM-DD 格式的合法季末、半年末或年末")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("报告期末不是有效日期") from exc
        return value

    @field_validator("known_at")
    @classmethod
    def validate_known_at(cls, value: str | None) -> str | None:
        """保留日期精度并要求时刻携带时区；请求时钟由执行宿主传入。"""
        if value is None:
            return value
        try:
            if _DATE.fullmatch(value):
                date.fromisoformat(value)
                return value
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("披露截止需使用有效日期或 ISO 8601 时点") from exc
        if timestamp.utcoffset() is None:
            raise ValueError("精确披露截止须带时区，如 +08:00")
        return value

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        """拒绝同组频率冲突，交叉限定只能使用其他维度。"""
        required_end = {"annual": "12-31", "semiannual": "06-30"}.get(self.report_type or "")
        if self.report_period and required_end and not self.report_period.endswith(required_end):
            raise ValueError("报告类型与所填报告期末不一致")
        if self.dimension in self.filters:
            raise ValueError("交叉限定只能使用其他经营维度")
        return self


def validate_comparisons(requests: Sequence[OperatingGroup | None], comparisons: Sequence[Sequence[int]]) -> None:
    """校验左右请求的身份、单分项条件和可比较的请求指标。"""
    for pair in comparisons:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(type(index) is not int or not 0 <= index < len(requests) for index in pair)
                or pair[0] == pair[1]):
            raise ValueError("每个比较项须指定两个不同的有效请求序号")
        left, right = requests[pair[0]], requests[pair[1]]
        if left is None or right is None or len(left.items or []) != 1 or len(right.items or []) != 1:
            raise ValueError("比较的两组请求各须指定一个分项")
        if set(left.metrics).isdisjoint(right.metrics):
            raise ValueError("比较的两组请求须至少有一个共同指标")


class OperatingIndicatorInput(BaseModel):
    """公开 Action 按输入顺序返回查询组和比较对。"""

    model_config = ConfigDict(extra="forbid")

    requests: list[OperatingGroup] = Field(min_length=1, description="每组固定一个证券、报告期、维度和披露范围")
    comparisons: list[_Pair] = Field(default_factory=list, description="各项为两个不同组的零基序号，差值按左减右")

    @model_validator(mode="after")
    def validate_pairs(self) -> Self:
        """比较结构独立于数据是否可取。"""
        validate_comparisons(self.requests, self.comparisons)
        return self
