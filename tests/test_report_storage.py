"""研报数据 MySQL 存储测试（report_storage）

覆盖 client.services.report_storage 读写封装（mock MySQL 连接）：
  - save_recommend_records：观点变化去重（同券商同评级/目标价跳过）、入库 SQL 与参数
  - save_consensus_record：一致预期幂等入库（预测年度末 report_date、缺 EPS 返回 0）
  - query_stock_report：查询映射、DECIMAL 转 float、日期转字符串
  - get_recently_collected / get_all_stock_codes：采集范围控制 SQL
"""
import datetime
from decimal import Decimal

import pytest

pytestmark = pytest.mark.integration

from client.services import report_storage as rs


class _FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = None
        self.lastrowid = 1
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.executed = (sql, params)
        if "INSERT INTO trade_report_consensus" in sql:
            self.rowcount = 1

    def fetchall(self):
        return self.rows

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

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


def _row(**over):
    base = {
        "stock_code": "600519.SH", "broker": "中信证券", "report_date": datetime.date(2026, 8, 1),
        "rating": "买入", "target_price": 1800.0,
        "title": "需求根基稳固", "url": "https://pdf.dfcfw.com/H3.pdf",
        "eps_forecast_current": None, "eps_forecast_next": None,
        "revenue_forecast": None, "source_file": "eastmoney",
        "created_at": datetime.datetime(2026, 8, 5, 10, 0, 0),
    }
    base.update(over)
    return base


class TestSaveRecommendRecords:
    """评级入库（观点变化去重）"""

    def test_skip_unchanged_opinion(self, monkeypatch):
        # 库中已有相同券商相同评级/目标价 → 跳过，返回 0
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: [
            {"broker": "中信证券", "rating": "买入", "target_price": 1800.0, "report_date": "2026-08-01"},
        ])
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        n = rs.save_recommend_records("600519.SH", [
            {"broker": "中信证券", "report_date": "2026-08-01",
             "rating": "买入", "target_price": 1800.0},
        ])
        assert n == 0

    def test_insert_changed_opinion(self, monkeypatch):
        # 库中该券商观点不同 → 插入，返回 1
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: [
            {"broker": "中信证券", "rating": "增持", "target_price": 1700.0, "report_date": "2026-08-01"},
        ])
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        n = rs.save_recommend_records("600519.SH", [
            {"broker": "中信证券", "report_date": "2026-08-05",
             "rating": "买入", "target_price": 1800.0,
             "title": "需求根基稳固", "url": "https://pdf.dfcfw.com/H3.pdf"},
        ])
        assert n == 1
        sql, params = conn._cursor.executed
        assert "INSERT INTO trade_report_consensus" in sql
        assert params == ("600519.SH", "中信证券", "2026-08-05", "买入", 1800.0,
                          "需求根基稳固", "https://pdf.dfcfw.com/H3.pdf", "eastmoney")

    def test_empty_rows_returns_zero(self, monkeypatch):
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: [])
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        assert rs.save_recommend_records("600519.SH", []) == 0

    def test_none_target_price_skip(self, monkeypatch):
        # 目标价均 None：库中观点相同 → 跳过
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: [
            {"broker": "中信证券", "rating": "买入", "target_price": None, "report_date": "2026-08-01"},
        ])
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        n = rs.save_recommend_records("600519.SH", [
            {"broker": "中信证券", "report_date": "2026-08-01",
             "rating": "买入", "target_price": None},
        ])
        assert n == 0


class TestSaveConsensusRecord:
    """一致预期幂等入库"""

    def test_insert_consensus(self, monkeypatch):
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        n = rs.save_consensus_record("600519.SH", 55.2, 62.8, 660.0, 2026)
        assert n == 1
        sql, params = conn._cursor.executed
        assert "INSERT INTO trade_report_consensus" in sql
        # broker 固定、report_date=预测年度末
        assert params == ("600519.SH", "一致预期", "2026-12-31",
                          Decimal("55.2000"), Decimal("62.8000"), Decimal("660.00"), "ths_consensus")

    def test_unchanged_and_missing_profit_preserve_previous(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = _FakeConn([(Decimal("55.2000"), Decimal("62.8000"), Decimal("660.00"))])
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        assert rs.save_consensus_record("600519.SH", 55.20001, 62.8, None, 2026) == 0
        assert rs.save_consensus_record("600519.SH", 55.3, 62.8, None, 2026) == 1
        assert conn._cursor.executed[1][5] == Decimal("660.00")

    def test_no_eps_returns_zero(self, monkeypatch):
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        assert rs.save_consensus_record("600519.SH", None, None, 660.0, 2026) == 0


class TestQueryStockReport:
    """查询映射 + 分页"""

    def _query_results(self, total, rows):
        """构造 query_stock_report 的三段 execute_query 返回（COUNT / 分页 / 评级分布）"""
        return [
            [{"c": total}],   # COUNT
            rows,             # 分页数据
            [{"rating": "买入"}, {"rating": "增持"}],  # 评级分布
        ]

    def test_query_mapping(self, monkeypatch):
        seq = iter(self._query_results(2, [
            _row(),
            _row(broker="一致预期", report_date=datetime.date(2026, 12, 31), rating=None,
                 target_price=None, eps_forecast_current=55.2,
                 eps_forecast_next=62.8, revenue_forecast=660.0,
                 source_file="ths_consensus"),
        ]))
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: next(seq))
        res = rs.query_stock_report("600519.SH")
        assert res["total"] == 2
        assert res["page"] == 1
        assert res["page_size"] == 10
        item = res["items"][0]
        assert item["broker"] == "中信证券"
        assert item["report_date"] == "2026-08-01"
        assert item["target_price"] == 1800.0
        assert item["title"] == "需求根基稳固"
        assert item["url"] == "https://pdf.dfcfw.com/H3.pdf"
        assert item["source_file"] == "eastmoney"
        # 一致预期行字段
        consensus = res["items"][1]
        assert consensus["eps_forecast_current"] == 55.2
        assert consensus["revenue_forecast"] == 660.0
        assert isinstance(consensus["eps_forecast_current"], float)
        # 评级分布
        assert res["rating_dist"] == [
            {"label": "买入", "count": 1, "pct": 50},
            {"label": "增持", "count": 1, "pct": 50},
            {"label": "中性", "count": 0, "pct": 0},
            {"label": "减持", "count": 0, "pct": 0},
            {"label": "卖出", "count": 0, "pct": 0},
        ]

    def test_query_pagination_sql(self, monkeypatch):
        captured = []

        def fake_execute(sql, params):
            captured.append((sql, params))
            if "COUNT(*)" in sql:
                return [{"c": 25}]
            return []

        monkeypatch.setattr(rs, "execute_query", fake_execute)
        res = rs.query_stock_report("600519.SH", page=2, page_size=10)
        # 分页 SQL 带 LIMIT/OFFSET
        paged = [(s, p) for s, p in captured if "LIMIT %s" in s]
        assert paged
        sql, params = paged[0]
        assert "ORDER BY report_date DESC" in sql
        assert "LIMIT %s OFFSET %s" in sql
        assert params == ("600519.SH", 10, 10)  # offset = (page-1)*page_size = 10
        assert res["total"] == 25
        assert res["page"] == 2
        assert res["page_size"] == 10

    def test_institutional_scope_filters_before_pagination(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """总数与页内记录须使用相同的机构范围。"""
        calls: list[tuple[str, tuple]] = []

        def query(sql: str, params: tuple) -> list[dict]:
            calls.append((sql, params))
            return [{"c": 2}] if "COUNT(*)" in sql else [_row()]

        monkeypatch.setattr(rs, "execute_query", query)
        result = rs.query_stock_report("600519.SH", page=2, page_size=1, institution_only=True)

        for sql, _ in calls[:2]:
            assert "broker <> %s" in sql and "source_file <> %s" in sql
        assert calls[0][1] == ("600519.SH", "一致预期", "ths_consensus")
        assert calls[1][1] == (*calls[0][1], 1, 1)
        assert result["total"] == 2 and result["items"][0]["stock_code"] == "600519.SH"

    def test_empty(self, monkeypatch):
        seq = iter([
            [{"c": 0}],  # COUNT
            [],          # 分页
            [],          # 评级分布
        ])
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: next(seq))
        res = rs.query_stock_report("000001.SZ")
        assert res["total"] == 0
        assert res["items"] == []
        assert res["rating_dist"] == [
            {"label": "买入", "count": 0, "pct": 0},
            {"label": "增持", "count": 0, "pct": 0},
            {"label": "中性", "count": 0, "pct": 0},
            {"label": "减持", "count": 0, "pct": 0},
            {"label": "卖出", "count": 0, "pct": 0},
        ]


class TestCollectScope:
    """采集范围控制"""

    def test_recently_collected(self, monkeypatch):
        monkeypatch.setattr(rs, "_ensure_collect_log_table", lambda: None)
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: [
            {"stock_code": "600519.SH"}, {"stock_code": "000001.SZ"},
        ])
        got = rs.get_recently_collected(days=7)
        assert got == {"600519.SH", "000001.SZ"}

    def test_all_stock_codes(self, monkeypatch):
        """get_all_stock_codes 使用缓存版本，需要 trade_stock_daily 表"""
        try:
            from client.services.db_pool import execute_query
            rows = execute_query("SHOW TABLES LIKE 'trade_stock_daily'")
            if not rows:
                pytest.skip("需要 trade_stock_daily 表")
        except Exception:
            pytest.skip("数据库连接失败")
        # 只验证函数可调用且返回列表
        result = rs.get_all_stock_codes()
        assert isinstance(result, list)

    def test_delete_old_reports(self, monkeypatch):
        conn = _FakeConn()
        conn._cursor.rowcount = 5
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        deleted = rs.delete_old_reports("600519.SH", "2023-08-05")
        assert deleted == 5
        sql, params = conn._cursor.executed
        assert "DELETE FROM trade_report_consensus" in sql
        assert params == ("600519.SH", "eastmoney", "2023-08-05")


class TestCollectLog:
    """H7 独立采集日志表：观点无变化时 created_at 不再刷新导致每天全量重采"""

    def test_mark_collected_upserts(self, monkeypatch):
        """mark_collected 对同股票 upsert 采集时间（幂等刷新 collected_at）"""
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        rs.mark_collected("600519.SH")
        sql, params = conn._cursor.executed
        assert "trade_report_collect_log" in sql
        assert "ON DUPLICATE KEY UPDATE" in sql.upper()
        assert params == ("600519.SH",)

    def test_ensure_creates_log_table(self, monkeypatch):
        """惰性建表 SQL 幂等"""
        rs._collect_log_table_ready = False  # 重置进程内标志
        conn = _FakeConn()
        monkeypatch.setattr(rs, "get_connection", lambda: conn)
        rs._ensure_collect_log_table()
        sql, _ = conn._cursor.executed
        assert "CREATE TABLE IF NOT EXISTS trade_report_collect_log" in sql

    def test_get_recently_collected_from_log(self, monkeypatch):
        """跳过集合来自独立采集日志表（而非 consensus 的 created_at）"""
        captured = {}
        monkeypatch.setattr(rs, "_ensure_collect_log_table", lambda: None)
        monkeypatch.setattr(rs, "execute_query", lambda sql, params: (
            captured.update(sql=sql, params=params) or []))
        got = rs.get_recently_collected(days=7)
        assert got == set()
        assert "trade_report_collect_log" in captured["sql"]
        assert "trade_report_consensus" not in captured["sql"]
