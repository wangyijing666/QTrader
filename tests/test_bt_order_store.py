"""73-SPEC 回测订单特征落库测试（backtest_order_store）

覆盖：
- save_backtest：run 行 + 订单行 INSERT（特征 JSON 含 factors/annual）
- save=False 不触库；落库异常返回 None 不抛（不阻断回测）
- 无 trades 只落 run 行；订单超截量只落订单特征为 None
- 入场特征防前视：切片到入场日为止
"""
import json
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.integration

from client.services import backtest_order_store
from client.services.backtest_order_store import save_backtest


def _fake_kline(n: int = 400) -> pd.DataFrame:
    rng = np.random.RandomState(3)
    base = 100 + np.cumsum(rng.normal(0.05, 0.5, n))
    dates = pd.date_range(end="2026-09-30", periods=n, freq="B")
    return pd.DataFrame({
        "trade_date": dates,
        "open": base + 0.1, "high": base * 1.01,
        "low": base * 0.99, "close": base,
        "volume": 1e6,
    })


def _fake_result(trades: list[dict] | None = None) -> dict:
    return {
        "strategy_key": "macd-box",
        "stock_code": "600519.SH",
        "params": {"box_expiry": 12},
        "period": {"start": "2026-01-05", "end": "2026-09-30", "bars": 180},
        "metrics": {"total_return": 12.3, "win_rate": 55.0},
        "trades": trades if trades is not None else [
            {"entry_date": "20260601", "exit_date": "20260620", "entry_price": 100.0,
             "exit_price": 108.0, "pnl_pct": 8.0, "hold_days": 19,
             "reason": "买入"},
            {"entry_date": "20260710", "exit_date": "20260730", "entry_price": 105.0,
             "exit_price": 99.0, "pnl_pct": -5.7, "hold_days": 20,
             "reason": "买入"},
        ],
    }


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """按真实 DB-API 合同返回游标、主键和事务方法。"""
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.lastrowid = 47
    db = MagicMock()
    db.get_conn.return_value = conn
    monkeypatch.setattr(backtest_order_store, "get_db", lambda _: db)
    return conn


class TestSaveBacktest:
    def test_save_writes_run_and_orders(self, connection: MagicMock) -> None:
        with patch.object(backtest_order_store, "_load_kline", return_value=_fake_kline()):
            assert save_backtest(_fake_result()) == 47
        cur = connection.cursor.return_value.__enter__.return_value
        sql, params = cur.execute.call_args.args
        assert "trade_backtest_run" in sql and params[0] == "macd-box"
        assert json.loads(params[2])["box_expiry"] == 12
        sql, orders = cur.executemany.call_args.args
        assert "trade_backtest_order" in sql and len(orders) == 2
        assert all(len(row) == 9 and row[0] == 47 for row in orders)
        feat = json.loads(orders[0][-1])
        assert "factors" in feat and feat["annual"]["deg_21"] is not None
        connection.commit.assert_called_once()
        connection.rollback.assert_not_called()

    def test_entry_features_no_lookahead(self, connection: MagicMock) -> None:
        """只改变入场日之后的价格，入场特征应逐项一致。"""
        frame = _fake_kline()
        cur = connection.cursor.return_value.__enter__.return_value
        with patch.object(backtest_order_store, "_load_kline", return_value=frame):
            save_backtest(_fake_result())
            original = cur.executemany.call_args.args[1]
            frame.loc[frame["trade_date"] > pd.Timestamp("2026-07-10"), "close"] *= 10
            save_backtest(_fake_result())
        assert original == cur.executemany.call_args.args[1]
        assert all("annual" in json.loads(row[-1]) for row in original)

    def test_save_false_no_db(self, connection: MagicMock) -> None:
        assert save_backtest(_fake_result(), save=False) is None
        connection.cursor.assert_not_called()

    def test_db_error_swallowed(self, connection: MagicMock) -> None:
        cur = connection.cursor.return_value.__enter__.return_value
        cur.executemany.side_effect = RuntimeError("订单写入失败")
        with patch.object(backtest_order_store, "_load_kline", return_value=_fake_kline()):
            assert save_backtest(_fake_result()) is None
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
        connection.close.assert_called_once()

    def test_no_trades_only_run_row(self, connection: MagicMock) -> None:
        assert save_backtest(_fake_result(trades=[])) == 47
        cur = connection.cursor.return_value.__enter__.return_value
        cur.execute.assert_called_once()
        cur.executemany.assert_not_called()
        connection.commit.assert_called_once()

    def test_missing_key_returns_none(self, connection: MagicMock) -> None:
        assert save_backtest({**_fake_result(), "strategy_key": ""}) is None
        connection.cursor.assert_not_called()

    def test_feature_failure_degrades_to_null(self, connection: MagicMock) -> None:
        with patch.object(backtest_order_store, "_load_kline", side_effect=RuntimeError("缺少特征行情")):
            assert save_backtest(_fake_result()) == 47
        rows = connection.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
        assert len(rows) == 2 and all(row[-1] is None for row in rows)
