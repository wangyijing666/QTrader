"""定时任务执行历史存储 — MySQL `task_run_history` 表的读写封装

记录每次定时任务手动/定时触发的完整生命周期：
- 触发开始：start_run 插入一条 status=running 记录（started_at）
- 结束：finish_run 更新 finished_at 与终态（completed/cancelled/failed）+ 结果/错误
- 查询：query_history 按任务/数量倒序返回

表结构见 `Mysql/QTrader.sql`；运行时惰性建表保证表存在（服务重启不丢历史）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable, Optional

from client.services.db_pool import get_connection, execute_query, execute_write

logger = logging.getLogger(__name__)

RETIRED_TASK_KEYS = ("factor_cache", "kline_probe", "kline")
# 旧版财务整轮跳过曾写成 completed；数字 1 只表示有一个标的无财报。
FINANCIAL_NOT_LEGACY_SKIP_SQL = (
    "NOT (task_key='financial' AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT("
    "IF(JSON_VALID(result), result, '{}'), '$.skipped')), '')='true' "
    "AND JSON_TYPE(JSON_EXTRACT(IF(JSON_VALID(result), result, '{}'), '$.skipped'))='BOOLEAN')"
)
# 旧宏观任务可能把含失败子项的汇总写成 completed。
MACRO_NOT_LEGACY_FAILURE_SQL = "NOT (task_key='macro' AND (" + " OR ".join(
    f"COALESCE(JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(result), result, '{{}}'), '$.{key}')), '') = '-1'"
    for key in ("cpi", "ppi", "pmi", "m2", "social_financing", "lpr", "bond_yield")
) + "))"
# 运行范围和结果来自已有的历史 JSON，兼容此前未记录范围的整项采集。
_RESULT_JSON = "IF(JSON_VALID(result), result, '{}')"
FULL_COLLECTION_SUCCESS_SQL = (
    "status='completed' AND finished_at IS NOT NULL "
    f"AND JSON_CONTAINS_PATH({_RESULT_JSON}, 'one', '$.scope') = 0 "
    f"AND {FINANCIAL_NOT_LEGACY_SKIP_SQL} AND {MACRO_NOT_LEGACY_FAILURE_SQL} "
    f"AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT({_RESULT_JSON}, '$.cancelled')), '') NOT IN ('true', '1') "
    f"AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT({_RESULT_JSON}, '$.rate_limited')), '') <> 'true' "
    "AND " + " AND ".join(
        f"COALESCE(JSON_EXTRACT({_RESULT_JSON}, '$.{key}') + 0, 0) = 0"
        for key in ("failed", "failed_days", "sources_failed")
    )
    + f" AND (task_key <> 'report' OR JSON_CONTAINS_PATH({_RESULT_JSON}, 'one', '$.published') = 1)"
)
DAILY_IMPORT_HISTORY_SQL = (
    "task_key <> 'tdx_import' OR 'daily' IN ("
    f"JSON_UNQUOTE(JSON_EXTRACT({_RESULT_JSON}, '$.mode')), "
    f"JSON_UNQUOTE(JSON_EXTRACT({_RESULT_JSON}, '$.daily.mode')))"
)

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_run_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    task_key VARCHAR(50) NOT NULL COMMENT '任务 key',
    task_name VARCHAR(50) COMMENT '任务名称',
    status VARCHAR(20) NOT NULL COMMENT 'running/completed/cancelled/failed/postponed/skipped',
    started_at DATETIME NOT NULL COMMENT '触发开始时间',
    finished_at DATETIME COMMENT '结束时间',
    result TEXT COMMENT '执行结果 JSON',
    error TEXT COMMENT '错误信息',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    KEY idx_task_history_key (task_key),
    KEY idx_task_history_started (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='定时任务执行历史'
"""


def ensure_table() -> None:
    """惰性建表（幂等）"""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(CREATE_TABLE_SQL)
        conn.commit()
        cur.close()
    finally:
        conn.close()


def start_run(task_key: str, task_name: str, *,
              metadata: Optional[dict[str, Any]] = None) -> int:
    """插入运行记录；任务有目标日期等已知信息时可同时保存。"""
    ensure_table()
    metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata is not None else None
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO task_run_history (task_key, task_name, status, started_at, result) "
            "VALUES (%s, %s, 'running', NOW(), %s)",
            (task_key, task_name, metadata_json),
        )
        conn.commit()
        rid = int(cur.lastrowid)
        cur.close()
        return rid
    finally:
        conn.close()


def record_skipped_run(task_key: str, task_name: str, checked_at: datetime,
                       result: dict[str, Any]) -> None:
    """直接记下调度检查的跳过结果，不创建运行中的任务记录。"""
    ensure_table()
    checked = checked_at.replace(tzinfo=None)
    execute_write(
        "INSERT INTO task_run_history (task_key, task_name, status, started_at, finished_at, result) "
        "VALUES (%s, %s, 'skipped', %s, %s, %s)",
        (task_key, task_name, checked, checked, json.dumps(result, ensure_ascii=False)),
    )


def finish_run(run_id: int, status: str,
               result: Optional[dict[str, Any]] = None, error: Optional[str] = None) -> None:
    """更新结束时间与终态/结果/错误"""
    result_json = json.dumps(result, ensure_ascii=False, default=str) \
        if result is not None else None
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE task_run_history SET status=%s, finished_at=NOW(), "
            "result=%s, error=%s WHERE id=%s",
            (status, result_json, error, run_id),
        )
        conn.commit()
        cur.close()
    finally:
        conn.close()


def record_daemon_run(task_key: str, task_name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """daemon 定时触发的采集：写入历史记录（start → 执行 → finish）

    供各采集器定时守护线程（_loop/_collect_round）复用，使每日自动采集
    也进入 task_run_history，卡片/历史可完整反映定时与手动两类采集。

    Args:
        task_key / task_name: 任务标识（与任务中心注册表一致）
        fn: 无参采集函数，返回结果 dict（含 cancelled 字段时标记中断）

    Returns:
        fn 的返回结果；历史写入失败不阻断采集（直接执行 fn 并返回）
    """
    try:
        rid = start_run(task_key, task_name)
    except Exception:
        return fn()
    try:
        result = fn()
        cancelled = bool((result or {}).get("cancelled")) \
            if isinstance(result, dict) else False
        finish_run(rid, "cancelled" if cancelled else "completed", result=result)
        return result
    except Exception as e:
        finish_run(rid, "failed", error=str(e))
        raise


def reconcile_orphan_runs(note: str = "进程重启，采集未正常结束") -> int:
    """把遗留的 running 记录收敛为 cancelled（启动时调用）

    背景：0 号实例被强杀/重启时，正在采集的 run 不会执行 finish_run，历史表里会
    永久留下 status=running 且 finished_at 为 NULL 的孤儿行。前端据此会一直显示
    「运行中」（实测 2026-09-23 新闻采集被重启打断后即如此），与真实状态矛盾。

    本函数将所有未结束的 running 行标记为 cancelled 并写入说明。幂等：重复调用
    第二次影响 0 行（因为已无 running 行）。

    Returns:
        被修正的行数。
    """
    ensure_table()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE task_run_history SET status='cancelled', finished_at=NOW(), "
            "error=COALESCE(error, %s) WHERE status='running' AND finished_at IS NULL",
            (note,),
        )
        conn.commit()
        affected = int(cur.rowcount or 0)
        cur.close()
        if affected:
            logger.warning("[TASK] 启动清理孤儿采集记录: %d 条 running → cancelled", affected)
        return affected
    finally:
        conn.close()


def _serialize_history_row(row: dict[str, Any]) -> dict[str, Any]:
    """转换时间与结果字段，并识别旧版财务整轮跳过。"""
    for field in ("started_at", "finished_at"):
        if row.get(field):
            row[field] = str(row[field])
    if row.get("result"):
        try:
            row["result"] = json.loads(row["result"])
        except (TypeError, ValueError):
            pass
    if (row["task_key"] == "financial" and row["status"] == "completed"
            and isinstance(row["result"], dict) and row["result"].get("skipped") is True):
        row["status"] = "skipped"
    return row


def query_latest_collection_attempts(keys: list[str]) -> dict[str, dict[str, Any]]:
    """每项只取最近一条结束记录。日线只取与日线相关的导入。"""
    placeholders = ", ".join(["%s"] * len(keys))
    rows = execute_query(
        "SELECT id, task_key, task_name, status, started_at, finished_at, result, error FROM task_run_history "
        f"WHERE id IN (SELECT MAX(id) FROM task_run_history WHERE task_key IN ({placeholders}) "
        f"AND status <> 'running' AND ({DAILY_IMPORT_HISTORY_SQL}) GROUP BY task_key)",
        tuple(keys),
    )
    return {row["task_key"]: _serialize_history_row(row) for row in rows}


def query_history(task_key: Optional[str] = None, limit: int = 50,
                  include_retired: bool = False) -> list[dict[str, Any]]:
    """查询执行历史（按 id 倒序）

    Args:
        task_key: 按任务过滤；None 返回当前任务全部
        limit: 最多条数
        include_retired: 是否包含已下线任务的噪音记录；显式传 task_key 时不受此限

    Returns:
        [{"id", "task_key", "task_name", "status", "started_at", "finished_at",
          "result"(dict|None), "error"}]
    """
    sql = ("SELECT id, task_key, task_name, status, started_at, finished_at, "
           "result, error FROM task_run_history")
    params: list[Any] = []
    if task_key:
        sql += " WHERE task_key=%s"
        params.append(task_key)
    elif not include_retired:
        placeholders = ",".join(["%s"] * len(RETIRED_TASK_KEYS))
        sql += f" WHERE task_key NOT IN ({placeholders})"
        params.extend(RETIRED_TASK_KEYS)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(limit)
    return [_serialize_history_row(row) for row in execute_query(sql, tuple(params))]


def query_latest_report_backfill(kind: str) -> dict[str, Any] | None:
    """按报表品种读取最后一次已结束的补全及逐日结果。"""
    rows = execute_query(
        "SELECT id, task_key, task_name, status, started_at, finished_at, result, error "
        "FROM task_run_history WHERE task_key='report_backfill' AND status <> 'running' "
        f"AND JSON_UNQUOTE(JSON_EXTRACT({_RESULT_JSON}, '$.scope.report_kind')) = %s "
        "ORDER BY id DESC LIMIT 1",
        (kind,),
    )
    return _serialize_history_row(rows[0]) if rows else None
