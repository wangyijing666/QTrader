"""
回归测试 — 锁住现有 API 和 AI 工具的行为

确保修改（market_api / account_api / tools 改为 DataSourceManager 入口）
不破坏原有功能。纯逻辑测试，mock 底层数据源。
"""
import pytest

pytestmark = pytest.mark.unit
from unittest.mock import patch, MagicMock


# ── 行情 API 回归 ──────────────────────────────────

class TestMarketApiRegression:
    """market_api.py 各端点行为不变"""

    @staticmethod
    def _mock_source(methods: dict):
        """mock _get_source 函数，使 get_active() 返回 mock 对象"""
        # 重置 market_api 进程级数据源实例缓存（5 分钟 TTL），
        # 否则用例间会复用上一个用例 mock 的源，导致本用例的 mock 配置不生效
        from client.app import market_api
        market_api._source_cache = {"instance": None, "last_init": 0}

        # 清理 _get_source 缓存，避免测试间干扰
        from client.tools import deps as deps_mod
        deps_mod._source_cache = {"instance": None, "last_init": 0}

        # 导入 market_api 模块以便 mock 其 _get_source 引用
        import client.app.market_api as api_mod

        src = MagicMock()
        for name, retval in methods.items():
            getattr(src, name).return_value = retval
        # 使用 patch.object 直接 mock market_api 模块中的 _get_source 引用
        patcher = patch.object(api_mod, '_get_source', return_value=src)
        patcher.start()
        return patcher

    def test_quote_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET /quote 应返回源端行情数据。"""
        from client.services.readonly_quotes import QuoteReader
        monkeypatch.setattr("client.app.market_api.quote_reader", QuoteReader(()))
        mock_data = {"code": "600519.SH", "last_price": 1300.0}
        patcher = self._mock_source({"get_realtime_quotes": {"600519.SH": mock_data}})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/quote?code=600519.SH")
            assert resp.status_code == 200
            body = resp.get_json()
            assert body["code"] == 200
            assert body["data"]["last_price"] == 1300.0
        patcher.stop()

    def test_quote_missing_code(self):
        """缺少 code 参数应返回 400"""
        patcher = self._mock_source({})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/quote")
            assert resp.status_code == 200
            assert resp.get_json()["code"] == 400
        patcher.stop()

    def test_quote_codes_are_normalized(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同一个证券的带后缀和不带后缀输入应查到同一个快照。"""
        from flask import Flask
        from client.app import market_api
        from client.services.readonly_quotes import QuoteReader

        monkeypatch.setattr(market_api, "quote_reader", QuoteReader(()))
        src = MagicMock()
        src.get_realtime_quotes.return_value = {"600519.SH": {"code": "600519.SH", "last_price": 1300.0}}
        monkeypatch.setattr(market_api, "_get_source", lambda: src)
        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        client = app.test_client()

        assert client.get("/quote?code=600519").get_json()["code"] == 200
        assert client.get("/quotes?codes=600519,600519.SH").get_json()["code"] == 200
        assert src.get_realtime_quotes.call_count == 2
        assert all(call.args == (["600519.SH"],) for call in src.get_realtime_quotes.call_args_list)

    def test_batch_intraday_sparkline_shape(self):
        """GET /intraday/batch 默认返回 {code: ≤60 点价格数组}（走聚合批量方法）"""
        prices = [1200.0 + i for i in range(80)]
        intra = {"code": "600519.SH", "prices": prices, "pre_close": 1198.0}
        patcher = self._mock_source({"get_intraday_batch": {"600519.SH": intra}})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/intraday/batch?codes=600519.SH")
            assert resp.status_code == 200
            body = resp.get_json()
            assert body["code"] == 200
            assert len(body["data"]["600519.SH"]) == 60
            assert body["data"]["600519.SH"][0] == prices[0]
            assert body["data"]["600519.SH"][-1] == prices[-1]
        patcher.stop()

    def test_指定日期完整分时不使用缩略缓存(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """日期与完整模式同时指定时按股校验，错股错日不得混入。"""
        from flask import Flask
        from client.app import market_api
        from client.services import intraday_cache

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        codes = ["600519.SH", "600000.SH", "000001.SZ"]
        item = {"code": codes[0], "trade_date": "20261110", "prices": [12.01, 12.02],
                "times": ["0931", "0932"], "avg_prices": [12.01, 12.015],
                "volumes": [10, 10], "amounts": [12010, 12020], "opens": [12.00, 12.01]}
        source = MagicMock()
        source.get_intraday_batch.return_value = {
            codes[0]: item,
            codes[1]: {**item, "code": codes[1], "trade_date": "20261111"},
            codes[2]: {**item, "code": codes[1]},
        }
        monkeypatch.setattr(market_api, "_get_source", lambda: source)
        monkeypatch.setattr(intraday_cache, "get_cached_intraday_batch",
                            lambda *_: pytest.fail("完整分时不能读取缩略缓存"))

        body = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join(codes), "date": "2026-11-10", "full": 1,
        }).get_json()

        assert body["code"] == 200 and body["data"] == {codes[0]: item}
        assert body["trade_dates"] == {codes[0]: "2026-11-10"}
        assert body["missing_codes"] == codes[1:]
        assert source.get_intraday_batch.call_count == 2
        assert source.get_intraday_batch.call_args.args[0] == codes[1:]
        assert all(call.kwargs["use_db_cache"] is False for call in source.get_intraday_batch.call_args_list)

    def test_缩略分时保留实际日期和缺失项(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """最新模式保留各自的实际日期，不用第一只的交易日替其他股票填空。"""
        from flask import Flask
        from client.app import market_api

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        codes = ["600519.SH", "600000.SH", "000001.SZ"]
        source = MagicMock()
        source.get_intraday_batch.return_value = {
            codes[0]: {"trade_date": "20261110", "prices": [11, 12]},
            codes[1]: {"trade_date": "2026-11-11", "prices": [12, 13]},
        }
        monkeypatch.setattr(market_api, "_get_source", lambda: source)

        body = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join([*codes, codes[0]]),
        }).get_json()

        assert body["data"] == {codes[0]: [11, 12], codes[1]: [12, 13]}
        assert body["trade_dates"] == {codes[0]: "2026-11-10", codes[1]: "2026-11-11"}
        assert body["missing_codes"] == codes[2:]
        assert source.get_intraday_batch.call_args.args[0] == codes

    def test_错误分时不污染同批数据(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """畸形结构、无效价格和缺时间轴的完整请求均按股报告缺失。"""
        from flask import Flask
        from client.app import market_api

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        codes = [f"{600000 + i}.SH" for i in range(5)]
        source = MagicMock()
        item = {"trade_date": "20261110", "prices": [11, 12], "times": ["0931", "0932"],
                "avg_prices": [11, 11.5], "volumes": [10, 10], "amounts": [11000, 12000]}
        source.get_intraday_batch.return_value = {
            codes[0]: ["异常行"], codes[1]: {**item, "prices": [11, float("nan")]},
            codes[2]: {**item, "times": ["0931"]}, codes[3]: {**item, "prices": [0, 12]},
            codes[4]: item,
        }
        monkeypatch.setattr(market_api, "_get_source", lambda: source)

        body = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join(codes), "full": 1,
        }).get_json()

        assert body["code"] == 200 and body["data"] == {codes[4]: item}
        assert body["trade_dates"] == {codes[4]: "2026-11-10"}
        assert body["missing_codes"] == codes[:4]

    def test_完整分时仅允许已登记指数整列均价为空(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """指数的均价列保留长度，误传的空股票列或残缺指数列仍按股排除。"""
        from flask import Flask
        from client.app import market_api

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        codes = ["000001.SH", "000001.SZ", "000300.SH", "399001.SZ"]
        source = MagicMock()
        item = {"trade_date": "20261110", "prices": [11, 12], "times": ["0931", "0932"],
                "avg_prices": [None, None], "volumes": [10, 10], "amounts": [11000, 12000]}
        source.get_intraday_batch.return_value = {
            codes[0]: item, codes[1]: item, codes[2]: {**item, "avg_prices": [None]},
            codes[3]: {**item, "avg_prices": [None, float("inf")]},
        }
        monkeypatch.setattr(market_api, "_get_source", lambda: source)

        body = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join(codes), "full": 1,
        }).get_json()

        assert body["code"] == 200 and body["data"] == {codes[0]: item}
        assert body["missing_codes"] == codes[1:]

    def test_按日缩略缓存命中后只查询和重试缺项(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """历史缓存错日不得采用，同一请求中已取到的标的不重复读取。"""
        from flask import Flask
        from client.app import market_api
        from client.services import intraday_cache

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        codes = ["600519.SH", "600000.SH", "000001.SZ"]
        day = "20261110"
        cache = MagicMock(return_value={codes[0]: {"trade_date": day, "prices": [11, 12]},
                                        codes[1]: {"trade_date": "20261109", "prices": [12, 13]}})
        source = MagicMock()
        source.get_intraday_batch.side_effect = [
            {codes[1]: {"trade_date": day, "prices": [21, 22]}},
            {codes[2]: {"trade_date": day, "prices": [31, 32]}},
        ]
        monkeypatch.setattr(intraday_cache, "get_cached_intraday_batch", cache)
        monkeypatch.setattr(market_api, "_get_source", lambda: source)

        body = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join(codes), "date": day,
        }).get_json()

        cache.assert_called_once_with(codes, day)
        assert [call.args[0] for call in source.get_intraday_batch.call_args_list] == [codes[1:], codes[2:]]
        assert body["data"] == {codes[0]: [11, 12], codes[1]: [21, 22], codes[2]: [31, 32]}
        assert body["trade_dates"] == dict.fromkeys(codes, "2026-11-10")
        assert body["missing_codes"] == [] and body["date"] == day

    def test_批量完整分时逐股排除时序和非有限字段(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """异常数值会损坏整份 JSON，必须拦在逐股收录之前。"""
        from flask import Flask
        from client.app import market_api

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        good = {"trade_date": "20261110", "prices": [11, 12], "times": ["0931", "0932"],
                "avg_prices": [11, 11.5], "volumes": [10, 10], "amounts": [11000, 12000]}
        changes = [{"times": ["0932", "0931"]}, {"times": ["0931", "0931"]}, {"times": ["0931", "0985"]},
                   {"trade_date": "20991231"}, {"avg_prices": [11, float("nan")]},
                   {"pre_close": float("inf")}, {"seed_prices": [float("inf")]},
                   {"highs": [float("nan"), 12]}, {"volumes": [10, None]}, {"amounts": [-1, 12000]}]
        codes = [f"{600000 + i}.SH" for i in range(len(changes) + 1)]
        source = MagicMock()
        source.get_intraday_batch.return_value = {
            code: {**good, **change} for code, change in zip(codes, [*changes, {}])
        }
        monkeypatch.setattr(market_api, "_get_source", lambda: source)

        response = app.test_client().get("/intraday/batch", query_string={
            "codes": ",".join(codes), "full": 1,
        })

        assert b"NaN" not in response.data and b"Infinity" not in response.data
        body = response.get_json()
        assert body["data"] == {codes[-1]: good}
        assert body["missing_codes"] == codes[:-1]

    def test_历史分时错误可见且只重试一次(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """非法日期直接拒绝，数据源连续失败不能报正常空行情。"""
        from flask import Flask
        from client.app import market_api

        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        source = MagicMock()
        source.get_intraday_batch.side_effect = TimeoutError("行情读取超时")
        monkeypatch.setattr(market_api, "_get_source", lambda: source)
        client = app.test_client()

        invalid = client.get("/intraday/batch?codes=600519.SH&date=2026-02-30&full=1").get_json()
        week = client.get("/intraday/batch?codes=600519.SH&date=2026-W49&full=1").get_json()
        failed = client.get("/intraday/batch?codes=600519.SH&date=2026-11-10&full=1").get_json()

        assert invalid["code"] == week["code"] == 400
        assert source.get_intraday_batch.call_count == 2
        assert failed["code"] == 500 and failed["msg"]
        assert failed["missing_codes"] == ["600519.SH"] and failed["data"] == {}

    def test_intraday_by_date(self):
        """GET /intraday?code=X&date=YYYY-MM-DD 按历史日期取分时（模拟盘成交图回看用）"""
        intra = {
            "code": "600519.SH", "pre_close": 1198.0, "times": ["0930", "0931"],
            "prices": [1200.0, 1201.0], "avg_prices": [1200.0, 1200.5],
            "volumes": [100, 200], "amounts": [120000, 240100], "opens": [1199.0, 1200.0],
        }
        from client.app import market_api
        market_api._source_cache = {"instance": None, "last_init": 0}
        src = MagicMock()
        src.get_intraday_by_date.return_value = intra
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with patch.object(market_api, "_get_source", return_value=src):
            with app.test_client() as c:
                resp = c.get("/api/local/market/intraday?code=600519.SH&date=2026-10-09")
                assert resp.status_code == 200
                body = resp.get_json()
                assert body["code"] == 200
                assert body["data"]["times"] == ["0930", "0931"]
        # 日期连字符去掉后传给数据源（YYYYMMDD）
        src.get_intraday_by_date.assert_called_once_with("600519.SH", "20261009")

    def test_batch_intraday_full_shape(self):
        """GET /intraday/batch?full=1 返回完整分时结构（每只同 get_intraday）"""
        intra = {
            "code": "600519.SH", "pre_close": 1198.0, "times": ["1451", "1452"],
            "prices": [1200.0, 1201.0], "avg_prices": [1200.0, 1200.5],
            "volumes": [100, 200], "amounts": [120000, 240100],
            "opens": [1199.0, 1200.0], "seed_prices": [],
        }
        patcher = self._mock_source({"get_intraday_batch": {"600519.SH": intra}})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/intraday/batch?codes=600519.SH&full=1")
            assert resp.status_code == 200
            body = resp.get_json()
            assert body["code"] == 200
            d = body["data"]["600519.SH"]
            assert d["prices"] == [1200.0, 1201.0]
            assert d["times"] == ["1451", "1452"]
            assert d["avg_prices"] == [1200.0, 1200.5]
        patcher.stop()

    def test_batch_intraday_missing_codes(self):
        """GET /intraday/batch 缺少 codes 参数应返回 400"""
        patcher = self._mock_source({})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/intraday/batch")
            assert resp.status_code == 200
            assert resp.get_json()["code"] == 400
        patcher.stop()

    def test_kline_endpoint(self):
        """GET /kline 应返回 K 线数据"""
        mock_data = {"code": "600519.SH", "period": "1d", "close": [1, 2, 3]}
        patcher = self._mock_source({"get_kline": mock_data})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/kline?code=600519.SH&count=10&period=1D")
            assert resp.status_code == 200
            assert resp.get_json()["data"]["period"] == "1d"
        patcher.stop()

    def test_kline_period_preserves_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """周月季年别名按所请求的周期取数，非法周期不查询。"""
        from flask import Flask
        from client.app import market_api

        src = MagicMock()
        src.get_kline.return_value = {"code": "600519.SH"}
        monkeypatch.setattr(market_api, "_get_source", lambda: src)
        app = Flask(__name__)
        app.register_blueprint(market_api.market_bp)
        client = app.test_client()

        for alias, expected in (("W", "1w"), ("M", "1M"), ("Q", "1Q"), ("Y", "1Y")):
            assert client.get(f"/kline?code=600519&period={alias}").get_json()["code"] == 200
            src.get_kline.assert_called_with("600519.SH", period=expected, count=240)
        assert client.get("/kline?code=600519&period=bogus").get_json()["code"] == 400
        assert src.get_kline.call_count == 4

    def test_market_health(self):
        """GET /health 应返回连接状态"""
        patcher = self._mock_source({"check_connection": True})
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/health")
            assert resp.status_code == 200
            assert "connected" in resp.get_json()["data"]
        patcher.stop()

    def test_data_source_error_returns_500(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """所有行情源失败时保留原有响应状态。"""
        from client.services.readonly_quotes import QuoteReader
        monkeypatch.setattr("client.app.market_api.quote_reader", QuoteReader(()))
        # 清理 _get_source 缓存
        from client.tools import deps as deps_mod
        deps_mod._source_cache = {"instance": None, "last_init": 0}

        # 导入 market_api 模块以便 mock 其 _get_source 引用
        import client.app.market_api as api_mod

        src = MagicMock()
        src.get_realtime_quotes.side_effect = RuntimeError("模拟异常")
        patcher = patch.object(api_mod, '_get_source', return_value=src)
        patcher.start()
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with app.test_client() as c:
            resp = c.get("/api/local/market/quote?code=600519.SH")
            assert resp.status_code == 200
            assert resp.get_json()["code"] == 500
        patcher.stop()


# ── 日K采集手动触发（含回补参数）─────────────────────

class TestKlineCollectAllEndpoint:
    """POST /kline/collect-all：增量 / 回补（backfill_start）"""

    @staticmethod
    def _client():
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        return app.test_client()

    def test_incremental_without_param(self):
        with patch("client.services.task_registry.trigger_task", return_value={"triggered": True}) as trigger:
            body = self._client().post("/api/local/market/kline/collect-all").get_json()
        trigger.assert_called_once_with("tdx_import", manual=True, params={"mode": "daily"})
        assert body["data"]["source"] == "tdx"
        assert body["data"]["backfill_start"] is None

    def test_backfill_start_param(self):
        with patch("client.services.task_registry.trigger_task", return_value={"triggered": True}) as trigger:
            body = self._client().post("/api/local/market/kline/collect-all?backfill_start=2026-08-12").get_json()
        trigger.assert_called_once_with("tdx_import", manual=True,
                                        params={"mode": "daily", "start_date": "2026-08-12", "backfill": True})
        assert body["data"]["backfill_start"] == "2026-08-12"

    def test_invalid_backfill_start_rejected(self):
        """非法日期 → 400，不启动采集"""
        with self._client() as c:
            r1 = c.post("/api/local/market/kline/collect-all?backfill_start=2026/08/12").get_json()
            r2 = c.post("/api/local/market/kline/collect-all?backfill_start=2999-01-01").get_json()
        assert r1["code"] == 400 and "YYYY-MM-DD" in r1["msg"]
        assert r2["code"] == 400 and "未来" in r2["msg"]

    def test_malformed_payload_does_not_start_kline_collection(self) -> None:
        with self._client() as client:
            for payload in ([], {"backfill_start": 123}, {"backfill_start": "2026-08-12-extra"},
                            {"repair_budget": 1.5}):
                assert client.post("/api/local/market/kline/collect-all", json=payload).get_json()["code"] == 400

    def test_repair_budget_param(self):
        with patch("client.services.task_registry.trigger_task", return_value={"triggered": True}) as trigger:
            body = self._client().post("/api/local/market/kline/collect-all?repair_budget=8000").get_json()
        assert body["data"]["repair_budget"] == 8000
        trigger.assert_called_once_with("tdx_import", manual=True, params={"mode": "daily"})
        bad = self._client().post("/api/local/market/kline/collect-all?repair_budget=abc").get_json()
        assert bad["code"] == 400


# ── 账户 API 回归 ──────────────────────────────────

class TestAccountApiRegression:
    """account_api.py 各端点行为不变"""

    @staticmethod
    def _mock_source(methods: dict):
        src = MagicMock()
        for name, retval in methods.items():
            getattr(src, name).return_value = retval
        mgr = MagicMock()
        mgr.get_active.return_value = src
        patcher = patch('client.services.data_source.DataSourceManager', return_value=mgr)
        patcher.start()
        return patcher

    def test_asset_endpoint(self):
        """GET /asset 应返回资产数据"""
        mock_asset = {"account_id": "TEST_ACCOUNT_001", "total_asset": 100000.0}
        patcher = self._mock_source({"get_account_info": mock_asset})
        from flask import Flask
        from client.app.account_api import account_bp
        app = Flask(__name__)
        app.register_blueprint(account_bp, url_prefix="/api/local/account")
        with app.test_client() as c:
            resp = c.get("/api/local/account/asset")
            assert resp.status_code == 200
            assert resp.get_json()["data"]["total_asset"] == 100000.0
        patcher.stop()

    def test_positions_endpoint(self):
        """GET /positions 应返回持仓列表"""
        mock_pos = [{"stock_code": "600519.SH", "volume": 100}]
        patcher = self._mock_source({"get_positions": mock_pos})
        from flask import Flask
        from client.app.account_api import account_bp
        app = Flask(__name__)
        app.register_blueprint(account_bp, url_prefix="/api/local/account")
        with app.test_client() as c:
            resp = c.get("/api/local/account/positions")
            assert resp.status_code == 200
            assert len(resp.get_json()["data"]) == 1
        patcher.stop()

    def test_portfolio_endpoint(self):
        """GET /portfolio/summary 应返回组合摘要"""
        mock_summary = {"total_asset": 100000.0, "holding_count": 2}
        patcher = self._mock_source({"get_portfolio_summary": mock_summary})
        from flask import Flask
        from client.app.account_api import account_bp
        app = Flask(__name__)
        app.register_blueprint(account_bp, url_prefix="/api/local/account")
        with app.test_client() as c:
            resp = c.get("/api/local/account/portfolio/summary")
            assert resp.status_code == 200
            assert resp.get_json()["data"]["holding_count"] == 2
        patcher.stop()

    def test_data_source_none_returns_500(self):
        """数据源返回 None 时返回 500"""
        patcher = self._mock_source({"get_account_info": None})
        from flask import Flask
        from client.app.account_api import account_bp
        app = Flask(__name__)
        app.register_blueprint(account_bp, url_prefix="/api/local/account")
        with app.test_client() as c:
            resp = c.get("/api/local/account/asset")
            body = resp.get_json()
            assert body["code"] == 500
            assert "未就绪" in body["msg"]
        patcher.stop()


def test_account_statement_upload_is_removed() -> None:
    """交割单上传接口删除后返回 404，不能再访问账户数据源。"""
    from flask import Flask

    from client.app.account_api import account_bp

    app = Flask(__name__)
    app.register_blueprint(account_bp, url_prefix="/api/local/account")
    with app.test_client() as client, patch("client.services.data_source.DataSourceManager") as manager:
        response = client.post("/api/local/account/broker-settlement")
        assert response.status_code == 404
        manager.assert_not_called()


@pytest.mark.parametrize("path", ["orders", "deals"])
def test_account_activity_keeps_empty_and_unavailable_distinct(path: str) -> None:
    from flask import Flask

    from client.app.account_api import account_bp

    app = Flask(__name__)
    app.register_blueprint(account_bp, url_prefix="/api/local/account")
    with app.test_client() as client, patch("client.services.data_source.DataSourceManager") as manager:
        read = manager.return_value.get_active.return_value.get_trade_activity
        read.return_value = {"rows": [], "source": "qmt_shared", "trade_date": "2026-11-17",
                             "read_at": "2026-11-17T15:10:00+08:00"}
        response = client.get(f"/api/local/account/{path}").get_json()
        assert response["code"] == 200 and response["data"] == []
        assert response["trade_date"] == "2026-11-17"
        assert read.call_args.args == ({"orders": "order", "deals": "deal"}[path],)

        read.side_effect = ConnectionError()
        unavailable = client.get(f"/api/local/account/{path}").get_json()
        assert unavailable["code"] == 503 and unavailable["data"] is None


# ── 设置 API 数据源切换回归 ─────────────────────────

class TestSettingsApiRegression:
    """settings_api.py 数据源切换端点"""

    @staticmethod
    def _mock_config(active="qmt_shared"):
        """mock _load_config 和 _save_config"""
        # 重置 DataSourceManager 单例，避免测试间干扰
        import client.services.data_source as ds_mod
        ds_mod._manager_instance = None

        cfg = {"data_source": {"active": active}}
        lc = patch('client.app.settings_api._load_config', return_value=cfg)
        sc = patch('client.app.settings_api._save_config')
        lc.start()
        sc.start()
        src = MagicMock()
        src.ensure_connected.return_value = True
        src._account_id = 'TEST_ACCOUNT_001'
        mgr = MagicMock()
        mgr.active = active
        mgr.get_active.return_value = src
        mgr.switch = MagicMock()
        dm = patch('client.services.data_source.DataSourceManager', return_value=mgr)
        dm.start()
        return lc, sc, dm

    def test_get_data_source(self):
        """GET /data-source 应返回当前数据源配置"""
        patchers = self._mock_config("qmt_shared")
        from flask import Flask
        from client.app.settings_api import settings_bp
        app = Flask(__name__)
        app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
        with app.test_client() as c:
            resp = c.get("/api/local/settings/data-source")
            body = resp.get_json()
            assert body["code"] == 200
            assert body["data"]["active"] == "qmt_shared"
            assert "qmt_shared" in body["data"]["available"]
        for p in patchers:
            p.stop()

    def test_switch_data_source(self):
        """PUT /data-source 应返回更新成功（仅 qmt_shared）"""
        patchers = self._mock_config("qmt_shared")
        from flask import Flask
        from client.app.settings_api import settings_bp
        app = Flask(__name__)
        app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
        with app.test_client() as c:
            resp = c.put("/api/local/settings/data-source",
                         json={"active": "qmt_shared"})
            body = resp.get_json()
            assert body["code"] == 200
            assert "qmt_shared" in body["msg"]
        for p in patchers:
            p.stop()

    def test_invalid_source_returns_400(self):
        """无效源应返回 400"""
        patchers = self._mock_config("qmt_shared")
        from flask import Flask
        from client.app.settings_api import settings_bp
        app = Flask(__name__)
        app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
        with app.test_client() as c:
            resp = c.put("/api/local/settings/data-source",
                         json={"active": "invalid"})
            body = resp.get_json()
            assert body["code"] == 400
        for p in patchers:
            p.stop()


# ── AI 工具回归 ─────────────────────────────────────

class TestTradeToolsRegression:
    """trade_tools.py 返回结构不变"""

    @staticmethod
    def _mock_source(methods: dict):
        """mock _get_source 函数，使其返回 mock 数据源"""
        # 清理 _get_source 缓存，避免测试间干扰
        from client.tools import deps as deps_mod
        deps_mod._source_cache = {"instance": None, "last_init": 0}

        # 导入 trade_tools 模块以便 mock 其 _get_source 引用
        import client.tools.trade_tools as tt_mod

        src = MagicMock()
        for name, retval in methods.items():
            getattr(src, name).return_value = retval
        # 使用 patch.object 直接 mock trade_tools 模块中的 _get_source 引用
        patcher = patch.object(tt_mod, '_get_source', return_value=src)
        patcher.start()
        return patcher

    def test_get_account_asset(self):
        """get_portfolio(scope='asset') 应返回资产信息"""
        mock_asset = {"total_asset": 100000.0, "cash": 50000.0}
        patcher = self._mock_source({"get_account_info": mock_asset})
        from client.tools.trade_tools import get_portfolio
        result = get_portfolio(scope="asset")
        assert "error" not in result
        assert result["data"]["asset"]["total_asset"] == 100000.0
        patcher.stop()

    def test_get_positions(self):
        """get_portfolio(scope='positions') 应返回持仓列表"""
        mock_pos = [{"stock_code": "600519.SH", "volume": 100}]
        patcher = self._mock_source({"get_positions": mock_pos})
        from client.tools.trade_tools import get_portfolio
        result = get_portfolio(scope="positions")
        assert "error" not in result
        assert len(result["data"]["positions"]) == 1
        patcher.stop()

    @pytest.mark.parametrize("scope", ["summary", "all"])
    @pytest.mark.parametrize("summary", [None, {"positions": [], "positions_ok": False}])
    def test_failed_portfolio_summary_is_not_empty(
        self, scope: str, summary: dict | None,
    ) -> None:
        """持仓明细查询失败时，摘要中的空数组和零持仓不能作为业务事实。"""
        from client.tools.trade_tools import get_portfolio

        patcher = self._mock_source({"get_account_info": {"cash": 50}, "get_positions": [],
                                     "get_portfolio_summary": summary})
        try:
            result = get_portfolio(scope=scope)
        finally:
            patcher.stop()
        assert result.get("reason_code") == "portfolio_summary_unavailable"
        assert "data" not in result

    def test_place_order_returns_alert_only(self):
        """place_order 只生成告警，不读取交易数据源，也不提交订单"""
        from client.tools.trade_tools import place_order
        with patch("client.tools.trade_tools._get_source") as get_source:
            result = place_order(stock_code="600519.SH", side="buy", qty=100)
        get_source.assert_not_called()
        assert "error" not in result
        assert result["data"]["alert_type"] == "order"
        assert result["data"]["status"] == "alert_only"
        assert result["data"]["stock_code"] == "600519.SH"
        assert "不会提交订单" in result["note"]

    def test_place_order_invalid_side(self):
        """无效 side 应返回错误"""
        from client.tools.trade_tools import place_order
        result = place_order(stock_code="600519.SH", side="invalid", qty=100)
        assert "error" in result

    def test_place_order_missing_code(self):
        """缺少 stock_code 应返回错误"""
        from client.tools.trade_tools import place_order
        result = place_order(side="buy", qty=100)
        assert "error" in result


class TestMarketToolsRegression:
    """统一指标工具校验真实来源的身份、周期和数值。"""

    @pytest.mark.parametrize("code,price", [
        ("000001.SZ", 1300), ("600519.SH", 0), ("600519.SH", float("nan")),
        ("600519.SH", True), ("600519.SH", "1300"),
    ])
    def test_unusable_quote_cannot_supply_a_value(self, monkeypatch: pytest.MonkeyPatch, code: str, price: object) -> None:
        from client.services import readonly_quotes
        from client.services.stock_indicators import fin_base_stock_indicator_query
        source = MagicMock()
        source.get_realtime_quotes.return_value = {"600519.SH": {"code": code, "last_price": price}}
        monkeypatch.setattr(readonly_quotes, "quote_reader", readonly_quotes.QuoteReader(()))
        monkeypatch.setattr("client.tools.deps._get_source", lambda: source)
        out = fin_base_stock_indicator_query([{"symbols": ["600519.SH"], "metrics": ["open"]}])
        assert out["results"][0]["value"] is None and out["results"][0]["reason"]

    @pytest.mark.parametrize("period,normalized", [("1w", "W"), ("1M", "M"), ("1Q", "Q"), ("1Y", "Y")])
    def test_requested_bar_period(self, period: str, normalized: str) -> None:
        from client.services.stock_indicator_views import group_arguments
        from client.services.stock_indicators import IndicatorInput
        params = IndicatorInput.model_validate(group_arguments("kline", "600519.SH", period=period, count=10))
        assert params.requests[0].time.period == normalized and params.requests[0].time.n == 10

    def test_bad_period_is_rejected_before_read(self) -> None:
        from client.services.stock_indicators import fin_base_stock_indicator_query
        out = fin_base_stock_indicator_query([{"symbols": ["600519.SH"], "metrics": ["close"],
                                               "time": {"mode": "last_n_bars", "n": 2, "period": "X"}}])
        assert out["status"] == "invalid_request" and out["results"] == []


class TestReportTool:
    """get_report_data 研报 AI 工具（mock report_storage 查询）"""

    @pytest.mark.parametrize(("options", "expected_scope"), [
        pytest.param({}, False, id="all-reports-by-default"),
        pytest.param({"institution_only": True}, True, id="institution-reports"),
    ])
    def test_get_report_data_success(self, options: dict[str, bool], expected_scope: bool) -> None:
        """工具向存储层透传研报范围，并保留分页结果和评级分布。"""
        from client.tools.market_tools import get_report_data
        mock_rows = {
            "total": 1, "page": 1, "page_size": 10,
            "items": [{"broker": "中邮证券", "report_date": "2026-07-23",
                       "rating": "买入", "source_file": "eastmoney"}],
            "rating_dist": [{"label": "买入", "count": 5, "pct": 50.0}],
        }
        with patch("client.services.report_storage.query_stock_report", return_value=mock_rows) as m:
            result = get_report_data(code="600519.SH", **options)
        assert result["total"] == 1
        assert result["data"][0]["broker"] == "中邮证券"
        assert result["rating_dist"][0]["label"] == "买入"
        m.assert_called_once_with("600519.SH", page=1, page_size=10, institution_only=expected_scope)

    def test_get_report_data_missing_code(self):
        from client.tools.market_tools import get_report_data
        result = get_report_data()
        assert "error" in result

    def test_get_report_data_empty(self):
        from client.tools.market_tools import get_report_data
        with patch("client.services.report_storage.query_stock_report",
                   return_value={"items": [], "total": 0}):
            result = get_report_data(code="600519.SH")
        assert result["total"] == 0
        assert "note" in result
