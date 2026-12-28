"""定时任务执行历史存储测试（task_history_storage）

覆盖：
- start_run 插入 running 记录（返回 id、started_at）
- finish_run 更新终态（completed/cancelled/failed）+ 结束时间 + 结果/错误
- query_history 按 id 倒序 + 按任务过滤 + result JSON 解析

经 conftest 隔离到 QTrader_test 库。
"""
from datetime import date, datetime

import pytest

pytestmark = pytest.mark.e2e

from client.services.task_history_storage import (
    start_run, finish_run, query_history, ensure_table, record_daemon_run, record_skipped_run,
)
from qmt_collect.db_config import get_connection


@pytest.fixture(autouse=True)
def _clean_history():
    """每个用例前后清空历史表，保证隔离"""
    ensure_table()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM task_run_history")
        conn.commit()
        cur.close()
    finally:
        conn.close()
    yield
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM task_run_history")
        conn.commit()
        cur.close()
    finally:
        conn.close()


class TestHistoryStorage:
    def test_old_financial_skip_does_not_refresh_inventory_or_gap_check(self) -> None:
        from client.services.data_gap_alert import _last_task_success
        from client.services.data_inventory import _last_success_map
        from client.services.db_pool import execute_query

        rows = [
            ("financial", "completed", "2026-11-02 07:00:00", "2026-11-02 07:03:00",
             '{"collected": 8, "skipped": 1}'),
            ("financial", "completed", "2026-11-09 07:00:00", "2026-11-09 07:00:01", '{"skipped": true}'),
        ]
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO task_run_history(task_key,status,started_at,finished_at,result) VALUES (%s,%s,%s,%s,%s)",
                    rows,
                )
            conn.commit()
        finally:
            conn.close()
        assert query_history("financial")[0]["status"] == "skipped"
        assert _last_success_map(execute_query)["financial"] == ("2026-11-02 07:00:00", "2026-11-02 07:03:00")
        assert _last_task_success(execute_query, "financial") == date(2026, 11, 2)

    def test_collection_latest_attempt_and_full_success_have_different_scopes(self) -> None:
        """单次补采的完成和失败可查，完整采集时间只取已完成的全范围记录。"""
        from client.services.data_gap_alert import _last_task_success
        from client.services.data_inventory import _last_success_map
        from client.services.db_pool import execute_query, execute_write
        from client.services.task_history_storage import query_latest_collection_attempts

        complete = start_run("calendar", "财经日历")
        finish_run(complete, "completed", {"checked_days": 38})
        execute_write(
            "UPDATE task_run_history SET started_at=%s, finished_at=%s WHERE id=%s",
            ("2026-11-30 23:59:00", "2026-12-01 00:00:01", complete),
        )
        scoped = start_run("calendar", "财经日历")
        finish_run(scoped, "completed", {"scope": {"start_date": "2026-12-01", "end_date": "2026-12-01"}})
        failed = start_run("calendar", "财经日历")
        finish_run(failed, "failed", {"checked_days": 37}, "一天未核对")
        start_run("calendar", "财经日历")

        daily = start_run("tdx_import", "通达信")
        finish_run(daily, "skipped", {"mode": "daily", "reason": "通达信未运行"})
        minute = start_run("tdx_import", "通达信")
        finish_run(minute, "completed", {"mode": "minute"})

        attempts = query_latest_collection_attempts(["calendar", "tdx_import"])
        assert attempts["calendar"]["id"] == failed
        assert attempts["tdx_import"]["id"] == daily
        assert _last_success_map(execute_query)["calendar"] == ("2026-11-30 23:59:00", "2026-12-01 00:00:01")
        assert _last_task_success(execute_query, "calendar") == date(2026, 11, 30)

    def test_calendar_reports_scheduled_skip_and_actual_backfill_range(self) -> None:
        """跳过记录与之后的手动批次并存，分钟线历史不混进日线结果。"""
        from client.services.data_center import read_kline_imports

        target = date(2026, 11, 13)
        checked_at = datetime(2026, 11, 13, 17)
        record_skipped_run("tdx_import", "通达信文件导入", checked_at, {
            "mode": "daily", "trigger": "scheduled", "target_date": target.isoformat(),
            "reason_code": "tdx_not_running", "reason": "通达信未运行，未启动导入",
        })
        manual = start_run("tdx_import", "通达信文件导入", metadata={"mode": "all", "trigger": "manual"})
        finish_run(manual, "failed", result={
            "mode": "all", "trigger": "manual",
            "daily": {
                "mode": "daily", "min_date": "2026-11-12", "max_date": "2026-11-13",
                "rows_inserted": 14800, "failed_codes": 0,
            },
            "minute": {"mode": "minute", "failed_codes": 3},
        }, error="分钟线处理失败")
        minute = start_run("tdx_import", "通达信文件导入", metadata={"mode": "minute"})
        finish_run(minute, "completed", result={
            "mode": "minute", "min_date": target.isoformat(), "max_date": target.isoformat(),
        })

        imports = read_kline_imports(target)
        assert {row["status"] for row in imports} == {"completed", "skipped"}
        assert len(imports) == 2
        skip = next(row for row in imports if row["status"] == "skipped")
        assert skip["matched_by"] == "target"
        assert skip["started_at"] == skip["finished_at"] == "2026-11-13 17:00:00"
        assert skip["reason"] == "通达信未运行，未启动导入"
        batch = next(row for row in imports if row["status"] == "completed")
        assert (batch["matched_by"], batch["rows_inserted"], batch["reason"]) == ("batch", 14800, None)

    def test_calendar_reports_exact_day_results_from_gap_import(self) -> None:
        """一次补录保留逐日结果，整批失败不覆盖已补齐日期的状态。"""
        from client.services.data_center import read_kline_imports

        run_id = start_run("tdx_import", "通达信文件导入")
        finish_run(run_id, "failed", result={
            "mode": "daily", "trigger": "manual", "gap_month": "2026-11",
            "day_results": {
                "2026-11-18": {"status": "completed", "rows_inserted": 7290},
                "2026-11-20": {"status": "postponed", "reason": "通达信文件仍在写入"},
            },
        }, error="1 天未补齐")

        completed = read_kline_imports(date(2026, 11, 18))
        between = read_kline_imports(date(2026, 11, 19))
        postponed = read_kline_imports(date(2026, 11, 20))

        assert [(entry["id"], entry["status"], entry["rows_inserted"], entry["reason"])
                for entry in completed] == [(run_id, "completed", 7290, None)]
        assert between == []
        assert [(entry["id"], entry["status"], entry["reason"])
                for entry in postponed] == [(run_id, "postponed", "通达信文件仍在写入")]

    def test_start_run_inserts_running(self):
        """start_run 插入 running 记录并返回 id"""
        rid = start_run("tdx_import", "通达信文件导入")
        assert isinstance(rid, int) and rid > 0
        rows = query_history(limit=10)
        assert len(rows) == 1
        r = rows[0]
        assert r["task_key"] == "tdx_import"
        assert r["task_name"] == "通达信文件导入"
        assert r["status"] == "running"
        assert r["started_at"]  # 开始时间非空
        assert r["finished_at"] is None

    def test_finish_run_updates_completed(self):
        """finish_run 更新完成状态 + 结束时间 + 结果"""
        rid = start_run("tdx_import", "通达信文件导入")
        finish_run(rid, "completed", result={"collected": 100, "failed": 0})
        rows = query_history(limit=10)
        r = rows[0]
        assert r["status"] == "completed"
        assert r["finished_at"]  # 结束时间非空
        assert r["result"] == {"collected": 100, "failed": 0}  # JSON 已解析

    def test_finish_run_failed_with_error(self):
        """finish_run 更新失败状态 + 错误信息"""
        rid = start_run("macro", "宏观经济数据采集")
        finish_run(rid, "failed", error="boom")
        r = query_history(limit=10)[0]
        assert r["status"] == "failed"
        assert r["error"] == "boom"

    def test_query_history_desc_order_and_filter(self):
        """query_history 按 id 倒序 + 按任务过滤"""
        a = start_run("tdx_import", "通达信文件导入")
        b = start_run("macro", "宏观经济数据采集")
        c = start_run("tdx_import", "通达信文件导入")
        finish_run(a, "completed", result={"n": 1})
        finish_run(b, "cancelled")
        finish_run(c, "failed", error="x")

        all_rows = query_history(limit=10)
        assert [r["id"] for r in all_rows] == [c, b, a]  # 倒序

        import_rows = query_history(task_key="tdx_import", limit=10)
        assert [r["id"] for r in import_rows] == [c, a]
        assert all(r["task_key"] == "tdx_import" for r in import_rows)

    @pytest.mark.parametrize("key", ["factor_cache", "kline_probe", "kline"])
    def test_query_history_hides_retired_task_noise(self, key: str) -> None:
        """已下线任务默认隐藏，显式过滤或 include_retired 时可见。"""
        start_run(key, "旧任务")
        start_run("tdx_import", "通达信文件导入")

        assert [r["task_key"] for r in query_history(limit=10)] == ["tdx_import"]
        assert query_history(task_key=key, limit=10)[0]["task_key"] == key
        assert len(query_history(limit=10, include_retired=True)) == 2

    def test_query_history_limit(self):
        """limit 限制返回条数"""
        for _ in range(5):
            start_run("tdx_import", "通达信文件导入")
        rows = query_history(limit=3)
        assert len(rows) == 3


# ── daemon 定时触发历史（record_daemon_run） ─────────

class TestRecordDaemonRun:
    def test_record_completed(self):
        """fn 正常返回 → 历史 completed + 开始/结束时间 + 结果"""
        def _fn():
            return {"collected": 100, "skipped": 5}

        record_daemon_run("tdx_import", "通达信文件导入", _fn)
        rows = query_history(limit=10)
        assert rows[0]["status"] == "completed"
        assert rows[0]["result"] == {"collected": 100, "skipped": 5}
        assert rows[0]["started_at"] and rows[0]["finished_at"]

    def test_record_cancelled(self):
        """fn 返回 cancelled → 历史标记中断"""
        def _fn():
            return {"collected": 50, "cancelled": True}

        record_daemon_run("news", "全市场新闻采集", _fn)
        rows = query_history(limit=10)
        assert rows[0]["status"] == "cancelled"

    def test_record_failed_reraises(self):
        """fn 抛异常 → 历史 failed + 错误，异常向上抛出"""
        def _boom():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            record_daemon_run("report", "全市场研报采集", _boom)
        rows = query_history(limit=10)
        assert rows[0]["status"] == "failed"
        assert "boom" in (rows[0]["error"] or "")

    def test_history_failure_does_not_block(self, monkeypatch):
        """历史写入失败（start_run 抛错）不阻断采集，正常执行 fn"""
        from client.services import task_history_storage

        def _boom_history():
            raise RuntimeError("db down")

        monkeypatch.setattr(task_history_storage, "start_run", _boom_history)

        def _fn():
            return {"collected": 1}

        assert record_daemon_run("macro", "宏观经济数据采集", _fn) == {"collected": 1}


# ── 启动收敛孤儿记录（reconcile_orphan_runs） ─────────

class TestReconcileOrphanRuns:
    def test_marks_running_as_cancelled(self):
        """遗留的 running 行在启动时收敛为 cancelled（前端不再永久显示"运行中"）"""
        from client.services.task_history_storage import reconcile_orphan_runs

        rid = start_run("news", "全市场新闻采集")   # 模拟被强杀留下的孤儿行
        n = reconcile_orphan_runs()
        assert n == 1
        r = query_history(limit=10)[0]
        assert r["id"] == rid
        assert r["status"] == "cancelled"
        assert r["finished_at"]           # 补上结束时间
        assert "重启" in (r["error"] or "")

    def test_leaves_finished_rows_untouched(self):
        """已有终态（completed/failed/cancelled）的行不受影响"""
        from client.services.task_history_storage import reconcile_orphan_runs

        a = start_run("tdx_import", "通达信文件导入")
        b = start_run("macro", "宏观经济数据采集")
        finish_run(a, "completed", result={"collected": 1})
        finish_run(b, "failed", error="boom")

        assert reconcile_orphan_runs() == 0
        by_id = {r["id"]: r for r in query_history(limit=10)}
        assert by_id[a]["status"] == "completed"
        assert by_id[b]["status"] == "failed"
        assert by_id[b]["error"] == "boom"   # 原错误不被覆盖

    def test_idempotent(self):
        """重复调用第二次影响 0 行（幂等），且不覆盖已有 error"""
        from client.services.task_history_storage import reconcile_orphan_runs

        start_run("calendar", "财经日历采集")
        assert reconcile_orphan_runs() == 1
        assert reconcile_orphan_runs() == 0
        assert query_history(limit=10)[0]["status"] == "cancelled"
