"""持仓展示交易日与跨零点账户请求回归。"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


@pytest.mark.parametrize(("stamp", "expected"), [
    ("2026-11-17T23:59:59+08:00", "2026-11-17"),
    ("2026-11-18T00:00:00+08:00", "2026-11-17"),
    ("2026-11-18T09:29:59+08:00", "2026-11-17"),
    ("2026-11-18T09:30:00+08:00", "2026-11-18"),
    ("2026-11-18T01:29:59+00:00", "2026-11-17"),
    ("2026-11-18T01:30:00+00:00", "2026-11-18"),
    ("2026-11-21T12:00:00+08:00", "2026-11-20"),
    ("2026-11-23T09:29:59+08:00", "2026-11-20"),
    ("2026-11-23T09:30:00+08:00", "2026-11-23"),
    ("2026-10-05T12:00:00+08:00", "2026-09-30"),
    ("2026-10-09T09:29:59+08:00", "2026-09-30"),
    ("2026-10-09T09:30:00+08:00", "2026-10-09"),
])
def test_account_date_follows_verified_opening(stamp: str, expected: str) -> None:
    """午夜、周末与长假期间保留上个交易日，在下次开盘时切换。"""
    from client.services.report_dates import resolve_account_trade_date

    days = ("2026-09-29", "2026-09-30", "2026-10-09",
            "2026-11-16", "2026-11-17", "2026-11-18",
            "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24")
    calendar = VerifiedTradingDays(VERIFIED_SOURCE, tuple(map(date.fromisoformat, days)))

    result = resolve_account_trade_date(datetime.fromisoformat(stamp), calendar)

    assert result.isoformat() == expected


@pytest.mark.parametrize("calendar", [
    VerifiedTradingDays("mysql", (date(2026, 11, 17), date(2026, 11, 18))),
    VerifiedTradingDays(VERIFIED_SOURCE, ()),
    VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 11, 18),)),
    VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 11, 16), date(2026, 11, 17))),
])
def test_account_date_rejects_unverified_or_missing_coverage(calendar: VerifiedTradingDays) -> None:
    """未知日历和未覆盖日期不能按工作日推断。"""
    from client.services.report_dates import resolve_account_trade_date

    with pytest.raises(ValueError, match="交易日历"):
        resolve_account_trade_date(datetime(2026, 11, 18, 0, 1, tzinfo=BEIJING), calendar)


def test_account_date_requires_timezone() -> None:
    """传入不带时区的时间需要明确报错。"""
    from client.services.report_dates import resolve_account_trade_date

    with pytest.raises(ValueError, match="时区"):
        resolve_account_trade_date(datetime(2026, 11, 18, 0, 1))


@pytest.mark.parametrize("stamp", [
    "2026-11-17T23:59:59+08:00",
    "2026-11-18T00:06:48+08:00",
    "2026-11-18T09:29:59+08:00",
])
def test_previous_session_pnl_survives_midnight_and_qmt_cleanup(
    monkeypatch: pytest.MonkeyPatch, stamp: str,
) -> None:
    """使用上一交易日真实形状的行情和留存成交，零股与成交清理后仍有净盈亏。"""
    from client.services import broker_settlement
    from tests.test_qmt_shared_source import freeze_account_time, make_source

    now = datetime.fromisoformat(stamp)
    freeze_account_time(monkeypatch, now)
    trades = [
        broker_settlement.SettlementTrade(
            day, "603533.SH", "掌阅科技", side, 400,
            Decimal(gross), Decimal(fees), None, None, None, None,
        )
        for day, side, gross, fees in (
            ("2026-11-16", "买入", "11600", "5.12"), ("2026-11-17", "卖出", "10480", "10.34"),
        )
    ]
    monkeypatch.setattr(broker_settlement, "load_trades", lambda *_: {"603533.SH": trades})
    quote_time = int(datetime(2026, 11, 17, 15, tzinfo=BEIJING).timestamp() * 1000)
    source = make_source(
        account={"account": {"total_asset": 74563.33, "market_value": 27700.40}},
        positions={"positions": [
            {"code": "603178.SH", "name": "圣龙股份", "volume": 700, "market_value": 10178},
            {"code": "510910.SH", "name": "上证指数ETF南方", "volume": 19600, "market_value": 17522.40},
        ]},
        queries={"get_full_tick": {
            "603533.SH": {"lastPrice": 26.10, "lastClose": 28.20, "time": quote_time},
            "603178.SH": {"lastPrice": 14.54, "lastClose": 15.10, "time": quote_time},
            "510910.SH": {"lastPrice": .894, "lastClose": .898, "time": quote_time},
        }},
    )

    summary = source.get_portfolio_summary(include_settlement=True)

    assert summary["trade_date"] == "2026-11-17"
    assert summary["read_at"] == now.isoformat(timespec="seconds")
    assert summary["holding_count"] == 2 and len(summary["holding_rows"]) == 3
    closed = next(row for row in summary["holding_rows"] if row["is_closed"])
    assert (closed["today_net_profit"], closed["today_net_profit_ratio"]) == (-810.34, -7.184)
    assert (closed["cumulative_net_profit"], closed["cumulative_net_profit_ratio"]) == (-1135.46, -9.784)
    assert summary["today_net_profit"] == -1280.74


def test_trade_activity_accepts_cross_midnight_read_and_rejects_opening_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨零点的读取属于上一交易日，跨开盘边界的响应需要重新查询。"""
    from tests.test_qmt_shared_source import freeze_account_time, make_source

    now = datetime(2026, 11, 18, 0, 6, tzinfo=BEIJING)
    freeze_account_time(monkeypatch, now)
    source = make_source()
    read = source.get_trade_activity("deal")
    assert read["trade_date"] == "2026-11-17"
    assert read["read_at"].startswith("2026-11-18T00:06:")

    freeze_account_time(monkeypatch, datetime(2026, 11, 18, 9, 29, 59, tzinfo=BEIJING))
    monkeypatch.setattr(source._client, "trade_activity", lambda kind, day: {
        "trade_date": day, "rows": [], "ts": datetime(2026, 11, 18, 9, 30, tzinfo=BEIJING).timestamp(),
    })
    with pytest.raises(ConnectionError, match="日期已切换"):
        source.get_trade_activity("deal")


def test_new_open_session_rejects_previous_day_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    """新交易日开盘后，昨日行情不能参与新一日盈亏。"""
    from tests.test_qmt_shared_source import freeze_account_time, make_source

    freeze_account_time(monkeypatch, datetime(2026, 11, 18, 9, 30, tzinfo=BEIJING))
    source = make_source(
        account={"account": {"total_asset": 10000}},
        positions={"positions": [{"code": "600000.SH", "name": "浦发银行", "volume": 100, "market_value": 1050}]},
        queries={"get_full_tick": {"600000.SH": {
            "lastPrice": 10.5, "lastClose": 10,
            "time": int(datetime(2026, 11, 17, 15, tzinfo=BEIJING).timestamp() * 1000),
        }}},
    )

    summary = source.get_portfolio_summary()

    assert summary["trade_date"] == "2026-11-18"
    assert summary["today_profit"] is None
    assert summary["holding_rows"][0]["today_profit"] is None


def test_portfolio_cache_survives_midnight_and_expires_at_opening(monkeypatch: pytest.MonkeyPatch) -> None:
    """交易日没变时复用摘要，开盘切换后即使 TTL 未到也重新读取。"""
    from flask import Flask
    from types import SimpleNamespace
    from unittest.mock import Mock
    from client.app.account_api import account_bp, invalidate_cache
    from tests.test_qmt_shared_source import freeze_account_time

    source = SimpleNamespace(get_portfolio_summary=Mock(side_effect=[
        {"trade_date": "2026-11-17", "today_net_profit": -1280.74},
        {"trade_date": "2026-11-18", "today_net_profit": 0},
    ]))
    monkeypatch.setattr("client.services.data_source.DataSourceManager",
                        lambda: SimpleNamespace(get_active=lambda: source))
    app = Flask(__name__)
    app.register_blueprint(account_bp, url_prefix="/api/local/account")
    invalidate_cache()
    try:
        with app.test_client() as client:
            freeze_account_time(monkeypatch, datetime(2026, 11, 17, 23, 59, tzinfo=BEIJING))
            first = client.get("/api/local/account/portfolio/summary").get_json()
            freeze_account_time(monkeypatch, datetime(2026, 11, 18, 0, 1, tzinfo=BEIJING))
            midnight = client.get("/api/local/account/portfolio/summary").get_json()
            assert first["data"] == midnight["data"]
            assert midnight["cached"] is True
            assert source.get_portfolio_summary.call_count == 1

            freeze_account_time(monkeypatch, datetime(2026, 11, 18, 9, 30, tzinfo=BEIJING))
            opening = client.get("/api/local/account/portfolio/summary").get_json()
            assert opening["data"]["trade_date"] == "2026-11-18"
            assert opening["cached"] is False
            assert source.get_portfolio_summary.call_count == 2
    finally:
        invalidate_cache()
