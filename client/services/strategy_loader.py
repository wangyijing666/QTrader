"""
策略加载器 -- 加载内置 bt.Strategy 类策略（Backtrader 化）

职责:
  - 注册内置策略（从 domain.strategies 加载 Strategy 类）
  - 提供 get/list/register 等接口供回测/信号评估/批量扫描调用

弃 AST 沙箱（02-04-策略系统Backtrader化SPEC）：策略经 importlib 直接加载为
bt.Strategy 类，安全边界从"沙箱拦截"改为"来源信任"（策略仅内置维护）。
"""
from __future__ import annotations

import importlib
from threading import Lock
from types import ModuleType
from typing import Optional

from client.domain.models import StrategyMeta


# ── 内置策略元数据 ──

_BUILTIN_METAS: list[StrategyMeta] = [
    StrategyMeta(
        key="macd-box",
        name="MACD 顶部削节箱体与底部承接箱体",
        description="MACD柱体品字形形态箱体突破/跌破信号：红柱品字形跌破下沿卖出，绿柱品字形放量突破上沿买入，比金叉死叉提前1-3根K线",
        timeframe="1d", kind="indicator",
        default_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 30, "debounce_bars": 12, "box_expiry": 12, "min_strength": 0.6, "min_volume_ratio": 1.0},
    ),
    StrategyMeta(
        key="macd-box-v2",
        name="MACD 箱体 v2（量能位置过滤）",
        description="在 MACD 箱体基础上，买点追加量能趋势(5日/20日均量)与低位(60日分位)两道过滤；全市场实测买点胜率 49.1%→63.2%（详见 docs/2026-09-29-macd-box买卖点质量研究.md）",
        timeframe="1d", kind="indicator",
        default_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 30, "debounce_bars": 12, "box_expiry": 12, "min_strength": 0.6, "min_volume_ratio": 1.0,
                        "min_vol_trend": 1.2, "max_pos_60d": 30.0},
    ),
    StrategyMeta(
        key="intraday-t",
        name="分时做T系统：量价+MACD红绿柱",
        description="日内做T三重验证：水上金叉+放量买入，水下死叉/顶背离/量价背离/乖离率卖出，10%仓位回转交易",
        timeframe="1m", kind="indicator",
        # position_pct 单位＝可用资金百分比（与 AShareSizer.qty_pct 同口径）。
        # 六轮 P0-4：原值 0.1 被 Sizer 当作 0.1% → 目标金额 1000 元 → 整手后
        # 0 股 → 分时做T 回测恒 0 成交。文档口径为 10%，故修正为 10.0。
        default_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 30, "debounce_bars": 15, "position_pct": 10.0, "min_signal_strength": 0.3},
    ),
    StrategyMeta(
        key="ma-crossover",
        name="双均线金叉死叉",
        description="趋势跟踪：快线上穿慢线(金叉)买入，快线下穿慢线(死叉)卖出",
        timeframe="1d", kind="indicator",
        default_params={"fast": 10, "slow": 30, "min_bars": 30},
    ),
    StrategyMeta(
        key="macd-cross",
        name="MACD 金叉死叉",
        description="趋势跟踪：DIF上穿DEA(金叉)买入，DIF下穿DEA(死叉)卖出",
        timeframe="1d", kind="indicator",
        default_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "min_bars": 35},
    ),
    StrategyMeta(
        key="macd-divergence",
        name="MACD 底/顶背离",
        description="价格创新低但DIF未创新低时买入；价格创新高但DIF未创新高时卖出，捕捉动能衰竭后的反转",
        timeframe="1d", kind="indicator",
        default_params={"macd_fast": 12, "macd_slow": 26, "macd_signal": 9,
                        "lookback": 60, "min_bars": 35, "debounce_bars": 10,
                        "min_strength": 0.02},
    ),
    StrategyMeta(
        key="rsi-14",
        name="RSI 超买超卖",
        description="均值回归：RSI下穿超卖线(30)买入，RSI上穿超买线(70)卖出",
        timeframe="1d", kind="indicator",
        default_params={"rsi_period": 14, "oversold": 30, "overbought": 70, "min_bars": 20},
    ),
    StrategyMeta(
        key="boll-band",
        name="布林带",
        description="波动率均值回归：收盘价下穿布林下轨买入，上穿布林上轨卖出",
        timeframe="1d", kind="indicator",
        default_params={"boll_period": 20, "devfactor": 2.0, "min_bars": 25},
    ),
    StrategyMeta(
        key="bias",
        name="乖离率",
        description="均值回归：乖离率下穿超跌阈值(-6)买入，上穿超涨阈值(3)卖出",
        timeframe="1d", kind="indicator",
        default_params={"bias_period": 20, "buy_threshold": -6.0, "sell_threshold": 3.0, "min_bars": 25},
    ),
    StrategyMeta(
        key="momentum",
        name="动量",
        description="趋势跟踪：ROC上穿买入阈值(5)买入，下穿负卖出阈值(-5)卖出",
        timeframe="1d", kind="indicator",
        default_params={"momentum_period": 20, "buy_threshold": 5.0, "sell_threshold": 5.0, "min_bars": 25},
    ),
    StrategyMeta(
        key="nine-turn",
        name="神奇九转",
        description="反转：连续9根收盘>前4根收盘→高九卖出；<前4根收盘→低九买入。simplified信号=Setup9，full信号=Countdown13",
        timeframe="5m", kind="indicator",
        default_params={"mode": "simplified", "compare_period": 4, "turn_count": 9,
                        "countdown_count": 13, "perfect_setup": False,
                        "countdown_deferral": False, "min_bars": 10,
                        "trend_filter": "none"},
    ),
    StrategyMeta(
        key="golden-pit",
        name="黄金坑",
        description="形态波段：前期拉升+横盘平台+放量长上影（洗盘）后，收盘上穿MA20买入；收盘跌破MA20卖出（止损止盈合一）",
        timeframe="1d", kind="pattern",
        default_params={"ma_period": 20, "confirm_days": 2, "use_pattern_filter": True,
                        "min_bars": 90, "pullback_gain": 0.15, "pullback_lookback": 90,
                        "platform_max_range": 0.12, "platform_min_days": 10,
                        "shadow_ratio": 2.0, "vol_ratio": 1.5, "shadow_lookback": 60},
    ),
    StrategyMeta(
        key="shadow-lure",
        name="上下引捉妖",
        description=("形态波段：小市值+低价+前期涨停+涨停后缩量调整，放量长上影回踩底部"
                     "（买点一）/ 带量长下影震仓（买点二）买入；缩量小阴或跌破MA20卖出，"
                     "带量大阴带长下影不卖"),
        timeframe="1d", kind="pattern",
        default_params={
            "ma_period": 20, "min_bars": 120,
            "max_market_cap": 80.0, "max_price": 15.0, "prefer_price": 13.0,
            "limit_up_lookback_days": 110, "limit_up_recent_days": 20,
            "limit_up_pct_main": 0.10, "limit_up_pct_creat": 0.20,
            "limit_up_pct_bse": 0.30, "limit_up_tol": 0.015,
            "vol_mult": 2.0, "base_min_days": 5,
            "shadow_body_ratio": 2.0, "shadow_range_pct": 0.35, "shadow_lookback": 60,
            "lower_body_ratio": 2.0, "lower_range_pct": 0.35, "wash_vol_mult": 1.5,
            "quiet_ratio": 0.70, "min_adjust_days": 10,
            "revisit_tol": 0.02, "revisit_deep_tol": 0.05, "revisit_window": 15,
            "shrink_vol_ratio": 0.70, "small_body_pct": 0.02,
            "big_yin_pct": 0.03, "heavy_bear_vol_ratio": 1.0,
            "ma20_overrides_wash": True,
            "use_bonus_pit": False, "add_on_wash": False,
        },
    ),
    # ── 经典指标 + 日内突破（spec 66，2026-10-05 新增 10 个）──
    # 参考 tqsdk-strategies / 海龟唐奇安通道 / HANS123 等社区公认策略。
    # ── 策略移植批次一（spec 79，2026-10-08 新增 4 个，源自 abu）──
    StrategyMeta(
        key="adaptive-ma-cross",
        name="动态自适应双均线",
        description="慢线周期按波动自适应（月度重算），快线上穿慢线金叉买入、死叉卖出",
        timeframe="1d", kind="indicator",
        default_params={"fast": 5, "resample_min": 10, "resample_max": 100,
                        "change_threshold": 0.12, "resample_days": 20, "min_bars": 110},
    ),
    StrategyMeta(
        key="weekday-effect",
        name="周几效应",
        description="日历效应：按周几统计次日上涨频率（月度重算），昨跌+今开低+明日高概率周几买入",
        timeframe="1d", kind="calendar",
        default_params={"weeks": 8, "recalc_days": 20, "min_prob": 0.5,
                        "hold_n": 10, "min_bars": 60},
    ),
    StrategyMeta(
        key="trend-dip",
        name="长线趋势短线回调低吸",
        description="长做短：长线回归角度达门槛 + 收盘创短线新低低吸；趋势破坏离场",
        timeframe="1d", kind="trend",
        default_params={"trend_n": 60, "dip_n": 10, "angle_threshold": 15.0,
                        "min_bars": 70},
    ),
    StrategyMeta(
        key="golden-split",
        name="黄金分割回调买入",
        description="长线趋势中回踩 0.382 分割位、今收收回其上（回踩确认）买入；趋势破坏离场",
        timeframe="1d", kind="trend",
        default_params={"trend_n": 60, "angle_threshold": 15.0, "low_level": 0.382,
                        "min_bars": 70},
    ),
    StrategyMeta(
        key="donchian-channel",
        name="唐奇安通道突破",
        description="趋势突破：收盘上穿前N日最高价（上轨）买入；跌破前M日最低价（下轨）卖出（海龟交易法则内核）",
        timeframe="1d", kind="indicator",
        default_params={"entry_period": 20, "exit_period": 10, "min_bars": 25},
    ),
    StrategyMeta(
        key="keltner-channel",
        name="肯特纳通道",
        description="波动率通道突破：收盘上穿 EMA±mult×ATR 上轨买入；下穿下轨卖出",
        timeframe="1d", kind="indicator",
        default_params={"kc_period": 20, "kc_multiplier": 1.5, "min_bars": 25},
    ),
    StrategyMeta(
        key="kdj",
        name="KDJ 随机指标",
        description="摆动反转：低位K上穿D买入，高位K下穿D卖出",
        timeframe="1d", kind="indicator",
        default_params={"kdj_period": 9, "kdj_d": 3, "oversold": 20, "overbought": 80,
                        "min_bars": 20},
    ),
    StrategyMeta(
        key="cci",
        name="CCI 顺势指标",
        description="摆动/趋势：CCI上穿+100买入，下穿-100卖出",
        timeframe="1d", kind="indicator",
        default_params={"cci_period": 14, "overbought": 100.0, "oversold": -100.0,
                        "min_bars": 20},
    ),
    StrategyMeta(
        key="williams-r",
        name="威廉指标 %R",
        description="摆动反转：%R上穿超卖线(-80)买入，下穿超买线(-20)卖出",
        timeframe="1d", kind="indicator",
        default_params={"wr_period": 14, "oversold": -80.0, "overbought": -20.0,
                        "min_bars": 20},
    ),
    StrategyMeta(
        key="opening-range",
        name="开盘区间突破",
        description="日内突破：开盘后前N分钟高低点为区间，上破高点买入、下破低点卖出（HANS123）",
        timeframe="1m", kind="indicator",
        default_params={"or_minutes": 30, "min_bars": 35},
    ),
    StrategyMeta(
        key="dual-thrust",
        name="双重推力",
        description="日内突破：Range=前日高低幅，开盘价±k×Range 上破买入、下破卖出",
        timeframe="1m", kind="indicator",
        default_params={"k1": 0.5, "k2": 0.5, "min_bars": 35},
    ),
    StrategyMeta(
        key="vwap-breakout",
        name="VWAP 突破",
        description="日内趋势突破：价格上穿日内累计VWAP买入，下穿VWAP卖出",
        timeframe="1m", kind="indicator",
        default_params={"min_bars": 35},
    ),
    StrategyMeta(
        key="vwap-reversion",
        name="VWAP 均值回归",
        description="日内均值回归：价格偏离日内VWAP超阈值反向买入，回归VWAP卖出",
        timeframe="1m", kind="indicator",
        default_params={"dev_pct": 1.5, "min_bars": 30},
    ),
    StrategyMeta(
        key="intraday-momentum",
        name="日内动量",
        description="日内动量：近N分钟ROC上穿阈值买入，下穿负阈值卖出",
        timeframe="1m", kind="indicator",
        default_params={"mom_period": 15, "threshold": 0.3, "min_bars": 30},
    ),
]

# ADX 环境门控参数（ABaseStrategy 统一提供）：默认 "none" 不过滤，不改变现有
# 回测行为；趋势策略（ma-crossover/macd-cross/momentum）可配 "trend" 仅
# ADX>=25 开仓，均值回归策略（rsi-14/boll-band/bias）可配 "range" 仅 ADX<=20 开仓。
for _m in _BUILTIN_METAS:
    _m.default_params.setdefault("adx_env", "none")

_BUILTIN_META_MAP: dict[str, StrategyMeta] = {m.key: m for m in _BUILTIN_METAS}
_BUILTIN_KEYS: set = set(_BUILTIN_META_MAP.keys())
"""内置策略 key 集合，用于区分内置/用户策略"""

_BUILTIN_MODULE_MAP: dict[str, str] = {
    "macd-box": "client.domain.strategies.macd_box",
    "macd-box-v2": "client.domain.strategies.macd_box_v2",
    "intraday-t": "client.domain.strategies.intraday_t",
    "ma-crossover": "client.domain.strategies.ma_crossover",
    "macd-cross": "client.domain.strategies.macd_cross",
    "macd-divergence": "client.domain.strategies.macd_divergence",
    "rsi-14": "client.domain.strategies.rsi14",
    "boll-band": "client.domain.strategies.boll_band",
    "bias": "client.domain.strategies.bias",
    "momentum": "client.domain.strategies.momentum",
    "nine-turn": "client.domain.strategies.nine_turn",
    "golden-pit": "client.domain.strategies.golden_pit",
    "shadow-lure": "client.domain.strategies.shadow_lure",
    # spec 66 新增（经典指标 + 日内突破）
    "donchian-channel": "client.domain.strategies.donchian_channel",
    "keltner-channel": "client.domain.strategies.keltner_channel",
    "kdj": "client.domain.strategies.kdj",
    "cci": "client.domain.strategies.cci",
    "williams-r": "client.domain.strategies.williams_r",
    "opening-range": "client.domain.strategies.opening_range",
    "dual-thrust": "client.domain.strategies.dual_thrust",
    "vwap-breakout": "client.domain.strategies.vwap_breakout",
    "vwap-reversion": "client.domain.strategies.vwap_reversion",
    "intraday-momentum": "client.domain.strategies.intraday_momentum",
    # spec 79 新增（策略移植批次一，源自 abu）
    "adaptive-ma-cross": "client.domain.strategies.adaptive_ma_cross",
    "weekday-effect": "client.domain.strategies.weekday_effect",
    "trend-dip": "client.domain.strategies.trend_dip",
    "golden-split": "client.domain.strategies.golden_split",
}
"""内置策略 key → 模块导入路径映射"""


class StrategyLoader:
    """策略加载器 -- 管理内置 bt.Strategy 类策略"""

    def __init__(self) -> None:
        self._classes: dict[str, type] = {}       # key -> bt.Strategy 类
        self._metas: dict[str, StrategyMeta] = {}  # key -> meta

    # ── 内置策略注册 ──

    def register_builtin(self) -> list[StrategyMeta]:
        """注册内置策略（从 domain.strategies 加载 bt.Strategy 类）"""
        for key, mod_path in _BUILTIN_MODULE_MAP.items():
            if key in self._classes:
                continue
            mod: ModuleType = importlib.import_module(mod_path)

            strategy_cls = getattr(mod, "Strategy", None)

            if strategy_cls is None:
                continue
            self._classes[key] = strategy_cls
            self._metas[key] = _BUILTIN_META_MAP[key]

        return list(self._metas.values())

    # ── 查询接口 ──

    def get_strategy(self, key: str) -> Optional[type]:
        """获取策略的 bt.Strategy 类（Backtrader 原生形态，02-04 spec）"""
        return self._classes.get(key)

    def get_meta(self, key: str) -> Optional[StrategyMeta]:
        """获取策略元数据"""
        return self._metas.get(key)

    def list_strategies(self) -> list[StrategyMeta]:
        """列出所有已注册策略"""
        return list(self._metas.values())

    def is_builtin(self, key: str) -> bool:
        """判断是否为内置策略"""
        return key in _BUILTIN_KEYS and key in self._classes


# ── 全局单例 ──
_loader: Optional[StrategyLoader] = None
_loader_lock = Lock()


def get_strategy_loader() -> StrategyLoader:
    """获取已完成内置策略注册的全局加载器。"""
    global _loader
    if _loader is not None:
        return _loader
    with _loader_lock:
        if _loader is None:
            ready = StrategyLoader()
            ready.register_builtin()
            _loader = ready
        return _loader
