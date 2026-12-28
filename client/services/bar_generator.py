"""多周期K线合成（72-SPEC）— 分钟→X分钟→小时/日 的单一真源合成模块

设计契约来自 vnpy `BarGenerator`（vnpy/trader/utility.py L173-501），按 QTrader
场景适配为"A 股会话感知 + 双路径"：

- **批量路径**（向量化）：历史分时切片 / 资金特征聚合 / 多周期信号——
  `resample_minute_bars` / `resample_daily` / `merge_minute_window`
- **流式路径**（状态机）：模拟盘实时逐 bar 合成——`StreamingBarGen` /
  `StreamingDailyGen`

两路径共用同一套**A 股会话规则**（本模块内只写一份）：
- 交易时段 9:30-11:30 / 13:00-15:00；会话连续序号（连续盘口分钟）：9:30→0、
  9:31→1 … 11:30→120、13:01→121 … 15:00→240（午休不跨窗）。
- X 分钟窗口完成判据：会话序号 `idx % window == 0`（窗口首根 bar 的 datetime
  作为窗口 bar 时间，vnpy 同构）。允许的 window 必须整除 60 且整除半天 120 根
  （3/5/6/10/15/20/30/60），因此上午/下午收口处总是自然闭合、无半窗。
- **防脏数据契约**（vnpy 4.5.0 修复项 + 18-SPEC 占位数据教训）：
  价格 ≤0/NaN 的脏 bar 丢弃；"四价相等且量额全 0"的占位行丢弃；
  高低点只吸收新极值（合成内部天然满足）。

bar dict 契约：`{datetime, open, high, low, close, volume, amount}`。
datetime 接受 `YYYYMMDD[HHMM[SS]]` 字符串或 `datetime` 对象；**输出与输入
同型**（输入字符串回字符串、输入 datetime 回 datetime）。
"""
from datetime import datetime as _dt, date as _date

# 允许的合成窗口（整除 60 且整除半天 120 根）
ALLOWED_WINDOWS: tuple[int, ...] = (3, 5, 6, 10, 15, 20, 30, 60)

# 会话序号锚点：分钟数（h*60+m）
_MORNING_OPEN = 9 * 60 + 30    # 570 → idx 0
_MORNING_CLOSE = 11 * 60 + 30  # 690 → idx 120
_AFTERNOON_OPEN = 13 * 60 + 0  # 780（13:00 集合竞价后的第一根按 13:01 记）
_AFTERNOON_CLOSE = 15 * 60     # 900 → idx 240


def _validate_window(window: int) -> int:
    """窗口合法性：必须整除 60（vnpy 契约）且在允许集合内"""
    if window not in ALLOWED_WINDOWS:
        raise ValueError(
            f"window 必须整除 60 且整除半天 120 根，允许值 {ALLOWED_WINDOWS}，收到 {window!r}")
    return window


def _parse_dt(value) -> _dt:
    """解析 bar 的 datetime 字段：字符串（8/12/14 位数字）或 datetime → datetime

    按**长度分发**格式——strptime 的 %M/%S 可匹配单数字（贪婪回退），
    "202609010931" 会被 %Y%m%d%H%M%S 误解析成 09:03:01，不能靠依次尝试。
    """
    if isinstance(value, _dt):
        return value
    s = str(value).strip()
    if s.isdigit():
        fmt = {8: "%Y%m%d", 12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}.get(len(s))
        if fmt:
            return _dt.strptime(s, fmt)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return _dt.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析 datetime: {value!r}")


def _session_index(dt: _dt) -> int | None:
    """A 股会话连续序号：0..240（9:30→0 … 11:30→120、13:01→121 … 15:00→240）

    非交易时段（含午休 11:31-13:00、13:00 整点无分钟 bar 的边界外）返回 None。
    """
    t = dt.hour * 60 + dt.minute
    if _MORNING_OPEN <= t <= _MORNING_CLOSE:
        return t - _MORNING_OPEN
    if _AFTERNOON_OPEN < t <= _AFTERNOON_CLOSE:
        return t - (_AFTERNOON_OPEN + 1) + 121  # 13:01→121
    return None  # 午休/夜盘/异常时间戳


def _is_placeholder(o: float, h: float, l: float, c: float, v: float, amt: float) -> bool:
    """占位行（18-SPEC）：四价相等且量额全 0"""
    return o == h == l == c and v == 0 and amt == 0


def _clean_bars(bars_1m: list[dict]) -> list[tuple[_dt, float, float, float, float, float, float]]:
    """清洗：丢弃脏数据（价格 ≤0/NaN、占位行），返回 (dt, o, h, l, c, v, amt) 元组列"""
    import math
    out: list[tuple] = []
    for bar in bars_1m:
        try:
            dt = _parse_dt(bar["datetime"])
            o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
            v = float(bar.get("volume", 0) or 0)
            amt = float(bar.get("amount", 0) or 0)
        except (KeyError, TypeError, ValueError):
            continue  # 缺字段/不可解析 → 脏数据丢弃
        if not (o > 0 and h > 0 and l > 0 and c > 0) \
                or any(math.isnan(x) for x in (o, h, l, c)):
            continue  # 价格 ≤0/NaN → 脏 bar 丢弃（vnpy 契约）
        if _is_placeholder(o, h, l, c, v, amt):
            continue  # 占位行丢弃（18-SPEC 教训：不得回流）
        out.append((dt, o, h, l, c, v, amt))
    return out


def _agg_group(group: list[tuple]) -> tuple[float, float, float, float, float, float]:
    """窗口内聚合：open=首根 / high=max / low=min / close=末根 / 量额求和"""
    _, o, h, l, c, v, amt = group[0]
    high = h
    low = l
    for row in group[1:]:
        high = max(high, row[2])
        low = min(low, row[3])
        v += row[5]
        amt += row[6]
    return o, high, low, group[-1][4], v, amt


def _fmt_like(dt: _dt, like) -> object:
    """按输入同型输出：输入是 datetime → datetime；否则字符串（保留原位数风格 12 位）"""
    if isinstance(like, _dt):
        return dt
    return dt.strftime("%Y%m%d%H%M")


def _window_labels(bars_1m: list[dict], window: int) -> dict[tuple, list[tuple]]:
    """按 (日期, 窗口号) 分组；窗口号 = 会话序号映射，跨午休/跨日不混窗"""
    _validate_window(window)
    groups: dict[tuple, list[tuple]] = {}
    for row in _clean_bars(bars_1m):
        dt = row[0]
        idx = _session_index(dt)
        if idx is None:
            continue  # 非交易时段脏时间戳丢弃
        d = dt.date()
        label = 0 if idx == 0 else (idx - 1) // window
        groups.setdefault((d, label), []).append(row)
    return groups


def resample_minute_bars(bars_1m: list[dict], window: int) -> list[dict]:
    """批量：1 分钟 bar → X 分钟 bar（向量化语义、组内聚合）

    窗口 bar 的 datetime 取**窗口首根**分钟 bar（vnpy 同构）；输出按时间升序。
    非 A 股交易时段的 bar、脏数据、占位行一律不参与合成。
    """
    result = []
    for (d, _label), group in sorted(_window_labels(bars_1m, window).items(),
                                     key=lambda kv: kv[0][0]):
        dt0, *_ = group[0]
        o, h, l, c, v, amt = _agg_group(group)
        result.append({
            "datetime": _fmt_like(dt0, bars_1m[0].get("datetime") if bars_1m else dt0),
            "open": o, "high": h, "low": l, "close": c, "volume": v, "amount": amt,
        })
    return result


def resample_daily(bars_1m: list[dict], daily_end: str = "15:00") -> list[dict]:
    """批量：1 分钟 bar → 日线（按日期分组聚合，datetime 归零到当日 00:00）

    daily_end 仅对流式路径（StreamingDailyGen）强制收口；批量路径按当日已有
    分钟 bar 聚合（采集缺口常见于尾盘，缺尾不应丢整天）。
    """
    del daily_end  # 批量路径不强制收口（见 docstring）；保留参数以对齐契约签名
    groups: dict[_date, list[tuple]] = {}
    for row in _clean_bars(bars_1m):
        groups.setdefault(row[0].date(), []).append(row)
    result = []
    for d, group in sorted(groups.items()):
        o, h, l, c, v, amt = _agg_group(group)
        result.append({
            "datetime": _fmt_like(_dt.combine(d, _dt.min.time()),
                                  bars_1m[0].get("datetime") if bars_1m else None),
            "open": o, "high": h, "low": l, "close": c, "volume": v, "amount": amt,
        })
    return result


def merge_minute_window(bars_1m: list[dict], start: str, end: str) -> dict | None:
    """任意时间窗聚合（HH:MM 闭区间，可跨午休）：资金特征 30/60 分钟窗等场景。

    无有效数据返回 None（调用方据此跳过，不产假值）。
    """
    s_min = int(start[:2]) * 60 + int(start[3:5])
    e_min = int(end[:2]) * 60 + int(end[3:5])
    group = [row for row in _clean_bars(bars_1m)
             if s_min <= row[0].hour * 60 + row[0].minute <= e_min]
    if not group:
        return None
    o, h, l, c, v, amt = _agg_group(group)
    return {"open": o, "high": h, "low": l, "close": c, "volume": v, "amount": amt}


class StreamingBarGen:
    """流式：逐分钟 bar 喂入，窗口闭合时产出 X 分钟 bar（模拟盘实时用）

    用法：`gen = StreamingBarGen(5)`；每根分钟 bar 调 `update_bar(bar)`，
    返回 None（窗口未闭合）或闭合的 X 分钟 bar dict；序列结束调 `flush()`
    强制推掉未完成窗口（vnpy generate() 契约：停机不丢最后一根）。
    """

    def __init__(self, window: int):
        self.window = _validate_window(window)
        self._label = None      # (date, 窗口号)
        self._group: list[tuple] = []
        self._first_dt: _dt | None = None
        self._like = None       # 输入 datetime 的原始型（输出同型：字符串/datetime）

    def update_bar(self, bar: dict) -> dict | None:
        """喂入一根分钟 bar；窗口闭合返回聚合 bar，否则 None。脏数据静默丢弃。"""
        if self._like is None:
            self._like = bar.get("datetime")
        cleaned = _clean_bars([bar])
        if not cleaned:
            return None
        row = cleaned[0]
        dt = row[0]
        idx = _session_index(dt)
        if idx is None:
            return None  # 非交易时段不参与合成
        label = (dt.date(), 0 if idx == 0 else (idx - 1) // self.window)
        done = None
        if self._label is not None and label != self._label:
            done = self._emit(self._group, self._first_dt)
        if label != self._label:
            self._label, self._group, self._first_dt = label, [], dt
        self._group.append(row)
        return done

    def flush(self) -> dict | None:
        """强制推掉未完成窗口（回测结束/停机时保证最后一根不丢）"""
        if not self._group:
            return None
        done = self._emit(self._group, self._first_dt)
        self._group, self._label, self._first_dt = [], None, None
        return done

    def _emit(self, group: list[tuple], first_dt: _dt) -> dict:
        o, h, l, c, v, amt = _agg_group(group)
        return {"datetime": _fmt_like(first_dt, self._like), "open": o, "high": h,
                "low": l, "close": c, "volume": v, "amount": amt}


class StreamingDailyGen:
    """流式：分钟 bar → 日线（daily_end 收口强制必填，vnpy 契约同构）

    用法：`gen = StreamingDailyGen("15:00")`；逐 bar `update_bar`，到达
    daily_end 时产出当日日线（datetime 归零当日 00:00）；`flush()` 推尾。
    """

    def __init__(self, daily_end: str = "15:00"):
        if not daily_end or len(daily_end) != 5 or daily_end[2] != ":":
            raise RuntimeError("daily_end 收盘时刻必须提供（HH:MM），否则日线永不闭合")
        self._end_min = int(daily_end[:2]) * 60 + int(daily_end[3:5])
        self._day: _date | None = None
        self._group: list[tuple] = []
        self._like = None  # 输入 datetime 的原始型（输出同型）

    def update_bar(self, bar: dict) -> dict | None:
        cleaned = _clean_bars([bar])
        if not cleaned:
            return None
        if self._like is None:
            self._like = bar.get("datetime")
        row = cleaned[0]
        dt = row[0]
        done = None
        if self._day is None:
            self._day, self._group = dt.date(), []
        elif dt.date() != self._day:
            done = self._emit()  # 新交易日：先推昨日完整日线
            self._day, self._group = dt.date(), []
        self._group.append(row)
        if dt.hour * 60 + dt.minute >= self._end_min:
            done = self._emit()  # 收盘收口（daily_end bar 属于当日、随组发出）
            self._day = None     # 当日已闭合 → flush 不重发
        return done

    def flush(self) -> dict | None:
        """推尾：交易日未到 daily_end 就断流时，把已有数据聚合成日线"""
        return self._emit() if self._group else None

    def _emit(self) -> dict | None:
        if not self._group:
            return None
        o, h, l, c, v, amt = _agg_group(self._group)
        d = self._group[0][0].date()
        self._group = []
        return {"datetime": _fmt_like(_dt.combine(d, _dt.min.time()), self._like),
                "open": o, "high": h, "low": l, "close": c, "volume": v, "amount": amt}
