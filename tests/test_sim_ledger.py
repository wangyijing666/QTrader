"""SimLedger 撮合账本测试（spec 64）

覆盖：固定 1 万元买入（含 100 倍取整/高价股跳过）、加仓加权均价、手续费、
T+1 冻结与结算、卖出已实现盈亏、去重幂等、快照与净值落库。
"""
from datetime import date

import pytest

from client.services.local_db import get_db
from client.services.sim_ledger import BUY_AMOUNT, SimLedger, calc_fees


@pytest.fixture
def db():
    """每个测试前后清空模拟盘四表（隔离）"""
    d = get_db("live")
    tables = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav")
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")
    yield d
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")


@pytest.fixture
def ledger(db):
    return SimLedger(db=db)


# ── 手续费 ──

def test_calc_fees_buy_commission_floor():
    """买入费用（统一口径，spec 65）：佣金 max(额×万2.8, 5) + 过户费 1e-5"""
    # 10×1000=10000 → 佣金 max(2.8,5)=5 + 过户 0.1
    assert calc_fees(10.0, 1000, is_sell=False) == pytest.approx(5.1)
    # 100×1000=100000 → 佣金 28 + 过户 1
    assert calc_fees(100.0, 1000, is_sell=False) == pytest.approx(29.0)


def test_calc_fees_sell_adds_stamp_tax():
    """卖出加印花税 0.05%"""
    # 10*1000=10000，佣金 5 + 过户 0.1 + 印花税 10000*0.0005=5
    assert calc_fees(10.0, 1000, is_sell=True) == pytest.approx(10.1)


# ── 固定 1 万元买入 ──

def test_buy_qty_about_10k_round_lot(ledger):
    """固定约 1 万元：price=10 → 1000 股（10 手）"""
    r = ledger.fill_buy("macd-cross", "600519.SH", "贵州茅台", 10.0)
    assert r is not None
    assert r["qty"] == 1000
    assert r["qty"] * 10.0 == pytest.approx(10000.0)


def test_buy_qty_high_price_skip(ledger):
    """股价 > 100 元 → 买不起 1 手 → 跳过（返回 None）"""
    assert ledger.fill_buy("macd-cross", "600519.SH", "贵州茅台", 200.0) is None
    assert ledger.snapshot()["position_count"] == 0


def test_buy_qty_exactly_100(ledger):
    """price=100 → 恰好 100 股（1 手）"""
    r = ledger.fill_buy("s", "600519.SH", "x", 100.0)
    assert r["qty"] == 100


# ── 持仓与 T+1 ──

def test_buy_creates_position_t1_frozen(ledger):
    """买入建仓，当日 T+1 冻结（can_use_qty=0）"""
    ledger.fill_buy("s", "600519.SH", "贵州茅台", 10.0)
    pos = ledger.snapshot()["positions"][0]
    assert pos["qty"] == 1000
    assert pos["can_use_qty"] == 0


def test_avg_price_includes_fee(ledger):
    """开仓均价含买入费用：(10000+5.1)/1000 = 10.0051"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)
    pos = ledger.snapshot()["positions"][0]
    assert pos["avg_price"] == pytest.approx(10.0051)


def test_add_position_weighted_avg(ledger):
    """加仓加权均价（允许加仓）"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)   # 1000 股，成本 10005
    ledger.fill_buy("s", "600519.SH", "x", 12.0)   # 800 股（floor(10000/12/100)=8手），成本 9605
    pos = ledger.snapshot()["positions"][0]
    assert pos["qty"] == 1800
    assert pos["avg_price"] == pytest.approx((10005 + 9605) / 1800, abs=1e-3)


def test_sell_blocked_same_day(ledger):
    """T+1：当日买入不可卖"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)
    assert ledger.fill_sell("s", "600519.SH", 11.0) is None


def test_settle_unfreezes_and_idempotent(ledger):
    """结算解冻；同日重复结算幂等"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)
    today = date(2026, 10, 5)
    ledger.settle(today)
    assert ledger.snapshot()["positions"][0]["can_use_qty"] == 1000
    # 同日再结算不改变状态
    ledger.settle(today)
    assert ledger.snapshot()["positions"][0]["can_use_qty"] == 1000


# ── 卖出与已实现盈亏 ──

def test_sell_realized_pnl(ledger):
    """卖出已实现盈亏 = 净额 - 股数×均价"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)  # 1000 股，均价 10.005
    ledger.settle(date(2026, 10, 5))
    r = ledger.fill_sell("s", "600519.SH", 12.0)  # 卖 1000 股
    assert r is not None
    assert r["qty"] == 1000
    fee = calc_fees(12.0, 1000, is_sell=True)     # max(3.36,5)=5 + 过户0.12 + 印花6 → 11.12
    expect = (12.0 * 1000 - fee) - 1000 * 10.0051
    assert ledger.realized_pnl == pytest.approx(expect)
    assert ledger.snapshot()["position_count"] == 0  # 清仓移除


def test_sell_partial_by_qty_pct(ledger):
    """qty_pct 按可用仓比例部分卖出"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)  # 1000 股
    ledger.settle(date(2026, 10, 5))
    r = ledger.fill_sell("s", "600519.SH", 11.0, qty_pct=50.0)  # 50%
    assert r["qty"] == 500
    assert ledger.snapshot()["positions"][0]["qty"] == 500


@pytest.mark.parametrize("percent", [0.0, -1.0, 101.0, float("nan"), float("inf")])
def test_invalid_fraction_never_liquidates(ledger: SimLedger, percent: float) -> None:
    """百分比无效时不能被解释为缺省全仓。"""
    ledger.fill_buy("s", "600519.SH", "测试股", 10.0)
    ledger.settle(date(2026, 10, 5))

    with pytest.raises(ValueError, match="比例"):
        ledger.fill_sell("s", "600519.SH", 11.0, qty_pct=percent)

    assert ledger.snapshot()["positions"][0]["qty"] == 1000


def test_tiny_sell_skips_until_one_full_lot(ledger: SimLedger) -> None:
    """选择 5% 卖出仅 50 股，不得为了成交擅自放大为 100 股。"""
    ledger.fill_buy("s", "600519.SH", "测试股", 10.0)
    ledger.settle(date(2026, 10, 5))

    tiny = ledger.fill_sell("s", "600519.SH", 11.0, qty_pct=5.0, dedup_key="fraction")
    lot = ledger.fill_sell("s", "600519.SH", 11.0, qty_pct=10.0, dedup_key="fraction")

    assert tiny is None
    assert lot is not None and lot["qty"] == 100
    assert ledger.snapshot()["positions"][0]["can_use_qty"] == 900


def test_sell_no_position(ledger):
    """无持仓卖出返回 None"""
    assert ledger.fill_sell("s", "600519.SH", 10.0) is None


def test_partial_sell_exact_lot_boundary(ledger: SimLedger) -> None:
    ledger.fill_buy("s", "600519.SH", "测试股", 1, amount=1000000)
    ledger.settle(date(2026, 10, 5))

    trade = ledger.fill_sell("s", "600519.SH", 1, qty_pct=2.01)

    assert trade is not None and trade["qty"] == 20100


# ── 去重（幂等）──

def test_dedup_key_prevents_duplicate(ledger):
    """同 dedup_key 第二次不成交（UNIQUE 兜底）"""
    r1 = ledger.fill_buy("s", "600519.SH", "x", 10.0, dedup_key="k1")
    r2 = ledger.fill_buy("s", "600519.SH", "x", 10.0, dedup_key="k1")
    assert r1 is not None and r2 is None
    assert ledger.snapshot()["positions"][0]["qty"] == 1000


# ── 快照与净值 ──

def test_snapshot_metrics(ledger):
    """快照市值/成本/浮动盈亏"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)   # 1000 股，均价 10.005
    ledger.mark_price("600519.SH", 11.0)
    snap = ledger.snapshot()
    assert snap["market_value"] == pytest.approx(11000.0)
    assert snap["cost"] == pytest.approx(10005.1)
    assert snap["unrealized_pnl"] == pytest.approx(994.9)
    assert snap["total_pnl"] == pytest.approx(994.9)


def test_load_restores_from_db(ledger, db):
    """持久化后新实例能恢复持仓与已实现盈亏"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)
    ledger.settle(date(2026, 10, 5))
    ledger.fill_sell("s", "600519.SH", 12.0)
    ledger.fill_buy("s2", "000001.SZ", "平安银行", 8.0)  # 留一个持仓

    lg2 = SimLedger(db=db)
    lg2.load()
    snap = lg2.snapshot()
    assert snap["position_count"] == 1
    assert snap["positions"][0]["stock_code"] == "000001.SZ"
    assert lg2.realized_pnl == pytest.approx(ledger.realized_pnl)


def test_record_nav(ledger, db):
    """净值落库（trade_date 唯一，重复覆盖）"""
    ledger.fill_buy("s", "600519.SH", "x", 10.0)
    ledger.mark_price("600519.SH", 10.5)
    ledger.record_nav(date(2026, 10, 5))
    rows = db.execute("SELECT * FROM sim_daily_nav WHERE trade_date=%s",
                      (date(2026, 10, 5),))
    assert len(rows) == 1
    assert float(rows[0]["market_value"]) == pytest.approx(10500.0)
    # 覆盖：再记录一次仍 1 行
    ledger.record_nav(date(2026, 10, 5))
    rows = db.execute("SELECT * FROM sim_daily_nav WHERE trade_date=%s",
                      (date(2026, 10, 5),))
    assert len(rows) == 1
