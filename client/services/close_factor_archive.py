"""Spec 119 收盘因子归档。按交易日冻结行情、除权与行业，一次发布整个截面。"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import numpy as np

from client.services.db_pool import execute_query, fetch_records, get_conn, transaction
from client.services.factor_research import (
    EXTENDED_FORMULA_VERSION, FACTOR_CATALOG, FACTOR_LOOKBACKS, QFQ_VERSION, TALIB_VERSION, average_ranks,
)
from client.services.factor_research_inputs import ExtendedPriceHistory, StudyWindow, read_sources
from client.services.factor_selection import screen_factor_values
from client.services.impact_storage import digest, json_text, pack
from client.services.report_analysis import security_kind
from client.services.report_dates import BEIJING, closed_trade_window
from client.services.sector_rotation import _archive_read
from client.services.trading_calendar import get_calendar

if TYPE_CHECKING:
    from client.services.task_registry import TaskContext

KEYS = tuple(f.key for f in FACTOR_CATALOG)
FORMULA = "close_industry_percentile_v1"
RAW_ONLY = ("average_amount_20d", "amount_ratio_5_20d", "low_log_amount_20d", "low_volume_ratio_20_60d")
PRICE_DAYS = max(FACTOR_LOOKBACKS.values())
CATALOG = {f.key: {"name": f.name, "unit": f.unit, "formula": f.formula,
                   "window_days": FACTOR_LOOKBACKS[f.key], "position": i} for i, f in enumerate(FACTOR_CATALOG)}

CATALOG_SQL = """
CREATE TABLE IF NOT EXISTS impact_factor_close_catalog (
    formula_version VARCHAR(64) PRIMARY KEY,
    definitions JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

SNAPSHOT_SQL = """
CREATE TABLE IF NOT EXISTS impact_factor_close (
    input_version CHAR(64) PRIMARY KEY,
    trade_date DATE NOT NULL,
    published_at DATETIME(6) NOT NULL,
    selected_at DATETIME(6) NOT NULL,
    meta_json JSON NOT NULL,
    stock_count INT NULL,
    KEY impact_close_latest (trade_date,selected_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
STOCK_SQL = """
CREATE TABLE IF NOT EXISTS impact_factor_close_stock (
    input_version CHAR(64) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    evidence BLOB NOT NULL,
    frozen_input MEDIUMBLOB NOT NULL,
    PRIMARY KEY (input_version,stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


@lru_cache(maxsize=1)
def ensure_storage() -> None:
    """按公式版本冻结共享目录，同一版本的旧快照始终保留当时的定义。"""
    with transaction(get_conn()) as cur:
        cur.execute(CATALOG_SQL)
        cur.execute(SNAPSHOT_SQL)
        cur.execute(STOCK_SQL)
        cur.execute("INSERT INTO impact_factor_close_catalog (formula_version,definitions) VALUES (%s,%s) "
                    "ON DUPLICATE KEY UPDATE formula_version=VALUES(formula_version)", (FORMULA, json_text(CATALOG)))
        cur.execute("SELECT definitions FROM impact_factor_close_catalog WHERE formula_version=%s", (FORMULA,))
        if json.loads(cur.fetchone()[0]) != CATALOG:
            raise ValueError("收盘因子目录与已冻结的公式版本不一致")


def find_snapshot(day: date, version: str = "", *, industry_version: str = "") -> dict[str, Any] | None:
    """按交易日读取已发布快照，可同时限定因子和行业归档版本。"""
    ensure_storage()
    params: list[Any] = [day]
    suffix = ""
    if version:
        suffix += " AND input_version=%s"
        params.append(version)
    if industry_version:
        suffix += " AND JSON_UNQUOTE(JSON_EXTRACT(meta_json,'$.industry_version'))=%s"
        params.append(industry_version)
    rows = execute_query("SELECT meta_json,input_version,stock_count,published_at,c.definitions FROM impact_factor_close "
                         "JOIN impact_factor_close_catalog c ON c.formula_version=JSON_UNQUOTE(JSON_EXTRACT(meta_json,'$.formula_version')) "
                         "WHERE trade_date=%s AND stock_count IS NOT NULL" + suffix
                         + " ORDER BY selected_at DESC,input_version DESC LIMIT 1", tuple(params))
    if not rows:
        return None
    row = rows[0]
    return {**json.loads(row["meta_json"]), "definitions": json.loads(row["definitions"]), "input_version": row["input_version"],
            "stock_count": row["stock_count"], "published_at": row["published_at"].isoformat()}


def day_industries(day: date) -> tuple[str, dict[str, str]]:
    """只取该日实际冻结的轮动成分，在 MySQL 内投影成员以免传输全部复盘正文。"""
    rows = _archive_read(
        "SELECT revision,rule_version,observed_at FROM sector_rotation_daily_archive WHERE board_group='industry' "
        "AND trade_date=%s AND JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.coverage.mapping_date'))=%s "
        "AND JSON_UNQUOTE(JSON_EXTRACT(summary_json,'$.coverage.classification_mode'))='historical'", (day, str(day)))
    if not rows:
        raise LookupError(f"{day} 缺少当日行业成分归档，等待板块日终轮动发布")
    # 排序小型版本头，避免 MySQL 对归档大正文执行文件排序。
    head = max(rows, key=lambda row: (row["observed_at"], row["revision"]))
    revision = head["revision"]
    _, boards = fetch_records(
        "SELECT JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,CONCAT('$.boards.',JSON_QUOTE(b.k),'.name'))),"
        "JSON_EXTRACT(a.evidence_json,CONCAT('$.',JSON_QUOTE(b.k),'.mapped_members')) "
        "FROM sector_rotation_daily_archive a JOIN JSON_TABLE(JSON_KEYS(a.summary_json,'$.boards'),"
        "'$[*]' COLUMNS(k VARCHAR(128) PATH '$')) b ON TRUE WHERE a.revision=%s", (revision,))
    members: dict[str, str] = {}
    for name, encoded in boards:
        for code in json.loads(encoded):
            if security_kind(code) == "a_share":
                if code in members and members[code] != name:
                    raise ValueError(f"{code} 在同一日出现两个行业归属")
                members[code] = name
    if not members:
        raise ValueError(f"{day} 行业归档中没有可核验的 A 股成分")
    return f"{head['rule_version']}-r{revision}", members


def stock_input(code: str, days: tuple[str, ...], source: dict[str, Any], industry: str | None) -> dict[str, Any]:
    """截取截至收盘的连续实际成交窗口，冻结原始股数、金额及窗口内生效的除权项。"""
    bars = {}
    listed = source.get("listed_on") or ""
    for day in reversed(days):
        row = source.get("bars", {}).get(day)
        if day < listed or not row or not row[3] or row[3] <= 0 or not row[4] or row[4] <= 0:
            break
        bars[day] = row
    bars = dict(reversed(bars.items()))
    # 当日没有可用价格窗口时，除权信息不会参与任何公式。
    actions = source.get("actions") if bars else None
    if actions is not None:
        first = next(iter(bars), days[-1])
        actions = [a for a in actions if first < str(date(a["year"], a["month"], a["day"])) <= days[-1]]
    return {"code": code, "industry": industry, "bars": bars, "actions": actions,
            "bar_issue": source.get("file_error") or (None if bars else "当日缺少有效收盘价或正成交量")}


def rank_industries(rows: dict[str, dict[str, Any]]) -> None:
    """按因子各自有效同行截面取同值平均名次，并保留行业的完整分母。"""
    industries: dict[str, list[str]] = defaultdict(list)
    for code, row in rows.items():
        row["industry_size"] = 0
        if row["industry"]:
            industries[row["industry"]].append(code)
    for codes in industries.values():
        for code in codes:
            rows[code]["industry_size"] = len(codes)
        for key in KEYS:
            valid = {c: rows[c]["values"][key] for c in codes if key in rows[c]["values"]}
            n = len(valid)
            for code in codes:
                rows[code]["counts"][key] = n
            if n > 1:
                for code, rank in average_ranks(valid).items():
                    rows[code]["percentiles"][key] = 100 * (rank - 1) / (n - 1)


def calculate_section(inputs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """复用因子研究的复权和 17 项公式，较短窗口与无关字段缺证分别处理。"""
    rows = {}
    for code, source in inputs.items():
        days = tuple(sorted(source["bars"]))
        values = {}
        if days:
            if source["actions"] is None:
                matrix = np.asarray([source["bars"][day] for day in days], dtype=float)
                keys = RAW_ONLY
            else:
                matrix = ExtendedPriceHistory(source).at(days, date.fromisoformat(days[-1]))
                keys = KEYS
            _, high, low, close, shares, amount = matrix.T
            values = screen_factor_values(keys, close, high, low, shares, amount)
        rows[code] = {"name": source.get("name"), "industry": source["industry"], "values": values,
                      "bar_count": len(days), "bar_issue": source["bar_issue"], "qfq_known": source["actions"] is not None,
                      "percentiles": {}, "counts": {}}
    rank_industries(rows)
    return rows


def publish_day(day: date, days: tuple[date, ...], sources: dict[str, dict[str, Any]],
                industry_version: str, members: dict[str, str], names: dict[str, str],
                ctx: TaskContext | None = None) -> dict[str, Any]:
    """先按冻结输入定版，版本已存在时直接复用；头、逐股输入和证据同事务发布。"""
    date_names = tuple(map(str, days[-PRICE_DAYS:]))
    inputs = {code: {**stock_input(code, date_names, sources.get(code, {}), members.get(code)), "name": names.get(code)}
              for code in sorted(members.keys() | sources.keys()) if security_kind(code) == "a_share"
              and (code in members or day.isoformat() in sources[code]["bars"])}
    if not any(row["bars"] for row in inputs.values()):
        raise ValueError(f"{day} 尚无有效的通达信收盘行情")
    previous = find_snapshot(days[-2])
    meta = {"trade_date": str(day), "previous_date": str(days[-2]),
            "previous_version": previous["input_version"] if previous else None, "days": date_names,
            "industry_version": industry_version, "formula_version": FORMULA, "factor_formula": EXTENDED_FORMULA_VERSION,
            "qfq_version": QFQ_VERSION, "talib_version": TALIB_VERSION, "numpy_version": np.__version__}
    if previous and any(previous[key] != meta[key] for key in
                        ("formula_version", "factor_formula", "qfq_version", "talib_version", "numpy_version")):
        meta.update(previous_version=None, previous_issue="前一交易日的公式或计算环境版本不同")
    version = digest([meta, [(code, digest(row)) for code, row in inputs.items()]])
    if ctx and ctx.check_cancel():
        raise InterruptedError("收盘因子任务已停止")
    with transaction(get_conn()) as cur:
        cur.execute("INSERT INTO impact_factor_close (input_version,trade_date,published_at,selected_at,meta_json) "
                    "VALUES (%s,%s,NOW(6),NOW(6),%s) ON DUPLICATE KEY UPDATE selected_at=NOW(6)",
                    (version, day, json_text(meta)))
        cur.execute("SELECT stock_count FROM impact_factor_close WHERE input_version=%s FOR UPDATE", (version,))
        saved_count = cur.fetchone()[0]
        if saved_count is None:
            rows = calculate_section(inputs)
            if not any(row["values"] for row in rows.values()):
                raise ValueError(f"{day} 全市场尚无可核验的因子值")
            codes = list(rows)
            for start in range(0, len(codes), 160):
                if ctx and ctx.check_cancel():
                    raise InterruptedError("收盘因子任务已停止")
                chunk = codes[start:start + 160]
                cur.executemany("INSERT INTO impact_factor_close_stock (input_version,stock_code,evidence,frozen_input) "
                                "VALUES (%s,%s,%s,%s)",
                                [(version, code, pack(rows[code]), pack(inputs[code])) for code in chunk])
            cur.execute("UPDATE impact_factor_close SET stock_count=%s WHERE input_version=%s", (len(rows), version))
    return {"trade_date": str(day), "input_version": version, "stock_count": len(inputs), "reused": saved_count is not None}


def build_close_snapshot(ctx: TaskContext) -> dict[str, Any]:
    """收盘后后台取数；手动和定时任务共用日历、来源及幂等发布入口。"""
    now = datetime.now(BEIJING)
    calendar = get_calendar().verified_days()
    days = closed_trade_window(now.date(), PRICE_DAYS + 2, now=now, calendar=calendar)
    day = days[-1]
    ctx.set_import_target(str(day))
    ctx.log(f"核对截至 {day} 的三次收盘及当日行业成分")
    pending = {}
    prior_head = None
    for pos, signal in enumerate(days[-3:]):
        existing = find_snapshot(signal)
        if signal != day and existing and (pos == 0 or (
                days[-3] not in pending and existing["previous_version"] == (prior_head or {}).get("input_version"))):
            prior_head = existing
            continue
        try:
            pending[signal] = day_industries(signal)
        except LookupError as error:
            if signal == day:
                return {"postponed": True, "reason": str(error), "trade_date": str(day)}
            ctx.log(str(error))
        prior_head = existing
    window = StudyWindow(calendar.days, calendar.days.index(min(pending)), calendar.days.index(day),
                         day, day, calendar.source, KEYS)
    sources = read_sources(window, now)
    names = dict(fetch_records("SELECT stock_code,stock_name FROM trade_stock")[1])
    ctx.set_phase("saving_mysql")
    published = []
    for signal, (industry_version, members) in pending.items():
        if ctx.check_cancel():
            return {"cancelled": True, "published": published}
        through = days[:days.index(signal) + 1]
        try:
            published.append(publish_day(signal, through, sources, industry_version, members, names, ctx))
        except InterruptedError:
            return {"cancelled": True, "published": published}
    return {**published[-1], "published": published}
