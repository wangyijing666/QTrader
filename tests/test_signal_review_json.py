"""LLM 输出被截断时的解析容错（2026-10-21 实测缺陷）

现象：仪表盘显示 `review_signal` 失败 13 次，报
`Expecting ',' delimiter: line 1 column 430` 或 `LLM 输出不含 JSON`。

根因：`max_tokens=2048` 不够时服务端截断 content，JSON 停在半截
（`... "SAR 17.68` 之后没有闭合）。`_parse_json` 直接 `json.loads` 整段，
必然抛异常；而这类失败与"模型判断错"无关，是传输层截断。

修复两层：
1. 截断可识别（`finish_reason == "length"`）→ 抛明确的截断错误，便于告警；
2. 截断/非法时尝试**抢救式解析**：截到最后一个完整结构，补全括号后解析，
   能救回大部分内容（evidence 少一条也好过整次失败）。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.signal_reviewer import _parse_json


class TestParseJson:
    def test_normal_json(self):
        assert _parse_json('{"verdict": "weak", "score": 40}') == {
            "verdict": "weak", "score": 40}

    def test_markdown_fence(self):
        """围栏包裹也能量取"""
        text = '```json\n{"verdict": "strong", "score": 80}\n```'
        assert _parse_json(text)["verdict"] == "strong"

    def test_truncated_recovers_partial(self):
        """截断在 evidence 中间 → 抢救出已完整的字段

        实测样本：`{"verdict": "weak", "score": 36, "evidence": ["趋势向上（22.55 站上 SMA20...`
        """
        text = ('{"verdict": "weak", "score": 36, "evidence": '
                '["趋势向上（22.55 站上 SMA20 20.11，EMA12(20.26)>EMA26(19.83)，SAR 17.68')
        got = _parse_json(text)
        assert got["verdict"] == "weak"
        assert got["score"] == 36
        assert isinstance(got["evidence"], list)

    def test_truncated_at_object_level(self):
        """截断在嵌套对象里也能救回顶层字段"""
        text = '{"verdict": "weak", "score": 36, "summary": "一句话'
        got = _parse_json(text)
        assert got["verdict"] == "weak"
        assert got["score"] == 36

    def test_no_json_raises(self):
        with pytest.raises(ValueError):
            _parse_json("模型直接给了一段自然语言，没有 JSON")

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            _parse_json("")

    def test_unrecoverable_garbage_raises(self):
        """完全没有可救内容时仍抛 ValueError，不返回半成品"""
        with pytest.raises(ValueError):
            _parse_json('{"score":')
