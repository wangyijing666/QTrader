"""性能去重相关回归测试（六轮 P2-3）

覆盖两处「同一份数据被重复计算/重复拉取」的修复：
1. `trade_plan.generate_plans` 每股只算一次快照与策略信号
   （原实现每股 2 次快照 + 2 次 9 策略 → 每股 18 次 K 线 HTTP）；
2. `signal_runner` 的同 (code, period, count) K 线短缓存
   （9 个策略共享 1 次拉取）。
"""
import pytest

pytestmark = pytest.mark.unit


# ════════════════════════════════════════════════════════════
# signal_runner K 线缓存
# ════════════════════════════════════════════════════════════

class _CountingMarket:
    """记录 get_kline 调用次数的伪数据源"""

    def __init__(self, fail_first: bool = False):
        self.calls: list[tuple[str, str, int]] = []
        self.fail_first = fail_first
        self._n = 0

    def get_kline(self, code, period="1d", count=120, dividend_type="front"):
        self.calls.append((code, period, count))
        self._n += 1
        if self.fail_first and self._n == 1:
            return None
        return {"code": code, "dates": ["20240101"], "close": [10.0],
                "open": [10.0], "high": [10.0], "low": [10.0], "volume": [1.0]}


class TestSignalKlineCache:
    def setup_method(self):
        from client.services.signal_runner import _reset_kline_cache
        _reset_kline_cache()

    def test_same_key_fetches_once(self):
        from client.services.signal_runner import _get_cached_kline
        m = _CountingMarket()
        for _ in range(9):                      # 模拟 9 个策略
            _get_cached_kline(m, "600519.SH", "1d", 120)
        assert len(m.calls) == 1, "同 (code, period, count) 应只拉一次"

    def test_different_keys_fetch_separately(self):
        from client.services.signal_runner import _get_cached_kline
        m = _CountingMarket()
        _get_cached_kline(m, "600519.SH", "1d", 120)
        _get_cached_kline(m, "000001.SZ", "1d", 120)
        _get_cached_kline(m, "600519.SH", "1m", 480)
        assert len(m.calls) == 3

    def test_ttl_expiry_refetches(self, monkeypatch):
        from client.services import signal_runner
        monkeypatch.setattr(signal_runner, "_KLINE_TTL", 0.0)
        m = _CountingMarket()
        signal_runner._get_cached_kline(m, "600519.SH", "1d", 120)
        signal_runner._get_cached_kline(m, "600519.SH", "1d", 120)
        assert len(m.calls) == 2

    def test_failure_not_cached(self):
        """拉取失败不缓存，下次仍重试（避免把瞬时故障固化 TTL 时长）"""
        from client.services.signal_runner import _get_cached_kline
        m = _CountingMarket(fail_first=True)
        assert _get_cached_kline(m, "600519.SH", "1d", 120) is None
        assert _get_cached_kline(m, "600519.SH", "1d", 120) is not None
        assert len(m.calls) == 2

    def test_cache_key_count_bounded(self, monkeypatch):
        from client.services import signal_runner
        monkeypatch.setattr(signal_runner, "_KLINE_MAX_KEYS", 3)
        m = _CountingMarket()
        for i in range(6):
            signal_runner._get_cached_kline(m, f"60000{i}.SH", "1d", 120)
        assert len(signal_runner._kline_cache) <= 3


# ════════════════════════════════════════════════════════════
# trade_plan 去重
# ════════════════════════════════════════════════════════════

class TestAnalyzePositionInjection:
    """analyze_position 接受预计算的 snapshot/signals/env，不再重复计算"""

    def _patch(self, monkeypatch, calls: dict):
        from client.services import trade_plan as tp

        monkeypatch.setattr(tp, "build_snapshot",
                            lambda code, _: calls.__setitem__("snapshot", calls["snapshot"] + 1)
                            or {"close": 10.0, "change_pct": 1.0, "trend": "up"})
        monkeypatch.setattr(tp, "_collect_strategy_signals",
                            lambda code, _: calls.__setitem__("signals", calls["signals"] + 1)
                            or [{"strategy_key": "ma-crossover", "signal": "buy"}])
        monkeypatch.setattr(tp, "get_market_env", lambda: calls.__setitem__("env", calls["env"] + 1)
                            or {"label": "震荡市"})
        monkeypatch.setattr(tp, "_build_plan_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(tp, "_validate_result",
                            lambda raw, pos: {"stock_code": pos["stock_code"],
                                              "action": "hold"})
        return tp

    def test_injected_values_avoid_recompute(self, monkeypatch):
        calls = {"snapshot": 0, "signals": 0, "env": 0}
        tp = self._patch(monkeypatch, calls)
        pos = {"stock_code": "600519.SH"}

        tp.analyze_position(pos, llm_call=lambda s, u: {},
                            snapshot={"close": 1}, signals=[], env={"label": "x"})

        assert calls["snapshot"] == 0, "传入 snapshot 时不应再算"
        assert calls["signals"] == 0, "传入 signals 时不应再算"
        assert calls["env"] == 0, "传入 env 时不应再算"

    def test_without_injection_still_computes(self, monkeypatch):
        """不传时保持旧行为（向后兼容）"""
        calls = {"snapshot": 0, "signals": 0, "env": 0}
        tp = self._patch(monkeypatch, calls)
        tp.analyze_position({"stock_code": "600519.SH"}, llm_call=lambda s, u: {})
        assert calls["snapshot"] == 1
        assert calls["signals"] == 1
        assert calls["env"] == 1

    def test_generate_plans_computes_once_per_stock(self, monkeypatch):
        """generate_plans：每股快照/信号各只算一次（修复双倍计算）"""
        from client.services import trade_plan as tp
        calls = {"snapshot": 0, "signals": 0, "env": 0}
        self._patch(monkeypatch, calls)

        monkeypatch.setattr(tp, "_load_positions", lambda: [
            {"stock_code": "600519.SH", "volume": 100},
            {"stock_code": "000001.SZ", "volume": 200},
        ])
        monkeypatch.setattr(tp, "save_plan", lambda plan: None)
        monkeypatch.setattr(tp, "get_market_env", lambda: {"label": "震荡市"})

        tp.generate_plans(llm_call=lambda s, u: {})

        assert calls["snapshot"] == 2, "2 只股票应各算 1 次快照（而非 4 次）"
        assert calls["signals"] == 2, "2 只股票应各算 1 次信号（而非 4 次）"


# ════════════════════════════════════════════════════════════
# 工具结果截断（六轮 P2-4）
# ════════════════════════════════════════════════════════════

class TestToolResultTruncation:
    def test_short_result_unchanged(self):
        from client.app.chat_api import _truncate_tool_result
        assert _truncate_tool_result('{"ok": true}') == '{"ok": true}'

    def test_long_result_truncated_with_marker(self):
        import json
        from client.app.chat_api import (
            TOOL_RESULT_MAX_CHARS,
            _truncate_tool_result,
        )
        long_text = json.dumps({"data": ["x" * 50] * 500}, ensure_ascii=False)
        assert len(long_text) > TOOL_RESULT_MAX_CHARS
        out = _truncate_tool_result(long_text)
        assert len(out) < len(long_text)
        assert "_truncated" in out
        # 标注必须能被解析出来，且说明原始长度
        marker_line = out.strip().splitlines()[-1]
        meta = json.loads(marker_line)
        assert meta["_truncated"] is True
        assert meta["_original_chars"] == len(long_text)

    def test_truncation_preserves_head(self):
        from client.app.chat_api import _truncate_tool_result
        text = '{"head_marker": 1, "data": "' + "y" * 20000 + '"}'
        out = _truncate_tool_result(text)
        assert out.startswith('{"head_marker": 1')

    def test_empty_input_safe(self):
        from client.app.chat_api import _truncate_tool_result
        assert _truncate_tool_result("") == ""
        assert _truncate_tool_result(None) is None
