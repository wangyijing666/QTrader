"""普通聊天的选股参数绑定与已核验结果展示。"""
from __future__ import annotations

import json
from datetime import date
from html import escape
from typing import Any

from pydantic import ValidationError

from client.services.chat_dates import bind_evidence_cutoff, mentioned_dates
from client.services.chat_general_tools import optional_arguments
from client.services.market_stock_selection import StockSelectionInput, TOOL

_FOLLOW = {
    "broad_up": "看下一次收盘能否继续跑赢同行，成交能否跟上",
    "rotation": "看行业能否留在前列，以及个股是否维持相对强势",
    "broad_down": "看下一次收盘是否仍相对抗跌，成交是否维持活跃",
    "mixed": "看近期相对强势和成交能否持续",
}


def selection_arguments(clause: str, resolved_question: str, history: list[dict[str, Any]],
                        today: date, session_id: str) -> dict[str, Any]:
    """从用户表达中提取约束，宿主负责盘面判断和具体筛选规则。"""
    recent = [item["content"] for item in history[-6:] if item.get("role") == "user" and isinstance(item.get("content"), str)]
    prompt = (
        f"今天是北京时间 {today}。你为用户确认过的行情分析选股任务填写参数。"
        "用用户原文中的日期与行业，可从紧邻的用户前问续接。今天或现在用今天日期，未指定一日就省略。"
        "按某日收盘情况分析时只填 trade_date。只有用户要求使用某一时点当时已知的资料才填 known_at，"
        "整日可传日期，盘中时刻用带 +08:00 的 ISO 8601。分别提取观察日和截止时点，各按所在分句填写。"
        "明确只看某个行业才填 industry，保留用户叫法。稳一些、回撤小一点等谨慎偏好填 stable。"
        "默认三只，用户指定数量按原话填 count。宿主判断盘面、选择行业和筛选条件，只输出本工具参数。"
    )
    payload = json.dumps({"原问": clause, "本项": resolved_question, "最近用户原话": recent}, ensure_ascii=False)
    args = optional_arguments(payload, session_id, TOOL, prompt, "market_stock_selection_arguments", required=True)
    if args is None:
        raise ValueError("请补充要观察的交易日或选股范围。")
    observation = bind_evidence_cutoff(clause, today, args, previous=recent[-1] if recent else "")
    days = mentioned_dates(observation, today)
    if len(days) == 1:
        args["trade_date"] = days[0].isoformat()
    try:
        query = StockSelectionInput.model_validate(args)
    except ValidationError as error:
        raise ValueError("请确认交易日期、行业或希望查看的股票数量。") from error
    return query.model_dump(mode="json", exclude_none=True)


def _cell(value: str) -> str:
    return escape(value).replace("|", "\\|").replace("\n", " ")


def selection_text(result: dict[str, Any]) -> str:
    """展示真实的行情、候选指标与可追溯行业依据。"""
    market = result.get("market")
    if not market:
        return result.get("reason") or result.get("error") or "未取得可核验的选股回执。"
    day = result["trade_date"]
    breadth, benchmark, amount = (market[key] for key in ("breadth", "benchmark", "amount"))
    rows = result["rows"]
    details = [f"**{day} 收盘 · {market['label']}**"]
    requested = result.get("requested_date")
    if requested and requested != day:
        details.append(f"{requested} 的完整日线与行业资料尚不可用于选股，此次采用 {day} 的收盘归档。")
    if result.get("known_at"):
        details.append(f"资料可见截止为 {result['known_at'].replace('T', ' ')}（北京时间）。")
    observations = []
    if benchmark["return_1d_pct"] is not None:
        observations.append(f"沪深 300 {benchmark['return_1d_pct']:+.2f}%")
    if breadth["valid"]:
        observations.append(f"有效 A 股 {breadth['valid']:,}/{breadth['candidates']:,} 只，{breadth['up']:,} 只上涨（{breadth['up_pct']:.1f}%）、"
                            f"{breadth['down']:,} 只下跌（{breadth['down_pct']:.1f}%）、{breadth['flat']:,} 只平盘")
    if amount["valid"]:
        observations.append(f"当日样本成交额 {amount['total_cny'] / 100_000_000:,.2f} 亿元")
        if amount["multiple"] is not None:
            observations.append(f"六日共同样本今日成交额为自身前五日均值的 {amount['multiple']:.2f} 倍")
    if observations:
        details.append("，".join(observations) + "。")
    if rotation := market.get("rotation"):
        details.append(f"与 {rotation['previous_date']} 相比，1 日行业前五重合 {rotation['overlap']}/5。"
                       f"今日前五为{'、'.join(rotation['current_top5'])}。")
    details.append(result["policy"]["reason"])
    if result["policy"]["preference"] == "stable":
        details.append("按稳一点的偏好，在符合本轮条件的候选中优先列近五日最大回撤较小的股票。")
    if archive := result.get("industry_archive"):
        if archive["reconstructed"]:
            details.append(f"行业榜采用事后回算的归档 {archive['version']}，发布于 {archive['published_at'].replace('T', ' ')}。")
    if reason := result.get("reason"):
        details.append(reason)
    if rows:
        weak = market["regime"] == "broad_down"
        span = "当日" if weak else "近五日"
        ret_key, rel_key = ("return_1d_pct", "relative_1d_pp") if weak else ("return_5d_pct", "relative_5d_pp")
        limit = result["policy"]["count"]
        details.append(f"筛到 {result['eligible_count']} 只符合本轮规则的股票，列出 {len(rows)} 只观察候选（请求 {limit} 只）。")
        lines = [f"| 股票 | 行业 | {span}入选依据 | 日均成交额（近五日） | 后续观察 |", "| --- | --- | --- | --- | --- |"]
        for row in rows:
            reason = (f"涨跌 {row[ret_key]:+.2f}%，跑赢同行 {row[rel_key]:.2f} 个百分点（{row['peer_count']} 只同行）")
            if result["policy"]["preference"] == "stable":
                reason += f"，近五日最大回撤 {row['drawdown_5d_pct']:.2f}%"
            name = _cell(row.get("name", row["code"]))
            lines.append(f"| {name}（{row['code']}） | {_cell(row['industry'])} | {reason} | "
                         f"{row['average_amount_5d_cny'] / 100_000_000:.2f} 亿元 | {_FOLLOW[market['regime']]} |")
        details.append("\n".join(lines))
    elif result["status"] == "ok":
        details.append("这一轮符合条件的观察候选为 0 只。")
    if industries := result.get("industries"):
        detail = "、".join(f"{_cell(item['name'])} {item['valid']}/{item['candidates']}" for item in industries)
        sources = " · ".join(f"[{_cell(item['name'])}日终归档]({item['link']})" for item in industries)
        details.append(f"各行业完整量价样本为 {detail}。{sources}")
    return "\n\n".join(details)
