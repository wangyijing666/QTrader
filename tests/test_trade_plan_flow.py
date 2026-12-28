"""交易计划预览工作流测试（109-SPEC）：只发布人工中断，不持有保存权限。"""
from __future__ import annotations

import asyncio

import pytest

from client.workflow.trade_plan_flow import build_flow, create_plan_interrupt


def test_preview_interrupt_keeps_server_preview_and_evidence() -> None:
    """中断由 TriggerFlow 生成，绑定服务端预览与原始依据。"""
    preview = {"action": "hold", "confidence": 70, "reason": "持有", "plan": {}}
    evidence = {"kline_date": "2026-11-12"}
    execution_id, interrupt_id, payload = asyncio.run(create_plan_interrupt({
        "code": "600519.SH", "positions": [{"stock_code": "600519.SH", "volume": 100}],
        "snapshot": {"plan_evidence": evidence}, "preview": preview,
    }))
    assert execution_id and interrupt_id
    assert payload == {"stock_code": "600519.SH", "preview": preview, "evidence": evidence}


def test_no_holding_cannot_issue_preview_interrupt() -> None:
    """空持仓不会发出确认凭据。"""
    with pytest.raises(ValueError, match="当前无持仓"):
        asyncio.run(create_plan_interrupt({"positions": []}))


def test_build_flow_has_mermaid() -> None:
    """实际编排能导出图。"""
    assert "flowchart" in build_flow().to_mermaid()
