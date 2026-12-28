"""验证百度财经日历的字段解析、日期校验与失败时的入库边界。"""
from datetime import date
from typing import Any

import pytest

from client.services import calendar_collector as cc


DAY = date(2026, 8, 20)


def _row(title: str, country: str = "美国", **fields: Any) -> dict[str, Any]:
    return {"date": str(DAY), "title": title, "region": country, "star": 2, **fields}


@pytest.mark.parametrize(("title", "category", "importance"), [
    ("美联储FOMC利率决议", "interest_rate", 3), ("中国CPI数据公布", "inflation", 3),
    ("美国非农就业数据", "employment", 3), ("欧元区PMI初值", "pmi", 2),
    ("某国GDP数据", "gdp", 3), ("未知事件", "other", 2),
])
def test_parse_event(title: str, category: str, importance: int) -> None:
    event = cc._parse_event(_row(title, pubVal="0", indicateVal="1.2万", formerVal="未公布"), DAY)
    assert event is not None
    assert (event["category"], event["importance"]) == (category, importance)
    assert (event["actual_value"], event["forecast_value"], event["previous_value"]) == ("0", "1.2万", None)


@pytest.mark.parametrize("row", [
    _row("加拿大事件", "加拿大"), _row("SPDR黄金持仓"), _row("EIA原油库存变动"),
    _row("上期所铜仓单变动"), _row("MBA抵押贷款申请指数"),
])
def test_filters_events(row: dict[str, Any]) -> None:
    assert cc._parse_event(row, DAY) is None


def test_partial_page_only_saves_verified_days(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(cc, "_set_source_cookies", lambda _: None)
    monkeypatch.setattr(cc, "_PAGE_SIZE", 1)

    def fetch(_session: Any, _start: date, _end: date, page: int) -> list[dict[str, Any]]:
        if page:
            raise cc.RequestException("请求超时")
        return [
            {"date": str(DAY), "total": 1, "list": [_row("美国CPI", pubVal="0")]},
            {"date": "2026-08-21", "total": 0, "list": []},
            {"date": "2026-08-22", "total": 2, "list": [_row("美国PPI")]},
        ]

    def save(events: list[dict[str, Any]]) -> int:
        saved.extend(events)
        return len(events)

    monkeypatch.setattr(cc, "_fetch_page", fetch)
    monkeypatch.setattr(cc, "save_calendar_events", save)
    verified = []
    monkeypatch.setattr(cc, "record_calendar_days", lambda days, rows: verified.extend(days))
    progress: list[dict[str, Any]] = []
    result = cc.CalendarCollector().collect_range(DAY, date(2026, 8, 22), progress_update=progress.append)
    assert result["checked_days"] == 2 and result["failed_days"] == 1
    assert verified == [DAY, date(2026, 8, 21)]
    assert result["empty_days"] == 1
    assert result["collected"] == result["actual_events"] == len(saved) == 1
    assert saved[0]["title"] == "美国CPI"
    assert "请求超时" in result["reason"]
    assert any(step["current"] == "第 2 页" and step["done"] == 0 for step in progress)
    assert (progress[-1]["done"], progress[-1]["total"]) == (2, 3)
    assert progress[-1]["metrics"]["未核验"] == (1, "天")
    assert progress[-1]["metrics"]["处理事件"] == (1, "条")


def test_explicit_empty_differs_from_missing_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "_set_source_cookies", lambda _: None)
    verified = []
    monkeypatch.setattr(cc, "record_calendar_days", lambda days, rows: verified.extend(days))
    monkeypatch.setattr(cc, "_fetch_page", lambda *_: [{"date": str(DAY), "total": 0, "list": []}])
    completed = cc.CalendarCollector().collect_range(DAY, DAY)
    assert completed["checked_days"] == completed["empty_days"] == 1
    assert completed["collected"] == 0 and "reason" not in completed

    incomplete = cc.CalendarCollector().collect_range(DAY, date(2026, 8, 21))
    assert incomplete["checked_days"] == incomplete["empty_days"] == 1
    assert incomplete["failed_days"] == 1
    assert verified == [DAY, DAY]
    assert "百度未明确返回区间内的全部日期" in incomplete["reason"]
