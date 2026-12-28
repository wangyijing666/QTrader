"""本地回滚恢复界面：只读检查备份中的计划、审批、会话和评测证据。"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, jsonify, render_template, request

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FOLDERS = ("sessions", "trace", "reports")


def recovery_data_dir() -> Path:
    """只接受明确指定的备份目录，不使用普通会话或评测目录作为默认值。"""
    value = os.environ.get("QTRADER_RECOVERY_DATA_DIR", "")
    root = Path(value)
    if not root.is_absolute() or any(not (root / folder).is_dir() for folder in _FOLDERS):
        raise ValueError("QTRADER_RECOVERY_DATA_DIR 须指向含 sessions、trace、reports 的绝对备份目录")
    root = root.resolve()
    if any(not (root / folder).resolve().is_relative_to(root) for folder in _FOLDERS):
        raise ValueError("恢复目录不能引用备份外部的子目录")
    user = os.environ.get("QTRADER_SQL_USERNAME", "").strip()
    if (not user or user.lower() == "root" or not os.environ.get("QTRADER_SQL_DB", "").strip()
            or not os.environ.get("QTRADER_SQL_PASSWORD")):
        raise ValueError("只读恢复必须显式配置 QTRADER_SQL_DB、QTRADER_SQL_USERNAME 和 QTRADER_SQL_PASSWORD，不能使用 root")
    return root


def _select(sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """在 MySQL 只读事务内查询；不执行普通应用的自动建表或迁移。"""
    from client.services.db_pool import get_conn, rows_as_dicts

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("START TRANSACTION READ ONLY")
            cur.execute(sql, args)
            return rows_as_dicts(cur)
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()


def create_recovery_app(root: Path) -> Flask:
    """以独立路由表启动；不创建普通 Flask 应用、Agent、监控或通知任务。"""
    from client.app.server import _QTraderJSONProvider
    from client.services.eval_report import archived_trial, report_history

    app = Flask(__name__, static_folder=None, template_folder="../templates")
    app.json = _QTraderJSONProvider(app)

    @app.before_request
    def reject_writes() -> tuple[Response, int] | None:
        if request.method not in ("GET", "HEAD"):
            return jsonify({"code": 403, "msg": "只读恢复模式禁止写入及执行任务"}), 403
        return None

    @app.after_request
    def no_store(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/health")
    def health() -> Response:
        return jsonify({"status": "ok", "mode": "recovery_read_only"})

    @app.get("/")
    def index() -> str:
        return render_template("recovery.html")

    @app.get("/api/recovery/plans")
    def plans() -> Response:
        return jsonify(_select("SELECT stock_code, status, plan_version_id, expires_at, plan_json "
                               "FROM trade_plan ORDER BY updated_at DESC LIMIT 100"))

    @app.get("/api/recovery/plans/<stock_code>/versions")
    def versions(stock_code: str) -> Response:
        return jsonify(_select("SELECT id, stock_code, execution_id, trace_id, confirmed_at, effective_until, "
                               "end_reason, body FROM trade_plan_version "
                               "WHERE stock_code=%s ORDER BY id DESC LIMIT 100", (stock_code,)))

    @app.get("/api/recovery/approvals")
    def approvals() -> Response:
        return jsonify(_select("SELECT execution_id, session_id, stock_code, state, expires_at, "
                               "plan_version_id, error_kind FROM trade_plan_approval "
                               "ORDER BY (state='pending') DESC, ready_at DESC LIMIT 100"))

    @app.get("/api/recovery/sessions")
    def sessions() -> Response:
        directory = root / "sessions"
        rows = []
        for path in directory.glob("*.jsonl"):
            if _ID.fullmatch(path.stem) and path.resolve().is_relative_to(directory):
                with path.open(encoding="utf-8") as stream:
                    meta = json.loads(next(stream))
                rows.append({"key": path.stem, "title": meta.get("title"), "updated_at": meta.get("updated_at")})
        return jsonify(sorted(rows, key=lambda row: str(row["updated_at"] or ""), reverse=True)[:100])

    @app.get("/api/recovery/sessions/<session_id>")
    def session(session_id: str) -> Response:
        directory = root / "sessions"
        path = directory / f"{session_id}.jsonl"
        if not _ID.fullmatch(session_id) or not path.resolve().is_relative_to(directory) or not path.is_file():
            abort(404)
        with path.open(encoding="utf-8") as stream:
            next(stream)
            rows = [json.loads(line) for line in stream if line.strip()]
        return jsonify([{key: row[key] for key in ("role", "content", "trace_id") if key in row}
                        for row in rows if row.get("role") in ("user", "assistant")])

    @app.get("/api/recovery/trace/<trace_id>")
    def trace(trace_id: str) -> Response:
        from client.infra.agent_observability import load_trace
        from client.infra.trace_tree import build_tree

        if not _ID.fullmatch(trace_id):
            abort(404)
        payload = load_trace(trace_id, directory=root / "trace", days=None)
        calls = _select("SELECT call_key, model, duration_ms, ttft_ms, input_tokens, output_tokens, "
                        "cached_tokens, reasoning_tokens, usage_missing, success, currency, pricing_status, "
                        "total_cost, called_at FROM agent_llm_call WHERE trace_id=%s ORDER BY called_at, id", (trace_id,))
        return jsonify({"trace": payload, "tree": build_tree(trace_id, events=payload["events"], llm_calls=calls)})

    @app.get("/api/recovery/evals")
    def evals() -> Response:
        rows = _select("SELECT since_at FROM agent_dashboard_state WHERE id=1")
        since = rows[0]["since_at"] if rows else None
        include_hidden = request.args.get("include_hidden") == "1"
        return jsonify({**report_history(offset=0, limit=50, directory=root / "reports",
                                         since=None if include_hidden else since),
                        "since": since, "include_hidden": include_hidden})

    @app.get("/api/recovery/evals/<report_file>/trials")
    def trials(report_file: str) -> Response:
        from client.services.eval_report import _select_report

        found = _select_report(root / "reports", report_file)
        if found is None:
            abort(404)
        return jsonify([{key: row.get(key) for key in ("case_id", "trial_index", "trace_id")}
                        for row in found[1].get("trials", [])])

    @app.get("/api/recovery/evals/<report_file>/trace/<trace_id>")
    def eval_trace(report_file: str, trace_id: str) -> Response:
        result = archived_trial(report_file, trace_id, directory=root / "reports")
        if result is None:
            abort(404)
        return jsonify(result)

    return app
