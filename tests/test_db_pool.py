"""
测试数据库连接池（db_pool）— MySQL QTrader_test 测试库

契约见 spec 19-DB连接池优化SPEC：
- get_conn() 返回 pymysql 原生连接语义（cursor/commit/close），close() 归还池；
- 池复用底层连接（消除每次查询新建 TCP 连接）；
- 失效连接自动重建（pool_pre_ping）；
- execute_query 返回 list[dict]，与 db_config 语义一致；
- local_db 走池后 execute/execute_update/execute_many 行为不变量与直连一致。
"""
import threading
from contextlib import closing

import pytest

pytestmark = pytest.mark.integration

from client.services import db_pool
from client.services.local_db import LocalDB


@pytest.fixture
def db():
    """MySQL 测试库连接（自动建表，走连接池）"""
    d = LocalDB("test")
    d.ensure_schema()
    yield d
    d.close()


def _insert_test_row(db, tag: str, stock_code: str) -> int:
    """插入一条带 __test__ 标记的 order_proposals 行，返回影响行数"""
    return db.execute_update(
        "INSERT INTO order_proposals (stock_code, stock_name, side, qty, status) "
        "VALUES (%s, %s, 'buy', 100, 'pending')",
        (stock_code, f"{tag}_name"),
    )


def _clean_test_data(db) -> None:
    """清理带 __test__ 标记的测试数据（% 值走参数传递，避免 pymysql 格式转义）"""
    db.execute_update("DELETE FROM order_proposals WHERE stock_code LIKE %s", ("__test_pool_%",))


class TestPoolReuse:
    """连接池复用"""

    def test_same_underlying_connection_reused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """新池只有一条空闲连接时，再次借出应复用同一物理连接。"""
        monkeypatch.setattr(db_pool, "_engine", None)
        engine = db_pool._get_engine()
        try:
            with closing(db_pool.get_conn()) as first:
                physical = first.dbapi_connection
            with closing(db_pool.get_conn()) as second:
                assert second.dbapi_connection is physical
        finally:
            engine.dispose()

    def test_get_conn_returns_pymysql_compatible(self):
        """get_conn 返回的连接支持 cursor()/commit()/close()"""
        c = db_pool.get_conn()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone()[0] == 1
            c.commit()
        finally:
            c.close()


class TestPoolConcurrent:
    """多线程并发读写"""

    def test_8_threads_read_write(self, db):
        """8 线程并发插入+查询，无连接错误、结果正确"""
        _clean_test_data(db)
        errors = []

        def worker(i: int) -> None:
            try:
                code = f"__test_pool_{i}"
                for _ in range(5):
                    _insert_test_row(db, "th", code)
                    rows = db.execute(
                        "SELECT stock_code FROM order_proposals WHERE stock_code=%s", (code,)
                    )
                    assert rows, "应能查回刚插入的数据"
                    assert rows[0]["stock_code"] == code
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        _clean_test_data(db)
        assert not errors, f"并发写读出现异常: {errors}"


class TestPoolBrokenConnection:
    """失效连接自动重建"""

    def test_killed_connection_rebuilt(self, db):
        """MySQL 端 KILL 连接后，再次 get_conn 应自动重建（pool_pre_ping）"""
        c = db_pool.get_conn()
        with c.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            conn_id = cur.fetchone()[0]

        # 用另一连接 KILL 掉 c（模拟 MySQL 端断连）
        killer = db_pool.get_conn()
        try:
            with killer.cursor() as cur:
                cur.execute("KILL %s", (conn_id,))
            killer.commit()
        finally:
            killer.close()
        c.close()

        # 再次获取：pre_ping 检测失效 → 重建新连接
        c2 = db_pool.get_conn()
        try:
            with c2.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone()[0] == 1
        finally:
            c2.close()


class TestPoolExecuteQuery:
    """execute_query 池化版本"""

    def test_returns_dict_list(self, db):
        """execute_query 返回 list[dict]，与 db_config 语义一致"""
        code = "__test_pool_eq"
        _clean_test_data(db)
        _insert_test_row(db, "eq", code)
        rows = db_pool.execute_query(
            "SELECT stock_code, stock_name FROM order_proposals WHERE stock_code=%s", (code,)
        )
        _clean_test_data(db)
        assert rows, "应返回查询结果"
        assert rows[0]["stock_code"] == code
        assert rows[0]["stock_name"] == "eq_name"

    def test_empty_result(self, db):
        """无命中返回空列表"""
        _clean_test_data(db)
        rows = db_pool.execute_query(
            "SELECT stock_code FROM order_proposals WHERE stock_code=%s", ("__test_pool_none",)
        )
        assert rows == []


class TestLocalDBBehavior:
    """local_db 走池后行为不变量（回归）"""

    def test_execute_returns_dicts(self, db):
        """execute 返回按列名访问的 dict 列表"""
        code = "__test_pool_dict"
        _clean_test_data(db)
        _insert_test_row(db, "dict", code)
        rows = db.execute("SELECT stock_code, stock_name FROM order_proposals WHERE stock_code=%s", (code,))
        _clean_test_data(db)
        assert rows and rows[0]["stock_code"] == code and rows[0]["stock_name"] == "dict_name"

    def test_execute_update_returns_rowcount(self, db):
        """execute_update 返回影响行数"""
        code = "__test_pool_upd"
        _clean_test_data(db)
        n = _insert_test_row(db, "upd", code)
        assert n == 1
        n2 = db.execute_update("UPDATE order_proposals SET qty=200 WHERE stock_code=%s", (code,))
        assert n2 == 1
        _clean_test_data(db)

    def test_execute_many_batch(self, db):
        """execute_many 批量写入返回总行数"""
        _clean_test_data(db)
        params = [(f"__test_pool_many_{i}", "m") for i in range(10)]
        n = db.execute_many(
            "INSERT INTO order_proposals (stock_code, stock_name, side, qty, status) "
            "VALUES (%s, %s, 'buy', 100, 'pending')",
            params,
        )
        assert n == 10
        rows = db.execute("SELECT COUNT(*) AS c FROM order_proposals WHERE stock_code LIKE %s", ("__test_pool_many_%",))
        assert rows[0]["c"] == 10
        _clean_test_data(db)
