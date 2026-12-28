"""AI 训练营 API — /api/local/training/*

提供训练营后端能力：
  - 随机抽取训练标的股票
  - 一年日K数据（逐日回放）
  - 指定交易日历史分时数据（回放播放）
  - 训练成绩的保存与查询（MySQL training_records）

买卖模拟（收益率/T+1/手续费）在浏览器端完成，服务端仅提供数据与成绩存储。
"""
import logging
import random
from typing import Any, Dict, List, Optional

from flask import Blueprint, Response, jsonify, request

from client.services import training_storage
from client.tools.deps import _get_source

training_bp = Blueprint("training", __name__)
logger = logging.getLogger(__name__)

# 训练标的过滤：排除 ETF/基金与北交所
_EXCLUDE_PREFIX_SH = ("5", "11", "51", "58", "56")
_EXCLUDE_PREFIX_SZ = ("15", "16", "17", "18", "12")
_ELIGIBLE_RETRY = 5  # 抽到 ST/退市股时最大重抽次数


def _is_training_eligible(code: str) -> bool:
    """判断代码是否为可训练标的：排除 ETF/基金/北交所。"""
    if code.endswith(".BJ"):
        return False
    if code.endswith(".SH"):
        return not code.startswith(_EXCLUDE_PREFIX_SH)
    if code.endswith(".SZ"):
        return not code.startswith(_EXCLUDE_PREFIX_SZ)
    return True


def _is_st_name(name: str) -> bool:
    """判断股票名称是否为 ST/退市股（不适合作为训练标的）。"""
    n = (name or "").strip()
    return "ST" in n.upper() or "退" in n or "退市" in n


@training_bp.route("/random-stock")
def random_stock() -> Response:
    """随机抽取一只训练标的股票 GET /api/local/training/random-stock

    从全市场代码池随机抽（排除 ETF/北交所/ST），返回 {code, name}。
    """
    try:
        codes = _get_source().get_all_stock_codes()
    except Exception as e:
        logger.warning("获取股票池失败: %s", e)
        return jsonify({"code": 500, "msg": f"获取股票池失败: {e}"})
    eligible = [c for c in codes if _is_training_eligible(c)]
    if not eligible:
        return jsonify({"code": 500, "msg": "股票池为空"})

    for _ in range(_ELIGIBLE_RETRY):
        code = random.choice(eligible)
        name = ""
        try:
            name = _get_source().get_stock_name(code) or ""
        except Exception as e:
            logger.warning("获取股票名称失败 code=%s: %s", code, e)
        if not _is_st_name(name):
            return jsonify({"code": 200, "data": {"code": code, "name": name}})
    # 全部重抽仍为 ST（极罕见），返回最后一只
    return jsonify({"code": 200, "data": {"code": code, "name": name}})


@training_bp.route("/daily-kline")
def daily_kline() -> Response:
    """获取日K数据（默认一年约 250 根）GET /api/local/training/daily-kline?code=600519.SH&days=250"""
    code = request.args.get("code", "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    try:
        days = min(int(request.args.get("days", 250)), 500)
    except (TypeError, ValueError):
        days = 250
    try:
        data = _get_source().get_kline(code, "1d", days)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"获取日K失败: {e}"})
    if not data:
        return jsonify({"code": 500, "msg": "获取日K失败：无数据"})
    return jsonify({"code": 200, "data": data})


@training_bp.route("/intraday")
def intraday() -> Response:
    """获取指定交易日历史分时 GET /api/local/training/intraday?code=600519.SH&date=20260108

    用该股日K修正昨收（历史日期 full_tick 取不到当日昨收）。
    """
    code = request.args.get("code", "").strip().upper()
    date = request.args.get("date", "").strip()
    if not code or not date:
        return jsonify({"code": 400, "msg": "参数 code/date 必填"})
    try:
        data = _get_source().get_intraday_by_date(code, date)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"获取 {date} 分时失败: {e}"})
    if not data:
        return jsonify({"code": 500, "msg": f"获取 {date} 分时失败：无数据"})

    # 用日K修正昨收：取 date 前一交易日的收盘价
    try:
        kline = _get_source().get_kline(code, "1d", 300)
        if kline and "dates" in kline:
            dates = kline.get("dates", [])
            closes = kline.get("close", [])
            try:
                idx = dates.index(date)
                if idx > 0 and idx - 1 < len(closes):
                    data["pre_close"] = closes[idx - 1]
            except ValueError:
                pass
    except Exception as e:
        logger.warning("获取日K修正昨收失败 code=%s: %s", code, e)
    return jsonify({"code": 200, "data": data})


@training_bp.route("/records", methods=["GET", "POST"])
def records() -> Response:
    """训练成绩：POST 保存，GET 查询。

    POST body: {mode, stock_code, stock_name, start_date, end_date,
                initial_capital, final_assets, return_pct, trade_count, buy_points}
    GET: ?mode=daily&limit=50 → 成绩列表（按时间倒序）
    """
    if request.method == "POST":
        rec = request.get_json(silent=True) or {}
        try:
            rid = training_storage.save_training_record(rec)
        except ValueError as e:
            return jsonify({"code": 400, "msg": str(e)})
        except Exception as e:
            logger.warning("保存训练成绩失败: %s", e)
            return jsonify({"code": 500, "msg": f"保存成绩失败: {e}"})
        return jsonify({"code": 200, "data": {"id": rid}})

    mode = request.args.get("mode", "").strip() or None
    try:
        limit = min(int(request.args.get("limit", 50)), 200)
    except (TypeError, ValueError):
        limit = 50
    try:
        data = training_storage.query_training_records(mode=mode, limit=limit)
    except Exception as e:
        logger.warning("查询训练成绩失败: %s", e)
        return jsonify({"code": 500, "msg": f"查询成绩失败: {e}"})
    return jsonify({"code": 200, "data": data})
