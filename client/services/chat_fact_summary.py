"""普通对话的只读查询结论。所有数值只取自本次实际交付的同一份工具结果。"""
from __future__ import annotations

import re
from datetime import date, datetime
from math import isfinite
from typing import Any

from client.services.data_source import normalize_stock_code
from client.services.market_quote_time import BEIJING, VERIFIED_CLOSE


def external_text(value: Any) -> str:
    """去掉换行和 Markdown 控制字符的语法作用，保留可读文字。"""
    text = " ".join(str(value).split())
    return re.sub(r"[^\w\s\u3000-\u9fff\uff00-\uffef]", lambda match: f"&#{ord(match[0])};", text)


def _number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def dated_news(items: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """按可核验的发布日期倒序排列报道，日期不明的条目仍保留在原始明细。"""
    rows = []
    for item in items:
        try:
            day = datetime.fromisoformat(str(item.get("publish_time"))).date().isoformat()
        except ValueError:
            continue
        rows.append((day, item))
    return sorted(rows, key=lambda entry: entry[0], reverse=True)


def _change(value: float) -> str:
    return f"{'上涨' if value > 0 else '下跌'} {abs(value):.15g}%" if value else "持平"


def review_crosscheck_question(question: str) -> str:
    """将用户要练习核对的复盘现象配到同一对象、时间、单位的行情字段。"""
    date_match = re.search(r"(?:\d{4}[-年])?\d{1,2}[-月]\d{1,2}日?", question)
    day = date_match[0] if date_match else "所问交易日"
    pairs = (
        (r"放量|缩量|成交量|量能", "成交量变化", "比较同一标的的当日成交量和复盘指明的基准成交量，以相同单位核对增减。没有基准就标明无法核实放量或缩量。"),
        (r"成交额|交易额", "成交额", "逐项核对同一市场或证券的成交额，并统一元和亿元的单位。如果比较增减，还需要同一统计范围、同一单位的基期成交额。"),
        (r"资金(?:净|流)|主力", "资金流向", "对照同一对象、同日、同一资金口径的资金净额。若行情快照没有净额，标明缺这一项。"),
        (r"板块(?:领涨|领跌)|板块排行", "板块排名", "核对同日同类板块的涨跌幅、样本范围和排名。只有一只板块的涨幅不能证实它排第一。"),
    )
    observation, check = next(((name, fields) for pattern, name, fields in pairs if re.search(pattern, question)),
        ("指数收跌而上涨家数较多", "指数收跌对照该指数收盘相对前收的涨跌幅，上涨家数较多对照同一市场上涨和下跌的家数。"))
    return (f"可以这样问：“{day}归档的盘后复盘是否提到‘{observation}’？如有，请列出原文和同日行情的对应值，"
            f"注明两者是否一致。”\n\n{check}原文没提到就标为未记载，缺数据的一侧留空。")


def sector_snapshot_reading(board: dict[str, Any]) -> tuple[str, str]:
    """根据同一板块快照说明方向和上涨面，只使用日期及口径能核对的数字。"""
    facts = board["facts"]
    name = external_text(facts.get("name") or board["subject"])
    day = str(board.get("as_of") or "")[:10]
    if not day:
        return "no_data", f"{name}板块的数据缺少交易日期，暂时无法核实当天表现。"
    change, average = facts.get("change_pct"), facts.get("avg_change_pct")
    up, down, flat = (facts.get(key) for key in ("up_count", "down_count", "flat_count"))
    covered = facts.get("dated_member_count", facts.get("member_count"))
    breadth = (facts.get("member_quote_date", day) == day and type(covered) is int and covered > 0
               and all(type(n) is int and n >= 0 for n in (up, down, flat)) and up + down + flat == covered)
    parts = []
    if _number(change):
        close = facts.get("close")
        level = f"，报 {close:.15g} 点" if _number(close) and close > 0 else ""
        parts.append(f"指数{_change(change)}{level}。")
    elif _number(average):
        parts.append(f"成分股平均{_change(average)}。")
    if breadth:
        bias = "上涨家数更多" if up > down else "下跌家数更多" if down > up else "涨跌家数相同"
        parts.append(f"有行情的 {covered} 家成分股中，{up} 家上涨、{down} 家下跌、{flat} 家持平，{bias}。")
    if not parts:
        return "no_data", f"{day} 的{name}板块数据缺少可核实的涨跌幅和涨跌家数，无法判断当天表现。"
    amount = facts.get("amount", facts.get("total_amount"))
    if _number(amount) and amount >= 0:
        parts.append(f"当日成交额为 {amount / 1e8:.2f} 亿元。")
    joiner = "" if _number(change) else "的" if _number(average) else "，"
    return "completed", f"{day}，{name}板块{joiner}" + "".join(parts)


def sector_week_comparison(board: dict[str, Any], benchmarks: list[str], evidence: list[dict[str, Any]], *,
                           week: bool = True, table: bool = False, points: bool = False) -> tuple[str, str]:
    """从同一组交易日的真实收盘回答区间输赢，分清涨跌幅及其百分点差。"""
    from client.services.market_review import INDEX_CODES

    window = board["facts"]["close_window"]
    name = board["facts"]["name"]
    peers = {row["subject"]: row["facts"] for row in evidence if row["kind"] == "sector_benchmark"
             and row["facts"].get("board") == name and row["facts"].get("start") == window["start"]
             and row["facts"].get("end") == window["end"]}
    names = dict(INDEX_CODES)
    lines = []
    missing = []
    prices = []
    for code in benchmarks or ["000300.SH"]:
        peer = peers.get(code)
        if peer is None:
            missing.append(names[code])
            continue
        difference = peer["excess_pct_points"]
        comparison = (f"{'跑赢' if difference > 0 else '跑输'}{names[code]} {abs(difference):g} 个百分点" if difference
                      else f"与{names[code]}持平")
        period = f"本周截至 {window['end']}" if week else f"{window['start']} 至 {window['end']}"
        lines.append(f"{period}，{external_text(name)}{comparison}。"
                     f"按两者的收盘日线，以 {window['start']} 收盘为基准，板块{_change(peer['sector_change_pct'])}，{names[code]}{_change(peer['change_pct'])}。")
        if points:
            board_move = window["last_close"] - window["first_close"]
            index_move = peer["last_close"] - peer["first_close"]
            lines.append(f"{external_text(name)}变动 {board_move:+.12g} 点，{names[code]}变动 {index_move:+.12g} 点。"
                         "两个指数点位基数不同，比较相对表现应使用涨跌幅之差。")
        if table:
            prices.append((names[code], peer))
        if difference and abs(difference) < 0.01:
            lines.append("两者的区间表现几乎相同。")
    if table:
        lines.append(f"| 对象 | {window['start']} 收盘 | {window['end']} 收盘 | 区间涨跌 |\n"
                     "| --- | ---: | ---: | ---: |\n" + "\n".join(
                         f"| {external_text(label)} | {facts['first_close']:.15g} | {facts['last_close']:.15g} | {facts['change_pct']:g}% |"
                         for label, facts in [(name, window), *prices]) + "".join(
                             f"\n| {label} | 未取得同窗价格 | 未核实 | 未核实 |" for label in missing))
    if missing:
        lines.append(f"无法判断与{'、'.join(missing)}的相对表现。板块从 {window['start']} 至 {window['end']} "
                     f"{_change(window['change_pct'])}，还缺基准在同一区间的完整收盘数据。")
    return "partial" if missing else "completed", "\n\n".join(lines)


def week_close_records(boards: list[str], benchmarks: list[str], days: list[str],
                       evidence: list[dict[str, Any]]) -> tuple[str, str]:
    """按各自已收录的周内收盘列首末及缺日，任何对象均不能借用别人的记录。"""
    from client.services.market_review import INDEX_CODES

    indices = dict(INDEX_CODES)
    values: dict[str, dict[str, float]] = {name: {} for name in [*boards, *benchmarks]}
    for item in evidence:
        name = item["subject"]
        if name not in values or item["kind"] not in {"sector", "kline"}:
            continue
        key = "requested_closes" if item["kind"] == "sector" else "last_bars"
        values[name].update({row["date"]: row["close"] for row in item["facts"].get(key, [])
                             if row.get("date") in days and _number(row.get("close")) and row["close"] > 0})
    lines = ["| 对象 | 周内最早可确认收盘 | 周内最晚可确认收盘 | 缺少记录的交易日 |",
             "| --- | --- | --- | --- |"]
    for name, prices in values.items():
        known = sorted(prices)
        first = f"{known[0]}，{prices[known[0]]:.15g} 点" if known else "未取得"
        last = f"{known[-1]}，{prices[known[-1]]:.15g} 点" if known else "未取得"
        absent = "、".join(day for day in days if day not in prices) or "无"
        lines.append(f"| {external_text(indices.get(name, name))} | {first} | {last} | {absent} |")
    complete = all(len(prices) == len(days) for prices in values.values())
    status = "completed" if complete else "partial" if any(values.values()) else "no_data"
    return status, "\n".join(lines) + "\n\n只列该对象在本周已收盘交易日的实际记录，缺失日期保持为空。"


def independent_benchmarks(evidence: list[dict[str, Any]], boards: list[str], *, table: bool) -> str:
    """板块无完整区间时，仍交付已经逐日对齐且能独立计算的基准收益。"""
    from client.services.market_review import INDEX_CODES

    names = dict(INDEX_CODES)
    rows = [(names[item["subject"]], item["facts"]) for item in evidence if item["kind"] == "kline"
            and item["subject"] in names and item["facts"].get("bars", 0) >= 2]
    if not rows:
        return ""
    if table:
        return "\n".join(["| 对象 | 起点收盘 | 终点收盘 | 区间涨跌 |", "| --- | --- | --- | ---: |",
                          *(f"| {external_text(name)} | 同窗数据不全 | 同窗数据不全 | 无法计算 |" for name in boards),
                          *(f"| {name} | {v['start']}，{v['first_close']:.15g} 点 | {v['end']}，{v['last_close']:.15g} 点 | "
                            f"{v['close_change_pct']:+g}% |" for name, v in rows)])
    return "\n".join(f"{name}从 {v['start']} 收盘 {v['first_close']:.15g} 点到 {v['end']} 收盘 "
                     f"{v['last_close']:.15g} 点，区间涨跌 {v['close_change_pct']:+g}%。" for name, v in rows)


def stock_breadth_counts(breadth: dict[str, Any]) -> tuple[int, int, int] | None:
    """完整且与股票总数对得上的涨跌桶才能说明个股广度。"""
    stocks = breadth.get("stocks")
    total = breadth.get("total_stocks")
    if not isinstance(stocks, dict) or type(total) is not int or total <= 0:
        return None
    rising = ("0_1", "1_3", "3_5", "ge_5")
    falling = ("le_minus5", "minus5_minus3", "minus3_minus1", "minus1_0")
    if any(type(stocks.get(key)) is not int or stocks[key] < 0 for key in (*rising, *falling, "flat")):
        return None
    counts = sum(stocks[key] for key in rising), sum(stocks[key] for key in falling), stocks["flat"]
    return counts if sum(counts) == total else None


def market_overview_for_agent(overview: dict[str, Any]) -> dict[str, Any]:
    """投影给对话使用的同日概览，保留独立日线归档，不改变网页和原始工具回执。"""
    dated = overview.get("dated")
    snapshot = dated or overview
    warning = ""
    if overview.get("sample_version") == "legacy":
        warning = overview.get("sample_warning") or "历史数据统计口径未核实，涨跌家数不可直接比较。"
    elif (not dated and overview.get("trade_date_warning")
          or overview.get("sample_version") and snapshot.get("date_basis") == "snapshot_saved"):
        warning = overview.get("trade_date_warning") or "只有数据保存日期，不能确认同日涨跌分布。"
    if not warning:
        # 兼容汇总可能混有其他交易日。仅将同日子项交给模型。
        if dated and ("breadth" in overview or "indices" in overview):
            return {key: value for key, value in overview.items() if key not in {"breadth", "indices"}}
        return overview
    fields = ("as_of", "date_basis", "source", "timestamp", "stale", "sample_version", "trade_date_warning")
    result = {key: overview[key] for key in fields if key in overview}
    result["sample_warning"] = warning
    if snapshot.get("as_of") and snapshot.get("date_basis") != "snapshot_saved" and (
            dated or not overview.get("trade_date_warning")):
        if dated:
            result["dated"] = {key: snapshot[key] for key in ("as_of", "date_basis", "indices") if key in snapshot}
        elif "indices" in snapshot:
            result["indices"] = snapshot["indices"]
    return result


def _index_reading(snapshot: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]], list[float], int, int]:
    """按同一快照的指数涨跌幅概括强弱、两端指数与振幅，供结论和表格共用。"""
    rows = [row for row in snapshot.get("indices") or [] if row.get("name") and _number(row.get("change_pct"))]
    changes = [row["change_pct"] for row in rows]
    up, down = sum(pct > 0 for pct in changes), sum(pct < 0 for pct in changes)
    count = len(rows)
    bias = ""
    if count == 0:
        indices = "缺少指数涨跌幅，无法判断指数方向"
    elif count == 1:
        indices = f"{external_text(rows[0]['name'])}{_change(changes[0])}，仅有这一个指数的涨跌幅可核对"
    elif up == down == 0:
        indices = f"所列 {count} 个有数据的指数均持平"
    elif max(up, down) * 2 > count:
        bias = "指数偏强" if up > down else "指数偏弱"
        indices = (f"有涨跌幅的 {count} 个指数中"
                   f"有 {max(up, down)} 个{'上涨' if up > down else '下跌'}")
    elif (count - up - down) * 2 > count:
        indices = f"所列指数以持平为主，{count} 个有数据的指数中有 {count - up - down} 个持平"
    else:
        indices = f"指数表现分化，{up} 个上涨、{down} 个下跌、{count - up - down} 个持平"
    if count > 1 and up and down:
        # 并列极值不挑选任意一项冒充唯一代表。
        examples = [f"{external_text(rows[changes.index(pct)]['name'])}{_change(pct)}"
                    for pct in (min(changes), max(changes)) if changes.count(pct) == 1]
        if examples:
            indices += "，其中" + "，".join(examples)
    elif count > 1 and (up or down):
        biggest = max(rows, key=lambda row: abs(row["change_pct"]))
        smallest = min(rows, key=lambda row: abs(row["change_pct"]))
        if biggest["name"] != smallest["name"] and changes.count(biggest["change_pct"]) == 1 \
                and changes.count(smallest["change_pct"]) == 1:
            word = "涨幅" if up else "跌幅"
            indices += (f"，其中{word}最大的是{external_text(biggest['name'])}（{_change(biggest['change_pct'])}），"
                        f"{word}最小的是{external_text(smallest['name'])}（{_change(smallest['change_pct'])}）")
    if count > 1:
        indices += f"，最大与最小相差 {max(changes) - min(changes):.2f} 个百分点"
    return bias, indices, rows, changes, up, down


def _breadth_analysis(snapshot: dict[str, Any], breadth: tuple[int, int, int], bias: str) -> str:
    """按涨跌分布与两端幅度解读个股表现，并判断与指数方向是否一致。"""
    rising, falling, _ = breadth
    total = rising + falling + breadth[2]
    parts = [f"从个股分布看，上涨占 {rising / total:.2%}、下跌占 {falling / total:.2%}"]
    stocks = (snapshot.get("breadth") or {}).get("stocks") or {}
    rising_big = ("3_5", "ge_5")
    falling_big = ("le_minus5", "minus5_minus3")
    if all(type(stocks.get(key)) is int for key in (*rising_big, *falling_big)):
        parts.append(f"涨幅超过 3% 的 {sum(stocks[key] for key in rising_big)} 家，"
                     f"跌幅超过 3% 的 {sum(stocks[key] for key in falling_big)} 家")
    sentence = "，".join(parts) + "。"
    if bias and rising != falling:
        if (bias == "指数偏强") == (rising > falling):
            sentence += "指数与个股同步走强，呈普涨格局。" if bias == "指数偏强" else "指数与个股同步走弱，市场整体偏弱。"
        else:
            sentence += "指数与个股方向相反，说明权重股与多数个股表现分化。"
    return sentence


def market_reading(data: dict[str, Any]) -> str:
    """用同一快照概括指数与个股广度的实测表现并给出判断。"""
    overview = market_overview_for_agent(data["overview"])
    snapshot = overview.get("dated") or overview
    bias, indices, _, _, up, down = _index_reading(snapshot)
    breadth = stock_breadth_counts(snapshot.get("breadth") or {})
    if breadth:
        rising, falling, _ = breadth
        direction = ("全部持平" if rising == falling == 0 else "涨跌家数相同" if rising == falling else
                     "涨多跌少" if rising > falling else "跌多涨少")
        stocks = f"覆盖的个股{direction}（{rising} 家上涨、{falling} 家下跌）"
    else:
        stocks = "个股涨跌家数不完整，无法判断个股整体表现"
    day = snapshot.get("as_of") if snapshot.get("date_basis") != "snapshot_saved" else None
    when = f"{day}，" if day else "行情日期未核实，"
    if warning := overview.get("sample_warning"):
        return f"{when}{indices}。{external_text(warning)}"
    if bias:
        diverge = breadth is not None and (up - down) * (breadth[0] - breadth[1]) < 0
        conclusion = f"{when}{bias}，{'但' if diverge else ''}{stocks}。{indices}。"
    else:
        conclusion = f"{when}{indices}。{stocks}。"
    if breadth is not None:
        conclusion += _breadth_analysis(snapshot, breadth, bias)
    return conclusion


def same_day_limit_counts(day: Any, limits: Any) -> dict[str, int] | None:
    """涨跌停榜只认行情交易日，历史记录的保存日期不能证明与大盘同日。"""
    if not isinstance(day, str) or not isinstance(limits, dict) or limits.get("trade_date") != day:
        return None
    try:
        trade_day = date.fromisoformat(day)
    except ValueError:
        return None
    if trade_day.isoformat() != day or trade_day > datetime.now(BEIJING).date():
        return None
    counts = {}
    for key in ("limit_up", "limit_down"):
        side = limits.get(key)
        if not isinstance(side, dict) or type(side.get("count")) is not int or side["count"] < 0:
            return None
        counts[key] = side["count"]
    return counts


def market_details(data: dict[str, Any], *, focus: str | None = None, question: str = "") -> str:
    """用行情原值排出指数对照表与个股广度样本，只问指数时先给出强弱解读。"""
    overview = market_overview_for_agent(data.get("overview") or {})
    snapshot = overview.get("dated") or overview
    day = snapshot.get("as_of") if snapshot.get("date_basis") != "snapshot_saved" else None
    warning = external_text(overview.get("sample_warning") or "")
    if focus == "divergence":
        reading = market_reading(data)
        if warning:
            return reading
        for row in snapshot.get("indices") or []:
            name = str(row.get("name") or "")
            if name and (name in question or name == "上证指数" and "沪指" in question) and _number(row.get("change_pct")):
                reading += f" {name}当日{_change(row['change_pct'])}。"
        return (f"{reading}\n\n指数涨跌取决于成分股的涨跌幅和它们在指数里的权重。数上涨家数时，每只股票只算一家，"
                "所以很多股票上涨，指数也可能下跌。具体是哪几只股票拉低指数，还需要同日成分权重和涨跌幅。")
    if focus == "breadth":
        if warning:
            return f"{day} {warning}" if day else warning
        counts = stock_breadth_counts(snapshot.get("breadth") or {})
        if counts is None:
            return "当前数据的涨跌家数不完整，无法判断上涨或下跌的股票哪边更多。"
        up, down, flat = counts
        direction = "涨多跌少" if up > down else "跌多涨少" if down > up else "上涨与下跌家数相同"
        total = sum(counts)
        return (f"{direction}。{day or '日期未核实'}，{up} 家上涨、{down} 家下跌、{flat} 家平盘。"
                f"全部 {total} 家中，上涨占 {up / total:.2%}，下跌占 {down / total:.2%}。")
    indices = [row for row in snapshot.get("indices") or [] if row.get("name")]
    has_amount = any(_number(row.get("amount")) for row in indices)
    sections = []
    if focus == "indices":
        _, reading, *_ = _index_reading(snapshot)
        if reading:
            sections.append(f"{day}，{reading}。" if day else f"{reading}。")
    if indices:
        table = ["| 指数 | 点位 | 涨跌幅 |" + (" 成交额（亿元） |" if has_amount else ""),
                 "| --- | ---: | ---: |" + (" ---: |" if has_amount else "")]
        for row in indices:
            price, pct, amount = row.get("last_price"), row.get("change_pct"), row.get("amount")
            cells = [external_text(row["name"]), f"{price:.15g}" if _number(price) else "—",
                     f"{pct:+.2f}%" if _number(pct) and pct else "0.00%" if _number(pct) else "—"]
            if has_amount:
                cells.append(f"{amount / 1e8:.2f}" if _number(amount) else "—")
            table.append("| " + " | ".join(cells) + " |")
        sections.append("\n".join(table))
    breadth = {} if focus == "indices" else (snapshot.get("breadth") or {})
    if warning and focus != "indices":
        sections.append(f"{day} {warning}" if day else warning)
    elif counts := stock_breadth_counts(breadth):
        sections.append(f"个股方面，上涨 {counts[0]} 家，下跌 {counts[1]} 家，平盘 {counts[2]} 家。")
    elif breadth.get("total_stocks"):
        sections.append("个股涨跌家数不完整，暂无法给出分布。")
    if not sections:
        return ""
    limits = data.get("limit_up_down") if focus != "indices" else None
    if counts := same_day_limit_counts(day, limits):
        detail = f"涨跌停方面，涨停 {counts['limit_up']} 家，跌停 {counts['limit_down']} 家"
        if counts["limit_up"] != counts["limit_down"]:
            detail += "，涨停多于跌停" if counts["limit_up"] > counts["limit_down"] else "，跌停多于涨停"
        sections.append(detail + "。")
    elif limits is not None:
        sections.append("当日涨跌停数据不完整，未纳入。")
    elif focus != "indices" and overview.get("stale") and data.get("limit_status"):
        sections.append("当日涨跌停数据暂不可用。")
    return "\n\n".join(sections)


def _kline(data: dict[str, Any], code: str) -> str:
    dates, closes = data.get("dates") or [], data.get("close") or []
    if (not dates or len(closes) != len(dates) or not all(isinstance(day, str) and day for day in dates)
            or not all(a < b for a, b in zip(dates, dates[1:]))
            or not all(_number(value) and value > 0 for value in (closes[0], closes[-1]))):
        return f"{code} 的 K 线缺少可比较的起止日期或价格，无法判断区间变化。"
    partial = data.get("partial_dates") or []
    end = "阶段价" if dates[-1] in partial else "收盘价"
    if len(dates) == 1:
        text = f"{code} 仅返回一根 K 线，{dates[0]} 的{end}为 {closes[0]:.15g}，无法比较首尾变化。"
    else:
        first = "阶段价" if dates[0] in partial else "收盘价"
        delta = (closes[-1] / closes[0] - 1) * 100
        move = _change(round(delta, 2))
        if 0 < abs(delta) < 0.01:
            move = ("上涨" if delta > 0 else "下跌") + "不足 0.01%"
        text = (f"{code} 从 {dates[0]} 的{first} {closes[0]:.15g} 到 {dates[-1]} 的{end} {closes[-1]:.15g}，"
                f"首尾{move}。")
    return text + ("表中含部分周期，数值仍可能变化。" if partial else "")


def _account(data: dict[str, Any], code: str) -> str:
    summary = data.get("summary") or {}
    asset = data.get("asset") or summary
    positions = data.get("positions", summary.get("positions"))
    if code and isinstance(positions, list):
        row = next((item for item in positions if normalize_stock_code(item.get("stock_code") or "") == code), None)
        if row and _number(row.get("volume")):
            return f"账户中持有 {code} 共 {row['volume']:,} 股。"
        return f"账户中{'持有' if row else '未持有'} {code}。"
    facts = [f"{label} {asset[key]:,.2f} 元" for key, label in (("total_asset", "总资产"), ("cash", "可用资金"))
             if _number(asset.get(key))]
    if isinstance(positions, list):
        facts.append(f"持有 {len(positions)} 只证券" if positions else "没有证券持仓")
    return "账户显示" + "，".join(facts) + "。" if facts else ""


def _rotation(data: dict[str, Any]) -> str:
    """按当前筛选、观察时点和归档状态描述返回的板块。"""
    if groups := data.get("groups"):
        return " ".join(filter(None, (_rotation(group) for group in groups.values())))
    day = data.get("trade_date") or ""
    period = (f"盘中 {data.get('slot') or ''}" if data.get("mode") == "intraday" else
              f"日终近 {data['window']} 个交易日" if data.get("window") else "日终")
    scope = f"{day} {period}的{'事后回看' if data.get('retrospective') else ''}归档"
    if data.get("status") == "unavailable":
        return f"{scope}缺少可核对的行情，无法判断所选板块的表现。"
    rows = data.get("rows") or []
    if not rows:
        return f"{scope}中没有可核对的匹配板块。" if data.get("status") == "ready" else ""
    row = rows[0]
    name = external_text(row["name"])
    facts = []
    if type(row.get("rank")) is int:
        facts.append(f"在该榜单列第 {row['rank']} 名")
    if _number(row.get("return_pct")):
        facts.append(_change(row["return_pct"]))
    if _number(row.get("net_inflow_cny")):
        flow = row["net_inflow_cny"]
        facts.append(f"主力资金净{'流入' if flow > 0 else '流出'} {abs(flow) / 1e8:,.2f} 亿元" if flow else "主力资金净额为零")
    gap = "可用数据仅覆盖部分板块或指标。" if data.get("status") == "partial" else ""
    return f"{scope}中，{name}{'，'.join(facts) or '符合所选条件'}。{gap}"


def _report(kind: str, data: dict[str, Any]) -> str:
    """用所选分项的真实市场指标或观察阶段概括报告，保留发布状态。"""
    day = data["trade_date"]
    if kind == "morning_brief":
        rotation = data.get("rotation") or {}
        stages = [f"{stage['label']} {stage['matched_count']} 个" for stage in rotation.get("stages", [])
                  if type(stage.get("matched_count")) is int]
        market = data.get("market") or {}
        heading = f"{day} 的盘前{'回算' if data.get('mode') != 'formal' else '观察'}依据 {data['market_as_of']} 的行情。"
        observation = "归档识别到" + "、".join(stages) + "。" if stages else ""
        if rotation.get("status") != "ready" or data.get("status") != "available":
            observation += "部分晨报资料尚未就绪。"
    else:
        report = data.get("report") or {}
        sections = report.get("sections") or {}
        market = (sections.get("market") or {}).get("data") or {}
        heading = f"{day} 的正式复盘待发布。" if data.get("status") == "waiting" else f"{day} 的盘后复盘。"
        if report.get("mode") == "historical_recalculation":
            heading += "以下为事后重算。"
        observation = ""
        if data.get("status") == "unavailable" or not sections:
            observation = data.get("reason") or "当前没有可核对的复盘分项。"
        elif not market:
            verified = [label for key, label in (("rotation", "板块轮动"), ("events", "市场异动"), ("brief_check", "晨报核验"))
                        if (sections.get(key) or {}).get("data")]
            if verified:
                observation = "本次可查阅" + "、".join(verified) + "的分项记录。"
    returns = (market.get("r1") or {}).get("value")
    benchmark = f"沪深 300 单日{_change(returns)}。" if _number(returns) else ""
    return heading + benchmark + observation


_QUOTE_FIELDS = (
    ("last_price", "最新价（元）", ("最新价", "现价", "报价", "价格", "成交价")),
    ("high", "最高价（元）", ("最高", "高点")),
    ("low", "最低价（元）", ("最低", "低点")),
    ("open", "开盘价（元）", ("开盘", "今开")),
    ("last_close", "昨收（元）", ("昨收", "前收")),
    ("change", "涨跌额（元）", ("涨跌额", "变动额")),
    ("change_pct", "涨跌幅", ("涨跌", "涨幅", "跌幅", "百分比")),
    ("volume", "成交量", ("成交量",)),
    ("amount", "成交额（元）", ("成交额",)),
    ("as_of", "数据时间", ("时间", "时点", "几点", "日期")),
)


def quote_columns(question: str) -> dict[str, str]:
    """仅在报价交付中把用户点名的字段映射到工具原始列。"""
    return {key: title for key, title, aliases in _QUOTE_FIELDS if any(word in question for word in aliases)}


def wants_table(question: str) -> bool:
    """识别用户在本项明确要求或排除的表格格式。"""
    return bool(re.search(r"表格|表里|表中|表看|(?:对照|比较|明细|汇总|一览)表|[一小张份]表|(?:[两二三四五六七八九十\d]+行)表|并排|并列", question)
                and not re.search(r"(?:不要|不用|无需|不必|别)(?:给我|使用|做成?|列成?|用)?(?:一张)?(?:对照|比较|明细|汇总|一览)?表", question))


def quote_table(rows: list[dict[str, Any]], question: str, *, high_time: bool = False) -> str:
    """将不同证券各自的原始快照按相同列对齐，保留查询异常或时效限制。"""
    columns = quote_columns(question)
    if not columns:
        columns = {"last_price": "最新价（元）", "change_pct": "涨跌幅", **columns}
    columns.setdefault("as_of", "数据时间")
    if high_time:
        columns["high_time"] = "高点出现时间"
    lines = ["| 证券 | " + " | ".join(columns.values()) + " |", "| --- | " + " | ".join("---" for _ in columns) + " |"]
    notes = []
    for row in rows:
        data = row.get("data") or {}
        symbol = str(row.get("code") or data.get("code") or "")
        code = normalize_stock_code(symbol) or external_text(symbol or row.get("question") or "")
        name = external_text(data.get("name") or data.get("stock_name") or "")
        values = []
        for key in columns:
            value = data.get(key)
            if key in {"as_of", "high_time"} and value:
                stamp = str(value)
                values.append(stamp if re.fullmatch(r"[\d T:+.Z-]+", stamp) else external_text(stamp))
            elif _number(value):
                values.append(f"{value:.15g}" + ("%" if key == "change_pct" else ""))
            else:
                values.append("未提供")
        lines.append("| " + " | ".join([f"{name} {code}".strip(), *values]) + " |")
        if data.get("status") == VERIFIED_CLOSE:
            notes.append(f"{code} 在 {data['trade_date']} 的价格已与通达信日线归档核对为收盘价。")
        if row["status"] != "completed":
            note = (row.get("freshness") or {}).get("next_action") or row["text"]
            notes.append(f"{code}：{note}")
    if len(rows) == 2 and re.search(r"(?:时点|时间).{0,6}(?:不一致|不同|相同|相差)|时间差", question):
        stamps = [(row.get("data") or {}).get("as_of") for row in rows]
        try:
            if any(len(str(stamp or "")) <= 10 for stamp in stamps):
                raise ValueError("快照未提供完整时刻")
            times = [datetime.fromisoformat(str(stamp)) for stamp in stamps]
            seconds = abs((times[1] - times[0]).total_seconds())
        except (TypeError, ValueError):
            notes.append("两条记录的完整时间无法对齐。")
        else:
            comparison = f"两条报价的时点相差 {seconds:g} 秒" if seconds else "两条报价的时点相同"
            if re.search(r"只(?:要|给|用)|仅(?:要|给|用|表格)", question):
                lines[-1] = lines[-1].removesuffix(" |") + f"（{comparison}） |"
            else:
                notes.append(comparison + "。")
    return "\n".join(lines) + ("\n\n" + "\n".join(notes) if notes else "")


def fact_summary(kind: str, data: Any, code: str, *, question: str = "") -> str:
    """形成可单独阅读的结论；已有完整叙述的任务沿用其正文。"""
    if kind == "market":
        return market_reading(data)
    if kind == "quote" and _number(data.get("last_price")):
        name = external_text(data.get("name") or data.get("stock_name") or "")
        subject = f"{code}（{name}）" if name else code
        if data.get("status") == VERIFIED_CLOSE:
            unit = "点" if data.get("instrument_kind") == "index" else "元"
            return f"{subject} 在 {data['trade_date']} 的已核验收盘价为 {data['last_price']:.15g} {unit}。"
        when = f"于 {data['as_of']}" if data.get("as_of") else "在时间未核实时"
        move = f"，较前收{_change(data['change_pct'])}" if _number(data.get("change_pct")) else ""
        details = []
        for key, label in quote_columns(question).items():
            if key in {"last_price", "as_of", "change_pct"}:
                continue
            title = label.removesuffix("（元）")
            unit = " 元" if label.endswith("（元）") else ""
            value = data.get(key)
            details.append(f"{title} {value:.15g}{unit}" if _number(value) else f"{title}未提供")
        extra = "，" + "，".join(details) if details else ""
        return f"{code}{'（' + name + '）' if name else ''}{when}报 {data['last_price']:.15g} 元{move}{extra}。"
    if kind == "kline":
        return _kline(data, code)
    if kind == "account":
        return _account(data, code)
    if kind == "sector_rotation":
        return _rotation(data)
    if kind in {"morning_brief", "post_market_review"}:
        return _report(kind, data)
    if kind in {"order_read", "deal_read"}:
        label = "委托" if kind == "order_read" else "成交"
        return f"{data['trade_date']} 的账户记录中查到 {len(data['rows'])} 条{code + ' 的' if code else ''}{label}。"
    if kind == "plan_read":
        if isinstance(data, dict):
            action = {"hold": "持有", "add": "加仓", "reduce": "减仓", "stop_loss": "止损"}.get(data.get("action"))
            return f"{code} 有生效计划" + (f"，计划动作是{action}" if action else "") + "。"
        return f"本次查到 {len(data)} 份生效的交易计划。"
    if kind in {"news", "report_index", "disclosure"}:
        count = len(data.get("items") or [])
        label = {"news": "媒体报道", "report_index": "机构研报", "disclosure": "公司公告"}[kind]
        if kind == "news":
            for day, item in dated_news(data.get("items") or []):
                if title := str(item.get("title") or "").strip():
                    return (f"{day} 的媒体报道提到「{external_text(title)}」。"
                            f"本次查到 {code} 的 {count} 条媒体报道索引，尚未核对正文。")
        return f"本次查到 {code} 的 {count} 条{label}索引，尚未核对正文。"
    if kind == "web":
        return f"检索返回 {data['items_count']} 个可查阅的网页，正文内容尚未核实。"
    return ""


def missing_price_summary(kind: str, code: str) -> str:
    """未取得价格或快照时，指出原问题中无法确定的结论。"""
    if kind == "quote":
        return f"没有取得 {code} 的有效报价，无法确认其价格和涨跌。"
    if kind == "kline":
        return f"没有取得 {code} 的 K 线，无法判断所问区间的走势。"
    if kind == "market":
        return "没有取得可核对的大盘数据，无法判断指数和个股的表现。"
    return ""
