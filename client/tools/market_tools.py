"""
行情数据 Action 工具集

LLM 可通过这些工具查询实时行情、K 线、涨跌停、市场概览和个股新闻。
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Any, Literal, Optional

from client.services.company_event_contract import CompanyEventInput
from client.services.company_event_progress import query_company_event_progress
from client.services.company_ir import query_company_ir_activity
from client.services.company_ir_contract import CompanyIrInput
from client.services.etf_holdings_comparison import query_etf_holdings_comparison
from client.services.etf_holdings_contract import EtfHoldingsInput
from client.services.market_indicator_contract import MarketIndicatorInput
from client.services.market_indicators import fin_base_market_indicator_query
from client.services.market_stock_selection import StockSelectionInput, stock_select
from client.services.stock_move_explanation import StockMoveInput, explain_stock_move
from client.services.operating_indicator_contract import OperatingIndicatorInput
from client.services.operating_indicators import fin_base_oper_indicator_query
from client.services.stock_indicators import IndicatorInput, fin_base_stock_indicator_query
from client.services.stock_unlock_reduction import query_stock_unlock_reduction
from client.services.stock_unlock_reduction_contract import StockUnlockReductionInput
from client.tools.deps import _get_source
from client.tools.deps import as_int, as_str, normalize_code_or_raw

logger = logging.getLogger(__name__)


def get_5day_intraday(
    code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
) -> dict:
    """读取一只证券近五个交易日的分时价格、均价和成交量。

    适用：需要最近五个交易日的分时原值或叠加对比。只填证券代码，日期范围由最新交易日决定。
    当日强弱和量能的文字解读用 analyze_intraday。查询指定历史时点的价格和技术数值用市场指标查询，按实际支持的周期取数。
    """
    code = as_str(code)
    if not code:
        return {"error": "缺少参数: code"}

    # 代码归一（6 位补后缀 / 已带后缀转大写）；识别失败保留原值，
    # 不再猜 `.SH` —— 猜错市场会把深证指数 399006 当成沪市股票报「无数据」
    code = normalize_code_or_raw(code)

    data = _get_source().get_5day_intraday(code)
    if data is None:
        return {"error": f"未找到 {code} 的 5 日分时数据", "reason_code": "intraday_unavailable"}
    return {"data": data}


def get_intraday_data(
    code: Annotated[str, "证券代码", "required"] = "",
    trade_date: Annotated[str, "交易日期 YYYY-MM-DD，留空则查询最新数据"] = "",
    local_only: Annotated[bool, "仅读本地 QMT 和通达信分时"] = False,
) -> dict[str, Any]:
    """按页面共用的单日分时口径取证，保留各分钟的真实日期和来源。"""
    code = normalize_code_or_raw(as_str(code))
    if not code:
        return {"error": "缺少参数: code"}
    from client.services.readonly_intraday import read_intraday

    target = date.fromisoformat(trade_date) if trade_date else None
    data, _ = read_intraday(_get_source(), code, target, local_only=True) if local_only else read_intraday(_get_source(), code, target)
    if not data:
        scope = f"{code} {target.isoformat()}" if target else code
        return {"error": f"未取得 {scope} 的单日分时", "reason_code": "intraday_unavailable"}
    return {"data": data}


def get_intraday_tactics(
    code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
) -> dict:
    """用均价偏离、日内位置、量价和分时形态计算个股的盘中战术信号。

    适用：策略师回答分时战术信号或四因子是否同向。普通分时走势解读与最近五日分时原值由数据官查询。
    strong、weak、neutral 表示四因子的信号强弱，结果供研究参考。
    """
    code = as_str(code)
    if not code:
        return {"error": "缺少参数: code"}
    code = normalize_code_or_raw(code)
    from client.services.intraday_tactics import get_tactical_advice
    result = get_tactical_advice(code, verify_agent_inputs=True)
    return result if result.get("error") else {"data": result}


def get_market_overview(
    trade_date: Annotated[str, "交易日期 YYYY-MM-DD，留空则查询最近有数据的交易日"] = "",
    view: Annotated[Literal["snapshot", "close_archive"], "收盘日期对照时可读取同口径通达信日线归档"] = "snapshot",
) -> dict:
    """查看同一交易日的大盘指数、涨跌分布及涨跌停。问「今天大盘怎么样」优先用此工具。

    明确问市场情绪评分或 ADX 趋势环境时用 get_market_status，问行业涨跌排名用 get_sector。
    """
    target = date.fromisoformat(trade_date).isoformat() if trade_date else ""
    if view == "close_archive":
        from client.services.market_review import read_close_archive_overview

        if not target:
            raise ValueError("收盘归档查询需要指定交易日")
        return read_close_archive_overview(target)
    ms = _get_source()

    overview = ms.get_market_overview()
    snapshot = (overview.get("dated") or overview) if overview else {}
    if overview is None or (target and snapshot.get("as_of") != target):
        from client.services.market_cache import read_overview_history
        return read_overview_history(target)

    # 涨跌停统计
    limit_data = ms.get_limit_up_down_stats()

    return {"data": {"overview": overview, "limit_up_down": limit_data}}


def get_stock_news(
    code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
    page: Annotated[int, "页码，从1开始，默认1"] = 1,
    page_size: Annotated[int, "每页条数，1~50，默认10"] = 10,
    indexed_only: Annotated[bool, "只读取本地已收录索引，禁止启动外部采集"] = False,
) -> dict:
    """按股票查询媒体新闻条目、时间、来源和链接。

    适用：问最近有哪些报道或要核对报道出处。问一段时间的新闻情绪、已抽取事件或情绪榜单时用 get_news_sentiment。
    查正式公告索引用个股基础指标。
    约束：第一页按需刷新，最多等待 8 秒；完成查询后无记录是正常空结果。
    采集超时、未结束或部分失败时返回错误；若附带已收录记录，仅供参考，不代表最新。
    后续页面只读取已收录记录。
    """
    code = as_str(code)
    # LLM 可能传字符串，强制转换为 int
    try:
        page = int(page)
        page_size = int(page_size)
    except (TypeError, ValueError):
        page, page_size = 1, 10
    page = max(1, min(50, page))
    page_size = max(1, min(50, page_size))

    if not code:
        return {"error": "缺少参数: code"}

    # 代码归一（6 位补后缀 / 已带后缀转大写）；识别失败保留原值，
    # 不再猜 `.SH` —— 猜错市场会把深证指数 399006 当成沪市股票报「无数据」
    code = normalize_code_or_raw(code)

    # 规范化：支持中文名称（如"贵州茅台"）自动转成代码，杜绝名称误入库
    from client.services.news_service import resolve_stock_code
    try:
        code = resolve_stock_code(code)
    except ValueError as e:
        return {"error": str(e)}

    from client.services.news_refresh import request_stock_news_refresh, stock_news_refresh_status
    from client.services.news_storage import query_stock_news
    refresh = None if indexed_only else (request_stock_news_refresh(code, wait_seconds=8) if page == 1
                                         else stock_news_refresh_status(code))
    data = query_stock_news(code, page=page, page_size=page_size)
    items = data.get("items")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return {"error": "个股新闻返回格式不符合契约", "reason_code": "news_payload_invalid"}
    if any(item.get("stock_code") != code for item in items):
        return {"error": f"{code} 的新闻响应标的不匹配", "reason_code": "news_symbol_mismatch"}
    if refresh is None:
        return {"data": data, "source": "MySQL 已收录媒体索引"}
    data["refresh"] = refresh
    status = refresh["status"]
    if page == 1 and status in {"collecting", "failed", "busy", "partial"}:
        reason = refresh.get("error_kind") or f"news_refresh_{status}"
        message = {
            "collecting": "采集仍在进行，请稍后查询",
            "failed": "采集失败",
            "busy": "采集队列已满，请稍后查询",
            "partial": "部分采集失败",
        }[status]
        if reason == "upstream_timeout":
            message = "新闻源请求超时" if status != "partial" else "部分新闻源请求超时"
        return {"error": f"{code} 最新新闻核查未完成：{message}", "reason_code": reason, "data": data}
    return {"data": data}


def analyze_intraday(
    code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
) -> dict:
    """解读一只股票当日分时的走势形态、量能和已采集消息。

    适用：问今日分时怎么走、盘中走势与成交如何。只要报价用个股基础指标，要近五日分时原值用 get_5day_intraday。
    四因子战术信号由策略师评估。指定分钟的数值用相应周期的市场指标。
    """
    code = as_str(code)
    if not code:
        return {"error": "缺少参数: code"}

    # 代码归一（6 位补后缀 / 已带后缀转大写）；识别失败保留原值，
    # 不再猜 `.SH` —— 猜错市场会把深证指数 399006 当成沪市股票报「无数据」
    code = normalize_code_or_raw(code)

    from client.services.intraday_analysis import analyze_intraday as _analyze
    result = _analyze(code, verify_agent_inputs=True)
    if result.get("error"):
        return result
    return {"data": result}


def get_sector_list(local_only: Annotated[bool, "仅读已缓存的本地板块目录"] = False) -> dict:
    """获取所有板块分类列表（行业/概念/地域）

    适用：查看有哪些板块可用、板块分类
    """
    if local_only:
        from client.services.market_service import get_market_service

        data = get_market_service().get_sector_list(strict=True, allow_refresh=False)
    else:
        data = _get_source().get_sector_list()
    return {"data": data}


def get_sector(
    sector_name: Annotated[str, "板块名称（不传则返回排名）"] = "",
    top_n: Annotated[int, "未指定名称时返回的涨幅榜条数，1 至 100，默认 20"] = 20,
    dated: Annotated[bool, "仅统计可核对的最新交易日行情"] = False,
    trade_date: Annotated[str, "板块指数的交易日或区间截止日，YYYY-MM-DD"] = "",
    start_date: Annotated[str, "板块指数日线区间起点，YYYY-MM-DD"] = "",
    daily_count: Annotated[int, "板块指数日线根数"] = 20,
    view: Annotated[Literal["auto", "index_daily", "snapshot", "daily_only", "local_snapshot"], "板块行情口径，指数历史选 index_daily，仅板块当时行情选 snapshot，仅本地选 local_snapshot"] = "auto",
) -> dict:
    """查询具名板块行情，或按涨跌幅查看当前行业排名。

    按名称、简称或代码查询板块。比较历史表现时使用 index_daily 读取同一指数的日线。
    daily_only 仅取板块日线；snapshot 仅读板块报价和同日成分。local_snapshot 仅读本地行业目录和 QMT 的成分股快照。
    不传名称时按 top_n 返回排名。按上涨广度和相对强弱找冷热板块用 get_sector_sentiment，查连续多个交易日的轮动用 get_sector_rotation。
    """
    src = _get_source()
    sector_name = as_str(sector_name)
    options: dict[str, Any] = {"dated": True} if dated else {}
    if view != "auto":
        options["view"] = view
    if sector_name:
        if trade_date:
            options["trade_date"] = trade_date
        if start_date:
            options["start_date"] = start_date
        if daily_count != 20:
            options["daily_count"] = as_int(daily_count, default=20, lo=1, hi=500)
        return src.query_sector(sector_name=sector_name, **options)
    else:
        # LLM 可能传字符串，强制转换为 int
        try:
            top_n = int(top_n)
        except (TypeError, ValueError):
            top_n = 20
        top_n = max(1, min(100, top_n))
        result = src.query_sector(top_n=top_n, **options)
        if isinstance(result.get("data"), list):
            return {**result, "data": result["data"][:top_n]}
        return result


def get_sector_rotation(
    mode: Annotated[str, "日终 daily 或盘中 intraday"] = "daily",
    trade_date: Annotated[str, "指定交易日 YYYY-MM-DD，省略时使用该模式的默认日期"] = "",
    group: Annotated[str, "板块类型 all、industry 或 concept"] = "all",
    window: Annotated[int, "日终收益窗口，支持 1、3、5、10 或 20 个交易日"] = 5,
    board_id: Annotated[str, "已核实的稳定板块标识，省略时读取排行"] = "",
    slot: Annotated[str, "盘中观察时点 HH:MM，日终查询留空"] = "",
    version: Annotated[str, "指定日终归档版本，省略时读取当前发布版本"] = "",
    limit: Annotated[int, "每组返回记录的上限，1~20"] = 8,
    signal: Annotated[str, "日终变化筛选 all、strengthening 新转强、continuing 强势延续、cooling 开始降温、divergence 价资分歧，留空读原排行"] = "",
    fund_version: Annotated[str, "固定同日资金归档版本 fund-rN"] = "",
    profile: Annotated[str, "brief 快查；analysis 用于价资比较、强弱和延续分析，返回逐窗逐日证据"] = "brief",
    metric: Annotated[str, "日终排行依据，return 收益或 fund_flow 主力资金净额"] = "return",
    direction: Annotated[str, "日终方向，up 收益强或净流入，down 跌幅大或净流出"] = "up",
    board_names: Annotated[Optional[list[str]], "按一个至四个板块名称取证，与 board_id 二选一"] = None,
    known_at: Annotated[str, "可选的归档可见截止时间，使用含时区的 ISO 8601 时间戳"] = "",
) -> dict[str, Any]:
    """读取板块轮动归档和证据。日终动能按同类板块、同收益窗口统计近 15 个交易日的上榜。

    实际上榜阈值由 momentum.rank_threshold 提供，行业为前 10，重点概念为前 3。
    日终变化适合核对接棒、延续、降温、价资分歧、持续时间和可核验的成分与资金证据。
    日终研判设 profile=analysis。一批返回 1/3/5/10/20 日收益、同期超额、广度、净额和覆盖，
    以及逐日变化、持续时间、数据来源、归档版本和站内链接。点名比较时传 board_names。
    缺项为 null，资金金额单位为人民币元。回放指定时点能看到的资料时填写 known_at。
    盘中使用 mode=intraday、profile=brief，以北京时间五分钟时点查询已发布观察及轨迹。
    缺采保留该时点及原因，板块排名取决于同刻报价覆盖。
    """
    if type(limit) is not int or not 1 <= limit <= 20:
        return {"error": "每组板块数量必须在 1 到 20 之间", "reason_code": "sector_rotation_invalid_limit"}
    if mode == "intraday":
        from datetime import datetime
        from client.services.market_concepts import sector_name_key
        from client.services.sector_rotation import query_sector_rotation

        try:
            if (profile != "brief" or metric != "return" or direction != "up" or signal or fund_version or version
                    or (board_names is not None and (board_id or not isinstance(board_names, list)
                        or not 1 <= len(board_names) <= 4 or any(not isinstance(name, str) or not name.strip() for name in board_names)))):
                raise ValueError("盘中取证按观察点查询，可指定一个板块标识或一至四个名称")
            cutoff = datetime.fromisoformat(known_at) if known_at else None
            result = query_sector_rotation(mode=mode, trade_date=trade_date, group=group, slot=slot, board_id=board_id,
                                           limit=None if board_names else limit, cutoff=cutoff)
            if board_names:
                scopes = result.get("groups") or {result["group"]: result}
                candidates = [(kind, row) for kind, scope in scopes.items() for row in scope["rows"]]
                selected, unresolved = set(), []
                for name in board_names:
                    key = sector_name_key(name).removesuffix("概念")
                    matches = [(kind, row) for kind, row in candidates if key in
                               (sector_name_key(row["name"]).removesuffix("概念"), sector_name_key(row["board_id"]))]
                    if len(matches) == 1 and matches[0][1].get("return_pct") is not None:
                        selected.add(matches[0][1]["board_id"])
                    elif len(matches) == 1:
                        unresolved.append({"input": name, "reason": "该板块缺少可核验的同刻报价", "candidates": []})
                    else:
                        reason = "板块名称存在歧义" if matches else "该观察点没有同名板块"
                        if not matches and all(scope["status"] == "unavailable" for scope in scopes.values()):
                            reason = result.get("reason") or reason
                        unresolved.append({"input": name, "reason": reason,
                            "candidates": [{"name": r["name"], "board_id": r["board_id"], "group": k} for k, r in matches]})
                for kind, scope in scopes.items():
                    scope["rows"] = [row for row in scope["rows"] if row["board_id"] in selected]
                    for row in scope["rows"]:
                        detail = query_sector_rotation(mode=mode, trade_date=result["trade_date"], group=kind, slot=scope["slot"],
                                                       board_id=row["board_id"], cutoff=cutoff)
                        row["trajectory"] = detail["trajectory"]
                if result.get("groups"):
                    result["rows"] = []
                result["unresolved"] = unresolved
                if unresolved:
                    result["status"] = "partial" if selected else "unavailable"
            return {"data": result}
        except ValueError as exc:
            return {"error": str(exc), "reason_code": "sector_rotation_invalid_query"}
    if profile != "brief" or metric != "return" or direction != "up" or board_names is not None or known_at or (fund_version and not signal):
        from client.services.sector_rotation_context import query_rotation_context

        if mode != "daily" or slot:
            return {"error": "多窗口和资金排行证据只支持日终归档", "reason_code": "sector_rotation_invalid_query"}
        try:
            return {"data": query_rotation_context(trade_date=trade_date, group=group, window=window, metric=metric,
                                                  direction=direction, signal=signal, board_id=board_id, board_names=board_names,
                                                  version=version, fund_version=fund_version, limit=limit, profile=profile,
                                                  known_at=known_at)}
        except ValueError as exc:
            return {"error": str(exc), "reason_code": "sector_rotation_invalid_query"}
    if signal:
        from client.services.sector_rotation_changes import query_sector_rotation_changes

        if mode != "daily" or slot:
            return {"error": "轮动变化只支持日终归档", "reason_code": "sector_rotation_invalid_signal"}
        return {"data": query_sector_rotation_changes(trade_date=trade_date, group=group, window=window, signal=signal,
                                      board_id=board_id, version=version, fund_version=fund_version, limit=limit)}
    from client.services.sector_rotation import query_sector_rotation

    result = query_sector_rotation(mode=mode, trade_date=trade_date, group=group, window=window,
                                   board_id=board_id, slot=slot, version=version, limit=limit)
    result = {**result, "rows": [{key: value for key, value in row.items() if key != "evidence"} for row in result["rows"]]}
    if groups := result.get("groups"):
        result["groups"] = {
            kind: {**entry, "rows": [{key: value for key, value in row.items() if key != "evidence"}
                                    for row in entry["rows"]]}
            for kind, entry in groups.items()
        }
    return {"data": result}


def get_sector_members(
    sector_name: Annotated[str, "板块名称，如 半导体、白酒、银行", "required"] = "",
    local_only: Annotated[bool, "仅读已缓存的本地板块成分"] = False,
) -> dict:
    """查询指定板块的成分股代码。适用于问某行业或概念包含哪些股票，按回执提供字段。"""
    sector_name = as_str(sector_name)
    if not sector_name:
        return {"error": "缺少参数: sector_name"}
    if local_only:
        from client.services.market_service import get_market_service

        members = get_market_service().get_sector_members(sector_name, strict=True, allow_refresh=False)
    else:
        members = _get_source().get_sector_members(sector_name)
    return {"data": members}


def get_market_status() -> dict:
    """查询市场情绪评分和 ADX 趋势或震荡状态。

    适用：明确问恐慌程度、市场情绪或趋势环境。不限定这些指标的大盘行情概况用 get_market_overview。
    """
    src = _get_source()
    result = {}

    # 情绪
    sentiment = src.get_market_sentiment()
    result["sentiment"] = sentiment

    # 环境
    try:
        from client.services.market_env import get_market_env as _get_env
        env = _get_env()
        result["environment"] = env if env and env.get("stock_count") else None
    except Exception as e:
        logger.warning("获取市场环境失败: %s", e)
        result["environment"] = None

    if not result["sentiment"] and not result["environment"]:
        return {"error": "获取市场状态失败，数据源未就绪"}
    return {"data": result}


def get_sector_sentiment(
    top_n: Annotated[int, "返回数量，默认10"] = 10,
    direction: Annotated[str, "top(最强)/bottom(最弱)，默认top"] = "top",
    local_only: Annotated[bool, "依据本地目录和 QMT 的成分股快照"] = False,
) -> dict:
    """按相对涨跌和上涨广度评分找当前最强或最弱的板块。

    适用：问热点、冰点或板块整体强弱。按涨跌幅值排序用 get_sector，查跨交易日变化用 get_sector_rotation。
    """
    if direction not in ("top", "bottom"):
        direction = "top"
    # LLM 可能传字符串，强制转换为 int
    try:
        top_n = int(top_n)
    except (TypeError, ValueError):
        top_n = 10
    top_n = max(1, min(50, top_n))

    src = _get_source()
    options = {"view": "local_snapshot"} if local_only else {}
    return {**src.query_sector(top_n=top_n, direction=direction, dated=True, **options), "direction": direction}


def get_macro_indicators(
    indicator: Annotated[str, "指标名称，如 cpi/ppi/pmi/m2/lpr_1y"] = "",
    limit: Annotated[int, "每个指标返回记录数，默认1"] = 1,
) -> dict:
    """获取宏观经济指标（CPI/PPI/PMI/M2/社融/LPR/国债收益率）

    适用：分析通胀、流动性、利率环境
    约束：社融来自中国人民银行，其余由 AkShare 定时采集，非实时
    """
    indicator = as_str(indicator)
    # LLM 可能传字符串，强制转换为 int
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 1
    limit = max(1, min(30, limit))

    from client.services.local_db import get_db
    db = get_db("live")
    if indicator:
        rows = db.execute(
            "SELECT indicator, value, unit, period, fetched_at FROM macro_indicators "
            "WHERE indicator=%s ORDER BY period DESC LIMIT %s",
            (indicator, limit),
        )
    else:
        rows = db.execute(
            "SELECT indicator, value, unit, period, fetched_at FROM macro_indicators "
            "WHERE (indicator, period) IN "
            "(SELECT indicator, MAX(period) FROM macro_indicators GROUP BY indicator) "
            "ORDER BY indicator"
        )
    items = [dict(r) for r in rows]
    return {"data": items, "total": len(items)}


def get_report_data(
    code: Annotated[str, "股票代码，如 600519 或 600519.SH", "required"] = "",
    page: Annotated[int, "页码（从 1 开始），默认 1"] = 1,
    page_size: Annotated[int, "每页条数（1~100），默认 10"] = 10,
    institution_only: Annotated[bool, "仅查询单篇机构研报，排除一致预期"] = False,
) -> dict:
    """分页查询个股研报目录、机构评级和一致预期。

    适用：问哪些机构发布了报告、标题、日期及评级。只看单篇机构研报时开启 institution_only。
    问研报正文中的事实、理由或出处时用 search_research_kb。
    """
    code = normalize_code_or_raw(code)
    if not code:
        return {"error": "缺少参数: code"}

    # LLM 可能传字符串，强制转换为 int
    try:
        page = int(page)
        page_size = int(page_size)
    except (TypeError, ValueError):
        page, page_size = 1, 10
    page = max(1, min(50, page))
    page_size = max(1, min(100, page_size))

    from client.services.report_storage import query_stock_report
    result = query_stock_report(code, page=page, page_size=page_size, institution_only=institution_only)
    if not result["items"] and result["total"] == 0:
        return {"data": [], "total": 0, "note": f"暂无 {code} 研报数据，可先触发采集"}
    response = {"data": result["items"], "total": result["total"],
                "rating_dist": result.get("rating_dist", [])}
    if not result["items"]:
        response["note"] = f"第 {page} 页没有研报条目，当前查询共有 {result['total']} 条。"
    return response


def get_calendar_events(
    days_ahead: Annotated[int, "截止到今天之后第几天（含截止日），0 表示仅今天，默认30"] = 30,
    country: Annotated[str, "国家过滤：中国/美国/欧元区/日本/英国"] = "",
    importance: Annotated[str, "重要性：high/medium/low"] = "",
    category: Annotated[str, "分类：interest_rate/inflation/employment等"] = "",
) -> dict:
    """获取财经日历事件（经济数据/央行决议/政策会议）

    适用：了解未来重要事件、经济数据公布时间
    约束：数据每日09:00采集，非实时
    """
    # LLM 可能传字符串，强制转换为 int
    try:
        days_ahead = int(days_ahead)
    except (TypeError, ValueError):
        days_ahead = 30
    days_ahead = max(0, min(120, days_ahead))
    country = as_str(country)
    category = as_str(category)
    importance_raw = as_str(importance).lower()

    importance_map = {"high": 3, "medium": 2, "low": 1}
    importance_level: Optional[int] = None
    if importance_raw:
        if importance_raw in importance_map:
            importance_level = importance_map[importance_raw]
        elif importance_raw.isdigit():
            importance_level = int(importance_raw)

    from client.services.calendar_storage import query_calendar_events
    items = query_calendar_events(days_ahead=days_ahead, country=country,
                                  importance=importance_level, category=category)
    if not items:
        return {"data": [], "total": 0, "note": "暂无财经日历事件，可先触发采集"}
    return {"data": items, "total": len(items)}


def get_catalyst_events(
    days_ahead: Annotated[int, "未来天数，默认180"] = 180,
    importance: Annotated[str, "重要性：high/medium/low"] = "",
) -> dict:
    """获取有发布机构原文的催化剂排期（政策、行业活动和国际事件）。

    适用：了解未来可能影响市场的大事
    约束：仅覆盖已接入或人工核实的来源，每周采集；引用 source_url，不把缺少排期当作没有事件。
    """
    # LLM 可能传字符串，强制转换为 int
    try:
        days_ahead = int(days_ahead)
    except (TypeError, ValueError):
        days_ahead = 180
    days_ahead = max(1, min(365, days_ahead))
    importance_raw = as_str(importance).lower()
    importance_map = {"high": 3, "medium": 2, "low": 1}
    importance_level: Optional[int] = None
    if importance_raw:
        if importance_raw in importance_map:
            importance_level = importance_map[importance_raw]
        elif importance_raw.isdigit():
            importance_level = int(importance_raw)

    from client.services.catalyst_storage import query_catalyst_events
    items = query_catalyst_events(days_ahead=days_ahead, importance=importance_level)
    if not items:
        return {"data": [], "total": 0, "note": "暂无催化剂事件，可先触发采集"}
    return {"data": items, "total": len(items)}


def scan_market_patterns(
    date: Annotated[str, "交易日 YYYY-MM-DD，默认最新"] = "",
    func: Annotated[str, "CDL形态函数名，不传返回统计"] = "",
) -> dict:
    """扫描一日全市场的 TA-Lib K 线形态。

    适用：找锤头、吞没等通用 K 线形态的股票或了解市场形态分布。传 CDL 函数名 func 返回命中个股，省略返回形态统计。
    按已注册的交易策略找买点交给 scan_strategy。
    """
    date_value: Optional[str] = as_str(date) or None
    func = as_str(func).upper()

    try:
        from client.services.pattern_scanner import PatternScanner, is_valid_pattern, fetch_stock_names

        scanner = PatternScanner()

        if func:
            # 查询指定形态的个股
            if not is_valid_pattern(func):
                return {"error": f"未知形态: {func}，无参调用可查看全部形态"}
            data = scanner.scan_pattern(func, date=scanner.resolve_date(date_value))
            codes = [i["code"] for i in data["items"]]
            if codes:
                names = fetch_stock_names(codes)
                for item in data["items"]:
                    item["name"] = names.get(item["code"], "") or ""
        else:
            # 返回全市场形态统计
            data = scanner.scan_all(date=scanner.resolve_date(date_value))
    except Exception as e:
        return {"error": f"形态扫描失败: {e}"}
    return {"data": data}


def get_factor_research_report(
    run_id: Annotated[str, "明确指定或已经核实的报告编号，优先于报告范围"] = "",
    factor_key: Annotated[str, "因子键，省略时返回该报告的所有因子"] = "",
    holding_days: Annotated[Optional[int], "持有期交易日数，只接受 1、5、10，省略时返回三个期限"] = None,
    report_scope: Annotated[str, "full_catalog 最新全目录归档，latest_run 刚提交的任务及状态，"
                            "latest_available 最近有指标的归档。省略时全量概览选 full_catalog"] = "",
    include_groups: Annotated[Optional[bool], "需要五组收益时传 true，并指定因子或持有期限"] = None,
) -> dict[str, Any]:
    """读取 A 股因子的样本外 Rank IC、组间收益差、相关性、同池 Top 5 对照及证据链接。"""
    from client.services.factor_research_run import read_research_summary

    try:
        return {"data": read_research_summary(run_id, factor_key, holding_days,
                                              report_scope=report_scope, include_groups=include_groups)}
    except ValueError as error:
        return {"error": str(error), "reason_code": "factor_research_invalid_query"}


def register(manager: Any) -> int:
    """将本模块的 Action 注册到 ActionManager"""
    manager.register(get_market_overview, category="market_sectors", tags=["market", "overview"])
    manager.register(get_market_status, category="market_sectors", tags=["market", "status"])
    manager.register(get_sector, category="market_sectors", tags=["market", "sector"])
    manager.register(get_sector_rotation, version="1.1.0", category="market_sectors", tags=["market", "sector", "rotation"])
    manager.register(scan_market_patterns, category="stock_selection", tags=["market", "pattern"])
    manager.register(fin_base_stock_indicator_query, args_schema=IndicatorInput.model_json_schema(),
                     category="instrument_indicators", tags=["market", "indicator"])
    manager.register(fin_base_market_indicator_query, args_schema=MarketIndicatorInput.model_json_schema(),
                     category="instrument_indicators", tags=["market", "indicator"])
    manager.register(fin_base_oper_indicator_query, args_schema=OperatingIndicatorInput.model_json_schema(),
                     category="instrument_indicators", tags=["market", "financial", "disclosure"])
    event_schema = CompanyEventInput.model_json_schema()
    event_schema["properties"].pop("local_only")
    manager.register(query_company_event_progress, args_schema=event_schema,
                     category="instrument_indicators", tags=["market", "company_event", "disclosure"])
    etf_schema = EtfHoldingsInput.model_json_schema()
    for field in ("local_only", "report_refs"):
        etf_schema["properties"].pop(field)
    manager.register(query_etf_holdings_comparison, args_schema=etf_schema, category="instrument_indicators", tags=["market", "etf", "disclosure"])
    share_schema = StockUnlockReductionInput.model_json_schema()
    share_schema["properties"].pop("local_only")
    manager.register(query_stock_unlock_reduction, args_schema=share_schema, category="instrument_indicators", tags=["market", "disclosure"])
    ir_schema = CompanyIrInput.model_json_schema()
    ir_schema["properties"].pop("local_only")
    manager.register(query_company_ir_activity, args_schema=ir_schema, category="instrument_indicators", tags=["market", "disclosure"])
    manager.register(stock_select, args_schema={**StockSelectionInput.model_json_schema(), "required": []},
                     category="stock_selection", tags=["market", "selection"])
    manager.register(explain_stock_move, args_schema=StockMoveInput.model_json_schema(),
                     category="instrument_indicators", tags=["market", "stock_move"])
    manager.register(get_5day_intraday, category="intraday", tags=["market", "intraday"])
    manager.register(get_intraday_data, category="intraday", tags=["market", "intraday"])
    manager.register(get_intraday_tactics, category="intraday", tags=["market", "intraday", "tactics"])
    manager.register(get_stock_news, category="news_research", tags=["market", "news"])
    manager.register(analyze_intraday, category="intraday", tags=["market", "intraday", "analysis"])
    manager.register(get_sector_list, category="market_sectors", tags=["market", "sector"])
    manager.register(get_sector_members, category="market_sectors", tags=["market", "sector"])
    manager.register(get_sector_sentiment, category="market_sectors", tags=["market", "sector"])
    manager.register(get_macro_indicators, category="market_events", tags=["market", "macro"])
    manager.register(get_report_data, category="news_research", tags=["market", "report"])
    manager.register(get_calendar_events, category="market_events", tags=["market", "calendar"])
    manager.register(get_catalyst_events, category="market_events", tags=["market", "catalyst"])
    manager.register(get_factor_research_report, category="strategy_research", tags=["market", "research"])
    return 27
