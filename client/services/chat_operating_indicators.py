"""填充分部经营工具参数，按可回查的财报结果生成普通聊天答复。"""
from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from client.services.chat_analysis import requested_cutoff
from client.services.chat_general_tools import optional_arguments
from client.services.chat_market_indicators import local_group_indexes
from client.services.operating_indicator_contract import NAMES, TOOL
from client.services.stock_mention import symbol_key

_SCOPES = {"reported": "经营披露表", "main_business": "主营业务", "consolidated_operating_revenue": "合并营业收入"}
_DIMENSIONS = {"product": "分产品", "industry": "分行业", "region": "分地区", "channel": "分渠道"}
_TYPES = {"annual": "年报", "semiannual": "半年报", "quarterly": "季报"}
_THEN_LOCAL = re.compile(r"(?:当时|那时|当日|此前|之前|以前|前|截至|截止)[^，。；\n]{0,24}"
                         r"(?:已(?:经)?(?:在本地)?)?(?:留存|归档|入库|收录|保存)|历史留存")


def _argument_problem(groups: list[dict[str, Any]], pairs: Any, clause: str) -> str | None:
    """比较与剩余业务对账都需要保留用户已经指明的分项。"""
    if not isinstance(pairs, list) or not all(isinstance(pair, list) and len(pair) == 2 and all(
            type(i) is int and 0 <= i < len(groups) for i in pair) and pair[0] != pair[1] for pair in pairs):
        return "每个比较对必须引用两个不同且存在的请求组"
    if not pairs and len({group["symbol"] for group in groups}) > 1 and re.search(r"比较|对比|相比|怎么比", clause):
        return "请用 comparisons 配对用户明确要求对比的公司分项"
    for pair in pairs:
        if any(not isinstance(groups[i].get("items"), list) or len(groups[i]["items"]) != 1 for i in pair):
            return "请给比较中的两家公司各保留一个所问分项，例如两边都填用户写的简称「储能」"
        fields = [groups[i].get("metrics") for i in pair]
        if not all(isinstance(names, list) and all(isinstance(name, str) for name in names) for names in fields):
            return "每个参加比较的组需要指定指标名称"
        if not any(name in (fields[1] or []) for name in (fields[0] or [])):
            return "被比较的两个请求组需要共享用户要求对比的指标"
    remaining = re.search(r"分别|各(?:增加|增减|贡献)", clause) and re.search(
        r"(?:其余|剩余|其他)(?:业务|分项|产品)[^。；\n]{0,12}(?:抵消|净额|合计)", clause,
    )
    if remaining and not any(g.get("items") and g.get("include_total") and "revenue_change_amount" in (g.get("metrics") or [])
                             for g in groups):
        return "请把点名的业务保留在同组 items，查询营业收入同比增减额并开启 include_total，宿主可自动对账和计算其余分项"
    return None


def operating_arguments(clause: str, resolved_question: str, history: list[dict[str, Any]], symbols: dict[str, str],
                        today: date, session_id: str, *, local_only: bool = False) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """由模型填参，宿主核对证券、留存约束及多个比较对的索引。"""
    previous = [m["content"] for m in history[-6:] if m.get("role") == "user" and isinstance(m.get("content"), str)]
    instruction = (
        f"北京时间今天是 {today}。为已确认的 A 股分部经营事项填写唯一工具调用。每组是一家公司、一份报告、一个主维度和一个披露范围。"
        "使用已核实的完整证券代码。明确给年份和年报时填当年12月31日，半年报或上半年填06月30日。季度填 quarterly，保留指定季末。"
        "只给年报/半年报类型则省略 report_period。未要求年份时让宿主选期。用户说明只看截止日前已经公开或留存的版本时，"
        "用 known_at 传截止，整日用日期，有时分须带 +08:00。报告期和截止是不同条件。两次回看分别保留各自截止。"
        "总营收构成、按产品列收入或占比，以及仅要求保留酒类小计时用 reported。用户明确指定主营业务口径才用 main_business，"
        "问合并营业收入附注或明确问合并拆分用 consolidated_operating_revenue。同一名称的两个范围用两组。"
        "公司自身行业收入用 industry，按销售方式用 channel，境内/境外用 region。"
        "例如茅台的‘主营酒类直销’是主营分销售模式原表，填 main_business、channel、items=[直销]，不加 filters。"
        "‘茅台酒在国外的直销’限定了特定产品、地区和渠道，主维度为 product、items=[茅台酒]，filters 里填 region 和 channel 原词。"
        "只有确实要把某个具体分项再按其他维度切开时才填交叉 filters。若另查某地区总额，另用 region 单独建组且不带交叉限定。"
        "items 使用用户原词或已确认的原名；未点名具体分项时省略。五粮液作为公司名的提及和明确问‘五粮液产品’要区别。"
        "希望比较两条业务时，各建一组填唯一分项和各自字段，comparisons 用对应的从零开始的序号。配对中只出现一个年份则应用到双方。"
        "例如比较两家公司各自的储能收入，每家公司都填 items=[储能]，宿主会回查各自原名。"
        "一家公司点名多条产品且只是查各自值时，可用一组多 items。‘分别看更正前后’是版本查询，保留两组而无须比较差值。"
        "当期和上年同期的营收对比可请求 revenue 和 revenue_change_amount；比同期毛利率的增减是 gross_margin_yoy_pp。"
        "收入占比应填 revenue_share_pct，利润金额用 gross_profit，毛利率用 gross_margin_pct。问同范围总营收或增量时填 include_total。"
        "问指定业务对总收入的贡献和其余业务合计抵消时，items 只填要单列的业务，填 revenue_change_amount 和 include_total，"
        "宿主用完整表对账并给剩余叶子的合计。‘其他业务合计抵消’表达统计目标，也可能涵盖多个明细行。"
        "‘用完整分项核对’保留所问的业务。只有用户还要列出全部明细时另建一组省略 items。"
        "产销量、市场份额、会计分部利润或资产等所问字段保留为目录外的独立指标键，不改成毛利或收入占比。"
        "尚未明确的条件可从前一轮用户所问唯一补全。宿主负责来源限制、版次、比较和计算。"
    )
    payload = {"本项原话": clause, "本项解析": resolved_question, "最近用户原话": previous, "已核实证券": symbols}
    problem: str | None = None
    proposed_groups: list[dict[str, Any]] = []
    pairs: list[list[int]] = []
    for stage in ("operating_indicator_arguments", "operating_indicator_arguments_repair"):
        args = optional_arguments(json.dumps(payload, ensure_ascii=False), session_id, TOOL, instruction, stage, required=True)
        if not args or not isinstance(args.get("requests"), list) or not args["requests"]:
            raise ValueError("请补充公司名称和要核对的经营分项或维度。")
        if not all(isinstance(group, dict) and isinstance(group.get("symbol"), str) for group in args["requests"]):
            raise ValueError("每组经营指标需要明确一家公司。")
        proposed_pairs = args.get("comparisons", [])
        problem = _argument_problem(args["requests"], proposed_pairs, clause)
        if problem is None:
            proposed_groups, pairs = args["requests"], proposed_pairs
            break
        payload.update({"上次参数": args, "需修正的条件": problem})
    if problem:
        raise ValueError(f"{problem}。")

    reference = symbol_key(" ".join([*previous, clause]))
    labels: dict[str, str] = {}
    unresolved: list[str] = []
    indexed: dict[int, int] = {}
    groups: list[dict[str, Any]] = []
    cutoff = requested_cutoff(clause, today)
    for index, raw in enumerate(proposed_groups):
        symbol = symbol_key(raw["symbol"])
        code = symbols.get(symbol, symbol)
        if code not in symbols.values() and not re.search(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])", reference):
            unresolved.append(f"请补充能核对的证券名称或完整代码（{raw['symbol']}）")
            continue
        if not code:
            unresolved.append("请补充证券名称或完整代码")
            continue
        indexed[index] = len(groups)
        labels[code] = max((name for name, value in symbols.items() if value == code and name != code), key=len, default=code)
        group = {**raw, "symbol": code}
        if cutoff is not None and len(proposed_groups) == 1:
            group["known_at"] = cutoff.isoformat()
        groups.append(group)
    arguments: dict[str, Any] = {"requests": groups, "comparisons": [[indexed[i] for i in pair] for pair in pairs if all(i in indexed for i in pair)]}
    if local_only and groups:
        local_indices = local_group_indexes(clause, [{"target": {"code": g["symbol"]}} for g in groups], labels)
        if len(local_indices) == len(groups):
            arguments["local_only"] = True
        else:
            arguments["local_only_groups"] = local_indices
        historical = [i for i in local_indices if groups[i].get("known_at") and _THEN_LOCAL.search(clause)]
        if historical:
            arguments["historical_local_groups"] = historical
    if re.search(r"各自(?:的|取|已披露的)?最新|分别取(?:各自)?最新|两家分别最新", clause):
        arguments["latest_independently"] = True
    return arguments, labels, list(dict.fromkeys(unresolved))


def _amount(value: Any, unit: str | None) -> str:
    if value is None:
        return "缺项"
    amount = Decimal(str(value))
    if unit in {"%", "百分点", "percentage_point"}:
        return f"{amount:,.2f}{'%' if unit == '%' else ' 个百分点'}"
    return f"{amount:,.2f} {unit or ''}".strip()


def _links(metric: dict[str, Any]) -> list[str]:
    links = []
    for evidence in metric.get("evidence") or []:
        url = str(evidence.get("url") or "")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.netloc:
            continue
        page = evidence.get("page")
        if page:
            links.append(f"[报告第 {page} 页]({url.split('#', 1)[0]}#page={page})")
        elif parsed.hostname == "emweb.securities.eastmoney.com":
            links.append(f"[东方财富主营构成]({url})")
        else:
            links.append(f"[报告原文]({url})")
    return list(dict.fromkeys(links))


def _table(headers: list[str], rows: list[list[str]]) -> str:
    def row(values: list[str]) -> str:
        return "| " + " | ".join(value.replace("|", r"\|").replace("\n", " ") for value in values) + " |"

    return "\n".join([row(headers), row(["---"] * len(headers)), *(row(values) for values in rows)])


def _metric(metric: dict[str, Any]) -> str:
    if metric.get("value") is None:
        return "不适用" if metric.get("status") == "not_applicable" else "缺项"
    value = _amount(metric["value"], metric.get("unit"))
    denominator = metric.get("denominator") or {}
    if denominator.get("value") is not None and metric.get("unit") == "%" and denominator.get("type") == "revenue_total":
        value += f"（分母 {_amount(denominator['value'], denominator.get('unit'))}）"
    return value


def _group_text(group: dict[str, Any], label: str, exclude: set[str], *, numbered: bool) -> list[str]:
    title = [label, _TYPES.get(group.get("report_type", ""), ""), group.get("report_period"),
             _SCOPES.get(group.get("revenue_scope", ""), ""), _DIMENSIONS.get(group.get("dimension", ""), "")]
    if numbered:
        title[0] = f"{group['request_index'] + 1}. {label}"
    sections = ["**" + " · ".join(part for part in title if part) + "**"]
    note = []
    if group.get("disclosure_date"):
        stamp = str(group.get("published_at") or group["disclosure_date"])
        if group.get("published_at_precision") == "date":
            stamp = str(group["disclosure_date"])
        note.append(f"披露 {stamp.replace('T', ' ')}")
    if group.get("known_at_requested") or not group.get("rows") and group.get("known_at"):
        note.append(f"可见截止 {str(group['known_at']).replace('T', ' ')}")
    if group.get("local_only"):
        note.append("本地留存")
    if group.get("filters"):
        note.append("同时满足" + "、".join(str(item) for item in group["filters"].values()))
    if note:
        sections.append("，".join(note) + "。")
    if group.get("reason"):
        sections.append(str(group["reason"]))
    rows = group.get("rows") or []
    columns = [name for name in group.get("requested_metrics") or [] if name not in exclude]
    if rows and columns:
        lines: list[list[str]] = []
        gaps: list[str] = []
        if group.get("reference_revenue"):
            leading = {item["item"]: i for i, item in enumerate(group.get("revenue_changes") or [])}
            if leading and "revenue_change_amount" in columns:
                rows = sorted(rows, key=lambda row: leading.get(row["item"], len(leading)))
        for row in rows:
            name = str(row.get("item") or "")
            if row.get("is_subtotal"):
                name += "（小计）"
            if row.get("parent"):
                name += f"（归属 {row['parent']}）"
            metrics = row.get("metrics") or {}
            links = list(dict.fromkeys(link for key in columns for link in _links(metrics.get(key, {}))))
            values = []
            for key in columns:
                metric = metrics.get(key, {})
                value = _metric(metric)
                if key in {"revenue_yoy_pct", "revenue_change_amount"} and metric.get("value") is not None:
                    inputs = metric.get("inputs") or {}
                    if (prior := inputs.get("prior_revenue", {}).get("value")) is not None:
                        prior_unit = metric.get("unit") if key == "revenue_change_amount" else group.get("currency")
                        if prior_unit == "CNY":
                            prior_unit = "元"
                        value += f"（上年同期 {_amount(prior, prior_unit)}）"
                    if key == "revenue_change_amount" and "revenue" not in columns and (current := inputs.get("revenue", {}).get("value")) is not None:
                        value += f"（本期 {_amount(current, metric.get('unit'))}）"
                if key == "gross_margin_yoy_pp" and (prior_margin := metric.get("prior_margin_value")) is not None:
                    value += f"（上年同期 {_amount(prior_margin, '%')}）"
                values.append(value)
            lines.append([name, *values, "、".join(links) or "—"])
            gaps.extend(f"{row.get('item')}的{NAMES.get(key, key)}{metrics[key]['reason']}" for key in columns
                        if key in metrics and metrics[key].get("value") is None and metrics[key].get("reason"))
        sections.append(_table(["披露分项", *(NAMES.get(key, key) for key in columns), "出处"], lines))
        if gaps:
            sections.append("。".join(dict.fromkeys(gaps)) + "。")
    reference = group.get("reference_revenue") or {}
    totals = []
    for key, name in (("revenue", "本期总营收"), ("prior_revenue", "上年同期总营收"), ("revenue_change_amount", "总营收同比变动")):
        if metric := reference.get(key):
            links = _links(metric)
            totals.append(f"{name} {_metric(metric)}。" + "、".join(links))
    reconciliation = reference.get("reconciliation") or {}
    if reconciliation.get("reconciled") and (remaining := reconciliation.get("remaining_revenue_change")):
        items = "、".join(reconciliation.get("remaining_items") or [])
        totals.append(f"{reconciliation['leaf_count']} 个明细分项与两期总额已对账，其余分项（{items}）合计变动 {_metric(remaining)}。"
                      + "、".join(_links(remaining)))
    elif reconciliation.get("reconciled"):
        totals.append(f"{reconciliation['leaf_count']} 个明细分项已与两期总额对账。")
    elif reference and "revenue_change_amount" in columns:
        totals.append("当前披露未核齐可与两期总额勾稽的完整分项，表中列示已取得的业务变动。")
    if totals:
        sections.append("\n".join(f"- {line}" for line in totals))
    return sections


def operating_text(result: dict[str, Any], labels: dict[str, str]) -> str:
    """展示可核对数字与真实缺口，分项和比较均使用实际原表引用。"""
    groups = result.get("results") or []
    if not groups:
        return str(result.get("reason") or "未取得分部经营查询结果。")
    comparisons = result.get("comparisons") or []
    excluded: dict[int, set[str]] = {}
    for comparison in comparisons:
        for index in comparison["requests"]:
            excluded.setdefault(index, set()).update(comparison.get("metrics") or {})
    sections = []
    for group in groups:
        symbol, index = group.get("symbol"), group["request_index"]
        sections.extend(_group_text(group, labels.get(symbol, symbol or "所问公司"), excluded.get(index, set()), numbered=bool(comparisons)))
    for comparison in comparisons:
        left, right = comparison["requests"]
        sections.append(f"**第 {left + 1} 组与第 {right + 1} 组对照**")
        if comparison.get("report_period_note"):
            sections.append(comparison["report_period_note"])
        if not comparison.get("metrics"):
            continue
        lines = []
        for key, metric in comparison["metrics"].items():
            sides = [metric.get(side) or {} for side in ("left", "right")]
            values = [f"{side.get('item') or '所问分项'} {_metric(side)}" for side in sides]
            unit = metric.get("unit")
            difference = _amount(metric.get("difference"), unit) if metric["status"] == "comparable" else "—"
            conclusion = ({"comparable": "同口径，左减右", "parallel_only": "按各自披露口径并列"}.get(metric["status"], ""))
            if reason := metric.get("reason"):
                conclusion = f"{conclusion}。{reason}" if conclusion else reason
            sources = "、".join(dict.fromkeys(link for side in sides for link in _links(side))) or "—"
            lines.append([NAMES.get(key, key), *values, difference, conclusion, sources])
        company_labels = [labels.get(groups[index].get("symbol"), groups[index].get("symbol") or f"第 {index + 1} 组")
                          for index in (left, right)]
        if company_labels[0] == company_labels[1]:
            company_labels = [f"第 {index + 1} 组" for index in (left, right)]
        sections.append(_table(["指标", *company_labels, "差值", "比较口径", "出处"], lines))
    return "\n\n".join(sections)
