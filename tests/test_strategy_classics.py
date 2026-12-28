"""经典指标类日K策略测试（spec 66）

覆盖 5 个新增日K策略：donchian-channel / keltner-channel / kdj / cci / williams-r。
每个策略验证两点：
- STRATEGY_META 元数据齐全（name/category/timeframe/params/params_desc/logic）
- BacktraderEngine 回测在「下跌→急涨→再跌」的强波动序列上产出 buy 与 sell 信号

参考 test_macd_cross.py 的注入式 kline + BacktraderEngine.run(...) 模式。
"""
import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from client.services.backtrader_engine import BacktraderEngine
from client.services.strategy_loader import get_strategy_loader

# 5 个新增日K策略 key
DAILY_KEYS = ["donchian-channel", "keltner-channel", "kdj", "cci", "williams-r"]


def make_kline(prices: list[float]) -> dict:
    """构造模拟日K（dates 8 位、OHLC + volume）"""
    n = len(prices)
    dates = [d.strftime("%Y%m%d") for d in pd.date_range("2024-01-01", periods=n)]
    return {
        "dates": dates,
        "open": [float(p) for p in prices],
        "high": [float(p * 1.02) for p in prices],
        "low": [float(p * 0.98) for p in prices],
        "close": [float(p) for p in prices],
        "volume": [10000.0] * n,
    }


# 强波动序列：下跌 → 急涨（触发买）→ 再跌（触发卖）
TREND = np.concatenate([np.linspace(120, 80, 40),
                        np.linspace(80, 130, 50),
                        np.linspace(130, 90, 40)])

# 每个策略的触发序列：唐奇安需「横盘→跳空式突破前高」才触发（缓涨追不上滚动前高），
# 其余指标/摆动类策略用 TREND 即可双向触发。
DAILY_SEQUENCES = {
    "donchian-channel": np.concatenate([
        np.full(30, 100.0),   # 横盘建通道（前20日高≈102 / 前10日低≈98）
        np.full(10, 105.0),   # 跳上台阶，上穿前高 → buy
        np.full(20, 95.0),    # 跳下台阶，跌破前低 → sell
    ]),
    "keltner-channel": TREND,
    "kdj": TREND,
    "cci": TREND,
    "williams-r": TREND,
}


def run_backtest(key: str, prices) -> dict:
    loader = get_strategy_loader()
    return BacktraderEngine().run(
        key, "000001.SZ", count=len(prices), kline=make_kline(list(prices)),
        strategy_cls=loader.get_strategy(key),
        meta=loader.get_meta(key),
    )


@pytest.mark.parametrize("key", DAILY_KEYS)
def test_meta_registered_and_complete(key):
    """5 个策略已注册，META 字段齐全，timeframe 为 1d"""
    loader = get_strategy_loader()
    meta = loader.get_meta(key)
    assert meta is not None, f"{key} 未注册到 loader"
    assert meta.timeframe == "1d"
    assert meta.kind == "indicator"
    assert loader.get_strategy(key) is not None

    # 导入模块校验 STRATEGY_META 结构（与 loader meta 同源）
    import importlib
    from client.services.strategy_loader import _BUILTIN_MODULE_MAP
    mod = importlib.import_module(_BUILTIN_MODULE_MAP[key])
    sm = mod.STRATEGY_META
    for field in ("name", "category", "timeframe", "params", "params_desc", "logic"):
        assert field in sm, f"{key} STRATEGY_META 缺 {field}"
    assert sm["timeframe"] == "1d"
    assert "min_bars" in sm["params"]


@pytest.mark.parametrize("key", DAILY_KEYS)
def test_backtest_emits_buy_and_sell(key):
    """触发序列上回测产出 buy 与 sell 信号，且 nav/metrics 齐全"""
    prices = DAILY_SEQUENCES[key]
    result = run_backtest(key, prices)
    assert "error" not in result, f"{key} 回测报错: {result.get('error')}"
    sides = {s["signal"] for s in result["signals"]}
    assert "buy" in sides, f"{key} 未产出 buy 信号"
    assert "sell" in sides, f"{key} 未产出 sell 信号"
    assert len(result["nav"]) == len(prices)
    assert "total_return" in result["metrics"]
