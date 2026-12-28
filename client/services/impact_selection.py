"""Spec 119 强势行业及其成分股的只读多因子排名。"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from threading import Lock
from time import monotonic
from typing import Any, Sequence

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from client.services.db_pool import execute_query, fetch_records
from client.services.factor_selection import equal_weight_scores, normalize_selection_keys, screen_factor_values, selection_price_days
from client.services.report_analysis import security_kind
from client.services.report_dates import BEIJING, closed_trade_window
from client.services.sector_rotation_analysis import _board_id

_BOARD_SESSIONS = 91
_DISPLAY_INDUSTRIES = 20
_BOARD_READ_LOCK = Lock()
_PHASES = {
    (1, 1): ("加速上行", 3.0),
    (1, -1): ("上行趋缓", 0.5),
    (-1, -1): ("加速下行", -2.0),
    (-1, 1): ("下行趋缓", 2.0),
}


def _industry_phase(close: NDArray[np.float64]) -> tuple[str, float]:
    """用价格动量、均线斜率和 MACD 柱变化判断趋势相位。"""
    ma = np.convolve(close, np.ones(20) / 20, mode="valid")
    roc = close[-1] / close[-21] - 1
    slope = ma[-1] / ma[-6] - 1
    slope_change = slope - (ma[-6] / ma[-11] - 1)
    price = pd.Series(close)
    diff = price.ewm(span=12, adjust=False).mean() - price.ewm(span=26, adjust=False).mean()
    hist = diff - diff.ewm(span=9, adjust=False).mean()
    hist_last, hist_change = hist.iloc[-1], hist.iloc[-1] - hist.iloc[-2]
    velocity = 1 if roc > .005 and slope > .001 else -1 if roc < -.005 and slope < -.001 else 0
    acceleration = 1 if min(hist_last, hist_change, slope_change) > 0 else (
        -1 if max(hist_last, hist_change, slope_change) < 0 else 0
    )
    return _PHASES.get((velocity, acceleration), ("中性", 0.0))


def _industry_directory() -> dict[str, list[str]]:
    """读取 QTrader 当前行业映射，只纳入沪深京 A 股。"""
    rows = execute_query("SELECT stock_code,TRIM(industry) AS industry FROM trade_stock "
                         "WHERE industry IS NOT NULL AND TRIM(industry)<>'' ORDER BY stock_code")
    members: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if security_kind(row["stock_code"]) == "a_share":
            members[row["industry"]].append(row["stock_code"])
    return members


def _industry_strength(
    days: tuple[date, ...], members: dict[str, list[str]], quotes: pd.DataFrame,
) -> list[dict[str, Any]]:
    """以日对等权收益连接行业序列，覆盖不足的行业保留在统计分母中。"""
    if quotes.empty:
        return []
    quotes = quotes.pivot(index="trade_date", columns="stock_code", values=["close_price", "amount"]).reindex(days)
    histories, amounts, coverage = {}, {}, {}
    for name, codes in members.items():
        close = quotes["close_price"].reindex(columns=codes).to_numpy()
        amount = quotes["amount"].reindex(columns=codes).to_numpy()[1:]
        pairs = np.isfinite(close[1:]) & np.isfinite(close[:-1])
        pair_count = pairs.sum(axis=1)
        amount_count = np.isfinite(amount).sum(axis=1)
        if len(codes) < 2 or (np.minimum(pair_count, amount_count) * 10 < len(codes) * 9).any():
            continue
        daily = np.nansum(close[1:] / close[:-1] - 1, axis=1) / pair_count
        histories[name] = np.insert(np.cumprod(1 + daily), 0, 1.)
        amounts[name] = np.nansum(amount, axis=1)
        coverage[name] = float(min(pair_count.min(), amount_count.min()) / len(codes))

    if len(histories) < 2:
        return []
    market = np.mean(list(histories.values()), axis=0)
    market_60 = market[-1] / market[-61] - 1
    strengths = pd.DataFrame.from_dict({
        name: (close[-1] / close[-22] - 1, close[-1] / close[-61] - 1 - market_60,
               amounts[name][-5:].mean() / amounts[name][-60:].mean())
        for name, close in histories.items()
    }, orient="index", columns=["momentum_21d", "relative_60d", "amount_ratio_5_60d"])
    spread = strengths.std().where(lambda col: col > 0)
    scores = strengths.sub(strengths.mean()).div(spread).fillna(0).dot([1, 1, .5])
    result = []
    for name, close in histories.items():
        phase, bonus = _industry_phase(close)
        result.append({"board_id": _board_id(name), "name": name, "phase": phase,
                       "score": float(scores[name] + bonus), "coverage": coverage[name], "members": len(members[name]),
                       **strengths.loc[name].to_dict()})
    result.sort(key=lambda row: (-row["score"], row["name"]))
    return [{**row, "rank": rank} for rank, row in enumerate(result, 1)]


@lru_cache(maxsize=2)
def _board_snapshot(days: tuple[date, ...], _read_period: int) -> dict[str, Any]:
    """短时复用一次批量日线查询，榜单换日时重新计算。"""
    members = _industry_directory()
    columns, rows = fetch_records(
        "SELECT d.stock_code,d.trade_date,CAST(d.close_price AS DOUBLE) AS close_price,"
        "CASE WHEN d.amount>0 THEN CAST(d.amount AS DOUBLE) END AS amount "
        "FROM trade_stock_daily d JOIN trade_stock s ON s.stock_code=d.stock_code "
        "WHERE d.trade_date BETWEEN %s AND %s AND d.data_source='tdx' AND d.volume>0 AND d.close_price>0 "
        "AND s.industry IS NOT NULL AND TRIM(s.industry)<>''",
        (days[0], days[-1]),
    )
    ranked = _industry_strength(days, members, pd.DataFrame.from_records(rows, columns=columns))
    status = "unavailable" if not ranked else "ready" if len(ranked) == len(members) else "partial"
    return {"trade_date": str(days[-1]), "evaluated_at": datetime.now(BEIJING).isoformat(),
            "status": status, "ranked_industries": len(ranked), "total_industries": len(members),
            "reason": "当日通达信日线尚未达到行业计算所需覆盖" if not ranked else None,
            "rows": ranked[:_DISPLAY_INDUSTRIES]}


def read_selection_boards() -> dict[str, Any]:
    """展示最近已收盘的强势行业榜及可参与排名的行业覆盖。"""
    now = datetime.now(BEIJING)
    days = closed_trade_window(now.date(), _BOARD_SESSIONS, now=now)
    period = int(monotonic() // 120)
    with _BOARD_READ_LOCK:
        return _board_snapshot(days, period)


def _candidates(
    industries: list[str], day: date, sample_per_industry: int,
) -> tuple[list[dict[str, Any]], Counter[str], dict[str, int]]:
    """按行业从真实已成交、上市历史足够的证券取代码排序样本。"""
    marks = ",".join(["%s"] * len(industries))
    rows = execute_query(
        "SELECT s.stock_code,s.stock_name,TRIM(s.industry) AS industry,"
        "EXISTS(SELECT 1 FROM trade_stock_daily prior WHERE prior.stock_code=s.stock_code "
        "AND prior.trade_date<=%s AND prior.data_source='tdx' AND prior.volume>0 AND prior.close_price>0) AS seasoned,"
        "d.close_price,d.volume FROM trade_stock s LEFT JOIN trade_stock_daily d ON "
        "d.stock_code=s.stock_code AND d.trade_date=%s AND d.data_source='tdx' "
        f"WHERE TRIM(s.industry) IN ({marks}) ORDER BY s.stock_code",
        (day - timedelta(days=250), day, *industries),
    )
    chosen: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    by_industry = dict.fromkeys(industries, 0)
    for row in rows:
        if security_kind(row["stock_code"]) != "a_share":
            continue
        name = (row["stock_name"] or "").strip().upper()
        industry = row["industry"]
        if not name or name.startswith(("ST", "*ST", "SST", "S*ST")) or "退" in name:
            excluded["security_status"] += 1
        elif not row["seasoned"]:
            excluded["trading_history"] += 1
        elif not row["close_price"] or row["close_price"] <= 0 or not row["volume"] or row["volume"] <= 0:
            excluded["no_trade"] += 1
        elif by_industry[industry] >= sample_per_industry:
            excluded["sample_limit"] += 1
        else:
            chosen.append(row)
            by_industry[industry] += 1
    return chosen, excluded, by_industry


def _stock_values(
    candidates: list[dict[str, Any]], days: tuple[date, ...], keys: tuple[str, ...],
) -> tuple[dict[str, dict[str, float]], Counter[str]]:
    """批量读取实际所用日线，每个窗口按交易日历检查连续性。"""
    codes = tuple(row["stock_code"] for row in candidates)
    if not codes:
        return {}, Counter()
    marks = ",".join(["%s"] * len(codes))
    _, rows = fetch_records(
        "SELECT stock_code,trade_date,close_price,high_price,low_price,volume,amount FROM trade_stock_daily "
        f"WHERE stock_code IN ({marks}) AND trade_date BETWEEN %s AND %s AND data_source='tdx' "
        "ORDER BY stock_code,trade_date", (*codes, days[0], days[-1]),
    )
    by_stock: dict[str, dict[date, tuple[Any, ...]]] = defaultdict(dict)
    for code, day, *fields in rows:
        by_stock[code][day] = tuple(fields)
    results, missing = {}, Counter()
    for code in codes:
        series = by_stock[code]
        if any(day not in series for day in days):
            missing["price_window"] += 1
            continue
        close, high, low, volume, amount = np.asarray([series[day] for day in days], dtype=float).T
        if not (np.isfinite(close).all() and (close > 0).all() and np.isfinite(volume).all() and (volume > 0).all()):
            missing["price_window"] += 1
            continue
        values = screen_factor_values(keys, close, high, low, volume, amount)
        if len(values) != len(keys):
            missing["factor_input"] += 1
            continue
        results[code] = values
    return results, missing


def read_selection_ranking(
    trade_date: str, board_ids: Sequence[str], factor_keys: Sequence[str], top_stocks: int, sample_per_industry: int,
) -> dict[str, Any]:
    """按榜单日期、已选行业和同一套因子计算可解释的股票排序。"""
    if not 1 <= top_stocks <= 20:
        raise ValueError("展示条数须在 1 至 20 之间")
    if not 5 <= sample_per_industry <= 50:
        raise ValueError("每行业候选上限须在 5 至 50 之间")
    if not 1 <= len(board_ids) <= 10 or len(board_ids) != len(set(board_ids)):
        raise ValueError("请选择 1 至 10 个不同的行业")
    keys = normalize_selection_keys(factor_keys)
    overview = read_selection_boards()
    by_id = {row["board_id"]: row["name"] for row in overview["rows"]}
    if trade_date != overview["trade_date"] or any(board not in by_id for board in board_ids):
        raise ValueError("行业榜单已变化，请重新读取榜单")
    day = date.fromisoformat(trade_date)
    industry_names = [by_id[board] for board in board_ids]
    days = closed_trade_window(day, selection_price_days(keys), now=datetime.now(BEIJING))
    candidates, excluded, by_industry = _candidates(industry_names, day, sample_per_industry)
    raw, missing = _stock_values(candidates, days, keys)
    excluded.update(missing)
    count = len(raw)
    results: list[dict[str, Any]] = []
    if count >= 5:
        metadata = {row["stock_code"]: (row["industry"], row["stock_name"]) for row in candidates}
        sectors = pd.Series({code: metadata[code][0] for code in raw})
        contributions = equal_weight_scores(pd.DataFrame.from_dict(raw, orient="index", columns=keys), sectors)
        scores = contributions.sum(axis=1).round(12)
        top_codes = sorted(scores.index, key=lambda code: (-scores[code], code))[:top_stocks]
        for rank, code in enumerate(top_codes, 1):
            industry, name = metadata[code]
            results.append({"rank": rank, "code": code, "name": name, "industry": industry, "score": float(scores[code]),
                            "raw_factors": raw[code], "contributions": contributions.loc[code].to_dict()})
    return {"trade_date": trade_date, "factor_keys": keys, "window_start": str(days[0]),
            "status": "unavailable" if not results else "partial" if count < len(candidates) else "ready",
            "reason": "完整因子样本少于 5 只，请扩大候选范围或调整因子组合" if not results else None,
            "candidate_count": len(candidates), "complete_count": count, "candidates_by_industry": by_industry,
            "exclusions": dict(excluded), "rows": results}
