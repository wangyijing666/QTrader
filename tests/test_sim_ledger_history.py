"""SimLedger 历史成交日期 + reset_all 测试（模拟盘历史重演用）

覆盖：fill_buy 可写入指定历史 trade_date；缺省用今天（等价现行为）；
reset_all 清空成交/持仓/净值并把账户已实现盈亏归零。
"""
import datetime

import pytest

from client.services.local_db import get_db
from client.services.sim_ledger import SimLedger

CODE = "600519.SH"
_TABLES = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav")


@pytest.fixture
def db():
    d = get_db("live")
    for t in _TABLES:
        d.execute_update(f"DELETE FROM {t}")
    yield d
    for t in _TABLES:
        d.execute_update(f"DELETE FROM {t}")


def test_fill_buy_writes_history_trade_date(db):
    led = SimLedger(db=db)
    res = led.fill_buy("macd-cross", CODE, "贵州茅台", 10.0,
                       trade_date=datetime.date(2026, 9, 10))
    assert res is not None
    rows = db.execute("SELECT trade_date FROM sim_trade WHERE strategy_key=%s",
                      ("macd-cross",))
    assert rows[0]["trade_date"] == datetime.date(2026, 9, 10)


def test_fill_buy_default_today(db):
    led = SimLedger(db=db)
    led.fill_buy("macd-cross", CODE, "贵州茅台", 10.0)
    rows = db.execute("SELECT trade_date FROM sim_trade WHERE strategy_key=%s",
                      ("macd-cross",))
    assert rows[0]["trade_date"] == datetime.date.today()


def test_fill_sell_writes_history_trade_date(db):
    led = SimLedger(db=db)
    led.fill_buy("macd-cross", CODE, "贵州茅台", 10.0,
                 trade_date=datetime.date(2026, 9, 10))
    led.settle(datetime.date(2026, 9, 11))
    led.fill_sell("macd-cross", CODE, 11.0, trade_date=datetime.date(2026, 9, 11))
    rows = db.execute("SELECT trade_date FROM sim_trade WHERE side='sell'")
    assert rows[0]["trade_date"] == datetime.date(2026, 9, 11)


def test_reset_all_clears_state_and_tables(db):
    led = SimLedger(db=db)
    led.fill_buy("macd-cross", CODE, "贵州茅台", 10.0,
                 trade_date=datetime.date(2026, 9, 10))
    led.record_nav(datetime.date(2026, 9, 10))
    led.reset_all()
    assert led.positions == {}
    assert led.realized_pnl == 0.0
    assert led._last_settle_date is None
    assert db.execute("SELECT id FROM sim_trade") == []
    assert db.execute("SELECT id FROM sim_position") == []
    assert db.execute("SELECT trade_date FROM sim_daily_nav") == []
    assert led.snapshot()["position_count"] == 0


def test_reset_all_zeroes_account(db):
    led = SimLedger(db=db)
    led.realized_pnl = 500.0
    led._save_account()
    led.reset_all()
    rows = db.execute("SELECT realized_pnl FROM sim_account ORDER BY id DESC LIMIT 1")
    assert rows and float(rows[0]["realized_pnl"]) == 0.0
