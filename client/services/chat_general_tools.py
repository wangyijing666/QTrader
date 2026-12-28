"""普通聊天执行阶段的通用只读工具选择与日历回执展示。"""
from __future__ import annotations

import json
import os
from typing import Any

import httpx

from client.infra.model_evidence import direct_chat_json, take_chat_message
from client.services.app_config import checked_section
from client.services.chat_attachment import current_images
from client.services.llm_client import llm_headers
from client.tools import manager


def optional_arguments(question: str, session_id: str, tool: str, instruction: str, stage: str, *,
                       required: bool = False) -> dict[str, Any] | None:
    """单次选择，拒绝把多次请求截成首项。"""
    calls = optional_calls(question, session_id, tool, instruction, stage, required=required)
    return calls[0] if calls else None


def optional_calls(question: str, session_id: str, tool: str, instruction: str, stage: str, *,
                   required: bool = False, limit: int = 1) -> list[dict[str, Any]]:
    """请模型按原话选择工具，执行前对整组同名调用逐项校验。"""
    cfg = checked_section("model")
    info = manager.get_info(tool)
    schema = info["args"]
    choice = {"type": "function", "function": {"name": tool}} if required else "auto"
    body = {"model": cfg["model_name"], "stream": False, "parallel_tool_calls": limit > 1, "tool_choice": choice,
            "tools": [{"type": "function", "function": {"name": tool, "description": info["desc"], "parameters": schema}}],
            "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": question}]}
    context = current_images.get()
    if context is not None:
        body["messages"] = [
            {"role": "system", "content": instruction + " 用户上传的原图也是原始输入，依题意读取对应值、期间及单位。"},
            *context.history, {"role": "user", "content": [{"type": "text", "text": question}, *context.current]},
        ]
    key = os.getenv("LLM_API_KEY") or cfg.get("api_key")
    with httpx.Client(timeout=45, trust_env=False) as client:
        with direct_chat_json(client, cfg["base_url"].rstrip("/") + "/chat/completions", body=body,
                              headers=llm_headers(str(key), session_id), name=stage) as (raw, node, payload_id):
            message, _ = take_chat_message(raw, node, payload_id)
            calls = message.get("tool_calls") or []
            if len(calls) > limit or any(c["function"]["name"] != tool for c in calls):
                raise ValueError(f"{tool} 工具指令名称或数量无效")
            result = []
            for call in calls:
                args = json.loads(call["function"]["arguments"])
                if (not isinstance(args, dict) or args.keys() - schema["properties"].keys()
                        or not set(schema["required"]).issubset(args)):
                    raise ValueError(f"{tool} 工具实参格式无效")
                result.append(args)
            return result


def calendar_arguments(question: str, session_id: str, today: str) -> dict[str, Any] | None:
    """把已识别事项中独立的市场日历需求交给模型选工具和填参。"""
    prompt = (f"当前北京时间日期为 {today}。你在执行已经确认的子任务。用户要的结果本身是市场日历时，"
              "使用 query_trading_day 取数。日期只用来限定股价、成交、账户、个股停牌、统计或财经事件时不要调用。"
              "查询日历以市场为准，未指明时用 CN_A；其他市场也调用工具并原样保留该市场，港股可写 HK。"
              "查询某天用 is_open；单问前一日或后一日用 previous 或 next，同时问两侧用 neighbors；"
              "查询区间有哪些或有几天用 range，保留用户原始首尾日期。未给基准的上一个或下一个交易日以今天为基准。"
              "需要具体日期但无法从原话确定时不要编造；不要自行推算开休市或先求出交易日再传参。")
    return optional_arguments(question, session_id, "query_trading_day", prompt, "trading_calendar_arguments")


def calendar_text(result: dict[str, Any]) -> str:
    """只展示已核验的日期，空区间和超出覆盖分别作答。"""
    status, op = result.get("status"), result.get("operation")
    if status not in {"ok", "partial"}:
        text = result.get("reason") or result.get("error") or "未取得交易日历回执。"
        if coverage := result.get("coverage"):
            text += f"已核验范围为 {coverage['start']} 至 {coverage['end']}。"
        return text
    if op == "range":
        text = f"{result['start_date']} 至 {result['end_date']}（含首尾），A 股共有 {result['count']} 个交易日。"
        if result["trading_days"]:
            text += "\n" + "、".join(result["trading_days"]) + "。"
        return text
    day = result["date"]
    if op == "is_open":
        state = "开市" if result["is_open"] else "休市"
        return f"{day} A 股{state}。"
    values = [f"{label}为 {result[k]}" for k, label in (("previous", "上一个交易日"), ("next", "下一个交易日"))
              if result.get(k)]
    text = f"以 {day} 为基准，A 股" + "，".join(values) + "。"
    return text + (result["reason"] if status == "partial" else "")
