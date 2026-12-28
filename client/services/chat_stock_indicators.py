"""从已识别的股票查询生成原生工具实参，并只展示经统一工具核验的值。"""
from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Any

import httpx

from client.infra.model_evidence import direct_chat_json, take_chat_message
from client.services.app_config import checked_section
from client.services.llm_client import llm_headers
from client.services.stock_indicators import CAPITAL_NAMES, IndicatorInput, METRICS, TOOL


def bind_daily_times(groups: list[dict[str, Any]], days: tuple[str, ...], *, each_day: bool = False) -> None:
    """按原问回查原生工具提交的日线参数，保持证据时点、财报和不同证券的请求范围不变。"""
    from client.services.stock_indicators import BAR_KEYS, QueryTime

    if not days:
        return
    for group in groups:
        stamp = group.get("time", {})
        if (group.get("known_at") or not set(group["metrics"]) <= set(BAR_KEYS)
                or stamp.get("period") not in (None, "D") or stamp.get("axis") not in (None, "trade_date")):
            continue
        corrected = dict(stamp)
        for key in ("date", "start", "end"):
            if not (value := stamp.get(key)) or value in days:
                continue
            targets = [d for d in days if d[5:] == value[5:]]
            if len(targets) == 1:
                corrected[key] = targets[0]
        if corrected != stamp:
            group["time"] = QueryTime.model_validate(corrected).model_dump(exclude_none=True)
    if (each_day and len(days) == len(groups) == 2 and days[0] < days[1]
            and all(g.get("time", {}).get("mode") == "on_date" and g["metrics"] == ["close"]
                    and not g.get("known_at") for g in groups)
            and {g["time"]["date"] for g in groups} == set(days)
            and {k: v for k, v in groups[0].items() if k != "time"} == {k: v for k, v in groups[1].items() if k != "time"}):
        groups[:] = [{**groups[0], "time": {"mode": "range", "start": days[0], "end": days[1]}}]



def indicator_arguments(question: str, symbols: list[str], today: str, session_id: str) -> dict[str, Any]:
    """在股票范围已确定后，让本机配置的模型提交一次原生函数调用。"""
    from client.tools import manager

    cfg = checked_section("model")
    key = os.getenv("LLM_API_KEY") or cfg.get("api_key")
    if not key or not cfg.get("base_url") or not cfg.get("model_name"):
        raise ValueError("股票指标模型未配置")
    info = manager.get_info(TOOL)
    tool = {"type": "function", "function": {"name": TOOL, "description": info["desc"], "parameters": info["args"]}}
    facts = {"问题": question, "已确认证券": symbols, "查询日期": today, "可查字段": sorted(METRICS - {"report_review"})}
    system = ("为已识别的个股事实查询生成一次工具调用。只使用已确认证券、所问指标和时间，"
              "问题含已消歧的独立子问题及对应用户原话。追问省略的指标、时间、口径沿用子问题，本轮明确改动以用户原话为准。"
              "不同证券有不同时点或字段时分组。普通实际价格用 raw，未指定市盈率口径用 pe_ttm。"
              "指定日期用 on_date 和 date，日期间逐日抄录用一组 range、start、end，不能只取首尾。"
              "年报指定期用 report_period 和 end_date。仅明确限定当时已知资料时才传 known_at，财务报告期只填 end_date。"
              "多档盘口或挂单数量用 order_book，卖盘用 book_side=ask，买盘用 bid，第二档 book_level=2。"
              "涨停价和跌停价分别用 limit_up_price 和 limit_down_price。"
              "公司总股本用 total_shares，流通股本用 float_shares，换手率用 turnover_rate，公司总市值用 market_cap，流通市值用 float_cap。"
              "单问一个指标只传该字段。财务单项直接传所问指标，例如营业收入用 revenue。这里不传 report_review。"
              "计算所需的股数和价格由工具内部取证。明确问 A 股总市值时用 market_cap 且 capital_scope=a_share。"
              "股本默认股，市值默认人民币元；明确要亿元、万股或亿股才传对应 display_unit。"
              "本月、本周至今或截至某日的当期K线，用 last_n_bars、对应周期、n=1 和 include_partial=true；"
              "只要已收完的周期传 include_partial=false。明确允许缺日、按已有成交汇总的周月季年K才传 allow_missing_sessions=true。"
              "计数单位跟随原话。最近五个交易日（即使未写市场）用 last_n_sessions、n=5。连问开高低收和量也仍按交易日历。"
              "只有明确按根数或实际有成交的日K查询，才用 last_n_bars，必须填写整数 n 和 period。"
              '例如最近五根日K的 time 为 {"mode":"last_n_bars","n":5,"period":"D"}，n 按所问根数填写。'
              "日K禁止传 include_partial 和 allow_missing_sessions，即使为 false 也不能传。"
              "指定日最后一笔行情用 last_snapshot 加 date，单问日线或全天总量用 on_date。明确要盘中实时用 live。"
              "明确只许截至几点的资料，用 known_at 加北京时间偏移 +08:00。本地前复权用 forward_adjusted。"
              'known_at 是请求组的字段，与 time 同级。例如 {"time":{"mode":"on_date","date":"2025-03-07"},"known_at":"2025-03-07T11:30:00+08:00"}。'
              "开高低收用 open/high/low/close，快照最新价用 last_price，前收用 reference_close，涨跌额用 change，振幅用 amplitude_pct。"
              "交易时间查询 as_of，取数时间 checked_at，取数时开市 market_open，仅明确问网页更新时才查 source_updated_at。"
              "只要收盘价时只传 close，周线问题只提交一组周线请求。要求完整且缺日列日期时用 W，"
              "allow_missing_sessions=false；无需另加逐日请求，周线结果自带缺失日期、覆盖和起止日。"
              "只要基准日或缺日等证据时读取价格自带的元数据，勿增造指标。last_n_sessions 只需 n、end。"
              "前复权的量按股与四价可在同组，默认单位为股，不需要 display_unit。"
              "分别按手或股仅限定 volume 单列，其他量纲不同的字段另组。"
              "普通问净利润、ROE、ROA、净利率、总权益且未指定算法或范围，或明确问财务库原值，用 financial_basis=source_record。"
              "明确要求年报口径、合并、归母、加权、平均资产或指标核验时用 verified。"
              "静态市盈率用 pe_static，市净率用 pb。只问计算结果时只提交该指标。按合并净利润与营业收入算净利率只提交 net_margin，"
              "分子分母由工具取证。按期末总资产计算 ROA 用 verified 和 roa_basis=ending_assets，"
              "明确要求平均资产时用 verified 和 roa_basis=average_assets。"
              "只问最新、现在、市盈率且未给日期，使用 time.mode=latest。系统日期仅用来解释明确的相对日期，"
              "不要把最新改成今天或最近收盘。仅用户明确问上个交易日才用 last_closed_session。用户未给的可选字段省略。")
    body = {"model": cfg["model_name"], "messages": [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}],
            "tools": [tool], "tool_choice": {"type":"function","function":{"name":TOOL}},
            "parallel_tool_calls": False, "stream": False}
    with httpx.Client(timeout=60, trust_env=False) as client:
        with direct_chat_json(client, cfg["base_url"].rstrip("/") + "/chat/completions", body=body,
                              headers=llm_headers(key, session_id), name="stock_indicator_arguments") as (raw, node, payload_id):
            message, _ = take_chat_message(raw, node, payload_id)
            calls = message.get("tool_calls") or []
            if len(calls) != 1 or calls[0]["function"]["name"] != TOOL:
                raise ValueError("模型未提交唯一的个股指标工具调用")
            params = IndicatorInput.model_validate_json(calls[0]["function"]["arguments"])
            if {s for g in params.requests for s in g.symbols} != set(symbols):
                raise ValueError("模型实参中的股票与已确认范围不符")
            return params.model_dump(exclude_none=True)


def capital_evidence_reply(tool_results: list[str]) -> str | None:
    """数据角色用同一工具查到股本或市值缺口时，按原始回执交付可证实的字段。"""
    rows = []
    for text in tool_results:
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict):
            result = payload.get("result_preview", payload)
            if isinstance(result, dict):
                rows.extend(r for r in result.get("results", []) if isinstance(r, dict))
    if any(r.get("metric") in CAPITAL_NAMES and r.get("status") == "unavailable" for r in rows):
        return indicator_text(rows)
    return None


def indicator_text(rows: list[dict[str, Any]]) -> str:
    """逐项展示来源已核实的值、时点和缺口。"""
    names = {"close": "收盘价", "last_price": "最新成交价", "pe_ttm": "滚动市盈率（PE-TTM）", "pe_static": "静态市盈率", "pb": "市净率（PB）",
             "revenue": "营业收入", "announcements": "公告", "open": "开盘价", "high": "最高价", "low": "最低价",
             "reference_close": "前收参考价", "change": "涨跌额", "amplitude_pct": "振幅", "name": "证券简称",
             "as_of": "交易时间", "exchange": "交易所", "market_open": "取数时开市", "checked_at": "取数时间", "source_updated_at": "来源更新时间",
             "volume": "成交量", "amount": "成交额", "change_pct": "涨跌幅", "best_bid_ask": "买一、卖一",
             **CAPITAL_NAMES,
             "order_book": "盘口", "limit_up_price": "涨停价", "limit_down_price": "跌停价",
             "net_profit": "净利润", "parent_net_profit": "归母净利润", "roe": "净资产收益率（ROE）",
             "roa": "总资产收益率（ROA）", "net_margin": "净利率", "total_equity": "总权益"}
    lines = []
    if (len(rows) > 1 and any(r.get("value") is not None for r in rows)
            and all(r.get("basis") == "forward_adjusted" and r.get("data_source") == "tdx"
                    and r.get("time", {}).get("period") in {None, "D"} for r in rows)
            and len({(r["request_index"], r["symbol"]) for r in rows}) == 1):
        columns = []
        for row in rows:
            points = row["value"] if isinstance(row.get("value"), list) else [row]
            column = {p["requested_trade_date"]: p for p in points if p.get("requested_trade_date")}
            columns.append(column)
        days = sorted(set().union(*columns))
        if days:
            anchor = next(r for r in rows if r.get("value") is not None).get("adjustment_date")
            lines.append(f"{rows[0]['symbol']} 通达信本地前复权" + (f"，基准日 {anchor}。" if anchor else "。"))
            lines.append("| 交易日 | " + " | ".join(f"{names.get(r['metric'], r['metric'])}（{r['unit']}）" for r in rows)
                         + (" |" if anchor else " | 复权基准日 |"))
            lines.append("|" + "---|" * (len(rows) + (1 if anchor else 2)))
            for day in days:
                cells = [c.get(day, {}) for c in columns]
                values = [str(p["value"]) if p.get("value") is not None else "缺数" for p in cells]
                if not anchor:
                    values.append(next((p["adjustment_date"] for p in cells if p.get("adjustment_date")), "未留存"))
                lines.append("| " + day + " | " + " | ".join(values) + " |")
            return "\n".join(lines)
    for row in rows:
        name = names.get(row["metric"], row["metric"])
        scope = f"{row['symbol']} {name}" if len(rows) > 1 else ""
        stamp = row.get("as_of") or row.get("trade_date") or ""
        missing = (row.get("coverage") or {}).get("missing", [])
        missing_note = "。缺少日线：" + "、".join(missing) if missing else ""
        if row.get("value") is None:
            day = (row.get("trade_date") or row.get("requested_trade_date") or row.get("time", {}).get("date")) if row["metric"] in CAPITAL_NAMES else None
            lines.append(f"{row['symbol']} " + (f"{day} " if day else "") + f"{name}：{row.get('reason') or '缺少可核实的数据'}{missing_note}")
            continue
        if row["metric"] in {"pe_static", "pe_ttm", "pb", "roa", "net_margin"} and row.get("financial_basis") != "source_record":
            for point in row["value"] if isinstance(row["value"], list) else [row]:
                if point.get("value") is None:
                    lines.append(f"{row['symbol']} {point.get('trade_date') or ''} {name}，{point.get('reason') or '缺少数值'}。")
                    continue
                calc = point["calculation"]
                value = format(Decimal(calc["result"]), ".4f").rstrip("0").rstrip(".")
                day = point.get("as_of") if point.get("trade_date") else point.get("report_period")
                lines.append(f"{row['symbol']} {day} 的{name}为 {value}{point['unit']}。")
                if "denominator_calculation" in point:
                    evidence = point["denominator_calculation"]
                    label = "归母净资产" if row["metric"] == "pb" else "归母盈利"
                    lines.append(f"未复权价 {calc['inputs']['price']['value']} 元/股，已发行普通股 {calc['inputs']['total_shares']['value']} 股，"
                                 f"{label} {evidence['result']} 元。")
                    if "current_ytd" in evidence["inputs"]:
                        operands = evidence["inputs"]
                        lines.append(f"滚动盈利取截至 {point['report_period']} 的本年累计 {operands['current_ytd']['value']} 元，"
                                     f"加上年全年 {operands['annual']['value']} 元，减上年同期 {operands['prior_ytd']['value']} 元。")
                else:
                    lines.append(f"按{point['definition']} × 100 计算。")
                lines.append(f"报告期 {point['report_period']}，披露日 {point['published_at']}。[报告原文](<{point['evidence_ref']}>)")
        elif row["metric"] in CAPITAL_NAMES:
            for point in row["value"] if isinstance(row["value"], list) else [row]:
                day = point.get("as_of") or point["trade_date"]
                if point["value"] is None:
                    lines.append(f"{row['symbol']} {day} {name}缺数，{point['reason']}。")
                    continue
                exact = (point.get("unit_conversion") or point.get("calculation") or {}).get("result", point["value"])
                number = Decimal(str(exact))
                label = format(number, ".6f").rstrip("0").rstrip(".") if row["metric"] == "turnover_rate" else format(number, "f")
                unit = ("人民币" if row["metric"] in {"market_cap", "float_cap"} else "") + point["unit"]
                lines.append(f"{row['symbol']} {day} {name}为 {label} {unit}（{point['scope']}）。")
                calc = point.get("calculation")
                if calc:
                    inputs = list(calc["inputs"].values())
                    a, b = inputs
                    if row["metric"] == "turnover_rate":
                        lines.append(f"同日成交 {a['value']} 股 ÷ 流通 A 股 {b['value']} 股 × 100，按百分比显示。")
                    else:
                        lines.append(f"同日未复权价 {a['value']} 元/股 × {b['value']} 股。")
                if point.get("effective_date"):
                    lines.append(f"股本生效记录日 {point['effective_date']}，披露日 {point['published_at']}。[股本披露](<{point['evidence_ref']}>)")
                else:
                    lines.append(f"股本来源为{point['source']}，合约交易日 {point['trade_date']}。")
        elif row.get("financial_basis") == "source_record":
            for point in row["value"] if isinstance(row["value"], list) else [row]:
                if point.get("value") is None:
                    lines.append(f"{row['symbol']} {point.get('report_period')} {name}：{point.get('reason')}")
                    continue
                source_note = f"财务库原值，字段 {point['source_field']}"
                if point.get("data_version"):
                    source_note += f"，采集于 {point['data_version']}"
                lines.append(f"{row['symbol']} {point['report_period']} {name}为 {point['value']} {point['unit']}（{source_note}）。")
        elif row["metric"] == "order_book":
            lines.append(f"{row['symbol']} {stamp} 盘口快照")
            for side, levels in row["value"].items():
                for item in levels:
                    label = ("买" if side == "bid" else "卖") + str(item["level"]) + "档"
                    if item["status"] == "empty":
                        lines.append(f"{label}无挂单")
                        continue
                    price = f"{item['price']} 元/股" if item["price"] is not None else "报价缺失"
                    size = (f"{item['quantity']} {item['quantity_unit'] or '（源单位未核实）'}"
                            if item["quantity"] is not None else "挂单量缺失")
                    lines.append(f"{label} {price}，挂单量 {size}")
        elif row["metric"] == "announcements":
            if not row["value"]:
                lines.append("在已核实的披露区间内没有符合条件的公告。")
            from client.services.chat_subtasks import _external_text, _news_link
            if row["value"]:
                lines.append("以下为公告索引，正文未核实。")
            for item in row["value"]:
                title = _external_text(item["title"])
                link = _news_link(item["url"], label="公告原文")
                lines.append(f"{item['date']} {title} {link}".rstrip())
        elif isinstance(row["value"], list):
            for point in row["value"]:
                period = point.get("report_period") or point.get("trade_date") or point.get("requested_trade_date")
                span = f"{point['start']} 至 {point['end']}" if point.get("start") else period
                amount = (f"{point['value']} {row.get('unit', '')}" if point.get("value") is not None
                          else point.get("reason", "缺少记录"))
                publication = f"（披露于 {point['published_at']}）" if point.get("published_at") else ""
                completion = "（该周期未收完）" if point.get("period_complete") is False else ""
                coverage = point.get("coverage") or {}
                note = ""
                if point.get("start") and coverage.get("missing") and {"expected", "available"} <= coverage.keys():
                    note = f"（已有 {coverage['available']}/{coverage['expected']} 个交易日，缺少 " + "、".join(coverage["missing"]) + "）"
                if row.get("basis") == "forward_adjusted" and row.get("data_source") == "tdx" and point.get("value") is not None:
                    note += f"（复权基准日{point.get('adjustment_date') or '未留存'}）"
                lines.append(f"{scope} {span} {amount}{publication}{completion}{note}".strip())
            if row.get("time", {}).get("period") == "D" and missing:
                lines.append("窗口内缺少日线：" + "、".join(missing) + "。")
            if row.get("time", {}).get("period") == "D" and row["status"] == "partial":
                lines.append(f"请求 {row['coverage']['expected']} 根，实得 {row['coverage']['available']} 根。")
        elif isinstance(row["value"], dict):
            sides = row["value"]
            lines.append(f"{scope} {stamp} 买一 {sides.get('bid', '无可核实挂单')}，卖一 {sides.get('ask', '无可核实挂单')} 元/股".strip())
        elif isinstance(row["value"], (str, bool)):
            value = ("是" if row["value"] else "否") if isinstance(row["value"], bool) else row["value"]
            checked = f"（取数时间 {row['checked_at']}）" if row["metric"] == "market_open" and row.get("checked_at") else ""
            lines.append(f"{row['symbol']} {stamp} {name} {value}{checked}")
        else:
            precision = ".2f" if row["metric"] in {"change_pct", "amplitude_pct"} else "f"
            number = format(Decimal(str(row["value"])), precision)
            if "." in number:
                number = number.rstrip("0").rstrip(".")
            if row.get("report_period"):
                lines.append(f"{row['symbol']} 截至 {row['report_period']} 的{name}为 {number} {row['unit']}。"
                             f"披露日 {row['published_at']}。[报告原文](<{row['evidence_ref']}>)")
            else:
                note = "（已核验收盘成交价）" if row.get("quote_status") == "verified_close" else ""
                if row.get("time", {}).get("mode") == "last_snapshot" or row.get("quote_status") == "archived_snapshot":
                    note = "（留存行情快照）"
                if row.get("basis") == "forward_adjusted" and row.get("data_source") == "tdx":
                    note = f"（通达信本地前复权，基准日{row.get('adjustment_date') or '未留存'}）"
                lines.append(f"{scope} {stamp} {number} {row.get('unit', '') or ''}{note}".strip())
        if row["status"] == "partial" and row.get("reason"):
            lines.append(row["reason"])
    return "\n".join(lines)
