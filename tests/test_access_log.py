"""
访问日志与异常兜底测试（25-日志系统SPEC 阶段二）

验证 access_log 的 [API] 请求日志输出、errorhandler 异常捕获与 500 返回；
log_api 的 /api/local/logs 查询接口。
"""
import pytest

pytestmark = pytest.mark.integration
from pathlib import Path

from client.app.logging_setup import setup_logging, tail_log


@pytest.fixture(autouse=True)
def _reset_root_logger():
    """每个测试前清空根 logger handler，测试后恢复"""
    import logging
    root = logging.getLogger()
    orig_handlers = root.handlers[:]
    orig_level = root.level
    yield
    root.handlers = orig_handlers
    root.level = orig_level


@pytest.fixture
def app_with_access_log(tmp_path):
    """创建带 access_log 的 Flask 测试应用"""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "test.log",
                       "max_bytes": 65536, "backup_count": 1, "console": False})

    from client.app.server import create_app
    app = create_app()
    app.config["TESTING"] = True
    return app, log_dir


class TestAccessLog:
    """请求访问日志"""

    def test_health_returns_200(self, app_with_access_log):
        """健康检查返回 200"""
        app, _ = app_with_access_log
        with app.test_client() as client:
            resp = client.get("/api/health")
            assert resp.status_code == 200

    def test_health_exposes_analysis_configuration_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """提示词配置错误以能力状态报告，主服务仍通过存活检查。"""
        from client.app.server import create_app
        from client.services import chat_prompts

        failed = chat_prompts.ChatPromptSnapshot(
            "路由", {}, {}, "", "chat_analysis.yaml 缺少有效提示词 reasoning", "示例摘要",
        )
        monkeypatch.setattr(chat_prompts, "chat_prompt_snapshot", lambda: failed)
        response = create_app().test_client().get("/api/health")
        health = response.get_json()

        assert response.status_code == 200 and health["status"] == "ok"
        assert health["ai_analysis"]["status"] == "configuration_error"
        assert "reasoning" in health["ai_analysis"]["reason"]

    def test_api_request_log_contains_api_tag(self, app_with_access_log):
        """请求后日志应包含 [接口] 标签"""
        app, log_dir = app_with_access_log
        with app.test_client() as client:
            client.get("/api/health")
        # 给 handler flush
        import logging
        for h in logging.getLogger().handlers:
            h.flush()
        log_content = (log_dir / "test.log").read_text(encoding="utf-8")
        assert "[接口]" in log_content
        assert "GET /api/health" in log_content

    def test_404_returns_json(self, app_with_access_log):
        """不存在的 API 路径返回 404 JSON"""
        app, _ = app_with_access_log
        with app.test_client() as client:
            resp = client.get("/api/nonexistent/path")
            assert resp.status_code == 404
            data = resp.get_json()
            assert "error" in data or "code" in data

    def test_exception_returns_500(self, app_with_access_log):
        """未处理异常返回统一 500 JSON"""
        app, _ = app_with_access_log

        @app.route("/api/test-exception")
        def _boom():
            raise RuntimeError("测试异常")

        with app.test_client() as client:
            resp = client.get("/api/test-exception")
            assert resp.status_code == 500
            data = resp.get_json()
            assert data["code"] == 500

    def test_exception_logged_with_stack(self, app_with_access_log):
        """未处理异常应含堆栈记录到日志"""
        app, log_dir = app_with_access_log

        @app.route("/api/test-exception-2")
        def _boom2():
            raise RuntimeError("堆栈测试")

        with app.test_client() as client:
            client.get("/api/test-exception-2")
        import logging
        for h in logging.getLogger().handlers:
            h.flush()
        log_content = (log_dir / "test.log").read_text(encoding="utf-8")
        assert "堆栈测试" in log_content
        assert "[接口]" in log_content

    def test_http_exception_preserves_status(self, app_with_access_log):
        """HTTPException 保持原状态码（不被 errorhandler 吞掉）"""
        app, _ = app_with_access_log
        with app.test_client() as client:
            resp = client.get("/api/nonexistent")
            assert resp.status_code == 404


class TestLogApi:
    """日志查询 API"""

    def test_get_logs_returns_structure(self, app_with_access_log):
        """GET /api/local/logs 返回 {code, data: {lines, next, total}}"""
        app, _ = app_with_access_log
        with app.test_client() as client:
            resp = client.get("/api/local/logs")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["code"] == 200
            assert "lines" in data["data"]
            assert "next" in data["data"]
            assert "total" in data["data"]

    def test_get_logs_with_level_filter(self, app_with_access_log):
        """level 参数生效"""
        app, log_dir = app_with_access_log
        # 写入一条特定级别的日志
        import logging
        logging.getLogger("test").error("specific error line")
        for h in logging.getLogger().handlers:
            h.flush()

        with app.test_client() as client:
            resp = client.get("/api/local/logs?level=ERROR")
            data = resp.get_json()
            lines = data["data"]["lines"]
            assert any("specific error line" in l for l in lines)

    def test_get_logs_with_keyword_filter(self, app_with_access_log):
        """keyword 参数生效"""
        app, log_dir = app_with_access_log
        import logging
        logging.getLogger("test").info("unique_keyword_xyz")
        for h in logging.getLogger().handlers:
            h.flush()

        with app.test_client() as client:
            resp = client.get("/api/local/logs?keyword=unique_keyword_xyz")
            data = resp.get_json()
            lines = data["data"]["lines"]
            assert any("unique_keyword_xyz" in l for l in lines)


class TestPerfStats:
    """API 耗时统计（进程内轻量监控）"""

    def test_accumulate_and_summary(self):
        from client.app.access_log import record_perf, perf_summary, reset_perf
        reset_perf()
        record_perf("/api/local/market/overview", 10.0)
        record_perf("/api/local/market/overview", 30.0)
        record_perf("/api/local/strategy/backtest", 1500.0)
        items = {i["path"]: i for i in perf_summary()}
        assert items["/api/local/market/overview"]["count"] == 2
        assert items["/api/local/market/overview"]["avg_ms"] == 20.0
        assert items["/api/local/market/overview"]["max_ms"] == 30.0
        assert items["/api/local/market/overview"]["slow_count"] == 0
        assert items["/api/local/strategy/backtest"]["slow_count"] == 1
        # 平均耗时降序：慢接口排最前
        assert perf_summary()[0]["path"] == "/api/local/strategy/backtest"

    def test_reset(self):
        from client.app.access_log import record_perf, perf_summary, reset_perf
        reset_perf()
        record_perf("/api/x", 1.0)
        reset_perf()
        assert perf_summary() == []

    def test_endpoint_returns_summary(self, app_with_access_log):
        """GET /api/local/logs/perf 返回耗时统计结构"""
        app, _ = app_with_access_log
        with app.test_client() as client:
            client.get("/api/health")
            client.get("/api/health")
            resp = client.get("/api/local/logs/perf")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["code"] == 200
            paths = {i["path"] for i in data["data"]}
            assert "/api/health" in paths
