"""分位计算契约测试（spec 92 §2.2 / §2.3）

覆盖三层：
1. `histogram_quantile` 纯函数（契约示例写死值 + 边界三连）
2. `read_histogram` 的 REGISTRY 读取与桶边界来源（**不得硬编码**）
3. `quantiles` 的返回载荷（空态 / 分组排序 / 可信度标注 / 异常不冒泡）

隔离策略：prometheus_client 的指标是进程级单例，真实 REGISTRY 会被其他测试污染。
因此所有数值断言都把 `quantile.REGISTRY` monkeypatch 成独立 `CollectorRegistry`，
只测「本模块读注册表」的逻辑；纯函数层完全不碰注册表。
"""
from __future__ import annotations

import pytest
from prometheus_client import CollectorRegistry, Histogram

from client.infra import metrics as metrics_mod
from client.infra import quantile as q

INF = float("inf")

#: spec 92 §2.2 契约示例：工具桶 + 观测值 0.05 / 0.3 / 0.8
TOOL_BUCKETS = [(0.1, 1), (0.5, 2), (1, 3), (5, 3), (10, 3), (30, 3), (60, 3), (INF, 3)]
#: spec 92 §2.2 契约示例：全部落在 +Inf 之外（观测 100 / 110 / 120）
TOOL_BUCKETS_OVERFLOW = [(0.1, 0), (0.5, 0), (1, 0), (5, 0), (10, 0), (30, 0), (60, 0), (INF, 3)]


# ── 1. 纯函数：契约示例 ──

def test_contract_example_quantiles_exact():
    """spec 92 §2.2 写死的四个分位值必须逐位命中"""
    assert q.histogram_quantile(0.50, TOOL_BUCKETS) == pytest.approx(0.3, rel=1e-9)
    assert q.histogram_quantile(0.90, TOOL_BUCKETS) == pytest.approx(0.85, rel=1e-9)
    assert q.histogram_quantile(0.95, TOOL_BUCKETS) == pytest.approx(0.925, rel=1e-9)
    assert q.histogram_quantile(0.99, TOOL_BUCKETS) == pytest.approx(0.985, rel=1e-9)


def test_quantile_alias_exists():
    """`quantile` 是 `histogram_quantile` 的别名（方案 Phase 2 用 quantile() 表述）"""
    assert q.quantile is q.histogram_quantile


def test_overflow_falls_back_to_last_finite_bound():
    """全部落在最大桶之外 → 回退到最后一个有限桶上界（下界而非真值）"""
    for quant in (0.5, 0.9, 0.95, 0.99):
        assert q.histogram_quantile(quant, TOOL_BUCKETS_OVERFLOW) == pytest.approx(60.0, rel=1e-9)


def test_empty_and_zero_total_return_none():
    """空桶列表 / 总计数为 0 → None（不是 0.0，也不抛）"""
    assert q.histogram_quantile(0.95, []) is None
    assert q.histogram_quantile(0.95, [(1, 0), (INF, 0)]) is None


def test_first_bucket_with_nonpositive_bound():
    """b == 0 且首个桶上界 <= 0 → 直接返回该上界（不做插值）"""
    buckets = [(-1.0, 2), (1.0, 4), (INF, 4)]
    assert q.histogram_quantile(0.25, buckets) == pytest.approx(-1.0, rel=1e-9)


def test_single_observation_single_bucket():
    """单样本落在首个有限桶 → 桶内线性插值（rank = q * 1）"""
    buckets = [(1.0, 1), (INF, 1)]
    # rank = 0.5 * 1 = 0.5，b=0，bucket_start=0.0 → 0 + 1 * 0.5 / 1 = 0.5
    assert q.histogram_quantile(0.5, buckets) == pytest.approx(0.5, rel=1e-9)


# ── 2. REGISTRY 读取：桶边界来源 ──

def _isolated_tool_histogram(values: list[float], buckets: list[float]) -> CollectorRegistry:
    """在独立注册表里造一个与真实工具延迟同名同桶的 Histogram 并观测"""
    reg = CollectorRegistry()
    h = Histogram("qtrader_tool_execution_duration_seconds", "probe", ["tool_name"],
                  buckets=buckets, registry=reg)
    for v in values:
        h.labels(tool_name="get_market_quote").observe(v)
    return reg


def test_read_histogram_matches_contract_example(monkeypatch):
    """端到端复现 §2.2 契约示例：观测 0.05/0.3/0.8 → p50=0.3 / p90=0.85 / p95=0.925"""
    reg = _isolated_tool_histogram([0.05, 0.3, 0.8], [0.1, 0.5, 1, 5, 10, 30, 60])
    monkeypatch.setattr(q, "REGISTRY", reg)

    hist = q.read_histogram("qtrader_tool_execution_duration_seconds")
    assert hist["count"] == 3
    assert hist["sum"] == pytest.approx(1.15, rel=1e-9)
    assert q.histogram_quantile(0.5, hist["buckets"]) == pytest.approx(0.3, rel=1e-9)
    assert q.histogram_quantile(0.9, hist["buckets"]) == pytest.approx(0.85, rel=1e-9)


def test_buckets_are_read_not_hardcoded(monkeypatch):
    """桶边界必须等于 metrics.py 真实 Histogram 的 bounds —— 改 buckets 接口自动跟随"""
    monkeypatch.setattr(q, "REGISTRY", CollectorRegistry())
    for key, obj_attr in (("agent", "_AGENT_DURATION"),
                          ("llm", "_LLM_LATENCY"),
                          ("tool", "_TOOL_DURATION")):
        metrics_mod.setup_metrics()
        obj = getattr(metrics_mod, obj_attr)
        expected = [float(b) for b in obj._upper_bounds if b != INF]
        got = q.read_histogram(q.SUPPORTED_METRICS[key])["buckets"]
        # read_histogram 的 buckets 末位必须是 +Inf（histogram_quantile 靠它取 total）
        assert got[-1][0] == INF, f"{key} 缺少 +Inf 桶"
        assert [le for le, _cum in got[:-1]] == expected, f"{key} 桶边界漂移"
        # 对外载荷（quantiles）则不含 +Inf
        assert q.quantiles(key)["buckets"] == expected, f"{key} 载荷桶边界漂移"


def test_buckets_available_without_any_observation(monkeypatch):
    """未被观测的带标签 Histogram 在 REGISTRY 里不可见，桶边界仍须给全（读指标对象）"""
    monkeypatch.setattr(q, "REGISTRY", CollectorRegistry())
    metrics_mod.setup_metrics()
    hist = q.read_histogram("qtrader_llm_latency_seconds")
    assert hist["count"] == 0
    assert [le for le, _cum in hist["buckets"][:-1]] == [0.5, 1, 2, 5, 10, 30]
    assert hist["buckets"][-1][0] == INF


# ── 3. quantiles 返回载荷（数据源 = MySQL 明细表）──

@pytest.fixture
def clean_store():
    from client.infra.metrics_window import store

    store.clear()
    yield store
    store.clear()


def test_quantiles_empty_state_shape(clean_store):
    """空数据：count=0、四个分位为 None、buckets 仍给全、note=无样本、不抛"""
    payload = q.quantiles("llm")

    assert payload["metric"] == "llm"
    assert payload["metric_name"] == "qtrader_llm_latency_seconds"
    assert payload["window"] == "all"
    assert payload["window_semantics"] == "cumulative_all_time"
    assert payload["unit"] == "seconds"
    assert payload["group_label"] == "model" and payload["groups_by"] == "model"
    assert payload["count"] == 0 and payload["samples"] == 0
    assert payload["sum"] == 0.0
    assert payload["p50"] is None and payload["p95"] is None
    assert payload["capped"] is False
    assert payload["low_sample"] is True
    assert payload["groups"] == []
    assert payload["note"] == "无样本"


def test_quantiles_buckets_invalid_metric_and_window(monkeypatch):
    """非法 metric / window 一律抛 ValueError（由 API 层转 400）"""
    metrics_mod.setup_metrics()
    with pytest.raises(ValueError, match="agent\\|llm\\|tool"):
        q.quantiles("bogus")
    with pytest.raises(ValueError, match="window 仅支持"):
        q.quantiles("agent", window="2h")


def test_quantiles_rolling_window_uses_store(clean_store):
    """1h 等窗口读 MySQL 明细，而不是累计直方图"""
    import time

    clean_store.record_conversation(
        duration_ms=2000, llm_calls=1, tool_calls=0,
        trace_id="t-rolling", at=time.time() - 5,
    )
    payload = q.quantiles("agent", window="1h")
    assert payload["window_semantics"] == "rolling_window"
    assert payload["count"] == 1
    assert payload["p95"] == 2.0
    assert payload["buckets"]


def test_quantiles_agent_has_no_groups(clean_store):
    """agent 无标签维度 → groups 恒为 []，且 group_label / groups_by 均为 None"""
    import time

    clean_store.record_conversation(
        duration_ms=700, llm_calls=1, tool_calls=0,
        trace_id="t-agent", at=time.time() - 5,
    )

    payload = q.quantiles("agent")
    assert payload["group_label"] is None and payload["groups_by"] is None
    assert payload["groups"] == []
    assert payload["count"] == 1
    # 原始样本 nearest-rank：单样本 p50 就是它本身（不再是桶内插值的 0.75）
    assert payload["p50"] == pytest.approx(0.7, rel=1e-9)
    assert payload["note"] is None


def test_quantiles_groups_grouped_and_sorted(clean_store):
    """llm 按 model 分组；groups 按 samples 降序、同 samples 按 group_key 字典序升序"""
    import time

    now = time.time()
    for i in range(3):
        clean_store.record_llm_call(
            call_key=f"zeta-{i}", model="zeta", duration_ms=600, at=now - 5 + i * 0.001)
    clean_store.record_llm_call(call_key="alpha", model="alpha", duration_ms=600, at=now - 4)
    clean_store.record_llm_call(call_key="beta", model="beta", duration_ms=600, at=now - 3)

    payload = q.quantiles("llm")
    assert [g["group_key"] for g in payload["groups"]] == ["zeta", "alpha", "beta"]
    assert payload["count"] == 5
    assert payload["groups"][0]["samples"] == 3


def test_quantiles_low_sample_and_capped_flags(clean_store):
    """精确分位不存在桶截断：慢样本的 P95 就是真实值，capped 恒 False"""
    import time

    now = time.time()
    for i in range(25):
        clean_store.record_tool_call(
            tool_name="slow_tool", duration_ms=100_000, at=now - 10 + i * 0.001)

    payload = q.quantiles("tool")
    assert payload["count"] == 25
    assert payload["low_sample"] is False           # 25 >= 20
    assert payload["capped"] is False               # 不再有 +Inf 桶截断
    assert payload["p95"] == pytest.approx(100.0, rel=1e-9)
    assert payload["groups"][0]["capped"] is False


def test_quantiles_never_raises_on_broken_storage(monkeypatch):
    """存储读取异常不得冒泡：降级成空态载荷（samples=0 + note）"""
    from client.infra import metrics_window

    def _boom(*_args, **_kwargs):
        raise RuntimeError("storage exploded")

    monkeypatch.setattr(metrics_window.storage, "fetch_tool_calls", _boom)
    payload = q.quantiles("tool")
    assert payload["samples"] == 0
    assert payload["p95"] is None
    assert payload["note"] is not None
