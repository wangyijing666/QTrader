"""盘后复盘契约与旧记录读取回归。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from client.services import plan_review as pr

pytestmark = pytest.mark.unit


DAY = date(2026, 9, 23)
OPEN = datetime(2026, 9, 23, 9, 30)
CODE = "600519.SH"


def _version(start: datetime = OPEN, end: datetime = OPEN + timedelta(minutes=2),
             key: int = 1, legacy: bool = False) -> dict[str, Any]:
    detail = {"take_profit": [{"condition_id": "take_profit-1", "kind": "price_threshold",
                              "direction": "at_or_above", "price": "1600.00",
                              "condition": "价格达到 1600", "action": "减仓"}],
              "stop_loss": [{"condition_id": "stop_loss-1", "kind": "manual_check",
                             "condition": "收盘站上 1600 且放量", "action": "复核"}], "add_plan": []}
    if not legacy:
        detail["conditions_version"] = 1
    return {"id": key, "stock_code": CODE, "trace_id": f"trace-{key}", "confirmed_at": start,
            "effective_until": end, "body": json.dumps(
                {"stock_name": "贵州茅台", "plan_json": detail, "price_tick": "0.01"},
            )}


def _minute(end: datetime, high: str = "1599", source: str = "tdx", volume: int = 100) -> dict[str, Any]:
    return {"stock_code": CODE, "trade_time": end, "data_source": source,
            "high_price": high, "low_price": "1500", "open_price": "1520", "close_price": "1550",
            "volume": volume, "amount": 155000}


@pytest.mark.parametrize(("kind", "expected"), [
    ("complete", "not_touched"), ("missing", "insufficient_data"), ("hit", "touched"),
    ("adjusted", "insufficient_data"), ("placeholder", "insufficient_data"),
])
def test_分钟覆盖缺口与触及可以独立证明(kind: str, expected: str) -> None:
    rows = [_minute(OPEN + timedelta(minutes=1)), _minute(OPEN + timedelta(minutes=2))]
    if kind == "missing":
        rows.pop()
    elif kind == "hit":
        rows = [_minute(OPEN + timedelta(minutes=2), high="1600.00")]
    elif kind == "adjusted":
        rows[1] = _minute(OPEN + timedelta(minutes=2), high="1700", source="qmt_shared")
    elif kind == "placeholder":
        rows[1] = _minute(OPEN + timedelta(minutes=2), high="1700", volume=0)
    reviewed = pr.review_plan(_version(), DAY, rows, [])
    assert [item["result"] for item in reviewed["conditions"]] == [expected, "manual_check"]
    assert reviewed["recorded_alerts"] == []


def test_换版切分分钟_不能从跨界价格断言触达() -> None:
    change = OPEN + timedelta(minutes=1, seconds=15)
    prior = pr.review_plan(_version(end=change), DAY, [_minute(OPEN + timedelta(minutes=2), high="1700")], [])
    assert prior["conditions"][0]["result"] == "insufficient_data"
    after = pr.review_plan(_version(start=change, key=2), DAY, [_minute(OPEN + timedelta(minutes=2), high="1700")], [])
    assert after["conditions"][0]["result"] == "insufficient_data"


def test_归档报价只归对应版本_不推断已推送() -> None:
    alert = {"alert_id": "20260923:1:take_profit-1", "condition_id": "take_profit-1",
             "quotes": [{"as_of": "2026-09-23T09:30:08+08:00", "source": "qmt_shared", "price": "1600.00"}]}
    result = pr.review_plan(_version(), DAY, [], [alert])
    assert result["origin_trace_id"] == "trace-1"
    assert result["conditions"][0]["result"] == "touched"
    assert result["conditions"][0]["evidence"]["kind"] == "quote"
    assert result["recorded_alerts"] == [alert]


def test_旧文本不推测自动结果() -> None:
    result = pr.review_plan(_version(legacy=True), DAY, [_minute(OPEN + timedelta(minutes=1), high="1700")], [])
    assert result["legacy"] is True
    assert result["conditions"] == []


class TestReviewDay:
    def test_同股换版保留两版_不读取当前持仓(self, monkeypatch: pytest.MonkeyPatch) -> None:
        change = OPEN + timedelta(minutes=2)
        second = _version(start=change, end=OPEN + timedelta(minutes=4), key=2)
        def query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            if "trade_plan_version" in sql:
                return [_version(), second]
            if "trade_stock_minute" in sql:
                return [_minute(OPEN + timedelta(minutes=1), high="1600.00")]
            assert "plan_alert_log" in sql
            return []
        saved: list[dict[str, Any]] = []
        monkeypatch.setattr(pr, "save_reviews", lambda items: saved.extend(items) or len(items))
        result = pr.review_day(DAY.isoformat(), query_fn=query)
        assert result["reviewed"] == result["saved"] == 1
        assert result["by_verdict"] == {"triggered": 1}
        assert [v["plan_version_id"] for v in saved[0]["versions"]] == [1, 2]
        assert [v["conditions"][0]["result"] for v in saved[0]["versions"]] == ["touched", "insufficient_data"]

    def test_无计划与无交易日区分(self) -> None:
        assert pr.review_day(DAY.isoformat(), query_fn=lambda *a: [])["reviewed"] == 0
        assert "error" in pr.review_day(query_fn=lambda *a: [])


class TestReadAndContext:
    def test_recent倒序与字段(self):
        rows = [{"review_date": "2026-09-23", "stock_code": "600519.SH", "stock_name": "贵州茅台",
                 "verdict": "triggered", "summary": "触及止损", "suggested_action": "执行计划",
                 "created_at": "2026-09-23 15:50:00"}]
        r = pr.recent_reviews(query_fn=lambda *a, **k: rows)
        assert r[0]["review_date"] == "2026-09-23"
        assert isinstance(r[0]["created_at"], str)

    def test_recent异常返回空(self):
        def _boom(*a, **k):
            raise RuntimeError("db down")
        assert pr.recent_reviews(query_fn=_boom) == []

    def test_上下文摘要格式(self):
        rows = [
            {"versions_json": "[{}]", "review_date": "2026-09-23", "verdict": "triggered", "summary": "A 触及止损",
             "suggested_action": "执行计划"},
            {"versions_json": "[{}]", "review_date": "2026-09-23", "verdict": "deviation", "summary": "B 偏离 -4%",
             "suggested_action": "复核计划条件"},
            {"versions_json": "[{}]", "review_date": "2026-09-22", "verdict": "not_triggered", "summary": "旧数据",
             "suggested_action": "维持观察"},
        ]
        ctx = pr.review_context_for_ai(query_fn=lambda *a, **k: rows)
        assert "【最近复盘】2026-09-23" in ctx
        assert "触及 1" in ctx and "偏离 1" in ctx
        assert "旧数据" not in ctx                 # 只取最新一天
        assert "A 触及止损" in ctx

    def test_上下文无数据返回空串(self):
        assert pr.review_context_for_ai(query_fn=lambda *a, **k: []) == ""

def _rows_for_list():
    return [
        {"review_date": "2026-09-23", "stock_code": "002292.SZ", "stock_name": "奥飞娱乐",
         "verdict": "triggered", "summary": "触及 止盈", "suggested_action": "执行计划",
         "reasons_json": "[]", "created_at": "2026-09-24 02:25:11"},
        {"review_date": "2026-09-23", "stock_code": "002957.SZ", "stock_name": "科瑞技术",
         "verdict": "deviation", "summary": "计划未覆盖该波动", "suggested_action": "复核计划条件",
         "reasons_json": "[]", "created_at": "2026-09-24 02:25:11"},
        {"review_date": "2026-09-23", "stock_code": "002409.SZ", "stock_name": "雅克科技",
         "verdict": "not_triggered", "summary": "计划条件未触及", "suggested_action": "维持观察",
         "reasons_json": "[]", "created_at": "2026-09-24 02:25:11"},
    ]


class TestListAndDates:
    def test_明细_缺省取最新复盘日(self):
        seen: list = []

        def _q(sql, params=()):
            norm = " ".join(sql.split())
            seen.append((norm, params))
            if "MAX(review_date)" in norm:
                return [{"d": "2026-09-23"}]
            return _rows_for_list()

        r = pr.list_reviews(query_fn=_q)
        assert r["date"] == "2026-09-23"
        assert r["total"] == 3 and r["filtered"] == 3
        assert r["by_verdict"] == {"triggered": 1, "deviation": 1, "not_triggered": 1}
        assert r["items"][0]["created_at"] == "2026-09-24 02:25:11"

    def test_明细_按verdict筛选但计数保持全量(self):
        r = pr.list_reviews(date="2026-09-23", verdict="triggered",
                            query_fn=lambda *a, **k: _rows_for_list())
        assert r["total"] == 3                       # 全量计数
        assert r["filtered"] == 1                    # 明细已筛
        assert r["items"][0]["verdict"] == "triggered"
        assert r["verdict_filter"] == "triggered"

    def test_明细_空库返回空结构(self):
        r = pr.list_reviews(query_fn=lambda *a, **k: [])
        assert r == {"date": None, "items": [], "by_verdict": {}, "total": 0, "filtered": 0}

    def test_明细_异常不抛(self):
        def _boom(*a, **k):
            raise RuntimeError("db down")
        r = pr.list_reviews(date="2026-09-23", query_fn=_boom)
        assert r["items"] == [] and r["total"] == 0

    def test_日期列表_带四态计数(self):
        def _q(sql, params=()):
            norm = " ".join(sql.split())
            if "DISTINCT review_date" in norm:
                return [{"review_date": "2026-09-23"}, {"review_date": "2026-09-22"}]
            return [{"review_date": "2026-09-23", "verdict": "triggered", "n": 5},
                    {"review_date": "2026-09-23", "verdict": "deviation", "n": 1},
                    {"review_date": "2026-09-22", "verdict": "not_triggered", "n": 3}]

        ds = pr.review_dates(query_fn=_q)
        assert [d["date"] for d in ds] == ["2026-09-23", "2026-09-22"]
        assert ds[0] == {"date": "2026-09-23", "total": 6, "triggered": 5, "deviation": 1}
        assert ds[1]["total"] == 3 and ds[1]["not_triggered"] == 3

    def test_日期列表_空与异常(self):
        assert pr.review_dates(query_fn=lambda *a, **k: []) == []

        def _boom(*a, **k):
            raise RuntimeError("db down")
        assert pr.review_dates(query_fn=_boom) == []


# ── AI 注入 / 任务 ───────────────────────────────────


class TestInjectionAndTask:
    def test_注入复盘摘要(self, monkeypatch):
        from client.app import chat_api
        monkeypatch.setattr("client.services.plan_review.review_context_for_ai",
                            lambda limit=5: "【最近复盘】2026-09-23：触及 1")
        out = chat_api._append_review_context("BASE")
        assert out.startswith("BASE") and "【最近复盘】" in out

    def test_注入为空时不追加(self, monkeypatch):
        from client.app import chat_api
        monkeypatch.setattr("client.services.plan_review.review_context_for_ai",
                            lambda limit=5: "")
        assert chat_api._append_review_context("BASE") == "BASE"

    def test_注入异常不影响(self, monkeypatch):
        from client.app import chat_api

        def _boom(limit=5):
            raise RuntimeError("boom")

        monkeypatch.setattr("client.services.plan_review.review_context_for_ai", _boom)
        assert chat_api._append_review_context("BASE") == "BASE"

    def test_系统提示含复盘(self, monkeypatch):
        from client.app import chat_api
        monkeypatch.setattr("client.services.plan_review.review_context_for_ai",
                            lambda limit=5: "【最近复盘】X")
        sp = chat_api._build_system_prompt_with_skills("BASE", message="你好")
        assert "【最近复盘】X" in sp

    def test_第9个任务与新鲜度矩阵(self):
        from client.services.data_inventory import NON_COLLECTOR_TASKS
        from client.services.task_registry import TASKS
        keys = {t["key"] for t in TASKS}
        assert "plan_review" in keys
        assert "plan_review" in NON_COLLECTOR_TASKS
        # 报表/复盘类不进新鲜度矩阵
        assert "plan_review" not in {k for k in keys if k not in NON_COLLECTOR_TASKS}

    def test_cron含复盘(self):
        from client.services.task_scheduler import CRON_JOBS
        hit = [c for c in CRON_JOBS if c["key"] == "plan_review"]
        assert hit and hit[0]["hour"] == 15 and hit[0]["minute"] == 50


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.review_api import review_bp
        app = Flask(__name__)
        app.register_blueprint(review_bp, url_prefix="/api/local/review")
        app.config["TESTING"] = True
        return app.test_client()

    def test_run端点(self, client, monkeypatch):
        monkeypatch.setattr(pr, "review_day",
                            lambda *a, **k: {"date": "2026-09-23", "reviewed": 7, "saved": 7,
                                             "by_verdict": {"triggered": 2}, "items": []})
        # 端点会先跑持仓偏离自动收敛（spec 28 §2.5）——单测里挡掉真实账户接口
        monkeypatch.setattr("client.services.trade_plan.reconcile_plan_status",
                            lambda *a, **k: {"holdings": None, "cancelled_count": 0,
                                             "cancelled": [], "skipped": True,
                                             "reason": "持仓接口不可用"})
        r = client.post("/api/local/review/run")
        assert r.status_code == 200
        assert r.get_json()["data"]["reviewed"] == 7

    def test_recent端点(self, client, monkeypatch):
        monkeypatch.setattr(pr, "recent_reviews", lambda *a, **k: [{"stock_code": "600519.SH"}])
        r = client.get("/api/local/review/recent?limit=5")
        assert r.status_code == 200
        assert r.get_json()["data"]["reviews"][0]["stock_code"] == "600519.SH"

    def test_list端点(self, client, monkeypatch):
        monkeypatch.setattr(pr, "list_reviews",
                            lambda *a, **k: {"date": "2026-09-23", "items": [], "total": 0,
                                             "filtered": 0, "by_verdict": {}})
        r = client.get("/api/local/review/list?date=2026-09-23&verdict=triggered")
        assert r.status_code == 200
        assert r.get_json()["data"]["date"] == "2026-09-23"

    def test_list端点_非法verdict返回400(self, client):
        r = client.get("/api/local/review/list?verdict=bogus")
        assert r.status_code == 400
        assert "verdict" in r.get_json()["msg"]

    def test_dates端点(self, client, monkeypatch):
        monkeypatch.setattr(pr, "review_dates",
                            lambda *a, **k: [{"date": "2026-09-23", "total": 7}])
        r = client.get("/api/local/review/dates?limit=10")
        assert r.status_code == 200
        assert r.get_json()["data"]["dates"][0]["date"] == "2026-09-23"

    def test_蓝图已在create_app注册(self):
        """回归（实测踩坑）：写了 API 却忘了在 server.create_app 注册 blueprint，
        单文件测试用自建 app 全绿、真实服务却 404/405。这里断言真实装配包含新端点。"""
        from client.app.server import create_app

        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/api/local/review/run", "/api/local/review/recent",
                     "/api/local/review/list", "/api/local/review/dates"):
            assert path in rules, f"{path} 未在 create_app 中注册"
