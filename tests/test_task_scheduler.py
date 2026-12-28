"""
测试定时任务调度统一（task_scheduler）— spec 20

契约：
- APScheduler BackgroundScheduler 集中注册 7 采集 + 模拟盘 tick + 缓存预热；
- 定时触发与手动触发共用 task_registry.run_task（= trigger_task）；
- misfire_grace_time + coalesce 处理错失窗口与积压合并；
- 心跳线程不纳入调度器。
"""
from datetime import datetime, timedelta

import pytest

pytestmark = pytest.mark.unit

from client.services import task_scheduler
from client.services.task_registry import TASKS, run_task, trigger_task


@pytest.fixture(autouse=True)
def _fresh_scheduler():
    """每个用例前后重置调度器（避免跨用例残留 job）"""
    task_scheduler.shutdown_scheduler()
    yield
    task_scheduler.shutdown_scheduler()


def _cron_ranges(job, name: str):
    """取 cron trigger 指定字段的 (first, last) 区间列表（hour/day_of_week 等）"""
    f = [x for x in job.trigger.fields if x.name == name][0]
    return [(e.first, e.last) for e in f.expressions]


class TestRunTaskAlias:
    """run_task 契约别名"""

    def test_run_task_is_trigger_task(self):
        """run_task 与 trigger_task 同一对象（共用执行路径）"""
        assert run_task is trigger_task


class TestRegisterJobs:
    """start_scheduler 注册全部定时任务"""

    def test_registers_all_collect_jobs(self):
        """仅自动任务注册 cron，job id 与注册表 key 一致。"""
        task_scheduler.start_scheduler()
        jobs = {j.id for j in task_scheduler.get_scheduler().get_jobs()}
        for t in TASKS:
            if t["schedule"] == "仅手动触发" or t.get("trigger_after"):
                assert t["key"] not in jobs
                continue
            assert t["key"] in jobs, f"缺少采集任务 job: {t['key']}"

    def test_prewarm_registered(self):
        """缓存预热（date 单次）注册"""
        task_scheduler.start_scheduler()
        sched = task_scheduler.get_scheduler()
        assert sched.get_job("prewarm") is not None

    def test_memory_maintenance_registered(self):
        """记忆维护（spec 135）每日 03:30 注册，不依赖对话触发。"""
        task_scheduler.start_scheduler()
        job = task_scheduler.get_scheduler().get_job("memory_maintenance")
        assert job is not None
        trigger = str(job.trigger)
        assert "hour='3'" in trigger and "minute='30'" in trigger

    def test_job_params_misfire_and_coalesce(self):
        """采集 job 均带 misfire_grace_time=60 + coalesce=True（错失补跑/积压合并）"""
        task_scheduler.start_scheduler()
        for t in TASKS:
            if t["schedule"] == "仅手动触发" or t.get("trigger_after"):
                continue
            job = task_scheduler.get_scheduler().get_job(t["key"])
            assert job.misfire_grace_time == 60, t["key"]
            assert job.coalesce is True, t["key"]

    def test_news_is_manual_only(self) -> None:
        """全市场新闻保留手动入口，不注册定时任务。"""
        task_scheduler.start_scheduler()
        assert task_scheduler.get_scheduler().get_job("news") is None
        assert next(t for t in TASKS if t["key"] == "news")["schedule"] == "仅手动触发"

    def test_research_tactics_does_not_register_live_job(self) -> None:
        """已归档的做 T 研究不能注册盘中自动提醒。"""
        scheduler = task_scheduler.start_scheduler()
        assert scheduler.get_job("intraday_tactics") is None
        assert scheduler.get_job("sim_intraday") is not None

    def test_watch_fast_news_has_separate_non_overlapping_job(self) -> None:
        """关注快讯单独调度，单实例执行，不复用全市场新闻任务。"""
        from client.services.fast_news import backfill_fast_news_gaps, collect_fast_news_tick

        scheduler = task_scheduler.start_scheduler()
        job = scheduler.get_job("watch_fast_news")
        backfill = scheduler.get_job("watch_fast_news_backfill")
        assert backfill is not None and backfill.func is backfill_fast_news_gaps
        assert backfill.max_instances == 1

        assert job is not None and job.func is collect_fast_news_tick
        assert job.max_instances == 1


def test_sim_close_scheduled_before_closing_auction(monkeypatch: pytest.MonkeyPatch) -> None:
    """只检查注册信息，不启动后台任务。错失整分钟后不补跑实时尾盘撮合。"""
    from client.services.market_quote_time import BEIJING

    with monkeypatch.context() as setup:
        setup.setattr(task_scheduler, "_scheduler", None)
        setup.setattr(task_scheduler.BackgroundScheduler, "start", lambda _: None)
        scheduler = task_scheduler.start_scheduler()
    close = scheduler.get_job("sim_daily_close")
    opening = scheduler.get_job("sim_daily_open")
    for day in (datetime(2026, 12, 21, tzinfo=BEIJING), datetime(2027, 6, 21, tzinfo=BEIJING)):
        assert opening.trigger.get_next_fire_time(None, day) == day.replace(hour=9, minute=30)
        assert close.trigger.get_next_fire_time(None, day) == day.replace(hour=14, minute=56)
    assert close.func is task_scheduler._sim_daily_tick and close.misfire_grace_time < 60
    assert close.coalesce is True and close.max_instances == 1


def test_realtime_data_jobs_cover_session_boundaries() -> None:
    """后台启动后即可按北京时间触发扩展快讯、竞价和盘中异动任务。"""
    from client.services.fast_news import collect_fast_news_tick
    from client.services.impact_news_archive import collect_impact_telegraph
    from client.services.market_auction import collect_auction_observations
    from client.services.market_monitor import collect_market_anomalies
    from client.services.market_quote_time import BEIJING

    scheduler = task_scheduler.start_scheduler()
    day = datetime(2026, 11, 27, tzinfo=BEIJING)
    for job_id, handler, scheduled_times in (
        ("watch_fast_news", collect_fast_news_tick, ((9, 0, 0), (11, 46, 0), (16, 0, 0))),
        ("impact_telegraph", collect_impact_telegraph, ((8, 30, 0), (12, 0, 0), (16, 0, 0))),
        ("auction_observations", collect_auction_observations, ((9, 15, 0), (9, 25, 0), (9, 25, 50))),
        ("market_anomalies", collect_market_anomalies, ((9, 30, 15), (13, 0, 0))),
    ):
        job = scheduler.get_job(job_id)
        assert job is not None and job.func is handler and job.max_instances == 1
        for hour, minute, second in scheduled_times:
            scheduled = day.replace(hour=hour, minute=minute, second=second)
            assert job.trigger.get_next_fire_time(None, scheduled - timedelta(seconds=1)) == scheduled


class TestSpec98Schedule:
    """通达信日K导入与其他既有采集班次。"""

    def test_tdx_daily_import_at_1700(self) -> None:
        """工作日 17:00 只注册通达信日K导入，撤下 QMT 班次。"""
        task_scheduler.start_scheduler()
        sched = task_scheduler.get_scheduler()
        job = sched.get_job("tdx_import")
        assert job is not None
        assert _cron_ranges(job, "hour") == [(17, 17)]
        assert _cron_ranges(job, "minute") == [(0, 0)]
        assert _cron_ranges(job, "day_of_week") == [(0, 4)]
        assert all(sched.get_job(key) is None for key in ("kline", "kline_probe", "kline_retry"))

    def test_financial_monday_0700(self):
        """财务改为每周一 07:00"""
        task_scheduler.start_scheduler()
        job = task_scheduler.get_scheduler().get_job("financial")
        text = str(job.trigger)
        assert "mon" in text.lower()
        assert "hour='7'" in text
        assert "minute='0'" in text

    def test_macro_weekday_only(self):
        """宏观工作日 18:30（周一至周五 day_of_week 0-4，APScheduler mon=0）"""
        task_scheduler.start_scheduler()
        job = task_scheduler.get_scheduler().get_job("macro")
        assert _cron_ranges(job, "day_of_week") == [(0, 4)]
        assert _cron_ranges(job, "hour") == [(18, 18)]
        assert _cron_ranges(job, "minute") == [(30, 30)]

    def test_catalyst_monday(self):
        """催化剂每周一 09:10（day_of_week 0=mon）"""
        task_scheduler.start_scheduler()
        job = task_scheduler.get_scheduler().get_job("catalyst")
        assert _cron_ranges(job, "day_of_week") == [(0, 0)]
        assert _cron_ranges(job, "hour") == [(9, 9)]
        assert _cron_ranges(job, "minute") == [(10, 10)]

    def test_collect_job_runs_with_key(self):
        """采集 job 触发时调用 run_task(key)（手动触发 job.func 验证）"""
        calls = []
        task_scheduler.start_scheduler()
        sched = task_scheduler.get_scheduler()
        scheduled = [t for t in TASKS if t["schedule"] != "仅手动触发" and not t.get("trigger_after")]
        for t in scheduled:
            job = sched.get_job(t["key"])
            # 记录 job 绑定的参数：APScheduler add_job(run_task, args=[key])
            calls.append((job.args or ())[0] if job.args else None)
        assert calls == [t["key"] for t in scheduled]

    def test_collect_job_func_is_run_task(self):
        """采集 job 的执行函数是 task_registry.run_task"""
        task_scheduler.start_scheduler()
        from client.services.task_registry import run_task as rt
        job = task_scheduler.get_scheduler().get_job("tdx_import")
        assert job.func is rt

    @pytest.mark.parametrize(("key", "hour", "minute"), [
        ("morning_brief", 8, 45), ("plan_review", 15, 50),
    ])
    def test_report_tasks_keep_their_schedule(self, key: str, hour: int, minute: int) -> None:
        """下线手动入口后，晨报和复盘仍按原班次自动运行。"""
        task_scheduler.start_scheduler()
        job = task_scheduler.get_scheduler().get_job(key)
        assert job is not None
        assert _cron_ranges(job, "day_of_week") == [(0, 4)]
        assert _cron_ranges(job, "hour") == [(hour, hour)]
        assert _cron_ranges(job, "minute") == [(minute, minute)]

    def test_heartbeat_not_in_scheduler(self):
        """心跳线程不在调度器内（spec 20 边界）"""
        task_scheduler.start_scheduler()
        ids = {j.id for j in task_scheduler.get_scheduler().get_jobs()}
        assert "heartbeat" not in ids


class TestLifecycle:
    """调度器生命周期"""

    def test_double_start_no_error(self):
        """重复 start_scheduler 不重复注册（幂等）"""
        task_scheduler.start_scheduler()
        n1 = len(task_scheduler.get_scheduler().get_jobs())
        task_scheduler.start_scheduler()
        n2 = len(task_scheduler.get_scheduler().get_jobs())
        assert n2 == n1

    def test_shutdown_clears_scheduler(self):
        """shutdown 后 get_scheduler 返回 None（job 清空）"""
        task_scheduler.start_scheduler()
        task_scheduler.shutdown_scheduler()
        assert task_scheduler.get_scheduler() is None
