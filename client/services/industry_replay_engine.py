"""用冻结通达信、申万二级及当日证券状态比较 Spec 119 两套行业选股。"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
import gzip
import json

import numpy as np
import pandas as pd

from client.services.factor_research_inputs import ExtendedPriceHistory, to_bar
from client.services.factor_research_run import _adjusted, _raw_reason
from client.services.factor_selection import REFERENCE_SELECTION_KEYS, equal_weight_scores, screen_factor_values
from client.services.impact_selection import _BOARD_SESSIONS, _industry_strength
from client.services.tdx_file_parser import apply_qfq

ALTERNATIVE_KEYS = ("reversal_5d", "low_bias_20d")
GROUPS = {"ten": REFERENCE_SELECTION_KEYS, "two": ALTERNATIVE_KEYS}
PLACE_COUNT = 5
INDUSTRY_COUNT = 3
PER_INDUSTRY = 15
HOLDINGS = (1, 5, 10)
Progress = Callable[[int, int], None]


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def _read_prices(root: Path, symbols: set[str] | None = None) -> dict[str, dict[str, Any]]:
    with gzip.open(root / "tdx_inputs.json.gz", "rt", encoding="utf-8") as file:
        records = (json.loads(line) for line in file)
        return {code: source for code, source in records if symbols is None or code in symbols}


def _industry_records(root: Path) -> tuple[pd.DataFrame, dict[str, str]]:
    """载入申万官方计入、更新时间及 2021 版行业层级。"""
    history = pd.read_excel(root / "sw_agent.xls", dtype={"股票代码": str, "行业代码": str})
    history = history.rename(columns={"股票代码": "symbol", "行业代码": "code", "计入日期": "effective", "更新日期": "updated"})
    history[["effective", "updated"]] = history[["effective", "updated"]].apply(pd.to_datetime)
    history = history.sort_values(["symbol", "effective", "updated"])
    if history.duplicated(["symbol", "effective", "updated"], keep=False).any():
        collisions = history.groupby(["symbol", "effective", "updated"]).code.nunique()
        if (collisions > 1).any():
            raise ValueError("同一生效及更新时刻存在冲突行业")
    levels = pd.read_excel(root / "sw_codes.xls", dtype={"行业代码": str})
    known = levels.set_index("行业代码")["二级行业名称"].dropna().to_dict()
    return history, known


def _industry_at(history: pd.DataFrame, levels: dict[str, str], signal: str) -> pd.DataFrame:
    """按收盘时点的计入与更新时间选取有证据的二级行业。"""
    cutoff = pd.Timestamp(f"{signal} 15:00")
    rows = history[history.effective.le(cutoff) & history.updated.le(cutoff)]
    membership = rows.drop_duplicates("symbol", keep="last").set_index("symbol")
    return membership.assign(name=membership.code.map(levels)).dropna(subset=["name"])


def _changes_by_day(root: Path) -> dict[str, dict[str, str]]:
    basic = pd.read_csv(root / "baostock_basic.csv", dtype=str, keep_default_na=False)
    securities = {
        f"{row.code[3:]}.{row.code[:2].upper()}": {"listed": row.ipoDate, "delisted": row.outDate}
        for row in basic.itertuples(index=False)
        if row.type == "1" and row.ipoDate
    }
    events = _json(root / "bse_lifecycle.json")
    securities.update({code: {"delisted": event["delisted"]} for code, event in events.items() if event.get("delisted")})
    return securities


class BoardPrices:
    """对各信号日使用共同前复权基准，缓存证券在相邻除权事件间的收盘矩阵列。"""

    def __init__(self, sources: dict[str, dict[str, Any]], days: tuple[str, ...]) -> None:
        self.sources = sources
        self.days = days
        self.codes = tuple(sources)
        self.index = {day: i for i, day in enumerate(days)}
        self.close = np.full((len(days), len(sources)), np.nan)
        self.amount = self.close.copy()
        self.events: dict[int, tuple[str, ...]] = {}
        self.cache: dict[int, tuple[int, np.ndarray]] = {}
        for col, source in enumerate(sources.values()):
            actions = source["actions"]
            if actions is None:
                continue
            for day, fields in source["bars"].items():
                _, _, _, close, shares, amount = fields
                if not close or close <= 0 or not shares or shares <= 0:
                    continue
                ix = self.index[day]
                self.close[ix, col] = close
                if amount is not None and amount > 0:
                    self.amount[ix, col] = amount
            if actions:
                self.events[col] = tuple(
                    date(row["year"], row["month"], row["day"]).isoformat() for row in actions
                )

    def quotes(self, signal: str) -> tuple[tuple[date, ...], pd.DataFrame]:
        """只用信号收盘时已生效除权复算行业的 91 日收盘和成交额。"""
        end = self.index[signal] + 1
        start = end - _BOARD_SESSIONS
        closes = self.close[start:end].copy()
        amounts = self.amount[start:end]
        for col, events in self.events.items():
            prefix = bisect_right(events, signal)
            if prefix == 0 or events[prefix - 1] <= self.days[start]:
                continue
            cached = self.cache.get(col)
            if not cached or cached[0] != prefix:
                row = self.sources[self.codes[col]]
                adjusted = apply_qfq(
                    [to_bar(day, row["bars"][day]) for day in sorted(row["bars"])],
                    row["actions"], as_of=date.fromisoformat(signal),
                )
                prices = self.close[:, col].copy()
                for bar in adjusted:
                    ix = self.index[bar.trade_date.isoformat()]
                    if np.isfinite(prices[ix]):
                        prices[ix] = bar.close_price if bar.close_price > 0 else np.nan
                cached = (prefix, prices)
                self.cache[col] = cached
            closes[:, col] = cached[1][start:end]
        calendar = tuple(map(date.fromisoformat, self.days[start:end]))
        quotes = pd.DataFrame({
            "trade_date": np.repeat(calendar, len(self.codes)),
            "stock_code": np.tile(self.codes, _BOARD_SESSIONS),
            "close_price": closes.ravel(),
            "amount": amounts.ravel(),
        })
        return calendar, quotes


def prepare_boards(root: Path, progress: Progress | None = None) -> None:
    """冻结榜单日期、行业候选与需核验证券状态的证券集合。"""
    schedule = _json(root / "schedule.json")
    sources = _read_prices(root)
    dates = tuple(schedule["days"])
    prices = BoardPrices(sources, dates)
    history, levels = _industry_records(root)
    securities = _changes_by_day(root)
    board_days = {}
    requests: dict[str, list[str]] = defaultdict(list)
    total = sum(len(segment["signals"]) for segment in schedule["segments"])
    for segment in schedule["segments"]:
        for signal in segment["signals"]:
            if progress:
                progress(len(board_days), total)
            membership = _industry_at(history, levels, signal).name.to_dict()
            members: dict[str, list[str]] = defaultdict(list)
            counts: dict[str, Counter[str]] = defaultdict(Counter)
            for code, info in sources.items():
                symbol, market = code.split(".")
                bar = info["bars"].get(signal)
                active = bool(bar and bar[3] and bar[3] > 0 and bar[4] and bar[4] > 0)
                basic = securities.get(code, {})
                first = basic.get("listed") or info.get("listed_on") or info.get("first_bar")
                last = basic.get("delisted")
                if not first or first > signal or (last and last <= signal):
                    continue
                if active:
                    counts[market]["active"] += 1
                if name := membership.get(symbol):
                    members[name].append(code)
                    if active:
                        counts[market]["classified"] += 1
                elif active:
                    counts[market]["industry_unknown"] += 1
            days, quotes = prices.quotes(signal)
            board = _industry_strength(days, dict(members), quotes)
            picked = [item["name"] for item in board[:INDUSTRY_COUNT]]
            seasoned = str(date.fromisoformat(signal) - timedelta(days=250))
            candidates: dict[str, list[str]] = {}
            for name in picked:
                rows = []
                for code in sorted(members[name]):
                    info = sources[code]
                    bar = info["bars"].get(signal)
                    if (info.get("first_bar") and info["first_bar"] <= seasoned and
                            bar and bar[3] and bar[3] > 0 and bar[4] and bar[4] > 0):
                        rows.append(code)
                        requests[code].append(signal)
                candidates[name] = rows
            board_days[signal] = {
                "boards": board, "industry_coverage": counts, "industry_count": len(members),
                "candidates": candidates,
            }
    if progress:
        progress(total, total)
    _save(root / "boards.json", board_days)
    _save(root / "status_requests.json", dict(sorted(requests.items())))


def _top(
    raw: dict[str, dict[str, float]], candidates: dict[str, str], keys: tuple[str, ...],
) -> tuple[list[dict[str, Any]], list[str]]:
    """按每套窗口和同一行业中性化逻辑形成名单。"""
    valid = {code: values for code, values in raw.items() if all(key in values for key in keys)}
    if len(valid) < PLACE_COUNT:
        return [], list(valid)
    frame = pd.DataFrame.from_dict(valid, orient="index", columns=list(keys))
    scores = equal_weight_scores(frame, pd.Series(candidates)).sum(axis=1).round(12)
    top = sorted(scores.index, key=lambda code: (-scores[code], code))[:PLACE_COUNT]
    return [
        {"code": code, "industry": candidates[code], "score": float(scores[code]),
         "raw": {key: valid[code][key] for key in keys}}
        for code in top
    ], list(valid)


def _hold_return(code: str, source: dict[str, Any], pair: tuple[str, str]) -> float | None:
    if _raw_reason(pair, source["bars"], source["inventory"], 0):
        return None
    prices = _adjusted(pair, source["bars"], source["actions"], opening=True)
    if min(prices) <= 0 or not np.isfinite(prices).all():
        raise ValueError(f"{code} 开盘价的冻结复权值不可用")
    return prices[1] / prices[0] - 1


def compare(root: Path, progress: Progress | None = None) -> None:
    """读回来源明确的 ST／退市状态，保留原始选股名单及共同有效日。"""
    schedule = _json(root / "schedule.json")
    boards = _json(root / "boards.json")
    states = _json(root / "security_status.json")
    sources = _read_prices(root)
    days = tuple(schedule["days"])
    histories: dict[str, ExtendedPriceHistory] = {}
    segments = {}
    total = sum(len(segment["signals"]) for segment in schedule["segments"])
    processed = 0
    for segment in schedule["segments"]:
        daily = []
        for signal in segment["signals"]:
            if progress:
                progress(processed, total)
            board = boards[signal]
            # 先核验身份，再按证券代码截取各行业样本。
            chosen, gaps, state_counts = {}, [], Counter()
            for name, codes in board["candidates"].items():
                for code in codes:
                    if sum(industry == name for industry in chosen.values()) >= PER_INDUSTRY:
                        break
                    state = states.get(code, {}).get(signal)
                    if state not in ("normal", "excluded"):
                        gaps.append(code)
                    else:
                        state_counts[state] += 1
                        if state == "normal":
                            chosen[code] = name
            i = days.index(signal)
            dates = days[i - 129:i + 1]
            raw = {}
            for code in (() if gaps else chosen):
                source = sources[code]
                if source["actions"] is None:
                    continue
                if code not in histories:
                    histories[code] = ExtendedPriceHistory(source)
                _, high, low, close, volume, amount = histories[code].at(dates, date.fromisoformat(signal)).T
                raw[code] = screen_factor_values(REFERENCE_SELECTION_KEYS, close, high, low, volume, amount)
            results = {name: _top(raw, chosen, keys) for name, keys in GROUPS.items()}
            direct = set(results["ten"][1]) & set(results["two"][1])
            horizons = {}
            for h in HOLDINGS:
                pair = (days[i + 1], days[i + 1 + h])
                labels = {
                    code: _hold_return(code, sources[code], pair)
                    for code in set().union(*[set(value[1]) for value in results.values()])
                }
                reference = [labels[code] for code in sorted(direct) if labels[code] is not None]
                stock_returns = {name: [labels[row["code"]] for row in picks] for name, (picks, _) in results.items()}
                both = all(len(values) == PLACE_COUNT and None not in values for values in stock_returns.values())
                valid = (not gaps and len(board["candidates"]) == INDUSTRY_COUNT and bool(direct) and
                         len(reference) * 10 >= len(direct) * 9 and both)
                horizons[str(h)] = {
                    "dates": pair, "valid": valid, "common_pool": len(direct), "labeled": len(reference),
                    "benchmark": float(np.mean(reference)) if reference else None,
                    "picks": stock_returns,
                }
            daily.append({
                "date": signal, "industry_coverage": board["industry_coverage"],
                "ranked_industries": len(board["boards"]), "total_industries": board["industry_count"],
                "industries": [row["name"] for row in board["boards"][:INDUSTRY_COUNT]],
                "candidates": len(chosen), "status_counts": state_counts, "status_unknown": gaps,
                "selected_pool": chosen, "complete_pool": {key: codes for key, (_, codes) in results.items()},
                "tops": {key: rows for key, (rows, _) in results.items()}, "horizons": horizons,
            })
            processed += 1
        segments[segment["label"]] = daily
    _save(root / "comparison_daily.json", segments)
    rows = []
    for label, data in [*segments.items(), ("all", [row for group in segments.values() for row in group])]:
        for h in HOLDINGS:
            days_with_label = [row["horizons"][str(h)] for row in data if row["horizons"][str(h)]["valid"]]
            mean_ten = [np.mean(row["picks"]["ten"]) for row in days_with_label]
            mean_two = [np.mean(row["picks"]["two"]) for row in days_with_label]
            benchmark = [row["benchmark"] for row in days_with_label]
            row = {"segment": label, "holding": h, "valid": len(days_with_label), "planned": len(data)}
            if benchmark:
                row.update(ten_pp=float((np.mean(mean_ten) - np.mean(benchmark)) * 100),
                           two_pp=float((np.mean(mean_two) - np.mean(benchmark)) * 100),
                           difference_pp=float((np.mean(mean_two) - np.mean(mean_ten)) * 100),
                           two_win=int(np.sum(np.asarray(mean_two) > mean_ten)))
            rows.append(row)
    _save(root / "comparison_summary.json", rows)
    if progress:
        progress(total, total)
