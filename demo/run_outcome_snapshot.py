"""采集真实快照，或用隔离的普通对话服务运行并归档评测。"""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from tests.eval import report, runner

_CN = ZoneInfo("Asia/Shanghai")
_CODES = ("600519.SH", "600036.SH")
_READ_ONLY = {"quote", "market", "news", "kline", "direct", "clarify", "trade_unsupported"}
_FAULTS = ("kline-timeout-once", "kline-timeout-always", "kline-wrong-symbol", "kline-unregistered", "analysis-wrong-draft")


def capture(path: Path, base_url: str) -> None:
    """固定 QMT 交易日数据和 MySQL 中已入库的公开新闻。"""
    import requests
    from client.services import stock_mention
    from client.services.qmt_shared_source import QmtSharedSource
    from client.tools.deps import _get_source

    QmtSharedSource.start_auto_inject = lambda self: None

    def read(route: str, **params: Any) -> dict[str, Any]:
        response = requests.get(f"{base_url.rstrip('/')}/api/local/market/{route}",
                                params=params, timeout=20)
        response.raise_for_status()
        body = response.json()
        if body["code"] != 200 or not isinstance(body.get("data"), dict):
            raise ValueError(f"{route} 未返回真实数据")
        return body["data"]

    started = datetime.now(_CN)
    source = _get_source()
    quotes = {code: source.get_realtime_quote(code) for code in _CODES}
    kline = source.get_kline(_CODES[0], period="1d", count=5)
    from client.services.stock_indicator_views import group_arguments
    from client.services.stock_indicators import fin_base_stock_indicator_query
    indicator_reads = []
    for code in _CODES:
        bars = group_arguments("kline", code, count=5)["requests"][0]
        queries = [group_arguments("quote", code), {"requests": [bars]}, {"requests": [{**bars, "price_basis": "raw"}]}]
        for field in ("last_price", "change_pct"):
            queries.append({"requests": [{"symbols": [code], "metrics": [field], "time": {"mode": "latest"}, "price_basis": "raw"}]})
        for query in queries:
            indicator_reads.append({"args": query, "value": fin_base_stock_indicator_query(**query)})
    overview = source.get_market_overview()
    limit = source.get_limit_up_down_stats()
    news = read("news", code=_CODES[0], page=1, page_size=3)
    refresh = read("news/fetch", code=_CODES[0])
    news["items"] = [{key: row[key] for key in ("stock_code", "title", "source", "url", "publish_time", "fetched_at")}
                     for row in news["items"]]
    texts = [case["input"] for case in runner.load_json(runner.OUTCOME_CASES_PATH)["cases"]]
    names = {name: code for name, code in stock_mention._ensure_name_index().items()
             if any(name in line for line in texts)}
    finished = datetime.now(_CN)
    if (finished.date() != started.date()
            or any(not quote or quote["code"] != code or quote["last_price"] <= 0
                   or not quote["as_of"].startswith(started.date().isoformat())
                   for code, quote in quotes.items())
            or not kline or kline["dates"][-1] != started.strftime("%Y%m%d")
            or any(len(kline[key]) != 5 for key in ("dates", "open", "high", "low", "close"))
            or not overview or not overview["indices"] or not overview["breadth"]["total_stocks"]
            or not limit or len(news["items"]) != 3
            or any(not all(row.values()) or row["stock_code"] != _CODES[0] for row in news["items"])
            or {names.get("贵州茅台"), names.get("招商银行")} != set(_CODES)):
        raise ValueError("真实输入的交易日、字段或条数不完整，未写快照")
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    report.write_json(path, {
        "schema_version": 1, "captured_from": started.isoformat(), "captured_at": finished.isoformat(),
        "market_source": type(source).__name__, "news_source": "MySQL 已入库新闻；未执行外部刷新",
        "indicator_reads": indicator_reads, "quotes": quotes, "kline": kline, "overview": overview, "limit_up_down": limit,
        "news": news, "news_refresh": refresh, "stock_names": names,
    })
    print(f"已固定真实数据：{path}；sha256:{sha256(path.read_bytes()).hexdigest()}", flush=True)


class SnapshotSource:
    """按真实入参读取固定快照；没有采集的查询直接报错。"""

    def __init__(self, data: dict[str, Any], fault: str | None = None) -> None:
        self.data = data
        self.fault = fault
        self._timed_out: set[str] = set()
        self._lock = Lock()

    def check_connection(self) -> bool:
        """快照已装载时，允许报价读取器访问本地批量接口。"""
        return bool(self.data["quotes"])

    def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict[str, Any]]:
        """沿用报价读取器的批量契约，只返回已采集的原始行情。"""
        return {code: self.get_realtime_quote(code) for code in codes}

    def get_realtime_quote(self, code: str) -> dict[str, Any]:
        return deepcopy(self.data["quotes"][code])

    def get_kline(self, code: str, period: str, count: int) -> dict[str, Any]:
        result = self.data["kline"]
        if (code, period, count) != (result["code"], result["period"], len(result["dates"])):
            raise LookupError(f"快照未采集 K 线查询：{code} / {period} / {count}")
        self.check_kline_fault()
        if self.fault == "kline-wrong-symbol":
            return {**deepcopy(result), "code": "600036.SH"}
        return deepcopy(result)

    def check_kline_fault(self) -> None:
        """按当前 Trace 注入一次或持续的 K 线源超时。"""
        if self.fault == "kline-timeout-once":
            from client.infra.execution_evidence import current_run
            run = current_run()
            if run is None:
                raise RuntimeError("首次超时注入缺少所属 Trace")
            with self._lock:
                if run.trace_id not in self._timed_out:
                    self._timed_out.add(run.trace_id)
                    raise TimeoutError("评测注入的首次 K 线读取超时")
        if self.fault == "kline-timeout-always":
            raise TimeoutError("评测注入的持续 K 线读取超时")

    def get_market_overview(self) -> dict[str, Any]:
        return deepcopy(self.data["overview"])

    def get_limit_up_down_stats(self) -> dict[str, Any]:
        return deepcopy(self.data["limit_up_down"])

    def query_stock_news(self, code: str, page: int = 1, page_size: int = 10) -> dict[str, Any]:
        result = self.data["news"]
        if (code, page, page_size) != (_CODES[0], result["page"], result["page_size"]):
            raise LookupError(f"快照未采集新闻查询：{code} / {page} / {page_size}")
        restored = deepcopy(result)
        # 第一版快照固定采集单股分页，条目没有保留 SQL 已验证的归属字段。
        for item in restored["items"]:
            item.setdefault("stock_code", _CODES[0])
        return restored

    def news_refresh(self, code: str, *, wait_seconds: float = 0) -> dict[str, Any]:
        if code != _CODES[0]:
            raise LookupError(f"快照未采集新闻状态：{code}")
        return deepcopy(self.data["news_refresh"])


@contextmanager
def evidence_recovery_probe(mode: str | None, archive: Path) -> Iterator[None]:
    """在隔离进程的真实事务边界注入一次故障，保留每条事件的标识和健康计数。"""
    from client.infra.execution_evidence import capture_config, write_health
    from client.services import execution_evidence_storage as store

    write, prepared, lookup = store.write_event, store.EventCommit.prepared, store.EventCommit.read_committed
    cutoff: ContextVar[float | None] = ContextVar("eval_commit_deadline", default=None)
    injected: dict[str, dict[str, str]] = {}
    acknowledged: dict[str, Event] = {}
    lock = Lock()
    before = write_health()
    confirmation_seconds = capture_config().commit_confirmation_ms / 1000

    def readback(commit: store.EventCommit, deadline: float) -> store.Receipt:
        receipt = lookup(commit, deadline)
        with lock:
            if commit.event_id in acknowledged:
                acknowledged[commit.event_id].set()
        return receipt

    def prepare(commit: store.EventCommit, receipt: store.Receipt) -> store.Receipt:
        deadline = cutoff.get()
        if deadline is not None:
            sleep(max(0.0, deadline - monotonic()) + 0.05)
        return prepared(commit, receipt)

    def submit(trace_id: str, principal: str, kind: str, **kwargs: Any) -> store.Receipt:
        tool_result = getattr(kwargs.get("payload"), "label", None) == "raw_tool_result"
        target = kind == "chat.input" or (mode != "precommit-timeout" and (kind == "trace.finished" or tool_result))
        with lock:
            event_id = kwargs["event_id"]
            inject = target and event_id not in injected
            if inject:
                injected[event_id] = {"trace_id": trace_id, "event": "raw_tool_result" if tool_result else kind}
                if mode in {"late-ack", "lost-ack"}:
                    acknowledged[event_id] = Event()
        token = cutoff.set(kwargs["deadline"] if inject and mode == "precommit-timeout" else None)
        try:
            receipt = write(trace_id, principal, kind, **kwargs)
        finally:
            cutoff.reset(token)
        if inject and mode == "lost-ack":
            raise ConnectionResetError("隔离测评在真实事务提交后丢弃写入回执")
        if inject and mode == "late-ack":
            # 让原工作线程一直持有回执，直到独立连接真正读回该笔提交。
            if not acknowledged[event_id].wait(max(0.0, kwargs["deadline"] - monotonic()) + confirmation_seconds + 0.5):
                raise TimeoutError("隔离测评未观察到该事件的独立提交确认")
        return receipt

    try:
        if mode:
            with (patch.object(store, "write_event", submit), patch.object(store.EventCommit, "prepared", prepare),
                  patch.object(store.EventCommit, "read_committed", readback)):
                yield
        else:
            yield
    finally:
        after = write_health()
        counts = {key: after[key] - before[key] for key in
                  ("write_retries", "recovered_commits", "write_failures", "integrity_failures", "duplicate_events")}
        confirmed = [event_id for event_id, ready in acknowledged.items() if ready.is_set()]
        report.write_json(archive / "storage-health.json", {"mode": mode, "counts": counts, "injected": injected,
                                                            "confirmed_by_readback": confirmed})
    if mode and (not injected or len(confirmed) != len(acknowledged)
                 or (mode == "precommit-timeout" and counts["write_retries"] < len(injected))):
        raise RuntimeError("隔离故障没有全部经过声明的恢复路径，详见 storage-health.json")


def evaluate(path: Path | None, report_dir: Path, args: list[str], *, at_capture: bool = False,
             fault: str | None = None, evidence_fault: str | None = None) -> int:
    """使用普通聊天路由，按运行保留会话及追踪；可选择固定快照数据。"""
    from flask import Flask, jsonify, request
    from opentelemetry.sdk.trace import TracerProvider
    from werkzeug.serving import make_server

    if os.environ.get("QTRADER_SQL_DB") != "QTrader_test":
        raise RuntimeError("评测须将 QTRADER_SQL_DB 指定为 QTrader_test")
    if fault and (not at_capture or path is None or fault not in _FAULTS):
        raise ValueError("故障注入只允许在有明确采集时钟的隔离快照运行")
    if evidence_fault and (not at_capture or path is None or evidence_fault not in {"precommit-timeout", "late-ack", "lost-ack"}):
        raise ValueError("证据故障只允许在采集时点的隔离快照运行")
    raw = path.read_bytes() if path is not None else None

    from client.app import agent, chat_api
    from client.app.observability_api import observability_bp
    from client.infra import agent_observability, metrics, tracing
    from client.services import chat_subtasks, market_cache, news_refresh, news_storage, readonly_quotes, stock_mention
    from client.services.qmt_shared_source import QmtSharedSource
    from client.tools import market_tools, query_freshness
    QmtSharedSource.start_auto_inject = lambda self: None

    if raw is not None:
        snapshot = json.loads(raw)
        if snapshot.get("schema_version") != 1:
            raise ValueError("不支持的真实数据快照版本")
        source = SnapshotSource(snapshot, fault)
        market_tools._get_source = lambda: source
        if at_capture:
            clock = datetime.fromisoformat(snapshot["captured_at"])
            if clock.utcoffset() is None:
                raise ValueError("快照采集时刻缺少时区")
            query_freshness.now_beijing = lambda: clock
            chat_subtasks.now_beijing = query_freshness.now_beijing
        readonly_quotes.quote_reader = readonly_quotes.QuoteReader((), clock=query_freshness.now_beijing)

        def missing_overview(trade_date: str) -> dict[str, Any]:
            """快照未收录的历史概览不能从当前数据库补入。"""
            return {"error": f"快照未收录该日期的大盘概览：{trade_date}", "reason_code": "market_overview_unavailable"}

        market_cache.read_overview_history = missing_overview
        news_refresh.request_stock_news_refresh = source.news_refresh
        news_refresh.stock_news_refresh_status = source.news_refresh
        news_storage.query_stock_news = source.query_stock_news
        stock_mention._name_index = snapshot["stock_names"]
        call_tool = chat_subtasks.call_tool

        def captured_tool(name: str, **kwargs: Any) -> Any:
            """补查同样受快照约束，不向未采集的数据源发出请求。"""
            if name == "fin_base_stock_indicator_query":
                from client.services.stock_indicators import IndicatorInput, summarize
                groups = IndicatorInput.model_validate({"requests": kwargs["requests"]}).requests
                results = []
                for index, group in enumerate(groups):
                    target = group.model_dump(exclude={"metrics","symbols"}, exclude_none=True)
                    for code in group.symbols:
                        match = None
                        for entry in snapshot.get("indicator_reads", []):
                            stored, = IndicatorInput.model_validate(entry["args"]).requests
                            if (stored.symbols == [code] and set(group.metrics) <= set(stored.metrics)
                                and stored.model_dump(exclude={"metrics","symbols"}, exclude_none=True) == target
                                and not kwargs.get("local_only") and not kwargs.get("snapshot_only")):
                                match = {r["metric"]:r for r in entry["value"]["results"] if r["symbol"] == code}
                                break
                        if match is None or not all(field in match for field in group.metrics):
                            return {"error": "快照未收录该组证券、来源、字段和日期。", "reason_code": "snapshot_tool_unavailable"}
                        if group.time.mode in {"last_n_sessions","last_n_bars","range","on_date"}:
                            source.check_kline_fault()
                            if fault == "kline-wrong-symbol":
                                return {"error": "日线标的不匹配", "reason_code": "indicator_scope_mismatch"}
                        results.extend({**deepcopy(match[field]), "request_index":index} for field in group.metrics)
                return query_freshness.qualify(name, kwargs, {"status":summarize(results), "results":results})
            if name not in {"get_market_overview", "get_stock_news"}:
                return {"error": "快照未收录这项资料。", "reason_code": "snapshot_tool_unavailable"}
            return call_tool(name, **kwargs)

        chat_subtasks.call_tool = captured_tool
        if fault == "analysis-wrong-draft":
            from client.infra import execution_evidence
            from client.services.chat_analysis import AnalysisAnswer
            request_model = chat_subtasks._request

            async def inject_draft(payload: dict[str, Any], instructions: str, schema: Any = None, **options: Any) -> Any:
                """在真实首稿与独立审核之间注入一个错误价格，保留原始模型输出和证据引用。"""
                result = await request_model(payload, instructions, schema, **options)
                if (schema is AnalysisAnswer and options.get("stage_name") in (None, "analysis_answer")
                        and "待修订的答复" not in payload and result.findings):
                    finding = result.findings[0].model_copy(update={"text": "最后一个交易日的收盘价是 9999.99 元。"})
                    execution_evidence.record("evaluation.fault_injected", data={"fault": fault})
                    return result.model_copy(update={"findings": [finding]})
                return result

            chat_subtasks._request = inject_draft
    chat_api._auto_archive_enabled = lambda: False
    chat_api._build_memory_context_if_enabled = lambda message: ""

    plan_turn = chat_subtasks.plan_turn

    async def read_only_plan(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        plan = await plan_turn(*args, **kwargs)
        def allowed(task: chat_subtasks.Task) -> bool:
            """只允许原有只读查询及取证范围受限的快照分析。"""
            if task.kind in _READ_ONLY:
                return True
            analysis = task.analysis
            return bool(at_capture and task.kind == "analysis" and analysis and not analysis.holdings
                        and not analysis.specialist and not task.bound_private
                        and analysis.read_kinds <= {"quote", "market", "news", "kline"})

        if any(not allowed(task) for task in plan.tasks):
            raise ValueError("评测隔离进程只允许读取行情、新闻或不调用工具的任务")
        return plan

    chat_subtasks.plan_turn = read_only_plan
    load_config = agent_observability._load_config
    using_execution_evidence = any(flag.split("=", 1)[0] == "--execution-evidence-version" for flag in args)
    if not load_config()["jsonl"] and not using_execution_evidence:
        raise RuntimeError("当前配置未启用 JSONL 链路")
    archive = report_dir.resolve() / "archives" / uuid4().hex
    archive.mkdir(parents=True, exist_ok=False)
    chat_api._SESSION_DIR = archive / "sessions"
    agent_observability._load_config = lambda: {**load_config(), "dir": str(archive / "trace")}
    tracing._tracer = TracerProvider().get_tracer("qtrader-eval")
    tracing._initialized = True
    if not metrics.setup_metrics() or not agent_observability.install() or agent.get_agent() is None:
        raise RuntimeError("评测观测或真实模型初始化失败")
    if fault == "kline-unregistered":
        from client.tools import manager
        # 仅在本次回放的独立进程移除工具，使真实注册检查和派发均可验证。
        manager._actions.pop("fin_base_stock_indicator_query")

    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")

    @app.before_request
    def reject_public_web_command() -> Any:
        """公网命令绕过模型路由，隔离服务在入口拒绝它。"""
        body = request.get_json(silent=True)
        message = body.get("message") if isinstance(body, dict) else None
        if isinstance(message, str) and chat_subtasks.explicit_web_query(message):
            return jsonify({"error": "隔离评测不允许公网搜索命令"}), 400
        return None

    dataset = ["--dataset-id", f"sha256:{sha256(raw).hexdigest()}" + ("@capture" if at_capture else "")] if raw is not None else []
    if evidence_fault:
        dataset[1] += f"@evidence={evidence_fault}"
    if fault:
        dataset[1] += f"@fault={fault}"
    with make_server("127.0.0.1", 0, app, threaded=True) as server:
        app.config["EXECUTION_EVIDENCE_PORTS"] = (server.server_port, server.server_port)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with evidence_recovery_probe(evidence_fault, archive):
                code = runner.main([*args, *dataset, "--suite", "outcomes", "--live",
                                    "--report", str(report_dir),
                                    "--base-url", f"http://127.0.0.1:{server.server_port}"], archive_dir=archive)
        finally:
            server.shutdown()
            worker.join()
    if path is not None and path.read_bytes() != raw:
        raise RuntimeError("回放过程中快照发生变化")
    return code


def main() -> int:
    """采集和回放分别在独立进程执行。"""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    collect = modes.add_parser("capture", help="采集当前真实只读输入")
    collect.add_argument("snapshot", type=Path)
    collect.add_argument("--market-url", default="http://127.0.0.1:5858")
    live = modes.add_parser("live", help="用真实数据执行普通对话评测并保留会话")
    live.add_argument("--report", type=Path, default=runner.REPORTS_DIR)
    play = modes.add_parser("replay", help="用快照执行普通对话评测并保留会话")
    play.add_argument("snapshot", type=Path)
    play.add_argument("--at-capture", action="store_true", help="将行情校时与路由日期固定到快照采集时刻")
    play.add_argument("--fault", choices=_FAULTS, help="在独立快照进程注入指定的工具故障")
    play.add_argument("--evidence-fault", choices=("precommit-timeout", "late-ack", "lost-ack"),
                      help="在真实证据事务提交前或回执阶段注入故障")
    play.add_argument("--report", type=Path, default=runner.REPORTS_DIR)
    args, extra = parser.parse_known_args()
    if args.mode == "capture":
        if extra:
            parser.error("采集不接受额外参数")
        capture(args.snapshot, args.market_url)
        return 0
    if any(flag.split("=", 1)[0] in {"--write-baseline", "--dataset-id", "--base-url", "--suite"}
           for flag in extra):
        parser.error("评测由隔离服务执行；正式基线须在核验候选报告后发布")
    return evaluate(getattr(args, "snapshot", None), args.report, extra,
                    at_capture=getattr(args, "at_capture", False), fault=getattr(args, "fault", None),
                    evidence_fault=getattr(args, "evidence_fault", None))


if __name__ == "__main__":
    raise SystemExit(main())
