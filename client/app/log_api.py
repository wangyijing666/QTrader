"""
日志查询 API（25-日志系统SPEC 阶段二）

GET /api/local/logs — 返回当前日志文件尾部行，支持 after/level/keyword/limit 过滤。
契约见 spec/planned (待实现)/25-日志系统SPEC.md §2.4
"""
from flask import Blueprint, request, jsonify, Response

from client.app.logging_setup import tail_log
from typing import Any, Dict, List, Optional, Tuple

log_bp = Blueprint("logs", __name__)


@log_bp.get("/logs")
def get_logs() -> Response:
    """查询日志文件尾部行，支持增量游标与过滤。

    Query params:
        after (int): 已读行数游标，大于实际行数时返回 next=0（轮转信号）
        level (str): 级别过滤（如 ERROR、INFO）
        keyword (str): 子串过滤（大小写不敏感）
        limit (int): 最多返回行数（默认 500）
    """
    after = request.args.get("after", 0, type=int)
    level = request.args.get("level", "", type=str)
    keyword = request.args.get("keyword", "", type=str)
    limit = request.args.get("limit", 500, type=int)

    result = tail_log(after=after, level=level, keyword=keyword, limit=limit)
    return jsonify({"code": 200, "data": result})


@log_bp.get("/logs/perf")
def get_perf() -> Response:
    """API 耗时统计（进程内累计，按平均耗时降序）——定位慢接口的定量依据

    Query params:
        top (int): 最多返回条数（默认 30）
        reset (int): 传 1 时返回后清空统计（运维用）
    """
    from client.app.access_log import perf_summary, reset_perf
    top = max(1, request.args.get("top", 30, type=int))
    items = perf_summary()[:top]
    if request.args.get("reset", 0, type=int) == 1:
        reset_perf()
    return jsonify({"code": 200, "data": items})
