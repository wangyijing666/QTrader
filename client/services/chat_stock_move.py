"""普通聊天的个股涨跌解读取证参数与中文回执。"""
from __future__ import annotations

import json
import re
from bisect import bisect_left
from datetime import date, datetime, time, timedelta
from math import isfinite
from typing import Any, TypeGuard
from urllib.parse import urlsplit

from pydantic import ValidationError

from client.services.chat_dates import bind_evidence_cutoff, mentioned_dates, requested_clock
from client.services.chat_fact_summary import external_text
from client.services.chat_general_tools import optional_arguments
from client.services.report_dates import BEIJING
from client.services.stock_mention import parse_stock_mentions
from client.services.trading_calendar import get_calendar


_STRICT = re.compile(r"站在|停在|当时|那时|那会儿|可见|已知|收盘前|盘前|收盘时|开盘前|已经能看到|前能看到|截至|截止")
_CLOSE = re.compile(r"收盘(?:看|的时候|当时|时|那一刻)?|刚(?:刚)?收盘")
_LAST_WEEK = re.compile(r"上(?:个)?(?:自然)?(?:周|星期|礼拜)(?!\s*[一二三四五六日天])")
_NOTICE_NUMBER = re.compile(r"(?<!\d)(\d{4})\s*[-－—/／]\s*(\d{1,5})(?!\d)\s*(?:号|风险提示|公告|披露|通知)")
_NAMED_CLAIM = re.compile(
    _NOTICE_NUMBER.pattern
    + r"|(?:收购|并购|中标|签署|减持|增持)(?:了|过)?\s*(?!(?:了|过|的|有|无|消息|新闻|公告|传闻|进展|情况))[\u4e00-\u9fffA-Za-z0-9]{3,22}"
    r"|(?:这笔|那笔|这宗|那宗|这项|那项)(?:老|旧|前次|此前的)?(?:交易|收购|并购|重组|合同|订单)"
    r"|会计(?:差错)?更正|行政处罚事先告知|其他风险警示|业绩(?:预告|快报)(?:更正|修正)"
)
_CLAIM_CONTINUATION = re.compile(r"^\s*(?:那|再|接着|然后)?\s*(?:改到|换到|换成|改成|重看)|(?:那|同一)(?:份|条|笔|宗|项)(?:公告|风险提示|会计|更正|消息|交易|传闻)")
_GENERIC_CLAIM = re.compile(r"(?:有没有|是否有|有啥|有什么|有何|有|可有|是否已出)?(?:公司|个股|相关|最新|新的|什么)*(?:公告|消息|新闻|报道|披露|传闻|利空|利好)(?:吗|呢|么|能解释吗)?")
_SOURCE_LABELS = {
    "tdx": "通达信归档", "qmt_shared": "QMT 共享行情", "qmt": "QMT 行情",
    "sina": "AkShare 新浪行情", "eastmoney": "东方财富行情", "industry_archive": "行业日终归档",
    "cninfo": "巨潮资讯", "szse": "深交所", "sse": "上交所",
}


def _weekly_window(today: date) -> tuple[date, date] | None:
    """读取上一自然周，基期取该周第一个交易日前一交易日。"""
    monday = today - timedelta(days=today.weekday())
    days = get_calendar().verified_days().days
    first, after = bisect_left(days, monday - timedelta(days=7)), bisect_left(days, monday)
    return (days[first - 1], days[after - 1]) if 0 < first < after else None


def _ground_claim(proposed: Any, clause: str, previous: str, code: str) -> str | None:
    """保留点名事项的原始分句，已有语义路由不受文本绑定影响。"""
    scopes = [clause]
    if previous and _CLAIM_CONTINUATION.search(clause):
        previous_codes = {item["code"] for item in parse_stock_mentions(previous)}
        if not previous_codes or previous_codes == {code}:
            scopes.append(previous)
    candidate = proposed.strip() if isinstance(proposed, str) else ""
    for scope in scopes:
        for raw in re.split(r"[。！？!?，,；;\r\n]+", scope):
            part = raw.strip()
            if anchor := _NAMED_CLAIM.search(part):
                if candidate and candidate in part and _NAMED_CLAIM.search(candidate):
                    return candidate
                return part[max(0, anchor.end() - 180):][:240].strip()
    if (4 <= len(candidate) <= 240 and any(candidate in scope for scope in scopes)
            and not _GENERIC_CLAIM.fullmatch(candidate.strip("？?。"))):
        return candidate
    return None


def stock_move_arguments(clause: str, resolved_question: str, history: list[dict[str, Any]], code: str,
                         today: date, session_id: str, *, local_only: bool = False) -> dict[str, Any]:
    """在已绑定证券内提取所问窗口、可见截止与待核查事项。"""
    from client.services.stock_move_explanation import StockMoveInput, TOOL

    prior = [item["content"] for item in history[-6:]
             if item.get("role") == "user" and isinstance(item.get("content"), str)]
    instruction = (
        f"北京时间今天是 {today}。本项已确认证券 {code}。按原问和紧邻续问填入个股涨跌解读的唯一一次工具参数。"
        "普通某日收盘分析只填 trade_date。‘站在某日收盘看’、‘当时能否看到’属于严格回看，"
        "收盘截止用带 +08:00 的当地 15:00，指定分钟用具体时间。观察日和资料截止按各自分句分别填写。"
        "上周五等带星期的问法只问那一天，上周才表示整个上一自然周。"
        "没限定日期时省略 trade_date，最近几天填 sessions=5，‘只看当天’填 sessions=1 并保留上次的终点日期。"
        "指名起止两个收盘点填 start_date 和 trade_date，别再填 sessions。"
        "用户只要求续看日期时沿用同证券明确提出并仍适用的消息限定，省略无关前问。"
        "只在用户问某份公告、传闻或具体公司事项能否解释走势时，claim 逐字摘录所问事项，保留原文中的公告编号、动作和对象。"
        "问一般涨跌有无消息时省略 claim。一起问停牌和复牌才将 include_resumption 置真。"
        "只用本地由宿主设置。不要填写问句未指定的可见截止或交易日。"
    )
    payload = json.dumps({"本项原话": clause, "本项解析": resolved_question, "最近用户原话": prior}, ensure_ascii=False)
    args = optional_arguments(payload, session_id, TOOL, instruction, "stock_move_arguments", required=True)
    if args is None:
        raise ValueError("请确认要解读的日期或区间。")
    args["symbol"] = code
    args["source_mode"] = "local" if local_only else "auto"
    observation = bind_evidence_cutoff(clause, today, args, previous=prior[-1] if prior else "")
    days = mentioned_dates(observation, today)
    if len(days) == 1 and "start_date" not in args:
        args["trade_date"] = days[0].isoformat()
    if re.search(r"只(?:看|分析|算|比较)(?:当日|当天|该日)", clause):
        args.pop("start_date", None)
        args["sessions"] = 1
    if not days and _LAST_WEEK.search(observation):
        if window := _weekly_window(today):
            args.pop("sessions", None)
            args.update(start_date=window[0].isoformat(), trade_date=window[1].isoformat())

    if claim := _ground_claim(args.get("claim"), clause, prior[-1] if prior else "", code):
        args["claim"] = claim
    else:
        args.pop("claim", None)
    try:
        return StockMoveInput.model_validate(args).model_dump(mode="json", exclude_none=True, exclude_unset=True)
    except ValidationError as error:
        raise ValueError("请确认要解读的日期、区间和资料可见截止。") from error


def intraday_at(clause: str, now: datetime, *, intraday_requested: bool) -> datetime | None:
    """判定明确盘中请求及当日未收盘时的事实查询锚点。"""
    if _STRICT.search(clause) and re.search(r"公告|风险提示|披露|传闻|报道|消息|新闻", clause):
        return None
    if intraday_requested and (moment := requested_clock(clause, now.date())) is not None:
        return moment
    if intraday_requested and (days := mentioned_dates(clause, now.date())) and days[-1] != now.date():
        return datetime.combine(days[-1], time(15), BEIJING)
    if intraday_requested or (time(9, 30) <= now.time() < time(15) and re.search(r"今天|今日", clause)
                               and not _CLOSE.search(clause) and now.date() in get_calendar().verified_days().days):
        return now
    return None


def intraday_arguments(code: str, moment: datetime, now: datetime, *, local_only: bool,
                       historical_cutoff: bool = False) -> dict[str, Any]:
    """从市场指标工具读取快照或已结束分钟线，不生成盘中归因。"""
    target = {"type": "stock", "code": code}
    group: dict[str, Any]
    if moment == now:
        group = {"target": target, "period": "snapshot", "time": {"mode": "latest"},
                 "metrics": [{"name": key} for key in ("last_price", "change_pct", "amount")]}
    else:
        group = {"target": target, "period": "5m", "time": {"mode": "at", "at": moment.isoformat()},
                 "metrics": [{"name": "close"}, {"name": "vwap"}]}
    if historical_cutoff:
        group["known_at"] = moment.isoformat()
    return {"requests": [group], **({"local_only": True} if local_only else {})}


def _numeric(value: Any) -> TypeGuard[int | float]:
    return type(value) in (float, int) and isfinite(value)


def _amount(value: float) -> str:
    if value >= 100_000_000:
        return f"{value / 100_000_000:.4f} 亿元"
    if value >= 10_000:
        return f"{value / 10_000:.2f} 万元"
    return f"{value:,.2f} 元"


def _stamp(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return external_text(value) if value else ""
    if len(str(value)) == 10:
        return str(value)
    return (parsed.astimezone(BEIJING) if parsed.tzinfo else parsed).strftime("%Y-%m-%d %H:%M:%S")


def _source(value: Any) -> str:
    if isinstance(value, dict):
        value = "、".join(str(value[key]) for key in ("source", "upstream") if value.get(key))
    if not value:
        return ""
    return _SOURCE_LABELS.get(str(value), external_text(value))


def intraday_text(raw: dict[str, Any], moment: datetime) -> str:
    """只列已核实的盘中事实，明确原本所问时段有无覆盖。"""
    details = [f"**{_stamp(moment.isoformat())}（北京时间）盘中事实**"]
    facts, gaps, sources = [], [], []
    for metric in raw.get("results") or []:
        name = metric.get("metric")
        points = metric.get("points") or []
        point = points[-1] if points else {}
        value = point.get("value")
        observed = point.get("as_of")
        if not (_numeric(value) and observed):
            if metric.get("reason"):
                gaps.append(external_text(metric["reason"]))
            continue
        if _stamp(observed)[:10] != moment.date().isoformat():
            gaps.append(f"可核实报价来自 {_stamp(observed)}，所问日期没有对应盘中事实。")
            continue
        if name in {"close", "last_price"}:
            facts.append(f"{_stamp(observed)} 成交参考价 {value:.4g} 元")
        if name == "change_pct":
            facts.append(f"同期涨跌 {value:+.2f}%")
        if name == "vwap":
            facts.append(f"截至 {_stamp(observed)} 的累计成交均价 {value:.4f} 元")
        total = point.get("amount") if name == "vwap" else value if name == "amount" else None
        if _numeric(total):
            facts.append(f"累计成交额 {_amount(total)}")
        if source := _source(metric.get("evidence")):
            sources.append(source)
    if facts:
        details.append("，".join(dict.fromkeys(facts)) + "。")
    else:
        details.append("本次缺少所问时段可核对的盘中量价资料。")
    if sources:
        details.append("数据来源为" + "、".join(dict.fromkeys(sources)) + "。")
    if gaps:
        details.extend(dict.fromkeys(gaps))
    details.append("完整判断还需要同一时段的大盘、同行和公开消息证据。")
    return "\n\n".join(details)


def _link(value: Any, label: str = "查看原文") -> str:
    if not isinstance(value, str) or re.search(r"[\x00-\x20<>\\]", value):
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    return f"[{label}](<{value}>)" if parsed.scheme in {"https", "http"} and parsed.hostname and parsed.username is None else ""


def _event_text(event: dict[str, Any]) -> str:
    title = external_text(event.get("title") or "原始资料")
    kind = {"official": "公告", "news": "报道"}.get(str(event.get("kind") or ""), "资料")
    shown_time = _stamp(event.get("published_at") or event.get("public_by"))
    source = _source(event.get("source"))
    timing = {"before": "截至首个观察交易日开盘已公开", "within": "观察窗口内公开", "later": "观察结束后公开",
              "uncertain": "公开先后待核对"}.get(str(event.get("timing") or ""))
    if event.get("kind") == "official" and event.get("verified_body") is False:
        kind = "公告索引"
    meta = " · ".join(value for value in (kind, shown_time, source, timing) if value)
    summary = external_text(event["summary"]) if event.get("summary") else ""
    suffix = " ".join(value for value in (summary, _link(event.get("url"))) if value)
    return f"- {title}（{meta}）" + (f"。{suffix}" if suffix else "。")


def _market_text(market: dict[str, Any]) -> list[str]:
    stock, index, peers = (market.get(key) or {} for key in ("stock", "benchmark", "peers"))
    assessment = market.get("assessment") or {}
    code = str(assessment.get("code") or "")
    note = {"broad_follow": "个股走势大体跟随大盘。", "industry_follow": "这次走势主要体现板块共同走势。",
            "mixed": "大盘、行业与个股的方向或强弱有所分化。"}.get(code)
    relative = assessment.get("stock_vs_peers_pp")
    if code == "stock_divergence" and _numeric(relative):
        note = f"个股明显{'强于' if relative >= 0 else '弱于'}同行。"
    lines = [note] if note else []
    brief = []
    if _numeric(stock.get("close")):
        brief.append(f"个股收盘价 {stock['close']:g} 元")
    if _numeric(stock.get("return_pct")):
        brief.append(f"个股涨跌 {stock['return_pct']:+.2f}%")
    if _numeric(stock.get("amount_cny")):
        brief.append(f"成交额 {_amount(stock['amount_cny'])}")
    if _numeric(index.get("return_pct")):
        brief.append(f"沪深 300 {index['return_pct']:+.2f}%")
    peer_note = external_text(peers.get("industry") or "所属行业") + "同行"
    if peers.get("valid") is not None and peers.get("total") is not None:
        peer_note += f"（{peers['valid']}/{peers['total']} 只有效）"
    if _numeric(peers.get("return_pct")):
        brief.append(f"{peer_note}平均 {peers['return_pct']:+.2f}%")
    elif peers.get("valid") is not None:
        brief.append(peer_note)
    if brief:
        lines.append("，".join(brief) + "。")
    relative_parts = []
    for gap, subject, baseline in ((relative, "个股", "同行"), (assessment.get("industry_vs_market_pp"), "同行", "沪深 300")):
        if _numeric(gap):
            relative_parts.append(f"{subject}{'跑赢' if gap >= 0 else '跑输'}{baseline} {abs(gap):.2f} 个百分点")
    if relative_parts:
        lines.append("，".join(relative_parts) + "。")
    breadth = market.get("breadth") or {}
    if breadth.get("representative"):
        counts = [f"{breadth[key]:.1f}% {label}" for key, label in (("up_pct", "上涨"), ("down_pct", "下跌"))
                  if _numeric(breadth.get(key))]
        if counts:
            hint = "全市场有效样本中"
            if breadth.get("valid") is not None and breadth.get("total") is not None:
                hint = f"全市场 {breadth['valid']}/{breadth['total']} 只有效样本中"
            regime = breadth.get("label")
            lines.append(hint + "，".join(counts) + (f"，市场{regime}。" if regime in {"普涨", "普跌"} else "。"))
    sources = [f"{label} {_source(row['source'])}" for label, row in (("个股", stock), ("指数", index), ("同行", peers))
               if row.get("source")]
    if peers.get("version"):
        sources.append(f"行业归档 {peers['version']}")
    if sources:
        lines.append("行情依据 " + " · ".join(sources) + "。")
    return lines


def stock_move_text(result: dict[str, Any], *, requested_claim: str | None = None) -> str:
    """以真实回执组织行情比较、可能的公司线索、后续消息及缺口。"""
    name = external_text(result.get("name") or result.get("symbol") or "所问股票")
    symbol = external_text(result.get("symbol") or "")
    first, last = result.get("start_date"), result.get("trade_date")
    cutoff = _stamp(result["known_at"]) if result.get("known_at") else ""
    end = f"{last} 收盘" if last else ""
    if cutoff[:10] == last and len(cutoff) >= 16 and cutoff[11:16] < "15:00":
        end = cutoff[:16]
    span = f"{first} 收盘至 {end}" if first and end and first != last else end
    parts = [f"**{name}{f'（{symbol}）' if symbol and symbol != name else ''}**" + (f" · {span}" if span else "")]
    if result.get("requested_date") and result.get("requested_date") != last:
        shown = f"，本次回读 {last}" if last else ""
        parts.append(f"所问日期 {result['requested_date']}{shown}。")
    if cutoff:
        parts.append(f"资料可见截止为 {cutoff}（北京时间）。")
    if result.get("suspended_on"):
        schedule = f"，{result['resumed_on']} 复牌" if result.get("resumed_on") else ""
        parts.append(f"{result['suspended_on']} 停牌无成交{schedule}。")
    parts.extend(_market_text(result.get("market") or {}))

    evidence = result.get("evidence") or {}
    claim = evidence.get("claim_result") or {}
    if result.get("known_at") and claim.get("state") == "after_close":
        claim = {}
    if claim.get("state") == "unverified_at_cutoff" and (notice := _NOTICE_NUMBER.search(requested_claim or "")):
        parts.append(f"截至所问时点，未核到 {notice[1]}-{notice[2]} 号公告的已公开原文，缺少据此解释当时走势的依据。")
    elif claim.get("summary"):
        origin = _link(claim.get("evidence_url"), "核对原文")
        parts.append(external_text(claim["summary"]) + (" " + origin if origin else ""))
    events = [item for item in (evidence.get("events") or []) if item.get("timing") != "later"]
    if events:
        parts.append("**公开事实与可能相关线索**\n\n" + "\n".join(_event_text(item) for item in events))
    if not result.get("known_at") and (later := evidence.get("after_close")):
        parts.append("**收盘后信息与后续披露**\n\n" + "\n".join(_event_text(item) for item in later))
    if not events and not claim.get("summary"):
        parts.append("当前能核对的公开资料不足以确定具体动因。")
    elif events:
        parts.append("公告可确认其披露的事项，消息与行情的关联仍需结合时间和同窗表现判断。")

    gaps = [*(result.get("gaps") or []), *((result.get("market") or {}).get("gaps") or [])]
    if not gaps and result.get("reason"):
        gaps = [result["reason"]]
    if gaps:
        parts.append("**证据缺口**\n\n" + "\n".join(f"- {external_text(gap)}" for gap in dict.fromkeys(gaps)))
    return "\n\n".join(parts)
