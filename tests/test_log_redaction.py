"""日志脱敏测试（spec 93 §7.3）

纪律：
- 脱敏做在**唯一落盘出口**，不依赖各调用点自觉；
- 凭据类绝不入日志；手机号 / 邮箱 / 身份证打码；
- 超过阈值的大字符串存 blob，只留引用；
- 脱敏失败整行丢弃，不得原样落盘。
"""
from __future__ import annotations

import hashlib
import json

import pytest

pytestmark = pytest.mark.unit

from client.infra import log_redaction as lr


class TestPatterns:

    def test_api_key_redacted(self):
        text = lr.sanitize_text("key=sk-abcdefgh12345678 and oc_sk-zzzz9999yyyy")
        assert "sk-abcdefgh12345678" not in text
        assert "<redacted>" in text

    def test_bearer_redacted(self):
        text = lr.sanitize_text("Authorization: Bearer abc.def-123456789")
        assert "abc.def-123456789" not in text
        assert "Bearer <redacted>" in text

    def test_phone_masked(self):
        assert lr.sanitize_text("联系 13812345678") == "联系 138****5678"

    def test_email_masked(self):
        assert lr.sanitize_text("mail alice@example.com") == "mail a***@example.com"

    def test_email_masking_preserves_long_ordinary_text_and_adjacent_addresses(self) -> None:
        value = "x" * 52200
        text = f"{value} @不成地址 mailto:alice@example.com+bob@example.net"
        assert lr.sanitize_text(text) == f"{value} @不成地址 mailto:a***@example.com+***@example.net"
        assert lr.sanitize_text(f"{value}@example.com") == "x***@example.com"

    def test_id_card_masked(self):
        text = lr.sanitize_text("身份证 110101199001011234")
        assert "110101199001011234" not in text
        assert text.startswith("身份证 110101")

    def test_normal_text_untouched(self):
        assert lr.sanitize_text("茅台 1688.50 元") == "茅台 1688.50 元"


class TestStructured:

    def test_sensitive_key_value_replaced(self):
        row = {"password": "p@ssw0rd", "api_key": "abc12345", "user": "alice"}
        cleaned = lr.sanitize_value(row)
        assert cleaned["password"] == "<redacted>"
        assert cleaned["api_key"] == "<redacted>"
        assert cleaned["user"] == "alice"

    def test_token_counter_not_redacted(self):
        row = {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500}
        cleaned = lr.sanitize_value(row)
        assert cleaned == row

    def test_nested_list_and_dict(self):
        row = {"payload": {"items": [{"phone": "13812345678"},
                                     {"email": "bob@test.cn"}]}}
        cleaned = lr.sanitize_value(row)
        assert cleaned["payload"]["items"][0]["phone"] == "138****5678"
        assert cleaned["payload"]["items"][1]["email"] == "b***@test.cn"

    def test_json_line_is_valid(self):
        line = lr.sanitize_json_line({"a": "13812345678", "n": 1})
        assert json.loads(line)["a"] == "138****5678"

    def test_trace_correlation_ids_are_not_mistaken_for_identity_numbers(self) -> None:
        identifier = "1f3ddab44e184507972381691733e855"
        row = {"session_id": identifier, "trace_id": identifier, "origin_trace_id": identifier,
               "clarification_id": identifier, "payload": {"response_id": identifier},
               "message": identifier, "run_id": "13812345678"}
        cleaned = json.loads(lr.sanitize_json_line(row))
        for key in ("session_id", "trace_id", "origin_trace_id", "clarification_id"):
            assert cleaned[key] == identifier
        assert cleaned["payload"]["response_id"] == identifier
        assert cleaned["message"] != identifier and cleaned["run_id"] == "138****5678"


class TestBlob:

    def test_large_string_is_redacted_before_blob_storage(self, tmp_path) -> None:
        original = ("备注 " * 40) + "Bearer abc.def-123456789 联系 13812345678"
        cleaned = lr.sanitize_value({"command": original}, blob_dir=tmp_path, blob_limit=100)
        blob = (tmp_path / cleaned["command"]["_ref"]).read_text(encoding="utf-8")
        assert "abc.def-123456789" not in blob and "13812345678" not in blob
        assert "Bearer <redacted>" in blob and "138****5678" in blob

    def test_large_string_stored_as_blob(self, tmp_path):
        big = "x" * 200
        cleaned = lr.sanitize_value({"command": big}, blob_dir=tmp_path, blob_limit=100)
        ref = cleaned["command"]
        assert ref["_ref"].startswith("blobs/")
        assert ref["_chars"] == 200
        digest = hashlib.sha256(big.encode("utf-8")).hexdigest()
        assert ref["sha256"] == digest
        assert (tmp_path / "blobs" / f"{digest}.txt").read_text(encoding="utf-8") == big

    def test_small_string_not_blobbed(self, tmp_path):
        cleaned = lr.sanitize_value({"command": "small"}, blob_dir=tmp_path, blob_limit=100)
        assert cleaned["command"] == "small"


class TestFailure:

    def test_sanitize_failure_returns_none(self, monkeypatch):
        def _boom(_value):
            raise RuntimeError("regex broken")

        monkeypatch.setattr(lr, "sanitize_text", _boom)
        assert lr.sanitize_json_line({"a": "b"}) is None


class TestJsonlIntegration:

    def test_write_jsonl_sanitizes_everything(self, monkeypatch, tmp_path):
        from client.infra import agent_observability as obs

        monkeypatch.setattr(obs, "_load_config",
                            lambda: {"jsonl": True, "dir": str(tmp_path), "enabled": True})
        obs._write_jsonl({
            "command": "联系 13812345678，邮箱 bob@test.cn",
            "api_key": "sk-should-not-leak",
            "input_tokens": 1200,
        })
        path = next(tmp_path.glob("events_*.jsonl"))
        text = path.read_text(encoding="utf-8")
        assert "13812345678" not in text
        assert "138****5678" in text
        assert "sk-should-not-leak" not in text
        assert "b***@test.cn" in text
        assert '"input_tokens": 1200' in text


class TestAppLog:

    def test_logging_formatter_redacts(self):
        """app.log 出口同样脱敏（spec 93 §7.3）"""
        import logging

        from client.app.logging_setup import _RedactingFormatter

        fmt = _RedactingFormatter("%(message)s")
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1,
            "联系 13812345678，key sk-abcdefgh1234", None, None)
        out = fmt.format(record)
        assert "13812345678" not in out
        assert "138****5678" in out
        assert "sk-abcdefgh1234" not in out
        assert "<redacted>" in out
