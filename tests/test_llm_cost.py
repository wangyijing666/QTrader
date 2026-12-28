"""LLM 成本计量契约测试（spec 92 §2.6）

核心不变量：**未配置单价的模型返回 `None` 并标注 `pricing_missing`；绝不返回 0.0、
绝不用默认价、绝不用其他模型的价**。这条是所有成本数字可信的前提。

隔离策略：用独立 `CollectorRegistry` + monkeypatch，不碰真实 REGISTRY；
settings 走注入，不读真实 `client/settings.yaml`。
"""
from __future__ import annotations

import pytest
from prometheus_client import CollectorRegistry, Counter

from client.services import llm_cost as c


@pytest.fixture()
def pricing(monkeypatch):
    """注入一份测试单价表（不读真实 settings.yaml）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing_currency": "USD",
        "pricing": {
            "deepseek-v4.1-flash": {"input_per_1k": 0.00027, "output_per_1k": 0.0011},
        },
    })
    return c


# ── 1. 单价缺失：绝不编价 ──

def test_missing_pricing_returns_none_not_zero(monkeypatch):
    """未知模型 / 空单价表 → None（**不是 0.0**）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {})
    assert c.estimate_cost("any-model", 1000, 500) is None
    assert c.estimate_cost("", 1000, 500) is None
    assert c.estimate_cost(None, 1000, 500) is None


def test_pricing_partially_filled_is_missing(monkeypatch):
    """只填了 input 没填 output → 该模型整体视为未配置"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing": {"m1": {"input_per_1k": 0.001}},
    })
    assert c.estimate_cost("m1", 1000, 500) is None


def test_detail_marks_pricing_missing(monkeypatch):
    """details 全为 null + status=pricing_missing（前端据此显示「单价未配置」）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {})
    d = c.estimate_cost_detail("m1", 12000, 3000)
    assert d["status"] == c.PRICING_MISSING
    assert d["input_per_1k"] is None and d["output_per_1k"] is None
    assert d["input_cost"] is None and d["output_cost"] is None and d["total_cost"] is None
    assert d["input_tokens"] == 12000 and d["output_tokens"] == 3000
    assert d["model"] == "m1"


def test_exact_match_only_no_case_folding(monkeypatch, pricing):
    """模型名精确匹配：大小写不同 / 前后空白处理后仍不同 → pricing_missing"""
    assert c.estimate_cost("deepseek-v4.1-flash", 1000, 1000) is not None
    assert c.estimate_cost("  deepseek-v4.1-flash  ", 1000, 1000) is not None  # strip 后相等
    assert c.estimate_cost("DEEPSEEK-V4.1-FLASH", 1000, 1000) is None          # 不做大小写折叠


# ── 2. 单价护栏 ──

@pytest.mark.parametrize("bad", [None, "abc", float("nan"), -0.5, {}])
def test_invalid_price_values_degrade_to_missing(monkeypatch, bad):
    """单价缺失 / 非数值 / NaN / 负数 → 该模型视为未配置，**不抛异常**"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing": {"m1": {"input_per_1k": bad, "output_per_1k": 0.001}},
    })
    assert c.estimate_cost("m1", 1000, 1000) is None


def test_nan_guard_uses_math_isnan(monkeypatch):
    """NaN 必须被识别（`NaN < 0` 为 False，只靠比较会漏）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing": {"m1": {"input_per_1k": float("nan"), "output_per_1k": 0.001}},
    })
    assert c.estimate_cost("m1", 1000, 1000) is None


# ── 3. 正常计算 ──

def test_cost_formula_and_rounding(pricing):
    """round(input/1000×in + output/1000×out, 6)"""
    # 12000/1000*0.00027 = 0.00324 ; 3000/1000*0.0011 = 0.0033
    assert c.estimate_cost("deepseek-v4.1-flash", 12000, 3000) == pytest.approx(0.00654, rel=1e-9)


def test_detail_ok_shape(pricing):
    d = c.estimate_cost_detail("deepseek-v4.1-flash", 12000, 3000)
    assert d["status"] == "ok"
    assert d["currency"] == "USD"
    assert d["input_per_1k"] == pytest.approx(0.00027)
    assert d["input_cost"] == pytest.approx(0.00324)
    assert d["output_cost"] == pytest.approx(0.0033)
    assert d["total_cost"] == pytest.approx(0.00654)
    assert d["pricing_source"] == "settings.yaml:model.pricing"


def test_zero_tokens_is_ok_not_missing(pricing):
    """0 token 且单价已配 → total_cost = 0.0 且 status=ok（与「没配价」是两件事）"""
    d = c.estimate_cost_detail("deepseek-v4.1-flash", 0, 0)
    assert d["status"] == "ok"
    assert d["total_cost"] == 0.0
    assert c.estimate_cost("deepseek-v4.1-flash", 0, 0) == 0.0


@pytest.mark.parametrize("raw,expected", [(-5, 0), (3.9, 3), ("12", 12), (None, 0), ("abc", 0)])
def test_token_normalization(pricing, raw, expected):
    """token 归一：max(0, int(x))；负数/小数/非数值一律按 0 计，不抛"""
    d = c.estimate_cost_detail("deepseek-v4.1-flash", raw, 0)
    assert d["input_tokens"] == expected


def test_default_currency_is_cny(monkeypatch):
    """pricing_currency 缺失 → 回落 CNY（2026-10-20 按项目实际计费币种调整）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing": {"m1": {"input_per_1k": 0.001, "output_per_1k": 0.002}},
    })
    assert c.estimate_cost_detail("m1", 1000, 1000)["currency"] == "CNY"


# ── 4. Token 用量读取与报告 ──

def _usage_registry(rows: list[tuple[str, str, float]]) -> CollectorRegistry:
    reg = CollectorRegistry()
    counter = Counter("qtrader_llm_token_usage_total", "probe", ["model", "direction"],
                      registry=reg)
    for model, direction, value in rows:
        counter.labels(model=model, direction=direction).inc(value)
    return reg


def test_read_token_usage_groups_by_model(monkeypatch):
    reg = _usage_registry([
        ("m1", "input", 12000), ("m1", "output", 3000),
        ("m2", "input", 100), ("m2", "output", 50),
    ])
    monkeypatch.setattr(c, "REGISTRY", reg)
    usage = c.read_token_usage()
    assert usage["m1"] == {"input_tokens": 12000, "output_tokens": 3000}
    assert usage["m2"] == {"input_tokens": 100, "output_tokens": 50}


def test_read_token_usage_ignores_unknown_direction(monkeypatch):
    """direction 之外的标签值（异常数据）忽略，不猜语义"""
    reg = _usage_registry([("m1", "input", 10), ("m1", "weird", 999)])
    monkeypatch.setattr(c, "REGISTRY", reg)
    usage = c.read_token_usage()
    assert usage["m1"] == {"input_tokens": 10, "output_tokens": 0}


def test_build_cost_report_totals_exclude_missing_models(monkeypatch):
    """未配单价的模型：token 计入 total_tokens，**成本不计入 total_cost**，并列入 missing 名单"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing_currency": "USD",
        "pricing": {"m1": {"input_per_1k": 0.001, "output_per_1k": 0.002}},
    })
    monkeypatch.setattr(c, "REGISTRY", _usage_registry([
        ("m1", "input", 1000), ("m1", "output", 1000),
        ("m2", "input", 500), ("m2", "output", 500),
    ]))

    rep = c.build_cost_report()
    assert rep["totals"]["input_tokens"] == 1500
    assert rep["totals"]["output_tokens"] == 1500
    assert rep["totals"]["total_tokens"] == 3000
    assert rep["totals"]["total_cost"] == pytest.approx(0.003, rel=1e-9)  # 只有 m1 计入
    assert rep["totals"]["pricing_missing_models"] == ["m2"]
    assert rep["note"] is not None and "单价" in rep["note"]


def test_build_cost_report_sorts_models(monkeypatch):
    """models 按 total_tokens 降序、相同则 model 字典序升序"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {"pricing": {}})
    monkeypatch.setattr(c, "REGISTRY", _usage_registry([
        ("beta", "input", 10), ("alpha", "input", 10), ("big", "input", 999),
    ]))
    rep = c.build_cost_report()
    assert [m["model"] for m in rep["models"]] == ["big", "alpha", "beta"]


def test_build_cost_report_empty_state(monkeypatch):
    """空数据：totals 全 0、models 为 []、note='无样本'、不抛"""
    monkeypatch.setattr(c, "REGISTRY", CollectorRegistry())
    monkeypatch.setattr(c, "_load_settings_model", lambda: {"pricing": {}})
    rep = c.build_cost_report()
    assert rep["totals"]["total_tokens"] == 0
    assert rep["totals"]["total_cost"] == 0.0
    assert rep["models"] == []
    assert rep["note"] == "无样本"


def test_build_cost_report_mixed_currency_note(monkeypatch):
    """混币种：总额按同币种求和并如实标注（不做汇率换算）"""
    monkeypatch.setattr(c, "_load_settings_model", lambda: {
        "pricing_currency": "USD",
        "pricing": {
            "m_usd": {"input_per_1k": 0.001, "output_per_1k": 0.001},
            "m_cny": {"input_per_1k": 0.001, "output_per_1k": 0.001, "currency": "CNY"},
        },
    })
    monkeypatch.setattr(c, "REGISTRY", _usage_registry([
        ("m_usd", "input", 1000), ("m_cny", "input", 1000),
    ]))
    rep = c.build_cost_report()
    assert rep["note"] is not None and "混币种" in rep["note"]


def test_report_never_raises_on_broken_registry(monkeypatch):
    """REGISTRY 读取异常 → 降级空态，不冒泡"""
    class _Boom:
        def collect(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(c, "REGISTRY", _Boom())
    rep = c.build_cost_report()
    assert rep["totals"]["total_tokens"] == 0
    assert rep["models"] == []


# ── 峰谷计价（2026-10-20 DeepSeek 价格）──

_PEAK_PRICING = {
    "pricing_currency": "CNY",
    "pricing": {
        "deepseek-v4.1-flash": {
            "timezone": "Asia/Shanghai",
            "peak_days": [0, 1, 2, 3, 4],
            "peak_periods": [
                {"start": "09:00", "end": "12:00"},
                {"start": "14:00", "end": "18:00"},
            ],
            "peak": {
                "input_cache_hit_per_1m": 0.04,
                "input_cache_miss_per_1m": 2.0,
                "output_per_1m": 8.0,
            },
            "off_peak": {
                "input_cache_hit_per_1m": 0.02,
                "input_cache_miss_per_1m": 1.0,
                "output_per_1m": 4.0,
            },
        },
    },
}


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute,
                    tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


@pytest.fixture()
def peak_pricing(monkeypatch):
    monkeypatch.setattr(c, "_load_settings_model", lambda: _PEAK_PRICING)
    import client.services.trading_calendar as calendar

    monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: True)
    monkeypatch.setattr(calendar, "is_degraded", lambda d=None: False)
    return c


class TestPeakPricing:

    def test_peak_cost(self, peak_pricing):
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 1_000_000,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["period"] == "peak"
        assert d["total_cost"] == 10.0  # 2 + 8

    def test_off_peak_cost(self, peak_pricing):
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 1_000_000,
            at=_ts(2026, 10, 20, 12, 0))
        assert d["period"] == "off_peak"
        assert d["total_cost"] == 5.0  # 1 + 4

    @pytest.mark.parametrize("hour,minute,expected", [
        (8, 59, "off_peak"),
        (9, 0, "peak"),
        (11, 59, "peak"),
        (12, 0, "off_peak"),
        (13, 59, "off_peak"),
        (14, 0, "peak"),
        (17, 59, "peak"),
        (18, 0, "off_peak"),
    ])
    def test_period_boundaries(self, peak_pricing, hour, minute, expected):
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0,
            at=_ts(2026, 10, 20, hour, minute))
        assert d["period"] == expected

    def test_weekend_is_off_peak(self, peak_pricing):
        # 2026-10-24 是周六
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0,
            at=_ts(2026, 10, 24, 10, 0))
        assert d["period"] == "off_peak"

    def test_holiday_is_off_peak(self, peak_pricing, monkeypatch):
        import client.services.trading_calendar as calendar

        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: False)
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["period"] == "off_peak"

    def test_manual_holiday_list_takes_effect(self, monkeypatch):
        from copy import deepcopy

        cfg = deepcopy(_PEAK_PRICING)
        cfg["pricing"]["deepseek-v4.1-flash"]["holidays"] = ["2026-10-20"]
        monkeypatch.setattr(c, "_load_settings_model", lambda: cfg)
        import client.services.trading_calendar as calendar

        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: True)
        monkeypatch.setattr(calendar, "is_degraded", lambda d=None: False)
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["period"] == "off_peak"

    def test_calendar_degraded_is_flagged(self, peak_pricing, monkeypatch):
        import client.services.trading_calendar as calendar

        monkeypatch.setattr(calendar, "is_degraded", lambda d=None: True)
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["calendar_degraded"] is True

    def test_cache_split_cost(self, peak_pricing):
        # input 1,000,000；缓存命中 400,000
        # miss 600,000 × 2/1e6 = 1.2；hit 400,000 × 0.04/1e6 = 0.016
        d = c.estimate_cost_detail(
            "deepseek-v4.1-flash", 1_000_000, 0, cached_tokens=400_000,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["cached_tokens"] == 400_000
        assert d["cache_miss_tokens"] == 600_000
        assert d["input_cost"] == 1.216
        assert d["total_cost"] == 1.216

    def test_cache_without_hit_price_is_missing(self, monkeypatch):
        cfg = {
            "pricing_currency": "CNY",
            "pricing": {
                "m1": {
                    "kind": "peak_offpeak",
                    "peak_periods": [{"start": "09:00", "end": "12:00"}],
                    "peak": {"input_cache_miss_per_1m": 2.0, "output_per_1m": 8.0},
                    "off_peak": {"input_cache_miss_per_1m": 1.0, "output_per_1m": 4.0},
                },
            },
        }
        monkeypatch.setattr(c, "_load_settings_model", lambda: cfg)
        import client.services.trading_calendar as calendar

        monkeypatch.setattr(calendar, "is_trading_day", lambda d=None: True)
        monkeypatch.setattr(calendar, "is_degraded", lambda d=None: False)
        d = c.estimate_cost_detail(
            "m1", 1_000_000, 0, cached_tokens=400_000,
            at=_ts(2026, 10, 20, 10, 0))
        assert d["status"] == c.PRICING_MISSING
        assert d["total_cost"] is None


def test_window_report_prices_each_call_by_period(peak_pricing):
    """跨高峰/空闲的两次调用必须分别计价，不能总量乘当前价"""
    from client.infra.metrics_window import store

    store.clear()
    try:
        store.record_llm_call(call_key="peak", model="deepseek-v4.1-flash",
                              input_tokens=1_000_000, output_tokens=0,
                              at=_ts(2026, 10, 20, 10, 0))  # 高峰 2 元
        store.record_llm_call(call_key="off-peak", model="deepseek-v4.1-flash",
                              input_tokens=1_000_000, output_tokens=0,
                              at=_ts(2026, 10, 20, 12, 0))  # 空闲 1 元
        # 用 all 口径：本用例只验证「按调用时段分别计价」，
        # 固定日期 + 24h 窗口会随运行时刻漂出窗口（跨天后必然失败）
        report = c.build_cost_report_from_window("all")
        assert report["cost_semantics"] == "exact_by_call"
        assert report["models"][0]["total_cost"] == 3.0
        assert report["peak_tokens"]["input"] == 1_000_000
        assert report["off_peak_tokens"]["input"] == 1_000_000
        assert report["totals"]["total_cost"] == 3.0
    finally:
        store.clear()
