"""全市场扫描结果 TTL 缓存（数据源共享）

涨跌停/情绪/概览/板块排名等接口每次做全市场 get_full_tick 扫描（1~10s），
结果在短时间内几乎不变，用 TTL 缓存消除重复扫描：
交易时段短缓存（秒级），非交易时段数据静止用长缓存（分钟级）。

各数据源共用此缓存，key 前缀一致，
手动刷新路由 clear_scan_cache 一次即可同时清除。

性能优化：后台预热线程在交易时段每 60 秒更新，并按五分钟窗口记录市场情绪。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dtime
from functools import wraps
from typing import Any, Callable

logger = logging.getLogger(__name__)

_SCAN_CACHE: dict = {}
_SCAN_LOCK = threading.Lock()
_MISS = object()
# 容量上限：超过后清理过期条目，防止按 code 的缓存（5日分时等）长期运行无界增长
_MAX_CACHE_ITEMS = 500


def _cache_get(key: str) -> Any:
    with _SCAN_LOCK:
        item = _SCAN_CACHE.get(key)
        if item and item[0] > time.monotonic():
            return item[1]
        return _MISS


def _cache_set(key: str, value: Any, ttl: float) -> None:
    with _SCAN_LOCK:
        _SCAN_CACHE[key] = (time.monotonic() + ttl, value)
        if len(_SCAN_CACHE) > _MAX_CACHE_ITEMS:
            deadline = time.monotonic()
            for k in [k for k, v in _SCAN_CACHE.items() if v[0] <= deadline]:
                _SCAN_CACHE.pop(k, None)


def clear_scan_cache(key: str) -> None:
    """清除指定前缀的扫描缓存（手动刷新接口调用）"""
    with _SCAN_LOCK:
        for k in [k for k in _SCAN_CACHE if k.startswith(key + ":")]:
            _SCAN_CACHE.pop(k, None)


def _cache_ttl(trade_ttl: float, idle_ttl: float) -> float:
    """按是否 A 股交易时段返回缓存有效期（交易时段 9:30~11:30 / 13:00~15:00）"""
    cur = datetime.now().time()
    is_trading = (dtime(9, 30) <= cur <= dtime(11, 30)) or (dtime(13, 0) <= cur <= dtime(15, 0))
    return trade_ttl if is_trading else idle_ttl


def scan_cached(key: str, ttl: float = 0, trade_ttl: float = 0, idle_ttl: float = 0) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """全市场扫描结果 TTL 缓存装饰器

    命中缓存直接返回；未命中执行原方法并写入缓存（None 不缓存）。
    固定 TTL 用 ttl；交易/非交易分档用 trade_ttl + idle_ttl。
    参数参与缓存 key（不同 top_n/direction 分开缓存）。
    """

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            ckey = f"{key}:{args}:{kwargs}"
            cached = _cache_get(ckey)
            if cached is not _MISS:
                return cached
            result = fn(self, *args, **kwargs)
            if result is not None:
                if trade_ttl or idle_ttl:
                    _cache_set(ckey, result, _cache_ttl(trade_ttl, idle_ttl))
                else:
                    _cache_set(ckey, result, ttl)
            return result
        return wrapper
    return deco


# ── 后台预热线程（交易时段每 20s 自动刷新热数据） ──
_prewarm_thread: threading.Thread | None = None
_prewarm_running = False


def _prewarm_loop() -> None:
    """后台预热线程：交易时段自动刷新市场概览/涨跌停/情绪等热数据

    QMT HTTP 桥接的扫描接口耗时 3-10s，首次访问会阻塞用户。
    后台线程提前计算并缓存，用户访问时直接命中缓存（毫秒级）。
    """
    global _prewarm_running
    _prewarm_running = True
    logger.info("[PREWARM] 市场数据预热线程启动")

    while _prewarm_running:
        try:
            # 仅交易日 + 交易时段预热（9:25~15:05，覆盖盘前准备到收盘后短暂窗口）
            # 六轮修复：原先只判 weekday()<5，节假日（工作日但休市）仍会每 60s
            # 跑 4 个全市场扫描，数据静止却持续占用单线程 QMT 桥接。改用交易日历。
            now = datetime.now()
            in_window = False
            if now.weekday() < 5:
                try:
                    from client.services.trading_calendar import is_trading_day
                    trading = is_trading_day(now.date())
                except Exception:  # noqa: BLE001 — 日历不可用时退回「工作日」判定
                    trading = True
                if trading:
                    from datetime import time as dtime
                    t = now.time()
                    in_window = (dtime(9, 25) <= t <= dtime(15, 5))

            if in_window:
                _do_prewarm()
            else:
                # 非交易时段：每 5 分钟检查一次（避免 CPU 空转）
                time.sleep(300)
                continue

            # 交易时段：每 60 秒预热一次（全市场扫描 3-10s，20s 周期会持续占住
            # QMT 单线程桥接队列，导致实时行情请求排队——60s 对齐最长 TTL）
            time.sleep(60)
        except Exception as e:
            logger.debug("[PREWARM] 预热线程异常: %s", e)
            time.sleep(30)


def _do_prewarm() -> None:
    """执行一次预热（后台线程调用）"""
    try:
        from client.services.data_source import DataSourceManager
        src = DataSourceManager().get_active()

        # 预热 market_overview（scan_cached 装饰器会检查 TTL）
        try:
            src.get_market_overview()
        except Exception as e:
            logger.debug("[PREWARM] 预热 market_overview 失败: %s", e)

        # 预热 limit_up_down
        try:
            src.get_limit_up_down_stats()
        except Exception as e:
            logger.debug("[PREWARM] 预热 limit_up_down 失败: %s", e)

        # 仅此处记录历史，用户打开行情或 AI 查询不会造成额外采样。
        try:
            from client.services.market_service import MarketService
            sentiment = src.get_market_sentiment()
            if sentiment:
                MarketService()._record_sentiment_snapshot(sentiment)
        except Exception:
            logger.exception("[PREWARM] 市场情绪预热或采样失败")

        # 预热 sectors_performance
        try:
            src.get_all_sectors_performance(top_n=20)
        except Exception as e:
            logger.debug("[PREWARM] 预热 sectors_performance 失败: %s", e)

        logger.debug("[PREWARM] 市场数据预热完成")
    except Exception as e:
        logger.debug("[PREWARM] 预热失败: %s", e)


def start_prewarm() -> None:
    """启动后台预热线程（Flask 启动时调用一次）"""
    global _prewarm_thread
    if _prewarm_thread is not None and _prewarm_thread.is_alive():
        return
    _prewarm_thread = threading.Thread(target=_prewarm_loop, daemon=True, name="market-prewarm")
    _prewarm_thread.start()
