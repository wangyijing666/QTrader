"""Spec 119 行情适用性：冻结信号日指数证据，按原报告样本外逐日截面等权比较。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, time
from decimal import Decimal
from functools import lru_cache
from typing import Any

from client.services.db_pool import execute_query, execute_write
from client.services.factor_research import EXTENDED_FORMULA_VERSION, FACTOR_CATALOG, HOLDING_DAYS, summarize_days
from client.services.factor_research_inputs import DATE_FIELDS
from client.services.factor_research_run import read_research
from client.services.impact_storage import digest, ensure_impact_storage, local, naive, pack, unpack
from client.services.report_analysis import BENCHMARK
from client.services.report_dates import BEIJING

RULE_VERSION = "hs300_close_20d_3pct_v1"
REGIMES = ("up", "flat", "down")
FOCUS = ("reversal_5d", "average_amount_20d")
COMPARISON_SCOPES = ("baseline", "extremes_only", "baseline_without_extremes", "additional", "", "combined_without_extremes")


def classify_signal(signal: str, base: str, prices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """只按两端指数收盘分类，阈值用十进制交叉相乘，保留本机可见性证据。"""
    if base >= signal:
        raise ValueError("指数基准日必须早于信号日")
    earlier, today = prices.get(base, {}), prices.get(signal, {})
    evidence = {"signal_date": signal, "base_date": base, "base_close": earlier.get("close"),
                "close": today.get("close"), "base_available_at": earlier.get("available_at"),
                "available_at": today.get("available_at")}
    if not earlier or not today:
        return {**evidence, "regime": "unknown", "return_20d": None, "knowledge": "missing"}
    start, end = Decimal(str(earlier["close"])), Decimal(str(today["close"]))
    if not all(price.is_finite() and price > 0 for price in (start, end)):
        return {**evidence, "regime": "unknown", "return_20d": None, "knowledge": "missing"}
    move = (end - start) * 100
    bucket = "up" if move >= 3 * start else "down" if move <= -3 * start else "flat"
    cutoff = datetime.combine(datetime.fromisoformat(signal).date(), time(15), BEIJING)
    seen = all(stamp and datetime.fromisoformat(stamp) <= cutoff
               for stamp in (evidence["available_at"], evidence["base_available_at"]))
    return {**evidence, "regime": bucket, "return_20d": float((end - start) / start),
            "knowledge": "point_in_time" if seen else "historical_reconstruction"}


def summarize_bucket(days: list[dict[str, Any]]) -> dict[str, Any]:
    """复用研究报告的日等权统计，另外保留每一组在结合收益前的分配总数。"""
    totals = summarize_days(days)
    for i, group in enumerate(totals["groups"]):
        group["assigned"] = sum(day["groups"][i]["assigned"] for day in days)
    ic, spread = totals["ic_mean"], totals["spread"]
    direction = "mixed"
    if ic is None or spread is None:
        direction = "unavailable"
    elif ic < 0 and spread < 0:
        direction = "reverse"
    elif ic > 0 and spread > 0:
        direction = "positive"
    return {key: totals[key] for key in ("signal_days", "paired", "ic_days", "ic_mean", "groups",
                                         "spread_days", "spread")} | {"direction": direction}


def validate_segments(segments: list[dict[str, Any]]) -> None:
    """报告和收益端点均不得重复；同一报告内部仍保留原持有期的实际观察数。"""
    if not segments:
        raise ValueError("请选择已有的十七因子报告")
    if len({item["run_id"] for item in segments}) != len(segments):
        raise ValueError("样本段报告编号重复")
    ordered = sorted(segments, key=lambda item: item["entry"])
    if any(before["exit"] >= after["entry"] for before, after in zip(ordered, ordered[1:])):
        raise ValueError("样本段之间的收益开盘窗口重叠")


def _freeze_segment(report: dict[str, Any]) -> dict[str, Any]:
    """从冻结日历核对 T−20 与收益端点，只保留原切分中的样本外成熟截面。"""
    params, frozen = report["parameters"], report["frozen_input"]
    calendar = frozen["calendar"]
    split, end = params["out_of_sample_start"], params["end_date"]
    expected = [day for day in calendar if split <= day <= end]
    days = []
    entries, exits = [], []
    for row in report["daily"]:
        signal, labels = row["signal_date"], row["labels"]
        for label in labels.values():
            if label["status"] == "eligible":
                entries.append(label["entry_date"])
                exits.append(label["exit_date"])
        if row["segment"] != "out_of_sample":
            continue
        i = calendar.index(signal)
        if i < 20 or row["factor_window"][-21] != calendar[i - 20] or row["factor_window"][-1] != signal:
            raise ValueError(f"{signal} 的信号日与基准交易日不一致")
        eligible = []
        for h in HOLDING_DAYS:
            label = labels[str(h)]
            if label["status"] != "eligible":
                continue
            if (i + h + 1 >= len(calendar) or label["entry_date"] != calendar[i + 1]
                    or label["exit_date"] != calendar[i + h + 1] or label["exit_date"] > frozen["closed_through"]):
                raise ValueError(f"{signal} 的 {h} 日收益端点与冻结日历不一致")
            eligible.append(str(h))
        days.append({"signal_date": signal, "base_date": calendar[i - 20], "eligible": eligible,
                     "metrics": row["metrics"]})
    if not expected or [day["signal_date"] for day in days] != expected or not entries:
        raise ValueError("样本外信号日或收益边界缺失")
    return {"run_id": report["run_id"], "input_version": report["input_version"],
            "split": split, "end": end, "entry": min(entries), "exit": max(exits), "days": days}


def _study_inputs(run_ids: list[str], selected_at: datetime | None = None) -> dict[str, Any]:
    """读取同口径原报告及指数。指定预登记时点时只接纳随后生成的报告。"""
    if not run_ids or len(set(run_ids)) != len(run_ids):
        raise ValueError("请提供不重复的十七因子报告编号")
    segments, rules = [], {}
    for run_id in run_ids:
        report = read_research(run_id)
        params = report.get("parameters", {})
        if (report.get("status") not in ("ready", "partial") or report.get("run_id") != run_id
                or params.get("formula_version") != EXTENDED_FORMULA_VERSION
                or params.get("factor_keys") != [item.key for item in FACTOR_CATALOG]
                or params.get("holding_days") != list(HOLDING_DAYS)):
            raise ValueError(f"{run_id} 不是可用的完整十七因子归档")
        if selected_at and datetime.fromisoformat(report["captured_at"]) < selected_at:
            raise ValueError("补样报告早于选样清单的冻结时间")
        definition = {key: value for key, value in params.items() if key not in DATE_FIELDS}
        if rules and rules != definition:
            raise ValueError("各段的因子定义、收益标签或预处理口径不一致")
        rules = definition
        segments.append(_freeze_segment(report))
    validate_segments(segments)
    segments.sort(key=lambda item: item["entry"])
    dates = sorted({day[key] for segment in segments for day in segment["days"] for key in ("signal_date", "base_date")})
    marks = ",".join(["%s"] * len(dates))
    quotes = execute_query(
        "SELECT trade_date,close_price,available_at FROM review_index_daily WHERE index_code=%s AND data_source='tdx' "
        f"AND trade_date IN ({marks}) AND close_price>0 AND volume>0 AND amount>0 "
        "AND low_price>0 AND low_price<=LEAST(open_price,close_price) AND high_price>=GREATEST(open_price,close_price)",
        (BENCHMARK, *dates))
    prices = {str(row["trade_date"]): {"close": float(row["close_price"]),
              "available_at": local(row["available_at"]).isoformat() if row["available_at"] else None} for row in quotes}
    return {"rule_version": RULE_VERSION, "benchmark": BENCHMARK, "rules": rules, "segments": segments,
            "index_source": "review_index_daily / 通达信", "prices": prices}


def _save_study(inputs: dict[str, Any]) -> str:
    study_id = digest(inputs)
    ensure_impact_storage()
    execute_write("INSERT INTO impact_factor_regime_study (study_id,archived_at,payload) VALUES (%s,%s,%s) "
                  "ON DUPLICATE KEY UPDATE study_id=study_id", (study_id, naive(datetime.now(BEIJING)), pack(inputs)))
    return study_id


def archive_regime_study(run_ids: list[str]) -> str:
    """从指定、非重叠的十七因子报告冻结一次研究。同内容复用原号，修订另存。"""
    return _save_study(_study_inputs(run_ids))


def archive_downturn_extension(run_ids: list[str], plan: dict[str, Any]) -> str:
    """核对预登记的区间、行情日数和基线，按原版本合并，历史归档保持可独立回读。"""
    if plan.get("policy") != "down_enriched_44_22_v1" or digest(
        {k: v for k, v in plan.items() if k != "selection_id"}
    ) != plan.get("selection_id"):
        raise ValueError("补样选样清单或校验值无效")
    original = _frozen_study(plan["baseline_study"])
    extra = _study_inputs(run_ids, datetime.fromisoformat(plan["preregistered_at"]))
    if original["rules"] != extra["rules"]:
        raise ValueError("补样口径与冻结的基线口径不一致")
    planned = {s["out_of_sample_start"]: s for s in plan["segments"]}
    if len(added := extra["segments"]) != len(planned) or {s["split"] for s in added} != set(planned):
        raise ValueError("新增报告的样本段与预登记清单不符")
    for s in added:
        wanted = planned[s["split"]]
        if any(s[k] != wanted[v] for k, v in (("entry", "entry"), ("exit", "exit"), ("end", "end_date"))):
            raise ValueError("新段收益端点与预登记清单不符")
        if any(s["entry"] <= end and s["exit"] >= start for start, end in plan["blocked_windows"]):
            raise ValueError("新段与此前已用收益窗口重叠")
        counts = Counter(classify_signal(d["signal_date"], d["base_date"], extra["prices"])["regime"] for d in s["days"])
        if len(s["days"]) != 22 or any(counts[b] != wanted[b] for b in REGIMES):
            raise ValueError("新增样本的信号日分类与预登记清单不符")
    combined = sorted([*original["segments"], *added], key=lambda s: s["entry"])
    validate_segments(combined)
    for key in original["prices"].keys() & extra["prices"].keys():
        if original["prices"][key] != extra["prices"][key]:
            raise ValueError(f"{key} 的新旧指数依据不同，无法按同一版本合并")
    baseline_down = {d["signal_date"] for s in original["segments"] for d in s["days"]
                     if classify_signal(d["signal_date"], d["base_date"], original["prices"])["regime"] == "down"}
    excluded = plan["excluded_signal_dates"]
    if len(excluded) != 2 or len(set(excluded)) != 2 or not set(excluded) <= baseline_down:
        raise ValueError("两项剔除日期须为原样本中不同的下跌信号日")
    extension = {"baseline_runs": [s["run_id"] for s in original["segments"]],
                 "added_runs": [s["run_id"] for s in added], "plan": plan}
    return _save_study({**original, "segments": combined, "prices": original["prices"] | extra["prices"],
                        "extension": extension})


@lru_cache(maxsize=3)
def _frozen_study(study_id: str) -> dict[str, Any]:
    rows = execute_query("SELECT payload FROM impact_factor_regime_study WHERE study_id=%s", (study_id,))
    if not rows:
        raise LookupError("未找到指定的行情适用性归档")
    frozen = unpack(rows[0]["payload"])
    if frozen["rule_version"] != RULE_VERSION or digest(frozen) != study_id:
        raise ValueError("行情适用性归档版本或校验值不一致")
    return frozen


def _scope_segments(inputs: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """选择独立样本或按信号日剔除极端日，不更改原始样本及任何收益标签。"""
    segments = inputs["segments"]
    if not key:
        return segments
    ext = inputs.get("extension")
    if not ext or key not in COMPARISON_SCOPES:
        matches = [s for s in segments if s["run_id"] == key]
        if not matches:
            raise ValueError("所选样本段不属于本份归档")
        return matches
    if key == "additional":
        return [s for s in segments if s["run_id"] in ext["added_runs"]]
    scope = segments if key == "combined_without_extremes" else [s for s in segments if s["run_id"] in ext["baseline_runs"]]
    if key == "baseline":
        return scope
    dates = set(ext["plan"]["excluded_signal_dates"])
    return [{**s, "days": [d for d in s["days"] if (d["signal_date"] in dates) == (key == "extremes_only")]} for s in scope]


def _focus_result(days: list[dict[str, Any]], factor: str, h: str) -> dict[str, Any]:
    totals = summarize_bucket([d["metrics"][factor][h] for d in days if h in d["eligible"]])
    return {k: totals[k] for k in ("direction", "ic_mean", "spread", "ic_days", "spread_days", "paired")}


def downturn_comparison(inputs: dict[str, Any]) -> dict[str, Any]:
    """对预登记样本比较两日的影响，并在共有效信号日判断成交额跨期限的方向。"""
    ext = inputs["extension"]
    rows = []
    for key in (*COMPARISON_SCOPES, *ext["added_runs"]):
        days = [d for s in _scope_segments(inputs, key) for d in s["days"]
                if classify_signal(d["signal_date"], d["base_date"], inputs["prices"])["regime"] == "down"]
        reversal = {str(h): _focus_result(days, "reversal_5d", str(h)) for h in HOLDING_DAYS}
        common = [d for d in days if all(h in d["eligible"] and d["metrics"]["average_amount_20d"][h][field] is not None
                                          for h in ("5", "10") for field in ("rank_ic", "spread"))]
        amount = {h: _focus_result(common, "average_amount_20d", h) for h in ("5", "10")}
        matched = amount["5"]["direction"] == "positive" and amount["10"]["direction"] == "reverse"
        rows.append({"scope": key, "down_days": len(days), "common_days": len(common), "reversal": reversal, "amount": amount,
                     "turnover_pattern": "unavailable" if not common else "reproduced" if matched else "not_reproduced"})
    additions = [row for row in rows if row["scope"] in ext["added_runs"]]
    return {"baseline_study": ext["plan"]["baseline_study"], "selection_id": ext["plan"]["selection_id"],
            "excluded_dates": ext["plan"]["excluded_signal_dates"], "added_runs": ext["added_runs"], "rows": rows,
            "tested_segments": sum(r["common_days"] > 0 for r in additions),
            "matching_segments": sum(r["turnover_pattern"] == "reproduced" for r in additions)}


@lru_cache(maxsize=3)
def _read_comparison(study_id: str) -> dict[str, Any]:
    return downturn_comparison(_frozen_study(study_id))


def regime_view(inputs: dict[str, Any], segment_id: str, holding: int) -> dict[str, Any]:
    """按一个持有期投影冻结证据，同时列出两项重点因子在各样本段的反向记录。"""
    segments = inputs["segments"]
    scope = _scope_segments(inputs, segment_id)
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    signals, reversals = [], []
    h = str(holding)
    for segment in scope:
        local_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for day in segment["days"]:
            evidence = classify_signal(day["signal_date"], day["base_date"], inputs["prices"])
            eligible = h in day["eligible"]
            signals.append({**evidence, "run_id": segment["run_id"], "eligible": eligible})
            if eligible and evidence["regime"] in REGIMES:
                local_buckets[evidence["regime"]].append(day)
        for bucket, days in local_buckets.items():
            buckets[bucket].extend(days)
            for factor in FOCUS:
                result = summarize_bucket([day["metrics"][factor][h] for day in days])
                if result["direction"] == "reverse":
                    reversals.append({"run_id": segment["run_id"], "regime": bucket, "factor_key": factor,
                                      "first": days[0]["signal_date"], "last": days[-1]["signal_date"],
                                      **{key: result[key] for key in ("ic_mean", "spread", "ic_days", "spread_days")}})
    metrics = [{"regime": bucket, "factor_key": factor,
                **summarize_bucket([day["metrics"][factor][h] for day in buckets[bucket]])}
               for factor in inputs["rules"]["factor_keys"] for bucket in REGIMES]
    return {"status": "ready", "rule_version": inputs["rule_version"], "benchmark": inputs["benchmark"],
            "index_source": inputs["index_source"], "factors": inputs["rules"]["factor_definitions"],
            "holding_days": holding, "segment": segment_id, "metrics": metrics, "signals": signals,
            "segments": [{key: value for key, value in segment.items() if key != "days"} for segment in segments],
            "reversals": reversals}


def read_regime_study(study_id: str = "", segment_id: str = "", holding_days: str = "5") -> dict[str, Any]:
    """省略编号读最新归档，显式指定时严格读取对应输入。"""
    if holding_days not in tuple(map(str, HOLDING_DAYS)):
        raise ValueError("持有期须为 1、5 或 10 日")
    if study_id and not re.fullmatch("[0-9a-f]{64}", study_id):
        raise ValueError("行情适用性归档编号格式无效")
    ensure_impact_storage()
    rows = execute_query("SELECT study_id FROM impact_factor_regime_study ORDER BY archived_at DESC,study_id DESC LIMIT 1")
    latest = rows[0]["study_id"] if rows else None
    study_id = study_id or latest
    if not study_id:
        return {"status": "no_report", "study_id": None}
    inputs = _frozen_study(study_id)
    result = {"study_id": study_id, "latest_study_id": latest, **regime_view(inputs, segment_id, int(holding_days))}
    if "extension" in inputs:
        result["downturn_comparison"] = _read_comparison(study_id)
    return result
