"""实盘与回测净值快照（spec 60）

此前**没有任何净值时间序列**：实盘只看得到"此刻"的资产，回测的 nav 每次都现算不落库，
`sim_daily_nav` 是已退役的模拟交易表。于是最该回答的问题——"**实盘跟回测跑得一样吗**"
——无从回答。

本模块每天记一条净值快照（实盘 + 可选回测），并给出**只对齐共同日期**的区间收益对比：
因为回测是单一标的/策略、实盘是账户组合，二者**天然不可直接比**，所以只做"同区间收益差"
并显式声明口径。

用法:
    from client.services.pnl_snapshot import run_daily, compare, series
    run_daily("ma-crossover", "000001.SZ")     # 盘后调用：记实盘 + 回测
    compare(days=30)                            # {"real":..., "backtest":..., "divergence_pct":...}
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SOURCE_REAL = "real"
SOURCE_BACKTEST = "backtest"
DDL = """
CREATE TABLE IF NOT EXISTS trade_pnl_snapshot (
  id INT AUTO_INCREMENT PRIMARY KEY,
  snap_date DATE NOT NULL,
  source VARCHAR(16) NOT NULL,
  strategy_key VARCHAR(64) NOT NULL DEFAULT '',
  stock_code VARCHAR(20) NOT NULL DEFAULT '',
  cash DECIMAL(18,2) NULL,
  market_value DECIMAL(18,2) NULL,
  total_asset DECIMAL(18,2) NOT NULL,
  nav_index DECIMAL(12,6) NOT NULL,
  created_at DATETIME NOT NULL,
  UNIQUE KEY uk_date_source (snap_date, source, strategy_key, stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
_TOTAL_KEYS = ("total_asset", "total", "total_amount", "总资产", "asset", "net_asset")
_CASH_KEYS = ("cash", "available", "可用资金", "cash_available")
_MV_KEYS = ("market_value", "market_value_total", "市值", "position_value")


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _pick(d: dict[str, Any], keys: tuple[str, ...]) -> Optional[float]:
    for k in keys:
        if k in d and d[k] is not None:
            return _f(d[k])
    return None


def _today(snap_date: Optional[str] = None) -> str:
    return str(snap_date) if snap_date else date.today().isoformat()


# ── 建表 / 读 / 写 ─────────────────────────────────────────────────


def ensure_table(query_fn: Optional[Callable[..., Any]] = None) -> None:
    """建表（幂等）；失败只记日志不抛"""
    try:
        from client.services.db_pool import execute_write

        execute_write(DDL)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SNAP] 建表失败（忽略）: %s", e)


def _base_asset(source: str, strategy_key: str, stock_code: str, snap_date: str,
                query_fn: Callable[..., list[dict[str, Any]]]) -> Optional[float]:
    """该序列**最早一条**的 total_asset（作为 nav_index 基准；新序列自动以自己为首日）"""
    rows = query_fn(
        "SELECT total_asset FROM trade_pnl_snapshot "
        "WHERE source=%s AND strategy_key=%s AND stock_code=%s AND snap_date<%s "
        "ORDER BY snap_date ASC LIMIT 1",
        (source, strategy_key, stock_code, snap_date))
    if rows and _f(rows[0].get("total_asset")) > 0:
        return _f(rows[0].get("total_asset"))
    return None


def save(snap: dict[str, Any], query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None
         ) -> int:
    """按日期、来源、策略和证券幂等写入，更新失败时保留原记录。"""
    if not snap or "error" in snap:
        return 0
    ensure_table(query_fn)
    try:
        from client.services.db_pool import get_conn, transaction

        series_key = (snap["source"], snap.get("strategy_key", ""), snap.get("stock_code", ""))
        day = date.fromisoformat(str(snap["snap_date"]))
        total = snap["total_asset"]
        with transaction(get_conn()) as cur:
            cur.execute("SELECT snap_date,total_asset FROM trade_pnl_snapshot "
                        "WHERE source=%s AND strategy_key=%s AND stock_code=%s ORDER BY snap_date LIMIT 1 FOR UPDATE",
                        series_key)
            first = cur.fetchone()
            base = float(first[1]) if first and first[0] < day else total
            nav_index = round(total / base, 6)
            cur.execute(
                "INSERT INTO trade_pnl_snapshot (snap_date,source,strategy_key,stock_code,cash,market_value,"
                "total_asset,nav_index,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                "cash=VALUES(cash),market_value=VALUES(market_value),total_asset=VALUES(total_asset),"
                "nav_index=VALUES(nav_index),created_at=VALUES(created_at)",
                (day, *series_key, snap.get("cash"), snap.get("market_value"), total, nav_index, datetime.now()),
            )
            if first and day <= first[0] and total != float(first[1]):
                cur.execute("UPDATE trade_pnl_snapshot SET nav_index=ROUND(total_asset/%s,6) "
                            "WHERE source=%s AND strategy_key=%s AND stock_code=%s AND snap_date>%s",
                            (total, *series_key, day))
        snap.update(base_asset=base, nav_index=nav_index)
        return 1
    except Exception as e:  # noqa: BLE001 — 写失败不影响调用方（盘后任务不应因此中断）
        logger.warning("[SNAP] 写入失败(%s/%s): %s", snap.get("source"),
                       snap.get("snap_date"), e)
        return 0


def _build(source: str, snap_date: str, total_asset: float,
           cash: Optional[float] = None, market_value: Optional[float] = None,
           strategy_key: str = "", stock_code: str = "",
           query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None) -> dict[str, Any]:
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    if total_asset <= 0:
        return {"error": f"total_asset 非正({total_asset})，拒绝写入快照"}
    base = _base_asset(source, strategy_key, stock_code, snap_date, query_fn) or total_asset
    return {
        "snap_date": snap_date, "source": source,
        "strategy_key": strategy_key, "stock_code": stock_code,
        "cash": cash, "market_value": market_value,
        "total_asset": round(total_asset, 2),
        "nav_index": round(total_asset / base, 6),
        "base_asset": round(base, 2),
    }


# ── 快照 ───────────────────────────────────────────────────────────


def snapshot_real(snap_date: Optional[str] = None,
                  query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
                  summary_fn: Optional[Callable[[], dict[str, Any]]] = None,
                  save_it: bool = True) -> dict[str, Any]:
    """记一条实盘快照（spec 60 §2.2）；取不到资产 → error 且不写库"""
    if summary_fn is None:
        def summary_fn() -> dict[str, Any]:
            from client.services.data_source import DataSourceManager

            src = DataSourceManager().get_active()
            if not src:
                return {}
            # 实测：非交易时段 get_portfolio_summary() 可能返回 None（账户接口不可用）
            # → 回退到 get_account_info()，避免因单一接口不可用而放弃当日快照
            try:
                summary = src.get_portfolio_summary() or {}
            except Exception:  # noqa: BLE001
                summary = {}
            if _pick(summary, _TOTAL_KEYS) is None:
                try:
                    acc = src.get_account_info() or {}
                except Exception:  # noqa: BLE001
                    acc = {}
                if _pick(acc, _TOTAL_KEYS) is not None:
                    return acc
            return summary
    try:
        summary = summary_fn() or {}
    except Exception as e:  # noqa: BLE001
        return {"error": f"读取持仓汇总失败: {e}"}

    total = _pick(summary, _TOTAL_KEYS)
    if total is None or total <= 0:
        return {"error": "持仓汇总中取不到总资产（检查数据源/账户连接）"}

    snap = _build(SOURCE_REAL, _today(snap_date), total,
                  cash=_pick(summary, _CASH_KEYS),
                  market_value=_pick(summary, _MV_KEYS), query_fn=query_fn)
    if "error" in snap:
        return snap
    snap["saved"] = save(snap, query_fn) if save_it else 0
    return snap


def snapshot_backtest(strategy_key: str, stock_code: str, count: int = 250,
                      cash: float = 100000.0, params: Optional[dict[str, Any]] = None,
                      kline: Optional[dict[str, Any]] = None,
                      snap_date: Optional[str] = None,
                      query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
                      save_it: bool = True) -> dict[str, Any]:
    """按实际回测末日记录快照，拒绝把旧行情记到其他日期。"""
    from client.services.backtrader_engine import BacktraderEngine

    try:
        res = BacktraderEngine().run(strategy_key, stock_code, count=count, cash=cash,
                                     params=params, kline=kline)
    except Exception as e:  # noqa: BLE001
        return {"error": f"回测失败: {e}"}
    if "error" in res:
        return {"error": res["error"]}

    return _snapshot_result(strategy_key, stock_code, res, snap_date, query_fn, save_it)


def snapshot_run(run_id: int) -> dict[str, Any]:
    """从已提交的回测读取原始末日净值，旧记录缺少净值时明确提示。"""
    from client.services.local_db import get_db

    query = get_db("live").execute
    rows = query("SELECT strategy_key,stock_code,metrics_json FROM trade_backtest_run WHERE id=%s", (run_id,))
    if not rows:
        raise LookupError("找不到该回测运行")
    row = rows[0]
    metrics = json.loads(row["metrics_json"] or "{}")
    stored = metrics.get("snapshot") or {}
    if not stored.get("terminal_nav"):
        raise ValueError("该次回测没有保存末日净值，请重新运行回测")
    result = {"nav": [stored["terminal_nav"]], "period": stored["period"], "metrics": metrics}
    snap = _snapshot_result(row["strategy_key"], row["stock_code"], result, None, query, True)
    if "error" in snap:
        raise ValueError(snap["error"])
    if not snap["saved"]:
        raise RuntimeError("回测快照写入失败，可按同一运行编号重试")
    return {**snap, "run_id": run_id}


def _snapshot_result(strategy_key: str, stock_code: str, res: dict[str, Any], snap_date: Optional[str],
                     query_fn: Optional[Callable[..., list[dict[str, Any]]]], save_it: bool) -> dict[str, Any]:
    """按净值末点的成交日、现金和市值生成快照。"""
    nav = res.get("nav") or []
    if not nav:
        return {"error": "回测未产出 nav 序列"}
    last = nav[-1]
    try:
        end = date.fromisoformat(str(last.get("date"))).isoformat()
    except ValueError:
        return {"error": "回测末日净值缺少有效日期"}
    if snap_date is not None and str(snap_date) != end:
        return {"error": f"请求快照日期 {snap_date} 与实际回测末日 {end} 不符"}
    total = _f(last.get("total"))
    if total <= 0:
        return {"error": f"回测末日净值非正({total})"}
    period = res.get("period") or {}
    snap = _build(SOURCE_BACKTEST, end, total,
                  cash=_f(last.get("cash")),
                  market_value=_f(last.get("market_value")),
                  strategy_key=strategy_key, stock_code=stock_code, query_fn=query_fn)
    if "error" in snap:
        return snap
    snap["saved"] = save(snap, query_fn) if save_it else 0
    snap["period"] = period
    snap["backtest_return_pct"] = (res.get("metrics") or {}).get("total_return_pct")
    return snap


def run_daily(strategy_key: Optional[str] = None, stock_code: Optional[str] = None,
              count: int = 250, cash: float = 100000.0,
              query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
              params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """盘后统一入口：记实盘；给了策略+标的则再记回测。**永不抛**"""
    out: dict[str, Any] = {"real": snapshot_real(query_fn=query_fn)}
    if strategy_key and stock_code:
        out["backtest"] = snapshot_backtest(strategy_key, stock_code, count=count,
                                            cash=cash, params=params, query_fn=query_fn)
    out["saved"] = int(out["real"].get("saved") or 0) + int(
        (out.get("backtest") or {}).get("saved") or 0)
    return out


# ── 查询 / 对比 ────────────────────────────────────────────────────


def series(source: str = SOURCE_REAL, days: int = 30, strategy_key: str = "",
           stock_code: str = "",
           query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None) -> dict[str, Any]:
    """某序列的净值曲线（按日期升序）"""
    if query_fn is None:
        from client.services.db_pool import execute_query as query_fn  # type: ignore[assignment]
    start = (date.today() - timedelta(days=max(int(days), 1))).isoformat()
    try:
        rows = query_fn(
            "SELECT snap_date, total_asset, nav_index, cash, market_value "
            "FROM trade_pnl_snapshot WHERE source=%s AND strategy_key=%s "
            "AND stock_code=%s AND snap_date >= %s ORDER BY snap_date ASC",
            (source, strategy_key, stock_code, start)) or []
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "source": source}

    points = [{"snap_date": str(r["snap_date"]),
               "total_asset": _f(r.get("total_asset")),
               "nav_index": _f(r.get("nav_index"), 1.0)} for r in rows]
    ret = None
    if len(points) >= 2 and points[0]["nav_index"] > 0:
        ret = round((points[-1]["nav_index"] / points[0]["nav_index"] - 1) * 100, 4)
    return {"source": source, "days": int(days), "points": len(points),
            "start": points[0]["snap_date"] if points else None,
            "end": points[-1]["snap_date"] if points else None,
            "return_pct": ret, "nav": points}


def compare(days: int = 30, strategy_key: str = "", stock_code: str = "",
            query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None) -> dict[str, Any]:
    """实盘 vs 回测：**只对齐共同日期**的区间收益（spec 60 §2.2）"""
    real = series(SOURCE_REAL, days, query_fn=query_fn)
    back = series(SOURCE_BACKTEST, days, strategy_key=strategy_key,
                  stock_code=stock_code, query_fn=query_fn)
    if "error" in real or "error" in back:
        return {"error": (real.get("error") or back.get("error"))}

    r_map = {p["snap_date"]: p["nav_index"] for p in real.get("nav") or []}
    b_map = {p["snap_date"]: p["nav_index"] for p in back.get("nav") or []}
    common = sorted(set(r_map) & set(b_map))
    if len(common) < 2:
        return {"days": int(days), "aligned_days": len(common),
                "real": real, "backtest": back,
                "error": "没有可对齐的日期（实盘与回测快照日期重叠不足 2 天）"}

    d0, d1 = common[0], common[-1]
    r_ret = (r_map[d1] / r_map[d0] - 1) * 100 if r_map[d0] else 0.0
    b_ret = (b_map[d1] / b_map[d0] - 1) * 100 if b_map[d0] else 0.0
    return {
        "days": int(days), "aligned_days": len(common),
        "aligned_start": d0, "aligned_end": d1,
        "real": {**real, "aligned_return_pct": round(r_ret, 4)},
        "backtest": {**back, "aligned_return_pct": round(b_ret, 4)},
        "divergence_pct": round(r_ret - b_ret, 4),
        "note": ("按**共同日期**对齐计算区间收益；回测为指定策略/标的、实盘为账户组合，"
                 "两者口径不同，divergence 仅作参考，不代表策略失效或有效"),
    }
