"""实盘验收 Spec 127 A10，保存两次临时根和同一根的收线证据。"""
from __future__ import annotations

import argparse
import json
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from math import isclose
from pathlib import Path
from statistics import fmean
from typing import Any

import pandas as pd

from client.infra import execution_evidence as trace
from client.services import execution_evidence_storage as storage
from client.services.market_indicator_contract import TOOL
from client.services.market_indicator_source_eastmoney import read_stock_trends
from client.services.market_indicator_source_qmt import read_qmt_bars
from client.services.market_indicator_sources import _published_minutes
from client.services.market_quote_time import BEIJING, TRADING_SESSIONS
from client.services.trading_calendar import get_calendar
from client.tools.action_manager import ActionManager
from client.tools.market_tools import register

CODE = "300750.SZ"
METRICS = ("macd_dif", "macd_dea")
STEP = timedelta(minutes=15)


def save(path: Path, value: dict[str, Any]) -> None:
    """原子保存完整阶段回执，防止读取未完成的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    pending.replace(path)


def payload(trace_id: str, ref: str) -> dict[str, Any]:
    """核对数据库内原始输入的完整性，再读回价格序列。"""
    chunk = storage.read_chunk(trace.default_principal(), trace_id, ref, 0)
    if chunk["chunk_count"] != 1 or not chunk["capture_complete"]:
        raise ValueError("验收行情正文未完整留存")
    return json.loads(chunk["text"])


def macd(closes: list[float]) -> tuple[float, float]:
    """以简单均值初始化三条 EMA，用独立实现核对公开工具。"""
    def ema(items: list[float], n: int) -> list[float]:
        result = [fmean(items[:n])]
        for price in items[n:]:
            result.append(result[-1] + (price - result[-1]) * 2 / (n + 1))
        return result

    if len(closes) < 34:
        raise ValueError("复算预热不足")
    prices = closes[-150:]
    dif = [fast - slow for fast, slow in zip(ema(prices, 12)[14:], ema(prices, 26), strict=True)]
    return dif[-1], ema(dif, 9)[-1]


def close_series(read: dict[str, Any]) -> list[tuple[datetime, float | None]]:
    """以源记录的北京时间取出收盘列，保留缺口。"""
    series = read["series"]
    i = series["columns"].index("close")
    return [(datetime.fromisoformat(at).replace(tzinfo=BEIJING), fields[i])
            for at, fields in zip(series["index"], series["data"], strict=True)]


def capture(manager: ActionManager, end: datetime, *, forming: bool) -> dict[str, Any]:
    """从已注册的 Action 获取结果，并在同一执行中冻结历史及分时输入。"""
    timing = {"mode": "latest"} if forming else {"mode": "at", "at": end.isoformat()}
    common = {"target": {"type": "stock", "code": CODE}, "period": "15m", "time": timing}
    args = {"requests": [
        {**common, "metrics": [{"name": name} for name in METRICS], "include_partial": forming},
        {**common, "metrics": [{"name": "macd_cross", "params": {"direction": "golden"}}],
         "output": "events", "limit": 1},
    ]}
    started = datetime.now(BEIJING)
    with trace.execution("spec127_live_acceptance") as run:
        result = manager.call_for_agent(TOOL, **args)
        trace_id = run.trace_id
    captured = datetime.now(BEIJING)
    return {"started": started.isoformat(), "captured": captured.isoformat(), "bar_end": end.isoformat(),
            "expected_state": "forming" if forming else "closed", "trace_id": trace_id, "args": args, "result": result}


def verify(record: dict[str, Any]) -> dict[str, Any]:
    """按真实取数时点、子线、预热及已收金叉复核单次读取。"""
    end = datetime.fromisoformat(record["bar_end"])
    started, captured = (datetime.fromisoformat(record[key]) for key in ("started", "captured"))
    forming = record["expected_state"] == "forming"
    if forming and not end - STEP < started <= captured < end:
        raise ValueError("本次采样没有在目标 K 线收线前完成")
    if not forming and started < end:
        raise ValueError("收线核验提前发出")
    results = record["result"]["results"]
    if len(results) != 3 or any(r["status"] != "ok" or len(r["points"]) != 1 for r in results):
        raise ValueError("工具未取得可核验的两条线和已收线事件")
    dif, dea, event = (r["points"][0] for r in results)
    if any(p["bar_end"] != end.isoformat() or p["bar_state"] != record["expected_state"] for p in (dif, dea)):
        raise ValueError("两项读数未落在同一根预期状态的 K 线上")
    as_of = datetime.fromisoformat(dif["as_of"])
    if dif["as_of"] != dea["as_of"] or not end - STEP < as_of <= (started if forming else end):
        raise ValueError("行情时标与观测窗口不符")
    if event["bar_state"] != "closed" or datetime.fromisoformat(event["bar_end"]) > (end - STEP if forming else end):
        raise ValueError("金叉误用了未收行情")
    if not (event["previous"]["dif"] <= event["previous"]["dea"] and event["current"]["dif"] > event["current"]["dea"]):
        raise ValueError("金叉前后两根的方向不符")
    evidence = results[0]["evidence"]
    primary = payload(record["trace_id"], evidence["payload_id"])
    series = close_series(primary)
    first = datetime.fromisoformat(dif["input_start"])
    window = [(stamp, close) for stamp, close in series if first <= stamp <= end]
    values = [float(close) for _, close in window if close is not None]
    if len(values) != len(window) or len(values) != dif["actual_samples"] or window[-1][0] != end:
        raise ValueError("实际计算窗口与留存行情不符")
    independent = macd(values)
    if any(not isclose(expected, point["value"], abs_tol=1e-10, rel_tol=0)
           for expected, point in zip(independent, (dif, dea), strict=True)):
        raise ValueError("独立 EMA 复算与工具读数不一致")
    children = None
    if forming:
        children = payload(record["trace_id"], evidence["forming_source"]["payload_id"])
        minute_rows = close_series(children)
        stamps = [end - STEP + timedelta(minutes=i + 1) for i in range(len(minute_rows))]
        if ([stamp for stamp, _ in minute_rows] != stamps or not stamps or stamps[-1] != as_of
                or any(close is None for _, close in minute_rows) or minute_rows[-1][1] != values[-1]):
            raise ValueError("临时根不等于当时已经闭合的连续子线")
    return {**record, "bar_source": primary, "forming_minutes": children,
            "last_close": values[-1], "replayed": dict(zip(METRICS, independent, strict=True)),
            "input_window": [[stamp.isoformat(), price] for stamp, price in window]}


def reference_closes(end: datetime, expected_price: float) -> list[dict[str, Any]]:
    """收线后分别读取三条真实分钟通路，保留同刻价格差异。"""
    mark = pd.Timestamp(end.replace(tzinfo=None))
    readers = {
        "AkShare 新浪一分钟": lambda: _published_minutes(CODE, 1, end.date(), end),
        "QMT 严格一分钟": lambda: read_qmt_bars("stock", CODE, "1m", 260),
        "东方财富一分钟": lambda: read_stock_trends(CODE, end.date(), end),
    }

    def read(item: tuple[str, Any]) -> dict[str, Any]:
        name, fetch = item
        observed = datetime.now(BEIJING).isoformat()
        try:
            frame, evidence = fetch()
            value = float(frame.at[mark, "close"]) if mark in frame.index else float("nan")
            if not pd.notna(value):
                raise ValueError("尚无同一日期和时刻的已收分钟")
            return {"source": name, "began_at": observed, "captured_at": datetime.now(BEIJING).isoformat(),
                    "bar_end": end.isoformat(), "close": value, "delta": value - expected_price,
                    "same_close": isclose(value, expected_price, abs_tol=1e-8, rel_tol=0),
                    "within_tick": isclose(value, expected_price, abs_tol=0.01000001, rel_tol=0),
                    "evidence": evidence}
        except Exception as error:
            return {"source": name, "began_at": observed, "reason": str(error)}

    with ThreadPoolExecutor(max_workers=len(readers)) as pool:
        return list(pool.map(read, readers.items()))


def collect(day: date, path: Path) -> bool:
    """按交易时段选择第一根能完成验收的 K 线，各阶段失败只重取真实行情。"""
    calendar = get_calendar()
    if calendar.is_degraded(day) or not calendar.is_trading_day(day):
        raise ValueError("可信交易日历未确认验收当日开市")
    manager = ActionManager()
    register(manager)
    attempts: list[dict[str, Any]] = []
    output: dict[str, Any] = {"status": "waiting", "date": day.isoformat(), "code": CODE, "attempts": attempts}
    save(path, output)
    for start, stop in TRADING_SESSIONS:
        base, stop_at = (datetime.combine(day, t, BEIJING) for t in (start, stop))
        while (end := base + STEP) <= stop_at:
            pair: list[dict[str, Any]] = []
            for offset in (258, 388, 678, 768):
                scheduled = base + timedelta(seconds=offset)
                now = datetime.now(BEIJING)
                if now > scheduled + timedelta(seconds=30):
                    continue
                clock.sleep(max(0, (scheduled - now).total_seconds()))
                attempt: dict[str, Any] = {"scheduled": scheduled.isoformat(), "bar_end": end.isoformat()}
                attempts.append(attempt)
                try:
                    attempt.update(capture(manager, end, forming=True))
                    sample = verify(attempt)
                    as_of = sample["result"]["results"][0]["points"][0]["as_of"]
                    if not pair or (as_of > pair[0]["result"]["results"][0]["points"][0]["as_of"]
                                    and sample["input_window"][:-1] == pair[0]["input_window"][:-1]
                                    and all(abs(sample["replayed"][key] - pair[0]["replayed"][key]) > 1e-9 for key in METRICS)):
                        pair.append(sample)
                    attempt["verified"] = True
                except Exception as error:
                    attempt["reason"] = str(error)
                save(path, output)
                if len(pair) == 2:
                    break
            if len(pair) == 2:
                for delay in (11, 36, 75, 120):
                    scheduled = end + timedelta(seconds=delay)
                    clock.sleep(max(0, (scheduled - datetime.now(BEIJING)).total_seconds()))
                    attempt = {"scheduled": scheduled.isoformat(), "bar_end": end.isoformat()}
                    attempts.append(attempt)
                    try:
                        attempt.update(capture(manager, end, forming=False))
                        final = verify(attempt)
                        references = reference_closes(end, final["last_close"])
                        if not any(r.get("same_close") for r in references):
                            attempt["reference_closes"] = references
                            raise ValueError("仍待确认同一收线时点的分钟价格")
                        attempt["verified"] = True
                    except Exception as error:
                        attempt["reason"] = str(error)
                        save(path, output)
                        continue
                    output.update(status="passed", bar_end=end.isoformat(), forming=pair, closed=final,
                                  reference_closes=references, completed_at=datetime.now(BEIJING).isoformat())
                    save(path, output)
                    return True
            base = end
    output.update(status="unavailable", completed_at=datetime.now(BEIJING).isoformat())
    save(path, output)
    return False


def publish(path: Path) -> None:
    """把完成验收的真实回执和可复算数值填入现有 Spec 及索引。"""
    report = json.loads(path.read_text(encoding="utf-8"))
    if report["status"] != "passed" or len(report["forming"]) != 2:
        raise ValueError("只有两次盘中观测及最终收线均通过后才更新 Spec")
    root = Path(__file__).resolve().parents[1]
    spec = next((root / "spec").glob("planned*/127-*.md"))
    ledger = root / "spec" / "README.md"
    artifact = root / "tests" / "eval" / "reports" / "market_indicator_127" / f"A10-live-{report['date']}.json"
    save(artifact, report)
    end = datetime.fromisoformat(report["bar_end"])
    observations = [*report["forming"], report["closed"]]
    summary = [
        f"{report['date']} 用宁德时代 `{CODE}` 实测北京时间 "
        f"{end - STEP:%H:%M}–{end:%H:%M} 同一根 15 分钟线。"
        "两次临时读数与最终值均按实际留存收盘序列独立复算。",
        "",
        "| 阶段 | 核验完成时间 | 源行情时标 | DIF（元/股） | DEA（元/股） |",
        "|---|---|---|---:|---:|",
    ]
    for label, sample in zip(("形成中一", "形成中二", "最终收线"), observations, strict=True):
        stamp = datetime.fromisoformat(sample["result"]["results"][0]["points"][0]["as_of"])
        captured = datetime.fromisoformat(sample["captured"])
        summary.append(f"| {label} | {captured:%H:%M:%S} | {stamp:%H:%M:%S} | "
                       f"{sample['replayed']['macd_dif']:.4f} | {sample['replayed']['macd_dea']:.4f} |")
    matched = "、".join(row["source"] for row in report["reference_closes"] if row.get("same_close"))
    different = [f"{row['source']} {row['close']:.2f} 元" for row in report["reference_closes"]
                 if "close" in row and not row.get("same_close")]
    event = report["closed"]["result"]["results"][2]["points"][0]
    last_cross = datetime.fromisoformat(event["bar_end"])
    summary.extend(["", f"最终收盘价 {report['closed']['last_close']:.2f} 元，与{matched}的同刻记录一致。"
                    f"工具确认的最近一次金叉在 {last_cross:%m 月 %d 日 %H:%M} 的已收线。"])
    if different:
        summary[-1] += f"其他同刻源读数为{'、'.join(different)}，差异随回执保留。"
    summary[-1] += f" [实盘执行与原始输入](../../tests/eval/reports/market_indicator_127/{artifact.name})"
    summary.extend(["", "午休两侧和全天收盘切换的延迟按 §4 的覆盖要求继续验收。"])
    before = ("盘中 A10 仍待实时采样。使用已注册的公开 Action 记录两个收线前的读数，"
              "以及同一根收线后的读数。实际分钟输入、独立 EMA 复算和来源对照一起归档。"
              "开盘、午休两侧和收盘切换的完整时效验收单独登记。")
    text = spec.read_text(encoding="utf-8")
    if text.count(before) != 1:
        raise ValueError("Spec 的 A10 段落已更新，实盘证据已单独保存")
    updated = text.replace(before, "\n".join(summary), 1).replace(
        "planned（首批能力已实现，盘中实时与其余组合分项验收中）",
        "planned（首批能力已实现，A10 已通过实盘验收，其余组合分项验收中）", 1)
    index = ledger.read_text(encoding="utf-8")
    old_index = "盘中连续更新、时效和其余板块覆盖仍按组合验收。"
    if index.count(old_index) != 1:
        raise ValueError("Spec 索引的对应条目已更新，实盘证据已单独保存")
    index = index.replace(old_index, "A10 实盘核对了同一根 15 分钟线的两次更新及最终值。午休、收盘切换和其余板块覆盖仍按组合验收。", 1)
    for file, content in ((spec, updated), (ledger, index)):
        temp = file.with_suffix(".a10.tmp")
        temp.write_text(content, encoding="utf-8")
        temp.replace(file)
    print(f"A10 已通过，证据写入 {artifact}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--publish", action="store_true")
    options = parser.parse_args()
    passed = collect(options.date, options.out)
    if passed and options.publish:
        publish(options.out)
    raise SystemExit(0 if passed else 1)
