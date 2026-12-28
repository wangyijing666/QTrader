"""
日志基础设施测试（25-日志系统SPEC 阶段一）

验证 setup_logging 幂等、根级别、RotatingFileHandler、文件写入；
tail_log 过滤（level/keyword/after/limit）与轮转重置（next=0）。
所有测试用 tmp_path 隔离，不污染项目真实日志目录。
"""
import logging
import os
from pathlib import Path
from logging.handlers import RotatingFileHandler

import pytest

pytestmark = pytest.mark.unit

from client.app.logging_setup import setup_logging, get_log_path, tail_log


@pytest.fixture(autouse=True)
def _reset_root_logger():
    """每个测试前清空根 logger 所有 handler，测试后恢复原状"""
    root = logging.getLogger()
    orig_handlers = root.handlers[:]
    orig_level = root.level
    yield
    root.handlers = orig_handlers
    root.level = orig_level


class TestSetupLogging:
    """setup_logging 基础配置"""

    def test_returns_log_file_path(self, tmp_path):
        """返回日志文件的绝对路径"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        result = setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "test.log",
                                    "max_bytes": 1024, "backup_count": 1, "console": False})
        assert isinstance(result, Path)
        assert result.name == "test.log"
        assert result.parent == log_dir

    def test_root_level_set(self, tmp_path):
        """根 logger 级别应被设置为配置值"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "WARNING", "dir": str(log_dir), "file": "t.log",
                           "max_bytes": 1024, "backup_count": 1, "console": False})
        assert logging.getLogger().level == logging.WARNING

    def test_has_rotating_file_handler(self, tmp_path):
        """根 logger 应包含 RotatingFileHandler"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "t.log",
                           "max_bytes": 2048, "backup_count": 3, "console": False})
        rotating = [h for h in logging.getLogger().handlers
                    if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        assert rotating[0].maxBytes == 2048
        assert rotating[0].backupCount == 3

    def test_idempotent_no_duplicate_handlers(self, tmp_path):
        """幂等：二次调用不重复添加 handler"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        cfg = {"level": "INFO", "dir": str(log_dir), "file": "t.log",
               "max_bytes": 1024, "backup_count": 1, "console": False}
        setup_logging(cfg=cfg)
        n_before = len(logging.getLogger().handlers)
        setup_logging(cfg=cfg)
        n_after = len(logging.getLogger().handlers)
        assert n_after == n_before

    def test_force_rebuild(self, tmp_path):
        """force=True 清空重建 handler"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        cfg = {"level": "INFO", "dir": str(log_dir), "file": "t.log",
               "max_bytes": 1024, "backup_count": 1, "console": False}
        setup_logging(cfg=cfg)
        n_before = len(logging.getLogger().handlers)
        setup_logging(cfg=cfg, force=True)
        n_after = len(logging.getLogger().handlers)
        # force 后 handler 数量不变（先清后加）
        assert n_after == n_before

    def test_writes_to_file(self, tmp_path):
        """日志应实际写入文件"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "w.log",
                           "max_bytes": 1024, "backup_count": 1, "console": False})
        logging.getLogger("test_write").info("hello log")
        log_file = log_dir / "w.log"
        assert log_file.exists()
        content = log_file.read_text(encoding="utf-8")
        assert "hello log" in content

    def test_log_line_format_has_pipe_separator(self, tmp_path):
        """日志行格式应包含管道符分隔"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "f.log",
                           "max_bytes": 4096, "backup_count": 1, "console": False})
        logging.getLogger("test_fmt").info("format check")
        lines = (log_dir / "f.log").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) >= 1
        # 格式: time | LEVEL | name | thread | message
        assert " | " in lines[0]

    def test_console_handler_added_when_enabled(self, tmp_path):
        """console=True 时应添加 StreamHandler"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "c.log",
                           "max_bytes": 1024, "backup_count": 1, "console": True})
        from logging import StreamHandler
        stream = [h for h in logging.getLogger().handlers if isinstance(h, StreamHandler)
                  and not isinstance(h, RotatingFileHandler)]
        assert len(stream) >= 1


class TestGetLogPath:
    """get_log_path"""

    def test_returns_path_after_setup(self, tmp_path):
        """setup 后 get_log_path 返回有效路径"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "INFO", "dir": str(log_dir), "file": "gp.log",
                           "max_bytes": 1024, "backup_count": 1, "console": False})
        assert get_log_path() == log_dir / "gp.log"


class TestTailLog:
    """tail_log 读取与过滤"""

    @pytest.fixture
    def log_file(self, tmp_path):
        """写入多条不同级别的测试日志"""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        setup_logging(cfg={"level": "DEBUG", "dir": str(log_dir), "file": "tail.log",
                           "max_bytes": 65536, "backup_count": 1, "console": False})
        logger = logging.getLogger("tail_src")
        logger.debug("debug line one")
        logger.info("info line alpha")
        logger.warning("warning line bravo")
        logger.error("error line charlie")
        logger.info("info line delta")
        return log_dir / "tail.log"

    def test_returns_dict_structure(self, log_file):
        """返回 {lines, next, total} 结构"""
        result = tail_log()
        assert "lines" in result
        assert "next" in result
        assert "total" in result
        assert isinstance(result["lines"], list)

    def test_all_lines_when_no_filter(self, log_file):
        """无过滤时返回全部行"""
        result = tail_log()
        assert len(result["lines"]) == 5
        assert result["total"] == 5

    def test_level_filter(self, log_file):
        """level 过滤只返回匹配级别"""
        result = tail_log(level="ERROR")
        assert len(result["lines"]) == 1
        assert "error line charlie" in result["lines"][0]

    def test_keyword_filter(self, log_file):
        """keyword 子串过滤"""
        result = tail_log(keyword="alpha")
        assert len(result["lines"]) == 1
        assert "alpha" in result["lines"][0]

    def test_limit(self, log_file):
        """limit 取尾部 N 条"""
        result = tail_log(limit=2)
        assert len(result["lines"]) == 2
        assert "delta" in result["lines"][-1]

    def test_after_skip(self, log_file):
        """after 参数跳过前 N 行"""
        result = tail_log(after=3)
        assert result["total"] == 5
        # after=3 应返回第 4、5 行（共 2 行）
        assert len(result["lines"]) == 2

    def test_after_beyond_total_returns_reset(self, log_file):
        """after > 实际行数（轮转场景）返回 next=0 让前端清屏"""
        result = tail_log(after=100)
        assert result["next"] == 0

    def test_combined_filters(self, log_file):
        """level + keyword + limit 组合过滤"""
        # 写一条 info + 特定关键词
        result = tail_log(level="INFO", keyword="delta", limit=10)
        assert len(result["lines"]) == 1
        assert "delta" in result["lines"][0]
