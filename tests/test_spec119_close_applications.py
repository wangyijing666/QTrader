"""收盘因子的账户市值分母、行业成分分母与同日版本契约。"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import close_applications as apps
from client.services.report_analysis import Position, PositionSnapshot
from client.services.report_dates import BEIJING


def portfolio(*rows: tuple[str, int, str | None], day: str = "2026-12-04") -> PositionSnapshot:
    return PositionSnapshot(datetime.fromisoformat(day + "T15:50:00").replace(tzinfo=BEIJING), "QMT",
                            tuple(Position(c, n, Decimal(v) if v is not None else None) for c, n, v in rows))


def evidence(vol: float | None, amount: float | None) -> dict[str, Any]:
    ranks = {k: v for k, v in zip(apps.RISK_KEYS, (vol, amount)) if v is not None}
    return {"industry": "银行", "name": "股票", "values": {k: 0.1 for k in ranks}, "percentiles": ranks,
            "counts": {k: 6 for k in ranks}, "bar_count": 120, "bar_issue": None, "qfq_known": True}


def test_risk_uses_full_a_share_value_independent_coverage_and_exact_cutoff() -> None:
    positions = portfolio(("600001.SH", 1, "200"), ("600001.SH", 2, "100"), ("000001.SZ", 2, "100"),
                          ("000002.SZ", 1, "100"), ("510300.SH", 1, "2000"), ("600002.SH", 0, "0"))
    stocks = {"600001.SH": evidence(20, 0), "000001.SZ": evidence(0, 50), "000002.SZ": evidence(None, 21)}

    result = apps.holding_exposure(positions, stocks)

    assert result["total_value"] == 500 and result["held_count"] == 3 and result["excluded_count"] == 1
    high, low = result["risks"]
    assert (high["covered_value"], high["exposed_value"], high["exposure_pct"]) == (400, 400, 80)
    assert (low["covered_value"], low["exposed_value"], low["exposure_pct"]) == (500, 300, 60)
    assert [r["code"] for r in high["contributors"]] == ["600001.SH", "000001.SZ"]
    assert [r["weight_pct"] for r in high["contributors"]] == [60, 20]
    assert high["gaps"][0]["code"] == "000002.SZ" and not low["gaps"]
    assert high["contributors"][0]["peer_count"] == 6


def test_valid_zero_no_coverage_and_empty_have_distinct_results() -> None:
    confirmed, unknown = apps.holding_exposure(portfolio(("600001.SH", 1, "100")), {
        "600001.SH": evidence(20.01, None)})["risks"]
    assert confirmed["exposure_pct"] == 0 and unknown["exposure_pct"] is None
    assert apps.holding_exposure(portfolio(), {})["position_status"] == "empty"
    assert apps.holding_exposure(portfolio(("510300.SH", 2, "300")), {})["position_status"] == "no_a_share"
    unknown_value = apps.holding_exposure(portfolio(("600001.SH", 2, None)), {})
    assert unknown_value["position_status"] == "market_value_unverified" and unknown_value["total_value"] is None
    assert apps.holding_exposure(portfolio(("OTHER", 1, "12")), {})["position_status"] == "security_type_unverified"


def test_board_median_positive_share_and_independent_missing_members() -> None:
    codes = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    entries = [{"code": c, "return_pct": v, "reason_code": None if v is not None else "missing_dates"}
               for c, v in zip(codes, (-4, 0, None, 8))]
    factors = {codes[i]: ("银行", "银行", value, None) for i, value in ((0, 0), (1, .2), (2, -.1))}

    report = apps.confirm_board("银行", codes, entries, factors)

    assert (report["mapped_count"], report["return_count"], report["momentum_count"], report["joint_count"]) == (4, 3, 3, 2)
    assert report["median_return_pct"] == 0 and report["positive_count"] == 1
    assert report["positive_pct"] == pytest.approx(100 / 3)
    assert report["members"][2]["return_reason"] and report["members"][3]["momentum_reason"]
    even = apps.confirm_board("银行", codes[:2], entries[:2], {})
    assert even["median_return_pct"] == -2 and even["positive_pct"] is None
    assert apps.confirm_board("银行", codes[:1], [], {codes[0]: ("名称", "另一个行业", .2, None)})["joint_count"] == 0


def test_historical_holdings_never_read_the_current_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apps, "_snapshot", lambda d, v: (d, None))
    monkeypatch.setattr(apps, "load_position_snapshot", lambda d: portfolio(("600001.SH", 1, "960"), day=str(d)))
    result = apps.read_holding_risk("2026-11-20")
    assert result["scope"] == "archive" and result["total_value"] == 960 and result["read_at"].startswith("2026-11-20")
    assert all(r["exposure_pct"] is None for r in result["risks"])
    monkeypatch.setattr(apps, "load_position_snapshot", lambda d: None)
    assert apps.read_holding_risk("2026-12-04")["status"] == "missing"


def test_current_account_freezes_factor_cutoff_at_read_time_and_reports_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask
    from client.app.account_api import account_bp

    account = portfolio()
    terminal = SimpleNamespace(read_position_snapshot=lambda: account)
    monkeypatch.setattr(apps.DataSourceManager, "get_active", lambda self: terminal)

    def close_at(day: str, version: str, *, as_of: datetime) -> tuple[str, None]:
        assert not day and not version and as_of == account.read_at
        return "2026-12-04", None

    monkeypatch.setattr(apps, "_snapshot", close_at)
    server = Flask(__name__)
    server.register_blueprint(account_bp, url_prefix="/api/local/account")
    http = server.test_client()
    path = "/api/local/account/risk/close-factors"
    assert http.get(path).get_json()["data"]["position_status"] == "empty"
    assert http.get(path, query_string={"version": "a" * 64}).status_code == 400

    def disconnected() -> PositionSnapshot:
        raise ConnectionError("QMT 持仓通道不可用")

    terminal.read_position_snapshot = disconnected
    response = http.get(path)
    assert response.status_code == 503 and "通道不可用" in response.get_json()["msg"]


def test_industry_read_requires_matching_archive_and_supported_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask
    from client.app.market_api import market_bp

    server = Flask(__name__)
    server.register_blueprint(market_bp, url_prefix="/api/local/market")
    http = server.test_client()
    path = "/api/local/market/impact-factors/close/industry"
    params = {"date": "2026-12-04", "industry_version": "117.3-r176", "window": 5}
    assert http.get(path, query_string={**params, "window": 2}).status_code == 400
    assert http.get(path, query_string={**params, "industry_version": "fund-r7"}).status_code == 400
    monkeypatch.setattr(apps, "_snapshot", lambda d, v, **kw: (d, None))
    gap = http.get(path, query_string=params).get_json()["data"]
    assert gap["status"] == "missing" and gap["trade_date"] == params["date"]
