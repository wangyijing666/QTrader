"""研报数据采集器测试（report_collector）

覆盖 client.services.report_collector 采集核心逻辑（mock akshare）：
  - deduplicate_recommend：观点变化去重（同一机构评级变化才保留，空评级剔除）
  - fetch_research_report：东财研报列表采集、异常向上抛出、空数据返回空 DataFrame
  - _consensus_values：从研报列表提取当年/次年 EPS 一致预期
  - fetch_profit_forecast：同花顺净利润一致预期解析、异常容错
  - collect_for_stock：单只采集组装（mock 存储层）
  - 定时采集守护线程：_next_collect_seconds 计算、_collect_round 防重入
"""
import time as _time
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

pytestmark = pytest.mark.unit

from client.services import report_collector as rc
from client.services.report_collector import ReportDataCollector as RDC


def _report_df():
    """模拟东财研报列表（含评级/机构/日期/EPS 预测/报告名称/PDF链接列）"""
    return pd.DataFrame([
        ["600519", "贵州茅台", "需求稳固，市场化定价持续兑现", "买入", "中邮证券", "白酒", "2026-07-23", 67.19,
         "https://pdf.dfcfw.com/pdf/H3_AP202607231827290069_1.pdf"],
        ["600519", "贵州茅台", "深度点评：供需格局优化", "买入", "中邮证券", "白酒", "2026-07-10", 67.19,
         "https://pdf.dfcfw.com/pdf/H3_AP202607201827134022_1.pdf"],
        ["600519", "贵州茅台", "业绩高增，确定性凸显", "增持", "国泰君安", "白酒", "2026-07-20", 68.91,
         "https://pdf.dfcfw.com/pdf/H3_AP202607201827130011_1.pdf"],
        ["600519", "贵州茅台", "目标价上调，维持买入", "买入", "中信证券", "白酒", "2026-08-01", 69.76,
         "https://pdf.dfcfw.com/pdf/H3_AP202608011827010055_1.pdf"],
    ], columns=["股票代码", "股票简称", "报告名称", "东财评级", "机构",
                "行业", "日期", "2026-盈利预测-收益", "报告PDF链接"])


class TestDeduplicateRecommend:
    """观点变化去重"""

    def test_keep_rating_change_only(self):
        # 中邮证券两次"买入"不变只保留最新 1 条（剔除旧一条），其余各保留
        got = RDC.deduplicate_recommend(_report_df())
        assert len(got) == 3
        brokers = list(got["机构"])
        # 中邮证券只保留 1 条（评级未变），国泰君安/中信证券各 1 条
        assert brokers.count("中邮证券") == 1
        assert set(brokers) == {"中邮证券", "国泰君安", "中信证券"}

    def test_empty_rating_rows_dropped(self):
        df = _report_df().copy()
        df.loc[0, "东财评级"] = ""
        got = RDC.deduplicate_recommend(df)
        assert all(str(g) not in ("", "nan") for g in got["东财评级"])

    def test_empty_df(self):
        assert len(RDC.deduplicate_recommend(pd.DataFrame())) == 0


class TestFetchResearchReport:
    """东财发布清单与个股研报。"""

    def test_fetch_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        item = {"stockCode": "600519", "stockName": "贵州茅台", "title": "盈利预测",
                "orgSName": "中邮证券", "emRatingName": "买入", "industryName": "白酒",
                "market": "SHANGHAI", "infoCode": "AP1", "publishDate": "2026-07-23",
                "predictThisYearEps": "67.19", "predictNextYearEps": "", "predictNextTwoYearEps": None}
        monkeypatch.setattr(rc, "_eastmoney_reports", lambda *args: (2026, [item]))
        got = RDC().fetch_research_report("600519.SH")
        assert got.iloc[0]["机构"] == "中邮证券"
        assert got.iloc[0]["2026-盈利预测-收益"] == 67.19
        assert pd.isna(got.iloc[0]["2027-盈利预测-收益"])

    def test_empty_and_invalid_payload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = {"hits": 0, "TotalPage": 0, "pageNo": 1, "currentYear": 2026, "data": []}
        monkeypatch.setattr(rc.requests, "get", lambda *a, **k: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: payload))
        assert RDC().fetch_research_report("688163.SH").empty
        payload["hits"] = 1
        with pytest.raises(ValueError, match="分页"):
            RDC().fetch_research_report("688163.SH")

    def test_incomplete_pagination(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = [{"infoCode": "AP1", "publishDate": "2026-11-13"}]
        pages = iter([
            {"hits": 2, "TotalPage": 2, "pageNo": page, "currentYear": 2026, "data": rows}
            for page in (1, 2)
        ])
        monkeypatch.setattr(rc.requests, "get", lambda *a, **k: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: next(pages)))
        with pytest.raises(ValueError, match="唯一编号"):
            rc._eastmoney_reports(date(2026, 11, 12), date(2026, 11, 15))


class TestRecommendRows:
    """入库行转换（含报告名称/网页地址）"""

    def test_extract_title_url(self):
        rows = RDC._recommend_rows(_report_df())
        assert len(rows) == 4
        row = rows[0]
        assert row["broker"] == "中邮证券"
        assert row["title"] == "需求稳固，市场化定价持续兑现"
        # PDF 直链 → 东财研报网页地址（可点击跳转，不被 PDF 拦截）
        assert row["url"] == "https://data.eastmoney.com/report/info/AP202607231827290069.html"

    def test_missing_columns_returns_none(self):
        # 老列结构（无报告名称/PDF链接）不应崩溃
        df = pd.DataFrame([
            ["600519", "买入", "中邮证券", "2026-07-23"],
        ], columns=["股票代码", "东财评级", "机构", "日期"])
        rows = RDC._recommend_rows(df)
        assert rows[0]["title"] is None
        assert rows[0]["url"] is None

    def test_report_url_from_pdf(self):
        # 从 PDF 直链反推 infoCode → 东财研报网页地址
        assert RDC._report_url("https://pdf.dfcfw.com/pdf/H3_AP202607231827290069_1.pdf") == \
            "https://data.eastmoney.com/report/info/AP202607231827290069.html"
        # 非 PDF / 无 infoCode → None
        assert RDC._report_url("") is None
        assert RDC._report_url("https://example.com/x.pdf") is None


class TestConsensusValues:
    """EPS 一致预期提取"""

    def test_extract_current_and_next(self):
        df = _report_df()
        v = RDC._consensus_values(df)
        assert v["forecast_year"] == 2026
        # 一致预期聚合原始 df 全部研报行的 EPS（含重复发布研报）
        assert v["eps_current"] == pytest.approx((67.19 + 67.19 + 68.91 + 69.76) / 4)
        assert v["eps_next"] is None  # 仅 2026 一列预测

    def test_two_year_columns(self):
        df = pd.DataFrame([
            ["600519", "买入", "中邮证券", "2026-07-23", 67.19, 69.76],
            ["600519", "买入", "中信证券", "2026-08-01", 69.76, 72.45],
        ], columns=["股票代码", "东财评级", "机构", "日期",
                    "2026-盈利预测-收益", "2027-盈利预测-收益"])
        v = RDC._consensus_values(df)
        assert v["eps_current"] == pytest.approx((67.19 + 69.76) / 2)
        assert v["eps_next"] == pytest.approx((69.76 + 72.45) / 2)
        assert v["forecast_year"] == 2026

    def test_no_eps_returns_none(self):
        df = pd.DataFrame([["600519", "买入", "中邮证券", "2026-07-23"]],
                          columns=["股票代码", "东财评级", "机构", "日期"])
        assert RDC._consensus_values(df) is None


class TestFetchProfitForecast:
    """同花顺净利润按年度对齐，空结果和失效页分开。"""

    def test_parse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        html = """<title>贵州茅台(600519) 盈利预测</title>
        <table><caption>单位：亿元 汇总--预测年报净利润</caption>
        <tr><th>年度</th><th>均值</th></tr>
        <tr><td>2027</td><td>900.13</td></tr><tr><td>2026</td><td>859.89</td></tr></table>"""
        monkeypatch.setattr(rc.requests, "get", lambda *a, **k: SimpleNamespace(
            raise_for_status=lambda: None, text=html))
        assert RDC().fetch_profit_forecast("600519.SH", 2026) == 859.89
        assert RDC().fetch_profit_forecast("600519.SH", 2025) is None

    def test_empty_or_invalid_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = SimpleNamespace(raise_for_status=lambda: None,
                                   text="<title>贵州茅台(600519) 盈利预测</title>本年度暂无机构做出业绩预测")
        monkeypatch.setattr(rc.requests, "get", lambda *a, **k: response)
        assert RDC().fetch_profit_forecast("600519.SH", 2026) is None
        response.text = "<title>系统繁忙</title>"
        with pytest.raises(ValueError, match="未返回"):
            RDC().fetch_profit_forecast("600519.SH", 2026)


class TestCollectForStock:
    """单只采集组装（mock 存储层）"""

    def test_collect_success(self, monkeypatch):
        collector = RDC()
        monkeypatch.setattr(rc.report_storage, "mark_collected", lambda code: None)
        monkeypatch.setattr(collector, "fetch_research_report", lambda code: _report_df())
        monkeypatch.setattr(collector, "fetch_profit_forecast", lambda code, year: 859.89)
        monkeypatch.setattr("client.services.report_collector.report_storage.save_recommend_records",
                            lambda code, rows: len(rows))
        monkeypatch.setattr("client.services.report_collector.report_storage.save_consensus_record",
                            lambda *a, **k: 1)
        monkeypatch.setattr("client.services.report_collector.report_storage.delete_old_reports",
                            lambda *a, **k: 0)
        monkeypatch.setattr("client.services.report_collector.time.sleep", lambda s: None)
        result = collector.collect_for_stock("600519.SH")
        assert result["recommend"] == 3
        assert result["forecast"] == 1

    def test_collect_no_report_data(self, monkeypatch):
        collector = RDC()
        monkeypatch.setattr(rc.report_storage, "mark_collected", lambda code: None)
        monkeypatch.setattr(collector, "fetch_research_report", lambda code: pd.DataFrame())
        monkeypatch.setattr("client.services.report_collector.time.sleep", lambda s: None)
        result = collector.collect_for_stock("600519.SH")
        assert result == {"recommend": 0, "forecast": 0}

    def test_collect_failure_does_not_mark_collected(self, monkeypatch):
        collector = RDC()

        def _boom(code):
            raise RuntimeError("接口异常")

        marked = []
        monkeypatch.setattr(collector, "fetch_research_report", _boom)
        monkeypatch.setattr("client.services.report_collector.report_storage.mark_collected",
                            lambda code: marked.append(code))
        monkeypatch.setattr("client.services.report_collector.time.sleep", lambda s: None)

        with pytest.raises(RuntimeError, match="接口异常"):
            collector.collect_for_stock("600519.SH")
        assert marked == []


class TestCollectAll:
    """全市场采集必须如实统计失败任务。"""

    def test_failure_is_counted_and_not_done_successfully(self, monkeypatch):
        collector = RDC()
        monkeypatch.setattr(rc, "_eastmoney_reports", lambda start, end: (
            2026, [{"stockCode": "920116", "market": "BEIJING"}] * 2))

        def _boom(code: str) -> dict[str, int]:
            assert code == "920116.BJ"
            raise RuntimeError("代理不可用")

        monkeypatch.setattr(collector, "collect_for_stock", _boom)
        progress: list[dict] = []
        result = collector.collect_all(progress_update=progress.append)
        assert result["total"] == 1
        assert result["done"] == 1
        assert result["failed"] == 1
        assert result["recommend"] == 0
        assert result["forecast"] == 0
        assert result["published"] == 2
        assert "920116.BJ" in result["reason"]
        assert progress[0]["total"] is None
        assert (progress[-1]["done"], progress[-1]["total"]) == (0, 1)
        assert progress[-1]["metrics"]["失败标的"] == (1, "只")

    def test_no_publications_is_successful_empty_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rc, "_eastmoney_reports", lambda start, end: (2026, []))
        result = RDC().collect_all()
        assert result["published"] == result["failed"] == result["total"] == 0
        assert "reason" not in result


class TestKeepYearsFilter:
    """只收录近 3 年以内的研报"""

    def test_cutoff_date_config(self):
        from datetime import date
        assert rc.KEEP_YEARS == 3
        cutoff = rc._cutoff_date()
        today = date.today()
        assert cutoff.year == today.year - 3
        assert cutoff.month == today.month
        assert cutoff.day == today.day

    def test_fetch_requests_only_recent_years(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fetch(start: date, end: date, code: str) -> tuple[int, list[dict]]:
            assert (start, end, code) == (rc._cutoff_date(), date.today(), "600519")
            return 2026, []

        monkeypatch.setattr(rc, "_eastmoney_reports", fetch)
        assert RDC().fetch_research_report("600519.SH").empty

    def test_collect_cleans_old_storage(self, monkeypatch):
        collector = RDC()
        monkeypatch.setattr(rc.report_storage, "mark_collected", lambda code: None)
        monkeypatch.setattr(collector, "fetch_research_report", lambda code: _report_df())
        monkeypatch.setattr(collector, "fetch_profit_forecast", lambda code, year: 859.89)
        monkeypatch.setattr("client.services.report_collector.report_storage.save_recommend_records",
                            lambda code, rows: len(rows))
        monkeypatch.setattr("client.services.report_collector.report_storage.save_consensus_record",
                            lambda *a, **k: 1)
        monkeypatch.setattr("client.services.report_collector.time.sleep", lambda s: None)
        deleted = {}
        monkeypatch.setattr("client.services.report_collector.report_storage.delete_old_reports",
                            lambda code, cutoff: deleted.update(code=code, cutoff=str(cutoff)) or 0)
        collector.collect_for_stock("600519.SH")
        # 采集后触发旧研报清理，截止日期=今天往前 3 年
        assert deleted["code"] == "600519.SH"
        assert deleted["cutoff"].startswith(str(rc._cutoff_date()))


# ── 定时采集守护线程 ────────────────────────────────

def _ts(y, m, d, h, mi, s=0):
    """构造 struct_time 对应的绝对时间戳"""
    return _time.mktime((y, m, d, h, mi, s, 0, 0, -1))


class TestNextCollectSeconds:
    """定时计算：当天未过 8:00 取当天，已过取次日"""

    def _patch_now(self, monkeypatch, ts):
        # rc.time 与 _time 是同一模块：先保存原函数，避免 lambda 递归
        orig_localtime = _time.localtime
        monkeypatch.setattr(rc.time, "localtime", lambda: orig_localtime(ts))
        monkeypatch.setattr(rc.time, "mktime", _time.mktime)

    def test_before_collect_time_same_day(self, monkeypatch):
        """当天 06:00 → 当天 8:00"""
        self._patch_now(monkeypatch, _ts(2026, 8, 5, 6, 0))
        wait = rc._next_collect_seconds()
        expected = _ts(2026, 8, 5, 8, 0) - _ts(2026, 8, 5, 6, 0)
        assert wait == pytest.approx(expected, abs=1)

    def test_after_collect_time_next_day(self, monkeypatch):
        """当天 20:00 → 次日 8:00"""
        self._patch_now(monkeypatch, _ts(2026, 8, 5, 20, 0))
        wait = rc._next_collect_seconds()
        expected = _ts(2026, 8, 6, 8, 0) - _ts(2026, 8, 5, 20, 0)
        assert wait == pytest.approx(expected, abs=1)

    def test_at_collect_time_next_day(self, monkeypatch):
        """恰在 8:00 → 次日 8:00"""
        self._patch_now(monkeypatch, _ts(2026, 8, 5, 8, 0))
        wait = rc._next_collect_seconds()
        assert wait == pytest.approx(24 * 3600, abs=2)

    def test_collect_times_configured(self):
        """采集时间点为每日 8:00"""
        assert rc.COLLECT_TIMES == [(8, 0)]


class TestCollectRoundReentry:
    """全市场采集防重入"""

    def test_skip_when_already_collecting(self, monkeypatch):
        """上一轮采集中时再次触发应直接跳过"""
        rc._collecting = True
        monkeypatch.setattr(rc, "ReportDataCollector", lambda: None)
        rc._collect_round()  # 应直接 return，不抛错
        rc._collecting = False

    def test_after_finish_reset_flag(self, monkeypatch):
        """一轮采集完成后 _collecting 复位"""
        class _FakeCollector:
            def collect_all(self):
                return {"recommend": 1, "forecast": 1, "failed": 0}
        monkeypatch.setattr(rc, "ReportDataCollector", _FakeCollector)
        rc._collecting = False
        rc._collect_round()
        assert rc._collecting is False
