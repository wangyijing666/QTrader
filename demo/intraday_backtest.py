"""
分时做T回测演示 — 单日1分钟K线日内回转交易

使用方法：
    .venv/Scripts/python.exe demo/intraday_backtest.py

可一次性回测多只股票多个交易日，输出每个交易日的做T收益。
"""
import math
import sys
import os

# 确保项目根目录在路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import backtrader as bt
import pandas as pd

from client.services.strategy_loader import get_strategy_loader
from client.services.data_source import DataSourceManager

# 注册数据源实现
import client.services.qmt_http_source  # noqa: F401


def calc_fees(price: float, qty: int, is_sell: bool) -> float:
    """计算交易费用（同 backtester 口径）"""
    amount = price * qty
    commission = max(amount * 0.0001, 5.0)
    stamp = amount * 0.001 if is_sell else 0.0
    return commission + stamp


def run_intraday_backtest(
    stock_code: str,
    date: str = "",
    initial_cash: float = 100000.0,
    position_pct: float = 0.1,  # 每次做T 10% 仓位
    count: int = 240,  # 1分钟K线，240根 = 1天（4小时）
    strategy_key: str = "intraday-t",
    multi_day: bool = False,  # True = 不按天过滤，回测所有数据
) -> dict:
    """执行单日分时做T回测

    Args:
        stock_code: 股票代码
        date: 交易日（如 "2026-07-28"），空字符串则取最新
        initial_cash: 初始资金（总仓位基准）
        position_pct: 每次做T占用资金比例
        count: K线根数（默认240=1个交易日4小时）
        strategy_key: 策略标识

    Returns:
        {
            "stock_code": str, "date": str,
            "signals": [...], "trades": [...],
            "metrics": {...}
        }
    """
    # 初始化
    loader = get_strategy_loader()
    meta = loader.get_meta(strategy_key)
    strategy_cls = loader.get_strategy(strategy_key)
    if strategy_cls is None:
        return {"error": f"策略 {strategy_key} 未迁移为 bt.Strategy 类"}

    data_src = DataSourceManager().get_active()

    # 获取1分钟K线
    try:
        kline = data_src.get_kline(stock_code, period="1m", count=count)
    except Exception as e:
        return {"error": f"获取分时K线失败: {e}"}

    if not kline or not kline.get("close") or len(kline["close"]) < 30:
        return {"error": f"分时数据不足（<30根）: {len(kline.get('close', []))}"}

    dates = [str(d) for d in kline["dates"]]
    close_prices = np.array(kline["close"], dtype=float)
    opens = np.array(kline["open"], dtype=float)
    highs = np.array(kline["high"], dtype=float)
    lows = np.array(kline["low"], dtype=float)
    volumes = np.array(kline.get("volume", [0] * len(close_prices)), dtype=float)
    amounts = np.array(kline.get("amount", [0] * len(close_prices)), dtype=float)
    stock_name = kline.get("name", stock_code)

    # ---- 单日/多日过滤 ----
    n_original = len(close_prices)
    date_groups: dict[str, list[int]] = {}
    for idx, d in enumerate(dates):
        day_key = str(d)[:8]
        date_groups.setdefault(day_key, []).append(idx)

    if not multi_day and len(date_groups) > 1:
        last_day = max(date_groups.keys())
        idxs = date_groups[last_day]
        start, end = idxs[0], idxs[-1] + 1

        dates = dates[start:end]
        close_prices = close_prices[start:end]
        opens = opens[start:end]
        highs = highs[start:end]
        lows = lows[start:end]
        volumes = volumes[start:end]
        amounts = amounts[start:end]
        day_count = len(date_groups)
        bar_count = end - start
        n = len(close_prices)
    else:
        day_count = len(date_groups)
        bar_count = n_original
        n = n_original

    n = len(close_prices)

    # ---- 用 bt.Strategy 类跑完整序列收集信号（含去抖）----
    merged_params = dict(meta.default_params) if meta and meta.default_params else {}
    merged_params["position_pct"] = position_pct

    df = pd.DataFrame({
        "open": opens, "high": highs, "low": lows, "close": close_prices,
        "volume": volumes,
    }, index=pd.to_datetime(dates, format="%Y%m%d%H%M%S"))
    cerebro = bt.Cerebro()
    cerebro.addstrategy(strategy_cls, signal_only=False, **merged_params)
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    strat = cerebro.run(runonce=False)[0]
    signals = strat.bt_signals

    if not signals:
        return {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "date": dates[0] if dates else date,
            "signals": [],
            "trades": [],
            "metrics": {"trade_count": 0, "total_pnl": 0.0},
        }

    # ---- 模拟T+0日内回转交易 ----
    cash = initial_cash
    # 持仓批次 FIFO：每个元素为 {"qty": int, "price": float}
    position_lots: list[dict] = []

    trades = []

    for sig in signals:
        sig_date = sig["date"]
        sig_signal = sig["signal"]
        sig_price = sig["price"]
        sig_qty_pct = sig.get("qty_pct", position_pct)
        reason = sig.get("reason", "")

        # 计算本次交易股数（基于总资金 × qty_pct，至少1手）
        trade_cash = initial_cash * sig_qty_pct
        max_qty_by_cash = math.floor(trade_cash / sig_price / 100) * 100

        # 若现金不够1手，则凑够1手
        if max_qty_by_cash < 100:
            min_cash_needed = sig_price * 100 + calc_fees(sig_price, 100, is_sell=False)
            if cash >= min_cash_needed:
                max_qty_by_cash = 100
            else:
                continue

        if sig_signal == "buy":
            # 做正T：买入，累计持仓
            fees = calc_fees(sig_price, max_qty_by_cash, is_sell=False)
            cost = sig_price * max_qty_by_cash + fees

            if cost > cash:
                continue

            cash -= cost
            position_lots.append({"qty": max_qty_by_cash, "price": sig_price})

            trades.append({
                "type": "buy", "date": sig_date,
                "price": round(sig_price, 2), "qty": max_qty_by_cash,
                "fees": round(fees, 2),
                "reason": reason,
            })

        elif sig_signal == "sell" and position_lots:
            # 做反T：按 FIFO 卖出
            remaining = max_qty_by_cash
            sell_fees_total = 0.0
            sell_revenue = 0.0
            total_pnl = 0.0

            while remaining > 0 and position_lots:
                lot = position_lots[0]
                sell_qty = min(lot["qty"], remaining)

                fees_portion = calc_fees(sig_price, sell_qty, is_sell=True)
                sell_fees_total += fees_portion
                sell_revenue += sig_price * sell_qty

                pnl_this = sig_price * sell_qty - lot["price"] * sell_qty - fees_portion
                total_pnl += pnl_this

                lot["qty"] -= sell_qty
                if lot["qty"] <= 0:
                    position_lots.pop(0)

                remaining -= sell_qty

            if remaining < max_qty_by_cash:  # 至少卖了部分
                cash += sell_revenue - sell_fees_total
                trades.append({
                    "type": "sell", "date": sig_date,
                    "price": round(sig_price, 2), "qty": max_qty_by_cash - remaining,
                    "fees": round(sell_fees_total, 2),
                    "pnl": round(total_pnl, 2),
                    "reason": reason,
                })

    # ---- 尾盘强制平仓（所有持仓必须卖出） ----
    total_sell_qty = sum(lot["qty"] for lot in position_lots)
    if total_sell_qty > 0:
        last_price = close_prices[-1]
        force_total_pnl = 0.0
        force_sell_revenue = 0.0
        force_fees = 0.0

        for lot in position_lots:
            q = lot["qty"]
            if q <= 0:
                continue
            fees_p = calc_fees(last_price, q, is_sell=True)
            force_fees += fees_p
            force_sell_revenue += last_price * q
            force_total_pnl += last_price * q - lot["price"] * q - fees_p

        cash += force_sell_revenue - force_fees
        trades.append({
            "type": "sell_force", "date": dates[-1],
            "price": round(last_price, 2), "qty": total_sell_qty,
            "fees": round(force_fees, 2),
            "pnl": round(force_total_pnl, 2),
            "reason": "尾盘强制平仓",
        })

    # ---- 计算指标 ----
    buy_trades = [t for t in trades if t["type"] == "buy"]
    sell_trades = [t for t in trades if t["type"] in ("sell", "sell_force")]

    total_buy_cost = sum(t["price"] * t["qty"] + t["fees"] for t in buy_trades)
    total_sell_revenue = sum(t["price"] * t["qty"] - t["fees"] for t in sell_trades)
    total_pnl = total_sell_revenue - total_buy_cost

    # 汇总
    return {
        "stock_code": stock_code,
        "stock_name": stock_name,
        "date": f"{dates[0]} ~ {dates[-1]}",
        "signals": signals,
        "trades": trades,
        "intraday_change_pct": round((close_prices[-1] - close_prices[0]) / close_prices[0] * 100, 2),
        "metrics": {
            "trade_count": len(sell_trades) if sell_trades else 0,
            "buy_total": round(total_buy_cost, 2),
            "sell_total": round(total_sell_revenue, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl / initial_cash * 100, 2),
        },
    }


def draw_chart(result: dict, save_path: str = ""):
    """绘制回测走势图（价格曲线 + 买卖标记 + 持仓收益）

    Args:
        result: run_intraday_backtest 返回的结果字典
        save_path: 图片保存路径，为空则不保存
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from datetime import datetime

    signals = result.get("signals", [])
    trades = result.get("trades", [])
    # 从信号中提取序列
    buy_signals = [s for s in signals if s["signal"] == "buy"]
    sell_signals = [s for s in signals if s["signal"] == "sell"]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 8), gridspec_kw={"height_ratios": [3, 1]})
    fig.suptitle(f"分时做T回测: {result.get('stock_name', '')} ({result.get('stock_code', '')})", fontsize=14)

    # 用信号索引作为 x 轴（避免日期格式问题）
    if not buy_signals and not sell_signals:
        ax1.text(0.5, 0.5, "无信号", transform=ax1.transAxes, ha="center", fontsize=14)
        plt.tight_layout()
        if save_path:
            plt.savefig(save_path, dpi=150, bbox_inches="tight")
        plt.close()
        return

    # 构造价格序列（从信号中提取）
    all_sigs = sorted(signals, key=lambda x: x["date"])
    prices = [s["price"] for s in all_sigs]
    labels = [s["date"][8:12] + ":" + s["date"][10:14] if len(s["date"]) >= 14 else s["date"] for s in all_sigs]

    x = list(range(len(all_sigs)))

    ax1.plot(x, prices, "b-", linewidth=1.5, alpha=0.8, label="成交价")
    # 买入标记
    for i, s in enumerate(all_sigs):
        if s["signal"] == "buy":
            ax1.scatter(i, s["price"], color="r", marker="^", s=100, zorder=5)
    # 卖出标记
    for i, s in enumerate(all_sigs):
        if s["signal"] == "sell":
            ax1.scatter(i, s["price"], color="g", marker="v", s=100, zorder=5)

    ax1.set_ylabel("价格")
    ax1.legend(loc="best")
    ax1.grid(True, alpha=0.3)

    # 标签只显示部分点
    step = max(1, len(labels) // 12)
    ax1.set_xticks(x[::step])
    ax1.set_xticklabels(labels[::step], rotation=45, ha="right", fontsize=8)

    # 底部子图：累计 PnL
    cum_pnl = [0.0]
    for t in trades:
        if t["type"] in ("sell", "sell_force") and "pnl" in t:
            cum_pnl.append(cum_pnl[-1] + t["pnl"])
    if len(cum_pnl) > 1:
        ax2.plot(range(len(cum_pnl)), cum_pnl, "r-", linewidth=1.5)
        ax2.fill_between(range(len(cum_pnl)), cum_pnl, alpha=0.2, color="r")
    ax2.set_ylabel("累计 PnL")
    ax2.grid(True, alpha=0.3)
    ax2.axhline(y=0, color="k", linestyle="-", linewidth=0.5)

    # 统计信息
    m = result["metrics"]
    info = (f"交易={m['trade_count']}  收益={m['total_pnl']:+.0f} "
            f"({m['total_pnl_pct']:+.2f}%)  日内涨跌={result.get('intraday_change_pct', 0):+.2f}%")
    fig.text(0.5, 0.01, info, ha="center", fontsize=10, bbox=dict(facecolor="lightyellow", alpha=0.8))

    plt.tight_layout(rect=[0, 0.03, 1, 0.97])
    if save_path:
        plt.savefig(save_path, dpi=150, bbox_inches="tight")
        print(f"  图表已保存: {save_path}")
    plt.close()


def print_result(result: dict):
    """漂亮打印回测结果"""
    if "error" in result:
        print(f"\n[错误] {result['error']}")
        return

    print(f"\n{'='*60}")
    print(f"  分时做T回测结果")
    print(f"{'='*60}")
    print(f"  股票: {result['stock_name']} ({result['stock_code']})")
    print(f"  日期: {result['date']}")
    print(f"  日内涨跌: {result.get('intraday_change_pct', 0):+.2f}%")
    print(f"{'='*60}")

    m = result["metrics"]
    print(f"\n  交易次数: {m['trade_count']}")
    print(f"  买入总额: {m['buy_total']:.2f}")
    print(f"  卖出总额: {m['sell_total']:.2f}")
    print(f"  做T收益: {m['total_pnl']:+.2f} ({m['total_pnl_pct']:+.2f}%)")
    print(f"{'='*60}")

    if result["signals"]:
        print(f"\n  信号明细（共 {len(result['signals'])} 个信号）:")
        for s in result["signals"][:20]:
            icon = "B" if s["signal"] == "buy" else "S"
            print(f"    [{icon}] {s['date']} @ {s['price']:.2f}  {s['reason']}")
        if len(result["signals"]) > 20:
            print(f"    ... 还有 {len(result['signals']) - 20} 个信号")

    if result["trades"]:
        print(f"\n  成交明细（共 {len(result['trades'])} 笔）:")
        for t in result["trades"][:12]:
            icon = "买入" if t["type"] == "buy" else ("卖出" if t["type"] == "sell" else "强平")
            pnl_str = ""
            if "pnl" in t:
                pnl_str = f" PnL={t['pnl']:+.2f}"
            print(f"    [{icon}] {t['date']} {t['qty']}股 @ {t['price']:.2f}  {t.get('reason','')}{pnl_str}")
        if len(result["trades"]) > 12:
            print(f"    ... 还有 {len(result['trades']) - 12} 笔")
    print()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="分时做T回测演示")
    parser.add_argument("--stock", default="600519.SH", help="股票代码")
    parser.add_argument("--count", type=int, default=240, help="K线根数（默认240=1天）")
    parser.add_argument("--days", type=int, default=0, help="回测天数（0=单日，>0 则覆盖 --count）")
    parser.add_argument("--cash", type=float, default=100000.0, help="初始资金")
    parser.add_argument("--position", type=float, default=0.1, help="每次做T仓位比例")
    parser.add_argument("--chart", action="store_true", help="生成回测图表")
    parser.add_argument("--out", default="", help="图表保存路径")
    args = parser.parse_args()

    if args.days > 0:
        count = args.days * 240  # 每天约240根1分钟K线
        multi_day = True
    else:
        count = args.count
        multi_day = False

    result = run_intraday_backtest(
        stock_code=args.stock,
        initial_cash=args.cash,
        position_pct=args.position,
        count=count,
        multi_day=multi_day,
    )

    print_result(result)

    if args.chart:
        save_path = args.out or f"demo/intraday_backtest_{args.stock}.png"
        draw_chart(result, save_path)
