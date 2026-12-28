"""用测试用例已有的行情记录构造统一工具的返回值，无需连接模型或行情源。"""
from __future__ import annotations

from typing import Any
from client.services.stock_indicator_views import group_arguments
from client.services.stock_indicators import unit_for


def arguments(question: str, symbols: list[str], today: str, session_id: str) -> dict[str, Any]:
    """测试只固定实参生成，真实模型的原生调用另行验收。"""
    clause = question.split("。对应用户原话：", 1)[0]
    if clause.startswith("本项是公司公告") or ("公告" in clause and "报价" not in clause):
        kind = "disclosure"
    elif any(word in clause for word in ("日 K", "日K", "日线", "K线", "收盘", "走势", "周线", "这两周", "日Ｋ", "交易日")):
        kind = "kline"
    else:
        kind = "quote"
    group = group_arguments(kind, symbols[0], count=5)["requests"][0]
    if kind == "quote":
        group["metrics"] = ["last_price", "change_pct"] if any(s in question for s in ("涨跌", "涨幅", "上涨", "同时核对", "大盘走势")) else ["last_price"]
    group["symbols"] = symbols
    return {"requests": [group]}


def source_kind(group: dict[str, Any]) -> str:
    """从真实工具参数确定测试准备的哪一份来源记录可用。"""
    fields = group["metrics"]
    if "announcements" in fields:
        return "disclosure"
    if "revenue" in fields:
        return "financial"
    if "close" in fields or group.get("time", {}).get("mode") in {"last_n_sessions", "last_n_bars", "on_date", "range"}:
        return "kline"
    return "quote"


def result(kind: str, group: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """把上游记录按请求字段排列，保留证券身份、价格口径、时效、单位和来源。"""
    if source.get("error") or "results" in source:
        return source
    data = source.get("data")
    if not isinstance(data, dict):
        return {"error": "工具 data 字段不是对象", "reason_code": "tool_error"}
    symbol = data.get("code") or group["symbols"][0]
    fields = []
    for metric in group["metrics"]:
        value = data.get({"reference_close": "last_close", "announcements": "items"}.get(metric, metric))
        dates = data.get("dates") or []
        stamp = data.get("as_of") or (dates[-1] if dates else None)
        item = {"metric": metric, "request_index": 0, "symbol": symbol, "time": group.get("time", {"mode": "latest"}),
                "trade_date": data.get("trade_date") or (str(stamp)[:10] if stamp else None), "as_of": stamp,
                "source": data.get("source"), "data_source": data.get("data_source"),
                "unit": data.get("volume_unit", "股") if metric == "volume" else unit_for(metric),
                "coverage": {"missing": data.get("partial_dates", [])},
                "freshness": source.get("freshness") or {}, "quote_status": data.get("status"), "basis": "forward_adjusted" if data.get("dividend_type") in {"front","前复权"} else "raw"}
        if kind == "kline" and isinstance(value, list):
            if data.get("adjustment_date"):
                item["adjustment_date"] = data["adjustment_date"]
            value = [{**item, "trade_date": d, "value": v, "status": "ok" if v is not None else "unavailable"}
                     for d, v in zip(dates, value)]
        fields.append({**item, "value": value, "status": "ok" if value is not None else "unavailable",
                       **({"reason": "缺少所问字段"} if value is None else {})})
    ok = sum(x["status"] == "ok" for x in fields)
    return {"status": "ok" if len(fields) == ok else "partial" if ok else "unavailable", "results": fields,
            **({"freshness": source["freshness"]} if "freshness" in source else {})}
