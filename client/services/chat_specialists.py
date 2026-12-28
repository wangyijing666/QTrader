"""普通分析子任务内的只读专业协作。交接只能引用宿主已取得的同一批资料。"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from hashlib import sha256
import json
import re
from statistics import fmean
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from client.infra import execution_evidence as observe
from client.services import crew_research
from client.services.chat_analysis import (
    AnalysisAnswer, AnalysisAudit, AnalysisFinding, AnalysisPlan, AnalysisReview, ReviewRole, complete_daily_bars, daily_comparison,
    daily_answer_conflict, daily_condition_fields, daily_condition_values, daily_risk_relation, moving_average_periods,
    reversed_price_change, _counterevidence_error, AnalysisObjection,
)
from client.services.chat_limits import ChatLimitError


class _ExpertRequest(BaseModel):
    """研判在真实资料中发现的分歧，不能按此提案增开工具、查询账户或生成计划。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    role: ReviewRole
    reason: str = Field(min_length=2, max_length=600)
    evidence_ids: list[str] = Field(min_length=1, max_length=6)


_NAMES = {"charles-data": "Charles 数据核对", "zoe-analysis": "Zoe 策略分析",
          "kris-risk": "Kris 风险核对", "ethan-plans": "Ethan 计划条件检查"}
_REASONS = {"timeout": "超时", "budget": "剩余预算不足", "invalid": "意见或引用未通过校验",
            "unavailable": "执行失败", "changed": "资料已更新，未能完成复核", "not_run": "未获得可复核的资料"}
_ATTRIBUTION = re.compile(r"(?<![a-z])(?:Charles|Zoe|Kris|Ethan)(?![a-z])|"
                          r"(?:专业复核|专家复核|专业核对|专家组)(?:已经|已|均)?(?:完成|确认|通过|认可)|"
                          r"(?:已通过|已完成)(?:专业|专家)(?:复核|核对)", re.I)


def _version(evidence: list[dict[str, Any]]) -> str:
    """编号相同但数值、时点、来源或口径有变化也必须重新核对。"""
    raw = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return sha256(raw.encode("utf-8")).hexdigest()


def _daily_checks(evidence: list[dict[str, Any]], question: str = "") -> dict[str, Any]:
    """按同版日线生成核验用算式结果，首日没有窗口内前收，不能计入连涨。"""
    checks: dict[str, Any] = {}
    periods = moving_average_periods(question)
    for item in evidence:
        if item["kind"] != "kline":
            continue
        facts = item["facts"]
        bars = complete_daily_bars(facts)
        if not bars:
            continue
        returns = {}
        path = ""
        for previous, current in zip(bars, bars[1:]):
            returns[current["date"]] = round((current["close"] / previous["close"] - 1) * 100, 4)
            delta = current["close"] - previous["close"]
            path += "涨" if delta > 0 else "跌" if delta < 0 else "平"
        detail: dict[str, Any] = {"相邻收盘涨跌幅百分比": returns, "相邻收盘方向": path,
                                  "截至末日窗口内连续收涨次数": len(path) - len(path.rstrip("涨")),
                                  "截至末日窗口内连续收跌次数": len(path) - len(path.rstrip("跌"))}
        for key, field, name in (("lowest", "low", "最低"), ("highest", "high", "最高")):
            if facts.get(key) is not None and all(b.get(field) is not None for b in bars):
                detail[f"盘中{name}价日期"] = [b["date"] for b in bars if b[field] == facts[key]]
        for period in periods:
            for end in (len(bars), len(bars) - 1):
                if 2 <= period <= end:
                    sample = bars[end - period:end]
                    detail.setdefault("均线", []).append({"周期": period, "起日": sample[0]["date"],
                        "末日": sample[-1]["date"], "均值": round(fmean(b["close"] for b in sample), 6)})
        checks[item["id"]] = detail
    return checks


def daily_context(evidence: list[dict[str, Any]], question: str) -> dict[str, Any]:
    """主答与独立审核按原始日线复算，互不传递结论、理由或票决。"""
    context: dict[str, Any] = {}
    if moving_average_periods(question):
        means = {key: row["均线"] for key, row in _daily_checks(evidence, question).items() if "均线" in row}
        if means:
            context["按日期复算的均线"] = means
    if comparison := daily_comparison(evidence):
        context["同窗收盘比较"] = comparison
        if relation := daily_risk_relation(question, comparison):
            context["收益与风险核对"] = relation
    if conditions := daily_condition_values(evidence, question):
        context["末日条件复算"] = conditions
        context["逐项回答"] = sorted(daily_condition_fields(question))
    return context


def _claim_checks(draft: AnalysisAnswer) -> dict[int, list[str]]:
    """定位容易混淆的原句，让专家核对原始数据。提示本身不构成异议。"""
    checks = {}
    rules = (
        (r"连续第|恰好连|正好连", "连续第几天须与实际连续次数核对，不能只数用户要求的天数。"),
        (r"由平|从平|连[涨跌]|连续回升|连续回落|逐日走[高低]", "逐个核对相邻收盘方向，平盘、反向和起点都要核对。"),
        (r"盘中.{0,8}(?:振幅|最深|回撤)|日内振幅", "极值是否同日，低点是否早于起算收盘？"),
        (r"回撤.{0,16}(?:源于|因为|由于|归因于)", "判断依据能否证明每个后续收盘都没有从前高回落？"),
        (r"单位不同|量纲不同|不宜直接.{0,8}标准差", "比较的是股价、股价标准差还是同单位的收益率标准差？"),
        (r"不对[，。]|更正为|说反了|应改为", "保留了与更正后结论相冲突的旧断言吗？"),
    )
    for i, finding in enumerate(draft.findings, 1):
        points = [point for pattern, point in rules if re.search(pattern, finding.text)]
        if phrase := reversed_price_change(finding.text):
            points.append(f"起止数值和升降方向相反，请核对原文「{phrase}」。")
        if points:
            checks[i] = points
    return checks


def draft_review_context(draft: AnalysisAnswer, evidence: list[dict[str, Any]], question: str) -> dict[str, Any]:
    """两种复核使用相同原稿与复算，不带首审裁决。"""
    return {"待核对草稿": [{"index": i, **item.model_dump(exclude_none=True)}
                         for i, item in enumerate(draft.findings, 1)],
            "本项用户原话": question, "按原始日线复算": _daily_checks(evidence, question),
            **daily_context(evidence, question)}


class _DraftPatch(BaseModel):
    """一次异常与恰好命中原文一次的修订片段。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    index: int = Field(ge=1, le=14)
    quote: str = Field(min_length=4, max_length=500)
    replacement: str = Field(max_length=500)
    reason: str = Field(min_length=4, max_length=240)
    evidence_ids: list[str] = Field(min_length=1, max_length=6)

    def apply_to(self, finding: AnalysisFinding, replacement: str) -> AnalysisFinding:
        """保持原条目的其他文字和已有引用。"""
        if finding.text.count(self.quote) != 1 or replacement == self.quote:
            raise ValueError("修改片段与原稿不唯一对应")
        return AnalysisFinding.model_validate({
            **finding.model_dump(),
            "text": finding.text.replace(self.quote, replacement, 1),
            "evidence_ids": list(dict.fromkeys([*finding.evidence_ids, *self.evidence_ids])),
        })


def _patch_conflict(original: AnalysisAnswer, patched: AnalysisAnswer, index: int,
                    evidence: list[dict[str, Any]], question: str) -> str:
    """拦截编辑引入的可复算矛盾和新增问项缺口。"""
    before = AnalysisAudit.program_check(original, evidence, question)
    after = AnalysisAudit.program_check(patched, evidence, question)
    old = before.checks[index - 1]
    new = after.checks[index - 1]
    if not new.supported and (old.supported or old.correction != new.correction):
        return new.correction
    return next((gap for gap in after.omissions if gap not in before.omissions), "")


class DraftReview(AnalysisReview):
    """原稿检查只交异议，发现原错与提出可用改法是两个结果。"""

    findings: list[AnalysisFinding] = Field(default_factory=list, max_length=0)
    objections: list[dict[str, Any]] = Field(default_factory=list, max_length=5,
        description="每个原稿编号最多一项。填写 index、quote、replacement、reason、evidence_ids，无异议返回空数组。")

    def checked(self, evidence: list[dict[str, Any]], *, draft: list[dict[str, Any]] | None = None,
                user_clause: str = "") -> dict[str, Any]:
        """验证异议绑定，单独标记修正句的程序冲突，供主答决定是否在原片段内重修。"""
        if not draft:
            raise ValueError("异议须绑定待核对的原始草稿")
        original = AnalysisAnswer(status="answered", findings=[
            AnalysisFinding.model_validate({k: v for k, v in item.items() if k != "index"}) for item in draft])
        ids = {item["id"] for item in evidence}
        checked: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for row in self.objections:
            try:
                patch = _DraftPatch.model_validate(row)
                refs = set(patch.evidence_ids)
                if (patch.index > len(original.findings) or len(refs) != len(patch.evidence_ids) or not refs <= ids
                        or sum(other.get("index") == patch.index for other in self.objections) != 1):
                    raise ValueError("异议编号或证据不属于当前草稿")
                finding = original.findings[patch.index - 1]
                if not refs.intersection(finding.evidence_ids) or finding.claim_type in {"guidance", "cause"}:
                    raise ValueError("异议未引用该条原始证据或超出只读复核范围")
                if re.search(r"^(?:原句|原文|该句)(?:完全|本身)?(?:无误|正确)[。！! ]*$|^(?:仅|只是)(?:润色|补充|调整措辞)", patch.reason):
                    raise ValueError("反证没有指出原句中的事实冲突")
                patched = patch.apply_to(finding, patch.replacement)
                if 6 <= len(patched.text) <= 400 and len(patch.quote) <= 360:
                    assertion = AnalysisObjection.model_validate({"index": patch.index, "quote": patch.quote,
                        "reason": patch.reason, "text": patched.text, "evidence_ids": patch.evidence_ids,
                        "claim_type": patched.claim_type})
                    if error := _counterevidence_error(assertion, [item for item in evidence if item["id"] in refs], user_clause):
                        raise ValueError(error)
            except ValueError as exc:
                reason = "异议结构或替换文字无效" if isinstance(exc, ValidationError) else str(exc)
                rejected.append({"index": row.get("index"), "reason": reason})
                continue
            findings = list(original.findings)
            findings[patch.index - 1] = patched
            conflict = _patch_conflict(original, original.model_copy(update={"findings": findings}),
                                       patch.index, evidence, user_clause)
            checked.append({**patch.model_dump(), "text": patched.text, "claim_type": patched.claim_type,
                            **({"修正冲突": conflict} if conflict else {})})
        return {"findings": [], "objections": checked, **({"未通过的异议": rejected} if rejected else {})}


class _CorrectionDecision(BaseModel):
    """逐项核对原句错误、替换句成立、必要答案保留三个独立条件。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    index: int = Field(ge=1, le=14)
    original_wrong: bool
    replacement_supported: bool
    preserves_answer: bool
    reason: str = Field(min_length=1, max_length=300)
    replacement: str | None = Field(default=None, max_length=500,
                                    description="仅需重修时填写原引用片段的新文字，其余省略")


class CorrectionVotes(BaseModel):
    """主答对同版异议逐条裁决，没有自行新增结论、读取资料或修改其他条目的权限。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    decisions: list[_CorrectionDecision] = Field(max_length=5)

    def apply(self, draft: AnalysisAnswer, objections: list[dict[str, Any]], *,
              evidence: list[dict[str, Any]] | None = None, question: str = "",
              applied: dict[int, str] | None = None) -> AnalysisAnswer:
        """首审通过时只替换三项都通过的结论，保留其余原稿，再送独立末审。"""
        by_index = {item["index"]: item for item in objections}
        if sorted(d.index for d in self.decisions) != sorted(by_index):
            raise ValueError("主答裁决未与专业异议逐条对应")
        findings = list(draft.findings)
        for decision in self.decisions:
            item = by_index[decision.index]
            if decision.index > len(findings) or item["quote"] not in findings[decision.index - 1].text:
                raise ValueError("主答裁决与待核对的草稿不一致")
            if not (decision.original_wrong and decision.replacement_supported and decision.preserves_answer):
                continue
            if "replacement" not in item:
                if decision.replacement is not None:
                    raise ValueError("整句异议不支持裁决时重写片段")
                finding = AnalysisFinding.model_validate(
                    {k: v for k, v in item.items() if k not in {"index", "quote", "reason"}})
            else:
                if evidence is None:
                    raise ValueError("局部修订缺少原始证据")
                patch = _DraftPatch.model_validate({key: item[key] for key in _DraftPatch.model_fields})
                replacement = patch.replacement if decision.replacement is None else decision.replacement
                try:
                    finding = patch.apply_to(findings[decision.index - 1], replacement)
                except ValueError:
                    observe.record("analysis.patch_rejected", data={"index": decision.index, "reason": "修订片段无效"})
                    continue
            if evidence is not None:
                revised = list(findings)
                revised[decision.index - 1] = finding
                if issue := _patch_conflict(draft, draft.model_copy(update={"findings": revised}),
                                            decision.index, evidence, question):
                    observe.record("analysis.patch_rejected", data={"index": decision.index, "reason": issue})
                    continue
            findings[decision.index - 1] = finding
            if applied is not None:
                applied[decision.index] = finding.text
        return draft.model_copy(update={"findings": findings})


class SpecialistReview:
    """一个分析子任务独享一条专业交接链，允许首批核对及一次资料更新后的复核。"""

    def __init__(self, plan: AnalysisPlan, task_id: int, session_id: str, question: str,
                 slots: asyncio.Semaphore, request: Callable[..., Awaitable[Any]],
                 emit: Callable[..., None], *, user_clause: str = "") -> None:
        self.roles: list[ReviewRole] = list(plan.review_roles)
        self.review_request = plan.review_request
        self.required = bool(self.review_request)
        self.task_id = task_id
        self.session_id = session_id
        self.question = question
        self.user_clause = user_clause
        self.compound_conditions = len(daily_condition_fields(user_clause)) >= 2
        self.condition_check = self.compound_conditions or bool(
            re.search(r"条件|规则|是否同时|能否同时|同时满足|满足了|触发了", user_clause)
            and re.search(r"连续|突破|跌破|站上|高于|低于|大于|小于|超过|放量|缩量|[<>≥≤]", user_clause)
            and re.search(r"满足|是否|能否|触发|成立|核对|验证|判断|还是|达标", user_clause)
            and not re.search(r"(?:设计|制定|创建|生成|保存|帮我设).{0,8}(?:条件|规则|计划)", user_clause)
        )
        self.slots = slots
        self.request = request
        self.emit = emit
        self.trigger: _ExpertRequest | None = None
        self.version = ""
        self.rounds = 0
        self.calls = 0
        self.steps: list[dict[str, Any]] = []
        self.failure = "not_run"
        self.dispositions: list[dict[str, Any]] = []
        self.applied: dict[int, str] = {}

    def select_report(self, evidence: list[dict[str, Any]]) -> bool:
        """联合核对已取到的预测片段与财报实绩，限原问确实要比较同一指标时。"""
        if self.roles or not re.search(r"预测|预计|预期|研报", self.user_clause):
            return False
        if not re.search(r"对照|对比|能.{0,6}比|口径|差|相减|准不准|达到|兑现|符合|实现|同一|科目|一样|一致|验证|核实", self.user_clause):
            return False
        metric = "净利润" if "净利润" in self.user_clause else "营收" if re.search(r"营收|营业收入", self.user_clause) else ""
        if not metric:
            return False
        fields = ("parent_net_profit", "net_profit") if metric == "净利润" else ("revenue",)
        actual = [e["id"] for e in evidence if e["kind"] == "financial"
                  and any(row.get(key) is not None for row in e["facts"]["items"] for key in fields)]
        excerpts = [e["id"] for e in evidence if e["kind"] == "report_excerpt"
                    and re.search(r"预测|预计|有望|预期", e["facts"]["text"])
                    and re.search("净利润" if metric == "净利润" else "营收|营业收入", e["facts"]["text"])]
        return bool(actual and excerpts and self.select({
            "role": "charles-data", "reason": f"核实{metric}预测和实际字段、年度与来源是否可比，防止把推算当成原文。",
            "evidence_ids": actual[:1] + excerpts[:5]}, evidence, source="report_actual"))

    def condition_ids(self, evidence: list[dict[str, Any]]) -> list[str]:
        """仅原话给定的条件可以在一份含多个可比收盘的日线中逐项复查。"""
        if not self.condition_check:
            return []
        return [item["id"] for item in evidence if item.get("kind") == "kline"
                and (facts := item["facts"]).get("period") == "1d" and facts.get("close_change_pct") is not None
                and len({row["date"] for row in facts["last_bars"] if row.get("close") is not None}) >= 2]

    def select_conditions(self, evidence: list[dict[str, Any]]) -> bool:
        """用户明确给出的跨日边界或合取条件，按同一组收盘复算。"""
        ids = self.condition_ids(evidence)
        if (self.roles or len(ids) != 1 or len(evidence) != 1
                or not (self.compound_conditions or re.search(r"连续|同时|并且|且|突破|跌破|均线", self.user_clause))):
            return False
        return self.select({"role": "ethan-plans", "reason": "按原话复算时间顺序、比较符号和条件是否同时成立。",
                            "evidence_ids": ids}, evidence, source="daily_conditions")

    def select_daily(self, evidence: list[dict[str, Any]]) -> bool:
        """核实同窗日线后，对排名反转或收益与风险的明确肯否判断复核一次。"""
        if self.roles or len(evidence) != 2:
            return False
        clause = self.user_clause
        if not clause or re.search(r"不(?:用|必|要)?分析|仅列|只列|只要表格|只要数字", clause):
            return False
        clause = re.sub(r"(?:不需要|不用|不必|无需|不要|不)(?:看|管|比较|考虑|对比|分析|讨论)[^，。？！；,;?!]*", "", clause)
        comparison = daily_comparison(evidence)
        if not comparison:
            return False
        left, right = comparison["数值百分比"].values()
        if "日收益总体标准差" not in left:
            return False
        gain = (left["首尾收益"], right["首尾收益"])
        last = (left["末日收益"], right["末日收益"])
        vol = (left["日收益总体标准差"], right["日收益总体标准差"])
        loss = (left["最大收盘回撤"], right["最大收盘回撤"])

        def ordering(pair: tuple[float, float]) -> float:
            return pair[0] - pair[1]

        asks_vol = bool(re.search(r"波动|标准差|起伏", clause))
        asks_loss = bool(re.search(r"回撤|回落|从高点跌", clause))
        asks_gain = bool(re.search(r"涨得|涨的|涨幅|收益|赚|跑赢|回报|领涨|表现好", clause))
        asks_risk = bool(re.search(r"稳|安全|风险|抗跌", clause))
        metrics = ""
        role: ReviewRole = "kris-risk"
        if relation := daily_risk_relation(clause, comparison):
            metrics = (f"首尾收益 {gain}，收益较高方的{relation['风险指标']}{relation['该方指标实际']}。"
                       "核对原问比较方向、首句肯否和后文是否一致")
        elif asks_vol and asks_loss and ordering(vol) * ordering(loss) < 0:
            metrics = f"日收益率总体标准差 {vol}，最大收盘回撤 {loss}，两种风险排序相反"
        elif asks_gain and (asks_vol or (asks_risk and not asks_loss)) and ordering(gain) * ordering(vol) > 0:
            metrics = f"首尾收益 {gain}，日收益率总体标准差 {vol}，收益较高者波动也较大"
        elif asks_gain and (asks_loss or (asks_risk and not asks_vol)) and ordering(gain) * ordering(loss) > 0:
            metrics = f"首尾收益 {gain}，最大收盘回撤 {loss}，收益较高者回撤也较大"
        elif (re.search(r"最后一(?:个交易)?[天日]|末日|单日|当天|最新一[天日]|只看(?:今天|(?:\d+月)?\d+[号日])|单看|只算", clause)
              and re.search(r"首尾|首末|第一个收盘|区间|整段|累计|这段|全程|这几天|根日[线KＫ]|个收盘|个交易日|收盘.{0,3}[到至]", clause)
              and re.search(r"强|弱|领先|领涨|表现|排[名序]|选反|反过来|反转|跑得|跑赢|分开比|一致|赢家|谁|哪只|换人", clause)
              and ordering(gain) * ordering(last) < 0):
            role = "zoe-analysis"
            metrics = f"首尾收益 {gain}，末日收益 {last}，强弱排序相反"
        if not metrics:
            observe.record("analysis.daily_review_skipped", data={"task_id": self.task_id, "reason": "no_requested_conflict"})
            return False
        reason = f"按 {evidence[0]['subject']}、{evidence[1]['subject']} 顺序，单位为百分比。{metrics}。请核对起点和结论。"
        return self.select({"role": role, "reason": reason, "evidence_ids": [item["id"] for item in evidence]},
                           evidence, source="daily_comparison")

    def select(self, proposal: dict[str, Any] | None, evidence: list[dict[str, Any]], *, source: str = "model") -> bool:
        """仅接受当前任务中可回查且不重复的引用，拒绝模型自行指定其他角色或权限。"""
        if not proposal or self.roles:
            return False
        try:
            need = _ExpertRequest.model_validate(proposal)
        except ValidationError as exc:
            observe.record("analysis.expert_request_rejected", data={"task_id": self.task_id, "reason": "invalid",
                           "fields": [{"location": list(e["loc"]), "error_kind": e["type"]} for e in exc.errors()]})
            return False
        refs = set(need.evidence_ids)
        allowed = (refs <= set(self.condition_ids(evidence)) if need.role == "ethan-plans"
                   else len(refs) >= 2 and refs <= {item["id"] for item in evidence})
        if len(refs) != len(need.evidence_ids) or not allowed:
            observe.record("analysis.expert_request_rejected", data={"task_id": self.task_id, "reason": "references"})
            return False
        self.trigger = need
        self.roles = [need.role]
        observe.record("analysis.expert_selected", data={"task_id": self.task_id, "role": need.role,
                                                       "source": source, "evidence_ids": need.evidence_ids})
        return True

    @property
    def result(self) -> dict[str, Any] | None:
        """只有完整通过的交接链能进入主答，单角色仍兼容原有 findings 格式。"""
        if self.failure or not self.steps:
            return None
        return self.steps[0] if len(self.steps) == 1 else {"evidence_version": self.version, "steps": self.steps}

    @property
    def objections(self) -> list[dict[str, Any]]:
        """自动复核只使用最后一位审核者通过的结构化异议。"""
        result = self.result
        if not self.trigger or not result:
            return []
        return result.get("review", result).get("objections", [])

    def record_adoption(self, approved: AnalysisAnswer, text: str) -> None:
        """只计原句消失、替换句及其引用经末审通过且确实出现在交付正文的修正。"""
        self.dispositions = []
        for item in self.objections:
            correction = self.applied.get(item["index"], item["text"])
            matched = next((i for i, finding in enumerate(approved.findings, 1)
                            if correction in finding.text and set(item["evidence_ids"]) <= set(finding.evidence_ids)), None)
            if matched and correction in text and ("replacement" in item or item["quote"] not in text):
                state = "adopted"
            elif item["quote"] in text:
                state = "retained"
            else:
                state = "unconfirmed"
            self.dispositions.append({"draft_index": item["index"], "final_index": matched, "status": state})
        if self.trigger and self.result:
            observe.record("analysis.objection_outcome", data={"task_id": self.task_id, "role": self.roles[0],
                           "evidence_version": self.version, "decisions": self.dispositions})

    def current(self, evidence: list[dict[str, Any]]) -> bool:
        """补查后不把旧版意见送进新草稿。"""
        return bool(self.version and self.version == _version(evidence))

    async def run(self, evidence: list[dict[str, Any]], missing: list[str], instructions: str, *,
                  draft: AnalysisAnswer | None = None, claim_hints: bool = True) -> None:
        """按当前证据版本交接，上游失败即停止后继，独立末审不接收专家意见。"""
        if not self.roles:
            return
        version = _version(evidence)
        if version == self.version:
            return
        if self.version:
            observe.record("analysis.review_invalidated", data={"task_id": self.task_id,
                           "previous_version": self.version, "evidence_version": version})
        self.version, self.steps, self.failure, self.dispositions = version, [], "not_run", []
        self.applied.clear()
        if not evidence:
            return
        if self.rounds >= 2:
            self.failure = "changed"
            return
        self.rounds += 1
        engine = crew_research.backend()
        for role in self.roles:
            payload: dict[str, Any] = {"问题": self.question, "证据": list(evidence), "专业角色": role,
                "证据版本": version, "未取得的证据": list(missing), "前序专业意见": list(self.steps)}
            if self.review_request:
                payload["本项专业核对原话"] = self.review_request
            if self.trigger and role == "ethan-plans":
                payload["待核对条件原话"] = self.user_clause
            if self.trigger and self.rounds == 1:
                payload["分歧依据"] = self.trigger.model_dump()
            if draft and self.trigger:
                context = draft_review_context(draft, evidence, self.user_clause)
                daily = context.pop("按原始日线复算")
                payload.update(context)
                if daily:
                    payload["按原始日线复算"] = daily
                if claim_hints and daily:
                    points = _claim_checks(draft)
                    for index, finding in enumerate(draft.findings, 1):
                        if issue := daily_answer_conflict(finding.text, self.user_clause, evidence, lead=index == 1):
                            points.setdefault(index, []).append(issue)
                    if points:
                        payload["原句核对提示"] = points
            try:
                async with self.slots:
                    limits = getattr(observe.current_run(), "chat_limits", None)
                    timeout = 105 if engine == "crewai" else 45
                    if limits is not None:
                        if not limits.research_available(reserve_completion=True, extra_requests=2 if engine == "crewai" else 1):
                            raise ChatLimitError("剩余额度不足以完成专业核对、正文和独立核验")
                        timeout = min(timeout, limits.reasoning_time_left())
                    self.emit("analysis_step", stage="review", state="running", summary=f"正在进行{_NAMES[role]}。")
                    with observe.span("specialist", role, inputs=payload, label="review_request", task_id=self.task_id,
                                      data={"engine": engine, "evidence_version": version, "round": self.rounds,
                                            "required": self.required, "upstream": [s["role"] for s in self.steps]}) as stage:
                        async with asyncio.timeout(timeout):
                            if engine == "crewai":
                                checked, used = await crew_research.review(payload, self.session_id)
                                self.calls += used
                            else:
                                self.calls += 1
                                brief = await self.request(payload, instructions, AnalysisReview,
                                                           session_id=self.session_id, specialist=role)
                                if not isinstance(brief, AnalysisReview):
                                    raise ValueError("专业复核未返回可用结果")
                                checked = brief.checked(evidence, draft=payload.get("待核对草稿"), user_clause=self.user_clause)
                        step = {**checked, "role": role, "evidence_version": version}
                        if stage is not None:
                            stage.finish(step, label="checked_review")
                        self.steps.append(step)
            except observe.EvidenceError:
                raise
            except Exception as exc:
                self.failure = ("timeout" if isinstance(exc, TimeoutError) else "budget" if isinstance(exc, ChatLimitError)
                                else "invalid" if isinstance(exc, ValueError) else "unavailable")
                observe.record("analysis.review_rejected", data={"task_id": self.task_id, "role": role,
                               "error_kind": type(exc).__name__, "evidence_version": version, "required": self.required})
                self.emit("analysis_step", stage="review", state="failed", summary=self.notice())
                return
            self.emit("analysis_step", stage="review", state="done", summary=f"{_NAMES[role]}已完成。")
        self.failure = ""

    def notice(self) -> str:
        """对外明确区分专业核对和主答的独立证据审核。"""
        role = self.roles[len(self.steps)]
        pending = "、".join(_NAMES[name] for name in self.roles[len(self.steps) + 1:])
        return (f"{_NAMES[role]}的专业复核未完成（{_REASONS[self.failure]}）。"
                + (f"后续的{pending}未执行。" if pending else ""))

    def verified_delivery(self, answer: AnalysisAnswer) -> AnalysisAnswer:
        """未完成的专业链不能为主答背书，在生成正文和后续摘要之前剔除冒名意见。"""
        if not self.roles or not self.failure:
            return answer
        findings = [item for item in answer.findings if not _ATTRIBUTION.search(item.text)]
        gaps = [gap for gap in answer.limitations if not _ATTRIBUTION.search(gap)]
        if len(findings) == len(answer.findings) and len(gaps) == len(answer.limitations):
            return answer
        observe.record("analysis.attribution_rejected", data={"task_id": self.task_id,
                       "removed_findings": len(answer.findings) - len(findings)})
        if not findings:
            gaps.append("没有可脱离专业署名单独交付的结论。")
        # 专业核对状态由宿主单列，独立主答按实际保留的证据缺口定级。
        status = ("partial" if gaps else "answered") if findings else "insufficient"
        return AnalysisAnswer(status=status, findings=findings, limitations=gaps)

    def outcome(self) -> dict[str, Any]:
        """仅在交付状态附上节点和版本，不把专家原文写入会话摘要。"""
        return {"status": "failed" if self.failure else "completed", "required": self.required,
                **({"objections": len(self.objections),
                    "adopted": sum(d["status"] == "adopted" for d in self.dispositions)} if self.trigger else {}),
                "roles": self.roles, "completed_roles": [s["role"] for s in self.steps],
                "evidence_version": self.version, "reason": self.failure or None}
