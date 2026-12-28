"""
测试策略领域模型
"""
import pytest

pytestmark = pytest.mark.integration
from client.domain.models import (
    Signal, SignalSide, Stage, TriggerType, Route, RouteMode,
    StrategyMeta, PendingOrder, OrderStatus,
)


class TestSignal:
    def test_buy_signal_is_valid(self):
        s = Signal(side=SignalSide.BUY, stock_code="600519.SH", price=100)
        assert s.is_valid() is True
        assert s.side.value == "buy"

    def test_hold_signal_is_invalid(self):
        s = Signal(side=SignalSide.HOLD, stock_code="600519.SH", price=100)
        assert s.is_valid() is False

    def test_signal_zero_price_is_invalid(self):
        s = Signal(side=SignalSide.BUY, stock_code="600519.SH", price=0)
        assert s.is_valid() is False

    def test_signal_has_timestamp(self):
        s = Signal(side=SignalSide.SELL, stock_code="000001.SZ", price=10)
        assert s.timestamp is not None
        assert len(s.timestamp) > 10  # ISO 格式

    def test_sell_signal_with_qty(self):
        s = Signal(side=SignalSide.SELL, stock_code="600519.SH", price=100,
                   qty=200, reason="MACD 死叉")
        assert s.qty == 200
        assert s.reason == "MACD 死叉"


class TestStage:
    def test_price_below_stage(self):
        st = Stage(id="entry_1", trigger=TriggerType.PRICE_BELOW,
                   value=250.0, action="buy", qty_pct=0.5)
        assert st.id == "entry_1"
        assert st.trigger == TriggerType.PRICE_BELOW
        assert st.action == "buy"

    def test_stop_loss_stage(self):
        st = Stage(id="sl_hard", trigger=TriggerType.LOSS_PCT_OF_COST,
                   value=0.08, action="sell_pct", qty_pct=1.0)
        assert st.trigger.value == "loss_pct_of_cost"

    def test_take_profit_stage(self):
        st = Stage(id="tp_1", trigger=TriggerType.GAIN_PCT_OF_COST,
                   value=0.15, action="sell_pct", qty_pct=0.5)
        assert st.qty_pct == 0.5


class TestRoute:
    def test_auto_mode_default(self):
        r = Route(stock_code="600519.SH")
        assert r.mode == RouteMode.ADVISE
        assert r.max_position_pct == 0.15

    def test_auto_route(self):
        r = Route(stock_code="600519.SH", stock_name="贵州茅台",
                  strategy_key="macd-box", mode=RouteMode.AUTO)
        assert r.mode.value == "auto"

    def test_route_has_attached_at(self):
        r = Route(stock_code="600519.SH")
        assert r.attached_at is not None


class TestStrategyMeta:
    def test_default_values(self):
        m = StrategyMeta(key="macd-box", name="MACD 顶部削节箱体")
        assert m.timeframe == "1d"
        assert m.kind == "indicator"
        assert m.version == "v1"

    def test_kind_defaults(self):
        m = StrategyMeta(key="macd-box", name="MACD 顶部削节箱体",
                         kind="price_target", timeframe="1m")
        assert m.kind == "price_target"
        assert m.timeframe == "1m"


class TestPendingOrder:
    def test_default_status(self):
        o = PendingOrder(target_kind="live", strategy_key="macd-box",
                         stock_code="600519.SH", side="buy")
        assert o.status == OrderStatus.PENDING
        assert o.status.value == "pending"

    def test_order_with_qty(self):
        o = PendingOrder(target_kind="live", strategy_key="macd-box",
                         stock_code="600519.SH", side="buy",
                         qty=100, signal_price=100.0)
        assert o.qty == 100
        assert o.signal_price == 100.0
