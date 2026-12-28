"""
Backtrader 事件驱动回测引擎 — 直接跑 bt.Strategy 类策略

策略已 Backtrader 化（02-04-策略系统Backtrader化SPEC）：策略即
`class Strategy(bt.Strategy)`，在 next() 里用 `self.buy()/self.close()`
下真实订单。本引擎用 Cerebro + AShareBroker（A 股规则撮合：T+1 /
涨跌停 / 万1佣金最低5元 / 卖出印花税）+ AShareSizer（仓位整手）驱动，
成交/净值/绩效全部由 Backtrader 产出（02-12 spec，撮合 bt 原生）。

signal_only 双用途:
  - signal_only=False(回测): 策略真实下单, 引擎从 bt 成交导出 trades/nav,
    metrics 由 bt.analyzers 产出
  - signal_only=True(信号评估): 策略把最新信号存 latest_signal, 供
    signal_runner / strategy_scanner 消费, 不做撮合
"""
from __future__ import annotations

import logging
import math
from typing import Any, Optional

import numpy as np
import backtrader as bt

from client.services.backtrader.broker import AShareBroker
from client.services.backtrader.sizer import AShareSizer

logger = logging.getLogger(__name__)


def _build_df(kline: dict[str, Any]) -> Any:
    """kline dict → PandasData 需要的 DataFrame(索引为日期)

    兼容 "20260806"（日线）与 "20260806 100000"（分钟线带时间）两种 dates。
    """
    import pandas as pd

    dates = [str(d) for d in kline["dates"]]
    # 分钟级 dates 为 14 位 YYYYMMDDHHMMSS，日线为 8 位 YYYYMMDD
    fmt = "%Y%m%d%H%M%S" if len(dates[0]) > 8 else "%Y%m%d"
    df = pd.DataFrame({
        "open": np.asarray(kline["open"], dtype=float),
        "high": np.asarray(kline["high"], dtype=float),
        "low": np.asarray(kline["low"], dtype=float),
        "close": np.asarray(kline["close"], dtype=float),
        "volume": np.asarray(kline.get("volume", [0] * len(dates)), dtype=float),
    }, index=pd.to_datetime(dates, format=fmt))
    return df


class BacktraderEngine:
    """Backtrader 事件驱动回测引擎（直接跑 bt.Strategy 类）"""

    def run(
        self,
        strategy_key: str,
        stock_code: str,
        count: int = 240,
        cash: float = 100000.0,
        params: Optional[dict[str, Any]] = None,
        kline: Optional[dict[str, Any]] = None,
        meta: Any = None,
        strategy_cls: Any = None,
        signal_only: bool = False,
        record_signals: bool = False,
    ) -> dict[str, Any]:
        """执行单只股票策略回测（Backtrader 引擎）

        Args:
            strategy_key: 策略标识
            stock_code: 股票代码
            count: 回测使用的 K 线根数
            cash: 初始资金
            params: 策略参数覆盖
            kline: 可选注入 K 线 dict（测试用），否则从数据源获取
            meta: 可选注入策略元数据（测试用），否则从策略加载器获取
            strategy_cls: 可选注入 bt.Strategy 类（测试用），否则从策略加载器获取
            signal_only: True 时策略只产出 latest_signal（信号评估），不做回测撮合

        Returns:
            BacktestResult dict（与 Backtester.run() 同构）
        """
        if strategy_cls is None:
            from client.services.strategy_loader import get_strategy_loader

            loader = get_strategy_loader()
            strategy_cls = loader.get_strategy(strategy_key)
        if strategy_cls is None:
            return {"strategy_key": strategy_key, "stock_code": stock_code,
                    "error": f"策略 {strategy_key} 未迁移为 bt.Strategy 类"}
        if meta is None:
            from client.services.strategy_loader import get_strategy_loader

            meta = get_strategy_loader().get_meta(strategy_key)

        merged = dict(meta.default_params) if meta and meta.default_params else {}
        if params:
            merged.update(params)

        # 获取 K 线（周期跟随策略 timeframe：intraday-t/ml-intraday=1m）
        period = getattr(meta, "timeframe", "1d") if meta else "1d"
        # 1m 级别回测 count 上限保护：分时逐 bar 计算开销大（ML 策略每根做特征+预测），
        # 超长 count 会导致回测耗时过长/前端超时（32-ML分时策略）；默认 5 个交易日
        if period == "1m" and count > 1200:
            count = 1200
        if kline is None:
            kline = self._load_kline(stock_code, count, period)
        # spec 60 实测修复：`not kline` 成立时（K 线加载失败返回 None）下面仍会
        # `kline.get(...)` → AttributeError 'NoneType' object has no attribute 'get'，
        # 把"数据不足"的错误变成异常抛出。这里统一按空 dict 处理。
        if (not kline or not kline.get("close") or not kline.get("dates")
                or len(kline["close"]) < 30):
            got = len((kline or {}).get("close") or [])
            return {"strategy_key": strategy_key, "stock_code": stock_code,
                    "error": f"K 线数据不足（需要 ≥30 根）: {got}"}

        # 组装 Cerebro，直接跑策略类（只传策略类声明的参数）。
        df = _build_df(kline)
        # period/commission 是前端回测请求混入的系统保留字段（回测级别 +
        # 佣金：K 线周期从 meta.timeframe 取、佣金由 AShareBroker 承担），
        # 不注入策略，否则覆盖策略同名 period 参数为 '1d' 字符串触发 str-int 崩溃
        _SYSTEM_RESERVED = {"period", "commission", "slippage_pct"}
        valid_params = {k: v for k, v in merged.items()
                        if k in strategy_cls.params._getkeys()
                        and k not in _SYSTEM_RESERVED}
        # signal_only 由本引擎显式传入，杜绝用户 params 同名覆盖/关键字冲突
        valid_params.pop("signal_only", None)
        cerebro = bt.Cerebro()
        # A 股撮合 Broker（T+1 / 涨跌停 / 万1佣金最低5元 + 印花税）。
        # 六轮 P0-5：分时级别不再关闭 T+1 —— 原 (period != "1m") 允许「当日买入
        # 当日卖出」，A 股实盘不可复现。
        # （2026-09-24：参数优化/验证已下线，原"optimizer 用 AShareBroker 默认
        #  T+1、与回测规则相反"的对照问题随之消失。）
        # 做T 场景由 broker 的「可卖 = 持仓 − 当日买入」正确建模（允许卖底仓）。
        # 前端「交易成本」下拉 → broker 佣金费率（六轮 P2-2：该字段此前被
        # `_SYSTEM_RESERVED` 从策略参数里剔除后**再未使用**，等于用户改了费率
        # 但回测毫无变化 —— 静默失效）。
        _commission = merged.get("commission")
        try:
            _commission = float(_commission) if _commission is not None else None
        except (TypeError, ValueError):
            _commission = None
        # 滑点：请求参数可覆盖（便于回测对照/测试），否则由 broker 取 settings.yaml
        _slip = merged.get("slippage_pct")
        try:
            _slip = float(_slip) if _slip is not None else None
        except (TypeError, ValueError):
            _slip = None
        cerebro.broker = AShareBroker(t_plus_1=True, slip=_slip,
                                      commission_rate=_commission)
        cerebro.broker.setcash(cash)
        # 仓位：qty_pct（intraday-t 用 position_pct），默认全仓；整手由 AShareSizer 处理
        sizer_qty_pct = merged.get("qty_pct") or merged.get("position_pct") or 100.0
        _sizer_kw: dict[str, Any] = {"qty_pct": float(sizer_qty_pct)}
        # 75-SPEC：仓位模式（sizing_mode = fixed/atr/kelly/pt）+ kelly/pt 所需输入；
        # 旧参数名 sizing.mode 兼容（settings.yaml sizing.mode → mode）
        _sizing_mode = merged.get("sizing_mode") or (merged.get("sizing") or {}).get("mode") \
            if isinstance(merged.get("sizing"), dict) else merged.get("sizing_mode")
        if _sizing_mode:
            _sizer_kw["mode"] = str(_sizing_mode)
        for _k in ("win_rate", "profit_ratio", "kelly_scale", "year_high", "year_low",
                   "min_pct", "pos_max"):
            if merged.get(_k) is not None:
                _sizer_kw[_k] = merged[_k]
        cerebro.addsizer(AShareSizer, **_sizer_kw)
        # 绩效分析器（metrics 由 analyzers 产出）
        cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="ta")
        cerebro.addanalyzer(bt.analyzers.Returns, _name="ret")
        cerebro.addanalyzer(bt.analyzers.DrawDown, _name="dd")
        cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe",
                            timeframe=bt.TimeFrame.Days, annualize=True)
        cerebro.addanalyzer(bt.analyzers.SQN, _name="sqn")
        cerebro.addanalyzer(bt.analyzers.PeriodStats, _name="pstats",
                            timeframe=bt.TimeFrame.Days)
        # signal_only 仅在策略声明了该参数时才注入：它是引擎"回测/信号评估"
        # 双用途的内部约定，未声明的标准 bt.Strategy 策略（直接 self.buy()/
        # self.close() 的原生写法）不应因被注入未知关键字而实例化失败。
        # record_signals 同理，仅 ABaseStrategy 子类声明（历史重演取逐 bar 信号）。
        _extra_kw: dict[str, Any] = {}
        if "signal_only" in strategy_cls.params._getkeys():
            _extra_kw["signal_only"] = signal_only
        if "record_signals" in strategy_cls.params._getkeys():
            _extra_kw["record_signals"] = record_signals
        cerebro.addstrategy(strategy_cls, **_extra_kw, **valid_params)
        # 多周期策略（声明了 weekly_period 参数）：data0=日线 + data1=周线重采样，
        # 策略经 self.datas[1] 读周线趋势（bt 周中只暴露已完成周 bar，无前视）
        # 标准化股票代码（600519 -> 600519.SH），确保策略能正确查询数据库
        normalized_code = self._normalize_stock_code(stock_code)
        cerebro.adddata(bt.feeds.PandasData(dataname=df, name=normalized_code))
        if "weekly_period" in strategy_cls.params._getkeys():
            cerebro.resampledata(bt.feeds.PandasData(dataname=df, name=normalized_code),
                                 timeframe=bt.TimeFrame.Weeks)

        # runonce=False 走事件循环逐 bar 调用 next(), 规避 backtrader 1.9.78
        # _runonce 向量化路径下 PandasData 相关的兼容 bug
        results = cerebro.run(runonce=False)
        strat = results[0]

        # signal_only: 只返回最新信号（signal_runner / strategy_scanner 用）。
        # getattr 保护：未声明 signal_only 的策略不会写入 latest_signal
        if signal_only:
            return {"latest_signal": getattr(strat, "latest_signal", None),
                    "signals": getattr(strat, "bt_signals", None) or [],
                    "stock_code": stock_code, "strategy_key": strategy_key}

        dates = [str(d) for d in kline["dates"]]
        n = len(dates)

        # 成交/净值/绩效全部由 Backtrader 产出（02-12：弃自研 _simulate_trades）
        signals = getattr(strat, "bt_signals", None) or []
        trades = getattr(strat, "trades", None) or []
        nav = getattr(strat, "nav_series", None) or []
        add_fills = getattr(strat, "add_fills", None) or []
        metrics = self._metrics_from_analyzers(strat, cash)

        # 前端图表标注数据(与 Backtester.run() 相同的计算路径)
        macd_data, macd_signals, pin_bars, pin_sigs = \
            self._chart_annotations(kline, signals, merged, strategy_key)

        result = {
            "strategy_key": strategy_key,
            "stock_code": stock_code,
            "stock_name": kline.get("name", ""),
            "period": {"start": dates[0], "end": dates[-1], "bars": n},
            "params": merged,
            "period_unit": getattr(meta, "timeframe", "1d") if meta else "1d",
            "engine": "backtrader",
            "signals": signals,
            "add_fills": add_fills,
            "trades": trades,
            "metrics": metrics,
            "nav": nav,
            "macd_data": macd_data,
            "macd_signals": macd_signals,
            "pin_bars": pin_bars,
            "pin_signals": pin_sigs,
            "ma_data": self._calc_ma_overlay(kline, merged),
            "boll_data": self._calc_boll_overlay(kline, merged),
            "bias_data": self._calc_bias_overlay(kline, merged),
            "roc_data": self._calc_roc_overlay(kline, merged),
            "pattern_marks": self._calc_pattern_marks(kline, merged, signals,
                                                      strategy_key),
        }
        return result

    @staticmethod
    def _metrics_from_analyzers(strat: Any, initial_cash: float) -> dict[str, Any]:
        """从 bt.analyzers 转换绩效 metrics（前端字段名与旧 _calc_metrics 一致）

        使用 TradeAnalyzer（成交/胜率/净盈亏）、Returns（总收益）、
        DrawDown（最大回撤）、SharpeRatio（夏普，日线年化）、SQN（系统质量）、
        Calmar（卡尔马）、AnnualReturn（年化收益）、PeriodStats（日收益统计）。
        """
        ta = strat.analyzers.ta.get_analysis()
        ret = strat.analyzers.ret.get_analysis()
        dd = strat.analyzers.dd.get_analysis()
        sharpe = strat.analyzers.sharpe.get_analysis()

        closed = ta.get("total", {}).get("closed", 0)
        won = ta.get("won", {}).get("total", 0)
        lost = ta.get("lost", {}).get("total", 0)
        net_pnl = ta.get("pnl", {}).get("net", {}).get("total", 0.0)

        # ── 总收益：以 broker 逐 bar 净值序列为准（含期末未平仓浮盈）──
        # 原实现 total_return_pct = 已平仓净盈亏 / 初始资金，期末仍持有的浮盈
        # 被完全丢弃 → 同一回测卡片显示 5.85% 而净值真实收益 18.42%（六轮 P0-2）。
        # 净值法同时覆盖已实现 + 浮动盈亏，且与返回给前端的 nav 曲线同源。
        nav_series = getattr(strat, "nav_series", None) or []
        nav_final = float(nav_series[-1]["total"]) if nav_series else float(initial_cash)
        total_return = nav_final - initial_cash
        total_return_pct = (nav_final / initial_cash - 1) * 100 if initial_cash else 0.0

        win_rate = won / (won + lost) * 100 if (won + lost) else 0.0
        max_dd = dd.get("max", {}).get("drawdown", 0.0) or 0.0
        sharpe_ratio = sharpe.get("sharperatio") or 0.0
        trades = getattr(strat, "trades", None) or []
        avg_hold = (sum(t["hold_days"] for t in trades) / len(trades)
                    if trades else 0.0)

        # 扩展指标（bt 内置分析器）
        sqn = strat.analyzers.sqn.get_analysis().get("sqn") or 0.0
        pstats = strat.analyzers.pstats.get_analysis()
        avg_daily = pstats.get("average", 0.0) or 0.0
        best_daily = pstats.get("best", 0.0) or 0.0
        worst_daily = pstats.get("worst", 0.0) or 0.0
        # 年化收益：用 Returns 分析器的 rnorm100（几何年化），而非 AnnualReturn
        # 的"最后一个自然年"（原实现 list(ann.values())[-1]：区间不足一年时等于
        # 区间收益→高估；跨年时取最后一个不完整年份→失真）
        annual_pct = BacktraderEngine._safe_float(ret.get("rnorm100"))
        # Calmar = 年化收益 / 最大回撤（自算：bt 内置 Calmar 分析器默认
        # period=36 月，回测不足 36 月时内部 _values 前段为 NaN 恒算出 0）
        calmar = annual_pct / max_dd if max_dd > 0 else 0.0

        return {
            "total_return": round(total_return, 2),
            "total_return_pct": round(total_return_pct, 2),
            "win_rate": round(win_rate, 2),
            "trade_count": int(closed),
            "max_drawdown": round(max_dd, 2),
            "sharpe_ratio": round(sharpe_ratio, 2),
            "avg_hold_days": round(avg_hold, 1),
            "annual_return": round(annual_pct, 2),
            "sqn": round(sqn, 2),
            "calmar": round(calmar, 2) if math.isfinite(calmar) else 0.0,
            "avg_daily_return": round(avg_daily * 100, 3),
            "best_daily_return": round(best_daily * 100, 3),
            "worst_daily_return": round(worst_daily * 100, 3),
            # 口径说明（六轮 P0-2）：total_return* 为净值法（含期末浮盈），
            # annual_return 为几何年化（rnorm100），sharpe_ratio 已年化，
            # realized_pnl 保留 TradeAnalyzer 的已平仓净额供对照。
            "realized_pnl": round(net_pnl, 2),
            "metric_basis": "nav",
        }

    @staticmethod
    def _safe_float(value: Any) -> float:
        """转 float 并过滤 None/NaN/Inf（bt 分析器在样本不足时可能返回 None）"""
        try:
            f = float(value)
        except (TypeError, ValueError):
            return 0.0
        return f if math.isfinite(f) else 0.0

    @staticmethod
    def _load_kline(code: str, count: int, period: str = "1d") -> dict[str, Any]:
        """从激活数据源获取 K 线（周期跟随策略 timeframe）

        复权口径显式传 front（spec 49）：回测必须与落库/形态雷达/AI 评审同口径，
        否则"跟随 QMT 终端设置"会让回测结果随环境变化、不可复现。
        """
        from client.services.data_source import DataSourceManager
        from client.services.qmt_utils import DIVIDEND_TYPE
        import client.services.qmt_shared_source  # noqa: F401 — 注册数据源

        src = DataSourceManager().get_active()

        # 先尝试原始代码
        kline = src.get_kline(code, period, count, dividend_type=DIVIDEND_TYPE)

        # 如果失败，尝试添加后缀（600519 -> 600519.SH）
        if not kline or not kline.get('dates'):
            normalized_code = BacktraderEngine._normalize_stock_code(code)
            if normalized_code != code:
                kline = src.get_kline(normalized_code, period, count,
                                      dividend_type=DIVIDEND_TYPE)

        return kline

    @staticmethod
    def _normalize_stock_code(code: str) -> str:
        """标准化股票代码格式：600519 -> 600519.SH

        语义边界（80-SPEC 评估结论）：本方法是**宽松口径**——无法识别的
        6 位代码（如指数 399001）原样返回、已带后缀直接返回；区别于
        `data_source.normalize_stock_code` 的**严格口径**（仅股票/ETF/转债，
        非法输入返回空串、指数不加后缀）。两者语义不同非重复实现，
        强行统一会破坏指数回测代码（399001.SZ）。
        """
        if not code:
            return code
        if '.' in code:
            return code
        code = code.strip()
        if code.startswith('6'):
            return f"{code}.SH"
        elif code.startswith(('0', '3')):
            return f"{code}.SZ"
        return code

    @staticmethod
    def _calc_pattern_marks(kline: dict[str, Any], merged: dict[str, Any],
                            signals: list[dict[str, Any]],
                            strategy_key: str = "") -> list[dict[str, Any]]:
        """形态标注：按策略 key 分派到策略模块自带的 `calc_pattern_marks`

        各策略的形态语义不同（黄金坑 = 拉升/平台/放量长上影；上下引 = 放量长上影 →
        回踩或震仓），可标注的段也各不相同——由策略模块自己产出，引擎只做分派。
        模块未提供该函数时返回空列表（前端不渲染形态标注）。
        """
        import importlib

        from client.services.strategy_loader import _BUILTIN_MODULE_MAP

        mod_path = _BUILTIN_MODULE_MAP.get(strategy_key)
        if not mod_path:
            return []
        try:
            mod = importlib.import_module(mod_path)
            fn = getattr(mod, "calc_pattern_marks", None)
            if fn is None:
                return []
            return list(fn(kline, merged, signals) or [])
        except Exception:
            logger.exception("形态标注计算失败，置空")
            return []

    @staticmethod
    def _chart_annotations(
        kline: dict[str, Any],
        signals: list[dict[str, Any]],
        merged: dict[str, Any],
        strategy_key: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """前端图表标注数据（与 Backtester.run() 完全相同的计算路径）"""
        from client.domain.strategies.indicators import macd as _calc_macd

        close = np.asarray(kline["close"], dtype=float)
        high = np.asarray(kline["high"], dtype=float)
        low = np.asarray(kline["low"], dtype=float)
        volume = (np.asarray(kline["volume"], dtype=float)
                  if kline.get("volume") else None)
        dates = [str(d) for d in kline["dates"]]
        dif, dea, hist = _calc_macd(close, fast=12, slow=26, signal=9)
        n = len(close)

        macd_data = []
        for idx in range(n):
            if not np.isnan(dif[idx]) and not np.isnan(dea[idx]):
                macd_data.append({"date": dates[idx],
                                  "dif": round(float(dif[idx]), 4),
                                  "dea": round(float(dea[idx]), 4),
                                  "hist": round(float(hist[idx]), 4)})

        # MACD 信号点标记（NaN 保护: 信号可能出现在预热期, 直接 round 会产出
        # 裸 NaN, 经 jsonify 输出导致前端 JSON 解析失败）
        macd_signals = []
        for s in signals:
            try:
                sig_idx = dates.index(s["date"]) if s["date"] in dates else -1
            except ValueError:
                sig_idx = -1
            if sig_idx < 0 or sig_idx >= len(hist):
                continue
            macd_signals.append({
                "date": s["date"],
                "signal": s["signal"],
                "reason": s.get("reason", ""),
                "price": s.get("price", 0),
                "dif": round(float(dif[sig_idx]), 4) if not np.isnan(dif[sig_idx]) else 0,
                "dea": round(float(dea[sig_idx]), 4) if not np.isnan(dea[sig_idx]) else 0,
                "hist": round(float(hist[sig_idx]), 4) if not np.isnan(hist[sig_idx]) else 0,
            })

        # 品字形检测（macd-box / macd-box-v2）
        # v2 的买点带过滤，图表标注必须与回测成交同口径 —— 否则会出现
        # "图上标的买点 ≠ 实际成交的买点"（买卖点标注是用户判断策略的主要依据）
        pin_bars, pin_sigs = [], []
        try:
            _pin_kw = dict(expiry=merged.get("box_expiry", 12),
                           min_strength=merged.get("min_strength", 0.6),
                           vol=volume,
                           min_volume_ratio=merged.get("min_volume_ratio", 1.0))
            if strategy_key == "macd-box-v2":
                from client.domain.strategies.macd_box_v2 import detect_pin_bars
                pin = detect_pin_bars(high, low, close, hist,
                                      min_vol_trend=merged.get("min_vol_trend", 1.2),
                                      max_pos_60d=merged.get("max_pos_60d", 30.0),
                                      **_pin_kw)
            else:
                from client.domain.strategies.macd_box import detect_pin_bars
                pin = detect_pin_bars(high, low, hist, **_pin_kw)
            for p in pin.get("red_centers", []) + pin.get("green_centers", []):
                pin_bars.append({"date": dates[p["idx"]], "type": p["type"],
                                 "strength": round(p["strength"], 2),
                                 "box_high": round(p["box_high"], 2),
                                 "box_low": round(p["box_low"], 2)})
            for s in pin.get("signals", []):
                pin_sigs.append({"date": dates[s["idx"]], "type": s["type"],
                                 "strength": round(s["strength"], 2),
                                 "box_center_date": dates[s["box_center"]]})
        except Exception:
            # RM5：品字形检测失败不阻塞回测，但必须记录日志便于排查
            logger.exception("品字形检测（detect_pin_bars）失败，pin 面板置空")
            pin_bars, pin_sigs = [], []

        return macd_data, macd_signals, pin_bars, pin_sigs

    @staticmethod
    def _calc_ma_overlay(kline: dict[str, Any], merged: dict[str, Any]) -> Optional[dict[str, Any]]:
        """双均线叠加数据（ma-crossover 等带 fast/slow 参数的策略）

        策略参数含 fast/slow 时，按 K 线日期顺序计算两条 SMA 线，
        供前端在回测 K 线图上叠加 MA 快慢线 + 金叉/死叉交叉点。

        Returns:
            {"dates", "fast_period", "slow_period", "fast", "slow"}
            或 None（策略不含 fast/slow 参数，如 macd-box/intraday-t）
        """
        if "fast" not in merged or "slow" not in merged:
            return None
        from client.domain.strategies.indicators import sma

        close = np.asarray(kline["close"], dtype=float)
        dates = [str(d) for d in kline["dates"]]
        fast_p = int(merged["fast"])
        slow_p = int(merged["slow"])
        fast = sma(close, fast_p)
        slow = sma(close, slow_p)

        def _clean(arr: np.ndarray) -> list[Optional[float]]:
            return [None if np.isnan(x) else round(float(x), 4) for x in arr]

        return {
            "dates": dates,
            "fast_period": fast_p,
            "slow_period": slow_p,
            "fast": _clean(fast),
            "slow": _clean(slow),
        }

    @staticmethod
    def _calc_boll_overlay(kline: dict[str, Any], merged: dict[str, Any]) -> Optional[dict[str, Any]]:
        """布林带叠加数据（boll-band 等带 boll_period/devfactor 参数的策略）

        策略参数含 boll_period/devfactor 时，按 K 线日期顺序计算布林带三线，
        供前端在回测 K 线图上叠加策略实际参数的 BOLL 通道。
        指标口径与 indicators.bollinger / 前端 calcBOLL 一致（总体标准差）。

        Returns:
            {"dates", "period", "devfactor", "mid", "upper", "lower"}
            或 None（策略不含 boll_period/devfactor 参数）
        """
        if "boll_period" not in merged or "devfactor" not in merged:
            return None
        from client.domain.strategies.indicators import bollinger

        close = np.asarray(kline["close"], dtype=float)
        dates = [str(d) for d in kline["dates"]]
        mid, upper, lower = bollinger(close, period=int(merged["boll_period"]),
                                      num_std=float(merged["devfactor"]))

        def _clean(arr: np.ndarray) -> list[Optional[float]]:
            return [None if np.isnan(x) else round(float(x), 4) for x in arr]

        return {
            "dates": dates,
            "period": int(merged["boll_period"]),
            "devfactor": float(merged["devfactor"]),
            "mid": _clean(mid),
            "upper": _clean(upper),
            "lower": _clean(lower),
        }

    @staticmethod
    def _calc_bias_overlay(kline: dict[str, Any], merged: dict[str, Any]) -> Optional[dict[str, Any]]:
        """乖离率叠加数据（bias 等带 bias_period 参数的策略）

        策略参数含 bias_period 时，按 K 线日期顺序计算乖离率百分比序列，
        供前端在回测 K 线图上叠加 BIAS 下面板（曲线 + 阈值线）。
        指标口径与 indicators.sma / 前端 calcBIAS 一致（简单移动平均）。

        Returns:
            {"dates", "period", "buy_threshold", "sell_threshold", "bias"}
            或 None（策略不含 bias_period 参数）
        """
        if "bias_period" not in merged:
            return None
        from client.domain.strategies.indicators import sma as _sma

        close = np.asarray(kline["close"], dtype=float)
        dates = [str(d) for d in kline["dates"]]
        s = _sma(close, period=int(merged["bias_period"]))
        bias = (close - s) / s * 100

        def _clean(arr: np.ndarray) -> list[Optional[float]]:
            return [None if np.isnan(x) else round(float(x), 4) for x in arr]

        return {
            "dates": dates,
            "period": int(merged["bias_period"]),
            "buy_threshold": float(merged["buy_threshold"]),
            "sell_threshold": float(merged["sell_threshold"]),
            "bias": _clean(bias),
        }

    @staticmethod
    def _calc_roc_overlay(kline: dict[str, Any], merged: dict[str, Any]) -> Optional[dict[str, Any]]:
        """动量叠加数据（momentum 等带 momentum_period 参数的策略）

        策略参数含 momentum_period 时，按 K 线日期顺序计算 ROC 百分比序列，
        供前端在回测 K 线图上叠加 ROC 下面板（曲线 + 阈值线）。
        指标口径与 indicators.roc / 前端 calcROC 一致（bt.indicators.ROC100 等价）。

        Returns:
            {"dates", "period", "buy_threshold", "sell_threshold", "roc"}
            或 None（策略不含 momentum_period 参数）
        """
        if "momentum_period" not in merged:
            return None
        from client.domain.strategies.indicators import roc as _roc

        close = np.asarray(kline["close"], dtype=float)
        dates = [str(d) for d in kline["dates"]]
        r = _roc(close, period=int(merged["momentum_period"]))

        def _clean(arr: np.ndarray) -> list[Optional[float]]:
            return [None if np.isnan(x) else round(float(x), 4) for x in arr]

        return {
            "dates": dates,
            "period": int(merged["momentum_period"]),
            "buy_threshold": float(merged["buy_threshold"]),
            "sell_threshold": float(merged["sell_threshold"]),
            "roc": _clean(r),
        }
