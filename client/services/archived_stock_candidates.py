"""开放式 A 股选股使用同一窗口的通达信归档日线。"""
import json
from datetime import date, datetime
from statistics import median
from typing import Any

from client.services import db_pool, execution_evidence_storage as evidence_store, report_dates
from client.services.report_analysis import security_kind

MAX_STOCK_CANDIDATES = 12


def get_archived_stock_candidates(count: int, end_date: str) -> dict[str, Any]:
    """按五个收盘间隔排名，仅纳入六个交易日均有实际成交的 A 股。"""
    if not 1 <= count <= MAX_STOCK_CANDIDATES:
        raise ValueError(f"选股数量须在 1 至 {MAX_STOCK_CANDIDATES} 之间")
    end = date.fromisoformat(end_date)
    try:
        days = report_dates.closed_trade_window(end, 6, now=datetime.now(report_dates.BEIJING))
    except ValueError as exc:
        return {"error": str(exc), "reason_code": "calendar_unverified"}

    marks = ",".join(["%s"] * len(days))
    rows = db_pool.execute_query(
        "SELECT d.stock_code, s.stock_name, "
        "MAX(CASE WHEN d.trade_date = %s THEN d.close_price END) AS first_close, "
        "MAX(CASE WHEN d.trade_date = %s THEN d.close_price END) AS last_close, "
        "AVG(CASE WHEN d.trade_date > %s THEN d.amount END) AS average_amount "
        "FROM trade_stock_daily d LEFT JOIN trade_stock s ON d.stock_code = s.stock_code "
        f"WHERE d.trade_date IN ({marks}) AND d.data_source = 'tdx' "
        "AND d.close_price > 0 AND d.volume > 0 AND d.amount > 0 "
        "GROUP BY d.stock_code, s.stock_name HAVING COUNT(*) = %s",
        (days[0], days[-1], days[0], *days, len(days)),
    )
    stocks = [row for row in rows if security_kind(row["stock_code"]) == "a_share"]
    if not stocks:
        return {"error": f"{days[0]} 至 {days[-1]} 的通达信归档中没有六日均有成交的 A 股。",
                "reason_code": "archived_candidates_unavailable"}
    threshold = median(row["average_amount"] for row in stocks)
    ranked = [{**row, "return_pct": (row["last_close"] / row["first_close"] - 1) * 100}
              for row in stocks if row["average_amount"] >= threshold]
    ranked.sort(key=lambda row: (-row["return_pct"], -row["average_amount"], row["stock_code"]))
    return {"data": {"start_date": days[0].isoformat(), "trade_date": days[-1].isoformat(),
                     "source": "mysql", "data_source": "tdx", "price_basis": "前复权",
                     "sample_size": len(stocks), "minimum_average_amount": threshold, "rows": ranked[:count]}}


def _captured_json(principal: str, trace_id: str, payload_id: str) -> dict[str, Any]:
    """从过完整性校验的分块还原实际归档的对象。"""
    first = evidence_store.read_chunk(principal, trace_id, payload_id, 0)
    if not first["capture_complete"] or first.get("producer_complete") is False:
        return {}
    text = first["text"] + "".join(
        evidence_store.read_chunk(principal, trace_id, payload_id, index)["text"]
        for index in range(1, first["chunk_count"])
    )
    return json.loads(text)


def read_candidate_receipt(
    principal: str, session_id: str, reference: dict[str, Any],
) -> tuple[dict[str, Any], str] | None:
    """回读同一会话原子任务实际采用的选股回执，并核对候选顺序。"""
    trace_id = reference["trace_id"]
    try:
        if not trace_id or evidence_store.read_trace(principal, trace_id)["session_id"] != session_id:
            return None
        spans = evidence_store.span_page(principal, trace_id, limit=500)
        parents = {span["span_id"]: span for span in spans if span["kind"] == "subtask"}
        matches = []
        for span in spans:
            if (span["kind"] != "tool_consumption" or span["name"] != "get_archived_stock_candidates"
                    or span["status"] != "succeeded" or not (payload_id := span["output_payload_id"])
                    or not (parent := parents.get(span["parent_span_id"]))):
                continue
            if "selection_task_id" in reference:
                if str(parent.get("task_id")) != str(reference["selection_task_id"]):
                    continue
            elif not (inputs := parent["input_payload_id"]) or (
                _captured_json(principal, trace_id, inputs).get("question") != reference["question"]
            ):
                continue
            receipt = _captured_json(principal, trace_id, payload_id)
            data = receipt.get("data") or {}
            if (receipt.get("freshness", {}).get("status") == "historical" and data.get("trade_date")
                    and data["trade_date"] == reference.get("selection_date", data["trade_date"])
                    and [row["stock_code"] for row in data["rows"]] == reference["symbols"]):
                matches.append((data, payload_id))
        return matches[0] if len(matches) == 1 else None
    except (evidence_store.EvidenceNotFound, evidence_store.EvidenceAccessError, evidence_store.PayloadExpired):
        return None
