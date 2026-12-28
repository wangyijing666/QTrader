"""分时占位数据判定与拦截测试（2026-09-24）

背景：QMT 的 get_market_data_ex 只读本地缓存，对无缓存的股票返回占位行
（价格全 0、或用昨收价填满，**量额一律全 0**）。批量 sparkline 路径不触发
下载 → 40 只抽样 100% 占位 → 表格 sparkline 画成水平直线；占位还会被写入
DB 缓存，连带污染单只路径（详情页读缓存直接返回）。

判定不能用"价格全等"——一字板股票全天价格相同（= 昨收 × 涨停幅度）是合法
数据，其成交量 > 0。故以"量额全 0"为准；DB 缓存表没有成交量列，退化为
"价格全等 且 值等于 0 或昨收"。
"""
import json

import pytest

from client.services.intraday_cache import (
    is_placeholder_prices, is_placeholder_volume,
)


class TestPlaceholderVolume:
    """成交量判据（_build_intraday 使用，信息最全）"""

    def test_all_zero_is_placeholder(self):
        """量全 0 → 占位（实测 002348.SZ/301318.SZ 的形态）"""
        assert is_placeholder_volume([0, 0, 0]) is True

    def test_empty_is_placeholder(self):
        assert is_placeholder_volume([]) is True

    def test_limit_up_flat_has_volume(self):
        """一字板：价格全等但成交量 > 0 → 合法，不能误杀"""
        assert is_placeholder_volume([100, 200, 300]) is False

    def test_partial_zero_volume_not_placeholder(self):
        assert is_placeholder_volume([10, 0, 5]) is False


class TestPlaceholderPrices:
    """价格判据（DB 缓存读取用——表内只有 prices/pre_close，无成交量列）"""

    def test_all_zero(self):
        assert is_placeholder_prices([0.0, 0.0, 0.0], 10.86) is True

    def test_all_equal_pre_close(self):
        """实测 159241.SZ：价格全等 1.049 且等于其 pre_close"""
        assert is_placeholder_prices([1.049, 1.049], 1.049) is True

    def test_limit_up_flat_not_placeholder(self):
        """一字板涨停价 = 昨收 × 1.1 ≠ 昨收 → 合法"""
        assert is_placeholder_prices([11.0, 11.0], 10.0) is False

    def test_varying_prices_not_placeholder(self):
        assert is_placeholder_prices([10.0, 10.1, 10.2], 9.9) is False

    def test_empty_is_placeholder(self):
        assert is_placeholder_prices([], 10.0) is True


class TestConsolidateBlocksPlaceholder:
    """_build_intraday 返回前拦截占位（源头闸门，所有调用方共享）"""

    @staticmethod
    def _build(prices, volumes):
        from client.services.qmt_shared_source import QmtSharedSource
        bars = {
            "index": ["202609240930", "202609240931"],
            "fields": {
                "close": prices,
                "volume": volumes,
                "amount": [p * v * 100 for p, v in zip(prices, volumes)],
                "open": prices,
            },
        }
        return QmtSharedSource._build_intraday(
            "000001.SZ", bars, 10.86, "20260924")

    def test_all_zero_placeholder_returns_none(self):
        assert self._build([0.0, 0.0], [0, 0]) is None

    def test_limit_up_flat_kept(self):
        """一字板必须保留（量 > 0）"""
        res = self._build([11.0, 11.0], [100, 200])
        assert res is not None
        assert res["prices"] == [11.0, 11.0]

    def test_normal_intraday_kept(self):
        res = self._build([10.1, 10.2], [100, 200])
        assert res is not None
        assert len(res["prices"]) == 2


@pytest.mark.integration
class TestCacheBlocksPlaceholder:
    """DB 缓存读/写两侧都拦占位"""

    def test_set_rejects_placeholder(self):
        from client.services.intraday_cache import set_cached_intraday

        assert set_cached_intraday(
            "PH.SH", "20260901", {"prices": [0.0] * 10, "pre_close": 10.0}
        ) is False

    def test_get_returns_none_for_placeholder_row(self):
        """库里已有占位行（历史遗留）时，读取也视为未命中"""
        from client.services.db_pool import get_conn
        from client.services.intraday_cache import (
            get_cached_intraday, _memory_cache,
        )

        _memory_cache.clear()
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO intraday_cache "
                    "(stock_code, trade_date, prices, pre_close) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE prices=VALUES(prices), "
                    "pre_close=VALUES(pre_close)",
                    ("PH2.SH", "20260901", json.dumps([0.0] * 10), 10.0))
            conn.commit()
        finally:
            conn.close()

        assert get_cached_intraday("PH2.SH", "20260901") is None
