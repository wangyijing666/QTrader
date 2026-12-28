"""全市场日K增量采集器（当前激活数据源，默认 QMT 共享内存）

由 Flask 服务侧定时采集全市场日K写入 trade_stock_daily，不占用 QMT 策略线程。
采集口径与 qmt_collect 内嵌策略保持一致。

采集流程（口径对齐 qmt_collect/qmt_daily_kline_collect.py）：
  1. get_all_stock_codes 拿全市场代码（含 ETF）
  2. 查库每股 MAX(trade_date)：有历史 → 增量拉最近 INCREMENT_COUNT 根；
     无历史（新股）→ 全量拉 FULL_COUNT 根（对齐现有 2023 起 3 年数据）
  3. get_batch_kline_strict 分批拉前复权日K（dividend_type=DIVIDEND_TYPE，spec 49 单一真源）
  4. 本地过滤新增交易日，并单独确认目标日有效数据
  5. get_float_volumes 批量拿流通股本，计算换手率
     （volume 单位手 → 股 ×100；换手率 = 股 / 流通股本 × 100）
  6. INSERT ... ON DUPLICATE KEY UPDATE 幂等写库

用法:
    from client.services.kline_collector import KlineCollector
    KlineCollector().collect_all()          # 手动触发
    # 定时由 task_scheduler 每日 15:30 触发（spec 20 APScheduler cron）
"""
import hashlib
import json
import logging
import threading
import time
from collections import Counter
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Callable, Optional

from client.services.data_source import DataSource, DataSourceManager
from client.services.qmt_utils import DIVIDEND_TYPE
from client.services.kline_quality import REAL_BAR_SQL, is_real_bar
from client.services.kline_availability import Availability, record_miss, save_availability

logger = logging.getLogger(__name__)

# 全量增量窗口
INCREMENT_COUNT = 40     # 日常增量（约 2 个月交易日，覆盖短期中断）
FULL_COUNT = 800         # 无历史新股全量（约 3 年日K，对齐现有 2023 起数据）
BATCH_SIZE = 50          # 每批股票数（market_data_ex 支持逗号分隔多股）
FULL_BATCH_SIZE = 20     # 全量大 count 时减小批，避免单次 HTTP 返回过大
MAX_BATCH_BARS = FULL_BATCH_SIZE * FULL_COUNT  # 历史窗口增大时缩小批次
MAX_REQUEST_BARS = 5000  # QMT 共享服务的单股日K根数上限
#: 整轮采集最多补下载多少只（占位数据修复预算，跨批次共享；实测单只 2~10s）
REPAIR_BUDGET_PER_RUN = 300

INSERT_SQL = """
INSERT INTO trade_stock_daily
(stock_code, trade_date, open_price, high_price, low_price, close_price,
 volume, amount, turnover_rate)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON DUPLICATE KEY UPDATE
open_price=VALUES(open_price), high_price=VALUES(high_price),
low_price=VALUES(low_price), close_price=VALUES(close_price),
volume=VALUES(volume), amount=VALUES(amount),
turnover_rate=VALUES(turnover_rate)
"""


_CHECKPOINT_PATH = Path.home() / ".qtrader" / "state" / "kline_collect_checkpoint.json"
_WRITE_RUN_LOCK = threading.Lock()

_SAVE_CHUNK = 2000        # 单批写库行数（控制事务持锁时长，防与并发写死锁）
_DEADLOCK_RETRIES = 4     # 死锁 / 锁等待超时重试次数（指数退避）


def _chunks(items: list, size: int) -> list[list]:
    """将列表按 size 切成若干子列表"""
    return [items[i:i + size] for i in range(0, len(items), size)]


def _scope(backfill_start: Optional[date], target: date) -> str:
    if backfill_start:
        return f"backfill:{backfill_start.isoformat()}:{target.isoformat()}"
    return f"increment:{target.isoformat()}"


def _load_checkpoint(path: Path, scope: str) -> dict[str, str]:
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("scope") != scope:
            return {}
        fingerprints = data.get("dates_fingerprint") or {}
        return {str(c): fingerprints.get(c, "") for c in (data.get("completed") or [])}
    except Exception as e:  # noqa: BLE001 — 断点损坏时从头开始，日志留痕
        logger.warning("日K断点读取失败（从头开始）: %s", e)
        return {}


def _write_checkpoint(path: Path, scope: str, completed: dict[str, str] | set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = {"scope": scope, "completed": sorted(completed),
               "updated_at": datetime.now().isoformat(timespec="seconds")}
    if isinstance(completed, dict) and scope.startswith("backfill:"):
        payload["dates_fingerprint"] = completed
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _dates_fingerprint(days: set[str]) -> str:
    """记录精确日期集合的摘要，避免为每只股票存储完整日期列表。"""
    return hashlib.sha256(",".join(sorted(days)).encode("utf-8")).hexdigest()


def _clear_checkpoint(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("日K断点清理失败: %s", e)


def _to_date(d: str) -> date:
    """YYYYMMDD 字符串 → date"""
    return datetime.strptime(d[:8], "%Y%m%d").date()


def filter_new_rows(kline: dict, max_date: Optional[date]) -> list[tuple]:
    """从 K 线 dict 中筛选 > max_date 的新增交易日，组装原始行

    Args:
        kline: get_batch_kline 返回的 {dates, open, high, low, close, volume, amount}
        max_date: 该股库中最新交易日（None 表示无历史，全部视为新增）

    Returns:
        [(trade_date, open, high, low, close, volume, amount), ...]（按日期升序）
    """
    dates = kline.get("dates") or []
    if not dates or not kline.get("close"):
        return []
    rows = []
    opens, highs, lows, closes = kline["open"], kline["high"], kline["low"], kline["close"]
    volumes = kline.get("volume", [])
    amounts = kline.get("amount", [])
    for i, d in enumerate(dates):
        d_obj = _to_date(d)
        if max_date and d_obj <= max_date:
            continue
        rows.append((
            d_obj,
            round(float(opens[i]), 2) if i < len(opens) else 0,
            round(float(highs[i]), 2) if i < len(highs) else 0,
            round(float(lows[i]), 2) if i < len(lows) else 0,
            round(float(closes[i]), 2) if i < len(closes) else 0,
            int(volumes[i]) if i < len(volumes) else 0,
            round(float(amounts[i]), 2) if i < len(amounts) else 0,
        ))
    return rows


def calc_turnover(volume_hand: int, float_shares: Optional[int]) -> Optional[float]:
    """换手率（%）：volume 单位手 → 股 ×100，除以流通股本（股）

    口径对齐 qmt_daily_kline_collect.py：换手率 = 成交量(股) / 流通股本 × 100。

    Returns:
        round 4 位百分数；成交量或流通股本无效时返回 None
    """
    if float_shares is None or float_shares <= 0 or volume_hand <= 0:
        return None
    return round(volume_hand * 100 / float_shares * 100, 4)


class KlineCollector:
    """全市场日K增量采集器（走当前激活数据源）"""

    def __init__(self, src: Optional[DataSource] = None,
                 checkpoint_path: Optional[Path] = None):
        self._src = src or DataSourceManager().get_active()
        self._checkpoint_path = checkpoint_path or _CHECKPOINT_PATH

    # ── 数据查询 ──────────────────────────────────────

    def _get_latest_dates(self, codes: list[str]) -> dict[str, Optional[date]]:
        """查库每股最新交易日，返回 {code: date}（无历史为 None）"""
        from client.services.db_pool import execute_query
        latest: dict[str, Optional[date]] = {c: None for c in codes}
        if not latest:
            return latest
        where = ""
        params: tuple[str, ...] = ()
        if len(latest) <= 200:
            where = " WHERE stock_code IN (" + ",".join(["%s"] * len(latest)) + ")"
            params = tuple(latest)
        rows = execute_query(
            "SELECT stock_code, MAX(trade_date) AS max_date "
            "FROM trade_stock_daily" + where + " GROUP BY stock_code", params
        )
        for r in rows:
            code = r.get("stock_code")
            if code in latest and r.get("max_date"):
                latest[code] = r["max_date"] if isinstance(r["max_date"], date) else None
        return latest

    def _committed_codes(self, target: date) -> set[str]:
        """只认库内目标日已提交且通过质量判据的记录。"""
        from client.services.db_pool import execute_query

        rows = execute_query(
            "SELECT stock_code FROM trade_stock_daily WHERE trade_date=%s AND " + REAL_BAR_SQL,
            (target,))
        return {row["stock_code"] for row in rows}

    def _verified_backfill(self, start: date, target: date,
                           recorded: dict[str, str]) -> dict[str, str]:
        """用库内实际日期集合验证同一范围的回补断点。"""
        from client.services.db_pool import execute_query

        if not recorded:
            return {}
        candidates = [c for c in sorted(self._committed_codes(target) & recorded.keys())
                      if recorded[c]]
        verified: dict[str, str] = {}
        for batch in _chunks(candidates, BATCH_SIZE):
            marks = ",".join(["%s"] * len(batch))
            rows = execute_query(
                "SELECT stock_code, trade_date FROM trade_stock_daily "
                f"WHERE stock_code IN ({marks}) AND trade_date BETWEEN %s AND %s",
                (*batch, start, target))
            dates: dict[str, set[str]] = {code: set() for code in batch}
            for row in rows:
                dates[row["stock_code"]].add(str(row["trade_date"])[:10])
            verified.update({code: recorded[code] for code, days in dates.items()
                             if _dates_fingerprint(days) == recorded[code]})
        return verified

    def collect_all(self, codes: Optional[list[str]] = None,
                    cancel_event: Optional[threading.Event] = None,
                    progress_cb: Optional[Callable[[str], None]] = None,
                    backfill_start: Optional[date] = None,
                    repair_placeholder: bool = True,
                    repair_budget: int = REPAIR_BUDGET_PER_RUN,
                    dry_run: bool = False,
                    resume: bool = False,
                    target_date: Optional[date] = None,
                    availability: Optional[dict[str, Availability]] = None) -> dict:
        """严格读取 QMT 日K；只在目标日有效行已提交后记录完成。

        回补按起止日期幂等写入，不能用逐股最新日期推断中间日期完整。
        repair 参数保留给已有调用方；共享通道不执行补下载。
        """
        if dry_run:
            return self._collect(codes, cancel_event, progress_cb, backfill_start,
                                 dry_run, resume, target_date, None)
        if not _WRITE_RUN_LOCK.acquire(blocking=False):
            return {"incomplete": True, "reason": "已有日K采集在运行"}
        try:
            return self._collect(codes, cancel_event, progress_cb, backfill_start,
                                 dry_run, resume, target_date, availability if not backfill_start else None)
        finally:
            _WRITE_RUN_LOCK.release()

    def _collect(self, codes: Optional[list[str]], cancel_event: Optional[threading.Event],
                 progress_cb: Optional[Callable[[str], None]], backfill_start: Optional[date],
                 dry_run: bool, resume: bool, target_date: Optional[date],
                 availability: Optional[dict[str, Availability]]) -> dict:
        if target_date is None:
            from client.services.task_registry import _target_trade_date

            target_date = _target_trade_date()
        if backfill_start and backfill_start > target_date:
            raise ValueError("回补起始日不能晚于目标交易日")

        start = time.monotonic()
        codes = list(dict.fromkeys(self._src.get_kline_stock_codes() if codes is None else codes))
        scope = _scope(backfill_start, target_date)
        recorded = _load_checkpoint(self._checkpoint_path, scope) if resume and not dry_run else {}
        if backfill_start:
            completed = self._verified_backfill(
                backfill_start, target_date, {c: recorded[c] for c in codes if c in recorded})
            committed = set(completed)
        else:
            committed = self._committed_codes(target_date) & set(codes) if codes else set()
            completed = dict.fromkeys(committed, "")
        resumed = len(recorded.keys() & committed)
        tracked = {code: state for code, state in (availability or {}).items()
                   if state.last_miss_date <= target_date}
        marked = {code for code, state in tracked.items() if state.marked}
        pending = [code for code in codes if code not in committed and code not in marked]
        probes = [code for code in codes if code in marked and code not in committed
                  and tracked[code].probe_due(target_date)]
        latest = self._get_latest_dates(pending) if pending else {}
        # 复探只核对目标日，不为长期缺数标的反复读取全量历史。
        latest.update(dict.fromkeys(probes, target_date))
        incremental = [c for c in pending if latest.get(c)]
        full = [c for c in pending if not latest.get(c)]
        earliest = backfill_start or target_date
        count = max(INCREMENT_COUNT, (date.today() - earliest).days + 1)
        if count > MAX_REQUEST_BARS:
            raise ValueError("请求时间范围超过 QMT 单股日K取数上限")
        full_count = max(FULL_COUNT, count)
        batches = [(b, count, "回补" if backfill_start else "增量")
                   for b in _chunks(incremental, max(1, min(BATCH_SIZE, MAX_BATCH_BARS // count)))]
        batches += [(b, full_count, "全量")
                    for b in _chunks(full, max(1, min(FULL_BATCH_SIZE, MAX_BATCH_BARS // full_count)))]
        probe_count = max(1, (date.today() - target_date).days + 1)
        batches += [(b, probe_count, "缺数复探") for b in _chunks(probes, BATCH_SIZE)]

        def emit(msg: str) -> None:
            logger.info("日K: %s", msg)
            if progress_cb:
                progress_cb(msg)

        cancelled = False
        collected = 0
        refused_days: Counter[str] = Counter()
        observed: dict[str, str] = {}
        probed: set[str] = set()
        emit(f"目标日 {target_date}：已入库 {len(committed)} 只，待检查 {len(pending)} 只，"
             f"已标记缺数 {len((marked & set(codes)) - committed)} 只，本轮复探 {len(probes)} 只")
        for i, (batch, size, kind) in enumerate(batches, 1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            batch_start = time.monotonic()
            written, refused, ok, rejected = self._collect_batch(
                batch, latest, size, target_date, backfill_start, dry_run)
            collected += written
            observed.update(rejected)
            refused_days.update(refused)
            if kind == "缺数复探":
                probed.update(batch)
            if not dry_run and ok:
                completed.update(ok)
                _write_checkpoint(self._checkpoint_path, scope, completed)
            emit(f"日K{kind}批次 {i}/{len(batches)} 完成: 目标日 {target_date}，"
                 f"请求 {len(batch)} 只，写 {written} 条，"
                 f"失败分类 {dict(Counter(rejected.values()))}，"
                 f"样例 {dict(list(rejected.items())[:5])}，"
                 f"耗时 {int((time.monotonic() - batch_start) * 1000)}ms")

        recovered = set(completed) & tracked.keys()
        updates: dict[str, Availability] = {}
        if availability is not None:
            from client.services.trading_calendar import previous_trading_day

            previous = previous_trading_day(target_date) if observed else None
            for code, reason in observed.items():
                if code in completed or (code in availability and code not in tracked):
                    continue
                prior = tracked.get(code)
                # 整轮没有任何有效目标日记录时，不把全局无数据归咎于单只标的。
                if not completed and code not in probed:
                    continue
                state = record_miss(prior, target_date, previous, reason, probed=code in probed)
                if state is not None and state != prior:
                    updates[code] = state
                    if state.marked:
                        marked.add(code)
            save_availability(updates, recovered, target_date)
        unavailable = (marked & set(codes)) - completed.keys()
        active_errors = {code: reason for code, reason in observed.items() if code not in unavailable}
        failures = Counter(active_errors.values())
        failed = len(active_errors)
        incomplete = bool(not codes or cancelled or failed)
        checkpoint_pending = bool(completed and incomplete and not dry_run)
        if not dry_run and codes:
            if checkpoint_pending:
                _write_checkpoint(self._checkpoint_path, scope, completed)
            elif not incomplete and _load_checkpoint(self._checkpoint_path, scope):
                _clear_checkpoint(self._checkpoint_path)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        emit(f"目标日 {target_date}：已入库 {len(committed)} 只，"
             f"新增写入 {collected} 条，失败 {failed} 只，标记缺数 {len(unavailable)} 只，"
             f"恢复 {len(marked & recovered)} 只，耗时 {elapsed_ms}ms")
        if unavailable:
            emit("已标记缺数样例: " + "、".join(sorted(unavailable)[:10]))
        result = {"collected": collected, "skipped": len(committed), "already_stored": len(committed),
                "failed": failed, "cancelled": cancelled, "incomplete": incomplete,
                "elapsed_ms": elapsed_ms, "target_date": target_date.isoformat(),
                "refused_rows": sum(refused_days.values()), "placeholder_days": sorted(refused_days),
                "repaired": 0, "resumed_skipped": resumed, "checkpoint_pending": checkpoint_pending,
                "failure_counts": dict(failures), "failure_samples": dict(list(active_errors.items())[:10]),
                "unavailable_stocks": len(unavailable), "unavailable_examples": sorted(unavailable)[:10],
                "availability_probed": len(probed), "availability_recovered": len(marked & recovered),
                "pending_stocks": len(codes) - len(completed) if not dry_run else None,
                "dry_run": dry_run}
        if not codes:
            result["reason"] = "未取得待采集标的清单"
        return result

    def _collect_batch(self, codes: list[str], latest: dict[str, Optional[date]],
                       count: int, target: date, backfill_start: Optional[date],
                       dry_run: bool) -> tuple[int, Counter[str], dict[str, str], dict[str, str]]:
        """区分取数故障、缺日及拒写；成功提交后才返回完成清单。"""
        try:
            kline_map = self._src.get_batch_kline_strict(codes, count, DIVIDEND_TYPE)
        except TimeoutError:
            return 0, Counter(), {}, dict.fromkeys(codes, "timeout")
        except ConnectionError:
            return 0, Counter(), {}, dict.fromkeys(codes, "upstream_error")
        if not kline_map:
            return 0, Counter(), {}, dict.fromkeys(codes, "empty_response")

        rejected: dict[str, str] = {}
        kept: list[tuple] = []
        refused: Counter[str] = Counter()
        target_codes: set[str] = set()
        for code in codes:
            kline = kline_map.get(code)
            if not kline:
                rejected[code] = "missing_code"
                continue
            floor = (backfill_start - timedelta(days=1) if backfill_start else
                     min(latest[code], target - timedelta(days=1)) if latest.get(code) else None)
            for row in filter_new_rows(kline, floor):
                day = row[0]
                if day > target:
                    continue
                if not is_real_bar(row):
                    refused[day.isoformat()] += 1
                    if day == target:
                        rejected[code] = "target_rejected"
                    elif backfill_start:
                        rejected.setdefault(code, "history_rejected")
                    continue
                if day == target:
                    target_codes.add(code)
                kept.append((code, *row))
            if code not in target_codes:
                if rejected.get(code) != "target_rejected":
                    rejected[code] = "target_missing"
        if dry_run:
            return len(kept), refused, {}, rejected
        if not kept:
            return 0, refused, {}, rejected
        float_vols = self._src.get_float_volumes(sorted({r[0] for r in kept}))
        written = self._save_rows(kept, float_vols)
        ok = dict.fromkeys(target_codes - rejected.keys(), "")
        if backfill_start:
            dates: dict[str, set[str]] = {code: set() for code in ok}
            for row in kept:
                if row[0] in dates:
                    dates[row[0]].add(row[1].isoformat())
            ok = {code: _dates_fingerprint(days) for code, days in dates.items()}
        return written, refused, ok, rejected

    def _save_rows(self, raw_rows: list[tuple],
                   float_vols: dict[str, int]) -> int:
        """按换手率组装完整行并**分批幂等写库**，返回写入记录数

        分批 + 每批提交：全市场一次性大事务持锁过久，会与同期财务/新闻/复盘的
        写入相互等待而死锁（实测 19/67 次采集失败全为 MySQL 1213 死锁）。
        """
        full_rows = []
        for code, d, o, h, l, c, vol, amount in raw_rows:
            turnover = calc_turnover(vol, float_vols.get(code))
            full_rows.append((code, d, o, h, l, c, vol, amount, turnover))
        if not full_rows:
            return 0
        written = 0
        for chunk in _chunks(full_rows, _SAVE_CHUNK):
            written += _write_chunk(chunk)
        return written


def _write_chunk(rows: list[tuple]) -> int:
    """写一批日K（幂等 INSERT），死锁/锁等待超时指数退避重试

    MySQL 1213（死锁）与 1205（锁等待超时）是瞬时可重试错误，其余异常直接上抛。
    """
    import pymysql
    from client.services.db_pool import get_connection

    last_exc: Optional[BaseException] = None
    for attempt in range(_DEADLOCK_RETRIES):
        try:
            conn = get_connection()
            try:
                cursor = conn.cursor()
                cursor.executemany(INSERT_SQL, rows)
                conn.commit()
                cursor.close()
            finally:
                conn.close()
            return len(rows)
        except pymysql.err.OperationalError as e:
            code = e.args[0] if e.args else None
            if code not in (1213, 1205):
                raise
            last_exc = e
            logger.warning("[日K] 写库死锁(第 %d 次)，退避重试: %s", attempt + 1, e)
            time.sleep(0.2 * (2 ** attempt))
    assert last_exc is not None    # 循环至少执行一次且必赋值
    raise last_exc


# ── 全市场定时采集守护线程（每日盘后，HTTP 桥接，替代 QMT 内嵌策略） ──────

COLLECT_TIMES = [(15, 30)]   # 每日 15:30 盘后（对齐原 QMT 策略定时点）

_collecting = False
_collect_lock = threading.Lock()


def _next_collect_seconds() -> float:
    """距下一个采集时间点的秒数（当天已过则次日）"""
    now = time.localtime()
    now_ts = time.mktime(now)
    for hour, minute in sorted(COLLECT_TIMES):
        target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
        if now_ts < target:
            return target - now_ts
    h, m = COLLECT_TIMES[0]
    target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday + 1, h, m, 0, 0, 0, -1))
    return target - now_ts


def _collect_round():
    """执行一轮全市场日K采集（防重入）"""
    global _collecting
    with _collect_lock:
        if _collecting:
            print("[全市场日K采集] 上一轮未完成，跳过本次")
            return
        _collecting = True
    try:
        print(f"\n[全市场日K采集] {time.strftime('%Y-%m-%d %H:%M:%S')} 开始")
        result = KlineCollector().collect_all(resume=True)
        print(f"[全市场日K采集完成] 写 {result.get('collected')} 条，"
              f"跳过 {result.get('skipped')} 只，失败 {result.get('failed')} 只，"
              f"耗时 {result.get('elapsed_ms')}ms")
        return result
    except Exception as e:
        print(f"[全市场日K采集] 轮次异常: {e}")
        raise
    finally:
        _collecting = False
