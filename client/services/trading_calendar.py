"""
交易日历 — 判断 A 股交易日

用法:
    from client.services.trading_calendar import is_trading_day
    if is_trading_day():
        print("今天是交易日")
"""
from __future__ import annotations

import json
import logging
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

CACHE_PATH = Path.home() / ".qtrader" / "trade_calendar.json"
VERIFIED_SOURCE = "akshare_sina"


@dataclass(frozen=True)
class VerifiedTradingDays:
    """来自独立交易日历的覆盖区间和有序开市日。"""

    source: str
    days: tuple[date, ...]

    def through(self, day: date) -> tuple[date, ...]:
        """只返回指定交易日之前（含当日）的已核验开市日。"""
        if not self.days or not self.days[0] <= day <= self.days[-1]:
            raise ValueError(f"交易日历未核验 {day}")
        if day not in self.days:
            raise ValueError(f"{day} 不是交易日")
        return self.days[:bisect_right(self.days, day)]


def _is_weekend(d: date) -> bool:
    return d.weekday() >= 5


class TradingCalendar:
    """交易日判断（缓存 + fallback）"""

    def __init__(self) -> None:
        self._open_days: set[str] = set()
        self._fetched_at: Optional[str] = None
        self._verified: VerifiedTradingDays | None = None
        self._load_cache()

    def _load_cache(self) -> None:
        """加载本地缓存"""
        if CACHE_PATH.exists():
            try:
                data: dict[str, Any] = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                self._open_days = set(data.get("open_days", []))
                self._fetched_at = data.get("fetched_at")
                if data.get("source") == VERIFIED_SOURCE and self._open_days:
                    days = tuple(sorted(date.fromisoformat(day) for day in self._open_days))
                    if data.get("covered_from") == str(days[0]) and data.get("covered_to") == str(days[-1]):
                        self._verified = VerifiedTradingDays(VERIFIED_SOURCE, days)
            except Exception:
                pass

    def _save_cache(self) -> None:
        """保存本地缓存"""
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {"open_days": sorted(self._open_days), "fetched_at": self._fetched_at}
        if self._verified is not None:
            data.update(source=self._verified.source, covered_from=str(self._verified.days[0]),
                        covered_to=str(self._verified.days[-1]))
        CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def refresh(self) -> bool:
        """刷新交易日历：AkShare 官方日历（含未来交易日）→ 本地日K表回落

        原实现请求第三方 LLM 网关域（opencode.ai/zen/go），且**从未被生产代码
        调用** → `is_trading_day` 长期退化为「工作日」判定，节假日被当交易日
        （影响 定时任务 / 预热窗口 / 数据缺口检测）。
        """
        official = self._fetch_akshare()
        # 已有可信缓存时，不让一次网络故障将其替换为库内行情日期。
        if not official and self._verified is not None:
            return False
        days = official or self._fetch_mysql()
        if not days:
            return False
        self._open_days = set(days)
        self._verified = (VerifiedTradingDays(VERIFIED_SOURCE, tuple(sorted(map(date.fromisoformat, self._open_days))))
                          if official else None)
        self._fetched_at = datetime.now().isoformat()
        self._save_cache()
        return True

    def verified_days(self) -> VerifiedTradingDays:
        """读取可信日历；旧缓存和库内日期集合不提供报表日期证明。"""
        if self._verified is None:
            raise ValueError("缺少可信交易日历，请刷新交易日历后再生成报表")
        return self._verified

    @staticmethod
    def _fetch_akshare() -> list[str]:
        """AkShare 交易日历（`tool_trade_date_hist_sina`，含当年全部交易日、含未来）"""
        try:
            import akshare as ak

            df = ak.tool_trade_date_hist_sina()
            return [d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
                    for d in df["trade_date"].tolist()]
        except Exception as e:  # noqa: BLE001 — 网络/依赖不可用则回落
            logger.warning("AkShare 交易日历获取失败: %s", e)
            return []

    @staticmethod
    def _fetch_mysql() -> list[str]:
        """回落：本地 `trade_stock_daily` 已采集的交易日

        **无未来日期**（当日数据要收盘后才入库），故仅作离线兜底——判断"今天"
        是否交易日仍以 AkShare 为准。
        """
        try:
            from client.services.db_pool import execute_query

            rows = execute_query("SELECT DISTINCT trade_date FROM trade_stock_daily")
            return [str(r["trade_date"])[:10] for r in rows]
        except Exception as e:  # noqa: BLE001
            logger.warning("本地交易日历回落失败: %s", e)
            return []

    def is_trading_day(self, d: Optional[date] = None) -> bool:
        """判断是否交易日

        优先查缓存，缓存不在范围内则 fallback 到 weekday()
        """
        if d is None:
            d = date.today()

        date_str = d.isoformat()

        # 有缓存且日期在覆盖范围内
        if self._open_days:
            # 检查缓存是否覆盖该日期（最近 1 年内）
            if self._fetched_at:
                fetch_date = datetime.fromisoformat(self._fetched_at).date()
                if abs((d - fetch_date).days) < 365:
                    return date_str in self._open_days

        # fallback: 周末判定
        return not _is_weekend(d)

    def is_degraded(self, d: Optional[date] = None) -> bool:
        """该日期是否不在日历覆盖范围内（True = 正在用工作日 fallback）

        成本模块用它标注 `calendar_degraded`：节假日判定可能偏差时必须自己说出来。
        """
        if d is None:
            d = date.today()
        if not self._open_days:
            return True
        if not self._fetched_at:
            return True
        try:
            fetch_date = datetime.fromisoformat(self._fetched_at).date()
            return abs((d - fetch_date).days) >= 365
        except Exception:
            return True

    def previous_trading_day(self, d: Optional[date] = None,
                             include_today: bool = False) -> Optional[date]:
        """返回 `d` 之前最近的交易日；找不到返回 None

        `include_today=True` 时若 `d` 本身是交易日则返回 `d`。
        最多回看 30 个自然日（覆盖春节/国庆长假）。
        """
        if d is None:
            d = date.today()
        cursor = d if include_today else d - timedelta(days=1)
        for _ in range(30):
            if self.is_trading_day(cursor):
                return cursor
            cursor -= timedelta(days=1)
        return None

    def nth_trading_day_after(self, day: date, count: int) -> date:
        """取指定日期之后的第 N 个实际交易日；日历不覆盖时明确报错。"""
        if count < 1:
            raise ValueError("交易日序号必须大于零")
        days = sorted(self._open_days)
        key = day.isoformat()
        index = bisect_right(days, key) + count - 1
        if not days or key < days[0] or index >= len(days):
            raise ValueError(f"交易日历未覆盖 {key} 之后的第 {count} 个交易日，请先更新交易日历")
        return date.fromisoformat(days[index])


_calendar: Optional[TradingCalendar] = None


def get_calendar() -> TradingCalendar:
    global _calendar
    if _calendar is None:
        _calendar = TradingCalendar()
    return _calendar


def is_trading_day(d: Optional[date] = None) -> bool:
    return get_calendar().is_trading_day(d)


def is_degraded(d: Optional[date] = None) -> bool:
    return get_calendar().is_degraded(d)


def previous_trading_day(d: Optional[date] = None,
                         include_today: bool = False) -> Optional[date]:
    return get_calendar().previous_trading_day(d, include_today=include_today)
