"""普通聊天的市场指标参数绑定，以及真实计算回执的中文展示。"""
from __future__ import annotations

import json
import re
from bisect import bisect_left
from datetime import date, datetime, timedelta
from typing import Any

from client.services.chat_general_tools import optional_arguments
from client.services.chat_analysis import requested_cutoff
from client.services.market_aggregate import INDEX_CODES
from client.services.market_indicator_contract import MarketIndicatorInput, MarketMetric, NAMES, TOOL, timestamp
from client.services.market_indicator_source_eastmoney import BOARDS
from client.services.market_indicator_special_members import MEMBER_METRICS
from client.services.report_dates import BEIJING
from client.services.sector_rotation_fund_archive import _read_anchor
from client.services.trading_calendar import get_calendar


_PERIOD = {"snapshot": "快照", "1d": "日线", "1w": "周线", **{f"{n}m": f"{n} 分钟" for n in (5, 15, 30, 60)}}
_EVENTS = {"golden": "金叉", "death": "死叉"}


class UnresolvedTarget(ValueError):
    """该组标的需要用户补充，其余已明确的标的仍可查询。"""


def local_group_indexes(question: str, groups: list[dict[str, Any]], labels: dict[str, str]) -> list[int]:
    """全句限制默认约束所有组，只对原文单独明确授权联网的标的放开来源。"""
    parts = re.split(r"[；;。！？\n]|另外|另查", question)
    external = [p for p in parts if re.search(r"允许联网|可以联网|可联网|不限制来源|允许使用公网", p)
                and not re.search(r"不允许|不可以|不可联网|仅本地|只用本地", p)]
    restricted = [p for p in parts if p not in external]
    result = []
    for i, group in enumerate(groups):
        code = group["target"]["code"]
        ids = {code, labels.get(code, code)}
        explicit = any(s in segment for s in ids for segment in external)
        also_local = any(s in segment for s in ids for segment in restricted)
        if not explicit or also_local:
            result.append(i)
    return result


def _board_names(kind: str, known_at: str | None) -> dict[str, str]:
    """按指定可见时间读取已发布的本地目录，普通查询另有实测的发布方正式标识。"""
    names = {key: value[1] for key, value in BOARDS.items() if value[0] == kind and known_at is None}
    cutoff = timestamp(known_at) if known_at else datetime.now(BEIJING)
    record = _read_anchor(None, kind, "", cutoff=cutoff, published_only=True)
    if not record:
        return names
    value = record["payload_json"]
    boards = (json.loads(value) if isinstance(value, (str, bytes)) else value)["boards"]
    return {**{item["code"]: item["name"] for item in boards.values()}, **names}


def _bind_target(target: dict[str, Any], clause: str, symbols: dict[str, str],
                 directories: dict[tuple[str, str | None], dict[str, str]], labels: dict[str, str],
                 known_at: str | None) -> None:
    """把模型所选证券与原文及来源目录相互核对，避免使用同名行业或猜出的代码。"""
    kind, code = target.get("type"), str(target.get("code", "")).strip()
    if kind in {"stock", "index"}:
        codes = {**symbols, **{name: key for key, name in INDEX_CODES if name in clause.replace(" ", "")}}
        resolved = codes.get(code, code.upper())
        if resolved not in codes.values() and resolved not in clause.upper():
            raise UnresolvedTarget(f"未能从本项原文核实证券 {code}，请补充证券名称或完整代码")
        target["code"] = resolved
        names = [name for name, key in codes.items() if key == resolved and name != key]
        labels[resolved] = max(names, key=len) if names else resolved
        return
    if kind not in {"industry", "concept"}:
        raise UnresolvedTarget("请补充要查的股票、板块或宽基名称")
    if target.get("catalog") == "industry_archive":
        target["code"] = symbols.get(code, code)
        if code not in clause and target["code"] not in symbols.values():
            raise UnresolvedTarget(f"未确认所问行业 {code}，请补充正式行业名称")
        return
    if re.fullmatch(r"BK[0-9]{4}", code.upper()) and code.upper() in clause.upper():
        target["code"] = code.upper()
        if code.upper() in BOARDS:
            target["type"], labels[target["code"]] = BOARDS[target["code"]]
        return
    choices = []
    for category, qualifier in (("industry", "行业"), ("concept", "概念")):
        cache_key = category, known_at
        if cache_key not in directories:
            directories[cache_key] = _board_names(category, known_at)
        for key, name in directories[cache_key].items():
            short = name.removesuffix("概念")
            if code not in {key, name, short} or not any(s in clause for s in (name, short, key)):
                continue
            opposite = "概念" if qualifier == "行业" else "行业"
            if short + opposite not in clause:
                choices.append((key, name, category))
    if len(choices) != 1:
        raise UnresolvedTarget(f"发布方目录无法唯一核对「{code}」，请补充板块的正式名称或 BK 代码")
    matched, label, category = choices[0]
    target["type"], target["code"], labels[matched] = category, matched, label


def market_arguments(clause: str, resolved_question: str, history: list[dict[str, Any]], symbols: dict[str, str],
                     today: date, session_id: str) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """由模型按用户原话填写一次公开工具调用，宿主核对标的绑定和参数。"""
    previous = [str(m["content"]) for m in history[-6:] if m.get("role") == "user" and isinstance(m.get("content"), str)]
    reference = " ".join([*previous, clause])
    boards = {k: pair for k, pair in BOARDS.items() if k in reference or pair[1].removesuffix("概念") in reference}
    publisher_scope = any(re.search(r"(?:东方财富|东财)(?:的|编制的|发布的)?(?:行业|概念|板块|指数)?"
                                    + re.escape(pair[1].removesuffix("概念")), clause) for pair in boards.values())
    publisher_scope = bool(publisher_scope and not re.search(r"300059|东方财富(?:的)?(?:股票|股价|个股)", clause))
    if publisher_scope:
        symbols = {key: val for key, val in symbols.items() if val != "300059.SZ"}
    monday = today - timedelta(days=today.weekday())
    days = get_calendar().verified_days().days
    week = bisect_left(days, monday - timedelta(days=7))
    last = bisect_left(days, monday)
    weekly = (f"相对于今天的上周收益率起点为 {days[week-1]} 收盘，终点为 {days[last-1]} 收盘。"
              if 0 < week < last and days[-1] >= today else "")
    instruction = (
        f"你为已经确定的市场指标查询填写一次工具参数。北京时间今天是 {today}。{weekly}"
        "保持用户要求的标的、配对、周期和所问字段。已收线默认，未指周期的技术指标用日线。"
        "组内共享一个标的、周期、时间与输出类型。指数代码须用完备代码。板块指数与资金用 eastmoney_board，"
        "在 code 保留用户给的 BK 代码或板块原名，由宿主用目录核实。下附 BK 目录只标识发布方指数及资金分类。"
        "问行业成分上涨或均线覆盖且未指定东方财富时，填写 industry_archive 和中文行业名。东方财富作为发布方时不产生股票查询组。"
        "未指明发布方的行业广度用 industry_archive，"
        "用行业名。概念广度用 eastmoney_board。查询某只股票所属行业合计时用 type=industry、"
        "catalog=industry_archive、code=已确认的股票完整代码，由宿主用当日名册定位。"
        "只更换周期的追问仅生成新周期指标组，去掉上一问的现价快照。"
        "股票现价另组 snapshot，日终成分广度、资金与两融用 1d。只给 DIF 和 EDA 时填 macd_dif 和 macd_dea。"
        "单问 MACD 默认给 DIF、DEA、柱。最近一次 MACD 交叉用 macd_cross、output=events、limit=1。"
        "询问最近一个交叉的方向时纳入金叉和死叉，只有明确限定金叉或死叉时才设置单一方向。"
        "过去五个收盘日的逐日值用 1d、output=series、limit=5。以某日为截止可用 time.mode=at 加 limit。"
        "收盘分钟 at 的时间为所问日的 15:00:00+08:00；收盘日也允许日期。盘中同刻累计额倍数与 VWAP 默认用 5m，"
        "同组用同一个带时区的 at。均线参数 n，领涨家数 top_n。布林带固定 20 根及 2 倍总体标准差，省略 params。"
        "周线用 1w。跑赢几个百分点用 excess_return_pp，"
        "指定 benchmark，单值区间用 time.mode=range 和 output=value；资金按用户所问披露日或期间单独分组。"
        "用户明确说还原当时已知的资料才填 known_at。只问历史最终数据时省略。"
        "只填写用户所问字段，指标名和中文含义见工具定义。"
    )
    user_input = json.dumps({"本项原话": clause, "本项解析": resolved_question, "最近用户原话": previous,
                             "已核实证券": symbols, "原文对应的发布方板块": boards, "宽基代码": dict(INDEX_CODES)}, ensure_ascii=False)
    args = optional_arguments(user_input, session_id, TOOL, instruction, "market_indicator_arguments", required=True)
    if not args or not isinstance(args.get("requests"), list):
        raise ValueError("模型未给出可核对的指标请求")
    changed = re.search(r"只(?:把|将)?(?:周期|时间周期)\s*(?:换|改|调)(?:成|为|到)?\s*(5|15|30|60)\s*分钟", clause)
    if changed:
        args["requests"] = [g for g in args["requests"] if isinstance(g, dict) and g.get("period") == changed[1] + "m"]
        if not args["requests"]:
            raise ValueError("未取得所问新周期的指标参数")
    unique_stocks = set(symbols.values()) - dict(INDEX_CODES).keys()
    relative_industry = re.search(r"(?:所属|所在|归属)(?:的)?(?:行业|板块)", clause) and len(unique_stocks) == 1
    visible_only = re.search(r"当时|那时|那一刻|已知|可见|(?:此前|之前|前)(?:已经|已)(?:披露|发布|归档|收录)", clause)
    cutoff = requested_cutoff(clause, today) if visible_only else None
    directories: dict[tuple[str, str | None], dict[str, str]] = {}
    labels: dict[str, str] = {}
    resolved = []
    unresolved = []
    for group in args["requests"]:
        if not isinstance(group, dict) or not isinstance(group.get("target"), dict):
            raise ValueError("每一组指标均须指定标的")
        if cutoff is not None:
            group["known_at"] = cutoff.isoformat()
        elif not visible_only:
            group.pop("known_at", None)
        target = group["target"]
        if publisher_scope and target.get("type") == "stock" and target.get("code") in {"300059.SZ", "东方财富"}:
            continue
        if relative_industry and target.get("type") in {"industry", "concept"} and target.get("code", "") not in clause:
            group["target"] = {"type": "industry", "catalog": "industry_archive", "code": next(iter(unique_stocks))}
        try:
            _bind_target(group["target"], reference, symbols, directories, labels, group.get("known_at"))
            if isinstance(group.get("benchmark"), dict):
                _bind_target(group["benchmark"], reference, symbols, directories, labels, group.get("known_at"))
        except UnresolvedTarget as error:
            unresolved.append(str(error))
        else:
            target = group["target"]
            code = target["code"]
            binding = (target["type"] == "industry" and target.get("catalog") == "eastmoney_board"
                       and code not in clause.upper() and not re.search(r"东方财富|东财", clause))
            if not binding:
                resolved.append(group)
                continue
            # 同名指数点位与当日行业成分可能同问；按每个指标的身份切分，保持原始顺序。
            last_target = None
            for metric in group.get("metrics", []):
                name = MarketMetric.model_validate(metric).name
                actual = ({"type": "industry", "catalog": "industry_archive", "code": labels[code]}
                          if name in MEMBER_METRICS else target)
                if actual != last_target:
                    resolved.append({**group, "target": actual, "metrics": []})
                    last_target = actual
                resolved[-1]["metrics"].append(metric)
    if not resolved and unresolved:
        raise UnresolvedTarget("。".join(dict.fromkeys(unresolved)))
    args["requests"] = resolved
    validated = MarketIndicatorInput.model_validate(args)
    return validated.model_dump(exclude_none=True), labels, list(dict.fromkeys(unresolved))


def _value(value: Any, unit: str) -> str:
    if isinstance(value, str):
        return _EVENTS.get(value, value)
    if isinstance(value, list):
        return "、".join(f"{item.get('name') or item.get('code') or item.get('stock_code')} "
                        f"{item.get('change_pct', '')}%" for item in value if isinstance(item, dict))
    if isinstance(value, (int, float)):
        shown = f"{value:,.0f}" if unit in {"家", "只", "股", "手"} else f"{value:,.4f}".rstrip("0").rstrip(".")
        return f"{shown}{'' if unit in {'无量纲', '无单位'} else ' ' + unit}"
    return str(value)


def market_text(result: dict[str, Any], labels: dict[str, str]) -> str:
    """按用户所问顺序显示数值、单位、收线时间及影响结果的实际覆盖。"""
    paragraphs = []
    for row in result.get("results") or []:
        target, evidence = row.get("target") or {}, row.get("evidence") or {}
        code = target.get("code", "")
        name = evidence.get("name") or labels.get(code, code)
        if evidence.get("membership_stock"):
            subject = f"{name}（{code} 所属行业）"
        else:
            subject = f"{name}（{code}）" if name != code else code
        metric = NAMES.get(row.get("metric"), row.get("metric") or "指标")
        n = (row.get("params") or {}).get("n")
        title = f"{subject} · {_PERIOD.get(row.get('period'), row.get('period') or '')} · {metric}{f'（{n}）' if n else ''}"
        values: list[str] = []
        for point in row.get("points") or []:
            stamp = str(point.get("as_of") or "").replace("T", " ").removesuffix("+08:00")
            status = "，形成中" if point.get("bar_state") == "forming" else "，已收线" if point.get("bar_state") == "closed" else ""
            if row.get("period") == "snapshot" and evidence.get("snapshot_state") == "session_close":
                status = "，最近收盘快照"
            value = point.get("value")
            shown = _value(value, str(point.get("unit") or "")) if value is not None else point.get("reason", "缺数")
            if row.get("metric") == "excess_return_pp" and isinstance(value, (int, float)):
                base = (evidence.get("benchmark") or {}).get("target") or {}
                base_name = labels.get(base.get("code", ""), base.get("code", "基准"))
                shown = (f"{'跑赢' if value > 0 else '跑输'}{base_name} {_value(abs(value), '百分点')}" if value else f"与{base_name}持平")
            coverage = ""
            if point.get("total_members") is not None:
                coverage = f"，有效 {point['valid_members']}/{point['total_members']} 家"
                if row.get("metric") == "above_ma_ratio":
                    coverage += f"，其中 {point['numerator']} 家站上均线"
                if point.get("eligible_members") is not None:
                    coverage += f"，已核实合资格 {point['eligible_members']} 家，资格未知 {point.get('unknown_eligibility', 0)} 家"
            values.append(f"{stamp}{status}，{shown}{coverage}")
        if row.get("metric") == "macd_cross" and not values and row.get("status") == "ok":
            values.append("所问区间已核对，符合条件的交叉为 0 次")
        reason = row.get("reason")
        if reason and not any(reason in line for line in values):
            when = row.get("time") or {}
            scope = when.get("at") or (" 至 ".join([when["start"], when["end"]]) if when.get("start") and when.get("end") else "")
            values.append((f"{scope}，" if not values and scope else "") + reason.rstrip("。"))
        paragraphs.append(f"**{title}**\n\n" + "。\n".join(values or ["未取得所问读数"]) + "。")
    return "\n\n".join(paragraphs) or result.get("reason") or "未取得指标回执。"
