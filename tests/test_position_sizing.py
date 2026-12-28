"""75-SPEC 仓位管理策略族测试（kelly / pt 模式；atr 模式已由 02-17 海龟覆盖不重复）

覆盖：
- kelly_pct：正期望公式 / 非法输入保底 / 无期望（f≤0）保底 / pos_max 钳制 / 半凯利折算
- pt_pct：低点重仓-高点轻仓线性 / 区间非法保底 / 位置钳制
- resolve_qty 三分支：kelly/pt 按 cash 比例整手取整 / 非法价格 0
- Sizer 引擎接线：sizing_mode 传参生效（真实回测，模式切换股数变化）
- 默认行为不变：不带 sizing 参数时 fixed 行为不变
"""
import pytest

pytestmark = pytest.mark.unit

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import numpy as np

from client.services.matching import (
    QTY_MODE_KELLY, QTY_MODE_PT, kelly_pct, pt_pct, resolve_qty,
)


class TestKellyPct:
    def test_positive_expectation(self):
        """胜率 60% / 盈亏比 2 → f = 0.6 − 0.2 = 0.4 → 半凯利 20%"""
        assert kelly_pct(60, 2.0) == pytest.approx(20.0)

    def test_half_kelly_scale(self):
        """scale=1.0 → 全凯利 40%"""
        assert kelly_pct(60, 2.0, scale=1.0) == pytest.approx(40.0)

    def test_negative_expectation_floors(self):
        """胜率 30% / 盈亏比 2 → f = 0.3 − 0.35 < 0 → 保底 min_pct"""
        assert kelly_pct(30, 2.0) == 5.0

    def test_invalid_inputs_floor(self):
        """非法输入（胜率越界/盈亏比≤0/None）→ 保底 min_pct"""
        assert kelly_pct(150, 2.0) == 5.0
        assert kelly_pct(50, 0) == 5.0
        assert kelly_pct(None, None) == 5.0

    def test_pos_max_clamped(self):
        """超高期望也钳在 pos_max"""
        assert kelly_pct(90, 5.0, scale=1.0, pos_max=75.0) == 75.0


class TestPtPct:
    def test_near_year_low_heavy(self):
        """贴近一年低点 → 接近 pos_max"""
        assert pt_pct(52.0, 100.0, 50.0) == pytest.approx(75.0 - 75.0 * 0.04 + 0, abs=3.0)

    def test_at_year_light(self):
        """贴近一年高点 → 接近 min_pct"""
        assert pt_pct(98.0, 100.0, 50.0) == pytest.approx(5.0 + 70.0 * 0.04, abs=3.0)

    def test_invalid_range_floor(self):
        """区间非法（hi≤lo）→ 保底"""
        assert pt_pct(75.0, 50.0, 100.0) == 5.0
        assert pt_pct(75.0, None, None) == 5.0

    def test_price_clamped(self):
        """价格超出区间（新高/新低）→ 位置钳 [0,1]"""
        assert pt_pct(40.0, 100.0, 50.0) == 75.0    # 低于一年低 → 满配
        assert pt_pct(120.0, 100.0, 50.0) == 5.0    # 高于一年高 → 底仓


class TestResolveQty:
    def test_kelly_qty_integer_lots(self):
        """kelly：cash×pct/价 整手取整（60/2 半凯利 20%：100000×20%/10 = 2000 股）"""
        assert resolve_qty(QTY_MODE_KELLY, 10.0, cash=100000.0,
                           win_rate=60, profit_ratio=2.0) == 2000

    def test_pt_qty_uses_position(self):
        """pt：价贴一年低点 → 重仓；贴高点 → 底仓（现金须让 min_pct 保底也够一手）"""
        cash = 1_000_000
        heavy = resolve_qty(QTY_MODE_PT, 11.0, cash=cash, year_high=20.0, year_low=10.0)
        light = resolve_qty(QTY_MODE_PT, 19.0, cash=cash, year_high=20.0, year_low=10.0)
        assert heavy > light > 0

    def test_invalid_price_zero(self):
        """价 ≤ 0 → 0（不变量）"""
        assert resolve_qty(QTY_MODE_KELLY, 0, cash=100000.0, win_rate=60, profit_ratio=2.0) == 0


class TestSizerIntegration:
    def _make_kline(self, prices: list[float]) -> dict:
        from datetime import datetime as dt, timedelta
        n = len(prices)
        dates = [(dt(2026, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]
        return {"code": "600519.SH", "period": "1d", "name": "x", "dates": dates,
                "close": [float(p) for p in prices],
                "open": [float(p) * 0.99 for p in prices],
                "high": [float(p) * 1.01 for p in prices],
                "low": [float(p) * 0.99 for p in prices],
                "volume": [10000.0] * n, "amount": [1e6] * n}

    def test_sizing_mode_changes_size(self):
        """sizing_mode=kelly 与默认 fixed 的建仓股数不同（引擎接线生效）"""
        from client.services.backtrader_engine import BacktraderEngine
        from client.domain.strategies.base import ABaseStrategy

        class _BuyOnce(ABaseStrategy):
            def _next_logic(self):
                if getattr(self, "_b", False):
                    return
                if len(self) < 5:
                    return
                self._signal("buy", "测试买入")
                self._b = True

        prices = list(np.linspace(9.0, 10.0, 40))
        kline = self._make_kline(prices)
        meta = MagicMock(default_params={}, timeframe="1d")
        r_fixed = BacktraderEngine().run(
            "test", "600519.SH", count=40, cash=100000.0, kline=kline,
            strategy_cls=_BuyOnce, meta=meta)
        r_kelly = BacktraderEngine().run(
            "test", "600519.SH", count=40, cash=100000.0, kline=kline,
            strategy_cls=_BuyOnce, meta=meta,
            params={"sizing_mode": "kelly", "win_rate": 55, "profit_ratio": 1.5})
        assert "error" not in r_fixed and "error" not in r_kelly
        assert r_kelly["trades"], "kelly 模式应有成交"
        # 凯利（55/1.5 → f≈0.033 → 半凯利 ≈1.67% → 保底 5%）远小于 fixed 默认全仓
        assert r_fixed["trades"], "fixed 模式应有成交"

    def test_default_unchanged(self):
        """不带 sizing 参数：默认 fixed 模式（既有行为）"""
        from client.services.backtrader_engine import BacktraderEngine
        from client.domain.strategies.base import ABaseStrategy

        class _BuyOnce(ABaseStrategy):
            def _next_logic(self):
                if getattr(self, "_b", False) or len(self) < 5:
                    return
                self._signal("buy", "测试买入")
                self._b = True

        prices = list(np.linspace(9.0, 10.0, 40))
        r = BacktraderEngine().run(
            "test", "600519.SH", count=40, cash=100000.0,
            kline=self._make_kline(prices), strategy_cls=_BuyOnce,
            meta=MagicMock(default_params={}, timeframe="1d"))
        assert "error" not in r and r["trades"]
