"""在真实供应商请求发送前限制轮次、时间与每主体当日模型预算。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from math import isfinite
from threading import Lock
from time import monotonic, time
from typing import Any

from client.services.app_config import checked_section as section
from client.services.llm_cost import estimate_cost_detail, load_pricing
from client.services.local_db import get_db

_MILLION = Decimal(1_000_000)
_UNIT = Decimal("0.00000001")
_analysis_owner: ContextVar[int] = ContextVar("chat_analysis_owner", default=0)
_model_phase: ContextVar[str | None] = ContextVar("chat_model_phase", default=None)


class ChatLimitError(RuntimeError):
    """本次调用没有获得预算许可，不能派发给供应商。"""


class ChatLimits:
    """同一执行根在不同线程、框架和重试间共享一次计数。"""

    def __init__(self, principal: str, trace_id: str, config: dict[str, Any]) -> None:
        self.principal = principal
        self.trace_id = trace_id
        self.remaining = int(config.get("model_attempts", 48))
        self.output_limit = int(config.get("max_output_tokens", 8192))
        duration = float(config.get("deadline_seconds", 300))
        self.reserved_attempt_seconds = float(config.get("reserved_attempt_seconds", 25))
        self.deadline = monotonic() + duration
        self.lock = Lock()
        self._completion_slots: dict[int, int] = {}
        self.denials: dict[str, str] = {}
        self.cap = Decimal(str(config["daily_cny"])) if config.get("daily_cny") is not None else None
        self.windows = config.get("billing_context_tokens", {})
        if (self.remaining < 1 or self.output_limit < 1 or not isfinite(duration) or duration <= 0 or
                not isfinite(self.reserved_attempt_seconds) or self.reserved_attempt_seconds <= 0 or
                not isinstance(self.windows, dict) or (self.cap is not None and (not self.cap.is_finite() or self.cap <= 0))):
            raise ValueError("对话预算配置无效")

    def reasoning_time_left(self) -> float:
        """独立研判为后续正文与审稿各预留一次派发的时间。"""
        seconds = self.deadline - monotonic() - 2 * self.reserved_attempt_seconds
        if seconds <= 0:
            raise ChatLimitError("本轮剩余时间不足以在独立研判后生成并核验正文。")
        return seconds

    @contextmanager
    def analysis_task(self, task_id: int) -> Iterator[None]:
        """并行分析在同一轮中分别保留起草和末审预算，结束时释放余额。"""
        with self.lock:
            free = self.remaining - sum(self._completion_slots.values())
            self._completion_slots[task_id] = 2 if free >= 2 else 0
        token = _analysis_owner.set(task_id)
        try:
            yield
        finally:
            _analysis_owner.reset(token)
            with self.lock:
                self._completion_slots.pop(task_id, None)

    @staticmethod
    @contextmanager
    def model_phase(phase: str | None) -> Iterator[None]:
        """将真实供应商派发绑定到当前分析阶段。"""
        token = _model_phase.set(phase)
        try:
            yield
        finally:
            _model_phase.reset(token)

    def research_available(self, *, reserve_completion: bool = False, extra_requests: int = 0) -> bool:
        """补查或专业复核前核对额外请求额度，原子保留正文和独立核验的份额。"""
        with self.lock:
            owner = _analysis_owner.get()
            own = self._completion_slots.get(owner, 0)
            available = self.remaining - sum(self._completion_slots.values()) + own
            needed = (2 if reserve_completion or own < 2 else 3) + extra_requests
            allowed = available >= needed and self.deadline - monotonic() > 2 * self.reserved_attempt_seconds
            if allowed and reserve_completion and owner in self._completion_slots:
                self._completion_slots[owner] = 2
            return allowed

    def reserve(self, attempt_id: str, body: dict[str, Any], *, kind: str = "model_attempt") -> BudgetCharge | None:
        """先争用本轮派发次数，再为按 token 计费的供应商请求预留最大金额。"""
        with self.lock:
            if monotonic() >= self.deadline:
                raise ChatLimitError("本轮已到截止时间")
            if self.remaining <= 0:
                raise ChatLimitError("本轮模型请求次数已达上限")
            owner = _analysis_owner.get()
            own = self._completion_slots.get(owner, 0)
            available = self.remaining - sum(self._completion_slots.values()) + own
            phase = _model_phase.get()
            after = (1 if phase in {"analysis_answer", "analysis_revision"} else
                     0 if phase == "analysis_audit" else own)
            if available <= after:
                raise ChatLimitError("剩余请求额度已为正文和独立核验预留。")
            if owner in self._completion_slots:
                self._completion_slots[owner] = after
            self.remaining -= 1
        if self.cap is None:
            return None
        model = body.get("model")
        entry = load_pricing()["pricing"].get(model, {})
        blocks = [entry.get(k) for k in (("peak", "off_peak") if entry.get("kind") == "peak_offpeak" else ("uniform",))]
        context_tokens = self.windows.get(model)
        input_only = kind in {"embedding", "rerank"}
        batches = 1
        if input_only:
            items = body.get("input") if kind == "embedding" else (
                (body.get("input") or body).get("documents"))
            if isinstance(items, list) and items:
                batches = len(items)
            elif not isinstance(items, str) or not items:
                raise ChatLimitError("无法核实批量向量或重排请求的输入规模")
        output_tokens = 0 if input_only else body.get(
            "max_output_tokens", body.get("max_completion_tokens", body.get("max_tokens")),
        )
        if (entry.get("currency") != "CNY" or type(context_tokens) is not int or context_tokens <= 0
                or type(output_tokens) is not int or not (0 if input_only else 1) <= output_tokens <= self.output_limit
                or any(not b or b.get("cache_miss") is None or b.get("output") is None for b in blocks)):
            raise ChatLimitError("金额预算需要已核验的模型上下文上限、输出上限和人民币费率")
        inputs = max(Decimal(str(max(b["cache_miss"], b.get("cache_hit") or 0))) for b in blocks)
        outputs = max(Decimal(str(b["output"])) for b in blocks)
        amount = ((inputs * context_tokens * batches + outputs * output_tokens) / _MILLION).quantize(_UNIT, rounding=ROUND_CEILING)
        at = time()
        rates = estimate_cost_detail(model, 0, 0, at=at)
        if rates["status"] != "ok":
            raise ChatLimitError("模型当前时段缺少可结算费率")
        day = datetime.fromtimestamp(at, timezone(timedelta(hours=8))).date()
        charge = BudgetCharge(attempt_id, self.principal, day, amount, rates, input_only=input_only)
        conn = get_db().get_conn()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("INSERT INTO agent_budget_day (principal,budget_day) VALUES (%s,%s) "
                            "ON DUPLICATE KEY UPDATE committed=committed", (self.principal, day))
                cur.execute("UPDATE agent_budget_day SET committed=committed+%s WHERE principal=%s AND budget_day=%s "
                            "AND committed+%s<=%s", (amount, self.principal, day, amount, self.cap))
                if cur.rowcount != 1 and amount != 0:
                    raise ChatLimitError("该用户当日模型预算不足")
                cur.execute("INSERT INTO agent_budget_attempt (attempt_id,principal,budget_day,trace_id,reserved) "
                            "VALUES (%s,%s,%s,%s,%s)", (attempt_id, self.principal, day, self.trace_id, amount))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        return charge


class BudgetCharge:
    """仅凭有效供应商计数结算；重复结算或缺失用量都不会释放额外额度。"""

    def __init__(self, key: str, principal: str, day: date, reserved: Decimal, rates: dict[str, Any], *, input_only: bool = False) -> None:
        self.key, self.principal, self.day, self.reserved, self.rates = key, principal, day, reserved, rates
        self.input_only = input_only

    def settle(self, usage: dict[str, Any]) -> None:
        inputs = usage.get("prompt_tokens", usage.get("input_tokens", usage.get("total_tokens") if self.input_only else None))
        outputs = usage.get("completion_tokens", usage.get("output_tokens", 0 if self.input_only else None))
        if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0:
            return
        cached = usage.get("cached_tokens", 0)
        if type(cached) is not int or not 0 <= cached <= inputs:
            return
        miss = Decimal(str(self.rates["input_per_1k"]))
        hit = self.rates["cache_hit_per_1k"]
        if hit is None and cached:
            return
        amount = (((inputs - cached) * miss + cached * Decimal(str(hit or 0)) +
                   outputs * Decimal(str(self.rates["output_per_1k"]))) / 1000).quantize(_UNIT, rounding=ROUND_CEILING)
        conn = get_db().get_conn()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("UPDATE agent_budget_attempt SET settled=%s WHERE attempt_id=%s AND settled IS NULL",
                            (amount, self.key))
                if cur.rowcount:
                    cur.execute("UPDATE agent_budget_day SET committed=committed-%s+%s WHERE principal=%s AND budget_day=%s",
                                (self.reserved, amount, self.principal, self.day))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def for_execution(principal: str, trace_id: str, entrypoint: str) -> ChatLimits | None:
    """只有用户对话和交互式计划共享这项用户级预算。"""
    return ChatLimits(principal, trace_id, section("chat_control")) if entrypoint in {
        "chat.web", "chat.feishu", "plan.preview",
    } else None


def limit_body(body: dict[str, Any], limits: ChatLimits | None) -> dict[str, Any]:
    """在 HTTP 序列化之前约束供应商实际收到的输出上限。"""
    if limits is None or not (isinstance(body.get("messages"), list) or "max_output_tokens" in body):
        return body
    field = next((key for key in ("max_output_tokens", "max_completion_tokens") if key in body), "max_tokens")
    requested = body.get(field, limits.output_limit)
    if type(requested) is not int or requested <= 0:
        raise ChatLimitError("模型输出上限无效")
    return {**body, field: min(requested, limits.output_limit)}
