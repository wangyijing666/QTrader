"""
测试本地数据库 (local_db) — MySQL QTrader 测试库

连接隔离的 QTrader_test 测试库（由 conftest 保证建库），
验证 LocalDB 的建表幂等 / execute / execute_update / execute_many / 单例。
所有测试数据使用 __test__ 标记，teardown 清理。
"""
import pytest

pytestmark = pytest.mark.integration

from client.services.local_db import LocalDB, get_db

_ALL_TABLES = [
    "pending_orders",
    "plan_reviews",
    "archivist_actions",
    "market_sentiment_history",
    "macro_indicators",
    "strategy_signals_cache",
    "order_proposals",
]


@pytest.fixture
def db():
    """MySQL 测试库连接（自动建表）"""
    d = LocalDB("test")
    d.ensure_schema()
    yield d
    d.close()


def _clean_test_data() -> None:
    """清理带 __test__ 标记的测试数据"""
    d = get_db("live")
    d.execute_update("DELETE FROM order_proposals WHERE stock_code LIKE %s", ("__test__%",))
    d.execute_update("DELETE FROM strategy_signals_cache WHERE stock_code LIKE %s", ("__test__%",))


class TestLocalDBSchema:
    """建表"""

    def test_ensure_schema_creates_all_tables(self, db):
        """建表应包含全部 7 张业务表"""
        rows = db.execute("SHOW TABLES")
        tables = [list(r.values())[0] for r in rows]
        for t in _ALL_TABLES:
            assert t in tables

    def test_ensure_schema_idempotent(self, db):
        """重复建表不报错（IF NOT EXISTS）"""
        db.ensure_schema()
        db.ensure_schema()


class TestLocalDBExecute:
    """读写"""

    def test_insert_and_query(self, db):
        """execute_update 插入后 execute 能查回"""
        try:
            db.execute_update(
                "INSERT INTO order_proposals (stock_code, stock_name, side, qty, price, reason, status, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,'pending',NOW())",
                ("__test__1.SH", "测试", "buy", 100, 10.0, "单测"),
            )
            rows = db.execute(
                "SELECT id, stock_code, status FROM order_proposals WHERE stock_code=%s", ("__test__1.SH",)
            )
            assert len(rows) == 1
            assert rows[0]["stock_code"] == "__test__1.SH"
            assert rows[0]["status"] == "pending"
        finally:
            _clean_test_data()

    def test_execute_update_rowcount(self, db):
        """execute_update 返回受影响行数，且 update 生效"""
        try:
            db.execute_update(
                "INSERT INTO order_proposals (stock_code, side, qty, status, created_at) "
                "VALUES (%s,'buy',100,'pending',NOW())",
                ("__test__2.SH",),
            )
            n = db.execute_update(
                "UPDATE order_proposals SET status='confirmed' WHERE stock_code=%s", ("__test__2.SH",)
            )
            assert n == 1
            rows = db.execute("SELECT status FROM order_proposals WHERE stock_code=%s", ("__test__2.SH",))
            assert rows[0]["status"] == "confirmed"
        finally:
            _clean_test_data()

    def test_execute_many_batch_insert(self, db):
        """execute_many 批量写入全部生效"""
        try:
            data = [
                ("__test__3.SH", "buy", "2026-08-05"),
                ("__test__4.SH", "sell", "2026-08-05"),
            ]
            db.execute_many(
                "INSERT INTO strategy_signals_cache (strategy_key, stock_code, `signal`, scan_date) "
                "VALUES ('unit_test',%s,%s,%s)",
                data,
            )
            rows = db.execute(
                "SELECT stock_code FROM strategy_signals_cache WHERE strategy_key=%s", ("unit_test",)
            )
            assert {r["stock_code"] for r in rows} == {"__test__3.SH", "__test__4.SH"}
        finally:
            _clean_test_data()


class TestLocalDBSingleton:
    """单例与 mode"""

    def test_get_db_singleton(self):
        """同一 mode 应返回同一实例"""
        a = get_db("live")
        b = get_db("live")
        assert a is b

    def test_mode_param_accepted(self):
        """mode 参数保留兼容（MySQL 下业务表全局共享）"""
        d = LocalDB("live")
        assert d.mode == "live"
