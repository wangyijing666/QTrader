"""前置 LLM 意图识别测试

覆盖：

- 快路径：关键词能唯一定位且置信度足够时**不调 LLM**
- 模糊判定：无命中 / 多角色命中 / 低置信度才进入 LLM
- LLM 输出：明确路由、需要澄清、非法角色过滤
- 失败回落：超时 / 空响应 / 脏 JSON / 异常一律回落到关键词结果

LLM 一律以注入的 `call` 替身提供，不触网。
"""
import json

import pytest

pytestmark = pytest.mark.unit

from client.app.supervisor import RouteDecision
from client.services.intent_recognizer import (
    CLARIFY_MAX_OPTIONS,
    recognize_intent,
    should_recognize,
)


def _decision(route: str, confidence: float = 0.6) -> RouteDecision:
    return RouteDecision(route=route, reason="test", confidence=confidence,
                         requires_confirmation=False)


def _llm(payload, *, calls: list | None = None):
    """构造一个返回固定 JSON 的假模型调用"""
    def _call(system: str, user: str, **kwargs) -> str:
        if calls is not None:
            calls.append({"system": system, "user": user, "kwargs": kwargs})
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return _call


def _raising(exc: Exception):
    def _call(system: str, user: str, **kwargs) -> str:
        raise exc
    return _call


# ── 快路径判定 ──


class TestShouldRecognize:
    def test_single_confident_role_skips_llm(self):
        assert should_recognize([_decision("charles-data", 0.67)]) is False

    def test_no_keyword_hit_goes_to_llm(self):
        assert should_recognize([_decision("direct", 0.0)]) is True

    def test_multi_role_goes_to_llm(self):
        assert should_recognize([
            _decision("charles-data", 0.67),
            _decision("ethan-plans", 0.33),
        ]) is True

    def test_low_confidence_goes_to_llm(self):
        assert should_recognize([_decision("kris-risk", 0.2)]) is True


# ── LLM 路由 ──


class TestRecognizeIntent:
    def test_clear_question_skips_llm(self):
        calls: list = []
        out = recognize_intent("茅台现在多少钱", [_decision("charles-data", 0.67)],
                               call=_llm({}, calls=calls))
        assert calls == []
        assert out["source"] == "keyword"
        assert out["ambiguous"] is False
        assert [r["route"] for r in out["decisions"]] == ["charles-data"]

    def test_llm_resolves_multiple_roles(self):
        payload = {"routes": ["charles-data", "ethan-plans"], "confidence": 0.9,
                   "ambiguous": False, "reason": "问候+持仓两部分"}
        out = recognize_intent(
            "市场行情如何，我的持仓表现如何",
            [_decision("charles-data", 0.67), _decision("ethan-plans", 0.33)],
            call=_llm(payload))
        assert out["source"] == "llm"
        assert out["ambiguous"] is False
        assert [r["route"] for r in out["decisions"]] == ["charles-data", "ethan-plans"]
        assert out["decisions"][0]["confidence"] == 0.9

    def test_llm_maps_direct_route(self):
        out = recognize_intent("你好", [_decision("direct", 0.0)],
                               call=_llm({"routes": ["direct"], "confidence": 0.8}))
        assert out["source"] == "llm"
        assert out["decisions"][0]["route"] == "direct"

    def test_ambiguous_returns_clarify_options(self):
        payload = {
            "ambiguous": True,
            "question": "你想看哪方面？",
            "options": [
                {"label": "大盘走势", "command": "看一下今天大盘和板块"},
                {"label": "我的持仓", "command": "分析我的持仓表现"},
            ],
        }
        out = recognize_intent("看看情况", [_decision("direct", 0.0)],
                               call=_llm(payload))
        assert out["source"] == "llm"
        assert out["ambiguous"] is True
        assert out["question"] == "你想看哪方面？"
        assert len(out["options"]) == 2
        assert out["options"][0]["command"] == "看一下今天大盘和板块"

    def test_clarify_options_are_capped(self):
        payload = {
            "ambiguous": True,
            "question": "选一个",
            "options": [{"label": f"选项{i}", "command": f"c{i}"} for i in range(10)],
        }
        out = recognize_intent("看看", [_decision("direct", 0.0)], call=_llm(payload))
        assert len(out["options"]) == CLARIFY_MAX_OPTIONS

    def test_ambiguous_without_options_falls_back_to_keyword(self):
        # 模型说模糊却给不出候选 → 无法交互，退回关键词结果更安全
        out = recognize_intent("看看", [_decision("charles-data", 0.5)],
                               call=_llm({"ambiguous": True, "question": "哪方面？"}))
        assert out["source"] == "keyword"
        assert out["ambiguous"] is False

    def test_unknown_role_is_dropped(self):
        out = recognize_intent(
            "看看", [_decision("direct", 0.0)],
            call=_llm({"routes": ["charles-data", "nonexistent-role"], "confidence": 0.7}))
        assert [r["route"] for r in out["decisions"]] == ["charles-data"]

    def test_all_roles_invalid_falls_back(self):
        out = recognize_intent("看看", [_decision("zoe-analysis", 0.4)],
                               call=_llm({"routes": ["bad-1", "bad-2"], "confidence": 0.9}))
        assert out["source"] == "keyword"
        assert out["decisions"][0]["route"] == "zoe-analysis"

    def test_confidence_is_clamped(self):
        out = recognize_intent("看看", [_decision("direct", 0.0)],
                               call=_llm({"routes": ["charles-data"], "confidence": 5}))
        assert out["decisions"][0]["confidence"] == 1.0


# ── 失败回落 ──


class TestFallback:
    @pytest.mark.parametrize("payload", ["", "not json", "{broken", "[]", "null"])
    def test_bad_payload_falls_back_to_keyword(self, payload):
        out = recognize_intent("看看", [_decision("charles-data", 0.5)], call=_llm(payload))
        assert out["source"] == "keyword"
        assert out["decisions"][0]["route"] == "charles-data"

    def test_exception_falls_back_to_keyword(self):
        out = recognize_intent("看看", [_decision("charles-data", 0.5)],
                               call=_raising(RuntimeError("boom")))
        assert out["source"] == "keyword"
        assert out["decisions"][0]["route"] == "charles-data"

    def test_default_call_is_used_when_not_injected(self, monkeypatch):
        import client.services.intent_recognizer as mod

        called: list = []

        def _fake_call_llm(system, user_prompt, **kwargs):
            called.append(user_prompt)
            return json.dumps({"routes": ["charles-data"], "confidence": 0.7})

        monkeypatch.setattr(mod, "_default_call", _fake_call_llm)
        out = recognize_intent("看看", [_decision("direct", 0.0)])
        assert called, "未调用默认 LLM 通道"
        assert out["source"] == "llm"
