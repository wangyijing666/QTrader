"""盘前轮动使用同日、同版本的公开证据。"""
from datetime import date, datetime
from typing import Any
from unittest.mock import Mock

import pytest

from client.services import report_brief, report_brief_rotation
from client.services.report_dates import BEIJING

_TRADE_DAY = date(2026, 11, 30)
_START = datetime(2026, 12, 1, 8, 45, tzinfo=BEIJING)


def _row(key: str, name: str, rank: int, daily: float, cash: float | None) -> dict[str, Any]:
    """构造用于验证合并、上榜和真实零值的归档条目。"""
    return {"board_id": name, "name": name, "signals": [key], "rank": rank, "return_pct": 2.5,
            "return_1d_pct": daily, "excess_1d_pp": daily - 1, "excess_pp": 1.1, "net_inflow_cny": cash,
            "evidence_link": f"/sector-rotation?date={_TRADE_DAY}&version=117.2-r9&comparison_version=fund-r4",
            "previous_state": {"label": "强势延续"}, "state_streak": {"days": 2, "lower_bound": True},
            "momentum": {"consecutive_days": 3, "streak_is_lower_bound": False, "rank_threshold": 10},
            "fund_flow": {"observed_days": 3 if cash is None else 5, "positive_days": 2,
                          "daily": [{"trade_date": str(_TRADE_DAY), "net_inflow_cny": 0}]},
            "participation": {"breadth_pct": 67.5}}


def _source(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"trade_date": str(_TRADE_DAY), "status": "partial", "version": "117.2-r9", "fund_version": "fund-r4",
            "coverage": {"board_count": 100, "states_observed": 50, "price_flow_pairs": 40},
            "counts": {key: sum(key in row["signals"] for row in rows) for key in ("strengthening", "continuing", "cooling")},
            "rows": rows}


def test_read_brief_rotation_projects_public_states_and_preserves_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    industry = _source([_row("strengthening", "接棒行业", 1, 2, 20), _row("continuing", "延续行业", 2, 1, 0),
                        _row("cooling", "较轻降温", 3, -1, 7), _row("cooling", "明显降温", 4, -4, -8),
                        _row("cooling", "中间降温", 5, -2, None)])
    concept = _source([_row("continuing", "延续概念", 1, 1, 0)])
    query = Mock(return_value={"status": "partial", "groups": {"industry": industry, "concept": concept}})
    monkeypatch.setattr(report_brief_rotation, "query_sector_rotation_changes", query)

    rotation = report_brief_rotation.read_brief_rotation(_TRADE_DAY, _START)

    query.assert_called_once_with(trade_date=str(_TRADE_DAY), group="all", window=5, cutoff=_START)
    assert rotation["status"] == "partial" and rotation["groups"]["industry"]["coverage"]["states_observed"] == 50
    rising, continuing, cooling = rotation["stages"]
    assert [stage["label"] for stage in rotation["stages"]] == ["接棒候选", "强势延续", "开始降温"]
    assert rising["boards"][0]["return_1d_pct"] == 2
    assert continuing["boards"][0]["net_inflow_cny"] == 0 and "净额为零" in continuing["boards"][0]["price_flow"]
    assert continuing["boards"][1]["group"] == "concept"
    assert cooling["matched_count"] == 3 and [board["name"] for board in cooling["boards"]] == ["明显降温", "中间降温"]
    assert "价资分歧" in cooling["boards"][0]["price_flow"] and "至少 2 日" in cooling["boards"][0]["duration"]
    assert cooling["boards"][1]["net_inflow_cny"] is None and cooling["boards"][1]["fund_observed_days"] == 3


def test_brief_rotation_rejects_a_different_archive_date(monkeypatch: pytest.MonkeyPatch) -> None:
    source = {**_source([]), "trade_date": "2026-11-27"}
    monkeypatch.setattr(report_brief_rotation, "query_sector_rotation_changes",
                        Mock(return_value={"status": "ready", "groups": {"industry": source}}))

    with pytest.raises(ValueError, match="上一交易日不一致"):
        report_brief_rotation.read_brief_rotation(_TRADE_DAY, _START)


def test_retired_push_and_public_rotation_rendering(monkeypatch: pytest.MonkeyPatch) -> None:

    source = _source([_row("continuing", "测试延续行业", 1, 2, 100_000_000)])
    monkeypatch.setattr(report_brief_rotation, "query_sector_rotation_changes",
                        Mock(return_value={"status": "ready", "groups": {"industry": source}}))
    rotation = report_brief_rotation.read_brief_rotation(_TRADE_DAY, _START)
    report = {"trade_date": str(_START.date()), "market_as_of": str(_TRADE_DAY), "mode": "formal",
              "status": "available", "rotation": rotation, "holdings": ["个人数据测试值"]}
    result = report_brief.push_report_brief(report)
    assert result["pushed"] == 0 and "弃用" in result["reason"]
    body = report_brief.render_report_brief(report)
    assert all(value in body for value in ("2026-11-30 日终", "117.2-r9", "fund-r4", "5 日主力净额 +1.00 亿元", "连续 3 日"))
    assert "个人数据测试值" not in body
