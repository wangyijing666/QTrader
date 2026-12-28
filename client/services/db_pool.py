"""
数据库连接池（SQLAlchemy QueuePool + pymysql）

契约见 spec 19-DB连接池优化SPEC：
- client 侧 MySQL 读写统一走连接池，消除每次查询新建连接的 TCP 握手开销；
- qmt_collect/db_config.py（QMT 内置 Python 3.6 运行面）保持直连、零新依赖；
  本模块仅在 client 主程序（.venv，已装 SQLAlchemy）运行。
- get_conn() 返回 pymysql 原生连接语义（cursor/commit/close 完全兼容），
  close() 归还连接池；pool_pre_ping 自动检测并重建失效连接。
- execute_query() 与 db_config.execute_query 同签名（返回 list[dict]）。
"""
from __future__ import annotations

import sys
import threading
import time as _time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import QueuePool

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT / "qmt_collect") not in sys.path:
    sys.path.insert(0, str(_ROOT / "qmt_collect"))
from db_config import DB_CONFIG  # noqa: E402

_engine: Optional[Engine] = None
_engine_lock = threading.Lock()


def _get_engine() -> Engine:
    """创建/返回 SQLAlchemy 引擎单例（QueuePool，线程安全）

    连接池配置优化（性能修复 #6）：
    - pool_size=16: 基础连接数（Flask 5-10线程 + APScheduler 7任务 + 心跳）
    - max_overflow=16: 突发时最多 32 个并发连接
    - pool_pre_ping: 自动检测并重建失效连接
    - pool_recycle=3600: 1小时回收长连接，避免 MySQL 超时断开
    - pool_timeout=30: 池满时最多等 30s（否则默认 30s 抛 QueuePool 超时）
      —— 显式声明，避免默认值随 SQLAlchemy 版本漂移

    并发注意：此前的 `if _engine is None` 是**未加锁的懒初始化**，Flask 多线程
    冷启动（首屏并发请求）可能同时创建多个 Engine，被丢弃的那个 Engine 及其
    已建连接会泄漏到 GC 才回收。改为双重检查 + 锁。
    """
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                url = "mysql+pymysql://{u}:{p}@{h}:{port}/{db}?charset=utf8mb4".format(
                    u=quote_plus(DB_CONFIG["user"]),
                    p=quote_plus(DB_CONFIG["password"]),
                    h=DB_CONFIG["host"],
                    port=DB_CONFIG["port"],
                    db=DB_CONFIG["database"],
                )
                _engine = create_engine(
                    url,
                    poolclass=QueuePool,
                    pool_size=16,
                    max_overflow=16,
                    pool_pre_ping=True,
                    pool_recycle=3600,
                    pool_timeout=30,
                )
    return _engine


def get_conn() -> Any:
    """获取池化连接（pymysql 原生语义，close() 归还连接池）"""
    return _get_engine().raw_connection()


# 兼容别名：storage 从 db_config import get_connection 改从本模块 import，
# 函数体零改动即接入连接池（见 spec 19）。
get_connection = get_conn


@contextmanager
def transaction(conn: Any) -> Iterator[Any]:
    """在单个连接上提交全部语句，任一步失败则回滚并归还连接。"""
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def rows_as_dicts(cur: Any) -> list[dict[str, Any]]:
    """把普通游标查询结果转为 dict 列表（模拟 pymysql DictCursor 语义）"""
    cols: list[str] = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def execute_query(sql: str, params: Optional[tuple[Any, ...]] = None) -> list[dict[str, Any]]:
    """执行查询，返回字典列表（与 db_config.execute_query 语义一致）

    写操作（INSERT/UPDATE/DELETE）自动 commit。

    注意：逐行 dict(zip(cols, r)) 在大结果集（10 万行+）上开销显著
    （实测 100 万行 ≈ 10s 额外开销）；批量取数请用 fetch_records()。
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            # 写操作自动提交
            if not sql.strip().upper().startswith("SELECT"):
                conn.commit()
            return rows_as_dicts(cur)
    finally:
        conn.close()


def fetch_records(sql: str, params: Optional[tuple[Any, ...]] = None) -> tuple[list[str], list[tuple]]:
    """批量取数快通道：普通游标 + 元组行，不构造 dict

    适用全市场级大结果集（行情/形态扫描等）。实测同一条 40 万行查询：
    本函数 7.6s vs execute_query 11.2s（省去 40 万次 dict 构造）。

    Returns:
        (columns, rows)：列名列表 + 元组行列表；可直接喂给
        pd.DataFrame.from_records(rows, columns=columns)
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            cols: list[str] = [d[0] for d in cur.description] if cur.description else []
            return cols, list(cur.fetchall())
    finally:
        conn.close()


def execute_write(sql: str, params: Optional[tuple[Any, ...]] = None) -> int:
    """执行写操作并提交，返回影响行数"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            n = cur.execute(sql, params or ())
            conn.commit()
            return int(n)
    finally:
        conn.close()


# ── 高频聚合查询缓存（性能优化：避免采集/扫描任务重复全索引扫描） ──

_aggregate_cache: dict[str, tuple[float, list[str]]] = {}
_aggregate_lock = threading.Lock()
_ALL_CODES_TTL = 300.0    # 全市场代码列表缓存 5 分钟


def get_all_stock_codes_cached(ttl: float = _ALL_CODES_TTL) -> list[str]:
    """全市场股票代码列表（trade_stock_daily DISTINCT，5 分钟 TTL 缓存）

    news/report 等采集与扫描任务每秒都在用同一全量列表，
    每次全索引扫描纯属浪费；改为进程级 TTL 缓存（锁保护，线程安全）。
    注意：DISTINCT 查询走 idx_stock_daily_code_date 二级索引（MySQL 8
    index_skip_scan），首次 ~百毫秒级，缓存主要消除"每次采集任务重复扫"。
    """
    now = _time.monotonic()
    with _aggregate_lock:
        item = _aggregate_cache.get("all_codes")
        if item and now - item[0] < ttl:
            return list(item[1])
    rows = execute_query("SELECT DISTINCT stock_code FROM trade_stock_daily")
    codes: list[str] = sorted(r["stock_code"] for r in rows) if rows else []
    with _aggregate_lock:
        _aggregate_cache["all_codes"] = (_time.monotonic(), codes)
    return codes
