"""AI 训练营 API 测试（training_api）

mock 数据源与成绩存储，覆盖：
  - 随机股票过滤（排除 ETF/北交所/ST）
  - 日K / 历史分时查询（含昨收修正）
  - 成绩保存与查询
"""
import pytest

pytestmark = pytest.mark.unit
from unittest.mock import patch
from flask import Flask

from client.app import training_api
from client.app.training_api import training_bp, _is_training_eligible, _is_st_name


class _FakeSource:
    """mock 数据源：提供训练营所需的代码池/K线/分时"""

    def __init__(self, codes=None, names=None):
        self.codes = codes or [
            "600519.SH", "000001.SZ", "300750.SZ",
            "510300.SH", "830799.BJ", "159919.SZ",
        ]
        self.names = names or {
            "600519.SH": "贵州茅台", "000001.SZ": "平安银行",
            "300750.SZ": "宁德时代", "510300.SH": "沪深300ETF",
            "830799.BJ": "北交所股", "159919.SZ": "300ETF",
        }

    def get_all_stock_codes(self):
        return self.codes

    def get_stock_name(self, code):
        return self.names.get(code)

    def get_kline(self, code, period="1d", count=100, dividend_type="front"):
        return {
            "code": code, "period": period,
            "dates": ["20260101", "20260102"],
            "close": [10.0, 10.5], "open": [9.9, 10.1],
            "high": [10.2, 10.6], "low": [9.8, 10.0],
            "volume": [1000, 1200], "amount": [1e6, 1.2e6],
        }

    def get_intraday_by_date(self, code, date):
        return {
            "code": code, "date": date, "pre_close": 99.0,
            "times": ["0931", "0932"], "prices": [10.1, 10.2],
            "avg_prices": [10.1, 10.15], "volumes": [100, 200],
            "amounts": [1e5, 2e5], "opens": [10.0, 10.1],
        }


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(training_bp, url_prefix="/api/local/training")
    app.config["TESTING"] = True
    return app.test_client()


class TestEligibility:
    """训练标的是否合格"""

    def test_excludes_bj(self):
        assert _is_training_eligible("830799.BJ") is False

    def test_excludes_sh_etf(self):
        assert _is_training_eligible("510300.SH") is False

    def test_excludes_sz_etf(self):
        assert _is_training_eligible("159919.SZ") is False

    def test_allows_normal_stock(self):
        assert _is_training_eligible("600519.SH") is True
        assert _is_training_eligible("300750.SZ") is True

    def test_st_name_detection(self):
        assert _is_st_name("ST华控") is True
        assert _is_st_name("*ST退市") is True
        assert _is_st_name("贵州茅台") is False


class TestRandomStock:
    """随机抽取训练标的"""

    def test_returns_eligible_stock(self, client):
        src = _FakeSource()
        with patch.object(training_api, "_get_source", return_value=src), \
             patch("client.app.training_api.random.choice", return_value="600519.SH"):
            resp = client.get("/api/local/training/random-stock")
        assert resp.json["code"] == 200
        assert resp.json["data"] == {"code": "600519.SH", "name": "贵州茅台"}

    def test_retries_st_until_normal(self, client):
        src = _FakeSource(names={
            "600519.SH": "ST华控", "000001.SZ": "平安银行",
        })
        with patch.object(training_api, "_get_source", return_value=src), \
             patch("client.app.training_api.random.choice",
                   side_effect=["600519.SH", "000001.SZ"]):
            resp = client.get("/api/local/training/random-stock")
        assert resp.json["code"] == 200
        assert resp.json["data"]["code"] == "000001.SZ"

    def test_empty_pool_returns_500(self, client):
        src = _FakeSource(codes=["510300.SH", "159919.SZ"])  # 全部 ETF
        with patch.object(training_api, "_get_source", return_value=src):
            resp = client.get("/api/local/training/random-stock")
        assert resp.json["code"] == 500


class TestDailyKline:
    """一年日K"""

    def test_returns_kline(self, client):
        src = _FakeSource()
        with patch.object(training_api, "_get_source", return_value=src):
            resp = client.get("/api/local/training/daily-kline?code=600519.SH&days=250")
        assert resp.json["code"] == 200
        assert resp.json["data"]["dates"] == ["20260101", "20260102"]

    def test_missing_code_400(self, client):
        resp = client.get("/api/local/training/daily-kline")
        assert resp.json["code"] == 400


class TestIntraday:
    """历史分时查询"""

    def test_returns_data_and_fixes_pre_close(self, client):
        src = _FakeSource()
        with patch.object(training_api, "_get_source", return_value=src):
            resp = client.get("/api/local/training/intraday?code=600519.SH&date=20260102")
        assert resp.json["code"] == 200
        data = resp.json["data"]
        assert data["date"] == "20260102"
        # 昨收被日K前一交易日收盘修正（mock 返回 99.0 → 应为 10.0）
        assert data["pre_close"] == 10.0

    def test_missing_params_400(self, client):
        resp = client.get("/api/local/training/intraday?code=600519.SH")
        assert resp.json["code"] == 400

    def test_no_data_500(self, client):
        src = _FakeSource()
        src.get_intraday_by_date = lambda code, date: None
        with patch.object(training_api, "_get_source", return_value=src):
            resp = client.get("/api/local/training/intraday?code=600519.SH&date=20260102")
        assert resp.json["code"] == 500


class TestRecords:
    """成绩保存与查询"""

    def test_post_saves_record(self, client):
        rec = {"mode": "daily", "stock_code": "600519.SH", "stock_name": "贵州茅台",
               "return_pct": 10.0, "trade_count": 4}
        with patch.object(training_api.training_storage, "save_training_record",
                          return_value=42) as save:
            resp = client.post("/api/local/training/records", json=rec)
        save.assert_called_once()
        assert resp.json["code"] == 200
        assert resp.json["data"] == {"id": 42}

    def test_post_missing_fields_400(self, client):
        with patch.object(training_api.training_storage, "save_training_record",
                          side_effect=ValueError("缺少必填字段 mode/stock_code")):
            resp = client.post("/api/local/training/records", json={"mode": "daily"})
        assert resp.json["code"] == 400

    def test_get_queries_records(self, client):
        rows = [{"id": 1, "mode": "daily", "stock_code": "600519.SH"}]
        with patch.object(training_api.training_storage, "query_training_records",
                          return_value=rows) as query:
            resp = client.get("/api/local/training/records?mode=daily&limit=10")
        query.assert_called_once_with(mode="daily", limit=10)
        assert resp.json["code"] == 200
        assert resp.json["data"] == rows
