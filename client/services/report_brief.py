"""用上一交易日的公开行情和轮动归档生成盘前晨报。"""
from dataclasses import asdict
from datetime import date, datetime
import logging
from typing import Any

from client.services.report_analysis import analyze
from client.services.report_brief_archive import read_brief_archive, read_formal_brief
from client.services.report_brief_rotation import GROUP_LABELS, read_brief_rotation
from client.services.report_dates import BEIJING, resolve_report_date, session_coverage
from client.services.report_market_data import load_analysis_input, recalculate_brief_market
from client.services.trading_calendar import VerifiedTradingDays, get_calendar

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(BEIJING)


def build_historical_brief(day: date, now: datetime, calendar: VerifiedTradingDays) -> dict[str, Any]:
    """回算公开行情和明确截止日的轮动归档，形成可保存的历史快照。"""
    result = recalculate_brief_market(day, now, calendar)
    analysis = result.pop("analysis")
    rotation = read_brief_rotation(date.fromisoformat(result["market_as_of"]), now)
    return {**result, "market": analysis["market"] if analysis else None, "rotation": rotation}


def build_report_brief(day: date | None = None, *, include_picks: bool = True) -> dict[str, Any]:
    """正式生成固定开始时点，历史读取保留已冻结的公共证据。"""
    started = _now()
    day = day or started.date()
    calendar = get_calendar().verified_days()
    target = resolve_report_date(day, "brief", started, calendar)
    if (frozen := read_formal_brief(day, started)) is not None:
        if frozen["market_as_of"] != str(target.market_as_of):
            raise ValueError("正式晨报的行情截点与上一交易日不一致")
        if target.mode == "formal" and include_picks and "picks" not in frozen:
            from client.services.morning_brief import neutral_multifactor

            try:
                frozen["picks"] = neutral_multifactor(frozen["market_as_of"])
            except Exception as exc:
                frozen["picks"] = {"error": "研究候选读取失败"}
                logger.warning("晨报研究候选读取失败：%s", exc)
        return frozen
    if target.mode == "market_recalculation":
        archived = read_brief_archive(day)
        if archived is None:
            return build_historical_brief(day, started, calendar)
        if archived["market_as_of"] != str(target.market_as_of):
            raise ValueError("历史晨报行情截点与上一交易日不一致")
        if "rotation" not in archived:
            rotation = read_brief_rotation(target.market_as_of, started)
            return {**archived, "rotation": {**rotation, "supplemented": True}}
        return archived

    inputs = load_analysis_input(calendar.through(target.market_as_of), known_by=started)
    coverage = session_coverage(inputs.days, target.market_as_of, inputs.counts)
    reason = ("read_failed" if "counts" in inputs.failures else coverage.reason
              or ("missing_previous" if not inputs.counts.get(target.previous) else None))
    report: dict[str, Any] = {
        "trade_date": str(day), "market_as_of": str(target.market_as_of), "mode": target.mode,
        "calendar_source": calendar.source, "coverage": asdict(coverage),
        "status": "unavailable" if reason else "available", "reason": reason,
        "rotation": read_brief_rotation(target.market_as_of, started),
    }
    if reason is None:
        report["market"] = analyze(inputs, target.market_as_of).public()["market"]
    if reason is None and include_picks:
        from client.services.morning_brief import neutral_multifactor

        try:
            report["picks"] = neutral_multifactor(str(target.market_as_of), industry_of=inputs.industry)
        except Exception as exc:
            report["picks"] = {"error": "研究候选读取失败"}
            logger.warning("晨报研究候选读取失败：%s", exc)

    finished = _now()
    if resolve_report_date(day, "brief", finished, calendar).mode != "formal":
        return build_historical_brief(day, finished, calendar)
    return {**report, "generated_at": finished.isoformat()}


def render_report_brief(report: dict[str, Any], *, limit_per_stage: int | None = None, evidence_links: bool = False) -> str:
    """按同一份归档分类生成晨报正文。"""
    formal = report["mode"] == "formal"
    title = "盘前晨报" if formal else "盘前行情回算"
    lines = [f"**{report['trade_date']} {title}**", f"行情截至 {report['market_as_of']}"]
    market = report.get("market") or {}
    benchmark = [f"{window} 日 {market[f'r{window}']['value']:+.2f}%" for window in (1, 5)
                 if (market.get(f"r{window}") or {}).get("value") is not None]
    if benchmark:
        lines.append("沪深 300 · " + " · ".join(benchmark))
    if report["status"] == "unavailable":
        lines.append("市场行情证据尚未就绪。")
    if rotation := report.get("rotation"):
        if rotation["trade_date"] != report["market_as_of"]:
            raise ValueError("晨报轮动归档与上一交易日不一致")
        lines.append(f"\n**板块轮动 · {rotation['trade_date']} 日终**")
        if rotation.get("known_at"):
            lines.append(f"证据截点 {rotation['known_at'][:16].replace('T', ' ')}（北京时间）")
        if rotation["status"] == "unavailable":
            lines.append(rotation["reason"])
        else:
            for group, source in rotation["groups"].items():
                label = GROUP_LABELS[group]
                if source["version"]:
                    lines.append(f"{label} · 收益 {source['version']} · 主力资金 {source['fund_version'] or '待核验'}")
                if coverage := source.get("coverage"):
                    lines.append(f"{label}状态已核验 {coverage['states_observed']}/{coverage['board_count']} 个")
                if source["reason"]:
                    lines.append(f"{label} · {source['reason']}")
            for stage in rotation["stages"]:
                lines.append(f"\n**{stage['label']} · 已识别 {stage['matched_count']} 个**\n")
                for board in stage["boards"][:limit_per_stage]:
                    changes = [f"{label} {value:+.2f}%" if value is not None else f"{label}待核验"
                               for label, value in (("1 日", board["return_1d_pct"]), ("5 日", board["return_pct"]))]
                    amount = board["net_inflow_cny"]
                    flow = (f"5 日主力净额 {amount / 100_000_000:+.2f} 亿元" if amount is not None
                            else f"主力净额待核验（{board['fund_observed_days']}/5 日）")
                    name = board["name"]
                    if evidence_links:
                        label = name.replace("[", "［").replace("]", "］")
                        name = f"[{label}](<{board['evidence_link']}>)"
                    lines.append("- " + " · ".join((name, *changes, flow, board["duration"], board["price_flow"])))
                if stage["boards"]:
                    lines.append("\n" + stage["basis"])
                    if formal:
                        lines.append(stage["watch"])
                else:
                    lines.append("已核验范围内暂无符合条件的板块。")
    return "\n".join(lines)


def push_report_brief(report: dict[str, Any]) -> dict[str, Any]:
    """保留旧调用的结果格式，明确返回渠道弃用原因。"""
    from client.feishu import RETIRED_REASON
    return {"pushed": 0, "date": report.get("trade_date"), "reason": RETIRED_REASON}
