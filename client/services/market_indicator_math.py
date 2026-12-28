"""Spec 127：只从已对齐的真实行情列复算指定字段，缺少的交易时段保留缺口。"""
from __future__ import annotations

from collections.abc import Sequence
from math import isfinite
from typing import Any

import numpy as np
import pandas as pd

from client.domain.strategies import indicators


_RAW_FIELDS = {
    "last_price": "close", "open": "open", "high": "high", "low": "low", "close": "close",
    "prev_close": "prev_close", "volume": "volume", "amount": "amount", "turnover_rate": "turnover_rate",
}
_MACD = ("macd_dif", "macd_dea", "macd_hist")
_BOLL = ("boll_mid", "boll_upper", "boll_lower")
_KDJ = ("kdj_k", "kdj_d", "kdj_j")
_DMI = ("plus_di", "minus_di", "adx")
_RANGE = {"return_pct", "excess_return_pp", "max_drawdown_pct"}
_RATIOS = {"same_time_volume_ratio", "same_time_amount_ratio"}
_INTRADAY = _RATIOS | {"vwap", "vwap_deviation_pct"}
_CHANGES = {"change", "change_pct", "amplitude_pct"}
_TECHNICAL = {"ma", "ema", "rsi", "ppo", "atr", "atr_pct", *_MACD, *_BOLL, *_KDJ, *_DMI}
BAR_METRICS = frozenset(_RAW_FIELDS) | _RANGE | _INTRADAY | _CHANGES | _TECHNICAL | {"macd_cross"}
_PERCENT = {"return_pct", "max_drawdown_pct", "turnover_rate", "change_pct", "amplitude_pct",
            "ppo", "atr_pct", "plus_di", "minus_di", "vwap_deviation_pct"}
_FORMULAS = {
    **dict.fromkeys(_MACD + ("macd_cross",), "快慢 EMA(12,26) 之差为 DIF，DEA 为 DIF 的 EMA(9)，柱为两线差的两倍"),
    **dict.fromkeys(_KDJ, "按 9 根区间求 RSV，初始 K=D=50，依次按前值 2/3 与本值 1/3 平滑，J=3K−2D"),
    **dict.fromkeys(_BOLL, "20 根收盘价均值及上下两倍总体标准差"),
    **dict.fromkeys(_DMI, "方向移动与真实波幅取窗口算术平均，ADX 为方向差比率的窗口算术平均"),
    "ma": "最近 N 根收盘价的算术平均", "ema": "以首 N 根均值起算，后续权重为 2/(N+1)",
    "rsi": "以首 N 次涨跌的均值起算，按项目 RSI 平滑后续涨跌",
    "ppo": "快慢 EMA(12,26) 之差除以慢 EMA，乘 100",
    "atr": "高低差与高低到前收的最大距离的 N 根平均", "atr_pct": "ATR 除以同根收盘价，乘 100",
    "return_pct": "终点收盘除以起点收盘，减一后乘 100",
    "excess_return_pp": "相同起止时刻的标的涨跌幅减基准涨跌幅",
    "max_drawdown_pct": "依收盘时间顺序追踪历史峰值，取峰至后续谷的最大百分比跌幅",
    "same_time_amount_ratio": "当日开盘至同刻的成交额，除以前 N 个交易日同时段成交额均值",
    "same_time_volume_ratio": "当日开盘至同刻的成交量，除以前 N 个交易日同时段成交量均值",
    "vwap": "开盘至所问时点的累计成交额（元）除以累计成交量（股）",
    "vwap_deviation_pct": "同刻未复权价相对当日累计成交均价的百分比偏离",
    "change": "同刻价格减官方前收", "change_pct": "同刻价格相对官方前收的百分比变化",
    "amplitude_pct": "当根最高与最低之差除以官方前收，乘 100",
}


def _n(name: str, params: dict[str, Any]) -> int:
    default = 14 if name in {"rsi", "atr", "atr_pct", *_DMI} else 20
    value = params.get("n", default)
    if type(value) is not int or value <= 0:
        raise ValueError("指标窗口 n 须为正整数")
    return value


def minimum_bars(name: str, params: dict[str, Any]) -> int:
    """返回最少输入根数，盘中同刻倍数还须另按交易日和时段展开。"""
    n = _n(name, params)
    if name in _MACD or name == "macd_cross":
        return 35 if name == "macd_cross" else 34
    if name in {"ma", "ema"}:
        return n
    if name in {"atr", "atr_pct", "rsi", "plus_di", "minus_di"}:
        return n + 1
    if name == "adx":
        return 2 * n
    if name in _BOLL:
        return 20
    if name in _KDJ:
        return 9
    if name == "ppo":
        return 26
    if name in _RANGE:
        return n + int(name != "max_drawdown_pct") if "n" in params else 2
    return 1


def _stamp(value: pd.Timestamp) -> str:
    """把行情坐标表示为带北京时间偏移的回执时刻。"""
    return value.tz_localize("Asia/Shanghai").isoformat()


def _unit(name: str, frame: pd.DataFrame) -> str:
    if name in _PERCENT:
        return "%"
    if name in _RATIOS:
        return "倍"
    if name in _KDJ or name in {"rsi", "adx"}:
        return "无量纲"
    if name == "excess_return_pp":
        return "百分点"
    if name == "amount":
        return "元"
    if name == "volume":
        return str(frame.attrs.get("volume_unit", "股"))
    if name == "vwap":
        return "元/股"
    return str(frame.attrs.get("price_unit", "元/股"))


def _reading(value: float | None, actual: int, required: int, *, reason: str = "",
             **evidence: Any) -> dict[str, Any]:
    """数值与其实际输入规模一同返回，未定义的结果保持为空。"""
    return {"value": value, "actual_samples": actual, "required_samples": required,
            **({"reason": reason} if reason else {}), **evidence}


def _kdj(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> tuple[float, float, float]:
    k = d = 50.0
    for pos in range(8, len(close)):
        top = high[pos - 8:pos + 1].max()
        bottom = low[pos - 8:pos + 1].min()
        if top == bottom:
            if pos == len(close) - 1:
                return np.nan, np.nan, np.nan
            # 分母为零使该段平滑中断，下一个有效 RSV 从约定的初始种子重算。
            k = d = 50.0
            continue
        rsv = (close[pos] - bottom) / (top - bottom) * 100
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
    return k, d, 3 * k - 2 * d


def _chart_value(name: str, fields: dict[str, np.ndarray], n: int) -> float:
    """按已验证的连续片段计算末点，原始精度一直保留到展示。"""
    close = fields["close"]
    if name in _MACD:
        return float(indicators.macd(close)[_MACD.index(name)][-1])
    if name in _BOLL:
        return float(indicators.bollinger(close)[_BOLL.index(name)][-1])
    if name == "ema":
        return float(indicators.ema(close, n)[-1])
    if name == "ma":
        return float(close[-n:].mean())
    if name == "rsi":
        return float(indicators.rsi(close, n)[-1])
    if name == "ppo":
        slow = indicators.ema(close, 26)[-1]
        return float((indicators.ema(close, 12)[-1] - slow) / slow * 100)
    high, low = fields["high"], fields["low"]
    if name in _KDJ:
        return float(_kdj(high, low, close)[_KDJ.index(name)])
    if name in _DMI:
        return float(indicators.adx(high, low, close, n)[_DMI.index(name)][-1])
    atr = indicators.atr(high, low, close, n)[-1]
    return float(atr / close[-1] * 100 if name == "atr_pct" else atr)


def _number_column(frame: pd.DataFrame, key: str) -> np.ndarray:
    if key not in frame:
        return np.full(len(frame), np.nan)
    values = frame[key].to_numpy(dtype=float, na_value=np.nan)
    valid = values >= 0 if key in {"volume", "amount", "turnover_rate"} else values > 0
    return np.where(np.isfinite(values) & valid, values, np.nan)


class _Calculation:
    """固定一次查询观测与数据版本，仅为所问字段准备输入列。"""

    def __init__(self, name: str, params: dict[str, Any], frame: pd.DataFrame, period: str,
                 benchmark: pd.DataFrame | None, forming_at: pd.Timestamp | None) -> None:
        self.name, self.params, self.n = name, params, _n(name, params)
        self.frame, self.index, self.period = frame, frame.index, period
        self.unit, self.benchmark = _unit(name, frame), benchmark
        self.observed = pd.Timestamp(forming_at) if forming_at is not None else None
        if self.observed is not None and self.observed.tzinfo is not None:
            self.observed = self.observed.tz_convert("Asia/Shanghai").tz_localize(None)
        self.forming = len(self.index) - 1 if self.observed is not None else None
        if self.observed is not None and (self.observed > self.index[-1]
                or len(self.index) > 1 and self.observed <= self.index[-2]):
            raise ValueError("形成中观测应属于最后一根行情的区间")
        self.columns: dict[str, np.ndarray] = {}
        self.required = minimum_bars(name, params)
        self.fields = ("high", "low", "close") if name in {*_KDJ, *_DMI, "atr", "atr_pct"} else ("close",)
        self.runs = np.array([], dtype=int)
        if name in _TECHNICAL or name == "macd_cross":
            valid = np.logical_and.reduce([np.isfinite(self.column(key)) for key in self.fields])
            if "high" in self.fields:
                valid &= (self.column("low") <= self.column("close")) & (self.column("close") <= self.column("high"))
            indices = np.arange(len(self.index))
            self.runs = indices - np.maximum.accumulate(np.where(valid, -1, indices))
        self.macd: dict[int, tuple[float, float]] = {}

    def column(self, key: str) -> np.ndarray:
        if key not in self.columns:
            self.columns[key] = _number_column(self.frame, key)
        return self.columns[key]

    def point(self, pos: int, result: dict[str, Any]) -> dict[str, Any]:
        stamp = self.index[pos]
        forming = pos == self.forming
        return {"as_of": _stamp(self.observed if forming else stamp), "bar_end": _stamp(stamp),
                "bar_state": "forming" if forming else "closed", "unit": self.unit, **result}

    def technical(self, pos: int) -> dict[str, Any]:
        recursive = self.name in {*_MACD, *_KDJ, "ppo", "rsi", "ema"}
        cap = max(150, self.required) if recursive else self.required
        actual = min(int(self.runs[pos]), cap)
        if actual < self.required:
            return _reading(None, actual, self.required, reason=f"需要连续 {self.required} 根有效行情，实际 {actual} 根")
        start = pos - actual + 1
        cols = {key: self.column(key)[start:pos + 1] for key in self.fields}
        value = _chart_value(self.name, cols, self.n)
        if not isfinite(value):
            return _reading(None, actual, self.required, reason="该窗口指标分母为零，数值未定义")
        forming = int(pos == self.forming)
        return _reading(value, actual, self.required, input_start=_stamp(self.index[start]),
                        closed_samples=actual - forming, forming_samples=forming)

    def basic(self, pos: int) -> dict[str, Any]:
        name = self.name
        if name in _RAW_FIELDS:
            value = self.column(_RAW_FIELDS[name])[pos]
        elif name == "amplitude_pct":
            value = (self.column("high")[pos] - self.column("low")[pos]) / self.column("prev_close")[pos] * 100
        else:
            value = self.column("close")[pos] - self.column("prev_close")[pos]
            if name == "change_pct":
                value = value / self.column("prev_close")[pos] * 100
        if not isfinite(value):
            return _reading(None, 0, 1, reason="缺少该时点的有效行情字段或官方前收")
        return _reading(float(value), 1, 1)

    def interval(self, first: int, pos: int) -> dict[str, Any]:
        drawdown = self.name == "max_drawdown_pct"
        if "n" in self.params:
            first = pos - self.n + int(drawdown)
        required = pos - first + 1 if drawdown else 2
        if first < 0 or (first == pos and not drawdown):
            return _reading(None, 1, max(2, required), reason="涨跌或回撤需要所问窗口的起点和终点")
        closes = self.column("close")[first:pos + 1]
        proof: dict[str, Any] = {"start": _stamp(self.index[first]), "end": _stamp(self.index[pos])}
        if drawdown:
            actual = int(np.isfinite(closes).sum())
            if actual < required:
                return _reading(None, actual, required, reason="回撤窗口内缺少有效收盘价", **proof)
            peaks = np.maximum.accumulate(closes)
            losses = (peaks - closes) / peaks * 100
            trough = int(losses.argmax())
            peak = int(closes[:trough + 1].argmax())
            return _reading(float(losses[trough]), actual, required, peak_at=_stamp(self.index[first + peak]),
                            trough_at=_stamp(self.index[first + trough]), **proof)
        endpoints = closes[[0, -1]]
        actual = int(np.isfinite(endpoints).sum())
        if actual != 2:
            return _reading(None, actual, 2, reason="所问窗口缺少起止端点收盘", **proof)
        value = (endpoints[-1] / endpoints[0] - 1) * 100
        proof.update(start_close=float(endpoints[0]), end_close=float(endpoints[1]))
        if self.name == "excess_return_pp":
            if self.benchmark is None or "close" not in self.benchmark:
                return _reading(None, 0, 2, reason="缺少指定基准的收盘证据", **proof)
            dates = self.index[[first, pos]]
            other = _number_column(self.benchmark.reindex(dates), "close")
            if not np.isfinite(other).all():
                return _reading(None, int(np.isfinite(other).sum()), 2, reason="基准缺少同一时刻的端点", **proof)
            proof.update(benchmark_start_close=float(other[0]), benchmark_end_close=float(other[1]))
            value -= (other[1] / other[0] - 1) * 100
        return _reading(float(value), 2, 2, **proof)

    def intraday(self, pos: int) -> dict[str, Any]:
        if self.period not in {"5m", "15m", "30m", "60m"}:
            return _reading(None, 0, 1, reason="盘中累计指标需要可核对的分钟线")
        end = self.index[pos]
        step = int(self.period[:-1])
        offsets = [v for start in (570, 780) for v in range(start + step, start + 121, step)
                   if v <= end.hour * 60 + end.minute]
        if not offsets or offsets[-1] != end.hour * 60 + end.minute:
            return _reading(None, 0, 1, reason="截止时刻不在该分钟周期的交易时段")
        ratio = self.name in _RATIOS
        if ratio and pos == self.forming and self.observed != end:
            return _reading(None, 0, self.n + 1, reason="历史已收分钟线无法验证与临时根完全相同的截止秒")
        days = self.index[:pos + 1].normalize().unique()[-(self.n + 1 if ratio else 1):]
        keys = (("volume",) if self.name == "same_time_volume_ratio" else ("amount",)) if ratio else ("amount", "volume")
        totals = []
        missing = []
        for day in days:
            stamps = day + pd.to_timedelta(offsets, unit="min")
            locations = self.index.get_indexer(stamps)
            if (locations < 0).any() or any(not np.isfinite(self.column(k)[locations]).all() for k in keys):
                missing.append(str(day.date()))
            else:
                totals.append([float(self.column(k)[locations].sum()) for k in keys])
        required = self.n + 1 if ratio else 1
        counts: dict[str, Any] = {"valid_days": len(totals), "expected_days": required, "bars_per_day": len(offsets)}
        if len(totals) != required:
            return _reading(None, len(totals), required, reason="所问交易日的同刻区间覆盖不足",
                            missing_dates=missing, **counts)
        if ratio:
            denominator = float(np.mean([day[0] for day in totals[:-1]]))
            if denominator == 0:
                return _reading(None, required, required, reason="历史同刻均值为零", **counts)
            return _reading(totals[-1][0] / denominator, required, required, current_total=totals[-1][0],
                            historical_mean=denominator, **counts)
        amount, shares = totals[-1]
        if shares == 0:
            return _reading(None, 1, 1, reason="当日累计成交量为零", **counts)
        vwap = amount / shares
        if self.name == "vwap_deviation_pct":
            close = self.column("close")[pos]
            if not isfinite(close) or vwap <= 0:
                return _reading(None, 1, 1, reason="缺有效同刻原价或均价为零", **counts)
            value = (close / vwap - 1) * 100
        else:
            value = vwap
        return _reading(float(value), 1, 1, amount=amount, volume=shares, **counts)

    def lines(self, pos: int) -> tuple[float, float] | None:
        if pos < 0 or self.runs[pos] < 34:
            return None
        if pos not in self.macd:
            count = min(int(self.runs[pos]), 150)
            dif, dea, _ = indicators.macd(self.column("close")[pos - count + 1:pos + 1])
            self.macd[pos] = float(dif[-1]), float(dea[-1])
        return self.macd[pos]

    def events(self, positions: Sequence[int], limit: int | None) -> dict[str, Any]:
        direction = self.params.get("direction", "both")
        if direction not in ("golden", "death", "both"):
            raise ValueError("MACD 交叉方向须为 golden、death 或 both")
        points, gaps = [], []
        closed = [p for p in positions if self.forming is None or p < self.forming]
        if not closed:
            return {"status": "unavailable", "reason": "所问窗口没有已收线", "points": [], "evidence": {}}
        for pos in range(closed[-1], closed[0] - 1, -1):
            before, after = self.lines(pos - 1), self.lines(pos)
            if before is None or after is None:
                gaps.append(_stamp(self.index[pos]))
                continue
            kind = ""
            if before[0] <= before[1] and after[0] > after[1]:
                kind = "golden"
            elif before[0] >= before[1] and after[0] < after[1]:
                kind = "death"
            if kind and direction in ("both", kind):
                count = min(int(self.runs[pos]), 151)
                event = self.point(pos, _reading(None, count, 35))
                event.update(value=kind, unit="次", direction=kind,
                             previous={"bar_end": _stamp(self.index[pos - 1]), "dif": before[0], "dea": before[1]},
                             current={"bar_end": _stamp(self.index[pos]), "dif": after[0], "dea": after[1]})
                points.append(event)
                if limit is not None and len(points) == limit:
                    break
        points.reverse()
        evidence = {"formula": _FORMULAS[self.name], "direction": direction, "count": len(points),
                    "search_start": _stamp(self.index[pos]), "search_end": _stamp(self.index[closed[-1]]),
                    "missing_comparisons": list(reversed(gaps))}
        if gaps:
            return {"status": "partial" if points else "unavailable", "reason": "搜索窗口缺少交叉前后有效对照",
                    "points": points, "evidence": evidence}
        return {"status": "ok", "points": points, "evidence": evidence}


def compute_metric(name: str, params: dict[str, Any], frame: pd.DataFrame, *, positions: list[int],
                   period: str, output: str, limit: int | None, benchmark: pd.DataFrame | None = None,
                   forming_at: pd.Timestamp | None = None) -> dict[str, Any]:
    """在请求点上按同一行情版本计算一个指标，输入坐标是北京时间的应有收线时刻。"""
    if name not in BAR_METRICS:
        return {"status": "unsupported", "points": [], "reason": "尚未支持该行情指标", "evidence": {}}
    if output not in {"value", "series", "events"} or (name == "macd_cross") != (output == "events"):
        raise ValueError("数值和交叉事件需要匹配的输出形式")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("交付行数须为正整数")
    if (not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is not None
            or not frame.index.is_monotonic_increasing or not frame.index.is_unique or frame.index.hasnans):
        raise ValueError("行情须使用严格递增、唯一的北京时间收线时刻")
    if any(p < 0 or p >= len(frame) for p in positions) or positions != sorted(set(positions)):
        raise ValueError("交付位置须在输入范围内且严格递增")
    if not positions:
        return {"status": "unavailable", "points": [], "reason": "所问窗口缺少可核验的行情", "evidence": {}}
    metric = _Calculation(name, params, frame, period, benchmark, forming_at)
    if metric.forming is not None and positions[-1] > metric.forming:
        raise ValueError("请求位置超出形成中行情的观测时点")
    if output == "events":
        return metric.events(positions, limit)
    selected = positions[-1:] if output == "value" else (positions[-limit:] if limit else positions)
    points = []
    for pos in selected:
        if name in _TECHNICAL:
            reading = metric.technical(pos)
        elif name in _INTRADAY:
            reading = metric.intraday(pos)
        elif name in _RANGE:
            reading = metric.interval(positions[0], pos)
        else:
            reading = metric.basic(pos)
        points.append(metric.point(pos, reading))
    filled = [p for p in points if p["value"] is not None]
    evidence = {"formula": _FORMULAS.get(name, "直接读取经核验的同口径行情字段"),
                "required_samples": points[-1]["required_samples"], "actual_samples": points[-1]["actual_samples"],
                "requested_points": len(points), "valid_points": len(filled)}
    if len(filled) == len(points):
        return {"status": "ok", "points": points, "evidence": evidence}
    reason = next(p["reason"] for p in points if p["value"] is None)
    return {"status": "partial" if filled else "unavailable", "reason": reason, "points": points, "evidence": evidence}
