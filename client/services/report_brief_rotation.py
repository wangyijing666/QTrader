"""晨报复用板块轮动工具的日终变化查询，按公开归档提炼盘前观察。"""
from datetime import date, datetime
import logging
from typing import Any

from pymysql.err import MySQLError  # type: ignore[import-untyped]

from client.services.sector_rotation_changes import query_sector_rotation_changes

logger = logging.getLogger(__name__)

GROUP_LABELS = {"industry": "行业", "concept": "重点概念"}
_WINDOW = 5
_LIMIT_PER_GROUP = 2
_STAGES = {
    "strengthening": ("接棒候选", "5 日超额由非正转正，单日跑赢沪深 300。", "盘中观察相对强势能否维持，日终核对资金是否跟上。"),
    "continuing": ("强势延续", "相邻两个 5 日窗口均跑赢沪深 300，单日继续相对领先。", "盘中观察强势是否扩散，日终核对净流向能否延续。"),
    "cooling": ("开始降温", "5 日超额转为非正，或连续收窄且单日跑输沪深 300。", "盘中观察相对弱势能否修复，日终核对净流向是否改善。"),
}


def _price_flow(return_pct: float | None, net_inflow_cny: float | None) -> str:
    """以同一窗口辨别价资方向，保留缺项和平盘。"""
    if net_inflow_cny is None:
        return "5 日主力净额待核验"
    if return_pct is None:
        return "5 日收益待核验"
    price = "上涨" if return_pct > 0 else "下跌" if return_pct < 0 else "持平"
    cash = "主力净流入" if net_inflow_cny > 0 else "主力净流出" if net_inflow_cny < 0 else "主力净额为零"
    relation = "，价资分歧" if return_pct * net_inflow_cny < 0 else ""
    return f"5 日{price}，{cash}{relation}"


def _duration(row: dict[str, Any]) -> str:
    """连续状态和同期上榜分别陈述，缺档时只报告可核验的下界。"""
    streak = row["state_streak"]
    stats = row["momentum"]
    notes = []
    if streak["days"]:
        lower = "至少 " if streak["lower_bound"] else ""
        notes.append(f"状态连续 {lower}{streak['days']} 日")
    if stats["consecutive_days"]:
        lower = "至少 " if stats["streak_is_lower_bound"] else ""
        notes.append(f"5 日收益排名连续 {lower}{stats['consecutive_days']} 日进前 {stats['rank_threshold']}")
    elif stats["observed_sessions"]:
        notes.append(f"近 {stats['lookback_sessions']} 日进前 {stats['rank_threshold']} 名 {stats['appearances']} 次"
                     f"（核验 {stats['observed_sessions']} 日）")
    return " · ".join(notes) if notes else "持续性待核验"


def read_brief_rotation(day: date, cutoff: datetime) -> dict[str, Any]:
    """固定读取指定交易日，以已有状态规则筛选板块并保留时间和版本。"""
    base: dict[str, Any] = {"trade_date": str(day), "window": _WINDOW, "known_at": cutoff.isoformat(),
                            "status": "unavailable", "reason": None, "groups": {}, "stages": []}
    try:
        changes = query_sector_rotation_changes(trade_date=str(day), group="all", window=_WINDOW, cutoff=cutoff)
    except MySQLError:
        logger.exception("晨报读取 %s 的板块轮动归档失败", day)
        return {**base, "reason": "板块轮动归档读取失败"}
    groups = changes["groups"]
    if any(item["trade_date"] != str(day) for item in groups.values()):
        raise ValueError("晨报轮动归档与上一交易日不一致")
    fields = ("status", "reason", "coverage", "version", "fund_version", "published_at", "fund_observed_at",
              "fund_source", "fund_scope")
    sources = {group: {key: item.get(key) for key in fields} for group, item in groups.items()}
    if changes["status"] == "unavailable":
        return {**base, "groups": sources, "reason": "该交易日缺少可核验的板块轮动归档"}

    stages = []
    for key, (label, basis, watch) in _STAGES.items():
        boards: list[dict[str, Any]] = []
        total = 0
        for group, scope in groups.items():
            total += scope["counts"][key]
            candidates = [row for row in scope["rows"] if key in row["signals"]]
            if key == "cooling":
                candidates.sort(key=lambda row: (row["return_1d_pct"] is None, row["return_1d_pct"] or 0, row["board_id"]))
            for row in candidates[:_LIMIT_PER_GROUP]:
                fund = row["fund_flow"]
                boards.append({
                    **{field: row[field] for field in ("board_id", "name", "return_1d_pct", "return_pct", "excess_1d_pp", "excess_pp",
                                                       "net_inflow_cny", "evidence_link", "state_streak", "momentum")},
                    "group": group,
                    "previous_state": row["previous_state"]["label"],
                    "net_inflow_1d_cny": next((point["net_inflow_cny"] for point in fund["daily"]
                                               if point["trade_date"] == str(day)), None),
                    "fund_observed_days": fund["observed_days"], "fund_positive_days": fund["positive_days"],
                    "breadth_pct": row["participation"]["breadth_pct"],
                    "price_flow": _price_flow(row["return_pct"], row["net_inflow_cny"]),
                    "duration": _duration(row),
                })
        stages.append({"key": key, "label": label, "basis": basis, "matched_count": total, "boards": boards, "watch": watch})
    return {**base, "groups": sources, "status": changes["status"], "stages": stages}
