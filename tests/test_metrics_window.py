"""指标窗口查询测试（spec 92，数据源 = MySQL 明细表）

口径重点：
- 窗口过滤必须按事件时间，不按写入时间；
- 分位用 nearest-rank，结果可复现；
- `all` = 全部历史（持久化后不再有「进程启动至今」语义）；
- token / 质量 / 对话列表与看板契约一致。

测试隔离：`store.clear()` 内部强制校验库名以 `_test` 结尾。
"""
from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.unit

from client.infra.metrics_window import WindowStore, parse_window


@pytest.fixture
def store():
    instance = WindowStore()
    instance.clear()
    yield instance
    instance.clear()


def _llm(store, *, key, model="m", duration_ms=None, at=None,
         input_tokens=None, output_tokens=None, cached_tokens=None,
         reasoning_tokens=None, usage_missing=False, success=True, ttft_ms=None):
    store.record_llm_call(
        call_key=key, model=model, duration_ms=duration_ms, at=at,
        input_tokens=input_tokens, output_tokens=output_tokens,
        cached_tokens=cached_tokens, reasoning_tokens=reasoning_tokens,
        usage_missing=usage_missing, success=success, ttft_ms=ttft_ms,
    )


class TestParseWindow:

    def test_all_supported_windows(self):
        assert parse_window("5m") == 300
        assert parse_window("1h") == 3600
        assert parse_window("24h") == 86400
        assert parse_window("7d") == 604800
        assert parse_window("all") == 0

    def test_invalid_window_raises(self):
        with pytest.raises(ValueError, match="window 仅支持"):
            parse_window("2h")


class TestQuery:

    def test_window_filters_by_event_time(self, store):
        now = time.time()
        _llm(store, key="a", duration_ms=1000, at=now - 600)
        _llm(store, key="b", duration_ms=2000, at=now - 30)
        _llm(store, key="c", duration_ms=3000, at=now - 5)

        assert store.query("llm", "5m")["count"] == 2
        assert store.query("llm", "1h")["count"] == 3
        assert store.query("llm", "5m")["sum"] == 5.0

    def test_percentiles_are_nearest_rank(self, store):
        now = time.time()
        for value in range(1, 101):
            _llm(store, key=f"k{value}", duration_ms=float(value) * 1000, at=now - 10)
        payload = store.query("llm", "1h")
        assert payload["p50"] == 50.0
        assert payload["p90"] == 90.0
        assert payload["p95"] == 95.0
        assert payload["p99"] == 99.0

    def test_empty_returns_null_quantiles(self, store):
        payload = store.query("tool", "1h")
        assert payload["count"] == 0
        assert payload["p95"] is None
        assert payload["note"] == "无样本"

    def test_group_by_label(self, store):
        now = time.time()
        store.record_tool_call(tool_name="a", duration_ms=100, at=now - 10)
        store.record_tool_call(tool_name="a", duration_ms=200, at=now - 9)
        store.record_tool_call(tool_name="b", duration_ms=500, at=now - 8)
        payload = store.query("tool", "1h", group_by="tool_name")
        groups = {g["group_key"]: g for g in payload["groups"]}
        assert groups["a"]["samples"] == 2
        assert groups["b"]["samples"] == 1
        assert groups["b"]["p95"] == 0.5

    def test_window_semantics(self, store):
        assert store.query("agent", "1h")["window_semantics"] == "rolling_window"
        assert store.query("agent", "all")["window_semantics"] == "cumulative_all_time"

    def test_null_duration_excluded_from_percentiles(self, store):
        """没有结束事件就没有可信耗时，不补 0"""
        now = time.time()
        _llm(store, key="with-duration", duration_ms=1000, at=now - 10)
        _llm(store, key="without-duration", at=now - 9)
        payload = store.query("llm", "1h")
        assert payload["count"] == 1
        assert payload["p95"] == 1.0


class TestTimeseries:

    def test_buckets_are_filled(self, store):
        now = time.time()
        _llm(store, key="a", duration_ms=1000, at=now - 240)
        _llm(store, key="b", duration_ms=1000, at=now - 10)
        rows = store.timeseries("llm_calls", "5m", bucket_seconds=60)
        assert len(rows) == 6
        assert sum(row["count"] for row in rows) == 2
        assert all("ts_iso" in row for row in rows)

    def test_all_window_starts_at_first_sample(self, store):
        """`all` 不能从 epoch 0 补桶（否则会生成数万个点）"""
        now = time.time()
        for i in range(3):
            _llm(store, key=f"k{i}", duration_ms=1000, at=now - 3600 + i * 600)
        rows = store.timeseries("llm_calls", "all", bucket_seconds=3600)
        assert 1 <= len(rows) <= 3

    def test_all_window_empty_returns_empty(self, store):
        assert store.timeseries("llm_calls", "all", bucket_seconds=3600) == []

    def test_p95_per_bucket(self, store: WindowStore) -> None:
        """五分钟边界两侧的样本各自计算 P95，按桶的起始时刻核对。"""
        seconds = 300
        boundary = int(time.time()) // seconds * seconds
        for value in (1.0, 2.0, 3.0):
            _llm(store, key=f"k{value}", duration_ms=value * 1000, at=boundary - 1)
        _llm(store, key="boundary", duration_ms=500, at=boundary)

        rows = store.timeseries("llm", "1h", bucket_seconds=seconds)

        per_bucket = {row["ts"]: (row["count"], row["p95"]) for row in rows}
        assert per_bucket[boundary - seconds] == (3, 3.0)
        assert per_bucket[boundary] == (1, 0.5)


class TestTokens:

    def test_summary_by_model(self, store):
        now = time.time()
        _llm(store, key="a", model="m1", input_tokens=100, output_tokens=20,
             cached_tokens=8, reasoning_tokens=5, at=now - 10)
        _llm(store, key="b", model="m1", input_tokens=50, output_tokens=10, at=now - 9)
        _llm(store, key="c", model="m2", input_tokens=30, output_tokens=5, at=now - 8)
        payload = store.token_summary("1h")
        assert payload["totals"]["input_tokens"] == 180
        assert payload["totals"]["output_tokens"] == 35
        assert payload["totals"]["cached_tokens"] == 8
        assert payload["totals"]["reasoning_tokens"] == 5
        models = {m["model"]: m for m in payload["models"]}
        assert models["m1"]["total_tokens"] == 180
        assert models["m2"]["total_tokens"] == 35

    def test_window_excludes_old_tokens(self, store):
        now = time.time()
        _llm(store, key="old", model="m1", input_tokens=100, output_tokens=20,
             at=now - 7200)
        _llm(store, key="new", model="m1", input_tokens=10, output_tokens=2,
             at=now - 10)
        assert store.token_summary("1h")["totals"]["input_tokens"] == 10

    def test_usage_missing_is_not_zero(self, store):
        now = time.time()
        _llm(store, key="missing", usage_missing=True, at=now - 10)
        samples = store.token_samples("1h")
        assert samples == []


class TestQuality:

    def test_rates_and_top_failed(self, store):
        now = time.time()
        store.record_conversation(duration_ms=1000, llm_calls=2, tool_calls=1,
                                  trace_id="t1", at=now - 10)
        store.record_conversation(duration_ms=500, llm_calls=1, tool_calls=0,
                                  trace_id="t2", at=now - 9)
        store.record_tool_call(tool_name="a", duration_ms=10, success=True, at=now - 8)
        store.record_tool_call(tool_name="a", duration_ms=10, success=False, at=now - 7)
        store.record_tool_call(tool_name="b", duration_ms=10, success=False, at=now - 6)
        store.record_tool_call(tool_name="b", duration_ms=10, success=False, at=now - 5)
        _llm(store, key="miss", usage_missing=True, at=now - 4)

        q = store.quality("1h")
        assert q["conversations"] == 2
        assert q["tool_calls"] == 4
        assert q["tool_failures"] == 3
        assert q["tool_failure_rate"] == 0.75
        assert q["zero_tool_conversations"] == 1
        assert q["zero_tool_rate"] == 0.5
        assert q["avg_llm_calls"] == 1.5
        assert q["usage_missing"] == 1
        assert q["top_failed_tools"][0] == {"tool_name": "b", "failures": 2}

    def test_empty_quality_returns_none_rates(self, store):
        q = store.quality("1h")
        assert q["conversations"] == 0
        assert q["tool_failure_rate"] is None
        assert q["zero_tool_rate"] is None
        assert q["avg_llm_calls"] is None


class TestConversations:

    def test_recent_first_and_limit(self, store):
        now = time.time()
        for i in range(5):
            store.record_conversation(duration_ms=100 + i, llm_calls=i,
                                      tool_calls=1, trace_id=f"t{i}", at=now - 10 + i)
        rows = store.conversations("1h", limit=3)
        assert [row["trace_id"] for row in rows] == ["t4", "t3", "t2"]
        assert rows[0]["duration_ms"] == 104


class TestClearAndSizes:

    def test_clear_resets_everything(self, store):
        _llm(store, key="k1", duration_ms=1000)
        store.record_conversation(duration_ms=1, llm_calls=1, tool_calls=0,
                                  trace_id="t1")
        assert store.sizes()["llm_calls"] == 1
        store.clear()
        assert store.sizes() == {"llm_calls": 0, "tool_calls": 0, "conversations": 0}

    def test_clear_refuses_non_test_database(self, store: WindowStore, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services import local_db

        class FakeDB:
            def execute(self, *_args, **_kwargs):
                return [{"db": "QTrader"}]

            def execute_update(self, *_args, **_kwargs):
                raise AssertionError("非测试库不得执行删除")

        # 仅在保护检查期间使用非测试库名，退出后由真实隔离库完成夹具清理。
        with monkeypatch.context() as probe:
            probe.setattr(local_db, "get_db", lambda mode="live": FakeDB())
            with pytest.raises(RuntimeError, match="只允许在测试库"):
                store.clear()
