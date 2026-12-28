"""
新闻存储层纯逻辑测试

覆盖 client.services.news_storage 的纯函数（可离线运行，无需 MySQL/网络）：
  - _keyword_analyze：关键词情感/重要度打标
  - _parse_published_at：东财时间字符串解析
  - fetch_and_store_stock_news / _count_by_code：连接资源释放（H9）
"""
import pytest

pytestmark = pytest.mark.integration

from client.services import news_storage as ns


class _TrackingCursor:
    """带关闭标记的游标，可令前 N 次 execute 抛异常验证失败容错（H9）"""

    def __init__(self, fail_first_execute=0):
        self.fail_first_execute = fail_first_execute
        self.exec_count = 0
        self.closed = False

    def execute(self, sql, params=None):
        self.exec_count += 1
        if self.exec_count <= self.fail_first_execute:
            raise RuntimeError("模拟插入失败")
        self.executed = (sql, params)

    def fetchone(self):
        return (0, None)

    def close(self):
        self.closed = True


class _TrackingConn:
    def __init__(self, fail_first_execute=0):
        self._cursor = _TrackingCursor(fail_first_execute)
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        pass

    def close(self):
        self.closed = True


class TestCollectConnection:
    """H9 采集路径连接清理：限流 raise / 单条失败均不泄漏"""

    def _mock_deps(self, monkeypatch, fetch_result=None):
        monkeypatch.setattr(ns, "_ensure_stock_links", lambda: None)
        monkeypatch.setattr(ns.news_service, "resolve_stock_code", lambda code: "600519.SH")
        monkeypatch.setattr(ns.news_service, "_fetch_stock_name", lambda code: "贵州茅台")
        monkeypatch.setattr(ns.news_service, "get_stock_industry", lambda code: "")
        monkeypatch.setattr(ns, "_count_by_code", lambda code: 0)
        monkeypatch.setattr(ns.news_service, "fetch_stock_news",
                            lambda *a, **kw: fetch_result)
        monkeypatch.setattr(ns, "_keyword_analyze", lambda title: ("neutral", 0, False))
        monkeypatch.setattr(ns, "_parse_published_at", lambda *a, **k: None)

    def test_rate_limit_raise_closes_conn(self, monkeypatch):
        """首页即限流（接口返回 None）→ 抛 RuntimeError 但连接必须关闭"""
        conn = _TrackingConn()
        monkeypatch.setattr(ns, "get_connection", lambda: conn)
        self._mock_deps(monkeypatch, fetch_result=None)
        with pytest.raises(RuntimeError):
            ns.fetch_and_store_stock_news("600519.SH")
        assert conn.closed is True
        assert conn._cursor.closed is True

    def test_single_insert_failure_logs_and_continues(self, monkeypatch):
        """单条插入失败被捕获（不崩溃），循环继续，连接最终关闭"""
        conn = _TrackingConn(fail_first_execute=1)
        monkeypatch.setattr(ns, "get_connection", lambda: conn)
        self._mock_deps(monkeypatch, fetch_result={
            "items": [{"title": "重大利好公告", "url": "http://x.com/1"}],
        })
        result = ns.fetch_and_store_stock_news("600519.SH")
        assert result == 0
        assert conn.closed is True
        assert conn._cursor.closed is True

    def test_normal_path_closes_conn(self, monkeypatch):
        """正常采集完成连接关闭"""
        conn = _TrackingConn()
        monkeypatch.setattr(ns, "get_connection", lambda: conn)
        self._mock_deps(monkeypatch, fetch_result={
            "items": [{"title": "业绩预增公告", "url": "http://x.com/2"}],
        })
        result = ns.fetch_and_store_stock_news("600519.SH")
        assert result == 0
        assert conn.closed is True

    def test_count_by_code_closes_conn(self, monkeypatch):
        """计数查询同样关闭连接"""
        conn = _TrackingConn()
        monkeypatch.setattr(ns, "get_connection", lambda: conn)
        assert ns._count_by_code("600519.SH") == 0
        assert conn.closed is True


class TestKeywordAnalyze:
    """关键词情感/重要度打标"""

    def test_positive(self):
        sent, score, important = ns._keyword_analyze("贵州茅台涨停大涨 创历史新高")
        assert sent == "positive"
        assert score >= 1

    def test_negative(self):
        sent, score, important = ns._keyword_analyze("公司跌停 业绩暴雷")
        assert sent == "negative"
        assert score <= -1

    def test_neutral(self):
        sent, score, important = ns._keyword_analyze("公司发布例行董事会公告")
        assert sent == "neutral"
        assert score == 0
        assert important == 0

    def test_score_clamped_to_one(self):
        """正词数多时分数钳位到 1"""
        _, score, _ = ns._keyword_analyze("涨停 大涨 利好 增长 突破 新高")
        assert score == 1.0

    def test_important_keyword(self):
        """命中重要词表 → important=1"""
        _, _, important = ns._keyword_analyze("公司拟进行重大资产重组")
        assert important == 1

    def test_positive_negative_mix_neutral(self):
        """正负词抵消 → neutral，分数 0"""
        sent, score, _ = ns._keyword_analyze("涨停 但 出现股东减持")
        assert sent == "neutral"
        assert score == 0.0

    def test_empty_title(self):
        sent, score, important = ns._keyword_analyze("")
        assert sent == "neutral"
        assert score == 0
        assert important == 0


class TestParsePublishedAt:
    """东财时间字符串 → datetime"""

    def test_full_datetime(self):
        dt = ns._parse_published_at("2026-08-03 10:30:00")
        assert dt is not None
        assert dt.year == 2026 and dt.month == 8 and dt.day == 3
        assert dt.hour == 10 and dt.minute == 30

    def test_full_datetime_t_separator(self):
        dt = ns._parse_published_at("2026-08-03T10:30")
        assert dt is not None and dt.hour == 10

    def test_date_only_unsupported(self):
        """纯日期无时间 → 返回 None（_PAT_DT 需时间部分）"""
        assert ns._parse_published_at("2026-08-03") is None

    def test_today_plain_hhmm(self):
        """'今天 HH:MM' 应解析为当天对应时间"""
        from datetime import datetime
        dt = ns._parse_published_at("今天 14:05")
        assert dt is not None
        now = datetime.now()
        assert dt.year == now.year and dt.month == now.month and dt.day == now.day
        assert dt.hour == 14 and dt.minute == 5

    def test_yesterday_plain_hhmm(self):
        """'昨天 HH:MM' 应解析为昨天对应时间"""
        from datetime import datetime
        dt = ns._parse_published_at("昨天 09:30")
        assert dt is not None
        now = datetime.now()
        assert dt.hour == 9 and dt.minute == 30
        # 昨天：日期应比今天早一天（跨月时用日期差判断）
        assert (now.date() - dt.date()).days == 1

    def test_mm_dd(self):
        dt = ns._parse_published_at("08-03 11:20")
        assert dt is not None
        assert dt.month == 8 and dt.day == 3

    def test_none_and_empty(self):
        assert ns._parse_published_at(None) is None
        assert ns._parse_published_at("") is None
        assert ns._parse_published_at("   ") is None


class TestIncrementalFilter:
    """增量过滤：只入库晚于该股已有最新发布时间的新闻"""

    def _mock_deps(self, monkeypatch, items, latest_pub):
        from datetime import datetime
        monkeypatch.setattr(ns, "_ensure_stock_links", lambda: None)
        inserted: list = []

        class Cursor:
            def __init__(self):
                self.closed = False

            def execute(self, sql, params=None):
                if "INSERT" in sql and params:
                    inserted.append(params[4])  # title
                    self.rowcount = 1

            def fetchone(self):
                return (5, latest_pub)

            def close(self):
                self.closed = True

        class Conn:
            def __init__(self):
                self._c = Cursor()
                self.closed = False

            def cursor(self):
                return self._c

            def commit(self):
                pass

            def close(self):
                self.closed = True

        monkeypatch.setattr(ns, "get_connection", lambda: Conn())
        monkeypatch.setattr(ns.news_service, "resolve_stock_code", lambda code: "600519.SH")
        monkeypatch.setattr(ns.news_service, "_fetch_stock_name", lambda code: "贵州茅台")
        monkeypatch.setattr(ns.news_service, "get_stock_industry", lambda code: "")
        monkeypatch.setattr(ns, "_count_by_code", lambda code: 5)
        monkeypatch.setattr(ns.news_service, "fetch_stock_news",
                            lambda *a, **kw: {"items": items})
        monkeypatch.setattr(ns, "_keyword_analyze", lambda title: ("neutral", 0, False))
        self.inserted = inserted

    def test_only_newer_news_inserted(self, monkeypatch):
        """已有最新 8/10 12:00，只有 8/11 的新利好入库，8/10 的旧公告跳过"""
        from datetime import datetime
        self._mock_deps(monkeypatch, items=[
            {"title": "新利好", "url": "http://x/new1", "publish_time": "2026-08-11 09:00:00"},
            {"title": "旧公告", "url": "http://x/old1", "publish_time": "2026-08-10 10:00:00"},
        ], latest_pub=datetime(2026, 8, 10, 12, 0, 0))
        ns.fetch_and_store_stock_news("600519.SH", pages=1)
        assert self.inserted == ["新利好"]

    def test_all_old_skipped(self, monkeypatch):
        """全部新闻都早于已有最新 → 一条都不入库"""
        from datetime import datetime
        self._mock_deps(monkeypatch, items=[
            {"title": "旧1", "url": "http://x/o1", "publish_time": "2026-08-09 09:00:00"},
            {"title": "旧2", "url": "http://x/o2", "publish_time": "2026-08-08 09:00:00"},
        ], latest_pub=datetime(2026, 8, 10, 12, 0, 0))
        ns.fetch_and_store_stock_news("600519.SH", pages=1)
        assert self.inserted == []

    def test_on_demand_scans_past_filtered_page_and_accepts_late_articles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """按需刷新仍读取下一页，并允许同秒及迟到文章补录。"""
        from datetime import datetime

        self._mock_deps(monkeypatch, items=[], latest_pub=datetime(2026, 8, 10, 12, 0, 0))
        pages = []

        def fetch(_code: str, *, page: int, page_size: int, stock_name: str, session: object) -> dict:
            pages.append(page)
            if page == 1:
                return {"items": [], "raw_count": 10}
            return {"items": [
                {"title": "同秒新文章", "url": "https://x/same", "publish_time": "2026-08-10 12:00:00"},
                {"title": "晚出现的文章", "url": "https://x/late", "publish_time": "2026-08-10 09:00:00"},
            ], "raw_count": 10}

        monkeypatch.setattr(ns.news_service, "fetch_stock_news", fetch)
        assert ns.fetch_and_store_stock_news("600519.SH", recent_overlap=True) == 2
        assert pages == [1, 2]
        assert self.inserted == ["同秒新文章", "晚出现的文章"]

    def test_on_demand_reports_partial_if_second_page_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """第二页失败时先提交第一页已取得的新闻，再报告未完成。"""
        self._mock_deps(monkeypatch, items=[], latest_pub=None)
        original_connection = ns.get_connection
        commits = []

        def connect() -> object:
            conn = original_connection()
            conn.commit = lambda: commits.append(True)
            return conn

        monkeypatch.setattr(ns, "get_connection", connect)
        monkeypatch.setattr(ns.news_service, "fetch_stock_news", lambda _code, *, page, **_kw: (
            {"items": [{"title": "第一页文章", "url": "https://x/page1"}]} if page == 1 else None
        ))
        with pytest.raises(ns.PartialNewsRefresh) as failure:
            ns.fetch_and_store_stock_news("600519.SH", recent_overlap=True)
        assert failure.value.count == 1
        assert commits == [True] and self.inserted == ["第一页文章"]

    def test_bulk_does_not_checkpoint_when_second_page_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """盘后第二页超时须回滚第一页，避免续跑用第一页的时间跳过漏收。"""
        from datetime import date
        from requests.exceptions import ReadTimeout

        self._mock_deps(monkeypatch, items=[], latest_pub=None)
        original_connection = ns.get_connection
        transactions: list[str] = []

        def connect() -> object:
            conn = original_connection()
            conn.commit = lambda: transactions.append("commit")
            conn.rollback = lambda: transactions.append("rollback")
            return conn

        def fetch(_code: str, *, page: int, **_kwargs: object) -> dict:
            if page == 2:
                raise ReadTimeout()
            return {"items": [{"title": "第一页文章", "url": "https://x/page1",
                               "publish_time": "2026-11-12 09:00:00"}]}

        monkeypatch.setattr(ns, "get_connection", connect)
        monkeypatch.setattr(ns.news_service, "fetch_stock_news", fetch)

        with pytest.raises(ReadTimeout):
            ns.fetch_and_store_stock_news("600519.SH", collection_date=date(2026, 11, 12))

        assert transactions == ["rollback"]
        assert self.inserted == ["第一页文章"]

    def test_bulk_checks_next_page_and_keeps_late_articles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """批量补采在第一页被过滤后继续找迟收旧稿，新闻和断点一并提交。"""
        from datetime import date, datetime

        self._mock_deps(monkeypatch, items=[], latest_pub=datetime(2026, 11, 13, 20))
        original_connection = ns.get_connection
        calls: list[tuple] = []

        def connect() -> object:
            conn = original_connection()
            execute = conn._c.execute
            conn._c.execute = lambda sql, params: (
                calls.append(("checkpoint", params)) if "trade_stock_news_collect_progress" in sql
                else execute(sql, params)
            )
            conn.commit = lambda: calls.append(("commit",))
            return conn

        def fetch(_code: str, *, page: int, **_kwargs: object) -> dict:
            calls.append(("page", page))
            return {"raw_count": 10, "items": [] if page == 1 else [
                {"title": "迟收旧稿", "url": "https://x/late", "publish_time": "2026-11-12 09:00:00"},
            ]}

        monkeypatch.setattr(ns, "get_connection", connect)
        monkeypatch.setattr(ns.news_service, "fetch_stock_news", fetch)
        day = date(2026, 11, 13)
        assert ns.fetch_and_store_stock_news("600519.SH", collection_date=day) == 1
        assert self.inserted == ["迟收旧稿"]
        assert calls == [("page", 1), ("page", 2), ("checkpoint", (day, "600519.SH")), ("commit",)]

    def test_no_latest_baseline_inserts_all(self, monkeypatch):
        """无增量基准（从未采集）→ 全部入库"""
        self._mock_deps(monkeypatch, items=[
            {"title": "新1", "url": "http://x/a", "publish_time": "2026-08-11 09:00:00"},
            {"title": "新2", "url": "http://x/b", "publish_time": "2026-08-10 09:00:00"},
        ], latest_pub=None)
        ns.fetch_and_store_stock_news("600519.SH", pages=1)
        assert self.inserted == ["新1", "新2"]
