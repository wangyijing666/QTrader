"""板块动能只使用所选窗口的真实逐日归档和连续开市日。"""
from datetime import date, timedelta

import pytest

from client.services.sector_rotation_momentum import MomentumSession, build_sector_momentum

_DATES = tuple(date(2026, 11, day) for day in range(9, 31) if date(2026, 11, day).weekday() < 5)


def _session(rank: int | None, *, rule: str = "117.2", status: str = "ready", benchmark: str = "000300.SH",
             peer_rank: int | None = 1, pool: tuple[str, ...] = ("board", "peer")) -> MomentumSession:
    return {"rule_version": rule, "window_status": status, "benchmark": benchmark,
            "ranks": {"board": rank, "peer": peer_rank}, "pool": pool}


def test_momentum_counts_observed_days_and_keeps_unknown_days_separate() -> None:
    days = _DATES[-6:]
    snapshots = {
        days[0]: _session(10, rule="117.1"),
        days[1]: _session(11),
        days[3]: _session(9, status="unavailable"),
        days[4]: _session(10, status="partial"),
        days[5]: _session(6),
    }

    result = build_sector_momentum(days, snapshots, "board")

    assert result["momentum"] == {
        "consecutive_days": 2, "streak_is_lower_bound": True, "appearances": 3,
        "observed_sessions": 4, "lookback_sessions": 6, "rank_change": 4, "since": str(days[4]), "rank_threshold": 10,
    }
    assert [(point["rank"], point["status"]) for point in result["momentum_history"]] == [
        (10, "ranked"), (11, "outside"), (None, "unavailable"), (None, "unavailable"), (10, "ranked"), (6, "ranked"),
    ]


def test_momentum_known_outside_stops_streak_even_with_earlier_gaps() -> None:
    days = _DATES[-4:]
    snapshots = {days[1]: _session(11), days[2]: _session(10), days[3]: _session(10)}

    result = build_sector_momentum(days, snapshots, "board")

    assert result["momentum"]["consecutive_days"] == 2
    assert result["momentum"]["streak_is_lower_bound"] is False
    assert result["momentum"]["rank_change"] == 0
    assert result["momentum"]["since"] == str(days[2])
    assert [point["trade_date"] for point in result["momentum_history"]] == [str(day) for day in days]


def test_momentum_caps_fully_ranked_lookback_at_fifteen() -> None:
    snapshots = {day: _session(10) for day in _DATES}

    result = build_sector_momentum(_DATES, snapshots, "board")

    assert len(result["momentum_history"]) == 15 < len(_DATES)
    assert result["momentum"]["appearances"] == result["momentum"]["consecutive_days"] == 15
    assert result["momentum"]["streak_is_lower_bound"] is True
    assert result["momentum"]["since"] == str(_DATES[-15])


def test_momentum_counts_concept_top_three_without_changing_actual_ranks() -> None:
    days = _DATES[-3:]
    snapshots = dict(zip(days, (_session(11), _session(4), _session(2))))

    result = build_sector_momentum(days, snapshots, "board", top_n=3)

    assert result["momentum"] == {
        "consecutive_days": 1, "streak_is_lower_bound": False, "appearances": 1,
        "observed_sessions": 3, "lookback_sessions": 3, "rank_change": 2, "since": str(days[-1]), "rank_threshold": 3,
    }
    assert [(point["rank"], point["status"]) for point in result["momentum_history"]] == [
        (11, "outside"), (4, "outside"), (2, "ranked"),
    ]


@pytest.mark.parametrize("yesterday", (
    None,
    _session(None),
    _session(9, rule="117.1"),
    _session(9, benchmark="000001.SH"),
    _session(9, pool=("board", "peer", "outside-pool")),
    _session(9, peer_rank=None),
))
def test_momentum_does_not_compare_across_missing_or_incompatible_yesterday(
    yesterday: MomentumSession | None,
) -> None:
    days = _DATES[-3:]
    snapshots = {days[0]: _session(9), days[2]: _session(6)}
    if yesterday is not None:
        snapshots[days[1]] = yesterday

    result = build_sector_momentum(days, snapshots, "board")

    assert result["momentum"]["rank_change"] is None


def test_momentum_compares_actual_ranks_on_either_side_of_top_ten() -> None:
    days = _DATES[-2:]
    snapshots = {days[0]: _session(8, pool=("peer", "board")), days[1]: _session(12)}

    result = build_sector_momentum(days, snapshots, "board")

    assert result["momentum"]["rank_change"] == -4
    assert result["momentum"]["consecutive_days"] == 0
    assert result["momentum"]["streak_is_lower_bound"] is False
    assert result["momentum"]["since"] is None


def test_momentum_does_not_infer_outside_from_a_missing_anchor() -> None:
    days = (_DATES[-1], _DATES[-1] + timedelta(days=1))
    snapshots = {days[0]: _session(3), days[1]: _session(None)}

    result = build_sector_momentum(days, snapshots, "board")

    assert result["momentum"]["consecutive_days"] == 0
    assert result["momentum"]["streak_is_lower_bound"] is True
    assert result["momentum"]["since"] is None
    assert result["momentum"]["observed_sessions"] == 1
