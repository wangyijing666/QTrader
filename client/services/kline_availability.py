"""记录日K连续缺数及低频复探状态，与实际入库覆盖分开。"""
from dataclasses import dataclass, replace
from datetime import date

from client.services.db_pool import get_connection, rows_as_dicts

MARK_AFTER = 3
NO_DATA = frozenset({"empty_response", "missing_code", "target_missing", "target_rejected"})

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS kline_availability (
    stock_code VARCHAR(20) NOT NULL PRIMARY KEY,
    miss_streak INT NOT NULL COMMENT '标记前连续缺数的交易日数',
    last_miss_date DATE NOT NULL COMMENT '最后确认缺数的目标交易日',
    last_probe_date DATE DEFAULT NULL COMMENT '标记后最后一次复探的目标交易日',
    reason VARCHAR(32) NOT NULL COMMENT '最近确认缺数的原因'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='日K缺数标记'
"""


@dataclass(frozen=True)
class Availability:
    """单只标的的连续缺数状态。"""

    miss_streak: int
    last_miss_date: date
    last_probe_date: date | None
    reason: str

    @property
    def marked(self) -> bool:
        return self.miss_streak >= MARK_AFTER

    def probe_due(self, target: date) -> bool:
        """标记当日不重复探测，之后每个目标交易日最多探测一次。"""
        return self.marked and max(self.last_miss_date, self.last_probe_date or date.min) < target


def load_availability() -> dict[str, Availability]:
    """读取跨任务、跨进程重启保留的缺数状态。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLE_SQL)
            cur.execute("SELECT stock_code, miss_streak, last_miss_date, last_probe_date, reason "
                        "FROM kline_availability")
            return {r["stock_code"]: Availability(r["miss_streak"], r["last_miss_date"],
                                                  r["last_probe_date"], r["reason"])
                    for r in rows_as_dicts(cur)}
    finally:
        conn.close()


def record_miss(prior: Availability | None, target: date, previous: date | None,
                reason: str, *, probed: bool) -> Availability | None:
    """同日不重复累计，已标记状态只由成功入库解除。"""
    if prior and prior.last_miss_date > target:
        return prior
    if reason not in NO_DATA:
        return replace(prior, last_probe_date=target) if prior and probed else prior
    if prior and prior.marked:
        return replace(prior, last_miss_date=target,
                       last_probe_date=target if probed else prior.last_probe_date, reason=reason)
    if prior and prior.last_miss_date == target:
        return replace(prior, reason=reason)
    streak = prior.miss_streak + 1 if prior and prior.last_miss_date == previous else 1
    return Availability(streak, target, None, reason)


def save_availability(updates: dict[str, Availability], recovered: set[str], target: date) -> None:
    """批量保存观察结果，只移除不晚于本轮目标日的已恢复记录。"""
    if not updates and not recovered:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if updates:
                cur.executemany(
                    "INSERT INTO kline_availability "
                    "(stock_code, miss_streak, last_miss_date, last_probe_date, reason) "
                    "VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                    "miss_streak=VALUES(miss_streak), last_miss_date=VALUES(last_miss_date), "
                    "last_probe_date=VALUES(last_probe_date), reason=VALUES(reason)",
                    [(code, state.miss_streak, state.last_miss_date, state.last_probe_date, state.reason)
                     for code, state in sorted(updates.items())])
            if recovered:
                marks = ",".join(["%s"] * len(recovered))
                cur.execute(f"DELETE FROM kline_availability WHERE stock_code IN ({marks}) "
                            "AND last_miss_date <= %s", (*sorted(recovered), target))
        conn.commit()
    finally:
        conn.close()
