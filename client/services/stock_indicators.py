"""个股基础指标查询。模型按证券、字段和时点请求事实，宿主返回逐项证据。"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from client.services.factor_research_inputs import _day_range
from client.services.report_dates import BEIJING, closed_trade_window
from client.services.tdx_file_parser import is_a_share
from client.services.tdx_import_service import load_tdx_config

TOOL = "fin_base_stock_indicator_query"
BAR_KEYS = ("open", "high", "low", "close", "volume", "amount")
FINANCIAL = {"revenue": "revenue", "net_profit": "net_profit", "parent_net_profit": "parent_net_profit",
             "eps_basic": "eps", "bps": "bps", "roe": "roe", "roa": "roa", "gross_margin": "gross_margin",
             "net_margin": "net_margin", "debt_ratio": "debt_ratio", "current_ratio": "current_ratio",
             "operating_cashflow": "operating_cashflow", "total_assets": "total_assets",
             "total_equity": "total_equity", "ocfps": "ocfps"}
EVENTS = {"announcements", "shareholder_count", "top10_shareholders", "top10_float_shareholders",
          "employee_count", "cash_dividend_per_share", "dividend_record_date", "dividend_ex_date",
          "dividend_pay_date", "unlock_date", "unlock_shares", "meeting_date", "meeting_resolutions"}
RATIOS = {"change_pct", "amplitude_pct", "turnover_rate", "roe", "roa", "gross_margin", "net_margin", "debt_ratio"}
CAPITAL_NAMES = {"total_shares": "总股本", "float_shares": "流通股本", "turnover_rate": "换手率",
                 "market_cap": "总市值", "float_cap": "流通市值"}
METRICS = {*BAR_KEYS, *FINANCIAL, *EVENTS, *RATIOS, "last_price", "reference_close", "change", "best_bid_ask",
           "order_book", "limit_up_price", "limit_down_price", "pe_ttm", "pe_static", "pb", *CAPITAL_NAMES,
           "name", "exchange", "market_open", "checked_at", "source_updated_at", "as_of", "report_review"}
Name = Annotated[str, Field(min_length=1, max_length=100)]
Symbol = Annotated[str, Field(pattern=r"^(?:[0-9]{6}\.(?:SH|SZ|BJ)|[0-9]{5}\.HK|[A-Z][A-Z0-9-]{0,9}\.US)$")]


class QueryTime(BaseModel):
    """行情、公告、财报各自的查询日期和序列窗口。"""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["latest", "last_closed_session", "on_date", "range", "last_n_sessions", "report_period",
                  "next_event", "last_n_bars", "last_n_reports", "last_snapshot", "live"] = "latest"
    date: str | None = None
    start: str | None = None
    end: str | None = None
    end_date: str | None = None
    n: Annotated[int, Field(strict=True, ge=1, le=500)] | None = None
    period: Literal["D", "W", "M", "Q", "Y"] | None = Field(default=None, description="last_n_bars 的根周期。D 按实际有成交的日线计数；问最近几个交易日用 last_n_sessions。")
    allow_missing_sessions: bool | None = Field(default=None, strict=True, description="周期缺日时仅明确允许按已有成交日汇总才传 true。")
    include_partial: bool | None = Field(default=None, strict=True, description="仅周期 K 线。默认包含截至 end 已有成交的当期。明确只要收完的周期传 false。")
    report_type: Literal["Q1", "Q2", "Q3", "Q4"] | None = None
    axis: Literal["trade_date", "published_date", "record_date", "ex_date", "pay_date", "unlock_date", "meeting_date"] | None = None

    @model_validator(mode="after")
    def validate_time(self) -> QueryTime:
        """拒绝不能表达的窗口组合及反向日期。"""
        required, optional = {
            "latest": ((), ()), "last_closed_session": ((), ()), "next_event": ((), ()),
            "on_date": (("date",), ()), "last_snapshot": ((), ("date",)), "live": ((), ()), "range": (("start", "end"), ("period",)),
            "report_period": (("end_date",), ("report_type",)), "last_n_sessions": (("n",), ("end", "period")),
            "last_n_bars": (("n", "period"), ("end", "include_partial", "allow_missing_sessions")), "last_n_reports": (("n",), ("report_type",)),
        }[self.mode]
        supplied = set(self.model_dump(exclude_none=True)) - {"mode", "axis"}
        if not set(required) <= supplied <= set(required + optional):
            raise ValueError(f"{self.mode} 的日期或周期参数不匹配")
        if self.mode in {"range", "last_n_sessions"} and self.period not in {None, "D"}:
            raise ValueError("交易日窗口只支持日线")
        if self.period == "D" and (self.include_partial is not None or self.allow_missing_sessions is not None):
            raise ValueError("按实际日 K 根数查询不接受自然周期选项")
        for stamp in (self.date, self.start, self.end, self.end_date):
            if stamp and date.fromisoformat(stamp).isoformat() != stamp:
                raise ValueError("日期须为 YYYY-MM-DD")
        if self.start and self.end and self.start > self.end:
            raise ValueError("起日不能晚于止日")
        if self.mode == "report_period" and self.end_date[5:] not in {"03-31", "06-30", "09-30", "12-31"}:
            raise ValueError("指定报告期须为季度末日")
        if self.mode == "report_period" and self.report_type and self.report_type != "Q" + str(int(self.end_date[5:7]) // 3):
            raise ValueError("报告类型与指定报告期末日不一致")
        if self.mode == "last_n_reports" and self.n > 10:
            raise ValueError("按期财报最多查询十期")
        return self


class IndicatorGroup(BaseModel):
    """同组证券和字段共享时间、价格及事件口径。"""

    model_config = ConfigDict(extra="forbid")
    symbols: list[Symbol] = Field(min_length=1, description="使用已确认的证券代码与市场后缀，例如 600519.SH。")
    metrics: list[Name] = Field(min_length=1, description="只填用户要查询的指标。只问最新价时填 last_price，快照时间 as_of、单位和来源随该指标返回。"
                                "目录外的明确问法保留原文。已支持的字段名：" + "、".join(sorted(METRICS)))
    time: QueryTime = Field(default_factory=QueryTime)
    known_at: str | None = Field(default=None, description="仅使用该时点已公开的资料。日期用 YYYY-MM-DD，时间带时区。")
    price_basis: Literal["raw", "forward_adjusted"] = "raw"
    capital_scope: Literal["company", "a_share"] | None = Field(default=None, description="仅用于 market_cap。默认公司全部股类，仅明确问 A 股总市值时用 a_share。流通股本、流通市值和换手率均按上市流通 A 股。")
    report_scope: str | None = None
    report_basis: Literal["cumulative", "quarter"] | None = Field(
        default=None, description="仅随 report_review。默认年初至报告期末，明确看某个季度单季时填 quarter。")
    report_metrics: list[Literal["revenue", "parent_net_profit", "operating_cashflow"]] | None = Field(
        default=None, min_length=1, max_length=3, description="仅随 report_review 限定需要交付的财务指标。")
    report_dimension: Literal["product", "industry", "region", "channel"] | None = Field(
        default=None, description="仅随 report_review 查询同版分部收入增量，省略时只解读公司整体财报。")
    roa_basis: Literal["ending_assets", "average_assets"] | None = Field(default=None, description="roa 默认按期末总资产。用户明确询问平均总资产时用 average_assets。")
    financial_basis: Literal["verified", "source_record"] | None = Field(default=None, description="默认 verified，按所问报表定义核验。普通未限定算法的财务库读数可用 source_record，须标明数据库口径。")
    book_side: Literal["bid", "ask"] | None = Field(default=None, description="order_book 可限定买盘 bid 或卖盘 ask。")
    book_level: Annotated[int, Field(strict=True, ge=1)] | None = Field(default=None, description="order_book 从 1 开始编号，省略时取来源提供的各档。")
    display_unit: str | None = None
    event_type: Literal["regular_report", "dividend", "unlock", "meeting_notice", "meeting_resolution"] | None = None
    event_ref: str | None = None
    stage: str | None = None

    @model_validator(mode="after")
    def validate_field_options(self) -> IndicatorGroup:
        """盘口限定仅适用于盘口，来源原值不能替代指定报表口径。"""
        if (self.book_level is not None or self.book_side) and "order_book" not in self.metrics:
            raise ValueError("盘口档位与方向需要 order_book")
        if (self.report_dimension or self.report_basis or self.report_metrics) and "report_review" not in self.metrics:
            raise ValueError("财报解读的分部、统计期间及指标限定需要 report_review")
        if self.report_metrics and len(set(self.report_metrics)) != len(self.report_metrics):
            raise ValueError("财报解读指标不能重复")
        if "report_review" in self.metrics and (self.metrics != ["report_review"] or self.financial_basis == "source_record"):
            raise ValueError("财报解读使用单独的正式报告查询组")
        if self.financial_basis == "source_record" and self.report_scope:
            raise ValueError("指定报表范围须使用 verified 财务口径")
        if self.roa_basis and ("roa" not in self.metrics or self.financial_basis == "source_record"):
            raise ValueError("指定 ROA 分母需要查询严格口径的 roa")
        if self.capital_scope and "market_cap" not in self.metrics:
            raise ValueError("股类市值范围需要 market_cap")
        return self

    def cutoff(self, now: datetime) -> datetime:
        """仅有日期时按当地日终，精确时刻必须带时区，禁止读取未来信息。"""
        if not self.known_at:
            return now
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.known_at):
            value = datetime.combine(date.fromisoformat(self.known_at), time.max, BEIJING)
        else:
            value = datetime.fromisoformat(self.known_at)
            if value.tzinfo is None:
                raise ValueError("known_at 的精确时刻需要时区")
        return min(value.astimezone(BEIJING), now)


class IndicatorInput(BaseModel):
    """唯一业务入口的公开参数。"""

    model_config = ConfigDict(extra="forbid")
    requests: list[IndicatorGroup] = Field(min_length=1, description="股票查询分组，每组声明证券、指标和同一时间口径")


def tdx_root() -> Path:
    """读取当前用户配置的本地通达信目录。"""
    return Path(load_tdx_config().tdx_path)


def gap(reason: str, status: str = "unavailable", **fields: Any) -> dict[str, Any]:
    """以明确原因和空值表示未通过取证的字段。"""
    return {"status": status, "value": None, "reason": reason, **fields}


def unit_for(metric: str) -> str | None:
    """基础字段的交付单位。"""
    if metric in RATIOS:
        return "%"
    if metric in {"volume", "total_shares", "float_shares"}:
        return "股"
    if metric in ("pe_ttm", "pe_static", "pb", "current_ratio"):
        return "倍"
    if metric in {"amount", "market_cap", "float_cap", "revenue", "net_profit", "parent_net_profit",
                  "total_assets", "total_equity", "operating_cashflow"}:
        return "元"
    if metric in {"last_price", "reference_close", "change", "best_bid_ask", "limit_up_price", "limit_down_price", "open", "high", "low", "close",
                  "eps_basic", "bps", "ocfps", "cash_dividend_per_share"}:
        return "元/股"
    return {"employee_count": "人", "shareholder_count": "户", "unlock_shares": "股"}.get(metric)


def tdx_day_path(symbol: str) -> Path:
    """取得本机配置下这只股票的通达信原始日线文件。"""
    digits, market = symbol.lower().split(".")
    return tdx_root() / "vipdoc" / market / "lday" / f"{market}{digits}.day"


def raw_bars(symbol: str, start: date, end: date) -> tuple[str, dict[str, list[float | int]]]:
    """按市场及证券读取稳定的未复权日线，仅保留请求区间。"""
    path = tdx_day_path(symbol)
    _, _, bars = _day_range(path, int(start.strftime("%Y%m%d")), int(end.strftime("%Y%m%d")))
    return str(path), bars


def price_history(group: IndicatorGroup, symbol: str, start: date, end: date, cutoff: datetime,
                  local_only: bool) -> tuple[str, dict[str, list[float | int | None]], dict[str, Any]]:
    """原始成交及原始单位来自同一日线。前复权按可查证的除权记录与基准日计算。"""
    if group.price_basis == "raw":
        origin, bars = raw_bars(symbol, start, end)
        return origin, bars, {"source": "通达信原始日线", "basis": "raw"}
    if local_only or group.known_at:
        from client.services.stock_indicator_history import local_history
        return local_history(symbol, start, end, cutoff, tdx_day_path(symbol), historical_cutoff=group.known_at is not None)
    from client.services.factor_research_inputs import _fetch_security_records, to_bar
    from client.services.tdx_file_parser import apply_qfq
    from client.services.market_public_quotes import get_public_stock_daily, public_stock_supported

    anchor, = closed_trade_window(cutoff.date(), 1, now=cutoff)
    try:
        # 包含除权事件前一根收盘，历史窗口之后的除权同样影响当前基准的历史价格。
        first, = closed_trade_window(start - timedelta(days=1), 1, now=cutoff)
        origin, bars = raw_bars(symbol, first, anchor)
        actions = _fetch_security_records([symbol], first, anchor).get(symbol, {}).get("actions")
        if actions is None or not any(str(start) <= d <= str(end) for d in bars):
            raise ValueError("没有可核实的完整窗口和除权记录")
        adjusted = apply_qfq([to_bar(d, fields) for d, fields in sorted(bars.items())], actions, as_of=anchor)
        for bar in adjusted:
            bars[str(bar.trade_date)][:4] = [bar.open_price, bar.high_price, bar.low_price, bar.close_price]
        return origin, bars, {"source": "通达信原始日线及除权记录", "basis": "forward_adjusted",
                              "adjustment_date": str(anchor), "corporate_actions": actions}
    except (OSError, ValueError):
        if not public_stock_supported(symbol):
            raise
    result = get_public_stock_daily(symbol, str(start), str(end))
    daily = result.get("data") or {}
    if (daily.get("code"), daily.get("dividend_type"), daily.get("volume_unit")) != (symbol, "前复权", "手"):
        raise ValueError(result.get("error") or "公开来源未核实证券、前复权口径和成交量单位")
    bars = {d: [daily[k][i] for k in ("open", "high", "low", "close")] + [daily["volume"][i] * 100, None]
            for i, d in enumerate(daily["dates"])}
    return f"腾讯财经/{symbol}/{start}/{end}", bars, {"source": "腾讯财经", "basis": "forward_adjusted",
                   "adjustment_date": str(anchor), "source_volume_unit": "手"}


def price_point(raw: list[float | int | None] | None, metric: str, day: date, origin: str, *, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    """证券、日期、实际成交和 OHLC 校验通过后才交付价格或成交数据。"""
    stamp = day.isoformat()
    facts = {"requested_trade_date": stamp, "trade_date": stamp, "as_of": stamp, "basis": "raw", "source": "通达信原始日线",
             "unit": unit_for(metric), "evidence_ref": f"{origin}#{stamp}"}
    if evidence is not None:
        details = {k: v for k, v in evidence.items() if k not in {"quantities", "close_receipts"}}
        facts.update(details)
        facts.update(evidence.get("quantities", {}).get(metric, {}))
        value = raw[BAR_KEYS.index(metric)] if raw else None
        if value is not None:
            return {"status": "ok", "value": value, **facts}
        return gap("截至所问时点，本地没有该日该字段的可核实记录", **{**facts, "trade_date": None, "as_of": None})
    if (not raw or len(raw) != len(BAR_KEYS) or any(type(v) not in (float, int) or not isfinite(v) for v in raw[:5])
            or not (raw[4] > 0 and 0 < raw[2] <= min(raw[0], raw[3]) <= max(raw[0], raw[3]) <= raw[1])):
        return gap("该日缺少可核实的实际成交记录", **{**facts, "trade_date": None, "as_of": None})
    value = raw[BAR_KEYS.index(metric)]
    if value is None or not isfinite(value) or value < 0:
        return gap("日线字段没有可核实的非负值", **facts)
    return {"status": "ok", "value": value, **facts}


def summarize(rows: list[dict[str, Any]]) -> str:
    """按已证实的完整项、部分项与失败项汇总。"""
    complete = {"ok", "no_event", "not_applicable"}
    if rows and all(r["status"] in complete for r in rows):
        return "ok"
    return "partial" if any(r["status"] in complete | {"partial"} for r in rows) else "unavailable"


def historical(group: IndicatorGroup, symbol: str, metrics: list[str], cutoff: datetime, local_only: bool) -> dict[str, dict[str, Any]]:
    """按交易窗口批读同一证券，日期缺口逐点保留。"""
    window = group.time
    end = date.fromisoformat(window.date or window.end) if (window.date or window.end) else cutoff.date()
    if window.mode == "last_n_bars" and window.period != "D":
        from client.services.stock_indicator_prices import period_values
        return period_values(group, symbol, metrics, end, cutoff, local_only)
    skipped: list[str] = []
    if window.mode == "last_n_bars":
        from client.services.trading_calendar import get_calendar

        calendar = get_calendar().verified_days()
        last, = closed_trade_window(end, 1, now=cutoff, calendar=calendar)
        local_adjusted = group.price_basis == "forward_adjusted" and (local_only or group.known_at)
        if local_adjusted:
            origin, observed, proof = price_history(group, symbol, calendar.days[0], last, cutoff, local_only)
        else:
            origin, observed = raw_bars(symbol, calendar.days[0], last)
            proof = {"source": "通达信原始日线", "basis": "raw"}
        days = []
        for day in reversed(calendar.days):
            evidence = proof.get("daily_evidence", {}).get(str(day))
            if day <= last and price_point(observed.get(str(day)), "close", day, origin, evidence=evidence)["status"] == "ok":
                days.append(day)
                if len(days) == window.n:
                    break
        days.reverse()
        if days:
            actual = set(days)
            skipped = [str(d) for d in calendar.days if days[0] <= d <= last and d not in actual]
    elif window.mode == "on_date":
        if datetime.combine(end, time(15), BEIJING) > cutoff:
            raise ValueError("该日截至所问时点尚未收盘")
        days = (end,)
    elif window.mode in ("range", "last_closed_session", "last_n_sessions", "latest"):
        start = date.fromisoformat(window.start) if window.start else None
        days = closed_trade_window(end, window.n or 1, now=cutoff, start=start)
    else:
        raise ValueError("该时间模式不适用于日线")
    if not days:
        if window.mode == "last_n_bars":
            return {m: gap("本地未记录截至该日的有效成交日线", coverage={"expected": window.n, "available": 0, "missing": []}) for m in metrics}
        raise ValueError("所选区间没有已核实的收盘日")
    if window.mode == "last_n_bars" and (group.price_basis == "raw" or local_adjusted):
        rows = observed
    else:
        origin, rows, proof = price_history(group, symbol, days[0], days[-1], cutoff, local_only)
    evidence = proof.pop("daily_evidence", {})
    shared_closes = set()
    if evidence:
        visible = [evidence[str(d)] for d in days if str(d) in evidence]
        anchors = {item["adjustment_date"] for item in visible}
        proof["adjustment_date"] = next(iter(anchors)) if len(anchors) == 1 else None
        if visible:
            shared_closes = set.intersection(*(item["close_receipts"] for item in visible))
    found = {}
    for metric in metrics:
        points = []
        for day in days:
            daily = evidence.get(str(day), {}) if "data_source" in proof and proof["data_source"] == "tdx" else None
            point = price_point(rows.get(str(day)), metric, day, origin, evidence=daily)
            points.append({**point, **proof, **({"adjustment_date": daily["adjustment_date"]} if daily else {})})
        if window.mode in ("on_date", "last_closed_session", "latest"):
            found[metric] = points[0]
        else:
            state = summarize(points)
            expected = window.n if window.mode == "last_n_bars" else len(days)
            if len(days) < expected and state == "ok":
                state = "partial"
            found[metric] = {"status": state, "value": points if state != "unavailable" else None,
                             **proof, "evidence_ref": origin,
                             "as_of": next((p["as_of"] for p in reversed(points) if p["status"] == "ok"), None), "unit": unit_for(metric),
                             "coverage": {"expected": expected, "available": sum(p["status"] == "ok" for p in points),
                                          "missing": sorted(set(skipped) | {p["requested_trade_date"] for p in points if p["status"] != "ok"})}}
            if metric == "close" and shared_closes:
                found[metric]["close_series_evidence_ref"] = max(shared_closes)
            if state != "ok":
                found[metric]["reason"] = "所查区间缺少可核实的日线"
    return found


def apply_display_unit(row: dict[str, Any], unit: str | None) -> dict[str, Any]:
    """按量纲转换显示单位，保留原值和换算因子。"""
    original = row.get("unit")
    if not unit or not original or unit == original or row.get("value") is None:
        return row
    factor = {("元", "万元"): 10000, ("元", "亿元"): 100000000, ("股", "手"): 100,
              ("股", "万股"): 10000, ("股", "亿股"): 100000000}.get((original, unit))
    if not factor:
        return gap(f"无法将{original}按所问的{unit}交付", source=row.get("source"), evidence_ref=row.get("evidence_ref"))
    if isinstance(row["value"], list):
        return {**row, "unit": unit, "value": [apply_display_unit(v, unit) for v in row["value"]]}
    original_value = row.get("calculation", {}).get("result", row["value"])
    from client.services.calculator import calculate_expression

    receipt = calculate_expression("value / divisor", {"value": original_value, "divisor": factor}, unit, precision=28)
    if receipt["status"] != "ok":
        return gap(receipt["error"], source=row.get("source"), evidence_ref=row.get("evidence_ref"))
    return {**row, "unit": unit, "value": float(receipt["result"]),
            "unit_conversion": {**receipt, "source_value": row["value"], "source_unit": original, "divisor": factor}}


def read_metrics(group: IndicatorGroup, symbol: str, cutoff: datetime, local_only: bool,
                 batch: dict[str, Any] | None = None, snapshot_only: bool = False) -> dict[str, dict[str, Any]]:
    """按资产和指标选择取证路径，不在缺数时改写用户所问指标。"""
    digits, market = symbol.lower().split(".")
    if not is_a_share(digits, market):
        return {m: gap("该市场或证券类型尚未接入个股指标", "unsupported") for m in group.metrics}
    from client.services.stock_indicator_filings import announcement_list, financial_fields
    from client.services.stock_indicator_capital import SHARES, DERIVED, capital_fields
    from client.services.stock_indicator_finance_math import VALUATIONS, valuation_fields
    from client.services.stock_indicator_prices import snapshot_fields, snapshot_metrics

    rows = {}
    for m in group.metrics:
        if m not in METRICS:
            rows[m] = gap("指标不在目录内", "unsupported")
        elif m in EVENTS:
            rows[m] = gap("现有公告索引未提供带对应事件版本及原文位置的正文值", source="公司披露指标目录")
        else:
            rows[m] = gap("没有所问时点及口径的已核实行情字段", source="历史行情字段目录")
    if batch is not None:
        snap = snapshot_metrics(group, snapshot_only)
        if group.price_basis != "raw":
            rows.update({m: gap("快照不能证明所问复权口径", source="行情读取器") for m in snap})
        else:
            rows.update(snapshot_fields(symbol, snap, batch, cutoff, group))
    capital = [m for m in group.metrics if m in SHARES or m in DERIVED]
    if capital and not snapshot_only:
        rows.update(capital_fields(group, symbol, capital, cutoff, local_only, batch))
    valuations = [m for m in group.metrics if m in VALUATIONS]
    if valuations and not snapshot_only:
        rows.update(valuation_fields(group, symbol, valuations, cutoff, local_only, batch))
    if snapshot_only or group.time.mode in {"last_snapshot", "live"}:
        return {m: rows[m] if m in snapshot_metrics(group, True) or (m in capital + valuations and not snapshot_only)
                else gap("此字段需要快照以外的来源，用户只允许快照", source="行情快照", reason_code="source_restricted")
                for m in group.metrics}
    if any(m in EVENTS - {"announcements"} for m in group.metrics):
        last = min(cutoff.date(), date.fromisoformat(group.time.end) if group.time.end else cutoff.date())
        anchor = group.time.end_date or group.time.start or group.time.date
        first = min(last, date.fromisoformat(anchor)) if anchor else last - timedelta(days=365)
        evidence_group = group.model_copy(update={"time": QueryTime(mode="range", start=str(first), end=str(last))})
        listed = announcement_list(evidence_group, symbol, cutoff, local_only)
        for m in group.metrics:
            if m in EVENTS - {"announcements"}:
                rows[m].update(source=listed["source"], evidence_ref=listed.get("evidence_ref"), coverage=listed.get("coverage"),
                               index_status=listed["status"])
    if "report_review" in group.metrics:
        from client.services.stock_indicator_report_review import read_report_review

        rows["report_review"] = read_report_review(group, symbol, cutoff, local_only)
    if financial := [m for m in group.metrics if m in FINANCIAL]:
        rows.update(financial_fields(group, symbol, financial, cutoff, local_only))
    if "announcements" in group.metrics:
        rows["announcements"] = announcement_list(group, symbol, cutoff, local_only)
    if "last_price" in group.metrics and group.price_basis == "raw" and group.time.mode in {"latest", "last_closed_session"}:
        from client.services.report_dates import resolve_account_trade_date
        try:
            day, = closed_trade_window(cutoff.date(), 1, now=cutoff)
            if rows["last_price"]["status"] != "ok" and (group.time.mode == "last_closed_session" or resolve_account_trade_date(cutoff) == day):
                origin, daily = raw_bars(symbol, day, day)
                value = price_point(daily.get(str(day)), "close", day, origin)
                if value["status"] == "ok":
                    value.update(quote_status="verified_close", time_precision="date",
                                 close_verification={"source": "tdx", "trade_date": str(day), "close_price": value["value"]})
                    from client.tools.query_freshness import qualify

                    value["freshness"] = qualify("quote_snapshot", {}, {"data": {**value, "status": "verified_close"}}, now=cutoff)["freshness"]
                    rows["last_price"] = value
        except (ValueError, OSError) as error:
            rows["last_price"].setdefault("archive_reason", str(error))
    bars = [m for m in group.metrics if m in BAR_KEYS and group.time.mode not in {"last_snapshot", "live"}
            and (group.time.mode != "latest" or m == "close")]
    if bars:
        try:
            rows.update(historical(group, symbol, bars, cutoff, local_only))
        except (OSError, ValueError) as exc:
            for m in bars:
                rows[m] = gap("未找到所问证券的原始日线" if isinstance(exc, FileNotFoundError) else str(exc),
                              requested_trade_date=group.time.date, trade_date=None, as_of=None,
                              source="通达信原始日线" if group.price_basis == "raw" else "前复权日线读取", basis=group.price_basis)
    return rows


def fin_base_stock_indicator_query(requests: list[dict[str, Any]], *, local_only: bool = False, snapshot_only: bool = False) -> dict[str, Any]:
    """查询个股报价、日线、股本、换手率、市值、估值、公司合计财务和公告索引。

    同一时间、字段及口径的多只股票放进一组 symbols。不同日期、报告期或指标口径通过 requests 分组。
    当前报价与技术指标同问时用市场指标查询。按产品、地区等拆分财报用分部经营查询。
    返回逐项数据、实际时间、来源和缺口。只查价格时用 last_price，从同条回执读取 as_of 和单位。
    """
    now = datetime.now(BEIJING)
    try:
        params = IndicatorInput.model_validate({"requests": requests})
        cutoffs = [g.cutoff(now) for g in params.requests]
    except (ValidationError, ValueError) as exc:
        return {"status": "invalid_request", "results": [], "error": str(exc)}
    results = []
    for index, (group, cutoff) in enumerate(zip(params.requests, cutoffs, strict=True)):
        from client.services.stock_indicator_prices import LIMIT_FIELDS, contract_limits, snapshot_day, snapshot_metrics, with_archived_quotes

        batch = None
        source = None
        contract_fields = []
        codes = [s for s in group.symbols if is_a_share(*s.lower().split("."))]
        snapshot_fields = snapshot_metrics(group, snapshot_only)
        from client.services.stock_indicator_capital import DERIVED
        from client.services.stock_indicator_finance_math import VALUATIONS

        if (not snapshot_only and (DERIVED | VALUATIONS).intersection(group.metrics) and
                (group.time.mode in {"last_snapshot", "live"} or group.time.mode == "latest" and cutoff.time() < time(15))):
            snapshot_fields = [*snapshot_fields, "last_price", "volume"]
        if codes and snapshot_fields:
            from client.services.readonly_quotes import local_quote_reader, quote_reader
            from client.tools.deps import _get_source

            source = _get_source()
            if (not snapshot_only and not group.known_at and group.time.mode not in {"last_snapshot", "live"} and group.price_basis == "raw"
                    and callable(getattr(source, "read_instrument_limits", None))):
                contract_fields = [m for m in snapshot_fields if m in LIMIT_FIELDS]
            if set(snapshot_fields) - set(contract_fields):
                reader = local_quote_reader if local_only else quote_reader
                distinct = list(dict.fromkeys(codes))
                batch = reader.read(source, distinct)
                dated = group.time.mode in {"on_date", "last_closed_session", "last_snapshot"}
                closed = group.time.mode == "latest" and batch.get("market_open") is False
                if dated or closed:
                    try:
                        target = snapshot_day(group, cutoff)
                    except ValueError as error:
                        if dated:
                            batch = {**batch, "data": {}, "reason": str(error)}
                    else:
                        batch = with_archived_quotes(batch, distinct, target, cutoff)
        stock_facts = {s: read_metrics(group, s, cutoff, local_only, batch, snapshot_only) for s in dict.fromkeys(group.symbols)}
        if contract_fields:
            targets = dict.fromkeys(codes, contract_fields)
            for s, limits in contract_limits(source, targets, group, cutoff).items():
                stock_facts[s].update(limits)
        for symbol in group.symbols:
            facts = stock_facts[symbol]
            for metric in group.metrics:
                target_unit = group.display_unit
                if len(group.metrics) > 1 and ((target_unit in {"股", "手", "万股", "亿股"} and unit_for(metric) != "股" and metric != "order_book")
                                              or (target_unit in {"元", "万元", "亿元"} and unit_for(metric) != "元")):
                    target_unit = None
                results.append({"request_index": index, "symbol": symbol, "metric": metric,
                                "time": group.time.model_dump(exclude_none=True), "known_at": cutoff.isoformat(),
                                "currency": "CNY" if (unit_for(metric) in ("元", "元/股") or metric == "order_book") and symbol.endswith((".SH",".SZ",".BJ")) else None,
                                **apply_display_unit(facts[metric], target_unit)})
    return {"status": summarize(results), "results": results}
