"""
MACD 顶部削节箱体与底部承接箱体策略

核心思想（UP主"炒股养家学"实战方法）：
  传统 MACD 金叉/死叉确认信号滞后 1-3 根 K 线。
  本策略改用 MACD 红/绿柱的"品字形"形态提前捕捉顶底转折：

  顶部削节箱体（卖出信号）：
    连续 3+ 红柱呈现品字形（中间最高）→ 对应 K 线构建箱体
    → 跌破箱体下沿即确认顶部，减仓/离场

  底部承接箱体（买入信号）：
    连续 3+ 绿柱呈现品字形（中间最高）→ 对应 K 线构建箱体
    → 放量突破箱体上沿即确认底部，加仓进场

评价周期：日线
"""
from .indicators import macd
from .base import ABaseStrategy
import numpy as np
import backtrader as bt
from typing import Optional

# 策略元数据（02-04-策略系统Backtrader化SPEC 三步规范）
STRATEGY_META = {
    "name": "MACD 顶部削节箱体与底部承接箱体",
    "category": "indicator",
    "timeframe": "1d",
    "params": {"macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
               "min_bars": 30, "debounce_bars": 12, "box_expiry": 12,
               "min_strength": 0.6, "min_volume_ratio": 1.0},
    "params_desc": {"macd_fast": "MACD 快线周期", "macd_slow": "MACD 慢线周期",
                    "macd_signal": "MACD 信号线周期", "min_bars": "最小所需 K 线数",
                    "debounce_bars": "同方向信号防重复间隔(根)", "box_expiry": "箱体有效根数",
                    "min_strength": "品柱强度分位门槛(峰值|hist|在近60日分布中的分位，0 关闭)",
                    "min_volume_ratio": "顶部品柱量能门槛(当日量/近20日均量，仅红柱，0 关闭)"},
    "logic": "红柱品字形跌破箱体下沿卖出; 绿柱品字形放量突破上沿买入, 比金叉死叉提前1-3根K线",
}


def _is_valid_right_trend(right_up: int, right_down: int) -> bool:
    """右侧趋势一致性（2026-09-24 放宽回旧口径）：下降步数 > 上升步数

    品字形是动能衰竭点，要求峰顶右侧以下降为主。2026-08-07 曾严格化为
    降 ≥ 2×升（滤除右侧回升的伪峰），实测导致信号过度稀疏，2026-09-24
    放宽回旧规则：只要求降比升多（3 降 2 升放行），并**明确接受**由此
    重新进来的右侧回升峰。单步上升仍拒绝（降 0 / 升 1 不满足）。
    """
    return right_down > right_up


_STRENGTH_WINDOW_BARS = 60
"""品柱强度（|hist| 分位）的统计窗口长度（根）"""


def _strength_percentile(abs_hist: np.ndarray, center: int,
                         window: int = _STRENGTH_WINDOW_BARS) -> float:
    """品柱强度 = 峰值 |hist| 在近 window 日 |hist| 分布中的分位（0~1）

    2026-09-24 改口径：旧公式 `(mid - 两侧均值) / 两侧均值` 是**相对比例**，
    会系统性偏向矮柱——矮柱的小波动相对幅度大（0.0065 → 0.0097 即 +49%），
    高柱的宽顶相对平缓（1.025 → 1.061 仅 +3.5%），结果是顶部宽顶的高柱峰
    被拒、横盘区几乎不可见的矮柱峰反而入选。改为**绝对高度在近 N 日的分位**
    后方向翻转：柱子越高越突出，分位越高。

    Args:
        abs_hist: MACD 柱绝对值序列
        center: 品柱峰下标
        window: 统计窗口长度（根），含当前柱

    Returns:
        分位值 0~1；窗口内无数据时返回 0.0
    """
    lo = max(0, center - window + 1)
    w = abs_hist[lo:center + 1]
    if w.size == 0:
        return 0.0
    return float((w <= abs_hist[center]).mean())


_VOL_LOOKBACK_BARS = 20
"""品柱量能门槛的均量回看根数（与买入突破确认的 lookback 一致）"""


def _volume_ok(vol: Optional[np.ndarray], center: int, min_ratio: float,
               lookback: int = _VOL_LOOKBACK_BARS) -> bool:
    """顶部（红柱）品柱的量能门槛：当日量 ≥ 近 lookback 日均量 × min_ratio

    2026-09-24 新增，**只作用于红柱（顶部）**。实测（39 只 / 855 个品柱）：
    顶部品柱中位量比 1.40、仅 20.0% 缩量；底部品柱中位量比 0.75、77.9% 缩量
    ——"地量见地价"，底部缩量是特征而非缺陷。故对绿柱加门槛会把买入端
    基本砍光（门槛 1.0 时绿柱仅保留 22.1%）。量能门槛因此只用于剔除
    **缩量的顶部噪声峰**，不参与绿柱判定。

    Args:
        vol: 成交量序列；None 表示数据缺失，放行
        center: 品柱峰下标
        min_ratio: 最小量比门槛（<=0 关闭）；量比 = 当日量 / 近 lookback 日均量
        lookback: 均量回看根数

    Returns:
        True 表示通过（数据不足、关闭门槛或均量为 0 时一律放行）
    """
    if vol is None or min_ratio <= 0 or center < lookback:
        return True
    avg = float(np.nanmean(vol[center - lookback:center]))
    if avg <= 0:
        return True
    return float(vol[center]) / avg >= min_ratio


def _pin_candidate(abs_hist: np.ndarray, gs: int, center: int, ge: int,
                   min_strength: float,
                   vol: Optional[np.ndarray] = None,
                   min_volume_ratio: float = 0.0) -> tuple[bool, float]:
    """品字形候选判定：品字形 + 最小强度分位 + 左右趋势一致性（共用核心）

    供 _find_price_box（实时最新箱体）与 detect_pin_bars（图表全量标注）
    复用同一判定，保证口径一致不漂移。

    Args:
        abs_hist: MACD 柱绝对值序列
        gs: 同色柱群起始下标
        center: 候选峰顶下标
        ge: 同色柱群结束下标
        min_strength: 最小强度**分位**门槛 0~1（2026-09-24 起为近 N 日
            |hist| 分位；旧口径为相对两侧均值的比例。0 关闭门槛）
        vol: 成交量序列（仅红柱量能门槛用；None 表示不检查）
        min_volume_ratio: 量能门槛（<=0 关闭）；调用方对绿柱一律传 0

    Returns:
        (是否通过, 品柱强度分位)；未通过时强度为 0
    """
    h_mid = abs_hist[center]
    h_left = abs_hist[center - 1]
    h_right = abs_hist[center + 1]
    if not (h_mid > h_left and h_mid > h_right):
        return False, 0.0
    strength = _strength_percentile(abs_hist, center)
    if strength < min_strength:
        return False, 0.0
    if not _volume_ok(vol, center, min_volume_ratio):
        return False, 0.0
    left_up = sum(1 for j in range(gs, center) if abs_hist[j + 1] > abs_hist[j])
    left_down = sum(1 for j in range(gs, center) if abs_hist[j + 1] < abs_hist[j])
    right_up = sum(1 for j in range(center, ge) if abs_hist[j + 1] > abs_hist[j])
    right_down = sum(1 for j in range(center, ge) if abs_hist[j + 1] < abs_hist[j])
    if left_up + left_down > 1 and not (left_up >= left_down):
        return False, 0.0
    if not _is_valid_right_trend(right_up, right_down):
        return False, 0.0
    return True, strength


def _bars_since_last(td, last_date) -> int:
    """距上次触发日期经过的 bar 数（基于当前窗口 trade_date 序列）

    H2：滚动窗口下绝对 bar 下标恒定，改用日期键；上次日期已滚出窗口时
    视为远超 debounce，返回极大值。
    """
    td_str = [str(x) for x in td]
    try:
        last_pos = len(td_str) - 1 - td_str[::-1].index(str(last_date))
    except ValueError:
        return 10 ** 9
    return len(td_str) - 1 - last_pos


def _recent_crossed(close: np.ndarray, level: float, direction: str,
                    debounce: int, buffer: float = 0.005) -> bool:
    """近 debounce 根（不含当前根）是否已朝 direction 穿越 level（去抖用）

    RH3：批量扫描（scan_recent_buy）是水平条件（close 持续 > 箱体上沿），
    若无去抖会在突破后连续多日重复报同一买入信号。此 helper 检查当前根
    之前 debounce 根内是否已突破过 level，已突破则不再重复报（与回测
    next() 的 debounce_bars 间隔语义一致）；价格回落后再突破会重新报。

    Args:
        close: 收盘价数组
        level: 箱体边界（买入=上沿，卖出=下沿）
        direction: "up"（上穿）/ "down"（下穿）
        debounce: 去抖间隔根数（<=0 表示不去抖）
        buffer: 穿越缓冲比例

    Returns:
        True 表示近 debounce 根内已穿越过 level（应去抖不报）
    """
    if debounce <= 0 or len(close) <= 1:
        return False
    # 取当前根之前至多 debounce 根（数据不足时取全部非当前根）
    window = close[max(0, len(close) - 1 - debounce):-1]
    if direction == "up":
        return bool(np.any(window >= level * (1 + buffer)))
    return bool(np.any(window <= level * (1 - buffer)))


def _find_price_box(high: np.ndarray, low: np.ndarray,
                    hist: np.ndarray, check_red: bool,
                    expiry: int = 12, min_strength: float = 0.6,
                    vol: Optional[np.ndarray] = None,
                    min_volume_ratio: float = 1.0) -> dict:
    """检测 MACD 柱体品字形形态并返回箱体价格

    核心逻辑（基于"炒股养家学"视频方法）：
      在连续同色柱群中，红柱必须呈现"先升后降"（形成山峰），
      绿柱呈现"先降后升"（绝对值同样形成山峰），
      然后在峰顶找品字形（中间柱 > 左 && 中间柱 > 右）。

    算法步骤：
      1. 从右向左找所有连续 3+ 同色柱群
      2. 在每个柱群中，用滑动窗口扫所有连续三柱组合
      3. 候选需同时满足：
         a. 品字形：中间柱 > 左邻居 && 中间柱 > 右邻居
         b. 最小强度：峰值 |hist| 在近 60 日分布中的分位 ≥ min_strength
            （2026-09-24 由"相对两侧均值的比例"改为绝对高度分位）
         c. 趋势一致：左侧升/降步数 ≥（允许对称山峰），右侧降 > 升（2026-09-24 放宽）
         d. 时效：形成距今 ≤ expiry 根（超过后未突破则买卖点失效）
      4. 群内每个满足条件的起伏峰都是品柱（多个品柱）
      5. 最新品柱优先：取最靠右（最新）的品柱作为活跃箱体

    时效窗口 + 多品柱（见 02-01 spec 变更记录 2026-08-01）：
      箱体形成后若在 expiry 根 K 线内未触发买点/卖点（突破上沿/
      跌破下沿），则该箱体失效，后续即使突破/跌破也不再产生信号。
      一连片同色柱内的多个起伏波峰各自是品柱，实时取最新的一个，
      新峰出现即取代旧峰（旧峰若已过期则不再参与）。

    Args:
        high: 最高价序列
        low: 最低价序列
        hist: MACD 柱状图值 (DIF - DEA)
        check_red: True=检测红柱(顶部), False=检测绿柱(底部)
        expiry: 箱体有效根数，形成超过该值仍未突破则失效
        min_strength: 最小强度分位门槛（2026-09-24 起为近 60 日 |hist| 分位，0 关闭）
        vol: 成交量序列（顶部红柱量能门槛用；None 表示不检查）
        min_volume_ratio: 顶部红柱量能门槛（仅 check_red=True 时生效，绿柱不检查）

    Returns:
        {"found": bool, "box_high": float, "box_low": float,
         "bar_idx": int, "strength": float}
    """
    n = len(hist)
    if n < 5:
        return {"found": False}

    # 红柱=hist>0，绿柱=hist<0
    mask = hist > 0 if check_red else hist < 0
    abs_hist = np.abs(hist)
    current_idx = n - 1

    # ── 从右向左找所有连续 3+ 同色柱群 ──
    groups: list[tuple[int, int]] = []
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

    # ── 在每个柱群中扫描，最靠右的群优先 ──
    for group_start, group_end in groups:
        candidates: list[dict] = []
        # 量能门槛只作用于顶部红柱（底部缩量是常态，见 _volume_ok）
        vol_gate = min_volume_ratio if check_red else 0.0

        # 滑动窗口：检查每个可能的三柱组合（品字形/强度/趋势共用 _pin_candidate）
        for center in range(group_start + 1, group_end):
            # 条件③：时效 — 箱体形成超过 expiry 根仍未突破则失效
            if current_idx - center > expiry:
                continue

            ok, strength = _pin_candidate(abs_hist, group_start, center,
                                          group_end, min_strength,
                                          vol=vol, min_volume_ratio=vol_gate)
            if not ok:
                continue

            candidates.append({
                "center": center,
                "h_mid": abs_hist[center],
                "box_high": float(high[center]),
                "box_low": float(low[center]),
                "strength": strength,
            })

        if not candidates:
            continue

        # 最新品柱优先：群内所有合法品柱，取最靠右（最新）的一个
        newest = max(candidates, key=lambda c: c["center"])
        return {
            "found": True,
            "box_high": newest["box_high"],
            "box_low": newest["box_low"],
            "bar_idx": newest["center"],
            "strength": min(newest["strength"], 1.0),
        }

    return {"found": False}


def _print_pin_bars(hist: np.ndarray,
                     top_box: dict, bot_box: dict) -> None:
    """打印品字形检测结果到控制台（辅助调试）"""
    abs_hist = np.abs(hist)
    idx_hist = f"hist len={len(hist)}"
    print(f"\n[MACD箱体诊断] {idx_hist}")

    for label, box, color in [("顶部(红柱)", top_box, "红"),
                                ("底部(绿柱)", bot_box, "绿")]:
        if box["found"]:
            ci = box["bar_idx"]
            print(f"  {label} → 品柱 idx={ci} |hist|={abs_hist[ci]:.4f}")
            print(f"    箱体上沿={box['box_high']:.2f} 下沿={box['box_low']:.2f}")
            print(f"    强度={box['strength']:.2f}")
            # 品字形三柱值
            if ci > 0 and ci < len(hist) - 1:
                print(f"    三柱: [{abs_hist[ci-1]:.4f}] < [{abs_hist[ci]:.4f}] > [{abs_hist[ci+1]:.4f}]")
        else:
            print(f"  {label} → 未找到")
    print()


def _check_breakout(price: np.ndarray, vol: np.ndarray | None,
                    box_high: float, box_low: float,
                    lookback: int) -> dict:
    """检测箱体突破和跌破

    Returns:
        {"broken_below": bool, "broken_above": bool,
         "volume_confirmed": bool}
    """
    n = len(price)
    if n < 2:
        return {"broken_below": False, "broken_above": False,
                "volume_confirmed": False}

    curr_p = price[-1]
    curr_v = vol[-1] if vol is not None and len(vol) > 0 else 0

    broken_below = curr_p < box_low
    broken_above = curr_p > box_high

    # 成交量确认：当前成交量 > 过去 lookback 根平均成交量的 1.2 倍
    volume_confirmed = False
    if vol is not None and lookback > 0 and len(vol) >= lookback:
        avg_vol = np.nanmean(vol[-lookback:])
        if avg_vol > 0 and curr_v > avg_vol * 1.2:
            volume_confirmed = True

    return {
        "broken_below": broken_below,
        "broken_above": broken_above,
        "volume_confirmed": volume_confirmed,
        # 箱体上方/下方留缓冲（避免盘中影线误报）
        "below_buffer": curr_p < box_low * 0.995,
        "above_buffer": curr_p > box_high * 1.005,
    }


def detect_pin_bars(high: np.ndarray, low: np.ndarray,
                    hist: np.ndarray, expiry: int = 12,
                    min_strength: float = 0.6,
                    vol: Optional[np.ndarray] = None,
                    min_volume_ratio: float = 1.0) -> dict:
    """批量检测全序列的品字形+箱体+买卖点（供回测图表使用）

    与策略 _next_logic 同一套品柱判定（品字形 + 强度分位 + 顶部量能门槛 +
    左右趋势），保证图表标注与信号口径一致。
    """
    from .indicators import macd

    abs_hist = np.abs(hist)
    n = len(hist)

    def _scan(centers_list, is_red):
        mask = hist > 0 if is_red else hist < 0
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
            gate = min_volume_ratio if is_red else 0.0   # 量能门槛只作用于顶部红柱
            for center in range(gs + 1, ge):
                ok, strength = _pin_candidate(abs_hist, gs, center, ge,
                                              min_strength, vol=vol,
                                              min_volume_ratio=gate)
                if not ok:
                    continue
                centers_list.append({
                    "idx": center,
                    "type": "red" if is_red else "green",
                    "strength": min(strength, 1.0),
                    "box_high": float(high[center]),
                    "box_low": float(low[center]),
                })

    red_list: list[dict] = []
    green_list: list[dict] = []
    _scan(red_list, True)
    _scan(green_list, False)

    signals_list: list[dict] = []
    for pin in red_list + green_list:
        c = pin["idx"]
        bh, bl = pin["box_high"], pin["box_low"]
        if pin["type"] == "red":
            for j in range(c + 1, n):
                if j - c > expiry:
                    break  # 箱体超期未跌破 → 失效
                if low[j] < bl * 0.995:
                    signals_list.append({
                        "type": "sell", "idx": j,
                        "box_center": c,
                        "strength": pin["strength"],
                    })
                    break
        else:
            for j in range(c + 1, n):
                if j - c > expiry:
                    break  # 箱体超期未突破 → 失效
                if high[j] > bh * 1.005:
                    signals_list.append({
                        "type": "buy", "idx": j,
                        "box_center": c,
                        "strength": pin["strength"],
                    })
                    break

    return {
        "red_centers": red_list,
        "green_centers": green_list,
        "signals": signals_list,
    }


def evaluate_bar(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                 vol: np.ndarray, hist: np.ndarray, i: int, *,
                 box_expiry: int, min_strength: float,
                 min_volume_ratio: float,
                 breakout_lookback: int = 20) -> dict:
    """判断第 i 根是否产生箱体突破信号（纯函数）

    **回测与选股共用的单一判定源**——`Strategy._next_logic` 与 `scan_recent_buy`
    都调它，避免两处口径漂移。只回答"这一根是否触发"，不含去抖
    （debounce 属持仓状态管理，由调用方按需处理）。

    传入数组须为「截止第 i 根」的序列（回测传累积数组，选股传切片）。

    Returns:
        {"signal": "buy" | "sell" | "hold", "reason": str}
    """
    # 顶部削节箱体跌破下沿 → 卖出
    top = _find_price_box(high, low, hist, check_red=True, expiry=box_expiry,
                          min_strength=min_strength, vol=vol,
                          min_volume_ratio=min_volume_ratio)
    if top["found"]:
        bo = _check_breakout(close, vol, top["box_high"], top["box_low"],
                             lookback=breakout_lookback)
        if bo["broken_below"] and bo["below_buffer"]:
            return {"signal": "sell",
                    "reason": f"顶部削节箱体跌破下沿 {top['box_low']:.2f} "
                              f"当前 {close[i]:.2f} 强度={top['strength']:.1f}"}

    # 底部承接箱体放量突破上沿 → 买入
    bot = _find_price_box(high, low, hist, check_red=False, expiry=box_expiry,
                          min_strength=min_strength, vol=vol,
                          min_volume_ratio=min_volume_ratio)
    if bot["found"]:
        bo = _check_breakout(close, vol, bot["box_high"], bot["box_low"],
                             lookback=breakout_lookback)
        if bo["broken_above"] and bo["above_buffer"] and bo["volume_confirmed"]:
            return {"signal": "buy",
                    "reason": f"底部承接箱体放量突破上沿 {bot['box_high']:.2f} "
                              f"当前 {close[i]:.2f} 强度={bot['strength']:.1f}"}

    return {"signal": "hold", "reason": ""}


def scan_recent_buy(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                    vol: np.ndarray, date_strs: list, *,
                    params: dict, lookback_days: int = 5) -> list:
    """扫描序列末尾 lookback_days 根内的买入信号（供全市场选股用）

    口径为「首次突破」：第 i 根触发、且第 i-1 根未触发才算一次新信号。
    箱体突破是**状态**而非穿越事件，不去重会连续多日重复命中同一形态。

    Returns:
        [{"date", "signal", "reason", "price"}, ...]，无命中返回 []
    """
    n = len(close)
    if n < int(params.get("min_bars", 30)):
        return []

    _dif, _dea, hist = macd(
        np.asarray(close, dtype=float),
        fast=int(params.get("macd_fast", 12)),
        slow=int(params.get("macd_slow", 26)),
        signal=int(params.get("macd_signal", 9)),
    )
    kw = {
        "box_expiry": int(params.get("box_expiry", 12)),
        "min_strength": float(params.get("min_strength", 0.6)),
        "min_volume_ratio": float(params.get("min_volume_ratio", 1.0)),
    }

    hits: list = []
    for i in range(max(1, n - lookback_days), n):
        if bool(np.isnan(hist[i])):
            continue
        r = evaluate_bar(high[:i + 1], low[:i + 1], close[:i + 1],
                         vol[:i + 1], hist[:i + 1], i, **kw)
        if r["signal"] != "buy":
            continue
        prev = evaluate_bar(high[:i], low[:i], close[:i], vol[:i], hist[:i],
                            i - 1, **kw)
        if prev["signal"] == "buy":
            continue
        hits.append({"date": date_strs[i], "signal": "buy",
                     "reason": r["reason"], "price": float(close[i])})
    return hits


class Strategy(ABaseStrategy):
    """MACD 品字形箱体策略（Backtrader 原生形态）

    与全市场选股的 scan_recent_buy 共用同一套核心算法（_find_price_box/_check_breakout），
    只是由 Backtrader 的 next() 驱动。signal_only 双用途:
      - signal_only=False(回测): 信号记录到 bt_signals, 由回测引擎统一撮合
      - signal_only=True(信号评估): 最新信号存 latest_signal, 不下单
    """
    params = (
        ("macd_fast", 12), ("macd_slow", 26), ("macd_signal", 9),
        ("min_bars", 30), ("debounce_bars", 12), ("box_expiry", 12),
        ("min_strength", 0.6), ("min_volume_ratio", 1.0),
    )

    def __init__(self):
        self._close: list[float] = []
        self._high: list[float] = []
        self._low: list[float] = []
        self._vol: list[float] = []
        self._dates: list[str] = []
        self._last_buy_date: str | None = None
        self._last_sell_date: str | None = None

    def _next_logic(self):
        date = self.data.datetime.date(0).strftime("%Y%m%d")
        close = float(self.data.close[0])
        high = float(self.data.high[0])
        low = float(self.data.low[0])
        vol = float(self.data.volume[0])
        self._close.append(close)
        self._high.append(high)
        self._low.append(low)
        self._vol.append(vol)
        self._dates.append(date)

        if len(self._close) < self.p.min_bars:
            return
        close_a = np.asarray(self._close)
        high_a = np.asarray(self._high)
        low_a = np.asarray(self._low)
        vol_a = np.asarray(self._vol)
        dates_a = np.asarray(self._dates, dtype=str)

        dif, dea, hist = macd(close_a, fast=self.p.macd_fast,
                              slow=self.p.macd_slow, signal=self.p.macd_signal)
        i = len(close_a) - 1
        if i < 5 or np.isnan(hist[i]):
            return

        # 判定走共用纯函数（与全市场选股同一口径，避免两套逻辑漂移）
        r = evaluate_bar(high_a, low_a, close_a, vol_a, hist, i,
                         box_expiry=self.p.box_expiry,
                         min_strength=self.p.min_strength,
                         min_volume_ratio=self.p.min_volume_ratio)
        if r["signal"] == "hold":
            return

        # 去抖：同方向信号需间隔 debounce_bars 根
        if r["signal"] == "sell":
            if (self._last_sell_date is not None and
                    _bars_since_last(dates_a, self._last_sell_date) < self.p.debounce_bars):
                return
            self._last_sell_date = date
        else:
            if (self._last_buy_date is not None and
                    _bars_since_last(dates_a, self._last_buy_date) < self.p.debounce_bars):
                return
            self._last_buy_date = date
        self._signal(r["signal"], r["reason"])
