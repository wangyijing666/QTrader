"""SimEngine.replay 历史重演测试（阶段 2：日线路径）

覆盖：从挂载项起始日逐交易日重演产出成交与净值；reset 清空旧账本；
无起始日回落到最早交易日；停牌/一字涨停当日不成交。
（K 线通过 monkeypatch `_replay_kline` 注入合成数据，策略走真实 backtrader。）
"""
import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from client.services.backtrader_engine import BacktraderEngine
from client.services.local_db import get_db
from client.services.sim_engine import SimEngine
from client.services.sim_ledger import SimLedger
from client.services.trading_calendar import VerifiedTradingDays

_TABLES = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav",
           "sim_trading_strategy")


@pytest.fixture
def db():
    d = get_db("live")
    for t in _TABLES:
        d.execute_update(f"DELETE FROM {t}")
    yield d
    for t in _TABLES:
        d.execute_update(f"DELETE FROM {t}")


def _kline(closes, volumes=None):
    d0 = datetime.date(2026, 1, 1)
    dates = [(d0 + datetime.timedelta(days=i)).strftime("%Y%m%d")
             for i in range(len(closes))]
    vols = volumes if volumes is not None else [1e6] * len(closes)
    return {"dates": dates, "open": list(closes),
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "close": list(closes), "volume": list(vols)}


def _rising(n=100):
    """先跌后涨，触发双均线金叉买入"""
    return [10 - i * 0.05 for i in range(40)] + [8 + i * 0.2 for i in range(n - 40)]


def _engine(db: Any) -> SimEngine:
    """测试行情按连续自然日编排，同步注入对应的开市日历，不依赖本机日历文件。"""
    days = tuple(datetime.date(2025, 12, 31) + datetime.timedelta(days=i) for i in range(366))
    return SimEngine(db=db, ledger=SimLedger(db=db),
                     calendar=SimpleNamespace(verified_days=lambda: VerifiedTradingDays("test", days)),
                     now=lambda: datetime.datetime(2026, 10, 5, 10, 0))


def _patch_kline(monkeypatch, closes, volumes=None):
    monkeypatch.setattr(
        SimEngine, "_replay_kline",
        staticmethod(lambda code, end_date=None: _kline(closes, volumes)))


def test_replay_daily_produces_trades_and_nav(db, monkeypatch):
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, _rising())
    r = eng.replay(reset=True)
    assert r["days"] > 0
    assert len(r["trades"]) >= 1
    assert eng.ledger.snapshot()["position_count"] >= 1
    rows = db.execute("SELECT trade_date FROM sim_daily_nav")
    assert len(rows) == r["days"]
    # 成交写的是历史日期（非今天）
    tdate = db.execute("SELECT DISTINCT trade_date FROM sim_trade")[0]["trade_date"]
    assert tdate != datetime.date.today()


def test_replay_reset_clears_previous_state(db, monkeypatch):
    eng = _engine(db)
    eng.ledger.fill_buy("old-strategy", "000001.SZ", "旧", 10.0)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, _rising())
    eng.replay(reset=True)
    assert ("old-strategy", "000001.SZ") not in eng.ledger.positions


def test_replay_no_start_date_uses_all(db, monkeypatch):
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover")   # 无起始日
    _patch_kline(monkeypatch, _rising())
    r = eng.replay(reset=True)
    assert r["days"] > 0
    assert len(r["trades"]) >= 1


def test_replay_suspended_day_skips(db, monkeypatch):
    """成交量全 0（停牌）→ 当日不成交"""
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, _rising(), volumes=[0] * 100)
    r = eng.replay(reset=True)
    assert r["trades"] == []
    assert eng.ledger.snapshot()["position_count"] == 0


def test_replay_empty_routes(db):
    eng = _engine(db)
    r = eng.replay(reset=True)
    assert r["days"] == 0
    assert r["trades"] == []


def test_replay_daily_archive_is_tdx_only_and_respects_cutoff(db: Any) -> None:
    """来源混合时与当前市场日线链路一致，保留截止日，不使用更晚一日的价格。"""
    code = "699995.SH"
    inserted: list[int] = []
    try:
        for day, source in (("20261109", "tdx"), ("20261110", "qmt_http"), ("20261111", "tdx")):
            inserted.append(db.execute_insert(
                "INSERT INTO trade_stock_daily (stock_code, trade_date, open_price, high_price, low_price, "
                "close_price, volume, data_source) VALUES (%s,%s,10,10.1,9.9,10,100,%s)", (code, day, source)))

        kline = SimEngine._replay_kline(code, "2026-11-10")

        assert kline is not None and kline["dates"] == ["20261109"]
    finally:
        for row_id in inserted:
            db.execute_update("DELETE FROM trade_stock_daily WHERE id=%s", (row_id,))


@pytest.mark.parametrize("hour", [10, 15])
def test_replay_accepts_current_day_only_after_close(
    db: Any, monkeypatch: pytest.MonkeyPatch, hour: int,
) -> None:
    eng = _engine(db)
    eng._now = lambda: datetime.datetime(2026, 1, 2, hour)
    eng.add_route("600519.SH", "ma-crossover")
    _patch_kline(monkeypatch, _flat(2))
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    if hour < 15:
        assert result["reset"] is False and "收盘" in result["error"]
    else:
        assert len(result["trades"]) == 1


# ── 分时策略回放（阶段 3）──

def _flat(n):
    return [10.0] * n


def test_replay_intraday_matches(db, monkeypatch):
    """分时挂载项：注入当日 bar 信号 → 按分时撮合成交"""
    from client.domain.models import Signal, SignalSide
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t", start_date="2026-01-01")
    _patch_kline(monkeypatch, _flat(60))

    def fake_build(self, code, m1, bars, start, end_ymd, loader, errors, mode="or"):
        d = sorted(bars.keys())[10]
        sig = Signal(side=SignalSide.BUY, stock_code=code, price=10.0,
                     strategy_key="intraday-t")
        return {d: [(f"{d}093500", sig)]}, {d: {"pre_close": 10.0, "quotes": {f"{d}093500": (10.0, 100)}}}

    monkeypatch.setattr(SimEngine, "_build_intraday_sigs", fake_build)
    r = eng.replay(reset=True)
    assert len(r["trades"]) == 1
    assert r["trades"][0]["side"] == "buy"
    assert eng.ledger.snapshot()["position_count"] == 1


def test_replay_intraday_no_data_skips(db, monkeypatch):
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t", start_date="2026-01-01")
    _patch_kline(monkeypatch, _flat(60))
    monkeypatch.setattr(SimEngine, "_build_intraday_sigs",
                        lambda self, *a, **k: ({}, {}))
    r = eng.replay(reset=True)
    assert r["trades"] == []


def test_replay_daily_records_fill_time_by_rule(db, monkeypatch):
    """重演日K成交：日内时刻按 daily_fill_at 规则（默认开盘=09:30）

    重演的成交日期是历史日，但**日内时点**由成交规则决定（日K策略在开盘/尾盘
    窗口成交），分时图据此定位买卖点。
    """
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, _rising())
    r = eng.replay(reset=True)
    assert r["trades"]
    rows = db.execute("SELECT trade_time FROM sim_trade")
    assert {row["trade_time"] for row in rows} == {"09:30"}


def test_replay_daily_close_keeps_actual_closing_price_and_time(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """实时尾盘调度提前不改变历史日线的收盘成交时点和价格。"""
    eng = _engine(db)
    eng._sim_cfg = {"daily_fill_at": "close"}
    eng._now = lambda: datetime.datetime(2026, 10, 5, 14, 57)
    eng.add_route("000001.SZ", "ma-crossover")
    bars = _kline([10, 10.2])
    bars["open"][1] = 10.15
    monkeypatch.setattr(eng, "_replay_kline", lambda code, end_date=None: bars)
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay(start_date="2026-01-02")

    assert not result["errors"] and len(result["trades"]) == 1
    row = db.execute("SELECT trade_time,price FROM sim_trade")[0]
    assert row["trade_time"] == "15:00" and float(row["price"]) == 10.2


def test_replay_intraday_records_bar_time(db, monkeypatch):
    """重演分时成交：日内时刻取信号 bar 的时间（09:35 的 bar → 09:35）"""
    from client.domain.models import Signal, SignalSide
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t", start_date="2026-01-01")
    _patch_kline(monkeypatch, _flat(60))

    def fake_build(self, code, m1, bars, start, end_ymd, loader, errors, mode="or"):
        d = sorted(bars.keys())[10]
        sig = Signal(side=SignalSide.BUY, stock_code=code, price=10.0,
                     strategy_key="intraday-t")
        return {d: [(f"{d}093500", sig)]}, {d: {"pre_close": 10.0, "quotes": {f"{d}093500": (10.0, 100)}}}

    monkeypatch.setattr(SimEngine, "_build_intraday_sigs", fake_build)
    r = eng.replay(reset=True)
    assert len(r["trades"]) == 1
    row = db.execute("SELECT trade_time FROM sim_trade")[0]
    assert row["trade_time"] == "09:35"


# ── 口径与并发守卫（审查修复）──

def test_replay_executes_signal_next_trading_day(db, monkeypatch):
    """T 日（收盘后算出的）信号 → T+1 交易日成交，不允许当日成交（前视）"""
    from client.services.backtrader_engine import BacktraderEngine
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, [10.0] * 30)   # 20260101..20260130
    sig_day = "20260106"
    monkeypatch.setattr(
        BacktraderEngine, "run",
        lambda self, *a, **k: {"signals": [
            {"date": sig_day, "signal": "buy", "price": 10.0, "reason": "t"}]})
    r = eng.replay(reset=True)
    assert len(r["trades"]) == 1
    assert r["trades"][0]["trade_date"] == "20260107"   # 信号日的下一 bar 日
    row = db.execute("SELECT trade_date FROM sim_trade")[0]
    assert row["trade_date"].strftime("%Y%m%d") == "20260107"


def test_replay_rejects_when_running(db):
    """重演进行中再次触发 → RuntimeError（API 层转 409）"""
    eng = _engine(db)
    eng._replay_state = {"running": True}
    with pytest.raises(RuntimeError):
        eng.replay(reset=False)


def test_replay_running_flag_and_fired_cleared(db, monkeypatch):
    """重演全程 running=True（实时 tick 跳过）；结束后复位且清空去重集合"""
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    _patch_kline(monkeypatch, _rising())
    seen = {}
    orig_settle = eng.ledger.settle

    def spy(day):
        seen["running"] = eng._replay_state.get("running")
        return orig_settle(day)

    monkeypatch.setattr(eng.ledger, "settle", spy)
    eng._fired.add("stale-key")
    eng.replay(reset=True)
    assert seen.get("running") is True
    assert eng._replay_state["running"] is False
    assert not eng._fired


def test_replay_nav_marks_close_price(db, monkeypatch):
    """重演每日按收盘价重估持仓：净值行的浮动盈亏随行情非零（非恒按成本）"""
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", start_date="2026-01-01")
    closes = _rising()
    _patch_kline(monkeypatch, closes)
    r = eng.replay(reset=True)
    assert r["trades"], "应至少一笔买入"
    row = db.execute("SELECT market_value, unrealized_pnl FROM sim_daily_nav "
                     "ORDER BY trade_date DESC LIMIT 1")[0]
    assert float(row["market_value"]) > 0
    # 上涨段买入后按末日收盘估值，浮盈应显著非零（修复前恒≈0）
    assert float(row["unrealized_pnl"]) != 0.0


def test_intraday_pre_close_from_daily_bars(db, monkeypatch):
    """分时重演涨跌停基准取前一根日K收盘，而非实时盘口昨收"""
    from client.services.backtrader_engine import BacktraderEngine
    eng = _engine(db)
    closes = [10.0 + i for i in range(30)]
    bars = SimEngine._bars_index(_kline(closes))
    monkeypatch.setattr(
        SimEngine, "_replay_intraday",
        lambda self, code, d: {"trade_date": d, "times": ["0930"], "prices": [closes[-1]], "volumes": [100],
                               "pre_close": 999.0})   # 实时口径的错误昨收
    monkeypatch.setattr(
        BacktraderEngine, "run",
        lambda self, *a, **k: {"signals": [
            {"dt": (k.get("kline") or {}).get("dates", [""])[0],
             "signal": "buy", "price": 10.0}]})
    from client.services.strategy_loader import get_strategy_loader
    day_sigs, day_meta = eng._build_intraday_sigs(
        "600519.SH", [{"key": "intraday-t"}], bars, None, None,
        get_strategy_loader(), [], "or")
    d2 = sorted(bars.keys())[1]
    assert day_meta[d2]["pre_close"] == closes[0]      # 前一日K收盘，不是 999


def test_intraday_window_capped(db, monkeypatch):
    """分时重演窗口受 sim.replay_intraday_days 硬上限截断（防数千次逐日取数）"""
    from client.services.backtrader_engine import BacktraderEngine
    eng = _engine(db)
    eng._sim_cfg = {"replay_intraday_days": 5}
    bars = SimEngine._bars_index(_kline(_flat(30)))
    monkeypatch.setattr(
        SimEngine, "_replay_intraday",
        lambda self, code, d: {"trade_date": d, "times": ["0930"], "prices": [10.0], "volumes": [100],
                               "pre_close": 10.0})
    monkeypatch.setattr(
        BacktraderEngine, "run",
        lambda self, *a, **k: {"signals": [
            {"dt": (k.get("kline") or {}).get("dates", [""])[0],
             "signal": "buy", "price": 10.0}]})
    from client.services.strategy_loader import get_strategy_loader
    day_sigs, _ = eng._build_intraday_sigs(
        "600519.SH", [{"key": "intraday-t"}], bars, None, None,
        get_strategy_loader(), [], "or")
    assert len(day_sigs) == 5
    assert max(day_sigs) == sorted(bars.keys())[-1]   # 截断为最近 5 日


@pytest.mark.parametrize("case", ["empty", "missing", "partial", "future", "short", "intraday", "failed"])
def test_unusable_replay_preserves_ledger(db: Any, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """没有可完整重演的挂载和数据时，保留原始账本及当日冷却状态。"""
    eng = _engine(db)
    eng.ledger.fill_buy("old", "000001.SZ", "旧", 10.0)
    eng.ledger.record_nav(datetime.date(2025, 12, 31))
    before = eng.ledger.snapshot()
    eng._cooldown_at[("old", "000001.SZ", "buy")] = eng._now()
    if case != "empty":
        eng.add_route("600519.SH", "intraday-t" if case == "intraday" else "ma-crossover",
                      start_date="2027-01-01" if case == "future" else None)
    if case == "partial":
        eng.add_route("000002.SZ", "macd-cross")

    def history(code: str, end_date: str | None = None) -> dict | None:
        if case == "missing" or code == "000002.SZ":
            return None
        return _kline(_flat(4) if case == "short" else _rising())

    monkeypatch.setattr(eng, "_replay_kline", history)
    monkeypatch.setattr(eng, "_replay_intraday", lambda *_: None)
    if case == "failed":
        monkeypatch.setattr(BacktraderEngine, "run", lambda *a, **kw: {"error": "策略不可用"})

    result = eng.replay()

    assert result["reset"] is False and result["days"] == 0 and result["errors"]
    assert eng.ledger.snapshot() == before
    assert eng._cooldown_at == {("old", "000001.SZ", "buy"): eng._now()}
    assert db.execute("SELECT strategy_key FROM sim_trade") == [{"strategy_key": "old"}]
    assert db.execute("SELECT trade_date FROM sim_daily_nav") == [{"trade_date": datetime.date(2025, 12, 31)}]


def test_replay_write_failure_rolls_back_all_days(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """先前成交、持仓、结算日、净值和内存同进同退，失败后允许重试。"""
    eng = _engine(db)
    eng.ledger.fill_buy("old", "000001.SZ", "旧", 10.0)
    eng.ledger.settle(datetime.date(2025, 12, 31))
    eng.ledger.record_nav(datetime.date(2025, 12, 31))
    eng.add_route("600519.SH", "ma-crossover")
    before = eng.ledger.snapshot()
    tables = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav")
    original = {table: db.execute(f"SELECT * FROM {table}") for table in tables}
    _patch_kline(monkeypatch, _rising())
    record = eng.ledger.record_nav

    def fail_after_buy(day: datetime.date) -> None:
        record(day)
        if eng.ledger.positions:
            raise OSError("模拟净值写入失败")

    monkeypatch.setattr(eng.ledger, "record_nav", fail_after_buy)
    with pytest.raises(OSError, match="净值写入失败"):
        eng.replay()

    assert not eng.replay_status()["running"]
    assert eng.ledger.snapshot() == before
    assert eng.ledger._last_settle_date == datetime.date(2025, 12, 31)
    assert {table: db.execute(f"SELECT * FROM {table}") for table in tables} == original
    monkeypatch.setattr(eng.ledger, "record_nav", record)
    assert eng.replay()["trades"]
    restored = SimLedger(db=db)
    restored.load()
    assert restored.snapshot() == eng.ledger.snapshot()


def test_mixed_replay_needs_previous_daily_and_matching_minute(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """首日、无日线方向、方向冲突和只有日线信号时均不成交。"""
    eng = _engine(db)
    eng.add_combo("600519.SH", ["macd-cross", "intraday-t"])
    _patch_kline(monkeypatch, _flat(5))
    candles = {"20260101": "buy", "20260102": "sell", "20260104": "buy"}
    minutes = {"20260101", "20260103", "20260104", "20260105"}
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: {
        "trade_date": day, "prices": [10.0], "times": ["0935"], "volumes": [100.0], "pre_close": 10.0})

    def signals(self: Any, key: str, code: str, *, kline: dict, **kwargs: Any) -> dict:
        if key == "macd-cross":
            return {"signals": [{"date": day, "signal": side, "price": 10.0} for day, side in candles.items()]}
        stamp = kline["dates"][0]
        return {"signals": [{"dt": stamp, "signal": "buy", "price": 10.0}] if stamp[:8] in minutes else []}

    monkeypatch.setattr(BacktraderEngine, "run", signals)

    result = eng.replay()

    assert result["errors"] == []
    assert [(t["trade_date"], t.get("dt")) for t in result["trades"]] == [("20260105", "20260105093500")]
    assert result["days"] == 5


def test_intraday_quiet_days_revalue_and_settle(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """只有分时策略也必须逐日结算、重估，不能只记出现信号的交易日。"""
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t")
    _patch_kline(monkeypatch, [10, 10, 10.2, 10.4])
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: {
        "trade_date": day, "prices": [10.0], "times": ["0935"], "volumes": [100.0], "pre_close": 10.0})

    def signals(*args: Any, kline: dict, **kwargs: Any) -> dict:
        stamp = kline["dates"][0]
        return {"signals": [{"dt": stamp, "signal": "buy", "price": 10.0}] if stamp == "20260102093500" else []}

    monkeypatch.setattr(BacktraderEngine, "run", signals)

    result = eng.replay()

    assert result["days"] == 4 and len(result["trades"]) == 1
    assert len(db.execute("SELECT trade_date FROM sim_daily_nav")) == 4
    position, = eng.ledger.snapshot()["positions"]
    assert position["can_use_qty"] == position["qty"] == 1000
    assert position["market_value"] == 10400.0


def _minute(day: str, clock: str = "0931", price: float = 10.0) -> dict:
    """只需分时成交价与成交量的策略输入。"""
    return {"trade_date": day, "times": [clock], "prices": [price], "volumes": [100], "pre_close": 10.0}


def _first_buy(self: Any, key: str, code: str, *, kline: dict, **kwargs: Any) -> dict:
    """首根触发后不再发出买入信号，用于隔离成交规则。"""
    stamp = kline["dates"][0]
    return {"signals": [{"date": stamp[:8], "dt": stamp, "signal": "buy", "price": kline["close"][0]}]}


@pytest.mark.parametrize("change", [
    {"trade_date": "20260102"}, {"trade_date": None}, {"code": "000001.SZ"}, {"times": []},
    {"times": ["1160"]}, {"times": ["1245"]}, {"times": ["0931", "0931"], "prices": [10, 10], "volumes": [1, 2]},
    {"times": ["0932", "0931"], "prices": [10, 10], "volumes": [1, 2]}, {"volumes": []}, {"volumes": [-1]},
    {"prices": [float("nan")]}, {"prices": [True]}, {"highs": [9.9]}, {"lows": [float("inf")]},
])
def test_invalid_minutes_are_never_relabelled(change: dict) -> None:
    frame = {**_minute("20260101"), **change}

    with pytest.raises(ValueError):
        SimEngine._intraday_kline("600519.SH", "20260101", frame)


def test_no_invented_minute_ohlc() -> None:
    frame = _minute("20260101", clock="09:31")

    bars = SimEngine._intraday_kline("600519.SH", "20260101", frame)

    assert bars and bars["dates"] == ["20260101093100"]
    assert bars["open"] == bars["high"] == bars["low"] == [None]
    assert bars["close"] == [10.0] and bars["volume"] == [100]


@pytest.mark.parametrize("close", [10.0, 11.0])
def test_first_minute_limit_does_not_use_later_close(db: Any, monkeypatch: pytest.MonkeyPatch, close: float) -> None:
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t")
    _patch_kline(monkeypatch, [close])
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: _minute(day, price=11.0))
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    assert result["days"] == 1 and result["errors"] == []
    assert result["trades"] == []


@pytest.mark.parametrize("problem", ["open", "duplicate", "unknown_day", "volume", "pre_close", "wrong_day"])
def test_corrupt_history_keeps_existing_ledger(db: Any, monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
    eng = _engine(db)
    eng.ledger.fill_buy("old", "000001.SZ", "原持仓", 10.0)
    before = eng.ledger.snapshot()
    eng.add_route("600519.SH", "intraday-t")
    bars = _kline(_flat(2))
    if problem == "open":
        bars["open"][1] = 0
    elif problem == "duplicate":
        bars["dates"][1] = bars["dates"][0]
    elif problem == "unknown_day":
        bars["dates"][1] = "20270101"
    overrides = {"pre_close": {"pre_close": None}, "volume": {"volumes": []}, "wrong_day": {"trade_date": "20250101"}}
    monkeypatch.setattr(eng, "_replay_kline", lambda *args: bars)
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: {**_minute(day), **overrides.get(problem, {})})
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    assert result["reset"] is False and result["days"] == 0
    assert result["error"] and eng.ledger.snapshot() == before


@pytest.mark.parametrize("problem", ["zero_minute", "zero_daily", "zero_previous", "missing_previous"])
def test_no_trades_on_suspended_or_missing_bars(db: Any, monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t" if problem in ("zero_minute", "zero_daily") else "ma-crossover")
    bars = _kline(_flat(2))
    if problem == "missing_previous":
        bars["dates"][-1] = "20260103"
    elif problem == "zero_previous":
        bars["volume"][0] = 0
    elif problem == "zero_daily":
        bars["volume"] = [0, 0]
    monkeypatch.setattr(eng, "_replay_kline", lambda *args: bars)
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: {
        **_minute(day), "volumes": [0 if problem == "zero_minute" else 100]})
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    assert not result["trades"]
    if problem == "missing_previous":
        assert result["days"] == 2 and result["errors"][0]["skipped"]
        assert "20260102" in result["errors"][0]["error"]


@pytest.mark.parametrize(("other", "winner"), [("1455", "600519.SH"), ("0931", "000001.SZ"), ("close", "600519.SH")])
def test_all_routes_share_one_timeline(db: Any, monkeypatch: pytest.MonkeyPatch, other: str, winner: str) -> None:
    """相同额度只够一笔。早盘先成交，同刻才按优先级，尾盘日线不得提前抢占。"""
    eng = _engine(db)
    eng._sim_cfg = {"daily_fill_at": "close"}
    eng._rules = {"total_position_cap": 0.1, "account_capital": 100000}
    eng.add_route("000001.SZ", "ma-crossover" if other == "close" else "intraday-t", priority=90)
    eng.add_route("600519.SH", "intraday-t", priority=10)
    _patch_kline(monkeypatch, _flat(2))
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: _minute(day, "0931" if code == "600519.SH" else other))
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay(start_date="2026-01-02")

    assert not result["errors"]
    assert [trade["stock_code"] for trade in result["trades"]] == [winner]


@pytest.mark.parametrize(("previous", "today", "fills"), [(92.0, 105.0, 0), (100.0, 90.0, 1), (None, 100.0, 0)])
def test_replay_market_stop_uses_only_verified_previous_closes(
    db: Any, monkeypatch: pytest.MonkeyPatch, previous: float | None, today: float, fills: int,
) -> None:
    eng = _engine(db)
    eng._rules = {"market_stoploss": {"enabled": True, "lookback_days": 1, "threshold_pct": -8}}
    eng.add_route("600519.SH", "ma-crossover")
    _patch_kline(monkeypatch, _flat(2))
    index = {"dates": ["20251231", "20260101", "20260102"], "close": [100, previous, today]}
    monkeypatch.setattr("client.services.qmt_fallback.kline_from_mysql", lambda *args, **kwargs: index)
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay(start_date="2026-01-02")

    assert len(result["trades"]) == fills
    if previous is None:
        assert result["reset"] is False and "指数" in result["error"]
    else:
        assert not result["errors"]


@pytest.mark.parametrize(("mark_at", "expected"), [("0931", ["600519.SH"]), ("0932", ["600519.SH", "000001.SZ"])])
def test_portfolio_limit_uses_contemporaneous_marks(
    db: Any, monkeypatch: pytest.MonkeyPatch, mark_at: str, expected: list[str],
) -> None:
    """09:31 的组合风险要计入同刻持仓上涨，不能计入 09:32 才出现的变化。"""
    eng = _engine(db)
    eng._rules = {"total_position_cap": 0.20, "account_capital": 100000}
    eng.add_route("600519.SH", "intraday-t", priority=1)
    eng.add_route("000001.SZ", "intraday-t", priority=9)
    monkeypatch.setattr(eng, "_replay_kline", lambda code, end: _kline([10.0, 10.5 if code == "600519.SH" else 10.0]))

    def minute(code: str, day: str) -> dict:
        return _minute(day, mark_at, 10.5) if code == "600519.SH" and day == "20260102" else _minute(day)

    def signal(self: Any, key: str, code: str, *, kline: dict, **kwargs: Any) -> dict:
        target = "20260101" if code == "600519.SH" else "20260102"
        if kline["dates"][0][:8] == target:
            return _first_buy(self, key, code, kline=kline)
        return {"signals": []}

    monkeypatch.setattr(eng, "_replay_intraday", minute)
    monkeypatch.setattr(BacktraderEngine, "run", signal)

    result = eng.replay()

    assert not result["errors"] and [t["stock_code"] for t in result["trades"]] == expected


@pytest.mark.parametrize("invalid", [0, "", None, 1])
def test_invalid_stop_flag_never_bypasses_replay(
    db: Any, monkeypatch: pytest.MonkeyPatch, invalid: Any,
) -> None:
    eng = _engine(db)
    eng._rules = {"market_stoploss": {"enabled": invalid}}
    eng.add_route("600519.SH", "ma-crossover")
    _patch_kline(monkeypatch, _flat(2))
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    assert result["reset"] is False and "布尔" in result["error"]


def test_stop_loss_without_new_signal_and_exact_boundary(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = _engine(db)
    eng.add_route("600519.SH", "ma-crossover", stop_loss_pct=0.06)
    _patch_kline(monkeypatch, [2.5, 2.5, 2.36, 2.35])
    monkeypatch.setattr(BacktraderEngine, "run", _first_buy)

    result = eng.replay()

    assert [(row["side"], row["trade_date"]) for row in result["trades"]] == [
        ("buy", "20260102"), ("sell", "20260104")]
    assert "路由止损" in result["trades"][1]["reason"]


@pytest.mark.parametrize("missing", [False, True])
def test_dual_thrust_replay_needs_previous_full_day(
    db: Any, monkeypatch: pytest.MonkeyPatch, missing: bool,
) -> None:
    """用真实策略跑两个交易日，前日未收完时不能把局部振幅当成全天振幅。"""
    eng = _engine(db)
    eng.add_route("600519.SH", "dual-thrust")
    days = _kline([10.0, 10.25])
    days.update({"high": [10.2, 10.25], "low": [9.8, 10.0], "open": [10.0, 10.0]})
    monkeypatch.setattr(eng, "_replay_kline", lambda *args: days)

    def minutes(code: str, day: str) -> dict:
        times = [f"{t // 60:02d}{t % 60:02d}" for base in (570, 780) for t in range(base + 1, base + 121)]
        if missing and day == "20260101":
            times.pop()
        prices = [10.0] * len(times) if day == "20260101" else [10.1] * 40 + [10.25] * 200
        highs, lows = prices.copy(), prices.copy()
        highs[0], lows[0] = (10.2, 9.8) if day == "20260101" else (10.1, 10.0)
        return {"trade_date": day, "source": "qmt_shared", "pre_close": 10.0, "times": times,
                "prices": prices, "opens": [10.0] + prices[1:], "highs": highs, "lows": lows,
                "volumes": [10] * len(prices)}

    monkeypatch.setattr(eng, "_replay_intraday", minutes)

    result = eng.replay()

    if missing:
        assert not result["trades"] and result["errors"]
    else:
        assert not result["errors"]
        assert [(row["side"], row["dt"]) for row in result["trades"]] == [("buy", "20260102101100")]


@pytest.mark.parametrize("source", ["qmt_shared", "tdx_file"])
def test_incompatible_intraday_adjustment_aborts_before_reset(
    db: Any, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    eng = _engine(db)
    eng.add_route("600519.SH", "intraday-t")
    _patch_kline(monkeypatch, [10, 10])
    monkeypatch.setattr(eng, "_replay_intraday", lambda code, day: {**_minute(day, "1500", 12), "source": source})

    result = eng.replay(start_date="20260102")

    assert result["reset"] is False and "复权" in result["error"]


def test_active_tick_rejects_replay_before_any_write(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """已进入实时轮次时，重演不能从后面抢到账本。"""
    eng = _engine(db)
    entered, release = Event(), Event()
    original = eng.ledger.settle

    def wait_for_tick(day: datetime.date) -> None:
        entered.set()
        assert release.wait(timeout=10)
        original(day)

    monkeypatch.setattr(eng.ledger, "settle", wait_for_tick)
    monkeypatch.setattr(eng, "_check_condition_orders", lambda *a, **k: [])
    eng._rules = {}
    tick = Thread(target=eng.run_cycle, args=("1m", True))
    tick.start()
    try:
        assert entered.wait(timeout=10)
        with pytest.raises(RuntimeError, match="实时"):
            eng.replay()
        assert eng.replay_async() is False
    finally:
        release.set()
        tick.join(timeout=10)
    assert not tick.is_alive() and not eng.replay_status()["running"]


def test_replay_protects_routes_even_before_ledger_transaction(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """请求历史行情时保留读权限，禁止用已被用户成功删除的策略重写账本。"""
    eng = _engine(db)
    eng._rules = {}
    eng._sim_cfg = {}
    item = eng.add_route("600519.SH", "ma-crossover")
    entered, release = Event(), Event()

    def delayed(code: str, end_date: str | None = None) -> dict:
        entered.set()
        assert release.wait(5)
        return _kline(_rising())

    monkeypatch.setattr(eng, "_replay_kline", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replay = pool.submit(eng.replay)
        try:
            assert entered.wait(3)
            assert eng.ledger.snapshot()["position_count"] == 0
            assert eng.run_cycle("1m", True)["skipped"] == "replaying"
            attempt = pool.submit(eng.remove_route, item["id"])
            with pytest.raises(RuntimeError, match="重演"):
                attempt.result(timeout=2)
        finally:
            release.set()
        result = replay.result(timeout=5)

    assert result["trades"] and eng.list_routes()[0]["id"] == item["id"]
    assert eng.remove_route(item["id"])


@pytest.mark.parametrize("start_fails", [False, True])
def test_auto_replay_releases_guard_on_finish_or_thread_failure(
    db: Any, monkeypatch: pytest.MonkeyPatch, start_fails: bool,
) -> None:
    """登记后台任务不得与自身写锁冲突，正常完成和线程启动失败都允许后续编辑。"""
    eng = _engine(db)
    eng._rules = {}
    eng._sim_cfg = {}
    _patch_kline(monkeypatch, _rising())
    start = Thread.start

    def fail_replay_only(thread: Thread) -> None:
        if thread.name == "sim-replay":
            raise RuntimeError("测试线程启动失败")
        start(thread)

    if start_fails:
        monkeypatch.setattr(Thread, "start", fail_replay_only)
    row = eng.add_combo("600519.SH", ["ma-crossover"], start_date="2026-01-01", auto_replay=True)

    assert row["replay_started"] is (not start_fails)
    if not start_fails:
        assert eng._replay_thread is not None
        eng._replay_thread.join(timeout=10)
        assert not eng._replay_thread.is_alive()
        assert eng.replay_status()["result"]["trades"] > 0
    else:
        assert "启动" in eng.replay_status()["error"]
        assert not eng.ledger.positions
    assert not eng.replay_status()["running"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(eng.set_combo_enabled, row["group_key"], False).result(timeout=2)


def test_history_runs_outside_writer_and_readers_never_see_partial_replay(
        db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """历史请求不占写事务，写入中独立连接仍读旧账本，内存查询只发布完整结果。"""
    eng = _engine(db)
    eng.ledger.fill_buy("old", "000001.SZ", "旧", 10.0)
    eng.add_route("600519.SH", "ma-crossover")
    before = eng.ledger.snapshot()
    writing, release, reading = Event(), Event(), Event()
    record = eng.ledger.record_nav

    def history(*args: Any, **kwargs: Any) -> dict:
        assert eng.ledger._replay_cursor is None
        assert eng.ledger.snapshot() == before
        return _kline(_rising())

    def pause_write(day: datetime.date) -> None:
        record(day)
        if not writing.is_set():
            writing.set()
            assert release.wait(timeout=10)

    def read_positions() -> dict:
        reading.set()
        return eng.ledger.snapshot_with_history()

    monkeypatch.setattr(eng, "_replay_kline", history)
    monkeypatch.setattr(eng.ledger, "record_nav", pause_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replay = pool.submit(eng.replay)
        try:
            assert writing.wait(timeout=10)
            reader = pool.submit(read_positions)
            assert reading.wait(timeout=10)
            assert db.execute("SELECT strategy_key FROM sim_trade") == [{"strategy_key": "old"}]
            assert db.execute("SELECT trade_date FROM sim_daily_nav") == []
            assert eng.replay_status()["running"] and not reader.done()
            assert eng.run_cycle("1m", force_window=True)["skipped"] == "replaying"
        finally:
            release.set()
        assert replay.result(timeout=10)["trades"]
        combined = reader.result(timeout=10)
        assert {**combined["account"], "positions": combined["positions"]} == eng.ledger.snapshot() != before
        assert {t["strategy_key"] for t in combined["trades"]} == {"ma-crossover"}
        assert len(combined["nav"]) == 60
        assert float(combined["nav"][0]["total_asset"]) == combined["account"]["total_pnl"]
