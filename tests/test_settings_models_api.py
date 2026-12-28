"""模型清单 API 契约测试（spec 102）

覆盖两个只读端点：

- `GET /models`：代理上游模型列表（一键获取）；
- `GET /models/pricing`：registry 价格换算成 CNY 后的统一价条目（自动填价）。

关键语义：**取不到就返回 ok=False + reason，绝不编造价格**。
"""
from __future__ import annotations

import pytest
import yaml
from flask import Flask

import client.app.settings_api as api
import client.services.model_catalog as mc
from client.app.settings_api import settings_bp

pytestmark = pytest.mark.unit


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "model": {
            "provider": "openai",
            "base_url": "https://gw.example/v1",
            "model_name": "m1",
            "api_key": "sk-plaintext-key",
            "pricing_currency": "CNY",
            "pricing": {},
        },
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(api, "SETTINGS_PATH", path)
    return path


@pytest.fixture
def client(settings_file):
    app = Flask(__name__)
    app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
    app.config["TESTING"] = True
    return app.test_client()


def test_models_uses_saved_base_url_and_key(client, monkeypatch):
    """端点用**已保存**的 base_url 与 api_key 去问上游"""
    seen = {}

    def fake(base_url, api_key):
        seen["base_url"] = base_url
        seen["api_key"] = api_key
        return mc.ModelList(ok=True, models=["a", "b"])

    monkeypatch.setattr(mc, "list_upstream_models", fake)
    body = client.get("/api/local/settings/models").get_json()
    assert body["code"] == 200
    assert body["data"]["ok"] is True
    assert body["data"]["models"] == ["a", "b"]
    assert seen["base_url"] == "https://gw.example/v1"
    assert seen["api_key"] == "sk-plaintext-key"


def test_models_never_returns_plaintext_key(client, monkeypatch):
    """响应里绝不能出现明文 API Key"""
    monkeypatch.setattr(mc, "list_upstream_models",
                        lambda *a, **k: mc.ModelList(ok=True, models=["a"]))
    raw = client.get("/api/local/settings/models").get_data(as_text=True)
    assert "sk-plaintext-key" not in raw


def test_models_upstream_failure_is_200_with_reason(client, monkeypatch):
    """上游失败不是 HTTP 错误：200 + ok=False + reason，前端可展示"""
    monkeypatch.setattr(mc, "list_upstream_models",
                        lambda *a, **k: mc.ModelList(ok=False, reason="timeout"))
    body = client.get("/api/local/settings/models").get_json()
    assert body["code"] == 200
    assert body["data"]["ok"] is False
    assert body["data"]["reason"] == "timeout"
    assert body["data"]["models"] == []


def test_models_pricing_converts_usd_to_cny(client, monkeypatch):
    """价格端点返回换算后的 CNY 统一价条目"""
    monkeypatch.setattr(mc, "fetch_registry_prices", lambda *a, **k: mc.RegistryPrices(
        ok=True,
        models={"m1": {"input": 0.3, "output": 1.2, "cache_read": 0.006, "currency": "USD"}},
    ))
    body = client.get("/api/local/settings/models/pricing").get_json()
    assert body["code"] == 200
    data = body["data"]
    assert data["ok"] is True
    assert data["currency"] == "CNY"
    assert data["source_currency"] == "USD"
    price = data["models"]["m1"]
    assert price["input_cache_miss_per_1m"] == pytest.approx(0.3 * mc.DEFAULT_USD_CNY_RATE)
    assert price["output_per_1m"] == pytest.approx(1.2 * mc.DEFAULT_USD_CNY_RATE)


def test_models_pricing_honours_custom_rate(client, monkeypatch):
    """URL 上的 rate 参数生效"""
    monkeypatch.setattr(mc, "fetch_registry_prices", lambda *a, **k: mc.RegistryPrices(
        ok=True, models={"m1": {"input": 1.0, "output": 1.0, "currency": "USD"}},
    ))
    body = client.get("/api/local/settings/models/pricing?rate=7").get_json()
    assert body["data"]["models"]["m1"]["input_cache_miss_per_1m"] == pytest.approx(7.0)
    assert body["data"]["rate"] == 7.0


def test_models_pricing_invalid_rate_falls_back(client, monkeypatch):
    """非法 rate → 回落默认汇率，不产生 400"""
    monkeypatch.setattr(mc, "fetch_registry_prices", lambda *a, **k: mc.RegistryPrices(
        ok=True, models={"m1": {"input": 1.0, "output": 1.0, "currency": "USD"}},
    ))
    body = client.get("/api/local/settings/models/pricing?rate=-5").get_json()
    assert body["code"] == 200
    assert body["data"]["rate"] == mc.DEFAULT_USD_CNY_RATE


def test_models_pricing_failure_degrades(client, monkeypatch):
    """registry 失败 → ok=False，models 为空，不编价"""
    monkeypatch.setattr(mc, "fetch_registry_prices",
                        lambda *a, **k: mc.RegistryPrices(ok=False, reason="network"))
    body = client.get("/api/local/settings/models/pricing").get_json()
    assert body["code"] == 200
    assert body["data"]["ok"] is False
    assert body["data"]["models"] == {}
    assert body["data"]["reason"] == "network"
