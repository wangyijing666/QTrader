"""Spec 133 的只读查询参数与业务字段。"""
from __future__ import annotations

from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.market_quote_time import BEIJING
from client.services.tdx_file_parser import is_a_share

TOOL = "query_stock_unlock_reduction"
ShareTopic = Literal["unlock", "reduction"]
ShareAxis = Literal["listing_date", "disclosed_on", "plan_window", "trade_period"]

UNLOCK_FIELDS = {
    "listing_date", "unlock_shares", "listed_shares", "total_share_ratio", "total_shares", "float_share_ratio", "holder_count",
    "holders", "share_origin", "lock_months", "issued_shares", "registration_date",
}
REDUCTION_FIELDS = {
    "plan_shares", "plan_ratio", "plan_start", "plan_end", "plan_first_trade_day", "plan_methods", "actual_start", "actual_through",
    "actual_shares", "actual_ratio", "actual_amount", "price_min", "price_max", "actual_methods",
    "remaining_shares", "holding_before", "holding_after", "holding_after_ratio", "share_origin",
    "related_listing_date", "total_shares",
}
FIELD_GROUPS = {
    "plan": ("plan_shares", "plan_ratio", "plan_start", "plan_end"),
    "plan_window": ("plan_start", "plan_end"),
    "methods": ("plan_methods", "actual_methods"),
    "transactions": ("actual_shares", "actual_start", "actual_through", "actual_ratio"),
    "holdings_after": ("holding_after", "holding_after_ratio"),
    "stage": ("actual_shares", "actual_through"),
    "summary": (),
}
FIELD_NAMES = {
    "listing_date": "上市流通日", "unlock_shares": "公告解禁股数", "listed_shares": "可上市流通股数",
    "total_share_ratio": "总股本占比",
    "float_share_ratio": "流通盘占比", "holders": "股东明细", "plan_shares": "减持股数上限",
    "plan_start": "计划开始日", "plan_end": "计划末日", "plan_first_trade_day": "公告窗口内首个交易日",
    "actual_shares": "实际减持股数",
    "actual_amount": "实际减持金额", "actual_methods": "按方式成交股数",
    "remaining_shares": "未执行额度或披露差额", "holding_after": "减持后持股",
}
STAGE_NAMES = {
    "pending_evidence": "正式版本待核对",
    "lockup": "已披露锁定安排，上市流通日期待确认",
    "listing_scheduled": "已公告上市流通安排",
    "listing_due": "公告安排的上市流通日期已到",
    "listed_confirmed": "已核实上市流通",
    "planned": "已披露计划，窗口未开始",
    "window_open": "窗口内，实际成交待披露",
    "in_progress": "实施中",
    "expired_pending": "窗口届满，结果待披露",
    "completed": "已披露结果",
    "terminated": "已提前终止",
    "cancelled": "已撤回",
    "not_executed": "本轮未实施减持",
}


class ShareWindow(BaseModel):
    """经宿主明确日期轴的业务区间。"""

    model_config = ConfigDict(extra="forbid")
    axis: ShareAxis
    start: date
    end: date

    @model_validator(mode="after")
    def validate_order(self) -> ShareWindow:
        """区间两端包含在查询内。"""
        if self.start > self.end:
            raise ValueError("所问日期区间的先后顺序有误")
        return self


class ShareSelector(BaseModel):
    """限定正式公告的事项批次与比例分母。"""

    model_config = ConfigDict(extra="forbid")
    holder: str | None = Field(default=None, min_length=1, max_length=120)
    event_ref: str | None = Field(default=None, min_length=1, max_length=220)
    first_disclosed_on: date | None = None
    announcement_id: str | None = Field(default=None, min_length=1, max_length=100)
    recency: Literal["latest", "next", "current"] | None = None
    float_basis: Literal["known_at", "current"] | None = None


class StockUnlockReductionInput(BaseModel):
    """按已确认的沪深 A 股、所问事项和历史截止读取正式披露。"""

    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[0-9]{6}\.(SH|SZ)$", description="交易所确认的单只沪深 A 股代码")
    topics: list[ShareTopic] = Field(min_length=1, max_length=2, description="解禁、减持之一或两类")
    known_at: str | None = Field(default=None, description="北京时间日期或带时区的精确公开截止")
    window: ShareWindow | None = Field(default=None, description="用户明确的公告或业务区间")
    selector: ShareSelector | None = Field(default=None, description="股东、公开公告标识或已确认的批次")
    fields: list[str] | None = Field(default=None, min_length=1, max_length=32, description="用户点名的日期、数量、金额或进展")
    local_only: bool = Field(default=False, description="仅使用本机在截止前留存的证据")

    @field_validator("known_at")
    @classmethod
    def validate_timestamp(cls, value: str | None) -> str | None:
        """要求精确历史时间带时区。"""
        if value is not None:
            if len(value) == 10:
                date.fromisoformat(value)
            elif datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError("精确截止须带时区")
        return value

    @model_validator(mode="after")
    def validate_scope(self) -> StockUnlockReductionInput:
        """仅允许已定义的 A 股范围和事实字段。"""
        digits, market = self.symbol.split(".")
        if not is_a_share(digits, market.lower()):
            raise ValueError("首版只查询沪深 A 股股票")
        if len(set(self.topics)) != len(self.topics):
            raise ValueError("查询主题重复")
        valid_fields = set(FIELD_GROUPS)
        if "unlock" in self.topics:
            valid_fields.update(UNLOCK_FIELDS)
        if "reduction" in self.topics:
            valid_fields.update(REDUCTION_FIELDS)
        if not set(self.fields or ()) <= valid_fields:
            raise ValueError("所问字段与事项类型不匹配")
        return self

    def cutoff(self, now: datetime) -> datetime:
        """换算北京时间并以本轮现在为上界。"""
        if self.known_at is None:
            return now
        if len(self.known_at) == 10:
            requested = datetime.combine(date.fromisoformat(self.known_at), time.max, BEIJING)
        else:
            requested = datetime.fromisoformat(self.known_at).astimezone(BEIJING)
        return min(now, requested)
