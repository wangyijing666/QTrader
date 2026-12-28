"""在实际交易时段记录报价延迟和闭合分钟的首次可读时点。"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from math import ceil
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from pymysql.err import MySQLError

from client.services.market_public_quotes import sina_quotes, tencent_quotes
from client.services.market_quote_time import BEIJING, quote_context, quote_timestamp, trading_segment
from client.services.market_read_budget import MarketReadError, read_public_capability, within_read_budget
from client.services.qmt_shared_source import QmtSharedSource
from client.services.readonly_intraday import expected_minutes, read_intraday
from client.services.readonly_quotes import PRIMARY, _checked
from client.services.trading_calendar import TradingCalendar, get_calendar

QUOTE_CODES = ("600519.SH", "399001.SZ", "399006.SZ", "510300.SH", "113052.SH")
MINUTE_CODES = ("399001.SZ", "399006.SZ", "600519.SH")


def summarize_quotes(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """按来源汇总同一连续竞价段的报价年龄，另记无效样本状态。"""
    excluded = {row["source"] for row in rows if row.get("reason_code") == "source_excluded"}
    statuses: dict[str, Counter[str]] = defaultdict(Counter)
    delays: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        source = row["source"]
        statuses[source][row["status"]] += 1
        if row["market_open"] is not True or source in excluded:
            continue
        checked = quote_timestamp(row["checked_at"])
        as_of = quote_timestamp(row.get("as_of"))
        segment = trading_segment(checked) if checked else None
        if checked and as_of and segment and as_of <= checked and trading_segment(as_of) == segment:
            delays[source].append((checked - as_of).total_seconds())

    summary = {}
    for source, counts in statuses.items():
        ordered = sorted(delays[source])
        p95 = round(ordered[ceil(len(ordered) * 0.95) - 1], 3) if ordered else None
        summary[source] = {"valid_samples": len(ordered), "p95_seconds": p95,
                           "excluded": source in excluded, "statuses": dict(counts)}
    return summary


def first_observed_minutes(quality: list[dict[str, Any]], started_at: datetime) -> list[dict[str, Any]]:
    """按原始来源去重，记录采样窗口内新闭合的有效分钟。"""
    start = started_at.astimezone(BEIJING)
    excluded = {name for report in quality for name, result in report.get("sources", {}).items()
                if result.get("reason_code") == "source_excluded"}
    first: dict[tuple[str, str, datetime], datetime] = {}
    for report in quality:
        if report.get("trade_date") != start.date().isoformat() or trading_segment(start) is None:
            continue
        polled = quote_timestamp(report.get("checked_at"))
        if polled is None or trading_segment(polled) != trading_segment(start):
            continue
        halts = tuple(
            (datetime.fromisoformat(interval["start"]), datetime.fromisoformat(interval["resume"]))
            for interval in report.get("halt_intervals", ())
        )
        expected = expected_minutes(start.date(), polled, halts)
        for source, result in report.get("sources", {}).items():
            checked = quote_timestamp(result.get("checked_at"))
            if source in excluded or result["status"] != "available" or checked is None or checked < polled:
                continue
            price = result["price"]
            if not price["valid"]:
                continue
            missing = set(price["missing"])
            for moment in expected:
                closed = datetime.combine(start.date(), time(int(moment[:2]), int(moment[2:])), BEIJING)
                if closed > start and moment not in missing:
                    key = (report["code"], source, closed)
                    first[key] = min(first.get(key, checked), checked)
    return [{
        "code": code, "source": source, "minute_ended_at": ended.isoformat(),
        "first_observed_at": observed.isoformat(),
        "delay_seconds": round((observed - ended).total_seconds(), 3),
    } for (code, source, ended), observed in sorted(first.items())]


def _sample_quotes(source: QmtSharedSource, calendar: TradingCalendar) -> list[dict[str, Any]]:
    """逐源读取真实快照，复用只读行情的标的、价格和时效判断。"""
    codes = list(QUOTE_CODES)

    def qmt(codes: list[str], timeout: float) -> dict[str, dict]:
        if not source.quote_enabled:
            raise MarketReadError("qmt_disabled")
        if not source.check_connection():
            raise MarketReadError("quote_source_unavailable")
        return source.read_native_quotes(codes, timeout)

    rows = []
    for name, provider in ((PRIMARY, qmt), ("tencent", tencent_quotes), ("sina", sina_quotes)):
        def read() -> dict[str, dict]:
            return within_read_budget(lambda: provider(codes, 3.5), 3.5)

        reason = None
        try:
            values = read() if name == PRIMARY else read_public_capability(name, "quotes", read)
        except MarketReadError as error:
            values, reason = {}, error.reason
        except (OSError, RuntimeError, ValueError, MySQLError):
            values, reason = {}, "source_unavailable"
        context = quote_context(datetime.now(BEIJING), calendar)
        for code in codes:
            item, issue = _checked(values.get(code), code, name, context)
            if item is None:
                rows.append({"code": code, "source": name, **context,
                             "status": "source_unavailable" if reason else "missing", "reason_code": reason or issue})
                continue
            keys = ("code", "source", "status", "as_of", "source_updated_at", "checked_at", "market_open", "reason_code")
            rows.append({key: item[key] for key in keys if key in item})
    return rows


def measure_market(source: QmtSharedSource, day: date, *, duration_seconds: int = 300,
                   interval_seconds: int = 15) -> dict[str, Any]:
    """有限次读取并报告报价原始样本、统计、分钟首见与逐源覆盖。"""
    started = datetime.now(BEIJING)
    calendar = get_calendar()
    segment = trading_segment(started)
    if started.date() != day:
        raise ValueError("采样日须为当前北京时间日期")
    if duration_seconds < 0 or interval_seconds <= 0:
        raise ValueError("采样时长不得为负，采样间隔必须大于零")
    if duration_seconds and quote_context(started, calendar)["market_open"] is not True:
        raise ValueError("连续采样须在已核验的交易时段内开始")
    begin = monotonic()
    quote_rows, minute_rows, rounds = [], [], []
    while True:
        rounds.append(datetime.now(BEIJING).isoformat())
        quote_rows.extend(_sample_quotes(source, calendar))
        for code in MINUTE_CODES:
            _, quality = read_intraday(source, code, day, diagnose=True)
            minute_rows.append(quality)
        elapsed = monotonic() - begin
        delay = interval_seconds - elapsed % interval_seconds
        if elapsed + delay >= duration_seconds:
            break
        sleep(delay)
        if trading_segment(datetime.now(BEIJING)) != segment:
            break
    return {
        "trade_date": day.isoformat(), "started_at": started.isoformat(),
        "finished_at": datetime.now(BEIJING).isoformat(), "interval_seconds": interval_seconds,
        "round_started_at": rounds, "quotes": summarize_quotes(quote_rows), "quote_samples": quote_rows,
        "minute_first_observations": first_observed_minutes(minute_rows, started),
        "minute_samples": minute_rows, "latest_minute_quality": minute_rows[-len(MINUTE_CODES):],
    }


def main() -> int:
    """使用现有 QMT 控制端，输出指定窗口的单份实测报告。"""
    parser = argparse.ArgumentParser(description="输出 Spec 114 报价和分钟实测资料")
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="北京时间日期")
    parser.add_argument("--seconds", type=int, default=300, help="采样时长，零表示只读取一次")
    parser.add_argument("--interval", type=int, default=15, help="采样启动间隔（秒）")
    parser.add_argument("--start-at", type=time.fromisoformat, help="北京时间，指定时点启动全新的采样进程")
    parser.add_argument("--output", type=Path, help="另存 UTF-8 实测报告，已有文件会保留")
    parser.add_argument("--qmt-settings", type=Path, help="从现有 QTrader 工作树的 client/settings.yaml 只读取数配置")
    args = parser.parse_args()
    if args.seconds < 0 or args.interval <= 0:
        parser.error("采样时长不得为负，采样间隔必须大于零")
    if args.output and args.output.exists():
        parser.error("报告路径已有文件，请指定新的路径")
    if args.qmt_settings and not args.qmt_settings.is_file():
        parser.error("指定的 QMT 配置文件不存在")
    if args.start_at is not None:
        if args.start_at.tzinfo is not None:
            parser.error("采样时点请使用北京时间 HH:MM 或 HH:MM:SS")
        planned = datetime.combine(args.date, args.start_at, BEIJING)
        delay = (planned - datetime.now(BEIJING)).total_seconds()
        if delay < 0:
            parser.error("指定采样开始时间已过")
        while delay > 0:
            sleep(min(delay, 60.0))
            delay = (planned - datetime.now(BEIJING)).total_seconds()
        remaining = args.seconds
        if remaining:
            deadline = planned + timedelta(seconds=remaining)
            remaining = ceil((deadline - datetime.now(BEIJING)).total_seconds())
            if remaining <= 0:
                parser.error("已错过指定采样窗口")
        command = [
            sys.executable, "-m", "demo._verify_spec114_market", "--date", args.date.isoformat(),
            "--seconds", str(remaining), "--interval", str(args.interval),
        ]
        if args.output:
            command.extend(["--output", str(args.output)])
        if args.qmt_settings:
            command.extend(["--qmt-settings", str(args.qmt_settings)])
        return subprocess.run(command, check=False).returncode

    config = None
    if args.qmt_settings:
        import yaml

        settings = yaml.safe_load(args.qmt_settings.read_text(encoding="utf-8")) or {}
        shared = (settings.get("data_source") or {}).get("qmt_shared")
        if not isinstance(shared, dict):
            parser.error("指定配置缺少 data_source.qmt_shared")
        config = dict(shared)
        data_path = Path(config.get("data_path") or "client/logs/qmt_shared_data.jsonl").expanduser()
        config["data_path"] = str(args.qmt_settings.resolve().parent.parent / data_path)
        config["auto_inject"] = False
    source = QmtSharedSource(config)
    try:
        report = measure_market(source, args.date, duration_seconds=args.seconds, interval_seconds=args.interval)
        serialized = json.dumps(report, ensure_ascii=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as output:
                output.write(serialized + "\n")
        print(serialized)
    finally:
        source.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
