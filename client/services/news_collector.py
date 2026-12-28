"""
全市场新闻手动补采 — 增量采集全市场股票新闻入 MySQL

采集策略：
  - 由数据中心手动触发，保留原有断点分界
  - 股票列表 = 日 K 库沪深北 A 股（不依赖 QMT 在线）
  - 单线程串行，每次新闻搜索和前台共用带随机抖动的请求间隔
  - 采集前用 trade_stock 字典批量预取全市场名称
  - 逐股保存断点，每批报告进度；限流、连续超时或失败率过高时停止本次尝试
"""
import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from requests.exceptions import Timeout
from client.services import news_storage
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.news_service import NewsRateLimited

logger = logging.getLogger("news_collector")

_CHECKPOINT_CUTOFF = time(15, 10)
PROGRESS_EVERY = 100
_MAX_CONSECUTIVE_TIMEOUTS = 3
_TIMEOUT_RETRY_DELAY = 3.0
_SHANGHAI = ZoneInfo("Asia/Shanghai")

_collecting = False
_lock = threading.Lock()


def _collection_date(now: datetime) -> date:
    """沿用工作日 15:10 的断点分界，手动补采能续接已有进度。"""
    day = now.date() if now.time() >= _CHECKPOINT_CUTOFF else now.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _fetch_with_timeout_retry(code: str, stock_name: str, day: date, stop: threading.Event,
                              *, published_range: tuple[date, date] | None = None) -> int:
    """单股超时回滚后等待并重试一次；限流或其他错误直接上抛。"""
    options = {"published_range": published_range, "cancel": stop} if published_range else {}
    try:
        return news_storage.fetch_and_store_stock_news(code, stock_name=stock_name, collection_date=day, **options)
    except Timeout:
        if stop.is_set():
            raise
        logger.info("新闻采集 %s 超时，等待 %.0f 秒后重试一次", code, _TIMEOUT_RETRY_DELAY)
        if stop.wait(_TIMEOUT_RETRY_DELAY):
            raise
    return news_storage.fetch_and_store_stock_news(code, stock_name=stock_name, collection_date=day, **options)


def _collect_round(cancel_event: threading.Event | None = None,
                   progress_cb: Callable[[str], None] | None = None, *,
                   progress_update: CollectionProgressCallback | None = None,
                   published_range: tuple[date, date] | None = None) -> dict[str, Any]:
    """执行一轮全市场采集（单线程串行，防止重入）

    Args:
        cancel_event: threading.Event，置位后当前股票完成即提前退出
        progress_cb: 回调(msg)，每 PROGRESS_EVERY 只上报一次进度
        progress_update: 先上报已保存的断点，再跟踪当前股票和已提交的核对结果

    Returns:
        done 含本次及此前已完成；failed 和 saved 仅计本次，remaining 为待补股票数。
    """
    global _collecting
    with _lock:
        if _collecting:
            logger.info("上一轮采集未完成，跳过本次")
            return {"total": 0, "done": 0, "saved": 0, "failed": 0, "cancelled": False,
                    "reason": "上一轮新闻补采仍在进行"}
        _collecting = True
    try:
        day = _collection_date(datetime.now(_SHANGHAI))
        batch = day.isoformat()
        publish_collection_progress(progress_update, "读取补采范围和断点", "只", batch=batch)
        codes = news_storage.get_all_stock_codes()
        total = len(codes)
        if not codes:
            return {"total": 0, "done": 0, "saved": 0, "failed": 0, "cancelled": False,
                    "reason": "全市场股票列表为空"}

        options = {"published_range": published_range} if published_range else {}
        completed = news_storage.load_completed_news_codes(day, **options)
        pending = [code for code in codes if code not in completed]
        resumed = total - len(pending)
        logger.info("全市场新闻采集：班次 %s，已完成 %d/%d，待查 %d", day, resumed, total, len(pending))

        attempted = saved = failed = timeouts = consecutive_timeouts = 0
        reason = None
        last_failure = None
        stop = cancel_event if cancel_event is not None else threading.Event()
        rate_limited = False
        last_reported = -1

        def publish(phase: str, current: str | None = None) -> None:
            publish_collection_progress(
                progress_update, phase, "只", done=resumed + attempted - failed, total=total,
                current=current, batch=batch, metrics={
                    "断点已核对": (resumed, "只"), "本轮已尝试": (attempted, "只"),
                    "本轮新增": (saved, "篇"), "本轮失败": (failed, "只"), "超时": (timeouts, "只"),
                })

        publish("准备待核对股票")
        name_map = news_storage.get_stock_names_batch(pending) if pending else {}

        def report_progress() -> None:
            nonlocal last_reported
            if last_reported == attempted:
                return
            last_reported = attempted
            done = resumed + attempted - failed
            msg = (f"新闻采集 {day}：已完成 {done}/{total}，剩余 {total - done} 只；"
                   f"本次尝试 {attempted} 只，新增 {saved} 条，失败 {failed} 只（超时 {timeouts} 只）")
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)

        for code in pending:
            if stop.is_set():
                break
            name = name_map.get(code, "")
            publish("逐只核对新闻", f"{code} {name}".strip())
            attempted += 1
            try:
                saved += _fetch_with_timeout_retry(code, name, day, stop, **options)
                consecutive_timeouts = 0
            except Exception as exc:
                failed += 1
                timed_out = isinstance(exc, Timeout)
                timeouts += int(timed_out)
                consecutive_timeouts = consecutive_timeouts + 1 if timed_out else 0
                last_failure = f"{code}：{type(exc).__name__}"
                logger.warning("新闻采集未完成 %s：%s", code, type(exc).__name__)
                if isinstance(exc, NewsRateLimited):
                    rate_limited = True
                    reason = str(exc)
                elif consecutive_timeouts >= _MAX_CONSECUTIVE_TIMEOUTS:
                    reason = f"连续 {consecutive_timeouts} 只股票重试后仍超时"
                elif failed >= 30 and failed / attempted > 0.3:
                    reason = f"采集失败率过高：{failed}/{attempted}"
            if reason:
                logger.warning("全市场新闻采集暂停：%s", reason)
                break
            if attempted % PROGRESS_EVERY == 0:
                report_progress()

        publish("本轮核对结束")
        report_progress()
        done = resumed + attempted - failed
        if failed and not reason:
            reason = f"{failed} 只股票未完成，最近失败：{last_failure}"
        return {"collection_date": batch, "total": total, "done": done, "saved": saved,
                "attempted": attempted, "resumed": resumed, "remaining": total - done,
                "failed": failed, "timeouts": timeouts, "cancelled": stop.is_set(),
                "rate_limited": rate_limited, "reason": reason}
    finally:
        _collecting = False
