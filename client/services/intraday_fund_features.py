"""
分时资金特征分析（30-SPEC）

5 日分钟量价 → 疑似主力行为特征（估算口径）：
- 分钟成交额估算：price × volume(手) × 100（桥接仅有分钟量价，无逐笔/金额字段）
- 分钟大单判定：估算成交额 ≥ big_amount（默认 100 万元）
- 方向：prices[i] >= prices[i-1] 视为买入分钟（阳），否则卖出分钟（阴）
- 尾盘窗口：每交易日最后 tail_minutes 分钟（默认 30，对应 240 网格 14:30 之后）
- 全部输出定性为"疑似/估算"，非交易所精确大单数据
"""
import logging

logger = logging.getLogger(__name__)

DEFAULT_BIG_AMOUNT = 1_000_000.0   # 元/分钟（大额阈值，可配置）
DEFAULT_TAIL_MINUTES = 30          # 尾盘窗口 = 当日最后 N 分钟（240 网格 ≈ 14:30 后）
MIN_DAYS = 3                       # 少于 3 个交易日不评估


def compute_fund_features(days: list[dict],
                          big_amount: float = DEFAULT_BIG_AMOUNT,
                          tail_minutes: int = DEFAULT_TAIL_MINUTES) -> dict | None:
    """从 get_5day_intraday 的 days（每交易日 prices/volumes，240 分钟网格）计算特征

    Returns:
        dict：flow_5d / flow_direction / big_buy_days / big_sell_days /
              tail_buy_cnt / tail_sell_cnt / volume_trend /
              distribution_marks / accumulation_marks / summary
        数据不足（<MIN_DAYS 天）返回 None
    """
    if not days or len(days) < MIN_DAYS:
        return None

    total_in = 0.0
    total_out = 0.0
    big_buy_days = 0
    big_sell_days = 0
    tail_buy_cnt = 0
    tail_sell_cnt = 0
    dist_marks = 0
    accum_marks = 0

    day_nets: list[float] = []
    # 量能对比：前 4 日 vs 最后一日
    vol_sums: list[tuple[int, float]] = []  # (有效分钟数, 量合计)

    for day in days:
        prices = day.get("prices") or []
        vols = day.get("volumes") or []
        n = min(len(prices), len(vols))
        day_in = day_out = 0.0
        day_big_sell_mins = 0
        day_vol_sum = 0.0
        day_vol_n = 0
        first_price: float | None = None
        last_price: float | None = None
        tail_start = max(0, n - tail_minutes)

        for i in range(n):
            p, v = prices[i], vols[i]
            if p is None or v is None or p <= 0 or v <= 0:
                continue
            if first_price is None:
                first_price = p
            last_price = p
            day_vol_sum += v
            day_vol_n += 1

            # 方向判定需要前一分钟
            if i == 0:
                continue
            prev_p = prices[i - 1]
            if prev_p is None or prev_p <= 0:
                continue
            amt = p * v * 100.0  # 估算分钟成交额（元）：价 × 量(手) × 100
            if amt < big_amount:
                continue
            up = p >= prev_p
            if up:
                day_in += amt
                if i >= tail_start:
                    tail_buy_cnt += 1
            else:
                day_out += amt
                day_big_sell_mins += 1
                if i >= tail_start:
                    tail_sell_cnt += 1

        if day_in > 0:
            big_buy_days += 1
        if day_out > 0:
            big_sell_days += 1
        day_net = day_in - day_out
        day_nets.append(day_net)
        total_in += day_in
        total_out += day_out

        # 放量阴跌痕迹：单日 ≥3 个估算大额阴分钟且日内跌幅 ≤ -2%
        if day_big_sell_mins >= 3 and first_price and last_price \
                and (last_price / first_price - 1) <= -0.02:
            dist_marks += 1
        # 缩量回调痕迹：收跌 + 当日量 ≤ 0.7 × 对比期（暂以当日 vs 前 4 日整体，见量能段）
        if day_vol_n:
            vol_sums.append((day_vol_n, day_vol_sum))

    if not vol_sums:
        return None

    # 量能趋势：最后一日均量 / 前 4 日均量
    last_n, last_sum = vol_sums[-1]
    prev_vol = prev_days_n = 0.0
    for mn, vs in vol_sums[:-1]:
        prev_vol += vs
        prev_days_n += mn
    volume_trend = 1.0
    if prev_days_n > 0 and last_n > 0:
        volume_trend = round((last_sum / last_n) / (prev_vol / prev_days_n), 2)
    # 缩量回调：最后一日收跌且均量 ≤ 0.7×前 4 日均量
    last_prices = [p for p in (days[-1].get("prices") or []) if isinstance(p, (int, float)) and p > 0]
    if last_prices and last_prices[0] > last_prices[-1] and volume_trend <= 0.7:
        accum_marks += 1

    flow_5d = total_in - total_out
    flow_wan = round(flow_5d / 10000.0)
    pos = sum(1 for net in day_nets if net > 0)
    neg = sum(1 for net in day_nets if net < 0)
    if pos >= 3:
        flow_direction = "inflow"
        dir_cn = "持续流入"
    elif neg >= 3:
        flow_direction = "outflow"
        dir_cn = "持续流出"
    else:
        flow_direction = "mixed"
        dir_cn = "方向不明"

    if flow_5d == 0.0:
        summary = (f"近5日未检测到大额分钟（≥{big_amount:,.0f}元/分钟估算），"
                   "主力活动不明显")
    else:
        if volume_trend >= 1.2:
            vol_cn = f"放量{volume_trend:.1f}x"
        elif volume_trend <= 0.8:
            vol_cn = f"缩量{volume_trend:.1f}x"
        else:
            vol_cn = f"量能持平{volume_trend:.1f}x"
        summary = (f"5日疑似净流入 {flow_wan:+,} 万（{dir_cn}），"
                   f"大额阳{big_buy_days}日/大额阴{big_sell_days}日，"
                   f"尾盘抢筹{tail_buy_cnt}次/出货{tail_sell_cnt}次，"
                   f"放量阴跌{dist_marks}日，缩量回调{accum_marks}日，{vol_cn}")

    return {
        "flow_5d": round(flow_5d, 2),
        "flow_direction": flow_direction,
        "big_buy_days": big_buy_days,
        "big_sell_days": big_sell_days,
        "tail_buy_cnt": tail_buy_cnt,
        "tail_sell_cnt": tail_sell_cnt,
        "volume_trend": volume_trend,
        "distribution_marks": dist_marks,
        "accumulation_marks": accum_marks,
        "summary": summary,
    }


def get_fund_features(stock_code: str) -> dict | None:
    """获取单股分时资金特征（估算口径；桥接异常/数据不足/缺 5 日数据静默降级）

    数据层 get_5day_intraday 已有 60s 缓存，特征计算本身轻量，不再叠加缓存。
    """
    try:
        from client.services.data_source import DataSourceManager
        src = DataSourceManager().get_active()
        data = src.get_5day_intraday(stock_code)
    except Exception as e:
        logger.info("get_fund_features(%s): 数据获取失败 %s", stock_code, e)
        return None
    if not data or not data.get("days"):
        return None
    days = data["days"]
    if len(days) < MIN_DAYS:
        return None
    try:
        return compute_fund_features(days)
    except Exception as e:
        logger.info("get_fund_features(%s): 特征计算失败 %s", stock_code, e)
        return None