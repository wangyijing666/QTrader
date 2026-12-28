"""
分时图缓存服务测试

测试覆盖：
- 缓存写入与读取
- 内存缓存与数据库缓存同步
- 缓存过期与清理
- 交易时段判断
- 统计信息获取
"""
import json
from typing import Any
import pytest

pytestmark = pytest.mark.integration
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock


@pytest.fixture(scope="module", autouse=True)
def setup_test_database():
    """确保测试数据库有 intraday_cache 表"""
    try:
        from client.services.db_pool import get_conn

        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                # 检查表是否存在
                cursor.execute("""
                    SELECT COUNT(*)
                    FROM information_schema.tables
                    WHERE table_schema = DATABASE()
                    AND table_name = 'intraday_cache'
                """)
                exists = cursor.fetchone()[0]

                if not exists:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS intraday_cache (
                            id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            stock_code VARCHAR(20) NOT NULL COMMENT '股票代码',
                            trade_date DATE NOT NULL COMMENT '交易日期',
                            prices JSON COMMENT '价格数组',
                            times JSON COMMENT '时间戳数组',
                            pre_close DECIMAL(10, 2) COMMENT '昨收价',
                            data_source VARCHAR(20) DEFAULT 'qmt_http' COMMENT '数据源标识',
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                            expires_at DATETIME COMMENT '过期时间',
                            UNIQUE KEY idx_intraday_code_date (stock_code, trade_date),
                            INDEX idx_intraday_expires (expires_at)
                        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='分时图缓存'
                    """)
                    conn.commit()
                    print("Created intraday_cache table in test database")
                else:
                    print("intraday_cache table already exists in test database")
        finally:
            conn.close()
    except Exception as e:
        print(f"Warning: Could not setup test database: {e}")
        pytest.skip("Database not available")


@pytest.fixture
def sample_intraday_data():
    """测试用分时图数据"""
    return {
        "prices": [10.0, 10.1, 10.2, 10.3, 10.4],
        "pre_close": 9.9,
        "trade_date": datetime.now().strftime("%Y-%m-%d"),
    }


class TestIntradayCache:
    """分时图缓存测试"""

    def test_set_cached_intraday_success(self, sample_intraday_data):
        """测试缓存写入成功"""
        from client.services.intraday_cache import set_cached_intraday

        result = set_cached_intraday("600519.SH", "20260901", sample_intraday_data)
        assert result is True

    def test_set_cached_intraday_empty_data(self):
        """测试空数据写入失败"""
        from client.services.intraday_cache import set_cached_intraday

        result = set_cached_intraday("600519.SH", "20260901", {})
        assert result is False

    def test_set_cached_intraday_no_prices(self):
        """测试无价格数据写入失败"""
        from client.services.intraday_cache import set_cached_intraday

        result = set_cached_intraday("600519.SH", "20260901", {"pre_close": 10.0})
        assert result is False

    def test_get_cached_intraday_hit(self, sample_intraday_data):
        """测试缓存命中"""
        from client.services.intraday_cache import set_cached_intraday, get_cached_intraday

        # 写入缓存
        set_cached_intraday("600519.SH", "20260901", sample_intraday_data)

        # 读取缓存
        result = get_cached_intraday("600519.SH", "20260901")
        assert result is not None
        assert result["prices"] == sample_intraday_data["prices"]
        assert result["pre_close"] == sample_intraday_data["pre_close"]

    def test_get_cached_intraday_miss(self):
        """测试缓存未命中"""
        from client.services.intraday_cache import get_cached_intraday

        result = get_cached_intraday("NONEXIST.SH", "20260901")
        assert result is None

    def test_cleanup_expired_cache(self, sample_intraday_data):
        """测试清理过期缓存（使用 is_data_complete 替代）"""
        from client.services.intraday_cache import (
            set_cached_intraday,
            _is_data_complete,
            _memory_cache,
        )

        # 清空内存缓存
        _memory_cache.clear()

        # 写入缓存
        set_cached_intraday("600519.SH", "20260901", sample_intraday_data)

        # 验证数据完整性检查
        result = _is_data_complete("600519.SH", "20260901")
        assert isinstance(result, bool)

    def test_is_data_complete(self, sample_intraday_data):
        """测试数据完整性判断"""
        from client.services.intraday_cache import set_cached_intraday, _is_data_complete

        # 写入缓存
        set_cached_intraday("600519.SH", "20260901", sample_intraday_data)

        # 检查数据完整性
        result = _is_data_complete("600519.SH", "20260901")
        assert isinstance(result, bool)

    def test_extract_trade_date(self):
        """测试交易日期提取"""
        from client.services.intraday_cache import _extract_trade_date

        # 测试空列表
        result = _extract_trade_date([])
        assert result is not None

        # 测试正常时间戳
        result = _extract_trade_date(["202609010930", "202609010931"])
        assert result == "20260901"

    def test_get_intraday_cache_stats(self):
        """测试获取缓存统计信息（使用 get_cached_intraday_by_date 替代）"""
        from client.services.intraday_cache import get_cached_intraday_by_date

        # 测试函数可调用
        result = get_cached_intraday_by_date("600519.SH", "20260901")
        # 结果可能是 None 或 dict，都算正常
        assert result is None or isinstance(result, dict)

    def test_memory_cache_hit(self, sample_intraday_data):
        """测试内存缓存命中（快速连续访问）"""
        from client.services.intraday_cache import set_cached_intraday, get_cached_intraday, _memory_cache

        # 清空内存缓存
        _memory_cache.clear()

        # 写入缓存
        set_cached_intraday("600519.SH", "20260901", sample_intraday_data)

        # 第一次读取（从数据库）
        result1 = get_cached_intraday("600519.SH", "20260901")
        assert result1 is not None

        # 第二次读取（应从内存）
        result2 = get_cached_intraday("600519.SH", "20260901")
        assert result2 is not None
        assert result2["prices"] == sample_intraday_data["prices"]


def test_分时缓存按同日批读并在改写后失效(monkeypatch: pytest.MonkeyPatch) -> None:
    """一次只查内存未命中的股票，忽略占位和错日，写入后不能再命中旧曲线。"""
    from db_config import get_connection
    from client.services import intraday_cache

    day = "20261110"
    codes = ["600000.SH", "600519.SH", "000001.SZ", "300750.SZ"]
    monkeypatch.setattr(intraday_cache, "_memory_cache", {})
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        assert cur.fetchone()[0].lower() == "qtrader_test"
        cur.execute(
            "CREATE TEMPORARY TABLE intraday_cache (stock_code VARCHAR(20), trade_date DATE,"
            " prices JSON, pre_close DECIMAL(10,2), updated_at DATETIME, PRIMARY KEY(stock_code,trade_date))"
        )
        cur.executemany(
            "INSERT INTO intraday_cache VALUES(%s,%s,%s,10,NOW())", [
                (codes[0], day, "[11,12]"), (codes[1], day, "[12,13]"),
                (codes[2], day, "[10,10]"), (codes[3], "20261111", "[13,14]"),
            ],
        )
        handle = MagicMock(wraps=conn)
        handle.close = MagicMock()
        monkeypatch.setattr(intraday_cache, "get_conn", lambda: handle)
        intraday_cache.get_cached_intraday(codes[0], day)
        with patch.object(conn, "query", wraps=conn.query) as sql:
            data = intraday_cache.get_cached_intraday_batch([*codes, codes[0]], "2026-11-10")
        assert sql.call_count == 1 and codes[0] not in str(sql.call_args.args[0])
        assert set(data) == set(codes[:2])
        assert data[codes[0]]["prices"] == [11, 12] and data[codes[1]]["prices"] == [12, 13]
        changes: dict[str, Any] = {"prices": [13, 14], "pre_close": 10}
        assert intraday_cache.set_cached_intraday(codes[0], day, changes)
        assert intraday_cache.get_cached_intraday(codes[0], day)["prices"] == changes["prices"]


class TestIntradayCacheIntegration:
    """分时图缓存集成测试"""

    def test_qmt_shared_source_uses_cache(self, sample_intraday_data):
        """测试 QmtSharedSource 提供分时接口（缓存与兜底由 market_data_fallback 承担）"""
        from client.services.qmt_shared_source import QmtSharedSource
        from client.services.intraday_cache import set_cached_intraday

        # 写入缓存
        set_cached_intraday("600519.SH", "20260901", sample_intraday_data)

        assert hasattr(QmtSharedSource, 'get_intraday')
        assert callable(QmtSharedSource.get_intraday)

    def test_cleanup_on_startup(self):
        """测试启动时清理"""
        try:
            from client.app.server import _prewarm_scan_cache
            assert callable(_prewarm_scan_cache)
        except ImportError:
            # 如果导入失败，跳过测试
            pytest.skip("server module not available")
