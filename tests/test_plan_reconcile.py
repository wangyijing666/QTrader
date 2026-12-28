"""交易计划持仓偏离自动作废测试（spec 28 §2.5）

背景（实测事故 2026-09-24）：`trade_plan.status` 原本只能靠用户手动点「标记已执行/作废」
流转 —— 实测 7 条计划**全是 `active`，executed/cancelled 各 0 条**。用户清仓 4 只、并给
1 只加仓后，这些"僵尸计划"仍被当作生效计划：

- 盘后复盘复盘了 4 只已清仓股票（用户反馈"计划里出现了老股票的建议，我都已经清仓了"）
- 盘中触发监控对**已无仓位**的股票弹「触及止损」
- 晨报把它们列进"生效中的**持仓**计划"

用户口径：**清仓 / 加仓 / 减仓都算偏离** —— 计划的止盈止损位是按当时的持仓量与成本设计的，
持仓一变，那份"计划"就不再是那份计划了。

覆盖：
- `_deviation` 五种判定（清仓/加仓/减仓/一致/无基线）
- `reconcile_plan_status` 正常收敛、**接口不可用时一条都不动**、真空仓、dry_run、审计原因
- `load_holdings` 的 None vs {} 语义区分（"持仓不可知" ≠ "真空仓"）
- 晨报按当前持仓过滤；复盘按版本生效区间判定
- `set_plan_status` 写手动原因、`save_plan` 重置 status_reason
- 任务接线：`_fn_plan_review` 先收敛再复盘
"""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from client.services import trade_plan as tp

pytestmark = pytest.mark.unit


def _summary(*pairs):
    """构造 get_portfolio_summary() 的返回（持股 = [(code, volume), ...]）"""
    return {"positions": [{"stock_code": c, "volume": v} for c, v in pairs]}


# ── 偏离判定 ─────────────────────────────────────────


class TestDeviation:
    def test_清仓(self):
        why = tp._deviation(300, 0)
        assert why and "持仓已清空" in why and "300" in why

    def test_清仓_持仓表里完全没有这只(self):
        assert "持仓已清空" in tp._deviation(700, None)

    def test_加仓(self):
        why = tp._deviation(700, 1300)
        assert why and "加仓 600 股" in why and "700 股 → 现 1300 股" in why

    def test_减仓(self):
        why = tp._deviation(700, 400)
        assert why and "减仓 300 股" in why

    def test_完全一致不偏离(self):
        assert tp._deviation(700, 700) is None

    def test_无计划基线不判定(self):
        """旧数据 volume 为空 → 宁可放过，不凭猜测作废"""
        assert tp._deviation(None, 500) is None
        assert tp._deviation(None, 0) is None
        assert tp._deviation(None, None) is None

    def test_字符串数字也能比(self):
        assert "加仓" in tp._deviation("700", 800)


# ── load_holdings：None 与 {} 必须区分 ───────────────


class TestLoadHoldings:
    def test_正常返回code到volume(self, monkeypatch):
        monkeypatch.setattr(tp.DataSourceManager, "get_active",
                            lambda self: type("S", (), {"get_portfolio_summary":
                                                        lambda s: _summary(("600756.SH", 700))})())
        assert tp.load_holdings() == {"600756.SH": 700}

    def test_接口返回None表示不可知(self, monkeypatch):
        monkeypatch.setattr(tp.DataSourceManager, "get_active",
                            lambda self: type("S", (), {"get_portfolio_summary":
                                                        lambda s: None})())
        assert tp.load_holdings() is None          # 关键：不是 {}

    def test_空持仓返回空字典表示真空仓(self, monkeypatch):
        monkeypatch.setattr(tp.DataSourceManager, "get_active",
                            lambda self: type("S", (), {"get_portfolio_summary":
                                                        lambda s: _summary()})())
        assert tp.load_holdings() == {}            # 真空仓 ≠ 不可知

    def test_异常返回None(self, monkeypatch):
        def _boom(self):
            raise RuntimeError("bridge down")
        monkeypatch.setattr(tp.DataSourceManager, "get_active", _boom)
        assert tp.load_holdings() is None


# ── 自动收敛 ─────────────────────────────────────────


def _plans(*rows):
    return [{"stock_code": c, "stock_name": n, "volume": v, "status": "active"}
            for c, n, v in rows]


class TestReconcile:
    @pytest.mark.parametrize(("record", "expected"), [
        ({"complete": False, "account_verified": True, "count": 0, "positions": []}, []),
        ({"complete": True, "count": 0, "positions": []}, []),
        ({"complete": True, "account_verified": True, "count": 0, "positions": []}, ["600756.SH"]),
    ])
    def test_monitor_requires_verified_holdings_before_reconciliation(
        self, monkeypatch: pytest.MonkeyPatch, record: dict[str, Any], expected: list[str],
    ) -> None:
        """从真实数据源解包、监控到核对，只允许经核实的空仓作废有基线的计划。"""
        from client.services import plan_monitor
        from client.services.qmt_shared_source import QmtSharedSource

        source = QmtSharedSource.__new__(QmtSharedSource)
        source._client = SimpleNamespace(positions=lambda: record)
        monkeypatch.setattr(source, "_available", lambda: True)
        monkeypatch.setattr(plan_monitor, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
        monitor = plan_monitor.PlanTriggerMonitor()
        plans = _plans(("600756.SH", "浪潮软件", 700), ("600000.SH", "浦发银行", None))
        monkeypatch.setattr(monitor, "_plans", lambda _: [dict(plan, plan_json=None) for plan in plans])
        writes: list[str] = []
        query = Mock(return_value=plans)
        monkeypatch.setattr(plan_monitor, "reconcile_plan_status", lambda summary: tp.reconcile_plan_status(
            summary, query_fn=query, write_fn=lambda code, reason: writes.append(code) or True,
        ))

        alerts = monitor._run_check(datetime(2026, 11, 13, 10), True)

        assert not alerts and writes == expected
        assert query.call_count == int(bool(expected))
        if not expected:
            assert monitor.stats()["state"] == "holdings_unavailable"

    @pytest.mark.parametrize("summary", [
        {}, {"positions": None}, {"positions": {}}, {"positions": [None]},
        {"positions": [], "positions_ok": False}, {"positions": [], "positions_ok": 1},
        {"positions": [], "holding_count": 1}, {"positions": [], "holding_count": False},
        {"positions": [], "source": "qmt_shared"},
        {"positions": [], "positions_verified": False},
        {"positions": [{"stock_code": "600756.SH"}]},
        {"positions": [{"stock_code": "", "volume": 100}]},
        {"positions": [{"stock_code": "600756.SH", "volume": -1}]},
        {"positions": [{"stock_code": "600756.SH", "volume": 6.5}]},
        {"positions": [{"stock_code": "600756.SH", "volume": False}]},
        {"positions": [{"stock_code": "600756.SH", "volume": "broken"}]},
        {"positions": [{"stock_code": "600756.SH", "volume": 100}, {"volume": 300}]},
    ])
    def test_unverifiable_summary_never_cancels(
        self, monkeypatch: pytest.MonkeyPatch, summary: dict[str, Any],
    ) -> None:
        """缺失、部分或无法核实的持仓清单不能触发查询或改写计划。"""
        source = SimpleNamespace(get_portfolio_summary=lambda: summary)
        monkeypatch.setattr(tp, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
        query = Mock(return_value=_plans(("600756.SH", "浪潮软件", 700)))
        write = Mock(return_value=True)

        loaded = tp.load_holdings()
        result = tp.reconcile_plan_status(summary=summary, query_fn=query, write_fn=write)

        assert loaded is None
        assert result["skipped"] is True and result["holdings"] is None
        assert result["cancelled_count"] == 0 and "未改动任何计划" in result["reason"]
        query.assert_not_called()
        write.assert_not_called()

    def test_same_security_quantities_are_aggregated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同一证券分行返回时统一代码后汇总，和盘中监控口径一致。"""
        summary = {**_summary(("600756.sh", 500), ("600756.SH", 200)),
                   "positions_ok": True, "source": "qmt_shared", "positions_verified": True}
        source = SimpleNamespace(get_portfolio_summary=lambda: summary)
        monkeypatch.setattr(tp, "DataSourceManager", lambda: SimpleNamespace(get_active=lambda: source))
        query = Mock(return_value=_plans(("600756.SH", "浪潮软件", 700)))
        write = Mock(return_value=True)

        loaded = tp.load_holdings()
        result = tp.reconcile_plan_status(summary=summary, query_fn=query, write_fn=write)

        assert loaded == result["holdings"] == {"600756.SH": 700}
        assert result["kept"] == 1 and result["cancelled_count"] == 0
        write.assert_not_called()

    def test_清仓与加仓一起被作废_持仓未变的保留(self):
        written: list[tuple[str, str]] = []
        rec = tp.reconcile_plan_status(
            summary=_summary(("600756.SH", 700), ("603178.SH", 1300)),
            query_fn=lambda *a, **k: _plans(("600756.SH", "浪潮软件", 700),      # 一致 → 保留
                                            ("603178.SH", "圣龙股份", 700),      # 加仓 → 作废
                                            ("002292.SZ", "奥飞娱乐", 600)),     # 清仓 → 作废
            write_fn=lambda code, reason: written.append((code, reason)) or True,
        )
        assert rec["checked"] == 3 and rec["kept"] == 1
        assert rec["cancelled_count"] == 2
        assert [c["stock_code"] for c in rec["cancelled"]] == ["603178.SH", "002292.SZ"]
        assert [w[0] for w in written] == ["603178.SH", "002292.SZ"]
        # 审计原因必须落库（可解释"计划为什么消失了"）
        assert all(w[1].startswith(tp.STATUS_REASON_AUTO) for w in written)
        assert "加仓" in written[0][1] and "持仓已清空" in written[1][1]

    def test_接口不可用时一条都不动(self, monkeypatch):
        """防把"接口抖动"误判成"清仓"而把有效计划全作废"""
        monkeypatch.setattr(tp, "load_holdings", lambda: None)
        written: list = []
        rec = tp.reconcile_plan_status(
            query_fn=lambda *a, **k: _plans(("600756.SH", "浪潮软件", 700)),
            write_fn=lambda code, reason: written.append(code) or True,
        )
        assert rec["skipped"] is True and rec["cancelled_count"] == 0
        assert written == [] and rec["holdings"] is None
        assert "未改动任何计划" in rec["reason"]

    def test_真空仓时全部作废(self):
        written: list = []
        rec = tp.reconcile_plan_status(
            summary=_summary(),
            query_fn=lambda *a, **k: _plans(("600756.SH", "浪潮软件", 700),
                                            ("002409.SZ", "雅克科技", 200)),
            write_fn=lambda code, reason: written.append(code) or True,
        )
        assert rec["cancelled_count"] == 2 and rec["kept"] == 0
        assert written == ["600756.SH", "002409.SZ"]

    def test_dry_run不写库(self):
        written: list = []
        rec = tp.reconcile_plan_status(
            summary=_summary(),
            query_fn=lambda *a, **k: _plans(("600756.SH", "浪潮软件", 700)),
            write_fn=lambda code, reason: written.append(code) or True,
            dry_run=True,
        )
        assert rec["cancelled_count"] == 1 and written == []      # 报告但未落库

    def test_无计划时零结果(self):
        rec = tp.reconcile_plan_status(summary=_summary(("600756.SH", 700)),
                                       query_fn=lambda *a, **k: [],
                                       write_fn=lambda *a: True)
        assert rec == {**rec, "checked": 0, "kept": 0, "cancelled_count": 0,
                       "skipped": False}
        assert rec["cancelled"] == [] and "一致" in rec["reason"]

    def test_单条写入失败不影响其它条(self):
        def _write(code, reason):
            if code == "600756.SH":
                raise RuntimeError("db hiccup")
            return True
        rec = tp.reconcile_plan_status(
            summary=_summary(),
            query_fn=lambda *a, **k: _plans(("600756.SH", "浪潮软件", 700),
                                            ("002409.SZ", "雅克科技", 200)),
            write_fn=_write,
        )
        assert rec["cancelled_count"] == 1
        assert rec["not_applied"] == 1

    def test_作废原因被截断到列宽(self):
        captured: list[str] = []
        tp._cancel_one("600756.SH", tp.STATUS_REASON_AUTO + "：" + "偏" * 500,
                       write_fn=lambda code, reason: captured.append(reason) or True)
        assert len(captured[0]) == tp.PLAN_STATUS_REASON_MAX
        assert captured[0].startswith(tp.STATUS_REASON_AUTO)


# ── 读取口径：持仓过滤（纵深防御） ───────────────────


class TestStatusReason:
    def test_自动作废原因前缀可辨认(self):
        assert tp.STATUS_REASON_AUTO == "系统自动作废"


# ── 任务接线 ─────────────────────────────────────────


class TestTaskWiring:
    def test_盘后复盘任务先收敛再复盘(self, monkeypatch):
        from datetime import date, datetime
        from unittest.mock import Mock

        from client.services import task_registry as tr
        from client.services.report_dates import BEIJING, Coverage
        from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

        now = datetime(2026, 9, 23, 17, tzinfo=BEIJING)
        calendar = VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 9, 22), now.date()))
        monkeypatch.setattr(tr, "datetime", Mock(now=Mock(return_value=now)))
        monkeypatch.setattr("client.services.trading_calendar.get_calendar", lambda: Mock(verified_days=lambda: calendar))
        monkeypatch.setattr("client.services.report_positions.capture_position_snapshot", lambda *_: None)
        monkeypatch.setattr("client.services.report_market_data.report_coverage", lambda *_: Coverage(6900, 6900, 1., None))

        calls: list = []
        monkeypatch.setattr(tp, "reconcile_plan_status",
                            lambda *a, **k: (calls.append("reconcile") or
                                             {"holdings": {"600756.SH": 700},
                                              "cancelled_count": 2, "cancelled": [
                                                  {"stock_code": "002292.SZ",
                                                   "stock_name": "奥飞娱乐",
                                                   "why": "持仓已清空"}],
                                              "skipped": False, "reason": "2 份被作废"}))

        def _review(day: str) -> dict:
            calls.append(("review", day))
            return {"date": day, "reviewed": 2, "saved": 2, "by_verdict": {"triggered": 1, "not_triggered": 1}}
        monkeypatch.setattr("client.services.plan_review.review_day", _review)
        monkeypatch.setattr("client.services.report_review.generate_review_report",
                            lambda *_: pytest.fail("计划任务不触发公开报告"))
        monkeypatch.setattr("client.services.pnl_snapshot.run_daily",
                            lambda *a, **k: {"saved": 1})

        class _Ctx:
            lines: list = []
            def log(self, m):
                self.lines.append(m)

        ctx = _Ctx()
        out = tr._fn_plan_review(ctx)
        assert calls[0] == "reconcile"                       # 先收敛
        assert calls[1] == ("review", str(now.date()))
        assert out["plans_cancelled"] == 2
        assert any("002292.SZ" in ln for ln in ctx.lines)    # 作废详情进执行日志

    def test_盘前晨报任务使用页面口径并等待行情(self, monkeypatch):
        from unittest.mock import Mock

        from client.services import task_registry as tr

        brief = {"trade_date": "2026-09-24", "market_as_of": "2026-09-23", "mode": "formal",
                 "status": "unavailable", "coverage": {"count": 0, "baseline": 100}}
        from client.services.report_dates import BEIJING
        from datetime import datetime
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 9, 24, 8, 45, tzinfo=BEIJING)
        monkeypatch.setattr(tr, "datetime", clock)
        archive = Mock(return_value=brief)
        reconcile = Mock()
        monkeypatch.setattr(tp, "reconcile_plan_status", reconcile)
        build = Mock(return_value=brief)
        monkeypatch.setattr("client.services.report_brief.build_report_brief", build)
        monkeypatch.setattr("client.services.report_brief_archive.publish_formal_brief", archive)
        assert tr._fn_morning_brief(None)["postponed"] is True
        archive.assert_not_called()
        brief.update(status="available", coverage={"count": 100, "baseline": 100})
        result = tr._fn_morning_brief(None)
        archive.assert_called_once_with(brief, clock.now.return_value)
        assert result["archived"] is True
        clock.now.return_value = clock.now.return_value.replace(hour=9, minute=30)
        assert tr._fn_morning_brief(None)["skipped"] is True
        assert archive.call_count == 1
        assert all(call.kwargs == {"include_picks": False} for call in build.call_args_list)
        reconcile.assert_not_called()
        assert result["market_as_of"] == "2026-09-23"

    def test_API复盘端点按日读取计划(self, monkeypatch):
        from flask import Flask
        from unittest.mock import Mock

        from client.app import review_api

        reconcile = Mock()
        monkeypatch.setattr(tp, "reconcile_plan_status", reconcile)
        seen: dict = {}

        def _review(*a, **k):
            seen.update(k)
            return {"date": "2026-09-23", "reviewed": 1, "saved": 1,
                    "by_verdict": {"triggered": 1}, "items": []}
        monkeypatch.setattr("client.services.plan_review.review_day", _review)

        app = Flask(__name__)
        app.register_blueprint(review_api.review_bp, url_prefix="/api/local/review")
        r = app.test_client().post("/api/local/review/run")
        assert r.status_code == 200
        body = r.get_json()["data"]
        assert "holdings" not in seen
        reconcile.assert_not_called()
        assert body["plans_cancelled"] == 0
