"""审批门 TTL 与 eligible 预校验（spec 57）

交易计划 Workflow（spec 23）的人工确认门原先**既无时限也无前置校验**：
用户不确认，条目与后台 worker 线程就一直挂着；`/confirm` 对几天前的门照样生效；
空持仓/已有挂起门时照样发起，走到一半才 ABORT。

本模块把门的状态逻辑抽成**纯函数**（可注入 `now`，不依赖异步 workflow、不触库）：

    new_gate(...)          → 建门（带 expires_at / ttl_seconds / status=pending）
    gate_status(...)       → pending | confirmed | cancelled | expired（终态不可被过期覆盖）
    remaining_seconds(...) → 剩余秒数（过期/终态为 0）
    expire_if_needed(...)  → 惰性清扫（幂等）
    check_eligibility(...) → 发起前预校验（硬条件进 reasons，软条件进 warnings）

调用方：`client/app/plan_flow_api.py`（`_put` / `/pending` / `/confirm` / `/flow` / `/flow/eligibility`）。
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 300
_TS_FMT = "%Y-%m-%d %H:%M:%S"
TERMINAL = ("confirmed", "cancelled", "expired")
STATUSES = ("pending", "confirmed", "cancelled", "expired")


def _env_ttl() -> int:
    """TTL 可由 QTRADER_APPROVAL_TTL 覆盖；非法值回落默认"""
    raw = os.environ.get("QTRADER_APPROVAL_TTL")
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        logger.warning("QTRADER_APPROVAL_TTL 非法(%r)，回落默认 %ss", raw, DEFAULT_TTL_SECONDS)
        # 配置非法经告警路由推送（spec 50）：TTL 由 env 手写，写错会静默回落，
        # 用户以为改生效了实际没有；指纹按 key 去重，避免每次建门刷屏。
        try:
            from client.services.alert_router import AlertLevel, alert

            alert(AlertLevel.WARN, "审批门 TTL 配置非法",
                  f"QTRADER_APPROVAL_TTL={raw!r} 无法解析为整数，已回落默认 "
                  f"{DEFAULT_TTL_SECONDS}s；请修正环境变量",
                  source="approval_gate", key="approval_gate:ttl_invalid")
        except Exception as e:  # noqa: BLE001 — 告警失败不影响 TTL 回落
            logger.warning("[ALERT] 告警路由推送失败（忽略）: %s", e)
        return DEFAULT_TTL_SECONDS
    return val if val > 0 else DEFAULT_TTL_SECONDS


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    for fmt in (_TS_FMT, "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(ts), fmt)
        except (ValueError, TypeError):
            continue
    return None


# ── 建门 / 状态 ────────────────────────────────────────────────────


def new_gate(execution_id: str, interrupt: Any = None,
             ttl: Optional[int] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """创建门条目（spec 57 §2.1）"""
    now = now or datetime.now()
    ttl = int(ttl) if ttl else _env_ttl()
    return {
        "execution_id": execution_id,
        "interrupt": interrupt,
        "gate_created_at": now.strftime(_TS_FMT),
        "expires_at": (now + timedelta(seconds=ttl)).strftime(_TS_FMT),
        "ttl_seconds": ttl,
        "status": "pending",
    }


def gate_status(entry: dict[str, Any], now: Optional[datetime] = None) -> str:
    """门状态：终态（confirmed/cancelled）优先，其次按过期时间判 expired"""
    st = str((entry or {}).get("status") or "pending")
    if st in TERMINAL:
        return st
    if st == "expired":
        return "expired"
    exp = _parse((entry or {}).get("expires_at"))
    if exp is None:
        return "pending"
    now = now or datetime.now()
    return "expired" if now >= exp else "pending"


def remaining_seconds(entry: dict[str, Any], now: Optional[datetime] = None) -> int:
    """剩余秒数（终态/过期 → 0）"""
    if gate_status(entry, now=now) != "pending":
        return 0
    exp = _parse((entry or {}).get("expires_at"))
    if exp is None:
        return 0
    now = now or datetime.now()
    return max(int((exp - now).total_seconds()), 0)


def expire_if_needed(entry: dict[str, Any], now: Optional[datetime] = None) -> bool:
    """惰性清扫：把 pending 且已过期者标为 expired。**幂等**，终态不改动"""
    if not entry or gate_status(entry, now=now) != "expired":
        return False
    if str(entry.get("status")) == "expired":
        return False
    entry["status"] = "expired"
    entry["expired_at"] = (now or datetime.now()).strftime(_TS_FMT)
    return True


def mark(entry: dict[str, Any], status: str, now: Optional[datetime] = None) -> bool:
    """写入终态（confirmed/cancelled/expired）。**终态不可逆**：返回 False 表示未改动

    过期即终态：此前只用 `entry["status"] in TERMINAL` 判定，而"已过期但尚未被
    惰性清扫写成 expired"的条目其存储状态仍是 pending → `mark(entry, "confirmed")`
    会把过期门"复活"为已确认（实测可复现），等于绕过 300s TTL。现以
    `gate_status()`（含 expires_at 判定）为准，过期一律拒绝并就地记为 expired。
    """
    if status not in TERMINAL:
        raise ValueError(f"status 必须为 {TERMINAL}")
    if not entry:
        return False
    effective = gate_status(entry, now=now)
    if effective != "pending":
        # 已是终态 / 已过期：不覆盖，必要时把 expired 落成显式状态
        if effective == "expired" and str(entry.get("status")) != "expired":
            expire_if_needed(entry, now=now)
        return False
    entry["status"] = status
    entry["decided_at"] = (now or datetime.now()).strftime(_TS_FMT)
    return True


# ── 预校验 ─────────────────────────────────────────────────────────


def check_eligibility(positions_count: int | None = 0, has_pending_gate: bool = False,
                      data_stale: Any = None, warnings: Optional[list[str]] = None,
                      now: Optional[datetime] = None) -> dict[str, Any]:
    """发起交易计划 Workflow 前的预校验（spec 57 §2.1）

    Args:
        positions_count: 当前真实持仓标的数，不可核验时为 None
        has_pending_gate: 是否已有**未过期**的确认门
        data_stale: 数据停滞信息（真值/列表/字符串均可）
        warnings: 调用方追加的软提示

    Returns:
        {"eligible": bool, "reasons": [...], "warnings": [...], "checked_at": "..."}
    """
    now = now or datetime.now()
    reasons: list[str] = []
    warns: list[str] = []

    if positions_count is None:
        reasons.append("当前账户持仓不可核验，请检查 QMT 账户与共享服务。")
    elif int(positions_count or 0) <= 0:
        reasons.append("当前无持仓，交易计划无处落地（Workflow 会直接 ABORT）")
    if has_pending_gate:
        reasons.append("已有未过期的确认门，请先确认或取消（同时只允许一个）")

    if data_stale:
        detail = data_stale
        if isinstance(detail, (list, tuple, set)):
            detail = "、".join(str(x) for x in detail)
        warns.append(f"采集数据存在停滞/滞后（{detail}），计划可能基于旧数据")

    for w in (warnings or []):
        if w:
            warns.append(str(w))

    return {"eligible": not reasons, "reasons": reasons, "warnings": warns,
            "checked_at": now.strftime(_TS_FMT)}


def pending_gate_exists(entries: dict[str, dict[str, Any]], now: Optional[datetime] = None
                        ) -> Optional[str]:
    """在条目集合中找**未过期**的门，返回其 execution_id（无 → None）"""
    for eid, entry in (entries or {}).items():
        if gate_status(entry, now=now) == "pending" and entry.get("interrupt") is not None:
            return eid
    return None
