"""按北京时间运行 Spec 119 的真实交易日采集，并从隔离归档查验。"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from client.services.qmt_shared_source import QmtSharedSource

ROOT = Path(__file__).resolve().parents[1]
FOCUS_SLOTS = ("10:00", "14:30")
NEWS_FOCUS = ((time(11, 30), time(13)), (time(15, 55), time(16)))
QMT_CONFIG = ("data_path", "strategy_path", "request_memory", "result_memory",
              "loader_memory", "request_timeout", "request_gate_name")
SQL_KEYS = ("QTRADER_SQL_HOST", "QTRADER_SQL_USERNAME", "QTRADER_SQL_PASSWORD", "QTRADER_SQL_PORT")


def _schema_context(origin: Path, day: date) -> tuple[str, str]:
    """复用本机数据库连接配置，定向到专用交易日归档。"""
    env_path = origin / "qmt_collect" / ".env"
    values = {}
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if text and not text.startswith("#") and "=" in text:
                key, value = text.split("=", 1)
                if key.strip() in (*SQL_KEYS, "QTRADER_SQL_DB"):
                    values[key.strip()] = value.strip().strip('"').strip("'")
    base = os.environ.get("QTRADER_SQL_DB") or values.get("QTRADER_SQL_DB") or "QTrader"
    archive = f"QTrader_spec119_{day:%Y%m%d}"
    if not re.fullmatch(r"[A-Za-z0-9_]+", base) or base.lower().startswith("qtrader_spec119_"):
        raise ValueError("验收须从现运行的 QTrader 数据库取得基础资料")
    for key in SQL_KEYS:
        if values.get(key):
            os.environ.setdefault(key, values[key])
    os.environ["QTRADER_SQL_DB"] = archive
    return base, archive


def _prepare_archive(base: str, archive: str) -> None:
    """创建专用归档，基础资料通过不可更新的 MySQL 视图读取。"""
    import pymysql

    from client.services.db_pool import DB_CONFIG, execute_write
    from client.services.impact_storage import ensure_impact_storage
    from client.services.sector_rotation_intraday import CREATE_INTRADAY

    config = {key: value for key, value in DB_CONFIG.items() if key != "database"}
    with pymysql.connect(**config, autocommit=True) as connection, connection.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=%s "
            "AND table_name IN ('trade_stock','sector_rotation_concept_pool')",
            (base,),
        )
        tables = {row[0] for row in cur.fetchall()}
        if "trade_stock" not in tables:
            raise RuntimeError("现运行数据库缺少证券和行业名录")
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{archive}` CHARACTER SET utf8mb4")
        cur.execute(
            f"CREATE OR REPLACE ALGORITHM=TEMPTABLE VIEW `{archive}`.trade_stock AS "
            f"SELECT stock_code,stock_name,industry FROM `{base}`.trade_stock"
        )
        if "sector_rotation_concept_pool" in tables:
            cur.execute(
                f"CREATE OR REPLACE ALGORITHM=TEMPTABLE VIEW `{archive}`.sector_rotation_concept_pool AS "
                f"SELECT effective_date,revision,boards_json FROM `{base}`.sector_rotation_concept_pool"
            )
    execute_write(CREATE_INTRADAY)
    ensure_impact_storage()


def _qmt_source(origin: Path) -> QmtSharedSource:
    """连接现运行的真实 QMT 共享通道，应用只发市场读取请求。"""
    import yaml

    from client.services.qmt_shared_source import QmtSharedSource

    settings = yaml.safe_load((origin / "client" / "settings.yaml").read_text(encoding="utf-8"))
    qmt = settings["data_source"]["qmt_shared"]
    if qmt.get("enabled") is False:
        raise RuntimeError("现运行配置已停用 QMT")
    config = {key: qmt[key] for key in QMT_CONFIG if qmt.get(key) is not None}
    for key in ("data_path", "strategy_path"):
        if key in config:
            config[key] = str(origin / config[key])
    return QmtSharedSource({**config, "auto_inject": False})


def _market_points(day: date) -> tuple[list[datetime], list[datetime]]:
    """按实现中的观察点和交易日历生成该日全部采集时间。"""
    from client.services.impact_news_archive import END, START
    from client.services.impact_news import NEWS_CADENCE
    from client.services.report_dates import BEIJING
    from client.services.sector_rotation_intraday import SLOTS
    from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

    calendar = get_calendar().verified_days()
    if calendar.source != VERIFIED_SOURCE or day not in calendar.days:
        raise ValueError(f"{day} 缺少实际开市证据")
    market = [datetime.combine(day, time.fromisoformat(slot), BEIJING) for slot in SLOTS]
    first = datetime.combine(day, START, BEIJING)
    last = datetime.combine(day, END, BEIJING)
    news = [first + n * NEWS_CADENCE for n in range((last - first) // NEWS_CADENCE + 1)]
    return market, news


def _freeze_sample(path: Path, slot: datetime, source: QmtSharedSource) -> None:
    """只保留实际被选中的同批报价，用于独立复算市场和行业指标。"""
    from client.services import sector_rotation_sampler as sampler
    from client.services.db_pool import execute_query
    from client.services.impact_storage import json_text, local
    from client.services.qmt_utils import _tick_datetime

    batch = sampler._LAST_BATCH
    if not batch or batch[0] is not source or not timedelta(0) <= slot - batch[1] <= timedelta(seconds=45):
        return
    archived = execute_query("SELECT published_at FROM sector_rotation_intraday "
                             "WHERE trade_date=%s AND slot=%s AND board_group='industry'",
                             (slot.date(), slot.strftime("%H:%M")))
    if not archived or local(archived[0]["published_at"]) < slot:
        return
    names = {row["stock_code"]: [row["stock_name"], row["industry"]] for row in
             execute_query("SELECT stock_code,stock_name,industry FROM trade_stock")}
    fields = ("volume", "lastPrice", "lastClose", "amount", "suspended")
    ticks = {code: {**{key: row.get(key) for key in fields}, "source_at": _tick_datetime(row)}
             for code, row in batch[3].items()}
    with gzip.open(path, "xt", encoding="utf-8") as stream:
        stream.write(json_text({"slot": slot, "batch_at": batch[1], "universe": batch[2],
                                "ticks": ticks, "directory": names}))


def _capture(origin: Path, base: str, archive: str, day: date, check: bool) -> None:
    """启用单个交易日的正常采集入口，到末轮读回期限结束退出。"""
    from apscheduler.schedulers.background import BackgroundScheduler

    from client.services import sector_rotation_sampler as sampler
    from client.services.impact_news import NEWS_CADENCE
    from client.services.impact_news_archive import collect_impact_telegraph
    from client.services.report_dates import BEIJING

    market, news = _market_points(day)
    stop_at = news[-1] + NEWS_CADENCE
    if not check and datetime.now(BEIJING) >= stop_at:
        raise ValueError("目标交易日的实时采集窗口已经结束")
    _prepare_archive(base, archive)
    source = _qmt_source(origin)
    try:
        connected = source.check_connection()
        if check and not connected:
            raise ConnectionError("QMT 共享通道不可用")
        count = len(sampler._universe(source, day)) if check else None
        print(json.dumps({"archive": archive, "qmt_connected": connected, "checked_universe": count,
                          "market_slots": len(market), "news_slots": len(news),
                          "first_news": news[0].isoformat(), "last_news": news[-1].isoformat()},
                         ensure_ascii=False), flush=True)
        if check:
            return

        evidence = ROOT / "client" / "logs" / "spec119-market" / day.isoformat()
        evidence.mkdir(parents=True, exist_ok=True)
        scheduler = BackgroundScheduler(timezone=BEIJING)

        def observe(slot: datetime) -> None:
            sampler.collect_rotation_slot(source=source, include_concept=False)
            if slot.strftime("%H:%M") in FOCUS_SLOTS:
                _freeze_sample(evidence / f"qmt-{slot:%H%M}.json.gz", slot, source)

        def telegraph() -> None:
            print(json.dumps(collect_impact_telegraph(), ensure_ascii=False), flush=True)

        now = datetime.now(BEIJING)
        for slot in market:
            warm = slot - timedelta(seconds=20)
            if warm > now:
                scheduler.add_job(lambda: sampler.monitor_batch(source, [], datetime.now(BEIJING)), "date",
                                  run_date=warm, misfire_grace_time=4)
            if slot >= now:
                scheduler.add_job(observe, "date", args=(slot,), run_date=slot, misfire_grace_time=10)
        for slot in news:
            if slot >= now:
                scheduler.add_job(telegraph, "date", run_date=slot, misfire_grace_time=60)
        scheduler.start()
        print(f"已启用 {len(scheduler.get_jobs())} 个本日采集动作，末轮归档期限 {stop_at.isoformat()}", flush=True)
        try:
            while (seconds := (stop_at - datetime.now(BEIJING)).total_seconds()) > 0:
                sleep(min(60.0, seconds))
        finally:
            scheduler.shutdown(wait=True)
        print(f"交易日 {day} 的指定采集窗口结束", flush=True)
    finally:
        source.close()


def _review(day: date, archive: str) -> None:
    """核对大盘成交口径及财联社午休与收尾时点的实际采样。"""
    from client.services.db_pool import execute_query
    from client.services.impact_market import _intraday_market, read_market_observation
    from client.services.impact_news_archive import read_impact_news
    from client.services.impact_storage import json_text
    from client.services.report_dates import BEIJING

    market, news = _market_points(day)
    cutoff = datetime.now(BEIJING)
    if cutoff < news[0]:
        raise ValueError("真实采集窗口尚未开始")
    results = execute_query(
        "SELECT slot,published_at,payload_json FROM sector_rotation_intraday "
        "WHERE trade_date=%s AND board_group='industry' AND published_at<=%s ORDER BY slot",
        (day, cutoff.replace(tzinfo=None)),
    )
    rows = {row["slot"]: row for row in results}
    market_archive = {slot: _intraday_market({**json.loads(row["payload_json"]), "slot": slot,
                                              "published_at": row["published_at"].replace(tzinfo=BEIJING)})
                      for slot, row in rows.items()}
    bulletin = read_impact_news(day, cutoff)
    snapshots: dict[str, Any] = {}
    for slot in FOCUS_SLOTS:
        row = rows.get(slot)
        if row:
            as_of = row["published_at"].replace(tzinfo=BEIJING).isoformat()
            observation = read_market_observation(scope="market", trade_date=str(day), mode="intraday", known_at=as_of)
            snapshots[slot] = {key: observation[key] for key in ("market", "known_at", "evidence_link")}
    focus_scans = [row for row in bulletin["scans"]
                   if any(first <= row["slot_at"].time() <= last for first, last in NEWS_FOCUS)]
    output = {"archive": archive, "trade_date": day, "reviewed_at": cutoff, "expected_market_slots": len(market),
              "expected_news_slots": len(news), "market_archive": Counter(row["status"] for row in market_archive.values()),
              "market_missing": [point.strftime("%H:%M") for point in market if point.strftime("%H:%M") not in rows],
              "focus": snapshots, "news_status": bulletin["status"], "news_items": len(bulletin["items"]),
              "news_coverage": bulletin["coverage"], "news_scans": focus_scans}
    print(json_text(output), flush=True)


def main() -> None:
    """检查真实连通性、实采或读回指定交易日。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "capture", "review"))
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--origin", required=True, type=Path, help="运行中的 QTrader 工作目录")
    args = parser.parse_args()
    origin = args.origin.resolve()
    base, archive = _schema_context(origin, args.date)
    if args.action == "review":
        _review(args.date, archive)
    else:
        _capture(origin, base, archive, args.date, check=args.action == "check")


if __name__ == "__main__":
    main()
