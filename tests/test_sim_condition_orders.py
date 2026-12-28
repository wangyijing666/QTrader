"""77-SPEC 条件触发单测试（sim_condition_orders + sim_engine 接线 + API）

覆盖：
- add：类型/方向/价格校验 + pricetick 取整；from_text 复用 29-SPEC 解析器
- check_condition_orders：sell/buy 触发判定（触及即触发）+ 先卖后买排序
  + 被拦截保持 pending + 触发写 triggered 留痕
- cancel：仅 pending 可撤；非 pending 409 语义
- expire_pending_all：expire_eod 单收盘过期
"""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

from client.services import sim_condition_orders as sco
from client.services.report_dates import BEIJING
from client.services.trading_calendar import TradingCalendar, VERIFIED_SOURCE, VerifiedTradingDays


@pytest.fixture
def known_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定国庆休市及周末，测试不依赖本机交易日历。"""
    sessions = tuple(date.fromisoformat(value) for value in (
        "2026-09-29", "2026-09-30", "2026-10-09", "2026-10-12", "2026-10-13",
    ))
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, sessions)
    monkeypatch.setattr(TradingCalendar, "verified_days", lambda _: calendar)


@pytest.mark.parametrize(("field", "value"), [
    ("qty_pct", True), ("trigger_price", True), ("expire_eod", "false"), ("expire_eod", 1),
])
def test_条件单严格区分数字与布尔值(field: str, value: object) -> None:
    """避免将布尔值当成一元触发或卖出全部可用仓。"""
    from flask import Flask
    from client.app.sim_api import sim_bp

    app = Flask(__name__)
    app.register_blueprint(sim_bp)
    payload = {"stock_code": "600000.SH", "side": "sell", "cond_type": "stop_loss",
               "trigger_price": 10.0, "qty_pct": 0.5, "expire_eod": False, field: value}
    with patch.object(sco, "_ensure_table", side_effect=AssertionError("非法输入不应访问账本")):
        response = app.test_client().post("/api/local/sim/condition-orders", json=payload)
        with pytest.raises(ValueError):
            sco.add_condition_order(**payload)

    assert response.status_code == 400 and response.json["error"]


def test_未运行收盘任务时不能触发过期订单(known_sessions: None) -> None:
    """停机跨节日后，节前盘中单过期，盘后、节中单在首个交易日仍可触发。"""
    template = {"stock_code": "600000.SH", "mount_id": 4, "side": "sell", "cond_type": "stop_loss",
                "trigger_price": 11.0, "qty_pct": 1.0, "status": "pending", "expire_eod": 1}
    pending = [
        {**template, "id": 1, "created_at": datetime(2026, 9, 30, 14, 59, 59)},
        {**template, "id": 2, "created_at": datetime(2026, 9, 30, 15)},
        {**template, "id": 3, "created_at": datetime(2026, 10, 3, 14)},
        {**template, "id": 4, "created_at": datetime(2026, 9, 30, 12), "expire_eod": 0},
        {**template, "id": 5, "created_at": datetime(2026, 10, 3, 14), "status": "cancelled"},
    ]
    action = Mock(return_value={"trade_id": 9})

    quote = {"last": 10, "as_of": datetime(2026, 10, 9, 10, tzinfo=BEIJING)}
    fills = sco.check_condition_orders(action, {"600000.SH": quote}, date(2026, 10, 9), pending=pending)

    assert [row["condition_id"] for row in fills] == [2, 3, 4]
    assert action.call_count == 3


def test_收盘瞬间重新核验待触发清单(known_sessions: None) -> None:
    """取价期间跨收盘时，当日单失效，长期单可继续，读取和检查使用同一时钟。"""
    order = {"stock_code": "600000.SH", "mount_id": 1, "side": "sell", "cond_type": "stop_loss",
             "trigger_price": 11.0, "qty_pct": 1.0, "status": "pending", "created_at": datetime(2026, 10, 9, 13)}
    rows = [{**order, "id": 1, "expire_eod": 1}, {**order, "id": 2, "expire_eod": 0}]
    close = datetime(2026, 10, 9, 7, tzinfo=timezone.utc)
    with patch.object(sco, "list_condition_orders", return_value=rows) as reader:
        fills = sco.check_condition_orders(Mock(return_value={}), {"600000.SH": {"last": 10, "as_of": close}}, close)

    assert reader.call_args.kwargs["now"] == close
    assert [row["condition_id"] for row in fills] == [2]


@pytest.mark.parametrize(("created", "observed"), [
    (None, datetime(2026, 10, 9, 10, tzinfo=BEIJING)),
    (datetime(2026, 10, 9, 9), None),
    (datetime(2026, 10, 9, 9), datetime(2026, 10, 9, 10)),
    (datetime(2026, 10, 9, 10), datetime(2026, 10, 9, 2, 0, 0, 900000, tzinfo=timezone.utc)),
])
def test_condition_without_ordered_times_stays_pending(created: datetime | None, observed: datetime | None) -> None:
    """缺少创建时间、明确时区或同秒无法分先后时，不允许推断已经触发。"""
    pending = {"id": 9, "stock_code": "600000.SH", "mount_id": 1, "side": "sell", "cond_type": "stop_loss",
               "trigger_price": 11, "qty_pct": 1, "status": "pending", "created_at": created}
    action = Mock(return_value={"trade_id": 8})
    quote = {"last": 10, "as_of": observed}

    assert sco.check_condition_orders(action, {"600000.SH": quote}, date(2026, 10, 9), pending=[pending]) == []
    action.assert_not_called()


def test_日历缺失不得把当日单判作长期单(known_sessions: None) -> None:
    """无法核实收盘日期时不判断过期，不落库，已有长期挂单独立可读。"""
    outside = datetime(2026, 10, 14, 16)
    with patch.object(sco, "_ensure_table", return_value=True), \
         patch.object(sco, "execute_query", return_value=[{"found": 1}]) as query, \
         patch.object(sco, "execute_write") as write:
        with pytest.raises(RuntimeError, match="交易日历"):
            sco.list_condition_orders(status="pending", now=outside)
        with pytest.raises(RuntimeError, match="交易日历"):
            sco.expire_due_orders(outside)
        query.side_effect = [[], [{"id": 2, "expire_eod": 0}]]
        remaining = sco.list_condition_orders(status="pending", now=outside)

    assert remaining == [{"id": 2, "expire_eod": 0}]
    write.assert_not_called()


def test_两条隔离连接并发挂相同条件只允许一单() -> None:
    """两个会话通过同一挂载行串行核验，重复单不产生第二条记录。"""
    from client.services.local_db import get_db

    db = get_db("live")
    assert db.execute("SELECT DATABASE() AS db")[0]["db"].lower() == "qtrader_test"
    assert sco._ensure_table()
    mount_id = db.execute_insert(
        "INSERT INTO sim_trading_strategy (stock_code,strategy_key) VALUES ('600000.SH',%s)", (uuid4().hex,))
    gate = Barrier(2, timeout=5)

    def submit(request_id: str) -> str:
        gate.wait()
        try:
            return sco.add_condition_order("600000.SH", "buy", "breakout", 10, mount_id=mount_id,
                                           request_id=request_id)["status"]
        except sco.ConditionOrderConflict:
            return "conflict"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(submit, [uuid4().hex, uuid4().hex]))

        assert sorted(outcomes) == ["conflict", "pending"]
        assert len(sco.list_condition_orders(mount_id=mount_id)) == 1
    finally:
        db.execute_update("DELETE FROM trade_sim_condition_order WHERE mount_id=%s", (mount_id,))
        db.execute_update("DELETE FROM sim_trading_strategy WHERE id=%s", (mount_id,))


def test_隔离账本到期按已核验收盘时间且终态幂等(
    monkeypatch: pytest.MonkeyPatch, known_sessions: None,
) -> None:
    """只读列表先反映过期，自动任务只更新已到期的 pending 且保留历史终态。"""
    from db_config import get_connection
    from client.services import db_pool

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        assert cur.fetchone()[0].lower() == "qtrader_test"
        schema = (Path(__file__).parents[1] / "Mysql" / "QTrader.sql").read_text(encoding="utf-8")
        body = schema.split("CREATE TABLE IF NOT EXISTS trade_sim_condition_order (", 1)[1].split(";", 1)[0]
        cur.execute("CREATE TEMPORARY TABLE trade_sim_condition_order (" + body)
        cur.executemany(
            "INSERT INTO trade_sim_condition_order (id,stock_code,side,cond_type,trigger_price,"
            "status,expire_eod,created_at) VALUES (%s,'600000.SH','sell','stop_loss',10,%s,%s,%s)", [
                (1, "pending", 1, "2026-09-30 14:59:59"), (2, "pending", 1, "2026-09-30 15:00:00"),
                (3, "pending", 1, "2026-10-03 14:00:00"), (4, "pending", 0, "2026-09-30 09:31:00"),
                (5, "triggered", 1, "2026-09-30 11:00:00"), (6, "cancelled", 1, "2026-09-30 11:00:00"),
                (7, "pending", 1, "2026-10-09 15:01:00"),
            ],
        )
        conn.commit()
        lease = Mock(wraps=conn)
        lease.close = Mock()
        monkeypatch.setattr(db_pool, "get_conn", lambda: lease)
        monkeypatch.setattr(sco, "_TABLE_READY", True)
        pre_close = datetime(2026, 10, 9, 6, 59, 59, tzinfo=timezone.utc)
        close = datetime(2026, 10, 9, 15, tzinfo=BEIJING)

        visible = sco.list_condition_orders(status="expired", now=pre_close)
        active = sco.list_condition_orders(status="pending", now=close, limit=2)
        cur.execute("SELECT COUNT(*) FROM trade_sim_condition_order WHERE status='expired'")
        persisted_before = cur.fetchone()[0]
        first = sco.expire_due_orders(pre_close)
        second = sco.expire_due_orders(close)
        repeated = sco.expire_due_orders(datetime(2026, 10, 11, 18))
        cur.execute("SELECT id,status FROM trade_sim_condition_order ORDER BY id")
        states = dict(cur.fetchall())

        assert [row["id"] for row in visible] == [1] and persisted_before == 0
        assert [row["id"] for row in active] == [7, 4]
        assert (first, second, repeated) == (1, 2, 0)
        assert states == {1: "expired", 2: "expired", 3: "expired", 4: "pending",
                          5: "triggered", 6: "cancelled", 7: "pending"}


def _reset_state():
    sco._TABLE_READY = False


class TestAddCondition:
    def test_add_normalizes_price(self):
        """触发价按 pricetick（0.01）取整"""
        with patch.object(sco, "get_db") as get_db, patch.object(sco, "_ensure_table", return_value=True):
            get_db.return_value.get_conn.return_value.cursor.return_value.__enter__.return_value.lastrowid = 1
            od = sco.add_condition_order("600519.SH", "sell", "stop_loss", 12.345)
        assert od["trigger_price"] == 12.35
        assert od["status"] == "pending"

    def test_side_type_combos(self):
        """卖单只许 stop_loss/stop_profit；买单只许 breakout/breakdown"""
        with patch.object(sco, "get_db") as get_db, patch.object(sco, "_ensure_table", return_value=True):
            get_db.return_value.get_conn.return_value.cursor.return_value.__enter__.return_value.lastrowid = 1
            sco.add_condition_order("x", "buy", "breakout", 10.0)  # OK
            with pytest.raises(ValueError):
                sco.add_condition_order("x", "buy", "stop_loss", 10.0)
            with pytest.raises(ValueError):
                sco.add_condition_order("x", "sell", "breakout", 10.0)
            with pytest.raises(ValueError):
                sco.add_condition_order("x", "sell", "bad_type", 10.0)

    def test_invalid_price(self):
        with patch.object(sco, "execute_write"):
            with pytest.raises(ValueError):
                sco.add_condition_order("x", "sell", "stop_loss", 0)
            with pytest.raises(ValueError):
                sco.add_condition_order("x", "sell", "stop_loss", -1)

    def test_from_text_reuses_plan_monitor(self):
        """文本条件解析复用 29-SPEC 解析器（单一真源）"""
        out = sco.from_text("跌破 12.5 止损")
        assert out is not None and out["side"] == "sell"
        assert out["cond_type"] in ("stop_loss",)
        assert out["trigger_price"] == pytest.approx(12.5)
        assert sco.from_text("今天天气不错") is None


def _observed(price: float) -> dict:
    """为下列触发边界测试提供明确晚于挂单的源时间。"""
    return {"price": price, "as_of": datetime(2026, 10, 8, 10, tzinfo=BEIJING)}


class TestCheckConditionOrders:
    def _pending(self, orders):
        def fake_list(status: str = "", mount_id: int | None = None, limit: int = 100,
                      *, now: datetime | None = None) -> list[dict]:
            return [{"created_at": datetime(2026, 10, 8, 9), **o} for o in orders
                    if not status or o["status"] == status]
        return fake_list

    def test_sell_triggers_on_touch(self):
        """止损单：现价 ≤ 触发价 → 触发撮合 + 留痕 triggered"""
        from datetime import date
        orders = [{"id": 1, "stock_code": "600519.SH", "mount_id": None,
                   "side": "sell", "cond_type": "stop_loss", "trigger_price": 12.5,
                   "qty_pct": 1.0, "status": "pending"}]
        calls = []

        def exec_fn(mount_id, code, side, qty_pct, reason, dedup_tag):
            calls.append((code, side, qty_pct, reason, dedup_tag))
            return {"trade_id": 99, "code": code}

        with patch.object(sco, "list_condition_orders",
                          side_effect=self._pending(orders)), \
             patch.object(sco, "_ensure_table", return_value=True), \
             patch.object(sco, "execute_write") as w:
            w.return_value = 1
            res = sco.check_condition_orders(exec_fn, {"600519.SH": _observed(12.1)},
                                             date(2026, 10, 8))
        assert len(res) == 1 and res[0]["condition_id"] == 1
        assert calls and calls[0][1] == "sell"
        assert "12.10" in calls[0][3]

    def test_buy_triggers_breakout(self):
        """突破单：现价 ≥ 触发价 → 买"""
        from datetime import date
        orders = [{"id": 2, "stock_code": "000001.SZ", "mount_id": None,
                   "side": "buy", "cond_type": "breakout", "trigger_price": 10.0,
                   "qty_pct": 0.5, "status": "pending"}]
        with patch.object(sco, "list_condition_orders",
                          side_effect=self._pending(orders)), \
             patch.object(sco, "_ensure_table", return_value=True), \
             patch.object(sco, "execute_write") as w:
            w.return_value = 1
            seen = []

            def exec_fn(mount_id, code, side, qty_pct, reason, dedup_tag):
                seen.append(side)
                return {"trade_id": 1}

            res = sco.check_condition_orders(exec_fn, {"000001.SZ": _observed(10.2)},
                                             date(2026, 10, 8))
        assert res and seen == ["buy"]

    def test_no_touch_stays_pending(self):
        """未触及 → 不调用撮合（保持 pending）"""
        from datetime import date
        orders = [{"id": 3, "stock_code": "600519.SH", "mount_id": None,
                   "side": "sell", "cond_type": "stop_loss", "trigger_price": 12.5,
                   "qty_pct": 1.0, "status": "pending"}]
        with patch.object(sco, "list_condition_orders",
                          side_effect=self._pending(orders)), \
             patch.object(sco, "_ensure_table", return_value=True), \
             patch.object(sco, "execute_write"):
            called = []

            def exec_fn(*a):
                called.append(a)
                return {}

            res = sco.check_condition_orders(exec_fn, {"600519.SH": _observed(13.0)},
                                             date(2026, 10, 8))
        assert res == [] and called == []

    def test_blocked_by_ledger_stays_pending(self):
        """撮合被拦截（返回 None，如 T+1 不足）→ 条件单保持 pending（不误标 triggered）"""
        from datetime import date
        orders = [{"id": 4, "stock_code": "600519.SH", "mount_id": None,
                   "side": "sell", "cond_type": "stop_loss", "trigger_price": 12.5,
                   "qty_pct": 1.0, "status": "pending"}]
        with patch.object(sco, "list_condition_orders",
                          side_effect=self._pending(orders)), \
             patch.object(sco, "_ensure_table", return_value=True), \
             patch.object(sco, "execute_write") as w:
            res = sco.check_condition_orders(
                lambda *a: None, {"600519.SH": _observed(12.0)}, date(2026, 10, 8))
        assert res == []
        # 未写 triggered（execute_write 只被 _ensure_table 之外调用 0 次）
        assert w.call_count == 0

    def test_sell_before_buy_order(self):
        """同轮触发多单：先卖后买（abu 日循环纪律）"""
        from datetime import date
        orders = [
            {"id": 5, "stock_code": "000001.SZ", "mount_id": None, "side": "buy",
             "cond_type": "breakout", "trigger_price": 10.0, "qty_pct": 0.5,
             "status": "pending"},
            {"id": 6, "stock_code": "600519.SH", "mount_id": None, "side": "sell",
             "cond_type": "stop_loss", "trigger_price": 12.5, "qty_pct": 1.0,
             "status": "pending"},
        ]
        order_seen = []
        with patch.object(sco, "list_condition_orders",
                          side_effect=self._pending(orders)), \
             patch.object(sco, "_ensure_table", return_value=True), \
             patch.object(sco, "execute_write") as w:
            w.return_value = 1

            def exec_fn(mount_id, code, side, qty_pct, reason, dedup_tag):
                order_seen.append(side)
                return {"trade_id": len(order_seen)}

            res = sco.check_condition_orders(
                exec_fn, {"600519.SH": _observed(12.0), "000001.SZ": _observed(10.5)},
                date(2026, 10, 8))
        assert len(res) == 2
        assert order_seen == ["sell", "buy"]


class TestCancelAndExpire:
    def test_cancel_only_pending(self):
        """撤销：affected=1 → True；非 pending（0 行）→ False"""
        with patch.object(sco, "execute_write") as w:
            w.return_value = 1
            assert sco.cancel_condition_order(1) is True
            w.return_value = 0
            assert sco.cancel_condition_order(2) is False

    def test_expire_pending_all(self):
        """收盘兜底：expire_eod 单过期"""
        with patch.object(sco, "execute_write") as w:
            w.return_value = 3
            assert sco.expire_pending_all() == 3


class TestEngineWiring:
    def test_engine_method_exists_and_delegates(self):
        """SimEngine._check_condition_orders 接线：委托 sco 并传递适配器"""
        from client.services.sim_engine import SimEngine
        assert hasattr(SimEngine, "_check_condition_orders")
        eng = SimEngine.__new__(SimEngine)  # 不走 __init__（避免 DB 依赖）
        eng._now = lambda: datetime(2026, 10, 8, 14)
        seen = {}

        def fake_check(execute_fn: Callable, price_map: dict, today: date, *, pending: list[dict]) -> list[dict]:
            seen["fn"] = execute_fn
            return []

        with patch.object(sco, "check_condition_orders", fake_check), \
             patch.object(sco, "list_condition_orders", return_value=[{"stock_code": "000001.SZ", "mount_id": 1}]):
            eng._check_condition_orders({}, __import__("datetime").date(2026, 10, 8), routes=[])
        assert callable(seen["fn"])


@pytest.mark.parametrize(("kind", "side", "prices"), [
    ("stop_loss", "sell", (True, True, False)), ("stop_profit", "sell", (False, True, True)),
    ("breakout", "buy", (False, True, True)), ("breakdown", "buy", (True, True, False)),
])
def test_trigger_direction_and_touch(kind: str, side: str, prices: tuple[bool, ...],
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """四类条件分别核对低于、等于和高于阈值的真实检查入口。"""
    from datetime import date

    pending = {"id": 7, "stock_code": "000001.SZ", "mount_id": 2, "side": side,
               "cond_type": kind, "trigger_price": 10, "qty_pct": 1, "status": "pending",
               "created_at": datetime(2026, 12, 2, 9)}
    monkeypatch.setattr(sco, "_ensure_table", lambda: True)
    monkeypatch.setattr(sco, "list_condition_orders", lambda **_: [pending])
    monkeypatch.setattr(sco, "execute_write", lambda *_: 1)
    for last, expected in zip((9, 10, 11), prices, strict=True):
        quote = {"last": last, "as_of": datetime(2026, 12, 2, 10, tzinfo=BEIJING)}
        fills = sco.check_condition_orders(lambda *_: {"trade_id": 17}, {"000001.SZ": quote}, date(2026, 12, 2))
        assert bool(fills) == expected
