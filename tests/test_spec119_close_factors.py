"""收盘诊断与自选变化共享的输入版本、截面及相邻交易日契约。"""
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import pytest

from client.services import close_factors as close
from client.services import close_factor_archive as archive


def test_short_window_and_missing_industry_preserve_individual_values() -> None:
    days = tuple(str(date(2026, 3, 1) + timedelta(days=i)) for i in range(64))
    bars = {day: [10 + i, 11 + i, 9 + i, 10 + i, 300, 10000] for i, day in enumerate(days)}
    source = {"bars": bars, "actions": [], "kind": "a_share"}
    frozen = archive.stock_input("600001.SH", days, source, None)
    rows = archive.calculate_section({"600001.SH": frozen})
    row = rows["600001.SH"]

    assert row["values"]["momentum_63d"] == pytest.approx(7.3 - 1)
    assert row["values"]["average_amount_20d"] == 10000
    assert "momentum_126d" not in row["values"] and not row["percentiles"]
    later = {**source, "bars": {**bars, "2027-01-01": [1000] * 6}}
    assert archive.stock_input("600001.SH", days, later, None) == frozen
    short = {**source, "bars": {k: v for k, v in bars.items() if k != days[-24]}}
    row = archive.calculate_section({"600001.SH": archive.stock_input("600001.SH", days, short, "银行")})["600001.SH"]
    assert row["bar_count"] == 23 and "momentum_63d" not in row["values"]
    assert row["values"]["average_amount_20d"] == 10000


def test_percentiles_share_ties_and_exclude_other_industries_and_missing_values() -> None:
    rows: dict[str, Any] = {
        code: {"industry": group, "values": {} if value is None else {"reversal_5d": value},
               "percentiles": {}, "counts": {}}
        for code, group, value in (("a", "甲", 1), ("b", "甲", 1), ("c", "甲", 4),
                                   ("d", "甲", None), ("e", "乙", 3), ("f", None, 5))
    }

    archive.rank_industries(rows)

    assert [rows[key]["percentiles"].get("reversal_5d") for key in "abcdef"] == [25, 25, 100, None, None, None]
    assert rows["d"]["counts"]["reversal_5d"] == 3 and rows["a"]["industry_size"] == 4
    assert rows["e"]["counts"]["reversal_5d"] == 1


def test_watch_changes_sort_by_size_and_compare_only_the_same_industry() -> None:
    def sample(industry: str, percentile: float) -> dict[str, Any]:
        return {"industry": industry, "values": {"momentum_63d": percentile / 100},
                "percentiles": {"momentum_63d": percentile}, "counts": {"momentum_63d": 10}}

    now = {"a": sample("甲", 40), "b": sample("乙", 70), "c": sample("丁", 10), "d": sample("丁", 50)}
    prior = {"a": sample("甲", 60), "b": sample("乙", 31), "c": sample("丙", 90), "d": sample("丁", 50)}
    earlier = {"a": sample("甲", 85), "b": sample("乙", 19)}
    result = close.watch_changes(list("abcde"), now, prior, earlier)

    assert [row["code"] for row in result["rows"]] == ["b", "a"]
    assert result["rows"][1]["delta"] == -20 and result["rows"][1]["momentum_declining"]
    assert result["rows"][0]["previous_raw"] == .31 and result["rows"][0]["raw"] == .7
    assert result["compared_count"] == 3 and {row["code"] for row in result["gaps"]} == {"c", "e"}
    assert not close.watch_changes(["a"], now, prior, {})["rows"][0]["momentum_declining"]


def test_unverified_adjustment_only_blocks_price_factors_and_future_action_is_excluded() -> None:
    days = tuple(str(date(2025, 6, 1) + timedelta(days=i)) for i in range(21))
    source = {"bars": {d: [20, 21, 19, 20, 100, 8000] for d in days}, "actions": None}

    frozen = archive.stock_input("000001.SZ", days, source, "银行")
    row = archive.calculate_section({"000001.SZ": frozen})["000001.SZ"]

    assert row["values"]["average_amount_20d"] == 8000 and "momentum_20d" not in row["values"]
    future = {"year": 2026, "month": 1, "day": 2, "category": 1, "fenhong": 10}
    assert archive.stock_input("000001.SZ", days, {**source, "actions": [future]}, "银行")["actions"] == []
    assert archive.stock_input("000001.SZ", days, {"bars": {}, "actions": []}, "银行") == (
        archive.stock_input("000001.SZ", days, {"bars": {}, "actions": None}, "银行"))


@pytest.mark.integration
def test_shared_archive_deduplicates_versions_and_rolls_back_aborted_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.db_pool import execute_query, get_conn, transaction
    from client.services.impact_storage import unpack

    days = tuple(date(2025, 4, 1) + timedelta(days=i) for i in range(21))
    code, version_tag = "600519.SH", uuid4().hex
    prices = {str(d): [12, 13, 11, 12, 200, 1000] for d in days}
    sources = {code: {"bars": prices, "actions": []}}
    args = (days[-1], days, sources, version_tag, {code: "白酒"}, {code: "贵州茅台"})
    versions = []
    try:
        first = archive.publish_day(*args)
        versions.append(first["input_version"])
        with monkeypatch.context() as scoped:
            scoped.setattr(archive, "calculate_section", lambda inputs: pytest.fail("已有版本重复计算"))
            assert archive.publish_day(*args)["reused"]
        before = archive.find_snapshot(days[-1], versions[0])
        assert before and before["stock_count"] == 1
        prices[str(days[-1])][-1] = 5000
        def interrupt(inputs: dict[str, Any]) -> dict[str, Any]:
            raise ValueError("中止计算")

        with monkeypatch.context() as scoped:
            scoped.setattr(archive, "calculate_section", interrupt)
            with pytest.raises(ValueError, match="中止计算"):
                archive.publish_day(*args)
        assert len(execute_query("SELECT input_version FROM impact_factor_close WHERE trade_date=%s AND "
                                 "JSON_UNQUOTE(JSON_EXTRACT(meta_json,'$.industry_version'))=%s", (days[-1], version_tag))) == 1
        second = archive.publish_day(*args)
        versions.append(second["input_version"])

        assert versions[0] != versions[1] and archive.find_snapshot(days[-1], versions[0]) == before
        current = close._stocks(versions[1], [code])[code]
        assert current["values"]["average_amount_20d"] == 1200
        stored = execute_query("SELECT frozen_input FROM impact_factor_close_stock WHERE input_version=%s AND stock_code=%s",
                               (versions[1], code))[0]
        assert archive.calculate_section({code: unpack(stored["frozen_input"])})[code] == current
    finally:
        with transaction(get_conn()) as cur:
            for version in versions:
                cur.execute("DELETE FROM impact_factor_close_stock WHERE input_version=%s", (version,))
                cur.execute("DELETE FROM impact_factor_close WHERE input_version=%s", (version,))


def test_read_requires_exact_version_and_closed_trade_date(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask
    from client.app.market_api import market_bp

    monkeypatch.setattr(close, "find_snapshot", lambda day, version: None)
    app = Flask(__name__)
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    client = app.test_client()
    path = "/api/local/market/impact-factors/close/stock"

    assert client.get(path, query_string={"code": "600519.SH", "version": "not-a-hash"}).status_code == 400
    assert client.get(path, query_string={"code": "600519.SH", "date": "2099-01-01"}).status_code == 400
    assert client.get(path, query_string={"code": "600519.SH", "version": "c" * 64, "date": "2026-12-04"}).status_code == 404
    missing = client.get(path, query_string={"code": "600519.SH", "date": "2026-12-04"}).get_json()["data"]
    assert missing["status"] == "pending" and missing["trade_date"] == "2026-12-04"
