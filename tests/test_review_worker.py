"""Reflexion 盘后反思 worker 测试（spec 44 §2.3）。"""
from unittest.mock import Mock

import pytest

from client.services.review_worker import _parse_lessons, run_daily_review

pytestmark = pytest.mark.unit


def _position():
    return {
        "stock_code": "600519.SH", "stock_name": "贵州茅台", "volume": 100,
        "avg_price": 1500.0, "last_price": 1450.0,
        "profit": -5000.0, "profit_ratio": -3.33,
    }


def test_no_positions_skips():
    result = run_daily_review(positions=[], review_date="2026-11-03")
    assert result["positions_reviewed"] == 0
    assert result["lessons_created"] == 0
    assert result["skipped"] == "no_positions"


def test_no_historical_knowledge_does_not_call_llm():
    llm = Mock()
    result = run_daily_review(
        positions=[_position()], knowledge_fn=lambda _: [], llm_fn=llm,
        save_fn=Mock(), exists_fn=lambda _: False,
    )
    llm.assert_not_called()
    assert result["positions_reviewed"] == 1
    assert result["lessons_created"] == 0


def test_generates_and_saves_lessons():
    save = Mock(return_value=1)
    llm = Mock(return_value="[\"跌破成本后应优先执行既定止损规则\", \"不能因为浮亏扩大而临时放宽仓位上限\"]")
    result = run_daily_review(
        positions=[_position()],
        review_date="2026-11-03",
        knowledge_fn=lambda _: [{"kind": "rule", "content": "单股仓位不超过 15%"}],
        quote_fn=lambda _: {"last_price": 1450.0, "change_pct": -2.1},
        llm_fn=llm,
        save_fn=save,
        exists_fn=lambda _: False,
    )

    assert result["lessons_created"] == 2
    assert save.call_count == 2
    args, kwargs = save.call_args
    assert args[0] == "lesson"
    assert kwargs["stock_code"] == "600519.SH"
    assert kwargs["source_session"] == "reflexion:2026-11-03:600519.SH"
    assert kwargs["source"] == "reflexion"


def test_idempotent_source_session_skips_existing():
    save = Mock()
    result = run_daily_review(
        positions=[_position()], review_date="2026-11-03",
        knowledge_fn=lambda _: [{"kind": "rule", "content": "止损 8%"}],
        llm_fn=Mock(return_value="[\"应执行止损\"]"),
        save_fn=save, exists_fn=lambda _: True,
    )
    assert result["lessons_created"] == 0
    assert result["skipped_lessons"] == 1
    save.assert_not_called()


def test_invalid_llm_output_returns_error_without_saving():
    save = Mock()
    result = run_daily_review(
        positions=[_position()], knowledge_fn=lambda _: [{"kind": "rule", "content": "规则"}],
        llm_fn=Mock(return_value="没有 JSON"), save_fn=save, exists_fn=lambda _: False,
    )
    assert result["lessons_created"] == 0
    assert result["errors"]
    save.assert_not_called()


def test_parse_lessons_accepts_code_fence():
    raw = "```json" + "\n" + "[\"教训 A\", \"教训 B\"]" + "\n" + "```"
    assert _parse_lessons(raw) == ["教训 A", "教训 B"]
