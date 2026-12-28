"""模型清单与价格自动获取契约测试（spec 102）

三个数据源，职责不同：

- 上游 `/models`：**只给模型 id**，用于「一键获取模型列表」；
- models.dev：给 id + 价格，但价格是**美元**，用于「自动填价」；
- 汇率：USD→CNY 固定基准 + 可配置覆盖。

核心不变量：

1. 拿不到就返回空，**绝不编造价格**（沿用 spec 92「未知模型不编价」的立场）；
2. 汇率为正数才参与换算，非法汇率回落默认值；
3. 任何网络异常/超时都不得抛出，降级为空结果并带 `reason`。
"""
from __future__ import annotations

import pytest

from client.services import model_catalog as mc


# ── 1. 上游模型列表 ──

def test_list_upstream_models_parses_ids(monkeypatch):
    """上游 /models 只取 id，其余字段丢弃"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {
        "object": "list",
        "data": [
            {"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "opencode"},
            {"id": "kimi-k3", "object": "model", "owned_by": "opencode"},
        ],
    })
    result = mc.list_upstream_models("https://gw.example/v1", "key")
    assert result.ok is True
    assert result.models == ["deepseek-v4.1-flash", "kimi-k3"]


def test_list_upstream_models_sorts_and_dedupes(monkeypatch):
    """顺序稳定、去重，便于前端渲染与断言"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {
        "data": [{"id": "b"}, {"id": "a"}, {"id": "b"}],
    })
    result = mc.list_upstream_models("https://gw.example/v1", "key")
    assert result.models == ["a", "b"]


def test_list_upstream_models_skips_entries_without_id(monkeypatch):
    """坏条目跳过，不让一条脏数据毁掉整个列表"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {
        "data": [{"id": "good"}, {"object": "model"}, {"id": ""}, "not-a-dict"],
    })
    result = mc.list_upstream_models("https://gw.example/v1", "key")
    assert result.models == ["good"]


def test_list_upstream_models_network_error_degrades(monkeypatch):
    """网络异常 → ok=False + reason，不抛"""
    def boom(*a, **k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(mc, "_http_get_json", boom)
    result = mc.list_upstream_models("https://gw.example/v1", "key")
    assert result.ok is False
    assert result.models == []
    assert "connection refused" in result.reason


def test_list_upstream_models_missing_base_url():
    """base_url 为空 → 明确报错，不发请求"""
    result = mc.list_upstream_models("", "key")
    assert result.ok is False
    assert result.models == []
    assert "base_url" in result.reason


def test_list_upstream_models_unexpected_payload(monkeypatch):
    """上游返回非对象 / 无 data → 空列表而非崩溃"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: ["unexpected"])
    result = mc.list_upstream_models("https://gw.example/v1", "key")
    assert result.ok is False
    assert result.models == []


# ── 2. models.dev 价格 ──

def _registry_fixture():
    return {
        "opencode": {
            "id": "opencode",
            "models": {
                "deepseek-v4.1-flash": {
                    "id": "deepseek-v4.1-flash",
                    "cost": {"input": 0.3, "output": 1.2, "cache_read": 0.006},
                },
                "minimax-m3.1-flash-free": {
                    "id": "minimax-m3.1-flash-free",
                    "cost": {"input": 0, "output": 0, "cache_read": 0},
                },
            },
        },
        "other-provider": {
            "id": "other-provider",
            "models": {"deepseek-v4.1-flash": {"cost": {"input": 99, "output": 99}}},
        },
    }


def test_fetch_registry_prices_reads_opencode_provider(monkeypatch):
    """只认 opencode 这个 provider，不被其它 provider 的同名模型干扰"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: _registry_fixture())
    prices = mc.fetch_registry_prices()
    assert prices.ok is True
    assert prices.models["deepseek-v4.1-flash"] == {
        "input": 0.3, "output": 1.2, "cache_read": 0.006, "currency": "USD",
    }


def test_fetch_registry_prices_includes_zero_price_model(monkeypatch):
    """全 0 是有效价格（免费模型），不能当成缺失丢掉"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: _registry_fixture())
    prices = mc.fetch_registry_prices()
    assert "minimax-m3.1-flash-free" in prices.models
    assert prices.models["minimax-m3.1-flash-free"]["input"] == 0.0


def test_fetch_registry_prices_skips_model_without_cost(monkeypatch):
    """没有 cost 字段 → 不收录（宁缺毋滥，绝不编价）"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {
        "opencode": {"models": {"no-cost": {"id": "no-cost"}}},
    })
    prices = mc.fetch_registry_prices()
    assert prices.models == {}


def test_fetch_registry_prices_bad_values_skipped(monkeypatch):
    """负数 / 非数值 / 布尔 → 该条不收录"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {
        "opencode": {"models": {
            "neg": {"cost": {"input": -1, "output": 1}},
            "str": {"cost": {"input": "abc", "output": 1}},
            "bool": {"cost": {"input": True, "output": 1}},
            "ok": {"cost": {"input": 1, "output": 2}},
        }},
    })
    prices = mc.fetch_registry_prices()
    assert set(prices.models) == {"ok"}


def test_fetch_registry_prices_network_error_degrades(monkeypatch):
    def boom(*a, **k):
        raise TimeoutError("read timeout")

    monkeypatch.setattr(mc, "_http_get_json", boom)
    prices = mc.fetch_registry_prices()
    assert prices.ok is False
    assert prices.models == {}
    assert "read timeout" in prices.reason


def test_fetch_registry_prices_missing_provider(monkeypatch):
    """registry 里没有该 provider → 空结果 + 原因"""
    monkeypatch.setattr(mc, "_http_get_json", lambda *a, **k: {"other": {"models": {}}})
    prices = mc.fetch_registry_prices(provider="opencode")
    assert prices.ok is False
    assert prices.models == {}
    assert "opencode" in prices.reason


# ── 3. 汇率换算 ──

def test_usd_to_cny_uses_default_rate():
    """默认汇率换算：0.3 USD → 2.16 CNY（按 7.2）"""
    assert mc.usd_to_cny(0.3, rate=7.2) == pytest.approx(2.16)


def test_usd_to_cny_zero_stays_zero():
    """免费模型换算后仍是 0"""
    assert mc.usd_to_cny(0.0, rate=7.2) == 0.0


@pytest.mark.parametrize("bad", [0, -1, None, "abc", True, float("nan")])
def test_usd_to_cny_invalid_rate_falls_back_to_default(bad):
    """非法汇率回落默认值，绝不产生负数或 NaN 价格"""
    result = mc.usd_to_cny(1.0, rate=bad)
    assert result == pytest.approx(mc.DEFAULT_USD_CNY_RATE)


def test_usd_to_cny_invalid_amount_returns_none():
    """非法金额 → None（调用方据此跳过该字段，而不是写 0）"""
    assert mc.usd_to_cny(None) is None
    assert mc.usd_to_cny("abc") is None
    assert mc.usd_to_cny(-1) is None


# ── 4. registry 价格 → 项目 pricing 条目 ──

def test_build_pricing_entry_uniform_from_usd():
    """美元三项 → CNY 统一价条目（缓存命中用 cache_read）"""
    entry = mc.build_pricing_entry(
        {"input": 0.3, "output": 1.2, "cache_read": 0.006}, rate=7.2)
    assert entry["input_cache_miss_per_1m"] == pytest.approx(2.16)
    assert entry["output_per_1m"] == pytest.approx(8.64)
    assert entry["input_cache_hit_per_1m"] == pytest.approx(0.0432)


def test_build_pricing_entry_missing_cache_read_is_none():
    """缺 cache_read → 该字段不写，交给前端留空（不编 0）"""
    entry = mc.build_pricing_entry({"input": 1.0, "output": 2.0}, rate=7.2)
    assert "input_cache_hit_per_1m" not in entry
    assert entry["input_cache_miss_per_1m"] == pytest.approx(7.2)


def test_build_pricing_entry_free_model_is_zero():
    """免费模型三项都是 0，且确实写入（不是被当成缺失）"""
    entry = mc.build_pricing_entry(
        {"input": 0, "output": 0, "cache_read": 0}, rate=7.2)
    assert entry == {
        "input_cache_hit_per_1m": 0.0,
        "input_cache_miss_per_1m": 0.0,
        "output_per_1m": 0.0,
    }
