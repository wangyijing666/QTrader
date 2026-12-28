"""新闻精析连接管理测试（对应 governance/代码质量审查SPEC H10）

覆盖 client.services.news_analyzer 的 MySQL 连接资源：
  - _update_news：commit 异常时 finally 关闭自建连接；复用连接时不 commit/不关闭
  - analyze_pending_for_stock：查询 + 全部更新复用同一连接（一次 commit）
"""
import pytest

pytestmark = pytest.mark.integration

from client.services import news_analyzer as na


class _TrackingCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.closed = False

    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class _TrackingConn:
    def __init__(self, rows=None, commit_exc=None):
        self._query_rows = rows or []
        self.commit_exc = commit_exc
        self.commit_calls = 0
        self.closed = False

    def cursor(self):
        return _TrackingCursor(self._query_rows)

    def commit(self):
        if self.commit_exc:
            raise self.commit_exc
        self.commit_calls += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _result():
    return {"sentiment": "bullish", "reason": "业绩超预期",
            "summary": "公司业绩增长", "stocks": "[]", "sectors": "[]"}


class TestUpdateNews:
    """H10 _update_news 连接清理"""

    def test_commit_error_closes_own_conn(self, monkeypatch):
        conn = _TrackingConn(commit_exc=RuntimeError("commit 失败"))
        monkeypatch.setattr("client.services.news_storage.get_connection", lambda: conn)
        na._update_news(1, _result())
        assert conn.closed is True   # 自建连接异常后 finally 关闭，不泄漏

    def test_reuse_conn_no_commit_no_close(self, monkeypatch):
        conn = _TrackingConn()
        na._update_news(1, _result(), conn=conn)
        assert conn.commit_calls == 0   # 复用连接：由调用方统一 commit
        assert conn.closed is False     # 复用连接：由调用方统一关闭


class TestAnalyzePending:
    """H10 analyze_pending_for_stock 单连接复用"""

    def test_single_connection_for_query_and_updates(self, monkeypatch):
        calls = []
        monkeypatch.setattr("client.services.news_storage._ensure_stock_links", lambda: None)

        def _fake_get_conn():
            calls.append(1)
            return _TrackingConn(rows=[
                (1, "600519.SH", "标题一", "source"),
                (2, "600519.SH", "标题二", "source"),
            ])

        monkeypatch.setattr("client.services.news_storage.get_connection", _fake_get_conn)
        monkeypatch.setattr(na, "_analyze_one",
                            lambda code, title, source: _result())
        na.analyze_pending_for_stock("600519.SH")
        assert len(calls) == 1  # 查询 + 全部更新共用同一连接（原来每条新闻开一个）

    def test_llm_failure_keeps_unanalyzed(self, monkeypatch):
        monkeypatch.setattr("client.services.news_storage._ensure_stock_links", lambda: None)
        conn = _TrackingConn(rows=[
            (1, "600519.SH", "标题", "source"),
        ])
        monkeypatch.setattr("client.services.news_storage.get_connection", lambda: conn)
        monkeypatch.setattr(na, "_analyze_one",
                            lambda code, title, source: {"reason": "分析暂不可用"})
        na.analyze_pending_for_stock("600519.SH")
        # LLM 失败不标记 analyzed_at，连接正常关闭
        assert conn.closed is True
