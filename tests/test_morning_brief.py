"""盘前晨报测试（spec 54）

覆盖：
- `market_overview`：涨跌家数/中位涨幅/成交额手工对账；无上一交易日 → error
- `sector_strength`：行业等权涨幅、样本下限剔除、Top/Bottom
- `neutral_multifactor`：**行业中性化**（同行业内比较）、缺失因子权重归一化、coverage、
  行业样本不足退化全市场 z、动量/波动计算正确
- `build_brief`/`render_markdown`/`push_brief`（旧推送接口报告弃用）
- 真实库冒烟 + 耗时
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from client.services import morning_brief as mb

pytestmark = pytest.mark.unit


# ── 假数据 ───────────────────────────────────────────


def _fake_query(days: dict[str, dict[str, float]], industries: dict[str, str],
                names: dict[str, str] | None = None, roe: dict[str, float] | None = None):
    """days: {"20260923": {code: close}, ...}；按 SQL 形态分派"""
    ordered = sorted(days)
    rows_hist = [(d, code, px) for d in reversed(ordered)          # 倒序（模拟 ORDER BY DESC）
                 for code, px in days[d].items()]
    rows_hist.sort(key=lambda r: r[0], reverse=True)

    def _q(sql: str, params: tuple = ()):
        norm = " ".join(sql.split())
        # 注意：必须先判 `<=`（`<=` 字符串里含 `<`，顺序错了会误走上一交易日分支）
        if "MAX(trade_date)" in norm and "trade_date <=" in norm:
            cands = [d for d in ordered if d <= str(params[0])]
            return [{"d": cands[-1] if cands else None}]
        if "MAX(trade_date)" in norm and "trade_date <" in norm:
            cands = [d for d in ordered if d < str(params[0])]
            return [{"d": cands[-1] if cands else None}]
        if "MAX(trade_date)" in norm:
            return [{"d": ordered[-1] if ordered else None}]
        if "FROM trade_stock " in norm and "industry" in norm and "IN (" not in norm:
            return [{"stock_code": c, "industry": i} for c, i in industries.items()]
        if "FROM trade_stock " in norm and "stock_name" in norm:
            codes = list(params)
            return [{"stock_code": c, "stock_name": (names or {}).get(c, "")} for c in codes]
        if "MAX(report_date)" in norm:                            # 最新 ROE 子查询
            return [{"stock_code": c, "roe": v} for c, v in (roe or {}).items()]
        if "DISTINCT trade_date" in norm:                          # 近 N 个交易日窗口
            lim = int(params[1]) if len(params) > 1 else 21
            cands = [d for d in ordered if d <= str(params[0])][-lim:]
            return [{"trade_date": d} for d in reversed(cands)]
        if "trade_date = %s" in norm:
            day = str(params[0])
            fields = days.get(day, {})
            if "turnover_rate" in norm:
                return [{"stock_code": c, "turnover_rate": 3.0} for c in fields]
            if "amount" in norm:
                return [{"stock_code": c, "amount": 1e8} for c in fields]      # 每只 1 亿
            return [{"stock_code": c, "close_price": px} for c, px in fields.items()]
        if "trade_date >= %s" in norm:                             # 区间内全部行情
            lo, hi = str(params[0]), str(params[1])
            return [{"stock_code": c, "trade_date": d, "close_price": px}
                    for d, c, px in rows_hist if lo <= d <= hi]
        return []

    return _q


def _two_days(codes_px: dict[str, tuple[float, float]]):
    """{code: (前收, 当日收)} → days dict"""
    return {"20260922": {c: v[0] for c, v in codes_px.items()},
            "20260923": {c: v[1] for c, v in codes_px.items()}}


# ── 市场概览 ─────────────────────────────────────────


class TestMarketOverview:
    def test_涨跌家数与中位涨幅(self):
        px = {"A": (10.0, 11.0),      # +10%
              "B": (10.0, 9.0),       # -10%
              "C": (10.0, 10.0),      # 0%
              "D": (10.0, 12.0)}      # +20%
        q = _fake_query(_two_days(px), {c: "行业X" for c in px})
        r = mb.market_overview(query_fn=q)
        assert r["date"] == "20260923" and r["prev_date"] == "20260922"
        assert (r["advancers"], r["decliners"], r["flat"]) == (2, 1, 1)
        # 排序 [-10, 0, 10, 20] → 中位 = (0 + 10) / 2 = 5.0
        assert r["median_change_pct"] == pytest.approx(5.0)
        assert r["up_ratio"] == pytest.approx(0.5)
        assert r["total_amount_yi"] == pytest.approx(4.0)          # 4 只 × 1 亿
        assert r["uncovered"] == 0

    def test_偶数样本中位涨幅(self):
        px = {f"S{i}": (10.0, 11.0) for i in range(4)}             # 4 只 +10%
        px.update({f"T{i}": (10.0, 9.0) for i in range(2)})        # 2 只 -10%
        q = _fake_query(_two_days(px), {c: "X" for c in px})
        r = mb.market_overview(query_fn=q)
        # 排序 [-10,-10,10,10,10,10] → 中位 = 10.0（众数为涨）
        assert r["median_change_pct"] == pytest.approx(10.0)

    def test_无前收不计入(self):
        px = {"A": (10.0, 11.0)}
        days = _two_days(px)
        days["20260923"]["NEW"] = 5.0                              # 新股，22 日无收盘
        q = _fake_query(days, {"A": "X"})
        r = mb.market_overview(query_fn=q)
        assert r["total"] == 1 and r["uncovered"] == 1

    def test_两日收盘完全相同触发数据告警(self):
        """实测：9/22 与 9/23 有 5951/6869 只收盘完全相同 —— 必须显式提示而非静默输出"""
        px = {f"S{i}": (10.0, 10.0) for i in range(8)}      # 100% 相同
        r = mb.market_overview(query_fn=_fake_query(_two_days(px), {c: "X" for c in px}))
        assert r["suspicious"] is True
        assert r["flat_ratio"] == 1.0
        assert "完全相同" in r["data_warning"]
        assert "trade_stock_daily" in r["data_warning"]

    def test_正常行情不误报数据告警(self):
        px = {f"S{i}": (10.0, 11.0) for i in range(8)}
        r = mb.market_overview(query_fn=_fake_query(_two_days(px), {c: "X" for c in px}))
        assert r["suspicious"] is False and r["data_warning"] is None

    def test_无上一交易日报错(self):
        q = _fake_query({"20260923": {"A": 10.0}}, {"A": "X"})
        assert "error" in mb.market_overview(query_fn=q)


# ── 板块强度 ─────────────────────────────────────────


class TestSectorStrength:
    def test_行业等权涨幅与排序(self):
        px = {f"S{i}": (10.0, 11.0) for i in range(5)}             # 半导体 +10%
        px.update({f"B{i}": (10.0, 9.5) for i in range(5)})        # 银行 -5%
        ind = {**{f"S{i}": "半导体" for i in range(5)},
               **{f"B{i}": "银行" for i in range(5)}}
        r = mb.sector_strength(query_fn=_fake_query(_two_days(px), ind))
        assert r["count"] == 2
        assert r["top"][0]["industry"] == "半导体"
        assert r["top"][0]["change_pct"] == pytest.approx(10.0)
        assert r["bottom"][0]["industry"] == "银行"
        assert r["bottom"][0]["change_pct"] == pytest.approx(-5.0)
        assert r["top"][0]["up_ratio"] == 1.0

    def test_样本不足行业被剔除(self):
        px = {f"S{i}": (10.0, 11.0) for i in range(5)}
        px.update({"T1": (10.0, 20.0), "T2": (10.0, 20.0)})        # 小行业 2 只
        ind = {**{f"S{i}": "半导体" for i in range(5)},
               "T1": "小行业", "T2": "小行业"}
        r = mb.sector_strength(query_fn=_fake_query(_two_days(px), ind))
        assert r["dropped"] == ["小行业"]
        assert [x["industry"] for x in r["industries"]] == ["半导体"]

    def test_top与bottom不重叠(self):
        px = {}
        ind = {}
        for k, chg in (("甲", 1.10), ("乙", 1.05), ("丙", 0.98), ("丁", 0.95)):
            for i in range(5):
                px[f"{k}{i}"] = (10.0, 10.0 * chg)
                ind[f"{k}{i}"] = k
        r = mb.sector_strength(top_n=2, query_fn=_fake_query(_two_days(px), ind))
        top = {x["industry"] for x in r["top"]}
        bottom = {x["industry"] for x in r["bottom"]}
        assert top == {"甲", "乙"} and bottom == {"丙", "丁"}


# ── 行业中性化多因子 ─────────────────────────────────


def _factor_days(n_per_ind: int = 6):
    """两个行业，各 n 只；A 行业整体强、B 行业整体弱，但每个行业内有强有弱"""
    days, ind, roe = {}, {}, {}
    for k, base_ret in (("A", 0.20), ("B", 0.02)):
        for i in range(n_per_ind):
            code = f"{k}{i}"
            mult = 1 + base_ret + i * 0.01                     # 行业内递增
            days[code] = mult
            ind[code] = k
            roe[code] = 5.0 + i
    hist = {}
    for code, mult in days.items():
        # 21 个交易日：前一日 10.0，最新 = 10*mult
        hist[code] = [(f"2026{(8 + d // 28):02d}{(d % 28) + 1:02d}", 10.0) for d in range(20)]
        hist[code].append(("20260923", 10.0 * mult))
    return hist, ind, roe


def _factor_query(hist, ind, roe):
    def _q(sql: str, params: tuple = ()):
        norm = " ".join(sql.split())
        if "MAX(trade_date)" in norm:
            return [{"d": "20260923"}]
        if "FROM trade_stock " in norm and "industry" in norm and "IN (" not in norm:
            return [{"stock_code": c, "industry": i} for c, i in ind.items()]
        if "FROM trade_stock " in norm and "stock_name" in norm:
            return [{"stock_code": c, "stock_name": c} for c in params]
        if "MAX(report_date)" in norm:
            return [{"stock_code": c, "roe": v} for c, v in roe.items()]
        if "DISTINCT trade_date" in norm:
            lim = int(params[1]) if len(params) > 1 else 21
            dates = sorted({d for pts in hist.values() for d, _ in pts}, reverse=True)[:lim]
            return [{"trade_date": d} for d in dates]
        if "trade_date >= %s" in norm:
            lo, hi = str(params[0]), str(params[1])
            return [{"stock_code": c, "trade_date": d, "close_price": px}
                    for c, pts in hist.items() for d, px in pts if lo <= d <= hi]
        if "trade_date = %s" in norm and "turnover_rate" in norm:
            return [{"stock_code": c, "turnover_rate": 3.0} for c in hist]
        if "trade_date = %s" in norm:
            return [{"stock_code": c, "close_price": v[-1][1]} for c, v in hist.items()]
        if "ORDER BY trade_date DESC" in norm:
            out = []
            for c, pts in hist.items():
                for d, px in pts:
                    out.append({"stock_code": c, "trade_date": d, "close_price": px})
            return out
        return []
    return _q


class TestNeutralMultifactor:
    def test_行业中性化生效(self):
        """A 行业整体更强，但关注池必须**两个行业都有**（否则就是选行业不是选股）"""
        hist, ind, roe = _factor_days()
        r = mb.neutral_multifactor(top_n=4, industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe))
        assert r["universe"] == 12
        inds = {p["industry"] for p in r["picks"]}
        assert inds == {"A", "B"}, "行业中性化后不应只出现强行业"

    def test_行业内zscore而非全市场(self):
        """同一行业内最高分者应排在其行业内的第一名（z 基于行业样本）"""
        hist, ind, roe = _factor_days()
        r = mb.neutral_multifactor(top_n=2, industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe))
        # A 行业内部：A5 动量和 ROE 都最高 → 必进前二
        assert any(p["stock_code"] == "A5" for p in r["picks"])

    def test_动量计算正确(self):
        hist, ind, roe = _factor_days(n_per_ind=5)
        r = mb.neutral_multifactor(top_n=100, industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe))
        row = next(p for p in r["picks"] if p["stock_code"] == "A4")
        # A4: mult = 1+0.20+4*0.01 = 1.24 → 动量 (12.4/10 - 1)*100 = 24.0
        assert row["momentum_pct"] == pytest.approx(24.0, abs=0.01)

    def test_缺失因子权重归一化与覆盖率(self):
        hist, ind, roe = _factor_days()
        roe_partial = {c: v for c, v in roe.items() if c.startswith("A")}   # 只有 A 行业有 ROE
        r = mb.neutral_multifactor(industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe_partial))
        assert r["coverage"]["roe"] == pytest.approx(0.5, abs=0.01)
        # 缺 ROE 的 B 行业股票仍被打分（用其余因子）
        assert any(p["industry"] == "B" for p in r["picks"]) or r["picks_total"] == 12

    def test_行业样本不足退化全市场z(self):
        hist, ind, roe = _factor_days(n_per_ind=6)
        # 再造一个只有 2 只的小行业 → 该行业用全市场 z，不应因样本少而报错/丢分
        for i in range(2):
            code = f"C{i}"
            hist[code] = [(f"2026{(8 + d // 28):02d}{(d % 28) + 1:02d}", 10.0) for d in range(20)]
            hist[code].append(("20260923", 10.0 * (1.5 + i * 0.1)))
            ind[code] = "C"
            roe[code] = 9.0
        r = mb.neutral_multifactor(top_n=100, industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe))
        assert r["universe"] == 14
        assert any(p["stock_code"] in ("C0", "C1") for p in r["picks"])

    def test_历史不足报错(self):
        hist = {"A0": [("20260923", 10.0)]}          # 只有 1 根
        r = mb.neutral_multifactor(industry_of={"A0": "A"},
                                   query_fn=_factor_query(hist, {"A0": "A"}, {}))
        assert "error" in r

    def test_声明字段存在(self):
        hist, ind, roe = _factor_days()
        r = mb.neutral_multifactor(industry_of=ind,
                                   query_fn=_factor_query(hist, ind, roe))
        assert "关注池" in r["disclaimer"] and "不含估值因子" in r["disclaimer"]
        assert "行业中性化" in r["note"]


# ── 汇总 / 渲染 / 推送 ───────────────────────────────


class TestBrief:
    def test_build与渲染(self, monkeypatch):
        px = {f"S{i}": (10.0, 11.0 if i < 4 else 9.0) for i in range(6)}
        ind = {f"S{i}": "半导体" for i in range(6)}
        q = _fake_query(_two_days(px), ind, roe={c: 10.0 for c in px})
        b = mb.build_brief(query_fn=q, include_context=False)
        assert b["date"] == "20260923"
        assert b["overview"]["advancers"] == 4
        assert b["sectors"]["count"] == 1
        # 只有 2 天历史 → 多因子算不出（晨报不因此失败，如实带 error）
        assert "error" in b["picks"] or b["picks"]["universe"] >= 1
        md = mb.render_markdown(b)
        assert "盘前晨报" in md and "成交额" in md
        assert "不含估值因子" in md

    def test_渲染完整晨报(self):
        """21 天历史下渲染应含关注池与因子覆盖"""
        hist, ind, roe = _factor_days(n_per_ind=6)
        # 用同一份假数据同时满足 overview/sectors/多因子
        day_close = {c: pts[-1][1] for c, pts in hist.items()}
        prev_close = {c: pts[0][1] for c, pts in hist.items()}
        days = _two_days({c: (prev_close[c], day_close[c]) for c in hist})

        def _q(sql: str, params: tuple = ()):
            norm = " ".join(sql.split())
            if "DISTINCT trade_date" in norm:
                dates = sorted({d for pts in hist.values() for d, _ in pts}, reverse=True)[:21]
                return [{"trade_date": d} for d in dates]
            if "trade_date >= %s" in norm:
                lo, hi = str(params[0]), str(params[1])
                return [{"stock_code": c, "trade_date": d, "close_price": px}
                        for c, pts in hist.items() for d, px in pts if lo <= d <= hi]
            if "MAX(report_date)" in norm:
                return [{"stock_code": c, "roe": v} for c, v in roe.items()]
            if "FROM trade_stock " in norm and "industry" in norm and "IN (" not in norm:
                return [{"stock_code": c, "industry": i} for c, i in ind.items()]
            if "FROM trade_stock " in norm and "stock_name" in norm:
                return [{"stock_code": c, "stock_name": c} for c in params]
            return _fake_query(days, ind, roe=roe)(sql, params)

        b = mb.build_brief(query_fn=_q, include_context=False)
        assert "error" not in b.get("picks", {}), b.get("picks")
        assert b["picks"]["picks"]
        md = mb.render_markdown(b)
        assert "多因子关注池" in md
        assert "因子覆盖" in md

    def test_渲染错误态(self):
        assert "生成失败" in mb.render_markdown({"error": "无数据"})

    def test_retired_push_never_builds_or_delivers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mb, "build_brief", lambda *args: pytest.fail("弃用入口不应生成晨报"))
        for result in (mb.push_brief(date="20260923"), mb.push_brief({"date": "20260923"})):
            assert result == {"pushed": 0, "date": "20260923", "reason": "飞书功能已弃用"}


class TestRecentTradeDates:
    def test_倒序与limit下发(self):
        seen: list = []

        def _q(sql, params=()):
            seen.append((" ".join(sql.split()), params))
            return [{"trade_date": "2026-09-23"}, {"trade_date": "2026-09-22"}]

        days = mb.recent_trade_dates(limit=7, query_fn=_q)
        assert days == ["2026-09-23", "2026-09-22"]
        assert seen[0][1] == (7,)
        assert "DISTINCT trade_date" in seen[0][0]

    def test_空库与异常返回空列表(self):
        assert mb.recent_trade_dates(query_fn=lambda *a, **k: []) == []

        def _boom(*a, **k):
            raise RuntimeError("db down")
        assert mb.recent_trade_dates(query_fn=_boom) == []


# ── 真实库 ───────────────────────────────────────────


class TestRealEnv:
    def test_真实晨报全链路(self):
        import time
        t0 = time.monotonic()
        try:
            b = mb.build_brief(include_context=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可用: {e}")
        if "error" in b:
            pytest.skip(f"数据不足: {b['error']}")
        el = time.monotonic() - t0
        assert b["overview"]["total"] > 1000
        assert b["sectors"]["count"] > 50
        assert b["picks"]["universe"] > 1000
        assert el < 15, f"晨报耗时过长 {el:.1f}s"

    def test_真实覆盖率与关注池(self):
        try:
            p = mb.neutral_multifactor(top_n=10)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可用: {e}")
        if "error" in p:
            pytest.skip(f"数据不足: {p['error']}")
        assert len(p["picks"]) == 10
        # 关注池必须跨多个行业（行业中性化的直接体现）
        assert len({x["industry"] for x in p["picks"]}) >= 3
        assert 0 < p["coverage"]["momentum"] <= 1


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.brief_api import brief_bp
        app = Flask(__name__)
        app.register_blueprint(brief_bp, url_prefix="/api/local/brief")
        app.config["TESTING"] = True
        return app.test_client()

    def test_today端点(self, client, monkeypatch):
        monkeypatch.setattr(mb, "build_brief", lambda *a, **k: {"date": "20260923",
                                                               "overview": {}, "error": None})
        resp = client.get("/api/local/brief/today")
        assert resp.status_code == 200
        assert resp.get_json()["data"]["date"] == "20260923"

    def test_push端点已弃用(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services import report_brief
        monkeypatch.setattr(report_brief, "build_report_brief", lambda **kwargs: pytest.fail("不应发布晨报"))
        response = client.post("/api/local/brief/push")
        assert response.status_code == 410 and response.get_json()["msg"] == "飞书功能已弃用"

    def test_dates端点(self, client, monkeypatch):
        monkeypatch.setattr(mb, "recent_trade_dates", lambda *a, **k: ["2026-09-23"])
        resp = client.get("/api/local/brief/dates?limit=5")
        assert resp.status_code == 200
        assert resp.get_json()["data"]["dates"] == ["2026-09-23"]

    def test_蓝图已在create_app注册(self):
        """回归（同 test_plan_review）：新端点必须真的挂在 create_app 上，否则页面 404"""
        from client.app.server import create_app

        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/api/local/brief/today", "/api/local/brief/dates"):
            assert path in rules, f"{path} 未在 create_app 中注册"
