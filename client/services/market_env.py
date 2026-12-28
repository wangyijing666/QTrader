"""市场环境判定：全市场 ADX 分布 → 趋势市 / 震荡市 / 过渡市

判断大盘是趋势市还是震荡市：对沪深京 A 股逐股计算 ADX(14)（talib），统计
ADX>=25 的占比 trending_ratio——
- trending_ratio >= 0.6：多数股票在走趋势 → 趋势市
- trending_ratio <= 0.4：多数股票横盘 → 震荡市
- 中间：过渡市

数据源为 MySQL trade_stock_daily（全市场日K，kline_collector 每日采集），
复用 pattern_scanner 的日线数组和实际归档日期，按股计算。

同日冷请求共享一次计算。缓存软过期后立即返回同日旧值并后台刷新，
交易时段有效期 5 分钟，其他时间 30 分钟。
"""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import Future
from datetime import date, datetime, time as dtime
from typing import Any

import numpy as np
import talib

from client.services.pattern_scanner import _latest_date, _load_daily_window
from client.services.tdx_file_parser import is_a_share

_TTL_TRADE = 300.0    # 交易时段缓存 5 分钟（市场环境日级慢变量，无需 60s 级刷新）
_TTL_IDLE = 1800.0    # 非交易时段缓存 30 分钟（收盘后数据静止）
_ADX_PERIOD = 14       # ADX 周期
_ADX_TREND = 25.0      # ADX 高于此视为"有趋势"
_ADX_RANGE = 20.0      # ADX 低于此视为"震荡"
_LOOKBACK = 60         # 单股保留 K 线根数（ADX14 预热约 28 根，60 根留足余量）
_UNIVERSE = "沪深京A股"
_TREND_RATIO = 0.6     # ADX>=25 占比高于此 → 趋势市
_RANGE_RATIO = 0.4     # 占比低于此 → 震荡市（中间为过渡市）


def _archive_calendar(dates: list[str]) -> dict[str, Any]:
    """披露归档起止日之间的开市日缺口，不替换或补造参与 ADX 的日期。"""
    from client.services.report_dates import BEIJING, closed_trade_window

    if not dates:
        return {"window_start": None, "missing_dates": None, "calendar_error": "缺少可核验的日线归档"}
    try:
        days = closed_trade_window(date.fromisoformat(dates[-1]), len(dates), now=datetime.now(BEIJING),
                                   start=date.fromisoformat(dates[0]))
        official = {d.isoformat() for d in days}
        if not official.issuperset(dates):
            raise ValueError("归档中包含无法核验的收盘日期")
    except ValueError as error:
        return {"window_start": dates[0], "missing_dates": None, "calendar_error": str(error)}
    return {"window_start": dates[0], "missing_dates": sorted(official.difference(dates)), "calendar_error": None}


class MarketEnv:
    """全市场 ADX 分布扫描器（软过期缓存：过期返回旧值 + 后台线程刷新）"""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}  # date -> (过期 monotonic, 数据)
        self._refreshing: dict[str, Future[dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def get_market_env(self, date: str | None = None) -> dict[str, Any]:
        """获取市场环境判定

        缓存命中/过期均立即返回；过期时后台线程刷新（用户无感知）。
        date: 截止交易日（YYYY-MM-DD），None 由调用方先归一化。
        """
        date = date or _latest_date()
        with self._lock:
            cached = self._cache.get(date)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            task = self._refreshing.get(date)
            owner = task is None
            if task is None:
                task = self._refreshing[date] = Future()
                if cached:
                    try:
                        threading.Thread(target=self._refresh, args=(date, task), daemon=True,
                                         name=f"market_env_{date}").start()
                    except RuntimeError:
                        del self._refreshing[date]
                        raise
        if cached:
            return cached[1]
        return self._refresh(date, task) if owner else task.result()

    def clear(self) -> None:
        """清空缓存（手动刷新接口 refresh=1 调用，下次访问重新计算）"""
        with self._lock:
            self._cache.clear()
            self._refreshing.clear()

    def _refresh(self, date: str, task: Future[dict[str, Any]]) -> dict[str, Any]:
        """让同日请求共享结果或异常；手动清理前的计算不得写回新缓存。"""
        try:
            data = self._compute(date)
        except BaseException as exc:
            task.set_exception(exc)
            raise
        else:
            task.set_result(data)
            return data
        finally:
            with self._lock:
                if self._refreshing.get(date) is task:
                    del self._refreshing[date]
                    if task.exception() is None:
                        self._cache[date] = (time.monotonic() + self._ttl(), task.result())

    def _compute(self, date: str) -> dict[str, Any]:
        """计算沪深京 A 股的 ADX 分布，非股票与无效股票分开计数。"""
        dates, all_data = _load_daily_window(date, _LOOKBACK)
        target_date = dates[-1] if dates else ""
        calendar = _archive_calendar(dates)

        adx_list: list[float] = []
        excluded_count = 0
        for code, (o, h, l, c) in all_data.items():
            digits, _, market = code.partition(".")
            if not is_a_share(digits, market.lower()):
                excluded_count += 1
                continue
            # 缺损窗口整股排除，不向前借数。四价相同且为正时仍可能是真实停牌。
            if not (len(o) == len(h) == len(l) == len(c) == _LOOKBACK):
                continue
            if not (np.isfinite(h) & (l > 0) & (l <= o) & (o <= h) & (l <= c) & (c <= h)).all():
                continue
            adx = talib.ADX(h, l, c, _ADX_PERIOD)
            if len(adx) and math.isfinite(adx[-1]) and 0 <= adx[-1] <= 100:
                adx_list.append(float(adx[-1]))
        n = len(adx_list)
        invalid_count = len(all_data) - excluded_count - n
        if not n:
            return {**self._empty(target_date, invalid_count, excluded_count), **calendar}

        trend = sum(1 for v in adx_list if v >= _ADX_TREND)
        rng = sum(1 for v in adx_list if v <= _ADX_RANGE)
        ratio = trend / n
        if ratio >= _TREND_RATIO:
            label = "趋势市"
        elif ratio <= _RANGE_RATIO:
            label = "震荡市"
        else:
            label = "过渡市"

        return {
            **calendar,
            "date": target_date,
            "as_of": target_date,
            "universe": _UNIVERSE,
            "excluded_count": excluded_count,
            "stock_count": n,
            "invalid_count": invalid_count,
            "trending_ratio": round(ratio, 4),
            "label": label,
            "avg_adx": round(sum(adx_list) / n, 2),
            "breakdown": {
                "trend": trend,
                "transition": n - trend - rng,
                "range": rng,
            },
        }

    @staticmethod
    def _empty(target_date: str, invalid_count: int = 0, excluded_count: int = 0) -> dict[str, Any]:
        """无有效数据时的空环境（label=未知，字段归零/None）"""
        return {
            "date": target_date,
            "as_of": target_date or None,
            "universe": _UNIVERSE,
            "excluded_count": excluded_count,
            "stock_count": 0,
            "invalid_count": invalid_count,
            "trending_ratio": None,
            "label": "未知",
            "avg_adx": None,
            "breakdown": {"trend": 0, "transition": 0, "range": 0},
        }

    @staticmethod
    def _ttl() -> float:
        """按是否 A 股交易时段返回缓存有效期（非交易时段数据静止用长缓存）"""
        cur = datetime.now().time()
        is_trading = (dtime(9, 30) <= cur <= dtime(11, 30)) or (dtime(13, 0) <= cur <= dtime(15, 0))
        return _TTL_TRADE if is_trading else _TTL_IDLE


_env = MarketEnv()


def get_market_env(date: str | None = None) -> dict[str, Any]:
    """模块级入口：date 归一化后进入缓存方法（None → 最新交易日，保证缓存 key 一致）"""
    return _env.get_market_env(date or _latest_date())


def clear_market_env() -> None:
    """清空市场环境缓存（手动刷新 refresh=1 调用）"""
    _env.clear()
