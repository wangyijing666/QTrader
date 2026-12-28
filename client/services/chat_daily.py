"""指定日个股日线的读数和算式。模型声明问项，程序绑定日期、执行和交付。"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.calculator import calculate_expression
from client.services.chat_dates import historical_market_dates
from client.services.stock_indicators import unit_for

Metric = Literal["open", "high", "low", "close", "volume", "amount"]
Day = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Window = tuple[str, str, str | None]
_RANGE = {"series", "extremes", "mean"}
_SELECTION = {"select", "by", "relative_to", "over"}
_PAIR = {"difference", "change_pct", "ratio"}
_NAMES = {"open": "开盘价", "high": "最高价", "low": "最低价", "close": "收盘价", "volume": "成交量", "amount": "成交额"}
_BASIS = {"raw": "未复权", "forward_adjusted": "前复权"}
_UNIT_FACTOR = {("元/股", "分"): Decimal("0.01"), ("股", "手"): Decimal(100), ("股", "万股"): Decimal(10000),
                ("股", "亿股"): Decimal(100000000), ("元", "万元"): Decimal(10000), ("元", "亿元"): Decimal(100000000)}


class DailyDisplay(NamedTuple):
    """由已核验的日线算式生成，可按证券合并的呈现信息。"""

    label: str
    dates: tuple[str, ...]
    detail: str


class DailyItem(BaseModel):
    """同一证券的一项日线交付。续接依然使用已验证的日期、指标、单位和运算次序。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["read", "series", "difference", "change_pct", "ratio", "extremes", "mean"]
    metric: Metric = Field(description="读数字段、被减数或分子")
    trade_date: Day = Field(description="指定日、第一操作数的日期或区间起日")
    other_date: Day | None = Field(default=None, description="第二操作数的日期或区间止日。同日运算可省略")
    other_metric: Metric | None = Field(default=None, description="减数或分母字段，与 metric 相同则省略")
    price_basis: Literal["raw", "forward_adjusted"] = "raw"
    decimals: int | None = Field(default=None, ge=0, le=8, description="用户明确要求的小数位数")
    unit: Literal["元", "元/股", "股", "%", "倍", "分", "手", "万股", "亿股", "万元", "亿元"] | None = None

    @field_validator("price_basis", mode="before")
    @classmethod
    def normalize_basis(cls, value: Any) -> Any:
        """同口径的中文和 unadjusted 表达规范化为指标接口的值。"""
        aliases = {"unadjusted": "raw", "未复权": "raw", "不复权": "raw", "前复权": "forward_adjusted"}
        return aliases.get(value, value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_operands(self) -> DailyItem:
        """范围、数值组合和显示单位必须与所选操作相容。"""
        date.fromisoformat(self.trade_date)
        if self.other_date:
            date.fromisoformat(self.other_date)
        if self.operation in _RANGE and (
            not self.other_date or self.trade_date > self.other_date or self.other_metric
        ):
            raise ValueError("逐日、极差和均值使用一个字段及正序起止日期")
        if self.operation == "read" and (self.other_date or self.other_metric):
            raise ValueError("每个单日读数只填一个日期和字段")
        if self.other_metric and unit_for(self.metric) != unit_for(self.other_metric):
            raise ValueError("不能对不同量纲的字段相减或相除")
        base_unit = {"change_pct": "%", "ratio": "倍"}.get(self.operation, unit_for(self.metric))
        if self.unit == base_unit or (base_unit == "元/股" and self.unit == "元"):
            self.unit = None
        if self.unit and (base_unit, self.unit) not in _UNIT_FACTOR:
            raise ValueError("显示单位与指标或运算的量纲不符")
        return self

    def operands(self) -> list[tuple[Window, str]]:
        """将问题绑定成一段日线或一到两个确定的取数点。"""
        ranged = self.operation in _RANGE
        first = ((self.price_basis, self.trade_date, self.other_date if ranged else None), self.metric)
        if self.operation in _PAIR:
            return [first, ((self.price_basis, self.other_date or self.trade_date, None), self.other_metric or self.metric)]
        return [first]


def asks_price_difference_in_cents(clause: str) -> bool:
    """识别明确要求用分表达的价格差额。"""
    return bool(re.search(r"(?:几|多少)分钱|差(?:额|值)方向[和及、]分值|(?:差|多|低|少|高)(?:了|出)?(?:几|多少)分(?!钟|点)|"
                          r"(?:单位|价差|差额|差值)(?:用|为|按|是|写成|换算成)分(?!钟|点)", clause))


def bind_daily_items(items: list[DailyItem], clause: str, today: date, *, shared_clause: str = "") -> None:
    """核对模型列出的问项。确认原文日期，避免以一个读数代替所问的计算。"""
    if not clause or re.search(r"后复权|盘中分时|逐笔成交|分钟线|周线|月线", clause):
        raise ValueError("指定日日线任务须绑定本项原话，只接受原始或前复权日线")
    days = historical_market_dates(clause, today)
    if not days and re.search(r"同一?天|同日|当天|[这那]一天|同一个交易日", clause):
        days = historical_market_dates(shared_clause, today)
    if not days:
        raise ValueError("指定日日线须有可绑定的原话日期，其他时间范围用已有指标或分析任务")
    every_day = bool(re.search(r"逐日|逐天|每个交易日|每天|每日|各交易日|按交易日逐个", clause))
    if every_day and len(days) == 2 and all(item.operation in {"read", "series"} for item in items):
        # 区间内每个实际交易日由行情工具决定。模型枚举日期也不能缩短窗口。
        unique = {(item.metric, item.price_basis, item.decimals, item.unit): item for item in items}
        items[:] = [item.model_copy(update={"operation": "series", "trade_date": min(days), "other_date": max(days)})
                    for item in unique.values()]
    for item in items:
        for attr in ("trade_date", "other_date"):
            proposed = getattr(item, attr)
            if proposed and proposed not in days:
                matching = [d for d in days if d[5:] == proposed[5:]]
                if not matching and re.search(rf"(?:除以?|相对|减去?|比|至|到|和|跟|与|、|，|,)\s*0?{int(proposed[8:])}[日号]", clause):
                    matching = [d for d in days if d[8:] == proposed[8:]]
                if len(matching) != 1:
                    raise ValueError("每个日线操作数须使用本项原话中的日期")
                setattr(item, attr, matching[0])
        item.validate_operands()
        if item.operation == "difference":
            if item.metric == "volume" and re.search(r"(?:多少|几|按)股", clause):
                item.unit = None
            if unit_for(item.metric) == "元/股" and asks_price_difference_in_cents(clause):
                item.unit = "分"
    ops = {item.operation for item in items}
    if re.search(r"百分比|收益率|回报率|变动率|涨跌幅|涨幅多少|跌幅多少|按.{0,18}为分母.{0,8}%", clause) and "change_pct" not in ops:
        raise ValueError("原问的百分比或收益率需要单独的 change_pct 问项")
    if re.search(r"比值|(?:几|多少)倍|量比|除以|除\s*\d|当分[子母]|做分[子母]", clause) and "ratio" not in ops and "change_pct" not in ops:
        raise ValueError("原问的倍数需要独立的 ratio 问项")
    if re.search(r"差额|差几[元块分]|差多少|相差|变动多少元|[多高低少]了?多少[元股分]|盈亏|挣亏|价差|价格跨度", clause) and not ops & {"difference", "extremes"}:
        raise ValueError("原问的金额、价差或数量差需要独立的 difference 或 extremes 问项")
    if re.search(r"极差", clause) and "extremes" not in ops:
        raise ValueError("极差须用 extremes 计算并报告两端日期和值")
    if every_day and len(days) > 1 and "series" not in ops:
        raise ValueError("逐日读取使用 series，不能用端点读数代替区间")
    if ops <= {"read", "series"}:
        used = {item.metric for item in items}
        requested = re.sub(r"(?:不是|不要|不用|别用|别看|不要看)\s*(?:开盘价?|收盘价?|最高价?|最低价?|成交量|成交额)", "", clause)
        required = {metric for metric, term in {"open": "开盘", "close": "收盘", "high": "最高",
                    "low": "最低", "volume": "成交量", "amount": "成交额"}.items() if term in requested}
        if required - used:
            raise ValueError("所问日线字段未列全，逐项核对开盘、收盘、高低价和量额")
        if len(days) > 1 and not {"series"} & ops and set(days) - {v.trade_date for v in items}:
            raise ValueError("所问交易日期未列全")
    bases = {item.price_basis for item in items}
    asks_raw = bool(re.search(r"未复权|不复权|原始(?:收盘|价|开盘|日线)|实际未复权", clause))
    wants_adjusted = "前复权" in clause and not re.search(r"(?:不要|不用|不看|别用)\s*前复权", clause)
    if ((wants_adjusted != ("forward_adjusted" in bases)) or (asks_raw and "raw" not in bases)):
        raise ValueError("必须保留原话明确写出的未复权或前复权口径")


def daily_arguments(code: str, items: list[DailyItem], *, local_only: bool) -> tuple[dict[str, Any], dict[Window, int]]:
    """同一证券同口径同窗口的字段合并到已有个股指标工具。"""
    fields: dict[Window, list[str]] = defaultdict(list)
    for item in items:
        for window, metric in item.operands():
            if metric not in fields[window]:
                fields[window].append(metric)
    groups = [{"symbols": [code], "metrics": metrics, "price_basis": basis,
               "time": {"mode": "range", "start": first, "end": last} if last else {"mode": "on_date", "date": first}}
              for (basis, first, last), metrics in fields.items()]
    return {"requests": groups, **({"local_only": True} if local_only else {})}, {key: i for i, key in enumerate(fields)}


def _render_number(value: Decimal, unit: str, decimals: int | None = None) -> str:
    """按用户精度显示，计算和比较保留未舍入值。"""
    if decimals is not None:
        text = format(value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP), "f")
    else:
        text = format(value.normalize(), "f")
    return f"{text}{unit}" if unit == "%" else f"{text} {unit}"


def complete_daily_bars(facts: dict[str, Any], *, allow_single: bool = False) -> list[dict[str, Any]]:
    """只允许从可比、完整、按时间严格递增的收盘序列复算。独立核对前收时可使用单日。"""
    bars = facts.get("last_bars", [])
    single = allow_single and len(bars) == 1
    if (facts.get("period") != "1d" or not single and facts.get("close_change_pct") is None
            or facts.get("partial_dates") or facts.get("period_coverage")
            or len(bars) != facts.get("bars") or not single and len(bars) < 2
            or any(type(b.get("close")) not in (int, float) or not isfinite(b["close"]) or b["close"] <= 0 for b in bars)
            or any(a["date"] >= b["date"] for a, b in zip(bars, bars[1:]))):
        return []
    return bars


class DailyCalculation(BaseModel):
    """引用日线字段和行选择规则，任何行情数字都只能来自本轮证据。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["read", "difference", "change_pct", "ratio"]
    metric: Metric
    at: Literal["first", "last", "selected"] = "selected"
    other_metric: Metric | None = None
    other_at: Literal["first", "last", "selected", "previous"] = "selected"
    select: Literal["min", "max"] | None = None
    by: Metric | None = None
    relative_to: Metric | Literal["previous_close"] | None = None
    over: list[Day] | None = Field(default=None, min_length=2, max_length=2)
    unit: str | None = Field(default=None, max_length=8)
    decimals: int | None = Field(default=None, ge=0, le=8)

    @model_validator(mode="before")
    @classmethod
    def normalize_operands(cls, value: Any) -> Any:
        """单字段的起点到终点记法换成终值相对起点。混用两种写法时交给严格校验拒绝。"""
        if not isinstance(value, dict):
            return value
        fields = dict(value)
        rule = fields.get("selected")
        if (isinstance(rule, dict) and "select" in rule and rule.keys() <= _SELECTION
                and not _SELECTION.intersection(fields)):
            fields.pop("selected")
            fields.update(rule)
        if ("to" in fields and "at" in fields and not {"other_metric", "other_at"} & fields.keys()
                and fields.get("operation") in ("difference", "change_pct", "ratio")):
            fields["other_at"], fields["at"] = fields["at"], fields.pop("to")
        if fields.get("by") == "change_pct" and fields.get("relative_to"):
            fields["by"] = fields.get("metric")
            if (fields.get("operation") == "change_pct" and "other_metric" not in fields
                    and fields.get("at", "selected") == fields.get("other_at", "selected") == "selected"):
                if fields["relative_to"] == "previous_close":
                    fields.update(other_metric="close", other_at="previous")
                else:
                    fields["other_metric"] = fields["relative_to"]
        if isinstance(fields.get("unit"), str):
            aliases = {"percent": "%", "index_points": "点", "yuan": "元", "fen": "分"}
            fields["unit"] = aliases.get(fields["unit"], fields["unit"])
        return fields

    @staticmethod
    def references_previous(fields: dict[str, Any] | None) -> bool:
        """只有显式引用选中行且未自带规则的算式才依赖紧邻前项。"""
        return (fields is not None and "selected" in (fields.get("at"), fields.get("other_at"))
                and "selected" not in fields and not _SELECTION.intersection(fields))

    @classmethod
    def bind_selection(cls, fields: dict[str, Any], prior: dict[str, Any] | None) -> DailyCalculation:
        """仅显式引用选中行且没有另给选日规则时，可以沿用前项核实的同窗规则。"""
        if prior and prior.get("select") and cls.references_previous(fields):
            selection = {key: prior[key] for key in _SELECTION if key in prior}
            selection.setdefault("by", prior["metric"])
            fields = {**fields, **selection}
        return cls.model_validate(fields)

    def evaluate(self, items: list[dict[str, Any]], *, compare: bool,
                 selected_dates: tuple[str, ...] | None = None, display: list[DailyDisplay] | None = None,
                 show_direction: bool = False) -> tuple[str, list[dict[str, Any]], str]:
        """先逐标的选行，再按未舍入值比较；并列行完整保留，缺证或混合口径拒绝核算。"""
        from client.services.market_public_quotes import public_stock_supported
        from client.services.market_review import INDEX_CODES
        from client.services.report_dates import BEIJING, closed_trade_window

        if not items or len({item["subject"] for item in items}) != len(items):
            raise ValueError("日线算式须逐一引用不同标的的原始证据")
        selected_operand = self.at == "selected" or self.operation != "read" and self.other_at == "selected"
        if (bool(self.select or selected_dates) != selected_operand
                or selected_dates is not None and (len(items) != 1 or not selected_dates or self.select)
                or not self.select and (self.by or self.relative_to or self.over)
                or self.operation == "read" and (self.other_metric or self.other_at != "selected")):
            raise ValueError("无法确认所选交易日与比较基准，请核对想比较的日期和价格。")
        outputs: list[str] = []
        receipts: list[dict[str, Any]] = []
        results: list[tuple[Decimal, str]] = []
        limitation = ""
        common: tuple[Any, ...] | None = None
        names = dict(INDEX_CODES)
        now = datetime.now(BEIJING)
        other = self.other_metric or self.metric
        by = self.by or self.metric
        if self.operation != "read" and self.metric == other and self.at == self.other_at:
            raise ValueError("两个操作数指向同一日线字段，请核对日期和字段")
        if self.operation == "read" and self.metric in {"open", "high", "low", "close"} and all(
                item["subject"] in names for item in items):
            # 不同指数有独立的点位基准，逐项读数不产生跨指数点位差。
            compare = False
        formula = {"difference": "(a-b)/factor", "read": "a/factor", "ratio": "a/b",
                   "change_pct": "(a/b-1)*100"}[self.operation]
        digits = self.decimals if self.decimals is not None else 2 if self.operation in {"ratio", "change_pct"} else None
        for item in items:
            code, facts = item["subject"], item["facts"]
            bars = complete_daily_bars(facts, allow_single=True) if item["kind"] == "kline" else []
            if (not bars or not item.get("source") or facts.get("price_comparison_note")
                    or code not in names and (not facts.get("price_basis") or not public_stock_supported(code))):
                raise ValueError("缺少完整日线、来源或价格口径")
            dates = [bar["date"] for bar in bars]
            if item.get("as_of") != dates[-1] or facts["start"] != dates[0] or facts["end"] != dates[-1]:
                raise ValueError("日线起止或来源日期与原始记录不一致")
            if self.over and self.over != [dates[0], dates[-1]]:
                raise ValueError("选日范围与已核实的日线起止日期不一致。")
            for bar in bars:
                prices = [bar[field] for field in ("open", "high", "low", "close") if bar.get(field) is not None]
                if (any(type(p) not in (int, float) or not isfinite(p) or p <= 0 for p in prices)
                        or bar.get("high", max(prices)) != max(prices) or bar.get("low", min(prices)) != min(prices)):
                    raise ValueError("日线价格缺少有效值或与当日高低区间不符")
            days = closed_trade_window(date.fromisoformat(facts["end"]), len(bars), now=now,
                                       start=date.fromisoformat(facts["start"]))
            if dates != list(map(str, days)):
                raise ValueError("日线日期不连续或尚未收盘，无法核对区间")
            base = "点" if code in names else "元/股"
            units = {"volume": facts.get("volume_unit"), "amount": "元"}
            native = units.get(self.metric, base)
            if (not native or self.operation != "read" and units.get(other, base) != native
                    or self.select and (not units.get(by, base) or self.relative_to and
                        units.get(self.relative_to, base) != units.get(by, base))):
                raise ValueError("日线操作数单位不一致或未经核实")
            unit = {"change_pct": "%", "ratio": "倍"}.get(self.operation, native)
            wanted = self.unit or unit
            factor = (Decimal(1) if wanted == unit or (unit, wanted) == ("元/股", "元")
                      else _UNIT_FACTOR.get((unit, wanted)))
            if factor is None:
                raise ValueError("日线算式的显示单位与原字段或运算不匹配")
            signature = (dates, item["source"], facts.get("price_basis"), facts.get("adjustment_date"), native, unit)
            if common is not None and common != signature:
                raise ValueError("比较需使用相同交易日、价格口径及单位")
            common = signature
            prior = facts.get("previous_before_window") or {}
            if self.relative_to == "previous_close" or self.other_at == "previous" and prior:
                if not isinstance(prior, dict):
                    raise ValueError("日线缺少前一交易日基准")
                previous, = closed_trade_window(days[0] - timedelta(days=1), 1, now=now)
                if prior.get("date") != str(previous):
                    raise ValueError("缺少首日前一交易日的可信基准")
            series = [*bars, prior]

            def value(index: int, metric: str) -> Decimal:
                """保留原始十进制精度，不把零价、缺失值或非有限数当作成交。"""
                raw = series[index].get(metric)
                if type(raw) not in (int, float) or not isfinite(raw) or raw <= 0:
                    raise ValueError("所需日线字段缺失或不是有效正数")
                return Decimal(str(raw))

            scores = []
            if selected_dates is not None:
                if not set(selected_dates) <= set(dates):
                    raise ValueError("前一步选出的日期不在当前已核实的日线窗口。")
                selected = [dates.index(stamp) for stamp in selected_dates]
            elif self.select:
                for i in range(len(bars)):
                    score = value(i, by)
                    if self.relative_to:
                        target = (value(i - 1, "close") if self.relative_to == "previous_close"
                                  else value(i, self.relative_to))
                        score = (score / target - 1) * 100
                    scores.append(score)
                best = (max if self.select == "max" else min)(scores)
                selected = [i for i, score in enumerate(scores) if score == best]
            else:
                selected = [len(bars) - 1]
            for selected_index in selected:
                indices = {"first": 0, "last": len(bars) - 1, "selected": selected_index}
                left = indices[self.at]
                right = left - 1 if self.other_at == "previous" else indices[self.other_at]
                if self.operation == "change_pct" and right > left:
                    raise ValueError("当前起止日期相反，历史变动率的基准日不能晚于结果日。")
                label = names.get(code, code)
                parts = [label if code in names else f"{label}（{facts['price_basis']}）"]
                selector = {}
                if self.select:
                    rank = _NAMES[by]
                    selector = {"value": str(value(selected_index, by)), "score": str(scores[selected_index])}
                    if self.relative_to:
                        rank += "相对" + ("前收" if self.relative_to == "previous_close" else _NAMES[self.relative_to]) + "的变动率"
                        prior_close = self.relative_to == "previous_close"
                        index = selected_index - 1 if prior_close else selected_index
                        selector.update(baseline=str(value(index, "close" if prior_close else self.relative_to)),
                                        baseline_date=series[index]["date"])
                    mark = _render_number(scores[selected_index], "%" if self.relative_to else units.get(by, base),
                                          self.decimals if self.decimals is not None else 2 if self.relative_to else None)
                    parts.append(f"{dates[selected_index]} {rank}{'最大' if self.select == 'max' else '最小'} {mark}")
                args = {"a": value(left, self.metric)}
                if self.operation != "read":
                    args["b"] = value(right, other)
                if self.operation in {"read", "difference"}:
                    args["factor"] = factor
                receipt = calculate_expression(formula, args, wanted)
                if receipt["status"] != "ok":
                    raise ValueError("日线运算无法完成")
                result = Decimal(receipt["result"])
                displayed = _render_number(result, wanted, digits)
                if self.operation == "read":
                    price_units_equal = (native, wanted) == ("元/股", "元")
                    if not self.select or by != self.metric or self.relative_to or (wanted != native and not price_units_equal):
                        parts.append(f"{dates[left]}{_NAMES[self.metric]} {displayed}")
                else:
                    left_text = f"{_NAMES[self.metric]} {args['a']}{native}"
                    right_text = f"{_NAMES[other]} {args['b']}{native}"
                    if self.operation == "change_pct":
                        if not (self.select and not self.relative_to and right == selected_index and other == by):
                            parts.append(f"{series[right]['date']} {right_text}")
                        parts.append(f"{dates[left]} {left_text}" if left != right else left_text)
                        if not (self.select and self.relative_to and left == selected_index and by == self.metric
                                and (self.relative_to == other and left == right
                                     or self.relative_to == "previous_close" and other == "close" and right == left - 1)):
                            parts.append(f"变动 {displayed}")
                    else:
                        parts.append(f"{dates[left]} {left_text}")
                        parts.append(right_text if left == right else f"{series[right]['date']} {right_text}")
                        parts.append(("差值（前者减后者）为 " if self.operation == "difference" else "前者是后者的 ") + displayed)
                    if (self.operation == "difference" and native == "元/股" and wanted != "分"
                            and 0 < abs(result) < 1 and result * 100 == int(result * 100)):
                        parts[-1] += f"（{int(result * 100)} 分）"
                outputs.append("，".join(parts) + "。")
                if display is not None:
                    if show_direction and self.operation == "difference":
                        parts.append("前者较高" if result > 0 else "前者较低" if result < 0 else "两者持平")
                    elif show_direction and self.operation == "change_pct":
                        parts.append("上涨" if result > 0 else "下跌" if result < 0 else "持平")
                    used_days = [dates[selected_index], dates[left]]
                    if self.operation != "read":
                        used_days.append(series[right]["date"])
                    display.append(DailyDisplay(parts[0], tuple(dict.fromkeys(used_days)), "，".join(parts[1:])))
                receipts.append({"evidence": item["id"], "subject": code, "source": item["source"],
                                 "price_basis": facts.get("price_basis"), "adjustment_date": facts.get("adjustment_date"),
                                 "selector": selector,
                                 "selected_date": dates[selected_index], "left_date": dates[left],
                                 "right_date": series[right]["date"] if self.operation != "read" else None,
                                 "calculation": receipt})
                if (result, label) not in results:
                    results.append((result, label))
        if compare and len(items) > 1 and len(results) != len(items):
            limitation = "并列日期对应多组结果，无法给出唯一的跨标的差值。"
        elif compare and len(items) > 1:
            high, low = max(results)[0], min(results)[0]
            need = "个百分点" if wanted == "%" else wanted
            spread = calculate_expression("high-low", {"high": high, "low": low}, need)
            if spread["status"] != "ok":
                raise ValueError("跨标的运算无法完成")
            receipts.append({"evidence": [item["id"] for item in items], "calculation": spread})
            leaders = "、".join(name for value, name in results if value == high)
            laggards = "、".join(name for value, name in results if value == low)
            gap = _render_number(Decimal(spread["result"]), need, digits)
            outputs.insert(0, f"{leaders}较高，比{laggards}高{gap}。" if high != low else f"各标的结果相同，相差{gap}。")
        text = " ".join(outputs)
        if len(text) > 1200:
            raise ValueError("并列结果过多，请缩小区间或拆分问项")
        return text, receipts, limitation


class DailyWindowStep(DailyCalculation):
    """单日线窗口内的选日或日期依赖。执行器只接受较早步骤的实际日期。"""

    point: int = Field(ge=1, le=6)
    date_from: list[Annotated[int, Field(ge=1, le=12)]] = Field(default_factory=list, max_length=6)

    @model_validator(mode="before")
    @classmethod
    def use_ranked_metric(cls, value: Any) -> Any:
        """纯选日读数可直接使用已声明的排序字段。"""
        if (isinstance(value, dict) and value.get("operation") == "read" and value.get("select")
                and value.get("by") and "metric" not in value):
            return {**value, "metric": value["by"]}
        return value

    @model_validator(mode="after")
    def validate_selection(self) -> DailyWindowStep:
        """后续步骤不能同时声明新的极值规则，也不能改用窗口端点。"""
        if (self.over or self.at != "selected" or self.other_at not in {"selected", "previous"}
                or bool(self.select) == bool(self.date_from)
                or self.date_from and (self.by or self.relative_to or len(set(self.date_from)) != len(self.date_from))):
            raise ValueError("选日步骤使用区间极值；后续运算使用较早步骤的日期编号，不能重选交易日。")
        if self.operation != "read" and self.metric == (self.other_metric or self.metric) and self.other_at == "selected":
            raise ValueError("算式的两个操作数指向同一天的同一字段。若原问比较前一交易日，设置 other_at=previous。")
        return self


def _item_delivery(item: DailyItem, operands: list[dict[str, Any]], closed: set[str]) -> tuple[str, str, dict[str, Any] | None]:
    """只从原样绑定的行情回执生成本问项正文，保留每条不足。"""
    unit = unit_for(item.metric) or ""
    wanted = item.unit or unit
    factor = _UNIT_FACTOR.get((unit, wanted), Decimal(1))
    metric = _NAMES[item.metric]
    basis = _BASIS[item.price_basis]
    if item.operation == "read" and item.trade_date in closed:
        return "completed", f"{item.trade_date} A 股休市，没有该日实际成交的{metric}。", None
    if item.operation in _RANGE:
        row = operands[0]
        points = row.get("value")
        valid = [(p["trade_date"], Decimal(str(p["value"]))) for p in points or []
                 if p.get("status") == "ok" and p.get("trade_date") and p.get("value") is not None]
        interval = f"{item.trade_date} 至 {item.other_date}"
        if not valid:
            return "no_data", f"{interval} {metric}（{basis}）缺数。{row.get('reason') or '未取得核实的逐日记录。'}", None
        if item.operation == "series":
            cells = "；".join(f"{day} {_render_number(v / factor, wanted, item.decimals)}" for day, v in valid)
            if row.get("status") != "ok":
                gaps = "、".join((row.get("coverage") or {}).get("missing", []))
                return "partial", f"{interval} {metric}（{basis}）{cells}。缺少日线 {gaps}。", None
            return "completed", f"{metric}（{basis}）{cells}。", None
        if row.get("status") != "ok" or (
            item.price_basis == "forward_adjusted" and unit == "元/股" and not row.get("adjustment_date")
        ):
            return "no_data", f"{interval} 缺少完整或同一复权基准的{metric}，无法核算。", None
        nums = [v for _, v in valid]
        if item.operation == "mean":
            receipt = calculate_expression("total / n / factor", {"total": sum(nums), "n": len(nums), "factor": factor}, wanted)
            lead = f"{interval} {len(nums)} 个交易日{metric}（{basis}）的算术平均为"
        else:
            hi, lo = max(nums), min(nums)
            highs = "、".join(day for day, v in valid if v == hi)
            lows = "、".join(day for day, v in valid if v == lo)
            receipt = calculate_expression("(high - low) / factor", {"high": hi, "low": lo, "factor": factor}, wanted)
            high_text = _render_number(hi / factor, wanted)
            low_text = _render_number(lo / factor, wanted)
            lead = f"{metric}（{basis}）最高 {high_text}（{highs}），最低 {low_text}（{lows}），极差为"
    else:
        gaps = [f"{window[1]} {_NAMES[field]}" for (window, field), row in zip(item.operands(), operands, strict=True)
                if row.get("status") != "ok" or row.get("trade_date") != window[1] or row.get("value") is None]
        if gaps:
            return "no_data", f"缺少{'、'.join(gaps)}（{basis}）的有效日线。", None
        nums = [Decimal(str(row["value"])) for row in operands]
        if item.operation == "read":
            return "completed", f"{item.trade_date} {metric}（{basis}）为 {_render_number(nums[0] / factor, wanted, item.decimals)}。", None
        if item.price_basis == "forward_adjusted" and unit == "元/股" and (
            not operands[0].get("adjustment_date") or operands[0]["adjustment_date"] != operands[1].get("adjustment_date")
        ):
            return "no_data", f"{item.trade_date} 与 {item.other_date or item.trade_date} 缺少同一前复权基准，无法比较。", None
        left, right = nums
        named = f"{item.trade_date} {metric} {_render_number(left, unit)} 与 {item.other_date or item.trade_date} " \
                f"{_NAMES[item.other_metric or item.metric]} {_render_number(right, unit)}"
        if item.operation in {"ratio", "change_pct"} and not right:
            return "completed", f"{named}。后者为零，该比率无定义。", None
        formula, caption, out_unit = {"difference": ("(a - b) / factor", "前者减后者为", wanted),
            "change_pct": ("(a - b) / b * 100", "以后者为基准，前者变动", "%"),
            "ratio": ("a / b", "前者是后者的", "倍")}[item.operation]
        receipt = calculate_expression(formula, {"a": left, "b": right, **({"factor": factor} if item.operation == "difference" else {})}, out_unit)
        if item.operation == "difference":
            direction = "前者较高" if left > right else "前者较低" if left < right else "两者相同"
            caption = f"{direction}，前者减后者为"
        lead = f"{named}（{basis}），{caption}"
    if receipt["status"] != "ok":
        return "failed", f"{lead}，计算未完成。{receipt.get('error') or '没有有效计算结果。'}", receipt
    decimals = item.decimals if item.decimals is not None else {"mean": 4, "change_pct": 2, "ratio": 4}.get(item.operation)
    return "completed", f"{lead} {_render_number(Decimal(receipt['result']), receipt['unit'], decimals)}。", receipt


def daily_delivery(
    code: str, items: list[DailyItem], windows: dict[Window, int], rows: list[dict[str, Any]], closed: set[str],
) -> tuple[str, str, list[dict[str, Any]]]:
    """每项读数、运算与缺口各有终态。只要缺一项，整任务便不能标为完成。"""
    indexed = {(r.get("request_index"), r.get("metric")): r for r in rows if r.get("symbol") == code}
    result = []
    for item in items:
        operands = [indexed.get((windows[w], metric), {}) for w, metric in item.operands()]
        operands = [row if row.get("basis") == window[0] else {}
                    for (window, _), row in zip(item.operands(), operands, strict=True)]
        status, line, calc = _item_delivery(item, operands, closed)
        result.append({"query": item.model_dump(exclude_none=True), "status": status, "text": line,
                       **({"calculation": calc} if calc else {})})
    states = {r["status"] for r in result}
    state = "completed" if states == {"completed"} else "partial" if states & {"completed", "partial"} else (
        "failed" if "failed" in states else "no_data")
    sources = list(dict.fromkeys(r["source"] for r in rows if r.get("source") and r.get("status") in {"ok", "partial"}))
    lines = [f"{code} 日线", *(r["text"] for r in result)]
    if sources:
        lines.append("数据来源为" + "、".join(sources) + "。")
    return state, "\n\n".join(lines), result
