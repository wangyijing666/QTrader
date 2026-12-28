"""数据中心只读接口。"""
import json
import logging
import re
from collections.abc import Iterator
from datetime import date
from queue import Empty, Queue
from threading import Event, Thread
from typing import Any

from flask import Blueprint, Response, jsonify, request

from client.services.data_center import (
    read_kline_calendar, read_kline_files, read_kline_imports, read_kline_minute_coverage,
    read_news_calendar, read_report_calendar,
)

logger = logging.getLogger(__name__)
data_center_bp = Blueprint("data_center", __name__)


def _requested_month() -> date | None:
    """将可选的 YYYY-MM 参数转换为当月第一天。"""
    month = request.args.get("month")
    if month is None:
        return None
    if not re.fullmatch(r"[1-9]\d{3}-\d{2}", month):
        raise ValueError("月份格式错误")
    return date.fromisoformat(f"{month}-01")


def _requested_day() -> date:
    """读取以 YYYY-MM-DD 表示的查询日期。"""
    raw = request.args.get("date", "")
    if not re.fullmatch(r"[1-9]\d{3}-\d{2}-\d{2}", raw):
        raise ValueError("日期格式错误")
    return date.fromisoformat(raw)


@data_center_bp.get("/kline/calendar")
def kline_calendar() -> Response | tuple[Response, int]:
    """返回指定月份的日 K 完整度。"""
    try:
        first = _requested_month()
    except ValueError:
        return jsonify({"code": 400, "msg": "月份须为有效的 YYYY-MM"}), 400
    try:
        return jsonify({"code": 200, "data": read_kline_calendar(first)})
    except Exception:
        logger.exception("[数据中心] 查询日K月历失败")
        return jsonify({"code": 503, "msg": "无法读取日 K 覆盖，请稍后重试"}), 503


@data_center_bp.get("/kline/minute-coverage")
def kline_minute_coverage() -> Response | tuple[Response, int]:
    """返回近期已收盘交易日的通达信分钟入库缺口。"""
    try:
        return jsonify({"code": 200, "data": read_kline_minute_coverage()})
    except ValueError as exc:
        return jsonify({"code": 503, "msg": str(exc)}), 503
    except Exception:
        logger.exception("[数据中心] 查询盘后分钟覆盖失败")
        return jsonify({"code": 503, "msg": "无法读取盘后分钟覆盖，请稍后重试"}), 503


@data_center_bp.get("/news/calendar")
def news_calendar() -> Response | tuple[Response, int]:
    """返回指定月份的个股新闻实际收录量，不触发采集。"""
    try:
        first = _requested_month()
    except ValueError:
        return jsonify({"code": 400, "msg": "月份须为有效的 YYYY-MM"}), 400
    try:
        return jsonify({"code": 200, "data": read_news_calendar(first)})
    except Exception:
        logger.exception("[数据中心] 查询新闻月历失败")
        return jsonify({"code": 503, "msg": "无法读取新闻月历，请稍后重试"}), 503


@data_center_bp.get("/news/watch-coverage")
def news_watch_coverage() -> Response | tuple[Response, int]:
    """返回所选日期的关注快讯缺口和历史范围核实情况。"""
    from client.services.fast_news import watch_backfill_coverage
    try:
        day = _requested_day()
    except ValueError:
        return jsonify({"code": 400, "msg": "日期须为有效的 YYYY-MM-DD"}), 400
    try:
        return jsonify({"code": 200, "data": watch_backfill_coverage(day)})
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception:
        logger.exception("[数据中心] 查询关注快讯缺口失败")
        return jsonify({"code": 503, "msg": "无法读取当日快讯进度，请稍后重试"}), 503


@data_center_bp.get("/reports/<kind>/calendar")
def reports_calendar(kind: str) -> Response | tuple[Response, int]:
    """返回所选月份的晨报或复盘状态，不触发报表生成。"""
    if kind not in {"brief", "review"}:
        return jsonify({"code": 404, "msg": "未知报表类型"}), 404
    try:
        first = _requested_month()
    except ValueError:
        return jsonify({"code": 400, "msg": "月份须为有效的 YYYY-MM"}), 400
    try:
        from client.services.task_history_storage import query_latest_report_backfill

        data = read_report_calendar(kind, first)
        data["last_backfill"] = query_latest_report_backfill(kind)
        return jsonify({"code": 200, "data": data})
    except Exception:
        logger.exception("[数据中心] 查询报表月历失败 %s", kind)
        return jsonify({"code": 503, "msg": "无法读取报表月历，请稍后重试"}), 503


@data_center_bp.get("/kline/imports")
def kline_imports() -> Response | tuple[Response, int]:
    """返回所查日期对应的通达信导入结果。"""
    try:
        day = _requested_day()
    except ValueError:
        return jsonify({"code": 400, "msg": "日期须为有效的 YYYY-MM-DD"}), 400
    try:
        return jsonify({"code": 200, "data": {"date": day.isoformat(), "imports": read_kline_imports(day)}})
    except Exception:
        logger.exception("[数据中心] 查询日K导入记录失败")
        return jsonify({"code": 503, "msg": "无法读取导入记录，请稍后重试"}), 503


@data_center_bp.get("/kline/files")
def kline_files() -> Response | tuple[Response, int]:
    """检测指定交易日的通达信本地日线文件。"""
    try:
        day = _requested_day()
    except ValueError:
        return jsonify({"code": 400, "msg": "日期须为有效的 YYYY-MM-DD"}), 400
    if request.args.get("stream") == "1":
        return Response(_kline_file_events(day), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    try:
        return jsonify({"code": 200, "data": read_kline_files(day)})
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception:
        logger.exception("[数据中心] 检测通达信日线文件失败")
        return jsonify({"code": 503, "msg": "无法检测通达信日线文件，请稍后重试"}), 503


def _kline_file_events(day: date) -> Iterator[str]:
    """将同一只读检测的计数和终态写入 SSE，连接关闭后停止扫描。"""
    cancel = Event()
    events: Queue[dict[str, Any]] = Queue()

    def report(processed: int, total: int) -> None:
        events.put({"progress": {"processed": processed, "total": total}})

    def scan() -> None:
        try:
            data = read_kline_files(day, cancel=cancel, file_progress_cb=report)
            result = {"code": 200, "data": data}
        except ValueError as exc:
            result = {"code": 400, "msg": str(exc)}
        except Exception:
            if cancel.is_set():
                return
            logger.exception("[数据中心] 检测通达信日线文件失败")
            result = {"code": 503, "msg": "无法检测通达信日线文件，请稍后重试"}
        events.put({"result": result})

    Thread(target=scan, name="tdx-daily-file-check", daemon=True).start()
    try:
        yield ": connected\n\n"
        while True:
            try:
                message = events.get(timeout=5)
            except Empty:
                yield ": heartbeat\n\n"
                continue
            yield f"data: {json.dumps(message, ensure_ascii=False)}\n\n"
            if "result" in message:
                return
    finally:
        cancel.set()
