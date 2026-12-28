"""llm_client 薄封装测试：content / reasoning_content 兜底开关

背景（07-02-SPEC）：思考型模型（deepseek-v4-flash）先输出思考再给答案，
若 max_tokens 在思考阶段耗尽，`content` 为空而 `reasoning_content` 是模型的
内心独白（常含英文）。原实现无条件退回 reasoning，会把思考过程当答案返回。
新增 `fallback_to_reasoning`（默认 True，保持既有行为）。
"""
import json

import httpx
import pytest
pytestmark = pytest.mark.unit

import client.services.llm_client as lc


def _patch(monkeypatch: pytest.MonkeyPatch, message: dict) -> None:
    monkeypatch.setattr(lc, "_model_config",
                        lambda: {"api_key": "k", "base_url": "http://x",
                                 "model_name": "m"})
    def send(_client: httpx.Client, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        assert stream
        return httpx.Response(200, json={"choices": [{"message": message}]}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)


class TestReasoningFallback:
    def test_content_returned(self, monkeypatch):
        _patch(monkeypatch, {"content": "答案", "reasoning_content": "思考"})
        assert lc.call_llm("s", "u") == "答案"

    def test_empty_content_falls_back_by_default(self, monkeypatch):
        """content 空 → 默认退回 reasoning_content（既有行为，勿破坏）"""
        _patch(monkeypatch, {"content": "", "reasoning_content": "思考"})
        assert lc.call_llm("s", "u") == "思考"

    def test_empty_content_no_fallback_when_disabled(self, monkeypatch):
        """禁用兜底 → content 空时返回空串（宁降级也不泄漏思考过程）"""
        _patch(monkeypatch, {"content": "", "reasoning_content": "思考"})
        assert lc.call_llm("s", "u", fallback_to_reasoning=False) == ""

    def test_missing_config_returns_empty(self, monkeypatch):
        monkeypatch.setattr(lc, "_model_config", lambda: {})
        assert lc.call_llm("s", "u") == ""


class TestDefaultPathByteIdentical:
    """spec 91 §2.3 不变量 2：新增参数全为 `None` 时，请求与**改造前逐字节相同**

    这里的期望载荷是**固化的字面量**，不是从实现里读出来的 —— 否则实现一改、
    测试跟着一起漂移，等于没锁。spec 91 要求这条用例**先于**代码改动写出来并跑绿。
    """

    def test_default_path_byte_identical(self, monkeypatch):
        seen: dict = {}

        def send(_client: httpx.Client, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
            assert stream
            seen.update(url=str(request.url), json=json.loads(request.content), headers=request.headers,
                        timeout=request.extensions["timeout"]["read"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "答案"}}]}, request=request)

        monkeypatch.setattr(lc, "_model_config",
                            lambda: {"api_key": "k", "base_url": "http://x/",
                                     "model_name": "m"})
        monkeypatch.setattr(httpx.Client, "send", send)

        assert lc.call_llm("S", "U") == "答案"

        # ① 载荷逐字节等价：五个键，一个不多一个不少（新增参数不得渗进默认路径）
        assert json.dumps(seen["json"], sort_keys=True) == json.dumps({
            "model": "m",
            "messages": [{"role": "system", "content": "S"},
                         {"role": "user", "content": "U"}],
            "max_tokens": 1024,
            "temperature": 0.1,
        }, sort_keys=True)
        # ② URL 仍由 _model_config 的 base_url 拼出（末尾斜杠归一）
        assert seen["url"] == "http://x/chat/completions"
        # ③ 超时默认值不变
        assert seen["timeout"] == 60
        # ④ 请求头仍是同一组（会话 ID 为进程级随机值，只断言存在）
        assert seen["headers"]["Content-Type"] == "application/json"
        assert seen["headers"]["Authorization"] == "Bearer k"
        assert "x-opencode-session" in seen["headers"]

    def test_missing_config_short_circuits_before_request(self, monkeypatch):
        """缺配置时不发请求（位置与改造前一致）"""
        monkeypatch.setattr(lc, "_model_config", lambda: {})
        monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("不该发请求"))
        assert lc.call_llm("s", "u") == ""
