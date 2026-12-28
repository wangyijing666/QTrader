"""
K 线形态选股雷达 — TA-Lib CDL 全市场扫描（02-14 spec）

从 MySQL `trade_stock_daily` 批量加载全市场最近日K，用 talib 61 种 CDL_* 形态
函数识别每只股票**最后一根 K 线**的形态，提供：
  - scan_all:    各形态聚合统计（前端表格：形态/看涨数/看跌数/命中数/强信号数）
  - scan_pattern: 单形态个股列表（前端点击形态展示）

口径（02-13 / 02-14 spec）：
  - 输入 float64 ndarray；CDL 需足够上下文（LOOKBACK=60 覆盖全部形态 lookback）
  - 只取每只最后一根非零信号，strength>0 看涨 / <0 看跌，|strength|==200 强信号
  - 数据不足 LOOKBACK 根的股票跳过；聚合 direction 由当日信号多数方决定
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import talib

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT / "qmt_collect") not in sys.path:
    sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import execute_query, execute_write, fetch_records  # noqa: E402

logger = logging.getLogger(__name__)

LOOKBACK = 60  # 单股取最近 K 线根数（CDL 最长 lookback ~13，60 足够全部形态）

# ── MySQL 扫描结果持久化（02-14 §性能优化）──
# 形态结果只依赖「目标交易日 + 历史日K」，同一日期算一次即恒定：
# 内存 TTL 缓存过期/服务重启后无需重算（冷扫 ~10s → 命中 ~50ms）。
_SCAN_TABLE = "pattern_scan_cache"
_SCAN_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS " + _SCAN_TABLE + " ("
    "  trade_date VARCHAR(10) NOT NULL,"
    "  scanned INT NOT NULL DEFAULT 0,"
    "  payload LONGBLOB NOT NULL,"
    "  updated_at DATETIME NOT NULL,"
    "  PRIMARY KEY (trade_date),"
    "  KEY idx_updated (updated_at)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
)
_SCAN_KEEP_DATES = 40          # 只保留最近 N 个扫描日，避免表无界增长
_PERSIST_ENABLED = True        # 单元测试可关闭（避免跨用例读到陈旧扫描结果）
_scan_table_ready = False
_scan_table_lock = threading.Lock()

# 进程内一级缓存（避免重复读/解压 MySQL）
_mem_cache: dict[str, dict[str, Any]] = {}
_mem_lock = threading.Lock()

# 同一交易日的并发扫描去重（启动预热与用户请求同时到达时只算一次）
_inflight: dict[str, threading.Lock] = {}
_inflight_guard = threading.Lock()


def _get_inflight(date: str) -> threading.Lock:
    with _inflight_guard:
        lock = _inflight.get(date)
        if lock is None:
            lock = threading.Lock()
            _inflight[date] = lock
        return lock


def _mem_get(date: str) -> dict[str, Any] | None:
    with _mem_lock:
        return _mem_cache.get(date)


def _mem_set(date: str, value: dict[str, Any]) -> None:
    with _mem_lock:
        _mem_cache[date] = value
        if len(_mem_cache) > 10:
            for k in sorted(_mem_cache)[:-10]:
                _mem_cache.pop(k, None)


def _ensure_scan_table() -> bool:
    """惰性建表（失败降级为无持久化，不影响扫描本身）"""
    global _scan_table_ready
    if _scan_table_ready:
        return True
    with _scan_table_lock:
        if _scan_table_ready:
            return True
        try:
            execute_write(_SCAN_TABLE_DDL)
            _scan_table_ready = True
        except Exception as e:  # noqa: BLE001 — 持久化是优化项，失败需降级
            logger.warning("[形态雷达] 扫描缓存表不可用（降级为纯内存缓存）: %s", e)
            _scan_table_ready = False
    return _scan_table_ready


def set_persist_enabled(enabled: bool) -> None:
    """开关 MySQL 持久化缓存（测试隔离用；关闭后仅保留进程内缓存）"""
    global _PERSIST_ENABLED
    _PERSIST_ENABLED = bool(enabled)


def clear_caches() -> None:
    """清空进程内缓存（测试隔离/手动刷新用）"""
    with _mem_lock:
        _mem_cache.clear()


def _load_persisted(date: str) -> dict[str, Any] | None:
    if not _PERSIST_ENABLED or not date or not _ensure_scan_table():
        return None
    try:
        rows = execute_query(
            f"SELECT payload FROM {_SCAN_TABLE} WHERE trade_date = %s", (date,))
        if not rows:
            return None
        return json.loads(zlib.decompress(rows[0]["payload"]).decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.debug("[形态雷达] 读取扫描缓存失败 date=%s: %s", date, e)
        return None


def _persist(date: str, result: dict[str, Any]) -> None:
    if not _PERSIST_ENABLED or not date or not _ensure_scan_table():
        return
    try:
        blob = zlib.compress(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        execute_write(
            f"INSERT INTO {_SCAN_TABLE} (trade_date, scanned, payload, updated_at) "
            "VALUES (%s, %s, %s, NOW()) "
            "ON DUPLICATE KEY UPDATE scanned=VALUES(scanned), "
            "payload=VALUES(payload), updated_at=NOW()",
            (date, int(result.get("scanned", 0)), blob))
        # 保留最近 N 个扫描日
        execute_write(
            f"DELETE FROM {_SCAN_TABLE} WHERE trade_date NOT IN ("
            f"  SELECT trade_date FROM (SELECT trade_date FROM {_SCAN_TABLE} "
            f"  ORDER BY trade_date DESC LIMIT %s) t)",
            (_SCAN_KEEP_DATES,))
    except Exception as e:  # noqa: BLE001
        logger.debug("[形态雷达] 写入扫描缓存失败 date=%s: %s", date, e)

# 61 种 CDL 形态 → 中文名（方向由实际信号符号动态决定，不在此硬编码）
PATTERN_NAMES: dict[str, str] = {
    "CDL2CROWS": "两只乌鸦",
    "CDL3BLACKCROWS": "三只乌鸦",
    "CDL3INSIDE": "三内部上涨",
    "CDL3LINESTRIKE": "三线打击",
    "CDL3OUTSIDE": "三外部上涨",
    "CDL3STARSINSOUTH": "南方三星",
    "CDL3WHITESOLDIERS": "三白兵",
    "CDLABANDONEDBABY": "弃婴形态",
    "CDLADVANCEBLOCK": "前进受阻",
    "CDLBELTHOLD": "捉腰带线",
    "CDLBREAKAWAY": "破位形态",
    "CDLCLOSINGMARUBOZU": "收盘光头光脚",
    "CDLCONCEALBABYSWALL": "藏婴吞没",
    "CDLCOUNTERATTACK": "反击线",
    "CDLDARKCLOUDCOVER": "乌云盖顶",
    "CDLDOJI": "十字星",
    "CDLDOJISTAR": "十字星形态",
    "CDLDRAGONFLYDOJI": "蜻蜓十字",
    "CDLENGULFING": "吞没形态",
    "CDLEVENINGDOJISTAR": "黄昏十字星",
    "CDLEVENINGSTAR": "黄昏之星",
    "CDLGAPSIDESIDEWHITE": "向上跳空并列阳线",
    "CDLGRAVESTONEDOJI": "墓碑十字",
    "CDLHAMMER": "锤子线",
    "CDLHANGINGMAN": "吊人线",
    "CDLHARAMI": "孕线",
    "CDLHARAMICROSS": "十字孕线",
    "CDLHIGHWAVE": "长脚十字",
    "CDLHIKKAKE": "追击形态",
    "CDLHIKKAKEMOD": "修正追击形态",
    "CDLHOMINGPIGEON": "家鸽形态",
    "CDLIDENTICAL3CROWS": "三胞胎乌鸦",
    "CDLINNECK": "颈内线",
    "CDLINVERTEDHAMMER": "倒锤子线",
    "CDLKICKING": "反冲形态",
    "CDLKICKINGBYLENGTH": "按长度反冲",
    "CDLLADDERBOTTOM": "梯底形态",
    "CDLLONGLEGGEDDOJI": "长脚十字星",
    "CDLLONGLINE": "长实体线",
    "CDLMARUBOZU": "光头光脚",
    "CDLMATCHINGLOW": "相同低价",
    "CDLMATHOLD": "待变形态",
    "CDLMORNINGDOJISTAR": "早晨十字星",
    "CDLMORNINGSTAR": "早晨之星",
    "CDLONNECK": "颈上线",
    "CDLPIERCING": "曙光初现",
    "CDLRICKSHAWMAN": "黄包车夫",
    "CDLRISEFALL3METHODS": "三法形态",
    "CDLSEPARATINGLINES": "分离线",
    "CDLSHOOTINGSTAR": "射击之星",
    "CDLSHORTLINE": "短实体线",
    "CDLSPINNINGTOP": "纺锤线",
    "CDLSTALLEDPATTERN": "停顿形态",
    "CDLSTICKSANDWICH": "三明治形态",
    "CDLTAKURI": "探水竿",
    "CDLTASUKIGAP": "跳空并列阴阳线",
    "CDLTHRUSTING": "插入形态",
    "CDLTRISTAR": "三星形态",
    "CDLUNIQUE3RIVER": "独特三河",
    "CDLUPSIDEGAP2CROWS": "向上跳空两只乌鸦",
    "CDLXSIDEGAP3METHODS": "一侧跳空三法",
}

# 预取 CDL 函数对象（避免逐股 getattr 查找）
_CDL_FUNCS = [(name, getattr(talib, name)) for name in PATTERN_NAMES]


def get_all_patterns() -> list[str]:
    """全部 CDL 形态函数名"""
    return list(PATTERN_NAMES)


def is_valid_pattern(func: str) -> bool:
    """是否为合法 CDL 形态（大小写不敏感）"""
    return (func or "").upper() in PATTERN_NAMES


def get_pattern_name(func: str) -> str:
    """CDL 形态中文名（未知返回原名）"""
    return PATTERN_NAMES.get((func or "").upper(), func or "")


def fetch_stock_names(codes: list[str]) -> dict[str, str]:
    """从本地 MySQL trade_stock 批量查股票名称（零网络，优先于数据源）

    Args:
        codes: 股票代码列表（如 ['600519.SH', ...]）

    Returns:
        {stock_code: stock_name}
    """
    if not codes:
        return {}
    placeholders = ",".join(["%s"] * len(codes))
    rows = execute_query(
        f"SELECT stock_code, stock_name FROM trade_stock "
        f"WHERE stock_code IN ({placeholders})", tuple(codes))
    return {r["stock_code"]: r["stock_name"] or "" for r in rows}


def _scan_stock(o: Any, h: Any, l: Any, c: Any) -> dict[str, int]:
    """单只股票最后一根 K 线的形态信号

    Args:
        o/h/l/c: OHLC 序列（可转换为 float64）

    Returns:
        {CDL函数: strength}，仅含最后一根非零信号；无形态返回空 dict
    """
    o_arr = np.asarray(o, dtype=np.float64)
    h_arr = np.asarray(h, dtype=np.float64)
    l_arr = np.asarray(l, dtype=np.float64)
    c_arr = np.asarray(c, dtype=np.float64)
    signals: dict[str, int] = {}
    for func, fn in _CDL_FUNCS:
        out = fn(o_arr, h_arr, l_arr, c_arr)
        strength = int(out[-1])
        if strength:
            signals[func] = strength
    return signals


def _latest_date() -> str:
    """trade_stock_daily 最新交易日（YYYY-MM-DD），无数据返回空串

    MAX(trade_date) 走 idx_stock_daily_code_date 索引毫秒级，无需缓存。
    """
    rows = execute_query("SELECT MAX(trade_date) AS latest FROM trade_stock_daily")
    if not rows or not rows[0]["latest"]:
        return ""
    return str(rows[0]["latest"])


def _trading_dates_back(n: int, ref: str | None = None) -> list[str]:
    """最近 n 个有数据的交易日（升序）

    走 idx_stock_daily_date 覆盖索引（DISTINCT+LIMIT，实测 60 天 0.44s），
    比按自然日估算窗口精确：长假后不会少取，也不会像 2.5 倍系数那样多取 1.5 倍行。
    """
    if ref:
        rows = execute_query(
            "SELECT DISTINCT trade_date FROM trade_stock_daily "
            "WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
            (ref, n))
    else:
        rows = execute_query(
            "SELECT DISTINCT trade_date FROM trade_stock_daily "
            "ORDER BY trade_date DESC LIMIT %s", (n,))
    return sorted(str(r["trade_date"]) for r in rows)


def _load_all_arrays(target_date: str | None = None,
                     lookback: int = LOOKBACK) -> tuple[str, dict[str, tuple[Any, Any, Any, Any]]]:
    """为形态与相似走势保留实际截止日和日线数组的原接口。"""
    dates, data = _load_daily_window(target_date, lookback)
    return (dates[-1] if dates else "", data)


def _load_daily_window(target_date: str | None,
                       lookback: int) -> tuple[list[str], dict[str, tuple[Any, Any, Any, Any]]]:
    """批量加载全市场最近日K → 每只股票 4 个 float64 ndarray（快通道）

    按股票打包日线，避免驱动逐行构造日期和 Decimal 对象。保留原交易日窗口，
    不足 lookback 根的股票不参与扫描，不能用窗口外的旧价格补足。

    Returns:
        (升序归档日期, {stock_code: (open, high, low, close)})，各为 np.float64 一维数组
    """
    if target_date:
        end = str(target_date)
    else:
        end = _latest_date()
        if not end:
            return ([], {})

    dates = _trading_dates_back(lookback, ref=end)
    if not dates:
        return ([], {})
    end = dates[-1]

    _, rows = fetch_records(
        "SELECT stock_code, JSON_ARRAYAGG(JSON_ARRAY("
        "trade_date, open_price, high_price, low_price, close_price)) AS bars "
        "FROM trade_stock_daily "
        "WHERE trade_date >= %s AND trade_date <= %s "
        "GROUP BY stock_code ORDER BY stock_code",
        (dates[0], end),
    )

    data: dict[str, tuple[Any, Any, Any, Any]] = {}
    for code, packed in rows:
        # JSON_ARRAYAGG 不保证顺序。交易日为 ISO 日期，同股同日唯一。
        bars = sorted(json.loads(packed), key=lambda row: row[0])
        prices = np.asarray([row[1:] for row in bars], dtype=np.float64, order="F")
        if not np.isfinite(prices).all():
            raise ValueError(f"{code} 日线价格缺失或无效")
        if len(bars) < lookback:
            continue
        o, h, l, c = prices[-lookback:].T
        data[code] = (o, h, l, c)
    return (dates, data)


def _load_all_kline(target_date: str | None = None,
                    lookback: int = LOOKBACK) -> tuple[str, dict[str, pd.DataFrame]]:
    """批量加载全市场最近日K → DataFrame（兼容接口）

    热路径（形态雷达扫描）请用 _load_all_arrays，省去逐股 DataFrame 构造开销。
    """
    end, arrays = _load_all_arrays(target_date, lookback)
    data: dict[str, pd.DataFrame] = {}
    for code, (o, h, l, c) in arrays.items():
        data[code] = pd.DataFrame({
            "open": o, "high": h, "low": l, "close": c,
            "volume": np.zeros(len(c), dtype=np.float64),
        })
    return (end, data)


def _majority_dir(bullish: int, bearish: int) -> str:
    """聚合方向：看涨/看跌多数方，相等为 neutral"""
    if bullish > bearish:
        return "bullish"
    if bearish > bullish:
        return "bearish"
    return "neutral"


class PatternScanner:
    """形态选股雷达扫描器（三级缓存：进程内存 → MySQL 持久化 → 实时计算）"""

    def resolve_date(self, date: str | None = None) -> str:
        """归一化扫描日期：None 解析为最新交易日（保证缓存 key 一致）

        前端首次请求不传 date（最新），回填后再请求带显式日期；若直接透传，
        None 与 'YYYY-MM-DD' 会命中不同缓存 key 导致重复全量扫描。API 层先
        resolve 成字符串，scan_all / scan_pattern 的缓存 key 即一致。
        """
        return date or _latest_date()

    def _scan_all_raw(self, date: str | None = None, *, refresh: bool = False) -> dict[str, Any]:
        """全市场原始扫描（唯一扫描点，scan_all / scan_pattern 共享复用）

        缓存策略（02-14 §性能优化，2026-09-21）：
        同一交易日的形态结果恒定，故按「交易日」做三级缓存：
          1. 进程内存（毫秒级）
          2. MySQL `pattern_scan_cache`（重启/TTL 过期后仍命中，~50ms）
          3. 实时计算（冷扫，实测 ~10s）并回写两级缓存
        另外服务启动后由 task_scheduler 预热「最新交易日」，用户首访即命中。

        注意：曾尝试全市场拼接数组做 61 次向量化调用——TA-Lib 部分统计型形态
        （如 CDLLONGLINE 实体均值窗口）会跨拼接边界消费前一只股票数据，
        导致末尾信号误判，故保持逐股 _scan_stock（正确性优先）。

        Returns:
            {"date", "scanned", "raw": {code: {"signals", "close", "prev"}}}
        """
        target = self.resolve_date(date)
        if not target:
            return {"date": "", "scanned": 0, "raw": {}}

        if not refresh:
            hit = _mem_get(target)
            if hit is not None:
                return hit

            persisted = _load_persisted(target)
            if persisted is not None:
                _mem_set(target, persisted)
                logger.info("[形态雷达] MySQL 缓存命中 date=%s stocks=%s",
                            target, persisted.get("scanned"))
                return persisted

        # 同一交易日加锁：启动预热与用户首访并发时只做一次全市场扫描
        with _get_inflight(target):
            if not refresh:
                hit = _mem_get(target)
                if hit is not None:
                    return hit
                persisted = _load_persisted(target)
                if persisted is not None:
                    _mem_set(target, persisted)
                    return persisted

            t0 = time.time()
            result = self._compute_raw(target)
            elapsed = time.time() - t0
            logger.info("[形态雷达] 全市场扫描完成 date=%s stocks=%d 耗时 %.2fs",
                        target, result["scanned"], elapsed)
            _mem_set(target, result)
            _persist(target, result)
            return result

    @staticmethod
    def _compute_raw(target: str) -> dict[str, Any]:
        """实时全市场扫描（无缓存），结果可 JSON 序列化"""
        target_date, all_data = _load_all_arrays(target, LOOKBACK)
        raw: dict[str, Any] = {}
        for code, (o, h, l, c) in all_data.items():
            close = float(c[-1])
            prev = float(c[-2]) if len(c) >= 2 else close
            raw[code] = {
                "signals": _scan_stock(o, h, l, c),
                "close": close, "prev": prev,
            }
        return {"date": target_date, "scanned": len(all_data), "raw": raw}

    def scan_all(self, date: str | None = None, *, refresh: bool = False) -> dict[str, Any]:
        """各形态聚合统计（基于 _scan_all_raw，缓存命中秒级）

        Returns:
            {"date", "total", "scanned", "patterns": [{func, name,
             bullish_count, bearish_count, count, strong, direction}]}
        """
        base = self._scan_all_raw(date, refresh=True) if refresh else self._scan_all_raw(date)
        agg: dict[str, dict] = defaultdict(
            lambda: {"bullish_count": 0, "bearish_count": 0, "strong": 0})
        for info in base["raw"].values():
            for func, strength in info["signals"].items():
                a = agg[func]
                if strength > 0:
                    a["bullish_count"] += 1
                else:
                    a["bearish_count"] += 1
                if abs(strength) == 200:
                    a["strong"] += 1

        patterns = []
        for func, a in agg.items():
            total = a["bullish_count"] + a["bearish_count"]
            patterns.append({
                "func": func, "name": get_pattern_name(func),
                "bullish_count": a["bullish_count"],
                "bearish_count": a["bearish_count"],
                "count": total, "strong": a["strong"],
                "direction": _majority_dir(a["bullish_count"], a["bearish_count"]),
            })
        patterns.sort(key=lambda p: -p["count"])
        return {"date": base["date"], "total": len(patterns),
                "scanned": base["scanned"], "patterns": patterns}

    def scan_pattern(self, func: str, date: str | None = None) -> dict[str, Any]:
        """单形态个股列表（基于 _scan_all_raw，缓存命中秒级）

        Args:
            func: CDL 形态函数名（如 CDLENGULFING）
            date: 目标交易日，None 取最新

        Returns:
            {"date", "func", "name", "direction", "total",
             "items": [{code, name(空，API 层填充), close, change_pct,
                        strength, signal_dir, signal_date}]}

        Raises:
            ValueError: 未知形态
        """
        if not is_valid_pattern(func):
            raise ValueError(f"未知形态: {func}")
        func = func.upper()
        base = self._scan_all_raw(date)

        items: list[dict[str, Any]] = []
        for code, info in base["raw"].items():
            strength = info["signals"].get(func)
            if not strength:
                continue
            close, prev = info["close"], info["prev"]
            change_pct = round((close / prev - 1) * 100, 2) if prev else 0.0
            items.append({
                "code": code, "name": "", "close": round(close, 2),
                "change_pct": change_pct, "strength": int(strength),
                "signal_dir": "bullish" if strength > 0 else "bearish",
                "signal_date": base["date"],
            })
        items.sort(key=lambda i: -abs(i["strength"]))

        bullish = sum(1 for i in items if i["signal_dir"] == "bullish")
        bearish = len(items) - bullish
        return {
            "date": base["date"], "func": func,
            "name": get_pattern_name(func),
            "direction": _majority_dir(bullish, bearish),
            "total": len(items), "items": items,
        }


# ── 预热入口（服务启动后由 task_scheduler 调用，用户首访即命中缓存）──

def prewarm(date: str | None = None, *, refresh: bool = False) -> dict[str, Any]:
    """预热指定交易日（默认最新）的形态扫描结果并落库

    失败不抛出（预热是优化项，不能影响启动/调度）。
    """
    try:
        scanner = PatternScanner()
        result = scanner.scan_all(date, refresh=True) if refresh else scanner.scan_all(date)
        logger.info("[形态雷达] 预热完成 date=%s 形态数=%s 股票数=%s",
                    result.get("date"), result.get("total"), result.get("scanned"))
        return result
    except Exception as e:  # noqa: BLE001
        logger.warning("[形态雷达] 预热失败: %s", e)
        return {}
