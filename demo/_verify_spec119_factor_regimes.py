"""用本机沪深 300 原始日线和原报告逐股证据，独立核对 Spec 119 行情分层。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from client.services.db_pool import execute_query
from client.services.factor_regimes import archive_downturn_extension, archive_regime_study, read_regime_study
from client.services.impact_storage import unpack
from client.services.report_dates import BEIJING
from client.services.tdx_file_parser import parse_day_file
from client.services.tdx_import_service import load_tdx_config
from demo._verify_spec119_downturn_selection import verify_selection


def _equal(actual: Any, expected: Any) -> None:
    """允许两种等权浮点求和的末位舍入差，计数及空值必须精确相等。"""
    if isinstance(expected, float):
        assert actual is not None and isclose(actual, expected, abs_tol=1e-12, rel_tol=1e-12), (actual, expected)
    else:
        assert actual == expected, (actual, expected)


def _mean(values: list[float]) -> float | None:
    return float(np.mean(values)) if values else None


def _daily(rows: list[dict[str, Any]], factors: list[str]) -> dict[tuple[str, int], dict[str, Any]]:
    """独立从两端同基准开盘价生成收益，再从当日完整截面重新定组和排名。"""
    labels = {}
    for holding in (1, 5, 10):
        pairs = [row.get("labels", {}).get(str(holding), {}) for row in rows]
        labels[holding] = np.array([p["adjusted_opens"][1] / p["adjusted_opens"][0] - 1
                                    if p.get("status") == "ready" else np.nan for p in pairs])
    result = {}
    for factor in factors:
        scores = [row.get("factors", {}).get(factor, {}) for row in rows]
        clipped = pd.Series([v.get("winsorized", np.nan) for v in scores])
        z_score = np.array([v.get("z_score", np.nan) for v in scores])
        groups = np.ceil(5 * (clipped.rank(method="average") - .5) / clipped.count()).fillna(0).to_numpy(int)
        np.testing.assert_array_equal(groups, [v.get("group", 0) for v in scores])
        for holding, returns in labels.items():
            valid = np.isfinite(returns) & np.isfinite(z_score)
            paired = int(valid.sum())
            ic = None
            if paired >= 5:
                ranks = pd.DataFrame({"factor": z_score[valid], "label": returns[valid]}).rank()
                value = ranks.corr().iat[0, 1]
                ic = float(value) if np.isfinite(value) else None
            bands = []
            for n in range(1, 6):
                allocated = groups == n
                selected = returns[allocated & valid]
                bands.append((int(allocated.sum()), len(selected), float(selected.mean()) if len(selected) else None))
            first, last = bands[0][2], bands[-1][2]
            result[factor, holding] = {"ic": ic, "paired": paired, "groups": bands,
                                      "spread": last - first if first is not None and last is not None else None}
    return result


def _check_focus(metric: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """按独立逐股复算得到的日记录核对方向及实际分母。"""
    ics = [r["ic"] for r in rows if r["ic"] is not None]
    spreads = [r["spread"] for r in rows if r["spread"] is not None]
    ic, spread = _mean(ics), _mean(spreads)
    _equal(metric["ic_mean"], ic)
    _equal(metric["spread"], spread)
    _equal(metric["ic_days"], len(ics))
    _equal(metric["spread_days"], len(spreads))
    _equal(metric["paired"], sum(row["paired"] for row in rows))
    direction = "unavailable" if ic is None or spread is None else "positive" if min(ic, spread) > 0 else (
        "reverse" if max(ic, spread) < 0 else "mixed")
    _equal(metric["direction"], direction)


def verify(study_id: str, index_file: Path | None = None) -> dict[str, Any]:
    """逐组复核全样本及各原始样本段，返回观察数与可回读的验收记录。"""
    base = read_regime_study(study_id)
    factors = [item["key"] for item in base["factors"]]
    index_file = index_file or Path(load_tdx_config().tdx_path) / "vipdoc/sh/lday/sh000300.day"
    bars = parse_day_file(index_file, "sh")
    positions = {str(bar.trade_date): i for i, bar in enumerate(bars)}
    observations: dict[tuple[str, str, str, int], list] = defaultdict(list)
    signal_groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    comparison = base.get("downturn_comparison")
    extra_scopes: list[str] = []
    original: set[str] = set()
    if comparison:
        previous = read_regime_study(comparison["baseline_study"])
        original = {seg["run_id"] for seg in previous["segments"]}
        _equal(set(comparison["added_runs"]), {s["run_id"] for s in base["segments"]} - original)
        _equal(comparison["excluded_dates"], ["2024-02-01", "2024-02-02"])
        extra_scopes = ["baseline", "baseline_without_extremes", "extremes_only", "additional", "combined_without_extremes"]
    daily_checks = 0
    for signal in base["signals"]:
        day, run_id = signal["signal_date"], signal["run_id"]
        i = positions[day]
        assert i >= 20 and str(bars[i - 20].trade_date) == signal["base_date"]
        start, end = (round(bars[j].close_price * 100) for j in (i - 20, i))
        bucket = "up" if end * 100 >= start * 103 else "down" if end * 100 <= start * 97 else "flat"
        assert signal["regime"] == bucket
        scopes = ["", run_id]
        if comparison:
            scopes.append("baseline" if run_id in original else "additional")
            if day not in comparison["excluded_dates"]:
                scopes.append("combined_without_extremes")
            if run_id in original:
                scopes.append("extremes_only" if day in comparison["excluded_dates"] else "baseline_without_extremes")
        for scope in scopes:
            signal_groups[scope, bucket].add(day)
        _equal(signal["base_close"], start / 100)
        _equal(signal["close"], end / 100)
        _equal(signal["return_20d"], (end - start) / start)
        row = execute_query("SELECT payload,summary_json FROM impact_factor_day WHERE run_id=%s AND signal_date=%s",
                            (run_id, day))[0]
        summary = json.loads(row["summary_json"])
        assert summary["segment"] == "out_of_sample"
        for (factor, h), sample in _daily(list(unpack(row["payload"]).values()), factors).items():
            if summary["labels"][str(h)]["status"] != "eligible":
                continue
            expected = summary["metrics"][factor][str(h)]
            _equal(expected["rank_ic"], sample["ic"])
            _equal(expected["spread"], sample["spread"])
            _equal(expected["paired"], sample["paired"])
            for group, (assigned, count, ret) in zip(expected["groups"], sample["groups"], strict=True):
                _equal(group["assigned"], assigned)
                _equal(group["count"], count)
                _equal(group["return"], ret)
            for scope in scopes:
                observations[scope, bucket, factor, h].append({"date": day, **sample})
            daily_checks += 1
    metrics_checked = 0
    overview, added_overview = [], []
    for scope in ("", *(item["run_id"] for item in base["segments"]), *extra_scopes):
        for h in (1, 5, 10):
            view = read_regime_study(study_id, scope, str(h))
            _equal({(s["signal_date"], s["regime"]) for s in view["signals"]},
                   {(day, regime) for (key, regime), dates in signal_groups.items() if key == scope for day in dates})
            for metric in view["metrics"]:
                rows = observations[scope, metric["regime"], metric["factor_key"], h]
                ics = [r["ic"] for r in rows if r["ic"] is not None]
                spreads = [r["spread"] for r in rows if r["spread"] is not None]
                _equal(metric["signal_days"], len(rows))
                _equal(metric["ic_days"], len(ics))
                _equal(metric["spread_days"], len(spreads))
                _equal(metric["ic_mean"], _mean(ics))
                _equal(metric["spread"], _mean(spreads))
                _equal(metric["paired"], sum(r["paired"] for r in rows))
                for i, g in enumerate(metric["groups"]):
                    bands = [r["groups"][i] for r in rows]
                    returns = [b[2] for b in bands if b[2] is not None]
                    _equal(g["return"], _mean(returns))
                    _equal(g["days"], len(returns))
                    _equal(g["assigned"], sum(b[0] for b in bands))
                    _equal(g["count"], sum(b[1] for b in bands))
                metrics_checked += 1
                if not scope:
                    overview.append({"holding_days": h, **metric})
                if scope == "additional":
                    added_overview.append({"holding_days": h, **metric})
    result = {"study_id": study_id, "verified_at": datetime.now(BEIJING).isoformat(), "index_file": str(index_file),
            "index_sha256": sha256(index_file.read_bytes()).hexdigest(), "signals": len(base["signals"]),
            "segments": base["segments"], "daily_checks": daily_checks, "checked_metrics": metrics_checked,
            "checked_groups": metrics_checked * 5, "overview": overview}
    if comparison:
        count, matched = 0, 0
        for row in comparison["rows"]:
            key = row["scope"]
            _equal(row["down_days"], len(signal_groups[key, "down"]))
            for h in (1, 5, 10):
                _check_focus(row["reversal"][str(h)], observations[key, "down", "reversal_5d", h])
            amounts = {h: {r["date"]: r for r in observations[key, "down", "average_amount_20d", h]
                           if r["ic"] is not None and r["spread"] is not None} for h in (5, 10)}
            common = amounts[5].keys() & amounts[10].keys()
            _equal(row["common_days"], len(common))
            for h in (5, 10):
                _check_focus(row["amount"][str(h)], [amounts[h][day] for day in sorted(common)])
            match = row["amount"]["5"]["direction"] == "positive" and row["amount"]["10"]["direction"] == "reverse"
            _equal(row["turnover_pattern"], "unavailable" if not common else "reproduced" if match else "not_reproduced")
            if key in comparison["added_runs"]:
                count += bool(common)
                matched += match
        _equal(comparison["tested_segments"], count)
        _equal(comparison["matching_segments"], matched)
        result.update(additional_overview=added_overview, downturn_comparison=comparison)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--study", help="从固定行情适用性归档复核")
    source.add_argument("--runs", nargs="+", help="从原报告冻结后复核")
    parser.add_argument("--plan", type=Path, help="扩样时与新增报告一起使用的预登记清单")
    parser.add_argument("--index", type=Path, help="独立核验使用的沪深 300 原始日线副本")
    parser.add_argument("--output", type=Path, help="真实验收记录存放位置")
    args = parser.parse_args()
    if args.plan and not args.runs:
        parser.error("选样清单须与新增报告编号一并提供")
    study_id = args.study
    selection_check = None
    if args.plan:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        selection_check = verify_selection(plan, args.index or Path(plan["index_file"]))
        study_id = archive_downturn_extension(args.runs, plan)
    elif args.runs:
        study_id = archive_regime_study(args.runs)
    result = verify(study_id, args.index)
    if selection_check:
        result["selection_check"] = selection_check
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print({key: value for key, value in result.items() if key not in ("overview", "segments", "additional_overview", "downturn_comparison")})


if __name__ == "__main__":
    main()
