"""Supervisor 调度测试（spec 97 Phase 2）

覆盖：

- 确定性路由：典型问法 → 预期角色；无命中 → `direct`
- 调度契约字段齐全（route / reason / confidence / requires_confirmation）
- 围栏：子 agent 数量上限、单角色失败与超时的如实上报
- 编排：多角色顺序执行、结果回传、汇总

一律使用替身 agent，不调用真实模型 —— 路由与编排是确定性契约，
模型输出质量不在本文件范围内（另见 `tests/eval/`）。
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_llm_intent(monkeypatch):
    """意图识别默认回落关键词路由：单测不触网

    LLM 识别分支（含澄清、非法角色、超时回落）由
    `tests/test_intent_recognizer.py` 用注入替身覆盖，这里只关心编排。
    """
    import client.services.intent_recognizer as mod

    monkeypatch.setattr(mod, "_default_call", lambda *_a, **_k: "")

from client.app.supervisor import (
    MAX_ROLE_STEPS,
    RouteDecision,
    _is_tool_failure,
    _merge_role_results,
    _roles_to_reassign,
    _run_role_once,
    _tool_summary,
    classify_route,
    merge_results,
    needs_confirmation,
    run_supervisor,
)


# ── 替身 ──


class _Ev:
    """模拟 Agently instant 流事件（解析只依赖 path / value / source）"""

    def __init__(self, path: str = "", value=None, source: str = ""):
        self.path = path
        self.value = value
        self.source = source


def _tool_start_event(action_id: str) -> "_Ev":
    return _Ev(path=f"runtime.progress.actions.{action_id}.started")


def _tool_result_event(action_id: str, ok: bool = True, result=None,
                       kwargs: dict | None = None,
                       kind: str = "action_completed") -> "_Ev":
    record: dict = {"action_name": action_id, "success": ok}
    if result is not None:
        record["result"] = result
    if kwargs is not None:
        record["kwargs"] = kwargs
    return _Ev(
        path=f"runtime.progress.action_observation.{kind}",
        value={"meta": {"action_observation": {"payload": {"record": record}}}},
    )


def _result_event(text: str) -> "_Ev":
    return _Ev(path="result", value=text)


class _FakeExecution:
    def __init__(self, agent: "FakeAgent"):
        self._agent = agent
        self._message = None
        self.request = SimpleNamespace(settings=_FakeSettings())
        agent.execution_settings.append(self.request.settings)

    def input(self, message=None, **_kwargs):
        self._message = message
        return self

    def set_execution_prompt(self, key, value):
        """记录注入的执行期提示（多轮历史经此传入）"""
        self._agent.execution_prompts.append((key, value))
        return self

    async def async_cancel(self, reason: str = "", timeout: float = 0):
        """硬上限 / 超时时会显式取消执行"""
        self._agent.cancel_calls.append(reason)
        return None

    async def async_get_text(self):
        self._agent.calls.append(self._message)
        if self._agent.delay:
            await asyncio.sleep(self._agent.delay)
        if self._agent.error is not None:
            raise self._agent.error
        return self._agent.text

    async def get_async_generator(self, type: str = "instant"):  # noqa: A002
        """instant 事件流替身：先放自定事件，最后给 result 帧

        角色执行走的是**事件流**而非 `async_get_text` —— 否则子 agent 的工具调用
        无法透出到前端。
        """
        self._agent.calls.append(self._message)
        if self._agent.delay:
            await asyncio.sleep(self._agent.delay)
        if self._agent.error is not None:
            raise self._agent.error
        for ev in self._agent.stream_events:
            yield ev
        yield _result_event(self._agent.text)


class _FakeSettings:
    """替身的 settings，至少覆盖 action.loop.enabled 的读写"""

    def __init__(self):
        self._d = {"action.loop.enabled": False}

    def get(self, key, default=None):
        return self._d.get(key, default)

    def set(self, key, value):
        self._d[key] = value


class FakeAgent:
    """最小替身：实现 supervisor 用到的 agent 接口

    - 每个执行请求有独立设置，用于验证同一角色的工作不会改写共享配置
    - `stream_events`：喂给 instant 事件流的工具事件，用于验证工具调用透出
    """

    def __init__(self, text: str = "", error: Exception | None = None, delay: float = 0.0,
                 stream_events: list | None = None):
        self.text = text
        self.error = error
        self.delay = delay
        self.calls: list = []
        self.settings = _FakeSettings()
        self.execution_settings: list[_FakeSettings] = []
        self.stream_events: list = stream_events or []
        self.execution_prompts: list = []
        self.cancel_calls: list = []

    def create_execution(self):
        return _FakeExecution(self)


def _agents(**texts):
    return {role: FakeAgent(text=text) for role, text in texts.items()}


# ── 路由 ──


class TestRoleOnlyToolFilter:
    """角色专属 MCP 工具不注册到 supervisor 主 agent（上下文去重）"""

    def test_stockdata_tools_excluded_from_supervisor_agent(self, monkeypatch):
        from client.app import supervisor as sup
        from client.tools import manager

        def fin_base_stock_indicator_query():
            pass

        def mcp_stockdata_stock_zt_pool():
            pass

        def mcp_tavily_tavily_search():
            pass

        def web_search() -> None:
            pass

        def save_memory() -> None:
            pass

        fns = [fin_base_stock_indicator_query, mcp_stockdata_stock_zt_pool,
               mcp_tavily_tavily_search, web_search, save_memory]
        monkeypatch.setattr(manager, "get_action_funcs", lambda: list(fns))
        monkeypatch.setattr(manager, "get_all_infos", lambda: [
            {"name": fn.__name__, "desc": "测试工具", "args": {}} for fn in fns])
        monkeypatch.setattr(sup, "configure_agent_model", lambda *a, **k: None)
        monkeypatch.setattr("client.app.role_agents._ensure_framework_patches",
                            lambda: None)
        monkeypatch.setattr("client.app.role_agents._load_model_config",
                            lambda: {"provider": "test"})

        fake_agent = MagicMock()
        import agently
        monkeypatch.setattr(agently, "Agent", lambda: fake_agent)

        assert sup._load_supervisor_agent() is fake_agent

        registered = {call.args[0].__name__
                      for call in fake_agent.action_func.call_args_list}
        assert registered == {"fin_base_stock_indicator_query"}

        tools_call = next(call for call in fake_agent.set_agent_prompt.call_args_list
                          if call.args and call.args[0] == "tools")
        names = {entry["name"] for entry in tools_call.args[1]}
        assert names == registered


class TestClassifyRoute:
    def test_daily_bar_trend_does_not_need_model_routing(self) -> None:
        """日 K 走势走数据官快路径，显式技术指标仍保留策略角色。"""
        from client.services.intent_recognizer import should_recognize

        decisions = classify_route("帮我看一下茅台最近的日K走势")
        assert [item.route for item in decisions] == ["charles-data"]
        assert not should_recognize(decisions)
        assert "zoe-analysis" in {
            item.route for item in classify_route("看看茅台日K走势和 MACD 金叉")
        }

    @pytest.mark.parametrize(
        "message,expected",
        [
            ("茅台现在多少钱", "charles-data"),
            ("600519 的K线怎么样", "charles-data"),
            ("MACD 金叉了吗", "zoe-analysis"),
            ("这个策略回测表现如何", "zoe-analysis"),
            ("帮我买入100股茅台", "ethan-plans"),
            ("生成600756的交易计划", "ethan-plans"),
            ("这笔交易风险大吗", "kris-risk"),
            ("我的仓位是不是太集中了", "kris-risk"),
        ],
    )
    def test_routes_to_expected_role(self, message, expected):
        decisions = classify_route(message)
        assert decisions, f"{message!r} 未产生任何决策"
        assert decisions[0].route == expected, (
            f"{message!r} 期望 {expected}，实际 {decisions[0].route}"
        )

    def test_no_keyword_hit_goes_direct(self):
        decisions = classify_route("今天天气怎么样")
        assert len(decisions) == 1
        assert decisions[0].route == "direct"
        assert decisions[0].confidence == 0.0

    def test_contract_fields_present(self):
        decision = classify_route("茅台现在多少钱")[0]
        payload = decision.as_dict()
        assert set(payload) == {"route", "reason", "confidence", "requires_confirmation"}
        assert isinstance(payload["reason"], str) and payload["reason"]
        assert 0.0 <= payload["confidence"] <= 1.0
        assert isinstance(payload["requires_confirmation"], bool)

    @pytest.mark.parametrize(
        "message",
        ["帮我买入100股茅台", "把600519卖出", "撤单", "清仓这只票", "再加仓200股"],
    )
    def test_money_keywords_require_confirmation(self, message):
        assert needs_confirmation(message) is True
        assert all(d.requires_confirmation for d in classify_route(message))

    @pytest.mark.parametrize("message", ["茅台现在多少钱", "MACD 金叉了吗"])
    def test_non_money_does_not_require_confirmation(self, message):
        assert needs_confirmation(message) is False

    def test_max_roles_fence(self):
        decisions = classify_route("茅台现在多少钱 MACD 金叉 帮我买入100股 风险大吗", max_roles=2)
        assert len(decisions) == 2

    def test_routes_sorted_by_score(self):
        decisions = classify_route("茅台现在多少钱，值得买入吗", max_roles=MAX_ROLE_STEPS)
        assert 1 <= len(decisions) <= MAX_ROLE_STEPS
        scores = [d.confidence for d in decisions]
        assert scores == sorted(scores, reverse=True)

    def test_only_role_skills_are_candidates(self):
        """trade-plan 等非角色技能不得出现在调度计划里"""
        decisions = classify_route("生成600756的交易计划", max_roles=MAX_ROLE_STEPS)
        assert all(d.route in {"direct", "charles-data", "zoe-analysis", "ethan-plans", "kris-risk"}
                   for d in decisions)


# ── 编排 ──


class TestRunSupervisor:
    def test_single_role_direct_passthrough(self):
        """只调度一个角色时直接采用其输出，不额外调用汇总模型"""
        result = asyncio.run(
            run_supervisor(
                "MACD 金叉了吗",
                role_agents=_agents(**{"zoe-analysis": "MACD 已金叉。"}),
                supervisor_agent=FakeAgent(text="不该被调用"),
            )
        )
        assert result["final_text"] == "MACD 已金叉。"
        assert [r["role"] for r in result["results"]] == ["zoe-analysis"]
        assert result["requires_confirmation"] is False

    def test_multi_role_runs_and_summarizes(self):
        """多角色各自执行，最后由主 agent 汇总；结果按分派顺序排列"""
        agents = _agents(**{
            "charles-data": "现价 1680 元。",
            "zoe-analysis": "MACD 金叉。",
        })
        summarizer = FakeAgent(text="汇总：现价 1680 元，MACD 金叉。")

        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱 MACD 金叉了吗",
                role_agents=agents,
                supervisor_agent=summarizer,
            )
        )

        roles = [r["role"] for r in result["results"]]
        assert len(roles) >= 2, f"应调度多个角色，实际 {roles}"
        assert result["final_text"] == "汇总：现价 1680 元，MACD 金叉。"
        # 每个角色都收到了用户原消息
        for role in roles:
            assert agents[role].calls and agents[role].calls[0]
        # 汇总调用收到了各角色结论
        assert summarizer.calls and "1680" in summarizer.calls[0]

    def test_roles_run_in_parallel(self):
        """角色之间无数据依赖，必须并行执行

        串行时两个角色叠加（实测 84.8s + 120s = 206s），并行后受最慢者约束。
        用「两个各耗 0.3s 的角色总耗时 < 0.5s」来判定并行。
        """
        delay = 0.3
        agents = {
            "charles-data": FakeAgent(text="数据", delay=delay),
            "zoe-analysis": FakeAgent(text="策略", delay=delay),
        }
        loop_start = time.monotonic()
        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱 MACD 金叉了吗",
                role_agents=agents,
                supervisor_agent=FakeAgent(text="汇总"),
            )
        )
        elapsed = time.monotonic() - loop_start

        assert len(result["results"]) >= 2
        assert elapsed < delay * 2 * 0.8, (
            f"两角色疑似串行执行：{elapsed:.2f}s（串行应 ≥ {delay * 2:.2f}s）"
        )

    def test_direct_route_does_not_dispatch_roles(self):
        """direct 路由不派子 agent，改由主 agent 直答（见 TestDirectRouteAnswers）"""
        agents = _agents(**{"charles-data": "不该被调用"})
        result = asyncio.run(
            run_supervisor(
                "今天天气怎么样",
                role_agents=agents,
                supervisor_agent=FakeAgent(text="直答"),
            )
        )
        assert result["results"] == []
        assert result["decisions"][0]["route"] == "direct"
        assert not agents["charles-data"].calls
        assert result["final_text"] == "直答"

    def test_role_failure_is_reported_not_swallowed(self):
        """子 agent 抛错必须如实记为 error，且不吞掉其它角色"""
        agents = _agents(**{
            "charles-data": "现价 1680 元。",
            "zoe-analysis": "不会被执行",
        })
        agents["charles-data"].error = RuntimeError("数据源不可用")

        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents=agents,
                # 角色失败时**不再**二次调用模型直答（用户已等过一轮），
                # 但注入替身以防将来改动导致真实调用
                supervisor_agent=FakeAgent(text="不该被调用"),
            )
        )
        assert result["results"], "应记录失败结果"
        failed = result["results"][0]
        assert failed["error"] and "数据源不可用" in failed["error"]
        assert failed["text"] == ""
        # 如实告知失败，而不是返回空串或再等一轮模型
        assert "未能完成" in result["final_text"]

    def test_role_failure_does_not_trigger_second_model_call(self):
        """角色超时/失败后**不得**再走直答（用户已经等过一轮）"""
        summarizer = FakeAgent(text="不该被调用")
        agents = {"charles-data": FakeAgent(text="", error=RuntimeError("boom"))}
        asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents=agents,
                supervisor_agent=summarizer,
            )
        )
        assert summarizer.calls == [], "角色失败后不应再调主 agent 直答"

    def test_role_timeout_is_reported(self, monkeypatch):
        import client.app.supervisor as sup

        monkeypatch.setattr(sup, "ROLE_TIMEOUT_SECONDS", 0.05)
        slow = FakeAgent(text="太慢了", delay=0.5)
        result = asyncio.run(
            run_supervisor("茅台现在多少钱", role_agents={"charles-data": slow})
        )
        assert result["results"][0]["error"]
        assert "超时" in result["results"][0]["error"]

    def test_max_steps_fence_limits_dispatched_roles(self):
        agents = _agents(**{
            "charles-data": "数据",
            "zoe-analysis": "策略",
            "ethan-plans": "交易",
            "kris-risk": "风控",
        })
        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱 MACD 金叉 帮我买入100股 风险大吗",
                role_agents=agents,
                supervisor_agent=FakeAgent(text="汇总"),
                max_steps=2,
            )
        )
        assert len(result["results"]) <= 2
        assert len(result["decisions"]) <= 2

    def test_requires_confirmation_propagates(self):
        result = asyncio.run(
            run_supervisor(
                "帮我买入100股茅台",
                role_agents=_agents(**{"ethan-plans": "已生成下单提案。"}),
            )
        )
        assert result["requires_confirmation"] is True


class TestActionLoopGuard:
    """角色 agent 执行期必须启用 action loop

    角色 agent 持有工具，而框架默认关闭自动循环。不启用时模型一旦决定调工具
    就得不到任何结果，`async_get_text()` 静默返回空串——工具形同虚设，
    且没有任何异常可供发现（实测：无工具的问题能答，需要工具的问题返回空）。
    """

    def test_concurrent_role_requests_use_isolated_loop_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import client.app.supervisor as sup
        from client.app.chat_budget import ENV_ROUNDS

        monkeypatch.setenv(ENV_ROUNDS, "12")
        agent = FakeAgent(text="用工具查到了", delay=0.01)

        async def concurrent() -> list[str]:
            return await asyncio.gather(
                sup._run_role_once(agent, "第一个问题"), sup._run_role_once(agent, "第二个问题"),
            )

        assert asyncio.run(concurrent()) == ["用工具查到了", "用工具查到了"]
        assert agent.settings.get("action.loop.enabled") is False
        assert agent.settings.get("action.loop.max_rounds") is None
        first, second = agent.execution_settings
        assert first is not second
        assert first.get("action.loop.enabled") is True and second.get("action.loop.enabled") is True
        assert first.get("action.loop.max_rounds") == second.get("action.loop.max_rounds") == 12


class TestStreamParsing:
    """子 agent 的工具调用必须可被解析出来

    只用 `async_get_text()` 会把工具调用完全藏住——前端只剩一个角色卡片，
    用户看不到这个角色查了什么（Agent开发规范 §一.6 要求可追溯）。
    """

    def test_parses_progress_started_frames(self):
        from client.app.supervisor import _parse_stream_item

        parsed = _parse_stream_item(_tool_start_event("fin_base_stock_indicator_query"))
        assert parsed == {"kind": "tool_start", "name": "fin_base_stock_indicator_query"}

    def test_parses_action_started_frames(self):
        from client.app.supervisor import _parse_stream_item

        ev = _Ev(
            path="actions.get_intraday_data",
            source="agent_execution",
            value={"event_type": "action.started", "meta": {"action_id": "get_intraday_data"}},
        )
        assert _parse_stream_item(ev) == {"kind": "tool_start", "name": "get_intraday_data"}

    def test_parses_action_completed_frames(self):
        from client.app.supervisor import _parse_stream_item

        parsed = _parse_stream_item(_tool_result_event("fin_base_stock_indicator_query", ok=False))
        assert parsed["kind"] == "tool_result"
        assert parsed["name"] == "fin_base_stock_indicator_query"
        assert parsed["ok"] is False

    @pytest.mark.parametrize("kind_name,ok", [
        ("action_completed", True),
        ("action_failed", False),
        ("action_approval_required", False),
        ("action_blocked", False),
    ])
    def test_parses_all_action_end_kinds(self, kind_name, ok):
        """四种工具结束 kind 都要解析为 tool_result

        Agently 的结束事件有 completed / failed / approval_required / blocked
        四种；只认 completed 会让失败或待审批的工具在前端**永远停在「执行中」**
        —— QMT 不可用时大量工具走的正是 `action_failed`。
        """
        from client.app.supervisor import _parse_stream_item

        parsed = _parse_stream_item(
            _tool_result_event("fin_base_stock_indicator_query", ok=ok, kind=kind_name))
        assert parsed["kind"] == "tool_result"
        assert parsed["name"] == "fin_base_stock_indicator_query"
        assert parsed["ok"] is ok

    def test_tool_result_carries_return_value(self):
        """工具返回值必须随帧带出：结果摘要与交易计划确认卡都由它派生

        只报 tool 名与成败会让下游拿不到内容，确认卡因此不再出现。
        """
        from client.app.supervisor import _parse_stream_item

        parsed = _parse_stream_item(_tool_result_event(
            "generate_trade_plan",
            result={"data": {"action": "buy", "stock_code": "600519"}},
            kwargs={"stock_code": "600519"},
        ))
        assert parsed["kind"] == "tool_result"
        assert '"action": "buy"' in parsed["result_text"]
        assert parsed["kwargs"] == {"stock_code": "600519"}
        # 未超长时不加省略号
        assert parsed["summary"] == parsed["result_text"]

    def test_tool_result_summary_is_clipped(self):
        """超长结果摘要截断，完整内容仍走 result_text"""
        from client.app.supervisor import _parse_stream_item

        big = {"data": "x" * 500}
        parsed = _parse_stream_item(_tool_result_event("get_intraday_data", result=big))
        assert parsed["summary"].endswith("...")
        assert len(parsed["summary"]) < len(parsed["result_text"])

    def test_parses_result_frame_as_final_text(self):
        from client.app.supervisor import _parse_stream_item

        assert _parse_stream_item(_result_event("答案")) == {"kind": "final", "value": "答案"}

    def test_ignores_unrelated_frames(self):
        from client.app.supervisor import _parse_stream_item

        assert _parse_stream_item(_Ev(path="model.delta", value="x")) is None

    def test_role_call_emits_tool_events(self):
        """角色执行期必须把工具开始/结果透出为进度事件"""
        stream_events = [
            _tool_start_event("fin_base_stock_indicator_query"),
            _tool_result_event("fin_base_stock_indicator_query"),
            _tool_start_event("get_intraday_data"),
            _tool_result_event("get_intraday_data", ok=False),
        ]
        agents = {
            "charles-data": FakeAgent(text="现价 1680 元。", stream_events=stream_events),
        }
        events: list = []
        result = asyncio.run(
            run_supervisor("茅台现在多少钱", role_agents=agents, on_event=events.append)
        )

        tool_events = [e for e in events if e["type"] in ("tool_start", "tool_result")
                       and e["data"].get("role") == "charles-data"]
        tools = [(e["type"], e["data"].get("tool")) for e in tool_events]
        assert ("tool_start", "fin_base_stock_indicator_query") in tools
        assert ("tool_start", "get_intraday_data") in tools
        assert ("tool_result", "get_intraday_data") in tools
        # 失败状态如实透出
        failed = [e for e in tool_events
                  if e["type"] == "tool_result" and e["data"].get("tool") == "get_intraday_data"]
        assert failed and failed[0]["data"].get("ok") is False
        # 文本仍来自 result 帧
        assert result["final_text"] == "现价 1680 元。"

    def test_same_tool_started_twice_emitted_once(self):
        """同一工具重复的 started 帧应去重（框架一动作可能发两次 progress）"""
        agents = {
            "charles-data": FakeAgent(
                text="ok",
                stream_events=[_tool_start_event("fin_base_stock_indicator_query"),
                               _tool_start_event("fin_base_stock_indicator_query")],
            ),
        }
        events: list = []
        asyncio.run(run_supervisor("茅台现在多少钱", role_agents=agents, on_event=events.append))
        starts = [e for e in events if e["type"] == "tool_start"]
        assert len(starts) == 1

    def test_role_tool_result_carries_summary_and_duration(self):
        """角色执行的 tool_result 事件要带结果摘要与耗时

        缺少这些字段时前端工具面板只显示工具名，看不到查到了什么。
        """
        stream_events = [
            _tool_start_event("fin_base_stock_indicator_query"),
            _tool_result_event("fin_base_stock_indicator_query", result={"data": {"price": 1680}}),
        ]
        agents = {
            "charles-data": FakeAgent(text="现价 1680 元。", stream_events=stream_events),
        }
        events: list = []
        asyncio.run(run_supervisor("茅台现在多少钱", role_agents=agents, on_event=events.append))

        got = [e for e in events if e["type"] == "tool_result"
               and e["data"].get("tool") == "fin_base_stock_indicator_query"]
        assert got, "未透出 tool_result 事件"
        data = got[0]["data"]
        assert "1680" in data.get("summary", "")
        assert "1680" in data.get("result_text", "")
        assert data.get("duration_ms") is not None


class TestCapabilityGaps:
    """补齐旧轨道已有、supervisor 原先缺失的对话能力"""

    def test_history_injected_into_role_execution(self):
        """多轮历史必须注入角色执行 —— 否则多轮对话失忆"""
        agents = {"charles-data": FakeAgent(text="现价 1680 元。")}
        asyncio.run(run_supervisor(
            "茅台现在多少钱",
            role_agents=agents,
            history=[{"role": "user", "content": "茅台多少钱"},
                     {"role": "assistant", "content": "1680 元"}],
        ))
        prompts = agents["charles-data"].execution_prompts
        assert any(k == "chat_history" and v and v[0]["content"] == "茅台多少钱"
                   for k, v in prompts), f"未注入历史: {prompts}"

    def test_no_history_means_no_injection(self):
        """无历史时不注入 —— 新会话不该带上下文"""
        agents = {"charles-data": FakeAgent(text="ok")}
        asyncio.run(run_supervisor("茅台现在多少钱", role_agents=agents))
        assert not any(k == "chat_history"
                       for k, _ in agents["charles-data"].execution_prompts)

    def test_force_roles_bypasses_keyword_routing(self):
        """force_roles 跳过关键词路由（盘后复盘这类已知场景用）"""
        agents = _agents(**{"charles-data": "数据", "zoe-analysis": "策略"})
        result = asyncio.run(run_supervisor(
            "今天天气怎么样",  # 无角色关键词，正常路由会 direct
            role_agents=agents,
            supervisor_agent=FakeAgent(text="汇总"),
            force_roles=["charles-data", "zoe-analysis"],
        ))
        assert [r["role"] for r in result["results"]] == ["charles-data", "zoe-analysis"]
        assert result["decisions"][0]["route"] == "charles-data"

    def test_summary_streams_deltas_via_on_event(self):
        """汇总正文经 summary_delta 逐块流出（真流式），final_text 契约不变"""
        summarizer = FakeAgent(
            text="",
            stream_events=[_Ev(path="model.delta", value="汇总"),
                           _Ev(path="model.delta", value="完成")],
        )
        agents = {"charles-data": FakeAgent(text="数据"),
                  "zoe-analysis": FakeAgent(text="策略")}
        events: list = []
        result = asyncio.run(run_supervisor(
            "茅台现在多少钱 MACD 金叉了吗",
            role_agents=agents,
            supervisor_agent=summarizer,
            on_event=events.append,
        ))
        deltas = [e for e in events if e["type"] == "summary_delta"]
        assert "".join(e["data"]["text"] for e in deltas) == "汇总完成"
        assert result["final_text"] == "汇总完成"

    def test_summary_instruction_prepended(self):
        """硬约束指令要进入汇总材料之前（复盘「不得改数字」靠它）"""
        summarizer = FakeAgent(text="已生成")
        agents = {"charles-data": FakeAgent(text="数据"),
                  "zoe-analysis": FakeAgent(text="策略")}
        asyncio.run(run_supervisor(
            "复盘今天大盘",
            role_agents=agents,
            supervisor_agent=summarizer,
            force_roles=["charles-data", "zoe-analysis"],
            summary_instruction="不得改动任何数字",
        ))
        assert summarizer.calls, "汇总未被调用"
        assert summarizer.calls[0].startswith("不得改动任何数字")

    def test_tool_call_hard_limit_stops_execution(self, monkeypatch):
        """工具调用达硬上限即中止，并显式取消执行

        模型搜不到结果时会反复换关键词重试，去重挡不住；硬上限保证最坏有界。
        """
        import client.app.supervisor as sup

        monkeypatch.setattr(sup, "TOOL_CALL_HARD_LIMIT", 2)
        stream = []
        for i in range(3):
            stream.append(_tool_start_event(f"tool_{i}"))
            stream.append(_tool_result_event(f"tool_{i}"))
        agent = FakeAgent(text="最终答案", stream_events=stream)
        events: list = []

        asyncio.run(sup._run_role_once(
            agent, "查一下", role="charles-data", on_event=events.append))

        starts = [e for e in events if e["type"] == "tool_start"]
        assert len(starts) == 2, f"应在第 3 次工具调用前中止，实际 {len(starts)} 次"
        assert agent.cancel_calls, "硬上限触发后应显式取消执行"

    def test_direct_answer_emits_tool_events(self):
        """直答路径必须把工具调用落到 SSE 面板（原实现完全不可见）"""
        summarizer = FakeAgent(
            text="直答结论",
            stream_events=[_tool_start_event("web_search"),
                           _tool_result_event("web_search")],
        )
        events: list = []
        asyncio.run(run_supervisor(
            "今天天气怎么样",  # 无角色关键词 → direct
            role_agents={},
            supervisor_agent=summarizer,
            on_event=events.append,
        ))
        starts = [e for e in events if e["type"] == "tool_start"]
        assert starts and starts[0]["data"].get("tool") == "web_search"
        results = [e for e in events if e["type"] == "tool_result"]
        assert results and results[0]["data"].get("tool") == "web_search"

    def test_direct_fallback_returns_empty_when_unavailable(self, monkeypatch):
        """降级路径：主 agent 不可用时返回空串（由调用方如实报错）"""
        import client.app.supervisor as sup

        monkeypatch.setattr(sup, "_load_supervisor_agent", lambda: None)
        assert sup.run_direct_fallback("你好") == ""


class TestDirectRouteAnswers:
    """`direct` 路由（无角色关键词命中）必须由主 agent 直接回答

    此前遗漏这一步：无关问题（如「你好」）只回一句
    "已完成调度，但没有产生可返回的内容"。
    """

    def test_direct_route_uses_supervisor_agent(self):
        agents = {"charles-data": FakeAgent(text="不该被调用")}
        summarizer = FakeAgent(text="你好！有什么可以帮你？")

        result = asyncio.run(
            run_supervisor(
                "今天天气怎么样",
                role_agents=agents,
                supervisor_agent=summarizer,
            )
        )

        assert result["final_text"] == "你好！有什么可以帮你？"
        assert summarizer.calls == ["今天天气怎么样"]
        assert not agents["charles-data"].calls

    def test_direct_route_emits_direct_answer_event(self):
        events: list = []
        asyncio.run(
            run_supervisor(
                "今天天气怎么样",
                role_agents={"charles-data": FakeAgent(text="x")},
                supervisor_agent=FakeAgent(text="直答内容"),
                on_event=events.append,
            )
        )
        assert any(e["type"] == "direct_answer" for e in events)

    def test_direct_route_without_supervisor_agent_yields_empty(self, monkeypatch):
        """主 agent 不可用时如实返回空，不编造内容"""
        import client.app.supervisor as sup

        monkeypatch.setattr(sup, "_load_supervisor_agent", lambda: None)
        result = asyncio.run(
            run_supervisor("今天天气怎么样", role_agents={"charles-data": FakeAgent(text="x")})
        )
        assert result["final_text"] == ""


class TestMergeResults:
    def test_deterministic_fallback_concatenates_without_inventing(self):
        text = merge_results(
            "q",
            [{"role": "a", "text": "A 结论"}, {"role": "b", "text": "B 结论"}],
        )
        assert "A 结论" in text and "B 结论" in text

    def test_single_result_passthrough(self):
        assert merge_results("q", [{"role": "a", "text": "唯一"}]) == "唯一"

    def test_empty_results_yield_empty(self):
        assert merge_results("q", []) == ""
        assert merge_results("q", [{"role": "a", "text": "  "}]) == ""


class TestToolBudget:
    """工具额度按工具名去重、失败熔断与收尾作答"""

    def test_hard_limit_counts_distinct_tools(self, monkeypatch):
        import client.app.supervisor as sup

        monkeypatch.setattr(sup, "TOOL_CALL_HARD_LIMIT", 3)
        events = []
        # 同一个工具重试 5 次只应占 1 个额度
        for _ in range(5):
            events += [_tool_start_event("fin_base_stock_indicator_query"),
                       _tool_result_event("fin_base_stock_indicator_query")]
        for tool in ("get_intraday_data", "get_sector"):
            events += [_tool_start_event(tool), _tool_result_event(tool)]

        agent = FakeAgent(text="正常作答", stream_events=events)
        text = asyncio.run(sup._run_role_once(agent, "茅台多少钱", role="charles-data"))

        assert text == "正常作答"
        assert agent.cancel_calls == [], "重试不应消耗新额度"

    def test_tool_failure_trips_circuit_breaker_and_concludes(self):
        events = []
        for _ in range(3):
            events += [_tool_start_event("fin_base_stock_indicator_query"),
                       _tool_result_event("fin_base_stock_indicator_query",
                                          result={"error": "未找到数据"})]

        agent = FakeAgent(text="基于已查到数据的回答", stream_events=events)
        text = asyncio.run(_run_role_once(agent, "茅台多少钱", role="charles-data"))

        assert "基于已查到数据的回答" in text
        # 熔断后必须显式收尾，并把已采集的数据交给模型，而不是产出 0 字
        assert agent.cancel_calls
        assert any("已经查到" in str(c) for c in agent.calls)

    def test_error_payload_counts_as_failure(self):
        assert _is_tool_failure(True, '{"error": "未找到数据"}') is True
        assert _is_tool_failure(True, '{"data": {"last_price": 1}}') is False
        assert _is_tool_failure(False, "") is True
        assert _is_tool_failure(True, "not json") is False

    def test_absent_stock_dir_is_not_failure(self):
        """「该股还没有个股目录」是正常状态，不得判失败污染工具失败率"""
        payload = ('{"data": [], "exists": false, '
                   '"note": "600519.SH 尚无个股目录（交易计划/基本面分析尚未创建）"}')
        assert _is_tool_failure(True, payload) is False


class TestToolSummary:
    """artifact digest 的摘要提取（前端只显示 summary，不能让它只看到一串 ID）"""

    def test_extracts_error_from_digest(self):
        record = {"result": {
            "action_call_id": "act_1",
            "action_id": "read_stock_file",
            "status": "error",
            "success": False,
            "result_preview": {"error": "未找到 600519.SH 的个股目录"},
        }}
        summary = _tool_summary(record, '{"action_call_id": "act_1", "action_id": ...')
        assert summary == "失败：未找到 600519.SH 的个股目录"

    def test_extracts_data_from_digest(self):
        record = {"result": {
            "action_call_id": "act_2",
            "action_id": "fin_base_stock_indicator_query",
            "result_preview": {"data": {"last_price": 1680}},
        }}
        assert "1680" in _tool_summary(record, '{"action_call_id": "act_2"}')

    def test_falls_back_to_raw_result_for_normal_tools(self):
        record = {"result": {"data": {"last_price": 1680}}}
        assert "1680" in _tool_summary(record, '{"data": {"last_price": 1680}}')

    def test_digest_without_preview_uses_error_field(self):
        record = {"result": {"action_call_id": "act_3", "error": "源端超时"}}
        assert "源端超时" in _tool_summary(record, "{}")

    def test_unwraps_nested_preview(self):
        # 超大结果的二次包装：result_preview = {"preview": "<截断文本>"}
        record = {"result": {
            "action_call_id": "act_4",
            "result_preview": {"preview": '{"data": [{"action": "reduce"}]}'},
        }}
        assert "reduce" in _tool_summary(record, "{}")


class TestReassign:
    """材料不充分时再分配（最多一次）"""

    def test_failed_role_is_retried_once(self):
        attempts: list[str] = []

        async def _invoke(agent, message):
            attempts.append(message)
            if len(attempts) == 1:
                raise RuntimeError("boom")
            return "重试成功的数据"

        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents={"charles-data": FakeAgent(text="x")},
                supervisor_agent=FakeAgent(text="汇总"),
                invoke=_invoke,
            )
        )

        assert len(attempts) == 2
        assert "重试成功的数据" in result["final_text"]

    def test_reassign_stops_after_one_extra_round(self):
        calls: list[str] = []

        async def _always_fail(agent, message):
            calls.append(message)
            raise RuntimeError("always")

        asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents={"charles-data": FakeAgent(text="x")},
                supervisor_agent=FakeAgent(text="汇总"),
                invoke=_always_fail,
            )
        )

        assert len(calls) == 2, f"再分配应只发生一次，实际 {len(calls)} 次"

    def test_successful_role_is_not_retried(self):
        attempts: list[str] = []

        async def _ok(agent, message):
            attempts.append(message)
            return "一次成功"

        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents={"charles-data": FakeAgent(text="x")},
                supervisor_agent=FakeAgent(text="汇总"),
                invoke=_ok,
            )
        )

        assert len(attempts) == 1
        assert result["final_text"] == "一次成功"

    def test_roles_to_reassign_ignores_usable_roles(self):
        results = [
            {"role": "a", "text": "有内容", "error": None},
            {"role": "b", "text": "", "error": None},
            {"role": "c", "text": "", "error": "超时"},
        ]
        assert _roles_to_reassign(results, 1, max_rounds=2) == ["b", "c"]

    def test_roles_to_reassign_respects_round_budget(self):
        results = [{"role": "a", "text": "", "error": "x"}]
        assert _roles_to_reassign(results, 2, max_rounds=2) == []

    def test_merge_prefers_new_success(self):
        old = [{"role": "a", "text": "", "error": "超时"}]
        new = [{"role": "a", "text": "补上了", "error": None}]
        merged = _merge_role_results(old, new)
        assert merged[0]["text"] == "补上了"


class TestClarify:
    """意图模糊 → 澄清卡，不派角色"""

    def test_ambiguous_message_emits_clarify_and_skips_roles(self):
        payload = json.dumps({
            "ambiguous": True,
            "question": "你想了解哪方面？",
            "options": [
                {"label": "大盘走势", "command": "看一下今天大盘和板块"},
                {"label": "我的持仓", "command": "分析我的持仓表现"},
            ],
        }, ensure_ascii=False)
        events: list[dict] = []
        invoked: list[str] = []

        async def _invoke(agent, message):
            invoked.append(message)
            return "不该被调用"

        result = asyncio.run(
            run_supervisor(
                "看看情况",
                role_agents={"charles-data": FakeAgent(text="x")},
                supervisor_agent=FakeAgent(text="x"),
                on_event=events.append,
                invoke=_invoke,
                intent_call=lambda *_a, **_k: payload,
            )
        )

        assert result["clarify"]["question"] == "你想了解哪方面？"
        assert len(result["clarify"]["options"]) == 2
        assert result["clarify"]["allow_free_input"] is True
        assert result["final_text"] == ""
        assert invoked == [], "澄清轮不应派子 agent"
        assert any(e["type"] == "clarify" for e in events)

    def test_clear_route_does_not_emit_clarify(self):
        events: list[dict] = []
        result = asyncio.run(
            run_supervisor(
                "茅台现在多少钱",
                role_agents={"charles-data": FakeAgent(text="1680")},
                supervisor_agent=FakeAgent(text="汇总"),
                on_event=events.append,
            )
        )
        assert result["clarify"] is None
        assert not any(e["type"] == "clarify" for e in events)


@pytest.mark.parametrize("citations", [None, [], [{"status": "unmapped"}], [{"status": "matched_chunk"}]])
def test_scoped_report_role_requires_verified_citations(
    monkeypatch: pytest.MonkeyPatch, citations: list[dict[str, str]] | None,
) -> None:
    """未核对的角色草稿不能标记为已交付。"""
    from typing import Any

    from client.app import supervisor
    from client.services.chat_subtasks import ResearchEvidenceUnavailable

    stage = MagicMock(span_id="report-role")
    stage.run.rag.citations.return_value = citations
    stage.finish.return_value = "reply-payload"
    context = MagicMock()
    context.__enter__.return_value = stage
    monkeypatch.setattr(supervisor.observe, "span", lambda *_args, **_kwargs: context)

    async def consume(*_args: Any, **_kwargs: Any) -> str:
        return "报告给出了测量结果。"

    monkeypatch.setattr(supervisor, "_consume_role", consume)
    delivery: dict[str, str] = {}
    result = supervisor._run_role_once(
        object(), "核对研报数据", role="charles-data",
        required_tool="search_research_kb", delivery_source=delivery,
    )
    if citations == [{"status": "matched_chunk"}]:
        assert asyncio.run(result) == "报告给出了测量结果。"
        assert delivery == {"source_span_id": "report-role", "source_payload_id": "reply-payload"}
        assert stage.finish.call_args.kwargs["label"] == "role_delivered_text"
    else:
        with pytest.raises(ResearchEvidenceUnavailable):
            asyncio.run(result)
        assert delivery == {}
        assert stage.finish.call_args.kwargs["label"] == "role_rejected_text"
        assert stage.finish.call_args.kwargs["status"] == "failed"
