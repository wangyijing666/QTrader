"""下单参数校验与规范化单测（六轮 P0-3）

覆盖 `client/services/order_validation.py` 的静态校验与尽力而为的资金/持仓校验。
背景：`place_order` 的描述曾承诺「6 位自动识别」与「100 股整数倍」，实现中
两者都不存在，且无金额上限与资金校验。
"""
import pytest

pytestmark = pytest.mark.unit

from client.services.order_validation import (
    LOT_SIZE,
    check_order_feasibility,
    validate_order,
)


# ════════════════════════════════════════════════════════════
# 静态校验 / 规范化
# ════════════════════════════════════════════════════════════

class TestValidateOrderCode:
    """股票代码：6 位自动补后缀（描述承诺的行为）"""

    @pytest.mark.parametrize("raw,expected", [
        ("600519", "600519.SH"),
        ("000001", "000001.SZ"),
        ("300750", "300750.SZ"),
        ("688111", "688111.SH"),
        ("830799", "830799.BJ"),   # 北交所
        ("920819", "920819.BJ"),   # 北交所新号段
        ("600519.SH", "600519.SH"),
        ("600519.sh", "600519.SH"),  # 后缀大写化
        ("  600519  ", "600519.SH"),  # 前后空白
    ])
    def test_normalize(self, raw, expected):
        v = validate_order(raw, "buy", 100)
        assert v["ok"] is True, v
        assert v["stock_code"] == expected

    def test_invalid_code_rejected(self):
        v = validate_order("茅台", "buy", 100)
        assert v["ok"] is False
        assert "无法识别股票代码" in v["error"]

    def test_missing_code_rejected(self):
        assert validate_order("", "buy", 100)["ok"] is False
        assert validate_order(None, "buy", 100)["ok"] is False


class TestValidateOrderQty:
    """数量：整数 + 100 股整数倍 + 上限"""

    def test_non_integer_rejected(self):
        v = validate_order("600519.SH", "buy", "一百")
        assert v["ok"] is False
        assert "整数" in v["error"]

    @pytest.mark.parametrize("qty", [0, -100])
    def test_non_positive_rejected(self, qty):
        v = validate_order("600519.SH", "buy", qty)
        assert v["ok"] is False
        assert "大于 0" in v["error"]

    @pytest.mark.parametrize("qty", [150, 1, 99, 1234])
    def test_not_lot_multiple_rejected(self, qty):
        """非 100 整数倍必须被拒（描述承诺但此前未实现）"""
        v = validate_order("600519.SH", "buy", qty)
        assert v["ok"] is False
        assert str(LOT_SIZE) in v["error"]

    def test_lot_multiple_accepted(self):
        assert validate_order("600519.SH", "buy", 100)["ok"] is True
        assert validate_order("600519.SH", "buy", 500)["ok"] is True


class TestValidateOrderSideAndPrice:
    def test_side_case_insensitive(self):
        v = validate_order("600519.SH", "BUY", 100)
        assert v["ok"] is True
        assert v["side"] == "buy"

    def test_invalid_side_rejected(self):
        assert validate_order("600519.SH", "hold", 100)["ok"] is False
        assert validate_order("600519.SH", "", 100)["ok"] is False

    def test_string_price_accepted(self):
        """字符串价格应被正常转换（旧实现先比较后转换 → 误报"必须为数字"）"""
        v = validate_order("600519.SH", "buy", 100, "1500.5")
        assert v["ok"] is True
        assert v["price"] == 1500.5

    def test_zero_price_means_market(self):
        v = validate_order("600519.SH", "buy", 100, 0)
        assert v["ok"] is True
        assert v["price"] == 0.0

    def test_negative_price_rejected(self):
        assert validate_order("600519.SH", "buy", 100, -1)["ok"] is False

    def test_absurd_price_rejected(self):
        assert validate_order("600519.SH", "buy", 100, 999_999)["ok"] is False


class TestOrderLimits:
    """单笔数量/金额上限"""

    def test_qty_over_max_rejected(self):
        v = validate_order("600519.SH", "buy", 10_000_000)
        assert v["ok"] is False
        assert "上限" in v["error"]

    def test_amount_over_max_rejected(self):
        # 1000 元/股 × 100000 股 = 1 亿 → 超默认上限
        v = validate_order("600519.SH", "buy", 100_000, 1000.0)
        assert v["ok"] is False
        assert "金额" in v["error"]

    def test_within_limits_accepted(self):
        assert validate_order("600519.SH", "buy", 100, 10.0)["ok"] is True


# ════════════════════════════════════════════════════════════
# 资金 / 持仓校验（尽力而为）
# ════════════════════════════════════════════════════════════

class _FakeSource:
    """可控的伪数据源"""

    def __init__(self, cash=None, positions=None, quote=None, raise_on=None):
        self._cash = cash
        self._positions = positions or []
        self._quote = quote or {}
        self._raise_on = raise_on or ()

    def get_account_info(self):
        if "account" in self._raise_on:
            raise RuntimeError("bridge down")
        if self._cash is None:
            return None
        return {"total_asset": self._cash, "cash": self._cash}

    def get_positions(self):
        if "positions" in self._raise_on:
            raise RuntimeError("bridge down")
        return self._positions

    def get_realtime_quote(self, code):
        if "quote" in self._raise_on:
            raise RuntimeError("bridge down")
        return self._quote


class TestFeasibility:
    def test_buy_insufficient_cash_blocked(self):
        src = _FakeSource(cash=1000.0)
        r = check_order_feasibility(src, "600519.SH", "buy", 100, 50.0)  # 需 5000
        assert r["ok"] is False
        assert "可用资金不足" in r["error"]

    def test_buy_sufficient_cash_allowed(self):
        src = _FakeSource(cash=100000.0)
        r = check_order_feasibility(src, "600519.SH", "buy", 100, 50.0)
        assert r["ok"] is True

    def test_buy_market_order_uses_quote(self):
        src = _FakeSource(cash=1000.0, quote={"last_price": 50.0})
        r = check_order_feasibility(src, "600519.SH", "buy", 100, 0.0)
        assert r["ok"] is False

    def test_sell_insufficient_position_blocked(self):
        src = _FakeSource(positions=[{"stock_code": "600519.SH", "can_use_volume": 100}])
        r = check_order_feasibility(src, "600519.SH", "sell", 200, 0.0)
        assert r["ok"] is False
        assert "可卖数量不足" in r["error"]

    def test_sell_not_held_blocked(self):
        src = _FakeSource(positions=[{"stock_code": "000001.SZ", "can_use_volume": 500}])
        r = check_order_feasibility(src, "600519.SH", "sell", 100, 0.0)
        assert r["ok"] is False
        assert "未持有" in r["error"]

    def test_sell_within_position_allowed(self):
        src = _FakeSource(positions=[{"stock_code": "600519.SH", "can_use_volume": 500}])
        r = check_order_feasibility(src, "600519.SH", "sell", 500, 0.0)
        assert r["ok"] is True

    def test_none_source_fails_open(self):
        """数据源未就绪时不拦截（由券商侧最终裁决）"""
        assert check_order_feasibility(None, "600519.SH", "buy", 100, 50.0)["ok"] is True

    def test_source_exception_fails_open(self):
        src = _FakeSource(raise_on=("account",))
        assert check_order_feasibility(src, "600519.SH", "buy", 100, 50.0)["ok"] is True

    def test_missing_account_info_fails_open(self):
        src = _FakeSource(cash=None)
        assert check_order_feasibility(src, "600519.SH", "buy", 100, 50.0)["ok"] is True
