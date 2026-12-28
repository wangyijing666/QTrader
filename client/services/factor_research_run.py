"""因子离线任务、不可变输入和按报告号读取或复算。"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
import logging
from math import isfinite
from statistics import fmean
from typing import TYPE_CHECKING, Any, Iterator
from uuid import uuid4

from pymysql.constants import ER
from pymysql.err import ProgrammingError

from client.services.db_pool import execute_query, execute_write, get_conn, transaction
from client.services.factor_research import (
    EXTENDED_FORMULA_VERSION, FACTOR_CATALOG, FACTOR_KEYS, FORMULA_VERSION, HOLDING_DAYS, QFQ_VERSION, SELECTION_FORMULA_VERSION,
    compare_factors, cross_section, evaluate_day, factor_definitions, factor_values, selected_factor_values, summarize_days,
)
from client.services.factor_research_inputs import (
    BAR_FIELDS, DATE_FIELDS, ExtendedPriceHistory, StudyWindow, read_sources, study_window, to_bar,
)
from client.services.factor_selection import screen_factor_values
from client.services.factor_top_comparison import daily_top_comparison, summarize_top_comparison, top_comparison_rules
from client.services.impact_storage import digest, ensure_impact_storage, json_text, local, naive, pack, unpack
from client.services.report_dates import BEIJING
from client.services.tdx_file_parser import DailyBar, apply_qfq

if TYPE_CHECKING:
    from client.services.task_registry import TaskContext

logger = logging.getLogger(__name__)
TASK_KEY = "factor_research"
EXCLUSION_ORDER = ("identity_unknown", "not_a_share", "outside_listing", "existence_unverified", "short_listing",
                   "zero_volume", "bar_missing_or_invalid", "adjustment_unverified")
_RUN_SELECT = ("SELECT run_id,status,reused_run_id,params_json,started_at,archived_at,error,report_json "
               "FROM impact_factor_run ")
_ARCHIVED_RUNS = "WHERE status IN ('ready','partial') AND report_json IS NOT NULL "
_LATEST_ARCHIVE = "ORDER BY archived_at DESC,run_id DESC LIMIT 1"
_REPORT_SCOPES = ("full_catalog", "latest_run", "latest_available")


def reserve_run(params: dict[str, Any]) -> tuple[str, bool]:
    """登记唯一活动请求，能重试进程结束前未落状态的运行。"""
    now = datetime.now(BEIJING)
    definition = study_window(params, now).parameters()
    request_key = digest(definition)
    ensure_impact_storage()
    run_id = uuid4().hex
    stamp = naive(now)
    with transaction(get_conn()) as cur:
        cur.execute(
            "UPDATE impact_factor_run SET status='failed',active_key=NULL,archived_at=%s,error=%s "
            "WHERE active_key=%s AND heartbeat_at<%s",
            (stamp, "任务进程已中断", request_key, stamp - timedelta(minutes=15)),
        )
        inserted = cur.execute(
            "INSERT IGNORE INTO impact_factor_run "
            "(run_id,request_key,active_key,status,params_json,started_at,heartbeat_at) "
            "VALUES (%s,%s,%s,'running',%s,%s,%s)",
            (run_id, request_key, request_key, json_text(definition), stamp, stamp),
        )
        if inserted:
            return run_id, True
        cur.execute("SELECT run_id FROM impact_factor_run WHERE active_key=%s", (request_key,))
        active = cur.fetchone()
        if not active:
            raise RuntimeError("研究任务状态已改变，请重新提交")
        return active[0], False


def _raw_reason(names: tuple[str, ...], rows: dict[str, list], inventory: dict[str, int | None],
                price_index: int) -> str | None:
    """零成交先于行情缺失，严格校验实际使用的原价。"""
    if any((rows[day][4] == 0 if day in rows else inventory.get(day) == 0) for day in names):
        return "zero_volume"
    if any(day not in rows or rows[day][4] <= 0 or not isfinite(rows[day][price_index])
           or rows[day][price_index] <= 0 for day in names):
        return "bar_missing_or_invalid"
    return None


def _candidate(source: dict[str, Any], signal: str) -> tuple[str | None, str | None]:
    """以目标日实际记录或历史日期边界核验证券范围。"""
    if source["kind"] != "a_share":
        return None, "not_a_share" if source["kind"] == "other" else "identity_unknown"
    if source.get("listed_on") and signal < source["listed_on"]:
        return None, "outside_listing"
    if signal in source["bars"]:
        return "tdx_day", None
    if signal in source["inventory"]:
        return "tdx_mysql", None
    if source["first_bar"] and source["first_bar"] <= signal <= source["last_bar"]:
        return "tdx_history_bounds", None
    return None, "existence_unverified"


def _price_snapshot(basis: date, input_hash: str) -> dict[str, str]:
    """生成每种复权基准对同一冻结源的不可变引用。"""
    return {"qfq_version": QFQ_VERSION, "qfq_base_date": str(basis),
            "adjustment_snapshot_id": digest((QFQ_VERSION, str(basis), input_hash))}


def _windows(window: StudyWindow, index: int, input_hash: str) -> dict[str, dict[str, Any]]:
    """先冻结各期限边界，再决定是否具备已收盘的收益终点。"""
    targets = {}
    signal = window.dates[index]
    for h in HOLDING_DAYS:
        enter = window.dates[index + 1] if len(window.dates) > index + 1 else None
        end = window.dates[index + 1 + h] if len(window.dates) > index + 1 + h else None
        status = ("calendar_unverified" if end is None else "out_of_sample_boundary"
                  if signal < window.split <= end else "not_mature" if end > window.closed_through else "eligible")
        targets[str(h)] = {"entry_date": str(enter) if enter else None, "exit_date": str(end) if end else None,
                           "status": status, "adjustment": _price_snapshot(end, input_hash) if status == "eligible" else None}
    return targets


def _adjusted_bars(days: tuple[str, ...], rows: dict[str, list], actions: list[dict]) -> list[DailyBar]:
    """在窗口末日统一冻结开、高、低、收的复权基准。"""
    raw = [to_bar(day, rows[day]) for day in days]
    return apply_qfq(raw, actions, as_of=raw[-1].trade_date) if actions else raw


def _adjusted(days: tuple[str, ...], rows: dict[str, list], actions: list[dict], *, opening: bool) -> list[float]:
    """读取订单标签或核对信号时同一复权基准上的价格。"""
    return [bar.open_price if opening else bar.close_price for bar in _adjusted_bars(days, rows, actions)]


def _iterate_days(window: StudyWindow, sources: dict[str, dict[str, Any]],
                  input_hash: str, observed_at: datetime) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    """按日生成研究截面、收益标签和可复算细节。"""
    keys = window.factor_keys
    catalog_run = keys != FACTOR_KEYS
    extended = window.extended
    comparison = top_comparison_rules(keys) if extended else None
    histories: dict[str, ExtendedPriceHistory] = {}
    for index in range(window.first_index, window.end_index + 1):
        day = window.dates[index]
        signal = day.isoformat()
        names = tuple(map(str, window.dates[index - window.price_days + 1:index + 1]))
        base_names = names[-21:]
        first_next = window.dates[index + 1] if len(window.dates) > index + 1 else None
        targets = _windows(window, index, input_hash)
        signal_cutoff = datetime.combine(first_next, time(9, 30), BEIJING) if first_next else None
        point_in_time = 0
        listing_gaps = 0
        details: dict[str, Any] = {}
        raw_scores: dict[str, dict[str, float]] = {key: {} for key in keys}
        price_eligible: list[str] = []
        exclusions: Counter = Counter()
        evidence: Counter = Counter()
        for code, source in sources.items():
            basis, reason = _candidate(source, signal)
            row = {"candidate_basis": basis, "reason": reason}
            details[code] = row
            if basis is None:
                exclusions[reason] += 1
                continue
            evidence[basis] += 1
            bars, actions, inventory = source["bars"], source["actions"], source["inventory"]
            listing = source.get("listed_on")
            if not listing and (not source["first_bar"] or source["first_bar"] > base_names[0]):
                listing_gaps += 1
                row["listing_evidence_gap"] = True
            reason = ("short_listing" if listing and base_names[0] < listing <= signal
                      else _raw_reason(base_names, bars, inventory, 3))
            if not reason and actions is None:
                reason = "adjustment_unverified"
            if reason:
                row["reason"] = reason
                exclusions[reason] += 1
                continue
            if extended:
                if code not in histories:
                    histories[code] = ExtendedPriceHistory(source)
                extended_prices = histories[code].at(names, day)
                adjusted = extended_prices[:, 3].tolist()
            else:
                prices = _adjusted_bars(names, bars, actions)
                adjusted = [bar.close_price for bar in prices]
            if len(adjusted) < 21 or any(not isfinite(value) or value <= 0 for value in adjusted[-21:]):
                row["reason"] = "adjustment_unverified"
                exclusions["adjustment_unverified"] += 1
                continue
            if extended:
                _, high, low, close, volume, amount = extended_prices.T
                values = screen_factor_values(keys, close, high, low, volume, amount)
            elif catalog_run:
                values = selected_factor_values(keys, adjusted,
                                                amounts=[bars[name][5] for name in names],
                                                highs=[bar.high_price for bar in prices],
                                                lows=[bar.low_price for bar in prices],
                                                volumes=[bars[name][4] for name in names])
            else:
                values = dict(zip(FACTOR_KEYS, factor_values(adjusted)))
            if catalog_run and (missing := [key for key in keys if key not in values]):
                row["factor_gaps"] = missing
            for key, value in values.items():
                raw_scores[key][code] = value
            price_eligible.append(code)
            contemporaneous = bool(signal_cutoff and observed_at < signal_cutoff and basis == "tdx_day")
            row["knowledge"] = "point_in_time" if contemporaneous else "historical_reconstruction"
            point_in_time += contemporaneous
            row["adjusted_closes"] = [None] * (len(names) - len(adjusted)) + adjusted if extended else adjusted
        sections = {key: cross_section(values) for key, values in raw_scores.items()}
        group_sizes = {key: Counter(row["group"] for row in section.values()) for key, section in sections.items()}
        labels: dict[str, dict[str, float]] = {h: {} for h in targets}
        missing_labels: dict[str, Counter] = {h: Counter() for h in targets}
        for code in price_eligible:
            source, row = sources[code], details[code]
            row["factors"] = {key: sections[key].get(code, {"raw": raw_scores[key][code]})
                              for key in keys if code in raw_scores[key]}
            row["labels"] = {}
            for h, target in targets.items():
                status = target["status"]
                label = {"status": status}
                row["labels"][h] = label
                if status == "eligible":
                    pair = (target["entry_date"], target["exit_date"])
                    failure = _raw_reason(pair, source["bars"], source["inventory"], 0)
                    if failure:
                        label["status"] = failure
                    else:
                        prices = _adjusted(pair, source["bars"], source["actions"], opening=True)
                        if min(prices) > 0 and all(map(isfinite, prices)):
                            labels[h][code] = value = prices[1] / prices[0] - 1
                            label.update(status="ready", adjusted_opens=prices, value=value)
                        else:
                            label["status"] = "adjustment_unverified"
                if label["status"] != "ready":
                    missing_labels[h][label["status"]] += 1
        metrics = {}
        for key, scores in sections.items():
            metrics[key] = {h: evaluate_day(scores, pairs, fast=extended) for h, pairs in labels.items()}
            for result in metrics[key].values():
                for group in result["groups"]:
                    group["assigned"] = group_sizes[key][group["group"]]
        n = len(price_eligible)
        summary = {"signal_date": signal, "segment": "out_of_sample" if day >= window.split else "early",
                   "candidate_count": sum(evidence.values()), "candidate_evidence": dict(evidence),
                   "listing_evidence_gaps": listing_gaps,
                   "factor_count": n, "exclusions": {key: exclusions[key] for key in EXCLUSION_ORDER},
                   "knowledge": {"historical_reconstruction": n - point_in_time, "point_in_time": point_in_time,
                                 "signal_cutoff": signal_cutoff.isoformat() if signal_cutoff else None},
                   "factor_window": names, "factor_adjustment": _price_snapshot(day, input_hash),
                   "labels": targets, "label_gaps": {h: dict(counts) for h, counts in missing_labels.items()},
                   "preprocessing": {key: {"count": len(scores),
                                           "reason": None if scores else "mad_or_std_zero_or_missing"}
                                     for key, scores in sections.items()},
                   "metrics": metrics}
        if catalog_run:
            summary["factor_coverage"] = {
                key: {"computed": len(values), "prepared": len(sections[key]), "missing": n - len(values)}
                for key, values in raw_scores.items()
            }
            summary["factor_correlations"] = compare_factors(sections, fast=extended)
        if comparison:
            summary["selection_comparison"] = daily_top_comparison(raw_scores, sources, day, labels, targets, comparison)
        yield signal, summary, details


def _summaries(days: list[dict[str, Any]], keys: tuple[str, ...] = FACTOR_KEYS) -> tuple[list[dict[str, Any]], str]:
    """按固定样本分段汇总各所选因子、期限和截面统计。"""
    result = []
    for factor in keys:
        for holding in HOLDING_DAYS:
            h = str(holding)
            for name in ("early", "out_of_sample"):
                eligible = [row for row in days if row["segment"] == name and row["labels"][h]["status"] == "eligible"]
                aggregate = summarize_days([row["metrics"][factor][h] for row in eligible])
                any_value = aggregate["ic_days"] or any(g["days"] for g in aggregate["groups"])
                fully_ready = aggregate["icir"] is not None and aggregate["spread_days"] and all(
                    group["days"] for group in aggregate["groups"])
                result.append({"factor_key": factor, "holding_days": holding, "segment": name,
                               "status": "ready" if fully_ready else "partial" if any_value else "no_metrics",
                               "overlapping_windows": holding > 1,
                               "effective_dates": [row["signal_date"] for row in eligible
                                                   if row["metrics"][factor][h]["paired"]],
                               "boundary_days": sum(row["segment"] == name and row["labels"][h]["status"] ==
                                                    "out_of_sample_boundary" for row in days), **aggregate})
    status = ("ready" if all(row["status"] == "ready" for row in result) else
              "partial" if any(row["status"] != "no_metrics" for row in result) else "no_metrics")
    return result, status


def _catalog_summary(days: list[dict[str, Any]], keys: tuple[str, ...]) -> dict[str, Any]:
    """汇总所选因子的覆盖和样本外等权秩相关。"""
    counts = {
        key: {field: sum(row["factor_coverage"][key][field] for row in days)
              for field in ("computed", "prepared", "missing")}
        for key in keys
    }
    by_pair = defaultdict(list)
    for row in days:
        if row["segment"] == "out_of_sample":
            for pair in row["factor_correlations"]:
                by_pair[pair["left"], pair["right"]].append(pair)
    pairs = []
    for (left, right), comparisons in by_pair.items():
        valid = [row for row in comparisons if row["rank_correlation"] is not None]
        pairs.append({"left": left, "right": right, "days": len(valid),
                      "paired": sum(row["paired"] for row in valid),
                      "rank_correlation": fmean(row["rank_correlation"] for row in valid) if valid else None})
    return {"factor_coverage": counts, "factor_correlations": pairs}


def _input_manifest(window: StudyWindow, sources: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """只把实际使用到的日历、成熟状态、参数和数据写入版本摘要。"""
    end = min(window.closed_through, window.dates[min(len(window.dates) - 1, window.end_index + 11)])
    manifest = {"calendar": [str(day) for day in window.dates[window.first_index - window.price_days + 1:window.end_index + 12]],
                "closed_through": str(end), "parameters": window.parameters()}
    checksum = sha256(json_text(manifest).encode())
    for code, payload in sources.items():
        checksum.update(json_text((code, payload)).encode())
    return manifest, checksum.hexdigest()


def _finish_run(cur: Any, run_id: str, status: str, *, report: dict[str, Any] | None = None,
                input_hash: str | None = None, reused: str | None = None) -> None:
    """一次事务中发布规范报告编号和所有冻结输入。"""
    cur.execute("UPDATE impact_factor_run SET status=%s,active_key=NULL,input_hash=%s,archived_at=%s,"
                "report_json=%s,reused_run_id=%s WHERE run_id=%s AND status='running'",
                (status, input_hash, naive(datetime.now(BEIJING)), json_text(report) if report else None, reused, run_id))
    if cur.rowcount != 1:
        raise RuntimeError("活动研究报告已失效")


def run_research(ctx: TaskContext) -> dict[str, Any]:
    """由任务中心采集已有行情，计算并事务发布报告。"""
    run_id = ctx.params["factor_run_id"]
    try:
        ctx.set_phase("freezing_inputs")
        cutoff = datetime.now(BEIJING)
        window = study_window({field: ctx.params[field] for field in (*DATE_FIELDS, "factor_keys")
                               if field in ctx.params}, cutoff)
        sources = read_sources(window, cutoff)
        observed_at = datetime.now(BEIJING)
        manifest, input_hash = _input_manifest(window, sources)
        existing = execute_query(
            "SELECT run_id,status FROM impact_factor_run WHERE request_key=%s AND input_hash=%s",
            (digest(window.parameters()), input_hash),
        )
        if existing:
            prior = existing[0]
            with transaction(get_conn()) as cur:
                _finish_run(cur, run_id, prior["status"], reused=prior["run_id"])
            return {"run_id": prior["run_id"], "status": prior["status"], "reused": True}
        if ctx.check_cancel():
            raise InterruptedError("研究任务已停止")
        ctx.set_phase("computing_factors")
        ctx.log(f"冻结 {len(sources)} 个证券记录，计算 {len(window.signals)} 个信号日")
        execute_write("UPDATE impact_factor_run SET heartbeat_at=%s WHERE run_id=%s",
                      (naive(datetime.now(BEIJING)), run_id))
        days: list[dict[str, Any]] = []
        with transaction(get_conn()) as cur:
            cur.executemany("INSERT INTO impact_factor_input (run_id,stock_code,payload) VALUES (%s,%s,%s)",
                            [(run_id, code, pack(payload)) for code, payload in sources.items()])
            for signal, summary, details in _iterate_days(window, sources, input_hash, observed_at):
                if ctx.check_cancel():
                    raise InterruptedError("研究任务已停止")
                cur.execute("INSERT INTO impact_factor_day (run_id,signal_date,summary_json,payload) VALUES (%s,%s,%s,%s)",
                            (run_id, signal, json_text(summary), pack(details)))
                execute_write("UPDATE impact_factor_run SET heartbeat_at=%s WHERE run_id=%s",
                              (naive(datetime.now(BEIJING)), run_id))
                days.append(summary)
                ctx.set_file_progress(len(days), len(window.signals))
            metrics, status = _summaries(days, window.factor_keys)
            report = {"run_id": run_id, "status": status, "parameters": window.parameters(),
                      "captured_at": cutoff.isoformat(), "input_observed_at": observed_at.isoformat(),
                      "input_version": input_hash, "frozen_input": manifest,
                      "coverage": {"scanned_codes": len(sources), "signal_days": len(days),
                                   "candidate_observations": sum(row["candidate_count"] for row in days),
                                   "factor_observations": sum(row["factor_count"] for row in days)},
                      "metrics": metrics, "daily": days}
            if window.factor_keys != FACTOR_KEYS:
                report.update(_catalog_summary(days, window.factor_keys))
            if comparison := manifest["parameters"].get("top_comparison"):
                report["selection_comparison"] = summarize_top_comparison(days, comparison)
            _finish_run(cur, run_id, status, report=report, input_hash=input_hash)
        return {"run_id": run_id, "status": status, "input_version": input_hash}
    except Exception as error:
        logger.exception("因子研究失败 %s", run_id)
        execute_write("UPDATE impact_factor_run SET status='failed',active_key=NULL,archived_at=%s,error=%s "
                      "WHERE run_id=%s AND status='running'",
                      (naive(datetime.now(BEIJING)), str(error)[:300], run_id))
        raise


def _run_row(run_id: str, report_scope: str) -> dict[str, Any] | None:
    """定位用户指定的报告、最近提交的任务或满足覆盖条件的归档。"""
    if run_id:
        if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
            raise ValueError("报告编号无效")
        rows = execute_query(_RUN_SELECT + "WHERE run_id=%s", (run_id,))
    elif report_scope == "latest_run":
        rows = execute_query(_RUN_SELECT + "ORDER BY started_at DESC,run_id DESC LIMIT 1")
    elif report_scope == "full_catalog":
        keys = tuple(factor.key for factor in FACTOR_CATALOG)
        placeholders = ",".join(["%s"] * len(keys))
        # 完整归档已有全部指标。部分归档还须逐项核验样本外覆盖。
        rows = execute_query(
            _RUN_SELECT + _ARCHIVED_RUNS +
            "AND JSON_CONTAINS(params_json,%s,'$.factor_keys') "
            "AND (status='ready' OR (SELECT COUNT(DISTINCT m.factor_key) "
            "FROM JSON_TABLE(impact_factor_run.report_json,'$.metrics[*]' COLUMNS ("
            "factor_key VARCHAR(64) PATH '$.factor_key', sample_segment VARCHAR(16) PATH '$.segment', "
            "metric_status VARCHAR(16) PATH '$.status')) AS m "
            "WHERE m.sample_segment='out_of_sample' AND m.metric_status IN ('ready','partial') "
            f"AND m.factor_key IN ({placeholders}))=%s) " + _LATEST_ARCHIVE,
            (json_text(keys), *keys, len(keys)),
        )
    else:
        rows = execute_query(_RUN_SELECT + _ARCHIVED_RUNS + _LATEST_ARCHIVE)
    if not rows:
        return None
    row = rows[0]
    if not row["reused_run_id"]:
        return row
    archived = execute_query(_RUN_SELECT + "WHERE run_id=%s", (row["reused_run_id"],))
    return {**archived[0], "task_run_id": row["run_id"], "task_started_at": row["started_at"]} if archived else None


def read_research(run_id: str = "", signal_date: str = "", stock_code: str = "", *,
                  report_scope: str = "latest_available") -> dict[str, Any]:
    """读取报告、固定日摘要或单只证券的原价与复权明细。"""
    if report_scope not in _REPORT_SCOPES:
        raise ValueError("报告范围须为 full_catalog、latest_run 或 latest_available")
    try:
        row = _run_row(run_id, report_scope)
    except ProgrammingError as error:
        if error.args[0] != ER.NO_SUCH_TABLE:
            raise
        return {"status": "no_report", "run_id": run_id or None, "reason": "研究归档尚未创建"}
    if not row:
        reason = "没有可读的研究报告"
        if not run_id and report_scope == "full_catalog":
            reason = "没有覆盖全部目录因子且每项均有样本外指标的归档"
        elif not run_id and report_scope == "latest_run":
            reason = "没有已提交的因子研究任务"
        return {"status": "no_report", "run_id": run_id or None, "reason": reason}
    run_id = row["run_id"]
    report = json.loads(row["report_json"]) if row["report_json"] else {
        "run_id": run_id, "status": row["status"], "parameters": json.loads(row["params_json"]),
        "reason": row["error"], "started_at": local(row["started_at"]).isoformat()}
    report["evidence_link"] = f"/impact-factors?view=research&run_id={run_id}"
    if "task_run_id" in row:
        report.update(task_run_id=row["task_run_id"], task_started_at=local(row["task_started_at"]).isoformat())
    if not signal_date and not stock_code:
        return report
    if date.fromisoformat(signal_date).isoformat() != signal_date:
        raise ValueError("信号日期需要为 YYYY-MM-DD")
    fields = "summary_json,payload" if stock_code else "summary_json"
    day = execute_query(f"SELECT {fields} FROM impact_factor_day WHERE run_id=%s AND signal_date=%s",
                        (run_id, signal_date))
    if not day:
        return {"run_id": run_id, "status": report["status"], "reason": "报告内没有该信号日"}
    summary = json.loads(day[0]["summary_json"])
    output = {"run_id": run_id, "status": report["status"], "signal": summary,
              "evidence_link": report["evidence_link"] + f"&signal_date={signal_date}"}
    if stock_code:
        code = stock_code.strip().upper()
        item = unpack(day[0]["payload"]).get(code)
        inputs = execute_query("SELECT payload FROM impact_factor_input WHERE run_id=%s AND stock_code=%s",
                               (run_id, code)) if item is not None else []
        if inputs:
            original = unpack(inputs[0]["payload"])
            needed = set(summary["factor_window"])
            needed.update(value for label in summary["labels"].values()
                          for value in (label["entry_date"], label["exit_date"]) if value)
            output["stock"] = {"code": code, **item, "bar_fields": BAR_FIELDS,
                               "raw_bars": {key: original["bars"][key] for key in sorted(needed)
                                            if key in original["bars"]},
                               "source": {k: v for k, v in original.items() if k not in ("bars", "inventory")},
                               "reconstruction_at": report.get("input_observed_at", report["captured_at"])}
            output["evidence_link"] += f"&stock_code={code}"
        else:
            output["stock"] = None
            output["reason"] = "该证券没有冻结明细"
    return output


def read_research_summary(run_id: str, factor_key: str, holding_days: int | None, *,
                          report_scope: str = "", include_groups: bool | None = None) -> dict[str, Any]:
    """为 Action 提供页面同版汇总和覆盖，逐股证据通过报告链接回读。"""
    if not all(isinstance(value, str) for value in (run_id, factor_key, report_scope)):
        raise ValueError("报告编号、因子键和报告范围须为字符串")
    if holding_days is not None and (type(holding_days) is not int or holding_days not in HOLDING_DAYS):
        raise ValueError("持有期限须为 1、5 或 10 个交易日")
    if include_groups is not None and type(include_groups) is not bool:
        raise ValueError("include_groups 须为布尔值")
    if include_groups and not (factor_key or holding_days):
        raise ValueError("查看五组收益需要指定因子或持有期限")

    scope = report_scope or ("latest_available" if factor_key else "full_catalog")
    report = read_research(run_id, report_scope=scope)
    if "metrics" not in report:
        return report
    parameters = report["parameters"]
    keys = parameters["factor_keys"]
    result = {key: report[key] for key in ("run_id", "status", "captured_at", "input_version",
                                          "evidence_link", "coverage")}
    if "task_run_id" in report:
        result.update(task_run_id=report["task_run_id"], task_started_at=report["task_started_at"])
    result["parameters"] = {key: parameters[key] for key in (
        "start_date", "end_date", "out_of_sample_start", "formula_version",
    )}
    result["available_factors"] = {row["key"]: row["name"] for row in (
        parameters["factor_definitions"] if "factor_definitions" in parameters else factor_definitions(keys)
    )}
    if factor_key and factor_key not in keys:
        return {**result, "reason_code": "factor_not_in_report", "reason": "该报告没有检验指定的因子"}

    selected = (factor_key,) if factor_key else keys
    horizons = (holding_days,) if holding_days is not None else HOLDING_DAYS
    segments = ["early", "out_of_sample"] if factor_key else ["out_of_sample"]
    full_overview = not run_id and scope == "full_catalog"
    include_group_returns = include_groups if include_groups is not None else bool(
        factor_key or (holding_days and not full_overview)
    )
    columns = ["holding_days", "segment", "status", "signal_days", "paired", "ic_days", "ic_mean", "icir",
               "icir_reference_only", "spread", "spread_days", "boundary_days"]
    metrics: dict[str, list[list[Any]]] = {key: [] for key in selected}
    for row in report["metrics"]:
        key = row["factor_key"]
        if key not in metrics or row["holding_days"] not in horizons or row["segment"] not in segments:
            continue
        values = [row[column] for column in columns]
        if include_group_returns:
            values.append([group["return"] for group in row["groups"]])
        metrics[key].append(values)
    if include_group_returns:
        columns.append("group_returns")

    exclusions: Counter[str] = Counter()
    label_gaps: dict[str, Counter[str]] = {str(h): Counter() for h in horizons}
    for day in report["daily"]:
        exclusions.update({reason: count for reason, count in day["exclusions"].items() if count})
        for horizon, gaps in label_gaps.items():
            gaps.update(day["label_gaps"].get(horizon, {}))
    result.update(metric_columns=columns, metrics=metrics, segments=segments,
                  overlapping_holding_days=[h for h in horizons if h > 1],
                  exclusions=dict(exclusions), label_gaps={horizon: dict(gaps) for horizon, gaps in label_gaps.items()})
    if "factor_coverage" in report:
        result["factor_coverage"] = {key: report["factor_coverage"][key] for key in selected}
        correlation_columns = ["left", "right", "days", "paired", "rank_correlation"]
        result["correlation_columns"] = correlation_columns
        result["factor_correlations"] = [[pair[column] for column in correlation_columns]
                                         for pair in report["factor_correlations"]
                                         if pair["left"] in selected or pair["right"] in selected]
    if not factor_key and (comparison := report.get("selection_comparison")):
        result["selection_comparison"] = {
            **comparison,
            "summary": [{key: value for key, value in row.items() if key != "effective_dates"}
                        for row in comparison["summary"]
                        if row["holding_days"] in horizons and row["segment"] == "out_of_sample"],
        }
    return result


def recalculate_report(run_id: str) -> dict[str, Any]:
    """用报告内原始输入复算逐日统计，核验归档版本与实际使用的价格。"""
    report = read_research(run_id)
    if "frozen_input" not in report:
        raise ValueError("报告尚未归档")
    if report["parameters"]["formula_version"] not in (FORMULA_VERSION, SELECTION_FORMULA_VERSION, EXTENDED_FORMULA_VERSION):
        raise ValueError("当前程序未装载该归档公式版本")
    run_id = report["run_id"]
    manifest = report["frozen_input"]
    dates = tuple(date.fromisoformat(key) for key in manifest["calendar"])
    params = report["parameters"]
    window = StudyWindow(dates, dates.index(date.fromisoformat(params["start_date"])), dates.index(date.fromisoformat(params["end_date"])),
                         date.fromisoformat(params["out_of_sample_start"]), date.fromisoformat(manifest["closed_through"]),
                         params["calendar_source"], tuple(params["factor_keys"]))
    if window.parameters() != params:
        raise ValueError("当前因子定义或算子版本与冻结报告不一致")
    sources = {row["stock_code"]: unpack(row["payload"]) for row in execute_query(
        "SELECT stock_code,payload FROM impact_factor_input WHERE run_id=%s ORDER BY stock_code", (run_id,))}
    _, checksum = _input_manifest(window, sources)
    if checksum != report["input_version"]:
        raise ValueError("冻结输入版本校验失败")
    days = []
    observed = datetime.fromisoformat(report["input_observed_at"])
    for signal, summary, details in _iterate_days(window, sources, checksum, observed):
        archived = execute_query("SELECT summary_json,payload FROM impact_factor_day WHERE run_id=%s AND signal_date=%s",
                                 (run_id, signal))
        if (not archived or json_text(summary) != json_text(json.loads(archived[0]["summary_json"]))
                or json_text(details) != json_text(unpack(archived[0]["payload"]))):
            raise ValueError(f"{signal} 冻结明细复算不一致")
        days.append(summary)
    summaries, status = _summaries(days, window.factor_keys)
    if summaries != report["metrics"] or status != report["status"]:
        raise ValueError("报告汇总复算不一致")
    if window.factor_keys != FACTOR_KEYS and any(
        report[key] != value for key, value in _catalog_summary(days, window.factor_keys).items()
    ):
        raise ValueError("因子覆盖或比较结果复算不一致")
    if (comparison := params.get("top_comparison")) and report["selection_comparison"] != summarize_top_comparison(days, comparison):
        raise ValueError("选股组合比较复算不一致")
    return {"run_id": run_id, "status": status, "input_version": checksum, "matched_days": len(days)}
