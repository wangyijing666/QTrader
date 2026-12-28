"""signal_only + record_signals：一次跑全段产出逐 bar 信号序列（模拟盘历史重演用）

覆盖：开启 record_signals 时 signal_only 返回逐 bar 信号序列；
默认关闭时返回空序列（不改变现有调用方行为）。
"""
import datetime

from client.services.backtrader_engine import BacktraderEngine


def _kline(closes):
    d0 = datetime.date(2025, 1, 1)
    return {
        "dates": [(d0 + datetime.timedelta(days=i)).strftime("%Y%m%d")
                  for i in range(len(closes))],
        "open": list(closes), "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes], "close": list(closes),
        "volume": [1e6] * len(closes),
    }


def _oscillating(n=90):
    """先跌后涨再跌，确保双均线出现金叉/死叉"""
    third = n // 3
    out = []
    for i in range(n):
        if i < third:
            out.append(10 - i * 0.05)
        elif i < 2 * third:
            out.append(10 - third * 0.05 + (i - third) * 0.08)
        else:
            out.append(10 - third * 0.05 + third * 0.08 - (i - 2 * third) * 0.08)
    return out


def test_record_signals_series():
    r = BacktraderEngine().run("ma-crossover", "600519.SH",
                               kline=_kline(_oscillating()),
                               signal_only=True, record_signals=True)
    sigs = r.get("signals") or []
    assert len(sigs) >= 1
    assert {"date", "signal", "price"} <= set(sigs[0].keys())
    assert sigs[0]["signal"] in ("buy", "sell")


def test_record_signals_default_off():
    r = BacktraderEngine().run("ma-crossover", "600519.SH",
                               kline=_kline(_oscillating()),
                               signal_only=True)
    assert (r.get("signals") or []) == []
