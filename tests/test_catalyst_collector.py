"""验证催化剂取数只同步明确排期，缺页和无法解析可见。"""
from datetime import date
from typing import Any

import httpx
import pytest
from bs4 import BeautifulSoup

from client.services import catalyst_collector as cc


def test_fed_calendar_distinguishes_strategy_and_policy_dates() -> None:
    meetings = (
        ("January", "26-27", ""), ("March", "16-17", ""),
        ("April", "27-28", ""), ("June", "8-9", ""),
        ("July", "27-28", ""), ("September", "14-15", ""),
        ("October", "26-27", "Monetary Policy Strategy Meeting"), ("November", "16-17", ""),
    )
    rows = [
        f'<div class="fomc-meeting"><div class="fomc-meeting__month">{month}</div>'
        f'<div class="fomc-meeting__date">{days}</div>{note}</div>'
        for month, days, note in meetings
    ]
    start, end = date(2027, 1, 1), date(2027, 11, 30)
    page = BeautifulSoup('<div class="panel"><h4>2027 FOMC Meetings</h4>' + ''.join(rows) + '</div>',
                         "html.parser")
    events = {event["event_date"]: event["title"] for event in cc._fed_events(page, start, end)}
    assert events["2027-01-27"] == "美联储FOMC利率决议（美东日期）"
    assert events["2027-10-26"] == "美联储FOMC货币政策策略会议（美东日期）"
    page.select_one(".fomc-meeting").decompose()
    with pytest.raises(ValueError, match="不完整"):
        cc._fed_events(page, start, end)


@pytest.mark.parametrize("dates", ["尚未公布", "March 32-35, 2027", "March 25-24, 2027"])
def test_exhibition_requires_published_valid_dates(dates: str) -> None:
    page = BeautifulSoup(f'<p class="text-date">{dates}</p>', "html.parser")
    with pytest.raises(ValueError):
        cc._exhibition_event(page, ".text-date", "某展会")


def test_failed_source_does_not_retire_its_events(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[tuple[str, list[dict[str, Any]]]] = []

    def get(_client: httpx.Client, url: str) -> httpx.Response:
        return httpx.Response(503 if "federalreserve" in url else 200,
                              request=httpx.Request("GET", url),
                              text='<p class="text-date">March 24-26, 2000</p><p class="HeroSub">March 24-26, 2000</p>')

    def sync(source: str, _url: str, events: list[dict[str, Any]],
             _start: date, _end: date) -> tuple[int, int]:
        saved.append((source, events))
        return len(events), 0

    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(cc, "sync_catalyst_source", sync)
    result = cc.CatalystCollector().collect()
    assert result["sources_ok"] == 2 and result["sources_failed"] == 1 and result["saved"] == 0
    assert "美联储" in result["reason"]
    assert saved == [("bauma_official", []), ("semicon_official", [])]


def test_collect_selected_official_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """选择单个机构时只请求并同步其发布的排期。"""
    from unittest.mock import MagicMock

    _, source, url = cc.CATALYST_SOURCES[1]
    get = MagicMock(return_value=httpx.Response(
        200, request=httpx.Request("GET", url), text='<p class="text-date">March 24-26, 2000</p>',
    ))
    sync = MagicMock(return_value=(0, 0))
    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(cc, "sync_catalyst_source", sync)
    progress: list[dict[str, Any]] = []
    result = cc.CatalystCollector().collect(source_key=source, progress_update=progress.append)
    assert result["sources_ok"] == 1 and result["sources_failed"] == 0
    assert (progress[0]["done"], progress[0]["total"], progress[0]["current"]) == (0, 1, "bauma CHINA")
    assert progress[-1]["done"] == 1
    get.assert_called_once_with(url)
    assert sync.call_args.args[:3] == (source, url, [])
