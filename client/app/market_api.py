"""
行情 API — /api/local/market/*
"""
import logging
import threading
from datetime import date, datetime
from typing import Any, Optional
from flask import Blueprint, Response, jsonify, request

from client.infra import execution_evidence as observe
from client.services.market_cache import mark_saved_snapshot
from client.services.readonly_intraday import read_intraday
from client.services.readonly_quotes import missing_quote, quote_error, quote_reader
from client.tools.deps import _get_source, normalize_code_or_raw

market_bp = Blueprint("market", __name__)
logger = logging.getLogger(__name__)


def _safe_json(data: Any, default: Any = None) -> Response:
    """安全返回 JSON，None 时转错误"""
    if data is None:
        return jsonify({"code": 500, "msg": "当前数据源不支持此功能或数据源未就绪", "data": None})
    return jsonify({"code": 200, "data": data})


def _source_available() -> bool:
    """当前激活数据源是否可用，供行情缓存判断是否需要标历史。

    qmt_shared：读响应文件心跳（本地小文件，无网络）；
    其他数据源：调用其 check_connection。
    """
    from client.services.data_source import DataSourceManager

    try:
        return bool(DataSourceManager().get_active().check_connection())
    except Exception:
        return False


def _latest_stale_snapshot(cache_key: str) -> Optional[dict[str, Any]]:
    """读取最近一条 MySQL 行情快照并标记历史时效；无数据返回 None。"""
    from client.services.market_cache import get_latest_cached_snapshot

    hit = get_latest_cached_snapshot(cache_key)
    if hit is None:
        return None
    data, saved_date = hit
    if not isinstance(data, dict):
        return None
    return mark_saved_snapshot(data, saved_date)


def _stale_cached_or_latest(cache_key: str, cached: Any) -> Optional[dict[str, Any]]:
    """优先读取有保存日的快照，已有缓存仅带原有来源与时点。"""
    stale = _latest_stale_snapshot(cache_key)
    if stale is not None:
        return stale
    return {**cached, "stale": True} if isinstance(cached, dict) else None


# ── 股票搜索建议 ─────────────────────────────────


@market_bp.route("/search")
def search_stocks() -> Response:
    """股票搜索建议 GET /api/local/market/search?q=60051&limit=10

    按代码或名称匹配，include_indices=1 时同时列出常用指数。
    """
    q = request.args.get("q", "").strip()
    try:
        limit = max(0, min(int(request.args.get("limit", 10)), 50))
    except (TypeError, ValueError):
        limit = 10
    if not q:
        return jsonify({"code": 200, "data": []})

    try:
        data = _get_source().search_stocks(q, limit)
    except Exception as e:
        logger.warning("股票搜索失败: %s", e)
        data = []
    if request.args.get("include_indices") == "1":
        from client.services.market_review import INDEX_CODES

        indices = [{"code": code, "name": name, "kind": "index"} for code, name in INDEX_CODES
                   if code.startswith(q.upper()) or q in name]
        if indices:
            codes = {entry["code"] for entry in indices}
            data = [*indices, *(entry for entry in data if entry["code"] not in codes)][:limit]
    return jsonify({"code": 200, "data": data})


@market_bp.route("/quote")
def get_quote() -> Response:
    """实时行情 GET /api/local/market/quote?code=600519.SH"""
    code = normalize_code_or_raw(request.args.get("code", "").upper())
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})

    try:
        batch = quote_reader.read(_get_source(), [code])
        if code in batch["data"]:
            return _safe_json(batch["data"][code])
        state = missing_quote(batch, code)
        return jsonify({**state, "code": 500, "data": None, "msg": quote_error(state["reason_code"])})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"行情查询异常: {e}"})


@market_bp.route("/quotes")
def get_quotes() -> Response:
    """批量行情 GET /api/local/market/quotes?codes=600519.SH,000300.SH"""
    codes_str = request.args.get("codes", "").strip().upper()
    if not codes_str:
        return jsonify({"code": 400, "msg": "参数 codes 必填（逗号分隔）"})
    codes = list(dict.fromkeys(normalize_code_or_raw(c) for c in codes_str.split(",") if c.strip()))
    if not codes:
        return jsonify({"code": 400, "msg": "参数 codes 必填（逗号分隔）"})

    try:
        return jsonify({"code": 200, **quote_reader.read(_get_source(), codes)})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"批量行情异常: {e}"})


@market_bp.route("/kline")
def get_kline() -> Response:
    """K 线 GET /api/local/market/kline?code=600519.SH&count=240&period=1d

    支持周期: 1d(日K), W(周K), M(月K), Q(季K), Y(年K)
    """
    code = normalize_code_or_raw(request.args.get("code", "").upper())
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    count = request.args.get("count", 240, type=int)
    period_key = request.args.get("period", "1d").strip().upper().removeprefix("1")
    period = {"D": "1d", "W": "1w", "M": "1M", "Q": "1Q", "Y": "1Y"}.get(period_key)
    if period is None:
        return jsonify({"code": 400, "msg": "period 必须是日、周、月、季或年线代码"})
    if count < 1 or count > 1000:
        return jsonify({"code": 400, "msg": "count 范围 1~1000"})

    try:
        data = _get_source().get_kline(code, period=period, count=count)
        return _safe_json(data)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"K 线查询异常: {e}"})


@market_bp.route("/intraday")
def get_intraday() -> Response:
    """分时数据 GET /api/local/market/intraday?code=600519.SH[&date=2026-10-09]

    date 缺省=最近可用分时（完整字段禁走降采样缓存，trade_date 是实际交易日）；
    给历史日期则取该日分时（模拟盘成交图回看当日买卖点用）。
    """
    code = normalize_code_or_raw(request.args.get("code", "").upper())
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    date_str = (request.args.get("date") or "").strip()
    try:
        requested_day = date.fromisoformat(date_str) if date_str else None
    except ValueError:
        return jsonify({"code": 400, "msg": "date 必须是有效的交易日期，格式 YYYY-MM-DD"})

    try:
        data, quality = read_intraday(_get_source(), code, requested_day)
        if data is None:
            message = "未取到所需交易日的分时数据"
            primary = (quality.get("sources") or {}).get("qmt_shared") or {}
            available, target = primary.get("latest_available_date"), quality.get("trade_date")
            if quality.get("status") == "missing" and available and target and available != target:
                direction = "早于" if available < target else "晚于"
                message = f"QMT 原生分时最近可用日期为 {available}，{direction}所选日期 {target}，未取到所选日期的分时数据"
            return jsonify({"code": 404, "msg": message, "data": None, "quality": quality})
        return _safe_json(data)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"分时查询异常: {e}"})


@market_bp.route("/intraday/quality")
def get_intraday_quality() -> Response:
    """核对指定样本或默认主要指数与持仓的价格及分钟 OHLCV 覆盖。"""
    source = _get_source()
    codes = list(dict.fromkeys(normalize_code_or_raw(code) for code in
                               request.args.get("codes", "").split(",") if code.strip()))
    if not codes:
        codes = ["399001.SZ", "399006.SZ"]
        try:
            positions = source.get_positions()
        except (ConnectionError, TimeoutError, ValueError):
            positions = None
        if positions:
            codes.extend(code for row in positions[:3] if (code := row.get("stock_code") or row.get("code")))
        codes = list(dict.fromkeys(codes))
    if len(codes) > 8:
        return jsonify({"code": 400, "msg": "一次最多核验 8 个证券"})
    raw_day = request.args.get("date")
    try:
        day = date.fromisoformat(raw_day) if raw_day else None
    except ValueError:
        return jsonify({"code": 400, "msg": "date 必须是有效的交易日期"})
    quotes = quote_reader.read(source, codes)
    reports = []
    for code in codes:
        _, quality = read_intraday(source, code, day, diagnose=True)
        row = quotes["data"].get(code) or missing_quote(quotes, code)
        summary = {key: row.get(key) for key in ("source", "status", "as_of", "reason_code")}
        reports.append({"code": code, **quality, "quote": summary})
    return _safe_json({"reports": reports, "checked_at": quotes["checked_at"]})


@market_bp.route("/health")
def market_health() -> Response:
    """行情服务健康检查"""
    src = _get_source()
    ok = src.check_connection()
    return jsonify({"code": 200, "data": {
        "connected": ok,
        "msg": "正常" if ok else "数据源未就绪",
    }})


@market_bp.route("/status")
def market_status() -> Response:
    """市场状态查询 GET /api/local/market/status

    返回：
    - is_trading: 是否在交易时段
    - is_closed: 是否已收盘
    - next_update_at: 下次应该更新的时间
    - cache_expired: 缓存是否已过期

    前端可以根据此接口判断是否需要刷新数据。
    """
    try:
        from client.services.market_cache import get_market_status
        status = get_market_status()
        return jsonify({"code": 200, "data": status})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"获取市场状态失败: {e}"})


@market_bp.route("/intraday/5day")
def get_5day_intraday() -> Response:
    """5 日分时叠加 GET /api/local/market/intraday/5day?code=600519.SH"""
    code = request.args.get("code", "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})

    try:
        data = _get_source().get_5day_intraday(code)
        return _safe_json(data)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"5日分时查询异常: {e}"})


@market_bp.route("/overview")
def get_market_overview() -> Response:
    """市场概览 GET /api/local/market/overview?refresh=1

    refresh=1 时清除缓存强制重算（手动刷新按钮）。
    缓存策略：交易时段 30秒 TTL，收盘后当天有效。
    """
    refresh = request.args.get("refresh", 0, type=int)
    from client.services.market_cache import read_overview_history, reusable_overview

    def historical() -> Response:
        history = read_overview_history()
        if "data" in history:
            return _safe_json(history["data"]["overview"])
        unavailable = history["reason_code"] == "market_overview_unavailable"
        return jsonify({"code": 200 if unavailable else 500, "data": None,
                        "msg": history["error"], "reason_code": history["reason_code"]})

    try:
        # 数据源不可用时只读取带保存日的历史快照。
        from client.services.market_cache import get_cached_snapshot, set_cached_snapshot
        if not _source_available():
            return historical()
        if not refresh:
            cached = get_cached_snapshot("market_overview")
            if reusable_overview(cached):
                return _safe_json(cached)

        # 缓存缺失、旧统计口径、跨交易时段或强制刷新时，重新计算。
        data = _get_source().get_market_overview()

        if data:
            set_cached_snapshot("market_overview", data)
        else:
            return historical()

        return _safe_json(data)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"市场概览异常: {e}"})


def _limit_snapshot_response(data: Optional[dict[str, Any]]) -> Response:
    """统一标明最新与历史榜单的行情日，旧快照的保存日不能代填交易日。"""
    from client.services.market_aggregate import LIMIT_DAY_UNKNOWN
    from client.services.market_quote_time import BEIJING

    if data is None:
        return _safe_json(None)
    result = dict(data)
    today = datetime.now(BEIJING).date()
    try:
        day = date.fromisoformat(str(result.get("trade_date") or ""))
    except ValueError:
        day = None
    if day is None or day > today:
        result.update(trade_date=None, trade_date_warning=LIMIT_DAY_UNKNOWN)
    else:
        result["trade_date"] = day.isoformat()
        if result.get("date_basis") == "snapshot_saved" and result.get("as_of") != day.isoformat():
            warning = f"快照中的实际行情日为 {day.isoformat()}。"
            result["trade_date_warning"] = warning + (result.get("trade_date_warning") or "")
    if "is_trading_time" in result and (day != today or result.get("stale")):
        result["is_trading_time"] = False
    return _safe_json(result)


@market_bp.route("/limit-up-down")
def get_limit_up_down() -> Response:
    """涨跌停全景统计 GET /api/local/market/limit-up-down?refresh=1&date=2026-08-22

    date 参数：指定日期（YYYY-MM-DD），查历史快照缓存。不传 = 查当天/最新。
    refresh=1 时清除扫描缓存强制重算（仅对当天有效）。
    缓存策略：交易时段 30秒 TTL，收盘后当天有效。
    """
    refresh = request.args.get("refresh", 0, type=int)
    date_str = request.args.get("date", "").strip()
    try:
        from client.services.market_cache import (
            get_cached_snapshot, get_cached_snapshot_by_date, set_cached_snapshot,
        )

        # 查历史日期：直接走 DB 缓存，不触发扫描
        if date_str:
            cached = get_cached_snapshot_by_date("limit_up_down", date_str)
            if cached is not None:
                return _limit_snapshot_response(mark_saved_snapshot(cached, date_str))
            return jsonify({"code": 404, "msg": f"无 {date_str} 的涨跌停数据"})

        # 查当天：检查缓存（非强制刷新时）
        if not refresh:
            cached = get_cached_snapshot("limit_up_down")
            if cached is not None:
                if not _source_available():
                    return _limit_snapshot_response(_stale_cached_or_latest("limit_up_down", cached))
                if "trade_date" in cached:
                    return _limit_snapshot_response(cached)

        # 熔断已打开时不再尝试实时源，直接走 MySQL 最近快照
        if not _source_available():
            stale = _latest_stale_snapshot("limit_up_down")
            if stale is not None:
                return _limit_snapshot_response(stale)
            return jsonify({
                "code": 200,
                "data": None,
                "msg": "数据源未连接且无历史涨跌停数据",
            })

        # 缓存未命中或强制刷新，重新计算
        if refresh:
            from client.services.scan_cache import clear_scan_cache
            clear_scan_cache("limit_up_down")
        data = _get_source().get_limit_up_down_stats()

        # 写入缓存；实时源失败则回退 MySQL 最近快照
        if data:
            set_cached_snapshot("limit_up_down", data)
        else:
            data = _latest_stale_snapshot("limit_up_down")

        return _limit_snapshot_response(data)
    except Exception as e:
        return jsonify({"code": 500, "msg": f"涨跌停统计异常: {e}"})


@market_bp.route("/anomalies", methods=["GET"])
def market_anomalies() -> Response:
    """查询已采集的盘中异动，支持按交易日回看。"""
    from client.services.market_anomaly_store import query_market_anomalies

    raw = request.args.get("date")
    try:
        day = date.fromisoformat(raw) if raw else None
    except ValueError:
        return jsonify({"code": 400, "msg": "参数 date 必须为有效日期"}), 400
    return _safe_json(query_market_anomalies(day))


@market_bp.route("/limit-up-down/dates")
def get_limit_up_down_dates() -> Response:
    """可用日期列表 GET /api/local/market/limit-up-down/dates

    返回数据库中已缓存的涨跌停数据日期（倒序，最近优先）。
    """
    try:
        from client.services.market_cache import list_available_dates
        dates = list_available_dates("limit_up_down")
        return jsonify({"code": 200, "data": dates})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"查询可用日期失败: {e}"})


def _valid_full_intraday(item: dict[str, Any], count: int, code: str) -> bool:
    """逐股校验时间轴和数值列，避免单条异常破坏整批 JSON 或曲线。"""
    from client.services.intraday_cache import valid_intraday_values, valid_minute_text
    from client.services.market_review import INDEX_CODES

    times = item.get("times")
    if not isinstance(times, list) or len(times) != count or not all(map(valid_minute_text, times)):
        return False
    if any(a >= b for a, b in zip(times, times[1:])):
        return False
    for key in ("avg_prices", "volumes", "amounts"):
        values = item.get(key, [])
        if key == "avg_prices" and code in dict(INDEX_CODES):
            if values != [None] * count:
                return False
            continue
        if not valid_intraday_values(values, allow_zero=True) or len(values) != count:
            return False
    for key in ("opens", "highs", "lows"):
        values = item.get(key, [])
        if not valid_intraday_values(values) or len(values) not in (0, count):
            return False
    previous = item.get("pre_close")
    return (previous is None or valid_intraday_values([previous])) and valid_intraday_values(item.get("seed_prices", []))


@market_bp.route("/intraday/batch")
def get_batch_intraday() -> Response:
    """批量读取最多 40 只分时，逐股返回实际交易日与未取到数据的代码。

    默认提供保留首尾的至多 60 点缩略图。full=1 始终读取完整分时，
    指定日期时仅接受当日数据，历史缺失项沿用一次重试。
    """
    from client.services.intraday_cache import get_cached_intraday_batch, valid_intraday_values
    from client.services.market_quote_time import BEIJING

    today = datetime.now(BEIJING).date()
    codes_str = request.args.get("codes", "").strip().upper()
    requested = list(dict.fromkeys(c.strip() for c in codes_str.split(",") if c.strip()))
    if not requested:
        return jsonify({"code": 400, "msg": "参数 codes 必填，逗号分隔"})
    codes = requested[:40]
    full = request.args.get("full", "0") == "1"
    backfill = request.args.get("backfill", "0") == "1"
    date_str = request.args.get("date", "").strip()

    def parse_day(value: str) -> date:
        """仅接受 YYYY-MM-DD 与 YYYYMMDD，排除 ISO 周编号。"""
        day = date.fromisoformat(value)
        if value not in (day.isoformat(), day.isoformat().replace("-", "")):
            raise ValueError("交易日格式错误")
        return day

    try:
        target = parse_day(date_str) if date_str else None
    except ValueError:
        return jsonify({"code": 400, "msg": "date 必须是有效的交易日期，格式 YYYY-MM-DD"})

    data: dict[str, Any] = {}
    trade_dates: dict[str, str] = {}

    def accept(records: dict[str, dict], wanted: list[str]) -> None:
        """仅收录请求标的与日期相符的有效曲线，不代填未知的交易日。"""
        for code in wanted:
            item = records.get(code)
            if not isinstance(item, dict) or item.get("code", code) != code:
                continue
            prices = item.get("prices")
            if not prices or not valid_intraday_values(prices):
                continue
            if full and not _valid_full_intraday(item, len(prices), code):
                continue
            try:
                day = parse_day(str(item["trade_date"])) if item.get("trade_date") else None
            except ValueError:
                continue
            if (target and day != target) or (day and day > today):
                continue
            if day:
                trade_dates[code] = day.isoformat()
            if not full and len(prices) > 60:
                prices = [prices[i * (len(prices) - 1) // 59] for i in range(60)]
            data[code] = item if full else prices

    if target and not full:
        accept(get_cached_intraday_batch(codes, date_str), codes)

    failed = False
    for attempt in range(2 if target else 1):
        missing = [code for code in codes if code not in data]
        if not missing:
            break
        try:
            if target:
                records = _get_source().get_intraday_batch(missing, use_db_cache=False, date=date_str)
            else:
                records = _get_source().get_intraday_batch(missing, use_db_cache=not full, backfill=backfill)
            accept(records, missing)
            failed = False
        except Exception as exc:
            logger.warning("批量分时第 %d 次读取失败: %s", attempt + 1, exc)
            failed = True

    result: dict[str, Any] = {
        "code": 500 if failed and not data else 200, "data": data, "trade_dates": trade_dates,
        "missing_codes": [code for code in requested if code not in data],
    }
    if target:
        result["date"] = date_str
    if failed:
        result["msg"] = "部分分时读取失败，请检查行情连接后重试" if data else "分时读取失败，请检查行情连接后重试"
    return jsonify(result)


@market_bp.route("/intraday/download")
def download_intraday() -> Response:
    """下载并返回单只股票分时数据 GET /api/local/market/intraday/download?code=600519.SH

    前端异步补 sparkline 用：先下载缓存，再返回降采样价格数组。
    """
    code = request.args.get("code", "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    data = _get_source().get_intraday(code)
    if data and data.get("prices"):
        prices = data["prices"]
        if len(prices) > 60:
            step = len(prices) / 60
            prices = [prices[int(i * step)] for i in range(60)]
        return jsonify({"code": 200, "data": prices})
    return jsonify({"code": 200, "data": []})


@market_bp.route("/news/search")
def search_news() -> Response:
    """新闻全文搜索 GET /api/local/market/news/search?q=关键词&code=&limit=20

    MySQL FULLTEXT + ngram 中文分词（不可用时降级 LIKE）；code 可选限定单股。
    """
    from client.services.news_storage import search_news as _search
    q = request.args.get("q", "")
    code = (request.args.get("code") or "").strip()
    try:
        limit = int(request.args.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    try:
        data = _search(q, stock_code=code, limit=limit)
    except Exception as e:  # noqa: BLE001
        return jsonify({"code": 500, "msg": f"搜索失败：{e}"}), 500
    return jsonify({"code": 200, "data": data})


@market_bp.route("/news/fast")
def get_fast_news() -> Response:
    """返回已收录的主备快讯和逐源覆盖。"""
    from client.services.data_source import normalize_stock_code
    from client.services.fast_news import query_fast_news
    from client.services.market_feed_status import read_feed_status

    code = normalize_stock_code(request.args.get("code", ""))
    if not code and request.args.get("scope") != "market":
        return jsonify({"code": 400, "msg": "参数 code 必须为有效证券代码"}), 400
    return jsonify({"code": 200, "data": {"items": query_fast_news(code or None),
                                         "coverage": read_feed_status("fast_news")}})


@market_bp.route("/news/disclosures")
def get_disclosures() -> Response:
    """读取个股公告、原文和逐源采集状态。"""
    from client.services.data_source import normalize_stock_code
    from client.services.watch_disclosures import query_disclosures

    code = normalize_stock_code(request.args.get("code", ""))
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必须为有效证券代码"}), 400
    return _safe_json(query_disclosures(code))


@market_bp.route("/auction")
def get_market_auction() -> Response:
    """查询单股盘前竞价序列，或返回竞价排行与覆盖。"""
    from client.services.data_source import normalize_stock_code
    from client.services.market_auction import read_auction, read_stock_auction

    raw = request.args.get("date")
    try:
        day = date.fromisoformat(raw) if raw else None
    except ValueError:
        return jsonify({"code": 400, "msg": "参数 date 必须为有效日期"}), 400
    raw_code = request.args.get("code")
    if raw_code is not None:
        code = normalize_stock_code(raw_code)
        if not code:
            return jsonify({"code": 400, "msg": "参数 code 必须为有效证券代码"}), 400
        return _safe_json(read_stock_auction(code, day))
    return _safe_json(read_auction(day))


@market_bp.route("/fund-flows")
def get_fund_flows() -> Response:
    """读取免费个股分钟资金流或东方财富行业排行。"""
    from client.services.data_source import normalize_stock_code
    from client.services.market_funds import read_market_funds

    raw = request.args.get("code")
    code = normalize_stock_code(raw) if raw else None
    if raw and not code:
        return jsonify({"code": 400, "msg": "参数 code 必须为有效证券代码"}), 400
    return _safe_json(read_market_funds(code))


@market_bp.route("/index-basis")
def get_index_basis() -> Response:
    """读取明确的 IF 合约和同分钟沪深 300 指数基差。"""
    from client.services.market_index_futures import IF_PATTERN, read_index_basis

    contract = request.args.get("contract", "").strip().upper()
    if not IF_PATTERN.fullmatch(contract):
        return jsonify({"code": 400, "msg": "请提供 IF 合约全称，例如 IF2612"}), 400
    return _safe_json(read_index_basis(_get_source(), contract))


@market_bp.route("/news")
def get_news() -> Response:
    """个股新闻 GET /api/local/market/news?code=600519.SH&page=1&page_size=10（MySQL trade_stock_news）"""
    code = request.args.get("code", "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})

    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 10, type=int), 50)

    try:
        from client.services.news_storage import query_stock_news
        data = query_stock_news(code, page=page, page_size=page_size)
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"新闻查询异常: {e}"})


# ── 板块数据 ─────────────────────────────────────────

@market_bp.route("/sectors")
def sector_list() -> Response:
    """板块列表 GET /api/local/market/sectors?refresh=1"""
    refresh = request.args.get("refresh", 0, type=int)
    try:
        if refresh:
            from client.services.market_service import get_market_service
            get_market_service()._refresh_sector_cache()
        data = _get_source().get_sector_list()
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


@market_bp.route("/sectors/rankings")
def sector_rankings() -> Response:
    """板块涨跌幅排名 GET /api/local/market/sectors/rankings?top_n=20&refresh=1

    refresh=1 时清除扫描缓存强制重算（手动刷新按钮）。
    缓存策略：交易时段 60秒 TTL，收盘后当天有效。
    """
    top_n = request.args.get("top_n", 20, type=int)
    top_n = max(5, min(100, top_n))
    refresh = request.args.get("refresh", 0, type=int)
    try:
        source = _get_source()
        # 1. 检查缓存（非强制刷新时）
        from client.services.market_cache import get_cached_snapshot, set_cached_snapshot
        cache_key = f"sector_rankings_{top_n}"
        if not source.check_connection():
            return _sector_error({"reason_code": "sector_source_unavailable",
                                  "error": "实时板块行情暂不可用：QMT 未连接、已停用或正在恢复"})
        if not refresh:
            cached = get_cached_snapshot(cache_key)
            if isinstance(cached, dict) and cached.get("as_of") and cached.get("data"):
                return jsonify({"code": 200, **cached})

        # 2. 缓存未命中或强制刷新，重新计算
        if refresh:
            from client.services.scan_cache import clear_scan_cache
            clear_scan_cache("sectors_performance")
        result = source.query_sector(top_n=top_n, dated=True)
        if "error" in result:
            return _sector_error(result)
        data = result["data"]

        # 3. 写入缓存
        if data:
            set_cached_snapshot(cache_key, result)

        return jsonify({"code": 200, **result})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


@market_bp.route("/sectors/<name>/members")
def sector_members(name: str) -> Response:
    """板块成分股 GET /api/local/market/sectors/<name>/members"""
    try:
        codes = _get_source().get_sector_members(name)
        data = [{"code": c, "name": ""} for c in codes]
        # 批量获取名称（走数据源批量接口）
        if codes:
            names = _get_source().get_stock_names(codes)
            for item in data:
                item["name"] = names.get(item["code"], "") or ""
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


@market_bp.route("/sectors/<name>/performance")
def sector_performance(name: str) -> Response:
    """板块行情聚合 GET /api/local/market/sectors/<name>/performance"""
    try:
        result = _get_source().query_sector(sector_name=name, dated=True)
        return _sector_error(result) if "error" in result else jsonify({"code": 200, **result})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


def _sector_error(result: dict[str, Any]) -> Response:
    reason = result["reason_code"]
    code = 404 if reason in {"sector_not_found", "sector_no_quotes"} else 503
    return jsonify({"code": code, "msg": result["error"], "reason_code": reason, "data": None})


# ── 市场情绪（§12.3） ─────────────────────────────────────

@market_bp.get("/sector-rotation")
def sector_rotation() -> Response | tuple[Response, int]:
    """读取板块日终榜及指定板块的归档证据。"""
    from client.services.sector_rotation import attach_rotation_comparison, query_sector_rotation
    from client.services.sector_rotation_jobs import rotation_metric

    try:
        window = int(request.args.get("window", "5"))
        metric = rotation_metric(request.args.get("metric", "return"))
        mode = request.args.get("mode", "daily")
        group = request.args.get("group", "industry")
        trade_date = request.args.get("date", "")
        board = request.args.get("board_id", "")
        version = request.args.get("version", "")
        if metric == "fund_flow":
            from client.services.sector_rotation_fund_archive import query_fund_rotation

            if mode != "daily" or request.args.get("slot"):
                raise ValueError("资金轮动仅支持日终归档")
            result = query_fund_rotation(group=group, trade_date=trade_date, window=window, board_id=board,
                                         version=version, limit=None, direction=request.args.get("direction", "up"))
        else:
            result = query_sector_rotation(mode=mode, trade_date=trade_date, group=group, window=window,
                                           board_id=board, slot=request.args.get("slot", ""), version=version, limit=None)
        if mode == "daily" and request.args.get("with_comparison") == "1":
            attach_rotation_comparison(result, group=group, window=window, metric=metric,
                                       version=request.args.get("comparison_version", ""))
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception:
        logger.exception("读取板块轮动归档失败")
        return jsonify({"code": 503, "msg": "无法读取板块轮动归档"}), 503
    return _safe_json(result)


@market_bp.get("/sector-rotation/matrix")
def sector_rotation_matrix() -> Response | tuple[Response, int]:
    """读取五个实际开市日各自归档的轮动排行。"""
    from client.services.sector_rotation import attach_rotation_comparison, query_sector_rotation_matrix
    from client.services.sector_rotation_jobs import rotation_metric

    try:
        metric = rotation_metric(request.args.get("metric", "return"))
        group, window = request.args.get("group", "industry"), int(request.args.get("window", "5"))
        query = query_sector_rotation_matrix
        if metric == "fund_flow":
            from client.services.sector_rotation_fund_archive import query_fund_matrix

            query = query_fund_matrix
        result = query(trade_date=request.args.get("date", ""), version=request.args.get("version", ""),
                       window=window, group=group, direction=request.args.get("direction", "up"))
        if request.args.get("with_comparison") == "1":
            attach_rotation_comparison(result, group=group, window=window, metric=metric,
                                       version=request.args.get("comparison_version", ""))
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception:
        logger.exception("读取板块轮动矩阵失败")
        return jsonify({"code": 503, "msg": "无法读取板块轮动矩阵"}), 503
    return _safe_json(result)


@market_bp.get("/sector-rotation/changes")
def sector_rotation_changes() -> Response | tuple[Response, int]:
    """读取日终板块状态变化及相应的归档证据。"""
    from client.services.sector_rotation_changes import query_sector_rotation_changes

    try:
        result = query_sector_rotation_changes(trade_date=request.args.get("date", ""), group=request.args.get("group", "industry"),
            window=int(request.args.get("window", "5")), signal=request.args.get("signal", "all"), board_id=request.args.get("board_id", ""),
            version=request.args.get("version", ""), fund_version=request.args.get("fund_version", ""))
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception:
        logger.exception("读取板块轮动变化失败")
        return jsonify({"code": 503, "msg": "无法读取板块轮动变化"}), 503
    return _safe_json(result)


@market_bp.get("/sector-rotation/dates")
def sector_rotation_dates() -> Response | tuple[Response, int]:
    """查看分类轮动月历及可补全的归档缺口。"""
    from client.services.sector_rotation_jobs import read_rotation_calendar, rotation_group, rotation_metric, rotation_month

    month = request.args.get("month")
    try:
        first = rotation_month(month) if month is not None else None
        group = rotation_group(request.args.get("group", "industry"))
        if request.args.get("metric") == "intraday":
            from datetime import datetime
            from client.services.report_dates import BEIJING
            from client.services.sector_rotation_intraday import intraday_calendar

            return _safe_json(intraday_calendar(first, group, now=datetime.now(BEIJING)))
        metric = rotation_metric(request.args.get("metric", "return"))
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    try:
        if metric == "fund_flow":
            from client.services.sector_rotation_fund_jobs import read_fund_calendar

            return _safe_json(read_fund_calendar(first, group=group))
        return _safe_json(read_rotation_calendar(first, group=group))
    except Exception:
        logger.exception("读取板块轮动月历失败")
        return jsonify({"code": 503, "msg": "无法读取板块轮动月历"}), 503


@market_bp.route("/sentiment")
def market_sentiment() -> Response:
    """市场情绪综合指标 GET /api/local/market/sentiment?refresh=1

    refresh=1 时清除扫描缓存强制重算（手动刷新按钮）。
    返回综合分/涨跌比/成交额变化/涨跌停比/大小盘等指标。
    缓存策略：交易时段 30秒 TTL，收盘后当天有效。
    """
    refresh = request.args.get("refresh", 0, type=int)
    try:
        # 1. 检查缓存（非强制刷新时）
        from client.services.market_cache import get_cached_snapshot, set_cached_snapshot
        if not refresh:
            cached = get_cached_snapshot("market_sentiment")
            if cached is not None:
                if not _source_available():
                    return jsonify({"code": 200, "data": _stale_cached_or_latest("market_sentiment", cached)})
                if cached.get("trade_date") and cached.get("universe"):
                    return jsonify({"code": 200, "data": cached})

        # 2. 熔断已打开时不再尝试实时源，直接走 MySQL 最近快照
        if not _source_available():
            stale = _latest_stale_snapshot("market_sentiment")
            if stale is not None:
                return jsonify({"code": 200, "data": stale})
            return jsonify({
                "code": 200,
                "data": None,
                "msg": "数据源未连接且无历史市场情绪数据",
            })

        # 3. 缓存未命中或强制刷新，重新计算
        if refresh:
            from client.services.scan_cache import clear_scan_cache
            clear_scan_cache("market_sentiment")
        data = _get_source().get_market_sentiment()
        if data is None:
            data = _latest_stale_snapshot("market_sentiment")
            if data is None:
                return jsonify({
                    "code": 200,
                    "data": None,
                    "msg": "数据源未连接且无历史市场情绪数据",
                })
            return jsonify({"code": 200, "data": data})

        # 3. 写入缓存
        set_cached_snapshot("market_sentiment", data)

        return jsonify({"code": 200, "data": data})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"市场情绪异常: {e}"})


@market_bp.route("/env")
def market_env_endpoint() -> Response:
    """大盘趋势/震荡环境 GET /api/local/market/env?refresh=1

    全市场 ADX 分布判定趋势市/震荡市/过渡市（趋势股占比 + 平均 ADX）。
    refresh=1 时清空缓存强制重算（软过期缓存默认后台刷新，用户不阻塞）。
    """
    refresh = request.args.get("refresh", 0, type=int)
    try:
        if refresh:
            from client.services.market_env import clear_market_env
            clear_market_env()
        from client.services.market_env import get_market_env
        return jsonify({"code": 200, "data": get_market_env()})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"市场环境异常: {e}"})


@market_bp.route("/sentiment/sectors")
def sentiment_sectors() -> Response:
    """板块情绪排名 GET /api/local/market/sentiment/sectors?top_n=10&direction=top

    direction: top（情绪最强，默认）/ bottom（情绪最弱）
    """
    top_n = request.args.get("top_n", 10, type=int)
    top_n = max(5, min(50, top_n))
    direction = request.args.get("direction", "top")
    if direction not in ("top", "bottom"):
        direction = "top"
    try:
        result = _get_source().query_sector(top_n=top_n, direction=direction, dated=True)
        return _sector_error(result) if "error" in result else jsonify({"code": 200, **result})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"板块情绪异常: {e}"})


@market_bp.route("/sentiment/history")
def sentiment_history() -> Response:
    """情绪走势历史 GET /api/local/market/sentiment/history?days=30"""
    days = request.args.get("days", 30, type=int)
    days = max(1, min(120, days))
    try:
        data = _get_source().get_sentiment_history(days=days)
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"情绪历史异常: {e}"})


# ── 宏观经济数据（§17） ─────────────────────────────────────

@market_bp.route("/macro")
def macro_indicators() -> Response:
    """宏观指标查询 GET /api/local/market/macro?indicator=cpi&limit=3

    indicator 可选: cpi/ppi/pmi/m2/social_financing/lpr_1y/lpr_5y/bond_cn_10y/bond_us_10y，不传返回全部最新一期。
    """
    indicator = (request.args.get("indicator") or "").strip()
    limit = min(request.args.get("limit", 1, type=int), 30)
    limit = max(1, limit)
    try:
        from client.tools.market_tools import get_macro_indicators
        data = get_macro_indicators(indicator=indicator, limit=limit)
        return jsonify({"code": 200, "data": data["data"], "total": data["total"]})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"宏观指标查询异常: {e}"})


@market_bp.route("/macro/collect", methods=["POST"])
def macro_collect() -> Response:
    """兼容旧宏观触发地址，与数据中心共用锁和历史记录。"""
    from client.services.task_registry import trigger_task

    return jsonify({"code": 200, "data": trigger_task("macro", manual=True)})


# ── 个股财务数据（§6.5） ─────────────────────────────────────

@market_bp.route("/financial")
def financial_data() -> Response:
    """个股财务数据查询 GET /api/local/market/financial?code=600519.SH&report_type=Q1"""
    code = (request.args.get("code") or "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    report_type = (request.args.get("report_type") or "").strip()
    try:
        from client.services.financial_storage import query_stock_financial
        if report_type and report_type not in {"Q1", "Q2", "Q3", "Q4"}:
            return jsonify({"code": 400, "msg": "report_type 必须为 Q1/Q2/Q3/Q4"})
        values = query_stock_financial(code, report_type=report_type)
        return jsonify({"code": 200, "data": values["items"], "total": values["total"]})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"财务数据查询异常: {e}"})


# ── 个股财务异步采集 ──
_financial_collecting: set = set()
_financial_collect_lock = threading.Lock()


@market_bp.route("/financial/collect", methods=["POST"])
def financial_collect() -> Response:
    """触发个股财务数据异步采集 POST /api/local/market/financial/collect

    后台线程走当前激活数据源采集（共享内存通道），
    统一写 MySQL trade_stock_financial，立即返回，不阻塞页面。
    同一股票采集期间重复请求返回采集中状态。
    """
    body = request.get_json(silent=True) or {}
    code = (body.get("code") or request.args.get("code", "") or "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})

    with _financial_collect_lock:
        if code in _financial_collecting:
            return jsonify({"code": 200, "data": {"code": code, "status": "collecting"}})
        _financial_collecting.add(code)

    def _run() -> None:
        try:
            _get_source().collect_financial(code)
        except Exception as e:
            logger.warning(f"[financial] 采集 {code} 失败: {e}")
        finally:
            with _financial_collect_lock:
                _financial_collecting.discard(code)

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"code": 200, "data": {"code": code, "status": "collecting"}})


@market_bp.route("/financial/collect-all", methods=["POST"])
def financial_collect_all() -> Response:
    """兼容旧采集接口；与数据中心及定时采集共用运行状态和历史。"""
    from client.services.task_registry import trigger_task

    result = trigger_task("financial", manual=True)
    return jsonify({"code": 200, "data": {
        "collecting": bool(result.get("triggered") or result.get("reason") == "running"),
    }})


@market_bp.route("/news/fetch", methods=["GET", "POST"])
def fetch_news() -> Response:
    """发起个股新闻刷新或读取该股采集与精析状态。"""
    from client.services.data_source import normalize_stock_code
    from client.services.news_refresh import request_stock_news_refresh, stock_news_refresh_status

    body = request.get_json(silent=True) or {}
    code = normalize_stock_code(str(body.get("code") or request.args.get("code", "")))
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必须为有效证券代码"}), 400
    state = (stock_news_refresh_status(code) if request.method == "GET"
             else request_stock_news_refresh(code, force=body.get("force") is True))
    return jsonify({"code": 200, "data": state})


# ── 研报数据（§12 研报数据采集） ───────────────────

@market_bp.route("/report/consensus")
def report_consensus() -> Response:
    """研报查询 GET /api/local/market/report/consensus?code=600519.SH&page=1&page_size=10

    分页查单股研报（东财评级 + 同花顺一致预期，按 report_date 倒序），
    返回 total/items 与评级分布 rating_dist（不随分页变化）。
    数据源：MySQL trade_report_consensus。
    """
    code = (request.args.get("code") or "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(1, int(request.args.get("page_size", 10))), 100)
    except (TypeError, ValueError):
        page_size = 10
    try:
        from client.services.report_storage import query_stock_report
        data = query_stock_report(code, page=page, page_size=page_size)
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        logger.warning(f"[report] 查询 {code} 失败: {e}")
        return jsonify({"code": 500, "msg": f"研报查询异常: {e}"})


_report_collect_lock = threading.Lock()
_report_collecting: set = set()


@market_bp.route("/report/collect", methods=["POST"])
def report_collect() -> Response:
    """触发个股研报异步采集 POST /api/local/market/report/collect

    后台线程调 AkShare（东财评级 + 同花顺一致预期）增量入库 MySQL，
    立即返回不阻塞；同一股票采集中重复请求返回采集中状态。
    """
    body = request.get_json(silent=True) or {}
    code = (body.get("code") or request.args.get("code", "") or "").strip().upper()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"})

    with _report_collect_lock:
        if code in _report_collecting:
            return jsonify({"code": 200, "data": {"code": code, "status": "collecting"}})
        _report_collecting.add(code)

    def _run() -> None:
        try:
            from client.services.report_collector import ReportDataCollector
            ReportDataCollector().collect_for_stock(code)
        except Exception as e:
            logger.warning(f"[report] 采集 {code} 失败: {e}")
        finally:
            with _report_collect_lock:
                _report_collecting.discard(code)

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"code": 200, "data": {"code": code, "status": "collecting"}})


# ── 财经日历（05 §18 / 14-财经日历数据采集SPEC） ─────────────────────

@market_bp.route("/calendar")
def calendar_events() -> Response:
    """财经日历查询 GET /api/local/market/calendar?days_ahead=30&country=&importance=&category=

    返回今天起未来 N 天事件，按重要性降序；country/importance/category 可选过滤。
    """
    try:
        from client.tools.market_tools import get_calendar_events
        data = get_calendar_events(
            days_ahead=request.args.get("days_ahead", 30, type=int),
            country=(request.args.get("country") or "").strip(),
            importance=(request.args.get("importance") or "").strip(),
            category=(request.args.get("category") or "").strip(),
        )
        return jsonify({"code": 200, "data": data["data"], "total": data["total"]})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"财经日历查询异常: {e}"})


@market_bp.route("/calendar/collect", methods=["POST"])
def calendar_collect() -> Response:
    """手动采集财经日历，与定时任务共用防重入和运行记录。"""
    return _trigger_market_collection("calendar", "财经日历")


# ── 关键催化剂（05 §18.3 / 16-关键催化剂采集SPEC） ─────────────────────

@market_bp.route("/catalyst")
def catalyst_events() -> Response:
    """催化剂事件查询 GET /api/local/market/catalyst?days_ahead=180&importance=

    返回有原文的未来催化剂排期（政策、行业活动和国际事件），
    按重要性降序；importance 可选过滤（high/medium/low）。
    """
    try:
        from client.tools.market_tools import get_catalyst_events
        data = get_catalyst_events(
            days_ahead=request.args.get("days_ahead", 180, type=int),
            importance=(request.args.get("importance") or "").strip(),
        )
        return jsonify({"code": 200, "data": data["data"], "total": data["total"]})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"催化剂事件查询异常: {e}"})


@market_bp.route("/catalyst/collect", methods=["POST"])
def catalyst_collect() -> Response:
    """手动采集关键催化剂，与定时任务共用防重入和运行记录。"""
    return _trigger_market_collection("catalyst", "催化剂事件")


def _trigger_market_collection(key: str, label: str) -> Response:
    """保留行情页采集响应格式，并返回是否启动了新一轮采集。"""
    from client.services.task_registry import trigger_task

    try:
        result = trigger_task(key, manual=True)
        return jsonify({"code": 200, "data": {"status": "collecting", **result}})
    except Exception as e:
        return jsonify({"code": 500, "msg": f"{label}采集异常: {e}"})


@market_bp.route("/report/collect-all", methods=["POST"])
def report_collect_all() -> Response:
    """兼容旧全市场入口，与数据中心及调度共用状态、互斥与运行记录。"""
    from client.services.task_registry import trigger_task

    result = trigger_task("report", manual=True)
    return jsonify({"code": 200, "data": {
        "collecting": result["triggered"] or result.get("reason") == "running",
        **result,
    }})


@market_bp.route("/kline/collect-all", methods=["POST"])
def kline_collect_all() -> Response:
    """兼容旧日线采集入口，统一触发通达信导入任务。"""
    from client.services.report_dates import BEIJING
    from client.services.task_registry import trigger_task

    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"code": 400, "msg": "请求体必须是 JSON 对象"})
    raw_start = request.args.get("backfill_start", payload.get("backfill_start"))
    backfill_start = None
    if raw_start not in (None, ""):
        from datetime import datetime
        try:
            backfill_start = datetime.strptime(raw_start, "%Y-%m-%d").date()
            if raw_start != backfill_start.isoformat():
                raise ValueError("日期格式不规范")
        except (TypeError, ValueError):
            return jsonify({"code": 400, "msg": f"backfill_start 格式应为 YYYY-MM-DD: {raw_start}"})
        if backfill_start > datetime.now(BEIJING).date():
            return jsonify({"code": 400, "msg": f"backfill_start 不能是未来日期: {raw_start}"})

    raw_budget = request.args.get("repair_budget", payload.get("repair_budget"))
    repair_budget = None
    if raw_budget not in (None, ""):
        try:
            if isinstance(raw_budget, bool) or not isinstance(raw_budget, (str, int)):
                raise ValueError("预算必须为整数")
            repair_budget = int(raw_budget)
        except (TypeError, ValueError):
            return jsonify({"code": 400, "msg": f"repair_budget 应为整数: {raw_budget}"})
        if repair_budget < 0:
            return jsonify({"code": 400, "msg": f"repair_budget 不能为负: {raw_budget}"})

    start = backfill_start.isoformat() if backfill_start else None
    params: dict[str, object] = {"mode": "daily"}
    if start:
        params.update(start_date=start, backfill=True)
    result = trigger_task("tdx_import", manual=True, params=params)
    return jsonify({"code": 200, "data": {
        "collecting": bool(result.get("triggered") or result.get("reason") == "running"),
        "source": "tdx",
        "reason": result.get("reason"),
        "backfill_start": start,
        "repair_budget": repair_budget,
    }})


# ── K 线形态选股雷达（02-14 spec） ─────────────────────

@market_bp.route("/patterns")
def market_patterns() -> Response:
    """形态聚合统计 GET /api/local/market/patterns?date=&refresh=

    全市场 TA-Lib CDL 形态扫描（trade_stock_daily 日K），返回各形态命中统计
    （表格数据）：date=YYYY-MM-DD 回溯历史某交易日，refresh=1 强制重算。
    """
    date = (request.args.get("date") or "").strip() or None
    refresh = request.args.get("refresh", 0, type=int)
    try:
        if refresh:
            from client.services.scan_cache import clear_scan_cache
            clear_scan_cache("patterns_raw")
        from client.services.pattern_scanner import PatternScanner
        scanner = PatternScanner()
        data = scanner.scan_all(date=scanner.resolve_date(date))
        return jsonify({"code": 200, "data": data})
    except Exception as e:
        logger.warning(f"[patterns] 形态扫描异常: {e}")
        return jsonify({"code": 500, "msg": f"形态扫描异常: {e}"})


@market_bp.route("/patterns/<func>")
def market_pattern_detail(func: str) -> Response:
    """单形态个股列表 GET /api/local/market/patterns/<func>?date=&refresh=

    返回命中该形态的个股列表（代码/名称/收盘/涨跌/信号强度），
    名称走数据源 get_stock_names 批量获取；func 非法返回 400。
    """
    func = (func or "").strip().upper()
    date = (request.args.get("date") or "").strip() or None
    refresh = request.args.get("refresh", 0, type=int)

    from client.services.pattern_scanner import PatternScanner, is_valid_pattern
    if not is_valid_pattern(func):
        return jsonify({"code": 400, "msg": f"未知形态: {func}"})

    try:
        if refresh:
            from client.services.scan_cache import clear_scan_cache
            clear_scan_cache("patterns_raw")
        scanner = PatternScanner()
        data = scanner.scan_pattern(func, date=scanner.resolve_date(date))
        codes = [i["code"] for i in data["items"]]
        if codes:
            from client.services.pattern_scanner import fetch_stock_names
            names = fetch_stock_names(codes)
            for item in data["items"]:
                item["name"] = names.get(item["code"], "") or ""
        return jsonify({"code": 200, "data": data})
    except ValueError as e:
        return jsonify({"code": 400, "msg": str(e)})
    except Exception as e:
        logger.warning(f"[patterns] 形态个股查询异常: {e}")
        return jsonify({"code": 500, "msg": f"形态个股查询异常: {e}"})


# ── 分时资金特征（30-SPEC，估算口径） ─────────────────


@market_bp.route("/fund-features")
def fund_features_api() -> Response:
    """5日分时资金特征估算 GET /api/local/market/fund-features?code=xxx

    基于分钟量价的"疑似主力"估算（非交易所精确大单数据），
    供交易计划生成链路与（P2）个股详情页使用。
    """
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"}), 400
    from client.services.intraday_fund_features import get_fund_features
    return jsonify({"code": 200, "data": get_fund_features(code)})


@market_bp.get("/intraday-ml/markers")
def intraday_ml_markers() -> Response | tuple[Response, int]:
    """按个股详情图表的日期和末根分钟查询 ML 拐点及双向概率。"""
    code = normalize_code_or_raw(request.args.get("code", ""))
    date_text = request.args.get("date", "")
    until = request.args.get("until", "")
    try:
        trade_date = date.fromisoformat(date_text)
        if not code or trade_date.isoformat() != date_text or datetime.strptime(until, "%H%M").strftime("%H%M") != until:
            raise ValueError("请求参数不规范")
    except ValueError:
        return jsonify({"code": 400, "msg": "需要股票代码、YYYY-MM-DD 交易日和 HHMM 分钟"}), 400

    from client.services.intraday_ml import IntradayMlUnavailable, IntradayMlUnsupported, get_intraday_ml_markers

    try:
        return _safe_json(get_intraday_ml_markers(code, trade_date, until))
    except IntradayMlUnsupported as exc:
        return jsonify({"code": 422, "msg": str(exc)}), 422
    except (IntradayMlUnavailable, ConnectionError) as exc:
        return jsonify({"code": 503, "msg": str(exc)}), 503
    except (FileNotFoundError, ImportError):
        logger.exception("分时 ML 模型文件或运行依赖不可用")
        return jsonify({"code": 503, "msg": "分时 ML 模型文件或运行依赖不可用"}), 503
    except Exception:
        logger.exception("分时 ML 推理失败: %s %s", code, date_text)
        return jsonify({"code": 503, "msg": "分时 ML 推理失败，请检查后端日志"}), 503


# ── 分时战术信号（spec 63，多因子顺势） ─────────────────


@market_bp.route("/intraday-tactics/advice")
def intraday_tactics_advice() -> Response:
    """持仓分时多因子顺势信号 GET /api/local/market/intraday-tactics/advice?code=xxx

    参考信号，非交易指令（spec 63 §0.5：train/test 同号、edge 约 +0.17%）。
    """
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"}), 400
    from client.services.intraday_tactics import get_tactical_advice
    return jsonify({"code": 200, "data": get_tactical_advice(code)})


@market_bp.route("/intraday-tactics/profile/refresh", methods=["POST"])
def intraday_tactics_profile_refresh() -> Response:
    """重建个股分时风格画像 POST /api/local/market/intraday-tactics/profile/refresh"""
    body = request.get_json(silent=True) or {}
    code = str(body.get("code") or request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "code 必填"}), 400
    from client.services.intraday_tactics_advanced import refresh_profile
    try:
        data = refresh_profile(code, days=int(body.get("days") or 60))
        return jsonify({"code": 200, "data": data})
    except Exception as e:  # noqa: BLE001
        return jsonify({"code": 500, "msg": f"画像重建失败: {e}"}), 500


@market_bp.route("/intraday-tactics/markers")
def intraday_tactics_markers() -> Response:
    """分时图买卖点标记 GET /api/local/market/intraday-tactics/markers?code=xxx

    逐分钟 walk-forward 的顺势方向翻转点（无前视）；参考信号，非交易指令。
    """
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"}), 400
    from client.services.intraday_tactics import get_tactical_markers
    return jsonify({"code": 200, "data": get_tactical_markers(code)})


# ── 分时走势分析（07-02-SPEC） ─────────────────────────


@market_bp.route("/intraday-analysis")
def intraday_analysis_api() -> Response:
    """当日分时走势分析 GET /api/local/market/intraday-analysis?code=xxx

    规则提炼（复用 intraday_metrics / daily_metrics / 5日资金特征）+ LLM 自然语言解读。
    返回 {available, verdict, text, as_of, session, metrics}；LLM 不可用时
    available=false（不报错）。
    """
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify({"code": 400, "msg": "参数 code 必填"}), 400
    from client.services.intraday_analysis import analyze_intraday
    try:
        return jsonify({"code": 200, "data": analyze_intraday(code)})
    except observe.EvidenceError as error:
        return jsonify({"code": 503, "msg": "分时分析执行证据保存失败", "data": {
            "error_kind": observe.PERSIST_FAILURE, "trace_id": error.trace_id,
        }}), 503


@market_bp.get("/impact-factors")
def impact_factors() -> Response | tuple[Response, int]:
    """读取只读市场观察及公开事件证据。"""
    from client.services.impact_market import read_market_observation

    try:
        return _safe_json(read_market_observation(
            scope=request.args.get("scope", "market"), board_id=request.args.get("board_id", ""),
            trade_date=request.args.get("date", ""), mode=request.args.get("mode", ""),
            known_at=request.args.get("known_at", ""),
        ))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400


@market_bp.get("/impact-factors/close/stock")
@market_bp.get("/impact-factors/close/watchlist")
@market_bp.get("/impact-factors/close/industry")
def impact_close_factors() -> Response | tuple[Response, int]:
    """个股、自选及行业榜读取同日同版本的收盘因子。"""
    from client.services.close_factors import read_stock_close, read_watch_close

    day, version = request.args.get("date", ""), request.args.get("version", "")
    try:
        if request.path.endswith("/industry"):
            from client.services.close_applications import read_industry_confirmation

            return _safe_json(read_industry_confirmation(day, request.args.get("industry_version", ""),
                              int(request.args.get("window", "5")), request.args.get("board_id", ""), version))
        if request.path.endswith("/stock"):
            return _safe_json(read_stock_close(request.args.get("code", ""), day, version))
        return _safe_json(read_watch_close(day, version))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    except LookupError as error:
        return jsonify({"code": 404, "msg": str(error)}), 404


@market_bp.get("/impact-factors/research/factors")
def impact_factor_catalog() -> Response:
    """提供可选因子目录与当前页面默认勾选项。"""
    from client.services.factor_research import DEFAULT_RESEARCH_SELECTION, factor_definitions

    return _safe_json({"factors": [
        {**factor, "recommended": factor["key"] in DEFAULT_RESEARCH_SELECTION} for factor in factor_definitions()
    ]})


@market_bp.get("/impact-factors/selection/factors")
def factor_selection_catalog() -> Response:
    """读取强势板块选股与历史检验共用的因子目录。"""
    from client.services.factor_selection import selection_catalog

    return _safe_json(selection_catalog())


@market_bp.get("/impact-factors/selection/boards")
def factor_selection_boards() -> Response | tuple[Response, int]:
    """读取最近已收盘的强势行业及其有效覆盖。"""
    from client.services.impact_selection import read_selection_boards

    try:
        return _safe_json(read_selection_boards())
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400


@market_bp.get("/impact-factors/selection/ranking")
def factor_selection_ranking() -> Response | tuple[Response, int]:
    """从所选行业中按同一套因子等权排名。"""
    from client.services.factor_selection import REFERENCE_SELECTION_KEYS
    from client.services.impact_selection import read_selection_ranking

    try:
        top_stocks = int(request.args.get("top_stocks", "5"))
        sample = int(request.args.get("sample_per_industry", "15"))
    except ValueError:
        return jsonify({"code": 400, "msg": "展示条数和候选上限须为整数"}), 400
    try:
        return _safe_json(read_selection_ranking(
            request.args.get("trade_date", ""), request.args.get("board_ids", "").split(","),
            request.args["factor_keys"].split(",") if "factor_keys" in request.args else REFERENCE_SELECTION_KEYS,
            top_stocks, sample,
        ))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400


@market_bp.get("/impact-factors/research")
def impact_factor_research() -> Response | tuple[Response, int]:
    """按报告编号读取因子检验和冻结证据。"""
    from client.services.factor_research_run import read_research

    try:
        return _safe_json(read_research(request.args.get("run_id", ""), request.args.get("signal_date", ""),
                                        request.args.get("stock_code", "")))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400


@market_bp.get("/impact-factors/research/regimes")
def impact_factor_regimes() -> Response | tuple[Response, int]:
    """按样本与持有期读取信号日行情分层及逐日指数依据。"""
    from client.services.factor_regimes import read_regime_study

    try:
        return _safe_json(read_regime_study(request.args.get("study_id", ""), request.args.get("segment", ""),
                                            request.args.get("holding_days", "5")))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    except LookupError as error:
        return jsonify({"code": 404, "msg": str(error)}), 404


@market_bp.get("/impact-factors/research/industry-replay")
def impact_industry_replay() -> Response | tuple[Response, int]:
    """读取强势行业研究的分段汇总或信号日入选证据。"""
    from client.services.industry_replay import read_industry_day, read_industry_replay

    run_id = request.args.get("run_id", "")
    signal = request.args.get("signal_date", "")
    holding = request.args.get("holding_days", "")
    stock_code = request.args.get("stock_code", "")
    try:
        if signal or holding or stock_code:
            return _safe_json(read_industry_day(run_id, signal, holding, stock_code))
        return _safe_json(read_industry_replay(run_id))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    except LookupError as error:
        return jsonify({"code": 404, "msg": str(error)}), 404


@market_bp.get("/impact-factors/research/industry-replay/status")
def impact_industry_replay_status() -> Response | tuple[Response, int]:
    """读取所选强势行业归档的复算进度及回执。"""
    from client.services.industry_replay import read_industry_replay_status

    try:
        return _safe_json(read_industry_replay_status(request.args.get("run_id", "")))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    except LookupError as error:
        return jsonify({"code": 404, "msg": str(error)}), 404
