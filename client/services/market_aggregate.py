# -*- coding: utf-8 -*-
"""全市场行情聚合（数据源无关）

数据源只负责提供原始数据，本模块负责把它们聚合成概览 / 涨跌停 / 情绪 /
板块排名。算法唯一，`qmt_shared` 等任意数据源复用同一份实现。

数据源需要提供的能力：
- `get_all_stock_codes() -> list[str]`
- `get_market_ticks(codes) -> dict[code, tick]`（标准 tick，见下）
- `get_stock_names(codes) -> dict[code, name]`
- `get_batch_kline(codes, period, count) -> dict[code, kline]`

标准 tick 沿用 QMT full_tick 字段：
`lastPrice / lastClose / open / high / low / volume / amount`。
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, time, timedelta
from math import isfinite
from typing import Any, Optional, Protocol

from client.services.market_quote_time import BEIJING, trading_segment
from client.services.market_service import MarketService
from client.services.matching import quote_limit_prices
from client.services.qmt_utils import _tick_datetime
from client.services.trading_calendar import get_calendar

logger = logging.getLogger(__name__)

INDEX_CODES: list[tuple[str, str]] = [
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"),
    ("000016.SH", "上证50"),
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
]
_INDEX_SYMBOLS = frozenset(code for code, _ in INDEX_CODES)
_AUCTION_START, OPEN_MATCH = time(9, 15), time(9, 25)
OVERVIEW_SAMPLE_VERSION = "traded_v1"
OVERVIEW_UNIVERSE = "沪深A股、沪深ETF"

_BREADTH_KEYS = (
    "le_minus5", "minus5_minus3", "minus3_minus1", "minus1_0",
    "flat", "0_1", "1_3", "3_5", "ge_5",
)

LIMIT_DAY_UNKNOWN = "行情源未提供可核验的交易日，无法匹配同日分时。"


class MarketTickSource(Protocol):
    """聚合器需要的最小数据源契约（结构类型，无需显式继承）。"""

    def get_all_stock_codes(self) -> list[str]: ...
    def get_market_ticks(self, codes: list[str]) -> dict[str, dict]: ...
    def get_stock_names(self, codes: list[str]) -> dict[str, str]: ...
    def get_batch_kline(self, codes: list[str], period: str, count: int) -> dict[str, dict]: ...
    def get_kline(self, code: str, period: str, count: int) -> Optional[dict]: ...


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def is_etf(code: str) -> bool:
    """单标的及历史文件判断。在线全量统计直接使用 QMT 分类名录。"""
    return MarketService._is_etf(code)


def limit_prices(code: str, last_close: Optional[float]) -> tuple[float, float]:
    """涨跌停价（口径与 market_service.limit_pct 一致）。"""
    if not last_close:
        return 0, 0
    return MarketService._get_limit_prices(code, last_close)


def _checked_change(tick: Optional[dict], *, index: bool = False,
                    stamp: datetime | None = None) -> tuple[float | None, str | None]:
    """给出可统计的涨跌幅或单一排除原因。指数点位不要求证券成交量。"""
    if not isinstance(tick, dict) or not tick:
        return None, "missing_quote"
    if not index:
        # 114 已核验 QMT 的 12 表示开盘集合竞价挂单，09:25 撮合结果另行验量。
        if stamp is None and tick.get("time"):
            stamp = _tick_datetime(tick)
        if tick.get("openInt") in (12, "12") or (stamp and _AUCTION_START <= stamp.time() < OPEN_MATCH):
            return None, "unmatched_auction"
        volume, amount = _num(tick.get("volume")), _num(tick.get("amount"))
        if ((tick.get("volume") is not None and (volume is None or volume < 0))
                or (tick.get("amount") is not None and (amount is None or amount < 0))):
            return None, "invalid_turnover"
        if volume == 0 or amount == 0:
            return None, "invalid_turnover" if volume or amount else "no_trade"
    last_price = _num(tick.get("lastPrice"))
    last_close = _num(tick.get("lastClose"))
    if not last_price or last_price <= 0 or not last_close or last_close <= 0:
        return None, "invalid_price"
    # 只消除二进制尾差，避免恰好 1%、3%、5% 的行情进入更高的涨幅档。
    raw_pct = round((last_price / last_close - 1) * 100, 12)
    if abs(raw_pct) > 35:
        return None, "invalid_price"
    return raw_pct, None


def pct_change(tick: Optional[dict]) -> Optional[float]:
    """按个股或 ETF 的可用成交报价计算涨跌幅。"""
    return _checked_change(tick)[0]


def _dated_sample(ticks: dict[str, dict], *, allow_undated: bool = False) -> tuple[
    datetime | None, dict[str, dict], dict[str, str], dict[str, float],
]:
    """返回最新时点、同日样本及排除原因，另保留兼容视图所需的逐股有效涨跌幅。"""
    now = datetime.now(BEIJING)
    open_days = set(get_calendar().verified_days().days)
    stamps: dict[str, datetime] = {}
    rejected: dict[str, str] = {}
    changes: dict[str, float] = {}
    undated: dict[str, dict] = {}
    latest: datetime | None = None
    for code, tick in ticks.items():
        stamp = _tick_datetime(tick) if isinstance(tick, dict) else None
        change, issue = _checked_change(tick, index=code in _INDEX_SYMBOLS, stamp=stamp)
        if change is not None:
            changes[code] = change
        if stamp is not None and stamp <= now and stamp.date() in open_days:
            stamps[code] = stamp
            if issue:
                rejected[code] = issue
            elif latest is None or stamp > latest:
                latest = stamp
        elif stamp is None and allow_undated and not issue:
            undated[code] = tick
        else:
            rejected[code] = issue or "unverified_time"
    if latest is None:
        return None, undated, rejected, changes
    selected = {}
    for code, stamp in stamps.items():
        if stamp.date() < latest.date():
            rejected[code] = "different_date"
        elif code not in rejected:
            selected[code] = ticks[code]
    rejected.update(dict.fromkeys(undated, "unverified_time"))
    return latest, selected, rejected, changes


def _exclusions(codes: list[str], selected: dict[str, dict], rejected: dict[str, str]) -> dict[str, Any]:
    """按请求名录统计排除数，避免把指数或未返回的行情漏算进样本。"""
    counts = Counter(rejected.get(code, "missing_quote") for code in codes if code not in selected)
    return {"excluded_count": counts.total(), "excluded_reasons": dict(counts)}


def latest_dated_ticks(ticks: dict[str, dict]) -> tuple[date | None, dict[str, dict]]:
    """提取最新行情日期上的有效证券，排除前一日、无日期或占位报价。"""
    latest, selected, _, _ = _dated_sample(ticks)
    return latest.date() if latest else None, selected


def build_indices(ticks: dict[str, dict]) -> list[dict]:
    indices = []
    for code, name in INDEX_CODES:
        tick = ticks.get(code)
        pct, _ = _checked_change(tick, index=True)
        if tick is None or pct is None:
            continue
        last_price = float(tick["lastPrice"])
        last_close = float(tick["lastClose"])
        indices.append({
            "code": code,
            "name": name,
            "last_price": round(last_price, 3),
            "change": round(last_price - last_close, 2),
            "change_pct": round(pct, 2),
            "open": _num(tick.get("open")),
            "high": _num(tick.get("high")),
            "low": _num(tick.get("low")),
            "volume": _num(tick.get("volume")),
            "amount": _num(tick.get("amount")),
        })
    return indices


def build_breadth(codes: list[str], ticks: dict[str, dict], *, funds: set[str] | None = None) -> Optional[dict]:
    """涨跌分布；无任何有效标的时返回 None（避免写出全 0 假数据）。"""
    changes = {code: pct for code in codes if (pct := pct_change(ticks.get(code))) is not None}
    return _breadth_counts(codes, changes, funds)


def _breadth_counts(codes: list[str], changes: dict[str, float], funds: set[str] | None) -> Optional[dict]:
    """同日和逐股视图共用一次有效报价校验及分桶口径。"""
    empty = {key: 0 for key in _BREADTH_KEYS}
    breadth: dict[str, Any] = {
        "stocks": dict(empty),
        "etfs": dict(empty),
        "total_stocks": 0,
        "total_etfs": 0,
    }
    for code in codes:
        raw_pct = changes.get(code)
        if raw_pct is None:
            continue
        etf = code in funds if funds is not None else is_etf(code)
        key = "etfs" if etf else "stocks"
        breadth["total_etfs" if etf else "total_stocks"] += 1
        if raw_pct < -5:
            breadth[key]["le_minus5"] += 1
        elif raw_pct < -3:
            breadth[key]["minus5_minus3"] += 1
        elif raw_pct < -1:
            breadth[key]["minus3_minus1"] += 1
        elif raw_pct < 0:
            breadth[key]["minus1_0"] += 1
        elif raw_pct == 0:
            breadth[key]["flat"] += 1
        elif raw_pct <= 1:
            breadth[key]["0_1"] += 1
        elif raw_pct <= 3:
            breadth[key]["1_3"] += 1
        elif raw_pct <= 5:
            breadth[key]["3_5"] += 1
        else:
            breadth[key]["ge_5"] += 1

    covered = breadth["total_stocks"] + breadth["total_etfs"]
    if covered == 0:
        logger.warning("[聚合] 市场概览无有效 tick（codes=%d）→ 返回 None", len(codes))
        return None
    breadth["covered"] = covered
    return breadth


def _limit_state(code: str, tick: dict) -> Optional[str]:
    """盘口已越过常规限制时不能据此强判封板或炸板。"""
    up, down = quote_limit_prices(code, _num(tick.get("lastClose")), _num(tick.get("up_stop")),
                                  _num(tick.get("down_stop")))
    last = _num(tick.get("lastPrice"))
    high, low = _num(tick.get("high")), _num(tick.get("low"))
    if not last or not down or not down <= last <= up or (high and high > up) or (low and 0 < low < down):
        return None
    if last == up:
        return "up"
    if last == down:
        return "down"
    return "blown" if high == up else None


def build_limit_lists(codes: list[str], ticks: dict[str, dict]) -> tuple[list, list, list]:
    """涨跌停 / 炸板列表（不含名称、行业、连板）。"""
    limit_up: list[dict] = []
    limit_down: list[dict] = []
    blown_up: list[dict] = []
    for code in codes:
        tick = ticks.get(code)
        raw_pct = pct_change(tick)
        if tick is None or raw_pct is None:
            continue
        state = _limit_state(code, tick)
        if not state:
            continue
        change_pct = round(raw_pct, 2)
        item = {"code": code, "name": "", "last_price": _num(tick.get("lastPrice")),
                "change_pct": change_pct}
        if state == "up":
            limit_up.append(item)
        elif state == "down":
            limit_down.append(item)
        else:
            blown_up.append(item)

    limit_up.sort(key=lambda x: x["change_pct"], reverse=True)
    limit_down.sort(key=lambda x: x["change_pct"])
    blown_up.sort(key=lambda x: x["change_pct"], reverse=True)
    return limit_up, limit_down, blown_up


def build_sentiment_records(codes: list[str], ticks: dict[str, dict]) -> tuple[list[tuple], int, int]:
    """情绪计算输入：[(code, 涨跌幅%, 成交额, 流通市值)] + 涨跌停数量。"""
    records: list[tuple] = []
    limit_up_count = 0
    limit_down_count = 0
    for code in codes:
        tick = ticks.get(code)
        raw_pct = pct_change(tick)
        if tick is None or raw_pct is None:
            continue
        records.append((code, raw_pct, _num(tick.get("amount")), 0.0))
        state = _limit_state(code, tick)
        if state == "up":
            limit_up_count += 1
        elif state == "down":
            limit_down_count += 1
    return records, limit_up_count, limit_down_count


def calc_consecutive(kline: Optional[dict], direction: str) -> int:
    """从日K计算连续涨停/跌停天数（与涨跌停价同一口径）。"""
    if not kline or not kline.get("close") or len(kline["close"]) < 2:
        return 0
    closes = kline["close"]
    code = str(kline.get("code", "") or "")
    count = 0
    for i in range(len(closes) - 1, 0, -1):
        today, yest = _num(closes[i]), _num(closes[i - 1])
        if not today or today <= 0 or not yest or yest <= 0:
            break
        up, down = limit_prices(code, yest)
        if not ((direction == "up" and today == up) or (direction == "down" and today == down)):
            break
        count += 1
    return count


def _current_streak(code: str, tick: dict, kline: Optional[dict], direction: str,
                    trading_days: tuple[date, ...]) -> tuple[int, bool]:
    """只接受紧接快照日期的连续日线。窗口起点仍封板时给出下限，无法判断首板时返回零。"""
    if not kline or not kline.get("close") or not trading_days:
        return 0, False
    closes, dates = kline["close"], kline.get("dates")
    previous = _num(tick.get("lastClose"))
    if not dates or len(dates) != len(closes) or not previous:
        return 0, False
    day = trading_days[-1].strftime("%Y%m%d")
    prior: list[float] = []
    for raw_day, close in zip(reversed(dates), reversed(closes)):
        key = str(raw_day).replace("-", "")[:8]
        if key >= day:
            continue
        if len(prior) + 2 > len(trading_days) or key != trading_days[-2 - len(prior)].strftime("%Y%m%d"):
            break
        value = _num(close)
        if value is None or value <= 0:
            break
        prior.append(value)
    if len(prior) < 2 or prior[0] != previous:
        return 0, False
    count = 1 + calc_consecutive({"code": code, "close": prior[::-1]}, direction)
    return count, count == len(prior)


def build_sector_distribution(limit_up: list[dict], limit_down: list[dict],
                               blown_up: list[dict]) -> list[dict]:
    """按行业聚合涨跌停分布（完整列表，不截断 Top20）。"""
    buckets: dict[str, dict] = {}
    total_up = len(limit_up)
    total_down = len(limit_down)
    total_blown = len(blown_up)

    def _bucket(sector: str) -> dict:
        return buckets.setdefault(sector or "其他", {
            "sector": sector or "其他", "limit_up_count": 0,
            "limit_down_count": 0, "blown_up_count": 0,
            "leader_code": "", "leader_name": "", "leader_change_pct": None,
        })

    for item in limit_up:
        b = _bucket(str(item.get("sector") or "其他"))
        b["limit_up_count"] += 1
        pct = item.get("change_pct")
        if pct is not None and (b["leader_change_pct"] is None
                                or float(pct) > float(b["leader_change_pct"])):
            b["leader_code"] = item.get("code", "")
            b["leader_name"] = item.get("name", "")
            b["leader_change_pct"] = float(pct)
    for item in limit_down:
        _bucket(str(item.get("sector") or "其他"))["limit_down_count"] += 1
    for item in blown_up:
        _bucket(str(item.get("sector") or "其他"))["blown_up_count"] += 1

    rows = []
    for b in buckets.values():
        b["total_count"] = (b["limit_up_count"] + b["limit_down_count"]
                            + b["blown_up_count"])
        b["limit_up_ratio"] = (round(b["limit_up_count"] / total_up, 4)
                               if total_up else 0.0)
        b["limit_down_ratio"] = (round(b["limit_down_count"] / total_down, 4)
                                 if total_down else 0.0)
        b["blown_up_ratio"] = (round(b["blown_up_count"] / total_blown, 4)
                               if total_blown else 0.0)
        rows.append(b)
    rows.sort(key=lambda x: (-x["limit_up_count"], -x["total_count"], x["sector"]))
    return rows


class MarketAggregator:
    """把数据源的原始行情聚合成上层接口需要的结构。"""

    def __init__(self, source: MarketTickSource):
        self.source = source

    # ── 市场概览 ──
    def market_overview(self, *, listings: tuple[list[str], list[str]] | None = None) -> Optional[dict]:
        index_codes = [code for code, _ in INDEX_CODES]
        all_codes = listings[0] + listings[1] if listings is not None else self.source.get_all_stock_codes()
        funds = set(listings[1]) if listings is not None else None
        ticks = self.source.get_market_ticks(list(dict.fromkeys(index_codes + all_codes)))
        indices = build_indices(ticks)
        latest, dated_ticks, rejected, changes = _dated_sample(ticks)
        breadth = _breadth_counts(all_codes, changes, funds)
        if breadth is None:
            return None
        checked = datetime.now(BEIJING)
        result: dict[str, Any] = {"timestamp": checked.strftime("%H:%M:%S"), "indices": indices, "breadth": breadth}
        if listings is not None:
            result.update(universe=OVERVIEW_UNIVERSE, listed_count=len(all_codes),
                          sample_version=OVERVIEW_SAMPLE_VERSION, checked_at=checked.isoformat())
        if latest is not None:
            result["dated"] = {"as_of": latest.date().isoformat(), "date_basis": "tick_trade_date",
                               **_exclusions(all_codes, dated_ticks, rejected),
                               "indices": build_indices(dated_ticks),
                               "breadth": _breadth_counts([c for c in all_codes if c in dated_ticks], changes, funds)}
        else:
            result["trade_date_warning"] = "没有交易日历可核验的行情时点，不能确认同日涨跌分布。"
        return result

    # ── 涨跌停全景 ──
    def limit_up_down(self, stock_codes: list[str] | None = None) -> Optional[dict]:
        all_codes = stock_codes if stock_codes is not None else self.source.get_all_stock_codes()
        if not all_codes:
            return None
        ticks = self.source.get_market_ticks(all_codes)
        if not ticks:
            return None

        now = datetime.now(BEIJING)
        latest, quotes, rejected, _ = _dated_sample(
            {code: ticks[code] for code in all_codes if code in ticks}, allow_undated=True)
        day = latest.date() if latest else None
        selected = list(quotes)
        if not selected:
            return None
        warning = ""
        if day is None:
            warning = LIMIT_DAY_UNKNOWN
        elif len(selected) < len(all_codes):
            warning = f"仅统计 {day.isoformat()} 的 {len(selected)} 只有效报价，排除未成交、跨日或无效行情。"
        trading_days = get_calendar().verified_days().through(day) if day else ()
        limit_up, limit_down, blown_up = build_limit_lists(selected, ticks)

        candidate_codes = [s["code"] for s in limit_up + limit_down + blown_up]
        name_map = self.source.get_stock_names(candidate_codes) if candidate_codes else {}
        market_service = MarketService()
        industry_map = market_service._get_industry_map(candidate_codes) if candidate_codes else {}
        sealed = [s["code"] for s in limit_up + limit_down]
        kline_map = self.source.get_batch_kline(sealed, period="1d", count=10) if sealed else {}

        for item in limit_up + limit_down + blown_up:
            item["name"] = name_map.get(item["code"], "")
            item["sector"] = (industry_map.get(item["code"], "")
                              or MarketService._get_board_type(item["code"]))

        def summary(stocks: list[dict], direction: str) -> dict:
            """涨停与跌停共用首板、连板和历史不足的计数规则。"""
            counts: list[int] = []
            for stock in stocks:
                code = stock["code"]
                count, truncated = _current_streak(code, ticks[code], kline_map.get(code), direction, trading_days)
                stock["consecutive_count"] = count
                stock["consecutive_truncated"] = truncated
                counts.append(count)
            return {"count": len(stocks), "stocks": stocks, "first_board": counts.count(1),
                    "consecutive": sum(n >= 2 for n in counts), "max_consecutive": max(counts, default=0)}

        total = len(limit_up) + len(blown_up)
        return {
            "trade_date": day.isoformat() if day else None,
            "universe": "沪深A股" if stock_codes is not None else "数据源清单",
            "sample_count": len(selected),
            **_exclusions(all_codes, quotes, rejected),
            "trade_date_warning": warning,
            "timestamp": latest.strftime("%H:%M:%S") if latest else "",
            "is_trading_time": day == now.date() and trading_segment(now) is not None,
            "limit_up": summary(limit_up, "up"),
            "limit_down": summary(limit_down, "down"),
            "ratio": round(len(limit_up) / len(limit_down), 2) if limit_down else None,
            "blown_up_count": len(blown_up),
            "blown_up_rate": round(len(blown_up) / total, 3) if total else 0,
            "blown_up": {"count": len(blown_up), "stocks": blown_up},
            "sector_distribution": build_sector_distribution(
                limit_up, limit_down, blown_up),
        }

    # ── 市场情绪 ──
    def _volume_change(self, day: date) -> tuple[float | None, str]:
        """上证指数同日成交额对前五个开市日均额，缺日不拿更早数据替代。"""

        try:
            days = get_calendar().verified_days().through(day)[-6:]
        except ValueError:
            return None, "交易日历未覆盖本次行情，无法核实成交额变化。"
        if len(days) != 6:
            return None, "交易日历不足六个交易日。"
        try:
            bars = self.source.get_kline("000001.SH", period="1d", count=6)
        except Exception:
            logger.exception("读取上证指数成交额失败")
            return None, "上证指数成交额读取失败，请检查行情归档。"
        if not bars:
            return None, "没有上证指数日线，无法计算成交额变化。"
        dates, amounts = bars.get("dates"), bars.get("amount")
        if not isinstance(dates, list) or not isinstance(amounts, list) or len(dates) != len(amounts):
            return None, "上证指数日线日期与成交额记录不完整。"
        expected = [d.strftime("%Y%m%d") for d in days]
        actual = [str(d).replace("-", "") for d in dates]
        if actual != expected:
            missing = [d.isoformat() for d, key in zip(days, expected) if key not in actual]
            return None, ("上证指数日线缺少 " + "、".join(missing) if missing else "上证指数日线日期或顺序不符") + "。"
        values: list[float] = []
        for value in amounts:
            amount = _num(value)
            if amount is None or amount <= 0:
                return None, "上证指数成交额缺失或异常。"
            values.append(amount)
        return round(values[-1] / (sum(values[:-1]) / 5) - 1.0, 4), ""

    def market_sentiment(self, stock_codes: list[str] | None = None) -> Optional[dict]:
        """情绪分只聚合同一交易日的报价。缺少日期时不生成无法核实的历史分数。"""
        codes = stock_codes if stock_codes is not None else self.source.get_all_stock_codes()
        if not codes:
            return None
        raw = self.source.get_market_ticks(codes)
        latest, ticks, rejected, _ = _dated_sample({code: raw[code] for code in codes if code in raw})
        if latest is None:
            return None
        day = latest.date()
        records, up, down = build_sentiment_records(list(ticks), ticks)
        limit_ratio = round(up / down, 2) if down else None
        volume_change, warning = self._volume_change(day)
        service = MarketService()
        result = service.compute_market_sentiment(records, limit_ratio, volume_change)
        if result is None:
            return None
        stamps = [stamp for tick in ticks.values() if (stamp := _tick_datetime(tick)) is not None]
        try:
            prev = service._last_sentiment_score(latest)
        except Exception:
            logger.exception("读取同日情绪趋势基准失败")
            result["history_warning"] = "无法读取此前的同日记录，暂不能比较情绪变化。"
        else:
            if prev is not None:
                delta = result["composite_score"] - prev
                result["trend"] = "上升" if delta > 3 else "下降" if delta < -3 else "震荡"
        result.update(as_of=min(stamps).isoformat(), latest_as_of=latest.isoformat(),
                      trade_date=day.isoformat(), sample_count=len(records), **_exclusions(codes, ticks, rejected),
                      universe="沪深A股" if stock_codes is not None else "数据源清单")
        if warning:
            result["volume_warning"] = warning
        else:
            result["volume_as_of"] = day.isoformat()
        return result

    def sentiment_history(self, days: int = 30, *, now: datetime | None = None) -> list[dict]:
        """读取最近 N 个自然日内的盘中采样，按北京时间倒序，数据库故障交给接口报告。"""
        from client.services.local_db import get_db

        end = (now or datetime.now(BEIJING)).astimezone(BEIJING).replace(tzinfo=None)
        start = end.date() - timedelta(days=max(1, min(days, 365)) - 1)
        rows = get_db("live").execute(
            "SELECT recorded_at, composite_score, composite_label FROM market_sentiment_history "
            "WHERE recorded_at >= %s AND recorded_at <= %s ORDER BY recorded_at DESC, id DESC",
            (start, end),
        )
        if not rows:
            return []
        calendar = get_calendar().verified_days()
        days_open = set(calendar.days)
        return [
            {**row, "recorded_at": stamp.isoformat(sep=" "), "composite_score": float(row["composite_score"])}
            for row in rows if (stamp := row["recorded_at"]).date() in days_open
            and MarketService.sentiment_sample_time(stamp)
        ]

    # ── 板块 ──
    def sector_list(self) -> list[dict]:
        return MarketService().get_sector_list()

    def sector_members(self, sector_name: str) -> list[str]:
        return MarketService().get_sector_members(sector_name)

    def sector_realtime_performance(self, sector_name: str) -> Optional[dict]:
        members = self.sector_members(sector_name)
        if not members:
            return None
        return MarketService().compute_sector_performance(
            sector_name, members, self.source.get_market_ticks(members))

    def all_sectors_performance(self, top_n: int = 20) -> list[dict]:
        sectors = self.sector_list()
        if not sectors:
            return []
        all_members: dict[str, list[int]] = {}
        for index, sector in enumerate(sectors):
            for code in self.sector_members(sector["name"]):
                all_members.setdefault(code, []).append(index)
        ticks = self.source.get_market_ticks(list(all_members))
        return MarketService().compute_sector_rankings(
            sectors, all_members, ticks, top_n)

    def sector_sentiment(self, top_n: int = 10, direction: str = "top") -> list[dict]:
        sectors = self.all_sectors_performance(top_n=1000)
        if not sectors:
            return []
        return MarketService().compute_sector_sentiment(sectors, top_n, direction)
