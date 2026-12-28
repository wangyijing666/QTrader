"""sim_trading_strategy 的 start_date 列迁移验证（历史重演起始日）"""
from client.services.local_db import get_db


def test_start_date_column_exists():
    cols = {r["Field"] for r in get_db("live").execute(
        "SHOW COLUMNS FROM sim_trading_strategy")}
    assert "start_date" in cols


def test_ensure_schema_idempotent():
    d = get_db("live")
    d.ensure_schema()
    d.ensure_schema()   # 重复调用不应抛（errno 1060 被忽略）
