"""个股诊断和自选变化的只读投影，使用同一组已发布的收盘因子。"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from client.services.close_factor_archive import KEYS, RAW_ONLY, find_snapshot
from client.services.data_source import normalize_stock_code
from client.services.db_pool import execute_query, fetch_records
from client.services.impact_storage import unpack
from client.services.report_analysis import security_kind
from client.services.report_dates import BEIJING, closed_trade_window

FOCUS = ("momentum_63d", "reversal_5d", "low_natr_14d", "average_amount_20d")
CHANGE_ORDER = tuple(dict.fromkeys((*FOCUS, "amount_ratio_5_20d", *KEYS)))


def _snapshot(day_text: str, version: str, *, industry_version: str = "",
              as_of: datetime | None = None) -> tuple[str, dict[str, Any] | None]:
    if version and (not re.fullmatch(r"[a-f0-9]{64}", version) or not day_text):
        raise ValueError("指定输入版本需要交易日和完整的 64 位小写编号")
    now = as_of.astimezone(BEIJING) if as_of else datetime.now(BEIJING)
    target = date.fromisoformat(day_text) if day_text else now.date()
    days = closed_trade_window(target, 1, now=now)
    if not days or (day_text and str(days[-1]) != day_text):
        raise ValueError("请选择已经收盘的交易日")
    head = (find_snapshot(days[-1], version, industry_version=industry_version) if industry_version
            else find_snapshot(days[-1], version))
    if version and not head:
        raise LookupError("该交易日没有与指定版本匹配的收盘因子")
    return str(days[-1]), head


def _head_info(head: dict[str, Any]) -> dict[str, Any]:
    return {"previous_issue": head.get("previous_issue"), **{field: head[field] for field in
            ("trade_date", "previous_date", "previous_version", "input_version", "industry_version",
             "formula_version", "qfq_version", "published_at", "stock_count")}}


def _stocks(version: str | None, codes: list[str]) -> dict[str, dict[str, Any]]:
    if not version or not codes:
        return {}
    marks = ",".join(["%s"] * len(codes))
    _, rows = fetch_records("SELECT stock_code,evidence FROM impact_factor_close_stock WHERE input_version=%s "
                            f"AND stock_code IN ({marks})", (version, *codes))
    return {code: unpack(payload) for code, payload in rows}


def _missing(key: str, window: int, row: dict[str, Any]) -> str | None:
    if key not in row["values"]:
        if row["bar_issue"]:
            return row["bar_issue"]
        if row["bar_count"] < window:
            return f"连续日线 {row['bar_count']} 根，需 {window} 根"
        if not row["qfq_known"] and key not in RAW_ONLY:
            return "缺少可核验的除权记录"
        return "所需量价字段缺失或公式分母无效"
    if not row["industry"]:
        return "缺少当日行业归属"
    if key not in row["percentiles"]:
        return "有效同行少于两只"
    return None


def read_stock_close(code_text: str, day_text: str = "", version: str = "") -> dict[str, Any]:
    """显示四项摘要和全部原值，前一日必须与当前版本绑定。"""
    code = normalize_stock_code(code_text)
    if not code or security_kind(code) != "a_share":
        raise ValueError("个股诊断需要有效的沪深京 A 股代码")
    day, head = _snapshot(day_text, version)
    if not head:
        return {"status": "pending", "trade_date": day, "code": code, "reason": "该交易日的收盘因子尚未归档"}
    info = _head_info(head)
    row = _stocks(head["input_version"], [code]).get(code)
    if not row:
        return {**info, "status": "missing", "code": code, "reason": "当日行业与收盘行情均未覆盖该证券"}
    prev = _stocks(head["previous_version"], [code]).get(code)
    comparable = bool(prev and row["industry"] and prev["industry"] == row["industry"])
    factors = []
    for key, definition in sorted(head["definitions"].items(), key=lambda item: item[1]["position"]):
        count = definition["window_days"]
        pct = row["percentiles"].get(key)
        prev_pct = prev["percentiles"].get(key) if comparable else None
        factors.append({"key": key, **definition,
                        "raw": row["values"].get(key), "percentile": pct, "peer_count": row["counts"].get(key, 0),
                        "window_days": count, "window_start": head["days"][-count] if row["bar_count"] >= count else None,
                        "previous_raw": prev["values"].get(key) if prev else None, "previous_percentile": prev_pct,
                        "delta": pct - prev_pct if pct is not None and prev_pct is not None else None,
                        "reason": _missing(key, count, row)})
    return {**info, "status": "ready", "code": code, "name": row["name"], "industry": row["industry"],
            "industry_size": row["industry_size"], "bar_count": row["bar_count"], "focus": list(FOCUS), "factors": factors}


def watch_changes(codes: list[str], current: dict[str, Any], prior: dict[str, Any],
                  earlier: dict[str, Any]) -> dict[str, Any]:
    """每股仅取可比较因子的最大绝对变化；用连续三个收盘日判断动量持续回落。"""
    changes, gaps = [], []
    compared = 0
    for code in codes:
        now, prev, first = current.get(code), prior.get(code), earlier.get(code)
        if not now or not prev:
            reason = "缺少当日或前一交易日的逐股证据"
        elif not now["industry"] or now["industry"] != prev["industry"]:
            reason = "两日行业归属缺失或不同"
        else:
            deltas = {key: round(now["percentiles"][key] - prev["percentiles"][key], 10) for key in CHANGE_ORDER
                      if key in now["percentiles"] and key in prev["percentiles"]}
            if deltas:
                compared += 1
                key = max(deltas, key=lambda k: abs(deltas[k]))
                if deltas[key]:
                    momentum = "momentum_63d"
                    decline = bool(deltas.get(momentum, 0) < 0 and first and first["industry"] == now["industry"]
                                   and momentum in first["percentiles"]
                                   and first["percentiles"][momentum] > prev["percentiles"][momentum])
                    changes.append({"code": code, "name": now.get("name"), "industry": now["industry"], "key": key,
                                    "delta": deltas[key], "raw": now["values"][key], "previous_raw": prev["values"][key],
                                    "percentile": now["percentiles"][key], "previous_percentile": prev["percentiles"][key],
                                    "peer_count": now["counts"][key], "previous_peer_count": prev["counts"][key],
                                    "momentum_declining": decline,
                                    "momentum_path": [part["percentiles"][momentum] for part in (first, prev, now)] if decline else None})
                continue
            reason = "没有两日均具备行业百分位的因子"
        gaps.append({"code": code, "reason": reason})
    changes.sort(key=lambda row: (-abs(row["delta"]), row["code"]))
    return {"rows": changes, "gaps": gaps, "total": len(codes), "compared_count": compared}


def read_watch_close(day_text: str = "", version: str = "") -> dict[str, Any]:
    """批量读取当前自选名单和三个绑定交易日的已算结果。"""
    day, head = _snapshot(day_text, version)
    codes = list(dict.fromkeys(normalize_stock_code(row["stock_code"]) or row["stock_code"] for row in
                               execute_query("SELECT stock_code FROM trade_watchlist ORDER BY id")))
    if not head:
        return {"status": "pending", "trade_date": day, "total": len(codes), "reason": "该交易日的收盘因子尚未归档"}
    prev_version = head["previous_version"]
    prev_head = find_snapshot(date.fromisoformat(head["previous_date"]), prev_version) if prev_version else None
    earlier_version = prev_head["previous_version"] if prev_head else None
    results = watch_changes(codes, _stocks(head["input_version"], codes),
                            _stocks(prev_version, codes), _stocks(earlier_version, codes))
    for row in results["rows"]:
        definition = head["definitions"][row["key"]]
        row.update(factor_name=definition["name"], unit=definition["unit"])
    return {**_head_info(head), **results, "status": "ready",
            "earlier_date": prev_head["previous_date"] if earlier_version else None}
