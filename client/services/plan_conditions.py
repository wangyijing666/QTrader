"""交易计划条件契约（107-SPEC）：只认显式价格阈值，拒绝从文字猜测。"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

PLAN_GROUPS = ("take_profit", "stop_loss", "add_plan")
PLAN_GROUP_LABELS = dict(zip(PLAN_GROUPS, ("止盈", "止损", "加仓")))
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
_PRICE = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,8})?")


class ConditionInput(BaseModel):
    """模型和用户可提交的字段；条件标识与展示语句由服务端生成。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["price_threshold", "manual_check"]
    action: _Text
    condition: _Text | None = None
    direction: Literal["at_or_above", "at_or_below"] | None = None
    price: str | None = None
    type: _Text | None = None


class PlanDetailsInput(BaseModel):
    """用户可编辑的计划正文。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    target_weight: str = Field(default="", max_length=100)
    take_profit: list[ConditionInput] = Field(default_factory=list, max_length=20)
    stop_loss: list[ConditionInput] = Field(default_factory=list, max_length=20)
    add_plan: list[ConditionInput] = Field(default_factory=list, max_length=20)


class PreviewInput(BaseModel):
    """模型和确认接口共用的可编辑预览。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["add", "hold", "reduce", "stop_loss"]
    confidence: int = Field(ge=0, le=100)
    reason: _Text
    risk: str = Field(default="", max_length=2000)
    plan: PlanDetailsInput


class InvalidPlanConditions(ValueError):
    """可编辑的计划字段没有通过业务校验。"""


def positive_decimal(value: Any) -> Decimal | None:
    """从行情或元数据读取有限正数。"""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def normalize_plan(preview: PreviewInput, price_tick: str | None) -> dict[str, Any]:
    """归一化完整预览；未知报价精度不允许设置自动提醒。"""
    data = preview.model_dump(exclude_none=True)
    detail = data["plan"]
    detail["conditions_version"] = 1
    tick = positive_decimal(price_tick) if _PRICE.fullmatch(price_tick or "") else None
    seen: set[tuple[str, str, Decimal]] = set()
    for group in PLAN_GROUPS:
        for index, item in enumerate(detail[group], 1):
            if ("type" in item) != (group == "add_plan"):
                raise InvalidPlanConditions("仅加仓条件必须填写加仓类型")
            if item["kind"] == "manual_check":
                if "condition" not in item or any(key in item for key in ("price", "direction")):
                    raise InvalidPlanConditions("人工核查需填写条件原文，不能设置自动阈值或方向")
            else:
                if "condition" in item or "direction" not in item or not _PRICE.fullmatch(item.get("price", "")):
                    raise InvalidPlanConditions("自动提醒只允许填写方向和十进制价格，不接受额外条件")
                price = positive_decimal(item["price"])
                if not tick or not price or price % tick:
                    raise InvalidPlanConditions("自动提醒价格必须为正且符合该证券的最小报价单位")
                key = (group, item["direction"], price)
                if key in seen:
                    raise InvalidPlanConditions("同一组内有重复的自动提醒，请合并后重试")
                seen.add(key)
                item["price"] = format(price.quantize(tick), "f")
                compare = "达到或高于" if item["direction"] == "at_or_above" else "达到或低于"
                item["condition"] = f"盘中价格{compare} {item['price']} 元"
            item["condition_id"] = f"{group}-{index}"
    return data


def price_matches(direction: str, price: Decimal, threshold: Decimal) -> bool:
    """按已确认的方向比较实际报价。"""
    if direction == "at_or_above":
        return price >= threshold
    if direction == "at_or_below":
        return price <= threshold
    raise ValueError("未知的自动提醒方向")


def confirmed_conditions(value: str | dict[str, Any] | None) -> list[tuple[str, dict[str, Any]]] | None:
    """读取已确认的结构化条件；无版本的旧计划返回 None。"""
    detail = json.loads(value) if isinstance(value, str) and value else value
    if not isinstance(detail, dict) or detail.get("conditions_version") != 1:
        return None
    return [(group, item) for group in PLAN_GROUPS for item in detail[group]]
