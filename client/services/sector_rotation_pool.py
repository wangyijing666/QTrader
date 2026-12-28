"""重点概念池按实际交易日生效，收益、资金与盘中采样共用同一份名单。"""
from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from pymysql.err import IntegrityError

from client.services.db_pool import execute_write
from client.services.market_concepts import ConceptSector
from client.services.report_dates import BEIJING
from client.services.sector_rotation import _archive_read
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays, get_calendar

DEFAULT_CONCEPT_POOL = (
    ConceptSector("BK0989", "储能概念"), ConceptSector("BK1128", "CPO概念"), ConceptSector("BK1166", "低空经济"),
    ConceptSector("BK0578", "稀土永磁"), ConceptSector("BK0884", "光刻机"), ConceptSector("BK1137", "存储芯片"),
    ConceptSector("BK1688", "大基金持股"), ConceptSector("BK1013", "华为欧拉"), ConceptSector("BK1787", "金属钴"),
    ConceptSector("BK1101", "先进封装"),
)
CREATE_POOL = """
CREATE TABLE IF NOT EXISTS sector_rotation_concept_pool (
    effective_date DATE PRIMARY KEY, revision INT UNSIGNED NOT NULL, boards_json JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


class PoolConflict(ValueError):
    """编辑期间目标交易日或名单已变化，需要重新读取。"""


def _pool_records(end: date) -> list[dict[str, Any]]:
    rows = _archive_read("SELECT effective_date,revision,boards_json FROM sector_rotation_concept_pool "
                         "WHERE effective_date<=%s ORDER BY effective_date", (end,))
    return [{**row, "boards": tuple(ConceptSector(**entry) for entry in json.loads(row["boards_json"]))} for row in rows]


def pools_for_days(days: tuple[date, ...]) -> dict[date, tuple[ConceptSector, ...]]:
    """一次读取多个目标日的名单，首次变更之前沿用原始十个概念。"""
    if not days:
        return {}
    records = _pool_records(max(days))
    dates = [row["effective_date"] for row in records]
    return {day: records[index - 1]["boards"] if (index := bisect_right(dates, day)) else DEFAULT_CONCEPT_POOL
            for day in days}


def pool_settings(today: date, calendar: VerifiedTradingDays) -> dict[str, Any]:
    """展示当前名单和下一实际交易日的编辑版本。"""
    days = calendar.days
    index = bisect_right(days, today)
    if calendar.source != VERIFIED_SOURCE or not index or index >= len(days):
        raise ValueError("可信交易日历未覆盖下一开市日")
    effective = days[index]
    records = _pool_records(effective)
    pending = records[-1] if records and records[-1]["effective_date"] == effective else None
    past = records[:-1] if pending else records
    current = past[-1]["boards"] if past else DEFAULT_CONCEPT_POOL
    return {"effective_date": str(effective), "revision": pending["revision"] if pending else 0,
            "current": [asdict(board) for board in current],
            "scheduled": [asdict(board) for board in (pending["boards"] if pending else current)]}


def save_pool(codes: list[str], effective_date: str, revision: int) -> dict[str, Any]:
    """校验新增概念的官方目录身份，按编辑时的版次原子保存次日名单。"""
    from client.services.sector_rotation_fund_source import board_directory

    if (not isinstance(codes, list) or not codes or any(not isinstance(code, str) or
            not re.fullmatch(r"BK[0-9]{4}", code) for code in codes) or len(set(codes)) != len(codes)
            or type(revision) is not int or revision < 0):
        raise ValueError("需要非空、不重复的东方财富概念代码和有效编辑版本")
    calendar = get_calendar().verified_days()
    state = pool_settings(datetime.now(BEIJING).date(), calendar)
    if effective_date != state["effective_date"] or revision != state["revision"]:
        raise PoolConflict("目标日期或名单已变化，请重新读取后保存")
    known = {row["code"]: row["name"] for row in (*state["current"], *state["scheduled"])}
    if any(code not in known for code in codes):
        known.update({row["code"]: row["name"] for row in board_directory("concept").values()})
    if any(code not in known for code in codes):
        raise ValueError("所选代码未列入东方财富概念板块目录")
    boards = [{"code": code, "name": known[code]} for code in sorted(codes)]
    if datetime.now(BEIJING).date() >= date.fromisoformat(effective_date):
        raise PoolConflict("已进入生效日，请重新读取")
    if boards == sorted(state["scheduled"], key=lambda board: board["code"]):
        return state
    payload = json.dumps(boards, ensure_ascii=False)
    execute_write(CREATE_POOL)
    if revision:
        changed = execute_write("UPDATE sector_rotation_concept_pool SET revision=revision+1,boards_json=%s "
                                "WHERE effective_date=%s AND revision=%s", (payload, effective_date, revision))
        if not changed:
            raise PoolConflict("其他编辑已保存，请重新读取")
    else:
        try:
            execute_write("INSERT INTO sector_rotation_concept_pool (effective_date,revision,boards_json) "
                          "VALUES (%s,1,%s)", (effective_date, payload))
        except IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
            raise PoolConflict("其他编辑已保存，请重新读取") from exc
    return {**state, "revision": revision + 1, "scheduled": boards}
