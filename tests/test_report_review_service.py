"""公开复盘查询的日期与只读入口契约。"""
from typing import Any

import pytest
from flask import Flask

from client.services import report_review


def test_archive_get_uses_exact_date_and_only_public_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.app import review_api

    asked: list[dict[str, Any]] = []

    def read(**kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs)
        return {"trade_date": kwargs["trade_date"], "status": "legacy",
                "report": {"trade_date": kwargs["trade_date"], "sections": {"market": {"data": {}}}}}

    monkeypatch.setattr(report_review, "read_post_market_review", read)
    monkeypatch.setattr(report_review, "generate_review_report", lambda *_: pytest.fail("查询不可生成"))
    app = Flask(__name__)
    app.register_blueprint(review_api.review_bp, url_prefix="/api/local/review")

    response = app.test_client().get("/api/local/review/report?date=2026-11-24")

    assert response.get_json()["data"]["status"] == "legacy"
    assert asked == [{"trade_date": "2026-11-24", "full": True}]
    assert "layers" not in response.get_json()["data"]["report"]


def test_review_generation_api_exposes_waiting_without_private_layers(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.app import review_api

    monkeypatch.setattr(report_review, "generate_review_report", lambda day: {
        "trade_date": str(day), "status": "waiting", "saved": False,
        "report": {"trade_date": str(day), "sections": {"rotation": {"status": "partial"}}},
    })
    app = Flask(__name__)
    app.register_blueprint(review_api.review_bp, url_prefix="/api/local/review")

    response = app.test_client().post("/api/local/review/report/run?date=2026-12-02")

    assert response.status_code == 200
    result = response.get_json()["data"]
    assert result["status"] == "waiting" and not result["saved"]
    assert set(result["report"]["sections"]) == {"rotation"}
