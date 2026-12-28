"""模型与成本设置 API 契约测试

覆盖：GET 脱敏、PUT 更新模型/价格、非法值 400 且文件不变、API Key 保留语义、
价格保存后 `llm_cost` 立即读到新值。
"""
from __future__ import annotations

import json

import pytest
import yaml
from flask import Flask

import client.app.settings_api as api
import client.services.llm_cost as cost
from client.app.settings_api import settings_bp

pytestmark = pytest.mark.unit


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "model": {
            "provider": "openai",
            "base_url": "https://old.example/v1",
            "model_name": "m1",
            "api_key": "secret-key-123",
            "pricing_currency": "CNY",
            "pricing": {
                "m1": {
                    "input_cache_hit_per_1m": 0.04,
                    "input_cache_miss_per_1m": 2.0,
                    "output_per_1m": 8.0,
                },
            },
        },
        "other": {"keep": True},
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(api, "SETTINGS_PATH", path)
    monkeypatch.setattr(cost, "SETTINGS_PATH", path)
    return path


@pytest.fixture
def client(settings_file):
    app = Flask(__name__)
    app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
    app.config["TESTING"] = True
    return app.test_client()


class TestGet:

    def test_returns_model_and_pricing_without_plaintext_key(self, client):
        body = client.get("/api/local/settings/model-pricing").get_json()
        assert body["code"] == 200
        data = body["data"]
        assert data["model"]["model_name"] == "m1"
        assert data["model"]["api_key_set"] is True
        assert data["model"]["api_key"] != "secret-key-123"
        assert "secret-key-123" not in json.dumps(data)
        assert data["pricing_currency"] == "CNY"
        assert data["pricing"]["m1"]["output_per_1m"] == 8.0


class TestPutModel:

    def test_update_model_marks_restart_required(self, client, settings_file):
        body = client.put("/api/local/settings/model-pricing", json={
            "model": {"model_name": "m2", "base_url": "https://new.example/v1"},
        }).get_json()
        assert body["code"] == 200
        assert body["data"]["restart_required"] is True
        saved = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
        assert saved["model"]["model_name"] == "m2"
        assert saved["model"]["base_url"] == "https://new.example/v1"
        assert saved["other"]["keep"] is True

    def test_empty_or_masked_api_key_keeps_original(self, client, settings_file):
        masked = client.get(
            "/api/local/settings/model-pricing").get_json()["data"]["model"]["api_key"]
        for value in ("", masked):
            client.put("/api/local/settings/model-pricing", json={
                "model": {"api_key": value},
            })
            saved = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
            assert saved["model"]["api_key"] == "secret-key-123"

    def test_new_api_key_replaces(self, client, settings_file):
        client.put("/api/local/settings/model-pricing", json={
            "model": {"api_key": "new-key-456"},
        })
        saved = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
        assert saved["model"]["api_key"] == "new-key-456"


class TestPutPricing:

    def test_peak_offpeak_saved_and_loaded_by_cost_module(self, client, settings_file):
        body = client.put("/api/local/settings/model-pricing", json={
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
        }).get_json()
        assert body["code"] == 200
        assert body["data"]["restart_required"] is False

        saved = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
        assert saved["model"]["pricing"]["deepseek-v4.1-flash"]["off_peak"]["output_per_1m"] == 4.0

        table = cost.load_pricing()
        entry = table["pricing"]["deepseek-v4.1-flash"]
        assert entry["kind"] == "peak_offpeak"
        assert entry["peak_periods"][0]["start"].strftime("%H:%M") == "09:00"
        assert entry["peak"]["output"] == 8.0
        assert entry["off_peak"]["output"] == 4.0

    def test_uniform_pricing_saved(self, client, settings_file):
        client.put("/api/local/settings/model-pricing", json={
            "pricing": {
                "other-model": {
                    "input_cache_hit_per_1m": 0.01,
                    "input_cache_miss_per_1m": 0.5,
                    "output_per_1m": 1.5,
                },
            },
        })
        saved = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
        assert saved["model"]["pricing"]["other-model"]["output_per_1m"] == 1.5
        entry = cost.load_pricing()["pricing"]["other-model"]
        assert entry["kind"] == "uniform"
        assert entry["uniform"]["output"] == 1.5


class TestValidation:

    @pytest.mark.parametrize("body", [
        {"pricing": {"m1": {"output_per_1m": -1}}},
        {"pricing": {"m1": {"output_per_1m": "abc"}}},
        {"pricing": {"m1": {"input_cache_miss_per_1m": True}}},
        {"pricing": {"": {"output_per_1m": 1}}},
        {"pricing": {"m1": {"peak_periods": [{"start": "25:00", "end": "12:00"}]}}},
        {"pricing": {"m1": {"peak_periods": [{"start": "09:00", "end": "09:00"}]}}},
        {"pricing": {"m1": {"peak_days": [7]}}},
        {"pricing": {"m1": {"peak_days": "weekday"}}},
        {"pricing_currency": "USD"},
        {"model": {"model_name": ""}},
        {"model": {"base_url": "ftp://example.com"}},
    ])
    def test_invalid_input_returns_400_and_keeps_file(self, client, settings_file, body):
        before = settings_file.read_text(encoding="utf-8")
        response = client.put("/api/local/settings/model-pricing", json=body)
        assert response.status_code == 400
        assert response.get_json()["code"] == 400
        assert settings_file.read_text(encoding="utf-8") == before
