"""Agently Action artifact 阈值补丁（spec 91 附带修复）

**问题**：Agently 的 `ActionArtifactManager` 有一条**框架级**的硬阈值 —— 工具结果超过
`_MODEL_VISIBLE_RECORD_MAX_BYTES`（默认 **6000 字节**）就被转存为 artifact，模型只能看到
2400 字节的预览；而召回上限 `_MODEL_VISIBLE_RECALL_VALUE_MAX_BYTES`（默认 **8000 字节**）
也装不下，于是模型**永远读不全**，只能回答"数据被截断"。

**实测（2026-10-18）**：`search_research_kb` 返回 **10,822 字节**（5 条片段，每条 text
约 1,800 字节）→ 必然越界。而该工具的全部价值就是"把依据原文交给模型"，被指纹化后
等于没给。用户问「茅台今年研报数据如何」时得到的就是"明细字段被截断"。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def _manager_cls():
    from agently.core.operation.Action.ActionArtifactManager import ActionArtifactManager

    return ActionArtifactManager


class TestArtifactLimitPatch:
    def test_research_query_with_bounded_result_keeps_inline_evidence(self) -> None:
        """研报关键词是普通输入，短结果应直接交给模型。"""
        from client.app.agent import _patch_action_artifact_limits

        _patch_action_artifact_limits()
        cls = _manager_cls()
        payload = {"verdict": "answer", "items": [
            {"text": "研报证据。" * 460, "source": {"title": "研报来源"}},
        ]}
        record = cls().finalize_action_result({
            "action_id": "search_research_kb", "kwargs": {"query": "白酒研报"},
            "executor_type": "function", "success": True, "result": payload, "data": payload,
        })
        assert not record.get("model_digest")
        assert cls.to_model_visible_records([record])[0]["result"] == payload

        sql_record = cls().finalize_action_result({
            "action_id": "query_sqlite", "kwargs": {"query": "SELECT 1"},
            "success": True, "result": payload, "data": payload,
        })
        assert sql_record.get("model_digest")

    def test_limits_raised_to_cover_rag_payload(self):
        """补丁后阈值必须能装下实测最大的工具结果（RAG 约 10.8KB）"""
        from client.app.agent import _patch_action_artifact_limits

        _patch_action_artifact_limits()
        cls = _manager_cls()
        assert cls._MODEL_VISIBLE_RECORD_MAX_BYTES >= 12000
        assert cls._MODEL_VISIBLE_RECALL_VALUE_MAX_BYTES >= 12000
        assert (cls._MODEL_VISIBLE_RESULT_PREVIEW_MAX_BYTES
                >= 8000), "预览也要放大，否则模型看不到足够上下文"

        # 用实测值反证：10,822 字节的 RAG 结果不该再被转成 artifact
        assert 10822 <= cls._MODEL_VISIBLE_RECORD_MAX_BYTES

    def test_patch_is_idempotent(self):
        from client.app.agent import _patch_action_artifact_limits

        _patch_action_artifact_limits()
        first = _manager_cls()._MODEL_VISIBLE_RECORD_MAX_BYTES
        _patch_action_artifact_limits()
        assert _manager_cls()._MODEL_VISIBLE_RECORD_MAX_BYTES == first

    def test_patch_never_raises_if_module_missing(self, monkeypatch):
        """框架换版后常量改名/模块消失 → 打日志跳过，**不能让对话起不来**"""
        import client.app.agent as agent_mod

        monkeypatch.setattr(agent_mod, "_ACTION_ARTIFACT_IMPORT", lambda: None)
        agent_mod._patch_action_artifact_limits()      # 不抛即通过


class TestCompactDepthPatch:
    """**只放大字节阈值是不够的** —— 卡住模型的是嵌套深度

    2026-10-18 实测：把 `_MODEL_VISIBLE_RECORD_MAX_BYTES` 从 6000 提到 32000 之后，
    模型依然报告 `preview omitted`。真正的原因是 `_compact_value` 在 `depth >= 2`
    时把**整个 dict** 换成一行 `"[dict keys=[...]]"`，而工具返回普遍是
    `{"ok":…, "items": [{…}]}` 这种两层结构 —— 最内层恰好落在 depth=2。
    """

    def test_nested_payload_survives_compaction(self):
        from client.app.agent import _action_artifact_cls, _patch_action_artifact_limits

        _patch_action_artifact_limits()
        cls = _action_artifact_cls()
        payload = {"ok": True, "verdict": "answer",
                   "items": [{"text": "贵州茅台2023年营业收入1476亿元",
                              "source": {"title": "茅台年报点评"}}]}
        out = str(cls._compact_value(payload, limit=8000))
        assert "1476亿元" in out, "正文必须能被模型看到"
        assert "[dict keys=" not in out, "不该再有整层 dict 被丢弃"

    def test_patch_is_idempotent_for_depth(self):
        from client.app.agent import _action_artifact_cls, _patch_action_artifact_limits

        _patch_action_artifact_limits()
        # classmethod 每次属性访问都会新建 bound method，所以比 `__func__`
        first = _action_artifact_cls()._compact_value.__func__
        _patch_action_artifact_limits()
        assert _action_artifact_cls()._compact_value.__func__ is first, \
            "重复调用不该层层包裹"

    def test_text_limit_floor_raised_above_framework_8000(self):
        """框架在 `_build_execution_digest` 里**硬编码** `limit=8000` 调它

        RAG 工具实测返回 15KB，被截到 8KB 后附 `truncated: true` —— 模型把这读作
        "preview omitted"。补丁必须把调用方传的 limit 抬到下限以上。
        """
        from client.app.agent import (
            COMPACT_TEXT_MIN_LIMIT, _action_artifact_cls, _patch_action_artifact_limits,
        )

        _patch_action_artifact_limits()
        cls = _action_artifact_cls()
        long_text = "研报正文" * 3000            # ≈ 12,000 字节，明显超过 8000
        out = str(cls._compact_value(long_text, limit=8000))   # 模拟框架的调用
        assert len(out.encode("utf-8")) > 8000, "不该再被截到框架写死的 8000"
        assert COMPACT_TEXT_MIN_LIMIT >= 16000
