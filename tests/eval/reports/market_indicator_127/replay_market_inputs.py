"""离线复算 Spec 127 的公开行情验收附件，仅需 Python 标准库。"""
from __future__ import annotations

import csv
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from math import isclose
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any


ROOT = Path(__file__).resolve().parent


def read_rows(case: dict[str, Any]) -> list[dict[str, str]]:
    """检查附件字节哈希、行数和时间顺序再读取。"""
    receipt = case["input"]
    path = ROOT / receipt["file"]
    content = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(content).hexdigest() != receipt["sha256"]:
        raise ValueError(f"{path.name} 与留存版本不同")
    with path.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    stamps = [datetime.fromisoformat(row["bar_end"]) for row in rows]
    if len(rows) != receipt["rows"] or stamps != sorted(set(stamps)):
        raise ValueError(f"{path.name} 的时标或长度不同")
    return rows


def ema(values: list[float], n: int) -> list[float]:
    """以最初 N 个有效价格的均值作种子，仅返回从种子开始的有效值。"""
    series = [fmean(values[:n])]
    for value in values[n:]:
        series.append(series[-1] + 2 / (n + 1) * (value - series[-1]))
    return series


def macd(closes: list[float]) -> tuple[float, float]:
    """每次仅取本次截止点的最近 150 根，独立复算两条线。"""
    values = closes[-150:]
    if len(values) < 34:
        raise ValueError("MACD 预热不足")
    dif = [fast - slow for fast, slow in zip(ema(values, 12)[14:], ema(values, 26), strict=True)]
    return dif[-1], ema(dif, 9)[-1]


def rsi(closes: list[float], n: int) -> float:
    """分别平滑正负涨跌，再计算 RSI。"""
    delta = [b - a for a, b in zip(closes, closes[1:])]
    gain = fmean(max(x, 0.0) for x in delta[:n])
    loss = fmean(max(-x, 0.0) for x in delta[:n])
    for x in delta[n:]:
        gain = (gain * (n - 1) + max(x, 0.0)) / n
        loss = (loss * (n - 1) + max(-x, 0.0)) / n
    return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)


def compare(name: str, actual: float, expected: float) -> None:
    if not isclose(actual, expected, rel_tol=1e-11, abs_tol=1e-10):
        raise ValueError(f"{name} 复算 {actual}，留存 {expected}")
    print(f"{name} = {actual:.4f}")


def replay_morning(rows: list[dict[str, str]]) -> dict[str, float]:
    """核齐 21 个早盘的 12 个五分钟时标，分别复算金额倍数和当日均价。"""
    days: dict[date, dict[time, dict[str, str]]] = defaultdict(dict)
    for row in rows:
        at = datetime.fromisoformat(row["bar_end"])
        days[at.date()][at.time()] = row
    slots = {(datetime(2000, 1, 1, 9, 30) + timedelta(minutes=i)).time() for i in range(5, 61, 5)}
    if len(days) != 21 or any(set(bars) != slots for bars in days.values()):
        raise ValueError("当日或历史同刻的五分钟行情不完整")
    amounts = [sum(float(v["amount_cny"]) for v in bars.values()) for bars in days.values()]
    shares = sum(int(v["volume_shares"]) for v in days[max(days)].values())
    return {"same_time_amount_ratio": amounts[-1] / fmean(amounts[:-1]), "vwap": amounts[-1] / shares}


def replay_weekly(rows: list[dict[str, str]], evidence: dict[str, Any]) -> dict[str, float]:
    """按实际有交易的周检查预热根数、收盘时标及短周数，再复算末周。"""
    sessions = [[date.fromisoformat(v) for v in row["session_dates"].split()] for row in rows]
    weeks = [days[0].isocalendar()[:2] for days in sessions]
    if len(weeks) != evidence["closed_weeks"] or weeks != sorted(set(weeks)):
        raise ValueError("已收交易周数量或顺序不符")
    for row, days in zip(rows, sessions, strict=True):
        end = datetime.fromisoformat(row["bar_end"])
        if (days != sorted(set(days)) or end.date() != days[-1] or end.time() != time(15)
                or any(d.isocalendar()[:2] != end.date().isocalendar()[:2] for d in days)):
            raise ValueError("周线与该周交易日不符")
    if (sum(map(len, sessions)) != evidence["sessions"]
            or sum(len(d) < 5 for d in sessions) != evidence["short_weeks"]):
        raise ValueError("交易日历复核数不符")
    prices = [float(row["close_cny"]) for row in rows]
    return {"ma": fmean(prices[-5:]), "rsi": rsi(prices[-150:], 14),
            "boll_upper": fmean(prices[-20:]) + 2 * pstdev(prices[-20:])}


def replay_previous_weekly(rows: list[dict[str, str]], previous: dict[str, Any]) -> None:
    """核对旧版起始周和相同收盘终点，独立重算原预热下的结果。"""
    old_rows = rows[-previous["calendar_check"]["closed_weeks"]:]
    if (old_rows[0]["bar_end"] != previous["first_bar_end"]
            or old_rows[-1]["bar_end"] != previous["last_bar_end"]):
        raise ValueError("旧版对照的交易周起止与留存证据不符")
    for name, value in replay_weekly(old_rows, previous["calendar_check"]).items():
        compare(f"A09 旧版对照 {name}", value, previous["values"][name])


def replay_partial(rows: list[dict[str, str]], expected: list[dict[str, Any]]) -> None:
    """按真实五分钟子线历史回放暂态与收线，同时保持确认事件只使用已收线。"""
    quarters: dict[datetime, list[tuple[datetime, float]]] = defaultdict(list)
    for row in rows:
        at = datetime.fromisoformat(row["bar_end"])
        quarters[at + timedelta(minutes=(-at.minute) % 15)].append((at, float(row["close_cny"])))
    for end, bars in quarters.items():
        if [t for t, _ in bars] != [end - timedelta(minutes=x) for x in (10, 5, 0)]:
            raise ValueError("15 分钟线缺少构成它的五分钟子线")
    ends = list(quarters)
    closes = [bars[-1][1] for bars in quarters.values()]
    golden = ""
    previous = macd(closes[:34])
    for i in range(34, len(closes) - 1):
        current = macd(closes[:i + 1])
        if previous[0] <= previous[1] and current[0] > current[1]:
            golden = ends[i].isoformat()
        previous = current
    for (at, price), receipt in zip(quarters[ends[-1]], expected, strict=True):
        closed = at == ends[-1]
        dif, dea = macd([*closes[:-1], price])
        if closed and previous[0] <= previous[1] and dif > dea:
            golden = at.isoformat()
        if (at.isoformat() != receipt["as_of"] or ends[-1].isoformat() != receipt["bar_end"]
                or ("closed" if closed else "forming") != receipt["bar_state"] or golden != receipt["last_golden_cross"]):
            raise ValueError("临时根、收线或最近确认金叉的时点不符")
        compare(f"A10 {at:%H:%M} DIF", dif, receipt["macd_dif"])
        compare(f"A10 {at:%H:%M} DEA", dea, receipt["macd_dea"])


def main() -> None:
    """逐项比对执行回执中的未舍入数值，任一差异使进程失败。"""
    cases = json.loads((ROOT / "market-inputs.json").read_text(encoding="utf-8"))["cases"]
    dif, dea = macd([float(v["close_cny"]) for v in read_rows(cases["A01"])])
    weekly = read_rows(cases["A09"])
    if len(weekly) != 150 or cases["A09"]["action_points"]["rsi"]["actual_samples"] != len(weekly):
        raise ValueError("当前样本预热应取最近 150 个有交易且已收线的自然周")
    values = {"A01": {"macd_dif": dif, "macd_dea": dea}, "A05": replay_morning(read_rows(cases["A05"])),
              "A09": replay_weekly(weekly, cases["A09"]["calendar_check"])}
    for code, metrics in values.items():
        for name, value in metrics.items():
            compare(f"{code} {name}", value, cases[code]["action_points"][name]["value"])
    replay_previous_weekly(weekly, cases["A09"]["previous_version"])
    replay_partial(read_rows(cases["A10"]), cases["A10"]["replay_points"])


if __name__ == "__main__":
    main()
