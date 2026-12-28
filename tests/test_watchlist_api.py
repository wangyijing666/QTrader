"""自选股 API 测试（watchlist_api — localStorage 迁 MySQL）

覆盖：空列表 / 加入（幂等去重）/ 合并导入 / 删除 / 空代码 400。
"""
import pytest
from flask import Flask

from client.app.watchlist_api import watchlist_bp
from client.services.local_db import get_db

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(watchlist_bp)
    get_db("live").execute_update("DELETE FROM trade_watchlist")
    with app.test_client() as c:
        yield c
    get_db("live").execute_update("DELETE FROM trade_watchlist")


def test_empty_list(client):
    r = client.get("/api/local/watchlist")
    assert r.status_code == 200
    assert r.get_json()["data"]["codes"] == []


def test_add_and_dedup(client):
    r1 = client.post("/api/local/watchlist", json={"stock_code": "600519.SH"})
    assert r1.get_json()["data"]["codes"] == ["600519.SH"]
    r2 = client.post("/api/local/watchlist", json={"stock_code": " 600519.sh "})
    assert r2.status_code == 200
    assert r2.get_json()["data"]["codes"] == ["600519.SH"]   # 清洗 + 去重
    r3 = client.post("/api/local/watchlist", json={"stock_code": "000850.SZ"})
    assert r3.get_json()["data"]["codes"] == ["600519.SH", "000850.SZ"]


def test_add_empty_rejected(client):
    r = client.post("/api/local/watchlist", json={"stock_code": "  "})
    assert r.status_code == 400


def test_import_merges_and_dedups(client):
    client.post("/api/local/watchlist", json={"stock_code": "600519.SH"})
    r = client.post("/api/local/watchlist/import",
                    json={"codes": ["600519.SH", "002409.SZ", ""]})
    assert r.get_json()["data"]["codes"] == ["600519.SH", "002409.SZ"]
    # 幂等重放
    r2 = client.post("/api/local/watchlist/import",
                     json={"codes": ["600519.SH", "002409.SZ"]})
    assert r2.get_json()["data"]["codes"] == ["600519.SH", "002409.SZ"]


def test_remove(client):
    client.post("/api/local/watchlist", json={"stock_code": "600519.SH"})
    r = client.delete("/api/local/watchlist?stock_code=600519.SH")
    assert r.get_json()["data"]["codes"] == []
    # 再删一次（不存在）幂等成功
    r2 = client.delete("/api/local/watchlist?stock_code=600519.SH")
    assert r2.status_code == 200
