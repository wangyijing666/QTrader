"""通过正式 Flask 路由与独立 MySQL 会话验证模拟成交、回测和快照。"""
import json
import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask
from flask.testing import FlaskClient

from client.app.performance_api import performance_bp
from client.app.sim_api import sim_bp
from client.app.strategy_api import strategy_bp
from client.services import db_pool, local_db, pnl_snapshot, sim_condition_orders as orders
from client.services.market_quote_time import BEIJING
from client.services.sim_engine import SimEngine
from client.services.sim_ledger import SimLedger

pytestmark = pytest.mark.integration


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[local_db.LocalDB]:
    """临时表使用仓库 DDL，专用物理连接关闭后自动销毁。"""
    conn = db_pool.get_conn()
    conn.detach()
    try:
        assert db_pool.DB_CONFIG["database"] == "QTrader_test"
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE()")
            assert cur.fetchone()[0].lower() == "qtrader_test"
            schema = (Path(__file__).parents[1] / "Mysql" / "QTrader.sql").read_text(encoding="utf-8")
            for name in ("sim_trade", "sim_account", "sim_position", "sim_trading_strategy", "sim_daily_nav",
                         "trade_backtest_run", "trade_backtest_order"):
                ddl = re.search(rf"CREATE TABLE IF NOT EXISTS {name} \(.*?\) ENGINE=InnoDB[^;]*", schema, re.S)
                assert ddl is not None
                cur.execute(ddl.group().replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMPORARY TABLE"))
            cur.execute("INSERT INTO sim_trading_strategy (id, stock_code, strategy_key) "
                        "VALUES (19, '000001.SZ', 'ma-crossover')")
            cur.execute(pnl_snapshot.DDL.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMPORARY TABLE"))
        lease = Mock(wraps=conn)
        lease.close.side_effect = lambda: None
        monkeypatch.setattr(db_pool, "get_conn", lambda: lease)
        monkeypatch.setattr(local_db, "get_conn", lambda: lease)
        monkeypatch.setattr(orders, "_TABLE_READY", False)
        assert orders._ensure_table()
        with conn.cursor() as cur:
            cur.execute("SHOW CREATE TABLE trade_sim_condition_order")
            cur.execute(cur.fetchone()[1].replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1))
        yield local_db.LocalDB()
    finally:
        conn.close()


@pytest.fixture
def api() -> FlaskClient:
    """使用与服务入口相同的蓝图和地址。"""
    app = Flask(__name__)
    app.register_blueprint(sim_bp)
    app.register_blueprint(strategy_bp, url_prefix="/api/local/strategy")
    app.register_blueprint(performance_bp, url_prefix="/api/local/performance")
    return app.test_client()


def test_condition_mount_identity_and_retry_after_unmount(db: local_db.LocalDB, api: FlaskClient) -> None:
    """按实际页面的文本和请求编号挂单，组合只允许首行，卸载后只能取回旧回执。"""
    url = "/api/local/sim/condition-orders"
    db.execute_update("INSERT INTO sim_trading_strategy (id, stock_code, strategy_key, group_key) VALUES "
                      "(20,'600519.SH','macd-cross','pair'), (21,'600519.SH','rsi-14','pair')")
    payload = {"stock_code": "600519.SH", "text": "跌破 12.5 止损", "qty_pct": 0.5, "mount_id": 20,
               "request_id": "b" * 32}
    for invalid in (19, 21, 22):
        response = api.post(url, json={**payload, "mount_id": invalid})
        assert response.status_code == 400 and "挂载" in response.json["error"]
    assert db.execute("SELECT id FROM trade_sim_condition_order") == []
    one = api.post(url, json=payload)
    assert one.status_code == 200
    assert SimEngine(db=db, ledger=SimLedger(db)).remove_combo("pair")

    retry = api.post(url, json=payload)
    new = api.post(url, json={**payload, "request_id": "c" * 32})

    assert retry.status_code == 200 and retry.json["data"]["id"] == one.json["data"]["id"]
    assert retry.json["data"]["status"] == "expired"
    assert new.status_code == 400 and len(orders.list_condition_orders()) == 1


def test_same_mounted_pending_condition_is_unique(db: local_db.LocalDB, api: FlaskClient) -> None:
    """价格归一后重复挂单要明确拒绝，可撤销重挂，旧编号始终返回原单终态。"""
    url = "/api/local/sim/condition-orders"
    original = {"stock_code": "000001.SZ", "side": "sell", "cond_type": "stop_profit",
                "trigger_price": 10, "mount_id": 19, "qty_pct": 0.5, "request_id": "e" * 32}
    other = {**original, "request_id": "f" * 32, "trigger_price": 10.001, "qty_pct": 1.0}
    first = api.post(url, json=original)
    assert first.status_code == 200 and api.post(url, json=original).json == first.json

    duplicate = api.post(url, json=other)
    unkeyed = api.post(url, json={**original, "request_id": None})

    assert duplicate.status_code == unkeyed.status_code == 409 and "待触发" in duplicate.json["error"]
    assert len(orders.list_condition_orders()) == 1
    assert api.post(url, json={**other, "request_id": None, "trigger_price": 11}).status_code == 200
    assert api.delete(f"{url}/{first.json['data']['id']}").status_code == 200
    assert api.post(url, json=other).status_code == 200
    retry = api.post(url, json=original)
    assert retry.status_code == 200 and retry.json["data"]["status"] == "cancelled"
    assert len(orders.list_condition_orders(status="pending")) == 2


def test_condition_retry_reflects_expiry_before_sweep(db: local_db.LocalDB, api: FlaskClient,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """停机错过结算后，重新提交同一请求应看到已过期，不能撤销成另一终态。"""
    url = "/api/local/sim/condition-orders"
    payload = {"stock_code": "000001.SZ", "side": "sell", "cond_type": "stop_profit", "trigger_price": 10,
               "expire_eod": True, "mount_id": 19, "request_id": "d" * 32}
    monkeypatch.setattr(orders, "_last_close", lambda _: datetime(2026, 9, 30, 15))
    created = api.post(url, json=payload).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at='2026-09-30 14:00:00' WHERE id=%s",
                      (created["id"],))

    retry = api.post(url, json=payload)
    cancelled = api.delete(f"{url}/{created['id']}")

    assert retry.status_code == 200 and retry.json["data"]["status"] == "expired"
    assert retry.json["data"]["id"] == created["id"] and cancelled.status_code == 409
    assert orders.list_condition_orders(status="pending") == []
    assert api.post(url, json={**payload, "request_id": "b" * 32, "expire_eod": False}).status_code == 200


def test_condition_order_receipts(db: local_db.LocalDB, api: FlaskClient) -> None:
    """创建回执等于实际主键，重复撤销、重复过期均保留终态。"""
    url = "/api/local/sim/condition-orders"
    payload = {"stock_code": "000001.SZ", "side": "sell", "cond_type": "stop_profit", "trigger_price": 10}
    for invalid in (True, 0, "x", 1.5):
        assert api.post(url, json={**payload, "mount_id": invalid}).status_code == 400
    keyed = {**payload, "request_id": "a" * 32}
    one = api.post(url, json=keyed)
    repeated = api.post(url, json=keyed)
    assert one.status_code == repeated.status_code == 200 and one.json == repeated.json
    assert api.post(url, json={**keyed, "trigger_price": 11}).status_code == 409
    two = api.post(url, json={**payload, "mount_id": 19, "expire_eod": True})
    assert one.status_code == two.status_code == 200
    a, b = [item.json["data"]["id"] for item in (one, two)]
    assert a != b
    assert api.delete(f"{url}/{a}").status_code == 200
    assert api.delete(f"{url}/{a}").status_code == 409
    replayed = api.post(url, json=keyed)
    assert replayed.json["data"]["id"] == a and replayed.json["data"]["status"] == "cancelled"
    assert (orders.expire_pending_all(), orders.expire_pending_all()) == (1, 0)
    assert [(r["id"], r["mount_id"], r["status"]) for r in api.get(url).json["data"]["orders"]] == [
        (b, 19, "expired"), (a, None, "cancelled")]


@pytest.fixture
def condition_engine(db: local_db.LocalDB, monkeypatch: pytest.MonkeyPatch) -> SimEngine:
    """真实读挂载、模拟撮合与账本，只隔离行情、交易日历和推送。"""
    from client.services import sim_engine
    from client.services.trading_calendar import TradingCalendar, VERIFIED_SOURCE, VerifiedTradingDays

    now = datetime(2026, 12, 2, 10, 0, 8)
    sessions = VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 12, 1), now.date(), date(2026, 12, 3)))
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _: sessions)
    market = Mock(spec=["get_realtime_quotes", "get_quote"])
    code = "000001.SZ"
    market.get_realtime_quotes.return_value = {code: {
        "source": "qmt_shared", "code": code, "name": "平安银行", "last_price": 10, "last_close": 10,
        "volume": 150, "ask_prices": [10.01], "bid_prices": [9.99],
        "as_of": now.replace(tzinfo=BEIJING).isoformat(),
    }}
    engine = SimEngine(db=db, ledger=SimLedger(db), market=market, now=lambda: now)
    engine._rules = {}
    monkeypatch.setattr(sim_engine, "get_engine", lambda: engine)
    monkeypatch.setattr(engine, "_broadcast", lambda _: None)
    return engine


def test_condition_quote_must_follow_creation_second(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine,
) -> None:
    """委托提交前及同秒的报价不能证明触发，下一秒按盘口成交一次。"""
    url = "/api/local/sim/condition-orders"
    tick = "/api/local/sim/tick"
    engine = condition_engine
    code = "000001.SZ"
    created = engine._now().replace(second=4)
    quote = engine.market.get_realtime_quotes.return_value[code]
    order = api.post(url, json={"stock_code": code, "mount_id": 19, "text": "突破 10 买入",
                                "qty_pct": .5}).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s", (created, order["id"]))
    before = engine.ledger.snapshot()

    for offset in (-3, 0, .999999):
        stamp = (created + timedelta(seconds=offset)).replace(tzinfo=BEIJING)
        quote["as_of"] = stamp.astimezone(timezone.utc).isoformat()
        result = api.post(tick, json={}).json["data"]
        assert not result["executed"] and not result["errors"] and not result.get("condition_errors")
        assert db.execute("SELECT id FROM sim_trade") == []
        assert engine.ledger.snapshot() == before
        assert api.get(url).json["data"]["orders"][0]["status"] == "pending"

    quote["as_of"] = (created + timedelta(seconds=1)).replace(tzinfo=BEIJING).isoformat()
    filled, = api.post(tick, json={}).json["data"]["executed"]
    assert (filled["condition_id"], filled["strategy_key"], filled["qty"]) == (order["id"], "ma-crossover", 400)
    assert api.post(tick, json={}).json["data"]["executed"] == []
    assert len(db.execute("SELECT id FROM sim_trade WHERE side='buy' AND price=10.01")) == 1


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_live_trade_price_and_valuation_are_distinct(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine, side: str,
) -> None:
    """成交、费用、成本和已实现盈亏依照盘口，余仓和净值依照同一帧的最新价。"""
    from client.services.matching import calc_fees

    engine = condition_engine
    code = "000001.SZ"
    now = engine._now()
    sell = side == "sell"
    if sell:
        engine.ledger.fill_buy("ma-crossover", code, "", 10, trade_date=now.date() - timedelta(days=1))
    order = api.post("/api/local/sim/condition-orders", json={
        "stock_code": code, "mount_id": 19, "qty_pct": .5, "side": side,
        "cond_type": "stop_profit" if sell else "breakout", "trigger_price": 10,
    }).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s",
                      (now - timedelta(seconds=1), order["id"]))

    receipt, = api.post("/api/local/sim/tick", json={}).json["data"]["executed"]
    snapshot = api.get("/api/local/sim/snapshot").json["data"]
    restored = SimLedger(db)
    restored.load()

    price, qty, remaining = (9.99, 500, 500) if sell else (10.01, 400, 400)
    fee = calc_fees(price, qty, is_sell=sell)
    assert (receipt["price"], receipt["qty"], receipt["fees"]) == (price, qty, fee)
    assert float(snapshot["trades"][0]["price"]) == price
    position, = snapshot["positions"]
    cost = round(10 + calc_fees(10, 1000, is_sell=False) / 1000, 4) if sell else round(price + fee / qty, 4)
    assert (position["avg_price"], position["can_use_qty"]) == (cost, remaining if sell else 0)
    assert (position["last_price"], position["market_value"]) == (10, remaining * 10)
    nav, = snapshot["nav"]
    assert float(nav["market_value"]) == remaining * 10
    if sell:
        assert receipt["realized_pnl"] == round(qty * price - fee - qty * cost, 2)
    assert float(nav["total_asset"]) == snapshot["account"]["total_pnl"]
    assert restored.snapshot() == engine.ledger.snapshot()


def test_live_valuation_persists_at_nav_without_another_trade(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine,
) -> None:
    """已持仓无新成交时，重启后持仓估值与最近有效净值相同，行情缺失不得刷掉净值。"""
    engine = condition_engine
    code = "000001.SZ"
    engine.ledger.fill_buy("ma-crossover", code, "", 8, trade_date=engine._now().date() - timedelta(days=1))
    tick = "/api/local/sim/tick"

    assert not api.post(tick, json={}).json["data"]["executed"]
    before = engine.ledger.snapshot_with_history()
    engine.market.get_realtime_quotes.return_value = {}
    skipped = api.post(tick, json={}).json["data"]
    restored = SimLedger(db)
    restored.load()

    assert skipped["errors"] and not skipped["executed"]
    assert before["positions"][0]["last_price"] == 10
    assert float(before["nav"][0]["market_value"]) == before["account"]["market_value"]
    assert restored.snapshot_with_history() == before


def test_live_mark_and_nav_retry_together_without_rewriting_unchanged_prices(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """净值拒写时变价也回滚。相同报价重试后可恢复，下一轮不再重写持仓。"""
    from pymysql.cursors import Cursor

    engine = condition_engine
    engine.ledger.fill_buy("ma-crossover", "000001.SZ", "", 8, trade_date=engine._now().date() - timedelta(days=1))
    db.execute_update("ALTER TABLE sim_daily_nav ADD CONSTRAINT reject_nav CHECK (market_value=0)")
    rejected = engine.run_cycle("1m", force_window=True)
    assert rejected["errors"] and not db.execute("SELECT id FROM sim_daily_nav")
    assert float(db.execute("SELECT last_price FROM sim_position")[0]["last_price"]) == 8
    for _ in range(2):
        response = api.get("/api/local/sim/snapshot")
        assert response.status_code == 200
        failed = response.json["data"]
        assert failed["nav_save_error"] == {"trade_date": "2026-12-02", "pending_prices": True}
        assert failed["account"]["market_value"] == 12000 and not failed["nav"]
    db.execute_update("ALTER TABLE sim_daily_nav DROP CHECK reject_nav")
    update = Mock(wraps=Cursor.execute)
    monkeypatch.setattr(Cursor, "execute", lambda cur, sql, args=None: update(cur, sql, args))

    for _ in range(2):
        assert not engine.run_cycle("1m", force_window=True)["errors"]

    assert float(db.execute("SELECT last_price FROM sim_position")[0]["last_price"]) == 10
    assert len(db.execute("SELECT id FROM sim_daily_nav")) == 1
    assert "nav_save_error" not in api.get("/api/local/sim/snapshot").json["data"]
    writes = [call for call in update.call_args_list if "UPDATE sim_position SET last_price" in call.args[1]]
    assert len(writes) == 1


def test_nav_failure_after_trade_stays_visible_until_real_save(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine,
) -> None:
    """成交已提交且没有待写估值时，净值失败仍须跨查询可见，回放回滚不能误清。"""
    engine = condition_engine
    now = engine._now()
    order = api.post("/api/local/sim/condition-orders", json={
        "stock_code": "000001.SZ", "mount_id": 19, "text": "突破 10 买入", "qty_pct": .5,
    }).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s",
                      (now - timedelta(seconds=1), order["id"]))
    db.execute_update("ALTER TABLE sim_daily_nav ADD CONSTRAINT reject_nav CHECK (market_value=0)")
    url = "/api/local/sim/snapshot"

    tick = engine.run_cycle("1m", force_window=True)
    failed = api.get(url).json["data"]
    assert tick["errors"] and len(tick["executed"]) == len(failed["trades"]) == 1
    assert failed["nav_save_error"] == {"trade_date": "2026-12-02", "pending_prices": False}
    assert not failed["nav"] and failed["positions"][0]["last_price"] == 10
    with pytest.raises(RuntimeError, match="中断"):
        with engine.ledger.replay_transaction(reset=True):
            engine.ledger.record_nav(now.date())
            raise RuntimeError("中断重演")
    assert api.get(url).json["data"] == failed
    db.execute_update("ALTER TABLE sim_daily_nav DROP CHECK reject_nav")
    assert api.get(url).json["data"] == failed

    assert not engine.run_cycle("1m", force_window=True)["errors"]
    saved = api.get(url).json["data"]
    assert "nav_save_error" not in saved and saved["trades"] == failed["trades"]
    assert float(saved["nav"][0]["market_value"]) == failed["account"]["market_value"]


@pytest.mark.parametrize(("side", "quote_change"), [
    ("buy", {"ask_prices": [0.01], "bid_prices": [9.99]}),
    ("sell", {"ask_prices": [10.01], "bid_prices": [100]}),
    ("buy", {"ask_prices": [0.01], "bid_prices": [0], "up_stop": 11, "down_stop": 9}),
    ("sell", {"ask_prices": [], "bid_prices": [100], "up_stop": 11, "down_stop": 9}),
    ("buy", {"last_price": 10.8, "up_stop": 10.5, "down_stop": 9.5}),
    ("sell", {"last_price": 9.2, "up_stop": 10.5, "down_stop": 9.5}),
    ("sell", {"last_price": 10.8, "up_stop": 10.5, "down_stop": 9.5, "volume": 0}),
])
def test_unusable_native_book_does_not_fill_or_revalue(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine,
    side: str, quote_change: dict,
) -> None:
    """买卖盘倒挂或实测限价外的最新价及单边盘口不得用于撮合或估值。"""
    engine = condition_engine
    now = engine._now()
    code = "000001.SZ"
    engine.market.get_realtime_quotes.return_value[code].update(quote_change)
    if side == "sell":
        engine.ledger.fill_buy("ma-crossover", code, "", 10, trade_date=now.date() - timedelta(days=1))
    engine.ledger.settle(now.date())
    before = engine.ledger.snapshot_with_history()
    url = "/api/local/sim/condition-orders"
    order = api.post(url, json={"stock_code": code, "mount_id": 19, "side": side, "qty_pct": 1.0,
                                "cond_type": "breakout" if side == "buy" else "stop_profit",
                                "trigger_price": 9}).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s",
                      (now - timedelta(seconds=1), order["id"]))

    result = api.post("/api/local/sim/tick", json={}).json["data"]

    assert not result["executed"] and result["errors"]
    assert engine.ledger.snapshot_with_history() == before
    assert api.get(url).json["data"]["orders"][0]["status"] == "pending"


def test_zero_volume_with_valid_observed_price_only_revalues(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine,
) -> None:
    """零量时不可成交，仍保留有当日价格证据的有效持仓估值。"""
    engine = condition_engine
    now = engine._now()
    code = "000001.SZ"
    engine.market.get_realtime_quotes.return_value[code].update(
        last_price=10.2, volume=0, up_stop=10.5, down_stop=9.5, ask_prices=[0], bid_prices=[0],
    )
    engine.ledger.fill_buy("ma-crossover", code, "", 10, trade_date=now.date() - timedelta(days=1))
    order = api.post("/api/local/sim/condition-orders", json={
        "stock_code": code, "mount_id": 19, "side": "sell", "qty_pct": 1.0,
        "cond_type": "stop_profit", "trigger_price": 10,
    }).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s",
                      (now - timedelta(seconds=1), order["id"]))

    result = api.post("/api/local/sim/tick", json={}).json["data"]

    assert not result["executed"] and not result["errors"]
    assert float(db.execute("SELECT last_price FROM sim_position")[0]["last_price"]) == 10.2
    assert db.execute("SELECT status FROM trade_sim_condition_order")[0]["status"] == "pending"


@pytest.mark.parametrize("mount_id", [19, None])
def test_closing_auction_never_triggers_a_live_condition_order(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine, mount_id: int | None,
) -> None:
    """已挂载和独立条件单均不得用收盘集合竞价的参考盘口触发。"""
    engine = condition_engine
    code = "000001.SZ"
    now = engine._now().replace(hour=14, minute=57, second=0)
    engine._now = lambda: now
    engine.market.get_realtime_quotes.return_value[code]["as_of"] = now.replace(tzinfo=BEIJING).isoformat()
    url = "/api/local/sim/condition-orders"
    order = api.post(url, json={"stock_code": code, "mount_id": mount_id, "text": "突破 10 买入",
                                "qty_pct": .5}).json["data"]
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE id=%s",
                      (now - timedelta(seconds=1), order["id"]))

    result = api.post("/api/local/sim/tick", json={}).json["data"]

    assert not result["executed"] and not db.execute("SELECT id FROM sim_trade")
    assert api.get(url).json["data"]["orders"][0]["status"] == "pending"
    assert any("收盘集合竞价" in issue["error"] for issue in result["errors"])


@pytest.mark.parametrize("case", ["held_gap", "empty_gap", "valid", "zero_volume"])
def test_replay_requires_daily_valuation_for_open_positions(
    db: local_db.LocalDB, api: FlaskClient, condition_engine: SimEngine, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """多股回放不允许用旧价记录持仓净值，空仓缺档和当日有效收盘价各自处理。"""
    from client.services.backtrader_engine import BacktraderEngine

    engine = condition_engine
    engine._sim_cfg = {"daily_fill_at": "open"}
    engine._now = lambda: datetime(2026, 12, 3, 15, 10)
    first, other = "000001.SZ", "600519.SH"
    engine.add_route(other, "ma-crossover")
    engine.ledger.fill_buy("old", "000002.SZ", "原持仓", 10, trade_date=date(2026, 11, 30))
    engine.ledger.settle(date(2026, 11, 30))
    engine.ledger.record_nav(date(2026, 11, 30))
    engine._fired.add("original")
    engine._cooldown_at[("old", "000002.SZ", "buy")] = engine._now()
    orders.add_condition_order(first, "sell", "stop_profit", 10, mount_id=19)
    before = engine.ledger.snapshot()
    tables = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav", "trade_sim_condition_order",
              "sim_trading_strategy")
    records = {table: db.execute(f"SELECT * FROM {table} ORDER BY id") for table in tables}

    def bars(code: str, end: str | None) -> dict:
        days = ["20261201", "20261202", "20261203"]
        if code == first and case in ("held_gap", "empty_gap"):
            days.remove("20261203" if case == "held_gap" else "20261202")
        prices = [10.5 if case == "valid" and code == first and d == "20261203" else 10 for d in days]
        volume = [0 if case == "zero_volume" and code == first and d == "20261203" else 100 for d in days]
        return {"code": code, "dates": days, "open": prices, "high": prices, "low": prices,
                "close": prices, "volume": volume}

    monkeypatch.setattr(engine, "_replay_kline", bars)
    monkeypatch.setattr(BacktraderEngine, "run", lambda *args, **kwargs: {
        "signals": [{"date": "20261201", "signal": "buy", "price": 10.0}],
    })
    response = api.post("/api/local/sim/replay", json={})
    result = response.get_json()
    status = api.get("/api/local/sim/replay/status").get_json()["data"]

    assert not status["running"]
    assert db.execute("SELECT * FROM trade_sim_condition_order") == records["trade_sim_condition_order"]
    if case == "held_gap":
        assert response.status_code == result["code"] == 422
        assert first in result["msg"] and "20261203" in result["msg"] and "估值" in result["msg"]
        assert result["data"]["reset"] is False and result["data"]["days"] == result["data"]["trades"] == 0
        assert status["error"] == result["msg"] and not status["result"] and status["done"] == 0
        assert engine.ledger.snapshot() == before and engine.ledger._last_settle_date == date(2026, 11, 30)
        assert engine._fired == {"original"} and engine._cooldown_at == {("old", "000002.SZ", "buy"): engine._now()}
        assert {table: db.execute(f"SELECT * FROM {table} ORDER BY id") for table in tables} == records
    else:
        assert response.status_code == 200 and result["data"]["days"] == 3
        assert status["result"]["days"] == 3 and not status["error"]
        trades = db.execute("SELECT stock_code,trade_date FROM sim_trade ORDER BY stock_code")
        expected = [other] if case == "empty_gap" else [first, other]
        assert [(row["stock_code"], row["trade_date"]) for row in trades] == [
            (code, date(2026, 12, 2)) for code in expected]
        nav, = db.execute("SELECT market_value FROM sim_daily_nav WHERE trade_date='2026-12-03'")
        assert nav["market_value"] == {"valid": 20500, "empty_gap": 10000, "zero_volume": 20000}[case]
        if case == "valid":
            assert not result["data"]["errors"]
        else:
            reason = "当日归档收盘价估值" if case == "zero_volume" else "缺少前一交易日"
            assert any(row.get("skipped") and row.get("stock_code") == first and reason in row["error"]
                       for row in result["data"]["errors"])


@pytest.fixture
def many_conditions(db: local_db.LocalDB, condition_engine: SimEngine) -> SimEngine:
    """多批有效单混合独立仓、暂停和未启用策略，另有更新的终态历史。"""
    code = "000001.SZ"
    engine = condition_engine
    db.execute_update("INSERT INTO sim_trading_strategy (id,stock_code,strategy_key,enabled,start_date) VALUES "
                      "(20,'000001.SZ','macd-cross',0,NULL), (21,'000001.SZ','rsi-14',1,'2026-12-03')")
    for key in ("ma-crossover", "macd-cross", "rsi-14", "cond:000001.SZ"):
        engine.ledger.fill_buy(key, code, "平安银行", 10, trade_date=date(2026, 12, 1))
    insert = ("INSERT INTO trade_sim_condition_order "
              "(id,stock_code,mount_id,side,cond_type,trigger_price,qty_pct,status,created_at) "
              "VALUES (%s,'000001.SZ',%s,'sell','stop_profit',%s,%s,%s,'2026-12-02 09:59:00')")
    db.execute_many(insert, [(1, 19, 9, 1, "pending"), (2, 19, 9.5, .5, "pending"),
                             (3, 20, 9, 1, "pending"), (4, 21, 9, 1, "pending"),
                             (5, None, 9, 1, "pending")])
    db.execute_many(insert, [(n, 19, 12 + n / 100, 1, "pending") for n in range(6, 1010)])
    db.execute_many(insert, [(n, 19, 10, 1, "cancelled") for n in range(1010, 1160)])
    return engine


def test_condition_active_set_outlives_history(api: FlaskClient, many_conditions: SimEngine) -> None:
    """跨过两批待触发单及已结束记录，仍能读出和撤销最早的有效单。"""
    url = "/api/local/sim/condition-orders"
    rows = api.get(url + "?mount_id=19").json["data"]["orders"]
    assert [r["id"] for r in rows if r["status"] == "pending"] == [*range(1009, 5, -1), 2, 1]
    assert [r["id"] for r in rows[-100:]] == list(range(1159, 1059, -1))
    assert len(rows) == 1106 and all(r["mount_id"] == 19 for r in rows)
    assert len(api.get(url + "?mount_id=19&status=cancelled").json["data"]["orders"]) == 100
    assert len(api.get(url + "?mount_id=19&status=pending").json["data"]["orders"]) == 1006
    assert api.delete(url + "/1").status_code == 200


def test_condition_matches_older_active_orders(
    db: local_db.LocalDB, api: FlaskClient, many_conditions: SimEngine,
) -> None:
    """有千条未触价挂单时也须处理早期卖单，不能操作未启用或未来策略。"""
    engine = many_conditions
    assert api.delete("/api/local/sim/condition-orders/1").status_code == 200

    first = api.post("/api/local/sim/tick", json={}).json["data"]
    assert not first["errors"] and not first.get("condition_errors")
    assert {(f["condition_id"], f["qty"]) for f in first["executed"]} == {(2, 500), (5, 1000)}
    assert api.post("/api/local/sim/tick", json={}).json["data"]["executed"] == []
    assert {k: v["qty"] for (k, _), v in engine.ledger.positions.items()} == {
        "ma-crossover": 500, "macd-cross": 1000, "rsi-14": 1000,
    }
    assert [r["id"] for r in db.execute("SELECT id FROM trade_sim_condition_order "
                                         "WHERE status='triggered' ORDER BY id")] == [2, 5]
    assert engine.market.get_realtime_quotes.call_count == 2
    engine.market.get_quote.assert_not_called()


@pytest.mark.parametrize(("text", "side", "kind"), [
    ("跌破 12.5 止损", "sell", "stop_loss"), ("反弹到 12.5 停利", "sell", "stop_profit"),
    ("升破 12.5 买入", "buy", "breakout"), ("回踩 12.5 元", "buy", "breakdown"),
    ("突破12.5元", "buy", "breakout"), ("跌破 12.5 卖出", "sell", "stop_loss"),
    ("涨到 12.5 元时止盈卖出", "sell", "stop_profit"), ("突破 12.5 卖", "sell", "stop_profit"),
])
def test_condition_text_direction_and_combo(
    db: local_db.LocalDB, api: FlaskClient, text: str, side: str, kind: str,
) -> None:
    """组合挂载入口的止盈、止损、买入和明确卖出必须各自落入正确方向。"""
    db.execute_update("UPDATE sim_trading_strategy SET group_key='pair' WHERE id=19")
    db.execute_update("INSERT INTO sim_trading_strategy (stock_code,strategy_key,group_key) "
                      "VALUES ('000001.SZ','macd-cross','pair')")
    response = api.post("/api/local/sim/condition-orders", json={
        "stock_code": "000001.SZ", "mount_id": 19, "text": text, "qty_pct": .25,
    })
    assert response.status_code == 200
    row, = db.execute("SELECT mount_id,side,cond_type,trigger_price,qty_pct FROM trade_sim_condition_order")
    assert tuple(row.values()) == (19, side, kind, 12.5, .25)


@pytest.mark.parametrize("payload", [
    {"text": "跌破 5% 止损"}, {"text": "突破 5 ％ 买入"}, {"text": "突破 10 买入一半"},
    {"text": "突破 10 元卖出 25%"}, {"text": "突破 10 到 11 买入"}, {"text": "突破 -10 买入"},
    {"text": "突破 10 卖出，跌破 8 买入"}, {"text": "突破 10 不卖出"}, {"text": "跌破 10 止盈"},
    {"text": "突破 10 止损"}, {"text": "跌破 10 止损买入"}, {"text": "触及 10 买入卖出"},
    {"text": "突破 10 买入", "side": "sell"}, {"text": "跌破 10 卖出", "side": "buy",
                                               "cond_type": "breakout", "trigger_price": 12},
    {"text": ["突破 10 买入"]},
])
def test_condition_ambiguous_order_is_not_written(db: local_db.LocalDB, api: FlaskClient, payload: dict) -> None:
    """矛盾意图、比例、区间或多条指令必须明确拒绝，不得自动选一条挂单。"""
    response = api.post("/api/local/sim/condition-orders", json={"stock_code": "000001.SZ", **payload})
    assert response.status_code == 400 and "条件" in response.json["error"]
    assert db.execute("SELECT id FROM trade_sim_condition_order") == []


@pytest.mark.parametrize(("position_key", "fraction", "sold"), [("ma-crossover", 1, 1000), ("g:pair", .5, 500),
                                                              ("g:pair", .25, 200)])
def test_condition_fill_retries_as_one_transaction(db: local_db.LocalDB, api: FlaskClient,
        monkeypatch: pytest.MonkeyPatch, position_key: str, fraction: float, sold: int) -> None:
    """在条件单回写处制造真实约束失败，重试只能平指定策略一次。"""
    from client.services import sim_engine

    code = "000001.SZ"
    market = object()
    engine = SimEngine(db=db, ledger=SimLedger(db), market=market)
    engine.ledger.fill_buy(position_key, code, "平安银行", 10, trade_date=date(2026, 12, 1))
    engine.ledger.fill_buy("另一策略", code, "平安银行", 10, trade_date=date(2026, 12, 1))
    before = engine.ledger.snapshot()
    now = datetime(2026, 12, 2, 14, 0)
    monkeypatch.setattr(engine, "_now", lambda: now)
    monkeypatch.setattr(sim_engine, "get_engine", lambda: engine)
    monkeypatch.setattr(engine, "list_routes", lambda **_: [{"id": 19, "priority": 5, "stock_code": code,
                        "position_key": position_key, "stock_name": "平安银行", "strategies": [], "mode": "single"}])
    monkeypatch.setattr(engine, "_fetch_prices", lambda _: {
        code: {"last": 11, "sell": 11, "market": market, "as_of": now.replace(tzinfo=BEIJING)},
    })
    monkeypatch.setattr(engine, "_portfolio_rules", lambda: {})
    monkeypatch.setattr(engine, "_broadcast", lambda _: None)
    monkeypatch.setattr(engine, "_run_intraday_item", lambda *a, **kw: None)
    url = "/api/local/sim/condition-orders"
    result = api.post(url, json={"stock_code": code, "side": "sell", "cond_type": "stop_profit",
                                "trigger_price": 10, "mount_id": 19, "qty_pct": fraction})
    assert result.status_code == 200
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s", (now - timedelta(seconds=1),))
    db.execute_update("ALTER TABLE trade_sim_condition_order ADD CONSTRAINT reject_fill CHECK (status <> 'triggered')")
    tick = "/api/local/sim/tick"
    failed = api.post(tick, json={}).json["data"]
    assert failed["executed"] == [] and failed["condition_errors"][0]["condition_id"] == result.json["data"]["id"]
    assert db.execute("SELECT side FROM sim_trade WHERE side='sell'") == []
    assert engine.ledger.realized_pnl == before["realized_pnl"]
    assert orders.list_condition_orders()[0]["status"] == "pending"
    db.execute_update("ALTER TABLE trade_sim_condition_order DROP CHECK reject_fill")
    filled = api.post(tick, json={}).json["data"]["executed"]
    assert [(f["strategy_key"], f["qty"]) for f in filled] == [(position_key, sold)]
    assert api.post(tick, json={}).json["data"]["executed"] == []
    receipt = db.execute("SELECT t.id, t.qty, o.order_ref, o.status FROM sim_trade t JOIN trade_sim_condition_order o "
                         "ON o.order_ref=t.id WHERE t.side='sell'")
    assert len(receipt) == 1 and receipt[0]["qty"] == sold and receipt[0]["status"] == "triggered"
    recovered = SimLedger(db)
    recovered.load()
    assert recovered.snapshot() == engine.ledger.snapshot()
    assert recovered.positions[("另一策略", code)]["qty"] == 1000


def test_failed_buy_leaves_no_trade_or_memory_and_can_retry(db: local_db.LocalDB) -> None:
    """持仓写入失败时成交和账户也回滚，同一个信号重试一次。"""
    ledger = SimLedger(db)
    db.execute_update("ALTER TABLE sim_position ADD CONSTRAINT reject_buy CHECK (qty < 1000)")
    with pytest.raises(Exception, match="reject_buy"):
        ledger.fill_buy("s", "000001.SZ", "平安银行", 10, dedup_key="same-buy")
    assert ledger.positions == {}
    assert db.execute("SELECT id FROM sim_trade") == []
    assert db.execute("SELECT id FROM sim_account") == []
    db.execute_update("ALTER TABLE sim_position DROP CHECK reject_buy")
    assert ledger.fill_buy("s", "000001.SZ", "平安银行", 10, dedup_key="same-buy")["qty"] == 1000
    assert ledger.fill_buy("s", "000001.SZ", "平安银行", 10, dedup_key="same-buy") is None
    assert len(db.execute("SELECT id FROM sim_trade")) == len(db.execute("SELECT id FROM sim_account")) == 1


def test_backtest_orders_and_snapshot_use_committed_run(db: local_db.LocalDB, api: FlaskClient,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """订单被拒则整次归档回滚；重试后只用同一次运行的末日净值记账。"""
    from client.services import backtest_order_store
    from client.services.backtester import Backtester

    result = {"strategy_key": "ma-crossover", "stock_code": "600519.SH", "params": {"fast": 3, "slow": 8},
              "period": {"start": "2026-11-01", "end": "2026-12-02", "bars": 22}, "metrics": {"total_return_pct": 3.2},
              "trades": [{"entry_date": "20261103", "exit_date": "20261104", "entry_price": 10, "exit_price": 11}],
              "nav": [{"date": "2026-12-02", "total": 103200, "cash": 3200, "market_value": 100000}]}
    monkeypatch.setattr(Backtester, "__init__", lambda self: None)
    monkeypatch.setattr(Backtester, "run", lambda *a, **kw: result)
    monkeypatch.setattr(backtest_order_store, "_entry_features", lambda *_: {})
    monkeypatch.setattr(pnl_snapshot, "snapshot_real", lambda **_: {"saved": 0, "error": "无账户"})
    url = "/api/local/strategy/backtest"
    body = {"strategy_key": result["strategy_key"], "stock_code": result["stock_code"], "params": result["params"]}
    db.execute_update("ALTER TABLE trade_backtest_order ADD CONSTRAINT reject_order CHECK (entry_price < 10)")
    bad = api.post(url, json=body)
    assert bad.status_code == 200 and bad.json["data"]["run_id"] is None
    assert db.execute("SELECT id FROM trade_backtest_run") == []
    db.execute_update("ALTER TABLE trade_backtest_order DROP CHECK reject_order")
    good = api.post(url, json=body).json["data"]
    run_id = good["run_id"]
    assert isinstance(run_id, int) and run_id > 0
    rows = db.execute("SELECT r.id, r.params_json, o.entry_price FROM trade_backtest_run r "
                      "JOIN trade_backtest_order o ON o.run_id=r.id")
    assert len(rows) == 1 and rows[0]["id"] == run_id and json.loads(rows[0]["params_json"]) == body["params"]
    url = "/api/local/performance/snapshot"
    for invalid in (0, True, "27"):
        assert api.post(url, json={"run_id": invalid}).status_code == 400
    db.execute_update("ALTER TABLE trade_pnl_snapshot ADD CONSTRAINT reject_snap CHECK (source <> 'backtest')")
    assert api.post(url, json={"run_id": run_id}).status_code == 503
    assert db.execute("SELECT id FROM trade_pnl_snapshot") == []
    db.execute_update("ALTER TABLE trade_pnl_snapshot DROP CHECK reject_snap")
    for _ in range(2):
        receipt = api.post(url, json={"run_id": run_id})
        assert receipt.status_code == 200
        saved = receipt.json["data"]["backtest"]
        assert (saved["run_id"], saved["snap_date"], saved["total_asset"], saved["cash"]) == (run_id, "2026-12-02", 103200, 3200)
    row, = db.execute("SELECT snap_date,total_asset,cash,market_value FROM trade_pnl_snapshot")
    assert tuple(row.values()) == (date(2026, 12, 2), 103200, 3200, 100000)
    assert api.post(url, json={"run_id": run_id + 1}).status_code == 404
    db.execute_update("UPDATE trade_backtest_run SET metrics_json='{}' WHERE id=%s", (run_id,))
    assert api.post(url, json={"run_id": run_id}).status_code == 409
    assert len(db.execute("SELECT id FROM trade_pnl_snapshot")) == 1


def test_unmounted_buy_uses_selected_budget_and_keeps_t1(db: local_db.LocalDB, api: FlaskClient,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """独立条件单也取行情，按所选预算买入，受 T+1 拦截的卖单隔日可重试。"""
    from client.services import sim_engine

    code = "000001.SZ"
    now = datetime(2026, 12, 1, 14)
    market = object()
    engine = SimEngine(db=db, ledger=SimLedger(db), market=market)
    monkeypatch.setattr(sim_engine, "get_engine", lambda: engine)
    monkeypatch.setattr(engine, "list_routes", lambda **_: [])
    monkeypatch.setattr(engine, "_now", lambda: now)
    monkeypatch.setattr(engine, "_fetch_prices", lambda codes: {
        c: {"last": 10, "buy": 10, "sell": 10, "market": market, "as_of": now.replace(tzinfo=BEIJING),
            "name": "平安银行"}
        for c in codes
    })
    monkeypatch.setattr(engine, "_portfolio_rules", lambda: {})
    monkeypatch.setattr(engine, "_daily_loss_pct", lambda _: 0)
    monkeypatch.setattr(engine, "_broadcast", lambda _: None)
    url = "/api/local/sim/condition-orders"
    body = {"stock_code": code, "side": "buy", "cond_type": "breakdown", "trigger_price": 10, "qty_pct": .5}
    assert api.post(url, json=body).status_code == 200
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s", (now - timedelta(seconds=1),))
    tick = "/api/local/sim/tick"
    buy, = api.post(tick, json={}).json["data"]["executed"]
    assert (buy["strategy_key"], buy["qty"]) == (f"cond:{code}", 500)
    assert api.post(url, json={**body, "side": "sell", "cond_type": "stop_loss", "qty_pct": 1}).status_code == 200
    db.execute_update("UPDATE trade_sim_condition_order SET created_at=%s WHERE side='sell'",
                      (now - timedelta(seconds=1),))
    assert api.post(tick, json={}).json["data"]["executed"] == []
    assert orders.list_condition_orders()[0]["status"] == "pending"
    now = now.replace(day=2)
    sell, = api.post(tick, json={}).json["data"]["executed"]
    assert sell["qty"] == 500 and engine.ledger.snapshot()["position_count"] == 0
    assert [r["trade_date"] for r in db.execute("SELECT trade_date FROM sim_trade ORDER BY id")] == [date(2026, 12, 1), now.date()]
    assert api.post(tick, json={}).json["data"]["executed"] == []


def test_startup_installs_backtest_and_snapshot_tables() -> None:
    """现有库缺表时由正式初始化创建，后续请求可以直接使用。"""
    names = {"trade_backtest_run", "trade_backtest_order", "trade_pnl_snapshot"}
    for name in names:
        assert any(f"CREATE TABLE IF NOT EXISTS {name} (" in stmt for stmt in local_db._SCHEMA_STATEMENTS)
    rows = local_db.get_db("live").execute(
        "SELECT TABLE_NAME AS name FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
        "AND TABLE_NAME IN (%s,%s,%s)", tuple(sorted(names)))
    assert {r["name"] for r in rows} == names


def test_snapshot_replacing_first_day_preserves_retry_and_later_index(db: local_db.LocalDB) -> None:
    """同一日更换回测运行后再重试，首日基准与其后归一净值均以实际资产为准。"""
    def write(day: str, total: float) -> dict:
        snap = pnl_snapshot._build("backtest", day, total, strategy_key="ma-crossover",
                                   stock_code="600519.SH", query_fn=db.execute)
        assert pnl_snapshot.save(snap) == 1
        return snap

    write("2026-12-01", 100)
    write("2026-12-02", 120)
    first = write("2026-12-01", 80)
    again = write("2026-12-01", 80)
    assert first["nav_index"] == again["nav_index"] == 1
    assert [float(r["nav_index"]) for r in db.execute("SELECT nav_index FROM trade_pnl_snapshot ORDER BY snap_date")] == [1, 1.5]
