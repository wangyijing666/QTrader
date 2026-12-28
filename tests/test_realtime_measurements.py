"""Spec 114 实测报告的报价时间与分钟首见口径。"""
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from subprocess import CompletedProcess
import sys

import pytest

from demo import _verify_spec114_market as sampler
from client.services.market_quote_time import BEIJING
from demo._verify_spec114_market import first_observed_minutes, summarize_quotes


def test_scheduled_measurement_uses_new_interpreter_after_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """等待进程只发起一个明确的子命令，子进程重新导入工作树。"""
    now = datetime(2026, 11, 30, 9, 29, 58, tzinfo=BEIJING)
    expected_start = now + timedelta(seconds=2)
    output = tmp_path / "采样结果.json"
    settings = tmp_path / "settings.yaml"
    settings.touch()
    launched: list[list[str]] = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now

    def wait(seconds: float) -> None:
        nonlocal now
        now += timedelta(seconds=seconds)

    def run(command: list[str], *, check: bool) -> CompletedProcess[str]:
        assert now == expected_start and check is False
        launched.append(command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(sampler, "datetime", Clock)
    monkeypatch.setattr(sampler, "sleep", wait)
    monkeypatch.setattr(sampler.subprocess, "run", run)
    monkeypatch.setattr(sampler, "QmtSharedSource", lambda: pytest.fail("等待进程不应直接连接 QMT"))
    monkeypatch.setattr(sys, "argv", [
        "demo._verify_spec114_market", "--date", "2026-11-30", "--start-at", "09:30",
        "--output", str(output), "--seconds", "360", "--interval", "15", "--qmt-settings", str(settings),
    ])

    assert sampler.main() == 0
    assert launched == [[
        sys.executable, "-m", "demo._verify_spec114_market", "--date", "2026-11-30",
        "--seconds", "360", "--interval", "15", "--output", str(output), "--qmt-settings", str(settings),
    ]]


def test_quote_delay_excludes_web_update_and_cross_session() -> None:
    """超龄的同段源快照仍用于统计。网页更新时间、午休、上午旧行情分别排除。"""
    common = {
        "source": "qmt_shared", "code": "600519.SH", "checked_at": "2026-11-26T13:02:00+08:00",
        "market_open": True, "status": "live", "as_of": "2026-11-26T13:01:58+08:00",
    }
    rows = [
        common,
        dict(common, status="stale", as_of="2026-11-26T13:01:05+08:00"),
        dict(common, status="stale", as_of="2026-11-26T11:29:58+08:00"),
        dict(common, market_open=False, status="market_closed"),
        dict(common, source="tencent", status="unknown_time", as_of=None,
             source_updated_at="2026-11-26T13:02:00+08:00"),
    ]
    result = summarize_quotes(rows)
    assert result["qmt_shared"]["valid_samples"] == 2
    assert result["qmt_shared"]["p95_seconds"] == 55
    assert result["qmt_shared"]["statuses"] == {"live": 1, "stale": 2, "market_closed": 1}
    assert result["tencent"]["valid_samples"] == 0
    assert result["tencent"]["p95_seconds"] is None


def test_retired_source_samples_are_not_used_for_p95() -> None:
    rows = [
        {"source": "tencent", "status": "live", "market_open": True,
         "checked_at": "2026-11-26T09:32:02+08:00", "as_of": "2026-11-26T09:32:01+08:00"},
        {"source": "tencent", "status": "source_unavailable", "market_open": True,
         "checked_at": "2026-11-26T09:32:05+08:00", "reason_code": "source_excluded"},
    ]
    result = summarize_quotes(rows)["tencent"]
    assert result["excluded"] is True
    assert result["valid_samples"] == 0
    assert result["p95_seconds"] is None


def test_first_observed_minute_uses_source_read_time_and_excludes_prior_bars() -> None:
    """检查开始前已闭合的旧点和仍缺失的分钟不会写成首见。"""
    started = datetime(2026, 11, 26, 9, 31, 10, tzinfo=BEIJING)
    source = {"status": "available", "checked_at": "2026-11-26T09:32:03+08:00",
              "price": {"valid": 2, "missing": ["0933"]}}
    first_poll = {"code": "600519.SH", "trade_date": "2026-11-26",
                  "checked_at": "2026-11-26T09:32:00+08:00", "sources": {"qmt_shared": source}}
    second_poll = {**first_poll, "checked_at": "2026-11-26T09:33:00+08:00",
                   "sources": {"qmt_shared": {**source, "checked_at": "2026-11-26T09:33:04+08:00"}}}
    rows = first_observed_minutes([first_poll, second_poll], started)
    assert rows == [{
        "code": "600519.SH", "source": "qmt_shared", "minute_ended_at": "2026-11-26T09:32:00+08:00",
        "first_observed_at": "2026-11-26T09:32:03+08:00", "delay_seconds": 3,
    }]


def test_first_observed_minutes_do_not_infer_a_trade_during_verified_halt() -> None:
    """复用分时同口径的停牌区间，完全停牌的分钟不能被当作已经读到。"""
    started = datetime(2026, 11, 26, 9, 30, 10, tzinfo=BEIJING)
    observed_at = "2026-11-26T09:34:02+08:00"
    report = {
        "code": "123291.SZ", "trade_date": "2026-11-26", "checked_at": "2026-11-26T09:34:01+08:00",
        "halt_intervals": [{
            "source": "szse", "start": "2026-11-26T09:31:15+08:00", "resume": "2026-11-26T09:33:20+08:00",
        }],
        "sources": {
            "qmt_shared": {"status": "available", "checked_at": observed_at,
                           "price": {"valid": 2, "missing": ["0932"]}},
            "tencent": {"status": "available", "checked_at": observed_at,
                        "price": {"valid": 0, "missing": ["0931", "0932", "0934"]}},
        },
    }

    observed = first_observed_minutes([report], started)

    assert [(row["source"], row["minute_ended_at"]) for row in observed] == [
        ("qmt_shared", "2026-11-26T09:31:00+08:00"),
        ("qmt_shared", "2026-11-26T09:34:00+08:00"),
    ]
