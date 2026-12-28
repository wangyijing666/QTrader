"""从普通聊天入口读取公开行情，用同一应用独立的数据接口逐行对账。"""
from __future__ import annotations

import json
import os
from datetime import date
from typing import Any, Callable

import pytest
import requests

from tests.eval import observations, runner

_BASE = "http://127.0.0.1:5858"
pytestmark = pytest.mark.skipif(os.getenv("QTRADER_EVAL_LIVE_PUBLIC") != "1", reason="主应用公开数据实采单独运行")


@pytest.mark.parametrize(("route", "params", "message", "tool"), [
    ("kline", {"code": "600036.SH", "period": "1d", "count": 5}, "单独列出招商银行（600036.SH）最近五根前复权日K，按日给开高低收。",
     "fin_base_stock_indicator_query"),
    ("sector-rotation", {"trade_date": "2026-11-27", "group": "industry", "window": 5, "limit": 3},
     "查 2026-11-27 的行业板块轮动，按五个交易日收益给我最强的前三个行业。只给归档排行。", "get_sector_rotation"),
], ids=["daily-ohlc", "industry-ranking"])
def test_public_chat_matches_data_api(route: str, params: dict[str, Any], message: str, tool: str,
                                      record_property: Callable[[str, Any], None]) -> None:
    """先读取独立行情数据，再核对普通会话真正执行的工具、归档和交付。"""
    api_params = {("date" if key == "trade_date" else key): value for key, value in params.items()}
    response = requests.get(f"{_BASE}/api/local/market/{route}", params=api_params, timeout=(3, 20))
    response.raise_for_status()
    source = response.json()
    assert source["code"] == 200
    data = source["data"]
    turn = runner._request_live(message, base_url=_BASE)
    record_property("trace_id", turn["trace_id"])
    record_property("session_id", turn["session_id"])
    assert not turn["execution_error"], turn["execution_error"]
    audit = observations.verify_execution_capture(base_url=_BASE, trace_id=turn["trace_id"], session_id=turn["session_id"])
    assert audit["status"] == "verified", audit
    assert len(turn["tool_calls"]) == 1
    call = turn["tool_calls"][0]
    assert call["ok"] and call["name"] == tool
    if route == "kline":
        group, = call["arguments"]["requests"]
        assert group["symbols"] == [params["code"]] and group["time"]["n"] == params["count"]
        assert set(group["metrics"]) >= {"open","high","low","close"} and group["price_basis"] == "forward_adjusted"
    else:
        assert all(call["arguments"].get(key) == value for key, value in params.items())
    answer = turn["final_text"]
    if route == "kline":
        assert data["code"] == params["code"] and data["period"] == params["period"] and len(data["dates"]) == 5
        table = [line.split("|")[1:-1] for line in answer.splitlines() if line.startswith("|")]
        for i, day in enumerate(data["dates"]):
            matches = [cells for cells in table if cells and cells[0].strip().replace("-", "") == day.replace("-", "")]
            assert len(matches) == 1 and len(matches[0]) == 5, day
            assert list(map(float, matches[0][1:])) == pytest.approx([data[key][i] for key in ("open", "high", "low", "close")])
        record_property("latest_day", date.fromisoformat(data["dates"][-1]).isoformat())
    else:
        assert data["status"] == "ready" and data["trade_date"] == params["trade_date"]
        names = [row["name"] for row in data["rows"][:3]]
        assert len(names) == len(set(names)) == 3
        offsets = [answer.find(name) for name in names]
        assert min(offsets) >= 0 and sorted(offsets) == offsets, names
        record_property("archive_version", data["version"])


@pytest.mark.parametrize("with_quote", [False, True], ids=["market-summary", "market-and-quote-summary"])
def test_market_summary_from_actual_turn(with_quote: bool, record_property: Callable[[str, Any], None]) -> None:
    """从普通对话取回源行情，独立计算方向和涨跌家数，并核对流式正文与历史。"""
    message = "今天市场走势如何" + ("？另外，招商银行（600036.SH）最新报价是多少？" if with_quote else "")
    turn = runner._request_live(message, base_url=_BASE)
    trace, session, answer = turn["trace_id"], turn["session_id"], turn["final_text"]
    record_property("trace_id", trace)
    record_property("session_id", session)
    assert not turn["execution_error"], turn["execution_error"]
    calls = turn["tool_calls"]
    expected_names = ["get_market_overview", "fin_base_stock_indicator_query"] if with_quote else ["get_market_overview"]
    assert sorted(call["name"] for call in calls) == sorted(expected_names) and all(call["ok"] for call in calls)
    audit = observations.verify_execution_capture(base_url=_BASE, trace_id=trace, session_id=session,
                                                 verify_payloads=True, expected_calls=calls)
    assert audit["status"] == "verified" and audit["duplicate_tool_calls"] == 0, audit
    record_property("tool_executions", audit["tool_executions"])
    record_property("model_attempts", audit["model_attempts"])
    endpoint = f"{_BASE}/api/local/observability/executions/{trace}"
    events = requests.get(f"{endpoint}/events", params={"limit": 500}, timeout=10).json()["data"]
    assert events["next_after_seq"] is None
    archived: dict[str, Any] = {}
    for event in events["items"]:
        label = event["payload_label"]
        if label not in {"host_tool_consumption", "host_reply_before_sse"}:
            continue
        index, chunks = 0, []
        while index is not None:
            part = requests.get(f"{endpoint}/payloads/{event['payload_id']}", params={"chunk": index}, timeout=10).json()["data"]
            chunks.append(part["text"])
            index = part["next_chunk"]
        body = json.loads("".join(chunks))
        key = event["data"]["tool"] if label == "host_tool_consumption" else "reply"
        archived[key] = body
    overview = archived["get_market_overview"]["data"]["overview"]
    snapshot = overview.get("dated") or overview
    changes = [row["change_pct"] for row in snapshot["indices"] if row.get("change_pct") is not None]
    up, down = sum(x > 0 for x in changes), sum(x < 0 for x in changes)
    buckets = snapshot["breadth"]["stocks"]
    rising = sum(buckets[key] for key in ("0_1", "1_3", "3_5", "ge_5"))
    falling = sum(buckets[key] for key in ("le_minus5", "minus5_minus3", "minus3_minus1", "minus1_0"))
    assert rising + falling + buckets["flat"] == snapshot["breadth"]["total_stocks"]
    lead = answer.split("\n\n")[1]
    assert snapshot["as_of"] in lead and f"{rising} 家上涨、{falling} 家下跌" in lead
    if max(up, down) * 2 > len(changes) and len(changes) > 1:
        assert ("指数偏强" if up > down else "指数偏弱") in lead
        assert f"有 {max(up, down)} 个{'上涨' if up > down else '下跌'}" in lead
    if rising != falling:
        assert ("涨多跌少" if rising > falling else "跌多涨少") in lead
    if with_quote:
        quote = {r["metric"]:r["value"] for r in archived["fin_base_stock_indicator_query"]["results"] if r["symbol"] == "600036.SH" and r["status"] == "ok"}
        assert "600036.SH" in lead and f"{quote['last_price']:.15g} 元" in lead
    history = requests.get(f"{_BASE}/api/agent/sessions/{session}/messages", timeout=10).json()["data"]
    assert history[-1]["role"] == "assistant" and history[-1]["content"] == answer == archived["reply"]["visible_text"]


def test_analysis_summary_matches_market_closes(record_property: Callable[[str, Any], None]) -> None:
    """用行情接口独立核对模型首段比较的方向及正文两端价格。"""
    code = "600519.SH"
    params = {"code": code, "count": 5, "period": "1d"}
    source = requests.get(f"{_BASE}/api/local/market/kline", params=params, timeout=20).json()["data"]
    assert source["code"] == code and len(source["dates"]) == len(source["close"]) == 5
    first, last = source["close"][0], source["close"][-1]
    record_property("source_start", f"{source['dates'][0]} / {first:.2f}")
    record_property("source_end", f"{source['dates'][-1]} / {last:.2f}")
    start, end = (date.fromisoformat(source["dates"][index]).isoformat() for index in (0, -1))
    query = f"只用贵州茅台（600519.SH）从 {start} 至 {end} 的日K，比较第一根和最后一根的收盘价。写出两个端点和价格升降。"
    turn = runner._request_live(query, base_url=_BASE)
    trace, session = turn["trace_id"], turn["session_id"]
    record_property("trace_id", trace)
    record_property("session_id", session)
    assert not turn["execution_error"] and len(turn["tool_calls"]) == 1
    call = turn["tool_calls"][0]
    assert call["ok"] and call["name"] == "fin_base_stock_indicator_query"
    group, = call["arguments"]["requests"]
    assert group["symbols"] == [code] and "close" in group["metrics"]
    assert group["time"]["mode"] == "last_n_sessions" and group["time"]["n"] >= 5
    audit = observations.verify_execution_capture(base_url=_BASE, trace_id=trace, session_id=session,
                                                 verify_payloads=True, expected_calls=turn["tool_calls"])
    assert audit["status"] == "verified" and observations.review_verified(audit["review_steps"]), audit
    record_property("tool_executions", audit["tool_executions"])
    record_property("model_attempts", audit["model_attempts"])
    record_property("review", ",".join(audit["review_steps"]))
    moves = (["上涨", "上升", "上行", "抬升", "走高", "升高", "高于", "更高"] if last > first else
             ["下跌", "下降", "走低", "回落", "低于", "更低", "下滑"] if last < first else ["持平", "相同", "一致"])
    case = {"summary_groups": [moves], "answer_groups": [[f"{value:.2f}", f"{value:g}"] for value in (first, last)]}
    assert not observations.answer_issues(case, turn["final_text"]), turn["final_text"]
    history = requests.get(f"{_BASE}/api/agent/sessions/{session}/messages", timeout=10).json()["data"]
    assert history[-1]["content"] == turn["final_text"]
