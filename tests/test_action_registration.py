"""工具注册与契约守卫测试（六轮 P1-3 / P1-9 / P2-6）

本文件锁定「工具面」的契约，防止以下已修复缺陷回归：
- `from __future__ import annotations` 导致签名注解变成字符串，
  `_infer_schema_from_signature` 静默失效 → 全部工具无 description / 类型恒为
  "string" / 无 required（六轮实测：修复前 31 个工具的 args 里一个 description
  都没有，模型是在"盲选"工具）。
- `Optional[list[dict]]` 被标成 `type:"string"` → 模型把数组序列化成字符串。
- 工具返回结构不统一（0 个含 `ok` 字段），模型无法区分成功/失败。
"""
import json
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.unit

from client.tools import manager, model_can_call
from client.tools.action_manager import normalize_tool_result

# 工具总数基线。**改动工具集必须同步更新此数字**（并同步
# client/ui/src/stores/chat.test.ts 的 ALL_TOOL_NAMES）。
# 31 → 36：spec 62 新增 5 个纯读诊断工具。
# 36 → 34：2026-09-24 参数优化（optimize_strategy）与验证/体检
# （check_strategy_health）整体下线，策略模块将从 0 重构。
# 34 → 35：2026-09-28 scan_strategy 恢复注册（选股器已重建为 scan_market）。
# 35 → 36：2026-09-29 analyze_intraday 新增（分时走势分析，07-02-SPEC）。
# 36 → 37：2026-10-05 纯读聚合工具扩展（62-SPEC 后续）。
# 37 → 38：2026-10-08 get_similar_trades 新增（74-SPEC Ump 边裁检索）。
# 38 → 39：2026-10-08 get_similar_history 新增（78-SPEC 相似K线检索）。
# 39 → 40：2026-10-17 search_research_kb 新增（89-SPEC 研报知识库 RAG 混合检索）。
#   **有意变更**：新工具是 RAG 检索的对外入口，必须进工具面；
#   同时把 `search_research_kb` 加入下面的 TOOLS_REQUIRING_REQUIRED（query 必填）。
# 40 → 42：2026-10-19 记忆工具新增（43-SPEC §3.4）：search_memory / save_memory。
#   **有意变更**：search 四角色可见、save 仅交易策略师。归档不注册为 Action
#   （无对话内使用场景，且会成为无角色归属的孤儿工具），入口只有 REST 端点。
# 42 → 43：2026-10-20 get_trade_plan 新增（读数据库当前生效计划）。
#   **有意变更**：交易计划的权威存储是 MySQL `trade_plan` 表，风控审阅若继续
#   走 read_stock_file 只能读到已废弃的本地 md 路径（对 active 计划必然失败）。
# 43 → 41：106-SPEC 收口计划预览与写入。
# 41 → 43：只读查询当日委托和成交，经宿主路由。
# 43 → 44：分析节点通过宿主工具读取指定交易日分时。
# 44 → 45：宿主按已核实板块调用 DeepSeek 官方搜索。
# 45 → 47：板块轮动与公开盘后复盘各注册一个只读 Action。
# 47 → 48：Spec 119 因子研究归档查询。
# 48 → 46：Spec 123 用一个个股指标入口替换三个旧 Action。
# Spec 124 加入通用计算，Spec 125 加入交易日历，Spec 127 加入股票、板块与指数指标查询。
# 52 → 51：用 query_strategy 合并策略目录和详情。
# 51 → 52：Spec 131 新增上市公司事项进展查询，由普通聊天宿主调用。
# 52 → 53：Spec 132 新增 ETF 对比与持仓穿透查询，由普通聊天宿主调用。
# 53 → 54：Spec 133 新增解禁与股东减持查询，由普通聊天宿主调用。
# 54 → 55：Spec 134 新增机构调研与管理层问答查询，由普通聊天宿主调用。
EXPECTED_TOOL_COUNT = 55

# 语义上必须要求调用方传参的工具（防止误删 required 标记）
TOOLS_REQUIRING_REQUIRED = [
    "calculate_expression",
    "query_trading_day",
    "fin_base_stock_indicator_query",
    "fin_base_market_indicator_query",
    "fin_base_oper_indicator_query",
    "explain_stock_move",
    "query_company_event_progress",
    "query_etf_holdings_comparison",
    "query_stock_unlock_reduction",
    "query_company_ir_activity",
    "backtest_strategy", "review_signal", "scan_strategy",
    "place_order", "read_stock_file",
    "write_stock_file", "web_search",
    "search_research_kb", "search_memory", "save_memory", "search_deepseek_news",
]

# 必须是 array / object 的参数（曾经全部误标为 string）
ARRAY_OR_OBJECT_PARAMS = [
    ("backtest_strategy", "params"),
]


def test_deepseek_news_search_projects_relevant_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-search-key")
    link = "https://www.example.com/energy"
    hit = {"title": "储能产业动态", "url": link, "summary": "报道提到储能装机需求。", "content": "网页原文中的产业数据。",
           "date": "2026-11-23T16:00:00+00:00", "rerank_score": 1.5}

    def post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> httpx.Response:
        assert url == "https://api.deepseek.com/v1/tools/search"
        assert headers == {"Authorization": "Bearer test-search-key"}
        assert json == {"query": "储能概念 A股", "count": 3, "need_content": True}
        return httpx.Response(200, json={"results": [hit, {**hit, "rerank_score": 1.4}]})

    monkeypatch.setattr(httpx, "post", post)
    result = manager.call("search_deepseek_news", query="储能概念 A股", max_results=3)

    assert result["ok"]
    assert result["data"]["results"] == [
        {"title": "储能产业动态", "url": link, "content": "报道提到储能装机需求。", "raw_content": "网页原文中的产业数据。",
         "published_date": "2026-11-23T16:00:00+00:00"},
    ]


class TestRegistration:
    def test_tool_count(self):
        # 排除动态注册的 MCP 工具：其数量取决于 MCP server 是否可达，
        # 计入会让本断言随网络环境飘忽（MCP 可达时 41≠40 假红，掩盖真实回归）。
        mcp_count = len(manager.get_by_tags(["mcp"]))
        assert manager.count() - mcp_count == EXPECTED_TOOL_COUNT, (
            "工具数量变化：请同步更新本常量与前端 chat.test.ts 的 ALL_TOOL_NAMES")

    def test_builtin_business_categories(self) -> None:
        from collections import Counter

        mcp_names = {info["name"] for info in manager.get_by_tags(["mcp"])}
        counts = Counter(manager.get_metadata(name)["category"] for name in manager.names() if name not in mcp_names)
        assert counts == {
            "stock_selection": 5, "instrument_indicators": 8, "market_sectors": 7, "intraday": 4,
            "strategy_research": 5, "news_research": 6, "market_events": 5, "account_plans": 6,
            "files_memory": 5, "utilities": 2, "diagnostics": 2,
        }

    def test_documented_catalog_matches_builtin_registration(self) -> None:
        """注册名单和分类变动时，当前 SPEC 清单必须同步。"""
        import re
        from collections import defaultdict
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "spec" / "implemented (已实现)" / "10-AI工具集SPEC.md"
        section = path.read_text(encoding="utf-8").split("## 2. 当前内置工具清单", 1)[1].split("### ", 1)[0]
        documented = {
            category: re.findall(r"`([a-z0-9_]+)`", tools)
            for category, tools in re.findall(r"^\| `([a-z_]+)` \| ([^|]+) \|$", section, re.M)
        }
        mcp_names = {info["name"] for info in manager.get_by_tags(["mcp"])}
        registered: dict[str, list[str]] = defaultdict(list)
        for name in sorted(set(manager.names()) - mcp_names):
            registered[manager.get_metadata(name)["category"]].append(name)

        assert documented == registered

    def test_strategy_query_is_the_single_catalog_action(self) -> None:
        schema = manager.get_info("query_strategy")["args"]
        assert set(schema["properties"]) == {"strategy_key"}
        assert not schema.get("required")
        assert not manager.has("get_strategy_list")
        assert not manager.has("get_strategy_detail")

    def test_plan_mutation_is_not_model_callable(self) -> None:
        assert not manager.has("write_trade_plan")
        assert not manager.has("generate_trade_plan")

    @pytest.mark.parametrize("name", ["get_today_orders", "get_today_deals", "search_deepseek_news"])
    def test_host_tools_are_not_model_callable(self, name: str) -> None:
        assert manager.has(name)
        assert not model_can_call(name)
        assert not model_can_call(name, role="ethan-plans")

    def test_no_duplicate_names(self):
        names = manager.names()
        assert len(names) == len(set(names))

    def test_scan_strategy_registered(self):
        """scan_strategy 于 2026-09-28 恢复注册（选股器重建为 strategy_scanner.scan_market）"""
        assert manager.has("scan_strategy")

    @pytest.mark.parametrize("name", ["get_similar_trades", "get_similar_history"])
    def test_similarity_queries_require_symbol_in_model_schema(self, name: str) -> None:
        assert manager.get_info(name)["args"]["required"] == ["code"]

    def test_strategy_scanner_prompt_matches_supported_strategies(self) -> None:
        from client.services.strategy_scanner import supported_strategies

        scanner = manager.get_info("scan_strategy")
        keys = supported_strategies()
        assert all(key in scanner["desc"] for key in keys)
        assert "strategy_key" in scanner["args"]["required"]

    def test_every_tool_has_description(self):
        missing = [i["name"] for i in manager.get_all_infos() if len(i["desc"]) < 10]
        assert not missing, f"工具描述过短或缺失: {missing}"

    def test_every_param_has_description(self):
        """签名注解求值必须生效，否则参数描述全部为空（历史缺陷）"""
        bad = []
        for info in manager.get_all_infos():
            for pname, prop in info["args"]["properties"].items():
                if not prop.get("description"):
                    bad.append(f"{info['name']}.{pname}")
        assert not bad, f"缺少参数描述的项: {bad[:10]}"

    def test_param_types_not_all_string(self):
        """类型推导必须生效：不应所有参数都是 string"""
        types = set()
        for info in manager.get_all_infos():
            for prop in info["args"]["properties"].values():
                types.add(prop.get("type"))
        assert "integer" in types, "integer 类型丢失（注解求值可能又失效了）"
        assert "array" in types or "object" in types

    def test_every_tool_has_server_label(self):
        """每个已注册工具都必须有服务端中文标签

        实测根因（2026-09-24）：`chat_api.py` 的 tool 事件用
        `TOOL_LABELS.get(tool_name, tool_name)` —— 缺映射时发**英文原名**；
        而前端 `chat.ts` 的优先级是 `o.label || 前端映射`，服务端一旦给了
        英文名就**不会再回落**前端中文映射。spec 62 新增 5 个工具时漏配本表，
        对话工具卡片就显示英文原名（冒烟脚本当时只断言 name/ok/summary，漏了 label）。
        """
        from client.app.chat_api import TOOL_LABELS

        missing = [n for n in manager.names() if n not in TOOL_LABELS]
        assert not missing, (
            f"以下工具缺服务端中文标签（对话中会显示英文原名）: {missing}；"
            "请在 client/app/chat_api.py 的 TOOL_LABELS 补上")

    def test_llm_tools_have_explicit_timeout(self):
        """含 LLM 调用的工具必须显式配超时（默认 30s 会稳定误杀）

        与 TOOL_LABELS 同类的接线陷阱：spec 62 漏配标签导致对话显示英文原名；
        TOOL_TIMEOUTS 漏配则更隐蔽 —— LLM 调用常超 30s，模型只会收到
        "工具执行超时"。此处列出已知 LLM 类工具，新增时须一并登记。
        """
        from client.app.chat_api import TOOL_TIMEOUTS

        llm_tools = ("analyze_intraday", "review_signal",
                     "backtest_review")
        for name in llm_tools:
            assert TOOL_TIMEOUTS.get(name, 30) > 30, (
                f"{name} 未配置足够超时（LLM 调用会被 30s 默认值误杀）")


class TestSchemaTypes:
    @pytest.mark.parametrize("tool,param", ARRAY_OR_OBJECT_PARAMS)
    def test_array_params_are_array(self, tool, param):
        prop = manager.get_info(tool)["args"]["properties"].get(param)
        assert prop is not None, f"{tool}.{param} 不存在"
        assert prop["type"] in ("array", "object"), (
            f"{tool}.{param} 应为 array/object，实际 {prop['type']}"
            "（Optional[list[...]] 又被降级成 string 了）")

    @pytest.mark.parametrize("tool", TOOLS_REQUIRING_REQUIRED)
    def test_required_declared(self, tool):
        req = manager.get_info(tool)["args"].get("required") or []
        assert req, f"{tool} 应声明至少一个必填参数"


def test_market_indicator_source_scope_belongs_to_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型只看见请求组，固定本地来源由宿主在实际派发前加入。"""
    import asyncio
    from inspect import signature
    from client.tools.turn_calls import local_role_reads

    name = "fin_base_market_indicator_query"
    invoke = manager.get_turn_action_func(name)
    schema = manager.get_info(name)["args"]
    calls: list[dict[str, Any]] = []

    def observe(dispatched: str, **kwargs: Any) -> dict[str, Any]:
        assert dispatched == name
        calls.append(kwargs)
        return {"status": "ok", "results": []}

    monkeypatch.setattr(manager, "call_for_agent", observe)
    token = local_role_reads.set(True)
    try:
        for claim in ({"local_only": False}, {"local_only_groups": []}):
            with pytest.raises(ValueError, match="requests"):
                asyncio.run(invoke(requests=[], **claim))
        asyncio.run(invoke(requests=[]))
    finally:
        local_role_reads.reset(token)

    assert schema["additionalProperties"] is False
    assert list(schema["properties"]) == schema["required"] == list(signature(invoke).parameters) == ["requests"]
    assert calls == [{"requests": [], "local_only": True}]


def test_operating_indicator_comparisons_are_public_and_scope_is_host_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from inspect import signature
    from client.tools.turn_calls import local_role_reads

    name = "fin_base_oper_indicator_query"
    invoke = manager.get_turn_action_func(name)
    schema = manager.get_info(name)["args"]
    calls: list[dict[str, Any]] = []

    def observe(dispatched: str, **kwargs: Any) -> dict[str, Any]:
        assert dispatched == name
        calls.append(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(manager, "call_for_agent", observe)
    token = local_role_reads.set(True)
    try:
        with pytest.raises(ValueError, match="requests, comparisons"):
            asyncio.run(invoke(requests=[], comparisons=[], local_only=False))
        asyncio.run(invoke(requests=[], comparisons=[]))
    finally:
        local_role_reads.reset(token)

    assert schema["additionalProperties"] is False
    assert schema["required"] == ["requests"]
    assert list(schema["properties"]) == list(signature(invoke).parameters) == ["requests", "comparisons"]
    assert calls == [{"requests": [], "comparisons": [], "local_only": True}]


def test_company_event_action_is_read_only_and_host_scoped() -> None:
    from client.tools.turn_calls import READ_TOOLS, local_read_arguments

    name = "query_company_event_progress"
    schema = manager.get_info(name)["args"]
    arguments = {"symbol": "600519.SH", "event_type": "buyback"}

    assert name in READ_TOOLS
    assert not model_can_call(name)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["symbol", "event_type"]
    assert list(schema["properties"]) == ["symbol", "event_type", "selector", "known_at", "fields", "activity_month"]
    assert local_read_arguments(name, arguments) == {**arguments, "local_only": True}
    assert manager.call(name, **{**arguments, "event_type": "rights_issue"})["status"] == "invalid_request"


def test_etf_holdings_is_read_only_and_host_scoped() -> None:
    """普通聊天执行该工具，内部版本引用和本地限制不进入公开参数。"""
    from client.tools.turn_calls import READ_TOOLS, local_read_arguments

    name = "query_etf_holdings_comparison"
    schema = manager.get_info(name)["args"]
    arguments = {"symbols": ["588000.SH", "588080.SH"], "fields": ["overlap"]}

    assert name in READ_TOOLS
    assert not model_can_call(name)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["symbols"]
    assert set(schema["properties"]) == {
        "symbols", "fields", "known_at", "report_end", "report_selection", "report_type", "amounts",
    }
    assert local_read_arguments(name, arguments) == {**arguments, "local_only": True}
    assert manager.call(name, symbols=["588000.SH", "588000.SH"])["status"] == "invalid_request"


def test_stock_unlock_reduction_is_read_only_and_host_scoped() -> None:
    """验证普通聊天宿主注册及本地只读约束。"""
    from client.tools.turn_calls import READ_TOOLS, local_read_arguments

    name = "query_stock_unlock_reduction"
    schema = manager.get_info(name)["args"]
    args = {"symbol": "688295.SH", "topics": ["reduction"]}
    assert name in READ_TOOLS
    assert not model_can_call(name)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["symbol", "topics"]
    assert set(schema["properties"]) == {"symbol", "topics", "known_at", "window", "selector", "fields"}
    assert local_read_arguments(name, args) == {**args, "local_only": True}
    assert manager.call(name, **{**args, "symbol": "588000.SH"})["status"] == "invalid_request"


def test_company_ir_action_is_read_only_and_host_scoped() -> None:
    """只有普通聊天宿主可分发机构调研 Action 及其历史本地限制。"""
    from client.tools.turn_calls import READ_TOOLS, local_read_arguments

    name = "query_company_ir_activity"
    args = {"symbol": "300308.SZ", "view": "topic"}
    schema = manager.get_info(name)["args"]
    assert name in READ_TOOLS and not model_can_call(name) and not model_can_call(name, role="ethan-plans")
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["symbol", "view"]
    assert "local_only" not in schema["properties"]
    assert local_read_arguments(name, args) == {**args, "local_only": True}
    assert manager.call(name, **{**args, "symbol": "588000.SH"})["status"] == "invalid_request"


def test_market_indicator_reuse_keeps_host_group_scope() -> None:
    """同义公开字段可以复用；限制的请求组不同须独立读取。"""
    from client.tools.turn_calls import TurnCalls

    turn = TurnCalls(limit=3)
    target = {"type": "stock", "code": "300750.SZ"}
    group = {"target": target, "metrics": [{"name": "DIF"}], "period": "30m"}
    args = {"requests": [group, {**group, "period": "5m"}]}
    calls: list[int] = []

    def read() -> dict[str, int]:
        calls.append(1)
        return {"count": len(calls)}

    def dispatch(groups: list[dict[str, Any]], **scope: Any) -> tuple[Any, bool]:
        return turn.run("fin_base_market_indicator_query", {"requests": groups, **scope}, read)

    first = dispatch(args["requests"], local_only_groups=[0])
    equivalent = dispatch([{**group, "metrics": [{"name": "macd_dif"}]}, args["requests"][1]],
                          local_only=False, local_only_groups=[0])
    changed = dispatch(args["requests"], local_only_groups=[1])
    unrestricted = dispatch(args["requests"])

    assert first == ({"count": 1}, False) and equivalent == ({"count": 1}, True)
    assert changed == ({"count": 2}, False) and unrestricted == ({"count": 3}, False)


def test_market_indicator_trace_keeps_business_status() -> None:
    """执行成功的工具仍可只有部分业务数据，详情保留分项数与结果状态。"""
    from client.infra.agent_observability import _framework_tool_output
    from client.infra.trace_tree import project_tool_evidence

    preview = _framework_tool_output("fin_base_market_indicator_query", {"status": "partial", "results": [{}, {}]})
    _, saved = project_tool_evidence(None, preview)

    assert saved["items_count"] == 2 and saved["outcome"] == "partial"


class TestStrategyReviewPermissions:
    def test_signal_review_returns_result_without_saving(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import Mock
        from client.services import feature_extractor, signal_reviewer
        from client.tools.strategy_tools import review_signal

        save = Mock()
        monkeypatch.setattr(signal_reviewer, "save_review", save)
        monkeypatch.setattr(feature_extractor, "build_snapshot", Mock(return_value={"date": "2026-11-13"}))
        monkeypatch.setattr(signal_reviewer, "review_signal", Mock(return_value={"verdict": "strong", "score": 85}))

        result = review_signal("600519", "macd-cross", "buy", date="2026-11-13")

        assert result["data"]["verdict"] == "strong"
        save.assert_not_called()

    def test_backtest_review_always_calculates_without_saving(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import Mock
        from client.services import signal_reviewer
        from client.services.backtester import Backtester
        from client.tools.strategy_tools import backtest_review

        backtest = {"strategy_key": "macd-cross", "stock_code": "600519.SH"}
        review = Mock(return_value={**backtest, "baseline": {}, "filtered": {}, "reviews": []})
        monkeypatch.setattr(Backtester, "run", Mock(return_value=backtest))
        monkeypatch.setattr(signal_reviewer, "review_backtest", review)

        result = backtest_review("macd-cross", "600519")

        review.assert_called_once_with(backtest, save=False)
        assert result["strategy_key"] == "macd-cross"
        assert "save" not in manager.get_info("backtest_review")["args"]["properties"]


class TestReturnContract:
    """normalize_tool_result：LLM 边界的统一返回契约"""

    def test_adds_ok_true_for_data_dict(self):
        assert normalize_tool_result({"data": []})["ok"] is True

    def test_adds_ok_false_for_error_dict(self):
        out = normalize_tool_result({"error": "boom"})
        assert out["ok"] is False
        assert out["error"] == "boom"

    def test_error_without_message_gets_placeholder(self):
        out = normalize_tool_result({"ok": False})
        assert out["ok"] is False and out["error"]

    def test_preserves_existing_keys(self):
        """只增不删：既有字段（total/note/direction）必须原样保留"""
        src = {"data": [], "total": 3, "note": "n", "direction": "top"}
        out = normalize_tool_result(src)
        for k, v in src.items():
            assert out[k] == v

    def test_does_not_mutate_input(self):
        src = {"data": []}
        normalize_tool_result(src)
        assert "ok" not in src

    def test_none_and_scalars_wrapped(self):
        assert normalize_tool_result(None) == {"ok": True, "data": None}
        assert normalize_tool_result([1, 2]) == {"ok": True, "data": [1, 2]}
        assert normalize_tool_result("x") == {"ok": True, "data": "x"}

    def test_call_returns_verbatim(self):
        """ActionManager.call 保持透明直通（观测性契约：逐字段相等）"""
        from client.tools.action_manager import ActionManager
        m = ActionManager()

        @m.action(name="probe_verbatim", desc="透明直通验证工具")
        def probe_verbatim() -> dict:
            return {"data": "x"}

        assert m.call("probe_verbatim") == {"data": "x"}

    def test_call_propagates_exception(self):
        """ActionManager.call 不吞异常（由上层边界负责转成模型可读错误）"""
        from client.tools.action_manager import ActionManager
        m = ActionManager()

        @m.action(name="probe_boom", desc="异常传播验证工具")
        def probe_boom() -> dict:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            m.call("probe_boom")


class TestToolOutputsAreJsonSerializable:
    """工具返回值必须可 JSON 序列化（chat_api 会 json.dumps 后回灌模型）"""

    @pytest.mark.parametrize("call_kwargs", [
        ("fin_base_stock_indicator_query", {"requests": []}),
        ("fin_base_market_indicator_query", {"requests": []}),
        ("fin_base_oper_indicator_query", {"requests": []}),
        ("stock_select", {"count": 0}),
        ("explain_stock_move", {"symbol": "300750.SZ", "sessions": 0}),
        ("fin_base_stock_indicator_query", {"requests": [{"symbols": ["600519.SH"], "metrics": ["未覆盖"]}]}),
        ("place_order", {"stock_code": "", "side": "", "qty": 0}),
        ("place_order", {"stock_code": "600519", "side": "buy", "qty": 150}),
        ("cancel_order", {"order_id": ""}),
    ])
    def test_serializable(self, call_kwargs):
        name, kwargs = call_kwargs
        r = normalize_tool_result(manager.call(name, **kwargs))
        assert json.dumps(r, ensure_ascii=False) is not None
        assert "ok" in r
