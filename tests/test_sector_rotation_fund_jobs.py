"""板块资金补缺与月历覆盖特征测试。"""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import sector_rotation_fund_archive as archive, sector_rotation_fund_jobs as jobs
from client.services import sector_rotation_fund_source as source
from client.services.report_dates import BEIJING
from client.services.task_registry import TaskContext
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


DAY = date(2026, 12, 1)
PREVIOUS = date(2026, 11, 30)
NOW = datetime(2026, 12, 2, 12, tzinfo=BEIJING)


@pytest.fixture(autouse=True)
def calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定所需的交易日历范围并排除尚未收盘的当天。"""
    trading_days = VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 10, 30), PREVIOUS, DAY, NOW.date()))
    monkeypatch.setattr(jobs, "get_calendar", lambda: SimpleNamespace(verified_days=lambda: trading_days))


def _day(version: str, second: Decimal | None) -> dict[str, object]:
    return {"version": version, "source": source.FUND_SOURCE, "scope": jobs.FUND_SCOPES["concept"],
            "reason": None, "boards": {
                "a": {"board_id": "a", "code": "BK1128", "name": "甲", "net_inflow_cny": Decimal(0),
                      "large_net_inflow_cny": Decimal(0), "super_large_net_inflow_cny": Decimal(0)},
                "b": {"board_id": "b", "code": "BK0900", "name": "乙", "net_inflow_cny": second,
                      "large_net_inflow_cny": second, "super_large_net_inflow_cny": Decimal(0) if second is not None else None},
            }}


def test_job_fetches_only_missing_frozen_board_and_skips_completed_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """整段已有冻结名录时无需更新目录，金额为零的板块跳过。"""
    month = date(2026, 10, 30)
    records = {month: _day("fund-r1", Decimal(7)), PREVIOUS: _day("fund-r2", Decimal(8)), DAY: _day("fund-r3", None)}
    monkeypatch.setattr(archive, "read_fund_days", lambda *_: records)
    monkeypatch.setattr(source, "fund_boards", lambda _: pytest.fail("已有冻结名录仍读取目录"))
    fetched = []
    published = []

    def fetch(code: str, name: str, start: date, end: date, *, limit: int,
              calendar: VerifiedTradingDays, now: datetime) -> dict[date, source.FundAmounts]:
        fetched.append((code, name, start, end))
        return {DAY: {"net_inflow_cny": Decimal(-30), "large_net_inflow_cny": Decimal(-12),
                      "super_large_net_inflow_cny": Decimal(-18)}}

    def publish(day: date, group: str, data: archive.FundDay, *, now: datetime) -> bool:
        published.append((day, group, data))
        return True

    monkeypatch.setattr(source, "fetch_board_fund_breakdown", fetch)
    monkeypatch.setattr(archive, "publish_fund_day", publish)

    result = jobs.run_fund_rotation_job(TaskContext({"group": "concept", "month": "2026-12"}), recovery=False, now=NOW)

    assert fetched == [("BK0900", "乙", DAY, DAY)]
    assert [(day, group) for day, group, _ in published] == [(DAY, "concept")]
    assert published[0][2]["boards"]["b"]["net_inflow_cny"] == Decimal(-30)
    assert published[0][2]["boards"]["b"]["large_net_inflow_cny"] == Decimal(-12)
    assert published[0][2]["boards"]["b"]["super_large_net_inflow_cny"] == Decimal(-18)
    assert (result["filled"], result["skipped"], result["total"]) == (1, 2, 1)

    records[DAY] = _day("fund-r4", Decimal(-30))
    second = jobs.run_fund_rotation_job(TaskContext({"group": "concept", "month": "2026-12"}), recovery=False, now=NOW)
    assert (second["total"], second["skipped"], len(fetched), len(published)) == (0, 3, 1, 1)


def test_manual_fund_refresh_does_not_fill_preceding_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """只查所选日期的历史金额，冻结名录和已有零金额也保留。"""
    reads, fetched, published = [], [], []
    current = _day("fund-r3", None)

    def read(days: tuple[date, ...], group: str) -> dict[date, Any]:
        reads.append((days, group))
        return {DAY: current}

    def fetch(code: str, name: str, start: date, end: date, **kwargs: Any) -> dict[date, source.FundAmounts]:
        fetched.append((code, start, end))
        return {DAY: {"net_inflow_cny": Decimal(12), "large_net_inflow_cny": Decimal(2),
                      "super_large_net_inflow_cny": Decimal(10)}}

    monkeypatch.setattr(archive, "read_fund_days", read)
    monkeypatch.setattr(source, "fetch_board_fund_breakdown", fetch)
    monkeypatch.setattr(source, "fund_boards", lambda _: pytest.fail("已有冻结名录仍读取目录"))
    monkeypatch.setattr(archive, "publish_fund_day", lambda day, group, *_args, **_kwargs: published.append((day, group)))
    ctx = TaskContext({"target_date": str(DAY), "group": "concept", "metric": "fund_flow"})

    result = jobs.run_fund_rotation_job(ctx, recovery=False, now=NOW)

    assert reads == [((DAY,), "concept")]
    assert fetched == [("BK0900", DAY, DAY)] and published == [(DAY, "concept")]
    assert result["target_date"] == str(DAY) and set(result["day_results"]) == {str(DAY)}
    assert result["filled"] == 1 and result["skipped"] == 0

    current = _day("fund-r4", Decimal(12))
    repeat = jobs.run_fund_rotation_job(ctx, recovery=False, now=NOW)
    assert repeat["day_results"][str(DAY)]["archived"] is False
    assert repeat["total"] == 0 and repeat["skipped"] == 1 and len(fetched) == len(published) == 1


def test_manual_fund_refresh_before_source_cutoff_reports_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """收盘后仍需等资金源日终时间，提前触发无档案或源请求。"""
    monkeypatch.setattr(archive, "read_fund_days", lambda *_: pytest.fail("未到验收时点仍读取归档"))
    ctx = TaskContext({"target_date": str(NOW.date()), "group": "concept", "metric": "fund_flow"})

    result = jobs.run_fund_rotation_job(ctx, recovery=False, now=NOW.replace(hour=16, minute=4))

    assert result["postponed"] and result["day_results"][str(NOW.date())]["reason_code"] == "fund_history_not_ready"


def test_calendar_reports_partial_board_dates_and_keeps_zero_covered(monkeypatch: pytest.MonkeyPatch) -> None:
    """单日净额覆盖不能用多日缺口或榜单正负筛选代替。"""
    records = {date(2026, 10, 30): _day("fund-r1", Decimal(7)),
               PREVIOUS: _day("fund-r2", None), DAY: _day("fund-r3", Decimal(-30))}
    monkeypatch.setattr(archive, "read_fund_days", lambda *_: records)

    month = jobs.read_fund_calendar(group="concept", now=NOW)

    first, today = month["days"][:2]
    assert first["status"] == "partial" and first["can_backfill"]
    assert first["windows"][0]["status"] == "ready" and first["windows"][0]["ranked_count"] == 2
    assert first["windows"][1]["status"] == "partial" and first["windows"][1]["ranked_count"] == 1
    assert first["windows"][1]["diagnostics"]["missing_dates"] == [str(PREVIOUS)]
    assert today["status"] == "pending" and today["reason_code"] == "fund_history_not_ready"
