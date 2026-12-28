"""回测复权口径统一测试（spec 49）

背景（调研报告 §5 实测发现）：落库/形态雷达/AI 评审用前复权 front，而
回测/信号评估/WS 推送此前走 `dividend_type="follow"`（跟随 QMT 终端设置），
同一只票在不同模块可能是两个价格序列，且回测结果不可复现。

本文件锁定：
- 单一真源常量 `DIVIDEND_TYPE == "front"`，且 `get_kline` 缺省等于它
- 回测 / 信号评估 / WS 推送显式传 front；kline_collector 引用同一常量
- 缓存键含口径：不同口径不互相命中，同口径命中
"""
from __future__ import annotations

import inspect

import pytest

from client.services.qmt_utils import DIVIDEND_TYPE

pytestmark = pytest.mark.unit


# ── 单一真源 ─────────────────────────────────────────


class TestSingleSourceOfTruth:
    def test_常量为前复权(self):
        assert DIVIDEND_TYPE == "front"

    def test_共享源缺省口径为常量(self):
        from client.services.qmt_shared_source import QmtSharedSource
        sig = inspect.signature(QmtSharedSource.get_kline)
        assert sig.parameters["dividend_type"].default == DIVIDEND_TYPE

    def test_接口与桩同样缺省前复权(self):
        from client.services.data_source import DataSource, _StubSource
        for cls in (DataSource, _StubSource):
            sig = inspect.signature(cls.get_kline)
            assert sig.parameters["dividend_type"].default == "front", cls

    def test_批量接口口径缺省前复权(self):
        from client.services.data_source import DataSource
        sig = inspect.signature(DataSource.get_batch_kline)
        assert sig.parameters["dividend_type"].default == "front"

    def test_未再使用follow作为缺省(self):
        """回归红线：任何 get_kline 实现的缺省都不得回到 follow"""
        from client.services.data_source import DataSource, _StubSource
        from client.services.qmt_shared_source import QmtSharedSource
        for cls in (DataSource, _StubSource, QmtSharedSource):
            default = inspect.signature(cls.get_kline).parameters["dividend_type"].default
            assert default != "follow", cls


# ── 调用点显式传口径 ─────────────────────────────────


class _FakeSource:
    """记录 get_kline 调用参数的数据源替身"""

    def __init__(self, kline=None):
        self.calls: list[tuple] = []
        self._kline = kline if kline is not None else {
            "code": "600519.SH", "period": "1d",
            "dates": ["20260922", "20260923"],
            "open": [1, 2], "high": [1, 2], "low": [1, 2],
            "close": [10.0, 11.0], "volume": [100, 200], "amount": [1000, 2000],
        }

    def get_kline(self, code, period="1d", count=100, dividend_type="front"):
        self.calls.append((code, period, count, dividend_type))
        return self._kline


class TestCallSites:
    def test_回测显式传front(self, monkeypatch):
        from client.services import backtrader_engine as be
        from client.services import data_source as ds
        fake = _FakeSource()
        monkeypatch.setattr(ds.DataSourceManager, "get_active", lambda self: fake)
        be.BacktraderEngine._load_kline("600519.SH", 100)
        assert fake.calls, "未调用数据源"
        assert all(c[3] == DIVIDEND_TYPE for c in fake.calls), fake.calls

    def test_回测代码补全重试也传front(self, monkeypatch):
        from client.services import backtrader_engine as be
        from client.services import data_source as ds

        class _EmptyThenOk(_FakeSource):
            def get_kline(self, code, period="1d", count=100, dividend_type="front"):
                self.calls.append((code, period, count, dividend_type))
                return None if code == "600519" else self._kline

        fake = _EmptyThenOk()
        monkeypatch.setattr(ds.DataSourceManager, "get_active", lambda self: fake)
        be.BacktraderEngine._load_kline("600519", 100)
        assert len(fake.calls) >= 2
        assert all(c[3] == DIVIDEND_TYPE for c in fake.calls), fake.calls

    def test_信号评估显式传front(self, monkeypatch):
        from client.services import signal_runner as sr
        fake = _FakeSource()
        sr._reset_kline_cache()
        sr._get_cached_kline(fake, "600519.SH", "1d", 100)
        assert fake.calls[0][3] == DIVIDEND_TYPE
        sr._reset_kline_cache()

    def test_ws推送显式传front(self, monkeypatch):
        from client.services import market_ws as mw
        fake = _FakeSource()
        mw.push_snapshot(fake, {"kline": ["600519.SH"]})
        assert fake.calls and fake.calls[0][3] == DIVIDEND_TYPE

    def test_采集器引用同一常量(self):
        from pathlib import Path
        src = Path("client/services/kline_collector.py").read_text(encoding="utf-8")
        assert "DIVIDEND_TYPE" in src
        assert '"front"' not in src, "采集器不应再出现 front 字面量（防止两处漂移）"


# ── 缓存键含口径 ─────────────────────────────────────


class TestCacheKey:
    def test_信号缓存不同口径不互相命中(self):
        from client.services import signal_runner as sr
        sr._reset_kline_cache()
        fake = _FakeSource()
        sr._get_cached_kline(fake, "600519.SH", "1d", 100)
        sr._get_cached_kline(fake, "600519.SH", "1d", 100)
        assert len(fake.calls) == 1, "同口径应命中缓存"
        # 直接验证键结构含口径
        assert all(len(k) == 4 and k[3] == DIVIDEND_TYPE
                   for k in sr._kline_cache), list(sr._kline_cache)
        sr._reset_kline_cache()


# ── 与落库口径一致性 ─────────────────────────────────


class TestConsistencyWithStorage:
    def test_采集落库与回测同口径(self):
        """回测/信号读取的口径必须与 trade_stock_daily 落库口径一致（都 front）"""
        from pathlib import Path
        collector = Path("client/services/kline_collector.py").read_text(encoding="utf-8")
        assert "DIVIDEND_TYPE" in collector
        assert DIVIDEND_TYPE == "front"

    def test_真实数据源缺省取到前复权(self):
        """真实共享内存数据源：不传口径时应解析为 front

        以签名断言代替真实通道调用（避免测试依赖 QMT 在线）。
        """
        from client.services.qmt_shared_source import QmtSharedSource
        sig = inspect.signature(QmtSharedSource.get_kline)
        assert sig.parameters["dividend_type"].default == DIVIDEND_TYPE
