"""SimEngine tick 编排测试（spec 64）

覆盖：去重（同 bar 重复 tick 不重复成交）、tick 幂等（sim_trade 唯一键兜底）、
窗口门（非交易日/非交易时段跳过）、timeframe 路由（1d/1m 分流）、异常隔离、
取价回退（无盘口用最新价）、清单 CRUD。
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

from client.services.market_quote_time import BEIJING

from client.domain.models import Signal, SignalSide
from client.services.local_db import get_db
from client.services.sim_engine import SimEngine
from client.services.sim_ledger import SimLedger
from client.services.signal_runner import SignalEvaluation
from client.services.strategy_loader import get_strategy_loader
from client.services.trading_calendar import VerifiedTradingDays

NOW = datetime(2026, 10, 5, 10, 0)   # 周一盘中


class FakeRunner:
    """注入式信号评估器：按 (code, strategy_key) 返回预置信号"""

    def __init__(self, signals):
        self.signals = signals
        self.clock = lambda: NOW
        self.observed: dict[str, str | None] = {}

    def run(self, route: Any, positions: dict | None = None) -> Signal | None:
        v = self.signals.get((route.stock_code, route.strategy_key))
        if callable(v):
            return v(route, positions)
        return v

    def evaluate(self, route: Any, positions: dict | None = None) -> SignalEvaluation:
        """为固定时钟提供已完成的日线或分钟线，可独立指定故障时点。"""
        now = self.clock()
        period = get_strategy_loader().get_meta(route.strategy_key).timeframe
        completed = ((now - timedelta(days=1)).strftime("%Y%m%d") if period == "1d"
                     else (now - timedelta(minutes=1)).strftime("%Y%m%d%H%M00"))
        signal = self.run(route, positions)
        return SignalEvaluation("triggered" if signal else "not_triggered", signal,
                                self.observed.get(route.strategy_key, completed))


class FakeMarket:
    """注入式行情：返回预置 quote"""

    def __init__(self, quotes):
        self.quotes = quotes
        self.clock = lambda: NOW

    def get_realtime_quotes(self, codes):
        as_of = self.clock().replace(tzinfo=BEIJING).isoformat()
        return {c: {"source": "qmt_shared", "as_of": as_of, **self.quotes[c]}
                for c in codes if c in self.quotes}


class FakeCalendar:
    def __init__(self, trading=True):
        self.trading = trading

    def is_trading_day(self, d):
        return self.trading

    def verified_days(self) -> VerifiedTradingDays:
        sessions = tuple(NOW.date() + timedelta(days=i) for i in range(-8, 12) if self.trading or i != 0)
        return VerifiedTradingDays("test", sessions)


def _quote(code: str, last: float = 10.0, ask: float = 10.1, bid: float = 9.9) -> dict:
    return {"code": code, "name": code, "last_price": last, "last_close": last, "volume": 1000,
            "ask_prices": [ask], "bid_prices": [bid]}


@pytest.fixture
def db():
    d = get_db("live")
    tables = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav",
              "sim_trading_strategy")
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")
    yield d
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")


def _engine(db, *, quotes=None, signals=None, trading=True):
    market = FakeMarket(quotes if quotes is not None else {code: _quote(code) for code, _ in signals or {}})
    engine = SimEngine(
        db=db, ledger=SimLedger(db=db), runner=FakeRunner(signals or {}),
        market=market, calendar=FakeCalendar(trading), now=lambda: NOW,
    )
    market.clock = lambda: engine._now()
    engine.runner.clock = market.clock
    return engine


def _buy_signal(code, sk, price=10.0, qty_pct=None):
    return Signal(side=SignalSide.BUY, stock_code=code, price=price,
                  strategy_key=sk, qty_pct=qty_pct, reason="测试买入")


# ── 清单 CRUD ──

def test_add_and_list_route(db):
    eng = _engine(db)
    row = eng.add_route("600519", "macd-cross", "贵州茅台")
    assert row["stock_code"] == "600519.SH"   # 6 位自动补后缀
    item = eng.list_routes()[0]
    assert item["mode"] == "single"
    assert item["strategies"][0]["key"] == "macd-cross"


def test_list_route_fills_missing_name_from_trade_stock(db):
    """挂载清单空名称 / 名称=代码时从 trade_stock 字典补中文名

    回归背景（2026-10-08 页面调试）：前端新增挂载不传 stock_name，库内落空，
    前端 `stock_name || stock_code` 回退成代码再拼一遍代码 → 页面同一代码
    显示两次。改为后端清单读取时对缺名项从 trade_stock 表批量补名。
    """
    eng = _engine(db)
    eng.add_route("600519.SH", "macd-cross")            # 未传名称 → 库内为空
    eng.add_route("000850.SZ", "rsi-14", "000850.SZ")   # 名称被存成了代码本身
    eng.add_route("600513.SH", "intraday-t", "石头的财富")  # 已有真名，补名不应覆盖
    d = get_db("live").execute_insert(                   # trade_stock 只登记两只
        "REPLACE INTO trade_stock (stock_code, stock_name) VALUES (%s,%s)",
        ("600519.SH", "贵州茅台"))
    assert d is not None
    get_db("live").execute_insert(
        "REPLACE INTO trade_stock (stock_code, stock_name) VALUES (%s,%s)",
        ("000850.SZ", "视觉中国"))

    items = {i["stock_code"]: i for i in eng.list_routes()}
    assert items["600519.SH"]["stock_name"] == "贵州茅台"     # 空名称 → 补中文名
    assert items["000850.SZ"]["stock_name"] == "视觉中国"     # 名称=代码 → 同样补
    assert items["600513.SH"]["stock_name"] == "石头的财富"   # 已有真名 → 不覆盖
    get_db("live").execute_update(
        "DELETE FROM trade_stock WHERE stock_code IN ('600519.SH','000850.SZ')")


def test_add_route_rejects_unknown_strategy(db):
    eng = _engine(db)
    with pytest.raises(ValueError):
        eng.add_route("600519", "no-such-strategy")


def test_list_route_strategies_carry_timeframe(db):
    """策略引用带 timeframe：前端按周期把策略拆成 日线/分时 两列展示

    回归背景（2026-10-08 页面调试）：策略列横向长串拼接挤占操作按钮宽度，
    需要前端按周期拆列；组合项可混合 1d/1m 策略，仅凭挂载项级 timeframe
    无法归类单个策略，故在策略引用上直接携带所属周期。
    """
    eng = _engine(db)
    eng.add_combo("600519.SH", ["macd-cross", "intraday-t"], "or")
    it = eng.list_routes()[0]
    tf = {s["key"]: s["timeframe"] for s in it["strategies"]}
    assert tf["macd-cross"] == "1d"
    assert tf["intraday-t"] == "1m"


def test_add_route_rejects_duplicate(db):
    eng = _engine(db)
    eng.add_route("600519.SH", "macd-cross")
    with pytest.raises(ValueError):
        eng.add_route("600519.SH", "macd-cross")


def test_toggle_and_remove_route(db):
    eng = _engine(db)
    row = eng.add_route("600519.SH", "macd-cross")
    assert eng.set_route_enabled(row["id"], False) is True
    assert eng.list_routes()[0]["enabled"] is False
    assert eng.remove_route(row["id"]) is True
    assert eng.list_routes() == []


# ── 修改策略（编辑已挂载项）──

def test_update_route_changes_strategy(db):
    eng = _engine(db)
    row = eng.add_route("600519.SH", "macd-cross")
    eng.update_route(row["id"], "rsi-14")
    item = eng.list_routes()[0]
    assert item["mode"] == "single"
    assert item["strategies"][0]["key"] == "rsi-14"
    assert item["position_key"] == "rsi-14"      # 独立项仓位键=策略 key


def test_update_route_noop_same_strategy(db):
    eng = _engine(db)
    row = eng.add_route("600519.SH", "macd-cross")
    res = eng.update_route(row["id"], "macd-cross")
    assert res["strategy_key"] == "macd-cross"


def test_update_route_rejects_unknown_strategy(db):
    eng = _engine(db)
    row = eng.add_route("600519.SH", "macd-cross")
    with pytest.raises(ValueError):
        eng.update_route(row["id"], "no-such-strategy")


def test_update_route_rejects_duplicate_on_same_stock(db):
    eng = _engine(db)
    r1 = eng.add_route("600519.SH", "macd-cross")
    eng.add_route("600519.SH", "rsi-14")
    with pytest.raises(ValueError):
        eng.update_route(r1["id"], "rsi-14")


def test_update_route_rejects_combo_item(db):
    eng = _engine(db)
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    item = eng.list_routes()[0]
    with pytest.raises(ValueError):
        eng.update_route(item["id"], "ma-crossover")


def test_update_route_rejects_when_position_exists(db):
    """旧策略在该股有持仓时拒绝改（否则旧仓无法卖出）"""
    eng = _engine(db)
    row = eng.add_route("600519.SH", "macd-cross")
    eng.ledger.fill_buy("macd-cross", "600519.SH", "贵州茅台", 10.0)
    with pytest.raises(ValueError):
        eng.update_route(row["id"], "rsi-14")


def test_update_route_not_found(db):
    eng = _engine(db)
    with pytest.raises(LookupError):
        eng.update_route(9999, "rsi-14")


def test_update_combo_replaces_set(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    eng.update_combo(res["group_key"], ["boll-band", "momentum"], "and")
    it = eng.list_routes()[0]
    assert it["combine"] == "and"
    assert sorted(s["key"] for s in it["strategies"]) == ["boll-band", "momentum"]
    assert it["position_key"] == f"g:{res['group_key']}"   # 组合键不变（持仓不悬空）


def test_update_combo_partial_add_remove(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    eng.update_combo(res["group_key"], ["macd-cross", "boll-band"], "or")
    it = eng.list_routes()[0]
    assert sorted(s["key"] for s in it["strategies"]) == ["boll-band", "macd-cross"]


def test_update_combo_rejects_empty(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    with pytest.raises(ValueError):
        eng.update_combo(res["group_key"], [], "or")


def test_update_combo_rejects_duplicate(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    with pytest.raises(ValueError):
        eng.update_combo(res["group_key"], ["macd-cross", "macd-cross"], "or")


def test_update_combo_rejects_conflict_with_other_route(db):
    """新策略已被同股其他挂载项占用 → 冲突"""
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    eng.add_route("600519.SH", "boll-band")
    with pytest.raises(ValueError):
        eng.update_combo(res["group_key"], ["macd-cross", "boll-band"], "or")


def test_update_combo_not_found(db):
    eng = _engine(db)
    with pytest.raises(LookupError):
        eng.update_combo("nope", ["macd-cross"], "or")


def test_update_combo_keeps_start_date(db):
    """组合改策略集合：新增行继承组合起始日（否则下次重演该策略从头跑）"""
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or",
                        start_date="2026-01-01")
    eng.update_combo(res["group_key"], ["macd-cross", "boll-band"], "or")
    rows = db.execute(
        "SELECT strategy_key, start_date FROM sim_trading_strategy "
        "WHERE group_key=%s ORDER BY id", (res["group_key"],))
    assert len(rows) == 2
    for r in rows:
        assert str(r["start_date"]).replace("-", "") == "20260101"
    assert eng.list_routes()[0]["start_date"] == "20260101"


@pytest.mark.parametrize("replacement", [
    ["rsi-14", "boll-band"], ["boll-band", "momentum"], ["rsi-14"],
])
def test_combo_edit_keeps_mount_id_disabled_state_and_risk(db: Any, replacement: list[str]) -> None:
    """更新成员不能激活停用组合，也不能丢掉条件单关联的挂载编号与自定义风控。"""
    eng = _engine(db)
    group = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], priority=0,
                          max_position_pct=0.25, stop_loss_pct=0.03)["group_key"]
    original_id = eng.list_routes()[0]["id"]
    eng.set_combo_enabled(group, False)

    eng.update_combo(group, replacement, "and")

    assert eng.list_routes(enabled_only=True) == []
    item, = eng.list_routes()
    assert item["id"] == original_id and not item["enabled"]
    assert {s["key"] for s in item["strategies"]} == set(replacement)
    rows = db.execute("SELECT priority,max_position_pct,stop_loss_pct,enabled FROM sim_trading_strategy")
    assert all((r["priority"], float(r["max_position_pct"]), float(r["stop_loss_pct"]), r["enabled"])
               == (0, 0.25, 0.03, 0) for r in rows)


def test_incomplete_enabled_combo_does_not_trade(db: Any) -> None:
    """旧组合中一行停用时，读取启用清单不可将其缩成单策略。"""
    eng = _engine(db)
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    db.execute_update("UPDATE sim_trading_strategy SET enabled=0 WHERE strategy_key='rsi-14'")

    enabled = eng.list_routes(enabled_only=True)

    assert enabled == []
    assert eng.list_routes()[0]["enabled"] is False


def test_single_route_operations_leave_combo_intact(db: Any) -> None:
    """独立挂载入口不得按一条记录停用或拆散组合。"""
    eng = _engine(db)
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    anchor = eng.list_routes()[0]["id"]

    toggled = eng.set_route_enabled(anchor, False)
    removed = eng.remove_route(anchor)

    assert not toggled and not removed
    assert len(eng.list_routes(enabled_only=True)[0]["strategies"]) == 2


@pytest.mark.parametrize("combo", [False, True])
def test_unmount_expires_only_pending_bound_orders(db: Any, combo: bool) -> None:
    from client.services import sim_condition_orders as sco

    eng = _engine(db)
    if combo:
        eng.add_combo("600519.SH", ["macd-cross", "rsi-14"])
    else:
        eng.add_route("600519.SH", "macd-cross")
    route = eng.list_routes()[0]
    first = sco.add_condition_order("600519.SH", "buy", "breakout", 10, mount_id=route["id"])
    second = sco.add_condition_order("600519.SH", "buy", "breakout", 11, mount_id=route["id"])
    third = sco.add_condition_order("600519.SH", "buy", "breakout", 12)
    ids = (first["id"], second["id"], third["id"])
    try:
        assert sco.cancel_condition_order(second["id"])

        removed = eng.remove_combo(route["group_key"]) if combo else eng.remove_route(route["id"])

        assert removed and not eng.list_routes()
        rows = db.execute("SELECT status FROM trade_sim_condition_order WHERE id IN (%s,%s,%s) ORDER BY id", ids)
        assert [row["status"] for row in rows] == ["expired", "cancelled", "pending"]
    finally:
        db.execute_update("DELETE FROM trade_sim_condition_order WHERE id IN (%s,%s,%s)", ids)


def test_condition_sweep_on_start_and_after_close(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import sim_condition_orders as sco

    eng = _engine(db)
    calls: list[datetime] = []
    monkeypatch.setattr(sco, "expire_due_orders", calls.append, raising=False)
    stamps = [NOW.replace(hour=h, minute=m) for h, m in ((9, 0), (9, 1), (15, 9), (15, 10), (15, 11))]

    for stamp in stamps:
        eng._now = lambda: stamp
        eng.run_cycle("1m")

    assert calls == [stamps[0], stamps[3]]


def test_live_cycle_prevents_disabling_after_reading_routes(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """取价期间不能宣称停用已生效，随后又发生旧策略成交。"""
    code, key = "600519.SH", "macd-cross"
    eng = _engine(db, signals={(code, key): _buy_signal(code, key)})
    eng._rules = {}
    route_id = eng.add_route(code, key)["id"]
    entered, release = Event(), Event()
    original = eng._fetch_prices

    def slow_prices(codes: list[str]) -> dict:
        entered.set()
        assert release.wait(5)
        return original(codes)

    monkeypatch.setattr(eng, "_fetch_prices", slow_prices)
    monkeypatch.setattr(eng, "_broadcast", lambda *_: None)
    monkeypatch.setattr(eng, "_check_condition_orders", lambda *a, **kw: [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        tick = pool.submit(eng.run_cycle, "1d", True)
        try:
            assert entered.wait(3)
            disable = pool.submit(eng.set_route_enabled, route_id, False)
            with pytest.raises(RuntimeError, match="实时"):
                disable.result(timeout=2)
        finally:
            release.set()
        result = tick.result(timeout=3)

    assert len(result["executed"]) == 1 and not result["errors"]
    assert eng.set_route_enabled(route_id, False) and not eng.list_routes(enabled_only=True)
    assert eng.remove_route(route_id)
    assert (key, code) in eng.ledger.positions
    eng.add_route(code, key)
    assert eng.list_routes()[0]["position_key"] == key


def test_combo_add_conflict_rolls_back_first_member(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """并发挂载绕过预查后，数据库拒绝第二个策略时不能残留第一个。"""
    eng = _engine(db)
    eng.add_route("600519.SH", "rsi-14")
    with monkeypatch.context() as context:
        context.setattr(db, "execute", lambda *a, **k: [])

        with pytest.raises(ValueError, match="已配置"):
            eng.add_combo("600519.SH", ["macd-cross", "rsi-14"])

    item, = eng.list_routes()
    assert item["mode"] == "single" and item["position_key"] == "rsi-14"


def test_future_route_stays_inactive_until_its_start_date(db: Any) -> None:
    """起始日也适用于实时轮次，不能只对历史重演生效。"""
    eng = _engine(db, signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross", start_date="2026-10-06")

    before = eng.run_cycle("1d", force_window=True)
    eng._now = lambda: datetime(2026, 10, 6, 10, 0)
    after = eng.run_cycle("1d", force_window=True)

    assert before["executed"] == []
    assert len(after["executed"]) == 1


def test_daily_loss_uses_previous_day_and_ignores_future_snapshots(db: Any) -> None:
    """当日已写净值和未来日期的孤立净值均不能重置日亏损基准。"""
    eng = _engine(db)
    yesterday = (NOW - timedelta(days=1)).date()
    eng.ledger.realized_pnl = 500.0
    eng.ledger.record_nav(yesterday)
    eng.ledger.settle(NOW.date())
    eng.ledger.realized_pnl = -500.0
    eng.ledger.record_nav(NOW.date())
    eng.ledger.record_nav((NOW + timedelta(days=1)).date())

    loss = eng._daily_loss_pct(100000)

    assert loss == pytest.approx(0.01)


def test_quote_limits_prevent_buy_at_observed_upper_limit(db: Any) -> None:
    """特殊股票触及盘口已给出的实际涨停价时，模拟成交不得再用板块默认比例。"""
    code = "600519.SH"
    quote = {**_quote(code, last=10.5, ask=10.5, bid=10.49), "last_close": 10.0,
             "up_stop": 10.5, "down_stop": 9.5}
    eng = _engine(db, quotes={code: quote}, signals={(code, "macd-cross"): _buy_signal(code, "macd-cross")})
    eng.add_route(code, "macd-cross")

    tick = eng.run_cycle("1d", force_window=True)

    assert tick["executed"] == [] and not eng.ledger.positions


# ── tick 撮合 ──

def test_execute_records_trade_time(db):
    """成交落库带**日内时刻**（trade_time）

    用途（2026-10-09）：同一天既买又卖时，日K上两个点重合看不出先后；
    分时图要靠日内时刻定位买卖点。实时撮合取当前时刻（NOW 固定 10:00）。
    """
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng.run_cycle("1d", force_window=True)
    row = db.execute("SELECT trade_time FROM sim_trade")[0]
    assert row["trade_time"] == "10:00"


def test_cycle_buys_on_signal(db):
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    r = eng.run_cycle("1d", force_window=True)
    assert len(r["executed"]) == 1
    assert r["executed"][0]["side"] == "buy"
    assert eng.ledger.snapshot()["position_count"] == 1


@pytest.mark.parametrize(("now", "observed", "allowed"), [
    ("202611030931", "20261030", False),
    ("202611030931", "20261102", True),
    ("202611020931", "20261030", True),
    ("202611021456", "20261030", True),
    ("202611021456", "20261102", False),
    ("202611021456", None, False),
])
def test_daily_fill_requires_previous_verified_day(
    db: Any, monkeypatch: pytest.MonkeyPatch, now: str, observed: str | None, allowed: bool,
) -> None:
    """周一接受上周五，周二缺周一时不能把上周信号搬过来，日内不得抢用当日收盘。"""
    code, key = "000001.SZ", "macd-cross"
    eng = _engine(db, signals={(code, key): _buy_signal(code, key)})
    eng._now = lambda: datetime.strptime(now, "%Y%m%d%H%M")
    days = tuple(datetime.strptime(day, "%Y%m%d").date() for day in ("20261030", "20261102", "20261103"))
    monkeypatch.setattr(eng._cal(), "verified_days", lambda: VerifiedTradingDays("test", days))
    eng.runner.observed[key] = observed
    eng.add_route(code, key)

    tick = eng.run_cycle("1d", force_window=True)

    assert bool(tick["executed"]) is allowed
    assert bool(db.execute("SELECT id FROM sim_trade")) is allowed
    if not allowed:
        assert "交易日" in tick["errors"][0]["error"]


@pytest.mark.parametrize(("clock", "observed", "allowed"), [
    ("0930", "20261004145900", False), ("0931", "20261005093000", True),
    ("1000", "20261005095800", False), ("1000", "20261005095900", True),
    ("1000", "20261005100000", False), ("1000", "20261005095901", False),
    ("1000", "202610050959", True), ("1000", None, False),
    ("1300", "20261005112900", False), ("1300", "20261005125900", False),
    ("1301", "20261005130000", True),
])
def test_minute_signal_only_fills_on_immediately_following_minute_of_same_session(
    db: Any, clock: str, observed: str | None, allowed: bool,
) -> None:
    """分时不得跨交易日、午休、缺口，也不能使用尚未收完的信号。"""
    code, key = "600519.SH", "intraday-t"
    eng = _engine(db, signals={(code, key): _buy_signal(code, key)})
    eng._now = lambda: NOW.replace(hour=int(clock[:2]), minute=int(clock[2:]))
    eng.runner.observed[key] = observed
    eng.add_route(code, key)

    tick = eng.run_cycle("1m", force_window=True)

    assert bool(tick["executed"]) is allowed
    if not allowed:
        assert "分钟" in tick["errors"][0]["error"]
        assert eng.ledger.snapshot()["position_count"] == 0


def test_stale_daily_gate_cannot_confirm_fresh_intraday_signal(db: Any) -> None:
    code, keys = "000001.SZ", ["macd-cross", "intraday-t"]
    eng = _engine(db, signals={(code, key): _buy_signal(code, key) for key in keys})
    eng.runner.observed["macd-cross"] = "20261003"
    eng.add_combo(code, keys, "or")

    tick = eng.run_cycle("1m", force_window=True)

    assert not tick["executed"]
    assert "交易日" in tick["errors"][0]["error"]


@pytest.mark.parametrize(("offset", "allowed"), [(-1, False), (0, True)])
def test_minute_fill_cannot_use_quote_before_the_signal_closed(db: Any, offset: int, allowed: bool) -> None:
    """即使报价还在三十秒有效期内，也不能用信号形成前的价格成交。"""
    code, key = "600513.SH", "opening-range"
    stamp = NOW.replace(tzinfo=BEIJING) + timedelta(seconds=offset)
    eng = _engine(db, quotes={code: {**_quote(code), "as_of": stamp.isoformat()}},
                  signals={(code, key): _buy_signal(code, key)})
    eng.add_route(code, key)

    result = eng.run_cycle("1m", force_window=True)

    assert bool(result["executed"]) is allowed
    if not allowed:
        assert "报价" in result["errors"][0]["error"]


@pytest.mark.parametrize(("mode", "allowed"), [("or", True), ("and", False)])
def test_unusable_member_cannot_cast_a_vote_or_hide_valid_or_signal(
    db: Any, monkeypatch: pytest.MonkeyPatch, mode: str, allowed: bool,
) -> None:
    """一条策略资料不足，仍要披露异常并保留同组其他成员的合法投票。"""
    code, first, second = "600519.SH", "macd-cross", "rsi-14"
    eng = _engine(db, signals={(code, first): _buy_signal(code, first)})
    eng.add_combo(code, [first, second], mode)
    original = eng.runner.evaluate

    def evaluate(route: Any, positions: dict) -> SignalEvaluation:
        if route.strategy_key == second:
            return SignalEvaluation("insufficient_data")
        return original(route, positions)

    monkeypatch.setattr(eng.runner, "evaluate", evaluate)

    result = eng.run_cycle("1d", force_window=True)

    assert bool(result["executed"]) is allowed
    assert "rsi-14" in result["errors"][0]["error"]


@pytest.mark.parametrize(("time", "delay", "allowed"), [
    ("100000", 30, True), ("100000", 31, False), ("105955", 6, False),
    ("112958", 3, False), ("145959", 1, False),
])
def test_time_rechecked_before_live_fill(db: Any, time: str, delay: int, allowed: bool) -> None:
    """行情有效期结束或评估跨分钟、跨时段时，该次撮合失效。"""
    code, key = "600513.SH", "opening-range"
    clock = [datetime.strptime("20261005" + time, "%Y%m%d%H%M%S")]

    def slow(*_: Any) -> Signal:
        clock[0] += timedelta(seconds=delay)
        return _buy_signal(code, key)

    eng = _clock_engine(db, clock, {(code, key): slow})
    eng.add_route(code, key)

    tick = eng.run_cycle("1m", force_window=True)

    assert bool(tick["executed"]) is allowed
    if not allowed:
        assert tick["errors"] and not db.execute("SELECT id FROM sim_trade")


def test_independent_and_combo_strategies_receive_only_own_positions(db: Any) -> None:
    """同股的独立仓、组合仓和独立条件单仓不得混入对方策略输入。"""
    code = "600519.SH"
    seen: dict[str, dict] = {}

    def record(route: Any, positions: dict) -> None:
        seen[route.strategy_key] = positions.get(code, {})

    keys = ["macd-cross", "rsi-14", "macd-box"]
    eng = _engine(db, signals={(code, key): record for key in keys})
    eng.add_route(code, keys[0])
    eng.add_combo(code, keys[1:], "or")
    combo = next(item["position_key"] for item in eng.list_routes() if item["mode"] == "combo")
    for key, amount in ((keys[0], 1000), (combo, 2000), ("cond:" + code, 3000)):
        eng.ledger.fill_buy(key, code, "", 10, amount=amount, trade_date=NOW.date())

    tick = eng.run_cycle("1d", force_window=True)

    assert not tick["executed"] and not tick["errors"]
    assert [seen[key]["qty"] for key in keys] == [100, 200, 200]
    assert seen[keys[0]]["cost"] == eng.ledger.positions[(keys[0], code)]["avg_price"]
    assert seen[keys[1]]["cost"] == eng.ledger.positions[(combo, code)]["avg_price"]


def test_rebuilt_market_invalidates_runner_without_clearing_simulated_account(
    db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实数据源切换时使用新实例，独立模拟账本不变。"""
    from client.services import data_source

    old, new = FakeMarket({}), FakeMarket({})
    active = [old]
    monkeypatch.setattr(data_source, "_manager_instance", SimpleNamespace(get_active=lambda: active[0]))
    eng = SimEngine(db=db, ledger=SimLedger(db=db), calendar=FakeCalendar(), now=lambda: NOW)
    eng.ledger.fill_buy("macd-cross", "600519.SH", "", 10, trade_date=NOW.date())
    before = eng.ledger.snapshot()
    assert eng.market is old and eng.runner.market is old

    active[0] = new

    assert eng.market is new and eng.runner.market is new
    assert eng.ledger.snapshot() == before


def test_market_replaced_while_evaluating_rejects_unfilled_signal(db: Any) -> None:
    """策略评估和成交之间若行情实例已换，旧盘口不得成交。"""
    code, key = "600519.SH", "macd-cross"

    def change(*_: Any) -> Signal:
        eng._market = FakeMarket({})
        return _buy_signal(code, key)

    eng = _engine(db, signals={(code, key): change})
    eng.add_route(code, key)

    result = eng.run_cycle("1d", force_window=True)

    assert not result["executed"] and "行情" in result["errors"][0]["error"]
    assert not db.execute("SELECT id FROM sim_trade")


def test_stale_held_price_blocks_new_buy_and_nav_but_allows_independent_sales(db: Any) -> None:
    """轮次中持仓估值超时，即使拟买入股票报价尚有效，仍须保护风险上限。"""
    clock = [NOW]
    fresh, aging, sold = "600513.SH", "600519.SH", "000001.SZ"
    key = "opening-range"
    quotes = {code: _quote(code) for code in (fresh, aging, sold)}
    quotes[aging]["as_of"] = (NOW - timedelta(seconds=25)).replace(tzinfo=BEIJING).isoformat()

    def slow(*_: Any) -> Signal:
        clock[0] += timedelta(seconds=6)
        return _buy_signal(fresh, key)

    eng = _clock_engine(db, clock, {(fresh, key): slow, (sold, key): _sig(SignalSide.SELL, sold, key)}, quotes)
    eng.add_route(fresh, key)
    eng.add_route(sold, key)
    for code in (aging, sold):
        eng.ledger.fill_buy(key, code, "", 10, trade_date=NOW.date() - timedelta(days=1))

    result = eng.run_cycle("1m", force_window=True)

    assert [(row["stock_code"], row["side"]) for row in result["executed"]] == [(sold, "sell")]
    assert result["errors"] and not db.execute("SELECT trade_date FROM sim_daily_nav")


@pytest.mark.parametrize("quote", [
    {},
    {"source": "tencent"},
    {"as_of": (NOW - timedelta(minutes=2)).replace(tzinfo=BEIJING).isoformat()},
])
def test_live_cycle_skips_missing_external_and_stale_quotes(db, quote: dict) -> None:
    code = "600519.SH"
    rows = {code: {**_quote(code), **quote}} if quote else {}
    eng = _engine(db, quotes=rows, signals={(code, "macd-cross"): _buy_signal(code, "macd-cross")})
    eng.add_route(code, "macd-cross")
    tick = eng.run_cycle("1d", force_window=True)
    assert tick["executed"] == []
    assert tick["errors"][0]["stock_code"] == code and "行情" in tick["errors"][0]["error"]


@pytest.mark.parametrize("unverified", [True, False])
def test_manual_tick_cannot_unfreeze_on_unverified_or_closed_dates(
    db: Any, monkeypatch: pytest.MonkeyPatch, unverified: bool,
) -> None:
    eng = _engine(db, trading=False)
    eng.ledger.fill_buy("macd-cross", "600519.SH", "", 10.0, trade_date=NOW.date() - timedelta(days=1))
    before = eng.ledger.snapshot()
    if unverified:
        monkeypatch.setattr(eng._cal(), "verified_days", lambda: VerifiedTradingDays("test", ()))

    result = eng.run_cycle("1m", force_window=True)

    assert result.get("skipped") == ("calendar_unverified" if unverified else "non_trading_day")
    assert result["executed"] == [] and eng.ledger.snapshot() == before
    assert not db.execute("SELECT trade_date FROM sim_daily_nav")


@pytest.mark.parametrize("bad", [{"ask_prices": [True]}, {"ask_prices": ["坏值"]},
                                {"bid_prices": [float("inf")]}, {"volume": float("nan")},
                                {"last_close": None}, {"last_close": 0}, {"last_close": False},
                                {"last_close": None, "up_stop": 11.0}, {"volume": None}])
def test_corrupt_book_cannot_stop_other_routes(db: Any, bad: dict) -> None:
    codes = ["600519.SH", "000001.SZ"]
    quotes = {code: _quote(code) for code in codes}
    quotes[codes[0]].update(bad)
    eng = _engine(db, quotes=quotes,
                  signals={(code, "macd-cross"): _buy_signal(code, "macd-cross") for code in codes})
    for code in codes:
        eng.add_route(code, "macd-cross")

    result = eng.run_cycle("1d", force_window=True)

    assert [t["stock_code"] for t in result["executed"]] == [codes[1]]
    assert [e["stock_code"] for e in result["errors"]] == [codes[0]]


def test_confirmed_limit_prices_without_prev_close(db: Any) -> None:
    code = "600519.SH"
    quote = {**_quote(code), "last_close": None, "up_stop": 11.0, "down_stop": 9.0}
    eng = _engine(db, quotes={code: quote}, signals={(code, "macd-cross"): _buy_signal(code, "macd-cross")})
    eng.add_route(code, "macd-cross")

    result = eng.run_cycle("1d", force_window=True)

    assert len(result["executed"]) == 1 and not result["errors"]


def test_unknown_held_price_blocks_buys_but_allows_a_verified_exit(db: Any) -> None:
    eng = _engine(db, signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross"),
                               ("000001.SZ", "macd-cross"): _sig(SignalSide.SELL, "000001.SZ", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng.add_route("000001.SZ", "macd-cross")
    for code in ("000001.SZ", "000002.SZ"):
        eng.ledger.fill_buy("macd-cross", code, "", 10.0, trade_date=NOW.date() - timedelta(days=1))

    result = eng.run_cycle("1d", force_window=True)

    assert [(t["stock_code"], t["side"]) for t in result["executed"]] == [("000001.SZ", "sell")]
    assert "暂停买入" in result["errors"][-1]["error"]
    assert db.execute("SELECT trade_date FROM sim_daily_nav") == []


def test_invalid_account_capital_cannot_fund_a_buy(db: Any) -> None:
    eng = _engine(db, signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng._rules = {"account_capital": 0}
    eng.add_route("600519.SH", "macd-cross")

    result = eng.run_cycle("1d", force_window=True)

    assert not result["executed"] and "风险资本" in result["errors"][0]["error"]


def test_exact_single_position_cap_allows_buy(db: Any) -> None:
    """已有 10 元加 1 万元预算恰等于 2 万风险资本的 50.05%。"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH", 0.1, 0.1, 0.1)},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng._rules = {"account_capital": 20000}
    eng.ledger.fill_buy("other", "600519.SH", "", 0.1, amount=10)
    eng.add_route("600519.SH", "macd-cross", max_position_pct=0.5005)

    result = eng.run_cycle("1d", force_window=True)

    assert len(result["executed"]) == 1


def test_precise_condition_fraction_buys_exactly_one_lot(db: Any) -> None:
    """条件单预算 1.13% × 10000 为 113 元，单价 1.13 恰好可以买一手。"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH", 1.13, 1.13, 1.13)})
    signal = _buy_signal("600519.SH", "condition-order", 1.13, qty_pct=1.13)
    from client.services.sim_condition_orders import add_condition_order

    order = add_condition_order("600519.SH", "buy", "breakout", 1.13, qty_pct=0.0113)
    try:
        result = eng._execute("cond:600519.SH", "600519.SH", "", signal, eng._fetch_prices(["600519.SH"]),
                              NOW.date(), "cond", broadcast=False, condition_id=order["id"])
        assert result is not None and result["qty"] == 100
    finally:
        db.execute_update("DELETE FROM trade_sim_condition_order WHERE id=%s", (order["id"],))


def test_cycle_dedup_same_bar(db):
    """同一 bar 重复 tick 不重复成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 0


def test_cycle_idempotent_after_restart(db):
    """清空内存去重集合（模拟重启）后重跑，仍靠 sim_trade 唯一键兜底不重复成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1
    eng._fired.clear()   # 模拟重启丢内存态
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 0


def test_cycle_skips_non_trading_day(db):
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")},
                  trading=False)
    eng.add_route("600519.SH", "macd-cross")
    assert eng.run_cycle("1m")["executed"] == []   # 非交易日（未 force）


def test_timeframe_routing(db):
    """1m cycle 只处理分时策略，1d cycle 只处理日线策略"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH"), "000001.SZ": _quote("000001.SZ")},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross"),
                           ("000001.SZ", "intraday-t"): _buy_signal("000001.SZ", "intraday-t")})
    eng.add_route("600519.SH", "macd-cross")     # 1d
    eng.add_route("000001.SZ", "intraday-t")     # 1m
    r1m = eng.run_cycle("1m", force_window=True)
    assert [x["stock_code"] for x in r1m["executed"]] == ["000001.SZ"]
    r1d = eng.run_cycle("1d", force_window=True)
    assert [x["stock_code"] for x in r1d["executed"]] == ["600519.SH"]


def test_cycle_error_isolation(db):
    """单条清单评估异常不阻断其余条目"""
    def boom(route, positions):
        raise RuntimeError("策略炸了")

    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH"), "000001.SZ": _quote("000001.SZ")},
                  signals={("600519.SH", "macd-cross"): boom,
                           ("000001.SZ", "macd-cross"): _buy_signal("000001.SZ", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng.add_route("000001.SZ", "macd-cross")
    r = eng.run_cycle("1d", force_window=True)
    assert len(r["executed"]) == 1
    assert len(r["errors"]) == 1


def test_price_fallback_to_last(db):
    """无盘口时买入回退最新价"""
    q = {"code": "600519.SH", "name": "x", "last_price": 10.0, "last_close": 10.0, "volume": 200,
         "ask_prices": [], "bid_prices": []}
    eng = _engine(db, quotes={"600519.SH": q},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    r = eng.run_cycle("1d", force_window=True)
    assert r["executed"][0]["price"] == 10.0


def test_sell_uses_bid_price(db):
    """卖出用买一价成交"""
    # 先建可卖持仓
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH", last=11.0, ask=11.1, bid=10.9)},
                  signals={("600519.SH", "macd-cross"): _buy_signal("600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng.run_cycle("1d", force_window=True)
    eng._fired.clear()
    eng.runner.signals[("600519.SH", "macd-cross")] = Signal(
        side=SignalSide.SELL, stock_code="600519.SH", price=11.0, strategy_key="macd-cross")
    eng._now = lambda: datetime(2026, 10, 6, 10, 1)   # 次日：T+1 解冻后可卖
    r = eng.run_cycle("1d", force_window=True)
    assert r["executed"][0]["side"] == "sell"
    assert r["executed"][0]["price"] == 10.9   # 买一


# ── 组合模式（一股票多策略协同一仓）──

def _sig(side, code, sk, qty_pct=None):
    return Signal(side=side, stock_code=code, price=10.0, strategy_key=sk,
                  qty_pct=qty_pct, reason="t")


def test_add_combo_creates_group(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    assert res["group_key"]
    items = eng.list_routes()
    assert len(items) == 1
    it = items[0]
    assert it["mode"] == "combo"
    assert it["combine"] == "and"
    assert sorted(s["key"] for s in it["strategies"]) == ["macd-cross", "rsi-14"]
    assert it["position_key"] == f"g:{res['group_key']}"


def test_add_combo_allows_mixed_timeframe(db):
    """组合允许混合日K+分时（日K作方向门、分时作择时）"""
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "intraday-t"], "or")
    assert res["group_key"]


def test_add_combo_rejects_duplicate_in_group(db):
    eng = _engine(db)
    with pytest.raises(ValueError):
        eng.add_combo("600519.SH", ["macd-cross", "macd-cross"], "or")


def test_add_combo_rejects_already_mounted(db):
    eng = _engine(db)
    eng.add_route("600519.SH", "macd-cross")
    with pytest.raises(ValueError):
        eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")


def test_remove_combo(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    assert eng.remove_combo(res["group_key"]) is True
    assert eng.list_routes() == []


def test_set_combo_enabled(db):
    eng = _engine(db)
    res = eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    assert eng.set_combo_enabled(res["group_key"], False) is True
    assert eng.list_routes()[0]["enabled"] is False


def test_combo_or_any_buy_triggers_one_position(db):
    """OR：A 买、B 不动 → 成交一仓（仓位键=组）"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    r = eng.run_cycle("1d", force_window=True)
    assert len(r["executed"]) == 1
    assert r["executed"][0]["strategy_key"].startswith("g:")   # 仓位键=组
    assert eng.ledger.snapshot()["position_count"] == 1         # 只一仓


def test_combo_or_sell_priority(db):
    """OR：A 买、B 卖 → sell 优先（无仓被拒，证明走 sell 分支）"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "rsi-14"): _sig(SignalSide.SELL, "600519.SH", "rsi-14")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    assert eng.run_cycle("1d", force_window=True)["executed"] == []


def test_combo_and_requires_all(db):
    """AND：A 买、B 不动 → 不动"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    assert eng.run_cycle("1d", force_window=True)["executed"] == []


def test_combo_and_all_buy(db):
    """AND：A、B 都买 → 买一仓"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "rsi-14"): _sig(SignalSide.BUY, "600519.SH", "rsi-14")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1


def test_combo_and_buy_sell_no_action(db):
    """AND：A 买、B 卖 → 不动"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "rsi-14"): _sig(SignalSide.SELL, "600519.SH", "rsi-14")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "and")
    assert eng.run_cycle("1d", force_window=True)["executed"] == []


def test_independent_and_combo_coexist(db):
    """独立项与组合项共存，各得其仓、互不干扰"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH"), "000001.SZ": _quote("000001.SZ")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "rsi-14"): _sig(SignalSide.BUY, "600519.SH", "rsi-14"),
                           ("000001.SZ", "ma-crossover"): _sig(SignalSide.BUY, "000001.SZ", "ma-crossover")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")   # 组合
    eng.add_route("000001.SZ", "ma-crossover")                    # 独立
    r = eng.run_cycle("1d", force_window=True)
    assert len(r["executed"]) == 2
    keys = {e["strategy_key"] for e in r["executed"]}
    assert "ma-crossover" in keys                  # 独立项仓位键=策略 key
    assert any(k.startswith("g:") for k in keys)   # 组合项仓位键=组
    assert eng.ledger.snapshot()["position_count"] == 2


def test_combo_dedup_same_bar(db):
    """组合项同 bar 重复 tick 不重复成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_combo("600519.SH", ["macd-cross", "rsi-14"], "or")
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 0


def test_market_stoploss_blocks_buy(db):
    """组合级风控：大盘止损触发 → 拦截买入（spec 06-01）"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng._rules = {"market_stoploss": {"enabled": True, "index_code": "000300.SH",
                                      "lookback_days": 5, "threshold_pct": -8.0},
                  "total_position_cap": 0.9, "daily_loss_circuit_pct": 0.05}
    eng._index_closes = lambda code, lb: [100.0] * lb + [88.0]   # 指数跌 12%
    result = eng.run_cycle("1d", force_window=True)
    assert not result["executed"] and not result["errors"]


def test_market_data_failure_only_blocks_buy(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = _engine(db, signals={
        ("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
        ("000001.SZ", "macd-cross"): _sig(SignalSide.SELL, "000001.SZ", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng.add_route("000001.SZ", "macd-cross")
    eng.ledger.fill_buy("macd-cross", "000001.SZ", "", 10, trade_date=NOW.date() - timedelta(days=1))
    eng._rules = {"market_stoploss": {"enabled": True, "lookback_days": 2}}
    monkeypatch.setattr(eng, "_index_closes", lambda code, lb: [100, 100])

    result = eng.run_cycle("1d", force_window=True)

    assert [t["side"] for t in result["executed"]] == ["sell"]
    assert "大盘止损" in result["errors"][0]["error"]


def test_live_index_uses_previous_verified_session(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = _engine(db)
    dates = tuple(NOW.date() - timedelta(days=i) for i in (5, 3, 0))
    monkeypatch.setattr(eng._cal(), "verified_days", lambda: VerifiedTradingDays("test", dates), raising=False)
    candle = {"dates": [d.strftime("%Y%m%d") for d in dates], "close": [100, 92, 104]}
    monkeypatch.setattr(eng.market, "get_kline", lambda *a, **kw: candle, raising=False)

    assert eng._index_closes("000300.SH", 1) == [100, 92]
    candle["close"] = "123"
    with pytest.raises(ValueError):
        eng._index_closes("000300.SH", 1)
    candle["close"] = [100, 92, 104]
    candle["dates"][1] = "20261001"
    with pytest.raises(ValueError):
        eng._index_closes("000300.SH", 1)


@pytest.mark.parametrize(("price", "trigger"), [(2.36, False), (2.35, True), (2.34, True)])
def test_stop_at_exact_price(db: Any, price: float, trigger: bool) -> None:
    eng = _engine(db)
    item = {"position_key": "k", "stock_code": "600519.SH", "stop_loss_pct": 0.06}
    eng.ledger.positions[("k", "600519.SH")] = {"qty": 100, "avg_price": 2.50}

    signal = eng._stop_loss_signal(item, {"600519.SH": {"sell": price}})

    assert (signal is not None) is trigger


@pytest.mark.parametrize("frame", ["1d", "1m"])
def test_nav_after_all_condition_fills(db: Any, monkeypatch: pytest.MonkeyPatch, frame: str) -> None:
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")})
    eng.add_route("600519.SH", "macd-cross")

    def conditions(*args: Any, **kwargs: Any) -> list[dict]:
        fill = eng.ledger.fill_buy("cond:600519.SH", "600519.SH", "", 10, trade_date=NOW.date())
        assert fill
        return [fill]

    monkeypatch.setattr(eng, "_check_condition_orders", conditions)

    result = eng.run_cycle(frame, force_window=True)

    assert not result["errors"]
    nav, = db.execute("SELECT total_asset,market_value FROM sim_daily_nav")
    assert float(nav["market_value"]) == 10000
    assert float(nav["total_asset"]) == eng.ledger.snapshot()["total_pnl"]


def test_live_next_buy_checks_current_valuation_at_exact_cap(db: Any) -> None:
    """首笔按 10.01 买入 900 股，按最新价 10 计 9000 元，后一笔预算正好达到上限。"""
    codes = ("600519.SH", "000001.SZ")
    key = "macd-cross"
    eng = _engine(db, quotes={code: _quote(code, ask=10.01) for code in codes},
                  signals={(code, key): _buy_signal(code, key) for code in codes})
    eng._rules = {"account_capital": 100000, "total_position_cap": .19}
    for code in codes:
        eng.add_route(code, key)

    result = eng.run_cycle("1d", force_window=True)

    assert not result["errors"]
    assert [(row["stock_code"], row["qty"], row["price"]) for row in result["executed"]] == [
        (code, 900, 10.01) for code in codes
    ]
    assert eng.ledger.snapshot()["market_value"] == 18000


@pytest.mark.parametrize(("last", "ask", "bid", "side", "native_limits", "allowed"), [
    (11, 0, 11, SignalSide.BUY, True, False),
    (11, 0, 11, SignalSide.SELL, True, True),
    (9, 9, 0, SignalSide.SELL, True, False),
    (9, 9, 0, SignalSide.BUY, True, True),
    (10, 10, 10, SignalSide.BUY, False, True),
    (11.2, 11.21, 11.19, SignalSide.SELL, False, True),
    (8.8, 8.81, 8.79, SignalSide.BUY, False, True),
])
def test_limit_book_preserves_one_sided_limits_and_special_sessions(
    db: Any, last: float, ask: float, bid: float, side: SignalSide, native_limits: bool, allowed: bool,
) -> None:
    """保留合法单边行情，不能把常规前收推算的上下限当特殊交易日实际边界。"""
    code, key = "000001.SZ", "macd-cross"
    quote = {**_quote(code, last=last, ask=ask, bid=bid), "last_close": 10}
    if native_limits:
        quote.update(up_stop=11, down_stop=9)
    eng = _engine(db, quotes={code: quote}, signals={(code, key): _sig(side, code, key)})
    eng.add_route(code, key)
    if side is SignalSide.SELL:
        eng.ledger.fill_buy(key, code, "", 10, trade_date=NOW.date() - timedelta(days=1))

    result = eng.run_cycle("1d", force_window=True)

    assert not result["errors"]
    assert bool(result["executed"]) is allowed
    if allowed:
        assert result["executed"][0]["price"] == (ask if side is SignalSide.BUY else bid)


def test_market_stoploss_off_allows_buy(db):
    """大盘止损未启用 → 正常买入"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    eng._index_closes = lambda code, lb: [100.0, 88.0]   # 即使大跌，未启用也不拦
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1


# ── 自动分层：日K门控 + 分时择时 ──

def test_daily_phase_ok_open_close(monkeypatch):
    eng = SimEngine.__new__(SimEngine)
    eng._sim_cfg = {"daily_fill_at": "open"}
    assert eng._daily_phase_ok(datetime(2026, 10, 5, 9, 32)) is True
    assert eng._daily_phase_ok(datetime(2026, 10, 5, 14, 57)) is False
    eng._sim_cfg = {"daily_fill_at": "close"}
    assert eng._daily_phase_ok(datetime(2026, 10, 5, 14, 57)) is True
    assert eng._daily_phase_ok(datetime(2026, 10, 5, 9, 32)) is False


@pytest.mark.parametrize("code", ["600519.SH", "000001.SZ"])
@pytest.mark.parametrize(("at", "frame", "manual", "allowed"), [
    ("145659", "1d", False, True),
    ("145700", "1d", False, False),
    ("145700", "1d", True, False),
    ("145700", "1m", False, False),
    ("145900", "1d", True, False),
    ("145959", "1m", True, False),
    ("150000", "1d", True, False),
])
def test_sh_sz_live_depth_stops_at_closing_auction(
    db: Any, code: str, at: str, frame: str, manual: bool, allowed: bool,
) -> None:
    """沪深收盘集合竞价不按连续盘口成交，手动推进和日线补跑共用同一边界。"""
    key = "macd-cross" if frame == "1d" else "intraday-t"
    now = NOW.replace(hour=int(at[:2]), minute=int(at[2:4]), second=int(at[4:]))
    eng = _clock_engine(db, [now], {(code, key): _buy_signal(code, key)}, {code: _quote(code)})
    eng._sim_cfg = {"daily_fill_at": "close"}
    eng.add_route(code, key)

    result = eng.run_cycle(frame, force_window=manual)

    assert bool(result["executed"]) is allowed
    assert bool(db.execute("SELECT id FROM sim_trade")) is allowed
    if not allowed:
        assert not db.execute("SELECT trade_date FROM sim_daily_nav")
        if at < "150000":
            assert any("收盘集合竞价" in issue["error"] for issue in result["errors"])


def test_slow_daily_eval_cannot_fill_using_last_continuous_book(db: Any) -> None:
    """14:56:59 的报价仅一秒后也可能已经进入收盘集合竞价。"""
    code, key = "600513.SH", "macd-cross"
    clock = [NOW.replace(hour=14, minute=56, second=59)]

    def finish_during_auction(*_: Any) -> Signal:
        clock[0] += timedelta(seconds=1)
        return _buy_signal(code, key)

    eng = _clock_engine(db, clock, {(code, key): finish_during_auction})
    eng._sim_cfg = {"daily_fill_at": "close"}
    eng.add_route(code, key)

    result = eng.run_cycle("1d")

    assert not result["executed"] and any("收盘集合竞价" in e["error"] for e in result["errors"])
    assert not db.execute("SELECT id FROM sim_trade")
    assert not db.execute("SELECT trade_date FROM sim_daily_nav")


def test_daily_only_item_fills_in_daily_cycle(db):
    """只挂日K策略 → 日K cycle 成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross")})
    eng.add_route("600519.SH", "macd-cross")
    assert len(eng.run_cycle("1d", force_window=True)["executed"]) == 1
    assert eng.run_cycle("1m", force_window=True)["executed"] == []   # 无分时策略


def test_mixed_gate_allows_when_same_direction(db):
    """日K买 + 分时买 → 分时 cycle 成交（日K门控通过）"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "intraday-t"): _sig(SignalSide.BUY, "600519.SH", "intraday-t")})
    eng.add_combo("600519.SH", ["macd-cross", "intraday-t"], "or")
    assert len(eng.run_cycle("1m", force_window=True)["executed"]) == 1


def test_mixed_gate_blocks_when_daily_no_signal(db):
    """日K不出信号（门关）→ 分时即使有信号也不成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "intraday-t"): _sig(SignalSide.BUY, "600519.SH", "intraday-t")})
    eng.add_combo("600519.SH", ["macd-cross", "intraday-t"], "or")
    assert eng.run_cycle("1m", force_window=True)["executed"] == []


def test_mixed_gate_blocks_direction_mismatch(db):
    """日K买、分时卖 → 方向不一致，不成交"""
    eng = _engine(db, quotes={"600519.SH": _quote("600519.SH")},
                  signals={("600519.SH", "macd-cross"): _sig(SignalSide.BUY, "600519.SH", "macd-cross"),
                           ("600519.SH", "intraday-t"): _sig(SignalSide.SELL, "600519.SH", "intraday-t")})
    eng.add_combo("600519.SH", ["macd-cross", "intraday-t"], "or")
    assert eng.run_cycle("1m", force_window=True)["executed"] == []


# ── 路由风控（spec 06-01）──

def test_single_position_cap_blocks_second_buy(db):
    """单股仓位上限：默认 15% × 10 万风险资本 → 第 2 笔 1 万元买入被拦截。"""
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "opening-range"): _sig(SignalSide.BUY, "600513.SH", "opening-range")})
    eng._rules = {
        "account_capital": 100000.0, "total_position_cap": 1.0,
        "daily_loss_circuit_pct": 0.05,
        "market_stoploss": {"enabled": False},
    }
    eng.add_route("600513.SH", "opening-range", "测试股", max_position_pct=0.15)

    assert len(eng.run_cycle("1m", force_window=True)["executed"]) == 1
    clock[0] = datetime(2026, 10, 5, 10, 5)
    assert eng.run_cycle("1m", force_window=True)["executed"] == []


def test_route_stop_loss_forces_sell_next_day(db):
    """价格跌破成本 8% 时，即使策略无卖出信号也由路由止损强制平仓。"""
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "opening-range"): _sig(SignalSide.BUY, "600513.SH", "opening-range")})
    eng._rules = {
        "account_capital": 100000.0, "total_position_cap": 1.0,
        "daily_loss_circuit_pct": 0.05,
        "market_stoploss": {"enabled": False},
    }
    eng.add_route("600513.SH", "opening-range", "测试股", max_position_pct=1.0, stop_loss_pct=0.08)
    assert len(eng.run_cycle("1m", force_window=True)["executed"]) == 1

    eng.runner.signals[("600513.SH", "opening-range")] = None
    eng.market.quotes["600513.SH"] = _quote("600513.SH", last=9.0, ask=9.1, bid=8.9)
    clock[0] = datetime(2026, 10, 6, 10, 0)
    result = eng.run_cycle("1m", force_window=True)

    assert len(result["executed"]) == 1
    assert result["executed"][0]["side"] == "sell"
    assert "路由止损" in result["executed"][0]["reason"]


def test_priority_orders_high_priority_first_under_total_cap(db):
    """总仓不足时按 priority 降序执行：高优先级先占用预算。"""
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "opening-range"): _sig(SignalSide.BUY, "600513.SH", "opening-range"),
        ("600519.SH", "opening-range"): _sig(SignalSide.BUY, "600519.SH", "opening-range")},
        quotes={"600513.SH": _quote("600513.SH"), "600519.SH": _quote("600519.SH")})
    eng._rules = {
        "account_capital": 15000.0, "total_position_cap": 0.9,
        "daily_loss_circuit_pct": 0.05,
        "market_stoploss": {"enabled": False},
    }
    eng.add_route("600513.SH", "opening-range", "低优先级", priority=0, max_position_pct=1.0)
    eng.add_route("600519.SH", "opening-range", "高优先级", priority=4, max_position_pct=1.0)

    result = eng.run_cycle("1m")
    assert [e["stock_code"] for e in result["executed"]] == ["600519.SH"]


# ── 1m 实时 tick 的同向冷却 ──

def _clock_engine(db, clock, signals, quotes=None):
    """可推进时钟的引擎（冷却按分钟差判定，需要能改变 now）"""
    market = FakeMarket(quotes or {"600513.SH": _quote("600513.SH")})
    market.clock = lambda: clock[0]
    runner = FakeRunner(signals)
    runner.clock = market.clock
    return SimEngine(
        db=db, ledger=SimLedger(db=db), runner=runner,
        market=market, calendar=FakeCalendar(True), now=lambda: clock[0])


def test_intraday_cooldown_blocks_repeat_same_side(db):
    """同向冷却：距上次同向成交不足 debounce_bars 分钟则拒单

    回归背景（2026-10-08 实测）：模拟盘每分钟 tick 都重建策略实例，策略内部的
    `_last_buy_date`（intraday-t debounce_bars=15）每轮从 None 开始 → 防重复
    完全失效，实测 14:08 与 14:10 相隔 2 分钟同向买入。冷却上移到引擎兜住。
    """
    # Arrange
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "intraday-t"): _sig(SignalSide.BUY, "600513.SH", "intraday-t")})
    eng.add_route("600513.SH", "intraday-t", "测试股", max_position_pct=1.0)

    # Act 1：首轮成交
    r1 = eng.run_cycle("1m", force_window=True)
    # Act 2：5 分钟后（< debounce_bars=15）
    clock[0] = datetime(2026, 10, 5, 10, 5)
    r2 = eng.run_cycle("1m", force_window=True)
    # Act 3：20 分钟后（>= 15）
    clock[0] = datetime(2026, 10, 5, 10, 20)
    r3 = eng.run_cycle("1m", force_window=True)

    # Assert
    assert len(r1["executed"]) == 1
    assert r2["executed"] == []
    assert len(r3["executed"]) == 1


def test_intraday_cooldown_is_per_stock_and_route(db):
    """冷却按 (挂载项, 股票, 方向) 独立：同一时钟下 A 股冷却不牵连后挂的 B 股"""
    # Arrange
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "intraday-t"): _sig(SignalSide.BUY, "600513.SH", "intraday-t"),
        ("600519.SH", "intraday-t"): _sig(SignalSide.BUY, "600519.SH", "intraday-t")},
        quotes={"600513.SH": _quote("600513.SH"), "600519.SH": _quote("600519.SH")})
    eng.add_route("600513.SH", "intraday-t", "甲")

    # Act
    assert len(eng.run_cycle("1m", force_window=True)["executed"]) == 1
    eng.add_route("600519.SH", "intraday-t", "乙")
    clock[0] = datetime(2026, 10, 5, 10, 5)
    r = eng.run_cycle("1m", force_window=True)

    # Assert：甲仍在冷却期被拒，乙首轮照常成交
    assert [e["stock_code"] for e in r["executed"]] == ["600519.SH"]


def test_intraday_without_debounce_param_is_not_cooled(db):
    """未声明 debounce_bars 的 1m 策略（opening-range 等）不参与冷却"""
    # Arrange
    clock = [datetime(2026, 10, 5, 10, 0)]
    eng = _clock_engine(db, clock, {
        ("600513.SH", "opening-range"): _sig(SignalSide.BUY, "600513.SH", "opening-range")})
    eng.add_route("600513.SH", "opening-range", "测试股", max_position_pct=1.0)

    # Act
    r1 = eng.run_cycle("1m", force_window=True)
    clock[0] = datetime(2026, 10, 5, 10, 5)
    r2 = eng.run_cycle("1m", force_window=True)

    # Assert
    assert len(r1["executed"]) == 1
    assert len(r2["executed"]) == 1
