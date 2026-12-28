"""本轮只读工具执行复用，不改变各子任务的结果和权限。"""
from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Any, Callable, Literal

from client.infra import execution_evidence as evidence
from client.infra.rag_evidence import action_phase_id
from client.tools.deps import normalize_code_or_raw
from client.tools import query_freshness

READ_TOOLS = frozenset({
    "calculate_expression", "query_trading_day",
    "fin_base_stock_indicator_query", "fin_base_market_indicator_query", "fin_base_oper_indicator_query",
    "query_company_event_progress", "query_etf_holdings_comparison",
    "query_stock_unlock_reduction", "query_company_ir_activity",
    "get_market_overview", "get_archived_daily_prices", "get_portfolio",
    "get_archived_stock_candidates", "stock_select", "explain_stock_move", "read_benchmark_market",
    "get_today_orders", "get_today_deals",
    "get_stock_news", "get_trade_plan", "query_plan_disclosures", "get_market_status",
    "get_sector", "get_sector_sentiment", "get_sector_list", "get_sector_members",
    "get_sector_rotation", "sector_rotation.resolve_board",
    "get_5day_intraday", "get_intraday_data", "get_report_data", "query_strategy",
    "get_morning_brief", "get_post_market_review", "get_macro_indicators", "get_calendar_events",
    "get_catalyst_events", "get_news_sentiment", "get_data_health", "get_system_health", "get_factor_research_report",
    "search_research_kb", "search_memory", "list_stock_files", "read_stock_file",
    "fetch_concept_history", "get_public_daily_closes", "get_public_stock_daily", "search_deepseek_news",
    "mcp_tavily_search", "mcp_tavily_tavily_search",
})
_CODE_TOOLS = frozenset({
    "get_stock_news", "get_trade_plan", "query_plan_disclosures",
    "get_5day_intraday", "get_intraday_data", "get_report_data", "list_stock_files", "read_stock_file",
})
# 这些查询不创建采集作业、审批、记忆或外部搜索。限流由各数据源自行控制。
_RETRYABLE_READS = frozenset({
    "fin_base_stock_indicator_query", "fin_base_market_indicator_query", "get_market_overview", "get_intraday_data", "get_5day_intraday",
    "get_report_data", "get_trade_plan", "query_plan_disclosures", "get_sector_rotation",
    "get_morning_brief", "get_post_market_review", "get_portfolio", "get_today_orders", "get_today_deals",
})
_TRANSIENT_ERRORS = frozenset({"upstream_timeout", "source_timeout", "connection_error"})


@dataclass(frozen=True, slots=True)
class _CallResult:
    """缓存业务值及其原始提交与消费版本。"""

    value: Any
    origin: tuple[str, str] | None
    research_delivery: str | None
    producer: evidence.ToolCallReceipt | None


class TurnCalls:
    """同一轮内共享在途结果，按真实执行计预算。"""

    def __init__(self, limit: int = 24) -> None:
        self._lock = Lock()
        self._calls: dict[str, Future[_CallResult]] = {}
        self._remaining = limit

    @property
    def remaining(self) -> int:
        """返回本轮可再执行的只读调用数，并行派发仍以实际争用为准。"""
        with self._lock:
            return self._remaining

    def run(
        self, name: str, arguments: dict[str, Any], invoke: Callable[[], Any], *,
        receipt: evidence.ToolCallReceipt | None = None, retry_transient: bool = False,
        on_retry: Callable[[str], None] | None = None,
    ) -> tuple[Any, bool]:
        """返回工具结果和复用标记；写操作不纳入缓存。"""
        if name == "search_research_kb":
            from client.tools.knowledge_tools import report_search_arguments

            arguments = report_search_arguments(arguments)
        with evidence.span("tool_consumption", name, inputs=arguments, label="effective_arguments",
                           owner="turn_calls") as consumption:
            if consumption is not None:
                receipt = receipt or evidence.ToolCallReceipt()
                receipt.consumption_span_id = consumption.span_id
            return self._run(name, arguments, invoke, consumption, receipt, retry_transient, on_retry)

    def _run(
        self, name: str, arguments: dict[str, Any], invoke: Callable[[], Any], consumption: evidence.Span | None,
        receipt: evidence.ToolCallReceipt | None, retry_transient: bool, on_retry: Callable[[str], None] | None,
    ) -> tuple[Any, bool]:
        """只为命中一次实际执行的调用保存可供其他子任务引用的结果。"""
        key = ""
        if name in READ_TOOLS:
            args = dict(arguments)
            indicator_query = name in {"fin_base_stock_indicator_query", "fin_base_market_indicator_query"}
            if (indicator_query or name == "get_intraday_data") and args.get("local_only") is False:
                args.pop("local_only")
            if name == "fin_base_stock_indicator_query" and args.get("snapshot_only") is False:
                args.pop("snapshot_only")
            if name == "fin_base_market_indicator_query":
                scope = args.get("local_only_groups")
                if scope is None or scope == []:
                    args.pop("local_only_groups", None)
                elif isinstance(scope, list) and all(type(i) is int for i in scope):
                    args["local_only_groups"] = sorted(set(scope))
            if indicator_query and isinstance(args.get("requests"), list):
                from client.services.market_indicator_contract import MarketIndicatorInput
                from client.services.stock_indicators import IndicatorInput
                from pydantic import ValidationError

                schema = MarketIndicatorInput if name == "fin_base_market_indicator_query" else IndicatorInput
                try:
                    query = schema.model_validate({"requests": args["requests"]})
                except ValidationError:
                    pass  # 保留原输入作为键，由工具按契约返回非法参数。
                else:
                    args.update(query.model_dump(exclude_none=True))
            if name in _CODE_TOOLS:
                for field in ("code", "stock_code"):
                    if isinstance(args.get(field), str):
                        args[field] = normalize_code_or_raw(args[field])
            key = json.dumps([name, args], sort_keys=True, ensure_ascii=False)
        refreshing = False
        with self._lock:
            future = self._calls.get(key) if key else None
            if future is not None and future.done() and future.exception() is None:
                cached_value = future.result().value
                state = cached_value.get("freshness") if isinstance(cached_value, dict) else None
                # 公开日线补查仅执行一次，失败也保留到本轮结束。
                if name not in {"get_public_daily_closes", "get_public_stock_daily"} and query_freshness.needs_reread(state):
                    future = None
                    refreshing = True
            reused = future is not None
            if future is None:
                if self._remaining <= 0:
                    result = {"error": "本轮工具执行次数已达上限", "reason_code": "tool_budget_exhausted"}
                    if consumption is not None:
                        consumption.finish(status="failed", error_code="tool_budget_exhausted", data={"dispatched": False})
                    return result, False
                self._remaining -= 1
                future = Future()
                if key:
                    self._calls[key] = future
        if reused:
            cached = future.result()
            if receipt is not None:
                receipt.reused = True
                if (consumption is not None and cached.origin is not None and cached.producer is not None
                        and cached.origin[0] == consumption.run.trace_id):
                    receipt.reused_from_span_id = cached.producer.span_id
                    receipt.raw_payload_id = cached.producer.raw_payload_id
            if consumption is not None:
                if cached.origin is None:
                    consumption.run.mark_missing("reused_tool_without_source", span_id=consumption.span_id)
                    ref = consumption.finish(cached.value, label="consumed_tool_value", data={"reused": True})
                else:
                    source_trace_id, source_payload_id = cached.origin
                    ref = consumption.run.reference_payload(
                        source_trace_id, source_payload_id, "reused_tool_result", consumer_span_id=consumption.span_id,
                    )
                    research_delivery = cached.research_delivery
                    phase = action_phase_id() if research_delivery else None
                    if phase and research_delivery:
                        consumption.run.rag.reuse(phase, research_delivery)
                    consumption.finish(data={"reused": True, "payload_id": ref,
                                             **({"source_payload_id": research_delivery} if research_delivery else {})})
                if receipt is not None:
                    receipt.consumed_payload_id = ref
            return deepcopy(cached.value), True
        try:
            def dispatch() -> Any:
                """每次实际执行单独登记工具节点。"""
                with evidence.capture_tool_span(name, receipt):
                    return invoke()

            def reserve_retry(reason: str) -> bool:
                """同一次只读调用最多补查一次，所有并发消费者共用预算和结果。"""
                groups = arguments.get("requests") or []
                stale_quote = (name == "fin_base_stock_indicator_query" and reason == "data_stale" and not refreshing
                               and bool(groups) and all((g.get("time") or {}).get("mode", "latest") == "latest"
                               and not g.get("known_at") and bool({"last_price", "change_pct"} & set(g.get("metrics", [])))
                               for g in groups))
                if not retry_transient or name not in _RETRYABLE_READS or not (stale_quote or reason in _TRANSIENT_ERRORS):
                    return False
                limits = getattr(evidence.current_run(), "chat_limits", None)
                with self._lock:
                    if self._remaining <= 0 or (limits is not None and monotonic() >= limits.deadline):
                        return False
                    self._remaining -= 1
                evidence.record("tool.retry", data={"name": name, "reason": reason, "attempt": 2,
                                                    "previous_span_id": receipt.span_id if receipt else None})
                if receipt is not None:
                    receipt.span_id = receipt.raw_payload_id = None
                if on_retry is not None:
                    on_retry(reason)
                return True

            try:
                result = dispatch()
            except (TimeoutError, ConnectionError) as error:
                if not reserve_retry("upstream_timeout" if isinstance(error, TimeoutError) else "connection_error"):
                    raise
                result = dispatch()
            else:
                if isinstance(result, dict) and not result.get("retry_after"):
                    state = result.get("freshness")
                    reason = (str(result.get("reason_code") or result.get("error_code") or "") if result.get("error") else
                              "data_stale" if isinstance(state, dict) and state.get("status") == "stale" else "")
                    if reason and reserve_retry(reason):
                        result = dispatch()
            origin = None
            research_delivery = None
            if consumption is not None:
                if name == "search_research_kb":
                    research_delivery = consumption.run.rag.action_delivery(action_phase_id())
                saved = consumption.finish(result, label="consumed_tool_value", data={"reused": False})
                if receipt is not None:
                    receipt.consumed_payload_id = saved
                if saved:
                    origin = consumption.run.trace_id, saved
            future.set_result(_CallResult(deepcopy(result) if key else result, origin, research_delivery, receipt))
            return result, False
        except BaseException as exc:
            future.set_exception(exc)
            raise


current_turn_calls: ContextVar[TurnCalls | None] = ContextVar("qtrader_turn_calls", default=None)
local_role_reads: ContextVar[bool] = ContextVar("qtrader_local_role_reads", default=False)
_SimilarScope = Literal["all", "watchlist", "unsupported"]
similar_history_scope: ContextVar[_SimilarScope | None] = ContextVar("qtrader_similar_history_scope", default=None)
SIMILAR_SCOPE_UNSUPPORTED = "相似走势目前支持全市场和自选股，无法限定到所问的行业、板块或其他股票池。"
_WATCHLIST_SCOPE = re.compile(r"(?:在|从|只查|只搜|只要|只看|仅限)(?:我(?:的)?|当前|本机)?自选"
                              r"|自选(?:股|列表|池)?(?:里|内|中)")
_ALL_SIMILAR_SCOPE = re.compile(r"(?:在|从|搜|查|扫描|范围(?:是|为)?|改(?:成|用|为)|放开到)全市场"
                                r"|全市场(?:里|内|中|搜索|检索)")
_RESTRICTED_SIMILAR_SCOPE = re.compile(
    r"(?:只(?:要|看|查|搜|在|从|用)|仅(?:限|看|在|从|用)|限定(?:在|为)?|(?<!不)限于|在|从)"
    r"[^，。！？；,;]{0,20}?(?:板块|行业|概念|成分股|[\u4e00-\u9fff]{1,6}股)"
    r"(?:里|内|中|的(?=历史|相似)|(?=寻找|检索|查询|筛|找|搜|[，。！？；,;]|$))"
)
_NEGATED_SCOPE = re.compile(r"(?:别|勿|不(?:要|用|必|想|能|允许)?)(?:\s|再|只|去|改|扩大|按|用|在|从|查|看|搜|取){0,4}$")


def _affirmed_scopes(pattern: re.Pattern[str], question: str) -> Iterator[re.Match[str]]:
    """只读取用户选择的股票池，忽略「不要从全市场查」等否定表达。"""
    for match in pattern.finditer(question):
        if not _NEGATED_SCOPE.search(question[max(0, match.start() - 10):match.start()]):
            yield match


@contextmanager
def bind_similar_history_scope(question: str) -> Iterator[_SimilarScope | None]:
    """把原问中的股票池限制绑定到本次角色执行。"""
    scope = similar_history_scope.get()
    if scope is not None:
        yield scope
        return
    # 按原问顺序处理范围，允许用户先提全市场，随后进一步限定。
    matches: list[tuple[int, _SimilarScope]] = []
    for match in _affirmed_scopes(_RESTRICTED_SIMILAR_SCOPE, question):
        mention = match[0]
        if "自选" not in mention and "全市场" not in mention:
            matches.append((match.start(), "unsupported"))
    matches.extend((match.start(), "watchlist") for match in _affirmed_scopes(_WATCHLIST_SCOPE, question))
    matches.extend((match.start(), "all") for match in _affirmed_scopes(_ALL_SIMILAR_SCOPE, question))
    scope = max(matches, key=lambda match: match[0])[1] if matches else None
    token = similar_history_scope.set(scope)
    try:
        yield scope
    finally:
        similar_history_scope.reset(token)


def local_read_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """将只读工具绑定到本地来源，没有本地读取契约的工具不派发。"""
    if name not in READ_TOOLS or name in {
        "fetch_concept_history", "get_public_daily_closes", "get_public_stock_daily", "query_plan_disclosures", "search_deepseek_news",
        "mcp_tavily_search", "mcp_tavily_tavily_search",
    }:
        return None
    if name in {"fin_base_stock_indicator_query", "fin_base_market_indicator_query", "fin_base_oper_indicator_query",
                "query_company_event_progress", "query_etf_holdings_comparison", "query_stock_unlock_reduction",
                "query_company_ir_activity",
                "read_benchmark_market",
                "get_intraday_data", "get_sector_list", "get_sector_members", "get_sector_sentiment"}:
        return {**arguments, "local_only": True}
    if name == "get_stock_news":
        return {**arguments, "indexed_only": True}
    if name == "explain_stock_move":
        return {**arguments, "source_mode": "local"}
    if name == "get_sector":
        return {**arguments, "view": "local_snapshot"}
    return arguments


def effective_arguments(func: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """为同一工具填入默认参数，使显式默认值与省略参数使用同一个键。"""
    bound = inspect.signature(func).bind(**kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)
