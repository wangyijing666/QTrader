"""
pytest 配置：确保项目根目录在 sys.path 中 + MySQL 测试库隔离 + 测试分类标记

统一把 MySQL 连接指向独立的 QTrader_test 库（在任何 db_config import 之前设置
QTRADER_SQL_DB 环境变量），避免测试污染生产 QTrader 库；session 启动时自动建库。
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# qmt_collect 提供 db_config（MySQL 连接配置），显式加入避免依赖 import 顺序
QMT_COLLECT_DIR = ROOT.parent / "qmt_collect"
if str(QMT_COLLECT_DIR) not in sys.path:
    sys.path.insert(0, str(QMT_COLLECT_DIR))

# 测试统一走隔离库（在 db_config 首次 import 前设置）
#
# 六轮 I-C1：原实现是 `TEST_DB = os.environ.get("QTRADER_SQL_DB", "QTrader_test")`
# 然后写回同名变量 —— **恒等赋值，等于没有隔离**。db_config 的取值优先级是
# 「系统环境变量 > .env > 默认值」，所以只要 shell 里导出过
# `QTRADER_SQL_DB=QTrader`（或将来有人这么导出），整个测试套件就会连**生产库**，
# 而 session fixture 会在生产库上跑 `local_db.ensure_schema()`（内含真实
# UPDATE sim_position ... / ALTER TABLE / DELETE 去重）。此处强制覆盖，不再读环境。
TEST_DB = "QTrader_test"
os.environ["QTRADER_SQL_DB"] = TEST_DB


@pytest.fixture(autouse=True)
def _isolate_pattern_scan_persist():
    """全局关闭「形态雷达」的 MySQL 持久化缓存 + 清空进程内缓存

    形态扫描结果按交易日落库（pattern_scan_cache）；测试若不隔离，用例会读到
    上一次运行写入的陈旧结果，导致断言随机失败。生产仍走三级缓存。
    """
    try:
        from client.services.pattern_scanner import set_persist_enabled, clear_caches
        set_persist_enabled(False)
        clear_caches()
    except Exception:  # noqa: BLE001 — 模块不可用时不影响其它用例
        pass
    # 账户查询 SWR 缓存同样需要隔离（否则用例间读到上一条 mock 的数据）
    try:
        from client.app.account_api import invalidate_cache
        invalidate_cache()
    except Exception:  # noqa: BLE001
        pass
    yield
    try:
        from client.services.pattern_scanner import clear_caches
        clear_caches()
    except Exception:  # noqa: BLE001
        pass
    try:
        from client.app.account_api import invalidate_cache
        invalidate_cache()
    except Exception:  # noqa: BLE001
        pass


def pytest_configure(config):
    """注册自定义标记"""
    config.addinivalue_line(
        "markers", "unit: 纯单元测试（不依赖外部资源，mock所有依赖）"
    )
    config.addinivalue_line(
        "markers", "integration: 集成测试（依赖数据库、API等外部资源）"
    )
    config.addinivalue_line(
        "markers", "e2e: 端到端测试（完整业务流程）"
    )
    config.addinivalue_line(
        "markers", "agent: Agent/LLM 弹性、健康、评测与工具治理测试"
    )


def _ensure_test_db() -> bool:
    """确保 MySQL 测试库 QTrader_test 存在（用默认 root 配置创建）

    Returns:
        bool: True 如果成功连接并创建数据库，False 如果连接失败
    """
    try:
        import pymysql
        from db_config import DB_CONFIG
        conn = pymysql.connect(host=DB_CONFIG["host"], user=DB_CONFIG["user"],
                               password=DB_CONFIG["password"], port=DB_CONFIG["port"],
                               charset="utf8mb4", connect_timeout=5)
        try:
            with conn.cursor() as cur:
                cur.execute(f"CREATE DATABASE IF NOT EXISTS `{TEST_DB}` CHARACTER SET utf8mb4")
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def _ensure_daily_kline_table() -> None:
    """测试库补齐 `trade_stock_daily`（采集表，不由 `ensure_schema` 建）

    模拟盘历史重演 / K 线 end_date 等用例需读该表；生产由采集器与
    `Mysql/QTrader.sql` 维护，测试库仅补最小结构（字段名/唯一键与生产一致）。
    """
    from client.services.local_db import get_db
    get_db("live").execute_update(
        "CREATE TABLE IF NOT EXISTS trade_stock_daily ("
        "id INT AUTO_INCREMENT PRIMARY KEY, "
        "stock_code VARCHAR(20) NOT NULL, "
        "trade_date DATE NOT NULL, "
        "open_price DECIMAL(10,2), high_price DECIMAL(10,2), "
        "low_price DECIMAL(10,2), close_price DECIMAL(10,2), "
        "volume BIGINT, amount DECIMAL(20,2), turnover_rate DECIMAL(10,4), "
        "data_source VARCHAR(20) NOT NULL DEFAULT 'qmt_http', "
        "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
        "UNIQUE KEY idx_stock_daily_code_date (stock_code, trade_date), "
        "KEY idx_stock_daily_date (trade_date)) "
        "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


def _ensure_trade_stock_table() -> None:
    """测试库补齐 `trade_stock`（股票名称字典，挂载清单展示层补名用）

    `sim_engine._load_rows` 对清单 SQL LEFT JOIN 该表补中文名；生产由
    新闻采集/形态雷达等维护名称，测试库仅补最小结构（字段与 QTrader.sql 一致）。
    """
    from client.services.local_db import get_db
    get_db("live").execute_update(
        "CREATE TABLE IF NOT EXISTS trade_stock ("
        "stock_code VARCHAR(20) PRIMARY KEY, "
        "stock_name VARCHAR(50), "
        "exchange VARCHAR(10), "
        "industry VARCHAR(50), "
        "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP) "
        "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


@pytest.fixture(scope="session", autouse=True)
def _mysql_test_db():
    """session 级：确保 MySQL 测试库存在并建齐业务表（含模拟盘新表与迁移）

    **生产库硬护栏**：任何时候解析出的库名不是 `*_test`，直接终止本次测试会话。
    仅靠环境变量覆盖是不够的（历史上 `os.environ` 里的生产库名会赢），
    而这里要跑 `ensure_schema()`（真实 DDL + UPDATE + DELETE），一旦连错库
    就是不可逆的数据破坏。
    """
    import db_config as _dbc

    resolved = str(_dbc.DB_CONFIG.get("database") or "")
    if not resolved.endswith("_test"):
        pytest.exit(
            f"拒绝在非测试库上运行：解析到 database={resolved!r}（应为 *_test）。"
            f"请清理 shell/.env 中的 QTRADER_SQL_DB 后重跑。",
            returncode=3,
        )

    if _ensure_test_db():
        from client.services.local_db import LocalDB
        LocalDB().ensure_schema()
        _ensure_daily_kline_table()
        _ensure_trade_stock_table()
        # 新闻关联表依赖采集主表，沿用发布脚本中的完整建表语句。
        from client.services.local_db import get_db
        schema = (ROOT.parent / "Mysql" / "QTrader.sql").read_text(encoding="utf-8")
        start = schema.index("CREATE TABLE IF NOT EXISTS trade_stock_news (")
        get_db("live").execute_update(schema[start:schema.index(";", start)])
        from client.services.tdx_import_service import ensure_tdx_schema
        ensure_tdx_schema()
        # 归档日志跨用例会互相污染（同一 session_id 被判为已处理），每次会话从空表开始。
        from client.services.local_db import get_db
        get_db("live").execute_update("DELETE FROM agent_memory_archive_log")
    yield


@pytest.fixture(autouse=True)
def _isolate_memory_auto_archive(monkeypatch):
    """测试环境关闭「对话后自动归档」。

    2026-12-12 起 `memory.auto_archive` 默认 true。若不隔离，所有对话类测试都会在
    后台真实调用归档判官（LLM + 写入测试库），既拖慢套件又让归档日志跨用例串味。
    需要测试开关本身的用例可在此 fixture 之后自行 monkeypatch `app_config.section`。
    """
    from client.services import app_config

    original = app_config.section

    def _section(name: str):
        section = original(name)
        if name == "memory" and isinstance(section, dict):
            return {**section, "auto_archive": False}
        return section

    monkeypatch.setattr(app_config, "section", _section)
    # 预算按真实小时/日统计，测试库会被大量归档用例打满；默认放开，
    # 需要验证预算的用例在自己的 monkeypatch 里再覆盖为 False。
    try:
        from client.services import agent_memory

        monkeypatch.setattr(agent_memory, "archive_budget_available", lambda: True)
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _isolate_scan_cache():
    """每个测试前后清空全市场扫描缓存，保证测试隔离

    scan_cached 装饰器使用模块级共享缓存（同 key 跨实例复用），
    单测多次调用同一扫描方法会互相污染，故每次用例前清空。
    """
    from client.services.scan_cache import _SCAN_CACHE
    _SCAN_CACHE.clear()
    yield
    _SCAN_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolate_signal_kline_cache():
    """每个测试前后清空 signal_runner 的 K 线短缓存

    六轮 P2-3：同 (code, period, count) 的 K 线在 10s 内复用，避免一次持仓
    计划生成对同一只股票拉 9 次。测试里 mock 的 K 线会因此串味，故需隔离。
    """
    try:
        from client.services.signal_runner import _reset_kline_cache
    except ImportError:      # pragma: no cover — 模块被裁剪时跳过
        yield
        return
    _reset_kline_cache()
    yield
    _reset_kline_cache()
