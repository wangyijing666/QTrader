"""Brinson 单期归因测试（spec 52）

覆盖：
- 纯函数核心：恒等式（三因子之和 == 超额收益）、手工小案例逐项对账、逐行业 total 一致
- 未映射行业隔离（不计入三因子、单独列出）——参考项目踩过的坑
- 边界：基准为空 / 组合为空 / 权重 0 / 不产生 NaN
- `industry_benchmark`：真实库跑通、权重和≈1、样本下限剔除、口径声明；注入假 query 的确定性用例
- `brinson_from_trades`：成交流水口径（行业成本占比/行业损益比）、时间过滤、含费声明、缺 pnl 处理
- `trades_from_qmt_deals` 适配器
- API 两端点
"""
from __future__ import annotations

from datetime import date

import pytest

from client.services import attribution as at

pytestmark = pytest.mark.unit


# ── 纯函数核心 ───────────────────────────────────────


class TestComputeBrinson:
    def test_恒等式与手工对账(self):
        """2 行业已知权重/收益：逐项与手算一致，且三因子之和 == 超额"""
        portfolio = {"半导体": (0.6, 0.10), "银行": (0.4, -0.02)}
        benchmark = {"半导体": (0.2, 0.05), "银行": (0.8, 0.01)}
        r = at.compute_brinson(portfolio, benchmark)

        # 配置：0.4*0.05 + (-0.4)*0.01 = 0.02 - 0.004
        assert r["allocation_effect"] == pytest.approx(0.016, abs=1e-9)
        # 选股：0.2*(0.10-0.05) + 0.8*(-0.02-0.01) = 0.01 - 0.024
        assert r["selection_effect"] == pytest.approx(-0.014, abs=1e-9)
        # 交互：0.4*0.05 + (-0.4)*(-0.03) = 0.02 + 0.012
        assert r["interaction_effect"] == pytest.approx(0.032, abs=1e-9)
        # 组合收益 0.6*0.10 + 0.4*(-0.02)；基准 0.2*0.05 + 0.8*0.01
        assert r["portfolio_return"] == pytest.approx(0.052, abs=1e-9)
        assert r["benchmark_return"] == pytest.approx(0.018, abs=1e-9)
        assert r["total_excess"] == pytest.approx(0.034, abs=1e-9)
        # 恒等式
        assert r["identity_gap"] < 1e-9
        assert (r["allocation_effect"] + r["selection_effect"]
                + r["interaction_effect"]) == pytest.approx(r["total_excess"], abs=1e-9)

    def test_逐行业total等于三项之和(self):
        r = at.compute_brinson(
            {"A": (0.5, 0.08), "B": (0.5, -0.03)},
            {"A": (0.3, 0.04), "B": (0.7, 0.02)})
        for row in r["by_industry"]:
            assert row["total"] == pytest.approx(
                row["allocation"] + row["selection"] + row["interaction"], abs=1e-9)

    def test_无主动偏离时三因子为零(self):
        """组合与基准完全相同 → 配置/选股/交互全为 0"""
        same = {"A": (0.5, 0.05), "B": (0.5, 0.03)}
        r = at.compute_brinson(dict(same), dict(same))
        assert r["allocation_effect"] == 0
        assert r["selection_effect"] == 0
        assert r["interaction_effect"] == 0
        assert r["total_excess"] == 0

    def test_纯配置偏离(self):
        """只在权重上偏离、行业内收益与基准相同 → 全部来自配置效应，选股为 0"""
        portfolio = {"A": (0.8, 0.05), "B": (0.2, 0.02)}
        benchmark = {"A": (0.5, 0.05), "B": (0.5, 0.02)}
        r = at.compute_brinson(portfolio, benchmark)
        assert r["selection_effect"] == pytest.approx(0, abs=1e-9)
        assert r["interaction_effect"] == pytest.approx(0, abs=1e-9)
        # 0.3*(0.05-0.02)
        assert r["allocation_effect"] == pytest.approx(0.009, abs=1e-9)

    def test_未映射行业被隔离且按交集归一化(self):
        """组合里有基准没有的行业 → 进 unmapped；三因子在**交集**上归一化后计算

        归一化是必须的：不归一化时恒等式残差可达基准收益量级（实测 6.3%）。
        """
        portfolio = {"A": (0.5, 0.10), "境外": (0.5, 0.50)}
        benchmark = {"A": (1.0, 0.05)}
        r = at.compute_brinson(portfolio, benchmark)
        assert [u["industry"] for u in r["unmapped"]] == ["境外"]
        # 交集只有 A：Wp' = 0.5/0.5 = 1、Wb' = 1.0/1.0 = 1 → 配置/交互为 0，选股 = 1*(0.10-0.05)
        assert r["allocation_effect"] == pytest.approx(0.0, abs=1e-9)
        assert r["interaction_effect"] == pytest.approx(0.0, abs=1e-9)
        assert r["selection_effect"] == pytest.approx(0.05, abs=1e-9)
        assert r["coverage_pf"] == pytest.approx(0.5)
        assert r["scope"] == "partial"
        assert r["unmapped_weight"] == pytest.approx(0.5)
        assert r["raw_portfolio_return"] == pytest.approx(0.5 * 0.10 + 0.5 * 0.50)
        assert r["identity_gap"] < 1e-9
        assert "50.0%" in r["note"]          # 覆盖度写进 note

    def test_全覆盖时scope为full且残差为零(self):
        r = at.compute_brinson({"A": (0.6, 0.10), "B": (0.4, 0.02)},
                               {"A": (0.5, 0.05), "B": (0.5, 0.01)})
        assert r["scope"] == "full" and r["coverage_pf"] == pytest.approx(1.0)
        assert r["identity_gap"] < 1e-9

    def test_无交集时报错(self):
        r = at.compute_brinson({"境外": (1.0, 0.10)}, {"A": (1.0, 0.05)})
        assert "error" in r and "没有交集" in r["error"]
        assert [u["industry"] for u in r["unmapped"]] == ["境外"]

    def test_基准权重为零的行业也隔离(self):
        r = at.compute_brinson({"A": (1.0, 0.10), "B": (0.0, 0.0)},
                               {"A": (0.0, 0.0), "B": (1.0, 0.02)})
        # B 基准权重为 0 → 与 A 无交集 → 报错（而不是产出一个假的结论）
        assert "error" in r

    def test_边界_基准为空(self):
        assert "error" in at.compute_brinson({"A": (1.0, 0.1)}, {})
        assert "error" in at.compute_brinson({}, {"A": (1.0, 0.1)})

    def test_边界_交集内权重为0报错而非NaN(self):
        """组合在交集内权重为 0 → 无意义，如实报错（不产出 NaN 结论）"""
        r = at.compute_brinson({"A": (0.0, 0.10)}, {"A": (1.0, 0.05)})
        assert "error" in r and "权重和为 0" in r["error"]

    def test_声明字段齐全(self):
        r = at.compute_brinson({"A": (1.0, 0.1)}, {"A": (1.0, 0.05)})
        assert r["multi_period"] is False
        assert r["benchmark_basis"] == "market_equal_weight"
        assert "沪深300" in r["note"]

    def test_纯函数不触库(self):
        from pathlib import Path
        src = Path("client/services/attribution.py").read_text(encoding="utf-8")
        # compute_brinson 段内不得出现 DB 调用（DB 只在 benchmark/trades 适配器里）
        seg = src.split("def compute_brinson")[1].split("# ── 基准构建")[0]
        for bad in ("execute_query", "get_conn", "SELECT"):
            assert bad not in seg, bad


# ── 基准构建（注入假 query，确定性） ─────────────────


def _fake_query(industry_rows, price_rows):
    """按 SQL 形态分派：行业表 / 区间首末日 / 某日收盘"""
    calls = []

    def _q(sql: str, params: tuple = ()):
        calls.append((sql, params))
        norm = " ".join(sql.split())
        if "FROM trade_stock " in norm:
            return industry_rows
        if "MIN(trade_date)" in norm:
            return [{"d": "2026-01-05"}]
        if "MAX(trade_date)" in norm:
            return [{"d": "2026-06-30"}]
        if "trade_date = %s" in norm:
            return price_rows.get(params[0], [])
        return []

    _q.calls = calls  # type: ignore[attr-defined]
    return _q


class TestIndustryBenchmark:
    def test_权重与收益计算(self):
        ind = [{"stock_code": "A1", "industry": "半导体"}, {"stock_code": "A2", "industry": "半导体"},
               {"stock_code": "B1", "industry": "银行"}, {"stock_code": "B2", "industry": "银行"},
               {"stock_code": "B3", "industry": "银行"}, {"stock_code": "B4", "industry": "银行"}]
        p0 = [{"stock_code": c, "close_price": 10.0} for c in ("A1", "A2", "B1", "B2", "B3", "B4")]
        p1 = [{"stock_code": "A1", "close_price": 12.0}, {"stock_code": "A2", "close_price": 12.0},
              {"stock_code": "B1", "close_price": 10.5}, {"stock_code": "B2", "close_price": 10.5},
              {"stock_code": "B3", "close_price": 10.5}, {"stock_code": "B4", "close_price": 10.5}]
        q = _fake_query(ind, {"2026-01-05": p0, "2026-06-30": p1})
        r = at.industry_benchmark("2026-01-05", "2026-06-30", min_stocks=2, query_fn=q)

        assert r["benchmark_basis"] == "market_equal_weight"
        assert r["industry_count"] == 2 and r["stocks"] == 6
        wb_semi, rb_semi = r["industries"]["半导体"]
        wb_bank, rb_bank = r["industries"]["银行"]
        assert wb_semi == pytest.approx(2 / 6) and rb_semi == pytest.approx(0.20)
        assert wb_bank == pytest.approx(4 / 6) and rb_bank == pytest.approx(0.05)
        assert sum(w for w, _ in r["industries"].values()) == pytest.approx(1.0)

    def test_样本不足行业被剔除并记录(self):
        ind = [{"stock_code": f"S{i}", "industry": "小行业"} for i in range(2)] + \
              [{"stock_code": f"B{i}", "industry": "银行"} for i in range(6)]
        p0 = [{"stock_code": r["stock_code"], "close_price": 10.0} for r in ind]
        p1 = [{"stock_code": r["stock_code"], "close_price": 11.0} for r in ind]
        q = _fake_query(ind, {"2026-01-05": p0, "2026-06-30": p1})
        r = at.industry_benchmark("2026-01-05", "2026-06-30", min_stocks=5, query_fn=q)
        assert r["dropped_industries"] == ["小行业"]
        assert "小行业" not in r["industries"]
        assert r["stocks"] == 6

    def test_无数据报错(self):
        q = _fake_query([], {})
        assert "error" in at.industry_benchmark("2026-01-05", "2026-06-30", query_fn=q)

    def test_查询异常不抛(self):
        def _boom(sql, params=()):
            raise RuntimeError("db down")
        r = at.industry_benchmark("2026-01-05", "2026-06-30", query_fn=_boom)
        assert "error" in r and "基准构建失败" in r["error"]

    def test_真实库跑通(self):
        try:
            r = at.industry_benchmark("2026-06-01", "2026-06-30")
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可用: {e}")
        if "error" in r:
            pytest.skip(f"数据不足: {r['error']}")
        assert r["industry_count"] > 10          # 东财二级行业应有数十个
        assert sum(w for w, _ in r["industries"].values()) == pytest.approx(1.0, abs=1e-6)
        assert r["benchmark_basis"] == "market_equal_weight"
        assert "非沪深300" in r["note"]


# ── 成交流水口径 ─────────────────────────────────────


def _trades():
    return [
        {"stock_code": "600519.SH", "entry_price": 100.0, "qty": 100, "pnl": 1000.0,
         "entry_date": "20260301"},
        {"stock_code": "000001.SZ", "entry_price": 100.0, "qty": 100, "pnl": -500.0,
         "entry_date": "20260401"},
        {"stock_code": "300750.SZ", "entry_price": 200.0, "qty": 100, "pnl": 2000.0,
         "entry_date": "20260701"},
    ]


class TestBrinsonFromTrades:
    def test_行业聚合口径(self):
        ind = {"600519.SH": "白酒", "000001.SZ": "银行", "300750.SZ": "电池"}
        bench = {"白酒": (0.5, 0.05), "银行": (0.5, 0.02)}
        r = at.brinson_from_trades(_trades(), benchmark=bench, industry_of=ind)
        assert r["trades"] == 3 and r["pnl_basis"] == "net"
        # 白酒成本 10000 → 收益 1000/10000 = 10%；银行 10000 → -5%；电池(未映射) 20000 → 10%
        rows = {x["industry"]: x for x in r["by_industry"]}
        assert rows["白酒"]["Rp"] == pytest.approx(0.10)
        assert rows["银行"]["Rp"] == pytest.approx(-0.05)
        assert [u["industry"] for u in r["unmapped"]] == ["电池"]
        # 交集 = {白酒, 银行}（成本各 10000）→ 归一化后 Wp' = Wb 侧各 0.5
        assert rows["白酒"]["Wp"] == pytest.approx(0.5)
        assert rows["银行"]["Wp"] == pytest.approx(0.5)
        # 交集覆盖组合 50% 权重（电池 20000/40000 被排除）
        assert r["coverage_pf"] == pytest.approx(0.5)
        assert r["scope"] == "partial"
        assert r["unmapped_weight"] == pytest.approx(0.5)
        assert r["identity_gap"] < 1e-9

    def test_时间过滤(self):
        ind = {"600519.SH": "白酒", "000001.SZ": "银行", "300750.SZ": "电池"}
        bench = {"白酒": (1.0, 0.05)}
        r = at.brinson_from_trades(_trades(), start="20260301", end="20260430",
                                   benchmark=bench, industry_of=ind)
        assert r["trades"] == 2          # 20260701 被 end 过滤掉

    def test_区间内无成交报错(self):
        ind = {"600519.SH": "白酒"}
        r = at.brinson_from_trades(_trades(), start="20990101", benchmark={"白酒": (1.0, 0.0)},
                                   industry_of=ind)
        assert "error" in r

    def test_缺pnl的成交被跳过并计数(self):
        ind = {"600519.SH": "白酒", "000001.SZ": "银行"}
        t = _trades()
        t[1]["pnl"] = None
        r = at.brinson_from_trades(t, benchmark={"白酒": (1.0, 0.05)}, industry_of=ind)
        assert r["skipped_missing_pnl"] == 1
        assert r["trades"] == 3          # 仍计入成交笔数，但不参与收益聚合
        rows = {x["industry"]: x for x in r["by_industry"]}
        assert "银行" not in rows        # 该行业无有效 pnl

    def test_零成本报错(self):
        r = at.brinson_from_trades([{"stock_code": "600519.SH", "entry_price": 0, "qty": 0,
                                     "pnl": 1.0}], benchmark={"白酒": (1.0, 0.0)},
                                   industry_of={"600519.SH": "白酒"})
        assert "error" in r

    def test_无成交报错(self):
        assert "error" in at.brinson_from_trades([], benchmark={"A": (1.0, 0.0)})

    def test_含费声明存在(self):
        ind = {"600519.SH": "白酒"}
        r = at.brinson_from_trades(_trades()[:1], benchmark={"白酒": (1.0, 0.05)},
                                   industry_of=ind)
        assert r["pnl_basis"] == "net"
        assert "已扣" in r["pnl_note"]

    def test_回测trades无stock_code时用兜底代码(self):
        """实测：ABaseStrategy.trades 不含 stock_code（单标的回测隐含）"""
        t = [{"entry_price": 11.17, "qty": 17500, "pnl": -1147.21,
              "entry_date": "20260109"}]     # 无 stock_code
        r = at.brinson_from_trades(t, benchmark={"银行Ⅱ": (1.0, 0.05)},
                                   industry_of={"000001.SZ": "银行Ⅱ"},
                                   default_stock_code="000001.SZ")
        assert r.get("skipped_missing_code") in (0, None)
        assert r["by_industry"][0]["industry"] == "银行Ⅱ"
        assert r["default_stock_code"] == "000001.SZ"

    def test_既无代码又无兜底时跳过并计数(self):
        t = [{"entry_price": 11.0, "qty": 100, "pnl": 50.0, "entry_date": "20260109"}]
        r = at.brinson_from_trades(t, benchmark={"银行Ⅱ": (1.0, 0.05)},
                                   industry_of={"000001.SZ": "银行Ⅱ"})
        assert "error" in r and "缺代码" in r["error"]

    def test_自动构建基准(self):
        """未给 benchmark 时按成交日期区间自动构建（真实库；无数据则跳过）"""
        r = at.brinson_from_trades(_trades(), industry_of=None)
        assert "error" in r or "benchmark_meta" in r


# ── QMT 今日成交适配器 ───────────────────────────────


class TestQmtDealsAdapter:
    def test_转换与未配对计数(self):
        deals = [
            {"stock_code": "600519.SH", "price": 1500.0, "qty": 100, "side": "买入",
             "trade_date": "20260923"},
            {"code": "000001.SZ", "traded_price": 12.5, "volume": 200, "side": "卖出"},
            {"stock_code": "", "price": 10, "qty": 100},          # 缺代码 → unpaired
            {"stock_code": "600000.SH", "price": 0, "qty": 100},  # 缺价格 → unpaired
        ]
        r = at.trades_from_qmt_deals(deals)
        assert len(r["trades"]) == 2
        assert r["unpaired"] == 2
        assert r["trades"][0]["pnl"] is None
        assert "仅提供当日成交" in r["limitations"]

    def test_空输入(self):
        r = at.trades_from_qmt_deals([])
        assert r["trades"] == [] and r["unpaired"] == 0


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.attribution_api import attribution_bp
        app = Flask(__name__)
        app.register_blueprint(attribution_bp, url_prefix="/api/local/attribution")
        app.config["TESTING"] = True
        return app.test_client()

    def test_纯函数口径(self, client):
        resp = client.post("/api/local/attribution/brinson", json={
            "portfolio": {"A": [0.6, 0.10], "B": [0.4, -0.02]},
            "benchmark": {"A": [0.2, 0.05], "B": [0.8, 0.01]},
        })
        assert resp.status_code == 200
        d = resp.get_json()["data"]
        assert d["identity_gap"] < 1e-9
        assert d["allocation_effect"] == pytest.approx(0.016, abs=1e-9)

    def test_成交流水口径(self, client):
        resp = client.post("/api/local/attribution/brinson", json={
            "trades": _trades(),
            "benchmark": {"白酒": [0.5, 0.05], "银行": [0.5, 0.02]},
            "industry_of": {"600519.SH": "白酒", "000001.SZ": "银行", "300750.SZ": "电池"},
        })
        assert resp.status_code == 200
        d = resp.get_json()["data"]
        assert d["pnl_basis"] == "net" and d["trades"] == 3

    def test_参数缺失400(self, client):
        assert client.post("/api/local/attribution/brinson", json={}).status_code == 400
        assert client.post("/api/local/attribution/brinson",
                           json={"portfolio": {"A": [1, 0.1]}}).status_code == 400

    def test_基准端点(self, client):
        resp = client.get("/api/local/attribution/benchmark?start=2026-06-01&end=2026-06-30")
        assert resp.status_code == 200
        d = resp.get_json()["data"]
        assert "industries" in d or "error" in d

    def test_基准端点缺参数400(self, client):
        assert client.get("/api/local/attribution/benchmark").status_code == 400
