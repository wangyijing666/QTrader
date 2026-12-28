"""用同一份可查询的公开行情归档比较 118 号契约的新旧普通聊天链路。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from random import SystemRandom
import subprocess
import sys
from threading import Thread
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests/eval/cases/autonomous_evidence_118.json"
PUBLIC = {"get_sector", "fetch_concept_history", "get_public_daily_closes", "read_benchmark_market", "fin_base_stock_indicator_query",
          "get_market_overview", "get_stock_news", "get_intraday_data", "get_report_data",
          "get_macro_indicators", "query_plan_disclosures", "get_sector_rotation", "get_post_market_review",
          "search_deepseek_news"}


def save(path: Path, value: Any) -> None:
    """完整写好再替换，避免中断留下半份试次。"""
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def read_data(url: str, **params: Any) -> Any:
    """读取本机只读归档接口。"""
    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    return response.json()["data"]


def payload(url: str) -> Any:
    """校验归档分块完整性后重建工具的真实输入或输出。"""
    parts = []
    index = 0
    while True:
        chunk = read_data(url, chunk=index)
        if not chunk["capture_complete"] or chunk["producer_complete"] is False or chunk["original_bytes"] != chunk["stored_bytes"]:
            raise ValueError("公开工具的源载荷未完整归档")
        parts.append(chunk["text"])
        if chunk["next_chunk"] is None:
            break
        index = chunk["next_chunk"]
    body = "".join(parts)
    if sha256(body.encode("utf-8")).hexdigest() != chunk["sha256"]:
        raise ValueError("归档内容指纹不符")
    return json.loads(body)


def capture(folder: Path, base_url: str, traces: list[str]) -> None:
    """只封存已点名的公开问答对应的实际只读调用，失败也原样保留。"""
    target = folder / "public-snapshot.json"
    if target.exists():
        raise FileExistsError(target)
    rows = []
    cutoff = datetime.fromisoformat(json.loads(CASES.read_text(encoding="utf-8"))["clock"])
    for trace in traces:
        url = f"{base_url}/api/local/observability/executions/{trace}"
        for span in read_data(url + "/spans", limit=500)["items"]:
            if span["kind"] != "tool" or span["name"] not in PUBLIC or not span["output_payload_id"]:
                continue
            if datetime.fromisoformat(span["finished_at"]) > cutoff:
                continue
            args = payload(f"{url}/payloads/{span['input_payload_id']}")
            value = payload(f"{url}/payloads/{span['output_payload_id']}")
            rows.append({"name": span["name"], "args": args, "value": value, "trace": trace, "time": span["finished_at"]})
    if not rows or not any(r["name"] == "fetch_concept_history" and r["value"].get("error") for r in rows):
        raise ValueError("快照未覆盖 CPO 收盘序列读取失败")
    save(target, sorted(rows, key=lambda r: r["time"], reverse=True))
    print(f"封存 {len(rows)} 次实际读取。", flush=True)


class PublicSnapshot:
    """按工具、对象、区间与来源视图提供真实归档，查询顺序由被测版本自己选择。"""

    def __init__(self, path: Path) -> None:
        self.rows = json.loads(path.read_text(encoding="utf-8"))

    def read(self, name: str, **arguments: Any) -> dict[str, Any]:
        """对明确可裁剪的收盘序列按根数取值，其他能力按原查询参数匹配。"""
        defaults = {"trade_date": "", "start_date": "", "view": "auto", "top_n": 20,
                    "daily_count": 20, "page": 1, "page_size": 10, "indexed_only": False}
        def key(args: dict[str, Any]) -> dict[str, Any]:
            return {k: v for k, v in args.items() if k not in defaults or v != defaults[k]}

        candidates = [r for r in self.rows if r["name"] == name]
        args = key(arguments)
        for row in candidates:
            if key(row["args"]) == args:
                return deepcopy(row["value"])
        if name == "get_market_overview" and set(args) == {"trade_date"}:
            # 正常工具对同交易日返回最近快照原件；工具、来源、时点和涨跌停附件须一致。
            for row in candidates:
                if key(row["args"]):
                    continue
                overview = (row["value"].get("data") or {}).get("overview") or {}
                if (overview.get("dated") or overview).get("as_of") == args["trade_date"]:
                    return deepcopy(row["value"])
        if name == "get_stock_news" and arguments.get("indexed_only") and int(arguments.get("page", 1)) == 1:
            # 已入库的真实新闻可按条数裁剪，未经确认的入库时间不能用于当时的目录。
            size = int(arguments.get("page_size", 10))
            for row in candidates:
                if row["args"].get("code") != arguments.get("code") or row["args"].get("page", 1) != 1:
                    continue
                data = row["value"].get("data") or {}
                records = data.get("items") or []
                if not records or size > len(records):
                    continue
                captured = datetime.fromisoformat(row["time"])
                good = all(item.get("id") and item.get("fetched_at") and
                           datetime.fromisoformat(item["fetched_at"]).replace(tzinfo=timezone(timedelta(hours=8))) <= captured
                           for item in records[:size])
                if good:
                    return deepcopy({**row["value"], "data": {**{k: v for k, v in data.items() if k != "refresh"},
                                                             "page_size": size, "items": records[:size]}})
        if name == "get_sector" and args.get("view") == "daily_only":
            archived = self.read(name, **{**arguments, "view": "index_daily"})
            data = archived.get("data") or {}
            identity = {k: archived[k] for k in ("matched_focus", "concept_identity") if k in archived}
            if not data.get("daily"):
                return {**identity, "error": archived.get("error") or data.get("daily_gap") or "没有已归档的板块日线",
                        "reason_code": archived.get("reason_code") or data.get("daily_reason") or "sector_no_quotes"}
            last = data["daily"][-1]
            return {**identity, "as_of": last["date"], "source": archived.get("source"), "data": {
                **{k: data[k] for k in ("code", "name", "type", "daily", "daily_includes_open_session") if k in data},
                **{k: last[k] for k in ("close", "amount", "change_pct") if k in last},
                "as_of": last["date"], "price_basis": "盘中日线" if data.get("daily_includes_open_session") else "收盘日线"}}
        if name == "get_sector" and args.get("view") == "snapshot":
            # 新只读视图只暴露归档中原本就是同日快照的字段，两版使用相同的资料。
            for row in candidates:
                value = row["value"]
                data = value.get("data") or {}
                if not isinstance(data, dict) or value.get("source") != "eastmoney" or "快照" not in data.get("price_basis", ""):
                    continue
                if args.get("sector_name") not in {row["args"].get("sector_name"), data.get("code"), data.get("name")}:
                    continue
                if args.get("trade_date") and args["trade_date"] != str(data.get("as_of", ""))[:10]:
                    continue
                result = deepcopy(value)
                result["data"] = {key: v for key, v in result["data"].items()
                                  if key not in {"daily", "daily_reason", "daily_gap", "daily_includes_open_session", "history_read_via"}}
                return result
        if name == "read_benchmark_market" and arguments.get("kind") == "kline":
            count = int(arguments.get("count", 100))
            for row in candidates:
                prior = row["args"]
                data = row["value"].get("data") or {}
                dates = data.get("dates") or []
                if (arguments.get("code") == prior.get("code") and arguments.get("period", "1d") == prior.get("period", "1d")
                        and dates and int(prior.get("count", 100)) >= count):
                    result = deepcopy(row["value"])
                    result["data"].update({k: v[-count:] for k, v in data.items() if isinstance(v, list) and len(v) == len(dates)})
                    return result
        return {"error": "该参数范围内没有收录可核对的真实快照。", "reason_code": "snapshot_unavailable"}


def trial_record(base_url: str, reply: dict[str, Any]) -> dict[str, Any]:
    """保留网页已交付的响应，执行档案与历史回读单独记录核验错误。"""
    trace, session = reply.get("trace_id"), reply.get("session_id")
    row = {"text": reply["final_text"], "duration_ms": reply["duration_ms"], "trace": trace,
           "session": session, "outcomes": reply.get("outcomes"), "tools": reply.get("tool_calls"),
           "reason": reply["done_reason"], "error": reply.get("execution_error"), "calls": None,
           "first_visible_ms": reply.get("first_visible_ms"), "first_answer_ms": reply.get("first_answer_ms"),
           "stats": reply.get("stats"), "presentation": reply.get("presentation")}
    errors = {}
    if trace:
        try:
            row["calls"] = read_data(f"{base_url}/api/local/observability/executions/{trace}").get("calls")
        except (requests.RequestException, ValueError, KeyError) as exc:
            errors["trace"] = str(exc)
    if trace and session and not row["error"]:
        try:
            history = read_data(f"{base_url}/api/agent/sessions/{session}/messages")
            saved = next((entry for entry in history if entry.get("role") == "assistant" and entry.get("trace_id") == trace), {})
            row["history_matches"] = (saved.get("content") == row["text"]
                                      and (saved.get("completion") or {}).get("presentation") == row["presentation"])
        except (requests.RequestException, ValueError, KeyError) as exc:
            errors["history"] = str(exc)
    if errors:
        row["verification_errors"] = errors
    return row


def run(folder: Path, source_root: Path, label: str, workers: int, groups: list[str], *, live_smoke: bool = False) -> None:
    """用选定版本的正常 SSE 入口运行，模型配置相同，只读工具只能读取冻结资料。"""
    if os.getenv("QTRADER_SQL_DB") != "QTrader_test":
        raise ValueError("回放须使用 QTrader_test")
    from dotenv import dotenv_values
    for key, value in dotenv_values(ROOT / "qmt_collect/.env").items():
        if key in {"QTRADER_SQL_HOST", "QTRADER_SQL_PORT", "QTRADER_SQL_USER", "QTRADER_SQL_PASSWORD"} and value:
            os.environ.setdefault(key, value)
    sys.path.insert(0, str(source_root.resolve()))
    from flask import Flask
    from werkzeug.serving import make_server
    from client.services import app_config
    from client.app import agent, chat_api
    from client.app.observability_api import observability_bp
    from client.services import chat_subtasks
    from client.tools import query_freshness
    from client.infra import agent_observability, metrics
    from tests.eval.runner import _request_live

    app_config._SETTINGS_PATH = agent.SETTINGS_PATH = ROOT / "client/settings.yaml"
    model_cfg = app_config._SETTINGS_PATH
    dataset = json.loads(CASES.read_text(encoding="utf-8"))
    clock = datetime.fromisoformat(dataset["clock"])
    if live_smoke:
        if not label.startswith("live-smoke"):
            raise ValueError("实时只读取证使用独立的 live-smoke 目录")
        day = clock.date().isoformat()
        questions = [f"截至{day}收盘，CPO板块走势如何，后续几天能判断吗？",
                     f"比较银行板块和沪深300从2026-11-27至{day}的收盘收益。",
                     "仅用本地数据查600036.SH最近一笔报价，说明数据时点。"]
        dataset = {"repeats": 1, "cases": [{"id": f"L{i:02}", "question": q, "group": "regression"}
                                          for i, q in enumerate(questions, 1)]}
    trial_dir = folder / label
    trial_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = folder / "public-snapshot.json"
    snapshot = PublicSnapshot(snapshot_path)
    metadata = {name: sha256(path.read_bytes()).hexdigest() for name, path in
                {"snapshot": snapshot_path, "questions": CASES, "settings": model_cfg,
                 "analysis": source_root / "client/services/chat_analysis.py", "execution": source_root / "client/services/chat_subtasks.py",
                 "routing_prompt": source_root / "client/prompts/chat_task_plan.yaml",
                 "answer_prompt": source_root / "client/prompts/chat_analysis.yaml"}.items()}
    for module in ("chat_fact_summary.py", "chat_market_readout.py"):
        source = source_root / "client/services" / module
        if source.is_file():
            metadata[module] = sha256(source.read_bytes()).hexdigest()
    manifest = trial_dir / "manifest.json"
    if live_smoke:
        metadata["mode"] = "live_sources"
    if manifest.exists() and json.loads(manifest.read_text(encoding="utf-8")) != metadata:
        raise ValueError("版本或资料指纹已变化，需要独立的试验目录")
    save(manifest, metadata)
    if live_smoke:
        original_tool = chat_subtasks.call_tool
        def public_read(name: str, **kwargs: Any) -> dict[str, Any]:
            if name not in PUBLIC:
                raise ValueError("实测范围限已登记的公开只读能力")
            return original_tool(name, **kwargs)
        chat_subtasks.call_tool = public_read
    else:
        query_freshness.now_beijing = chat_subtasks.now_beijing = lambda: clock
        chat_subtasks.call_tool = snapshot.read
    chat_api._auto_archive_enabled = lambda: False
    chat_api._build_memory_context_if_enabled = lambda message: ""
    chat_api._SESSION_DIR = trial_dir / "sessions"
    original_route = chat_subtasks.plan_turn

    async def route(*args: Any, **kwargs: Any) -> chat_subtasks.TurnPlan:
        plan = await original_route(*args, **kwargs)
        for task in plan.tasks:
            if (task.kind not in {"analysis", "quote", "market", "kline", "direct", "clarify", "news", "report_index", "disclosure", "post_market_review", "sector_rotation"}
                    or task.analysis and task.analysis.holdings or task.bound_private):
                raise ValueError("公开快照评测不允许私有或写入任务")
        return plan

    chat_subtasks.plan_turn = route
    if not metrics.setup_metrics() or not agent_observability.install() or agent.get_agent() is None:
        raise RuntimeError("真实模型或观测初始化失败")
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    with make_server("127.0.0.1", 0, app, threaded=True) as server:
        app.config["EXECUTION_EVIDENCE_PORTS"] = (server.server_port, server.server_port)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        def trial(case: dict[str, Any], repeat: int) -> None:
            path = trial_dir / f"{case['id']}-{repeat}.json"
            if path.is_file():
                return
            try:
                reply = _request_live(case["question"], base_url=url, session_id=None)
            except Exception as exc:
                row = {"error": str(exc), "text": ""}
            else:
                row = trial_record(url, reply)
            save(path, {**case, "trial": repeat, **row})
            print(path.name, row.get("reason") or "失败", flush=True)
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                jobs = [pool.submit(trial, case, repeat) for repeat in range(1, dataset["repeats"] + 1)
                        for case in dataset["cases"] if case["group"] in groups]
                for job in as_completed(jobs):
                    job.result()
        finally:
            server.shutdown()
            worker.join()


def blind(folder: Path, old: str, new: str) -> None:
    """生成匿名对照，答案和失败试次均保留。评审填完偏好后再对照版本键。"""
    if (folder / "blind-review.json").exists() or (folder / "blind-key.json").exists():
        raise FileExistsError("已有评审材料，请保留已填写的记录。")
    manifests = [json.loads((folder / version / "manifest.json").read_text(encoding="utf-8")) for version in (old, new)]
    for field in ("snapshot", "questions", "settings"):
        if not manifests[0].get(field) or manifests[0][field] != manifests[1].get(field):
            raise ValueError(f"两个版本的 {field} 指纹不一致，无法配对")
    if (manifests[0]["questions"] != sha256(CASES.read_bytes()).hexdigest()
            or manifests[0]["snapshot"] != sha256((folder / "public-snapshot.json").read_bytes()).hexdigest()):
        raise ValueError("当前评测材料与运行时冻结的资料不一致")
    random = SystemRandom()
    rows, keys = [], []
    definition = json.loads(CASES.read_text(encoding="utf-8"))
    for case in definition["cases"]:
        for repeat in range(1, definition["repeats"] + 1):
            trial_id = f"{case['id']}-{repeat}"
            pair = [json.loads((folder / version / f"{trial_id}.json").read_text(encoding="utf-8")) for version in (old, new)]
            if any(row["question"] != case["question"] or row["trial"] != repeat or row["group"] != case["group"] for row in pair):
                raise ValueError(f"{trial_id} 的题目或试次不一致")
            swap = random.randrange(2)
            a, b = pair[swap], pair[1-swap]
            rows.append({"id": trial_id, "group": case["group"], "question": case["question"], "A": a["text"], "B": b["text"],
                         "errors": {"A": a.get("error"), "B": b.get("error")},
                         "scores": dict.fromkeys(("回答原问", "证据支撑", "遵守范围", "首屏可读"), ""),
                         "hard_errors": {"A": None, "B": None}, "preference": "", "reason": ""})
            keys.append({"id": trial_id, "A": (old, new)[swap], "B": (old, new)[1-swap]})
    save(folder / "blind-review.json", rows)
    save(folder / "blind-key.json", keys)


def score(folder: Path, new: str, ballot: Path | None = None) -> dict[str, Any]:
    """按冻结门槛统计人工裁决。未评、平局、不可比和关键错误分别计数。"""
    def load(name: str) -> Any:
        return json.loads((folder / name).read_text(encoding="utf-8"))
    definition = json.loads(CASES.read_text(encoding="utf-8"))
    original = load("blind-review.json")
    reviews = json.loads(ballot.read_text(encoding="utf-8")) if ballot else original
    keys = {row["id"]: row for row in load("blind-key.json")}
    expected = {f"{case['id']}-{n}": case["group"] for case in definition["cases"] for n in range(1, definition["repeats"] + 1)}
    if len(reviews) != len(expected) or {row["id"] for row in reviews} != expected.keys() or keys.keys() != expected.keys():
        raise ValueError("评审必须覆盖全部问题和试次，各记录恰好一次")
    if ballot:
        sealed = {row["id"]: row for row in original}
        for row in reviews:
            if any(row.get(field) != sealed[row["id"]].get(field) for field in ("group", "question", "A", "B")):
                raise ValueError("导出的选票与本批匿名问题或答复不一致")
    votes: dict[str, Counter[str]] = defaultdict(Counter)
    pending, hard, incomparable = [], [], []
    for row in reviews:
        trial = row["id"]
        labels = keys[trial]
        if new not in (labels["A"], labels["B"]):
            raise ValueError("评审密钥与候选版本不匹配")
        chosen = row.get("preference")
        defects = row.get("hard_errors", {})
        scores = row.get("scores", {})
        if (not all(isinstance(defects.get(k), list) for k in ("A", "B"))
                or chosen not in {"A", "B", "平", "不可比"} or not str(row.get("reason") or "").strip()
                or any(scores.get(dim) not in {"A", "B", "平", "不可比"} for dim in ("回答原问", "证据支撑", "遵守范围", "首屏可读"))):
            pending.append(trial)
            continue
        side = "A" if labels["A"] == new else "B"
        if defects[side]:
            hard.append({"trial": trial, "errors": defects[side]})
        if chosen == "不可比":
            incomparable.append(trial)
        if expected[trial] == "holdout":
            votes[trial.split("-")[0]]["新版" if chosen == side else "旧版" if chosen in {"A", "B"} else "平"] += 1
    results = {key: ("新版" if counts["新版"] >= 2 else "旧版" if counts["旧版"] >= 2 else "平")
               for key, counts in votes.items() if counts.total() == definition["repeats"]}
    passed = not pending and not hard and sum(v == "新版" for v in results.values()) >= definition["holdout_wins"]
    return {"status": "待人工评审" if pending else "通过" if passed else "未通过", "pending": pending,
            "holdout_results": results, "counts": dict(Counter(results.values())), "required_wins": definition["holdout_wins"],
            "critical_errors": hard, "incomparable": incomparable}


def review_page(folder: Path, base_url: str, baseline_url: str) -> None:
    """从实际阅读组件提取首屏，在本机生成可逐项填评、导出的匿名离线页面。"""
    subprocess.run(["node", str(ROOT / "demo/render_evidence_review.cjs"), str(folder.resolve()), base_url, baseline_url],
                   check=True)
    reviews = json.loads((folder / "blind-review.json").read_text(encoding="utf-8"))
    keys = {row["id"]: row for row in json.loads((folder / "blind-key.json").read_text(encoding="utf-8"))}
    snapshot = PublicSnapshot(folder / "public-snapshot.json")
    for row in reviews:
        row["evidence"] = {}
        for side in ("A", "B"):
            trial = json.loads((folder / keys[row["id"]][side] / (row["id"] + ".json")).read_text(encoding="utf-8"))
            row["evidence"][side] = [{"工具": t["name"], "参数": t["arguments"], "资料": snapshot.read(t["name"], **t["arguments"])}
                                     for t in trial.get("tools") or []]
    views = json.loads((folder / "blind-views.json").read_text(encoding="utf-8"))
    identities = [{key: row[key] for key in ("id", "group", "question", "A", "B")} for row in reviews]
    fingerprint = sha256((folder / "blind-key.json").read_bytes()
                         + json.dumps(identities, sort_keys=True).encode()).hexdigest()[:16]
    packet = json.dumps({"reviews": reviews, "views": views, "fingerprint": fingerprint}, ensure_ascii=False).replace("<", "\\u003c")
    template = (ROOT / "tests/eval/autonomous_evidence_review.html").read_text(encoding="utf-8")
    (folder / "blind-review.html").write_text(template.replace("__QTRADER_REVIEW_PACKET__", packet), encoding="utf-8")


def measurements(folder: Path, versions: tuple[str, ...]) -> None:
    """从每轮归档对账耗时、调用与费用，保留失败和缺少记录的试次。"""
    if os.getenv("QTRADER_SQL_DB") != "QTrader_test":
        raise ValueError("回放观测须读取同一个 QTrader_test")
    sys.path.insert(0, str(ROOT))
    from client.services.db_pool import execute_query
    from tests.eval.observations import _latencies, usage_summary
    from client.services.llm_cost import estimate_cost_detail

    summary = {}
    by_version = {}
    for version in versions:
        samples = []
        for path in sorted((folder / version).glob("*-*.json")):
            row = json.loads(path.read_text(encoding="utf-8"))
            trace = row.get("trace")
            counts = row.get("calls") or {}
            durations = execute_query("""SELECT TIMESTAMPDIFF(MICROSECOND, r.started_at, MIN(e.occurred_at))/1000 AS ms
                FROM agent_trace_run r JOIN agent_trace_event e ON e.trace_id=r.trace_id
                WHERE r.trace_id=%s AND e.event_type='sse.delivery.intent'
                  AND JSON_UNQUOTE(JSON_EXTRACT(e.data,'$.event_type'))='chunk' GROUP BY r.started_at""", (trace,)) if trace else []
            events = execute_query("""SELECT s.kind,s.name,s.started_at,e.data,
                    TIMESTAMPDIFF(MICROSECOND,s.started_at,e.occurred_at)/1000 AS ms
                    FROM agent_trace_span s JOIN agent_trace_event e USING (trace_id,span_id)
                    WHERE s.trace_id=%s AND e.event_type='span.finished'
                    AND s.kind IN ('model_attempt','tool_consumption','routing','synthesis') ORDER BY s.started_at""",
                    (trace,)) if trace else []
            reads, calls, stages = [], [], []
            for event in events:
                data = event["data"] or {}
                if isinstance(data, str):
                    data = json.loads(data)
                if event["kind"] == "tool_consumption":
                    reads.append(data)
                elif event["kind"] == "model_attempt":
                    tokens = data.get("usage") or {}
                    inp = tokens.get("prompt_tokens", tokens.get("input_tokens"))
                    out = tokens.get("completion_tokens", tokens.get("output_tokens"))
                    cached = tokens.get("cached_tokens")
                    model = data.get("response_model")
                    timed_at = event["started_at"].replace(tzinfo=UTC).timestamp()
                    price = (estimate_cost_detail(model, inp, out, cached, timed_at)
                             if all(type(n) is int for n in (inp, out, cached)) else {})
                    calls.append({"model": model, "input_tokens": inp, "output_tokens": out, "cached_tokens": cached,
                                  "total_cost": price.get("total_cost"), "currency": price.get("currency"),
                                  "period": price.get("period"), "pricing_status": price.get("status")})
                else:
                    stages.append({"name": event["name"], "ms": float(event["ms"])})
            usage = usage_summary(calls, model_steps=counts.get("model_attempts"))
            kinds = {o["kind"] for o in row.get("outcomes") or []}
            category = "开放分析" if "analysis" in kinds else "直接查询" if kinds and kinds <= {
                "quote", "kline", "market", "news", "report_index", "disclosure"} else "其他"
            samples.append({"id": path.stem, "trace": trace, "kind": category, "outcomes": row.get("outcomes"),
                            "error": row.get("error"), "duration_ms": row.get("duration_ms"),
                            "server_first_answer_ms": float(durations[0]["ms"]) if durations else None,
                            "model_requests": counts.get("model_requests"), "model_attempts": counts.get("model_attempts"),
                            "frozen_tool_reads": sum(m.get("reused") is False for m in reads), "stages": stages,
                            "reused": sum(m.get("reused") is True for m in reads), "usage": usage,
                            "history_matches": row.get("history_matches")})
        save(folder / f"{version}-measurements.json", samples)
        by_version[version] = {row["id"]: row for row in samples}
        categories = {}
        for name in ("直接查询", "开放分析", "其他"):
            rows = [row for row in samples if row["kind"] == name]
            costs = [row["usage"]["cost"] for row in rows if row["usage"]["cost"] is not None]
            currencies = {row["usage"]["currency"] for row in rows if row["usage"]["currency"]}
            categories[name] = {"trials": len(rows), "duration_ms": _latencies(rows, "duration_ms"),
                "server_first_answer_ms": _latencies(rows, "server_first_answer_ms"),
                "model_requests": sum(row["model_requests"] or 0 for row in rows),
                "model_attempts": sum(row["model_attempts"] or 0 for row in rows),
                "frozen_tool_reads": sum(row["frozen_tool_reads"] for row in rows), "reused": sum(row["reused"] for row in rows),
                "priced_trials": len(costs), "known_cost": round(sum(costs), 6) if costs and len(currencies) == 1 else None,
                "currency": next(iter(currencies)) if len(currencies) == 1 else None}
        summary[version] = categories
    save(folder / "measurements.json", summary)

    old, new = (by_version[name] for name in versions)
    if old.keys() != new.keys():
        raise ValueError("两版配对性能记录的试次不一致")
    pairs = []
    for trial, current in new.items():
        previous = old[trial]
        same_kind = current["kind"] == previous["kind"]
        previous_cost, current_cost = previous["usage"]["cost"], current["usage"]["cost"]
        same_currency = previous["usage"]["currency"] == current["usage"]["currency"]
        stages: dict[str, list[float]] = {}
        for side, sample in enumerate((previous, current)):
            for stage in sample["stages"]:
                stages.setdefault(stage["name"], [0.0, 0.0])[side] += stage["ms"]
        pairs.append({"id": trial, "baseline_kind": previous["kind"], "candidate_kind": current["kind"],
                      "same_kind": same_kind, "baseline_trace": previous["trace"], "candidate_trace": current["trace"],
                      "elapsed_delta_ms": current["duration_ms"] - previous["duration_ms"]
                          if None not in (current["duration_ms"], previous["duration_ms"]) else None,
                      "cost_delta": round(current_cost - previous_cost, 6)
                          if same_currency and None not in (current_cost, previous_cost) else None,
                      "requests": [previous["model_requests"], current["model_requests"]],
                      "reads": [previous["frozen_tool_reads"], current["frozen_tool_reads"]],
                      "stage_ms_before_after": stages})
    save(folder / "paired-measurements.json", pairs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "run", "blind", "review-page", "score", "measure"))
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--trace-ids", nargs="+", help="封存时指定本机公开问答的执行标识，多个以空格分隔")
    parser.add_argument("--base-url", default="http://127.0.0.1:5858")
    parser.add_argument("--baseline-url", help="供盲评取图使用的冻结旧版 Web 地址")
    parser.add_argument("--cases", type=Path, default=CASES, help="使用已冻结的整份题集")
    parser.add_argument("--ballot", type=Path, help="计票时读取评审页面导出的 JSON，原始评审包保留在归档目录")
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--version", default="candidate")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--live-smoke", action="store_true", help="在隔离入口核查实际公开来源")
    parser.add_argument("--groups", nargs="+", choices=("regression", "holdout"), default=["regression", "holdout"])
    args = parser.parse_args()
    CASES = args.cases.resolve()
    if args.action == "capture" and not args.trace_ids:
        parser.error("封存公开问答须用 --trace-ids 指定本机执行标识")
    args.folder.mkdir(exist_ok=True, parents=True)
    if args.action == "capture":
        capture(args.folder, args.base_url, args.trace_ids)
    elif args.action == "run":
        run(args.folder, args.source_root, args.version, args.workers, args.groups, live_smoke=args.live_smoke)
    elif args.action == "blind":
        blind(args.folder, "baseline", args.version)
    elif args.action == "measure":
        measurements(args.folder, ("baseline", args.version))
    elif args.action == "review-page":
        if not args.baseline_url:
            parser.error("生成盲评页须指定旧版 Web 的 --baseline-url")
        review_page(args.folder, args.base_url, args.baseline_url)
    else:
        assessment = score(args.folder, args.version, args.ballot)
        save(args.folder / "release-result.json", assessment)
        print(assessment["status"], len(assessment["pending"]), assessment["counts"])
