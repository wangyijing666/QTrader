"""把模型选定的可复算行情读数交付给读者，区分时点、计量单位和材料能证明的范围。"""
from __future__ import annotations

import re
from datetime import date, datetime
from math import isfinite
from typing import TYPE_CHECKING, Any

from client.services.chat_fact_summary import external_text, fact_summary, quote_columns, quote_table, sector_snapshot_reading, wants_table
from client.services.market_review import INDEX_CODES
from client.services.report_dates import BEIJING, POSTCLOSE_START, closed_trade_window

if TYPE_CHECKING:
    from client.services.chat_analysis import AnalysisPlan


def _number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def market_week_readout(codes: list[str], window: tuple[date, ...],
                        evidence: list[dict[str, Any]]) -> tuple[str, str, dict[str, str]]:
    """按交易日对齐指数收盘，把区间涨跌和已核实的逐日方向放在首屏。"""
    names = dict(INDEX_CODES)
    days = [day.isoformat() for day in window]
    prices: dict[str, dict[str, float]] = {code: {} for code in codes}
    sources = []
    for item in evidence:
        facts, code = item["facts"], item["subject"]
        if code not in prices or item["kind"] != "kline" or facts.get("period") != "1d":
            continue
        bars = facts["last_bars"]
        if any(left["date"] >= right["date"] for left, right in zip(bars, bars[1:])):
            continue
        partial = set(facts.get("partial_dates") or ())
        prices[code] = {row["date"]: row["close"] for row in bars if row["date"] in days
                        and row["date"] not in partial and _number(row.get("close")) and row["close"] > 0}
        if prices[code]:
            source = item["source"]
            sources.append({"mysql/tdx": "本地通达信日线归档", "mysql": "本地行情库"}.get(source, external_text(source)))

    changes = {code: round((closes[days[-1]] / closes[days[0]] - 1) * 100, 2)
               for code, closes in prices.items() if days[0] in closes and days[-1] in closes}
    paths = [closes for closes in prices.values() if len(closes) == len(days)]
    if not any(prices.values()):
        gap = f"{days[0]} 至 {days[-1]} 未取得主要指数的收盘日线，无法核对这段走势。"
        return "no_data", gap, {"gap": gap}

    excerpts = {}
    if changes:
        moves = "、".join(f"{names[code]} {pct:+.2f}%" if pct else f"{names[code]} 持平" for code, pct in changes.items())
        breadth = "主要指数表现分化。" if len(changes) == len(codes) and min(changes.values()) < 0 < max(changes.values()) else ""
        lead = f"{days[0]} 至 {days[-1]}，{breadth}按首末收盘计，{moves}。"
        if paths:
            daily = []
            for before, after in zip(days, days[1:]):
                up = sum(closes[after] > closes[before] for closes in paths)
                down = sum(closes[after] < closes[before] for closes in paths)
                flat = len(paths) - up - down
                direction = "同涨" if up == len(paths) else "同跌" if down == len(paths) else f"{up} 涨 {down} 跌"
                if flat:
                    direction += f" {flat} 平"
                daily.append(f"{after[5:]} {direction}")
            scope = "四个指数" if len(paths) == len(codes) else f"{len(paths)} 个日线完整的指数"
            lead += f"{scope}在 {'、'.join(daily)}。"
        excerpts["lead"] = lead
    if len(paths) < len(codes):
        gaps = []
        for code, closes in prices.items():
            if not closes:
                gaps.append(f"{names[code]}未取得区间日线")
            elif absent := [day[5:] for day in days if day not in closes]:
                gaps.append(f"{names[code]}缺 {'、'.join(absent)} 的已收盘日线")
        excerpts["gap"] = "，".join(gaps) + "。"
        if not changes:
            excerpts["gap"] += "暂时无法核对区间涨跌。"

    table = ["| 交易日 | " + " | ".join(f"{names[code]}（点）" for code in codes) + " |",
             "| --- |" + " ---: |" * len(codes)]
    for day in days:
        table.append(f"| {day} | " + " | ".join(f"{prices[code][day]:.2f}" if day in prices[code] else "未取得"
                                                 for code in codes) + " |")
    note = f"逐日收盘取自{'、'.join(dict.fromkeys(sources))}。"
    status = "completed" if len(paths) == len(codes) else "partial" if changes else "no_data"
    return status, "\n\n".join([*excerpts.values(), "\n".join(table), note]), excerpts


def daily_price_readout(item: dict[str, Any], view: str, count: int | None = None) -> str:
    """按同一标的的相邻收盘算当天涨幅，区间首尾仅用于计算区间变化。"""
    f = item["facts"]
    bars = f["last_bars"]
    last = bars[-1]
    name = dict(INDEX_CODES).get(item["subject"], item["subject"])
    unit = "点" if item["subject"] in dict(INDEX_CODES) else "元"
    end, close = last["date"], last["close"]
    lead = f"{name}在 {end} 收于 {close:.15g} {unit}"
    if len(bars) > 1:
        prev = bars[-2]["close"]
        lead += f"，较上一个收盘 {prev:.15g} {unit}变动 {(close / prev - 1) * 100:+.2f}%"
    lead += "。"
    if view == "close_position":
        high, low = last.get("high"), last.get("low")
        if _number(high):
            lead += (f"当天最高 {high:.15g} {unit}，收盘正好在最高价。" if high == close
                     else f"当天最高 {high:.15g} {unit}，收盘比最高低 {high-close:.2f} {unit}。")
        if _number(low):
            lead += f"当天最低 {low:.15g} {unit}。"
        return lead + "\n\n日线只记录开盘、最高、最低和收盘。高低点出现的先后、是否曾回落再回升，需要分时或逐笔行情。"
    if view == "daily_changes":
        wanted = min(count or len(bars), len(bars))
        first = len(bars) - wanted
        cells = []
        directions = []
        for i in range(first, len(bars)):
            cell = "缺前一收盘"
            if i:
                change = bars[i]["close"] / bars[i-1]["close"] - 1
                cell = f"{change:+.2%}"
                directions.append((bars[i]["date"], change))
            cells.append(f"| {bars[i]['date']} | {bars[i]['close']:.15g} | {cell} |")
        lower = [day for day, change in directions if change < 0]
        if lower:
            lead = f"这段时间有收低的交易日，{'、'.join(lower)}的收盘低于前一交易日。"
        elif len(directions) == wanted:
            lead = f"这一段有 {sum(change > 0 for _, change in directions)} 天收高、{sum(change == 0 for _, change in directions)} 天持平。"
        if count and len(bars) < count:
            lead += f" 所问 {count} 天里，本次只有 {len(bars)} 个收盘可列。"
        return lead + f"\n\n| 交易日 | 收盘（{unit}） | 较前一交易日 |\n| --- | ---: | ---: |\n" + "\n".join(cells)
    if f["bars"] > 1:
        lead += (f"\n\n从 {f['start']} 的 {f['first_close']:.15g} {unit}到 {end} 的 {close:.15g} {unit}，"
                 f"整个区间{'上涨' if f['close_change_pct'] > 0 else '下跌' if f['close_change_pct'] < 0 else '变动'} "
                 f"{abs(f['close_change_pct']):.2f}%。")
        if len(bars) > 3:
            trough = min(bars, key=lambda row: row["close"])
            if trough["date"] not in {bars[0]["date"], end} and trough["close"] < close:
                lead += f"最近这段收盘里，{trough['date']} 一度收在 {trough['close']:.15g} {unit}，其后收盘回升。"
    return lead


def sector_readout(item: dict[str, Any], view: str) -> tuple[str, str]:
    """用具名板块自身的价格和经核对的样本解释涨跌、分布和参与度。"""
    facts = item["facts"]
    status, text = sector_snapshot_reading(item)
    if status != "completed":
        return status, text
    if view == "breadth_change":
        up = facts.get("up_count")
        total = facts.get("dated_member_count", facts.get("member_count"))
        lead = "把本次上涨家数占比和上一次同一批股票、同一收盘口径的记录比较，占比提高说明上涨面扩大。过半则要和本次有行情的成分股总数的一半比较，两项可以同时得出不同结果。"
        if type(up) is int and type(total) is int and total > up + 1:
            lead += f"举例说，若下次同样 {total} 家中有 {up+1} 家上涨，就比本次的 {up} 家多一家；这是举例。"
        return status, lead + "\n\n" + text
    if view == "breadth":
        return status, (text + "\n\n涨跌家数按每只股票算一票，看有多少股票参与；指数收益比较指数与前一收盘的点位，"
                "同样的家数分布可以对应不同的指数涨跌。要查哪只股票贡献最大，还需要指数编制权重和成分涨跌。")
    spread = facts.get("extreme_spread_pct_points")
    if _number(spread):
        rows = [r for group in ("top_gainers", "top_losers") for r in facts.get(group, []) if _number(r.get("change_pct"))]
        high = max(rows, key=lambda r: r["change_pct"])
        low = min(rows, key=lambda r: r["change_pct"])
        text += (f"\n\n样本两端分别是{external_text(high.get('name') or high.get('code') or '涨幅居前者')} "
                 f"{high['change_pct']:+g}% 和{external_text(low.get('name') or low.get('code') or '跌幅居前者')} "
                 f"{low['change_pct']:+g}%，相差 {spread:g} 个百分点。")
    return status, text


def index_readout(item: dict[str, Any], codes: list[str], view: str) -> tuple[str, str]:
    """指定指数逐一展示同日点数或按前收计算的高低振幅。"""
    by_code = {row["code"]: row for row in item["facts"].get("indices") or [] if row.get("code")}
    names = dict(INDEX_CODES)
    values: list[tuple[str, float]] = []
    lines = []
    for code in codes:
        row = by_code.get(code, {})
        name = names.get(code, code)
        if not all(_number(row.get(k)) for k in ("change", "last_price", "change_pct")):
            lines.append(f"{name}在这份快照中没有完整点位和变动。")
            continue
        if view == "index_range":
            prev = row["last_price"] - row["change"]
            if not all(_number(row.get(k)) for k in ("high", "low")) or prev <= 0:
                lines.append(f"{name}缺少可核实的高低点或前收。")
                continue
            pct = (row["high"] - row["low"]) / prev * 100
            lines.append(f"{name}最高 {row['high']:g} 点、最低 {row['low']:g} 点，以前收 {prev:.3f} 点为基准，日振幅 {pct:.2f}%。")
        else:
            pct = row["change_pct"]
            lines.append(f"{name}收在 {row['last_price']:.3f} 点，较前收变动 {row['change']:+g} 点，涨跌幅 {pct:+.2f}%。")
        values.append((name, pct))
    head = f"{item['as_of'][:10]} 的行情中，"
    if len(values) == 2 and view == "index_range":
        large = max(values, key=lambda t: t[1])
        head += f"{large[0]}的日内振幅较大。" if values[0][1] != values[1][1] else "两个指数的日内振幅相同。"
        lines.append("日振幅用最高与最低的差除以前收，衡量当天波动的跨度。解释为何波动不同，还需要成分贡献、资金或事件等独立资料。")
    elif len(values) == 2:
        head += f"两者涨跌幅相差 {abs(values[0][1]-values[1][1]):.2f} 个百分点。"
        lines.append("点数是各自指数的绝对变化。两者点位基数不同，用涨跌幅比较相对变化才有同一尺度。")
    else:
        head += "各项按同一日的行情核对。"
    return ("completed" if len(values) == len(codes) else "partial", head + "\n\n" + "\n\n".join(lines))


def headline_readout(evidence: list[dict[str, Any]], target: str) -> tuple[str, str] | None:
    """只将标题所报的变动与同日行情核对，保留具体发布时间。"""
    series = next((e for e in evidence if e["kind"] == "kline" and len(e["facts"].get("last_bars", [])) >= 2), None)
    if not series:
        return None
    bars = series["facts"]["last_bars"]
    day = target or bars[-1]["date"]
    if day != bars[-1]["date"]:
        return None
    pct = (bars[-1]["close"] / bars[-2]["close"] - 1) * 100
    lead = f"{day} 收盘 {bars[-1]['close']:.15g} 元，较前收 {bars[-2]['close']:.15g} 元变动 {pct:+.2f}%。"
    stories = [r for e in evidence if e["kind"] == "news" and e["subject"] == series["subject"]
               for r in e["facts"]["items"] if str(r.get("publish_time", ""))[:10] == day]
    for story in stories:
        for word, number in re.findall(r"(上涨|下跌|收涨|收跌|涨|跌)\s*(\d+(?:\.\d+)?)%", str(story.get("title") or "")):
            stated = float(number) * (-1 if "跌" in word else 1)
            if abs(stated - pct) <= 0.0051:
                return "completed", (f"{story['publish_time']} 的报道《{external_text(story['title'])}》与当天收盘数字相符。"
                                     f"{lead}\n\n标题描述了已经发生的价格变化。要判断上涨或下跌的原因，还需独立核对事件发生时间及其影响。")
    return "partial", lead + ("\n\n本次取得的同日标题没有直接报出这一涨跌幅。" if stories else "\n\n本次没有取得当天可核对的报道标题。") + "单靠价格或标题都不能证明原因。"


def _dated_price_table(evidence: list[dict[str, Any]], codes: list[str], day: str, question: str,
                       *, high_time: bool, historical_close: bool = False) -> tuple[str, str]:
    """按证券及日期核对每个字段，区分记录时刻和分时里观测到日高的时刻。"""
    rows = []
    incomplete = False
    close_minutes = []
    daily_bases = set()
    previous_day = None
    calendar_issue = ""
    used_previous_day = False
    requested = set(quote_columns(question)) | {"as_of"}
    if historical_close and "last_close" in requested:
        end = date.fromisoformat(day)
        try:
            window = closed_trade_window(end, 2, now=datetime.combine(end, POSTCLOSE_START, BEIJING))
        except ValueError as exc:
            calendar_issue = str(exc)
        else:
            if len(window) == 2 and window[-1] == end:
                previous_day = window[0].isoformat()
    for code in codes:
        matching = {e["kind"]: e for e in evidence if e["subject"] == code and e["as_of"][:10] == day}
        quote = matching.get("quote") or {}
        data = dict(quote.get("facts") or {})
        if quote:
            data["as_of"] = quote["as_of"]
        daily = (matching.get("kline") or {}).get("facts") or {}
        bars = daily.get("last_bars") or []
        if daily.get("period") == "1d" and bars and bars[-1]["date"] == day:
            bar = bars[-1]
            for column, field in (("last_price", "close"), ("high", "high"), ("low", "low"), ("open", "open")):
                if _number(bar.get(field)) and not _number(data.get(column)):
                    data[column] = bar[field]
                    if historical_close and daily.get("price_basis"):
                        daily_bases.add(str(daily["price_basis"]))
        minute = (matching.get("intraday") or {}).get("facts") or {}
        if historical_close and not _number(data.get("last_close")) and _number(minute.get("pre_close")):
            data["last_close"] = minute["pre_close"]
        if (not _number(data.get("last_close")) and previous_day and daily.get("period") == "1d"
                and bars and bars[-1]["date"] == day and daily.get("price_basis")):
            previous = next((bar for bar in bars if bar["date"] == previous_day), None)
            if previous and _number(previous.get("close")) and previous["close"] > 0:
                data["last_close"] = previous["close"]
                daily_bases.add(str(daily["price_basis"]))
                used_previous_day = True
        if historical_close and not quote and str(minute.get("last_minute", "")).replace(":", "") == "1500" and _number(minute.get("close")):
            close_minutes.append(code)
        if high_time and _number(data.get("high")) and minute.get("high") == data["high"]:
            data["high_time"] = minute.get("high_time")
        incomplete |= any(data.get(key) is None for key in requested) or (high_time and not data.get("high_time"))
        rows.append({"code": code, "data": data, "status": "completed"})
    table = quote_table(rows, question, high_time=high_time)
    if daily_bases:
        basis = "、".join({"front": "前复权", "back": "后复权", "none": "不复权"}.get(x, x) for x in sorted(daily_bases))
        table += f"\n\n取自日线的价格采用{basis}口径。"
    if used_previous_day:
        table += f" 昨收缺少独立报价时取前一交易日（{previous_day}）同口径的日线收盘。"
    if calendar_issue and incomplete:
        table += f"\n\n无法核对前一交易日：{calendar_issue}。"
    if close_minutes:
        table += f"\n\n{'、'.join(close_minutes)} 的分时记录到 15:00，精确到分钟。报价的原始时刻未取得。"
    if high_time:
        table += "\n\n数据时间是报价的记录时刻。要确定日内高点出现的时刻，需要同日分时或逐笔记录与最高价相符。"
    if incomplete or re.search(r"其他日期|别的日期|替代|顶替", question):
        table += f"\n\n这张表核对 {day} 的记录。其他交易日的价格不能填入当天的空格。"
    return "partial" if incomplete else "completed", table


def _board_coverage(boards: list[dict[str, Any]]) -> str:
    """分别展示板块统计分母和实际返回的榜单行数。"""
    lines = []
    for board in boards:
        f = board["facts"]
        name = external_text(f.get("name") or board["subject"])
        observed, total = f.get("dated_member_count"), f.get("member_count")
        _, prices = sector_snapshot_reading(board)
        lines.append(prices)
        if type(observed) is int and type(total) is int and 0 < observed <= total:
            coverage = (f"其中的涨跌分布可代表有行情的全部 {total} 家。" if observed == total
                        else "这些样本不足以判断全板块有多少家上涨。")
            lines.append(f"{name}同日成分报价覆盖 {observed}/{total} 家。{coverage}")
        counts = [(label, len(f[key])) for key, label in (("top_gainers", "涨幅榜"), ("top_losers", "跌幅榜"))
                  if isinstance(f.get(key), list) and f[key]]
        if counts:
            lines.append("本次列出的" + "、".join(f"{label}有 {count} 条" for label, count in counts) + "。")
    lines.append("两个板块当天的指数涨跌幅可以对照。比较上涨占比要先看各自的覆盖范围；判断哪一边持续走强，还需要同一段交易日内各自口径一致的连续收盘。")
    return "\n\n".join(lines)


def sector_snapshot_calculations(evidence: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """复算同日板块涨跌、全成分占比和可比较的极值。"""
    grouped: dict[str, dict[str, Any]] = {}
    for item in evidence:
        if item["kind"] != "sector" or not (day := str(item.get("as_of") or "")[:10]):
            continue
        f = item["facts"]
        change = f.get("change_pct")
        result: dict[str, Any] = {"板块名称": item["subject"], "证据": item["id"]}
        if _number(change):
            result.update({"涨跌幅%": change, "绝对涨跌幅%": abs(change)})
        observed, total = f.get("dated_member_count"), f.get("member_count")
        if f.get("member_quote_date") == day and type(observed) is int and type(total) is int and 0 <= observed <= total:
            result.update(有效样本=observed, 总成分=total)
            counts = [f.get(key) for key in ("up_count", "down_count", "flat_count")]
            if observed == total > 0 and all(type(n) is int and n >= 0 for n in counts) and sum(counts) == total:
                result.update({"上涨占比%": round(counts[0] / total * 100, 6), "下跌占比%": round(counts[1] / total * 100, 6)})
        grouped.setdefault(day, {"板块": []})["板块"].append(result)
    metrics = (("涨跌幅%", "涨跌幅最高", max), ("绝对涨跌幅%", "绝对涨跌幅最大", max),
               ("上涨占比%", "上涨占比最高", max), ("下跌占比%", "下跌占比最低", min))
    for group in grouped.values():
        boards = group["板块"]
        if len({row["板块名称"] for row in boards}) != len(boards) or len(boards) < 2:
            continue
        for field, label, select in metrics:
            if all(field in board for board in boards):
                value = select(board[field] for board in boards)
                group[label] = [board["板块名称"] for board in boards if board[field] == value]
    return grouped


def measured_answer(plan: AnalysisPlan, evidence: list[dict[str, Any]], question: str, *, count: int | None,
                    codes: list[str], gaps: list[str], guidance: bool = False, historical_close: bool = False) -> tuple[str, str] | None:
    """模型选择具有明确口径的交付后，只使用当前子项实际取得的同对象资料。"""
    view = plan.measurement
    if plan.holdings or plan.specialist or plan.rank_by or plan.include_macd:
        return None
    boards = [e for e in evidence if e["kind"] == "sector"]
    other_material = {e["kind"] for e in evidence} - {"sector", "market", "kline"}
    if not guidance and len(boards) == 1 and plan.read_kinds == {"sector"} and re.search(r"逐日|缺哪天|每个交易日|列出.{0,24}收盘", question):
        board = boards[0]
        facts = board["facts"]
        dates = facts.get("requested_closes") or []
        if dates:
            table = ["| 交易日 | 日线收盘（点） |", "| --- | ---: |"]
            for row in dates:
                value = row.get("close")
                table.append(f"| {row['date']} | " + (f"{value:.15g} |" if _number(value) else "未取得 |"))
            absent = sum(not _number(row.get("close")) for row in dates)
            answer = f"{external_text(board['subject'])}所问 {len(dates)} 个交易日中，{len(dates)-absent} 天取得了日线收盘。"
            if absent and _number(facts.get("close")) and "收盘后快照" in str(facts.get("price_basis", "")):
                answer += f" 另有 {board['as_of'][:10]} 收盘后快照 {facts['close']:.15g} 点。"
            return "partial" if absent else "completed", answer + "\n\n" + "\n".join(table)
    if ((plan.trend_continuation or guidance) and len(boards) == 1 and not other_material and not plan.stocks
            and not re.search(r"大盘|基准|沪深|跑赢|跑输|比较|对比|相对|新闻|公告|资金|原因|成交额|个股|领涨|列出|逐日", question)
            and not boards[0]["facts"].get("close_window") and _number(boards[0]["facts"].get("close"))
            and "收盘后快照" in str(boards[0]["facts"].get("price_basis", ""))):
        board = boards[0]
        status, observation = sector_snapshot_reading(board)
        if status == "completed":
            lead = f"仅凭 {board['as_of'][:10]} 这一个收盘，无法判断{external_text(board['subject'])}接下来几天会涨还是跌。"
            note = "要判断有没有持续上涨或下跌，需要多个交易日同口径的收盘；要看上涨面是否扩大，可以比较同一批股票前后两天的上涨占比。"
            if guidance:
                lead += "当天的涨跌也不足以决定是否追涨或调整仓位。"
            return "partial", f"{lead}\n\n{observation}\n\n{note}"
    if guidance:
        return None
    quotes = [e for e in evidence if e["kind"] == "quote"]
    daily = [e for e in evidence if e["kind"] == "kline" and e["facts"].get("period") == "1d" and e["facts"].get("last_bars")]
    if (len(boards) >= 2 and plan.read_kinds == {"sector"} and re.search(r"成分.{0,12}覆盖|覆盖.{0,12}成分", question)
            and not re.search(r"资金|新闻|估值|驱动|买卖|策略", question)
            and all(not b["facts"].get("close_window") for b in boards)
            and {r.focus for r in plan.reads if r.kind == "sector"} <= {b["subject"] for b in boards}):
        partial = any(b["facts"].get("member_count") != b["facts"].get("dated_member_count") for b in boards)
        return "partial" if partial else "completed", _board_coverage(boards)
    if (len(codes) > 1 and plan.date and not plan.start_date and plan.read_kinds <= {"quote", "kline", "intraday"}
            and wants_table(question) and {"last_close", "high"} <= quote_columns(question).keys()
            and not re.search(r"逐日|每天|每个交易日|连续|各日|每一天|最近.{0,5}天", question)):
        high_time = bool(re.search(r"高点.{0,8}(?:时点|时间|几点)|最高.{0,8}(?:时点|时间|几点)", question)
                         and not re.search(r"报价时点|快照时[间点]", question)) or bool(re.search(r"高点(?:出现|发生)", question))
        return _dated_price_table(evidence, codes, plan.date, question, high_time=high_time, historical_close=historical_close)
    # 问价格和当日高点的关系时，报价和同日日线可以互证同一个数值。
    asks_position = bool(re.search(r"碰到.{0,5}高点|收在.{0,8}(?:最高|高位)|最新价.{0,12}(?:最高|高点)|冲高回落", question))
    if not view and asks_position and not re.search(r"融资|买卖盘|资金流|公告|新闻", question):
        if quotes and plan.read_kinds <= {"quote", "kline"}:
            view = "quote_position"
        elif daily and plan.read_kinds <= {"kline", "intraday"}:
            view = "close_position"
    if quotes and plan.read_kinds == {"quote"} and wants_table(question) and len(quotes) == len(set(codes)):
        rows = [{"code": q["subject"], "data": {**q["facts"], "as_of": q["as_of"]}, "status": "completed"} for q in quotes]
        return "completed", quote_table(rows, question)
    if (view in {"quote_position", "close_position"} and len(quotes) == 1 and plan.read_kinds <= {"quote", "kline"}
            and all(e["subject"] == quotes[0]["subject"] and e["as_of"][:10] == quotes[0]["as_of"][:10] for e in daily)):
        row = quotes[0]
        facts = row["facts"]
        text = fact_summary("quote", {**facts, "as_of": row["as_of"]}, row["subject"], question="最高价")
        if _number(facts.get("high")) and _number(facts.get("last_price")):
            text += "最新价正好等于当日最高。" if facts["high"] == facts["last_price"] else "这笔价格低于当日最高。"
        if daily:
            bar = daily[0]["facts"]["last_bars"][-1]
            if _number(bar.get("high")) and bar["close"] == bar["high"]:
                text += f" 同日的日线也记录收于最高 {bar['close']:.15g} 元。"
        if re.search(r"只(?:给出|有|给).{0,35}(?:带时间戳的价格|价格和时[间点])", question):
            text = "只给一个价格和时间，无法定位当天的高低。以下判断还用到了同一笔报价中的最高价。\n\n" + text
        return "completed", text + "\n\n这能确认价格所处的位置。要还原尾段买卖力量、判断此后几天的方向，还需要相应的成交明细或后续行情。"
    if view in {"daily_changes", "daily_close"} and len(daily) == 1 and re.search(r"收低|回落|跌的那天", question):
        bars = daily[0]["facts"]["last_bars"]
        window = min(max(len(bars)-1, 0), count or max(len(bars)-1, 0))
        falling = [(a,b) for a,b in zip(bars[-(window+1):], bars[-window:]) if b["close"] < a["close"]] if window else []
        if falling and not re.search(r"逐日|逐天|表格|全部|每天.*价格", question):
            unit = "点" if daily[0]["subject"] in dict(INDEX_CODES) else "元"
            pieces = [f"{b['date']} 收 {b['close']:.15g} {unit}，比 {a['date']} 的 {a['close']:.15g} {unit}低 "
                      f"{a['close']-b['close']:.2f} {unit}（{(b['close']/a['close']-1)*100:.2f}%）。" for a,b in falling]
            return "partial" if count and window < count else "completed", "有。"+" ".join(pieces)
    headline_comparison = ("news" in plan.read_kinds and "标题" in question and re.search(r"原因|因果|归因|推动|导致", question))
    if (view == "headline_price" or headline_comparison) and plan.read_kinds <= {"kline", "quote", "news"}:
        return headline_readout(evidence, plan.date or "")
    if view in {"index_change", "index_range"} and plan.read_kinds == {"market"}:
        market = next((r for r in evidence if r["kind"] == "market"), None)
        if market and codes:
            return index_readout(market, codes, view)
    if view in {"sector_day", "breadth", "breadth_change"} and plan.read_kinds <= {"sector", "market"} and not ({"market"} & plan.read_kinds and re.search(r"全市场|整个市场|大盘|宽基", question)):
        if boards:
            results = [sector_readout(b, view) for b in boards]
            parts = [text for _, text in results]
            required = {r.focus for r in plan.reads if r.kind == "sector" and r.required}
            missing = required - {b["subject"] for b in boards}
            if missing:
                parts.append(f"{'、'.join(sorted(missing))}缺少同日行情，这次无法同时对照两边。")
            if (plan.trend_continuation or len(boards) > 1
                    or ("快照" in question and re.search(r"多日|数日|连续|延续|此后|随后", question))):
                parts.append("这些数字只描述当天的表现。确认哪一边持续走强，需要两边连续、同口径的收盘记录。"
                             if len(boards) > 1 else "判断此前数日是否持续走强，需要这段时间内同口径的连续收盘；单日的涨跌幅和家数不能确定随后几天的方向。")
            return "partial" if missing or any(status != "completed" for status, _ in results) else "completed", "\n\n".join(parts)
    if view in {"daily_close", "daily_changes", "close_position"} and plan.read_kinds <= {"kline", "intraday", "quote"}:
        rows = daily
        if len(rows) == 1 and (not codes or set(codes) == {rows[0]["subject"]}):
            if view == "close_position" and any(r["kind"] == "intraday" for r in evidence):
                return None
            text = daily_price_readout(rows[0], view, count)
            if view == "close_position" and "intraday" in plan.read_kinds:
                return "partial", text + "\n\n本次未取得当天分时明细。"
            if gaps and view == "daily_close":
                return "partial", text + "\n\n" + " ".join(dict.fromkeys(gaps))
            if view == "daily_changes" and count and len(rows[0]["facts"]["last_bars"]) <= count:
                return "partial", text
            return "completed", text
    return None
