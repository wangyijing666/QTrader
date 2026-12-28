"""策略基类（ABaseStrategy）— 统一信号下单 / 净值采样 / 成交导出

内置策略统一继承本基类，把"信号判定"（子类 `_next_logic`）与"下单/记录"
（基类 `_signal`）分离：
- `_signal(direction, reason)`：signal_only 时只记录 latest_signal（信号
  评估用）；否则真实下单（self.buy()/self.close()，由引擎注入的
  AShareSizer 决定仓位）并记录 bt_signals 供前端买卖点标注
- notify_order：从 bt 成交订单导出前端 trades（entry/exit 字段）
- _record_nav：逐 bar 采样 broker 净值（cash/market_value/total）

成交语义：市价单由 AShareBroker 撮合，次日开盘价成交；T+1 / 涨跌停
由 broker 拦截。基类只做信号与数据导出，不做任何撮合/费用/仓位计算。

> 注意：子类钩子用 `_next_logic` 而非 `_next`——bt 框架内部有 `_next`
> 方法（cerebro 每 bar 调用，负责策略 next/通知分发），覆盖它会导致
> bt 的 next() 驱动失效。`_next_logic` 是 bt 无冲突的私有钩子名。
"""
import backtrader as bt
import math
from typing import Optional


class ABaseStrategy(bt.Strategy):
    """内置策略基类：signal_only 双用途 + 真实订单 + trades/nav 导出

    adx_env 环境门控：判断个股自身处于趋势还是震荡行情，控制**开仓**信号是否
    放行（卖出/出场不受门控）——"trend" 仅 ADX>=adx_high 时允许开仓（趋势跟踪
    策略用），"range" 仅 ADX<=adx_low 时允许（均值回归策略用），"none" 不过滤
    （默认，不改变原行为）。

    exit_levels 分级出场（02-17-经典海龟交易策略SPEC §2.2，供所有策略复用）：
    None = 不启用（默认，向后兼容）；[(period, pct), ...] = 收盘价跌破前
    period 根最低价时按 pct 比例平仓，如 [(10, 1.0), (20, 0.5), (55, 1.0)]。

    71-SPEC 通用止盈止损族（默认全 None = 关闭，行为不变）：五类出场规则
    由基类逐 bar 统一执行，任何策略皆可叠加挂载——
    - stop_loss_atr_n：N倍ATR止损（收盘 ≤ 入场价 − N×ATR → 全平）
    - pre_atr_stop_n：单日暴跌止损（当日跌幅 ≤ −N×ATR → 全平）
    - close_atr_stop_n：利润回撤止盈（持有期最高收盘回撤 N×ATR 且仍有盈利）
    - sell_nday：N 日到期全平（交易日数，自成交 bar 起算）
    - sell_break_n：收盘跌破前 N 日最低价全平（趋势跟随式出场）
    同 bar 多规则触发按"止损 > 暴跌 > 回撤止盈 > 跌破 > 到期"只执行最高
    优先级一个（先于 _next_logic，与 _check_exit_levels 串联）。
    """

    params = (
        ("signal_only", False),
        ("record_signals", False),  # signal_only 下是否记录逐 bar 信号序列（历史重演用）
        ("adx_env", "none"),   # "trend" / "range" / "none"
        ("adx_period", 14),
        ("adx_high", 15.0),    # 02-17 §2.4：25 → 15（海龟实测最佳平衡点）
        ("adx_low", 20.0),
        ("exit_levels", None),  # None 或 [(period, pct), ...]
        # ── 71-SPEC 通用止盈止损族（默认全关）──
        ("stop_loss_atr_n", None),    # N倍ATR止损（None=关）
        ("pre_atr_stop_n", None),     # 单日暴跌止损（当日跌幅 ≤ −N×ATR）
        ("close_atr_stop_n", None),   # 利润回撤止盈（最高收盘回撤 N×ATR 且仍有盈利）
        ("sell_nday", None),          # N 个交易日到期全平
        ("sell_break_n", None),       # 收盘跌破前 N 日最低价全平
        ("atr_period", 14),           # 出场族共用 ATR 周期
        # ── 79-SPEC poly_env 角度门控（个股近 poly_n 日回归角度确认方向）──
        ("poly_env", "none"),   # "up" = 仅个股角度 ≥ poly_deg_min 时允许开仓 / "none" 不过滤
        ("poly_n", 20),         # 角度窗口
        ("poly_deg_min", 0.0),  # 开仓角度下限（度）
    )

    def start(self):
        """回测开始前初始化实例状态（子类 __init__ 不调 super().__init__()，
        故 bt 策略实例状态统一在 start() 钩子初始化，next 前可用）"""
        self.bt_signals: list[dict] = []     # 信号标注（前端买卖点）
        self.latest_signal: Optional[dict] = None  # signal_only 用
        self.nav_series: list[dict] = []     # 逐 bar 净值
        self.trades: list[dict] = []         # 已平仓成交（前端展示）
        self.add_fills: list[dict] = []      # 金字塔加仓逐笔成交（trades 合并了成本，前端标记需要逐笔）
        self._open_trade: Optional[dict] = None  # 最近一次买入记录
        self._last_buy_reason: str = ""
        self._adx_cache: dict[int, Optional[float]] = {}  # ADX 环境门控逐 bar 缓存
        self._exit_levels_done: list[int] = []  # 分级出场已触发级别（同 bar 去重）
        self._atr_cache: dict[int, Optional[float]] = {}  # 出场族 ATR 逐 bar 缓存
        self._peak_close: Optional[float] = None  # 持有期最高收盘（利润回撤止盈用）
        self._entry_bar_idx: Optional[int] = None  # 入场成交 bar 序号（N日到期用）

    def _check_exit_levels(self):
        """分级出场检查：收盘价跌破前 N 根最低价时按级别比例平仓

        exit_levels=None 直接返回（默认行为不变）；同一根 bar 内多个级别同时
        触发时按配置顺序执行且不重复执行同一级别；比例平仓用 self.sell(size=...)
        （绕过"卖出=清仓"的 Sizer 语义），全部平完走 close()。signal_only 模式
        记录 sell 信号供评估。
        """
        if not self.p.exit_levels:
            return
        close = float(self.data.close[0])
        # 可取的历史长度：backtrader 的行数组是**预加载**的，负下标一旦超过
        # `len(self)`（已处理 bar 数）就会回绕到数组末尾 → **读到未来 bar**，
        # 前视偏差会让"跌破前 N 日最低价"永远成立（实测 idx=2 时 close[-3] 取到
        # bar39）。同时 period 大于已有 bar 数时原实现直接 IndexError → API 500。
        have = len(self)
        for level, (period, pct) in enumerate(self.p.exit_levels):
            if period <= 0 or level in self._exit_levels_done:
                continue
            if have < period + 1:
                continue
            lowest = min(float(self.data.low[-i]) for i in range(1, period + 1))
            if close < lowest:
                reason = f"跌破{period}日最低价 分级出场({int(pct * 100)}%)"
                if pct >= 1.0 and not self.p.signal_only:
                    self.close()
                    return
                size = abs(int(self.position.size)) if self.position.size else 0
                # position.size 单位是**股**（不是手）。原来的 `int(size * pct) * 100`
                # 把股当手放大 100 倍：持仓 9700 / pct=0.5 → qty=485000 > 持仓，
                # `_signal` 判定 0 < size < 持仓 不成立 → 改走 close() →
                # "减半仓"实际 100% 清仓，后续级别永不执行。正确做法是按股取整到手。
                qty = int(size * pct) // 100 * 100
                if not self.p.signal_only and qty < 100:
                    continue  # 不足一手无法部分平仓，留待下一级别
                if self.position.size or self.p.signal_only:
                    self._signal("sell", reason, qty=qty)
                if pct >= 1.0:
                    return

    def _check_exit_family(self):
        """71-SPEC 通用止盈止损族：五类出场规则逐 bar 检查，同 bar 多规则
        触发按"止损 > 暴跌 > 回撤止盈 > 跌破 > 到期"只执行最高优先级一个。

        全部参数默认 None → 直接返回（既有行为不变）。真实持仓模式要求
        position 与 _open_trade 就绪（入场成交后才参与出场判定，新买的
        当根 bar 不可能同时出出场信号）；signal_only 模式只评估不依赖
        入场价的规则（暴跌止损/跌破出场）并记录 sell 信号。出场不受
        adx_env 门控（门控只拦开仓）。ATR 预热不足时依赖 ATR 的规则
        静默跳过（呼应"预热不足不出信号"）。
        """
        p = self.p
        if not (p.stop_loss_atr_n or p.pre_atr_stop_n or p.close_atr_stop_n
                or p.sell_nday or p.sell_break_n):
            return  # 全关（默认），行为不变
        have = len(self)
        close = float(self.data.close[0])
        # 持有期最高收盘跟踪（真实持仓时；回撤止盈用）
        if not p.signal_only and self.position.size and self._open_trade:
            self._peak_close = close if self._peak_close is None \
                else max(self._peak_close, close)
        if p.signal_only:
            # 信号评估模式：无入场价语义，只评估不依赖入场价的规则并记录
            if self._fire_pre_atr_stop(close, have):
                return
            self._fire_sell_break(close, have)
            return
        if not self.position.size or not self._open_trade:
            return  # 无持仓（或入场未成交）不参与出场判定
        atr = self._current_atr()
        entry_price = self._open_trade["entry_price"]
        # 1) N倍ATR止损：收盘 ≤ 入场价 − N×ATR
        if p.stop_loss_atr_n and atr is not None \
                and close <= entry_price - p.stop_loss_atr_n * atr:
            self._signal("sell", f"ATR止损：收盘{close:.2f}跌破入场价{entry_price:.2f}减{p.stop_loss_atr_n}×ATR")
            return
        # 2) 单日暴跌止损：当日跌幅 ≤ −N×ATR
        if self._fire_pre_atr_stop(close, have):
            return
        # 3) 利润回撤止盈：持有期最高收盘回撤 N×ATR 且当前仍有盈利
        if p.close_atr_stop_n and atr is not None and self._peak_close is not None \
                and (self._peak_close - close) >= p.close_atr_stop_n * atr \
                and close > entry_price:
            self._signal("sell", f"利润回撤止盈：自高点{self._peak_close:.2f}回撤超{p.close_atr_stop_n}×ATR")
            return
        # 4) 收盘跌破前 N 日最低价
        if self._fire_sell_break(close, have):
            return
        # 5) N 个交易日到期
        if p.sell_nday and self._entry_bar_idx is not None \
                and have - self._entry_bar_idx >= p.sell_nday:
            self._signal("sell", f"持有满{p.sell_nday}个交易日到期平仓")

    def _fire_pre_atr_stop(self, close: float, have: int) -> bool:
        """单日暴跌止损：当日跌幅 ≤ −N×ATR 时触发（signal_only 也评估）。

        返回是否已触发（触发即 _signal("sell")）。ATR 未就绪时跳过。
        """
        n = self.p.pre_atr_stop_n
        if not n or have < 2:
            return False
        prev_close = float(self.data.close[-1])
        atr = self._current_atr()
        if atr is None:
            return False
        if close - prev_close <= -n * atr:
            self._signal("sell", f"单日暴跌止损：当日跌幅超{n}×ATR")
            return True
        return False

    def _fire_sell_break(self, close: float, have: int) -> bool:
        """收盘跌破前 N 日最低价出场（signal_only 也评估）。

        与 _check_exit_levels 同构的负下标安全检查（have 不足跳过）。
        """
        n = self.p.sell_break_n
        if not n or have < n + 1:
            return False
        lowest = min(float(self.data.low[-i]) for i in range(1, n + 1))
        if close < lowest:
            self._signal("sell", f"收盘跌破前{n}日最低价离场")
            return True
        return False

    def _current_atr(self) -> Optional[float]:
        """当前 bar 的 ATR（复用 indicators.atr 纯函数，逐 bar 缓存）

        与 _current_adx 同构：bt 指标须在 __init__ 创建而子类不调
        super().__init__()，故用纯函数实时计算。预热不足返回 None。
        """
        import numpy as np
        from client.domain.strategies.indicators import atr as _calc_atr

        idx = len(self)
        if idx in self._atr_cache:
            return self._atr_cache[idx]
        if idx < self.p.atr_period + 1:
            self._atr_cache[idx] = None
            return None
        try:
            h = np.asarray(self.data.high.array[:idx], dtype=float)
            l = np.asarray(self.data.low.array[:idx], dtype=float)
            c = np.asarray(self.data.close.array[:idx], dtype=float)
        except (AttributeError, IndexError):
            return None
        arr = _calc_atr(h, l, c, self.p.atr_period)
        value = float(arr[-1]) if not np.isnan(arr[-1]) else None
        self._atr_cache[idx] = value
        return value

    def next(self):
        """signal_only（选股/信号评估）：每根 bar 前清空 latest_signal，
        只保留**当前 bar** 触发的信号——扫描选出"最新 K 线正好是买点"的股票，
        而非回测窗口内"最后一次触发"（可能几天前触发，带入策略当前却不是买点）。
        回测模式（signal_only=False）不受影响，latest_signal 仅信号评估用。"""
        if self.p.signal_only:
            self.latest_signal = None
        self._exit_levels_done = []
        self._check_exit_levels()
        self._check_exit_family()
        self._next_logic()
        self._record_nav()

    def prenext(self):
        """预热期（指标未就绪，bt 走 prenext 而非 next）也记录净值，
        保证 nav 与 K 线等长（预热期无交易，净值=初始资金）"""
        self._record_nav()

    def _next_logic(self):
        """子类实现：策略信号判定，用 self._signal() 下单"""
        raise NotImplementedError

    def _signal(self, direction: str, reason: str, **extra):
        """统一下单入口

        Args:
            direction: "buy" / "sell"
            reason: 信号原因（中文，前端展示）
            **extra: 附加信号字段（如 intraday-t 的 qty_pct/signals_detail、
                海龟的 qty/units/atr）
        """
        if direction == "buy" and not self._adx_env_ok():
            return  # ADX 环境不匹配拦截**开仓**（趋势策略遇震荡/回归策略遇趋势）；
                    # 卖出不受门控——行情翻转时必须能出场
        if direction == "buy" and not self._poly_env_ok():
            return  # 79-SPEC 角度门控拦截开仓（个股 20 日角度不足）；卖出不受限
        sig = {
            "date": self.data.datetime.date(0).strftime("%Y%m%d"),
            "dt": self.data.datetime.datetime(0).strftime("%Y%m%d%H%M%S"),
            "signal": direction,
            "reason": reason,
            "price": float(self.data.close[0]),
        }
        sig.update(extra)
        if self.p.signal_only:
            self.latest_signal = sig
            if self.p.record_signals:
                self.bt_signals.append(sig)   # 历史重演：一次跑全段取逐 bar 信号
            return
        self.bt_signals.append(sig)
        if direction == "buy":
            size = int(extra.get("qty", 0))
            if self.position.size:
                if size > 0:
                    self._last_buy_reason = reason  # 加仓也更新原因，成交记录沿用
                    self.buy(size=size)  # 金字塔加仓：指定单位股数追加
                return  # 已有持仓且无有效数量，忽略重复买入（原行为不变）
            self._last_buy_reason = reason
            if size > 0:
                self.buy(size=size)  # 指定数量入场（海龟 ATR 单位）
            else:
                self.buy()  # 无 qty → Sizer 决定仓位（原行为不变）
        else:
            size = int(extra.get("qty", 0))
            if 0 < size < abs(int(self.position.size)):
                self.sell(size=size)  # 部分平仓（分级出场按比例）
            else:
                self.close()

    def _adx_env_ok(self) -> bool:
        """ADX 环境门控：adx_env="trend" 仅 ADX>=adx_high 放行，"range" 仅 ADX<=adx_low 放行

        预热期 ADX 为 NaN 不放行（避免指标未就绪时盲目开仓）；adx_env="none"
        时放行（保持原行为）。
        """
        if self.p.adx_env == "none":
            return True
        value = self._current_adx()
        if value is None:
            return False
        if self.p.adx_env == "trend":
            return value >= float(self.p.adx_high)
        if self.p.adx_env == "range":
            return value <= float(self.p.adx_low)
        return True

    def _poly_env_ok(self) -> bool:
        """79-SPEC 角度门控：poly_env="up" 仅个股近 poly_n 日回归角度 ≥ poly_deg_min 放行

        与 adx_env 互补（ADX 量趋势强度、角度量方向）；预热不足 → 不放行
        （避免指标未就绪时盲目开仓）；poly_env="none"（默认）放行。
        大盘版封锁（abu AbuBuyFactorWrap 基准角度）待组合框架提供基准
        feed 通道后再评估。
        """
        import numpy as np
        if self.p.poly_env == "none":
            return True
        idx = len(self)
        if idx < max(self.p.poly_n, 2):
            return False
        try:
            from client.domain.strategies.indicators import poly_fit_deg
            deg = poly_fit_deg(np.asarray(self.data.close.array[:idx], dtype=float),
                               self.p.poly_n)
        except Exception:
            return False
        if deg is None:
            return False
        return deg >= float(self.p.poly_deg_min)

    def _current_adx(self) -> Optional[float]:
        """当前 bar 的 ADX 值（复用 indicators.adx 纯函数，逐 bar 缓存）

        取已填充的 high/low/close 数组计算；bt 指标须在 __init__ 创建，而子类
        不调 super().__init__()，故门控改用纯函数实时计算而非 bt.indicators.ADX。
        """
        import numpy as np
        from client.domain.strategies.indicators import adx as _calc_adx

        idx = len(self)
        if idx in self._adx_cache:
            return self._adx_cache[idx]
        if idx < self.p.adx_period * 2:
            self._adx_cache[idx] = None
            return None
        try:
            h = self.data.high.array[:idx]
            l = self.data.low.array[:idx]
            c = self.data.close.array[:idx]
        except (AttributeError, IndexError):
            return None
        _, _, adx_arr = _calc_adx(h, l, c, self.p.adx_period)
        value = float(adx_arr[-1]) if not math.isnan(adx_arr[-1]) else None
        self._adx_cache[idx] = value
        return value

    def stop(self):
        """回测结束仍有持仓 → 按最后收盘价记录期末平仓（复现"期末平仓"口径）

        _open_trade.qty 在部分平仓后已折减为剩余数量，此处按其记录剩余部分。
        """
        if self.p.signal_only or not self._open_trade:
            return
        entry = self._open_trade
        price = float(self.data.close[0])
        entry_price = entry["entry_price"]
        pnl = (price - entry_price) * entry["qty"]
        cost = entry_price * entry["qty"]
        dt = self.data.datetime.date(0).strftime("%Y%m%d")
        dt_time = self.data.datetime.datetime(0).strftime("%H:%M")
        hold_days = self._hold_days(entry["entry_date"], dt)
        self.trades.append({
            "entry_date": entry["entry_date"],
            "entry_time": entry.get("entry_time", ""),
            "entry_price": round(entry_price, 2),
            "exit_date": dt,
            "exit_time": dt_time,
            "exit_price": round(price, 2),
            "side": "buy",
            "qty": entry["qty"],
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl / cost * 100, 2) if cost else 0.0,
            "hold_days": hold_days,
            "reason": entry["reason"] + "（期末平仓）",
        })
        self._open_trade = None

    def notify_order(self, order):
        """从 bt 成交订单导出 trades（撮合由 broker 负责，此处只记录结果）

        多笔入场（海龟金字塔加仓）合并为一笔 trade：entry_price 为加权平均
        成本，qty 为累计股数；部分平仓（分级出场）按剩余持仓比例折算盈亏。
        """
        if self.p.signal_only or order.status != order.Completed:
            return
        dt = self.data.datetime.date(0).strftime("%Y%m%d")
        # 时分（分时图买卖点定位用，32-ML分时策略）
        dt_time = self.data.datetime.datetime(0).strftime("%H:%M")
        price = float(order.executed.price)
        size = abs(int(order.executed.size))
        if order.isbuy():
            if self._open_trade:
                # 加仓：加权平均成本 + 累计股数 + 逐笔成交记录（前端标记加仓点）
                e = self._open_trade
                total = e["qty"] + size
                e["entry_price"] = (e["entry_price"] * e["qty"] + price * size) / total
                e["qty"] = total
                self.add_fills.append({
                    "date": dt, "time": dt_time, "price": round(price, 2), "qty": size,
                    "units": getattr(self, "_pending_units", "") or e.get("units", ""),
                    "reason": self._last_buy_reason or "金字塔加仓",
                })
            else:
                self._open_trade = {
                    "entry_date": dt, "entry_time": dt_time, "entry_price": price, "qty": size,
                    "reason": self._last_buy_reason,
                    "units": getattr(self, "_pending_units", ""),
                    "last_reason": self._last_buy_reason,
                }
                self._entry_bar_idx = len(self)  # N日到期：自成交 bar 起算
                self._peak_close = None  # 回撤止盈：重置持有期高点
        elif self._open_trade:
            entry = self._open_trade
            entry_price = entry["entry_price"]
            full_close = not self.position.size
            qty = entry["qty"] if full_close else min(size, entry["qty"])
            pnl = (price - entry_price) * qty
            cost = entry_price * qty
            hold_days = self._hold_days(entry["entry_date"], dt)
            self.trades.append({
                "entry_date": entry["entry_date"],
                "entry_time": entry.get("entry_time", ""),
                "entry_price": round(entry_price, 2),
                "exit_date": dt,
                "exit_time": dt_time,
                "exit_price": round(price, 2),
                "side": "buy",
                "qty": qty,
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl / cost * 100, 2) if cost else 0.0,
                "hold_days": hold_days,
                "reason": entry["reason"],
            })
            if full_close:
                self._open_trade = None
                self._entry_bar_idx = None
                self._peak_close = None
            else:
                entry["qty"] -= qty

    def _record_nav(self):
        """逐 bar 采样 broker 净值（cash / market_value / total）"""
        total = float(self.broker.getvalue())
        cash = float(self.broker.getcash())
        self.nav_series.append({
            "date": self.data.datetime.date(0).strftime("%Y%m%d"),
            "cash": round(cash, 2),
            "market_value": round(total - cash, 2),
            "total": round(total, 2),
        })

    @staticmethod
    def _hold_days(entry_date: str, exit_date: str) -> int:
        """持仓天数（自然日差）"""
        import datetime
        try:
            d0 = datetime.datetime.strptime(entry_date, "%Y%m%d")
            d1 = datetime.datetime.strptime(exit_date, "%Y%m%d")
            return (d1 - d0).days
        except ValueError:
            return 0
