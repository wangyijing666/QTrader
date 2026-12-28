"""强势行业复验归档、按日读回和冻结输入复算。"""
from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from pymysql.err import IntegrityError

from client.services.db_pool import execute_query, get_conn, transaction
from client.services.impact_storage import digest, json_text, naive, pack, unpack
from client.services.industry_replay_engine import HOLDINGS, compare, prepare_boards
from client.services.industry_replay_evidence import project_archive
from client.services.report_dates import BEIJING

if TYPE_CHECKING:
    from client.services.task_registry import TaskContext

REPLAY_VERSION = "industry_selection_pit_v1"
INPUT_FILES = (
    "schedule.json", "tdx_inputs.json.gz", "sw_agent.xls", "sw_codes.xls", "baostock_basic.csv",
    "baostock_status_shard_0.json", "baostock_status_shard_1.json", "security_status.json",
    "bse_lifecycle.json", "bse_cninfo_raw.json", "bse_cninfo_additional.json", "bse_risk_0.json", "bse_risk_1.json",
)
RESULT_FILES = ("boards.json", "status_requests.json", "comparison_daily.json", "comparison_summary.json")
_CHUNK_SIZE = 3 * 1024 * 1024
_STUDY_TABLE = """
CREATE TABLE IF NOT EXISTS impact_industry_replay (
    run_id CHAR(32) PRIMARY KEY,
    input_version CHAR(64) NOT NULL UNIQUE,
    archived_at DATETIME(6) NOT NULL,
    manifest_json JSON NOT NULL,
    report_json JSON NOT NULL,
    KEY impact_industry_latest (archived_at, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""
_ITEM_TABLE = """
CREATE TABLE IF NOT EXISTS impact_industry_replay_item (
    run_id CHAR(32) NOT NULL,
    item_key VARCHAR(80) NOT NULL,
    chunk_index SMALLINT UNSIGNED NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (run_id, item_key, chunk_index),
    FOREIGN KEY (run_id) REFERENCES impact_industry_replay(run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


@lru_cache(maxsize=1)
def ensure_industry_replay_storage() -> None:
    """创建复验头和冻结证据表，提交后才对报告查询可见。"""
    with transaction(get_conn()) as cursor:
        cursor.execute(_STUDY_TABLE)
        cursor.execute(_ITEM_TABLE)


def _require_id(run_id: str) -> None:
    if not isinstance(run_id, str) or re.fullmatch("[0-9a-f]{32}", run_id) is None:
        raise ValueError("强势行业复验编号格式无效")


def _read_header(run_id: str = "") -> dict[str, Any] | None:
    ensure_industry_replay_storage()
    fields = "run_id,input_version,archived_at,manifest_json,report_json"
    if run_id:
        rows = execute_query(f"SELECT {fields} FROM impact_industry_replay WHERE run_id=%s", (run_id,))
    else:
        rows = execute_query(f"SELECT {fields} FROM impact_industry_replay ORDER BY archived_at DESC,run_id DESC LIMIT 1")
    if not rows:
        return None
    row = rows[0]
    return {"run_id": row["run_id"], "input_version": row["input_version"],
            "archived_at": row["archived_at"].replace(tzinfo=BEIJING).isoformat(),
            "manifest": json.loads(row["manifest_json"]), **json.loads(row["report_json"])}


def read_industry_replay(run_id: str = "") -> dict[str, Any]:
    """读取一份报告与分段汇总，省略编号表示最新归档。"""
    if run_id:
        _require_id(run_id)
    row = _read_header(run_id)
    if not row:
        if run_id:
            raise LookupError("未找到指定的强势行业复验归档")
        return {"status": "no_report", "run_id": None}
    return {"status": "ready", **{key: value for key, value in row.items() if key != "manifest"}}


def _read_item(run_id: str, key: str) -> bytes:
    rows = execute_query(
        "SELECT chunk_index,payload FROM impact_industry_replay_item "
        "WHERE run_id=%s AND item_key=%s ORDER BY chunk_index", (run_id, key),
    )
    if not rows or [row["chunk_index"] for row in rows] != list(range(len(rows))):
        raise LookupError("归档证据缺失或文件分块不完整")
    return b"".join(row["payload"] for row in rows)


def _read_day(run_id: str, signal: str) -> dict[str, Any]:
    ensure_industry_replay_storage()
    return unpack(_read_item(run_id, f"day:{signal}"))


def read_industry_day(run_id: str, signal: str, holding_days: str, stock_code: str = "") -> dict[str, Any]:
    """读取同一信号日和期限的两套名单，证券明细按需展开。"""
    _require_id(run_id)
    try:
        valid_day = date.fromisoformat(signal).isoformat() == signal
    except ValueError:
        valid_day = False
    if not valid_day:
        raise ValueError("请选择规范的信号日")
    if holding_days not in tuple(map(str, HOLDINGS)):
        raise ValueError("持有期请选择 1、5、10 日")
    code = stock_code.strip().upper()
    if code and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code) is None:
        raise ValueError("证券代码格式无效")
    record = _read_day(run_id, signal)
    result = {"run_id": run_id, "holding_days": int(holding_days), **record["day"], **record["horizons"][holding_days]}
    if code:
        stock = record["stocks"].get(code)
        if stock is None:
            raise LookupError("该证券未进入所选信号日 Top 5")
        result["stock"] = {key: value for key, value in stock.items() if key != "labels"}
        result["stock"]["label"] = stock["labels"][holding_days]
    return result


def _write_item(cursor: Any, run_id: str, key: str, data: bytes) -> None:
    for index, start in enumerate(range(0, len(data), _CHUNK_SIZE)):
        cursor.execute(
            "INSERT INTO impact_industry_replay_item (run_id,item_key,chunk_index,payload) VALUES (%s,%s,%s,%s)",
            (run_id, key, index, data[start:start + _CHUNK_SIZE]),
        )


def import_industry_replay(root: Path) -> str:
    """原始文件及索引一次提交，相同输入版本重复导入返回同一编号。"""
    manifest = json.loads((root / "sha256.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) != set(INPUT_FILES + RESULT_FILES):
        raise ValueError("强势行业复验归档文件清单不完整")
    input_version = digest({"formula": REPLAY_VERSION, "inputs": {name: manifest[name] for name in INPUT_FILES}})
    run_id = input_version[:32]
    with TemporaryDirectory(prefix="qtrader-industry-import-") as directory:
        staged = Path(directory)
        for name in INPUT_FILES + RESULT_FILES:
            data = (root / name).read_bytes()
            if not data or sha256(data).hexdigest() != manifest[name]:
                raise ValueError(f"{name} 冻结校验失败")
            (staged / name).write_bytes(data)
        existing = _read_header(run_id)
        if not existing:
            report, days = project_archive(staged)
            report["formula_version"] = REPLAY_VERSION
            try:
                with transaction(get_conn()) as cursor:
                    cursor.execute(
                        "INSERT INTO impact_industry_replay (run_id,input_version,archived_at,manifest_json,report_json) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (run_id, input_version, naive(datetime.now(BEIJING)), json_text(manifest), json_text(report)),
                    )
                    for name in INPUT_FILES:
                        _write_item(cursor, run_id, f"input:{name}", (staged / name).read_bytes())
                    for signal, record in days.items():
                        _write_item(cursor, run_id, f"day:{signal}", pack(record))
            except IntegrityError as error:
                if error.args[0] != 1062 or not (existing := _read_header(run_id)):
                    raise
        if existing and (existing["input_version"] != input_version or existing["manifest"] != manifest):
            raise ValueError("同一冻结输入已有不同的输出校验清单")
    return run_id


def normalize_industry_replay(params: dict[str, Any]) -> dict[str, str]:
    """定位实际归档后才允许登记复算任务。"""
    if set(params) - {"run_id"} or ("run_id" in params and not isinstance(params["run_id"], str)):
        raise ValueError("复算仅接受强势行业归档编号")
    try:
        report = read_industry_replay(params.get("run_id", ""))
    except LookupError as error:
        raise ValueError(str(error)) from error
    if not report["run_id"]:
        raise ValueError("暂无可复算的强势行业归档")
    return {"run_id": report["run_id"]}


def _restore_inputs(archive: dict[str, Any], root: Path) -> None:
    """仅从 MySQL 恢复冻结资料，逐件校验原始字节。"""
    for name in INPUT_FILES:
        content = _read_item(archive["run_id"], f"input:{name}")
        if sha256(content).hexdigest() != archive["manifest"][name]:
            raise ValueError(f"{name} 冻结校验失败")
        (root / name).write_bytes(content)


def run_industry_replay(ctx: TaskContext) -> dict[str, Any]:
    """从已发布归档重建行业和收益，新结果以校验回执记录。"""
    run_id = ctx.params["run_id"]
    archive = _read_header(run_id)
    if archive is None:
        raise ValueError("指定的强势行业复验归档已缺失")
    if archive.get("formula_version") != REPLAY_VERSION:
        raise ValueError("当前程序未装载该归档算法版本")

    def progress(done: int, total: int) -> None:
        if ctx.check_cancel():
            raise InterruptedError("复算已取消")
        if done % 5 == 0 or done == total:
            ctx.set_file_progress(done, total)

    try:
        with TemporaryDirectory(prefix="qtrader-industry-replay-") as directory:
            root = Path(directory)
            ctx.set_phase("reading_frozen")
            _restore_inputs(archive, root)
            for phase, compute in (("rebuilding_industries", prepare_boards), ("recomputing_returns", compare)):
                ctx.set_phase(phase)
                progress(0, sum(len(segment["signals"]) for segment in archive["segments"]))
                compute(root, progress)
            ctx.set_phase("verifying")
            for name in RESULT_FILES:
                if sha256((root / name).read_bytes()).hexdigest() != archive["manifest"][name]:
                    raise ValueError(f"{name} 复算与原归档不一致")
    except InterruptedError:
        if not ctx.check_cancel():
            raise
        return {"run_id": run_id, "cancelled": True}
    matched = sum(len(segment["signals"]) for segment in archive["segments"])
    return {"run_id": run_id, "input_version": archive["input_version"], "matched_days": matched,
            "matched_files": len(RESULT_FILES)}


def read_industry_replay_status(run_id: str) -> dict[str, Any]:
    """读取归档最近一次复算的进度及持久化回执。"""
    from client.services.task_history_storage import ensure_table
    from client.services.task_registry import INDUSTRY_REPLAY, get_task

    _require_id(run_id)
    ensure_industry_replay_storage()
    if not execute_query("SELECT run_id FROM impact_industry_replay WHERE run_id=%s", (run_id,)):
        raise LookupError("未找到指定的强势行业复验归档")
    task = get_task(INDUSTRY_REPLAY)
    if task and task["running"]:
        if task.get("archive_run_id") == run_id:
            return {"status": "running", "phase": task["phase"], "progress": task["file_progress"]}
        return {"status": "busy"}
    ensure_table()
    rows = execute_query(
        "SELECT id,status,finished_at,result,error FROM task_run_history WHERE task_key=%s "
        "AND JSON_UNQUOTE(JSON_EXTRACT(result,'$.run_id'))=%s ORDER BY id DESC LIMIT 1",
        (INDUSTRY_REPLAY, run_id),
    )
    if not rows:
        return {"status": "not_started"}
    row = rows[0]
    receipt = json.loads(row["result"])
    return {"status": row["status"], "task_id": row["id"], "finished_at": row["finished_at"],
            "reason": row["error"], "matched_days": receipt.get("matched_days"), "matched_files": receipt.get("matched_files")}
