"""Spec 119 收盘因子的持仓风险与行业确认。读取真实账户和不可变归档。"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from functools import lru_cache
from statistics import median
from typing import Any

from client.services.close_factors import _head_info, _missing, _snapshot, _stocks
from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.db_pool import fetch_records
from client.services.factor_research import FACTOR_LOOKBACKS
from client.services.impact_storage import unpack
from client.services.report_analysis import PositionSnapshot, position_market_values, security_kind
from client.services.report_positions import load_position_snapshot
from client.services.sector_rotation import _VERSION
from client.services.sector_rotation_analysis import REASONS, WINDOWS

RISK_KEYS = ("low_natr_14d", "average_amount_20d")
RISK_PERCENTILE = 20
MOMENTUM = "momentum_63d"
MomentumEvidence = tuple[str | None, str | None, float | None, str | None]


def holding_exposure(positions: PositionSnapshot, stocks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """两类暴露独立按全部 A 股市值计算，缺证股票保留在分母中。"""
    status, values = position_market_values(positions)
    held = {normalize_stock_code(p.code) for p in positions.positions if p.quantity > 0}
    total = sum(values.values(), Decimal(0))
    result: dict[str, Any] = {
        "position_status": status, "read_at": positions.read_at.isoformat(), "source": positions.source,
        "held_count": sum(security_kind(code) == "a_share" for code in held),
        "excluded_count": sum(security_kind(code) == "other" for code in held),
        "total_value": float(total) if status in ("available", "empty", "no_a_share") else None,
        "cutoff": RISK_PERCENTILE, "risks": [],
    }
    if status != "available":
        return result
    for key in RISK_KEYS:
        covered, exposed = Decimal(0), Decimal(0)
        contributors, gaps = [], []
        for code, value in sorted(values.items(), key=lambda item: (-item[1], item[0])):
            row = stocks.get(code)
            rank = row["percentiles"].get(key) if row else None
            stock = {"code": code, "name": row["name"] if row else None, "market_value": float(value),
                     "industry": row["industry"] if row else None, "weight_pct": float(value * 100 / total)}
            if row is None or rank is None:
                gaps.append({**stock, "reason": _missing(key, FACTOR_LOOKBACKS[key], row) if row
                             else "缺少同日收盘因子证据"})
                continue
            covered += value
            if rank <= RISK_PERCENTILE:
                exposed += value
                contributors.append({**stock, "percentile": rank, "raw": row["values"][key],
                                     "peer_count": row["counts"][key]})
        result["risks"].append({"key": key, "covered_count": len(values) - len(gaps), "covered_value": float(covered),
                                "exposed_value": float(exposed) if covered else None,
                                "exposure_pct": float(exposed * 100 / total) if covered else None,
                                "contributors": contributors, "gaps": gaps})
    return result


def read_holding_risk(day_text: str = "", version: str = "") -> dict[str, Any]:
    """显式选日仅读取同日盘后账户归档，当前持仓则标记实际读取时间。"""
    scope = "archive" if day_text else "current"
    if day_text:
        day, head = _snapshot(day_text, version)
        positions = load_position_snapshot(date.fromisoformat(day))
    else:
        if version:
            raise ValueError("回读指定版本的持仓风险需要盘后归档日期")
        source = DataSourceManager().get_active()
        reader = getattr(source, "read_position_snapshot", None)
        if reader is None:
            raise ConnectionError("当前数据源没有完整的 QMT 实盘持仓")
        positions = reader()
        day, head = _snapshot("", "", as_of=positions.read_at)
    if positions is None:
        return {"status": "missing", "scope": scope, "trade_date": day, "reason": "该日没有完整的盘后持仓归档"}
    codes = sorted({normalize_stock_code(p.code) for p in positions.positions
                    if p.quantity > 0 and security_kind(p.code) == "a_share"})
    rows = _stocks(head["input_version"], codes) if head else {}
    return {**(_head_info(head) if head else {"input_version": None}), "trade_date": day, "scope": scope,
            "status": "ready", "factor_issue": None if head else "当日收盘因子尚未归档",
            **holding_exposure(positions, rows)}


def confirm_board(name: str, codes: list[str], entries: list[dict[str, Any]],
                  factors: dict[str, MomentumEvidence]) -> dict[str, Any]:
    """逐股保留两条证据，各指标使用自己的有效分母，零收益与零动量均有效。"""
    returns = {r["code"]: r for r in entries}
    members, valid_returns, momentums = [], [], []
    joint = 0
    for code in codes:
        entry = returns.get(code, {})
        ret = entry.get("return_pct")
        stock_name, industry, momentum, issue = factors.get(code, (None, None, None, "缺少当日收盘因子证据"))
        if industry != name and industry is not None:
            momentum, issue = None, "收盘因子与行业榜的成分归属不同"
        if not industry and momentum is not None:
            momentum, issue = None, "缺少同日行业归属"
        if ret is not None:
            valid_returns.append(ret)
        if momentum is not None:
            momentums.append(momentum)
        joint += int(ret is not None and momentum is not None)
        members.append({"code": code, "name": stock_name, "return_pct": ret, "momentum_63d": momentum,
                        "return_reason": None if ret is not None else REASONS.get(entry.get("reason_code"), "该窗口缺少逐股收益"),
                        "momentum_reason": issue})
    positive = sum(value > 0 for value in momentums)
    return {"mapped_count": len(codes), "return_count": len(valid_returns), "momentum_count": len(momentums),
            "joint_count": joint, "positive_count": positive,
            "median_return_pct": median(valid_returns) if valid_returns else None,
            "positive_pct": 100 * positive / len(momentums) if momentums else None, "members": members}


@lru_cache(maxsize=3)
def _momentums(version: str) -> dict[str, MomentumEvidence]:
    """每个冻结版本批量读一次动量证据，仅缓存行业确认所需字段。"""
    _, rows = fetch_records("SELECT stock_code,evidence FROM impact_factor_close_stock WHERE input_version=%s", (version,))
    factors = {}
    for code, blob in rows:
        row = unpack(blob)
        value = row["values"].get(MOMENTUM)
        reason = _missing(MOMENTUM, FACTOR_LOOKBACKS[MOMENTUM], row) if value is None else None
        factors[code] = (row["name"], row["industry"], value, reason)
    return factors


@lru_cache(maxsize=8)
def _industry_window(day: str, rule: str, revision: int, window: int, version: str) -> dict[str, dict[str, Any]]:
    """按两个不可变版本批量读取所选窗口。榜单只返回摘要，展开仅发送所选行业明细。"""
    path = f'.windows."{window}"'
    _, records = fetch_records(
        "SELECT b.k,JSON_UNQUOTE(JSON_EXTRACT(a.summary_json,CONCAT('$.boards.',JSON_QUOTE(b.k),'.name'))),"
        "JSON_EXTRACT(a.evidence_json,CONCAT('$.',JSON_QUOTE(b.k),'.mapped_members')),"
        "JSON_EXTRACT(a.evidence_json,CONCAT('$.',JSON_QUOTE(b.k),%s)),"
        "(SELECT JSON_ARRAYAGG(JSON_ARRAY(m.code,m.ret,m.reason)) FROM JSON_TABLE("
        "JSON_EXTRACT(a.evidence_json,CONCAT('$.',JSON_QUOTE(b.k),%s)), '$[*]' COLUMNS("
        "code VARCHAR(24) PATH '$.code',ret DOUBLE PATH '$.return_pct',reason VARCHAR(64) PATH '$.reason_code')) m) "
        "FROM sector_rotation_daily_archive a JOIN JSON_TABLE(JSON_KEYS(a.summary_json,'$.boards'),"
        "'$[*]' COLUMNS(k VARCHAR(128) PATH '$')) b ON TRUE WHERE a.revision=%s AND a.rule_version=%s "
        "AND a.trade_date=%s AND a.board_group='industry'", (path + ".dates", path + ".members", revision, rule, day))
    factors = _momentums(version)
    result = {}
    for board_id, name, mapped, dates, members in records:
        if dates is None:
            continue
        entries = [{"code": code, "return_pct": val, "reason_code": reason}
                   for code, val, reason in json.loads(members or "[]")]
        result[board_id] = {"name": name, "dates": json.loads(dates),
                            **confirm_board(name, json.loads(mapped), entries, factors)}
    return result


def read_industry_confirmation(day_text: str, industry_version: str, window: int, board_id: str = "",
                               version: str = "") -> dict[str, Any]:
    """只查询与所选行业榜精确匹配的收盘截面，允许按因子版本固定回读。"""
    match = _VERSION.fullmatch(industry_version)
    if not day_text or not match or window not in WINDOWS:
        raise ValueError("行业确认需要交易日、有效行业版本及 1／3／5／10／20 日窗口")
    day, head = _snapshot(day_text, version, industry_version=industry_version)
    scope = {"trade_date": day, "industry_version": industry_version, "window": window}
    if not head:
        return {**scope, "status": "missing", "reason": "该日尚无与此行业归档同版的收盘因子"}
    boards = _industry_window(day, match["rule"], int(match["revision"]), window, head["input_version"])
    if not boards or board_id and board_id not in boards:
        return {**scope, "status": "missing", "reason": "该行业归档缺少所选板块或收益窗口"}
    if board_id:
        rows = {board_id: boards[board_id]}
    else:
        rows = {k: {key: val for key, val in row.items() if key != "members"} for k, row in boards.items()}
    return {**scope, "status": "ready", "input_version": head["input_version"], "boards": rows}
