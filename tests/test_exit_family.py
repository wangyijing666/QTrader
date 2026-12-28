"""71-SPEC 通用止盈止损族测试

覆盖 ABaseStrategy 五类通用出场参数：stop_loss_atr_n（N倍ATR止损）/
pre_atr_stop_n（单日暴跌止损）/ close_atr_stop_n（利润回撤止盈）/
sell_nday（N日到期）/ sell_break_n（N日跌破）。
- 真实下单模式：BacktraderEngine 回测断言 sell 信号的 reason 与 trades；
- signal_only 模式：断言 latest_signal 被出场族记录；
- 默认全关：不改变既有行为（无出场信号，期末平仓）；
- 同 bar 多规则：按"止损 > 暴跌 > 回撤止盈 > 跌破 > 到期"只执行最高优先级；
- 与 exit_levels 分级出场串联：分级出场先执行。
合成 K 线不依赖真实 QMT（同 test_strategy_adx_gate 模式）。
"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest

pytestmark = pytest.mark.unit

from client.domain.strategies.base import ABaseStrategy


def _make_kline(prices: list[float], code: str = "600519.SH") -> dict:
    n = len(prices)
    base = datetime(2026, 1, 1)
    dates = [(base + timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]
    return {
        "code": code, "period": "1d", "name": "贵州茅台", "dates": dates,
        "close": [float(p) for p in prices],
        "open": [float(p) * 0.99 for p in prices],
        "high": [float(p) * 1.02 for p in prices],
        "low": [float(p) * 0.98 for p in prices],
        "volume": [10000.0] * n, "amount": [1000000.0] * n,
    }


class _BuyOnce(ABaseStrategy):
    """warmup 后买入一次，此后不发任何信号——出场完全由通用出场族驱动

    （signal_only 下无持仓语义，必须用标志位防止每 bar 重发 buy 覆盖
    latest_signal 里的出场 sell 信号）
    """

    warmup = 30

    def _next_logic(self):
        if getattr(self, "_bought_once", False):
            return
        if len(self) < self.warmup:
            return
        self._signal("buy", "测试买入")
        self._bought_once = True


def _run(prices: list[float], **params) -> dict:
    from client.services.backtrader_engine import BacktraderEngine
    result = BacktraderEngine().run(
        "test", "600519.SH", count=len(prices), cash=100000.0,
        kline=_make_kline(prices), strategy_cls=_BuyOnce,
        meta=MagicMock(default_params={}, timeframe="1d"), params=params,
    )
    assert "error" not in result, f"回测报错: {result.get('error')}"
    return result


def _rise(n: int, lo: float = 70.0, hi: float = 100.0) -> list[float]:
    """温和上涨序列（建立 ATR 与入场点）"""
    return list(np.linspace(lo, hi, n))


# ── 1. N倍ATR止损 ──

class TestStopLossAtr:
    def test_stop_loss_fires_on_crash(self):
        """入场后崩盘跌破 N×ATR 止损线 → ATR止损信号"""
        prices = _rise(30) + list(np.linspace(100, 60, 20))  # 温和涨→崩盘
        result = _run(prices, stop_loss_atr_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert any(r.startswith("ATR止损") for r in reasons), reasons

    def test_stop_loss_silent_when_price_holds(self):
        """价格未跌破止损线 → 无 ATR止损信号"""
        prices = _rise(30) + [100.0] * 20  # 持平
        result = _run(prices, stop_loss_atr_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert not any(r.startswith("ATR止损") for r in reasons), reasons

    def test_stop_loss_higher_n_survives_mild_pullback(self):
        """N 越大止损线越深：温和回撤触发小 N、不触发大 N"""
        prices = _rise(30) + list(np.linspace(100, 88, 10)) + [88.0] * 10
        small_n = any(s["signal"] == "sell" and s["reason"].startswith("ATR止损")
                      for s in _run(prices, stop_loss_atr_n=1.0)["signals"])
        big_n = any(s["signal"] == "sell" and s["reason"].startswith("ATR止损")
                    for s in _run(prices, stop_loss_atr_n=5.0)["signals"])
        assert small_n and not big_n


# ── 2. 单日暴跌止损 ──

class TestPreAtrStop:
    def test_crash_day_fires(self):
        """横盘建 ATR 后单日暴跌 → 单日暴跌止损"""
        prices = _rise(30) + [100.0] * 10 + [65.0] * 9  # 100→65 单日跳空
        result = _run(prices, pre_atr_stop_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert any(r.startswith("单日暴跌止损") for r in reasons), reasons

    def test_mild_drop_not_fired(self):
        """温和下跌（跌幅 < N×ATR）不触发"""
        prices = _rise(30) + list(np.linspace(100, 92, 15))
        result = _run(prices, pre_atr_stop_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert not any(r.startswith("单日暴跌止损") for r in reasons), reasons


# ── 3. 利润回撤止盈 ──

class TestCloseAtrStop:
    def test_pullback_from_peak_fires(self):
        """冲高 130 后回撤到 118（仍盈利）→ 利润回撤止盈"""
        prices = _rise(30) + list(np.linspace(100, 130, 15)) + list(np.linspace(130, 118, 10))
        result = _run(prices, close_atr_stop_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert any(r.startswith("利润回撤止盈") for r in reasons), reasons

    def test_no_lock_in_loss(self):
        """跌破入场价的回撤（浮亏）不触发回撤止盈（只锁盈不锁亏）"""
        # 冲高幅度小（峰值≈入场价），回撤后价格低于入场价 → 不触发
        prices = _rise(30) + list(np.linspace(100, 104, 10)) + list(np.linspace(104, 70, 15))
        result = _run(prices, close_atr_stop_n=2.0)
        reasons = [s["reason"] for s in result["signals"]]
        assert not any(r.startswith("利润回撤止盈") for r in reasons), reasons


# ── 4. N日到期 ──

class TestSellNday:
    def test_fires_after_n_trading_days(self):
        """横盘持有满 N 个交易日 → 到期平仓"""
        prices = _rise(30) + [100.0] * 25
        result = _run(prices, sell_nday=5)
        reasons = [s["reason"] for s in result["signals"]]
        assert any("到期平仓" in r for r in reasons), reasons

    def test_not_fired_before_n_days(self):
        """样本只有 3 天（< N=5）→ 不触发到期"""
        prices = _rise(30) + [100.0] * 3
        result = _run(prices, sell_nday=5)
        reasons = [s["reason"] for s in result["signals"]]
        assert not any("到期平仓" in r for r in reasons), reasons


# ── 5. N日跌破出场 ──

class TestSellBreak:
    def test_step_down_fires(self):
        """跳下台阶（收盘 < 前5日最低）→ 跌破离场"""
        prices = _rise(30) + [100.0] * 10 + [90.0] * 15
        result = _run(prices, sell_break_n=5)
        reasons = [s["reason"] for s in result["signals"]]
        assert any(r.startswith("收盘跌破前5日最低价") for r in reasons), reasons

    def test_period_larger_than_data_skipped(self):
        """N 大于数据总长（have < N+1 恒成立）→ 静默跳过：不越界、不误触发、无前视"""
        prices = _rise(30) + [100.0] * 5  # 共 35 根 < N=200
        result = _run(prices, sell_break_n=200)
        assert "error" not in result, result.get("error")
        assert not any("跌破前" in s["reason"] for s in result["signals"])


# ── 6. 优先级 / 串联 / 默认行为 ──

class TestPriorityAndDefaults:
    def test_stop_loss_wins_same_bar(self):
        """同 bar 同时满足止损/暴跌/跌破 → 只执行最高优先级 ATR止损"""
        prices = _rise(30) + [100.0] * 10 + [55.0] * 10  # 单日崩盘同时满足三条
        result = _run(prices, stop_loss_atr_n=2.0, pre_atr_stop_n=2.0, sell_break_n=5)
        exit_sigs = [s for s in result["signals"] if s["signal"] == "sell"]
        assert exit_sigs, "应有出场信号"
        assert exit_sigs[0]["reason"].startswith("ATR止损"), exit_sigs[0]["reason"]
        assert sum(1 for s in exit_sigs if s["reason"].startswith("ATR止损")) == 1

    def test_exit_levels_run_before_family(self):
        """与分级出场串联：同 bar 双触发时分级出场先执行（部分平仓 50%）、
        出场族后执行（剩余仓位 ATR止损）——信号顺序即执行顺序"""
        prices = _rise(30) + [100.0] * 10 + [60.0] * 5  # 单日崩盘同 bar 满足两者
        result = _run(prices, exit_levels=[(5, 0.5)], stop_loss_atr_n=2.0)
        exit_reasons = [s["reason"] for s in result["signals"] if s["signal"] == "sell"]
        assert exit_reasons, "应有出场信号"
        assert "分级出场" in exit_reasons[0], exit_reasons
        assert any(r.startswith("ATR止损") for r in exit_reasons), exit_reasons
        assert exit_reasons.index(next(r for r in exit_reasons if "分级出场" in r)) \
            < exit_reasons.index(next(r for r in exit_reasons if r.startswith("ATR止损")))

    def test_default_off_no_change(self):
        """默认全关：崩盘也不产生出场族信号（仅期末平仓）"""
        prices = _rise(30) + [100.0] * 10 + list(np.linspace(100, 60, 20))
        result = _run(prices)
        assert not any(s["signal"] == "sell" for s in result["signals"])
        assert result["trades"] and "期末平仓" in result["trades"][-1]["reason"]


# ── 7. signal_only 模式 ──

class TestSignalOnly:
    def _run_signal_only(self, prices: list[float], **params):
        from client.services.backtrader_engine import BacktraderEngine
        return BacktraderEngine().run(
            "test", "600519.SH", count=len(prices),
            kline=_make_kline(prices), strategy_cls=_BuyOnce,
            meta=MagicMock(default_params={}, timeframe="1d"),
            params=params, signal_only=True,
        )

    def test_signal_only_records_crash_sell(self):
        """signal_only：暴跌日记录 sell 信号（不下单）"""
        prices = _rise(30) + [100.0] * 5 + [65.0]
        result = self._run_signal_only(prices, pre_atr_stop_n=2.0)
        assert result["latest_signal"]["signal"] == "sell"
        assert result["latest_signal"]["reason"].startswith("单日暴跌止损")

    def test_signal_only_break_dip(self):
        """signal_only：跌破前 N 日最低记录 sell 信号"""
        prices = _rise(30) + [100.0] * 10 + [90.0]
        result = self._run_signal_only(prices, sell_break_n=5)
        assert result["latest_signal"]["signal"] == "sell"
        assert "跌破前5日最低价" in result["latest_signal"]["reason"]

    def test_signal_only_no_entry_dependent_rules(self):
        """signal_only：依赖入场价的规则（ATR止损/回撤止盈/到期）不评估（无入场语义）"""
        prices = _rise(30) + list(np.linspace(100, 60, 20))
        result = self._run_signal_only(prices, stop_loss_atr_n=2.0, sell_nday=5,
                                       close_atr_stop_n=2.0)
        assert result["latest_signal"] is None or result["latest_signal"]["signal"] == "buy"
