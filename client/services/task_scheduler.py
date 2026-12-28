"""
定时任务调度统一（spec 20）— APScheduler BackgroundScheduler

将散落的采集守护线程（while sleep 循环）集中为统一 cron 注册：
- 采集任务：cron 表达（见 CRON_JOBS），定时回调 task_registry.run_task(key)
  （run_task = trigger_task：后台线程 + 防重入 + task_run_history 历史，与手动触发共用路径）；
- misfire_grace_time=60 + coalesce=True：错失窗口补跑、积压触发合并；
- 交易计划价格监控：interval tick（29-SPEC）；
- 缓存预热：date 启动后 5s 一次。
心跳线程（连接检查）不纳入调度器（server.py 独立，见 spec 20 边界）。

用法:
    from client.services.task_scheduler import start_scheduler
    start_scheduler()
"""
import logging
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

from client.services.collection_schedule import TASK_SCHEDULE
from client.services.sector_rotation_fund_jobs import FUND_ROTATION_DAILY
from client.services.sector_rotation_jobs import ROTATION_DAILY
from client.services.task_registry import CLOSE_FACTORS, recheck_scheduled_tdx_import, run_task

logger = logging.getLogger(__name__)


def _collection_cron(key: str) -> dict[str, str | int]:
    """从缺口检查共用的时刻表生成采集任务的调度参数。"""
    cutoff, frequency = TASK_SCHEDULE[key]
    hour, minute = map(int, cutoff.split(":"))
    return {"key": key, "day_of_week": "mon" if frequency == "weekly_mon" else "mon-fri",
            "hour": hour, "minute": minute}


# 采集任务 cron 映射（key → APScheduler cron 参数）；任务元信息在 task_registry.TASKS
CRON_JOBS = [
    *(_collection_cron(key) for key in TASK_SCHEDULE),
    # 盘前晨报（54-SPEC）：08:45，早于 09:00 日历与 09:30 开盘
    {"key": "morning_brief", "day_of_week": "mon-fri", "hour": 8, "minute": 45},
    # 盘后复盘（55-SPEC）：15:50；若等待日K，导入后按覆盖率补跑。
    {"key": "plan_review", "day_of_week": "mon-fri", "hour": 15, "minute": 50},
    {"key": ROTATION_DAILY, "day_of_week": "mon-fri", "hour": "18,21", "minute": 0},
    {"key": FUND_ROTATION_DAILY, "day_of_week": "mon-fri", "hour": "18,21", "minute": 15},
    {"key": CLOSE_FACTORS, "day_of_week": "mon-fri", "hour": "18,21", "minute": 45},
]

_scheduler = None


def _prewarm() -> None:
    """启动后后台预热全市场扫描缓存（失败静默，不影响启动）

    并行预热优化（性能修复 #5）：
    - 使用 ThreadPoolExecutor 并发执行 6 个预热任务
    - 原顺序执行 ~60s，并发执行 ~20s（最慢单任务耗时）
    - 每个任务独立异常处理，单个失败不影响其他（含形态雷达预扫）
    """
    time.sleep(5)
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from client.services.data_source import DataSourceManager

        src = DataSourceManager().get_active()

        def _warm_scan(name: str, args: tuple) -> str:
            """预热单个扫描接口"""
            try:
                getattr(src, name)(*args)
                return f"{name}: OK"
            except Exception as e:
                return f"{name}: FAILED ({e})"

        def _warm_search_index() -> str:
            """预热搜索索引"""
            try:
                getattr(src, "_get_search_index", lambda: None)()
                return "search_index: OK"
            except Exception as e:
                return f"search_index: FAILED ({e})"

        def _warm_market_env() -> str:
            """预热市场环境（ADX 分布，~20s）"""
            try:
                from client.services.market_env import get_market_env
                get_market_env()
                return "market_env: OK"
            except Exception as e:
                return f"market_env: FAILED ({e})"

        def _warm_patterns() -> str:
            """预热 K 线形态雷达（全市场 CDL 扫描，冷扫 ~10s；结果落 MySQL 缓存，
            用户首访形态雷达页从 28s 降到毫秒级）"""
            try:
                from client.services.pattern_scanner import prewarm as prewarm_patterns
                r = prewarm_patterns()
                return f"patterns: OK ({r.get('total', 0)} 形态/{r.get('scanned', 0)} 只)"
            except Exception as e:
                return f"patterns: FAILED ({e})"

        # 并行执行所有预热任务（最大 7 并发）
        tasks = [
            ("get_limit_up_down_stats", ()),
            ("get_market_sentiment", ()),
            ("get_market_overview", ()),
            ("get_all_sectors_performance", (50,)),
        ]

        with ThreadPoolExecutor(max_workers=7, thread_name_prefix="prewarm") as executor:
            futures = []
            # 提交 4 个扫描任务
            for name, args in tasks:
                futures.append(executor.submit(_warm_scan, name, args))
            # 提交搜索索引任务
            futures.append(executor.submit(_warm_search_index))
            # 提交市场环境任务
            futures.append(executor.submit(_warm_market_env))
            # 提交形态雷达预扫任务（最重，冷扫 ~10s，落库后全天命中缓存）
            futures.append(executor.submit(_warm_patterns))

            # 等待所有任务完成（收集结果用于日志）
            results = []
            for future in as_completed(futures, timeout=60):
                try:
                    results.append(future.result())
                except Exception as e:
                    results.append(f"UNKNOWN: {e}")

            # 记录预热结果
            import logging
            logger = logging.getLogger("task_scheduler")
            logger.info("缓存预热完成: %s", ", ".join(results))

    except Exception as e:
        import logging
        logger = logging.getLogger("task_scheduler")
        logger.warning("预热失败: %s", e)


def _plan_monitor_tick() -> None:
    """驱动交易计划价格监控单次 tick（29-SPEC；异常不阻断调度）"""
    try:
        from client.services.plan_monitor import get_monitor
        get_monitor().check()
    except Exception:  # noqa: BLE001 — 监控 tick 异常不应中断调度器
        pass


def _sim_intraday_tick() -> None:
    """驱动模拟盘分时策略单次 tick（spec 64；异常不阻断调度）"""
    try:
        from client.services.sim_engine import get_engine
        get_engine().run_cycle("1m")
    except Exception:  # noqa: BLE001 — 模拟盘 tick 异常不应中断调度器
        pass


def _sim_daily_tick() -> None:
    """驱动模拟盘日线策略单次 tick（spec 64；异常不阻断调度）"""
    try:
        from client.services.sim_engine import get_engine
        get_engine().run_cycle("1d")
    except Exception:  # noqa: BLE001
        pass


def start_scheduler() -> BackgroundScheduler:
    """注册并启动统一调度器（幂等：已运行则直接返回）"""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    for cfg in CRON_JOBS:
        job_id = cfg.get("job_id") or cfg["key"]
        cron = {k: v for k, v in cfg.items() if k not in ("key", "job_id")}
        _scheduler.add_job(
            run_task, "cron", args=[cfg["key"]], id=job_id,
            misfire_grace_time=60, coalesce=True, **cron,
        )
    start_hour = int(TASK_SCHEDULE["tdx_import"][0].split(":")[0])
    _scheduler.add_job(
        recheck_scheduled_tdx_import, "cron", day_of_week="mon-fri", hour=f"{start_hour}-22", minute="*/15",
        id="tdx_import_readiness", misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    # 快讯单独调度，盘中每两分钟检查；完整的交易日与时段检查在采集函数内。
    from client.services.fast_news import backfill_fast_news_gaps, collect_fast_news_tick
    _scheduler.add_job(
        collect_fast_news_tick, "cron", day_of_week="mon-fri", hour="9-16",
        minute="*/2", id="watch_fast_news", misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    _scheduler.add_job(
        backfill_fast_news_gaps, "cron", day_of_week="mon-fri", hour="15-16", minute="*/5",
        id="watch_fast_news_backfill", misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    from client.services.impact_news_archive import collect_impact_telegraph
    telegraph_schedule = OrTrigger([
        CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone=_scheduler.timezone)
        for hour, minute in ((8, "30-55/5"), ("9-15", "*/5"), (16, 0))
    ])
    _scheduler.add_job(collect_impact_telegraph, telegraph_schedule, id="impact_telegraph",
                       misfire_grace_time=60, coalesce=True, max_instances=1)
    from client.services.watch_disclosures import collect_watch_disclosures
    _scheduler.add_job(
        collect_watch_disclosures, "cron", hour="8-22", minute="*/10",
        id="watch_disclosures", misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    from client.services.market_auction import collect_auction_observations
    _scheduler.add_job(
        collect_auction_observations, "cron", day_of_week="mon-fri", hour="9", minute="15-25", second="*/10",
        id="auction_observations", misfire_grace_time=5, coalesce=True, max_instances=1,
    )
    from client.services.market_index_futures import collect_index_spot
    _scheduler.add_job(
        collect_index_spot, "cron", day_of_week="mon-fri", hour="9-15", second="55",
        id="index_spot", misfire_grace_time=5, coalesce=True, max_instances=1,
    )
    from client.services.market_monitor import collect_market_anomalies
    from client.services.sector_rotation_sampler import collect_rotation_slot
    _scheduler.add_job(
        collect_rotation_slot, "cron", day_of_week="mon-fri", hour="9-15", minute="*/5", second=0,
        id="sector_rotation_intraday", misfire_grace_time=10, coalesce=True, max_instances=1,
    )
    _scheduler.add_job(
        collect_market_anomalies, "cron", day_of_week="mon-fri", hour="9-15", second="*/15",
        id="market_anomalies", misfire_grace_time=10, coalesce=True, max_instances=1,
    )
    from client.services.qmt_broker_cash import sync_qmt_cash
    _scheduler.add_job(
        sync_qmt_cash, "interval", seconds=60, id="qmt_broker_cash",
        misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    # 交易计划价格监控（29-SPEC）：交易时段 10s tick，非交易时段内部直接跳过
    try:
        import yaml as _yaml
        from pathlib import Path as _Path
        _cfg = _yaml.safe_load(
            _Path(__file__).resolve().parent.parent.parent / "client" / "settings.yaml") or {}
        _plan_interval = int((_cfg.get("plan_monitor") or {}).get("interval_seconds", 10))
    except Exception:
        _plan_interval = 10
    _scheduler.add_job(
        _plan_monitor_tick, "interval", seconds=max(5, _plan_interval), id="plan_monitor",
        misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    from client.services.trade_plan import expire_trade_plans
    _scheduler.add_job(
        expire_trade_plans, "cron", day_of_week="mon-fri", hour=15, minute=0,
        id="plan_expiry", misfire_grace_time=86400, coalesce=True, max_instances=1,
    )
    # 记忆库维护（spec 135）：每日软删除过期条目并硬删回收站到期项，
    # 不依赖是否发生对话。
    from client.services.agent_memory import memory_maintenance
    _scheduler.add_job(
        memory_maintenance, "cron", hour=3, minute=30,
        id="memory_maintenance", misfire_grace_time=3600, coalesce=True, max_instances=1,
    )
    # 模拟盘分时策略（spec 64）：交易时段 60s tick，非交易时段内部直接跳过
    _scheduler.add_job(
        _sim_intraday_tick, "interval", seconds=60, id="sim_intraday",
        misfire_grace_time=60, coalesce=True, max_instances=1,
    )
    # 模拟盘日K按配置取开盘或尾盘。尾盘在沪深收盘集合竞价前一分钟触发，不跨分钟补跑。
    _scheduler.add_job(
        _sim_daily_tick, "cron", day_of_week="mon-fri", hour=9, minute=30,
        id="sim_daily_open", misfire_grace_time=120, coalesce=True, max_instances=1,
    )
    _scheduler.add_job(
        _sim_daily_tick, "cron", day_of_week="mon-fri", hour=14, minute=56,
        id="sim_daily_close", misfire_grace_time=59, coalesce=True, max_instances=1,
    )
    _scheduler.add_job(
        _prewarm, "date", run_date=datetime.now() + timedelta(seconds=5), id="prewarm",
    )
    # 从可核验的上一收盘日检查漏算日期，避开启动预热时段。
    _scheduler.add_job(
        run_task, "date", args=[ROTATION_DAILY], run_date=datetime.now(_scheduler.timezone) + timedelta(seconds=30),
        id="sector_rotation_recovery", misfire_grace_time=120,
    )
    _scheduler.add_job(
        run_task, "date", args=[FUND_ROTATION_DAILY], run_date=datetime.now(_scheduler.timezone) + timedelta(seconds=75),
        id="sector_rotation_fund_recovery", misfire_grace_time=120,
    )
    _scheduler.start()

    # APScheduler 任务事件监听（25-日志系统SPEC §2.3）
    # 六轮 P1-5：plan_monitor 每 10s 触发一次，其"完成"日志曾占 app.log 的 72%
    # （实测 4352/6059 行），既是纯噪声又让日志文件高频轮转。高频任务降为 debug。
    _QUIET_JOBS = {"plan_monitor", "sim_intraday", "watch_fast_news", "watch_fast_news_backfill", "watch_disclosures",
                   "market_anomalies", "sector_rotation_intraday", "auction_observations", "index_spot", "qmt_broker_cash",
                   "tdx_import_readiness"}

    def _job_listener(event):
        job_id = event.job_id
        if event.code == EVENT_JOB_ERROR:
            logger.error("[调度] %s 异常: %s", job_id, event.exception)
        elif event.code == EVENT_JOB_EXECUTED:
            if job_id in _QUIET_JOBS:
                logger.debug("[调度] %s 完成", job_id)
            else:
                logger.info("[调度] %s 完成", job_id)

    _scheduler.add_listener(_job_listener, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)

    return _scheduler


def shutdown_scheduler() -> None:
    """停止并清空调度器（幂等）"""
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        finally:
            _scheduler = None


def get_scheduler():
    """返回当前调度器实例（未启动为 None），测试/运维查看 job 用"""
    return _scheduler
