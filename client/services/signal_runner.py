"""
信号评估器 — 将策略加载 + K 线数据 + 持仓信息转化成信号（Backtrader 驱动）

职责:
  - 接收 Route 配置，获取 K 线数据
  - 用 Backtrader 驱动 bt.Strategy 策略类取最新信号（signal_only + 持仓注入）
  - 返回 Signal 领域模型
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING, Any, Optional

import numpy as np

from client.domain.models import (
    Signal, SignalSide, StrategyMeta, Route,
)
from client.services.data_source import DataSource, DataSourceManager
from client.services.qmt_utils import DIVIDEND_TYPE
from client.services.strategy_loader import StrategyLoader, get_strategy_loader

if TYPE_CHECKING:
    import backtrader as bt

# 日线 bar 的"收完"时刻（A 股 15:00 收盘）
_DAILY_BAR_CLOSE = dtime(15, 0)


@dataclass(frozen=True)
class SignalEvaluation:
    """一次策略评估的结果及所用最后一根已完成 K 线。"""

    status: str
    signal: Signal | None = None
    observed_at: str | None = None


def drop_unfinished_bar(kline: Optional[dict], period: str,
                        now: Optional[datetime] = None) -> Optional[dict]:
    """丢弃 K 线中尚未收完的最后一根 bar（已收完则原样返回）

    实时评估取的是"最新一根 bar"，而盘中那根**尚未收完**：其上的信号在 bar 收完后
    会消失（假信号），收完后才成形的信号则永远看不到（2026-10-08 收盘后对照实验实证：
    用与实时完全相同的 480 根窗口重放，`latest_signal = None`，而实时成交了）。
    故评估前统一回退一根。是否收完按 bar 的**结束时刻**判断：

    - 1m：末根时间戳 + 1 分钟 <= now
    - 其它（日线口径，含周/月线）：当日 15:00 <= now

    Args:
        kline: 行情 K 线（dates 为 YYYYMMDD 或 YYYYMMDDHHMMSS）
        period: 周期（"1m" / "1d" 等）
        now: 当前时刻（缺省取系统时间；注入便于测试）

    Returns:
        截断后的 K 线（**新 dict**，不改原对象——原对象可能来自进程级 K 线缓存）；
        最后一根已收完时原样返回；截断后无 bar 时返回 None（调用方据此放弃本轮）
    """
    if not kline or not (dates := kline.get("dates")):
        return kline
    now = now or datetime.now()
    last = str(dates[-1])
    if period == "1m":
        end = datetime.strptime(last[:12], "%Y%m%d%H%M") + timedelta(minutes=1)
    else:
        end = datetime.combine(datetime.strptime(last[:8], "%Y%m%d").date(),
                               _DAILY_BAR_CLOSE)
    if now >= end:
        return kline
    n = len(dates)
    out = {k: (v[:-1] if isinstance(v, list) and len(v) == n else v)
           for k, v in kline.items()}
    return out if out.get("dates") else None


# ── 进程级 K 线短缓存（六轮 P2-3）──
# 一次「持仓计划生成」会对同一只股票跑 9 个策略，K 线内容完全相同。
# TTL 取 10s：足够覆盖一次批量评估，又不会让盘中价格明显滞后。
_KLINE_TTL = 10.0
_kline_cache: dict[tuple[str, str, int, str], tuple[float, DataSource, datetime, dict]] = {}
_kline_lock = threading.Lock()
_KLINE_MAX_KEYS = 64


def _reset_kline_cache() -> None:
    """清空 K 线缓存（测试隔离用）"""
    with _kline_lock:
        _kline_cache.clear()


def _get_cached_kline(market: DataSource, code: str, period: str,
                      count: int, *, as_of: datetime | None = None) -> Optional[dict]:
    """同一行情源、同一根 K 线结束前复用短缓存，未收完的样本不能跨收盘沿用。

    复权口径显式传 front（spec 49）：策略信号评估与回测/落库同口径，
    避免"跟随 QMT 终端设置"导致信号在不同机器上不一致。
    """
    key = (code, period, int(count), DIVIDEND_TYPE)
    stamp = as_of or datetime.now()
    window = (stamp.replace(second=0, microsecond=0) if period == "1m" else
              datetime.combine(stamp.date(), _DAILY_BAR_CLOSE if stamp.time() >= _DAILY_BAR_CLOSE else dtime()))
    now = time.monotonic()
    with _kline_lock:
        item = _kline_cache.get(key)
        if item is not None and now - item[0] < _KLINE_TTL and item[1] is market and item[2] == window:
            return item[3]

    kline = market.get_kline(code, period=period, count=count,
                             dividend_type=DIVIDEND_TYPE)

    with _kline_lock:
        # 只缓存成功结果（失败不缓存，避免把瞬时故障固化 10s）
        current = _kline_cache.get(key)
        if kline is not None and (current is None or current[0] <= now):
            _kline_cache[key] = (now, market, window, kline)
            if len(_kline_cache) > _KLINE_MAX_KEYS:
                oldest = sorted(_kline_cache, key=lambda k: _kline_cache[k][0])
                for k in oldest[:len(_kline_cache) - _KLINE_MAX_KEYS]:
                    _kline_cache.pop(k, None)
    return kline


class SignalRunner:
    """信号评估器

    将策略 + 行情 + 持仓 -> 信号的核心转换器。
    """

    market: DataSource
    _loader: StrategyLoader

    def __init__(self, market_service: Optional[DataSource] = None,
                 now: Optional[Any] = None) -> None:
        self.market = market_service or DataSourceManager().get_active()
        self._loader = get_strategy_loader()
        self._now = now or datetime.now

    # ── 单条路由评估 ──

    def run(self, route: Route, positions: Optional[dict[str, dict[str, Any]]] = None) -> Optional[Signal]:
        """执行单条路由的策略评估（Backtrader 驱动）

        Args:
            route: 策略路由（股票+策略+参数绑定）
            positions: 当前持仓 {stock_code: {"qty": int, "cost": float, ...}}

        Returns:
            Signal 对象，数据不足或策略未迁移/错误返回 None
        """
        return self.evaluate(route, positions).signal

    def evaluate(self, route: Route, positions: dict[str, dict[str, Any]] | None = None) -> SignalEvaluation:
        """保留数据不足、评估错误和未触发之间的区别。"""
        strategy_cls = self._loader.get_strategy(route.strategy_key)
        if strategy_cls is None:
            return SignalEvaluation("failed")
        return self._run_backtrader(route, strategy_cls, positions)

    def _run_backtrader(
        self,
        route: Route,
        strategy_cls: type[bt.Strategy],
        positions: Optional[dict[str, dict[str, Any]]] = None,
    ) -> SignalEvaluation:
        """用 Backtrader 驱动 bt.Strategy 策略类取最新信号"""
        meta = self._loader.get_meta(route.strategy_key)
        period: str = getattr(meta, "timeframe", "1d") if meta else "1d"
        count: int = 480 if period == "1m" else 120
        # 六轮 P2-3：同一只股票在一次「持仓计划生成」里会被 9 个策略各评估一次，
        # K 线内容完全相同（同 code/period/count）。此处加进程级短 TTL 缓存，
        # 把 9 次 QMT K 线 HTTP 合并为 1 次。
        # 以开始取数的时间判断完整性，不能在等待数据期间把旧快照算成已完成。
        checked_at = self._now()
        kline: Optional[dict] = _get_cached_kline(
            self.market, route.stock_code, period, count, as_of=checked_at)
        if kline is None:
            return SignalEvaluation("insufficient_data")
        # 丢掉尚未收完的最后一根 bar（盘中那根上的信号收完后会消失）
        kline = drop_unfinished_bar(kline, period, checked_at)
        if kline is None:
            return SignalEvaluation("insufficient_data")

        merged: dict[str, Any] = dict(meta.default_params) if meta and meta.default_params else {}
        merged.update(route.custom_params)
        # 持仓注入（仅策略类声明的参数，由引擎 _getkeys 过滤）
        pos: dict[str, Any] = (positions or {}).get(route.stock_code, {})
        if isinstance(pos, dict):
            for key, val in (("position_qty", pos.get("qty", 0)),
                             ("position_cost", pos.get("cost", 0)),
                             ("held_days", pos.get("held_days", 0))):
                if key in strategy_cls.params._getkeys():
                    merged[key] = val

        dates = kline.get("dates") or []
        observed_at = str(dates[-1]) if dates else None
        required_bars = max(30, int(merged.get("min_bars", 30)))
        if not dates or len(kline.get("close") or []) < required_bars:
            return SignalEvaluation("insufficient_data", observed_at=observed_at)
        from client.services.backtrader_engine import BacktraderEngine
        r: dict = BacktraderEngine().run(route.strategy_key, route.stock_code,
                                   kline=kline, params=merged, signal_only=True)
        if r.get("error"):
            return SignalEvaluation("failed", observed_at=observed_at)
        latest: Optional[dict] = r.get("latest_signal")
        if not latest or latest.get("signal", "hold") == "hold":
            return SignalEvaluation("not_triggered", observed_at=observed_at)

        try:
            side = SignalSide(latest["signal"])
        except ValueError:
            return SignalEvaluation("failed", observed_at=observed_at)
        return SignalEvaluation("triggered", Signal(
            side=side,
            stock_code=route.stock_code,
            price=latest.get("price", 0),
            qty=latest.get("qty"),
            qty_pct=latest.get("qty_pct"),
            reason=latest.get("reason", ""),
            strategy_key=route.strategy_key,
        ), observed_at)

    # ── 批量评估 ──

    def run_batch(
        self,
        routes: list[Route],
        positions: Optional[dict[str, dict[str, Any]]] = None,
    ) -> list[Signal]:
        """批量执行多条路由的策略评估

        Args:
            routes: 策略路由列表
            positions: 当前持仓 {code: {...}}

        Returns:
            非 hold 的信号列表（按 priority 降序排列）
        """
        signals: list[Signal] = []
        for route in routes:
            signal = self.run(route, positions)
            if signal is not None:
                signals.append(signal)

        # 按 priority 降序排列（同股票多策略 route 用 股票+策略 双键匹配，避免覆盖）
        route_map: dict[tuple[str, str], Route] = {
            (r.stock_code, r.strategy_key): r for r in routes
        }
        signals.sort(
            key=lambda s: route_map.get(
                (s.stock_code, s.strategy_key), Route(stock_code="")).priority,
            reverse=True,
        )
        return signals

    # ── 数据转换 ──

    @staticmethod
    def _kline_to_ndarray(kline: dict) -> dict[str, Any]:
        """将市场服务返回的 K 线 dict 转为 numpy ndarray dict

        供策略类 / 批量快速通道使用的 numpy 数组格式。

        Args:
            kline: get_kline() 返回的 K 线数据（包含 dates/close/open 等列表）

        Returns:
            {"close": ndarray, "open": ndarray, "high": ndarray,
             "low": ndarray, "volume": ndarray, "amount": ndarray,
             "trade_date": ndarray}
        """
        result: dict[str, Any] = {}
        for field in ["close", "open", "high", "low", "volume", "amount"]:
            values = kline.get(field)
            result[field] = np.array(values, dtype=float) if values else np.array([])
        # 交易日字符串数组（保持原样）
        result["trade_date"] = np.array(kline.get("dates", []), dtype=str)
        return result
