"""把聊天中的实际执行事件投影成可展示、可回读的过程。"""
from __future__ import annotations

import re
from math import isfinite
from typing import Any

from client.services.market_quote_time import VERIFIED_CLOSE, quote_timestamp


_STAGES = {
    "scope": "确认问题",
    "analyze": "分析已取得的资料",
    "supplement": "确定补查方向",
    "calculation": "核算行情",
    "review": "复核答复",
}
_READ_PURPOSES = {
    "query_trading_day": "读取 A 股交易日历，核对日期和已覆盖的区间。",
    "calculate_expression": "代入给定数值，计算金额、比例或换算结果。",
    "fin_base_stock_indicator_query": "核对股票、指标、时点及来源。",
    "fin_base_market_indicator_query": "核对所问股票、板块或指数在指定周期的行情与覆盖。",
    "fin_base_oper_indicator_query": "核对财报中的经营分项、原文版本和比较口径。",
    "query_company_event_progress": "核对同一事项在所问时间已公开的正式公告。",
    "query_etf_holdings_comparison": "核对可见基金报告与两只 ETF 披露持仓的重合。",
    "query_stock_unlock_reduction": "核对所问时点可见的解禁、股东减持正式公告。",
    "query_company_ir_activity": "核对所问时点可见的活动、参与方和公司答复。",
    "get_archived_daily_prices": "从 MySQL 读取指定交易日的日线价格。",
    "get_archived_stock_candidates": "用通达信归档核对个股近五日的成交额和涨跌幅。",
    "stock_select": "读取同一交易日的盘面、行业归档和候选股票日线。",
    "explain_stock_move": "读取同一观察窗口的个股、大盘、同行及可见的消息资料。",
    "fetch_concept_history": "读取同一板块的连续收盘，核对这段时间的涨跌。",
    "get_public_daily_closes": "核对区间起止日和同期收盘。",
    "get_public_stock_daily": "只补查这个标的在所需区间内的前复权日 K。",
}
_PARAMETERS = {
    "sector_name": "板块", "board_name": "板块", "code": "标的", "stock_code": "标的",
    "trade_date": "交易日", "date": "日期", "start_date": "起始日期", "end_date": "截止日期",
    "as_of_date": "截至日期", "known_at": "披露截止", "report_end": "报告期末",
    "period": "周期", "count": "请求条数", "daily_count": "请求日线数",
}
_PERIODS = {"1d": "日线", "day": "日线", "1w": "周线", "1M": "月线"}
_REASONS = {
    "source_timeout": "数据源超时。",
    "upstream_timeout": "查询超时。",
    "connection_error": "连接数据源失败。",
    "data_stale": "首次报价已过期。",
    "source_unavailable": "数据源暂不可用。",
    "source_invalid_payload": "资料格式或范围未通过校验。",
    "source_restricted": "本轮的来源限制不允许读取这项资料。",
    "tool_budget_exhausted": "本轮剩余查询次数不足。",
    "sector_ambiguous": "同名板块需要进一步确认。",
    "sector_no_quotes": "未取得所问范围的板块行情。",
    "no_daily_closes": "未取得区间内的收盘记录。",
    "kline_unavailable": "未取得本地 K 线记录。",
    "sector_date_unavailable": "未取得所问交易日的板块行情。",
}
_NO_DATA = {"sector_no_quotes", "no_daily_closes", "sector_date_unavailable", "snapshot_unavailable", "kline_unavailable"}
_DATE = re.compile(r"(?:\d{4}-\d{2}-\d{2}|\d{8})\Z")
_SYMBOL = re.compile(r"(?:\d{6}(?:\.[A-Z]{2,5})?|[A-Za-z]{1,5}\d{2,8})\Z")
_BOARD = re.compile(r"[\u3400-\u9fffA-Za-z0-9][\u3400-\u9fffA-Za-z0-9 .()+·（）ⅠⅡⅢ-]{0,39}\Z")


def _parameters(arguments: dict[str, Any]) -> list[dict[str, str]]:
    """仅显示有明确业务含义的标的、日期、周期和数量。"""
    rows = []
    symbols = arguments.get("symbols")
    if isinstance(symbols, list) and 0 < len(symbols) <= 2 and all(
        isinstance(symbol, str) and _SYMBOL.fullmatch(symbol) for symbol in symbols
    ):
        rows.append({"label": "标的", "value": "、".join(symbols)})
    groups = arguments.get("requests")
    if isinstance(groups, list):
        targets = [g["target"].get("code") for g in groups if isinstance(g, dict) and isinstance(g.get("target"), dict)]
        if targets:
            rows.append({"label": "标的", "value": "、".join(dict.fromkeys(t for t in targets if isinstance(t, str)))})
            rows.append({"label": "周期", "value": "、".join(dict.fromkeys(_PERIODS.get(g["period"], g["period"])
                         for g in groups if isinstance(g, dict) and isinstance(g.get("period"), str)))})
        symbols = dict.fromkeys(symbol for group in groups if isinstance(group, dict)
                                for symbol in (group.get("symbols") or [])
                                if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol))
        if symbols:
            rows.append({"label": "标的", "value": "、".join(symbols)})
    for key, label in _PARAMETERS.items():
        value = arguments.get(key)
        if label.startswith("请求"):
            display = str(value) if type(value) is int and 0 < value <= 500 else ""
        elif not isinstance(value, str):
            continue
        elif label == "板块":
            display = value if _BOARD.fullmatch(value) and not value.isdecimal() else ""
        elif label == "标的":
            display = value if _SYMBOL.fullmatch(value) else ""
        elif label == "周期":
            display = _PERIODS.get(value, value if re.fullmatch(r"\d{1,2}m", value) else "")
        elif key == "known_at":
            display = value if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T[0-9:.+-]{8,30}|T[0-9:.]+Z)?", value) else ""
        else:
            display = value if _DATE.fullmatch(value) else ""
        if display and not any(row["label"] == label for row in rows):
            rows.append({"label": label, "value": display})
    return rows


def market_tool_progress(name: str, result: dict[str, Any]) -> str:
    """只从已返回的业务字段提取简短读数，正文和工具原文仍各自交付。"""
    if name == "stock_select" and result.get("market"):
        return f"{result['trade_date']} 收盘，{result['market']['label']}，列出 {len(result.get('rows', []))} 只观察候选。"
    if name == "explain_stock_move":
        evidence = result.get("evidence") or {}
        scope = f"{result['trade_date']}，" if result.get("trade_date") else ""
        return f"{scope}核对到 {len(evidence.get('events') or [])} 条可见的相关资料，行情及缺口见答复。"
    if name == "query_etf_holdings_comparison":
        common = (result.get("comparison") or {}).get("common_count")
        if common is not None:
            return f"两张所选披露表核到 {common} 只共同股票。"
        checked = sum(bool(item.get("report_evidence")) for item in (result.get("results") or []))
        if checked:
            return f"已核对 {checked} 份正式定期报告。"
        return "已核对所问 ETF 的正式产品资料。" if result.get("status") == "ok" else ""
    if name == "query_company_ir_activity":
        return {
            "ok": "已核对所问的正式活动记录。",
            "partial": "已取得可用正式记录或活动预告。",
            "ambiguous": "找到多份活动记录，待确认所问场次。",
            "unavailable": "所问截止内暂缺可核实的正式依据。",
        }.get(result.get("status"), "")
    if name == "query_stock_unlock_reduction":
        return {
            "ok": "已核对所问批次的正式公告。",
            "partial": "已取得正式披露，将列出目前尚缺的事实。",
            "ambiguous": "找到多批公告，待确认所问批次。",
        }.get(result.get("status"), "")
    if name == "query_company_event_progress":
        return {
            "ok": "已核对所问事项的公告和进展。",
            "partial": "已取得部分正式证据，答复将列出缺口。",
            "ambiguous": "有多轮事项，请确认所问批次。",
            "unavailable": "当前覆盖内未核到足以确认所问事项的公告。",
        }.get(result.get("status"), "")
    if name == "fin_base_oper_indicator_query":
        groups = result.get("results") or []
        available = sum(group.get("status") in {"ok", "partial"} for group in groups)
        return f"{len(groups)} 组分部经营查询中，{available} 组取得可核对数值。"
    if name == "fin_base_market_indicator_query":
        rows = result.get("results") or []
        verified = sum(row.get("status") == "ok" for row in rows)
        return f"已核实 {verified}/{len(rows)} 项市场指标。"
    if name == "fin_base_stock_indicator_query":
        rows = result.get("results") or []
        verified = sum(r.get("status") in {"ok", "no_event", "not_applicable"} for r in rows)
        return f"已核实 {verified}/{len(rows)} 项个股指标。"
    data = result.get("data")
    if not isinstance(data, dict):
        return ""
    if name == "get_archived_daily_prices" and data.get("trade_date"):
        return f"MySQL 返回 {data['trade_date']} 的日线归档。"
    if name == "get_archived_stock_candidates":
        return f"截至 {data['trade_date']}，用通达信日线归档筛出 {len(data['rows'])} 只股票。"
    if name == "get_market_quote":
        if data.get("status") == VERIFIED_CLOSE:
            return f"{data['trade_date']} 的收盘价已与通达信日线归档核对。"
        freshness = (result.get("freshness") or {}).get("status")
        stamp = quote_timestamp(data.get("as_of"))
        cutoff = f"（{stamp:%Y-%m-%d %H:%M:%S}）" if stamp else ""
        label = "QMT 报价" if data.get("source") == "qmt_shared" else "报价"
        if freshness and freshness not in {"fresh", "session_snapshot"}:
            return f"已返回{label}{cutoff}，时效待核对。"
        price = data.get("last_price")
        if type(price) in (int, float) and isfinite(price):
            # 指数点位和个股价格的单位不同，这里沿用原始报价字段。
            return f"返回{label} {price:.15g}{cutoff}。"
    if name in {"get_sector", "fetch_concept_history", "get_public_daily_closes", "get_public_stock_daily", "get_kline_data"}:
        daily, dates = data.get("daily"), data.get("dates")
        if isinstance(daily, list):
            days = sorted({row["date"] for row in daily if isinstance(row, dict)
                           and isinstance(row.get("date"), str) and _DATE.fullmatch(row["date"])})
        else:
            days = [value for value in dates if isinstance(value, str) and _DATE.fullmatch(value)] if isinstance(dates, list) else []
        if days:
            unit = {"get_sector": "条板块日线", "fetch_concept_history": "条板块日线",
                    "get_public_daily_closes": "条收盘记录", "get_public_stock_daily": "条前复权日 K",
                    "get_kline_data": "条 K 线记录"}[name]
            days = [f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else day for day in days]
            window = f"（{days[0]} 至 {days[-1]}）" if len(days) > 1 else f"（{days[0]}）"
            source = "返回"
            if name in {"get_public_daily_closes", "get_public_stock_daily"} and data.get("source") == "腾讯财经":
                source = "腾讯财经返回"
            elif name == "get_kline_data" and data.get("source") == "mysql":
                source = "MySQL（通达信归档）返回" if data.get("data_source") == "tdx" else "MySQL 返回"
            return f"{source} {len(days)} {unit}{window}。"
        if name == "get_sector" and (type(data.get("close")) in (int, float) or data.get("member_count")):
            return "返回单日板块快照。"
    if name == "get_market_overview" and isinstance(overview := data.get("overview"), dict):
        snapshot = overview.get("dated") or overview
        if isinstance(snapshot, dict):
            if snapshot.get("date_basis") == "snapshot_saved":
                return "仅有快照保存日期，行情交易日未核实。"
            if snapshot.get("trade_date_warning"):
                return "市场行情交易日未核实。"
            as_of = str(snapshot.get("as_of") or "")[:10]
            if _DATE.fullmatch(as_of):
                return f"市场快照截至 {as_of}。"
    if name == "get_intraday_data" and isinstance(times := data.get("times"), list) and times:
        return f"返回 {len(times)} 条分时记录。"
    if name in {"get_stock_news", "web_search", "query_plan_disclosures"}:
        count = data.get("items_count", len(data["items"]) if isinstance(data.get("items"), list) else None)
        if type(count) is int and count > 0:
            return f"返回 {count} 条资料索引。"
    return ""


class ChatProgress:
    """按事件到达顺序建行，按调用标识更新同一行。"""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, Any]] = {}
        self._stages: dict[tuple[str, int | None], str] = {}

    def stage(self, name: str, state: str, summary: str, task_id: int | None = None) -> dict[str, Any]:
        """同一步骤的开始与结束共用位置，多轮复核会保留每次记录。"""
        key = name, task_id
        entry_id = self._stages.get(key) if state != "running" else None
        entry_id = entry_id or f"stage-{len(self._entries)}"
        if state == "running":
            self._stages[key] = entry_id
        else:
            self._stages.pop(key, None)
        entry = {"id": entry_id, "title": _STAGES[name], "state": state, "summary": summary}
        self._entries[entry_id] = entry
        return entry

    def tool(self, name: str, label: str, event: str, data: dict[str, Any]) -> dict[str, Any]:
        """接受宿主调用标识；既有角色事件无标识时按子任务和工具接续。"""
        task_id = data.get("task_id")
        entry_id = data.get("call_id") or (
            next((key for key, row in self._entries.items() if row.get("tool", {}).get("name") == name
                  and row.get("task_id") == task_id and row["state"] == "running"), None)
            if event != "start" else None
        ) or f"tool-{len(self._entries)}"
        previous = self._entries.get(entry_id) or {}
        details = {"name": name, **(previous.get("tool") or {})}
        parameters = _parameters(data.get("kwargs") or {})
        if parameters:
            details["parameters"] = parameters
        if data.get("duration_ms") is not None:
            details["duration_ms"] = data["duration_ms"]
        for key in ("data_source", "freshness_status", "freshness_as_of"):
            if isinstance(data.get(key), str) and data[key]:
                details[key] = data[key]
        reason = data.get("reason_code")
        if event == "start":
            state, summary = "running", _READ_PURPOSES.get(name, "")
            if name == "get_sector" and (data.get("kwargs") or {}).get("view") in {"index_daily", "daily_only"}:
                summary = "用板块日线核对多日走势。"
            if summary:
                details["purpose"] = summary
        elif event == "retry":
            state, summary = "running", _REASONS.get(reason, "首次查询未完成。") + "正在重试。"
            details["attempts"] = 2
        elif data.get("waiting_confirmation"):
            state, summary = "waiting", "预览已生成，等待确认。"
        elif reason == "sector_ambiguous":
            state, summary = "waiting", _REASONS[reason]
        elif reason in _NO_DATA or data.get("result_status") == "no_data":
            state, summary = "no_data", _REASONS.get(reason, "这个范围内没有可用记录。")
        elif not data.get("ok", True):
            state, summary = "failed", _REASONS.get(reason, "未取得可用结果。")
        elif name in {"fin_base_stock_indicator_query", "get_kline_data", "get_public_stock_daily", "get_market_quote"} and data.get("freshness_status") == "stale":
            state, summary = "stale", data.get("public_summary") or "未覆盖目标交易日。"
        else:
            state = "reused" if data.get("reused") else "done"
            summary = data.get("public_summary") or ""
        facts = details.get("parameters", [])
        subject = next((row["value"] for row in facts if row["label"] in {"板块", "标的"}), "")
        title = f"{label} · {subject}" if subject else label
        entry = {"id": entry_id, "title": title, "state": state, "summary": summary, "tool": details, "task_id": task_id}
        self._entries[entry_id] = entry
        return entry

    def finish(self, reason: str) -> dict[str, Any]:
        """只终止尚无返回的记录，已收到的结果原样保留。"""
        open_state = "stopped" if reason == "cancelled" else "unconfirmed"
        return {"entries": [
            {**row, "state": open_state, "summary": "停止前尚未取得结果。" if reason == "cancelled" else "本轮结束前没有返回结果。"}
            if row["state"] == "running" else row for row in self._entries.values()
        ]}
