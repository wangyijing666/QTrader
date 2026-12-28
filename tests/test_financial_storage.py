"""
财务存储层单元测试

覆盖 client.services.financial_storage 的：
  - 纯解析逻辑（可离线运行，无需 MySQL/QMT）：
    _prev_quarter_end / _report_type / _safe_divide / parse_financial_tables /
    parse_contextinfo_financial（新旧两版结构）
  - 查询字段映射（mock MySQL 连接）

遵循 3A：Arrange（准备）-> Act（执行）-> Assert（断言）。
"""
from datetime import date

import pandas as pd
import pytest

pytestmark = pytest.mark.integration

from client.services import financial_storage as fs


class TestPrevQuarterEnd:
    """季度末映射：值段开始日 → 不晚于它的最近标准季度末"""

    def test_q1_mid(self):
        assert fs._prev_quarter_end("20230331") == "2023-03-31"

    def test_q2_mid(self):
        assert fs._prev_quarter_end("20230630") == "2023-06-30"

    def test_q3_start_after(self):
        assert fs._prev_quarter_end("20231009") == "2023-09-30"

    def test_year_start(self):
        assert fs._prev_quarter_end("20240102") == "2023-12-31"

    def test_year_end(self):
        assert fs._prev_quarter_end("20251231") == "2025-12-31"

    def test_january_early(self):
        assert fs._prev_quarter_end("20230103") == "2022-12-31"


class TestReportType:
    """报告期日期 → Q1/Q2/Q3/Q4"""

    def test_q1(self):
        assert fs._report_type("20230331") == "Q1"

    def test_q2(self):
        assert fs._report_type("20250630") == "Q2"

    def test_q3(self):
        assert fs._report_type("20250930") == "Q3"

    def test_q4(self):
        assert fs._report_type("20241231") == "Q4"

    def test_unknown_default_q4(self):
        assert fs._report_type("20241130") == "Q4"


class TestSafeDivide:
    """安全除法与钳位"""

    def test_normal(self):
        assert fs._safe_divide(10, 5) == 2.0

    def test_zero_divisor(self):
        assert fs._safe_divide(10, 0) is None

    def test_none_input(self):
        assert fs._safe_divide(None, 5) is None

    def test_pct(self):
        assert fs._safe_divide(1, 4, pct=True) == 25.0

    def test_clamp_upper(self):
        assert fs._safe_divide(1e9, 1, pct=True) == 999999.9999


class TestParseFinancialTables:
    """xtdata 报表 {表: DataFrame} → 财务记录（含派生指标）"""

    def _tables(self):
        return {
            "PershareIndex": pd.DataFrame([
                {"m_timetag": 20250331, "s_fa_eps_basic": 21.38,
                 "du_return_on_equity": 10.93, "sales_gross_profit": 91.97,
                 "gear_ratio": 12.1, "s_fa_bps": 280.0, "s_fa_ocfps": 30.0},
            ]),
            "Income": pd.DataFrame([
                {"m_timetag": 20250331, "revenue": 51443450583.77,
                 "net_profit_incl_min_int_inc": 27774636011.61},
            ]),
            "Balance": pd.DataFrame([
                {"m_timetag": 20250331, "tot_assets": 290000000000.0,
                 "tot_liab": 34000000000.0, "total_equity": 250000000000.0,
                 "total_current_assets": 150000000000.0,
                 "total_current_liability": 30000000000.0},
            ]),
            "CashFlow": pd.DataFrame([
                {"m_timetag": 20250331, "net_cash_flows_oper_act": 20000000000.0},
            ]),
        }

    def test_parse_basic_fields(self):
        recs = fs.parse_financial_tables(self._tables())
        assert len(recs) == 1
        r = recs[0]
        assert r["report_date"] == "2025-03-31"
        assert r["report_type"] == "Q1"
        assert r["revenue"] == 51443450583.77
        assert r["net_profit"] == 27774636011.61
        assert r["eps"] == 21.38
        assert r["roe"] == 10.93

    def test_parse_derived_indicators(self):
        recs = fs.parse_financial_tables(self._tables())
        r = recs[0]
        # roa = 净利/总资产
        assert r["roa"] == pytest.approx(27774636011.61 / 290000000000.0 * 100, rel=1e-3)
        # net_margin = 净利/营收
        assert r["net_margin"] == pytest.approx(27774636011.61 / 51443450583.77 * 100, rel=1e-3)
        # debt_ratio 优先取 PershareIndex.gear_ratio（12.1），非计算
        assert r["debt_ratio"] == 12.1
        # current_ratio = 流动资产/流动负债
        assert r["current_ratio"] == pytest.approx(150000000000.0 / 30000000000.0, rel=1e-3)

    def test_empty_tables_returns_empty(self):
        assert fs.parse_financial_tables({}) == []

    def test_missing_pershare_falls_back_income(self):
        tables = {
            "Income": pd.DataFrame([
                {"m_timetag": 20250331, "revenue": 51443450583.77},
            ]),
        }
        recs = fs.parse_financial_tables(tables)
        assert len(recs) == 1
        assert recs[0]["report_date"] == "2025-03-31"


class TestParseContextinfo:
    """ContextInfo 财务解析：新版报告期结构 / 旧版逐日快照归集 / 自动分派"""

    def test_new_report_structure(self):
        data = {"600519.SH": [
            {"end_date": "20250331", "revenue": 51443450583.77,
             "net_profit_incl_min_int_inc": 27774636011.61,
             "s_fa_eps_basic": 21.38, "du_return_on_equity": 10.93,
             "sales_gross_profit": 91.97, "gear_ratio": 12.1,
             "tot_assets": 290000000000.0, "tot_liab": 34000000000.0,
             "total_equity": 250000000000.0},
        ]}
        recs = fs.parse_contextinfo_financial(data)
        assert len(recs) == 1
        r = recs[0]
        assert r["report_date"] == "2025-03-31"
        assert r["report_type"] == "Q1"
        assert r["revenue"] == 51443450583.77
        assert r["roe"] == 10.93

    def test_new_structure_multiple_quarters(self):
        data = {"600519.SH": [
            {"end_date": "20250331", "revenue": 51443450583.77, "s_fa_eps_basic": 21.38},
            {"end_date": "20250630", "revenue": 91093762553.97, "s_fa_eps_basic": 36.18},
        ]}
        recs = fs.parse_contextinfo_financial(data)
        assert len(recs) == 2
        assert [r["report_type"] for r in recs] == ["Q1", "Q2"]

    def test_old_daily_snapshot_aggregation(self):
        data = {
            "revenue": {"20230331": 39379301807.75, "20230630": 70987206095.38},
            "s_fa_eps_basic": {"20230331": 16.55, "20230630": 28.64},
        }
        recs = fs.parse_contextinfo_financial(data)
        # 2 个值段 → 2 个报告期（Q1/Q2）
        assert len(recs) == 2
        assert recs[0]["report_date"] == "2023-03-31"
        assert recs[1]["report_date"] == "2023-06-30"

    def test_dispatch_new_vs_old(self):
        # 首键值为 list → 新版报告期；dict → 旧版逐日
        assert fs.parse_contextinfo_financial({"600519.SH": []}) == []
        assert fs.parse_contextinfo_financial({"revenue": {}}) == []

    def test_empty_data(self):
        assert fs.parse_contextinfo_financial({}) == []
        assert fs.parse_contextinfo_financial(None) == []


class TestQueryStockFinancial:
    """查询字段映射（mock MySQL 连接）"""

    class _FakeCursor:
        def __init__(self, rows):
            self.rows = rows
            self.executed = None

        def execute(self, sql, params=None):
            self.executed = (sql, params)

        def fetchall(self):
            return self.rows

        def close(self):
            pass

    class _FakeConn:
        def __init__(self, rows):
            self._cursor = TestQueryStockFinancial._FakeCursor(rows)

        def cursor(self):
            return self._cursor

        def close(self):
            pass

    def _rows(self):
        return [(
            "600519.SH", date(2025, 3, 31), "Q1",
            51443450583.77, 27774636011.61, 10.93, 9.58, 91.97, 53.99,
            12.1, 5.0, 20000000000.0, 290000000000.0, 250000000000.0,
            21.38, 280.0, 30.0,
        )]

    def test_query_mapping(self, monkeypatch):
        conn = self._FakeConn(self._rows())
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        res = fs.query_stock_financial("600519.SH")
        assert res["total"] == 1
        item = res["items"][0]
        assert item["stock_code"] == "600519.SH"
        assert item["report_date"] == "2025-03-31"
        assert item["report_type"] == "Q1"
        assert item["revenue"] == 51443450583.77
        assert item["net_profit"] == 27774636011.61
        assert item["roe"] == 10.93
        assert item["gross_margin"] == 91.97
        assert item["debt_ratio"] == 12.1
        assert item["eps"] == 21.38
        assert item["bps"] == 280.0
        assert item["ocfps"] == 30.0

    def test_query_empty(self, monkeypatch):
        conn = self._FakeConn([])
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        res = fs.query_stock_financial("600519.SH")
        assert res["total"] == 0
        assert res["items"] == []

    def test_query_with_report_type_filter(self, monkeypatch):
        conn = self._FakeConn(self._rows())
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        res = fs.query_stock_financial("600519.SH", report_type="Q1")
        assert res["total"] == 1
        # 确认 filter 分支走了带 report_type 的 SQL
        assert "report_type=%s" in conn._cursor.executed[0]

    def test_query_exact_period_before_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        conn = self._FakeConn([])
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        fs.query_stock_financial("600519.SH", report_period="2020-09-30")
        sql, params = conn._cursor.executed
        assert sql.index("report_date=%s") < sql.index("LIMIT 10")
        assert params == ("600519.SH", "2020-09-30")

    def test_query_limits_to_ten_periods(self, monkeypatch):
        """查询期数上限 10：供前端趋势图(近8期) + 明细表(10行) 使用"""
        conn = self._FakeConn(self._rows())
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        fs.query_stock_financial("600519.SH")
        assert "LIMIT 10" in conn._cursor.executed[0]
        # 按 report_type 过滤分支同样放开到 10 期
        fs.query_stock_financial("600519.SH", report_type="Q2")
        assert "LIMIT 10" in conn._cursor.executed[0]


class _TrackingCursor:
    """带关闭标记的游标，可注入异常验证 finally 清理（H8）"""

    def __init__(self, exc=None):
        self.exc = exc
        self.closed = False

    def execute(self, sql, params=None):
        if self.exc:
            raise self.exc
        self.executed = (sql, params)

    def fetchall(self):
        if self.exc:
            raise self.exc
        return []

    def executemany(self, sql: str, params: list[tuple]) -> None:
        self.executed = (sql, params)

    def close(self):
        self.closed = True


class _TrackingConn:
    def __init__(self, exc=None):
        self._cursor = _TrackingCursor(exc)
        self.exc = exc
        self.closed = False
        self.rolled_back = False

    def cursor(self):
        return self._cursor

    def commit(self):
        if self.exc:
            raise self.exc

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self):
        self.closed = True


def _fin_rec():
    """单条财务记录（save 入参结构）"""
    return {
        "report_date": date(2025, 3, 31), "report_type": "Q1",
        "revenue": 1.0, "net_profit": 2.0, "eps": 0.5, "roe": 1.0, "roa": 1.0,
        "gross_margin": 1.0, "net_margin": 1.0, "debt_ratio": 1.0,
        "current_ratio": 1.0, "operating_cashflow": 1.0, "total_assets": 1.0,
        "total_equity": 1.0, "bps": 1.0, "ocfps": 1.0,
    }


class TestConnectionCleanup:
    """H8 连接资源释放：commit/查询异常时 finally 保证关闭连接（不泄漏）"""

    def test_save_records_commit_error_closes_conn(self, monkeypatch):
        conn = _TrackingConn(exc=RuntimeError("commit 失败"))
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        with pytest.raises(RuntimeError):
            fs.save_financial_records("600519.SH", [_fin_rec()])
        assert conn.rolled_back is True
        assert conn.closed is True
        assert conn._cursor.closed is True

    def test_save_records_many_commit_error_closes_conn(self, monkeypatch):
        conn = _TrackingConn(exc=RuntimeError("commit 失败"))
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        with pytest.raises(RuntimeError):
            fs.save_financial_records_many([("600519.SH", [_fin_rec()])])
        assert conn.rolled_back is True
        assert conn.closed is True
        assert conn._cursor.closed is True

    def test_query_fetch_error_closes_conn(self, monkeypatch):
        conn = _TrackingConn(exc=RuntimeError("fetch 失败"))
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        with pytest.raises(RuntimeError):
            fs.query_stock_financial("600519.SH")
        assert conn.closed is True
        assert conn._cursor.closed is True

    def test_save_records_normal_path_closes_conn(self, monkeypatch):
        conn = _TrackingConn()
        monkeypatch.setattr(fs, "get_connection", lambda: conn)
        n = fs.save_financial_records("600519.SH", [_fin_rec()])
        assert n == 1
        assert conn.closed is True
        assert conn._cursor.closed is True
