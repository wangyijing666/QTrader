"""研报数据 API 测试（market_api 的 /report/* 路由）

patch 底层服务模块（report_storage / report_collector），覆盖：
  - 查询：参数缺失/正常返回/异常
  - 单只采集：异步启动、参数缺失
"""
import pytest

pytestmark = pytest.mark.unit
from flask import Flask

from client.app.market_api import market_bp


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def report_store(monkeypatch):
    """patch report_storage.query_stock_report"""
    import client.services.report_storage as rs

    def _set(rows, total=None):
        t = total if total is not None else len(rows)
        monkeypatch.setattr(rs, "query_stock_report", lambda code, page=1, page_size=10: {
            "total": t, "page": page, "page_size": page_size,
            "items": rows, "rating_dist": [],
        })
    return _set


class TestReportConsensusQuery:
    """研报查询"""

    def test_missing_code(self, client):
        r = client.get("/api/local/market/report/consensus")
        assert r.get_json()["code"] == 400

    def test_query_success(self, client, report_store):
        report_store([{"broker": "中信证券", "rating": "买入", "report_date": "2026-08-01"}], total=3)
        r = client.get("/api/local/market/report/consensus?code=600519.SH&page=1&page_size=10")
        body = r.get_json()
        assert body["code"] == 200
        assert body["data"]["total"] == 3
        assert body["data"]["page"] == 1
        assert body["data"]["page_size"] == 10
        assert body["data"]["items"][0]["broker"] == "中信证券"

    def test_query_error(self, client, monkeypatch):
        import client.services.report_storage as rs

        def _boom(code, page=1, page_size=10):
            raise RuntimeError("DB 异常")
        monkeypatch.setattr(rs, "query_stock_report", _boom)
        r = client.get("/api/local/market/report/consensus?code=600519.SH")
        assert r.get_json()["code"] == 500


class TestReportCollect:
    """单只研报异步采集"""

    def test_missing_code(self, client):
        r = client.post("/api/local/market/report/collect", json={})
        assert r.get_json()["code"] == 400

    def test_collect_returns_collecting(self, client, monkeypatch):
        import client.services.report_collector as rc

        class _FakeCollector:
            def collect_for_stock(self, code):
                return {"recommend": 2, "forecast": 1}

        monkeypatch.setattr(rc, "ReportDataCollector", _FakeCollector)
        r = client.post("/api/local/market/report/collect", json={"code": "600519.SH"})
        body = r.get_json()
        assert body["code"] == 200
        assert body["data"]["status"] == "collecting"
