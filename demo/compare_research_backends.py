"""冻结真实公开资料，在同一模型和独立末审下比较单 Agent、Agently 与 CrewAI。"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import SystemRandom
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, get_args
from uuid import uuid4

from pydantic import TypeAdapter

from client.infra import execution_evidence as observe
from client.services import chat_subtasks
from client.services.chat_analysis import (
    AnalysisAnswer, AnalysisAudit, AnalysisPlan, AnalysisReview, ReviewRole, collect_analysis, deliver_analysis,
)
from client.services.chat_prompts import ChatPromptSnapshot, chat_prompt_snapshot
from client.services.chat_specialists import CorrectionVotes, SpecialistReview, daily_context, draft_review_context
from client.services.llm_cost import estimate_cost_detail

_CASES = [
    ("比较两只证券最近五根日线的区间表现和波动风险，指出比较口径的限制。", "kris-risk", [
        {"kind": "kline"}]),
    ("比较这两只证券今日表现，核对是否与大盘同步，并判断目前能否确认事件驱动。", "zoe-analysis", [
        {"kind": "quote"}, {"kind": "market"}, {"kind": "news"}]),
]


async def capture(path: Path, source: Path | None = None) -> None:
    """每道题只采一次。评分要点和预分配角色不参与取证。"""
    async def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(chat_subtasks.call_tool, name, **args)

    today = datetime.now(timezone(timedelta(hours=8))).date()
    symbols = ["600519.SH", "000858.SZ"]
    if source:
        samples = [c for c in json.loads(source.read_bytes())["cases"] if "capture_plan" in c]
    else:
        samples = [{"id": str(i), "question": question, "comparison_role": specialist,
                    "capture_plan": {"stocks": symbols, "reads": reads,
                                     "date": today.isoformat() if any(r["kind"] == "quote" for r in reads) else None}}
                   for i, (question, specialist, reads) in enumerate(_CASES)]
    if not samples or path.exists():
        raise ValueError("需要非空题集和新的快照路径")
    cases = []
    for sample in samples:
        plan = AnalysisPlan.model_validate(sample["capture_plan"])
        question = sample["question"]
        with observe.execution("eval.research_capture", session_id=uuid4().hex):
            items, gaps, _ = await collect_analysis(plan, plan.stocks, read, today=today, period="1d",
                count=plan.count or 5, external_symbols=set(plan.stocks), allow_public_lookup=False,
                report_query=question)
        if not items:
            raise ValueError(f"{sample['id']} 没有取得真实证据，{gaps}")
        cases.append({"id": sample["id"], "问题": question, "专业角色": sample["comparison_role"],
                      "证据": items, "未取得的证据": gaps, "标的": plan.stocks, "取证计划": sample["capture_plan"]})
    path.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")


def measured(principal: str, trace_id: str, model: str) -> dict[str, Any]:
    """以实际 HTTP 节点的结束事件汇总用量，缺少供应商数据或人民币单价就保留缺口。"""
    from client.services import execution_evidence_storage as storage

    spans = storage.span_page(principal, trace_id, limit=200)
    attempts = {row["span_id"]: row for row in spans
                if row["kind"] == "model_attempt" and row.get("error_code") != "budget_denied"}
    events = storage.event_page(principal, trace_id, after_seq=0, limit=500)
    if len(spans) == 200 or len(events) == 500:
        raise ValueError("轨迹达到分页上限，无法确认已取得全部请求")
    roles = [{"role": s["name"], "stage": s["kind"], "status": s["status"]}
             for s in spans if s["kind"] in {"model_stage", "specialist"} and s["name"] in get_args(ReviewRole)]
    finished = {e["span_id"]: e["data"] for e in events
                if e["event_type"] == "span.finished" and e["span_id"] in attempts}
    usages, costs = [], []
    models, periods = set(), set()
    for span_id, row in attempts.items():
        record = finished.get(span_id) or {}
        usage = record.get("usage") or {}
        if actual := record.get("response_model"):
            models.add(actual)
        if "prompt_tokens" not in usage or "completion_tokens" not in usage:
            continue
        usages.append(usage)
        if not actual:
            continue
        at = row["started_at"].replace(tzinfo=timezone.utc).timestamp()
        cost = estimate_cost_detail(actual, usage["prompt_tokens"], usage["completion_tokens"],
                                    usage.get("cached_tokens", 0), at=at)
        if cost["status"] == "ok" and cost["currency"] == "CNY":
            costs.append(cost["total_cost"])
            periods.add(cost["period"])
    return {"model": model, "response_models": sorted(models), "periods": sorted(periods),
            "role_spans": roles, "selected": [e["data"]["role"] for e in events
                                              if e["event_type"] == "analysis.expert_selected"],
            "model_attempts": len(attempts), "attempts_with_usage": len(usages),
            "tokens": sum(u["prompt_tokens"] + u["completion_tokens"] for u in usages),
            "cached_tokens": sum(u.get("cached_tokens", 0) for u in usages),
            "output_tokens": sum(u["completion_tokens"] for u in usages),
            "estimated_cny": round(sum(costs), 8) if attempts and len(costs) == len(attempts) else None}


_ENGINES = ("single", "agently", "crewai")


def natural(source: Path, output: Path, shard: int, shards: int) -> None:
    """从 Web 普通聊天入口逐题新建会话。只发原问，不提供题组、参考目标或指定角色。"""
    from flask import Flask
    from client.app import chat_api
    from client.app.chat_access import LOCAL
    from client.app.agent import get_agent
    from client.services import crew_research
    from tests.eval.runner import _parse_sse

    cases = json.loads(source.read_bytes())["cases"]
    if not 0 <= shard < shards <= len(cases) or output.exists():
        raise ValueError("分片配置无效或报告路径已存在")
    app = Flask("natural_research_evaluation")
    app.register_blueprint(chat_api.chat_bp)
    http = app.test_client()
    model = get_agent().settings.get("plugins.ModelRequester.OpenAICompatible.model")
    previous = chat_api._SESSION_DIR
    report = []
    with TemporaryDirectory(prefix="qt-research-") as folder:
        try:
            chat_api._SESSION_DIR = Path(folder)
            for case in sorted(cases, key=lambda c: c["id"])[shard::shards]:
                started = monotonic()
                response = http.post("/api/agent/chat-stream", json={"message": case["question"], "session_id": ""}, buffered=False)
                row = _parse_sse((line for chunk in response.iter_encoded() for line in chunk.splitlines()), started=started)
                response.close()
                seconds = round(monotonic() - started, 3)
                trace = row["trace_id"]
                report.append({"id": case["id"], "question": case["question"], "trace_id": trace,
                               "engine": crew_research.backend(), "http": response.status_code, "seconds": seconds,
                               "error": row["execution_error"], "answer": row["final_text"], "outcomes": row["outcomes"],
                               "first_answer_ms": row["first_answer_ms"], "presentation": row["presentation"],
                               "tool_calls": row["tool_calls"],
                               **measured(LOCAL.key, trace, model)})
                output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            chat_api._SESSION_DIR = previous


def _archived_answer(case: dict[str, Any], plan: AnalysisPlan) -> tuple[AnalysisAnswer, AnalysisAudit | None]:
    """从原始轨迹冻结同一份稿件和独立核验，拒绝无法逐字复现原交付的样本。"""
    draft = AnalysisAnswer.model_validate(case["原始草稿"])
    # 冻结首审的原判。用当前版本重判会提前消掉待检出的错误，影响两组分母。
    audit = None if case.get("审前") else AnalysisAudit.model_validate(case["首轮核验"])
    ids = {item["id"] for item in case["证据"]}
    if ((audit and len(audit.checks) != len(draft.findings)) or len(ids) != len(case["证据"])
            or any(not f.evidence_ids or not set(f.evidence_ids) <= ids for f in draft.findings)):
        raise ValueError("冻结首稿、原始引用与核验记录不对应")
    _, answer = deliver_analysis(audit.approved(draft) if audit else draft, case["证据"],
                                 case["未取得的证据"], case["标的"], plan=plan)
    if not case["原稿轨迹"] or not answer or answer != case["原交付"]:
        raise ValueError("冻结稿件与原交付不一致")
    return draft, audit


async def _matched_review(
    role: ReviewRole | None, plan: AnalysisPlan, common: dict[str, Any], prompts: ChatPromptSnapshot,
    draft: AnalysisAnswer, first_audit: AnalysisAudit | None, session: str, stats: dict[str, Any],
) -> tuple[str, str]:
    """主答和专业角色各享一次提案、一次裁决和一次独立末审的同等上限。"""
    question, evidence, gaps, symbols = (common[key] for key in ("问题", "证据", "未取得的证据", "标的"))
    review_input = {"问题": question, "证据": evidence, "未取得的证据": gaps,
                    "专业角色": role or "主答自检", "仅核对草稿": True,
                    **draft_review_context(draft, evidence, question)}
    started = monotonic()
    with observe.span("specialist" if role else "synthesis", role or "analysis_self_check",
                      inputs=review_input, label="review_request", task_id=1) as node:
        review = await chat_subtasks._request(review_input, prompts.analysis["correction_review"], AnalysisReview,
                                              session_id=session, specialist=role)
        if not isinstance(review, AnalysisReview):
            raise ValueError("原稿复核未返回结构化结果")
        stats["raw_objections"] = review.objections
        checked = review.checked(evidence, draft=review_input["待核对草稿"], user_clause=question)
        if node is not None:
            node.finish(checked, label="checked_review")
    stats["review_seconds"] = round(monotonic() - started, 3)
    stats["review_findings"] = checked
    objections = checked["objections"]
    audit = first_audit
    revised = draft
    applied: dict[int, str] = {}
    if objections:
        revision_input = {**common, **daily_context(evidence, question), "要求的日期": plan.date,
                          "专业复核": checked, "仅裁决专业异议": True,
                          "待修订的答复": draft.model_dump(exclude={"expert_request"})}
        votes = await chat_subtasks._request(revision_input, prompts.analysis["adjudicate"], CorrectionVotes,
                                             session_id=session)
        if not isinstance(votes, CorrectionVotes):
            raise ValueError("未收到主答的原句裁决")
        stats["votes"] = [vote.model_dump(exclude_none=True) for vote in votes.decisions]
        revised = votes.apply(draft, objections, evidence=evidence, question=question, applied=applied)
        stats["applied"] = applied
    if revised != draft:
        audit_input = {**common, **daily_context(evidence, question), "指定日期": plan.date,
                       "草稿提出的缺口": revised.limitations,
                       "待核对的结论": [f.model_dump(exclude_none=True) for f in revised.findings]}
        checks = (prompts.analysis["audit"] + f"\n本次有 {len(revised.findings)} 条结论。"
                  "checks 按原顺序逐条返回，重复或不获支持的结论仍需对应一个核验对象。")
        with observe.span("synthesis", "analysis_audit", inputs=audit_input, label="analysis_audit_request",
                          task_id=1) as node:
            result = await chat_subtasks._request(audit_input, checks, AnalysisAudit, session_id=session)
            if not isinstance(result, AnalysisAudit):
                raise ValueError("未取得修订稿的独立核验")
            audit = result.checked(revised, evidence, subjects=symbols, user_clause=question)
            if node is not None:
                node.finish(audit.model_dump(), label="analysis_audit_result")
        stats["audits"].append(audit.model_dump())
    approved = audit.approved(revised) if audit else revised
    status, answer = deliver_analysis(approved, evidence, gaps, symbols, plan=plan)
    for index, corrected in applied.items():
        if any(corrected == item.text for item in approved.findings) and corrected in answer:
            stats.setdefault("adopted", []).append(index)
    return status, answer


async def _answer(case: dict[str, Any], engine: str, session: str, stats: dict[str, Any], *,
                  ablation: bool = False, shared: dict[str, Any] | None = None,
                  equal_review: bool = False) -> tuple[str, str]:
    """同题同料。只改变复核环节，主答与末审共用提示，最多修订一次。"""
    question, items, gaps, symbols = (case[k] for k in ("问题", "证据", "未取得的证据", "标的"))
    plan = AnalysisPlan.model_validate(case["取证计划"]) if "取证计划" in case else AnalysisPlan(
        stocks=symbols, reads=[{"kind": k} for k in dict.fromkeys(item["kind"] for item in items)])
    prompts = chat_prompt_snapshot()
    common = {"本轮用户原话": question, "问题": question, "标的": symbols, "证据": items, "未取得的证据": gaps,
              "其他已分派的交付": [], "可补查类型": [], "起始日期": plan.start_date, "需要投资建议": False}
    payload = {**common, "要求的日期": plan.date, "剩余读取轮数": 0, "可用读取说明": {}, "专业复核": None}
    archived = _archived_answer(case, plan) if "原始草稿" in case else None
    if (ablation or equal_review) and not archived:
        raise ValueError("拆分校验需要一份可逐字复现的真实首稿")
    if archived:
        stats["original_trace_id"] = case["原稿轨迹"]
        if equal_review and engine in {"self", "agently"}:
            role = TypeAdapter(ReviewRole).validate_python(case["专业角色"]) if engine == "agently" else None
            return await _matched_review(role, plan, common, prompts, *archived, session, stats)
        if engine in {"program", "joint"}:
            verdict = AnalysisAudit.program_check(archived[0], items, question)
            stats["program_check"] = verdict.model_dump()
            stats["program_flag"] = verdict.needs_revision
            if verdict.needs_revision:
                archived = archived[0], verdict
        if engine == "joint":
            if not shared or not shared.get("objections") or not stats["program_flag"]:
                raise ValueError("联合修订需要同稿两侧的独立异议")
            payload["专业复核"] = shared
    review = None
    if engine in {"agently", "crewai"}:
        review = SpecialistReview(plan, 1, session, question, asyncio.Semaphore(1), chat_subtasks._request,
                                  lambda *args, **kwargs: None, user_clause=question)
        role = TypeAdapter(ReviewRole).validate_python(case["专业角色"])
        if "分歧依据" in case:
            if not review.select(case["分歧依据"], items, source="snapshot") or review.roles != [role]:
                raise ValueError("专业角色、分歧依据和冻结证据不匹配")
        else:
            review.roles = [role]
        started = monotonic()
        await review.run(items, gaps, prompts.analysis["review"], draft=archived[0] if archived else None,
                         claim_hints=not ablation)
        stats["review_seconds"] = round(monotonic() - started, 3)
        if not review.result:
            stats["review_failure"] = review.failure
            raise ValueError("指定的专业复核未完成")
        payload["专业复核"] = review.result
        stats["review_findings"] = review.result
    instructions = prompts.analysis["instructions"]
    options: dict[str, Any] = {}
    for index in range(2):
        unchanged = False
        if archived and not index:
            draft, audit = archived
        else:
            if archived and review and payload.get("仅裁决专业异议"):
                votes = await chat_subtasks._request(payload, prompts.analysis["adjudicate"], CorrectionVotes,
                                                     session_id=session, **options)
                draft = votes.apply(archived[0], review.objections)
                stats["votes"] = votes.model_dump()["decisions"]
                unchanged = draft == archived[0]
            else:
                draft = await chat_subtasks._request(payload, instructions, AnalysisAnswer, session_id=session, **options)
        if not (archived and not index) and not unchanged:
            audit_input = {**common, **daily_context(items, question), "指定日期": plan.date, "草稿提出的缺口": draft.limitations,
                           "待核对的结论": [f.model_dump(exclude_none=True) for f in draft.findings]}
            checks = (prompts.analysis["audit"] + f"\n本次草稿有 {len(draft.findings)} 条结论，checks 必须按原顺序"
                      "逐条返回相同数量的对象。重复或不获支持的结论仍需对应一个核验对象。")
            audit = await chat_subtasks._request(audit_input, checks, AnalysisAudit, session_id=session)
            audit = audit.checked(draft, items, subjects=symbols, user_clause=question)
        if not unchanged and audit is not None:
            stats["audits"].append({"claims": len(draft.findings), "supported": sum(c.supported for c in audit.checks),
                                    "needs_revision": audit.needs_revision})
        if index or not (audit and audit.needs_revision or review and review.objections):
            approved = audit.approved(draft) if audit else draft
            status, text = deliver_analysis(approved, items, gaps, symbols, plan=plan)
            if archived and review:
                review.record_adoption(approved, text)
                stats["decisions"] = review.dispositions
            return status, text
        payload["待修订的答复"] = draft.model_dump(exclude={"expert_request"})
        if audit is not None and (not ablation or engine in {"program", "joint"}):
            payload["复核意见"] = audit.model_dump()
        payload.update(daily_context(items, question))
        if archived and review and review.objections and not (audit and audit.needs_revision):
            payload["仅裁决专业异议"] = True
        instructions += "\n" + prompts.analysis["revision"]
        if "analysis_revision" in prompts.stages:
            options["stage_name"] = "analysis_revision"
    raise RuntimeError("未取得经过核验的答卷")


async def compare(path: Path, engine: str, output: Path, shard: int = 0, shards: int = 1) -> None:
    """每个进程串行轮转指定模式，分片之间只分题。失败按原模式记录，禁止代答。"""
    if os.environ.get("QTRADER_SQL_DB") != "QTrader_test":
        raise ValueError("对照运行须使用 QTrader_test 归档")
    from client.app.agent import get_agent
    from client.infra import agent_observability
    from client.app.role_agents import get_role_agent

    raw = path.read_bytes()
    cases = json.loads(raw)
    if not 0 <= shard < shards <= len(cases) or output.exists():
        raise ValueError("分片配置无效或报告路径已存在")
    agent_observability.install()
    setting = "plugins.ModelRequester.OpenAICompatible.model"
    model = get_agent().settings.get(setting)
    report = []
    for i in range(shard, len(cases), shards):
        case = cases[i]
        if not model or model != get_role_agent(case["专业角色"]).settings.get(setting):
            raise ValueError("主答与专业角色配置的模型不一致")
        modes = _ENGINES if engine == "all" else ("single", "agently") if engine == "pair" else (engine,)
        ablation = engine == "ablation"
        equal_review = engine == "review_pair"
        if equal_review:
            reviewers = ("self", "agently") if i % 2 == 0 else ("agently", "self")
            modes = (*reviewers, "single", "program")
        elif ablation:
            modes = ("single", "program", "agently", "joint")
        offset = 0 if ablation or equal_review else i % len(modes)
        engines = modes[offset:] + modes[:offset]
        completed: dict[str, dict[str, Any]] = {}
        for position, mode in enumerate(engines, 1):
            shared = None
            if mode == "joint":
                # 只有两路都提出异议时，联合稿才有不同的修订输入。其余逐字引用同次执行的对照稿。
                program, expert = completed["program"], completed["agently"]
                shared = expert.get("review_findings")
                if program.get("error_kind") or not shared or not shared.get("objections") or not program["program_flag"]:
                    continue
            session = uuid4().hex
            stats: dict[str, Any] = {"audits": [], "review_seconds": 0, "position": position}
            if shared:
                stats["shared_expert_trace"] = completed["agently"]["trace_id"]
            previous = os.environ.get("QTRADER_RESEARCH_BACKEND")
            os.environ["QTRADER_RESEARCH_BACKEND"] = "crewai" if mode == "crewai" else "agently"
            try:
                with observe.execution("chat.web", session_id=session) as run:
                    start = monotonic()
                    try:
                        with run.chat_limits.analysis_task(1):
                            async with asyncio.timeout(max(0, run.chat_limits.deadline - start)):
                                status, answer = await _answer(case, mode, session, stats, ablation=ablation or equal_review,
                                                               shared=shared, equal_review=equal_review)
                    except observe.EvidenceError:
                        raise
                    except Exception as exc:
                        stats["error_kind"] = type(exc).__name__
                        status, answer = "failed", ""
                        run.finish(status="failed", outcome="failed", error_code=type(exc).__name__)
                    stats["seconds"] = round(monotonic() - start, 3)
            finally:
                if previous is None:
                    del os.environ["QTRADER_RESEARCH_BACKEND"]
                else:
                    os.environ["QTRADER_RESEARCH_BACKEND"] = previous
            report.append({"id": case.get("id", str(i)), "engine": mode, "snapshot": sha256(raw).hexdigest(),
                           "question": case["问题"], "trace_id": run.trace_id, "status": status, "answer": answer,
                           **stats, **measured(run.principal, run.trace_id, model)})
            completed[mode] = report[-1]
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def blind(snapshot: Path, reports: list[Path], output: Path) -> None:
    """严格对齐题目和证据，逐题随机排列匿名答卷，单独保存解盲表。"""
    raw = snapshot.read_bytes()
    digest = sha256(raw).hexdigest()
    cases = json.loads(raw)
    indexed = all(case.get("id") for case in cases)
    sources = {case["id" if indexed else "问题"]: case for case in cases}
    groups: dict[str, list[dict[str, Any]]] = {key: [] for key in sources}
    submissions = [row for path in reports for row in json.loads(path.read_bytes())]
    engines = {r["engine"] for r in submissions}
    if len(groups) != len(cases) or engines not in (set(_ENGINES), {"agently", "crewai"}, {"single", "agently"}):
        raise ValueError("题目重复或缺少必要的对照组")
    if len({r["model"] for r in submissions}) != 1:
        raise ValueError("各组模型配置不一致")
    for row in submissions:
        key = row.get("id" if indexed else "question")
        case = sources.get(key)
        if (row["snapshot"] != digest or not case or row["question"] != case["问题"]
                or case.get("原稿轨迹") != row.get("original_trace_id")
                or any(m != row["model"] for m in row.get("response_models", []))):
            raise ValueError("答卷没有使用相同题目、模型与证据快照")
        groups[key].append(row)
    sheets, keys = [], []
    for key, case in sources.items():
        rows = groups[key]
        if len(rows) != len(engines) or {r["engine"] for r in rows} != engines:
            raise ValueError("单题对照组有重复或遗漏")
        SystemRandom().shuffle(rows)
        letters = "ABC"[:len(rows)]
        sheets.append({"问题": case["问题"], "证据": case["证据"], "缺口": case["未取得的证据"],
                       **{letter: {"答复": row["answer"], "状态": row["status"]}
                          for letter, row in zip(letters, rows, strict=True)}})
        keys.append({letter: {"框架": row["engine"], "Trace": row["trace_id"]}
                     for letter, row in zip(letters, rows, strict=True)})
    output.write_text(json.dumps(sheets, ensure_ascii=False, indent=2), encoding="utf-8")
    output.with_suffix(".key.json").write_text(json.dumps(keys, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("natural", "capture", "pair", "ablation", "review_pair", "all", *_ENGINES, "blind"))
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--runs", type=Path, nargs="+")
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--shards", type=int, default=1)
    args = parser.parse_args()
    if args.mode == "capture":
        asyncio.run(capture(args.snapshot, args.cases))
    elif args.output is None:
        parser.error("对照运行必须指定新的报告路径")
    elif args.mode == "natural":
        natural(args.snapshot, args.output, args.shard, args.shards)
    elif args.mode == "blind":
        if not args.runs:
            parser.error("盲审需要各组的报告路径")
        blind(args.snapshot, args.runs, args.output)
    else:
        asyncio.run(compare(args.snapshot, args.mode, args.output, args.shard, args.shards))
