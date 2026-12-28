"""分时多因子顺势信号 — 特征测试（TDD）

契约（spec 63 §18 方向 C + 实证配置）：
- compute_factors(intra) -> {vwap, pos, vol, style}，各取 {-1, 0, +1}
    +1 看涨（弱势/超卖方向），-1 看跌（强势/超买方向），0 中性
- tactical_signal(intra) -> 顺势倾向：
    ≥MIN_AGREE 个因子看跌(-1) → bias="strong"（顺势持有/买）
    ≥MIN_AGREE 个因子看涨(+1) → bias="weak"（顺势减/卖）
    否则 bias="neutral"
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from client.services import intraday_tactics as it

pytestmark = pytest.mark.unit


def _grid(prices, amounts=None, times=None):
    n = len(prices)
    amt = amounts if amounts is not None else [100.0] * n
    avg = []
    acc = 0.0
    for i, p in enumerate(prices):
        acc += float(p)
        avg.append(acc / (i + 1))
    return {
        "prices": [float(x) for x in prices],
        "avg_prices": avg,
        "amounts": [float(x) for x in amt],
        "times": times or [f"{9 + i // 60:02d}{i % 60:02d}" for i in range(n)],
    }


def _weak_series(n=240):
    """弱势：先在 70% 处见顶，随后跌到收盘近低点、末段缩量 →
    vwap/pos/vol 三因子看涨(+1)，风格中性 → bias=weak"""
    k = int(n * 0.7)
    up = [9.5 + 0.5 * i / (k - 1) for i in range(k)]
    down = [10.0 - 0.6 * j / (n - k) for j in range(n - k)]
    amounts = [200.0] * (n - 5) + [50.0] * 5
    return up + down, amounts


def _strong_series(n=240):
    """强势：先在 70% 处见底，随后涨到收盘近高点、末段缩量 →
    vwap/pos/vol 三因子看跌(-1)，风格中性 → bias=strong"""
    k = int(n * 0.7)
    down = [10.0 - 0.5 * i / (k - 1) for i in range(k)]
    up = [9.5 + 0.6 * j / (n - k) for j in range(n - k)]
    amounts = [200.0] * (n - 5) + [50.0] * 5
    return down + up, amounts


def test_factors_returns_four_dimensions():
    prices, amounts = _weak_series()
    f = it.compute_factors(_grid(prices, amounts))
    assert set(f.keys()) == {"vwap", "pos", "vol", "style"}
    assert all(v in (-1, 0, 1) for v in f.values())


def test_weak_series_biases_long():
    """弱势序列：至少 3 个因子看涨(+1)，bias=weak（顺势减/卖）"""
    prices, amounts = _weak_series()
    sig = it.tactical_signal(_grid(prices, amounts))
    assert sig["bias"] == "weak"
    assert sig["agree"] >= it.MIN_AGREE


def test_strong_series_biases_short():
    """强势序列：至少 3 个因子看跌(-1)，bias=strong（顺势持有/买）"""
    prices, amounts = _strong_series()
    sig = it.tactical_signal(_grid(prices, amounts))
    assert sig["bias"] == "strong"
    assert sig["agree"] >= it.MIN_AGREE


def test_flat_series_neutral():
    """横盘窄幅：无一致性 → neutral"""
    prices = [10.0 + (0.01 if i % 2 else -0.01) for i in range(240)]
    sig = it.tactical_signal(_grid(prices, [100.0] * 240))
    assert sig["bias"] == "neutral"


def test_insufficient_bars_neutral():
    """不足 MIN_BARS → neutral，不抛异常"""
    sig = it.tactical_signal(_grid([10.0] * 10, [100.0] * 10))
    assert sig["bias"] == "neutral"


def test_empty_input_neutral():
    assert it.tactical_signal({})["bias"] == "neutral"
    assert it.tactical_signal(None)["bias"] == "neutral"


def test_check_holdings_tactics_triggers_and_dedups(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘中循环：持仓股强势 → 触发 strong；同方向当日只触发一次"""
    prices, amounts = _strong_series()
    intra = _grid(prices, amounts)

    import client.services.data_source as dsmod

    from client.services import trading_calendar

    monkeypatch.setattr(trading_calendar, "get_calendar", lambda: SimpleNamespace(
        is_degraded=lambda day: False, is_trading_day=lambda day: day.weekday() == 0,
    ))
    import numpy as np
    from client.services import intraday_tactics_advanced as adv

    closes = list(np.linspace(10.0, 14.0, 60))
    daily = {
        "close": closes,
        "high": [x * 1.02 for x in closes],
        "low": [x * 0.98 for x in closes],
        "amount": [2e8] * 60,
        "turnover_rate": [2.0] * 60,
    }
    index_intra = _grid([100.0] * len(prices), [100.0] * len(prices))
    fake_ds = type("DS", (), {
        "get_portfolio_summary": lambda self: {
            "positions": [{"stock_code": "600000.SH", "stock_name": "浦发",
                           "can_use_volume": 1000}]},
        "get_intraday_batch": lambda self, codes, **kw: {"600000.SH": intra},
        "get_batch_kline": lambda self, codes, **kw: {"600000.SH": daily},
        "get_intraday": lambda self, code, **kw: index_intra,
    })
    monkeypatch.setattr(dsmod, "DataSourceManager",
                        lambda: type("M", (), {
                            "get_active": staticmethod(lambda: fake_ds())}))
    monkeypatch.setattr(it, "_persist", lambda a: None)
    monkeypatch.setattr(it, "_push", lambda a: None)
    it._fired_today = set()
    it._fired_day = ""
    adv._REGIME_STATE.clear()

    # regime 需要趋势连续确认 2 次；第 1 次只建立候选，不触发
    now = datetime(2026, 11, 23, 10, 0)
    assert it.check_holdings_tactics(now=now) == []
    out1 = it.check_holdings_tactics(now=now)
    assert len(out1) == 1
    assert out1[0]["bias"] == "strong"
    assert out1[0]["stock_code"] == "600000.SH"
    assert out1[0]["advice"]["action"] == "buy_t"

    # 同日同方向去重
    out2 = it.check_holdings_tactics(now=now)
    assert out2 == []
    assert it.check_holdings_tactics(now=datetime(2026, 11, 23, 12, 0)) == []
    assert it.check_holdings_tactics(now=datetime(2026, 11, 24, 10, 0)) == []


# ── 分时图买卖点标记：逐分钟 walk-forward（无前视）──


def _series(prices, amounts=None):
    """构造单段 grid（均价自算、时间唯一，09:00 起连续）"""
    n = len(prices)
    amt = amounts if amounts is not None else [100.0] * n
    avg, acc = [], 0.0
    for i, p in enumerate(prices):
        acc += float(p)
        avg.append(acc / (i + 1))
    return {
        "prices": [float(x) for x in prices],
        "avg_prices": avg,
        "amounts": [float(x) for x in amt],
        "times": [f"{9 + i // 60:02d}{i % 60:02d}" for i in range(n)],
    }


def _cat(a, b):
    """拼接两段并重排时间轴（保证 time 唯一）"""
    out = {k: a[k] + b[k] for k in ("prices", "avg_prices", "amounts")}
    m = len(out["prices"])
    out["times"] = [f"{9 + i // 60:02d}{i % 60:02d}" for i in range(m)]
    return out


def test_markers_marks_each_flip_with_neutral_gap(monkeypatch):
    """每次方向翻转都记点；中性段不记，但信号→中性→同方向会重新记"""
    grid = _series([10.0 + 0.001 * i for i in range(120)], [100.0] * 120)

    def fake_sig(intra):
        p = intra["prices"][-1]
        if p < 10.06:
            b = "strong"
        elif p < 10.09:
            b = "neutral"
        else:
            b = "strong"
        return {"bias": b, "agree": 3, "basis": f"p={p:.3f}",
                "factors": {}, "long": 0, "short": 0}

    monkeypatch.setattr(it, "tactical_signal", fake_sig)
    ms = it.compute_intraday_markers(grid)
    # k=60(i=59,10.059)→strong 记 B；k=61..90 中性不记；k=91(i=90,10.090)→strong 再记 B
    assert [m["signal"] for m in ms] == ["buy", "buy"]
    assert all(m["bias"] == "strong" for m in ms)
    assert ms[0]["time"] == "09:59"
    assert ms[1]["time"] == "10:30"


def test_markers_marks_direction_reversal(monkeypatch):
    """方向反转（强→弱）记一个卖点"""
    grid = _series([10.0 + 0.001 * i for i in range(120)], [100.0] * 120)

    def fake_sig(intra):
        p = intra["prices"][-1]
        b = "strong" if p < 10.10 else "weak"
        return {"bias": b, "agree": 3, "basis": "", "factors": {}, "long": 0, "short": 0}

    monkeypatch.setattr(it, "tactical_signal", fake_sig)
    ms = it.compute_intraday_markers(grid)
    # k=60(10.059)→strong 记 B；k=101(i=100,10.100)→weak 记 S
    assert [m["signal"] for m in ms] == ["buy", "sell"]
    assert ms[0]["time"] == "09:59"
    assert ms[1]["time"] == "10:40"


def test_markers_no_lookahead():
    """无前视：两序列前缀相同 → 前缀内标记完全一致"""
    xp, xa = _strong_series(120)
    x = _series(xp, xa)
    y = _series([10.0 - 0.002 * i for i in range(120)], [80.0] * 120)
    z = _series([10.0 + 0.002 * i for i in range(120)], [80.0] * 120)
    x_fmt = {f"{t[:2]}:{t[2:]}" for t in x["times"]}

    def in_prefix(ms):
        return [m for m in ms if m["time"] in x_fmt]

    ms_a = it.compute_intraday_markers(_cat(x, y))
    ms_b = it.compute_intraday_markers(_cat(x, z))
    assert in_prefix(ms_a) == in_prefix(ms_b)
    # 前缀内至少有一个标记（否则断言无意义）
    assert len(in_prefix(ms_a)) >= 1


def test_markers_insufficient_bars_empty():
    """不足 MIN_BARS → 空列表"""
    assert it.compute_intraday_markers(_series([10.0] * 30)) == []
    assert it.compute_intraday_markers(None) == []
    assert it.compute_intraday_markers({}) == []


def test_markers_direction_mapping():
    """强势序列 → buy；弱势序列 → sell"""
    sp, sa = _strong_series()
    ms = it.compute_intraday_markers(_series(sp, sa))
    assert ms and all(m["signal"] == "buy" for m in ms)

    wp, wa = _weak_series()
    ms = it.compute_intraday_markers(_series(wp, wa))
    assert ms and all(m["signal"] == "sell" for m in ms)


def test_fetch_intraday_uses_active_data_source(monkeypatch):
    """战术取数必须走数据源门面，才能继承 TDX 分时兜底。"""
    import client.services.data_source as dsmod

    fake_source = type("S", (), {
        "get_intraday": lambda self, code, use_db_cache=True: {
            "code": code, "prices": [10.1], "source": "tdx_file",
        },
    })()
    monkeypatch.setattr(dsmod, "DataSourceManager",
                        lambda: type("M", (), {
                            "get_active": staticmethod(lambda: fake_source)})())

    data = it._fetch_intraday("300006.SZ")

    assert data is not None
    assert data["source"] == "tdx_file"
