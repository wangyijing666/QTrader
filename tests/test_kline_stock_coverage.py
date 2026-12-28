"""日K「逐股最新交易日」完整性判定（101-SPEC 衍生修复 A 的测试）

整体覆盖率 ≥95% 会掩盖个股缺口：2026-10-21 实测 6928/6936 = 99.88% 判完整，
但 8 只股票永远停在前一交易日，后续每轮采集都被"已完整"跳过。

本模块把判定口径改为「每只股票是否都有目标交易日数据」。
"""
from __future__ import annotations

from datetime import date

import pytest

pytestmark = pytest.mark.unit

from client.services.kline_probe import stock_latest_dates


def _query_factory(rows_by_sql):
    """构造假的 execute_query：按 SQL 关键字返回不同结果"""
    def query(sql, params=None):
        if "GROUP BY stock_code" in sql:
            return rows_by_sql["latest"]
        return rows_by_sql.get("other", [])
    return query


class TestStockLatestDates:
    def test_returns_per_stock_max_date(self):
        """返回每只股票的最新交易日"""
        q = _query_factory({"latest": [
            {"stock_code": "600519.SH", "max_date": date(2026, 10, 21)},
            {"stock_code": "000001.SZ", "max_date": date(2026, 10, 20)},
        ]})
        got = stock_latest_dates(query_fn=q)
        assert got["600519.SH"] == date(2026, 10, 21)
        assert got["000001.SZ"] == date(2026, 10, 20)

    def test_empty_table_returns_empty(self):
        """空表返回空字典，不抛异常"""
        assert stock_latest_dates(query_fn=_query_factory({"latest": []})) == {}

    def test_none_max_date_skipped(self):
        """max_date 为 None 的股票不计入（该股无任何记录）"""
        q = _query_factory({"latest": [
            {"stock_code": "600519.SH", "max_date": None},
            {"stock_code": "000001.SZ", "max_date": date(2026, 10, 21)},
        ]})
        got = stock_latest_dates(query_fn=q)
        assert "600519.SH" not in got
        assert "000001.SZ" in got

    def test_string_date_parsed(self):
        """驱动返回字符串日期时也能解析"""
        q = _query_factory({"latest": [
            {"stock_code": "600519.SH", "max_date": "2026-10-21"},
        ]})
        assert stock_latest_dates(query_fn=q)["600519.SH"] == date(2026, 10, 21)
