"""对话上下文预算（spec 59）

手写工具循环（spec 42）里两处硬编码此前不可调：
  - `TOOL_RESULT_MAX_CHARS = 8000`（单条工具结果上限）——批量工具（全市场扫描/形态雷达）
    轻易超过 8k，被截断后模型看不到后半段；
  - 工具循环最大轮次 `10`——写死，且撞上限时**不告诉用户**。

本模块把两者变成**可配 + 有护栏**的预算，并暴露 `source` 便于排查"为什么这次多返回了"：

    tool_result_limit()   → 单条工具结果字符上限（默认 14400，env QTRADER_TOOL_RESULT_MAX_CHARS）
    max_tool_rounds()     → 工具循环最大轮次（默认 20，env QTRADER_MAX_TOOL_ROUNDS）
    budget_snapshot()     → 当前生效预算 + 来源（default / env）

护栏：字符数夹到 [MIN_CHARS, HARD_CEILING_CHARS]，轮次夹到 [1, MAX_ROUNDS_CEILING]；
非法（非数字/空）回落默认。**永不抛异常**——预算解析不能拖垮对话。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_TOOL_RESULT_MAX_CHARS = 14400     # 原硬编码 8000 → 12~16k 区间取中
DEFAULT_MAX_TOOL_ROUNDS = 20              # 与**手动循环**旧行为一致（Agently 轨道原为 10，接入后统一）
MIN_CHARS = 2000
HARD_CEILING_CHARS = 32000                # 再大就失去"预算"的意义
MAX_ROUNDS_CEILING = 30

ENV_CHARS = "QTRADER_TOOL_RESULT_MAX_CHARS"
ENV_ROUNDS = "QTRADER_MAX_TOOL_ROUNDS"

#: 记录最近一次解析来源，供 budget_snapshot 报告
_SOURCE: dict[str, str] = {"chars": "default", "rounds": "default"}


def _parse_int(raw: Optional[str], default: int, floor: int, ceil: int,
               name: str) -> tuple[int, str]:
    """解析 env 值 → (值, source)；非法回落默认，越界夹到护栏"""
    if raw is None or str(raw).strip() == "":
        return default, "default"
    try:
        val = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        logger.warning("%s 非法(%r)，回落默认 %s", name, raw, default)
        return default, "default"
    if val <= 0:
        logger.warning("%s 非正(%s)，回落默认 %s", name, val, default)
        return default, "default"
    if val < floor or val > ceil:
        clamped = max(min(val, ceil), floor)
        logger.warning("%s 越界(%s)，夹到 %s（护栏 %s~%s）", name, val, clamped, floor, ceil)
        return clamped, "env"
    return val, "env"


def tool_result_limit() -> int:
    """单条工具结果字符上限（env 可覆盖，带护栏）"""
    val, src = _parse_int(os.environ.get(ENV_CHARS), DEFAULT_TOOL_RESULT_MAX_CHARS,
                          MIN_CHARS, HARD_CEILING_CHARS, ENV_CHARS)
    _SOURCE["chars"] = src
    return val


def tool_rounds_budget() -> tuple[int, str]:
    """同时返回生效的工具轮次与配置来源。"""
    return _parse_int(os.environ.get(ENV_ROUNDS), DEFAULT_MAX_TOOL_ROUNDS, 1, MAX_ROUNDS_CEILING, ENV_ROUNDS)


def max_tool_rounds() -> int:
    """工具循环最大轮次（env 可覆盖，带护栏）"""
    val, src = tool_rounds_budget()
    _SOURCE["rounds"] = src
    return val


def truncate_tool_result(text: str, limit: Optional[int] = None) -> str:
    """截断过长的工具结果，并在尾部标注截断信息

    截断时追加 `_truncated` 字段说明原始长度，避免模型误以为拿到完整数据集。
    当前工具调用明细使用该字符上限。原生 Action 的实际入模裁剪由框架负责，
    相应预算和实际投递按 SPEC 113 保存。
    """
    if limit is None:
        limit = tool_result_limit()
    if not text or len(text) <= limit:
        return text
    original = len(text)
    head = text[:limit]
    marker = json.dumps(
        {"_truncated": True,
         "_original_chars": original,
         "_note": f"结果过长已截断至 {limit} 字符（原始 {original} 字符）；"
                  f"如需完整数据请缩小查询范围（如指定股票、减少数量、加日期条件）"},
        ensure_ascii=False)
    return f"{head}\n{marker}"


def budget_snapshot() -> dict[str, Any]:
    """当前生效预算 + 来源（default / env）"""
    chars = tool_result_limit()
    rounds = max_tool_rounds()
    return {
        "tool_result_max_chars": chars,
        "max_tool_rounds": rounds,
        "defaults": {"tool_result_max_chars": DEFAULT_TOOL_RESULT_MAX_CHARS,
                     "max_tool_rounds": DEFAULT_MAX_TOOL_ROUNDS},
        "source": {"tool_result_max_chars": _SOURCE.get("chars", "default"),
                   "max_tool_rounds": _SOURCE.get("rounds", "default")},
        "env": {ENV_CHARS: os.environ.get(ENV_CHARS),
                ENV_ROUNDS: os.environ.get(ENV_ROUNDS)},
        "guards": {"min_chars": MIN_CHARS, "hard_ceiling_chars": HARD_CEILING_CHARS,
                   "max_rounds_ceiling": MAX_ROUNDS_CEILING},
    }
