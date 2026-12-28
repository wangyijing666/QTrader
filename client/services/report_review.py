"""Spec 112：共享公开盘后证据、出稿门槛和只读查询。"""
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from client.infra import execution_evidence as observe
from client.services.market_concepts import sector_name_key
from client.services.report_analysis import analyze, BENCHMARK
from client.services.report_brief_archive import read_formal_brief
from client.services.report_dates import BEIJING, POSTCLOSE_START, resolve_report_date, session_coverage
from client.services.report_market_data import load_analysis_input
from client.services.report_review_archive import PUBLIC_REVIEW_SCHEMA, read_public_review_archive, save_review_archive
from client.services.report_review_events import read_review_events
from client.services.sector_rotation import ROTATION_GROUPS, _unique_boards, query_sector_rotation
from client.services.sector_rotation_changes import ROTATION_SIGNALS, query_sector_rotation_changes, rotation_signals
from client.services.sector_rotation_fund_archive import read_fund_windows
from client.services.sector_rotation_intraday import review_observations
from client.services.trading_calendar import VerifiedTradingDays, get_calendar

logger = logging.getLogger(__name__)
REPORT_SECTIONS = ("market", "rotation", "brief_check", "events")
DEFAULT_SECTIONS = REPORT_SECTIONS[:3]
_GROUP_LABELS = {"industry": "行业", "concept": "重点概念"}


def _now() -> datetime:
    return datetime.now(BEIJING)


def _market_section(day: date, calendar: VerifiedTradingDays, cutoff: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    """计算同口径的收盘和前日对照，保留代表性及行情覆盖。"""
    days = calendar.through(day)
    inputs = load_analysis_input(days, known_by=cutoff, include_industry=False)
    coverage = session_coverage(days, day, inputs.counts)
    market = analyze(inputs, day).public()["market"]
    previous = analyze(inputs, days[-2]).public()["market"]
    required = (market["r1"], market["r5"], market["amount"], market["breadth"][-1])
    ready = coverage.ready and all(metric["representative"] for metric in required)
    reason = None if ready else "通达信日 K 覆盖未达标" if not coverage.ready else "指数、市场广度或成交额证据不足"
    available = any(metric["value"] is not None for metric in required)
    return {"status": "ready" if ready else "partial" if available else "unavailable", "reason": reason,
            "data": market, "previous": previous, "benchmark": BENCHMARK}, asdict(coverage)


def _price_meta(result: dict[str, Any]) -> dict[str, Any]:
    """保留每窗状态和覆盖摘要，排除全量行情及计算输入。"""
    coverage = result.get("coverage") or {}
    keys = ("board_count", "ranked_count", "mapping_coverage_pct", "scope", "source")
    return {**{key: result.get(key) for key in ("status", "reason", "version", "published_at", "benchmark")},
            "coverage": {key: coverage[key] for key in keys if key in coverage}}


def _fund_meta(result: dict[str, Any]) -> dict[str, Any]:
    """资金完整门槛采用原归档的实际金额覆盖，零计为有效。"""
    incoming = result.get("coverage") or {}
    coverage = {key: incoming[key] for key in ("source", "scope", "board_count", "observed_board_count") if key in incoming}
    observed, total = coverage.get("observed_board_count", 0), coverage.get("board_count", 0)
    status = "ready" if observed and observed == total else "partial" if observed else "unavailable"
    return {"status": status, "coverage": coverage, "version": result.get("version"),
            "observed_at": result.get("observed_at"), "day_versions": result.get("day_versions", {})}


def _pair_window(window: int, price: dict[str, Any], fund: dict[str, Any]) -> dict[str, Any]:
    """只配对同一窗口的正式收益和已核验主力净额。"""
    rank = price.get("rank")
    change = price.get("return_pct") if rank is not None else None
    net = fund.get("net_inflow_cny")
    amounts = [point["net_inflow_cny"] for point in fund.get("fund_flow_days", [])
               if point["net_inflow_cny"] is not None]
    link = price.get("evidence_link")
    if link and (comparison := fund.get("evidence_link")):
        params = dict(parse_qsl(urlsplit(link).query))
        params["comparison_version"] = dict(parse_qsl(urlsplit(comparison).query))["version"]
        link = "/sector-rotation?" + urlencode(params)
    product = change * net if change is not None and net is not None else None
    return {"sessions": window, "price_rank": rank, "return_pct": change,
            "excess_pp": price.get("excess_pp") if rank is not None else None,
            "breadth_pct": price.get("breadth_pct") if rank is not None else None,
            "valid_count": price.get("valid_count"), "candidate_count": price.get("candidate_count"),
            "net_inflow_cny": net, "fund_observed_sessions": len(amounts),
            "fund_status": "ready" if net is not None else "unavailable",
            "fund_positive_sessions": sum(value > 0 for value in amounts),
            "price_flow": "同向" if product is not None and product > 0 else
                          "分歧" if product is not None and product < 0 else "中性" if product == 0 else None,
            "evidence_link": link or fund.get("evidence_link"),
            "fund_evidence_link": fund.get("evidence_link")}


def _rotation_section(day: date, cutoff: datetime, strict_timing: bool = False) -> dict[str, Any]:
    """绑定两类归档修订，保留候选板块的日终强弱与同窗价资。"""
    key = str(day)
    groups = {}
    for group in ROTATION_GROUPS:
        day_prices = query_sector_rotation(trade_date=key, group=group, window=1,
                                           limit=None, include_momentum=False, cutoff=cutoff)
        version = day_prices.get("version") or ""
        prices = {1: day_prices, 5: query_sector_rotation(
            trade_date=key, group=group, window=5, version=version, limit=None, include_momentum=False, cutoff=cutoff,
        )}
        daily_fund = read_fund_windows((day,), group, 1, include_days=True, cutoff=cutoff,
                                      published_only=strict_timing).get(day, {})
        fund_version = daily_fund.get("version") or ""
        funds = {1: daily_fund, 5: read_fund_windows((day,), group, 5, version=fund_version, include_days=True,
                                                    cutoff=cutoff, published_only=strict_timing).get(day, {}) if fund_version else {}}
        changes = query_sector_rotation_changes(trade_date=key, group=group, window=5, version=version,
                                                fund_version=fund_version, cutoff=cutoff, published_only=strict_timing) if version else {}
        by_id = {window: {row["board_id"]: row for row in evidence.get("rows", [])}
                 for window, evidence in prices.items()}
        change_by_id = {row["board_id"]: row for row in changes.get("rows", [])}
        identity = "board_id" if group == "concept" else "name"
        fund_by_board = {window: _unique_boards(evidence.get("rows", []), identity)
                         for window, evidence in funds.items()}
        price_board = _unique_boards(list((by_id[1] or by_id[5]).values()), identity)
        rows = []
        for board in (by_id[1] or by_id[5]).values():
            ident = board["board_id"]
            candidate = board[identity]
            paired = bool(price_board[candidate])
            windows = [_pair_window(n, by_id[n].get(ident, {}),
                                    (fund_by_board[n].get(candidate) or {}) if paired else {}) for n in (1, 5)]
            change = change_by_id.get(ident, {})
            signals = list(dict.fromkeys([*rotation_signals(board.get("state"), None, None), *(
                signal for row in windows
                for signal in rotation_signals(None, row["return_pct"], row["net_inflow_cny"])
            )]))
            rows.append({"group": group, "name": board["name"], "board_id": ident, "code": board.get("code"),
                         "trade_date": key, "windows": windows, "signals": signals, "state_label": board.get("state_label"),
                         "top3_turnover_pct": board.get("concentration_pct"), "state_streak": change.get("state_streak"),
                         "momentum": change.get("momentum"), "evidence_link": windows[-1]["evidence_link"]})
        for identity_value, fund_row in fund_by_board[1].items():
            if fund_row and not price_board.get(identity_value):
                windows = [_pair_window(n, {}, fund_by_board[n].get(identity_value) or {}) for n in (1, 5)]
                rows.append({"group": group, "name": fund_row["name"], "board_id": fund_row["board_id"],
                             "code": fund_row.get("code"), "trade_date": key, "windows": windows, "signals": [],
                             "evidence_link": windows[0]["evidence_link"]})
        groups[group] = {"returns": {str(n): _price_meta(prices[n]) for n in (1, 5)},
                         "funding": {str(n): _fund_meta(funds[n]) for n in (1, 5)}, "rows": rows}
    states = [meta["status"] for group in groups.values()
              for field in ("returns", "funding") for meta in group[field].values()]
    status = "ready" if all(value == "ready" for value in states) else "partial" if any(
        value in {"ready", "partial"} for value in states) else "unavailable"
    return {"status": status, "data": {"groups": groups}}


def _comparable_breadth(day: str, previous: str, group: str, board: str, version: str | None, prior_version: str | None,
                        cutoff: datetime, prior_cutoff: datetime, *, window: int) -> bool:
    """成分身份集合一致时允许判断上涨广度变动。"""
    samples = []
    for key, revision, stamp in ((day, version, cutoff), (previous, prior_version, prior_cutoff)):
        if not revision:
            return False
        result = query_sector_rotation(trade_date=key, group=group, window=window, board_id=board, version=revision,
                                       cutoff=stamp, include_momentum=False)
        rows = result.get("rows") or []
        evidence = (rows[0].get("evidence") or {}) if rows else {}
        members = evidence.get("windows", {}).get(str(window), {}).get("members", [])
        codes = {row["code"] for row in members if row.get("return_pct") is not None}
        if not codes:
            return False
        samples.append(codes)
    return samples[0] == samples[1]


def _check_metric(label: str, value: float | None, reference: float = 0.0, *, comparable: bool = True) -> dict[str, Any]:
    """独立给出核对结果，保留中性的真实零和证据缺口。"""
    status = "insufficient" if value is None or not comparable else "met" if value > reference else "not_met"
    return {"label": label, "value": value, "reference": reference if comparable else None, "status": status}


def _brief_section(day: date, previous: date, cutoff: datetime, rotation: dict[str, Any]) -> dict[str, Any]:
    """按盘前留存的原观察逐项核验，后来的晨报回算不进入核验。"""
    brief = read_formal_brief(day, cutoff)
    if not brief or brief["market_as_of"] != str(previous):
        return {"status": "unavailable", "reason": "晨报原记录缺失"}
    original = brief.get("rotation") or {}
    groups = (rotation.get("data") or {}).get("groups") or {}
    prior_stamp = datetime.fromisoformat(original.get("known_at") or brief["published_at"])
    rows = {(group, row["board_id"]): row for group, scope in groups.items() for row in scope["rows"]}
    items = []
    for stage in original.get("stages", []):
        for before in stage["boards"]:
            group, ident = before["group"], before["board_id"]
            current = rows.get((group, ident), {})
            windows = {row["sessions"]: row for row in current.get("windows", [])}
            one, five = windows.get(1, {}), windows.get(5, {})
            relative = one.get("excess_pp")
            cash = one.get("net_inflow_cny")
            prior_fund = before.get("net_inflow_1d_cny")
            scope = groups.get(group) or {}
            prior = original.get("groups", {}).get(group, {})
            now_fund = scope.get("funding", {}).get("1", {}).get("coverage", {})
            cash_comparable = bool(prior.get("fund_source") and prior.get("fund_scope")
                                   and prior["fund_source"] == now_fund.get("source")
                                   and prior["fund_scope"] == now_fund.get("scope") and prior_fund is not None)
            if stage["key"] == "continuing":
                before_breadth = before.get("breadth_pct")
                # 盘前快照的广度属于 5 日窗，按同窗成分与今日广度核对。
                five_breadth = five.get("breadth_pct")
                checks = [_check_metric("5 日超额仍为正", five.get("excess_pp")),
                          _check_metric("5 日上涨广度扩大", five_breadth, before_breadth or 0.0,
                                        comparable=before_breadth is not None and five_breadth is not None and
                                        _comparable_breadth(str(day), str(previous), group, ident,
                                                            scope.get("returns", {}).get("5", {}).get("version"),
                                                            prior.get("version"), cutoff, prior_stamp, window=5))]
            elif stage["key"] == "cooling":
                checks = [_check_metric("当日相对表现改善", relative, before.get("excess_1d_pp") or 0.0,
                                        comparable=before.get("excess_1d_pp") is not None),
                          _check_metric("当日主力净额改善", cash, prior_fund or 0.0, comparable=cash_comparable)]
            else:
                checks = [_check_metric("当日跑赢沪深 300", relative), _check_metric("当日主力资金净流入", cash)]
            items.append({"trade_date": str(day), "baseline_as_of": str(previous), "board_id": ident,
                          "name": before["name"], "group": group, "stage": stage["label"], "observation": stage["watch"],
                          "baseline_link": before.get("evidence_link"), "evidence_link": current.get("evidence_link"),
                          "checks": checks})
    try:
        intraday_status, intraday_reason = review_observations(day, cutoff, items)
    except Exception:
        logger.exception("读取晨报板块的盘中归档失败 %s", day)
        intraday_status, intraday_reason = "unavailable", "盘中观察归档读取失败"
    return {"status": "ready" if items and all(check["status"] != "insufficient" for item in items for check in item["checks"])
            else "partial" if items else "empty", "data": {"items": items, "published_at": brief["published_at"],
            "known_at": original.get("known_at"), "intraday_status": intraday_status, "intraday_reason": intraday_reason}}


def _pending(sections: dict[str, Any], coverage: dict[str, Any] | None) -> list[dict[str, Any]]:
    """只汇总获取范围内的正式出稿缺项。"""
    gaps = []
    if (market := sections.get("market")) and market["status"] != "ready":
        gaps.append({"section": "market", "reason": market.get("reason"), "coverage": coverage or {}})
    if rotation := sections.get("rotation"):
        for group, scope in (rotation.get("data") or {}).get("groups", {}).items():
            for field, window, label in (("returns", "1", "1 日收益"), ("returns", "5", "5 日收益"),
                                         ("funding", "1", "当日资金")):
                item = scope[field][window]
                if item["status"] != "ready":
                    gaps.append({"section": "rotation", "group": group, "metric": field, "window": int(window),
                                 "reason": f"{_GROUP_LABELS[group]}{label}待核验", "coverage": item.get("coverage") or {}})
        if rotation["status"] == "unavailable" and not (rotation.get("data") or {}).get("groups"):
            gaps.append({"section": "rotation", "reason": rotation.get("reason") or "板块归档读取失败", "coverage": {}})
    return gaps


def _build_report(day: date, cutoff: datetime, calendar: VerifiedTradingDays, selection: tuple[str, ...],
                  legacy: dict[str, Any] | None = None, *, strict_timing: bool = False,
                  checked_rotation: dict[str, Any] | None = None) -> dict[str, Any]:
    """用同日、同一可见时点装配各分项；局部故障留在对应分项。"""
    target = resolve_report_date(day, "review", cutoff, calendar)
    sections: dict[str, Any] = {}
    coverage = None
    for section in dict.fromkeys((*selection, *(("rotation",) if "brief_check" in selection else ()))):
        if section == "brief_check":
            continue
        try:
            if section == "market":
                if legacy:
                    sections[section] = legacy["sections"][section]
                    coverage = legacy.get("coverage")
                else:
                    sections[section], coverage = _market_section(day, calendar, cutoff)
            elif section == "rotation":
                sections[section] = (checked_rotation if checked_rotation is not None
                                     else _rotation_section(day, cutoff, strict_timing))
            else:
                sections[section] = read_review_events(day, cutoff)
        except observe.EvidenceError:
            raise
        except Exception:
            logger.exception("公开复盘取证失败 %s %s", day, section)
            sections[section] = {"status": "unavailable", "reason": "该分项证据读取失败"}
    if "brief_check" in selection:
        try:
            sections["brief_check"] = _brief_section(day, target.previous, cutoff, sections.get("rotation", {}))
        except observe.EvidenceError:
            raise
        except Exception:
            logger.exception("正式晨报核验失败 %s", day)
            sections["brief_check"] = {"status": "unavailable", "reason": "晨报核验资料读取失败"}
    gaps = _pending(sections, coverage)
    return {"schema_version": PUBLIC_REVIEW_SCHEMA, "trade_date": str(day), "market_as_of": str(day),
            "baseline_as_of": str(target.previous), "mode": target.mode, "known_at": cutoff.isoformat(),
            "calendar_source": calendar.source, "status": "waiting" if gaps else "ready", "coverage": coverage,
            "reason": "、".join(gap["reason"] for gap in gaps) or None,
            "sections": {kind: sections[kind] for kind in selection}, "pending": gaps}


def _display_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每个状态取一条，保留 1 日和 5 日排行第一及有效资金代表。"""
    chosen = [next((row for row in rows if signal in row["signals"]), None) for signal in ROTATION_SIGNALS]
    chosen.extend(next((row for row in rows if row["windows"][i]["price_rank"] == 1), None) for i in (0, 1))
    if not any(chosen):
        chosen.extend(row for row in rows if any(window["net_inflow_cny"] is not None for window in row["windows"]))
    return list({row["board_id"]: row for row in chosen if row}.values())[:4]


def _project(report: dict[str, Any], selection: tuple[str, ...], names: tuple[str, ...], *, full: bool) -> dict[str, Any]:
    """给模型投影入选板块、结构化指标和固定链接。"""
    result = dict(report, sections={k: deepcopy(report["sections"][k]) for k in selection if k in report["sections"]})
    rotation = result["sections"].get("rotation")
    groups = (rotation.get("data") or {}).get("groups", {}) if rotation else {}
    pool = [row for scope in groups.values() for row in scope["rows"]]
    if names and not pool:
        pool = (result["sections"].get("brief_check", {}).get("data") or {}).get("items", [])
    selected: set[str] = set()
    gaps = []
    for name in names:
        key = sector_name_key(name).removesuffix("概念")
        matches = {row["board_id"]: row for row in pool if key in {
            sector_name_key(str(value)).removesuffix("概念")
            for value in (row.get("name"), row.get("board_id"), row.get("code")) if value
        }}
        if len(matches) == 1:
            selected.update(matches)
        else:
            gaps.append({"input": name, "reason": "板块名称存在歧义" if matches else "该日无可核验的同名板块",
                         "candidates": [{key: row[key] for key in ("board_id", "name", "group")}
                                        for row in matches.values()]})
    for scope in groups.values():
        if names:
            scope["rows"] = [row for row in scope["rows"] if row["board_id"] in selected]
        elif not full:
            scope["rows"] = _display_rows(scope["rows"])
    if names and (brief := (result["sections"].get("brief_check") or {}).get("data")):
        brief["items"] = [row for row in brief["items"] if row["board_id"] in selected]
    if not full:
        if market := result["sections"].get("market"):
            for key in ("data", "previous"):
                if (facts := market.get(key)) and "breadth" in facts:
                    facts["breadth"] = facts["breadth"][-1:]
        if "brief_check" in selection and len(selection) > 1 and not names:
            brief = (result["sections"].get("brief_check") or {}).get("data")
            if brief and brief["items"]:
                items = brief["items"]
                brief["matched_count"] = len(items)
                representatives: dict[str, dict[str, Any]] = {}
                for item in items:
                    representatives.setdefault(item["stage"], item)
                brief["items"] = list(representatives.values())
                for scope in groups.values():
                    scope["rows"] = scope["rows"][:3]
        for scope in groups.values():
            for row in scope["rows"]:
                for window in row["windows"]:
                    window.pop("fund_evidence_link", None)
                    if window.get("evidence_link") == row.get("evidence_link"):
                        window.pop("evidence_link", None)
    if gaps:
        result["unresolved"] = gaps
    return result


def read_post_market_review(*, trade_date: str = "", sections: list[str] | None = None,
                            board_names: list[str] | None = None, known_at: str = "",
                            full: bool = False) -> dict[str, Any]:
    """只读公开复盘和已核验同日分项，可按目标时点重放。"""
    selection = tuple(sections) if sections is not None else REPORT_SECTIONS if full else DEFAULT_SECTIONS
    if not selection or len(selection) != len(set(selection)) or not set(selection) <= set(REPORT_SECTIONS):
        raise ValueError("复盘分项须为 market、rotation、brief_check 或 events")
    if board_names is not None and (not isinstance(board_names, list) or not 1 <= len(board_names) <= 4
            or any(not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 for name in board_names)):
        raise ValueError("复盘可指定一至四个板块名称")
    now = _now()
    cutoff = datetime.fromisoformat(known_at) if known_at else now
    if cutoff.utcoffset() is None or cutoff > now:
        raise ValueError("复盘可见时点须带时区且已到达")
    cutoff = cutoff.astimezone(BEIJING)
    day = date.fromisoformat(trade_date) if trade_date else None
    calendar = None
    if day is None:
        calendar = get_calendar().verified_days()
        if not calendar.days or not calendar.days[0] <= cutoff.date() <= calendar.days[-1]:
            raise ValueError("交易日历未覆盖所选时点")
        day = max((session for session in calendar.days if session < cutoff.date() or
                   (session == cutoff.date() and cutoff.time() >= POSTCLOSE_START)), default=None)
        if day is None:
            raise ValueError("交易日历未覆盖最近已收盘的交易日")
    elif str(day) != trade_date:
        raise ValueError("复盘日期应为 YYYY-MM-DD")
    if day > cutoff.date() or (day == cutoff.date() and cutoff.time() < POSTCLOSE_START):
        return {"trade_date": str(day), "status": "unavailable", "reason": "所选时点该交易日尚未收盘", "report": None}
    archive = read_public_review_archive(day, cutoff)
    if archive and archive["status"] == "archived":
        return {**archive, "report": _project(archive["report"], selection, tuple(board_names or ()), full=full)}
    calendar = calendar or get_calendar().verified_days()
    report = _build_report(day, cutoff, calendar, selection, archive["report"] if archive else None,
                           strict_timing=bool(known_at))
    status = "legacy" if archive and not report["pending"] else "waiting"
    report.update(status=status, reason=report.get("reason") or (
        "该日保留旧版市场归档" if status == "legacy" else "同日公开复盘尚未正式归档"
    ))
    if archive:
        report["legacy_generated_at"] = archive["report"].get("generated_at")
    return {"trade_date": str(day), "status": status,
            "report": _project(report, selection, tuple(board_names or ()), full=full)}


def generate_review_report(day: date, *, now: datetime | None = None,
                           calendar: VerifiedTradingDays | None = None,
                           defer_on_rotation_gap: bool = False) -> dict[str, Any]:
    """后台可按真实轮动缺口延后取证，正式归档和显式重算仍核验完整分项。"""
    cutoff = (now or _now()).astimezone(BEIJING)
    calendar = calendar or get_calendar().verified_days()
    checked_rotation = None
    if defer_on_rotation_gap:
        check = _build_report(day, cutoff, calendar, ("rotation",))
        checked_rotation = check["sections"]["rotation"]
        # 分项读取异常没有已核实的板块窗口，仍须读取其他证据并保留异常说明。
        if check["pending"] and (checked_rotation.get("data") or {}).get("groups"):
            return {"trade_date": str(day), "status": "waiting", "saved": False, "report": check}
    report = _build_report(day, cutoff, calendar, REPORT_SECTIONS, checked_rotation=checked_rotation)
    if report["status"] != "ready":
        return {"trade_date": str(day), "status": "waiting", "saved": False, "report": report}
    report["generated_at"] = _now().isoformat()
    return save_review_archive(day, report)
