"""A 股仓位管理（Backtrader Sizer 子类）

买入两种模式（02-17-经典海龟交易策略SPEC §2.3）：
  fixed（默认）：按 qty_pct（可用资金百分比）计算目标买入金额，
                向下取整到 100 股整手（A 股一手 = 100 股）
  atr         ：海龟单位 = 账户总值 × risk_pct / ATR，整手向下取整；
                依赖策略提供 self.atr 指标线，缺失时按 qty_pct 全仓降级
卖出：清仓（返回当前持仓全部数量）。
"""
import logging
import math

import backtrader as bt

from client.services.matching import (
    resolve_qty, QTY_MODE_PCT, QTY_MODE_KELLY, QTY_MODE_PT,
)

logger = logging.getLogger(__name__)


class AShareSizer(bt.Sizer):
    """A 股仓位：fixed 比例买入（默认）/ atr 海龟单位 / kelly 凯利 / pt 价格位置，卖出清仓

    75-SPEC：kelly（按胜率/盈亏比的半凯利仓位）与 pt（越贴一年低点越重）
    为新增模式；atr_position 未加（既有 atr 模式已覆盖该语义，见 matching.py 注）。
    """

    params = (
        ("mode", "fixed"),      # "fixed" | "atr" | "kelly" | "pt"
        ("qty_pct", 100.0),     # fixed 模式：可用资金百分比
        ("risk_pct", 0.01),     # atr 模式：单笔风险比例
        ("cash_buffer", 0.02),  # 现金缓冲（见下）
        # ── 75-SPEC：kelly / pt 模式参数（引擎从回测参数注入）──
        ("win_rate", None),      # 最近一次该策略回测的胜率（%，metrics.win_rate）
        ("profit_ratio", None),  # 盈亏比（%，metrics.win_loss_profit_rate 或自算）
        ("kelly_scale", 0.5),    # 凯利折算（0.5 = 半凯利）
        ("year_high", None),     # 一年最高（pt 模式）
        ("year_low", None),      # 一年最低（pt 模式）
        ("min_pct", 5.0),        # 仓位下限 %
        ("pos_max", 75.0),       # 单笔仓位硬上限 %
    )

    def _getsizing(self, comminfo, cash, data, isbuy):
        """返回目标下单股数（int）

        **现金缓冲（六轮 P2-2 附带修复）**：本引擎是「信号 bar 收盘下单 →
        次 bar 开盘成交」，而 Sizer 只能用**当前 bar 的收盘价**估算股数
        （用次日开盘价即前视偏差）。若次日高开或叠加滑点，按收盘价算出的
        「满仓」股数所需资金会超过可用现金 → bt 以 **Margin 拒单**，
        该笔交易直接消失（严重时整个策略回测 0 成交）。

        因此按 `cash_buffer` 预留一部分现金（默认 2%）。这不是"偷懒的模糊
        处理"，而是消除一个必然触发的撮合失败：满仓下单在跳空面前本来就是
        不可执行的，真实券商同样会拒。
        """
        if not isbuy:
            return self.broker.getposition(data).size
        price = data.close[0]
        if price <= 0:
            return 0
        buffer_ratio = min(max(float(self.p.cash_buffer or 0.0), 0.0), 0.5)
        if self.p.mode == "atr":
            size = self._atr_sizing(price)
            if size > 0:
                return size
            # 策略未提供 atr 指标或 ATR 非法 → 降级 fixed（不阻塞下单）
        elif self.p.mode in ("kelly", "pt"):
            # 75-SPEC：凯利/价格位置仓位（缺参时内部保底 min_pct，不阻塞下单）
            size = resolve_qty(
                QTY_MODE_KELLY if self.p.mode == "kelly" else QTY_MODE_PT,
                price, cash=cash * (1.0 - buffer_ratio),
                win_rate=self.p.win_rate, profit_ratio=self.p.profit_ratio,
                kelly_scale=float(self.p.kelly_scale or 0.5),
                year_high=self.p.year_high, year_low=self.p.year_low,
                min_pct=float(self.p.min_pct or 5.0),
                pos_max=float(self.p.pos_max or 75.0))
            if size > 0:
                return size
            # 计算出 0（如价格非法）→ 降级 fixed
        # qty_pct 校验（原实现无校验，靠下游算术"自然"处理）：
        #   -50 → target_cash 为负 → size 为负 → bt 在下单时取 abs() →
        #   **实际变成满仓买入**（实测 -50 买到 4800 股），是"参数写错"直接变成
        #   "重仓"的静默放大；0.5 则恒定 0 股（靠 _zero_size_warned 才可见）；
        #   1000 → 目标金额超过可用现金 → 逐笔 Margin 拒单。
        # 现改为：非法（非有限数/<=0）→ 0 股 + 告警；>100 → 夹到 100（满仓）+ 告警。
        try:
            qty_pct = float(self.p.qty_pct)
        except (TypeError, ValueError):
            logger.warning("[Sizer] qty_pct=%r 不是数字 → 0 股", self.p.qty_pct)
            return 0
        if not math.isfinite(qty_pct) or qty_pct <= 0:
            logger.warning("[Sizer] qty_pct=%r 非法（必须为 (0,100] 的有限数字）→ 0 股",
                           self.p.qty_pct)
            return 0
        if qty_pct > 100.0:
            logger.warning("[Sizer] qty_pct=%s 超过 100 → 按满仓 100 处理（请检查参数单位）",
                           self.p.qty_pct)
            qty_pct = 100.0
        target_cash = cash * (qty_pct / 100.0) * (1.0 - buffer_ratio)
        size = resolve_qty(QTY_MODE_PCT, price, cash=cash * (1.0 - buffer_ratio),
                           qty_pct=qty_pct)
        if size <= 0 and cash > 0 and not getattr(self, "_zero_size_warned", False):
            # 六轮 P0-4：仓位参数单位写错时（如 0.1 被当 0.1%）会静默算出 0 股，
            # 回测表现为「策略完全没有交易」，极易被误判为策略无效。此处显式告警，
            # 同一 Sizer 实例只报一次，避免逐 bar 刷屏。
            self._zero_size_warned = True
            logger.warning(
                "[Sizer] 目标仓位不足 1 手 → 0 股：qty_pct=%s 可用资金=%.2f "
                "股价=%.2f 目标金额=%.2f。请检查 qty_pct/position_pct 的单位"
                "是否为「百分比」(0-100，如 10 表示 10%%)。",
                self.p.qty_pct, cash, price, target_cash)
        return size

    def _atr_sizing(self, price: float) -> int:
        """海龟单位大小 = 账户总值 × risk_pct / ATR，整手向下取整

        读取策略的 self.atr 指标线（bt.indicators.ATR 或等价物）；
        无 atr 属性 / 值为 NaN / ATR <= 0 时返回 0（调用方降级 fixed）。
        """
        strategy = getattr(self, "strategy", None)
        atr_line = getattr(strategy, "atr", None)
        if atr_line is None:
            return 0
        try:
            atr_val = float(atr_line[0])
        except (IndexError, TypeError, ValueError):
            return 0
        if math.isnan(atr_val) or atr_val <= 0:
            return 0
        unit = (float(self.broker.getvalue()) * self.p.risk_pct) / atr_val
        return max(int(unit // 100) * 100, 100)
