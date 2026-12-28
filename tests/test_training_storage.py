"""训练成绩 MySQL 存储测试（training_storage）

覆盖 client.services.training_storage 读写封装（mock MySQL 连接）：
  - save_training_record：保存成绩并返回自增 id、必填字段校验
  - query_training_records：查询映射、buy_points 反序列化、mode 过滤、缺省值
"""
import pytest

pytestmark = pytest.mark.integration

from client.services import training_storage as ts


class _FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = None
        self.lastrowid = 1001

    def execute(self, sql, params=None):
        self.executed = (sql, params)

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class _FakeConn:
    def __init__(self, rows=None):
        self._cursor = _FakeCursor(rows)

    def cursor(self):
        return self._cursor

    def commit(self):
        pass

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _reset_table_ready():
    """每个用例前重置惰性建表标志，避免跨用例污染"""
    ts._table_ready = False
    yield
    ts._table_ready = False


def _record(**over):
    base = {
        "mode": "daily", "stock_code": "600519.SH", "stock_name": "贵州茅台",
        "start_date": "2025-08-01", "end_date": "2026-08-01",
        "initial_capital": 100000.0, "final_assets": 110000.0,
        "return_pct": 10.0, "trade_count": 4,
        "buy_points": [{"side": "buy", "price": 1000.0, "qty": 100, "day": 0}],
    }
    base.update(over)
    return base


class TestSaveTrainingRecord:
    """保存成绩"""

    def test_save_returns_id(self, monkeypatch):
        conn = _FakeConn()
        monkeypatch.setattr(ts, "get_connection", lambda: conn)
        rid = ts.save_training_record(_record())
        assert rid == 1001
        # 校验落库 SQL 与参数
        sql, params = conn._cursor.executed
        assert "INSERT INTO training_records" in sql
        assert params[0] == "daily"
        assert params[1] == "600519.SH"
        assert '"side": "buy"' in params[9]  # buy_points 已序列化为 JSON 字符串

    def test_missing_mode_raises(self, monkeypatch):
        conn = _FakeConn()
        monkeypatch.setattr(ts, "get_connection", lambda: conn)
        rec = _record(mode="")
        with pytest.raises(ValueError, match="mode/stock_code"):
            ts.save_training_record(rec)

    def test_missing_code_raises(self, monkeypatch):
        conn = _FakeConn()
        monkeypatch.setattr(ts, "get_connection", lambda: conn)
        with pytest.raises(ValueError, match="mode/stock_code"):
            ts.save_training_record(_record(stock_code=""))


class TestQueryTrainingRecords:
    """查询成绩"""

    def _row(self):
        return {
            "id": 1, "mode": "daily", "stock_code": "600519.SH",
            "stock_name": "贵州茅台", "start_date": "2025-08-01",
            "end_date": "2026-08-01", "initial_capital": 100000.0,
            "final_assets": 110000.0, "return_pct": 10.0, "trade_count": 4,
            "buy_points": '[{"side": "buy", "price": 1000.0, "qty": 100, "day": 0}]',
            "created_at": "2026-08-04 10:00:00",
        }

    def test_query_mapping_and_json(self, monkeypatch):
        conn = _FakeConn([self._row()])
        monkeypatch.setattr(ts, "get_connection", lambda: conn)
        monkeypatch.setattr(ts, "execute_query", lambda sql, params: [self._row()])
        res = ts.query_training_records()
        assert len(res) == 1
        item = res[0]
        assert item["stock_code"] == "600519.SH"
        # DECIMAL 字段转 float、datetime 转字符串
        assert item["return_pct"] == 10.0
        assert isinstance(item["return_pct"], float)
        assert item["created_at"] == "2026-08-04 10:00:00"
        # buy_points 反序列化
        assert item["buy_points"] == [{"side": "buy", "price": 1000.0, "qty": 100, "day": 0}]

    def test_query_mode_filter_builds_sql(self, monkeypatch):
        captured = {}

        def fake_execute_query(sql, params=None):
            captured["sql"] = sql
            captured["params"] = params
            return []

        monkeypatch.setattr(ts, "execute_query", fake_execute_query)
        ts.query_training_records(mode="intraday", limit=10)
        assert "WHERE mode = %s" in captured["sql"]
        assert tuple(captured["params"]) == ("intraday", 10)

    def test_empty_buy_points(self, monkeypatch):
        row = self._row()
        row["buy_points"] = None
        monkeypatch.setattr(ts, "execute_query", lambda sql, params: [row])
        res = ts.query_training_records()
        assert res[0]["buy_points"] == []
