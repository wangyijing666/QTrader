"""通达信导入所需 MySQL schema 迁移测试（spec 103 Phase 1/2）。"""
from __future__ import annotations

from client.services import tdx_import_service as svc


def test_ensure_schema_migrates_existing_minute_table() -> None:
    calls: list[tuple] = []

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "information_schema.COLUMNS" in sql:
            table, column = params
            if column in ("open_price", "high_price", "low_price", "close_price"):
                return [{"NUMERIC_PRECISION": 10, "NUMERIC_SCALE": 2}]
            existing = {
                ("trade_stock_daily", "data_source"),
                ("trade_stock_minute", "trade_time"),
                ("trade_stock_minute", "amount"),
            }
            return [{"ok": 1}] if (table, column) in existing else []
        if "information_schema.TABLES" in sql:
            return [{"ok": 1}]
        if "information_schema.STATISTICS" in sql:
            table, index = params
            existing = {
                ("trade_stock_minute", "idx_minute_code_time"),
            }
            return [{"ok": 1}] if (table, index) in existing else []
        return []

    def _execute(sql: str, params: tuple = ()) -> None:
        calls.append((sql, params))

    svc.ensure_tdx_schema(query_fn=_query, execute_fn=_execute)

    joined = "\n".join(sql for sql, _ in calls)
    assert "ADD COLUMN period" in joined
    assert "ADD COLUMN data_source" in joined
    assert "DROP INDEX idx_minute_code_time" in joined
    assert "ADD UNIQUE KEY idx_minute_code_period_time" in joined
    assert "MODIFY COLUMN open_price DECIMAL(12,4)" in joined
    assert "ALTER TABLE trade_stock_daily ADD COLUMN data_source" not in joined


def test_ensure_schema_is_noop_when_migrated() -> None:
    calls: list[tuple] = []

    def _query(sql: str, params: tuple = ()) -> list[dict]:
        if "information_schema.STATISTICS" in sql:
            _table, index = params
            return [{"ok": 1}] if index == "idx_minute_code_period_time" else []
        if "NUMERIC_PRECISION" in sql:
            return [{"NUMERIC_PRECISION": 12, "NUMERIC_SCALE": 4}]
        return [{"ok": 1}]

    def _execute(sql: str, params: tuple = ()) -> None:
        calls.append((sql, params))

    svc.ensure_tdx_schema(query_fn=_query, execute_fn=_execute)

    assert not calls
