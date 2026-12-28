"""查询一个或多个标的的市场指标，在本次请求内合并有相同口径的真实读取。"""
from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any

import pandas as pd
from pydantic import ValidationError
from pymysql import MySQLError

from client.infra import execution_evidence
from client.services.market_aggregate import INDEX_CODES
from client.services.market_indicator_contract import MarketGroup, MarketMetric, MarketTarget, NAMES, PERIODS, SNAPSHOT_FIELDS, timestamp
from client.services.market_indicator_math import compute_metric, minimum_bars
from client.services.market_indicator_sources import IndicatorSourceError, read_bars, read_snapshot
from client.services.market_indicator_special import SPECIAL_METRICS, read_special
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING
from client.services.tdx_file_parser import is_a_share
from client.services.trading_calendar import get_calendar


def _issue(status: str, reason: str, code: str) -> dict[str, Any]:
    return {"status": status, "reason": reason, "reason_code": code, "points": [], "evidence": {}}


def _failure(error: Exception) -> dict[str, Any]:
    code = error.reason if isinstance(error, MarketReadError) else "market_data_unavailable"
    messages = {"verification_pending": "该标的与周期尚待真实数据覆盖验证。",
                "source_timeout": "所问来源在本次读取时限内没有返回。",
                "source_unavailable": "所问行情来源本次不可用。",
                "source_excluded": "该上游的此项能力暂未取得可复核数据。",
                "source_rate_limited": "行情来源正在限流。"}
    if isinstance(error, IndicatorSourceError):
        return {**_issue("unavailable", str(error), "market_data_unavailable"),
                "evidence": {"source_attempts": error.attempts}}
    return _issue("unsupported" if code == "verification_pending" else "unavailable",
                  messages.get(code, str(error)), code)


def _target_id(target: MarketTarget) -> tuple[str, str, str]:
    return target.type, target.code, target.catalog or ""


def _eligible(target: MarketTarget) -> bool:
    if target.type == "index":
        return target.code in dict(INDEX_CODES)
    if target.type == "stock":
        digits, market = target.code.split(".")
        return is_a_share(digits, market.lower())
    return True


def _invalid_metric(group: MarketGroup, metric: MarketMetric) -> dict[str, Any] | None:
    name, params = metric.name, metric.params
    if not _eligible(group.target) or group.period not in PERIODS or name not in NAMES:
        return _issue("unsupported", "该标的、周期或指标尚未开放。", "unsupported_combination")
    if group.price_basis != "raw" and (group.target.type != "stock" or group.period == "snapshot"
                                      or name in {"vwap", "vwap_deviation_pct"}):
        return _issue("unsupported", "此项需使用发布方原始价格口径。", "price_basis_unsupported")
    if name in SPECIAL_METRICS:
        allowed_range = {"above_ma_ratio": {"n"}, "leaders": {"top_n"}}.get(name, set())
        if params.keys() - allowed_range or any(type(v) is not int or v < 1 for v in params.values()):
            return _issue("invalid_request", "该指标的窗口或排行家数参数无效。", "metric_parameters_invalid")
        return None
    if group.target.catalog == "industry_archive":
        return _issue("unsupported", "行业成分归档不提供该发布方的指数点位。", "index_catalog_required")
    if group.period == "snapshot" and (name not in SNAPSHOT_FIELDS or group.output != "value"):
        return _issue("unsupported", "快照只提供单时点的已核验报价字段。", "snapshot_fields_only")
    if (group.output == "events") != (name == "macd_cross"):
        return _issue("invalid_request", "交叉查询需使用 events 输出并单独分组。", "event_output_invalid")
    if name == "excess_return_pp" and (group.benchmark is None or not _eligible(group.benchmark)):
        return _issue("invalid_request", "相对强弱需要可识别的基准标的。", "benchmark_required")
    if (name in {"vwap", "vwap_deviation_pct"} and group.target.type != "stock"
            or name in {"same_time_volume_ratio", "same_time_amount_ratio", "vwap", "vwap_deviation_pct"}
            and group.period not in {"5m", "15m", "30m", "60m"}):
        return _issue("unsupported", "该标的或周期不适用同刻量价计算。", "intraday_required")
    if name.startswith("boll_"):
        if (params.keys() - {"n", "stddev"} or type(params.get("n", 20)) is not int or params.get("n", 20) != 20
                or type(params.get("stddev", 2)) not in (int, float) or params.get("stddev", 2) != 2):
            return _issue("invalid_request", "当前布林带使用 20 根均线和 2 倍总体标准差。", "metric_parameters_invalid")
        return None
    allowed = {"direction"} if name == "macd_cross" else {"n"} if name in {
        "ma", "ema", "rsi", "atr", "atr_pct", "adx", "plus_di", "minus_di", "max_drawdown_pct",
        "return_pct", "excess_return_pp", "same_time_volume_ratio", "same_time_amount_ratio"} else set()
    if set(params) - allowed or ("n" in params and (type(params["n"]) is not int or params["n"] < 1)):
        return _issue("invalid_request", "该指标的参数名或窗口根数无效。", "metric_parameters_invalid")
    if "direction" in params and params["direction"] not in ("golden", "death", "both"):
        return _issue("invalid_request", "交叉方向应为 golden、death 或 both。", "direction_invalid")
    return None


def _bounds(group: MarketGroup, now: datetime) -> tuple[datetime, datetime | None]:
    known = timestamp(group.known_at) if group.known_at else None
    if known and known > now and group.known_at != now.date().isoformat():
        raise ValueError("指定资料可见时点晚于当前时间")
    known = min(known, now) if known else None
    requested = group.time.at or group.time.end
    if not requested:
        return known or now, known
    end = timestamp(requested)
    if end.date() > now.date() or (len(requested) > 10 and end > now):
        raise ValueError("所问行情时点尚未发生")
    if known and end > known and not (len(requested) == 10 and end.date() == known.date()):
        raise ValueError("所问行情晚于指定的资料可见截止时点")
    return min(end, known or now, now), known


def _preferred_bars(group: MarketGroup, metric: MarketMetric) -> int:
    """以连续交易周期描述优先取得的计算窗口。"""
    warmup = minimum_bars(metric.name, metric.params)
    if metric.name == "macd_cross":
        warmup = 151
    elif metric.name.startswith(("macd_", "kdj_")) or metric.name in {"ppo", "rsi", "ema"}:
        warmup = max(150, warmup)
    extra = 0 if group.time.start else (group.limit or 1) - 1
    return warmup + extra


def _history_start(group: MarketGroup, metric: MarketMetric, end: datetime) -> date:
    """用交易日历换算预热窗口。读满所问周期时只取必要的交易日。"""
    days = get_calendar().verified_days().days
    anchor = timestamp(group.time.start, end=False).date() if group.time.start else end.date()
    if not days or anchor < days[0] or end.date() > days[-1]:
        raise ValueError("可信交易日历没有覆盖所问区间")
    bars = _preferred_bars(group, metric)
    if group.output == "events" and not group.time.start:
        bars += max(0, 500 - ((group.limit or 1) - 1))
    if group.period == "1w":
        trading_weeks = list(dict.fromkeys(d - timedelta(days=d.weekday()) for d in days[:bisect_right(days, anchor)]))
        if not trading_weeks:
            raise ValueError("所问交易周之前没有已核验的交易日")
        return max(days[0], trading_weeks[max(0, len(trading_weeks) - bars - 1)])
    per_day = 1 if group.period == "1d" else 240 // int(str(group.period)[:-1])
    sessions = (bars + per_day - 1) // per_day + (group.period != "1d")
    if metric.name.startswith("same_time_"):
        sessions += int(metric.params.get("n", 20))
    return days[max(0, bisect_right(days, anchor) - sessions)]


@dataclass
class _Bars:
    """同一请求内可复用的标的历史，按所有使用者中最早起点读一次。"""
    target: MarketTarget
    group: MarketGroup
    start: date
    end: datetime
    known: datetime | None
    local_only: bool
    include_partial: bool
    preferred_bars: int
    data: tuple[pd.DataFrame, dict[str, Any]] | None = None
    error: Exception | None = None

    def load(self) -> tuple[pd.DataFrame, dict[str, Any]]:
        if self.error is not None:
            raise self.error
        if self.data is None:
            try:
                frame, evidence = read_bars(self.target.model_dump(exclude_none=True), str(self.group.period),
                                            self.start, self.end, price_basis=self.group.price_basis,
                                            local_only=self.local_only, known_at=self.known, include_partial=self.include_partial,
                                            preferred_bars=self.preferred_bars)
                evidence = dict(evidence)
                if execution_evidence.current_run() is not None:
                    raw = json.loads(frame.to_json(orient="split", date_format="iso", double_precision=15))
                    ref = execution_evidence.record("market_indicator.source", {"target": self.target.model_dump(),
                                                    "period": self.group.period, "source": evidence, "series": raw},
                                                    label="market_indicator_source_bars")
                    evidence["payload_id"] = ref
                frame.attrs["price_unit"] = "元/股" if self.target.type == "stock" else "点"
                frame.attrs["volume_unit"] = evidence.get("volume_unit")
                self.data = frame, evidence
            except (OSError, MySQLError, MarketReadError, ValueError) as error:
                self.error = error
                raise
        return self.data


def _key(target: MarketTarget, group: MarketGroup, end: datetime, known: datetime | None, local: bool) -> tuple[Any, ...]:
    return (*_target_id(target), group.period, group.price_basis, end, known, local)


def _positions(frame: pd.DataFrame, group: MarketGroup, metric: MarketMetric, end: datetime,
               forming: pd.Timestamp | None) -> list[int]:
    """将交付时段与计算预热分开。未收线事件始终只从已收线序列判定。"""
    partial = forming is not None and group.include_partial and group.output != "events"
    ends = frame.index <= pd.Timestamp(end.replace(tzinfo=None))
    if forming is not None:
        ends = (ends & (frame.index != forming)) | ((frame.index == forming) & partial)
    if group.time.start:
        ends &= frame.index >= pd.Timestamp(timestamp(group.time.start, end=False).replace(tzinfo=None))
    positions = ends.nonzero()[0].tolist()
    if group.output == "events" and not group.time.start:
        return positions[-max(500, group.limit or 1):]
    if group.time.mode == "at" and group.output == "value" and positions and group.period != "1w":
        if frame.index[positions[-1]].date() != end.date():
            return []
    if metric.name in {"return_pct", "excess_return_pp", "max_drawdown_pct"}:
        if group.time.start and group.time.mode == "range":
            if group.period == "1d" and positions and (
                    frame.index[positions[0]].date() != timestamp(group.time.start, end=False).date()
                    or frame.index[positions[-1]].date() != end.date()):
                return []
            return positions
        if "n" not in metric.params:
            return []
        return positions[-(int(metric.params["n"]) + (metric.name != "max_drawdown_pct")):]
    if group.output == "value":
        return positions[-1:]
    if group.output == "series" and group.limit:
        return positions[-group.limit:]
    return positions


def _snapshot_metric(metric: str, quote: dict[str, Any], evidence: dict[str, Any], target: MarketTarget) -> dict[str, Any]:
    price_unit = "元/股" if target.type == "stock" else "点"
    unit = {"volume": evidence.get("volume_unit"), "amount": "元", "change_pct": "%", "amplitude_pct": "%",
            "turnover_rate": "%"}.get(metric, price_unit)
    value = quote.get(metric)
    last, prev = quote.get("last_price"), quote.get("prev_close")
    if metric in {"change", "change_pct"} and last is not None and prev and prev > 0:
        value = last - prev if metric == "change" else (last / prev - 1) * 100
    if metric == "amplitude_pct" and prev and prev > 0 and quote.get("high") is not None and quote.get("low") is not None:
        value = (quote["high"] - quote["low"]) / prev * 100
    if value is None or not isfinite(value) or not unit or not quote.get("as_of"):
        return {**_issue("unavailable", "该快照缺少所问字段、可信行情时间或计量单位。", "quote_field_missing"),
                "evidence": evidence}
    return {"status": "ok", "points": [{"as_of": quote["as_of"], "value": float(value), "unit": unit}], "evidence": evidence}


def _total(rows: list[dict[str, Any]]) -> str:
    statuses = {row["status"] for row in rows}
    if len(statuses) == 1:
        return statuses.pop()
    return "partial" if statuses & {"ok", "partial"} else "unavailable"


def fin_base_market_indicator_query(requests: list[dict[str, Any]], *, local_only: bool = False,
                                    local_only_groups: list[int] | None = None) -> dict[str, Any]:
    """查询股票、板块和指数的技术指标、相对涨跌、板块广度及已披露资金和两融。

    适用：问 MACD、金叉、均线、区间涨跌或同刻量额等有明确周期的数值。报价与上述指标同问时也放在一个调用中。
    requests 每组一个标的和周期。现价用 snapshot，MACD 交叉用所问周期和 events 独立成组。
    单查个股报价、估值和公司合计财务用个股基础指标。
    返回所用行情时间、指标单位和实际覆盖。
    """
    if not isinstance(requests, list) or not requests:
        return {"status": "invalid_request", "reason": "requests 必须是非空数组。", "results": []}
    if local_only_groups is not None and (not isinstance(local_only_groups, list) or any(
            type(i) is not int or not 0 <= i < len(requests) for i in local_only_groups)):
        return {"status": "invalid_request", "reason": "仅本地的组序号超出范围。", "results": []}
    local_groups = set(local_only_groups or [])
    now = datetime.now(BEIJING)
    rows: list[dict[str, Any]] = []
    reads: dict[tuple[Any, ...], _Bars] = {}
    work: list[tuple[dict[str, Any], MarketGroup, MarketMetric, datetime, datetime | None]] = []
    for i, raw in enumerate(requests):
        local = local_only or i in local_groups
        try:
            group = MarketGroup.model_validate(raw)
        except ValidationError as exc:
            names = raw.get("metrics") if isinstance(raw, dict) else None
            for entry in names if isinstance(names, list) and names else [{}]:
                rows.append({"request_index": i, "metric": entry.get("name") if isinstance(entry, dict) else None,
                             **_issue("invalid_request", exc.errors(include_input=False)[0]["msg"], "invalid_request")})
            continue
        for m in group.metrics:
            row: dict[str, Any] = {"request_index": i, "target": group.target.model_dump(exclude_none=True), "metric": m.name,
                   "params": dict(m.params), "period": group.period, "price_basis": group.price_basis,
                   "time": group.time.model_dump(exclude_none=True)}
            rows.append(row)
            if problem := _invalid_metric(group, m):
                row.update(problem)
                continue
            try:
                end, known = _bounds(group, now)
            except ValueError as error:
                row.update(_issue("invalid_request", str(error), "invalid_time"))
                continue
            try:
                if m.name not in SPECIAL_METRICS and group.period != "snapshot":
                    start = _history_start(group, m, end)
                    preferred = _preferred_bars(group, m)
                    if m.name.startswith("same_time_"):
                        preferred += int(m.params.get("n", 20)) * (240 // int(str(group.period)[:-1]))
                    targets = [group.target]
                    if m.name == "excess_return_pp" and group.benchmark:
                        targets.append(group.benchmark)
                    for target in targets:
                        key = _key(target, group, end, known, local)
                        if key not in reads:
                            reads[key] = _Bars(target, group, start, end, known, local, group.include_partial, preferred)
                        else:
                            reads[key].start = min(start, reads[key].start)
                            reads[key].include_partial |= group.include_partial
                            reads[key].preferred_bars = max(reads[key].preferred_bars, preferred)
                work.append((row, group, m, end, known))
            except ValueError as error:
                row.update(_failure(error))

    snapshots: dict[tuple[Any, ...], tuple[dict[str, Any], dict[str, Any]] | Exception] = {}
    specials: dict[int, list[tuple[dict[str, Any], MarketMetric]]] = {}
    for row, group, m, end, known in work:
        local = local_only or row["request_index"] in local_groups
        try:
            if m.name in SPECIAL_METRICS:
                specials.setdefault(row["request_index"], []).append((row, m))
                continue
            key = _key(group.target, group, end, known, local)
            if group.period == "snapshot":
                if key not in snapshots:
                    try:
                        quote, proof = read_snapshot(row["target"], end, local_only=local, known_at=known)
                        if execution_evidence.current_run() is not None:
                            ref = execution_evidence.record("market_indicator.source", {"target": row["target"],
                                "period": "snapshot", "source": proof, "quote": quote}, label="market_indicator_snapshot")
                            proof = {**proof, "payload_id": ref}
                        snapshots[key] = quote, proof
                    except (OSError, MySQLError, MarketReadError, ValueError) as error:
                        snapshots[key] = error
                snap = snapshots[key]
                if isinstance(snap, Exception):
                    raise snap
                if group.time.mode == "at" and snap[0].get("as_of") and timestamp(snap[0]["as_of"]).date() != end.date():
                    row.update(_issue("unavailable", "所问日期没有对应的快照。", "quote_day_mismatch"))
                    continue
                row.update(_snapshot_metric(m.name, *snap, group.target))
                continue
            frame, evidence = reads[key].load()
            forming = pd.Timestamp(evidence["forming_at"]) if evidence.get("forming_at") else None
            benchmark, benchmark_evidence = None, None
            if m.name == "excess_return_pp" and group.benchmark:
                benchmark, benchmark_evidence = reads[_key(group.benchmark, group, end, known, local)].load()
            positions = _positions(frame, group, m, end, forming)
            observed = pd.Timestamp(evidence["observed_at"]) if forming is not None and evidence.get("observed_at") else None
            missing_forming = (forming is not None and observed is None and group.include_partial and positions
                               and frame.index[positions[-1]] == forming)
            if missing_forming and group.output == "value":
                row.update(_issue("unavailable", "形成中的这根线缺少已核验的分时观测。", "forming_observation_missing"))
                row["evidence"] = evidence
                continue
            if missing_forming:
                positions = positions[:-1]
            result = compute_metric(m.name, m.params, frame, positions=positions, period=str(group.period),
                                    output=str(group.output), limit=group.limit, benchmark=benchmark,
                                    forming_at=observed if group.include_partial and group.output != "events" else None)
            row.update(result)
            if missing_forming and group.output == "series":
                row["status"] = "partial" if any(p.get("value") is not None for p in row["points"]) else "unavailable"
                row["reason"] = "形成中的这根线缺少已核验的分时观测。"
                row["reason_code"] = "forming_observation_missing"
            row["evidence"] = {**evidence, **result.get("evidence", {}), "basis": group.price_basis}
            if group.output == "events" and not group.time.start:
                row["evidence"]["search_limit"] = "本次向前最多核对 500 根已收线"
                if not row["points"] and row.get("status") == "ok":
                    row.update(status="unavailable", reason="已核对的最近 500 根内没有符合方向的交叉，更早时段未核对。")
            if benchmark_evidence is not None and group.benchmark is not None:
                row["evidence"]["benchmark"] = {**benchmark_evidence, "target": group.benchmark.model_dump(exclude_none=True)}
        except (OSError, MySQLError, MarketReadError, ValueError) as error:
            row.update(_failure(error))

    special_sources: dict[Any, Any] = {}
    for i, items in specials.items():
        group = MarketGroup.model_validate(requests[i])
        end, known = _bounds(group, now)
        try:
            values = read_special(group.target.model_dump(exclude_none=True), [m.model_dump() for _, m in items],
                                  period=str(group.period), start=timestamp(group.time.start, end=False).date() if group.time.start else None,
                                  end=end, known_at=known, local_only=local_only or i in local_groups, output=str(group.output),
                                  limit=group.limit, latest=group.time.mode == "latest", shared=special_sources)
            if len(values) != len(items):
                raise ValueError("专项指标回执数量与请求不符")
            for (row, _), value in zip(items, values):
                row.update(value)
        except (OSError, MySQLError, MarketReadError, ValueError) as error:
            for row, _ in items:
                row.update(_failure(error))
    return {"status": _total(rows), "results": rows, "checked_at": now.isoformat()}
