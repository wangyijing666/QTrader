"""股票、宽基与板块技术查询使用的逐时点行情凭据。"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from threading import BoundedSemaphore
from time import perf_counter
from typing import Any

import numpy as np
import pandas as pd
from pymysql import MySQLError

from client.infra import execution_evidence
from client.services.db_pool import execute_query
from client.services.market_aggregate import INDEX_CODES
from client.services.market_indicator_source_eastmoney import BOARDS, read_publisher_bars, read_security_klines, read_stock_trends
from client.services.market_indicator_source_grid import (
    COLUMNS, aggregate_minutes, combined_bar, daily_grid, forming_end, minute_grid, numeric_bars,
)
from client.services.market_indicator_source_qmt import read_qmt_bars
from client.services.market_quote_time import BEIJING, quote_is_live, trading_segment
from client.services.market_read_budget import MarketReadError
from client.services.stock_indicators import raw_bars, tdx_day_path
from client.services.tdx_file_parser import is_a_share, parse_minute_file
from client.services.trading_calendar import VERIFIED_SOURCE, get_calendar

_SINA_SLOTS = BoundedSemaphore(3)
_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "60m": 60}
BarReader = Callable[[], tuple[pd.DataFrame, dict[str, Any]]]


class IndicatorSourceError(MarketReadError):
    """保留已实际检查的主备源和各自的失败原因。"""

    def __init__(self, attempts: list[dict[str, Any]]) -> None:
        reason = "，".join(f"{item['source']}（{item['reason']}）" for item in attempts)
        super().__init__("缺少符合标的、周期和时间要求的行情。" + reason,
                         attempted=any(item["attempted"] for item in attempts))
        self.attempts = attempts


def _choose_bars(sources: list[tuple[str, BarReader]], grid: pd.DatetimeIndex, *, preferred_bars: int,
                 zero_day_check: bool) -> tuple[pd.DataFrame, dict[str, Any]]:
    """主源满足请求就直接使用，缺线时比较整段候选行情。"""
    if grid.empty:
        return pd.DataFrame(index=grid, columns=COLUMNS, dtype=float), {"source": "交易日历", "source_attempts": []}
    preferred = min(preferred_bars, len(grid))
    attempts: list[dict[str, Any]] = []
    best: tuple[tuple[pd.Timestamp, int, int], pd.DataFrame, dict[str, Any], int] | None = None
    initial_close: pd.Series | None = None
    for name, read in sources:
        began = perf_counter()
        try:
            rows, metadata = read()
            frame = numeric_bars(rows, grid, zero_day_check=zero_day_check)
        except (MarketReadError, MySQLError, OSError, ValueError) as error:
            attempts.append({"source": name, "status": "unavailable", "reason": str(error),
                             "attempted": getattr(error, "attempted", True),
                             "seconds": round(perf_counter() - began, 3)})
            continue
        valid = frame.close.notna()
        gaps = np.flatnonzero(~valid.to_numpy())
        tail = len(frame) - 1 - int(gaps[-1]) if len(gaps) else len(frame)
        latest = frame.index[valid][-1] if valid.any() else pd.Timestamp.min
        selected = len(attempts)
        sufficient = tail >= preferred
        receipt = {"source": name, "status": "eligible" if sufficient else "insufficient",
                   "attempted": True, "valid_bars": int(valid.sum()), "latest_valid": latest.isoformat() if valid.any() else None,
                   "consecutive_to_cutoff": tail, "preferred_bars": preferred,
                   "reason": None if sufficient else "目标收线或计算窗口缺数",
                   "http_requests": metadata.get("http_requests", 0), "qmt_requests": metadata.get("qmt_requests", 0),
                   "seconds": round(perf_counter() - began, 3)}
        if initial_close is None:
            initial_close = frame.close
        else:
            delta = (initial_close - frame.close).dropna().abs()
            if not delta.empty:
                receipt.update(overlap_closes=len(delta), close_differences_over_cent=int(delta.gt(0.01000001).sum()),
                               max_close_difference=float(delta.max()))
        attempts.append(receipt)
        score = (latest, tail, int(valid.sum()))
        if best is None or score > best[0]:
            best = score, frame, metadata, selected
        if sufficient:
            best = score, frame, metadata, selected
            break
    if best is None:
        raise IndicatorSourceError(attempts)
    _, chosen, proof, used = best
    attempts[used]["status"] = "used" if chosen.close.notna().any() else "insufficient"
    evidence = {**proof, "source_attempts": attempts,
                "http_requests": sum(row.get("http_requests", 0) for row in attempts),
                "qmt_requests": sum(row.get("qmt_requests", 0) for row in attempts)}
    if used:
        evidence.update(fallback_from=attempts[0]["source"], fallback_reason=attempts[0]["reason"])
    return chosen, evidence


def _identity(target: dict[str, str]) -> tuple[str, str]:
    """以有市场后缀的股票或发布方目录代码限定取数范围。"""
    kind, code = target.get("type", ""), target.get("code", "")
    if kind == "stock" and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        num, market = code.lower().split(".")
        if is_a_share(num, market):
            return kind, code
    if kind == "index" and code in dict(INDEX_CODES):
        return kind, code
    if kind in {"industry", "concept"} and target.get("catalog") == "eastmoney_board" and re.fullmatch(r"BK[0-9]{4}", code):
        if code in BOARDS and BOARDS[code][0] != kind:
            raise ValueError("所选的行业或概念类型与发布方目录不符")
        return kind, code
    raise MarketReadError("verification_pending", attempted=False)


def _local(stamp: datetime) -> datetime:
    if stamp.tzinfo is None:
        raise ValueError("行情时点需要包含时区")
    return stamp.astimezone(BEIJING)


def _records(rows: list[dict[str, Any]], stamp: str, *, daily: bool = False) -> pd.DataFrame:
    """从 SQL 命名列保留真实空值和独立的来源时间。"""
    if not rows:
        return pd.DataFrame(columns=COLUMNS, index=pd.DatetimeIndex([]), dtype=float)
    frame = pd.DataFrame(rows).rename(columns={key + "_price": key for key in ("open", "high", "low", "close")})
    frame.index = pd.DatetimeIndex(frame.pop(stamp))
    if daily:
        frame.index += pd.Timedelta(hours=15)
    return frame


def _archived_concept(code: str, start: date, end: date, known: datetime) -> tuple[pd.DataFrame, dict[str, Any]]:
    """只读取 117 已发布的对应 BK 指数日线，用同日选中版本定位原始点位。"""
    key = '$."concept-' + code + '"'
    rows = execute_query(
        "SELECT a.revision,a.published_at,JSON_UNQUOTE(JSON_EXTRACT(a.evidence_json,%s)) code,"
        "JSON_EXTRACT(a.evidence_json,%s) closes,JSON_EXTRACT(a.evidence_json,%s) amounts "
        "FROM sector_rotation_daily_archive a JOIN (SELECT MAX(revision) revision "
        "FROM sector_rotation_daily_archive WHERE board_group='concept' AND trade_date BETWEEN %s AND %s "
        "AND published_at<=%s GROUP BY trade_date) h ON h.revision=a.revision ORDER BY a.published_at,a.revision",
        (key + ".board_code", key + '.windows."20".index_closes', key + ".turnover.day_amounts",
         start, end, known.replace(tzinfo=None)))
    observed: dict[str, dict[str, Any]] = {}
    revisions, published = [], []
    for row in rows:
        if row["code"] != code or not row["closes"]:
            continue
        closes = json.loads(row["closes"])
        amounts = json.loads(row["amounts"] or "{}")
        for day, close in closes.items():
            if str(start) <= day <= str(end):
                observed[day] = {"date": day, "close": close, "amount": amounts.get(day)}
        revisions.append(int(row["revision"]))
        published.append(row["published_at"].replace(tzinfo=BEIJING).isoformat())
    if not observed:
        raise MarketReadError("指定范围缺少已发布的该概念指数日收盘归档")
    frame = _records([observed[day] for day in sorted(observed)], "date", daily=True)
    return frame, {"source": "MySQL", "upstream": "东方财富概念指数", "ref": "sector_rotation_daily_archive",
                   "revisions": revisions, "latest_published_at": max(published), "volume_unit": None, "basis": "raw"}


def _daily(kind: str, code: str, start: date, end: date, basis: str, local_only: bool,
           known_at: datetime | None, observed: datetime, count: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    if kind in {"industry", "concept"}:
        if kind == "concept" and (local_only or known_at or code not in BOARDS):
            return _archived_concept(code, start, end, known_at or observed)
        if BOARDS.get(code, ("", ""))[0] != kind:
            raise MarketReadError("verification_pending", attempted=False)
        if local_only or known_at:
            raise MarketReadError("缺少指定时点可见的本地行业指数日线", attempted=False)
        return read_publisher_bars(kind, code, "1d", start, end, count)
    if kind == "index":
        visibility = " AND available_at<=%s" if known_at is not None else ""
        args = (code, start, end, known_at.replace(tzinfo=None)) if known_at is not None else (code, start, end)
        rows = execute_query(
            "SELECT trade_date,open_price,high_price,low_price,close_price,amount,available_at "
            "FROM review_index_daily WHERE index_code=%s AND trade_date BETWEEN %s AND %s AND data_source='tdx'"
            + visibility + " ORDER BY trade_date", args)
        if not rows and known_at:
            raise MarketReadError("当时缺少已入库的宽基指数日线")
        frame = _records(rows, "trade_date", daily=True)
        frame["volume"] = np.nan
        versions = [row["available_at"] for row in rows if row.get("available_at")]
        return frame, {"source": "MySQL", "upstream": "通达信宽基指数", "ref": f"review_index_daily/{code}",
                       "latest_available_at": max(versions).replace(tzinfo=BEIJING).isoformat() if versions else None,
                       "volume_unit": None, "field_notes": {"volume": "指数归档量单位待核实"}, "basis": "raw"}
    path = tdx_day_path(code)
    bars: Mapping[str, Sequence[float | int | None]]
    if basis == "forward_adjusted":
        from client.services.stock_indicator_history import local_history
        ref, bars, facts = local_history(code, start, end, known_at or observed, path,
                                         historical_cutoff=known_at is not None)
        anchor = facts.get("adjustment_date")
        if not anchor or (known_at and date.fromisoformat(anchor) > known_at.date()):
            raise MarketReadError("缺少同一且可见的前复权基准日")
        dates = facts["daily_evidence"]
        evidence = {"source": "MySQL", "upstream": "通达信前复权历史", "ref": ref, "adjustment_date": anchor,
                    "adjustment_evidence": sorted({receipt for row in dates.values() for receipt in row["close_receipts"]})}
    else:
        before = path.stat()
        version = datetime.fromtimestamp(before.st_mtime, BEIJING)
        if known_at and version > known_at:
            raise MarketReadError("当前原始日线文件在要求的时点后更新，缺少当时可见版本")
        ref, bars = raw_bars(code, start, end)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise MarketReadError("通达信日线读取期间发生更新")
        evidence = {"source": "通达信本地原始文件", "upstream": "通达信", "ref": ref,
                    "data_version": version.isoformat()}
    frame = pd.DataFrame.from_dict(bars, columns=COLUMNS, orient="index")
    frame.index = pd.DatetimeIndex(frame.index) + pd.Timedelta(hours=15)
    return frame.sort_index(), {**evidence, "volume_unit": "股", "basis": basis}


def _sina_bars(code: str, step: int) -> pd.DataFrame:
    """使用有界的独立进程，超时可真正终止 AkShare 的阻塞网络调用。"""
    num, market = code.lower().split(".")
    if not _SINA_SLOTS.acquire(timeout=2):
        raise MarketReadError("source_busy", attempted=False)
    try:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "client.services.market_indicator_source_sina", market + num, str(step)],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, encoding="utf-8", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise MarketReadError("新浪分钟行情暂未取得")
        payload = json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise MarketReadError("source_timeout") from exc
    finally:
        _SINA_SLOTS.release()
    frame = pd.DataFrame(payload["rows"], columns=payload["columns"])
    frame.attrs.update(http_requests=payload["http_requests"], upstream_seconds=payload["upstream_seconds"],
                       akshare_calls=1)
    return frame


def _published_minutes(code: str, step: int, start: date, end: datetime) -> tuple[pd.DataFrame, dict[str, Any]]:
    data = _sina_bars(code, step)
    if data.empty or not {"day", "open", "high", "low", "close", "volume", "amount"} <= set(data.columns):
        raise MarketReadError("新浪分钟线缺少时标、价格或量额列")
    frame = data.set_index("day")
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.index, errors="raise"))
    if frame.index.tz is not None:
        frame.index = frame.index.tz_convert(BEIJING).tz_localize(None)
    frame = frame.loc[(frame.index >= pd.Timestamp(start)) & (frame.index <= end.replace(tzinfo=None))]
    meta = {"source": "AkShare", "upstream": "新浪财经", "volume_unit": "股", "basis": "raw",
            "ref": f"stock_zh_a_minute/{code}/{step}m", "rows_received": len(data), **data.attrs}
    if code in {"399001.SZ", "399006.SZ"}:
        # 两个指数的新浪成分量额与同日 QMT 和宽基归档统计范围不一致。
        frame = frame.assign(volume=np.nan, amount=np.nan)
        meta.update(volume_unit=None, field_notes=dict.fromkeys(("volume", "amount"), "新浪与宽基归档的量额统计范围不同"))
    return frame, meta


def _file_minutes(path: Path, start: date, end: datetime, known_at: datetime | None) -> pd.DataFrame:
    """固定同一原始文件版本，读取截止以前的细周期，保留每根成交股数。"""
    before = path.stat()
    if known_at and datetime.fromtimestamp(before.st_mtime, BEIJING) > known_at:
        return _records([], "date")
    # 通用解析器按时间去重后排序；指标查询须先在原始的32字节记录上检查时标。
    headers = np.fromfile(path, dtype=[("day", "<u2"), ("minute", "<u2"), ("remaining", "V28")])
    low = (start.year - 2004) * 2048 + start.month * 100 + start.day
    high = (end.year - 2004) * 2048 + end.month * 100 + end.day
    selected = headers[(headers["day"] >= low) & (headers["day"] <= high)]
    keys = selected["day"].astype(np.int64) * 1440 + selected["minute"]
    if (np.diff(keys) <= 0).any():
        raise MarketReadError("本地分钟文件的收线时间重复或未递增")
    bars = parse_minute_file(path, path.parent.parent.name)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise MarketReadError("通达信分钟文件读取期间发生更新")
    stop = end.replace(tzinfo=None)
    frame = _records([{"date": bar.bar_time, "open": bar.open_price, "high": bar.high_price, "low": bar.low_price,
                       "close": bar.close_price, "volume": bar.volume_shares, "amount": bar.amount}
                      for bar in bars if start <= bar.trade_date and bar.bar_time <= stop], "date")
    frame.attrs["data_version"] = datetime.fromtimestamp(before.st_mtime, BEIJING).isoformat()
    return frame


def _local_minutes(code: str, days: tuple[date, ...], start: date, end: datetime, step: int,
                   known_at: datetime | None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """比较同一原始口径的本地归档，整段只选覆盖截止时点最好的一个来源。"""
    prefix, market = code.lower().split(".")
    base_dir = tdx_day_path(code).parent.parent
    options = (1,) if step == 1 else (5, 1)
    result: tuple[tuple[pd.Timestamp, int], pd.DataFrame, int, str, str | None] | None = None
    failures: list[dict[str, str]] = []
    for base in options:
        prefix_dir = "minline" if base == 1 else "fzline"
        path = base_dir / prefix_dir / f"{market}{prefix}.lc{base}"
        candidates: list[tuple[str, Callable[[], pd.DataFrame]]] = []
        if path.is_file():
            candidates.append((str(path), lambda: _file_minutes(path, start, end, known_at)))
        if known_at is None:
            def archived() -> pd.DataFrame:
                rows = execute_query(
                    "SELECT trade_time,open_price,high_price,low_price,close_price,volume,amount FROM trade_stock_minute "
                    "WHERE stock_code=%s AND data_source='tdx' AND period=%s AND trade_time BETWEEN %s AND %s "
                    "ORDER BY trade_time", (code, f"{base}m", start, end.replace(tzinfo=None)))
                return _records(rows, "trade_time")

            candidates.append((f"trade_stock_minute/tdx/{code}/{base}m", archived))
        raw_grid = minute_grid(days, base)
        raw_grid = raw_grid[raw_grid <= end.replace(tzinfo=None)]
        target_grid = minute_grid(days, step)
        target_grid = target_grid[target_grid <= end.replace(tzinfo=None)]
        for ref, read in candidates:
            try:
                frame = read()
                if frame.empty:
                    continue
                aligned = numeric_bars(frame, raw_grid, zero_day_check=True)
            except (OSError, MySQLError, MarketReadError, ValueError) as error:
                failures.append({"ref": ref, "reason": str(error)})
                continue
            final = aggregate_minutes(aligned, target_grid, base, step)
            valid = final.close.dropna()
            if valid.empty:
                continue
            rating = (valid.index[-1], len(valid))
            if result is None or rating > result[0]:
                result = (rating, final, base, ref, frame.attrs.get("data_version"))
            if len(valid) == len(target_grid):
                break
        if result is not None and result[0][1] == len(target_grid):
            break
    if result is None:
        detail = "，".join(item["reason"] for item in failures)
        raise MarketReadError("缺少可核实的本地原始分钟归档或当时可见版本" + (f"。{detail}" if detail else ""))
    _, final, base, ref, version = result
    stock = is_a_share(prefix, market)
    if not stock:
        final["volume"] = np.nan
    return final, {"source": "通达信本地归档", "upstream": "通达信", "ref": ref, "base_period": f"{base}m",
                   "data_version": version, "volume_unit": "股" if stock else None, "basis": "raw",
                   "archive_failures": failures}


def _minutes(kind: str, code: str, days: tuple[date, ...], start: date, end: datetime, step: int,
             local_only: bool, known_at: datetime | None, *, preferred_bars: int = 1,
             required: pd.DatetimeIndex | None = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    full_grid = minute_grid(days, step)
    grid = full_grid[full_grid <= end.replace(tzinfo=None)]
    if kind in {"industry", "concept"}:
        if BOARDS.get(code, ("", ""))[0] != kind or step not in _MINUTES.values():
            raise MarketReadError("verification_pending", attempted=False)
        if local_only or known_at:
            raise MarketReadError("缺少可核实时间版本的本地板块指数分钟归档", attempted=False)
        data, meta = read_publisher_bars(kind, code, f"{step}m", start, end.date(), len(full_grid))
        return data.reindex(grid), meta
    if local_only or known_at:
        data, meta = _local_minutes(code, days, start, end, step, known_at)
        return data.reindex(grid if required is None else required), meta
    wanted = grid if required is None else required
    readers: list[tuple[str, BarReader]] = []
    if not code.endswith(".BJ"):
        readers.append(("AkShare 新浪", lambda: _published_minutes(code, step, start, end)))
    readers.append(("严格 QMT", lambda: read_qmt_bars(kind, code, f"{step}m", len(grid) + 2)))
    if step == 1 and kind == "stock" and not code.endswith(".BJ"):
        readers.append(("东方财富分时", lambda: read_stock_trends(code, start, end)))
    readers.append(("通达信本地归档", lambda: _local_minutes(code, days, start, end, step, None)))
    if step == 15 and not code.endswith(".BJ"):
        readers.append(("东方财富原始 15 分钟线",
                        lambda: read_security_klines(kind, code, "15m", start, end.date(), len(grid) + 1)))
    return _choose_bars(readers, wanted, preferred_bars=preferred_bars, zero_day_check=True)


def _week_frame(daily: pd.DataFrame, all_days: tuple[date, ...], end: datetime,
                include_partial: bool) -> tuple[pd.DataFrame, pd.Timestamp | None]:
    """每周锚定本周最后一个真实交易日，周中只在显式请求时返回临时值。"""
    records: dict[pd.Timestamp, dict[str, float]] = {}
    forming = None
    for _, group in daily.groupby(daily.index.to_period("W-FRI")):
        first_day = group.index[0].date()
        monday = first_day - timedelta(days=first_day.weekday())
        friday = monday + timedelta(days=4)
        required = all_days[bisect_left(all_days, monday):bisect_right(all_days, friday)]
        if not required or friday > all_days[-1]:
            continue
        week_end = pd.Timestamp(datetime.combine(required[-1], time(15)))
        partial = week_end > end.replace(tzinfo=None)
        if partial and not include_partial:
            continue
        if partial:
            forming = week_end
        records[week_end] = combined_bar(group)
    frame = pd.DataFrame.from_dict(records, orient="index", columns=COLUMNS, dtype=float)
    frame.index = pd.DatetimeIndex(frame.index)
    return frame, forming


def _publisher_weeks(kind: str, code: str, days: tuple[date, ...], calendar: tuple[date, ...], end: datetime,
                     include_partial: bool) -> tuple[pd.DataFrame, dict[str, Any], pd.Timestamp | None, dict[str, Any] | None]:
    """用可信日历锚定原生周线，仅额外读取当前未结束周的已收日线。"""
    week_ends: dict[date, pd.Timestamp] = {}
    for day in days:
        monday = day - timedelta(days=day.weekday())
        if monday not in week_ends:
            friday = monday + timedelta(days=4)
            if friday <= calendar[-1]:
                last = calendar[bisect_right(calendar, friday) - 1]
                week_ends[monday] = pd.Timestamp(datetime.combine(last, time(15)))
    limit = end.replace(tzinfo=None)
    closed = pd.DatetimeIndex([stamp for stamp in week_ends.values() if stamp <= limit])
    frame = pd.DataFrame(index=closed, columns=COLUMNS, dtype=float)
    meta: dict[str, Any] = {"source": "东方财富", "upstream": "东方财富", "ref": f"90.{code}/1w", "volume_unit": None}
    if not closed.empty:
        raw, meta = read_publisher_bars(kind, code, "1w", days[0], closed[-1].date(), len(closed))
        by_week = closed.to_series().groupby(closed.to_period("W-FRI")).first()
        aligned = by_week.reindex(raw.index.to_period("W-FRI"))
        valid = aligned.notna().to_numpy() & (raw.index >= aligned.to_numpy())
        raw = raw.loc[valid].copy()
        raw.index = pd.DatetimeIndex(aligned.to_numpy()[valid])
        frame = numeric_bars(raw, closed, zero_day_check=False)
    monday = end.date() - timedelta(days=end.weekday())
    forming = week_ends.get(monday)
    elapsed = tuple(d for d in days if d >= monday and (d < end.date() or end.time() > time(9, 30)))
    if not include_partial or forming is None or forming <= limit or not elapsed:
        return frame, meta, None, None
    try:
        if elapsed[-1] == end.date() and end.time() < time(15):
            raise MarketReadError("缺少可证明当前未收日线完整量价的板块分钟输入", attempted=False)
        raw, details = read_publisher_bars(kind, code, "1d", elapsed[0], elapsed[-1], len(elapsed))
        daily = numeric_bars(raw, daily_grid(elapsed), zero_day_check=False)
        current = combined_bar(daily)
        if not isfinite(current["close"]):
            raise MarketReadError("组成当前板块交易周的已收日线有缺口")
        frame.loc[forming] = current
        partial = {**details, "latest_closed_child": daily.index[-1].tz_localize(BEIJING).isoformat()}
    except MarketReadError as error:
        frame.loc[forming] = np.nan
        partial = {"reason": error.reason}
    return frame, meta, forming, partial


def _partial_values(kind: str, code: str, end: datetime, local_only: bool, known_at: datetime | None,
                    required: pd.DatetimeIndex) -> tuple[dict[str, float], dict[str, Any]]:
    """只用截至观测时刻完整的分钟区间重建临时根；该区间缺失不影响先前收线。"""
    empty = dict.fromkeys(COLUMNS, float("nan"))
    if required.empty:
        return empty, {"reason": "该区间尚无已收的一分钟线"}
    try:
        frame, meta = _minutes(kind, code, (end.date(),), end.date(), end, 1, local_only, known_at,
                               preferred_bars=len(required), required=required)
    except IndicatorSourceError as error:
        return empty, {"reason": error.reason, "source_attempts": error.attempts}
    except (OSError, ValueError, MySQLError, MarketReadError) as error:
        return empty, {"reason": str(error)}
    values = combined_bar(frame.reindex(required))
    if not isfinite(values["close"]):
        return values, {**meta, "reason": "组成当前临时根的一分钟线有缺口"}
    proof = {**meta, "latest_closed_child": required[-1].tz_localize(BEIJING).isoformat(),
             "first_closed_child": required[0].tz_localize(BEIJING).isoformat(), "closed_children": len(required)}
    if execution_evidence.current_run() is not None:
        series = json.loads(frame.to_json(orient="split", date_format="iso", double_precision=15))
        proof["payload_id"] = execution_evidence.record("market_indicator.forming_input", {
            "code": code, "source": proof, "series": series}, label="market_indicator_forming_minutes")
    return values, proof


def read_bars(target: dict[str, str], period: str, start: date, end: datetime, *, price_basis: str,
              local_only: bool, known_at: datetime | None, include_partial: bool,
              preferred_bars: int = 1) -> tuple[pd.DataFrame, dict[str, Any]]:
    """按证券、周期及可见性读取唯一原始序列，返回北京时间网格与可复算证据。"""
    kind, code = _identity(target)
    if price_basis not in {"raw", "forward_adjusted"} or (price_basis != "raw" and kind != "stock"):
        raise MarketReadError("verification_pending", attempted=False)
    if period not in {*_MINUTES, "1d", "1w"}:
        raise MarketReadError("verification_pending", attempted=False)
    if kind in {"industry", "concept"} and period == "1w" and BOARDS.get(code, ("", ""))[0] != kind:
        raise MarketReadError("verification_pending", attempted=False)
    t0 = perf_counter()
    observed = datetime.now(BEIJING)
    end = min(_local(end), observed)
    if known_at is not None:
        known_at = _local(known_at)
        end = min(end, known_at)
    if period == "1w":
        start -= timedelta(days=start.weekday())
    calendar = get_calendar().verified_days()
    if (calendar.source != VERIFIED_SOURCE or not calendar.days or start > end.date()
            or not calendar.days[0] <= start <= end.date() <= calendar.days[-1]):
        raise MarketReadError("可信交易日历未覆盖行情起止日")
    days = calendar.days[bisect_left(calendar.days, start):bisect_right(calendar.days, end.date())]
    forming = None
    partial_source = None
    bar_observation = None
    try:
        if period in _MINUTES:
            if price_basis != "raw":
                raise MarketReadError("verification_pending", attempted=False)
            step = _MINUTES[period]
            frame, meta = _minutes(kind, code, days, start, end, step, local_only, known_at,
                                   preferred_bars=preferred_bars)
            forming = forming_end(end, step) if include_partial and end.date() in days else None
            if forming is not None:
                first = forming - pd.Timedelta(minutes=step)
                closed_at = pd.Timestamp(end.replace(tzinfo=None)).floor("min")
                children = pd.date_range(first + pd.Timedelta(minutes=1), closed_at, freq="min")
                values, partial_source = _partial_values(kind, code, end, local_only, known_at, children)
                frame.loc[forming] = values
        elif period == "1w" and kind in {"industry", "concept"} and not local_only and known_at is None:
            frame, meta, forming, partial_source = _publisher_weeks(kind, code, days, calendar.days, end, include_partial)
        else:
            grid = daily_grid(days)
            closed_grid = grid[grid <= end.replace(tzinfo=None)]

            def primary_daily() -> tuple[pd.DataFrame, dict[str, Any]]:
                return _daily(kind, code, start, end.date(), price_basis, local_only, known_at, observed, len(days))

            if not local_only and known_at is None and price_basis == "raw" and kind in {"stock", "index"}:
                readers = [("通达信日线归档", primary_daily),
                           ("严格 QMT", lambda: read_qmt_bars(kind, code, "1d", len(days) + 2))]
                if not code.endswith(".BJ"):
                    readers.append(("东方财富原始日线",
                                    lambda: read_security_klines(kind, code, "1d", start, end.date(), len(days))))
                frame, meta = _choose_bars(readers, closed_grid, preferred_bars=preferred_bars,
                                           zero_day_check=kind == "stock")
            elif kind == "concept" and not local_only and known_at is None and code in BOARDS:
                frame, meta = _choose_bars([("东方财富指数日线", primary_daily),
                                           ("本地同代码概念归档", lambda: _archived_concept(code, start, end.date(), observed))],
                                          closed_grid, preferred_bars=preferred_bars, zero_day_check=False)
            else:
                data, meta = primary_daily()
                frame = numeric_bars(data, closed_grid, zero_day_check=kind == "stock")
            if include_partial and end.date() in days and time(9, 30) < end.time() < time(15):
                forming = pd.Timestamp(datetime.combine(end.date(), time(15)))
                if price_basis == "raw" and kind in {"stock", "index"}:
                    children = minute_grid((end.date(),), 1)
                    required = children[children <= end.replace(tzinfo=None)]
                    values, partial_source = _partial_values(kind, code, end, local_only, known_at, required)
                    frame.loc[forming] = values
                else:
                    frame.loc[forming] = np.nan
            if period == "1w":
                confirmed = frame.close.dropna()
                if not confirmed.empty:
                    bar_observation = confirmed.index[-1].tz_localize(BEIJING).isoformat()
                frame, forming = _week_frame(frame, calendar.days, end, include_partial)
    except (OSError, MySQLError) as exc:
        raise MarketReadError("行情数据源读取失败") from exc
    valid = frame.close.dropna()
    sha = hashlib.sha256(pd.util.hash_pandas_object(frame, index=True).values.tobytes()).hexdigest()
    if partial_source:
        bar_observation = partial_source.get("latest_closed_child")
    elif forming is None and len(valid):
        bar_observation = valid.index[-1].tz_localize(BEIJING).isoformat()
    evidence = {**meta, "period": period, "basis": price_basis, "code": code, "captured_at": datetime.now(BEIJING).isoformat(),
                "http_requests": meta.get("http_requests", 0) + (partial_source or {}).get("http_requests", 0),
                "qmt_requests": meta.get("qmt_requests", 0) + (partial_source or {}).get("qmt_requests", 0),
                "elapsed_seconds": round(perf_counter() - t0, 3),
                "requested_at": end.isoformat(), "observed_at": bar_observation,
                "input_sha256": sha, "expected_bars": len(frame), "valid_bars": len(valid),
                "first_valid": valid.index[0].isoformat() if len(valid) else None,
                "last_valid": valid.index[-1].isoformat() if len(valid) else None,
                "forming_at": forming.isoformat() if forming is not None else None}
    if partial_source:
        evidence["forming_source"] = partial_source
    return frame, evidence


def _number(value: Any, *, positive: bool = False) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if isfinite(parsed) and (parsed > 0 if positive else parsed >= 0) else None


def read_snapshot(target: dict[str, str], end: datetime, *, local_only: bool,
                  known_at: datetime | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """读取截至请求时点的原始 QMT 快照，历史可见性同时约束行情及留存时间。"""
    from client.services.qmt_shared_client import QmtSharedClient
    from client.services.qmt_utils import _tick_datetime

    kind, code = _identity(target)
    if kind not in {"stock", "index"}:
        raise MarketReadError("verification_pending", attempted=False)
    t0 = perf_counter()
    observed = datetime.now(BEIJING)
    end = min(_local(end), observed)
    if known_at is not None:
        known_at = _local(known_at)
        end = min(known_at, end)
    calendar = get_calendar().verified_days()
    cal = calendar.days
    if calendar.source != VERIFIED_SOURCE or not cal or not cal[0] <= end.date() <= cal[-1]:
        raise MarketReadError("可信日历未覆盖行情快照")
    edge = bisect_left(cal, end.date()) if end.time() < time(9, 30) else bisect_right(cal, end.date())
    if not edge:
        raise MarketReadError("缺少目标交易日")
    day = cal[edge - 1]
    archive = local_only or known_at is not None or end.date() != observed.date()
    live_session = day == end.date() and trading_segment(end) is not None
    try:
        if archive:
            rows = execute_query(
                "SELECT as_of,captured_at,quote_json FROM stock_daily_quote_snapshot WHERE stock_code=%s "
                "AND trade_date=%s AND as_of<=%s AND captured_at<=%s", (code, day, end.replace(tzinfo=None),
                                                                      (known_at or observed).replace(tzinfo=None)))
            if not rows:
                raise MarketReadError("缺少所问时点的留存快照")
            item = rows[0]
            tick = json.loads(item["quote_json"])
            if tick.get("code") != code:
                raise MarketReadError("快照证券标识不一致")
            stamp = item["as_of"].replace(tzinfo=BEIJING)
            price, prev = tick.get("last_price"), tick.get("reference_close_observed")
            volume, amount = tick.get("observed_volume_shares"), tick.get("observed_amount")
            if kind == "index":
                volume = tick.get("observed_volume_hands")
            ref = f"stock_daily_quote_snapshot/{code}/{day}"
            version = item["captured_at"].replace(tzinfo=BEIJING).isoformat()
        else:
            payload = QmtSharedClient().query("get_full_tick", [[code]], timeout=4.0, strict=True)
            tick = (payload or {}).get(code) or {}
            stamp = _tick_datetime(tick)
            price, prev = tick.get("lastPrice"), tick.get("lastClose")
            amount = tick.get("amount")
            hands = _number(tick.get("volume"))
            shares = _number(tick.get("pvolume"))
            volume = hands if kind == "index" else None
            if kind == "stock" and shares is not None and hands is not None and abs(shares - hands * 100) < 100:
                volume = shares
            ref, version = f"get_full_tick/{code}", observed.isoformat()
        if not stamp or stamp.date() != day or stamp > end or _number(price, positive=True) is None:
            raise MarketReadError("快照交易日、行情时间或价格不符")
        if live_session and not quote_is_live(stamp, end):
            raise MarketReadError("指定交易时段的快照已过期")
        if day < end.date() or end.time() >= time(15):
            if stamp.time() < time(15):
                raise MarketReadError("尚未取得所问交易日的收盘快照")
        elif time(11, 30) <= end.time() < time(13) and stamp.time() < time(11, 30):
            raise MarketReadError("尚未取得上午收盘快照")
    except (OSError, MySQLError, RuntimeError) as error:
        issue = error if isinstance(error, MarketReadError) else MarketReadError("行情快照读取失败")
        if archive or live_session:
            if issue is error:
                raise
            raise issue from error
        try:
            quote, proof = read_snapshot(target, end, local_only=True, known_at=None)
        except MarketReadError as backup:
            raise IndicatorSourceError([
                {"source": "QMT", "status": "unavailable", "reason": issue.reason, "attempted": issue.attempted},
                {"source": "MySQL 留存快照", "status": "unavailable", "reason": backup.reason, "attempted": backup.attempted},
            ]) from error
        return quote, {**proof, "fallback_from": "QMT", "fallback_reason": issue.reason}
    quote = {"as_of": stamp.isoformat(), "last_price": _number(price, positive=True),
             "prev_close": _number(prev, positive=True), "volume": _number(volume), "amount": _number(amount),
             **{field: _number(tick.get(field), positive=True) for field in ("open", "high", "low")}}
    return quote, {"source": "MySQL" if archive else "QMT", "upstream": "QMT", "ref": ref, "code": code,
                   "data_version": version, "captured_at": datetime.now(BEIJING).isoformat(), "as_of": quote["as_of"],
                   "qmt_requests": int(not archive), "http_requests": 0, "elapsed_seconds": round(perf_counter() - t0, 3),
                   "observed_at": stamp.isoformat(), "volume_unit": "股" if kind == "stock" else "手",
                   "basis": "raw", "snapshot_state": "live" if quote_is_live(stamp, end) else "session_close"}
