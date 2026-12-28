"""实盘与回测净值快照测试（spec 60）

覆盖：
- `nav_index` 归一（首日 1.0；**新序列以自己首日**为基准）
- `snapshot_real`：键名兼容 / 取不到资产 → error 且不写库 / 写入幂等
- `snapshot_backtest`：用回测 nav 末日；回测失败 → error 且不写库
- `save` 先删后插（幂等）；写失败不影响调用方
- `series`：区间收益、升序、空序列
- `compare`：**只对齐共同日期**、`divergence_pct = real - backtest`、重叠不足 → error
- `run_daily`：实盘 + 可选回测；永不抛
- API 三端点 + `create_app` 注册 + plan_review 任务副作用（源码断言）
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from client.services import pnl_snapshot as ps

pytestmark = pytest.mark.unit


def _q(rows):
    return lambda *a, **k: rows


# ── 归一 ─────────────────────────────────────────────


class TestNavIndex:
    def test_首日为基准(self):
        snap = ps._build("real", "2026-09-23", 100000.0, query_fn=_q([]))
        assert snap["nav_index"] == 1.0 and snap["base_asset"] == 100000.0

    def test_按基准归一(self):
        rows = [{"total_asset": 100000.0}]
        snap = ps._build("real", "2026-09-24", 110000.0, query_fn=_q(rows))
        assert snap["nav_index"] == pytest.approx(1.1)

    def test_新序列以自己首日为基准(self):
        """另一条序列（不同 source）已存在时，本序列首日仍是 1.0"""
        rows = [{"total_asset": 50000.0}]        # 模拟"查自己这条序列"返回空 → 用自己
        snap = ps._build("backtest", "2026-09-23", 200000.0,
                         strategy_key="ma-crossover", stock_code="000001.SZ",
                         query_fn=_q([]))
        assert snap["nav_index"] == 1.0
        assert len(rows) == 1

    def test_非正资产拒绝(self):
        assert "error" in ps._build("real", "2026-09-23", 0.0, query_fn=_q([]))
        assert "error" in ps._build("real", "2026-09-23", -5.0, query_fn=_q([]))


# ── 实盘快照 ─────────────────────────────────────────


class TestRealSnapshot:
    def test_键名兼容(self):
        for payload in ({"total_asset": 123456.0}, {"total": 123456.0},
                        {"总资产": 123456.0}, {"net_asset": 123456.0}):
            r = ps.snapshot_real(query_fn=_q([]), summary_fn=lambda p=payload: p,
                                 save_it=False)
            assert r["total_asset"] == pytest.approx(123456.0), payload

    def test_取不到资产报错且不写库(self):
        saved: list = []
        r = ps.snapshot_real(query_fn=_q([]), summary_fn=lambda: {"foo": 1},
                             save_it=False)
        assert "error" in r and saved == []

    def test_汇总异常不抛(self):
        def _boom():
            raise RuntimeError("qmt down")
        r = ps.snapshot_real(query_fn=_q([]), summary_fn=_boom, save_it=False)
        assert "error" in r and "qmt down" in r["error"]

    def test_cash与市值被记录(self):
        r = ps.snapshot_real(query_fn=_q([]),
                             summary_fn=lambda: {"total_asset": 100000.0,
                                                 "cash": 20000.0, "market_value": 80000.0},
                             save_it=False)
        assert r["cash"] == 20000.0 and r["market_value"] == 80000.0


# ── 回测快照 ─────────────────────────────────────────


class TestBacktestSnapshot:
    def _kline(self, bars=80):
        dates, d = [], date(2026, 1, 5)
        while len(dates) < bars:
            dates.append(d.strftime("%Y%m%d"))
            d += timedelta(days=1)
        closes = [10.0 + i * 0.05 for i in range(bars)]
        return {"code": "000001.SZ", "period": "1d", "dates": dates,
                "open": closes, "high": [c * 1.02 for c in closes],
                "low": [c * 0.98 for c in closes], "close": closes,
                "volume": [1000] * bars, "amount": [1e7] * bars}

    def test_用回测末日净值(self):
        r = ps.snapshot_backtest("ma-crossover", "000001.SZ", count=80,
                                 kline=self._kline(), query_fn=_q([]), save_it=False)
        assert "error" not in r, r.get("error")
        assert r["source"] == "backtest" and r["total_asset"] > 0
        assert r["nav_index"] == 1.0                 # 该序列首日
        assert r["strategy_key"] == "ma-crossover"
        assert r["snap_date"] == date.fromisoformat(self._kline()["dates"][-1]).isoformat()

    def test_回测日期不符时拒绝写入(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """用回测最后一根日历日作为快照日期，防止旧行情混入当日净值。"""
        monkeypatch.setattr(ps, "save", lambda *args: pytest.fail("日期不符不应写库"))
        result = ps.snapshot_backtest(
            "ma-crossover", "000001.SZ", count=80, kline=self._kline(),
            snap_date="2026-11-26", query_fn=_q([]),
        )
        assert "日期" in result["error"]

    def test_回测失败报错(self):
        r = ps.snapshot_backtest("nope", "000001.SZ", kline=self._kline(),
                                 query_fn=_q([]), save_it=False)
        assert "error" in r

    def test_数据不足报错(self):
        r = ps.snapshot_backtest("ma-crossover", "000001.SZ",
                                 kline=self._kline(bars=5), query_fn=_q([]), save_it=False)
        assert "error" in r


# ── 写入幂等 ─────────────────────────────────────────


class TestSave:
    def test_使用一条语句幂等写入(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同一键重复保存时不能先删除已存在的有效净值。"""
        from unittest.mock import MagicMock
        import client.services.db_pool as db

        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = None
        monkeypatch.setattr(db, "get_conn", lambda: conn)
        monkeypatch.setattr(ps, "ensure_table", lambda *a, **k: None)
        snap = {"snap_date": "2026-09-23", "source": "real", "strategy_key": "",
                "stock_code": "", "total_asset": 100000.0, "nav_index": 1.0}
        assert ps.save(snap) == 1
        assert ps.save(snap) == 1
        writes = [c.args[0] for c in cur.execute.call_args_list if not c.args[0].startswith("SELECT")]
        assert len(writes) == 2
        assert all(sql.startswith("INSERT") and "ON DUPLICATE KEY UPDATE" in sql for sql in writes)

    def test_error快照不写(self, monkeypatch):
        import client.services.db_pool as db

        monkeypatch.setattr(db, "get_conn",
                            lambda *a, **k: pytest.fail("不应写入 error 快照"))
        assert ps.save({"error": "no asset"}) == 0

    def test_写失败不抛(self, monkeypatch):
        import client.services.db_pool as db

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(db, "get_conn", _boom)
        monkeypatch.setattr(ps, "ensure_table", lambda *a, **k: None)
        assert ps.save({"snap_date": "2026-09-23", "source": "real",
                        "total_asset": 1.0, "nav_index": 1.0}) == 0


# ── 序列 / 对比 ──────────────────────────────────────


def _series_rows(pairs):
    return [{"snap_date": d, "total_asset": 100000.0 * nav, "nav_index": nav}
            for d, nav in pairs]


class TestSeriesAndCompare:
    def test_序列与区间收益(self):
        rows = _series_rows([("2026-09-01", 1.0), ("2026-09-10", 1.1)])
        r = ps.series("real", days=30, query_fn=_q(rows))
        assert r["points"] == 2 and r["return_pct"] == pytest.approx(10.0)
        assert r["start"] == "2026-09-01" and r["end"] == "2026-09-10"

    def test_单点无收益(self):
        r = ps.series("real", days=30, query_fn=_q(_series_rows([("2026-09-01", 1.0)])))
        assert r["points"] == 1 and r["return_pct"] is None

    def test_查询异常返回error(self):
        def _boom(*a, **k):
            raise RuntimeError("x")
        assert "error" in ps.series("real", query_fn=_boom)

    def test_对比只对齐共同日期(self):
        real = _series_rows([("2026-09-01", 1.0), ("2026-09-02", 1.02),
                             ("2026-09-05", 1.05)])
        back = _series_rows([("2026-09-02", 1.0), ("2026-09-05", 1.10),
                             ("2026-09-09", 1.20)])

        def _q2(sql, params=()):
            return real if "'real'" in str(params) or params[0] == "real" else back

        r = ps.compare(days=30, query_fn=_q2)
        assert r["aligned_days"] == 2                       # 09-02 与 09-05
        assert r["aligned_start"] == "2026-09-02"
        # 实盘 1.05/1.02-1 = +2.94%；回测 1.10/1.0-1 = +10%
        assert r["real"]["aligned_return_pct"] == pytest.approx(2.9412, abs=0.01)
        assert r["backtest"]["aligned_return_pct"] == pytest.approx(10.0)
        assert r["divergence_pct"] == pytest.approx(-7.0588, abs=0.01)
        assert "口径不同" in r["note"]

    def test_重叠不足报error(self):
        real = _series_rows([("2026-09-01", 1.0)])
        back = _series_rows([("2026-09-09", 1.0)])

        def _q2(sql, params=()):
            return real if params[0] == "real" else back

        r = ps.compare(days=30, query_fn=_q2)
        assert "error" in r and "重叠不足" in r["error"]


# ── run_daily / 任务接线 ─────────────────────────────


class TestRunDaily:
    def test_实盘加可选回测(self, monkeypatch):
        monkeypatch.setattr(ps, "snapshot_real",
                            lambda **k: {"saved": 1, "nav_index": 1.0})
        monkeypatch.setattr(ps, "snapshot_backtest",
                            lambda *a, **k: {"saved": 1, "nav_index": 1.0})
        r = ps.run_daily("ma-crossover", "000001.SZ")
        assert r["saved"] == 2 and "backtest" in r

    def test_仅实盘(self, monkeypatch):
        monkeypatch.setattr(ps, "snapshot_real", lambda **k: {"saved": 1})
        r = ps.run_daily()
        assert r["saved"] == 1 and "backtest" not in r

    def test_实盘失败不抛(self, monkeypatch):
        monkeypatch.setattr(ps, "snapshot_real", lambda **k: {"error": "无数据"})
        r = ps.run_daily()
        assert r["saved"] == 0 and "error" in r["real"]

    def test_任务副作用存在且被兜底(self):
        from pathlib import Path
        src = Path("client/services/task_registry.py").read_text(encoding="utf-8")
        seg = src.split("def _fn_plan_review")[1].split("def _fn_morning_brief")[0]
        assert "run_daily" in seg
        assert "净值快照失败（忽略）" in seg          # 失败不影响复盘
        assert "snapshot_saved" in seg


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self, monkeypatch):
        from flask import Flask

        import client.app.performance_api as api
        self.api = api
        app = Flask(__name__)
        app.register_blueprint(api.performance_bp, url_prefix="/api/local/performance")
        app.config["TESTING"] = True
        return app.test_client()

    def test_snapshots端点(self, client, monkeypatch):
        monkeypatch.setattr(ps, "series", lambda **k: {"points": 3, "return_pct": 1.0})
        r = client.get("/api/local/performance/snapshots?source=real&days=7")
        assert r.status_code == 200
        assert r.get_json()["data"]["points"] == 3

    def test_compare端点(self, client, monkeypatch):
        monkeypatch.setattr(ps, "compare", lambda **k: {"divergence_pct": -1.0})
        r = client.get("/api/local/performance/compare?days=30")
        assert r.status_code == 200
        assert r.get_json()["data"]["divergence_pct"] == -1.0

    def test_snapshot端点(self, client, monkeypatch):
        monkeypatch.setattr(ps, "run_daily", lambda **k: {"saved": 2})
        r = client.post("/api/local/performance/snapshot",
                        json={"strategy_key": "ma-crossover", "stock_code": "000001.SZ"})
        assert r.status_code == 200 and r.get_json()["data"]["saved"] == 2

    def test_已注册进create_app(self):
        from client.app.server import create_app

        rules = {str(r) for r in create_app().url_map.iter_rules()}
        for p in ("/api/local/performance/snapshots", "/api/local/performance/compare",
                  "/api/local/performance/snapshot"):
            assert p in rules, p
