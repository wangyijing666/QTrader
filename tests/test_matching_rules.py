"""统一撮合口径（matching）测试 — spec 65

覆盖：费用（佣金下限/过户费/印花税）、涨跌停（板块阈值）、停牌、T+1 可卖量、
数量策略（比例/固定金额）、取价策略（买一卖一/回退）。
"""
from types import SimpleNamespace

import pytest

from client.services.matching import (
    calc_fees, limit_prices, is_suspended, sellable_qty, resolve_qty, pick_price,
    QTY_MODE_PCT, QTY_MODE_AMOUNT,
)


# ── 费用 ──

def test_calc_fees_buy_big_amount():
    """大额买入：佣金 万2.8 + 过户费 1e-5"""
    # 100×1000=100000；佣金 max(28,5)=28；过户 100000×1e-5=1
    assert calc_fees(100.0, 1000, is_sell=False) == pytest.approx(29.0)


def test_calc_fees_buy_min_commission():
    """小额买入：佣金取最低 5 元 + 过户费"""
    # 10×1000=10000；佣金 max(2.8,5)=5；过户 0.1
    assert calc_fees(10.0, 1000, is_sell=False) == pytest.approx(5.1)


def test_calc_fees_sell_adds_stamp_tax():
    """卖出：佣金 + 过户费 + 印花税 千0.5"""
    assert calc_fees(10.0, 1000, is_sell=True) == pytest.approx(10.1)   # 5 + 0.1 + 5
    assert calc_fees(100.0, 1000, is_sell=True) == pytest.approx(79.0)  # 28 + 1 + 50


# ── 涨跌停 ──

def test_limit_prices_main_board():
    """主板 10%"""
    up, down = limit_prices(10.0, "600519.SH")
    assert (up, down) == (11.0, 9.0)


def test_limit_prices_gem_star():
    """创业板/科创板 20%"""
    assert limit_prices(10.0, "300750.SZ") == (12.0, 8.0)
    assert limit_prices(10.0, "688981.SH") == (12.0, 8.0)


def test_limit_prices_bse():
    """北交所 30%"""
    assert limit_prices(10.0, "830799.BJ") == (13.0, 7.0)


@pytest.mark.parametrize(("code", "price", "expected"), [
    ("600519.SH", 1.15, (1.27, 1.04)),
    ("920001.BJ", 9.95, (12.94, 6.97)),
    ("000001.SZ", 0.04, (0.05, 0.03)),
    ("600519.SH", 0.01, (0.02, 0.01)),
])
def test_limit_price_half_cent_consistent(code: str, price: float, expected: tuple[float, float]) -> None:
    """撮合、回测、行情聚合及行情服务在半分钱边界遵循同一四舍五入口径。"""
    from client.services import market_aggregate
    from client.services.backtrader import broker
    from client.services.market_service import MarketService

    prices = (limit_prices(price, code), broker.limit_prices(SimpleNamespace(close=[price], _name=code)),
              MarketService._get_limit_prices(code, price), market_aggregate.limit_prices(code, price))

    assert prices == (expected,) * 4


def test_bse_code_consistent_at_mount_and_board_lookup() -> None:
    """92 代码应与同样采用 30% 限制的旧北交所代码一致。"""
    from client.services.market_service import MarketService
    from client.services.sim_engine import _normalize_code

    normalized = _normalize_code("920001")

    assert normalized == "920001.BJ"
    assert MarketService._get_board_type(normalized) == "北交所"


@pytest.mark.parametrize(("direction", "prices", "count"), [
    ("up", [10.0, 10.85, 11.94], 1),
    ("down", [10.0, 9.15, 8.24], 1),
    ("up", [10.0, 11.5], 0),
    ("down", [10.0, 0.0], 0),
    ("down", [10.0, 9.0, 8.1], 2),
])
def test_limit_streak_requires_the_actual_price(direction: str, prices: list[float], count: int) -> None:
    """大涨大跌、超过普通限制的特殊交易日与缺价不能按涨跌停计数。"""
    from client.services.market_aggregate import calc_consecutive

    actual = calc_consecutive({"code": "600000.SH", "close": prices}, direction)

    assert actual == count


def test_limit_lists_and_sentiment_exclude_prices_beyond_the_known_range() -> None:
    """同日盘口超过常规涨停价时，不能把无价格限制情形误报为封板或炸板。"""
    from client.services import market_aggregate as agg

    ticks = {
        "600001.SH": {"lastPrice": 11.5, "lastClose": 10, "high": 11.8},
        "600002.SH": {"lastPrice": 9.8, "lastClose": 10, "high": 12.0},
        "600003.SH": {"lastPrice": 11.0, "lastClose": 10, "high": 11.0},
    }

    up, down, blown = agg.build_limit_lists(list(ticks), ticks)
    records, up_count, down_count = agg.build_sentiment_records(list(ticks), ticks)

    assert [row["code"] for row in up] == ["600003.SH"]
    assert not down and not blown
    assert len(records) == 3 and (up_count, down_count) == (1, 0)


def test_quote_limits_override_regular_board_limits() -> None:
    """快照带有完整的上下限时按实测价格判断特殊交易状态。"""
    from client.services import market_aggregate as agg

    ticks = {
        "600001.SH": {"lastPrice": 10.5, "lastClose": 10, "up_stop": 10.5, "down_stop": 9.5},
        "600002.SH": {"lastPrice": 9.5, "lastClose": 10, "up_stop": 10.5, "down_stop": 9.5},
        "600003.SH": {"lastPrice": 11, "lastClose": 10, "high": 11.25},
    }

    up, down, blown = agg.build_limit_lists(list(ticks), ticks)
    _, up_count, down_count = agg.build_sentiment_records(list(ticks), ticks)

    assert [s["code"] for s in up] == ["600001.SH"]
    assert [s["code"] for s in down] == ["600002.SH"]
    assert not blown and (up_count, down_count) == (1, 1)


def test_down_streak_counts_current_quote_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """日线截止昨日或包含今天时，都要用同一份当天快照，并识别历史不足。"""
    from datetime import datetime
    from unittest.mock import Mock
    from client.services import market_aggregate as agg

    source = Mock()
    tick_time = int(datetime.fromisoformat("2026-11-25T10:00:00+08:00").timestamp() * 1000)
    codes = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    source.get_all_stock_codes.return_value = codes
    source.get_market_ticks.return_value = {
        code: {"lastPrice": 8.10, "lastClose": 9.0, "time": tick_time} for code in codes}
    source.get_stock_names.return_value = {}
    source.get_batch_kline.return_value = {
        codes[0]: {"dates": ["20261123", "20261124"], "close": [10, 9]},
        codes[1]: {"dates": ["20261123", "20261124", "20261125"], "close": [10, 9, 8.1]},
        codes[2]: {"dates": ["20261123", "20261124"], "close": [9, 9]},
    }
    monkeypatch.setattr(agg.MarketService, "_get_industry_map", lambda *args: {})

    result = agg.MarketAggregator(source).limit_up_down()

    assert result is not None
    down = result["limit_down"]
    assert [s["consecutive_count"] for s in down["stocks"]] == [2, 2, 1, 0]
    assert (down["first_board"], down["consecutive"], down["max_consecutive"]) == (1, 2, 2)


# ── 停牌 ──

def test_is_suspended():
    assert is_suspended(0) is True
    assert is_suspended(1000) is False
    assert is_suspended(None) is False   # 无法解析 → 视为未停牌


# ── T+1 ──

def test_sellable_qty():
    assert sellable_qty(1000, 0) == 1000      # 无当日买入 → 全可卖
    assert sellable_qty(1000, 1000) == 0      # 当日全买 → 不可卖
    assert sellable_qty(1500, 500) == 1000    # 有底仓 + 当日买 500


# ── 数量策略 ──

def test_resolve_qty_pct():
    assert resolve_qty(QTY_MODE_PCT, 10.0, cash=100000.0, qty_pct=10.0) == 1000
    # 目标 10000 元 / 价 10 → 1000 股
    assert resolve_qty(QTY_MODE_PCT, 10.0, cash=100000.0, qty_pct=100.0) == 10000


def test_resolve_qty_amount():
    """固定约 1 万元：10 元 → 1000 股；100 元 → 100 股；200 元 → 0（不足 1 手）"""
    assert resolve_qty(QTY_MODE_AMOUNT, 10.0, amount=10000.0) == 1000
    assert resolve_qty(QTY_MODE_AMOUNT, 100.0, amount=10000.0) == 100
    assert resolve_qty(QTY_MODE_AMOUNT, 200.0, amount=10000.0) == 0


def test_resolve_qty_guards():
    assert resolve_qty(QTY_MODE_AMOUNT, 0.0, amount=10000.0) == 0
    assert resolve_qty(QTY_MODE_PCT, -1.0, cash=1000.0, qty_pct=10.0) == 0


@pytest.mark.parametrize(("budget", "expected"), [(108.99, 0), (109.0, 100), (109.01, 100), (218.0, 200)])
def test_resolve_qty_decimal_lot_boundary(budget: float, expected: int) -> None:
    """恰好够一手时不能因为二进制浮点误差少买一手，差一分钱也不能多买。"""
    assert resolve_qty(QTY_MODE_AMOUNT, 1.09, amount=budget) == expected
    assert resolve_qty(QTY_MODE_PCT, 1.09, cash=budget * 10, qty_pct=10) == expected


# ── 取价 ──

def test_pick_price_orderbook():
    pm = {"buy": 10.1, "sell": 9.9, "last": 10.0}
    assert pick_price("buy", pm, 10.0) == pytest.approx(10.1)    # 买用卖一
    assert pick_price("sell", pm, 10.0) == pytest.approx(9.9)    # 卖用买一


def test_pick_price_fallback():
    assert pick_price("buy", {}, 10.0) == pytest.approx(10.0)
    assert pick_price("buy", {"buy": 0}, 10.0) == pytest.approx(10.0)
    assert pick_price("sell", None, 9.5) == pytest.approx(9.5)


# ── 口径一致（回测 vs 模拟盘，spec 65 核心验收）──

def test_backtest_and_sim_fee_consistent():
    """回测 AShareCommission 与模拟盘 SimLedger 对同一笔费用完全一致（单一真源）"""
    from client.services.backtrader.commission import AShareCommission
    from client.services.sim_ledger import calc_fees as sim_fees
    comm = AShareCommission()
    for price, qty in ((10.0, 1000), (100.0, 500), (5.0, 2000)):
        for is_sell in (False, True):
            size = -qty if is_sell else qty
            bt_fee = comm._getcommission(size, price, False)
            assert bt_fee == pytest.approx(calc_fees(price, qty, is_sell))
            assert bt_fee == pytest.approx(sim_fees(price, qty, is_sell))


def test_backtest_and_sim_limit_price_consistent():
    """涨跌停价口径一致（回测 limit_prices 与真源）"""
    from client.services.matching import limit_prices as src
    for code in ("600519.SH", "300750.SZ", "830799.BJ"):
        assert src(10.0, code) == limit_prices(10.0, code)


# ── 80-SPEC：价格合法化 / 订单复合键 ──

def test_round_to_tick_decimal_precision():
    """Decimal 量化规避浮点误差：经典浮点陷阱值取整正确"""
    from client.services.matching import round_to_tick
    assert round_to_tick(12.345) == 12.35          # round（二进制浮点下 12.345 实为 12.34499…）
    assert round_to_tick(12.345, direction="floor") == 12.34
    assert round_to_tick(12.345, direction="ceil") == 12.35
    assert round_to_tick(0.1 + 0.2) == 0.3         # 0.30000000000000004 → 0.3
    assert round_to_tick(150.0) == 150.0


def test_round_to_tick_guards():
    """非法输入（≤0/不可解析）返回 0.0"""
    from client.services.matching import round_to_tick
    assert round_to_tick(0) == 0.0
    assert round_to_tick(-5.0) == 0.0
    assert round_to_tick(None) == 0.0
    assert round_to_tick("abc") == 0.0


def test_order_key_namespaced():
    """订单复合键 "{gateway}.{orderid}"：多通道不冲突"""
    from client.services.matching import order_key
    assert order_key("qmt", "12345") == "qmt.12345"
    assert order_key("sim", "12345") == "sim.12345"
    assert order_key("qmt", "12345") != order_key("sim", "12345")


def test_stock_code_normalizer_two_semantics():
    """80-SPEC 评估结论回归：宽严两口径语义边界锁定——
    引擎宽松口径（指数也加后缀）与 data_source 严格口径（非法返回空）并存非重复"""
    from client.services.backtrader_engine import BacktraderEngine
    from client.services.data_source import normalize_stock_code
    # 股票代码：两口径一致
    assert BacktraderEngine._normalize_stock_code("600519") == "600519.SH"
    assert normalize_stock_code("600519") == "600519.SH"
    # 指数代码：宽松口径加后缀（回测可用），严格口径不加（非股票）
    assert BacktraderEngine._normalize_stock_code("399001") == "399001.SZ"
    assert normalize_stock_code("399001") == ""
    # 已带后缀：两者都原样返回
    assert BacktraderEngine._normalize_stock_code("600519.SH") == "600519.SH"
    assert normalize_stock_code("600519.SH") == "600519.SH"
