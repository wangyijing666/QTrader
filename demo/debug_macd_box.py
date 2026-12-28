"""
MACD 箱体策略 品字形检测可视化诊断工具

用法:
  .venv/Scripts/python.exe demo/debug_macd_box.py <股票代码> [K线数量]

示例:
  .venv/Scripts/python.exe demo/debug_macd_box.py 600519.SH 120
  .venv/Scripts/python.exe demo/debug_macd_box.py 000001.SZ
"""
import sys, os, json
from datetime import datetime

# ── 加载项目环境 ──
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("FLASK_ENV", "development")

import numpy as np
import matplotlib
if os.environ.get("MPLBACKEND") is None:
    matplotlib.use("TkAgg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
# Windows 下 matplotlib 中文字体支持
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False

# 从 services 导入数据源
from client.services.data_source import DataSourceManager
import client.services.qmt_http_source  # noqa: F401 — 先注册数据源实现，避免 _StubSource
from client.domain.strategies.indicators import macd
from client.domain.strategies.macd_box import _find_price_box


def fetch_kline(code: str, count: int = 120) -> dict:
    """获取 K 线数据"""
    mgr = DataSourceManager()
    source = mgr.get_active()
    return source.get_kline(code, "1d", count)


def plot_diagnostic(code: str, kline: dict, count: int):
    """画出 K 线 + MACD + 品字形标记"""
    close = kline["close"]
    high = kline["high"]
    low = kline["low"]
    volume = kline.get("volume")
    # 用实际交易日期（可能有周末/节假日间隔）
    raw_dates = kline.get("dates")
    if raw_dates is not None:
        date_labels = [datetime.strptime(str(d), "%Y%m%d") for d in raw_dates]
    else:
        date_labels = [datetime(2000 + i // 250, 1 + (i % 250) // 21, 1 + (i % 21))
                       for i in range(len(close))]
    # 使用序号索引（index-based）画 K 线，避免周末/节假日造成的空白间隔
    x_idx = np.arange(len(close))

    # ── 计算 MACD ──
    dif, dea, hist = macd(close, fast=12, slow=26, signal=9)

    # ── 检测品字形（红柱 → 顶部箱体 / 绿柱 → 底部箱体）──
    top_result = _find_price_box(high, low, hist, check_red=True, expiry=7)
    bot_result = _find_price_box(high, low, hist, check_red=False, expiry=7)

    # ── 标记所有品字形候选（用于可视化）──
    # 扫描红柱和绿柱中的所有品字形
    red_centers = []
    green_centers = []

    # 手动找所有红柱群的品字形
    mask_red = hist > 0
    mask_green = hist < 0
    abs_hist = np.abs(hist)

    for color_name, mask, centers in [
        ("红柱", mask_red, red_centers),
        ("绿柱", mask_green, green_centers),
    ]:
        # 找所有连续 3+ 同色柱群
        n = len(hist)
        groups = []
        i = n - 1
        while i >= 0:
            if not mask[i]:
                i -= 1
                continue
            end = i
            while i >= 0 and mask[i]:
                i -= 1
            start = i + 1
            if end - start + 1 >= 3:
                groups.append((start, end))

        for gs, ge in groups:
            for center in range(gs + 1, ge):
                h_mid = abs_hist[center]
                if h_mid > abs_hist[center - 1] and h_mid > abs_hist[center + 1]:
                    # 趋势检查（同 _find_price_box）
                    left_up = sum(1 for j in range(gs, center) if abs_hist[j + 1] > abs_hist[j])
                    left_down = sum(1 for j in range(gs, center) if abs_hist[j + 1] < abs_hist[j])
                    right_up = sum(1 for j in range(center, ge) if abs_hist[j + 1] > abs_hist[j])
                    right_down = sum(1 for j in range(center, ge) if abs_hist[j + 1] < abs_hist[j])
                    left_ok = left_up >= left_down if left_up + left_down > 1 else True
                    right_ok = right_down > right_up if right_up + right_down > 1 else True
                    if left_ok and right_ok:
                        centers.append(center)

    # ── 绘图 ──
    fig = plt.figure(figsize=(18, 12))
    gs = fig.add_gridspec(3, 1, height_ratios=[2, 1, 1], hspace=0.08)

    # === 面板 1：K 线 ===
    ax1 = fig.add_subplot(gs[0])
    _plot_candlestick(ax1, x_idx, open_p=kline["open"],
                      high=kline["high"], low=kline["low"],
                      close=kline["close"], volume=volume)
    ax1.set_title(f"{code}  MACD 品字形 + 买卖点诊断", fontsize=14, fontweight="bold")
    ax1.set_ylabel("价格")
    ax1.grid(True, alpha=0.3)
    # X 轴用序号索引，日期标签每 10 根显示一个
    tick_step = max(1, len(x_idx) // 12)
    tick_positions = x_idx[::tick_step]
    tick_labels = [d.strftime("%m-%d") for d in date_labels[::tick_step]]
    ax1.set_xticks(tick_positions)
    ax1.set_xticklabels(tick_labels, rotation=45, ha="right", fontsize=8)

    # ── 扫描买卖点：遍历所有品字形候选，找突破信号 ──
    signals = []  # (类型, idx, 价格, 箱体上沿, 箱体下沿, 强度, 中心idx)

    def _scan_breakouts(centers, is_red, close_data, high_data, low_data, vol_data):
        """遍历品字形候选中心，扫描后续突破信号"""
        results = []
        for c in sorted(set(centers)):
            bh = high_data[c]
            bl = low_data[c]
            # 强度：中间柱超出两侧均值的比例
            h_mid = abs_hist[c]
            h_l = abs_hist[c-1] if c > 0 else 0
            h_r = abs_hist[c+1] if c < len(close)-1 else 0
            avg_sides = (h_l + h_r) / 2
            strength = (h_mid - avg_sides) / avg_sides if avg_sides > 0 else 1.0
            # 从箱体后扫描（7 根内未突破则失效，与策略一致）
            for j in range(c + 1, len(close_data)):
                if j - c > 7:
                    break
                if is_red:  # 顶部卖出：跌破下沿
                    if close_data[j] < bl * 0.995:
                        results.append(("卖出", j, close_data[j], bh, bl, min(strength, 5.0), c))
                        break
                else:       # 底部买入：突破上沿 + 量
                    if close_data[j] > bh * 1.005:
                        vol_ok = False
                        if vol_data is not None and len(vol_data) > 20:
                            avg_vol = np.nanmean(vol_data[max(0, j-20):j])
                            vol_ok = avg_vol > 0 and vol_data[j] > avg_vol * 1.2
                        tag = "放量" if vol_ok else "无量"
                        results.append(("买入", j, close_data[j], bh, bl, min(strength, 5.0), c, tag))
                        break
        return results

    signals.extend(_scan_breakouts(red_centers, True, close, high, low, volume))
    signals.extend(_scan_breakouts(green_centers, False, close, high, low, volume))
    # 按触发位置排序（时间先后）
    signals.sort(key=lambda s: s[1])

    # ── 绘制所有箱体 ──
    def _draw_box(ax, center, bh, bl, color, label_prefix):
        """画单个箱体区域（浅色底色 + 上下沿虚线）"""
        for j in range(center, len(close)):
            ax.axhspan(bl, bh, xmin=j/len(close), xmax=(j+1)/len(close),
                       color=color, alpha=0.06, linewidth=0)
        ax.axhline(y=bh, color=color, linestyle="-.", linewidth=1.0,
                   xmin=center/len(close), alpha=0.5)
        ax.axhline(y=bl, color=color, linestyle="-.", linewidth=1.0,
                   xmin=center/len(close), alpha=0.5)

    # 画所有红柱品字形的箱体
    drawn_centers = set()
    for c in sorted(set(red_centers)):
        _draw_box(ax1, c, high[c], low[c], "red", "顶")
        drawn_centers.add(c)
    for c in sorted(set(green_centers)):
        _draw_box(ax1, c, high[c], low[c], "green", "底")
        drawn_centers.add(c)

    # 在 K 线上标记品字形中心菱形
    for c in sorted(set(red_centers)):
        ax1.plot(x_idx[c], high[c] * 1.06, "D", color="darkred", markersize=8,
                 markeredgecolor="black", markeredgewidth=1, zorder=5)
    for c in sorted(set(green_centers)):
        ax1.plot(x_idx[c], low[c] * 0.92, "D", color="darkgreen", markersize=8,
                 markeredgecolor="black", markeredgewidth=1, zorder=5)

    # ── 标记买卖点箭头 ──
    for sig in signals:
        sig_type, idx, _price, _bh, _bl, _strength = sig[:6]
        center_idx = sig[6]
        extra = sig[7] if len(sig) > 7 else ""
        if sig_type == "卖出":
            ax1.annotate(f"▼ 卖出",
                         (x_idx[idx], high[idx] * 1.03),
                         ha="center", fontsize=10, color="white",
                         fontweight="bold",
                         bbox=dict(boxstyle="round,pad=0.3", fc="red", ec="darkred", alpha=0.9))
            ax1.axvline(x=x_idx[idx], color="red", alpha=0.5, linewidth=2, linestyle=":")
            # 从箱体中心到卖出点的连线
            ax1.plot([x_idx[center_idx], x_idx[idx]],
                     [high[center_idx] * 1.08, high[idx] * 1.03],
                     color="red", linewidth=1, alpha=0.4, linestyle="--")
        else:
            label = f"▲ 买入({extra})" if extra else "▲ 买入"
            ax1.annotate(label,
                         (x_idx[idx], low[idx] * 0.97),
                         ha="center", fontsize=10, color="white",
                         fontweight="bold",
                         bbox=dict(boxstyle="round,pad=0.3", fc="green", ec="darkgreen", alpha=0.9))
            ax1.axvline(x=x_idx[idx], color="green", alpha=0.5, linewidth=2, linestyle=":")
            ax1.plot([x_idx[center_idx], x_idx[idx]],
                     [low[center_idx] * 0.90, low[idx] * 0.97],
                     color="green", linewidth=1, alpha=0.4, linestyle="--")

    # legend 只在有标签元素时添加

    # === 面板 2：MACD 柱状图 ===
    ax2 = fig.add_subplot(gs[1], sharex=ax1)
    colors_bar = ["red" if v > 0 else "green" for v in hist]
    ax2.bar(x_idx, hist, color=colors_bar, width=0.6, alpha=0.7)
    ax2.plot(x_idx, dif, color="blue", linewidth=0.8, label="DIF")
    ax2.plot(x_idx, dea, color="orange", linewidth=0.8, label="DEA")
    ax2.axhline(y=0, color="gray", linewidth=0.5)
    ax2.set_ylabel("MACD")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="upper left", fontsize=8)

    # 在 MACD 图上标记品字形中心
    for c in red_centers:
        ax2.plot(x_idx[c], hist[c], "o", color="darkred", markersize=10,
                 markeredgecolor="black", markeredgewidth=1.5, zorder=5)
    for c in green_centers:
        ax2.plot(x_idx[c], hist[c], "o", color="darkgreen", markersize=10,
                 markeredgecolor="black", markeredgewidth=1.5, zorder=5)

    # 标记箭头
    for c in red_centers:
        ax2.annotate(f"R{c}", (x_idx[c], hist[c]),
                     textcoords="offset points", xytext=(0, 12),
                     ha="center", fontsize=7, color="darkred",
                     arrowprops=dict(arrowstyle="->", color="darkred", lw=0.8))
    for c in green_centers:
        ax2.annotate(f"G{c}", (x_idx[c], hist[c]),
                     textcoords="offset points", xytext=(0, -15),
                     ha="center", fontsize=7, color="darkgreen",
                     arrowprops=dict(arrowstyle="->", color="darkgreen", lw=0.8))

    # === 面板 3：MACD |hist| 绝对值 ===
    ax3 = fig.add_subplot(gs[2], sharex=ax1)
    abs_colors = ["salmon" if hist[i] > 0 else "lightgreen" for i in range(len(hist))]
    ax3.bar(x_idx, abs_hist, color=abs_colors, width=0.6, alpha=0.6)
    ax3.set_ylabel("|hist|")
    ax3.grid(True, alpha=0.3)
    ax3.set_xlabel("日期")

    # 在绝对值图上标记品字形中心
    for c in red_centers:
        ax3.plot(x_idx[c], abs_hist[c], "o", color="darkred", markersize=10,
                 markeredgecolor="black", markeredgewidth=1.5, zorder=5)
        # 画出品字形左右邻居连线
        if c > 0 and c < len(hist) - 1:
            ax3.plot([x_idx[c - 1], x_idx[c], x_idx[c + 1]],
                     [abs_hist[c - 1], abs_hist[c], abs_hist[c + 1]],
                     "r-", linewidth=2, alpha=0.5)

    for c in green_centers:
        ax3.plot(x_idx[c], abs_hist[c], "o", color="darkgreen", markersize=10,
                 markeredgecolor="black", markeredgewidth=1.5, zorder=5)
        if c > 0 and c < len(hist) - 1:
            ax3.plot([x_idx[c - 1], x_idx[c], x_idx[c + 1]],
                     [abs_hist[c - 1], abs_hist[c], abs_hist[c + 1]],
                     "g-", linewidth=2, alpha=0.5)

    # ── 输出诊断信息 ──
    print("=" * 60)
    print(f"股票: {code}  K线数: {len(close)}")
    print("=" * 60)

    print(f"\n红柱品字形候选 (R=红色箭头标记): {red_centers}")
    if top_result["found"]:
        tc = top_result["bar_idx"]
        print(f"  → 最终选中: R{tc} (值={abs_hist[tc]:.3f}, 强度={top_result['strength']:.2f})")
        print(f"     箱体上沿={top_result['box_high']:.2f} 下沿={top_result['box_low']:.2f}")
    else:
        print(f"  → 最终: 未选中 (无有效顶部箱体)")

    print(f"\n绿柱品字形候选 (G=绿色箭头标记): {green_centers}")
    if bot_result["found"]:
        bc = bot_result["bar_idx"]
        print(f"  → 最终选中: G{bc} (值={abs_hist[bc]:.3f}, 强度={bot_result['strength']:.2f})")
        print(f"     箱体上沿={bot_result['box_high']:.2f} 下沿={bot_result['box_low']:.2f}")
    else:
        print(f"  → 最终: 未选中 (无有效底部箱体)")

    # 输出所有品字形候选详细数据
    if red_centers or green_centers:
        print(f"\n{'─' * 60}")
        print(f"{'类型':>4} {'idx':>4} {'|hist|':>8} {'左值':>8} {'右值':>8} {'强度':>8}")
        print(f"{'─' * 60}")
        for c in red_centers:
            h_mid = abs_hist[c]
            h_l = abs_hist[c - 1] if c > 0 else 0
            h_r = abs_hist[c + 1] if c < len(hist) - 1 else 0
            avg = (h_l + h_r) / 2
            s = (h_mid - avg) / avg if avg > 0 else 0
            sel = " ←选中" if top_result["found"] and c == top_result["bar_idx"] else ""
            print(f"{'红柱':>4} {c:>4} {h_mid:>8.3f} {h_l:>8.3f} {h_r:>8.3f} {s:>8.2f}{sel}")
        for c in green_centers:
            h_mid = abs_hist[c]
            h_l = abs_hist[c - 1] if c > 0 else 0
            h_r = abs_hist[c + 1] if c < len(hist) - 1 else 0
            avg = (h_l + h_r) / 2
            s = (h_mid - avg) / avg if avg > 0 else 0
            sel = " ←选中" if bot_result["found"] and c == bot_result["bar_idx"] else ""
            print(f"{'绿柱':>4} {c:>4} {h_mid:>8.3f} {h_l:>8.3f} {h_r:>8.3f} {s:>8.2f}{sel}")

    # ── 输出买卖点信号 ──
    print(f"\n{'=' * 60}")
    print(f"  买卖点信号 (共 {len(signals)} 次)")
    print(f"{'=' * 60}")
    if not signals:
        print(f"  无触发信号")
    for i, sig in enumerate(signals, 1):
        sig_type, idx, price, bh, bl, strength = sig[:6]
        center_idx = sig[6]
        extra = sig[7] if len(sig) > 7 else ""
        d_str = date_labels[idx].strftime("%Y-%m-%d")
        c_str = date_labels[center_idx].strftime("%Y-%m-%d")
        pct = (bl - price) / bl * 100 if sig_type == "卖出" else (price - bh) / bh * 100
        if sig_type == "卖出":
            print(f"\n  [{i}] 【卖出】箱体({c_str}) → 跌破({d_str})")
            print(f"      箱体下沿: {bh:.2f}/{bl:.2f}  收盘: {price:.2f}  跌破: {pct:.2f}%")
            print(f"      强度: {strength:.2f}")
        else:
            vol_tag = "放量" if "放量" in extra else "无量"
            print(f"\n  [{i}] 【买入】箱体({c_str}) → 突破({d_str}) ({vol_tag})")
            print(f"      箱体上沿: {bh:.2f}/{bl:.2f}  收盘: {price:.2f}  突破: {pct:.2f}%")
            print(f"      强度: {strength:.2f}")
    print()

    # X 轴标签旋转由 set_xticklabels 处理，不再需要 autofmt_xdate
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            f"macd_box_diag_{code.replace('.', '_')}.png")
    fig.savefig(out_path, dpi=120, bbox_inches="tight")
    print(f"\n图表已保存: {out_path}")
    plt.show()


def _plot_candlestick(ax, x, open_p, high, low, close, volume=None):
    """简易 K 线图（序号索引，连续显示无周末间隔）"""
    for i in range(len(x)):
        color = "red" if close[i] >= open_p[i] else "green"
        # 影线
        ax.plot([x[i], x[i]], [low[i], high[i]], color=color, linewidth=0.8)
        # 实体
        body_top = max(open_p[i], close[i])
        body_bot = min(open_p[i], close[i])
        if body_top - body_bot > 0.001:
            ax.bar(x[i], body_top - body_bot, bottom=body_bot,
                   width=0.6, color=color, alpha=0.8)
        else:
            ax.bar(x[i], 0.001, bottom=body_bot,
                   width=0.6, color=color, alpha=0.8)
    ax.set_xlim(x[0], x[-1])


if __name__ == "__main__":
    code = sys.argv[1] if len(sys.argv) > 1 else "600519.SH"
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 120

    print(f"正在获取 {code} 的 K 线数据 ({count} 根)...")
    kline = fetch_kline(code, count)
    if not kline or kline.get("close") is None or len(kline["close"]) < 30:
        print(f"错误: 获取 {code} 数据失败或数据不足")
        sys.exit(1)

    print(f"已获取 {len(kline['close'])} 根 K 线，正在分析...")
    plot_diagnostic(code, kline, count)
