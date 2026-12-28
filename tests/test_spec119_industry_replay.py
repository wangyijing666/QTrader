"""Spec 119 强势行业复验的归档、逐股证据和重跑契约。"""
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest


RUN_ID = "c" * 32
DAY = "2026-08-19"
ARCHIVE = {"run_id": RUN_ID, "input_version": "a" * 64, "formula_version": "industry_selection_pit_v1",
           "segments": [{"signals": [DAY]}],
           "manifest": {"comparison_summary.json": hashlib.sha256(b"[]").hexdigest()}}


def test_industry_replay_reads_same_day_and_keeps_unfilled_top_five(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import industry_replay

    key = (RUN_ID, DAY)
    saved: dict[str, Any] = {
        "day": {"signal_date": DAY, "industries": [], "candidates": 41, "complete_counts": {"ten": 39, "two": 41}},
        "horizons": {
            "5": {"valid": False, "dates": ["2026-08-20", "2026-08-27"], "common_pool": 39, "labeled": 38,
                  "benchmark": .02, "portfolios": [{"key": "two", "picks": [{"code": "002155.SZ", "return": None}]}]},
        },
        "stocks": {"002155.SZ": {"code": "002155.SZ", "membership": {"name": "贵金属"},
                                "labels": {"5": {"status": "bar_missing_or_invalid"}}}},
    }
    monkeypatch.setattr(industry_replay, "_read_day", lambda run_id, signal: {key: saved}[run_id, signal])

    result = industry_replay.read_industry_day(RUN_ID, DAY, "5", "002155.SZ")

    assert not result["valid"]
    assert result["dates"] == ["2026-08-20", "2026-08-27"]
    assert result["portfolios"][0]["picks"] == [{"code": "002155.SZ", "return": None}]
    assert result["stock"]["label"]["status"] == "bar_missing_or_invalid"
    assert "stocks" not in result
    assert "labels" not in result["stock"]
    with pytest.raises(ValueError, match="1、5、10"):
        industry_replay.read_industry_day(RUN_ID, DAY, "2")
    with pytest.raises(LookupError, match="证券"):
        industry_replay.read_industry_day(RUN_ID, DAY, "5", "600519.SH")


def test_import_rejects_corrupted_frozen_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import industry_replay

    (tmp_path / "sources").write_bytes(b"damaged")
    (tmp_path / "sha256.json").write_text(json.dumps({"sources": "b" * 64}), encoding="utf-8")
    monkeypatch.setattr(industry_replay, "INPUT_FILES", ("sources",))
    monkeypatch.setattr(industry_replay, "RESULT_FILES", ())

    with pytest.raises(ValueError, match="校验失败"):
        industry_replay.import_industry_replay(tmp_path)


def test_replay_compares_output_to_frozen_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import industry_replay
    from client.services.task_registry import TaskContext

    monkeypatch.setattr(industry_replay, "_read_header", lambda run_id: ARCHIVE)
    monkeypatch.setattr(industry_replay, "_restore_inputs", lambda archive, root: None)
    monkeypatch.setattr(industry_replay, "prepare_boards", lambda root, progress: progress(1, 1))
    monkeypatch.setattr(industry_replay, "RESULT_FILES", ("comparison_summary.json",))

    def write_summary(root: Path, progress: Any) -> None:
        progress(1, 1)
        (root / "comparison_summary.json").write_bytes(b"[]")

    monkeypatch.setattr(industry_replay, "compare", write_summary)
    ctx = TaskContext({"run_id": RUN_ID})

    result = industry_replay.run_industry_replay(ctx)

    assert result["run_id"] == RUN_ID
    assert result["matched_files"] == 1
    monkeypatch.setattr(industry_replay, "compare", lambda root, progress: (root / "comparison_summary.json").write_text("{}"))
    with pytest.raises(ValueError, match="comparison_summary.json"):
        industry_replay.run_industry_replay(ctx)


def test_industry_replay_route_validates_query_and_distinguishes_missing_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask

    from client.app.market_api import market_bp
    from client.services import industry_replay

    monkeypatch.setattr(industry_replay, "_read_header", lambda run_id: None)
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    url = "/api/local/market/impact-factors/research/industry-replay"
    client = app.test_client()

    assert client.get(url).get_json()["data"]["status"] == "no_report"
    assert client.get(url, query_string={"run_id": RUN_ID}).status_code == 404
    assert client.get(url, query_string={"run_id": "not-a-report"}).status_code == 400
