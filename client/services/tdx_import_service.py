"""通达信本地文件导入服务（spec 103）。

模块边界：
  - 文件扫描/稳定性判定；
  - `.day` 日K增量导入；
  - `.lc1` 分钟线按需导入与读取；
  - 任务与 health 使用的 TDX 通道状态。

不在运行期注册为 DataSource，也不改变 `DataSourceManager.active`。
"""
from __future__ import annotations

import logging
import math
import struct
import subprocess
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import Any, BinaryIO, Callable, Iterator, Optional, TypeVar

from pymysql.err import MySQLError

from client.infra import execution_evidence as observe
from client.services.kline_collector import calc_turnover
from client.services.market_review import INDEX_CODES
from client.services.tdx_file_parser import (
    AdjustedDailySeries,
    DailyBar,
    MinuteBar,
    apply_qfq,
    is_a_share,
    market_of,
    parse_day_file,
    parse_minute_file,
    tdx_stock_code,
)
from client.services.trading_calendar import VerifiedTradingDays

logger = logging.getLogger(__name__)

_MARKETS = ("sh", "sz", "bj")
_DAY_SIZE = 32
_MINUTE_SIZE = 32
_DAILY_WRITE_BATCH = 10000
_FINAL_WRITE_BATCH = 500
_TDX_DOWNLOAD_AT = clock_time(15, 45)
_POST_CLOSE_PERIODS = (("1m", "minline", "lc1", 1), ("5m", "fzline", "lc5", 5))
_MINUTE_FILE_BUSY = {"文件刚更新，等待写盘稳定", "文件正在写入", "文件仍在使用"}
_FILE_PROGRESS_BATCH = 100
_DAILY_CHECK_LABEL = "tdx_daily_file_coverage"
_File = TypeVar("_File")
FileProgressCallback = Callable[[int, int], None]


@dataclass(frozen=True)
class PostCloseMinuteGaps:
    """指定交易日的库内缺失时点和其他来源占用的时点。"""

    missing: dict[str, dict[str, set[datetime]]]
    conflicts: dict[str, dict[str, set[datetime]]]


def _valid_daily_values(o: float, h: float, low: float, c: float,
                        amount: float, volume: int) -> bool:
    """判断记录是否有合理的价格区间及实际成交。"""
    return (0 < low <= min(o, c) <= max(o, c) <= h
            and volume > 0 and math.isfinite(amount) and amount > 0)


@dataclass(frozen=True)
class TdxImportConfig:
    """`data_source.tdx` 的运行配置。"""

    enabled: bool = True
    online: bool = True
    tdx_path: str = ""
    min_daily_date: date = date(2023, 1, 1)
    minute_retention_days: int = 30
    minute_scope: str = "tracked"
    post_close_minute: bool = False
    post_close_minute_download: bool = False
    stable_seconds: int = 30
    fetch_xdxr_online: bool = True
    use_local_hq_cache: bool = True


def load_tdx_config() -> TdxImportConfig:
    """从统一配置入口读取 TDX 配置。"""
    from client.services.app_config import section

    raw = section("data_source").get("tdx") or {}
    enabled = bool(raw.get("enabled", bool(raw)))
    tdx_path = str(raw.get("tdx_path") or "").strip()
    if enabled and not tdx_path:
        raise ValueError("启用通达信导入前，请在 client/settings.yaml 中配置 data_source.tdx.tdx_path")
    opts = raw.get("import") or {}
    min_date_raw = str(opts.get("min_daily_date") or "20230101")
    try:
        min_daily_date = datetime.strptime(min_date_raw, "%Y%m%d").date()
    except ValueError:
        min_daily_date = date(2023, 1, 1)
    scope = str(opts.get("minute_scope") or "tracked")
    if scope not in ("tracked", "explicit"):
        scope = "tracked"
    return TdxImportConfig(
        enabled=enabled,
        online=bool(raw.get("online", True)),
        tdx_path=tdx_path,
        min_daily_date=min_daily_date,
        minute_retention_days=max(1, int(opts.get("minute_retention_days", 30))),
        minute_scope=scope,
        post_close_minute=bool(opts.get("post_close_minute", False)),
        post_close_minute_download=bool(opts.get("post_close_minute_download", False)),
        stable_seconds=max(0, int(opts.get("stable_seconds", 30))),
        fetch_xdxr_online=bool(opts.get("fetch_xdxr_online", True)),
        use_local_hq_cache=bool(opts.get("use_local_hq_cache", True)),
    )


def is_tdx_running(tdx_path: str) -> bool:
    """确认配置目录下的通达信客户端正在运行。"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
         "$ErrorActionPreference = 'Stop'; "
         "Get-CimInstance Win32_Process -Filter \"Name='TdxW.exe'\" | "
         "ForEach-Object { $_.ExecutablePath }"],
        capture_output=True, encoding="utf-8", check=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    expected = (Path(tdx_path) / "TdxW.exe").resolve()
    return any(Path(path).resolve() == expected for path in result.stdout.splitlines() if path.strip())


def _snapshot(files: list[Path], *, cancel: Event | None = None) -> dict[str, tuple[int, int]]:
    """文件签名：相对路径 -> (大小, mtime_ns)。"""
    out: dict[str, tuple[int, int]] = {}
    for path in files:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("已停止核验通达信日线文件")
        try:
            stat = path.stat()
            out[str(path)] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            continue
    return out


def _market_files(vipdoc: Path, kind: str, suffix: str) -> dict[str, list[Path]]:
    return {
        market: sorted((vipdoc / market / kind).glob(f"*{suffix}"))
        for market in _MARKETS
    }


def _decode_minute_date(raw: int) -> date:
    return date(raw // 2048 + 2004, (raw % 2048) // 100, (raw % 2048) % 100)


def _day_record(file: BinaryIO, size: int, last: bytes, day: int, *, history: bool) -> bytes | None:
    """用定长日期索引读取某天的原始日线记录。"""
    last_day = struct.unpack_from("<I", last)[0]
    if day == last_day:
        return last
    if not history or day > last_day:
        return None
    low, high = 0, size // _DAY_SIZE - 2
    while low <= high:
        middle = (low + high) // 2
        file.seek(middle * _DAY_SIZE)
        record = file.read(_DAY_SIZE)
        record_day = struct.unpack_from("<I", record)[0]
        if record_day == day:
            return record
        if record_day < day:
            low = middle + 1
        else:
            high = middle - 1
    return None


def _files_with_progress(files: list[_File], report: FileProgressCallback | None) -> Iterator[_File]:
    """每批上报真实处理数，调用方处理完当前文件后才累加。"""
    if report is None:
        yield from files
        return
    total = len(files)
    report(0, total)
    for processed, file in enumerate(files, 1):
        yield file
        if processed % _FILE_PROGRESS_BATCH == 0 or processed == total:
            report(processed, total)


def _report_interrupted_files(report: FileProgressCallback | None, processed: int, total: int) -> None:
    """停止时补报上一进度之后实际处理完的文件。"""
    if report is not None and processed % _FILE_PROGRESS_BATCH:
        report(processed, total)


def _scan_daily(vipdoc: Path, target_date: Optional[date] = None, *, reference_date: date | None = None,
                history: bool = False, following_dates: tuple[date, ...] = (), cancel: Event | None = None,
                file_progress_cb: FileProgressCallback | None = None) -> dict[str, Any]:
    """盘点日线文件，并核验目标日及参考日的真实 A 股成交。"""
    files_by_market = _market_files(vipdoc, "lday", ".day")
    files = [p for paths in files_by_market.values() for p in paths]
    parsed = damaged = empty = target_files = reference_files = total_bytes = 0
    target_day = int(target_date.strftime("%Y%m%d")) if target_date else None
    reference_day = int(reference_date.strftime("%Y%m%d")) if reference_date else None
    following_days = {day.isoformat(): int(day.strftime("%Y%m%d")) for day in following_dates}
    following_files = dict.fromkeys(following_days, 0)
    earliest_date: Optional[date] = None
    latest_date: Optional[date] = None
    date_counts: dict[str, int] = {}
    errors: list[str] = []
    for processed, path in enumerate(_files_with_progress(files, file_progress_cb)):
        if cancel is not None and cancel.is_set():
            _report_interrupted_files(file_progress_cb, processed, len(files))
            raise InterruptedError("已停止核验通达信日线文件")
        try:
            size = path.stat().st_size
            total_bytes += size
            if size == 0:
                empty += 1
                continue
            if size % _DAY_SIZE:
                damaged += 1
                errors.append(f"日线文件长度异常: {path}")
                continue
            parsed += 1
            with path.open("rb") as fh:
                fh.seek(-_DAY_SIZE, 2)
                raw = fh.read(_DAY_SIZE)
                if target_day is not None and is_a_share(path.stem[2:], path.parent.parent.name):
                    target = _day_record(fh, size, raw, target_day, history=history)
                    if target is not None and _valid_daily_values(*struct.unpack("<IIIIIfII", target)[1:7]):
                        target_files += 1
                    if reference_day is not None:
                        reference = _day_record(fh, size, raw, reference_day, history=True)
                        if reference is not None and _valid_daily_values(*struct.unpack("<IIIIIfII", reference)[1:7]):
                            reference_files += 1
                    for label, day_number in following_days.items():
                        record = _day_record(fh, size, raw, day_number, history=True)
                        if record is not None and _valid_daily_values(*struct.unpack("<IIIIIfII", record)[1:7]):
                            following_files[label] += 1
            raw_date = struct.unpack("<I", raw[:4])[0]
            bar_date = datetime.strptime(str(raw_date), "%Y%m%d").date()
            if earliest_date is None or bar_date < earliest_date:
                earliest_date = bar_date
            if latest_date is None or bar_date > latest_date:
                latest_date = bar_date
            date_counts[bar_date.isoformat()] = date_counts.get(bar_date.isoformat(), 0) + 1
        except (OSError, ValueError, struct.error) as exc:
            damaged += 1
            errors.append(f"日线文件无法解析: {path}: {exc}")
    return {
        "available": bool(files),
        "file_count": len(files),
        "total_bytes": total_bytes,
        "target_files": target_files,
        "reference_files": reference_files,
        "following_files": following_files,
        "parsed_files": parsed,
        "damaged_files": damaged,
        "empty_files": empty,
        "earliest_date": earliest_date.isoformat() if earliest_date else None,
        "latest_date": latest_date.isoformat() if latest_date else None,
        "latest_dates": dict(sorted(date_counts.items())[-10:]),
        "markets": {m: len(paths) for m, paths in files_by_market.items()},
        "errors": errors,
    }


def _scan_minute(vipdoc: Path) -> dict[str, Any]:
    files_by_market = _market_files(vipdoc, "minline", ".lc1")
    files = [p for paths in files_by_market.values() for p in paths]
    parsed = damaged = empty = 0
    earliest_dt: Optional[datetime] = None
    latest_dt: Optional[datetime] = None
    date_counts: dict[str, int] = {}
    errors: list[str] = []
    for path in files:
        try:
            size = path.stat().st_size
            if size == 0:
                empty += 1
                continue
            if size % _MINUTE_SIZE:
                damaged += 1
                errors.append(f"分钟文件长度异常: {path}")
                continue
            parsed += 1
            with path.open("rb") as fh:
                fh.seek(-_MINUTE_SIZE, 2)
                raw = fh.read(_MINUTE_SIZE)
            raw_date, minute_of_day = struct.unpack("<HH", raw[:4])
            if minute_of_day >= 24 * 60:
                raise ValueError(f"分钟值越界: {minute_of_day}")
            bar_date = _decode_minute_date(raw_date)
            hour, minute = divmod(minute_of_day, 60)
            bar_dt = datetime(bar_date.year, bar_date.month, bar_date.day, hour, minute)
            if earliest_dt is None or bar_dt < earliest_dt:
                earliest_dt = bar_dt
            if latest_dt is None or bar_dt > latest_dt:
                latest_dt = bar_dt
            date_counts[bar_date.isoformat()] = date_counts.get(bar_date.isoformat(), 0) + 1
        except (OSError, ValueError, struct.error) as exc:
            damaged += 1
            errors.append(f"分钟文件无法解析: {path}: {exc}")
    return {
        "available": bool(files),
        "file_count": len(files),
        "total_bytes": sum((p.stat().st_size for p in files if p.exists()), 0),
        "parsed_files": parsed,
        "damaged_files": damaged,
        "empty_files": empty,
        "earliest_date": earliest_dt.date().isoformat() if earliest_dt else None,
        "earliest_time": earliest_dt.strftime("%H:%M") if earliest_dt else None,
        "latest_date": latest_dt.date().isoformat() if latest_dt else None,
        "latest_time": latest_dt.strftime("%H:%M") if latest_dt else None,
        "latest_dates": dict(sorted(date_counts.items())[-10:]),
        "markets": {m: len(paths) for m, paths in files_by_market.items()},
        "errors": errors,
    }


def _aux_status(tdx_path: Path) -> dict[str, Any]:
    cache = tdx_path / "T0002" / "hq_cache"

    def _info(path: Path) -> dict[str, Any]:
        try:
            stat = path.stat()
            return {
                "available": True,
                "updated_at": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                "size": stat.st_size,
            }
        except OSError:
            return {"available": False, "updated_at": None, "size": 0}

    blocks = sorted(cache.glob("block_*.dat"))
    return {
        "base_dbf": _info(cache / "base.dbf"),
        "name_cache": _info(cache / "infoharbor_ex.code"),
        "block_files": len(blocks),
    }


DEFAULT_DAILY_SQL = """
INSERT INTO trade_stock_daily
(stock_code, trade_date, open_price, high_price, low_price, close_price,
 volume, amount, turnover_rate, data_source, available_at)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON DUPLICATE KEY UPDATE
open_price=VALUES(open_price), high_price=VALUES(high_price), low_price=VALUES(low_price),
close_price=VALUES(close_price), volume=VALUES(volume), amount=VALUES(amount),
turnover_rate=VALUES(turnover_rate), data_source=VALUES(data_source), available_at=VALUES(available_at)
"""
INDEX_DAILY_SQL = """
INSERT INTO review_index_daily (trade_date, index_code, index_name, open_price, high_price,
 low_price, close_price, volume, amount, data_source, available_at)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON DUPLICATE KEY UPDATE
available_at=IF(data_source='tdx' AND available_at IS NOT NULL AND open_price=VALUES(open_price)
    AND high_price=VALUES(high_price) AND low_price=VALUES(low_price) AND close_price=VALUES(close_price)
    AND volume=VALUES(volume) AND amount=VALUES(amount), available_at, VALUES(available_at)),
index_name=VALUES(index_name), open_price=VALUES(open_price), high_price=VALUES(high_price),
low_price=VALUES(low_price), close_price=VALUES(close_price), volume=VALUES(volume),
amount=VALUES(amount), data_source=VALUES(data_source)
"""

MINUTE_BARS_PER_DAY = 200
MAX_MINUTE_CODES = 500
DEFAULT_MINUTE_SQL = """
INSERT INTO trade_stock_minute
(stock_code, trade_date, trade_time, period, open_price, high_price,
 low_price, close_price, volume, amount, data_source)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON DUPLICATE KEY UPDATE
open_price=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), open_price, VALUES(open_price)),
high_price=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), high_price, VALUES(high_price)),
low_price=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), low_price, VALUES(low_price)),
close_price=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), close_price, VALUES(close_price)),
volume=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), volume, VALUES(volume)),
amount=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), amount, VALUES(amount)),
data_source=IF(data_source IS NULL OR data_source IN ('qmt_http','qmt_shared'), COALESCE(data_source,'qmt_shared'), VALUES(data_source))
"""


def _write_minute_rows(rows: list[tuple[Any, ...]]) -> int:
    return _write_tdx_rows(rows, DEFAULT_MINUTE_SQL, "trade_stock_minute")


def _write_tdx_rows(rows: list[tuple[Any, ...]], sql: str, table: str) -> int:
    """保存通达信批次与提交回执，业务计数仍采用已送入的记录数。"""
    if not rows:
        return 0
    from client.services.db_pool import get_connection
    count = len(rows)
    with observe.span("business_write", "tdx.mysql.batch", inputs={"table": table, "submitted_rows": count}) as batch:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            try:
                affected = cursor.executemany(sql, rows)
                try:
                    conn.commit()
                except Exception as error:
                    if batch is not None:
                        batch.note_effect(status="unknown", operation="tdx.mysql.batch", table=table, row_count=count)
                        batch.finish(status="failed", error_code=type(error).__name__,
                                     data={"effect_status": "unknown", "submitted_rows": count, "table": table})
                    raise
                if batch is not None and affected:
                    batch.note_effect(status="committed", operation="tdx.mysql.batch", table=table, row_count=count)
            finally:
                cursor.close()
        finally:
            conn.close()
        if batch is not None:
            batch.finish(data={"effect_status": "committed" if affected else "unchanged", "table": table,
                               "submitted_rows": count, "sql_affected_rows": affected})
    return count


def select_minute_bars(
    bars: list[MinuteBar], *, retention_days: int,
) -> list[MinuteBar]:
    """只保留最近 N 个完整交易日（单日至少 200 根）。"""
    by_day: dict[date, list[MinuteBar]] = {}
    for bar in bars:
        by_day.setdefault(bar.trade_date, []).append(bar)
    complete_days = sorted(
        day for day, day_bars in by_day.items()
        if len(day_bars) >= MINUTE_BARS_PER_DAY
    )[-retention_days:]
    keep = set(complete_days)
    return [bar for bar in bars if bar.trade_date in keep]


def build_minute_row(stock_code: str, bar: MinuteBar, *, period: str = "1m") -> tuple[Any, ...]:
    """组装 `trade_stock_minute` 写入行（volume 单位股）。"""
    return (
        stock_code,
        bar.trade_date,
        bar.bar_time,
        period,
        round(bar.open_price, 4),
        round(bar.high_price, 4),
        round(bar.low_price, 4),
        round(bar.close_price, 4),
        int(bar.volume_shares),
        round(bar.amount, 2),
        "tdx",
    )


def _session_minutes(step: int) -> set[int]:
    """按分钟线的结束时间生成两段交易时点。"""
    return set(range(570 + step, 691, step)) | set(range(780 + step, 901, step))


def select_post_close_minute_dates(start: date, end: date, calendar: VerifiedTradingDays,
                                   now: datetime) -> tuple[date, ...]:
    """从用户指定范围选出已过下载时点的可信交易日。"""
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")
    if end > now.date():
        raise ValueError("分钟线补齐范围含未来日期")
    if not calendar.days or start < calendar.days[0] or end > calendar.days[-1]:
        raise ValueError("可信交易日历未覆盖所选日期范围")
    days = tuple(day for day in calendar.days if start <= day <= end)
    if not days:
        raise ValueError("所选日期范围无交易日")
    if days[-1] == now.date() and now.time() < _TDX_DOWNLOAD_AT:
        raise ValueError("通达信当日分钟数据需等到 15:45 后下载")
    return days


def validate_post_close_minute_readiness(target: date, calendar: VerifiedTradingDays, now: datetime) -> None:
    """核对指定分钟补录日已开放下载，且通达信日线覆盖达标。"""
    from client.services.report_market_data import report_coverage

    select_post_close_minute_dates(target, target, calendar, now)
    if not report_coverage(target, calendar).ready:
        raise ValueError(f"{target} 的通达信日线覆盖未达标")


def format_minute_gap_times(times: set[datetime], period: str) -> str:
    """按分钟周期合并相邻缺口，保留午间休市断点。"""
    ranges: list[tuple[datetime, datetime]] = []
    step = timedelta(minutes=int(period[:-1]))
    for stamp in sorted(times):
        if ranges and stamp - ranges[-1][1] == step:
            ranges[-1] = (ranges[-1][0], stamp)
        else:
            ranges.append((stamp, stamp))
    return "、".join(f"{start:%H:%M}–{end:%H:%M}" if start != end else f"{start:%H:%M}"
                    for start, end in ranges)


def _read_closed_minute_file(path: Path, market: str, target: date, step: int,
                             stable_seconds: int) -> tuple[list[MinuteBar], str]:
    """读取文件快照，校验目标日的分钟覆盖和价格。"""
    try:
        before = path.stat()
        if time.time_ns() - before.st_mtime_ns < stable_seconds * 1_000_000_000:
            return [], "文件刚更新，等待写盘稳定"
        if not before.st_size or before.st_size % _MINUTE_SIZE:
            return [], "文件长度不完整"
        with path.open("rb") as stream:
            stream.seek(-_MINUTE_SIZE, 2)
            latest = _decode_minute_date(struct.unpack("<H", stream.read(2))[0])
        if latest < target:
            return [], f"文件最新交易日 {latest}"
        bars = parse_minute_file(path, market, unique_on=target)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            return [], "文件正在写入"
    except FileNotFoundError:
        return [], "文件未生成"
    except PermissionError:
        return [], "文件仍在使用"
    except (ValueError, struct.error) as exc:
        return [], str(exc)
    selected = [bar for bar in bars if bar.trade_date == target]
    observed = {bar.bar_time.hour * 60 + bar.bar_time.minute for bar in selected}
    expected = _session_minutes(step)
    if observed != expected:
        return [], f"目标日有效时点 {len(observed & expected)}/{len(expected)}"
    if not any(bar.volume_shares > 0 for bar in selected) or any(
        not (0 < bar.low_price <= min(bar.open_price, bar.close_price)
             <= max(bar.open_price, bar.close_price) <= bar.high_price and bar.amount >= 0)
        for bar in selected
    ):
        return [], "目标日价格或成交量异常"
    return selected, ""


def _zero_trade_day(path: Path, market: str, target: date) -> bool:
    """仅以原始日线明确的零成交记录说明标的没有成交。"""
    try:
        bars = parse_day_file(path, market)
    except (FileNotFoundError, PermissionError, ValueError):
        return False
    return any(bar.trade_date == target and bar.volume_hand == 0 and bar.amount == 0
               and bar.low_price == bar.open_price == bar.close_price == bar.high_price
               for bar in bars)


def _normalize_code(raw: str) -> str:
    value = str(raw).strip().upper()
    if value.endswith((".SH", ".SZ", ".BJ")):
        return value
    if value.lower().startswith(("sh", "sz", "bj")):
        market = value[:2].lower()
        return tdx_stock_code(value[2:], market)
    digits = value[-6:].zfill(6)
    return tdx_stock_code(digits, market_of(digits))


def _volume_hand(shares: float) -> int | float:
    value = float(shares) / 100.0
    return int(value) if value.is_integer() else round(value, 2)


def _minute_file(vipdoc: Path, code: str) -> Path:
    """按完整证券代码定位通达信分钟文件。"""
    digits, market = code.lower().rsplit(".", 1)
    return vipdoc / market / "minline" / f"{market}{digits}.lc1"


def _archive_market_unverified(code: str) -> bool:
    """旧归档可能按六位数字选错市场，须核对原文件。"""
    digits, market = code.lower().rsplit(".", 1)
    return market_of(digits) != market


def _minute_file_days(code: str) -> dict[date, list[MinuteBar]]:
    """从证券所属市场的原始文件读取各交易日分钟记录。"""
    config = load_tdx_config()
    if not config.enabled:
        return {}
    path = _minute_file(Path(config.tdx_path) / "vipdoc", code)
    try:
        bars = parse_minute_file(path, path.parent.parent.name)
    except FileNotFoundError:
        return {}
    days: dict[date, list[MinuteBar]] = {}
    for bar in bars:
        days.setdefault(bar.trade_date, []).append(bar)
    return days


def _minute_intraday(
    code: str, trade_date: str, bars: list[MinuteBar], pre_close: float | None,
) -> dict[str, Any]:
    """从同日、同市场的分钟记录构造分时响应。"""
    cumulative_shares = 0.0
    cumulative_amount = 0.0
    avg_prices: list[float | None] = [None] * len(bars)
    if code not in dict(INDEX_CODES):
        for index, bar in enumerate(bars):
            cumulative_shares += bar.volume_shares
            cumulative_amount += bar.amount
            avg_prices[index] = round(cumulative_amount / cumulative_shares, 3) if cumulative_shares > 0 else 0.0
    return {
        "code": code,
        "date": trade_date,
        "trade_date": trade_date,
        "source": "tdx_file",
        "as_of": trade_date,
        "stale": True,
        "pre_close": pre_close,
        "times": [bar.bar_time.strftime("%H%M") for bar in bars],
        "prices": [round(bar.close_price, 3) for bar in bars],
        "avg_prices": avg_prices,
        "volumes": [_volume_hand(bar.volume_shares) for bar in bars],
        "amounts": [round(bar.amount, 2) for bar in bars],
        "opens": [round(bar.open_price, 3) for bar in bars],
        "highs": [round(bar.high_price, 3) for bar in bars],
        "lows": [round(bar.low_price, 3) for bar in bars],
    }


def _minute_reference(code: str, day: date, *,
                      query: Callable[[str, tuple[Any, ...]], list[dict[str, Any]]] | None = None,
                      file_days: dict[date, list[MinuteBar]] | None = None) -> dict[str, Any]:
    """用同市场、同口径的前一交易日原始收盘核验分时基准，缺失时保留曲线。"""
    from client.services.trading_calendar import get_calendar

    def missing(reason: str) -> dict[str, Any]:
        return {"pre_close": None, "pre_close_date": None, "pre_close_reason": reason}

    try:
        dates = get_calendar().verified_days().through(day)
    except ValueError as error:
        return missing(str(error))
    if len(dates) < 2:
        return missing("交易日历未覆盖前一交易日")
    previous = dates[-2]
    stamp = datetime.combine(previous, clock_time(15))
    if file_days is not None:
        bars = file_days.get(previous, [])
        zero_minutes: int | None = len(_session_minutes(1).intersection(
            bar.bar_time.hour * 60 + bar.bar_time.minute for bar in bars if bar.volume_shares == bar.amount == 0
        ))
        max_volume = max((bar.volume_shares for bar in bars), default=None)
        raw_close = next((bar.close_price for bar in bars if bar.bar_time == stamp), None)
    else:
        try:
            rows = (query or _query_db)(
                "SELECT COUNT(CASE WHEN volume=0 AND amount=0 THEN 1 END) AS zero_minutes, "
                "MAX(volume) AS max_volume, MAX(CASE WHEN trade_time=%s THEN close_price END) AS raw_close "
                "FROM trade_stock_minute WHERE stock_code=%s AND trade_date=%s AND period='1m' "
                "AND data_source='tdx' AND DATE(trade_time)=trade_date AND SECOND(trade_time)=0 "
                "AND (TIME(trade_time) BETWEEN '09:31:00' AND '11:30:00' "
                "OR TIME(trade_time) BETWEEN '13:01:00' AND '15:00:00')",
                (stamp, code, previous),
            )
        except (MySQLError, TimeoutError, ConnectionError):
            return missing(f"前一交易日 {previous} 原始收盘价查询失败")
        record = rows[0] if rows else {}
        zero_minutes = record.get("zero_minutes")
        max_volume = record.get("max_volume")
        raw_close = record.get("raw_close")
    if zero_minutes == 240 and max_volume == 0:
        return missing(f"前一交易日 {previous} 分钟记录无成交")
    if raw_close is None or any(
        isinstance(v, bool) or not isinstance(v, (int, float, Decimal)) or not math.isfinite(v) or v <= 0
        for v in (raw_close, max_volume)
    ) or round(float(raw_close), 3) <= 0:
        return missing(f"缺少前一交易日 {previous} 可核验的原始收盘价")
    return {"pre_close": round(float(raw_close), 3), "pre_close_date": str(previous), "pre_close_reason": None}


def _intraday_file_day(
    code: str, days: dict[date, list[MinuteBar]], day: date, include_reference: bool,
) -> Optional[dict[str, Any]]:
    """取目标日原始分钟，从上一交易日收盘记录核对昨收。"""
    bars = days.get(day)
    if not bars:
        return None
    result = _minute_intraday(code, day.strftime("%Y%m%d"), bars, None)
    if include_reference:
        result.update(_minute_reference(code, day, file_days=days))
    return result


def read_tdx_intraday(
    code: str,
    date_str: str,
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
    include_reference: bool = True,
) -> Optional[dict[str, Any]]:
    """读取指定交易日分时，并核对证券所属市场。"""
    query = query_fn or _query_db
    normalized = _normalize_code(code)
    trade_date = str(date_str).replace("-", "").strip()
    if _archive_market_unverified(normalized):
        return _intraday_file_day(normalized, _minute_file_days(normalized), date.fromisoformat(trade_date),
                                  include_reference)
    rows = query(
        "SELECT trade_time, open_price, high_price, low_price, close_price, "
        "volume, amount FROM trade_stock_minute "
        "WHERE stock_code=%s AND period='1m' AND data_source='tdx' AND trade_date=%s ORDER BY trade_time",
        (normalized, trade_date),
    )
    if not rows:
        return None
    bars: list[MinuteBar] = []
    for row in rows:
        dt = row.get("trade_time")
        if not isinstance(dt, datetime) or dt.strftime("%Y%m%d") != trade_date:
            continue
        bars.append(MinuteBar(
            bar_time=dt, open_price=float(row.get("open_price") or 0), high_price=float(row.get("high_price") or 0),
            low_price=float(row.get("low_price") or 0), close_price=float(row.get("close_price") or 0),
            volume_shares=int(row.get("volume") or 0), amount=float(row.get("amount") or 0),
        ))
    if not bars:
        return None
    result = _minute_intraday(normalized, trade_date, bars, None)
    if include_reference:
        result.update(_minute_reference(normalized, date.fromisoformat(trade_date), query=query))
    return result


def read_tdx_5day_intraday(
    code: str,
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
) -> Optional[dict[str, Any]]:
    """从 TDX 分钟表读取最近 5 个完整交易日，并对齐到 240 分钟网格。"""
    query = query_fn or _query_db
    normalized = _normalize_code(code)
    sql = (
        "SELECT trade_date, COUNT(*) AS bar_count FROM trade_stock_minute "
        "WHERE stock_code=%s AND period='1m' AND data_source='tdx' "
        "GROUP BY trade_date HAVING COUNT(*) >= 200 "
        "ORDER BY trade_date DESC LIMIT 5"
    )
    file_days = _minute_file_days(normalized) if _archive_market_unverified(normalized) else None
    if file_days is not None:
        date_rows = [{"trade_date": stamp} for stamp in sorted(file_days, reverse=True)
                     if len(file_days[stamp]) >= MINUTE_BARS_PER_DAY][:5]
    else:
        date_rows = query(sql, (normalized,))
        if not date_rows:
            ensure_latest_tdx_intraday(normalized, query_fn=query_fn)
            date_rows = query(sql, (normalized,))
    if not date_rows:
        return None

    grid_times: list[str] = []
    for minute in range(1, 121):
        total = 9 * 60 + 30 + minute
        grid_times.append(f"{total // 60:02d}{total % 60:02d}")
    for minute in range(1, 121):
        total = 13 * 60 + minute
        grid_times.append(f"{total // 60:02d}{total % 60:02d}")

    weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    days: list[dict[str, Any]] = []
    latest_intraday: Optional[dict[str, Any]] = None
    for row in reversed(date_rows):
        raw_date = row.get("trade_date")
        if isinstance(raw_date, datetime):
            date_key = raw_date.strftime("%Y%m%d")
        elif isinstance(raw_date, date):
            date_key = raw_date.strftime("%Y%m%d")
        else:
            date_key = str(raw_date or "").replace("-", "")
        intraday = (_intraday_file_day(normalized, file_days, date.fromisoformat(date_key), False)
                    if file_days is not None else read_tdx_intraday(
                        normalized, date_key, query_fn=query, include_reference=False))
        if intraday is None:
            continue
        latest_intraday = intraday
        index_by_time = {
            value: index for index, value in enumerate(intraday["times"])
        }
        prices: list[float | None] = []
        averages: list[float | None] = []
        volumes: list[int | float | None] = []
        for value in grid_times:
            index = index_by_time.get(value)
            if index is None:
                prices.append(None)
                averages.append(None)
                volumes.append(None)
                continue
            prices.append(intraday["prices"][index])
            averages.append(intraday["avg_prices"][index])
            volumes.append(intraday["volumes"][index])
        trade_date = datetime.strptime(date_key, "%Y%m%d")
        days.append({
            "date": date_key[4:],
            "weekday": weekday_cn[trade_date.weekday()],
            "prices": prices,
            "avg_prices": averages,
            "volumes": volumes,
        })

    if not days or latest_intraday is None:
        return None
    from client.services.market_quote_time import minute_as_of
    last = minute_as_of(latest_intraday)
    return {
        "code": normalized,
        **_minute_reference(normalized, date.fromisoformat(latest_intraday["trade_date"]),
                            query=query, file_days=file_days),
        "days": days,
        "source": "tdx_file",
        "as_of": latest_intraday["as_of"],
        "last_minute_at": last.isoformat() if last else None,
        "stale": True,
    }


def ensure_latest_tdx_intraday(
    code: str,
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
) -> Optional[dict[str, Any]]:
    """读取最新 TDX 分时；库内缺该标的时从本地分钟文件按需导入一次。"""
    normalized = _normalize_code(code)
    data = read_latest_tdx_intraday(normalized, query_fn=query_fn)
    if data is not None or _archive_market_unverified(normalized):
        return data

    config = load_tdx_config()
    if not config.enabled:
        return None
    service = TdxImportService(config=config, query_fn=query_fn)
    result = service.import_minute(
        codes=[normalized],
        inventory={"minute": {"download_in_progress": False}},
    )
    if result.get("error"):
        logger.warning("[通达信] %s 按需导入失败: %s", normalized, result["error"])
    elif result.get("failed_codes"):
        logger.warning("[通达信] %s 分钟文件不可用，未找到可导入数据", normalized)
    return read_latest_tdx_intraday(normalized, query_fn=query_fn)


def read_latest_tdx_intraday(
    code: str,
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
) -> Optional[dict[str, Any]]:
    """读取该证券可核对的最近分时交易日。"""
    query = query_fn or _query_db
    normalized = _normalize_code(code)
    if _archive_market_unverified(normalized):
        file_days = _minute_file_days(normalized)
        return _intraday_file_day(normalized, file_days, max(file_days), True) if file_days else None
    rows = query(
        "SELECT MAX(trade_date) AS latest FROM trade_stock_minute "
        "WHERE stock_code=%s AND period='1m' AND data_source='tdx'",
        (normalized,),
    )
    latest = rows[0].get("latest") if rows else None
    if latest is None:
        return None
    value = latest.isoformat() if isinstance(latest, date) else str(latest)
    return read_tdx_intraday(normalized, value, query_fn=query_fn)


_HQ_HOSTS = [
    ("180.153.18.170", 7709),
    ("119.147.212.81", 7709),
    ("218.108.98.244", 7709),
    ("114.80.63.12", 7709),
    ("125.90.98.5", 7709),
]
_TDX_MARKET = {"sh": 1, "sz": 0, "bj": 2}
_last_inventory: Optional[dict[str, Any]] = None
_last_xdxr_success_at: Optional[str] = None


@dataclass(frozen=True)
class _DailyFileCheck:
    """进程内可复用的文件核验及已提交的原始正文标识。"""

    key: tuple[str, date, date | None, int, tuple[date, ...]]
    signature: dict[str, tuple[int, int]]
    result: dict[str, Any]
    verified_at: datetime
    source: tuple[str, str] | None


_last_daily_file_check: _DailyFileCheck | None = None


def _query_db(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    from client.services.db_pool import execute_query
    return execute_query(sql, params)


def _write_daily_rows(rows: list[tuple[Any, ...]], sql: str = DEFAULT_DAILY_SQL) -> int:
    from client.services.report_dates import BEIJING

    stamp = datetime.now(BEIJING).replace(tzinfo=None)
    table = "review_index_daily" if sql == INDEX_DAILY_SQL else "trade_stock_daily"
    return _write_tdx_rows([(*row, stamp) for row in rows], sql, table)


class _XdxrSession:
    """在一次导入内复用通达信除权连接。"""

    def __init__(self) -> None:
        self._hosts = iter(_HQ_HOSTS)
        self._api: Any = None
        self._error: Exception | None = None

    def close(self) -> None:
        if self._api is not None:
            api, self._api = self._api, None
            api.disconnect()

    def ipo_date(self, code6: str, market: str) -> date | None:
        """核验同一通达信证券资料中的上市日期。"""
        if self._api is None:
            return None
        value = self._api.get_finance_info(_TDX_MARKET[market], code6)
        if not isinstance(value, dict) or value.get("code") != code6 or value.get("market") != _TDX_MARKET[market]:
            return None
        raw = str(value.get("ipo_date", ""))
        if len(raw) != 8 or not raw.isdecimal():
            return None
        try:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
        except ValueError:
            return None

    def read(self, code6: str, market: str) -> list[dict[str, Any]]:
        from tdxpy.hq import TdxHq_API  # type: ignore[import-untyped]

        global _last_xdxr_success_at
        while True:
            try:
                if self._api is None:
                    host = next(self._hosts, None)
                    if host is None:
                        break
                    self._api = TdxHq_API(heartbeat=False, raise_exception=True)
                    if not self._api.connect(*host, time_out=5):
                        raise ConnectionError("通达信除权主站连接失败")
                rows = self._api.get_xdxr_info(_TDX_MARKET[market], code6)
                if not isinstance(rows, list):
                    raise ValueError("通达信除权响应不完整")
                _last_xdxr_success_at = datetime.now().isoformat(timespec="seconds")
                return rows
            except Exception as exc:
                self._error = exc
                self.close()
        raise ConnectionError(f"通达信除权读取失败 {code6}：{self._error}") from self._error


def _execute_db(sql: str, params: tuple[Any, ...] = ()) -> None:
    from client.services.db_pool import get_connection
    conn = get_connection()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(sql, params)
            conn.commit()
        finally:
            cursor.close()
    finally:
        conn.close()


def ensure_tdx_schema(
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
    execute_fn: Optional[Callable[[str, tuple[Any, ...]], None]] = None,
) -> None:
    """幂等补齐 TDX 导入所需列与索引（兼容已有 40 万行分钟数据）。"""
    query = query_fn or _query_db
    execute = execute_fn or _execute_db

    def column_exists(table: str, column: str) -> bool:
        rows = query(
            "SELECT 1 AS ok FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
            (table, column),
        )
        return bool(rows)

    def table_exists(table: str) -> bool:
        rows = query(
            "SELECT 1 AS ok FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
            (table,),
        )
        return bool(rows)

    def index_exists(table: str, index: str) -> bool:
        rows = query(
            "SELECT 1 AS ok FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s LIMIT 1",
            (table, index),
        )
        return bool(rows)

    if not column_exists("trade_stock_daily", "data_source"):
        execute(
            "ALTER TABLE trade_stock_daily ADD COLUMN data_source VARCHAR(20) "
            "NOT NULL DEFAULT 'qmt_shared' COMMENT '数据来源'",
            (),
        )
    if not column_exists("trade_stock_daily", "available_at"):
        execute("ALTER TABLE trade_stock_daily ADD COLUMN available_at DATETIME(6) NULL", ())

    from client.services.report_evidence import CREATE_EVIDENCE

    if not table_exists("report_price_evidence"):
        execute(CREATE_EVIDENCE, ())
    elif not column_exists("report_price_evidence", "data_source"):
        execute("ALTER TABLE report_price_evidence ADD COLUMN data_source VARCHAR(20) NOT NULL DEFAULT 'legacy'", ())
    for column, kind in (("bars_json", "JSON NULL"), ("adjustment_date", "DATE NULL")):
        if not column_exists("report_price_evidence", column):
            execute(f"ALTER TABLE report_price_evidence ADD COLUMN {column} {kind}", ())
    if table_exists("review_index_daily"):
        if not column_exists("review_index_daily", "data_source"):
            execute("ALTER TABLE review_index_daily ADD COLUMN data_source VARCHAR(20) NOT NULL DEFAULT 'legacy'", ())
        if not column_exists("review_index_daily", "available_at"):
            execute("ALTER TABLE review_index_daily ADD COLUMN available_at DATETIME(6) NULL", ())

    if not table_exists("trade_stock_minute"):
        execute(
            "CREATE TABLE IF NOT EXISTS trade_stock_minute ("
            "id BIGINT AUTO_INCREMENT PRIMARY KEY,"
            "stock_code VARCHAR(20) NOT NULL,"
            "trade_date DATE NOT NULL,"
            "trade_time DATETIME NOT NULL,"
            "period VARCHAR(10) NOT NULL DEFAULT '1m',"
            "open_price DECIMAL(12,4),high_price DECIMAL(12,4),"
            "low_price DECIMAL(12,4),close_price DECIMAL(12,4),"
            "volume BIGINT COMMENT '成交量(股)',"
            "amount DECIMAL(20,2) COMMENT '成交额(元)',"
            "data_source VARCHAR(20) NOT NULL DEFAULT 'tdx',"
            "created_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
            "UNIQUE KEY idx_minute_code_period_time (stock_code, period, trade_time),"
            "KEY idx_minute_code_date (stock_code, trade_date)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
            (),
        )
        return

    if not column_exists("trade_stock_minute", "period"):
        execute(
            "ALTER TABLE trade_stock_minute ADD COLUMN period VARCHAR(10) "
            "NOT NULL DEFAULT '1m' COMMENT '周期' AFTER trade_date",
            (),
        )
    if not column_exists("trade_stock_minute", "data_source"):
        execute(
            "ALTER TABLE trade_stock_minute ADD COLUMN data_source VARCHAR(20) "
            "NOT NULL DEFAULT 'qmt_shared' COMMENT '数据来源' AFTER amount",
            (),
        )
    def numeric_type(table: str, column: str) -> Optional[tuple[int, int]]:
        rows = query(
            "SELECT NUMERIC_PRECISION, NUMERIC_SCALE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
            (table, column),
        )
        if not rows:
            return None
        try:
            return int(rows[0]["NUMERIC_PRECISION"]), int(rows[0]["NUMERIC_SCALE"])
        except (KeyError, TypeError, ValueError):
            return None

    price_columns = ("open_price", "high_price", "low_price", "close_price")
    needs_precision_upgrade = any(
        (kind := numeric_type("trade_stock_minute", column)) is not None
        and (kind[0] < 12 or kind[1] < 4)
        for column in price_columns
    )
    if needs_precision_upgrade:
        execute(
            "ALTER TABLE trade_stock_minute "
            "MODIFY COLUMN open_price DECIMAL(12,4),"
            "MODIFY COLUMN high_price DECIMAL(12,4),"
            "MODIFY COLUMN low_price DECIMAL(12,4),"
            "MODIFY COLUMN close_price DECIMAL(12,4)",
            (),
        )

    if index_exists("trade_stock_minute", "idx_minute_code_time"):
        execute("ALTER TABLE trade_stock_minute DROP INDEX idx_minute_code_time", ())
    if not index_exists("trade_stock_minute", "idx_minute_code_period_time"):
        execute(
            "ALTER TABLE trade_stock_minute ADD UNIQUE KEY "
            "idx_minute_code_period_time (stock_code, period, trade_time)",
            (),
        )


def select_daily_bars(
    bars: list[DailyBar],
    *,
    start_date: date,
    end_date: Optional[date],
    max_date: Optional[date],
    existing_dates: set[date],
    backfill: bool,
) -> list[DailyBar]:
    """按增量/回补模式选择待写日K。"""
    lower = start_date
    if not backfill and max_date is not None:
        lower = max(lower, max_date)
        lower = date.fromordinal(lower.toordinal() + 1)
    return [
        bar for bar in bars
        if bar.trade_date >= lower
        and (end_date is None or bar.trade_date <= end_date)
        and bar.trade_date not in existing_dates
    ]


def build_daily_row(
    stock_code: str, bar: DailyBar, float_shares: Optional[int],
) -> tuple[Any, ...]:
    """组装 `trade_stock_daily` 写入行。"""
    turnover = calc_turnover(bar.volume_hand, float_shares)
    return (
        stock_code,
        bar.trade_date,
        *bar.stored_prices(),
        int(bar.volume_hand),
        round(bar.amount, 2),
        turnover,
        "tdx",
    )


def _optional_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    return date.fromisoformat(text)


def _report_import_days(end_date: date) -> tuple[date, ...]:
    """按可信交易日历确定复权窗口。"""
    from client.services.trading_calendar import get_calendar

    try:
        days = get_calendar().verified_days().days
    except ValueError as exc:
        logger.warning("[通达信] 报表交易日历不可用：%s", exc)
        return ()
    return tuple(day for day in days if day <= end_date)[-22:]


class TdxImportService:
    """TDX 文件导入编排服务。"""

    def __init__(
        self,
        config: Optional[TdxImportConfig] = None,
        *,
        query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
        write_daily_fn: Optional[Callable[[list[tuple[Any, ...]]], int]] = None,
        xdxr_fetcher: Optional[Callable[[str, str], list[dict[str, Any]]]] = None,
        write_minute_fn: Optional[Callable[[list[tuple[Any, ...]]], int]] = None,
        write_index_fn: Optional[Callable[[list[tuple[Any, ...]]], int]] = None,
        write_proofs_fn: Optional[Callable[[dict[str, AdjustedDailySeries], datetime], int]] = None,
    ) -> None:
        self.config = config or load_tdx_config()
        self._query = query_fn or _query_db
        self._write_daily = write_daily_fn or _write_daily_rows
        self._write_minute = write_minute_fn or _write_minute_rows
        self._write_index = write_index_fn or (lambda rows: _write_daily_rows(rows, INDEX_DAILY_SQL))
        self._write_proofs = write_proofs_fn
        self._xdxr = xdxr_fetcher
        self._float_cache: Optional[dict[str, int]] = None

    def _latest_dates(self) -> dict[str, date]:
        rows = self._query(
            "SELECT stock_code, MAX(trade_date) AS max_date "
            "FROM trade_stock_daily GROUP BY stock_code",
            (),
        )
        return {
            str(row["stock_code"]): row["max_date"]
            for row in rows
            if row.get("stock_code") and isinstance(row.get("max_date"), date)
        }

    def _existing_dates(self, code: str, start: date, end: date) -> set[date]:
        rows = self._query(
            "SELECT trade_date FROM trade_stock_daily "
            "WHERE stock_code=%s AND trade_date BETWEEN %s AND %s AND data_source='tdx'",
            (code, start, end),
        )
        return {row["trade_date"] for row in rows if isinstance(row.get("trade_date"), date)}

    def _stored_window(self, days: tuple[date, ...]) -> dict[tuple[str, date], tuple[Any, ...]]:
        """读取已入库的通达信窗口，用来跳过一致的行。"""
        if not days:
            return {}
        marks = ",".join(["%s"] * len(days))
        columns = ("open_price", "high_price", "low_price", "close_price", "volume", "amount")
        rows = self._query(
            f"SELECT stock_code,trade_date,{','.join(columns)} FROM trade_stock_daily "
            f"WHERE data_source='tdx' AND trade_date IN ({marks})", days,
        )
        return {(row["stock_code"], row["trade_date"]): tuple(
            float(row[key]) if row[key] is not None else None for key in columns
        ) for row in rows}

    def _load_float_volumes(self) -> dict[str, int]:
        if self._float_cache is not None:
            return self._float_cache
        self._float_cache = {}
        if not self.config.use_local_hq_cache:
            return self._float_cache
        path = Path(self.config.tdx_path) / "T0002" / "hq_cache" / "base.dbf"
        if not path.is_file():
            return self._float_cache
        try:
            data = path.read_bytes()
            nrec = struct.unpack_from("<I", data, 4)[0]
            hlen, rlen = struct.unpack_from("<HH", data, 8)
            fields: list[tuple[str, int, int]] = []
            offset, pointer = 1, 32
            while pointer < len(data) and data[pointer] != 0x0D:
                name = data[pointer:pointer + 11].split(b"\x00")[0].decode("ascii", "replace")
                length = data[pointer + 16]
                fields.append((name, offset, length))
                offset += length
                pointer += 32
            fmap = {name: (off, length) for name, off, length in fields}
            if "GPDM" not in fmap or "LTAG" not in fmap:
                return self._float_cache
            dm_off, dm_len = fmap["GPDM"]
            lt_off, lt_len = fmap["LTAG"]
            for index in range(nrec):
                record = data[hlen + index * rlen:hlen + (index + 1) * rlen]
                if len(record) < rlen or record[:1] == b"*":
                    continue
                code6 = record[dm_off:dm_off + dm_len].decode("gbk", "replace").strip()
                raw_ltag = record[lt_off:lt_off + lt_len].decode("gbk", "replace").strip()
                try:
                    value = float(raw_ltag)
                except ValueError:
                    continue
                if code6 and value > 0:
                    self._float_cache[code6] = int(round(value * 10000))
        except (OSError, struct.error, ValueError) as exc:
            logger.warning("[通达信] base.dbf 解析失败: %s", exc)
        return self._float_cache

    def _daily_files(self) -> list[tuple[str, str, Path]]:
        vipdoc = Path(self.config.tdx_path) / "vipdoc"
        out: list[tuple[str, str, Path]] = []
        for market in _MARKETS:
            for path in sorted((vipdoc / market / "lday").glob("*.day")):
                digits = path.stem[2:]
                code = tdx_stock_code(digits, market)
                out.append((code, market, path))
        return out

    def _tracked_codes(self) -> list[str]:
        from client.services.trade_plan import plan_now

        rows = self._query(
            "SELECT DISTINCT stock_code FROM trade_watchlist", ()
        )
        rows += self._query(
            "SELECT DISTINCT stock_code FROM trade_plan WHERE status='active' AND expires_at > %s",
            (plan_now(),),
        )
        codes = {
            _normalize_code(str(row.get("stock_code") or ""))
            for row in rows if row.get("stock_code")
        }
        return sorted(codes)

    def post_close_watchlist(self) -> list[str]:
        """读取首轮盘后试点的前三只 A 股自选。"""
        rows = self._query("SELECT stock_code FROM trade_watchlist ORDER BY stock_code", ())
        codes = {_normalize_code(str(row["stock_code"])) for row in rows if row.get("stock_code")}
        return sorted(code for code in codes
                      if is_a_share(code[:6], market_of(code[:6]))
                      and code == tdx_stock_code(code[:6], market_of(code[:6])))[:3]

    def post_close_minute_gaps(self, target: date, codes: list[str]) -> PostCloseMinuteGaps:
        """读取真实库内记录，以完整时间戳核对两个周期的有效通达信数据。"""
        if not codes:
            return PostCloseMinuteGaps({}, {})
        midnight = datetime.combine(target, clock_time())
        expected = {period: {midnight + timedelta(minutes=m) for m in _session_minutes(step)}
                    for period, _, _, step in _POST_CLOSE_PERIODS}
        missing = {code: {period: set(times) for period, times in expected.items()} for code in codes}
        conflicts: dict[str, dict[str, set[datetime]]] = {}
        marks = ",".join(["%s"] * len(codes))
        rows = self._query(
            "SELECT stock_code,period,trade_time,data_source,"
            "COALESCE(low_price > 0 AND low_price <= LEAST(open_price,close_price) "
            "AND GREATEST(open_price,close_price) <= high_price "
            "AND volume >= 0 AND amount >= 0, 0) AS usable "
            "FROM trade_stock_minute WHERE trade_date=%s AND period IN ('1m','5m') "
            f"AND stock_code IN ({marks})",
            (target, *codes),
        )
        for row in rows:
            code, period, stamp = row["stock_code"], row["period"], row["trade_time"]
            if stamp not in expected[period]:
                continue
            if row["data_source"] != "tdx":
                conflicts.setdefault(code, {}).setdefault(period, set()).add(stamp)
            elif row["usable"]:
                missing[code][period].discard(stamp)
        return PostCloseMinuteGaps(
            {code: {period: times for period, times in periods.items() if times}
             for code, periods in missing.items() if any(periods.values())},
            conflicts,
        )

    def import_post_close_minutes(self, target: date, codes: list[str],
                                  *, cancel: Event | None = None) -> dict[str, Any]:
        """只补写库内缺失时点，按标的验收原始文件与实际入库结果。"""
        vipdoc = Path(self.config.tdx_path) / "vipdoc"
        gaps = self.post_close_minute_gaps(target, codes)
        pending: dict[str, str] = {}
        download_periods: dict[str, tuple[str, ...]] = {}
        blocked: dict[str, str] = {}
        saved: list[str] = []
        already_complete: list[str] = []
        no_trades: list[str] = []
        written = {"1m": 0, "5m": 0}
        waiting_for_write = False
        for code in codes:
            if cancel is not None and cancel.is_set():
                break
            if code in gaps.conflicts:
                blocked[code] = "，".join(
                    f"{period} {format_minute_gap_times(times, period)} 已由其他来源占用"
                    for period, times in gaps.conflicts[code].items()
                )
                continue
            needed = gaps.missing.get(code)
            if not needed:
                already_complete.append(code)
                continue
            digits = code[:6]
            market = market_of(digits)
            root = vipdoc / market
            rows: list[tuple[Any, ...]] = []
            missing: list[str] = []
            periods_to_download: list[str] = []
            found_bars = False
            file_busy = False
            for period, folder, suffix, step in _POST_CLOSE_PERIODS:
                if period not in needed:
                    continue
                path = root / folder / f"{market}{digits}.{suffix}"
                bars, reason = _read_closed_minute_file(path, market, target, step, self.config.stable_seconds)
                if reason:
                    missing.append(f"{period} {reason}")
                    if reason in _MINUTE_FILE_BUSY:
                        file_busy = True
                    else:
                        periods_to_download.append(period)
                found_bars |= bool(bars)
                rows.extend(build_minute_row(code, bar, period=period) for bar in bars
                            if bar.bar_time in needed[period])
            if missing:
                if (len(needed) == len(_POST_CLOSE_PERIODS) and not found_bars
                        and not file_busy and _zero_trade_day(
                            root / "lday" / f"{market}{digits}.day", market, target)):
                    no_trades.append(code)
                else:
                    shortage = "、".join(f"{period} 缺 {len(times)} 根" for period, times in needed.items())
                    pending[code] = f"库内{shortage}，" + "，".join(missing)
                    waiting_for_write |= file_busy
                    if periods_to_download:
                        download_periods[code] = tuple(periods_to_download)
                continue
            if cancel is not None and cancel.is_set():
                break
            self._write_minute(rows)
            if self.post_close_minute_gaps(target, [code]).missing:
                raise RuntimeError(f"{code} {target} 两个周期入库复核失败，请检查存量分钟记录")
            for row in rows:
                written[row[3]] += 1
            saved.append(code)
        return {"saved_codes": saved, "already_complete": already_complete, "no_trades": no_trades,
                "rows_1m": written["1m"], "rows_5m": written["5m"], "pending": pending,
                "waiting_for_write": waiting_for_write, "download_periods": download_periods,
                "blocked": blocked}

    def import_minute(
        self,
        *,
        codes: Optional[list[str]] = None,
        force: bool = False,
        inventory: Optional[dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[Any] = None,
        write_minute_fn: Optional[Callable[[list[tuple[Any, ...]]], int]] = None,
    ) -> dict[str, Any]:
        """按跟踪标的或显式代码导入最近 30 个完整交易日的 1 分钟线。"""
        t0 = time.monotonic()
        if not self.config.enabled:
            return {"skipped": True, "reason": "通达信导入未启用"}
        inv = inventory or scan_tdx_files(
            self.config.tdx_path,
            stable_seconds=float(self.config.stable_seconds),
            check_stability=True,
        )
        minute_inv = inv.get("minute") or {}
        if minute_inv.get("download_in_progress") and not force:
            return {"skipped": True, "reason": "等待通达信分钟线下载完成"}

        requested = [_normalize_code(code) for code in (codes or []) if str(code).strip()]
        if not requested:
            if self.config.minute_scope == "explicit":
                return {"error": "minute_scope=explicit 时必须传 codes"}
            requested = self._tracked_codes()
            if not requested:
                return {"error": "没有跟踪标的可导入分钟线"}
        if len(requested) > MAX_MINUTE_CODES:
            return {"error": f"单次分钟导入最多 {MAX_MINUTE_CODES} 个代码"}

        rows: list[tuple[Any, ...]] = []
        imported = 0
        skipped = 0
        failed = 0
        errors: list[dict[str, str]] = []
        vipdoc = Path(self.config.tdx_path) / "vipdoc"
        for code in requested:
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                path = _minute_file(vipdoc, code)
                if not path.is_file():
                    raise FileNotFoundError(f"分钟文件不存在: {path}")
                bars = parse_minute_file(path, path.parent.parent.name)
                selected = select_minute_bars(
                    bars, retention_days=self.config.minute_retention_days,
                )
                if not selected:
                    skipped += 1
                    continue
                rows.extend(build_minute_row(code, bar) for bar in selected)
                imported += 1
                if progress_cb:
                    progress_cb(f"分钟 {code}: {len(selected)} 条")
            except Exception as exc:  # noqa: BLE001 — 单只失败不阻断其余标的
                failed += 1
                errors.append({"code": code, "error": str(exc)})
                logger.warning("[通达信] 分钟导入失败 %s: %s", code, exc)

        writer = write_minute_fn or self._write_minute
        inserted = writer(rows) if rows else 0
        dates = [row[1] for row in rows]
        return {
            "mode": "minute",
            "download_in_progress": bool(minute_inv.get("download_in_progress")),
            "files_scanned": minute_inv.get("file_count", 0),
            "codes_requested": len(requested),
            "codes_imported": imported,
            "rows_inserted": inserted,
            "skipped_codes": skipped,
            "failed_codes": failed,
            "min_date": min(dates).isoformat() if dates else None,
            "max_date": max(dates).isoformat() if dates else None,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "errors": errors,
            "cancelled": bool(cancel_event is not None and cancel_event.is_set()),
        }

    def run(
        self,
        params: Optional[dict[str, Any]] = None,
        *,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[Any] = None,
        scheduled_date: Optional[date] = None,
        phase_cb: Callable[[str], None] | None = None,
        file_progress_cb: FileProgressCallback | None = None,
        write_progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """定时任务导入日K；手动任务可指定目标日或沿用已有导入模式。"""
        opts = dict(params or {}) if scheduled_date is None else {}
        mode = str(opts.get("mode") or "daily").lower()
        if mode not in ("inventory", "daily", "minute", "all"):
            return {"error": f"不支持的 mode: {mode}"}
        target = scheduled_date or _optional_date(opts.get("target_date"))
        if target is not None:
            if mode != "daily":
                raise ValueError("按日导入仅支持日线")
            return self._run_selected_daily(target, progress_cb, cancel_event, phase_cb,
                                            file_progress_cb, write_progress_cb,
                                            download_end=_optional_date(opts.get("download_end")),
                                            incremental=scheduled_date is not None)
        if mode == "daily" and phase_cb:
            phase_cb("checking_files")
        try:
            inventory = opts.get("inventory") or scan_tdx_files(
                self.config.tdx_path,
                stable_seconds=float(self.config.stable_seconds),
                check_stability=True,
                daily_only=mode == "daily",
                cancel=cancel_event,
                file_progress_cb=file_progress_cb if mode == "daily" else None,
            )
        except InterruptedError:
            if cancel_event is None or not cancel_event.is_set():
                raise
            return {"mode": mode, "cancelled": True}
        observe.record("tdx.files.inventory", inventory, label="tdx_file_inventory",
                       data={"provided": bool(opts.get("inventory"))})
        if mode == "inventory":
            daily = inventory.get("daily") or {}
            minute = inventory.get("minute") or {}
            return {
                "mode": "inventory",
                "download_in_progress": inventory.get("download_in_progress", False),
                "daily_files": daily.get("file_count", 0),
                "daily_latest_date": daily.get("latest_date"),
                "minute_files": minute.get("file_count", 0),
                "minute_latest_date": minute.get("latest_date"),
                "errors": inventory.get("errors") or [],
            }
        ensure_tdx_schema()
        codes = opts.get("codes")
        if isinstance(codes, str):
            codes = [value.strip() for value in codes.split(",") if value.strip()]
        if codes is not None and not isinstance(codes, list):
            return {"error": "codes 必须是数组或逗号分隔字符串"}
        start_date = _optional_date(opts.get("start_date"))
        from client.services.report_dates import BEIJING, POSTCLOSE_START

        now = datetime.now(BEIJING)
        latest_closed = now.date() - timedelta(days=int(now.time() < POSTCLOSE_START))
        requested_end = _optional_date(opts.get("end_date"))
        end_date = min(requested_end or latest_closed, latest_closed)
        report_days = _report_import_days(end_date) if mode in ("daily", "all") else ()
        if mode == "daily":
            if phase_cb:
                phase_cb("importing_mysql")
            return self.import_daily(
                codes=codes, inventory=inventory, progress_cb=progress_cb,
                cancel_event=cancel_event, start_date=start_date, end_date=end_date,
                backfill=bool(opts.get("backfill")), force=bool(opts.get("force")),
                report_days=report_days, phase_cb=phase_cb, file_progress_cb=file_progress_cb,
                write_progress_cb=write_progress_cb,
            )
        if mode == "minute":
            return self.import_minute(
                codes=codes, inventory=inventory, progress_cb=progress_cb,
                cancel_event=cancel_event, force=bool(opts.get("force")),
            )
        return {
            "mode": "all",
            "daily": self.import_daily(
                codes=codes, inventory=inventory, progress_cb=progress_cb,
                cancel_event=cancel_event, start_date=start_date, end_date=end_date,
                backfill=bool(opts.get("backfill")), force=bool(opts.get("force")),
                report_days=report_days,
            ),
            "minute": self.import_minute(
                codes=codes, inventory=inventory, progress_cb=progress_cb,
                cancel_event=cancel_event, force=bool(opts.get("force")),
            ),
        }

    def _run_selected_daily(self, target: date, progress: Callable[[str], None] | None,
                            cancel: Event | None, phase: Callable[[str], None] | None,
                            file_progress_cb: FileProgressCallback | None,
                            write_progress_cb: Callable[[int, int], None] | None, *,
                            download_end: date | None = None, incremental: bool = False) -> dict[str, Any]:
        """核验或下载目标日文件。定时任务增量写库，选日任务仅写所选日。"""
        from client.services.kline_probe import COVERAGE_MIN_RATIO
        from client.services.report_dates import BEIJING, POSTCLOSE_START

        result: dict[str, Any] = {"mode": "daily", "target_date": target.isoformat()}
        following_dates: tuple[date, ...] = ()
        if download_end and download_end > target:
            from client.services.trading_calendar import get_calendar

            now = datetime.now(BEIJING)
            last_downloadable = now.date() - timedelta(days=int(now.time() < _TDX_DOWNLOAD_AT))
            following_dates = tuple(day for day in get_calendar().verified_days().through(download_end)
                                    if target < day <= last_downloadable)

        try:
            if phase:
                phase("checking_files")
            daily = check_tdx_daily_files(self.config, target, cancel=cancel,
                                          file_progress_cb=file_progress_cb, reuse=True, following_dates=following_dates)
            if daily.get("reused") and progress:
                progress(f"{target} 本机日线文件未变化，复用上次完整核验结果")
            if daily["file_status"] == "writing":
                return {**result, "postponed": True, "reason": "通达信日线文件仍在写入，请等待写盘完成后重试"}
            if daily["file_status"] != "ready":
                now = datetime.now(BEIJING)
                if target == now.date() and now.time() < _TDX_DOWNLOAD_AT:
                    return {**result, "postponed": True, "reason": "通达信在北京时间 15:45 后提供当日日线下载"}
                from client.services.tdx_minute_download import download_daily_files, TdxDownloadBusy

                end = target
                minimum_files = daily["reference_files"] * COVERAGE_MIN_RATIO
                for following in following_dates:
                    count = daily["following_files"][following.isoformat()]
                    if count and count >= minimum_files:
                        break
                    end = following
                range_args = {"end_date": end} if end > target else {}
                if phase:
                    phase("downloading")
                if progress:
                    span = f"{target} 至 {end}" if range_args else str(target)
                    progress(f"本机日线覆盖不足，启动通达信下载 {span} 沪深京日线")
                try:
                    with observe.span("tool", "tdx.download_daily", inputs={
                        "target_date": target, "end_date": end, "scope": "sh_sz_bj",
                    }) as download:
                        try:
                            download_daily_files(self.config.tdx_path, target, cancel=cancel, progress=progress,
                                                 **range_args)
                        except InterruptedError:
                            if download is not None and cancel is not None and cancel.is_set():
                                download.finish(status="cancelled", data={"reason": "manual_stop"})
                            raise
                        if download is not None:
                            download.finish(data={"client_download_completed": True})
                except TdxDownloadBusy as exc:
                    return {**result, "postponed": True, "reason": str(exc)}
                result["download_completed"] = True
                if range_args:
                    result["download_end"] = end.isoformat()
                if phase:
                    phase("verifying_files")
                if progress:
                    progress(f"{target} 通达信已报告下载完成，等待日线文件稳定并核验")
                daily = check_tdx_daily_files(self.config, target, cancel=cancel, file_progress_cb=file_progress_cb)
                if daily["file_status"] == "writing":
                    return {**result, "postponed": True, "reason": "通达信下载后文件仍在写入，请等待写盘完成后重试"}
                if daily["file_status"] == "missing":
                    return {**result, "postponed": True, "reason": f"通达信下载后仍缺少 {target} 的有效 A 股日线"}
        except InterruptedError:
            if cancel is None or not cancel.is_set():
                raise
            return {**result, "cancelled": True}

        if cancel is not None and cancel.is_set():
            return {**result, "cancelled": True}
        if phase:
            phase("importing_mysql")
        if progress:
            progress(f"{target} 核验到 {daily['target_files']} 只有效 A 股日线，开始写入 MySQL")
        closed_through = None
        if not incremental:
            now = datetime.now(BEIJING)
            closed_through = now.date() - timedelta(days=int(now.time() < POSTCLOSE_START))
        ensure_tdx_schema()
        return {**result, **self.import_daily(
            inventory={"daily": daily}, start_date=None if incremental else target, end_date=target,
            report_days=_report_import_days(target),
            adjust_through=closed_through, progress_cb=progress, cancel_event=cancel,
            phase_cb=phase, file_progress_cb=file_progress_cb,
            write_progress_cb=write_progress_cb,
        )}

    def import_daily(
        self,
        *,
        codes: Optional[list[str]] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        backfill: bool = False,
        force: bool = False,
        inventory: Optional[dict[str, Any]] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[Any] = None,
        report_days: tuple[date, ...] = (),
        adjust_through: Optional[date] = None,
        phase_cb: Callable[[str], None] | None = None,
        file_progress_cb: FileProgressCallback | None = None,
        write_progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """导入日线并统一复权口径，最后写入阶段仅在批次提交后上报记录数。"""
        from client.services.market_review import INDEX_CODES
        from client.services.report_dates import BEIJING

        t0 = time.monotonic()
        if not self.config.enabled:
            return {"skipped": True, "reason": "通达信导入未启用"}
        inv = inventory or scan_tdx_files(
            self.config.tdx_path,
            stable_seconds=float(self.config.stable_seconds),
            check_stability=True,
            daily_only=True,
        )
        daily_inv = inv.get("daily") or {}
        if daily_inv.get("download_in_progress") and not force:
            return {"skipped": True, "reason": "等待通达信日线下载完成"}

        latest = self._latest_dates()
        requested = {str(code).strip().upper() for code in (codes or []) if str(code).strip()}
        files = self._daily_files()
        files_scanned = len(files)
        parsed_codes = 0
        skipped_codes = 0
        failed_codes = 0
        rows_skipped = 0
        errors: list[dict[str, str]] = []
        pending_rows: list[tuple[Any, ...]] = []
        rows_inserted = 0
        min_written: date | None = None
        max_written: date | None = None
        index_rows: list[tuple[Any, ...]] = []
        proof_rows: dict[str, AdjustedDailySeries] = {}
        imported_codes: set[str] = set()
        float_volumes = self._load_float_volumes()
        selected_start = start_date or self.config.min_daily_date
        stored = self._stored_window(tuple(day for day in report_days
                                           if day >= selected_start and (end_date is None or day <= end_date)))
        window = frozenset(report_days)
        index_names = dict(INDEX_CODES)
        session = _XdxrSession()
        xdxr = self._xdxr or session.read

        try:
            for processed, (code, market, path) in enumerate(_files_with_progress(files, file_progress_cb)):
                if cancel_event is not None and cancel_event.is_set():
                    _report_interrupted_files(file_progress_cb, processed, files_scanned)
                    break
                if requested and code not in requested:
                    continue
                digits = path.stem[2:]
                index_name = index_names.get(code)
                if not index_name and not is_a_share(digits, market) and code not in latest:
                    skipped_codes += 1
                    continue
                try:
                    bars = parse_day_file(path, market)
                    if not bars:
                        skipped_codes += 1
                        continue
                    effective_end = end_date or bars[-1].trade_date
                    if index_name:
                        accepted = [bar for bar in bars if selected_start <= bar.trade_date <= effective_end
                                    and self._traded(bar)
                                    and (backfill or start_date is not None or not window or bar.trade_date in window)]
                        index_rows.extend((bar.trade_date, code, index_name, bar.open_price, bar.high_price,
                                           bar.low_price, bar.close_price, bar.volume_hand, bar.amount, "tdx")
                                          for bar in accepted)
                        continue

                    parsed_codes += 1
                    existing = self._existing_dates(code, selected_start, effective_end) if backfill else set()
                    selected = select_daily_bars(bars, start_date=selected_start, end_date=effective_end,
                                                 max_date=latest.get(code), existing_dates=existing, backfill=backfill)
                    selected_dates = {bar.trade_date for bar in selected}
                    selected_dates.update(bar.trade_date for bar in bars if bar.trade_date in window
                                          and selected_start <= bar.trade_date <= effective_end)
                    rows_skipped += len(existing)
                    basis = [bar for bar in bars if self._traded(bar) and (
                        bar.trade_date in selected_dates or (bar.trade_date in window and bar.trade_date <= effective_end)
                    )]
                    if not basis:
                        skipped_codes += 1
                        continue
                    if self._xdxr is None and not (self.config.online and self.config.fetch_xdxr_online):
                        raise ValueError("通达信除权信息未启用")
                    # 单日补录使用文件内最新已收盘日的复权口径，写入范围仍限所选日。
                    as_of = min(adjust_through, bars[-1].trade_date) if adjust_through else effective_end
                    adjusted = apply_qfq(basis, xdxr(digits, market), as_of=as_of)
                    series = AdjustedDailySeries(as_of, {bar.trade_date: bar for bar in adjusted if self._traded(bar)})
                    stock_rows = [build_daily_row(code, bar, float_volumes.get(digits)) for bar in series.bars.values()]
                    if series.bars:
                        proof_rows[code] = series
                    changed = [row for row in stock_rows if row[1] in selected_dates
                               and stored.get((code, row[1])) != row[2:8]]
                    if changed:
                        pending_rows.extend(changed)
                        first, last = changed[0][1], changed[-1][1]
                        min_written = min(min_written, first) if min_written else first
                        max_written = max(max_written, last) if max_written else last
                        imported_codes.add(code)
                        if progress_cb:
                            progress_cb(f"日K {code}: {len(changed)} 条")
                    else:
                        skipped_codes += 1
                except Exception as exc:
                    failed_codes += 1
                    errors.append({"code": code, "error": str(exc)})
                    logger.warning("[通达信] 日K导入失败 %s: %s", code, exc)
                if len(pending_rows) >= _DAILY_WRITE_BATCH:
                    rows_inserted += self._write_daily(pending_rows)
                    pending_rows = []
        finally:
            session.close()

        if phase_cb:
            phase_cb("saving_mysql")
        proof_items = list(proof_rows.items())
        total = len(pending_rows) + len(index_rows) + len(proof_items)
        written = 0
        if write_progress_cb:
            write_progress_cb(written, total)
        for offset in range(0, len(pending_rows), _FINAL_WRITE_BATCH):
            count = self._write_daily(pending_rows[offset:offset + _FINAL_WRITE_BATCH])
            rows_inserted += count
            written += count
            if write_progress_cb:
                write_progress_cb(written, total)

        index_inserted = 0
        for offset in range(0, len(index_rows), _FINAL_WRITE_BATCH):
            count = self._write_index(index_rows[offset:offset + _FINAL_WRITE_BATCH])
            index_inserted += count
            written += count
            if write_progress_cb:
                write_progress_cb(written, total)

        stamp = datetime.now(BEIJING)
        proof_count = 0
        from client.services.report_evidence import save_proofs
        write_proofs = self._write_proofs or save_proofs
        for offset in range(0, len(proof_items), _FINAL_WRITE_BATCH):
            batch = dict(proof_items[offset:offset + _FINAL_WRITE_BATCH])
            count = write_proofs(batch, stamp)
            proof_count += count
            written += count
            if write_progress_cb:
                write_progress_cb(written, total)
        return {
            "mode": "daily",
            "download_in_progress": bool(daily_inv.get("download_in_progress")),
            "files_scanned": files_scanned,
            "codes_parsed": parsed_codes,
            "codes_imported": len(imported_codes),
            "rows_inserted": rows_inserted,
            "index_rows": index_inserted,
            "proof_codes": proof_count,
            "rows_skipped": rows_skipped,
            "failed_codes": failed_codes,
            "min_date": min_written.isoformat() if min_written else None,
            "max_date": max_written.isoformat() if max_written else None,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "errors": errors,
            "cancelled": bool(cancel_event is not None and cancel_event.is_set()),
        }

    @staticmethod
    def _traded(bar: DailyBar) -> bool:
        """统一检查股票与指数的收盘行情。"""
        return _valid_daily_values(bar.open_price, bar.high_price, bar.low_price, bar.close_price,
                                   bar.amount, bar.volume_hand)


def scan_tdx_files(
    tdx_path: str | Path,
    stable_seconds: float = 30,
    *,
    check_stability: bool = True,
    scheduled_date: Optional[date] = None,
    daily_only: bool = False,
    target_date: date | None = None,
    reference_date: date | None = None,
    following_dates: tuple[date, ...] = (),
    cancel: Event | None = None,
    file_progress_cb: FileProgressCallback | None = None,
) -> dict[str, Any]:
    """扫描 TDX 目录并判断下载是否仍在进行。

    日线任务只检查日线，定时统计以目标日为末尾，选日导入查找历史目标和参考日期。
    """
    root = Path(tdx_path)
    vipdoc = root / "vipdoc"
    daily_only = daily_only or scheduled_date is not None or target_date is not None
    daily_files = [p for paths in _market_files(vipdoc, "lday", ".day").values() for p in paths]
    minute_files = [] if daily_only else [
        p for paths in _market_files(vipdoc, "minline", ".lc1").values() for p in paths
    ]
    before_daily = _snapshot(daily_files, cancel=cancel)
    before_minute = _snapshot(minute_files, cancel=cancel)
    if check_stability and stable_seconds > 0:
        if cancel is None:
            time.sleep(stable_seconds)
        elif cancel.wait(stable_seconds):
            raise InterruptedError("已停止核验通达信日线文件")
        daily_files = [p for paths in _market_files(vipdoc, "lday", ".day").values() for p in paths]
    after_daily = _snapshot(daily_files, cancel=cancel)
    after_minute = _snapshot(minute_files, cancel=cancel)
    daily_downloading = before_daily != after_daily
    minute_downloading = before_minute != after_minute

    daily = _scan_daily(vipdoc, scheduled_date or target_date, reference_date=reference_date,
                        history=target_date is not None, following_dates=following_dates,
                        cancel=cancel, file_progress_cb=file_progress_cb)
    daily["download_in_progress"] = daily_downloading
    if daily_only:
        return {"daily": daily}
    minute = _scan_minute(vipdoc)
    minute["download_in_progress"] = minute_downloading
    errors: list[str] = []
    if not vipdoc.is_dir():
        errors.append(f"通达信 vipdoc 目录不存在: {vipdoc}")
    aux = _aux_status(root)
    if not aux["base_dbf"]["available"]:
        errors.append("base.dbf 缺失：流通股本未知，换手率将写 NULL")
    if not aux["name_cache"]["available"]:
        errors.append("infoharbor_ex.code 缺失：股票名称缓存不可用")
    errors.extend(daily.pop("errors"))
    errors.extend(minute.pop("errors"))
    config = load_tdx_config()
    inventory = {
        "tdx_path": str(root),
        "download_in_progress": daily_downloading or minute_downloading,
        "daily": daily,
        "minute": minute,
        "aux": aux,
        "online": {
            "configured": bool(config.online and config.fetch_xdxr_online),
            "last_success_at": _last_xdxr_success_at,
        },
        "errors": errors,
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
    }
    global _last_inventory
    _last_inventory = inventory
    return inventory


def _finish_daily_check(
    scan: observe.Span, result: dict[str, Any], data: dict[str, Any], reused: _DailyFileCheck | None,
) -> str | None:
    """复用时提交受控来源引用，有缺口时如实记录本次采用的结果。"""
    if reused is not None:
        from client.services import execution_evidence_storage as storage

        state = "unrecorded"
        if reused.source is not None:
            source_trace_id, source_payload_id = reused.source
            try:
                state = storage.payload_state(scan.run.principal, source_trace_id, source_payload_id, _DAILY_CHECK_LABEL)
            except Exception as error:
                scan.run.reject_capture("tdx.files.cache.source", scan.span_id, error)
            if state in {"available", "expired"}:
                data.update(source_trace_id=source_trace_id, source_payload_id=source_payload_id)
            if state == "available":
                reference = scan.run.reference_payload(
                    source_trace_id, source_payload_id, "原日线核验结果", consumer_span_id=scan.span_id,
                )
                return scan.finish(data={**data, "cache_source_state": state, "reference_payload_id": reference})
        scan.run.mark_missing(f"tdx_cached_check_source_{state}", span_id=scan.span_id)
        data["cache_source_state"] = state
    return scan.finish(result, label=_DAILY_CHECK_LABEL, data=data)


def check_tdx_daily_files(config: TdxImportConfig, target: date, *, cancel: Event | None = None,
                          file_progress_cb: FileProgressCallback | None = None,
                          reuse: bool = False, following_dates: tuple[date, ...] = ()) -> dict[str, Any]:
    """核验已收盘日线；导入前仅在目录、日期与全部文件签名相同时复用结果。"""
    from client.services.kline_probe import COVERAGE_MIN_RATIO
    from client.services.report_dates import BEIJING, POSTCLOSE_START
    from client.services.trading_calendar import get_calendar

    global _last_daily_file_check
    with observe.span("tool", "tdx.check_daily_files", inputs={
        "target_date": target, "reuse_allowed": reuse, "stable_seconds": config.stable_seconds,
    }) as scan:
        try:
            if not config.enabled:
                raise ValueError("通达信导入未启用")
            if cancel is not None and cancel.is_set():
                raise InterruptedError("已停止核验通达信日线文件")
            now = datetime.now(BEIJING)
            if target > now.date() or (target == now.date() and now.time() < POSTCLOSE_START):
                raise ValueError("请选择已收盘的交易日")
            sessions = get_calendar().verified_days().through(target)
            reference = sessions[-2] if len(sessions) > 1 else None
            root = Path(config.tdx_path).resolve()
            key = (str(root), target, reference, config.stable_seconds, following_dates)
            files = [path for paths in _market_files(root / "vipdoc", "lday", ".day").values() for path in paths]
            signature = _snapshot(files, cancel=cancel)
            previous = _last_daily_file_check
            reused = None
            approved_signature = None
            if reuse and previous is not None and previous.key == key and previous.signature == signature:
                if file_progress_cb:
                    file_progress_cb(len(files), len(files))
                result = deepcopy(previous.result)
                result["reused"] = True
                verified_at = previous.verified_at
                reused = previous
            else:
                _last_daily_file_check = None
                daily = scan_tdx_files(config.tdx_path, config.stable_seconds, target_date=target,
                                       reference_date=reference, following_dates=following_dates,
                                       cancel=cancel, file_progress_cb=file_progress_cb)["daily"]
                if daily["download_in_progress"]:
                    status = "writing"
                elif not daily["target_files"]:
                    status = "missing"
                elif daily["target_files"] < daily["reference_files"] * COVERAGE_MIN_RATIO:
                    status = "partial"
                else:
                    status = "ready"
                result = {**daily, "file_status": status}
                if status != "writing":
                    files = [path for paths in _market_files(root / "vipdoc", "lday", ".day").values() for path in paths]
                    after = _snapshot(files, cancel=cancel)
                    if signature == after:
                        approved_signature = after
                verified_at = datetime.now(BEIJING)
        except InterruptedError:
            if scan is not None and cancel is not None and cancel.is_set():
                scan.finish(status="cancelled", data={"reason": "manual_stop"})
            raise

        source = None
        if scan is not None:
            payload_id = _finish_daily_check(scan, result, {
                "target_date": target, "reference_date": reference, "file_count": result["file_count"],
                "signature_file_count": len(signature), "file_status": result["file_status"],
                "reused": reused is not None, "verified_at": verified_at,
            }, reused)
            if payload_id is not None and reused is None:
                source = (scan.run.trace_id, payload_id)
        if approved_signature is not None:
            _last_daily_file_check = _DailyFileCheck(key, approved_signature, deepcopy(result), verified_at, source)
        return result


def get_tdx_health_status(
    *,
    query_fn: Optional[Callable[[str, tuple[Any, ...]], list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """只读返回 TDX 通道状态，供 `/api/health` 使用。"""
    query = query_fn or _query_db
    config = load_tdx_config()
    root = Path(config.tdx_path)
    aux = _aux_status(root)
    daily_latest: Optional[str] = None
    minute_latest: Optional[str] = None
    last_import_at: Optional[str] = None
    last_import_status: Optional[str] = None
    try:
        rows = query(
            "SELECT MAX(trade_date) AS latest FROM trade_stock_daily "
            "WHERE data_source='tdx'",
            (),
        )
        latest = rows[0].get("latest") if rows else None
        if isinstance(latest, date):
            daily_latest = latest.isoformat()
        elif latest:
            daily_latest = str(latest)
    except Exception as exc:  # noqa: BLE001 — health 单项失败不影响整体
        logger.debug("[通达信] 日线健康查询失败: %s", exc)
    try:
        rows = query(
            "SELECT MAX(trade_date) AS latest FROM trade_stock_minute "
            "WHERE data_source='tdx' AND period='1m'",
            (),
        )
        latest = rows[0].get("latest") if rows else None
        if isinstance(latest, date):
            minute_latest = latest.isoformat()
        elif latest:
            minute_latest = str(latest)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[通达信] 分钟健康查询失败: %s", exc)
    try:
        rows = query(
            "SELECT status, finished_at FROM task_run_history "
            "WHERE task_key='tdx_import' ORDER BY id DESC LIMIT 1",
            (),
        )
        if rows:
            last_import_status = rows[0].get("status")
            finished = rows[0].get("finished_at")
            last_import_at = str(finished) if finished else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("[通达信] 最近导入状态查询失败: %s", exc)
    available = (root / "vipdoc").is_dir()
    error = "" if available else f"通达信 vipdoc 目录不存在: {root / 'vipdoc'}"
    return {
        "enabled": config.enabled,
        "available": available,
        "download_in_progress": bool((_last_inventory or {}).get("download_in_progress", False)),
        "daily_latest_date": daily_latest,
        "minute_latest_date": minute_latest,
        "xdxr_online": bool(config.online and config.fetch_xdxr_online),
        "hq_cache_available": bool(aux["base_dbf"]["available"]),
        "name_cache_available": bool(aux["name_cache"]["available"]),
        "last_import_at": last_import_at,
        "last_import_status": last_import_status,
        "error": error,
    }
