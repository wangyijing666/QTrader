"""从原始冻结档构造强势行业研究页面按日、按股读取的证据。"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from statistics import fmean
from typing import Any

from client.services.factor_research import factor_definitions
from client.services.factor_research_inputs import ExtendedPriceHistory
from client.services.factor_research_run import _adjusted, _raw_reason
from client.services.factor_selection import selection_price_days
from client.services.industry_replay_engine import (
    GROUPS, HOLDINGS, PLACE_COUNT, _changes_by_day, _industry_at, _industry_records, _json, _read_prices,
)

_RECIPE_NAMES = {"ten": "十因子等权", "two": "5 日反转＋20 日低乖离率"}


def _stock_evidence(
    code: str, signal: str, positions: list[dict[str, Any]], source: dict[str, Any],
    membership: dict[str, Any], states: dict[str, Any], listing: dict[str, Any],
    dates: tuple[str, ...], labels: dict[str, Any], history: ExtendedPriceHistory,
) -> dict[str, Any]:
    """还原入选时的证券状态、因子窗口和各期限同基准开盘价。"""
    index = dates.index(signal)
    lookback = max(selection_price_days(GROUPS[row["key"]]) for row in positions)
    window = dates[index - lookback + 1:index + 1]
    adjusted = history.at(window, date.fromisoformat(signal))
    if len(adjusted) != lookback:
        raise ValueError(f"{signal} {code} 冻结的因子价格窗不完整")
    if states[code][signal] != "normal":
        raise ValueError(f"{signal} {code} 的冻结证券状态与归档名单不一致")
    bars = source["bars"]
    proofs = {}
    for horizon, (pair, saved) in labels.items():
        reason = _raw_reason(pair, bars, source["inventory"], 0)
        opens = _adjusted(pair, bars, source["actions"], opening=True) if not reason else None
        if (opens is None and saved is not None) or (opens and opens[1] / opens[0] - 1 != saved):
            raise ValueError(f"{signal} {code} 的开盘标签与冻结输入不一致")
        proofs[horizon] = {"dates": pair, "basis_date": pair[1], "status": reason or "ready", "return": saved,
                           "raw_opens": [bars[day][0] if day in bars else None for day in pair],
                           "adjusted_opens": opens}
    return {
        "code": code, "positions": positions,
        "membership": {"name": membership["name"], "code": membership["code"],
                       "effective_at": membership["effective"].isoformat(), "updated_at": membership["updated"].isoformat()},
        "security": {"source": "北交所公告及通达信成交" if code.endswith(".BJ") else "BaoStock 逐日证券状态",
                     "listed_on": listing.get("listed") or source.get("listed_on"),
                     "first_bar": source["first_bar"], "status": "normal"},
        "prices": [{"date": day, "close_raw": bars[day][3], "close_adjusted": row[3],
                    "volume": bars[day][4], "amount": bars[day][5]}
                   for day, row in zip(window, adjusted)],
        "labels": proofs,
    }


def project_archive(root: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """索引原归档的分段汇总、逐日名单及入选证券的冻结证据。"""
    schedule = _json(root / "schedule.json")
    segments = schedule["segments"]
    days = tuple(schedule["days"])
    results = _json(root / "comparison_daily.json")
    ranks = _json(root / "boards.json")
    states = _json(root / "security_status.json")
    securities = _changes_by_day(root)
    industry_history, industry_codes = _industry_records(root)
    all_days = [day for segment in segments for day in results[segment["label"]]]
    if [day["date"] for day in all_days] != [day for segment in segments for day in segment["signals"]]:
        raise ValueError("样本段与归档信号日不一致")
    symbols = {pick["code"] for day in all_days for rows in day["tops"].values() for pick in rows}
    sources = _read_prices(root, symbols)
    histories = {code: ExtendedPriceHistory(source) for code, source in sources.items()}
    projected = {}
    for day in all_days:
        signal = day["date"]
        membership = _industry_at(industry_history, industry_codes, signal)
        positions: dict[str, list[dict[str, Any]]] = {}
        for key, rows in day["tops"].items():
            for rank, pick in enumerate(rows, start=1):
                positions.setdefault(pick["code"], []).append({"key": key, "rank": rank, **pick})
                if pick["industry"] != membership.at[pick["code"][:6], "name"]:
                    raise ValueError(f"{signal} {pick['code']} 行业归属与归档名单不一致")
        labels: dict[str, dict[str, Any]] = {code: {} for code in positions}
        summaries = {}
        for horizon, record in day["horizons"].items():
            portfolios = []
            for key, rows in day["tops"].items():
                returns = record["picks"][key]
                if len(returns) != len(rows):
                    raise ValueError(f"{signal} 收益标签与归档名单长度不符")
                picks = []
                for rank, (pick, value) in enumerate(zip(rows, returns), start=1):
                    code = pick["code"]
                    pair = tuple(record["dates"])
                    if labels[code].get(horizon, (pair, value)) != (pair, value):
                        raise ValueError(f"{signal} {code} 的同期限收益不一致")
                    labels[code][horizon] = (pair, value)
                    picks.append({field: pick[field] for field in ("code", "industry", "score")} |
                                 {"rank": rank, "return": value})
                mean = fmean(returns) if len(returns) == PLACE_COUNT and None not in returns else None
                portfolios.append({"key": key, "picks": picks, "mean": mean,
                                   "excess": mean - record["benchmark"] if record["valid"] else None})
            summaries[horizon] = {key: record[key] for key in ("valid", "dates", "common_pool", "labeled", "benchmark")}
            summaries[horizon]["portfolios"] = portfolios
        projected[signal] = {
            "day": {"signal_date": signal, "industries": ranks[signal]["boards"][:3],
                    "candidates": day["candidates"], "status_unknown": day["status_unknown"],
                    "complete_counts": {key: len(codes) for key, codes in day["complete_pool"].items()}},
            "horizons": summaries,
            "stocks": {code: _stock_evidence(code, signal, rows, sources[code], membership.loc[code[:6]].to_dict(),
                                            states, securities.get(code, {}), days, labels[code], histories[code])
                       for code, rows in positions.items()},
        }
    report = {
        "segments": segments, "summary": _json(root / "comparison_summary.json"), "holding_days": HOLDINGS,
        "cutoff": schedule["cutoff"], "price_start": schedule["first"], "price_end": schedule["end"],
        "recipes": [{"key": key, "name": _RECIPE_NAMES[key], "factors": list(factor_definitions(GROUPS[key]))}
                    for key in GROUPS],
    }
    return report, projected
