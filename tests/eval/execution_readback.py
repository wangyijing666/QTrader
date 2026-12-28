"""通过可观测性 HTTP 接口逐块核对本次执行的正文、节点及工具实参。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from hashlib import sha256
import json
from typing import Any


def _tool_key(name: str, arguments: dict[str, Any]) -> tuple[str, str]:
    return name, json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def verify_details(
    root: dict[str, Any], events: list[dict[str, Any]], fetch: Callable[..., dict[str, Any]],
    expected_calls: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """核对节点父子关系、事件引用、正文清单和已完成的物理调用。"""
    trace_id = root["trace_id"]
    nodes: dict[str, dict[str, Any]] = {}
    cursor = None
    while True:
        page = fetch("spans", limit=500, **({"cursor": cursor} if cursor else {}))
        for node in page["items"]:
            if (node["trace_id"] != trace_id or node["span_id"] in nodes or node["parent_missing"]
                    or node["status"] == "running"):
                raise ValueError("节点身份、归属或终态错误")
            nodes[node["span_id"]] = node
        next_cursor = page["next_cursor"]
        if next_cursor is None:
            break
        if not page["items"] or next_cursor == cursor:
            raise ValueError("节点游标未推进")
        cursor = next_cursor

    payloads: dict[str, str] = {}
    seen_event_ids: set[str] = set()
    tool_arguments: dict[str, dict[str, Any]] = {}
    chunks = total_bytes = 0
    for entry in events:
        span_id, payload_id = entry["span_id"], entry["payload_id"]
        if entry["event_id"] in seen_event_ids or (span_id and span_id not in nodes):
            raise ValueError("事件标识重复或引用了缺失节点")
        seen_event_ids.add(entry["event_id"])
        if payload_id is None or payload_id in payloads:
            continue
        digest, size, index = sha256(), 0, 0
        arguments: list[str] = []
        while True:
            part = fetch(f"payloads/{payload_id}", chunk=index)
            body = part["text"].encode("utf-8")
            if (part["trace_id"] != trace_id or part["payload_id"] != payload_id or part["chunk_index"] != index
                    or part["label"] != entry["payload_label"] or not part["capture_complete"]
                    or sha256(body).hexdigest() != part["chunk_sha256"]):
                raise ValueError("正文归属、完整性或分块摘要错误")
            digest.update(body)
            size += len(body)
            if entry["payload_label"] == "actual_tool_arguments":
                arguments.append(part["text"])
            chunks += 1
            index += 1
            if part["next_chunk"] is None:
                if (index != part["chunk_count"] or size != part["stored_bytes"] or size != entry["stored_bytes"]
                        or digest.hexdigest() != part["sha256"]):
                    raise ValueError("完整正文的字节数或 SHA-256 错误")
                break
            if part["next_chunk"] != index or index >= part["chunk_count"]:
                raise ValueError("正文游标未推进")
        total_bytes += size
        payloads[payload_id] = entry["payload_label"]
        if arguments:
            tool_arguments[payload_id] = json.loads("".join(arguments))

    keys: Counter[tuple[str, str]] = Counter()
    models = 0
    for node in nodes.values():
        if node["parent_span_id"] and node["parent_span_id"] not in nodes:
            raise ValueError("缺少父节点")
        input_id, output_id = node["input_payload_id"], node["output_payload_id"]
        if any(body and body not in payloads for body in (input_id, output_id)):
            raise ValueError("节点引用的正文未读回")
        if node["kind"] == "model_attempt":
            if node["status"] == "succeeded" and (node["response_presence"] != "complete" or not input_id or not output_id):
                raise ValueError("成功模型请求的收发证据缺失")
            models += 1
        if node["kind"] == "tool" and input_id in tool_arguments:
            if node["status"] == "succeeded" and not output_id:
                raise ValueError("工具已结束但缺少原始返回")
            keys[_tool_key(node["name"], tool_arguments[input_id])] += 1
    calls = root["calls"]
    if (calls["tool_executions_unconfirmed"] or calls["model_attempts_unconfirmed"]
            or calls["tool_executions"] != sum(keys.values()) or calls["model_attempts"] != models):
        raise ValueError("物理工具或模型次数无法与执行根对账")
    if expected_calls is not None:
        expected = {_tool_key(call["name"], call["arguments"]) for call in expected_calls}
        if keys != Counter(expected):
            raise ValueError("物理工具重复执行或与对话中的工具及参数不一致")
    return {"span_count": len(nodes), "payload_count": len(payloads), "chunk_count": chunks,
            "verified_bytes": total_bytes, "model_attempts": models, "unique_tool_calls": len(keys),
            "duplicate_tool_calls": sum(keys.values()) - len(keys),
            "started_at": root["started_at"], "finished_at": root["finished_at"]}
