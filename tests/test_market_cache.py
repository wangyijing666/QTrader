"""
行情快照缓存服务测试

测试覆盖：
- 缓存写入与读取
- 内存缓存与数据库缓存同步
- 缓存过期与清理
- TTL 计算
- 统计信息获取
"""
import json
import pytest

pytestmark = pytest.mark.integration
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock


@pytest.fixture(scope="module", autouse=True)
def setup_test_database():
    """确保测试数据库有 market_snapshot_cache 表"""
    try:
        from client.services.db_pool import get_conn

        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT COUNT(*)
                    FROM information_schema.tables
                    WHERE table_schema = DATABASE()
                    AND table_name = 'market_snapshot_cache'
                """)
                exists = cursor.fetchone()[0]

                if not exists:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS market_snapshot_cache (
                            id BIGINT AUTO_INCREMENT PRIMARY KEY,
                            cache_key VARCHAR(50) NOT NULL,
                            trade_date DATE NOT NULL,
                            data_json JSON NOT NULL,
                            data_source VARCHAR(20) DEFAULT 'qmt_http',
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                            expires_at DATETIME,
                            UNIQUE KEY idx_snapshot_key_date (cache_key, trade_date),
                            INDEX idx_snapshot_expires (expires_at)
                        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """)
                    conn.commit()
                    print("Created market_snapshot_cache table in test database")
        finally:
            conn.close()
    except Exception as e:
        print(f"Warning: Could not setup test database: {e}")
        pytest.skip("Database not available")


@pytest.fixture
def sample_snapshot_data():
    """测试用行情快照数据"""
    return {
        "limit_up_count": 50,
        "limit_down_count": 10,
        "blown_up_count": 5,
        "stocks": [
            {"code": "600519.SH", "name": "贵州茅台", "change_pct": 2.5},
        ],
    }


class TestMarketCache:
    """行情快照缓存测试"""

    def test_set_cached_snapshot_success(self, sample_snapshot_data):
        """测试缓存写入成功"""
        from client.services.market_cache import set_cached_snapshot

        result = set_cached_snapshot("limit_up_down", sample_snapshot_data)
        assert result is True

    def test_set_cached_snapshot_none_data(self):
        """测试 None 数据写入失败"""
        from client.services.market_cache import set_cached_snapshot

        result = set_cached_snapshot("limit_up_down", None)
        assert result is False

    def test_get_cached_snapshot_hit(self, sample_snapshot_data):
        """测试缓存命中"""
        from client.services.market_cache import set_cached_snapshot, get_cached_snapshot

        # 写入缓存
        set_cached_snapshot("limit_up_down_test", sample_snapshot_data)

        # 读取缓存
        result = get_cached_snapshot("limit_up_down_test")
        assert result is not None
        assert result["limit_up_count"] == 50

    def test_get_latest_cached_snapshot_returns_date(self, sample_snapshot_data):
        """历史兜底必须同时返回最近快照日期，前端才能明确标识截至日。"""
        from client.services.market_cache import get_latest_cached_snapshot, set_cached_snapshot

        key = "test_latest_stale_snapshot"
        assert set_cached_snapshot(key, sample_snapshot_data) is True

        hit = get_latest_cached_snapshot(key)
        assert hit is not None
        data, trade_date = hit
        assert data["limit_up_count"] == 50
        assert trade_date == datetime.now().strftime("%Y-%m-%d")

    def test_get_cached_snapshot_miss(self):
        """测试缓存未命中"""
        from client.services.market_cache import get_cached_snapshot

        result = get_cached_snapshot("nonexistent_key")
        assert result is None

    def test_cleanup_expired_snapshots(self, sample_snapshot_data):
        """测试清理过期缓存"""
        from client.services.market_cache import (
            set_cached_snapshot,
            cleanup_expired_snapshots,
            get_cached_snapshot,
            _memory_cache,
        )

        # 清空内存缓存
        _memory_cache.clear()

        # 写入缓存
        set_cached_snapshot("test_cleanup", sample_snapshot_data)

        # 手动设置过期时间
        from client.services.db_pool import get_conn

        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE market_snapshot_cache
                    SET expires_at = DATE_SUB(NOW(), INTERVAL 1 HOUR)
                    WHERE cache_key = 'test_cleanup'
                """)
            conn.commit()
        finally:
            conn.close()

        # 清理过期缓存
        deleted = cleanup_expired_snapshots()
        assert deleted >= 1

        # 清空内存缓存
        _memory_cache.clear()

        # 验证已清理
        result = get_cached_snapshot("test_cleanup")
        assert result is None

    def test_is_trading_time(self):
        """测试交易时段判断"""
        from client.services.market_cache import _is_trading_time

        result = _is_trading_time()
        assert isinstance(result, bool)

    def test_calc_expires_at(self):
        """测试过期时间计算"""
        from client.services.market_cache import _calc_expires_at

        expires = _calc_expires_at("limit_up_down")
        assert isinstance(expires, datetime)
        assert expires > datetime.now()

    def test_get_snapshot_cache_stats(self):
        """测试获取缓存统计信息"""
        from client.services.market_cache import get_snapshot_cache_stats

        stats = get_snapshot_cache_stats()
        assert "total" in stats
        assert "valid" in stats
        assert "expired" in stats
        assert "today" in stats
        assert "memory_cache_size" in stats

    def test_memory_cache_hit(self, sample_snapshot_data):
        """测试内存缓存命中"""
        from client.services.market_cache import set_cached_snapshot, get_cached_snapshot, _memory_cache

        # 清空内存缓存
        _memory_cache.clear()

        # 写入缓存
        set_cached_snapshot("test_memory", sample_snapshot_data)

        # 第一次读取（从数据库）
        result1 = get_cached_snapshot("test_memory")
        assert result1 is not None

        # 第二次读取（应从内存）
        result2 = get_cached_snapshot("test_memory")
        assert result2 is not None
        assert result2["limit_up_count"] == 50

    def test_different_cache_keys(self, sample_snapshot_data):
        """测试不同缓存键独立"""
        from client.services.market_cache import set_cached_snapshot, get_cached_snapshot, _memory_cache

        _memory_cache.clear()

        data1 = {"type": "limit_up"}
        data2 = {"type": "sentiment"}

        set_cached_snapshot("key1", data1)
        set_cached_snapshot("key2", data2)

        result1 = get_cached_snapshot("key1")
        result2 = get_cached_snapshot("key2")

        assert result1 is not None
        assert result2 is not None
        assert result1["type"] == "limit_up"
        assert result2["type"] == "sentiment"
