"""策略选股器 — 全市场日线扫描（2026-09-24 重新设计）

历史：原选股器依赖 `evaluate_signal` 批量快通道，该函数已随 02-12（撮合
Backtrader 原生化）退役，本模块随之停用（代码保留待重新设计）。

本版与旧版的根本差异：
- **数据**：直接读 MySQL `trade_stock_daily`（18-spec 已采集全市场日K），
  不再逐只走数据源拉取——全市场一次查询搞定。
- **计算**：调用**策略自带的纯函数扫描入口**，不建 Cerebro：全市场 5000 只
  逐只跑 Backtrader 不可行（每只建引擎的开销远大于计算本身）。
- **口径**：与回测**共用同一判定函数**（如 golden-pit 的 `evaluate_bar`），
  不做第二套实现——这是旧版最大的教训，两套逻辑必然漂移。

新增策略支持选股时，用 `@register_scanner("key")` 注册一个扫描函数即可。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

ScanFn = Callable[[dict, dict, int], list]
"""扫描函数签名：fn(bars, params, lookback_days) -> list[命中]"""

_SCANNERS: dict[str, ScanFn] = {}
"""已支持选股的策略 key -> 扫描函数"""

_SCANNER_MIN_BAR_DAYS: dict[str, int] = {}
"""策略 key -> 选股所需的最少历史天数

形态类策略的回看窗可能长于 `scan_market` 的默认 `bar_days=150`（如"上下引"
要看 110 个交易日前的涨停），窗口不足会让前提过滤静默失效。
"""


def register_scanner(strategy_key: str, *, min_bar_days: int = 0):
    """装饰器：注册某策略的选股扫描函数

    扫描函数接收 `bars`（含 dates/open/high/low/close/volume/amount/turnover_rate/code，
    按日期升序的 ndarray）、`params`（已与默认值合并）、`lookback_days`，返回命中列表。

    Args:
        min_bar_days: 该策略所需的最少历史天数；`scan_market` 会取
            `max(bar_days, min_bar_days)`，避免形态回看窗被默认跨度截断
    """
    def deco(fn: ScanFn) -> ScanFn:
        _SCANNERS[strategy_key] = fn
        if min_bar_days:
            _SCANNER_MIN_BAR_DAYS[strategy_key] = int(min_bar_days)
        return fn
    return deco


def supported_strategies() -> list[str]:
    """支持选股的策略 key 列表"""
    return sorted(_SCANNERS)


@register_scanner("golden-pit")
def _scan_golden_pit(bars: dict, params: dict, lookback_days: int) -> list:
    """黄金坑：复用策略自身的纯函数扫描入口（与回测共用 evaluate_bar）"""
    from client.domain.strategies import golden_pit
    return golden_pit.scan_recent_buy(
        bars["open"], bars["high"], bars["low"], bars["close"], bars["volume"],
        bars["dates"], params=params, lookback_days=lookback_days,
    )


@register_scanner("macd-box")
def _scan_macd_box(bars: dict, params: dict, lookback_days: int) -> list:
    """MACD 品字形箱体：复用策略自身的纯函数扫描入口（与回测共用 evaluate_bar）

    买点口径为「底部承接箱体放量突破上沿」，且取首次突破（箱体突破是状态
    而非穿越，不去重会连续多日重复命中同一形态）。
    """
    from client.domain.strategies.macd_box import scan_recent_buy
    return scan_recent_buy(
        bars["high"], bars["low"], bars["close"], bars["volume"],
        bars["dates"], params=params, lookback_days=lookback_days,
    )


@register_scanner("macd-box-v2")
def _scan_macd_box_v2(bars: dict, params: dict, lookback_days: int) -> list:
    """MACD 品字形箱体 v2：在 v1 口径上追加买点过滤（量能趋势 + 低位）

    与 v2 回测共用同一 `scan_recent_buy`，保证"扫出来的买点"与"回测成交的买点"
    同口径。
    """
    from client.domain.strategies.macd_box_v2 import scan_recent_buy
    return scan_recent_buy(
        bars["high"], bars["low"], bars["close"], bars["volume"],
        bars["dates"], params=params, lookback_days=lookback_days,
    )


@register_scanner("shadow-lure", min_bar_days=300)
def _scan_shadow_lure(bars: dict, params: dict, lookback_days: int) -> list:
    """上下引捉妖：前提过滤（含流通市值反推）+ 上引回踩 / 下引震仓两买点

    市值由 `amount`/`turnover_rate` 反推（见 `shadow_lure.float_cap_yi`）；换手率
    缺失的个股市值不可判定 → 在 `scan_recent_buy` 里被保守剔除。
    窗口需 ≥300 天：前提过滤要回看 110 个交易日前的涨停。
    """
    from client.domain.strategies.shadow_lure import float_cap_yi, scan_recent_buy

    amounts = bars.get("amount")
    turnovers = bars.get("turnover_rate")
    caps = None
    if amounts is not None and turnovers is not None:
        caps = [float_cap_yi(a, t) for a, t in zip(amounts, turnovers)]
    return scan_recent_buy(
        bars["open"], bars["high"], bars["low"], bars["close"], bars["volume"],
        bars["dates"], params=params, code=str(bars.get("code", "")),
        market_caps=caps, lookback_days=lookback_days,
    )


def _default_params(strategy_key: str) -> dict:
    """取策略默认参数（以 strategy_loader 注册的为准）"""
    from client.services.strategy_loader import get_strategy_loader
    meta = get_strategy_loader().get_meta(strategy_key)
    return dict(getattr(meta, "default_params", None) or {})


def _load_daily(days: int, codes: Optional[list[str]] = None) -> dict[str, dict]:
    """从 MySQL `trade_stock_daily` 读日K并按股票分组

    Args:
        days: 以库内最新交易日为基准向前取的日历天跨度
        codes: 限定代码；None 表示全市场

    Returns: {code: {"dates": [...], "open"/"high"/"low"/"close"/"volume": ndarray}}
    """
    from client.services.db_pool import get_conn

    sql = (
        "SELECT stock_code, trade_date, open_price, high_price, low_price, "
        "close_price, volume, amount, turnover_rate FROM trade_stock_daily "
        "WHERE trade_date >= (DATE_SUB("
        "  (SELECT MAX(trade_date) FROM trade_stock_daily), INTERVAL %s DAY)) "
    )
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if codes:
                placeholders = ",".join(["%s"] * len(codes))
                cur.execute(sql + f"AND stock_code IN ({placeholders}) "
                                  "ORDER BY stock_code, trade_date",
                            (days, *codes))
            else:
                cur.execute(sql + "ORDER BY stock_code, trade_date", (days,))
            rows = cur.fetchall()
    finally:
        conn.close()

    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r[0], []).append(r)

    out: dict[str, dict] = {}
    for code, rs in grouped.items():
        out[code] = {
            "code": code,
            "dates": [x[1].strftime("%Y%m%d") for x in rs],
            "open": np.array([float(x[2] or 0) for x in rs], dtype=float),
            "high": np.array([float(x[3] or 0) for x in rs], dtype=float),
            "low": np.array([float(x[4] or 0) for x in rs], dtype=float),
            "close": np.array([float(x[5] or 0) for x in rs], dtype=float),
            "volume": np.array([float(x[6] or 0) for x in rs], dtype=float),
            "amount": np.array([float(x[7] or 0) for x in rs], dtype=float),
            "turnover_rate": np.array([float(x[8] or 0) for x in rs], dtype=float),
        }
    return out


def _stock_names(codes: list[str]) -> dict[str, str]:
    """批量取股票名称（失败不影响选股结果，名称留空）"""
    if not codes:
        return {}
    try:
        from client.services.data_source import DataSourceManager
        return DataSourceManager().get_active().get_stock_names(codes) or {}
    except Exception as e:
        logger.debug("批量取股票名称失败: %s", e)
        return {}


def scan_market(
    strategy_key: str,
    *,
    lookback_days: int = 5,
    bar_days: int = 150,
    params: Optional[dict] = None,
    codes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """扫描某策略的买入信号（全市场，或指定代码）

    Args:
        strategy_key: 策略标识（须已用 register_scanner 注册）
        lookback_days: 回看根数——"近 N 日 buy"的 N
        bar_days: 读取的历史跨度（形态判定需要足够窗口，日历天）
        params: 策略参数覆盖；缺省用 strategy_loader 的 default_params
        codes: 限定代码；None 表示全市场

    Returns:
        成功：{"hits": [...], "scanned": N, "hit_count": N, "elapsed_ms": N}
        不支持：{"error": "...", "supported": [...]}
    """
    fn = _SCANNERS.get(strategy_key)
    if fn is None:
        return {"error": f"该策略暂未支持选股：{strategy_key}",
                "supported": supported_strategies()}

    t0 = time.time()
    merged = _default_params(strategy_key)
    if params:
        merged.update(params)

    data = _load_daily(max(int(bar_days), _SCANNER_MIN_BAR_DAYS.get(strategy_key, 0)),
                       codes)
    hits: list[dict[str, Any]] = []
    scanned = 0
    for code, bars in data.items():
        scanned += 1
        try:
            found = fn(bars, merged, lookback_days)
        except Exception as e:
            logger.debug("选股扫描失败 [%s]: %s", code, e)
            continue
        for h in found:
            hits.append({"code": code, "name": "", **h})

    names = _stock_names([h["code"] for h in hits])
    for h in hits:
        h["name"] = names.get(h["code"], "") or ""

    hits.sort(key=lambda x: (x.get("date") or "", x["code"]), reverse=True)
    return {
        "hits": hits,
        "as_of": min((bars["dates"][-1] for bars in data.values() if len(bars["dates"])), default=None),
        "scanned": scanned,
        "hit_count": len(hits),
        "elapsed_ms": int((time.time() - t0) * 1000),
    }
