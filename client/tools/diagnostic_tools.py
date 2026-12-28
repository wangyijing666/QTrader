"""
简报 / 体检类 Action 工具集（spec 62）

把 2026-09 落地的一批"只有页面、没有 Agent 入口"的能力工具化：
盘前晨报（54）、新闻事件与个股情绪（56）、数据缺口与完整性（46+47+17）、
系统组件体检与告警积压（53+50）。

设计约束（spec 62 §2.1 / §2.5）：

- **纯读**：四个工具都不写库、不触发采集、不发通知；
- **结果预算**：默认参数下单条结果 ≤ 14,400 字符
  （`client/app/chat_budget.py`）——长列表必须裁剪，见 `get_morning_brief`；
- **降级安全**：服务层报错或抛异常 → 结构化返回，不向上抛；
- **口径诚实**：情绪工具的 `basis` / `analyzed_ratio`、
  数据体检的"只告知不补采"必须如实传达给模型。
"""
from __future__ import annotations

import logging
from datetime import date as report_date
from typing import Annotated, Any, Optional

from client.tools.deps import as_int, as_str, normalize_code

logger = logging.getLogger(__name__)

# 单条工具结果预算（与 client/app/chat_budget.py 的 DEFAULT 保持一致）
_DEFAULT_TOP_N = 10
_EVENTS_MAX = 30  # 事件列表上限：50 条实测可逼近/超过 14,400 字符预算

# "只告知不自动补采"是 spec 46 的设计（避免 Agent 声称已补采）
_DATA_NOTE = ("本工具只告知不自动补采：发现缺口时请提示用户到「定时任务」页手动触发对应采集，"
              "不要声称已补采或已修复。")


# ── 1. 盘前晨报（spec 54） ────────────────────────────────────────


def get_morning_brief(
    date: Annotated[str, "YYYY-MM-DD。report 按报表交易日，旧范围按行情截止日"] = "",
    scope: Annotated[str, "report 默认为公开晨报；digest、sectors、picks、full 为旧行情范围"] = "report",
    top_n: Annotated[int, "旧摘要列表上限 1 至 50，默认 10"] = _DEFAULT_TOP_N,
) -> dict:
    """读取公开盘前晨报，包含上一交易日板块接棒、延续、降温及行情背景。

    报表交易日、行情截止日、轮动证据截点以及收益和主力资金版本分别列明。
    引用同窗涨跌、主力净额和持续时间，保留缺失状态。历史报告按回算口径说明。
    """
    sc = as_str(scope) or "report"
    day = as_str(date)
    if sc == "report":
        from client.services.report_brief import build_report_brief

        try:
            selected = report_date.fromisoformat(day) if day else None
            report = build_report_brief(selected, include_picks=False)
        except ValueError as exc:
            return {"error": str(exc)}
        return {"data": report}
    if sc not in {"digest", "sectors", "picks", "full"}:
        return {"error": "晨报范围须为 report、digest、sectors、picks 或 full"}

    from client.services.morning_brief import build_brief

    n = as_int(top_n, _DEFAULT_TOP_N, 1, 50)
    brief = build_brief(day or None)
    if not isinstance(brief, dict):
        return {"error": "晨报服务返回异常"}
    if brief.get("error"):
        return {"error": as_str(brief["error"])}

    if sc == "full":
        return {"data": brief}
    if sc == "sectors":
        return {"data": brief.get("sectors")}
    if sc == "picks":
        return {"data": brief.get("picks")}

    # digest：去掉 sectors.industries（实测 11,128 字符，占全量的绝大部分），
    # 关注池只留前 top_n 条，其余元信息（覆盖度/权重/窗口/免责声明）一律保留
    sectors = brief.get("sectors") or {}
    picks = brief.get("picks") or {}
    return {"data": {
        "date": brief.get("date"),
        "generated_at": brief.get("generated_at"),
        "overview": brief.get("overview"),
        "sectors": {
            "date": sectors.get("date"),
            "prev_date": sectors.get("prev_date"),
            "count": sectors.get("count"),
            "top": (sectors.get("top") or [])[:n],
            "bottom": (sectors.get("bottom") or [])[:n],
            "note": sectors.get("note"),
        },
        "picks": {
            "date": picks.get("date"),
            "factors": picks.get("factors"),
            "weights": picks.get("weights"),
            "picks": (picks.get("picks") or [])[:n],
            "picks_total": picks.get("picks_total"),
            "universe": picks.get("universe"),
            "coverage": picks.get("coverage"),
            "window": picks.get("window"),
            "note": picks.get("note"),
        },
        "freshness": brief.get("freshness"),
        "disclaimer": brief.get("disclaimer"),
    }, "note": f"digest 已裁剪行业全量列表，关注池只返回前 {n} 条；需要全量传 scope=full"}


def get_post_market_review(
    trade_date: Annotated[str, "复盘交易日 YYYY-MM-DD，省略时取最近已收盘交易日"] = "",
    sections: Annotated[Optional[list[str]], "分项 market、rotation、brief_check、events，默认前三项"] = None,
    board_names: Annotated[Optional[list[str]], "最多四个公开行业或重点概念名称"] = None,
    known_at: Annotated[str, "带时区的历史证据可见截止时间"] = "",
) -> dict[str, Any]:
    """读取公开盘后复盘。正式稿等待数据时，返回已核验的同日分项和覆盖缺口。"""
    from client.services.report_review import read_post_market_review

    try:
        return {"data": read_post_market_review(trade_date=trade_date, sections=sections,
                                                board_names=board_names, known_at=known_at)}
    except ValueError as error:
        return {"error": str(error), "reason_code": "review_invalid_query"}


# ── 2. 新闻事件与个股情绪（spec 56） ──────────────────────────────


def get_news_sentiment(
    code: Annotated[str, "股票代码，支持6位；不传返回全市场榜单"] = "",
    days: Annotated[int, "回看天数 1~60，默认7"] = 7,
    scope: Annotated[str, "auto(默认)/sentiment/events/ranking"] = "auto",
    top_n: Annotated[int, "榜单条数 1~50，默认10"] = _DEFAULT_TOP_N,
    min_news: Annotated[int, "榜单门槛：新闻数下限，默认3"] = 3,
) -> dict:
    """汇总已采集新闻的个股情绪、已抽取事件或全市场情绪榜单。

    适用：明确问一段时间的新闻情绪、已抽取的减持或回购事件、情绪排名。问具体报道或链接时用 get_stock_news。
    结合 basis 和 analyzed_ratio 说明评分依据与新闻覆盖。核实法定披露时需查对应公告。
    """
    from client.services import news_events as ne

    c = normalize_code(code) or as_str(code)
    d = as_int(days, 7, 1, 60)
    n = as_int(top_n, _DEFAULT_TOP_N, 1, 50)
    mn = as_int(min_news, 3, 1, 50)
    sc = as_str(scope) or "auto"
    if sc == "auto":
        sc = "sentiment" if c else "ranking"
    if sc in ("sentiment", "events") and not c:
        return {"error": f"scope={sc} 需要提供 code（个股查询必填）"}

    if sc == "sentiment":
        s = ne.stock_sentiment(c, d)
        if not isinstance(s, dict):
            return {"error": "情绪聚合服务返回异常"}
        if s.get("error"):
            return {"error": as_str(s["error"])}
        e = ne.stock_events(c, d)
        events = (e.get("events") or []) if isinstance(e, dict) else []
        return {"data": {
            "stock": s,
            "events": events[:20],
            "event_note": (e.get("note") if isinstance(e, dict) else None),
        }}

    if sc == "events":
        e = ne.stock_events(c, d)
        if not isinstance(e, dict):
            return {"error": "事件抽取服务返回异常"}
        if e.get("error"):
            return {"error": as_str(e["error"])}
        out = dict(e)
        out["events"] = (e.get("events") or [])[:_EVENTS_MAX]
        out["note"] = (as_str(e.get("note")) + f"；事件列表已截取前 {_EVENTS_MAX} 条").strip("；")
        return {"data": out}

    if sc == "ranking":
        r = ne.sentiment_ranking(d, n, mn)
        if not isinstance(r, dict):
            return {"error": "榜单服务返回异常"}
        if r.get("error"):
            return {"error": as_str(r["error"])}
        return {"data": r}

    return {"error": f"未知 scope: {sc}（可选 auto/sentiment/events/ranking）"}


# ── 3. 数据体检：缺口 / 完整性 / 任务历史（spec 46+47+17） ────────


def get_data_health(
    scope: Annotated[str, "all(默认)/gaps/inventory/tasks"] = "all",
    task_key: Annotated[str, "tasks 范围按任务 key 过滤，空为全部"] = "",
    limit: Annotated[int, "tasks 条数 1~100，默认20"] = 20,
) -> dict:
    """检查采集数据是否完整（漏采告警/完整性矩阵/任务历史）

    适用：用户问"今天数据齐吗""有没有漏采""采集任务跑成功了吗"
    约束：只告知不自动补采 —— 发现缺口只能提示用户到「定时任务」页手动触发
    """
    sc = as_str(scope) or "all"
    if sc not in ("all", "gaps", "inventory", "tasks"):
        return {"error": f"未知 scope: {sc}（可选 all/gaps/inventory/tasks）"}

    out: dict = {}
    if sc in ("all", "gaps"):
        try:
            from client.services.data_gap_alert import detect_data_gaps

            out["gaps"] = detect_data_gaps()
        except Exception as e:  # noqa: BLE001 — 单块失败不影响其它块
            logger.warning("[TOOL] 数据缺口检查失败: %s", e)
            out["gaps"] = {"error": str(e)[:200]}
    if sc in ("all", "inventory"):
        try:
            from client.services.data_inventory import build_inventory

            out["inventory"] = build_inventory()
        except Exception as e:  # noqa: BLE001
            logger.warning("[TOOL] 数据完整性看板失败: %s", e)
            out["inventory"] = {"error": str(e)[:200]}
    if sc in ("all", "tasks"):
        try:
            from client.services.task_history_storage import query_history

            out["tasks"] = query_history(as_str(task_key) or None,
                                        as_int(limit, 20, 1, 100))
        except Exception as e:  # noqa: BLE001
            logger.warning("[TOOL] 采集历史查询失败: %s", e)
            out["tasks"] = {"error": str(e)[:200]}
    return {"data": out, "note": _DATA_NOTE}


# ── 4. 系统体检：组件健康 + 告警积压（spec 53+50） ────────────────


def get_system_health(
    scope: Annotated[str, "all(默认)/probes/alerts"] = "all",
) -> dict:
    """检查系统组件健康度（10 项体检 + 告警投递积压）

    适用：用户问"系统正常吗""哪里出问题了""有哪些告警积压"
    约束：探测点纯观察不触发初始化；counters.failed 是累计值，pending 才代表当前积压
    """
    from client.services.alert_router import get_stats
    from client.services.system_health import check_health

    sc = as_str(scope) or "all"
    if sc == "probes":
        return {"data": check_health()}
    if sc == "alerts":
        return {"data": get_stats()}
    if sc != "all":
        return {"error": f"未知 scope: {sc}（可选 all/probes/alerts）"}

    h = check_health() or {}
    a = get_stats() or {}
    return {"data": {
        "checked_at": h.get("checked_at"),
        "overall": h.get("overall"),
        "summary": h.get("summary"),
        "items": h.get("items"),
        "alerts": {
            "counters": a.get("counters"),
            "pending": a.get("pending"),
            "fingerprints": a.get("fingerprints"),
        },
    }}


# ── 5. Ump 边裁相似交易检索（spec 74） ────────────────────────────


def get_similar_trades(
    code: Annotated[str, "要比较因子快照的股票代码（6 位或带市场后缀）", "required"] = "",
    top_n: Annotated[int, "返回相似交易条数上限 5~50，默认20"] = 20,
) -> dict:
    """按个股因子快照检索历史回测交易及其盈亏分布。

    适用：问类似因子组合在回测中成交后赚亏如何。只比较历史 K 线形态及后续收益时用 get_similar_history。
    使用前确认股票代码。回测订单或样本不足时以回执为准。结果只描述历史样本。
    """
    try:
        sc = normalize_code(code)
        if not sc:
            return {"error": "无法识别股票代码，请提供 6 位代码"}
        from client.services import ump_edge
        from client.services.feature_extractor import build_snapshot
        snap = build_snapshot(sc)
        vote = ump_edge.edge_vote(snap)
        return {"data": {
            "stock_code": sc, "date": snap.get("date"), **vote,
            "matches": ump_edge.search_similar_orders(snap, top_n=max(5, min(50, top_n))),
            "note": "历史相似 ≠ 未来重演；以上为分布描述，不构成买卖建议",
        }}
    except Exception as e:
        return {"error": f"相似交易检索失败: {e}"}


# ── 6. 相似K线检索（spec 78） ──────────────────────────────────────


def get_similar_history(
    code: Annotated[str, "作为 K 线模板的股票代码（6 位或带市场后缀）", "required"] = "",
    window: Annotated[int, "模板窗口长度 20~120 根，默认60"] = 60,
    top_n: Annotated[int, "返回相似段条数 5~50，默认10"] = 10,
    end_date: Annotated[str, "模板截止日 YYYY-MM-DD，缺省最新交易日"] = "",
    scope: Annotated[str, "候选池仅支持 all（全市场）和 watchlist（当前自选股）"] = "all",
) -> dict:
    """按指定股票的 K 线检索相似历史走势及后续收益分布。

    适用：问历史上有没有类似走势、相似走势之后怎么走。比较因子对应的实际回测订单时用 get_similar_trades。
    使用前确认模板股票代码。明确问自选时填 watchlist，用户限定行业、板块、指数成分或其他候选池时说明此工具缺少该范围，不发起全市场调用。
    结果只描述历史样本。
    """
    try:
        from client.services.similar_search import find_similar
        data = find_similar(code, window=window, top_n=top_n,
                            end_date=end_date or None, scope=as_str(scope) or "all")
        return {"data": data}
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"相似走势检索失败: {e}"}


# ── 注册 ──────────────────────────────────────────────────────────


def register(manager) -> int:
    """将本模块的 Action 注册到 ActionManager（spec 62：4 诊断 + spec 74/78：2 个相似检索）"""
    manager.register(get_morning_brief, category="market_events", tags=["brief", "diagnostic"])
    manager.register(get_post_market_review, category="market_events", tags=["market", "review", "diagnostic"])
    manager.register(get_news_sentiment, category="news_research", tags=["news", "sentiment"])
    manager.register(get_data_health, category="diagnostics", tags=["data", "diagnostic"])
    manager.register(get_system_health, category="diagnostics", tags=["system", "diagnostic"])
    manager.register(get_similar_trades, category="stock_selection", tags=["ump", "diagnostic"])
    manager.register(get_similar_history, category="stock_selection", tags=["similar", "diagnostic"])
    return 7
