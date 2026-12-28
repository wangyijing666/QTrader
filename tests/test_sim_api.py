"""模拟盘 API 测试（sim_api）

覆盖：账户/持仓/流水/净值查询、清单 CRUD（含校验）、手动 tick 参数校验。
"""
from typing import Any

import pytest
from flask import Flask

from client.app.sim_api import sim_bp
from client.services.local_db import get_db
from client.services.sim_engine import reset_engine
from client.services.sim_ledger import reset_ledger

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(sim_bp)
    reset_engine()
    reset_ledger()
    d = get_db("live")
    tables = ("sim_trade", "sim_position", "sim_account", "sim_daily_nav",
              "sim_trading_strategy")
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")
    with app.test_client() as c:
        yield c
    reset_engine()
    reset_ledger()
    for t in tables:
        d.execute_update(f"DELETE FROM {t}")


# ── 查询 ──

def test_account_empty(client):
    r = client.get("/api/local/sim/account")
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["position_count"] == 0
    assert data["total_pnl"] == 0.0


def test_positions_empty(client):
    r = client.get("/api/local/sim/positions")
    assert r.get_json()["data"]["positions"] == []


def test_trades_and_nav_empty(client):
    assert client.get("/api/local/sim/trades").get_json()["data"]["trades"] == []
    assert client.get("/api/local/sim/nav").get_json()["data"]["nav"] == []


@pytest.mark.parametrize("count", [0, 62])
def test_snapshot_matches_all_legacy_reads(client: Any, count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一快照复用账户字段、最近 50 笔成交和 60 日倒序净值，只需一个连接。"""
    from unittest.mock import Mock
    from client.services.sim_engine import get_engine

    ledger = get_engine().ledger
    with ledger.replay_transaction(reset=False):
        for day in range(count):
            stamp = _dt.date(2026, 1, 1) + _dt.timedelta(days=day)
            ledger.settle(stamp)
            ledger.fill_buy("macd-cross", "600519.SH", "测试", 10, trade_date=stamp,
                            trade_time="09:35", dedup_key=f"test-{day}")
            ledger.mark_price("600519.SH", 10 + day / 100)
            ledger.record_nav(stamp)
    expected = {"account": client.get("/api/local/sim/account").get_json()["data"]}
    for key in ("positions", "trades", "nav"):
        expected.update(client.get(f"/api/local/sim/{key}").get_json()["data"])
    connect = Mock(wraps=ledger.db._connect)
    monkeypatch.setattr(ledger.db, "_connect", connect)

    response = client.get("/api/local/sim/snapshot")

    assert response.status_code == 200
    assert response.get_json() == {"code": 200, "data": expected}
    assert len(expected["trades"]) == min(count, 50) and len(expected["nav"]) == min(count, 60)
    assert connect.call_count == 1


def _insert_trade(code: str, date: str) -> None:
    """直插一笔成交（绕过引擎，只为查询口径测试）"""
    get_db("live").execute_insert(
        "INSERT INTO sim_trade (trade_date, strategy_key, stock_code, side, "
        "price, qty, amount, fees) VALUES (%s,'macd-cross',%s,'buy',10,100,1000,5)",
        (date, code))


def test_trades_filter_by_stock_code(client):
    """按股票过滤成交流水（成交图按股取用）"""
    # Arrange
    _insert_trade("600519.SH", "2026-09-28")
    _insert_trade("600519.SH", "2026-10-08")
    _insert_trade("000850.SZ", "2026-10-08")

    # Act
    rows = client.get("/api/local/sim/trades?stock_code=600519.SH") \
        .get_json()["data"]["trades"]

    # Assert：只留该股，且仍为倒序
    assert [r["stock_code"] for r in rows] == ["600519.SH", "600519.SH"]
    assert str(rows[0]["trade_date"]).startswith("2026-10-08")


def test_trades_without_stock_code_returns_all(client):
    """不带 stock_code 参数时行为不变（返回全部）"""
    _insert_trade("600519.SH", "2026-09-28")
    _insert_trade("000850.SZ", "2026-10-08")
    rows = client.get("/api/local/sim/trades").get_json()["data"]["trades"]
    assert len(rows) == 2


def test_trades_include_trade_time(client):
    """成交流水带日内时刻（前端分时图据此定位买卖点）"""
    get_db("live").execute_insert(
        "INSERT INTO sim_trade (trade_date, trade_time, strategy_key, stock_code, "
        "side, price, qty, amount, fees) "
        "VALUES ('2026-10-09','10:30','macd-cross','600519.SH','buy',10,100,1000,5)")
    rows = client.get("/api/local/sim/trades").get_json()["data"]["trades"]
    assert rows[0]["trade_time"] == "10:30"


# ── 清单 CRUD ──

def test_add_and_list_route(client):
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519", "strategy_key": "macd-cross"})
    assert r.status_code == 200
    assert r.get_json()["data"]["stock_code"] == "600519.SH"

    r2 = client.get("/api/local/sim/routes")
    item = r2.get_json()["data"]["routes"][0]
    assert item["mode"] == "single"
    assert item["strategies"][0]["name"]       # join 出了中文名


def test_add_route_with_risk_fields(client):
    r = client.post("/api/local/sim/routes", json={
        "stock_code": "600519", "strategy_key": "macd-cross",
        "priority": 9, "max_position_pct": 0.2, "stop_loss_pct": 0.05,
    })
    assert r.status_code == 200
    item = client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]
    assert item["priority"] == 9
    assert item["max_position_pct"] == 0.2
    assert item["stop_loss_pct"] == 0.05


def test_add_route_rejects_invalid_risk_fields(client):
    r = client.post("/api/local/sim/routes", json={
        "stock_code": "600519", "strategy_key": "macd-cross",
        "max_position_pct": 1.5,
    })
    assert r.status_code == 400


def test_add_route_bad_strategy(client):
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519", "strategy_key": "nope"})
    assert r.status_code == 400


def test_add_route_empty_code(client):
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "", "strategy_key": "macd-cross"})
    assert r.status_code == 400


def test_toggle_route(client):
    rid = client.post("/api/local/sim/routes",
                      json={"stock_code": "600519", "strategy_key": "macd-cross"}
                      ).get_json()["data"]["id"]
    r = client.put(f"/api/local/sim/routes/{rid}", json={"enabled": False})
    assert r.status_code == 200
    assert client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]["enabled"] is False


def test_toggle_route_not_found(client):
    assert client.put("/api/local/sim/routes/9999", json={"enabled": True}).status_code == 404


def test_remove_route(client):
    rid = client.post("/api/local/sim/routes",
                      json={"stock_code": "600519", "strategy_key": "macd-cross"}
                      ).get_json()["data"]["id"]
    assert client.delete(f"/api/local/sim/routes/{rid}").status_code == 200
    assert client.get("/api/local/sim/routes").get_json()["data"]["routes"] == []


# ── 修改策略（编辑已挂载项）──

def test_update_route_strategy(client):
    rid = client.post("/api/local/sim/routes",
                      json={"stock_code": "600519", "strategy_key": "macd-cross"}
                      ).get_json()["data"]["id"]
    r = client.put(f"/api/local/sim/routes/{rid}", json={"strategy_key": "rsi-14"})
    assert r.status_code == 200
    item = client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]
    assert item["strategies"][0]["key"] == "rsi-14"


def test_update_route_strategy_bad(client):
    rid = client.post("/api/local/sim/routes",
                      json={"stock_code": "600519", "strategy_key": "macd-cross"}
                      ).get_json()["data"]["id"]
    r = client.put(f"/api/local/sim/routes/{rid}", json={"strategy_key": "nope"})
    assert r.status_code == 400


def test_update_route_strategy_not_found(client):
    r = client.put("/api/local/sim/routes/9999", json={"strategy_key": "rsi-14"})
    assert r.status_code == 404


def test_update_combo_strategies(client):
    gk = client.post("/api/local/sim/routes",
                     json={"stock_code": "600519",
                           "strategies": ["macd-cross", "rsi-14"], "combine": "or"}
                     ).get_json()["data"]["group_key"]
    r = client.put(f"/api/local/sim/groups/{gk}",
                   json={"strategies": ["boll-band", "momentum"], "combine": "and"})
    assert r.status_code == 200
    item = client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]
    assert item["combine"] == "and"
    assert sorted(s["key"] for s in item["strategies"]) == ["boll-band", "momentum"]


def test_update_combo_strategies_bad(client):
    gk = client.post("/api/local/sim/routes",
                     json={"stock_code": "600519", "strategies": ["macd-cross"]}
                     ).get_json()["data"]["group_key"]
    r = client.put(f"/api/local/sim/groups/{gk}", json={"strategies": []})
    assert r.status_code == 400


def test_update_combo_strategies_not_found(client):
    r = client.put("/api/local/sim/groups/nope", json={"strategies": ["macd-cross"]})
    assert r.status_code == 404


# ── 手动 tick 参数校验 ──

@pytest.mark.parametrize("data", ["null", "[]", "{", "true", '"1m"'])
def test_invalid_tick_body_must_not_start_matching(client: Any, monkeypatch: pytest.MonkeyPatch, data: str) -> None:
    from client.services.sim_engine import SimEngine

    monkeypatch.setattr(SimEngine, "run_cycle", lambda *args, **kwargs: pytest.fail("无效请求不应触发模拟撮合"))

    response = client.post("/api/local/sim/tick", data=data, content_type="application/json")

    assert response.status_code == 400


def test_tick_bad_timeframe(client):
    r = client.post("/api/local/sim/tick", json={"timeframe": "5m"})
    assert r.status_code == 400


# ── 组合挂载 ──

def test_add_combo_and_list(client):
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519",
                          "strategies": ["macd-cross", "rsi-14"], "combine": "and"})
    assert r.status_code == 200
    assert r.get_json()["data"]["group_key"]

    items = client.get("/api/local/sim/routes").get_json()["data"]["routes"]
    assert len(items) == 1
    assert items[0]["mode"] == "combo"
    assert items[0]["combine"] == "and"
    assert len(items[0]["strategies"]) == 2


def test_add_combo_mixed_timeframe_ok(client):
    """组合允许混合日K+分时（日K作方向门、分时作择时）"""
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519",
                          "strategies": ["macd-cross", "intraday-t"]})
    assert r.status_code == 200


def test_toggle_and_remove_group(client):
    gk = client.post("/api/local/sim/routes",
                     json={"stock_code": "600519",
                           "strategies": ["macd-cross", "rsi-14"]}
                     ).get_json()["data"]["group_key"]
    assert client.put(f"/api/local/sim/groups/{gk}",
                      json={"enabled": False}).status_code == 200
    assert client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]["enabled"] is False
    assert client.delete(f"/api/local/sim/groups/{gk}").status_code == 200
    assert client.get("/api/local/sim/routes").get_json()["data"]["routes"] == []


def test_group_not_found(client):
    assert client.put("/api/local/sim/groups/nope", json={"enabled": True}).status_code == 404
    assert client.delete("/api/local/sim/groups/nope").status_code == 404


# ── AI 策略推荐（spec 67）──

def test_recommend_missing_code(client):
    r = client.post("/api/local/sim/recommend", json={"stock_code": ""})
    assert r.status_code == 400


def test_recommend_ok(client, monkeypatch):
    from client.services import strategy_matcher
    monkeypatch.setattr(strategy_matcher, "recommend_strategies",
                        lambda code: {"stock_code": code, "market_view": "趋势向上",
                                      "recommendations": [
                                          {"strategy_key": "macd-cross", "name": "MACD 金叉死叉",
                                           "score": 88, "reason": "趋势共振"}]})
    r = client.post("/api/local/sim/recommend", json={"stock_code": "600519"})
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["market_view"] == "趋势向上"
    assert data["recommendations"][0]["strategy_key"] == "macd-cross"


def test_recommend_value_error(client, monkeypatch):
    """特征不足（服务抛 ValueError）→ 400 且带 msg"""
    from client.services import strategy_matcher
    def boom(code):
        raise ValueError("K 线数据不足（需要 ≥30 根）: 600519.SH")
    monkeypatch.setattr(strategy_matcher, "recommend_strategies", boom)
    r = client.post("/api/local/sim/recommend", json={"stock_code": "600519"})
    assert r.status_code == 400
    assert "K 线数据不足" in r.get_json()["msg"]


def test_recommend_unexpected_error(client, monkeypatch):
    """LLM 网络异常等（非 ValueError/RuntimeError）→ 500 + 推荐失败"""
    from client.services import strategy_matcher
    def boom(code):
        raise ConnectionError("connection reset by peer")
    monkeypatch.setattr(strategy_matcher, "recommend_strategies", boom)
    r = client.post("/api/local/sim/recommend", json={"stock_code": "600519"})
    assert r.status_code == 500
    assert "推荐失败" in r.get_json()["msg"]


# ── 策略条件清单（spec 68）──

def test_conditions_empty(client):
    """无挂载 → items 空（不报错）"""
    r = client.get("/api/local/sim/conditions")
    assert r.status_code == 200
    assert r.get_json()["data"]["items"] == []


def test_conditions_ok(client, monkeypatch):
    from client.services import strategy_conditions
    monkeypatch.setattr(strategy_conditions, "evaluate_items",
                        lambda: [{"position_key": "macd-cross", "stock_code": "600519.SH",
                                  "stock_name": "贵州茅台",
                                  "strategies": [{"key": "macd-cross", "name": "MACD 金叉死叉",
                                                  "conditions": [{"label": "DIF 上穿 DEA", "side": "buy",
                                                                  "satisfied": False, "detail": "DIF=1.2 上穿 DEA=1.1"}],
                                                  "buy_ready": False, "sell_ready": False}]}])
    r = client.get("/api/local/sim/conditions")
    assert r.status_code == 200
    items = r.get_json()["data"]["items"]
    assert items[0]["strategies"][0]["key"] == "macd-cross"
    assert items[0]["strategies"][0]["conditions"][0]["label"] == "DIF 上穿 DEA"


# ── 历史重演（起始日 + 回放端点）──

import datetime as _dt  # noqa: E402


def _rkline(closes):
    return {"dates": [(_dt.date(2026, 1, 1) + _dt.timedelta(days=i)).strftime("%Y%m%d")
                      for i in range(len(closes))],
            "open": list(closes), "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes], "close": list(closes),
            "volume": [1e6] * len(closes)}


def _rising():
    return [10 - i * 0.05 for i in range(40)] + [8 + i * 0.2 for i in range(60)]


def test_add_route_with_start_date(client, monkeypatch):
    from client.services.sim_engine import SimEngine
    called = {"hit": False}
    monkeypatch.setattr(SimEngine, "replay_async",
                        lambda self, **k: called.__setitem__("hit", True) or True)
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519", "strategy_key": "macd-cross",
                          "start_date": "2026-01-01"})
    assert r.status_code == 200
    item = client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]
    assert item["start_date"] == "20260101"
    assert called["hit"]        # 带起始日 → 触发自动回放


def test_add_combo_with_start_date(client, monkeypatch):
    from client.services.sim_engine import SimEngine
    monkeypatch.setattr(SimEngine, "replay_async", lambda self, **k: True)
    client.post("/api/local/sim/routes",
                json={"stock_code": "600519", "strategies": ["macd-cross", "rsi-14"],
                      "start_date": "2026-02-01"})
    item = client.get("/api/local/sim/routes").get_json()["data"]["routes"][0]
    assert item["start_date"] == "20260201"


def test_replay_endpoint(client, monkeypatch):
    from client.services.sim_engine import SimEngine
    from client.services.trading_calendar import VerifiedTradingDays
    from types import SimpleNamespace
    days = tuple(_dt.date(2025, 12, 31) + _dt.timedelta(days=i) for i in range(101))
    calendar = SimpleNamespace(verified_days=lambda: VerifiedTradingDays("test", days))
    monkeypatch.setattr(SimEngine, "_cal", lambda self: calendar)
    monkeypatch.setattr(SimEngine, "replay_async", lambda self, **k: False)  # 隔离后台自动回放
    monkeypatch.setattr(SimEngine, "_replay_kline",
                        staticmethod(lambda code, end_date=None: _rkline(_rising())))
    client.post("/api/local/sim/routes",
                json={"stock_code": "600519", "strategy_key": "ma-crossover",
                      "start_date": "2026-01-01"})
    r = client.post("/api/local/sim/replay", json={})
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["days"] > 0
    assert data["trades"] >= 1


def test_replay_status_endpoint(client):
    r = client.get("/api/local/sim/replay/status")
    assert r.status_code == 200
    assert "running" in r.get_json()["data"]


def test_replay_rejects_all_route_edits_without_mutating_mounts(client: Any) -> None:
    """重演开始后，另一页不能添加、停用、改写或删除正在使用的独立挂载与组合。"""
    from client.services.sim_engine import get_engine

    eng = get_engine()
    one = eng.add_route("600519.SH", "macd-cross")["id"]
    group = eng.add_combo("000001.SZ", ["macd-cross", "rsi-14"])["group_key"]
    before = eng.list_routes()
    assert eng._begin_replay()
    try:
        for method, path, body in (
            ("POST", "routes", {"stock_code": "601318.SH", "strategy_key": "macd-cross"}),
            ("POST", "routes", {"stock_code": "601318.SH", "strategies": ["macd-cross", "rsi-14"]}),
            ("PUT", f"routes/{one}", {"enabled": False}),
            ("PUT", f"routes/{one}", {"strategy_key": "rsi-14"}),
            ("PUT", f"groups/{group}", {"enabled": False}),
            ("PUT", f"groups/{group}", {"strategies": ["boll-band"]}),
            ("DELETE", f"routes/{one}", None),
            ("DELETE", f"groups/{group}", None),
        ):
            response = client.open(f"/api/local/sim/{path}", method=method, json=body)
            assert response.status_code == response.get_json()["code"] == 409
            assert "重演" in response.get_json()["msg"]
        assert eng.list_routes() == before
    finally:
        eng._end_replay()
    assert eng.set_combo_enabled(group, False)


def test_auto_replay_has_no_edit_gap_after_route_insert(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """带起始日的挂载已经写入但尚未启动后台重演时，禁止另一页面移除该项。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from client.services.sim_engine import get_engine

    eng = get_engine()
    entered, release = Event(), Event()

    def pause_before_replay() -> bool:
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(eng, "replay_async", pause_before_replay)
    endpoint = "/api/local/sim/routes"
    body = {"stock_code": "600519.SH", "strategy_key": "macd-cross", "start_date": "2026-01-05"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        add = pool.submit(lambda: client.application.test_client().post(endpoint, json=body))
        try:
            assert entered.wait(3)
            rid = eng.list_routes()[0]["id"]
            remove = pool.submit(lambda: client.application.test_client().delete(f"{endpoint}/{rid}"))
            response = remove.result(timeout=2)
        finally:
            release.set()
        saved = add.result(timeout=3)

    assert response.status_code == 409 and eng.list_routes()[0]["id"] == rid
    assert saved.status_code == 200 and saved.get_json()["data"]["replay_started"] is False
    assert eng.remove_route(rid)


def test_held_combo_cannot_be_detached_while_orders_still_belong_to_it(client: Any) -> None:
    """未平组合不能卸载。暂停保留 ID、待触发单及持仓，清仓后才能卸载。"""
    from client.services import sim_condition_orders as sco
    from client.services.sim_engine import get_engine

    eng = get_engine()
    code = "600519.SH"
    eng.add_combo(code, ["macd-cross", "rsi-14"])
    route = eng.list_routes()[0]
    key = route["position_key"]
    assert eng.ledger.fill_buy(key, code, "测试", 10, trade_date=_dt.date(2026, 1, 5))
    endpoint = f"/api/local/sim/groups/{route['group_key']}"
    order = sco.add_condition_order(code, "sell", "stop_loss", 9, mount_id=route["id"])
    try:
        before = eng.ledger.snapshot()
        response = client.delete(endpoint)

        assert response.status_code == response.get_json()["code"] == 409
        assert "持仓" in response.get_json()["msg"] and "暂停" in response.get_json()["msg"]
        assert client.put(endpoint, json={"enabled": False}).status_code == 200
        assert client.delete(endpoint).status_code == 409
        assert eng.list_routes()[0]["id"] == route["id"] and eng.ledger.snapshot() == before
        assert eng.db.execute("SELECT status FROM trade_sim_condition_order WHERE id=%s", (order["id"],))[0]["status"] == "pending"
        eng.ledger.settle(_dt.date(2026, 1, 6))
        assert eng.ledger.fill_sell(key, code, 10, trade_date=_dt.date(2026, 1, 6))
        assert client.delete(endpoint).status_code == 200 and not eng.list_routes()
        assert eng.db.execute("SELECT status FROM trade_sim_condition_order WHERE id=%s", (order["id"],))[0]["status"] == "expired"
    finally:
        eng.db.execute_update("DELETE FROM trade_sim_condition_order WHERE id=%s", (order["id"],))


def test_add_route_bad_start_date(client):
    """start_date 非法格式 → 400（不穿透到 SQL 层变 500）"""
    r = client.post("/api/local/sim/routes",
                    json={"stock_code": "600519", "strategy_key": "macd-cross",
                          "start_date": "2026-1-1"})
    assert r.status_code == 400


def test_replay_bad_end_date(client):
    r = client.post("/api/local/sim/replay", json={"end_date": "昨天"})
    assert r.status_code == 400


def test_replay_conflict_returns_409(client, monkeypatch):
    """重演进行中再次触发 → 409（不重入、不二次清账）"""
    from client.services.sim_engine import SimEngine

    monkeypatch.setattr(SimEngine, "_begin_replay", lambda self: False)
    r = client.post("/api/local/sim/replay", json={})
    assert r.status_code == 409


def test_backend_runtime_error_during_replay_returns_generic_failure(
    client: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from client.services.sim_engine import SimEngine

    def broken(*args: Any, **kwargs: Any) -> dict:
        raise RuntimeError("底层连接详细信息")

    monkeypatch.setattr(SimEngine, "_replay_impl", broken)

    response = client.post("/api/local/sim/replay", json={})

    assert response.status_code == 500 and "底层连接详细信息" not in response.get_json()["msg"]


@pytest.mark.parametrize("body", [
    {"start_date": "20260229"}, {"end_date": "2026-13-01"},
    {"start_date": "2026-01-03", "end_date": "20260102"},
    {"start_date": False}, {"end_date": 0}, [], "今天",
])
def test_replay_invalid_input_never_starts(client: Any, monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    """非法日期或无效请求体不能被解释为默认全量重演。"""
    from client.services.sim_engine import SimEngine

    monkeypatch.setattr(SimEngine, "replay", lambda *a, **kw: pytest.fail("不应开始重演"))

    response = client.post("/api/local/sim/replay", json=body)

    assert response.status_code == 400
    assert response.get_json()["msg"]


def test_replay_broken_json_cannot_trigger_reset(client: Any) -> None:
    """格式损坏的请求原先也能触发清账。"""
    endpoint = "/api/local/sim/replay"

    response = client.post(endpoint, data="{", content_type="application/json")

    assert response.status_code == 400


def test_replay_without_routes_has_clear_receipt(client: Any) -> None:
    """无可用数据时明确提示保留账本，不能返回重演成功。"""
    endpoint = "/api/local/sim/replay"

    response = client.post(endpoint, json={})

    assert response.status_code == 422
    body = response.get_json()
    assert "保留" in body["msg"] and "挂载" in body["msg"]
    assert body["data"]["reset"] is False and body["data"]["errors"]
    status = client.get(endpoint + "/status").get_json()["data"]
    assert status["error"] == body["msg"] and status["result"] is None


def test_add_route_rejects_invalid_calendar_date(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """挂载时应在插入数据库前拒绝不存在的日期。"""
    from client.services.sim_engine import SimEngine

    monkeypatch.setattr(SimEngine, "add_route", lambda *a, **kw: pytest.fail("不应写入挂载"))

    response = client.post("/api/local/sim/routes", json={
        "stock_code": "600519", "strategy_key": "macd-cross", "start_date": "2026-04-31"})

    assert response.status_code == 400


def test_saved_route_discloses_auto_replay_conflict(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """保存成功但未启动重演时，前端可明确告知用户稍后重试。"""
    from client.services.sim_engine import SimEngine

    monkeypatch.setattr(SimEngine, "replay_async", lambda self, **kw: False)

    response = client.post("/api/local/sim/routes", json={
        "stock_code": "600519", "strategy_key": "macd-cross", "start_date": "2024-02-29"})

    assert response.status_code == 200
    assert response.get_json()["data"]["replay_started"] is False
    assert len(client.get("/api/local/sim/routes").get_json()["data"]["routes"]) == 1


@pytest.mark.parametrize("risk", [
    {"priority": 1.5}, {"priority": -0.5}, {"priority": True}, {"priority": 2147483648},
    {"max_position_pct": True}, {"max_position_pct": 0.00001}, {"stop_loss_pct": 0.00001},
])
def test_route_risk_never_silently_changes_on_storage(client: Any, risk: dict) -> None:
    """非整数优先级与入库会变为零的比例不能悄悄变成其他风控值。"""
    body = {"stock_code": "000001.SZ", "strategy_key": "macd-cross", **risk}

    response = client.post("/api/local/sim/routes", json=body)

    assert response.status_code == 400
    assert client.get("/api/local/sim/routes").get_json()["data"]["routes"] == []


@pytest.mark.parametrize("combo", [False, True])
def test_bad_enabled_cannot_reactivate_route(client: Any, combo: bool) -> None:
    """空请求、文本 false 和错误类型均不能把停用项重新启用。"""
    endpoint = "/api/local/sim/routes"
    params = {"strategies": ["macd-cross", "rsi-14"]} if combo else {"strategy_key": "macd-cross"}
    added = client.post(endpoint, json={"stock_code": "000001.SZ", **params}).get_json()["data"]
    url = f"/api/local/sim/groups/{added['group_key']}" if combo else f"{endpoint}/{added['id']}"
    assert client.put(url, json={"enabled": False}).status_code == 200

    statuses = [client.put(url, json=body).status_code for body in ({}, {"enabled": "false"}, {"enabled": 1})]

    assert statuses == [400, 400, 400]
    assert not client.get(endpoint).get_json()["data"]["routes"][0]["enabled"]
