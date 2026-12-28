"""数据补充告警测试（spec 46）

覆盖：
- `_expected_date_for`：按各任务调度时刻推导应采集日（未到点回退、交易日回溯、周一任务、节假日跳过）
- `detect_data_gaps`：日K 缺口 / 任务缺口 / 周末不误报 / 从未采集不告警 / 已补齐不告警 / 回看窗口截断
- 健壮性：DB 异常 → has_gap=False + error，不抛异常；`startup_gap_report` 永不抛
- `emit_gap_report`：缺口写 WARNING + 启动窗口打印；无缺口写 INFO
- `GET /api/local/tasks/gaps`：200 + 字段齐全

全部用例注入 now / is_td / query_fn，不依赖真实 MySQL 与系统日期。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from client.services import data_gap_alert as dga

pytestmark = pytest.mark.unit

# 2026-09-14(一) ~ 2026-09-25(五) 均为工作日；19/20 为周末
MON = date(2026, 9, 21)
TUE = date(2026, 9, 22)
WED = date(2026, 9, 23)
FRI = date(2026, 9, 18)
PREV_MON = date(2026, 9, 14)


def make_is_td(holidays: tuple[date, ...] = ()):
    """A 股交易日判定假实现：周一~周五且不在节假日集合内"""
    hol = set(holidays)

    def _is_td(d: date) -> bool:
        return d.weekday() < 5 and d not in hol

    return _is_td


IS_TD = make_is_td()


def make_query(kline_last=None, task_last: dict | None = None, boom: bool = False):
    """假 DB 查询：按 SQL 内容返回日K/任务历史的最新日期"""
    calls: list[tuple] = []

    def _q(sql: str, params: tuple = ()):
        calls.append((sql, params))
        if boom:
            raise RuntimeError("db down")
        if "trade_stock_daily" in sql:
            return [{"d": kline_last}]
        if "task_run_history" in sql:
            return [{"t": (task_last or {}).get(params[0])}]
        return []

    _q.calls = calls  # type: ignore[attr-defined]
    return _q


def _all_tasks_at(d) -> dict:
    """所有非 kline 任务最近成功日均为 d（用于隔离出「只看 kline」的场景）"""
    return {k: d for k in dga.TASK_SCHEDULE if k != "tdx_import"}


# ── 应采集日推导 ─────────────────────────────────────


class TestExpectedDate:
    def test_当日已过调度时刻应采集日为当日(self):
        now = datetime(2026, 9, 23, 17, 25)
        assert dga._expected_date_for("tdx_import", now, IS_TD) == WED

    def test_当日未到调度时刻回退到上一交易日(self):
        now = datetime(2026, 9, 23, 16, 59)   # 未到 17:00
        assert dga._expected_date_for("tdx_import", now, IS_TD) == TUE

    def test_周末启动回退到周五(self):
        now = datetime(2026, 9, 20, 10, 0)   # 周日
        assert dga._expected_date_for("tdx_import", now, IS_TD) == FRI

    def test_周一未到点回退到上周五(self):
        now = datetime(2026, 9, 21, 10, 0)   # 周一 10:00 < 17:00
        assert dga._expected_date_for("tdx_import", now, IS_TD) == FRI

    def test_各任务按各自调度时刻回退(self):
        now = datetime(2026, 9, 23, 9, 30)   # 09:30
        # report 08:00 已过点 → 当日
        assert dga._expected_date_for("report", now, IS_TD) == WED
        assert dga._expected_date_for("calendar", now, IS_TD) == WED
        assert dga._expected_date_for("macro", now, IS_TD) == TUE
        assert dga._expected_date_for("macro", datetime(2026, 9, 23, 18, 30), IS_TD) == WED
        # kline 17:00 未到点 → 上一交易日
        assert dga._expected_date_for("tdx_import", now, IS_TD) == TUE

    def test_周一任务取最近已到点周一(self):
        now = datetime(2026, 9, 23, 10, 0)   # 周三
        assert dga._expected_date_for("catalyst", now, IS_TD) == MON

    def test_周一任务本周一未到点取上一周一(self):
        now = datetime(2026, 9, 21, 8, 0)    # 周一 08:00 < 09:10
        assert dga._expected_date_for("catalyst", now, IS_TD) == PREV_MON

    def test_周一任务遇节假日周一无应采集日(self):
        is_td = make_is_td(holidays=(MON,))  # 周一休市，调度器会跳过
        now = datetime(2026, 9, 23, 10, 0)
        assert dga._expected_date_for("catalyst", now, is_td) is None


# ── 日K缺口（数据落库新鲜度） ───────────────────────


class TestKlineGap:
    def test_日K落后应采集日时报告缺口(self):
        q = make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED))
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is True
        assert r["gap_count"] == 1
        assert r["expected_date"] == "2026-09-23"
        g = r["gaps"][0]
        assert g["task_key"] == "tdx_import"
        assert g["kind"] == "kline"
        assert g["last_date"] == "2026-09-21"
        assert g["missing_days"] == ["2026-09-22", "2026-09-23"]
        assert g["missing_count"] == 2
        assert g["task_name"] == "通达信文件导入"
        assert "缺 2 个交易日" in g["message"]
        assert "2026-09-22 ~ 2026-09-23" in g["message"]
        assert "数据中心" in g["suggest"]
        assert "1 项数据待补充" in r["message"]

    def test_缺失区间跳过周末(self):
        q = make_query(kline_last=date(2026, 9, 17), task_last=_all_tasks_at(FRI))
        r = dga.detect_data_gaps(now=datetime(2026, 9, 21, 10, 0), is_td=IS_TD, query_fn=q)

        g = r["gaps"][0]
        # 应采集日 = 上一交易日 9/18；(9/17, 9/18] = 仅 9/18，不含 9/19-9/20 周末
        assert g["expected_date"] == "2026-09-18"
        assert g["missing_days"] == ["2026-09-18"]
        assert g["missing_count"] == 1

    def test_数据已补齐不告警(self):
        q = make_query(kline_last=WED, task_last=_all_tasks_at(WED))
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is False
        assert r["gap_count"] == 0
        assert r["gaps"] == []
        assert r["message"] == "数据完整"

    def test_从未采集不告警(self):
        q = make_query(kline_last=None, task_last={})
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is False
        assert r["gap_count"] == 0

    def test_长停机缺失列表被回看窗口截断(self):
        q = make_query(kline_last=date(2026, 1, 5), task_last=_all_tasks_at(WED))
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        g = r["gaps"][0]
        assert g["truncated"] is True
        assert g["missing_count"] == len(g["missing_days"])
        assert g["missing_count"] <= dga.MAX_LOOKBACK_DAYS
        assert "最近 60 天内" in g["message"]
        assert g["missing_days"][-1] == "2026-09-23"


# ── 任务缺口（task_run_history 新鲜度） ──────────────


class TestTaskGap:
    def test_仅手动的新闻任务不产生缺口(self) -> None:
        """取消自动采集后，即使历史较旧，也没有定时缺口。"""
        task_last = _all_tasks_at(WED)
        task_last["news"] = TUE
        query = make_query(kline_last=WED, task_last=task_last)

        report = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=query)
        assert all(item["task_key"] != "news" for item in report["gaps"])

    def test_任务最近成功日落后时报告缺口(self):
        task_last = _all_tasks_at(WED)
        task_last["macro"] = date(2026, 9, 21)
        q = make_query(kline_last=WED, task_last=task_last)
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 18, 35), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is True
        assert r["gap_count"] == 1
        g = r["gaps"][0]
        assert g["task_key"] == "macro"
        assert g["kind"] == "task"
        assert g["task_name"] == "宏观经济数据采集"
        assert g["missing_days"] == ["2026-09-22", "2026-09-23"]

    def test_某任务从未采集过则跳过该任务(self):
        task_last = _all_tasks_at(WED)
        task_last["financial"] = None      # 从未成功采集
        q = make_query(kline_last=WED, task_last=task_last)
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is False
        assert all(g["task_key"] != "financial" for g in r["gaps"])

    def test_周频任务漏采一期(self):
        task_last = _all_tasks_at(WED)
        task_last["catalyst"] = PREV_MON      # 上一周一采集过，本周一未采集
        q = make_query(kline_last=WED, task_last=task_last)
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert r["has_gap"] is True
        g = r["gaps"][0]
        assert g["task_key"] == "catalyst"
        assert g["missing_days"] == []
        assert g["missing_count"] == 1
        assert "未执行" in g["message"]

    def test_多任务同时缺口按调度表顺序返回(self):
        task_last = {k: date(2026, 9, 21) for k in dga.TASK_SCHEDULE if k != "tdx_import"}
        task_last["catalyst"] = MON           # 周一已采，不算缺
        q = make_query(kline_last=date(2026, 9, 21), task_last=task_last)
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        keys = [g["task_key"] for g in r["gaps"]]
        assert keys[0] == "tdx_import"              # 日K 排在首位
        assert keys == ["tdx_import", "macro", "report", "calendar"]
        assert r["gap_count"] == 4

    def test_财务周一七点以后整周沿用周一口径(self) -> None:
        assert dga._expected_date_for("financial", datetime(2026, 9, 21, 6, 59), IS_TD) == PREV_MON
        assert dga._expected_date_for("financial", datetime(2026, 9, 21, 7, 0), IS_TD) == MON
        assert dga._expected_date_for("financial", datetime(2026, 9, 24, 16, 0), IS_TD) == MON

    def test_日K不会被重复统计为任务缺口(self):
        q = make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED))
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)

        assert [g["task_key"] for g in r["gaps"]] == ["tdx_import"]


# ── 健壮性 ───────────────────────────────────────────


class TestRobustness:
    def test_数据库异常不抛且标记error(self):
        r = dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD,
                                 query_fn=make_query(boom=True))

        assert r["has_gap"] is False
        assert r["gap_count"] == 0
        assert "db down" in r["error"]
        # 检测失败也要给出应采集日（供前端展示"检查到哪一天"）
        assert r["expected_date"] == "2026-09-23"

    def test_检测结果幂等(self):
        q = make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED))
        now = datetime(2026, 9, 23, 17, 25)
        first = dga.detect_data_gaps(now=now, is_td=IS_TD, query_fn=q)
        second = dga.detect_data_gaps(now=now, is_td=IS_TD, query_fn=q)
        assert first == second

    def test_只读不写(self):
        q = make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED))
        dga.detect_data_gaps(now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD, query_fn=q)
        sqls = [c[0].strip().upper() for c in q.calls]
        assert sqls, "应当查询数据库"
        assert all(s.startswith("SELECT") for s in sqls), f"检测过程出现写操作: {sqls}"

    def test_startup_gap_report_检测抛异常时返回error(self, monkeypatch):
        def _boom(**kwargs):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(dga, "detect_data_gaps", _boom)
        r = dga.startup_gap_report()
        assert r["has_gap"] is False
        assert "unexpected" in r["error"]

    def test_startup_gap_report_原样返回检测结果(self, monkeypatch):
        fake = {"has_gap": True, "gap_count": 1, "gaps": [], "message": "x",
                "expected_date": "2026-09-23"}
        monkeypatch.setattr(dga, "detect_data_gaps", lambda **kw: fake)
        assert dga.startup_gap_report() == fake


# ── 启动期告知 ───────────────────────────────────────


class TestEmit:
    def test_有缺口写warning并打印启动提示(self, caplog, capsys):
        report = dga.detect_data_gaps(
            now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD,
            query_fn=make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED)))
        with caplog.at_level("WARNING"):
            dga.emit_gap_report(report)

        out = capsys.readouterr().out
        assert "[ALERT]" in caplog.text
        assert "数据补充提醒" in out
        assert "通达信文件导入" in out
        assert "数据中心" in out

    def test_无缺口写info且提示通过(self, caplog, capsys):
        report = dga.detect_data_gaps(
            now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD,
            query_fn=make_query(kline_last=WED, task_last=_all_tasks_at(WED)))
        with caplog.at_level("INFO"):
            dga.emit_gap_report(report)

        out = capsys.readouterr().out
        assert "检查通过" in out
        assert "2026-09-23" in out


# ── API ──────────────────────────────────────────────


class TestGapsApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.task_api import task_bp
        app = Flask(__name__)
        app.register_blueprint(task_bp, url_prefix="/api/local")
        app.config["TESTING"] = True
        return app.test_client()

    def test_端点返回200与完整字段(self, client, monkeypatch):
        fake = dga.detect_data_gaps(
            now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD,
            query_fn=make_query(kline_last=date(2026, 9, 21), task_last=_all_tasks_at(WED)))
        monkeypatch.setattr(dga, "detect_data_gaps", lambda **kw: fake)

        resp = client.get("/api/local/tasks/gaps")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["code"] == 200
        data = body["data"]
        for field in ("checked_at", "expected_date", "has_gap", "gap_count", "gaps", "message"):
            assert field in data
        assert data["has_gap"] is True
        assert data["gaps"][0]["task_key"] == "tdx_import"

    def test_端点无缺口时has_gap为false(self, client, monkeypatch):
        fake = dga.detect_data_gaps(
            now=datetime(2026, 9, 23, 17, 25), is_td=IS_TD,
            query_fn=make_query(kline_last=WED, task_last=_all_tasks_at(WED)))
        monkeypatch.setattr(dga, "detect_data_gaps", lambda **kw: fake)

        data = client.get("/api/local/tasks/gaps").get_json()["data"]
        assert data["has_gap"] is False
        assert data["gaps"] == []

    def test_任务清单仍含自动报表(self, client):
        """任务清单包含采集任务和报表任务，数据缺口仅检查采集。"""
        resp = client.get("/api/local/tasks")
        assert resp.status_code == 200
        keys = [t["key"] for t in resp.get_json()["data"]["tasks"]]
        assert {"tdx_import", "morning_brief", "plan_review"}.issubset(keys)

    def test_缺口自检只针对采集任务(self, client):
        """盘前晨报（报表/推送类）不写数据表 → 不应出现在数据缺口里"""
        resp = client.get("/api/local/tasks/gaps")
        assert resp.status_code == 200
        data = resp.get_json()["data"]
        assert all(g["task_key"] != "morning_brief" for g in data.get("gaps", []))
