"""kline_from_mysql 支持 end_date（截至某日）截断（模拟盘历史重演用）

覆盖：不带 end_date 返回全量升序；带 end_date 只返回 <= 该日的行；
end_date=None 与省略等价（向后兼容）。
"""
import pytest

from client.services.local_db import get_db
from client.services.qmt_fallback import kline_from_mysql

CODE = "999999.SZ"   # 特殊代码，避免与库内真实数据冲突
DATES = ["2026-09-28", "2026-09-29", "2026-09-30",
         "2026-10-01", "2026-10-02"]


@pytest.fixture
def seeded():
    """在 trade_stock_daily 写入 5 个交易日的合成日K，测后清理"""
    d = get_db("live")
    d.execute_update("DELETE FROM trade_stock_daily WHERE stock_code=%s", (CODE,))
    for i, dt in enumerate(DATES):
        d.execute_update(
            "INSERT INTO trade_stock_daily "
            "(stock_code, trade_date, open_price, high_price, low_price, "
            " close_price, volume) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (CODE, dt, 10.0 + i, 11.0 + i, 9.0 + i, 10.5 + i, 1000 * (i + 1)))
    yield d
    d.execute_update("DELETE FROM trade_stock_daily WHERE stock_code=%s", (CODE,))


def test_no_end_date_returns_all(seeded):
    k = kline_from_mysql(CODE, "1d", count=100)
    assert k["dates"] == [d.replace("-", "") for d in DATES]   # 升序全量


def test_end_date_truncates(seeded):
    k = kline_from_mysql(CODE, "1d", count=100, end_date="2026-09-30")
    assert k["dates"] == ["20260928", "20260929", "20260930"]
    assert k["as_of"] == "20260930"


def test_end_date_none_matches_legacy(seeded):
    a = kline_from_mysql(CODE, "1d", count=100, end_date=None)
    b = kline_from_mysql(CODE, "1d", count=100)
    assert a["dates"] == b["dates"]
