"""Spec 117 基于逐日已发布名次的板块动能。"""
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Literal, NotRequired, TypedDict

MOMENTUM_LOOKBACK = 15
TOP_RANK = 10
MomentumStatus = Literal["ranked", "outside", "unavailable"]


class MomentumSession(TypedDict):
    """同一类型、同一收益窗口下一次日终归档的排名投影。"""

    rule_version: str
    window_status: str
    ranks: Mapping[str, int | None]
    pool: NotRequired[Collection[str] | None]
    benchmark: NotRequired[str | None]


class MomentumPoint(TypedDict):
    """逐交易日保留正式名次及是否达到上榜阈值。"""

    trade_date: str
    rank: int | None
    status: MomentumStatus


class Momentum(TypedDict):
    """连续上榜、观测覆盖和最近相邻交易日可比变化。"""

    consecutive_days: int
    streak_is_lower_bound: bool
    appearances: int
    observed_sessions: int
    lookback_sessions: int
    rank_change: int | None
    since: str | None
    rank_threshold: int


class MomentumResult(TypedDict):
    """供榜单条目和详情共用的板块动能。"""

    momentum: Momentum
    momentum_history: list[MomentumPoint]


def _rank_for(session: MomentumSession | None, board_id: str) -> int | None:
    if session is None or session["window_status"] not in {"ready", "partial"}:
        return None
    rank = session["ranks"].get(board_id)
    return rank if rank is not None and rank > 0 else None


def _comparable(before: MomentumSession, after: MomentumSession) -> bool:
    if before["rule_version"] != after["rule_version"] or before.get("benchmark") != after.get("benchmark"):
        return False
    old_pool, new_pool = before.get("pool"), after.get("pool")
    if old_pool is not None or new_pool is not None:
        if old_pool is None or new_pool is None or set(old_pool) != set(new_pool):
            return False
    return ({board_id for board_id, rank in before["ranks"].items() if rank is not None}
            == {board_id for board_id, rank in after["ranks"].items() if rank is not None})


def build_sector_momentum(dates: Sequence[date], sessions: Mapping[date, MomentumSession],
                          board_id: str, *, top_n: int = TOP_RANK) -> MomentumResult:
    """按上榜阈值统计真实开市日，最后一日用调用方已固定的归档修订。"""
    days = dates[-MOMENTUM_LOOKBACK:]
    history: list[MomentumPoint] = []
    for day in days:
        rank = _rank_for(sessions.get(day), board_id)
        status: MomentumStatus = "unavailable" if rank is None else "ranked" if rank <= top_n else "outside"
        history.append({"trade_date": day.isoformat(), "rank": rank, "status": status})

    streak = 0
    for point in reversed(history):
        if point["status"] != "ranked":
            lower_bound = point["status"] == "unavailable"
            break
        streak += 1
    else:
        lower_bound = bool(history)

    rank_change = None
    if len(history) >= 2:
        old_rank, new_rank = history[-2]["rank"], history[-1]["rank"]
        if old_rank is not None and new_rank is not None and _comparable(sessions[days[-2]], sessions[days[-1]]):
            rank_change = old_rank - new_rank

    return {
        "momentum": {
            "consecutive_days": streak, "streak_is_lower_bound": lower_bound,
            "appearances": sum(point["status"] == "ranked" for point in history),
            "observed_sessions": sum(point["status"] != "unavailable" for point in history),
            "lookback_sessions": len(history), "rank_change": rank_change,
            "since": history[-streak]["trade_date"] if streak else None,
            "rank_threshold": top_n,
        },
        "momentum_history": history,
    }
