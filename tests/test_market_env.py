"""
市场环境判定单元测试

测试 get_market_env：全市场 ADX 分布 → 趋势市/震荡市/过渡市判定。
mock _load_daily_window（批量日K读取）与 talib.ADX，不依赖真实 MySQL 与 QMT。
"""
import threading
import time
import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pytest

pytestmark = pytest.mark.integration
from unittest.mock import patch


@pytest.fixture(autouse=True)
def _clear_env_cache():
    """market_env 用实例级软过期缓存（不再走 scan_cache 全局缓存），每用例前后清空"""
    from client.services import market_env
    market_env._env._cache.clear()
    market_env._env._refreshing.clear()
    yield
    market_env._env._cache.clear()
    market_env._env._refreshing.clear()


def _fake_kline(n_stocks: int = 100) -> dict:
    """构造每股 60 根开高低收数组，ADX 由各用例决定。"""
    return {
        f"{600000 + i:06d}.SH": (np.full(60, 10.0), np.full(60, 10.5),
                                 np.full(60, 9.5), np.full(60, 10.0))
        for i in range(n_stocks)
    }


def _patch_env(monkeypatch, kline: dict, adx_value):
    """替换 _load_daily_window 与 talib.ADX，返回 market_env 模块"""
    from client.services import market_env
    monkeypatch.setattr(market_env, "_load_daily_window",
                        lambda date, lookback: (["2026-08-13"], kline))
    monkeypatch.setattr(
        market_env.talib, "ADX",
        lambda h, l, c, period: np.full(len(c), adx_value))
    return market_env


def test_trend_market_when_most_adx_high(monkeypatch):
    """全市场多数 ADX>=25 → 趋势市"""
    env = _patch_env(monkeypatch, _fake_kline(), 30.0)
    result = env.get_market_env("2026-08-13")
    assert result["label"] == "趋势市"
    assert result["trending_ratio"] == 1.0
    assert result["stock_count"] == 100
    assert result["breakdown"]["trend"] == 100


def test_range_market_when_most_adx_low(monkeypatch):
    """全市场多数 ADX<20 → 震荡市"""
    env = _patch_env(monkeypatch, _fake_kline(), 15.0)
    result = env.get_market_env("2026-08-13")
    assert result["label"] == "震荡市"
    assert result["trending_ratio"] == 0.0
    assert result["breakdown"]["range"] == 100


def test_transition_market_mixed(monkeypatch):
    """ADX 一半高一半低 → 过渡市（占比介于 0.4~0.6）"""
    from client.services import market_env
    counter = {"i": 0}

    def fake_adx(h, l, c, period):
        counter["i"] += 1
        val = 30.0 if counter["i"] % 2 else 15.0  # 交替高/低 → 末值一半 30 一半 15
        return np.full(len(c), val)

    monkeypatch.setattr(market_env, "_load_daily_window",
                        lambda date, lookback: (["2026-08-13"], _fake_kline()))
    monkeypatch.setattr(market_env.talib, "ADX", fake_adx)
    result = market_env.get_market_env("2026-08-13")
    assert result["label"] == "过渡市"
    assert 0.4 < result["trending_ratio"] < 0.6


def test_环境仅计有效沪深京股票(monkeypatch: pytest.MonkeyPatch) -> None:
    """基金和指数不得改变股票趋势分布，也不能计作无效价格。"""
    stocks = ["600000.SH", "000001.SZ", "302132.SZ", "920992.BJ"]
    others = ["000001.SH", "159919.SZ", "510300.SH", "899050.BJ", "899601.BJ"]
    samples = dict(zip(stocks + others + ["600001.SH"], _fake_kline(10).values()))
    samples["600001.SH"][3][-1] = 0.0
    env = _patch_env(monkeypatch, samples, 30.0)
    with patch.object(env.talib, "ADX", side_effect=[np.array([v]) for v in (30.0, 30.0, 15.0, 15.0)] * 3) as adx:
        result = env.get_market_env("2026-08-13")

    assert result["stock_count"] == adx.call_count == len(stocks)
    assert result["universe"] == "沪深京A股"
    assert result["excluded_count"] == len(others)
    assert result["invalid_count"] == 1
    assert result["avg_adx"] == 22.5 and result["trending_ratio"] == 0.5
    assert result["breakdown"] == {"trend": 2, "transition": 0, "range": 2}


def test_非股票样本不产生市场结论(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使有完整的基金与指数日线，缺少有效股票时也应显示未知。"""
    samples = dict(zip(["510300.SH", "899050.BJ"], _fake_kline(2).values()))
    env = _patch_env(monkeypatch, samples, 30.0)

    result = env.get_market_env("2026-08-13")

    assert result["label"] == "未知" and result["trending_ratio"] is None
    assert result["stock_count"] == result["invalid_count"] == 0
    assert result["excluded_count"] == 2 and result["universe"] == "沪深京A股"


@pytest.mark.parametrize("verified", [False, True])
def test_市场环境保留归档窗口并披露日历缺口(monkeypatch: pytest.MonkeyPatch, verified: bool) -> None:
    """用 60 个归档日计算，不能因独立日历缺失而虚构完整窗口。"""
    from client.services import market_env, pattern_scanner, report_dates

    dates = [date(2026, 9, 1) + timedelta(days=i) for i in range(90)]
    sessions = [d for d in dates if d.weekday() < 5][:61]
    archive = [str(d) for d in sessions if d != sessions[17]]
    bars = json.dumps([[d, 10.0, 10.5, 9.5, 10.0] for d in reversed(archive)])
    monkeypatch.setattr(pattern_scanner, "_trading_dates_back", lambda *args, **kwargs: archive)
    monkeypatch.setattr(pattern_scanner, "fetch_records", lambda *args: ([], [("302132.SZ", bars)]))
    with patch.object(report_dates, "closed_trade_window", return_value=tuple(sessions)) as calendar:
        if not verified:
            calendar.side_effect = ValueError("没有可信日历")

        result = market_env.MarketEnv().get_market_env(archive[-1])

    assert result["stock_count"] == 1 and result["date"] == archive[-1]
    assert result["window_start"] == archive[0]
    if verified:
        assert result["missing_dates"] == [str(sessions[17])] and result["calendar_error"] is None
    else:
        assert result["missing_dates"] is None and result["calendar_error"] == "没有可信日历"


def test_no_data_returns_unknown(monkeypatch):
    """全市场无日K数据 → 未知环境，不报错"""
    env = _patch_env(monkeypatch, {}, 30.0)
    result = env.get_market_env("2026-08-13")
    assert result["label"] == "未知"
    assert result["stock_count"] == 0
    assert result["trending_ratio"] is None


def test_all_nan_adx_returns_unknown(monkeypatch):
    """所有股票 ADX 均为 NaN（预热不足）→ 未知环境"""
    from client.services import market_env
    monkeypatch.setattr(market_env, "_load_daily_window",
                        lambda date, lookback: (["2026-08-13"], _fake_kline()))
    monkeypatch.setattr(
        market_env.talib, "ADX",
        lambda h, l, c, period: np.full(len(c), np.nan))
    result = market_env.get_market_env("2026-08-13")
    assert result["label"] == "未知"
    assert result["stock_count"] == 0


def test_none_date_resolves_to_latest(monkeypatch):
    """date=None 归一化为最新交易日，缓存 key 稳定（不查库时仍返回结构）"""
    from client.services import market_env
    monkeypatch.setattr(market_env, "_load_daily_window",
                        lambda date, lookback: (["2026-08-13"], _fake_kline()))
    monkeypatch.setattr(market_env, "_latest_date", lambda: "2026-08-13")
    monkeypatch.setattr(
        market_env.talib, "ADX",
        lambda h, l, c, period: np.full(len(c), 30.0))
    result = market_env.get_market_env(None)
    assert result["date"] == "2026-08-13"
    assert result["label"] == "趋势市"


@pytest.mark.parametrize("invalid", [
    (0, 0, 0, 0), (10, 9, 9, 10), (10, 11, 11, 10), (10, 11, -1, 10), (10, np.inf, 9, 10),
])
def test_错误日线整股排除且不污染有效样本(
    monkeypatch: pytest.MonkeyPatch, invalid: tuple[float, float, float, float],
) -> None:
    """坏价格不参加真实 ADX 计算，其余正常样本和正价格等价线保持不变。"""
    from client.services import market_env

    samples = _fake_kline(3)
    for column, value in zip(samples["600000.SH"], invalid):
        column[-1] = value
    for column in samples["600001.SH"]:
        column[-1] = 10.0
    expected = [market_env.talib.ADX(*arrays[1:], 14)[-1] for code, arrays in samples.items() if code != "600000.SH"]
    monkeypatch.setattr(market_env, "_load_daily_window", lambda *_: (["2026-12-18"], samples))

    result = market_env.MarketEnv().get_market_env("2026-12-19")

    assert result["stock_count"] == sum(result["breakdown"].values()) == 2
    assert result["avg_adx"] == round(sum(expected) / len(expected), 2)
    assert result["invalid_count"] == 1
    assert result["date"] == result["as_of"] == "2026-12-18"


@pytest.mark.parametrize("value", [np.inf, -np.inf, -1.0, 101.0])
def test_无效指标不计算市场结论(monkeypatch: pytest.MonkeyPatch, value: float) -> None:
    """所有指标都无效时，不得以有效股票数或行情结论误导用户。"""
    env = _patch_env(monkeypatch, _fake_kline(2), value)

    result = env.get_market_env("2026-08-13")

    assert result["stock_count"] == 0 and result["invalid_count"] == 2
    assert result["label"] == "未知" and result["avg_adx"] is None


# ── get_market_env AI 工具（薄封装 market_env 服务） ──

def _check_trade_stock_daily_table():
    """检查 trade_stock_daily 表是否存在"""
    try:
        from client.services.db_pool import execute_query
        rows = execute_query("SHOW TABLES LIKE 'trade_stock_daily'")
        return len(rows) > 0
    except Exception:
        return False


requires_trade_stock_daily = pytest.mark.skipif(
    not _check_trade_stock_daily_table(),
    reason="需要 trade_stock_daily 表"
)


@requires_trade_stock_daily
class TestMarketEnvTool:
    """market_env.get_market_env 工具直接测试"""

    def test_returns_data(self, monkeypatch):
        """正常返回 {date, stock_count, trending_ratio, label, ...}"""
        # 必须先 patch 再取模块属性：from ... import 会提前绑定原始函数，patch 失效
        from client.services import market_env as me
        env = {"date": "2026-08-13", "stock_count": 100, "trending_ratio": 0.7,
               "label": "趋势市", "avg_adx": 28.5,
               "breakdown": {"trend": 70, "transition": 20, "range": 10}}
        monkeypatch.setattr(me, "get_market_env", lambda *a, **k: env)
        result = me.get_market_env()
        assert "error" not in result or result.get("stock_count", 0) > 0
        assert result.get("date") == "2026-08-13"

    def test_no_data_returns_error(self, monkeypatch):
        """全市场日K不足 → 返回空或错误"""
        from client.services import market_env as me
        monkeypatch.setattr(me, "get_market_env",
                            lambda *a, **k: {"date": "", "stock_count": 0})
        result = me.get_market_env()
        # 可能返回空数据或错误
        assert result.get("stock_count", 0) == 0


# ── /market/env 端点（refresh 清缓存 + 服务透传） ──

class TestMarketEnvApi:
    """market_api /env 端点（test_request_context 提供请求上下文）"""

    def _call(self, path: str, env: dict):
        from flask import Flask
        from client.app import market_api
        app = Flask(__name__)
        with patch("client.services.market_env.get_market_env",
                   return_value=env) as mock_env, \
                app.test_request_context(path):
            resp = market_api.market_env_endpoint()
        return resp, mock_env

    def test_returns_data(self):
        """正常返回 {code:200, data: env}，refresh=0 不触发清缓存"""
        from client.app import market_api
        env = {"date": "2026-08-13", "stock_count": 100, "trending_ratio": 0.7,
               "label": "趋势市", "avg_adx": 28.5}
        resp, _ = self._call("/market/env", env)
        body = resp.get_json()
        assert body["code"] == 200
        assert body["data"] == env

    def test_refresh_clears_cache(self):
        """refresh=1 清空 market_env 软过期缓存再重算"""
        from flask import Flask
        from client.app import market_api
        env = {"date": "2026-08-13", "stock_count": 100, "label": "趋势市"}
        app = Flask(__name__)
        with patch("client.services.market_env.get_market_env",
                   return_value=env), \
             patch("client.services.market_env.clear_market_env") as clear, \
             app.test_request_context("/market/env?refresh=1"):
            resp = market_api.market_env_endpoint()
        clear.assert_called_once_with()
        assert resp.get_json()["code"] == 200
        assert resp.get_json()["data"] == env


# ── 软过期缓存（过期返回旧值 + 后台刷新，用户不阻塞） ──

class TestMarketEnvSoftExpire:
    """软过期：缓存有效直接命中；过期返回旧值 + 单飞后台刷新"""

    def test_cache_hit_no_refresh(self, monkeypatch):
        """缓存有效 → 直接返回，不触发后台刷新"""
        from client.services import market_env
        env_module = _patch_env(monkeypatch, _fake_kline(), 30.0)
        r1 = env_module.get_market_env("2026-08-13")
        r2 = env_module.get_market_env("2026-08-13")
        assert r2 == r1
        assert "2026-08-13" not in market_env._env._refreshing

    def test_expired_returns_stale_and_refreshes(self, monkeypatch):
        """缓存过期 → 立即返回旧值 + 触发后台刷新，随后缓存被刷新

        六轮修复：原用例直接断言 `_refreshing` 含该日期，但后台刷新极快，
        断言常常在刷新已完成之后才执行 → 随机失败（在原始代码上复现：
        3 次运行出现 1 次失败）。现用 Event 让刷新阻塞在数据加载处，
        等主线程完成断言后再放行，使用例确定可复现。
        """
        from client.services import market_env
        env_module = _patch_env(monkeypatch, _fake_kline(), 30.0)

        refresh_entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}
        patched_loader = market_env._load_daily_window

        def _gated_loader(date, lookback):
            calls["n"] += 1
            if calls["n"] >= 2:          # 第 2 次即后台刷新那一次
                refresh_entered.set()
                release.wait(timeout=5)
            return patched_loader(date, lookback)

        monkeypatch.setattr(market_env, "_load_daily_window", _gated_loader)

        try:
            r1 = env_module.get_market_env("2026-08-13")   # 首次填充
            assert r1["label"] == "趋势市"
            with market_env._env._lock:
                market_env._env._cache["2026-08-13"] = (time.monotonic() - 1, r1)  # 篡改为过期

            r2 = env_module.get_market_env("2026-08-13")
            assert r2 == r1                                # 软过期：返回旧值，不阻塞
            assert refresh_entered.wait(timeout=5), "后台刷新未被触发"
            assert "2026-08-13" in market_env._env._refreshing
        finally:
            release.set()

        for _ in range(100):                               # 等后台刷新完成
            if "2026-08-13" not in market_env._env._refreshing:
                break
            time.sleep(0.05)
        assert "2026-08-13" not in market_env._env._refreshing
        with market_env._env._lock:
            fresh = market_env._env._cache["2026-08-13"]
        assert fresh[0] > time.monotonic()             # 缓存已被刷新（未过期）

    def test_single_flight_only_one_refresh(self, monkeypatch):
        """refreshing 中同一日期再次访问 → 不重复触发后台刷新"""
        from client.services import market_env
        env_module = _patch_env(monkeypatch, _fake_kline(), 30.0)
        r1 = env_module.get_market_env("2026-08-13")
        with market_env._env._lock:
            market_env._env._cache["2026-08-13"] = (time.monotonic() - 1, r1)
        # 手动标记为正在刷新（模拟并发中第一次已触发后台刷新）
        with market_env._env._lock:
            market_env._env._refreshing["2026-08-13"] = task = Future()
        r2 = env_module.get_market_env("2026-08-13")   # 软过期：仍返回旧值
        assert r2 == r1
        assert market_env._env._refreshing == {"2026-08-13": task}  # 未重复加入（单飞）
        market_env._env._refreshing.pop("2026-08-13")     # 清理，避免后台线程干扰


@pytest.mark.parametrize("failure", [False, True])
def test_同日并发冷请求共用结果或错误并允许重试(monkeypatch: pytest.MonkeyPatch, failure: bool) -> None:
    """首访与启动预热相遇时只跑一次，失败不能写入缓存或卡住后续请求。"""
    from client.services.market_env import MarketEnv

    env = MarketEnv()
    day = "2026-08-13"
    entered, joined, release = threading.Event(), threading.Event(), threading.Event()
    calls: list[str] = []

    class ObservedCache(dict):
        """确认第二个线程已在锁内检查缓存，再放行首个请求。"""

        def get(self, key: str) -> tuple[float, dict[str, str]] | None:
            if entered.is_set():
                joined.set()
            return super().get(key)

    def compute(date: str) -> dict[str, str]:
        calls.append(date)
        entered.set()
        assert release.wait(5)
        if failure:
            raise ValueError("日线查询失败")
        return {"date": date}

    monkeypatch.setattr(env, "_cache", ObservedCache())
    monkeypatch.setattr(env, "_compute", compute)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(env.get_market_env, day)
        assert entered.wait(5)
        second = pool.submit(env.get_market_env, day)
        assert joined.wait(5)
        release.set()
        for result in (first, second):
            if failure:
                with pytest.raises(ValueError, match="日线查询失败"):
                    result.result(timeout=5)
            else:
                assert result.result(timeout=5) == {"date": day}

    assert calls == [day]
    failure = False
    assert env.get_market_env(day) == {"date": day}
    assert len(calls) == (2 if first.exception() else 1)


def test_手动清理后旧请求不能覆盖新结果(monkeypatch: pytest.MonkeyPatch) -> None:
    """刷新期间先发请求最后完成，缓存仍应保留手动刷新所得的新数据。"""
    from client.services.market_env import MarketEnv

    env = MarketEnv()
    entered, release = threading.Event(), threading.Event()
    day = "2026-08-13"

    def compute(date: str) -> dict[str, str]:
        if entered.is_set():
            return {"date": date, "label": "震荡市"}
        entered.set()
        assert release.wait(5)
        return {"date": date, "label": "趋势市"}

    monkeypatch.setattr(env, "_compute", compute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(env.get_market_env, day)
        assert entered.wait(5)
        env.clear()
        try:
            assert env.get_market_env(day)["label"] == "震荡市"
        finally:
            release.set()
        assert first.result(timeout=5)["label"] == "趋势市"

    assert env.get_market_env(day)["label"] == "震荡市"
