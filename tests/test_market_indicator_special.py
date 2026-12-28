"""板块成分、日资金和交易所两融查询的契约。"""
from datetime import date, datetime, time, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any

import pytest

from client.services import market_indicator_special as query
from client.services import market_indicator_special_members as members
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

DAY = date(2026, 12, 7)
END = datetime.combine(DAY, time(18), BEIJING)
SECTOR = {"type": "industry", "code": "半导体", "catalog": "industry_archive"}


@pytest.fixture(autouse=True)
def verified_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """日历及测试时钟固定到样本周；测试无需机器已有交易日历。"""
    first = DAY - timedelta(days=100)
    days = tuple(d for i in range(105) if (d := first + timedelta(days=i)).weekday() < 5)
    calendar = SimpleNamespace(verified_days=lambda: VerifiedTradingDays(VERIFIED_SOURCE, days))
    monkeypatch.setattr(query, "get_calendar", lambda: calendar)
    monkeypatch.setattr(members, "get_calendar", lambda: calendar)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return (END + timedelta(days=1)).astimezone(tz)

    monkeypatch.setattr(query, "datetime", Clock)


def run(target: dict[str, str], names: list[str], **options: Any) -> list[dict[str, Any]]:
    args = dict(period="1d", start=None, end=END, known_at=None, local_only=False,
                output="value", limit=None, latest=False)
    args.update(options)
    return query.read_special(target, [{"name": name, "params": {}} for name in names], **args)


def test_member_metrics_share_inputs_and_keep_partial_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = ["000001.SZ", "600001.SH", "600002.SH"]
    monkeypatch.setattr(members, "membership", lambda *args: (codes, {"name": "半导体"}, {}))
    calls = []

    def quotes(*args: Any) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        calls.append(args)
        return {code: {"price": price, "prev": 10, "state": state, "name": code}
                for code, price, state in zip(codes[:2], [11, 9], ["up", "down"])}, {}

    monkeypatch.setattr(members, "member_quotes", quotes)
    result = run(SECTOR, ["advancers", "decliners", "unchanged", "limit_up", "limit_down", "leaders"])
    assert len(calls) == 1
    assert [row["status"] for row in result] == ["partial"] * 6
    assert [row["points"][0]["value"] for row in result[:5]] == [1, 1, 0, 1, 1]
    assert result[5]["points"][0]["value"][0]["code"] == codes[0]
    assert result[0]["points"][0]["total_members"] == 3
    assert result[0]["points"][0]["valid_members"] == 2


def test_membership_refuses_later_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(members, "_read_snapshot", lambda *a, **kw: {
        "trade_date": DAY, "revision": 1, "published_at": END, "board_evidence": {"mapped_members": ["000001.SZ"]},
        "summary_json": {"coverage": {"classification_mode": "current_classification", "mapping_date": str(DAY)},
                         "boards": {members._board_id("半导体"): {"name": "半导体"}}}})
    codes, evidence, _ = members.membership(SECTOR, DAY, END)
    assert not codes
    assert evidence["reason"]


def test_eastmoney_industry_and_archived_industry_cannot_share_members(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(members, "_read_snapshot", lambda *a, **kw: pytest.fail("跨目录取成分"))
    result = run({"type": "industry", "code": "BK1036", "catalog": "eastmoney_board"}, ["advancers"],
                 local_only=True)
    assert result[0]["status"] in {"unsupported", "unavailable"}


@pytest.mark.parametrize("symbol,fields,values", [
    ("600519.SH", {"融资余额": 14430769948, "融券余量": 241918}, [14430769948, 241918, None]),
    ("300750.SZ", {"融资余额": 13826295970, "融券余量": 1190955, "融券余额": 244169594},
     [13826295970, 1190955, 244169594]),
])
def test_exchange_margin_by_stock_and_unit(monkeypatch: pytest.MonkeyPatch, symbol: str,
                                           fields: dict[str, int], values: list[int | None]) -> None:
    calls = []

    def disclosures(market: str, day: date) -> dict[str, dict[str, Any]]:
        calls.append((market, day))
        return {symbol: fields}

    monkeypatch.setattr(query, "_margin_details", disclosures)
    result = run({"type": "stock", "code": symbol}, ["financing_balance", "short_balance_shares", "short_balance_amount"])
    assert calls == [(symbol[-2:], DAY)]
    assert [r["points"][0]["value"] if r["points"] else None for r in result] == values
    assert [r["points"][0]["unit"] for r in result[:2]] == ["元", "股"]


@pytest.mark.parametrize("options", [{"local_only": True}, {"known_at": END}])
def test_margin_local_or_known_at_does_not_use_current_exchange(monkeypatch: pytest.MonkeyPatch,
                                                               options: dict[str, Any]) -> None:
    monkeypatch.setattr(query, "_margin_details", lambda *a: pytest.fail("读取当前交易所"))
    result = run({"type": "stock", "code": "600519.SH"}, ["financing_balance"], **options)
    assert result[0]["status"] == "unavailable"
    assert not result[0]["points"]


def test_intraday_funding_reads_no_daily_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "_fund_archive", lambda *a: pytest.fail("读取无关日归档"))
    result = run(SECTOR, ["main_net_inflow"], period="5m")
    assert result[0]["status"] == "unsupported"


def test_ma_uses_each_members_own_contiguous_adjusted_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    dates = members.get_calendar().verified_days().through(DAY)[-20:]
    codes = ["600001.SH", "600002.SH", "600003.SH"]
    rows = []
    for idx, code in enumerate(codes):
        closes = {str(d): 10 if d != DAY or idx else 11 for d in dates}
        bars = {d: [p, p, p, p, 50] for d, p in closes.items()}
        if idx == 2:
            bars.pop(str(dates[3]))
        rows.append({"stock_code": code, "read_at": END, "closes_json": closes, "bars_json": bars})
    monkeypatch.setattr(members, "membership", lambda *args: (codes, {"name": "测试行业"}, {}))

    def read(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "adjustment_date=%s" in sql and "read_at<=%s" in sql
        assert params[0] == DAY
        return rows

    monkeypatch.setattr(members, "_archive_read", read)
    result, = run(SECTOR, ["above_ma_ratio"], known_at=END)
    assert result["status"] == "partial"
    p, = result["points"]
    assert (p["value"], p["numerator"], p["denominator"], p["total_members"]) == (50, 1, 2, 3)


def test_fund_version_batches_range_and_preserves_missing_field(monkeypatch: pytest.MonkeyPatch) -> None:
    previous = date(2026, 12, 4)
    calls = []

    def archive(group: str, days: list[date], cutoff: datetime | None) -> dict[date, dict[str, Any]]:
        calls.append((group, days, cutoff))
        return {day: {"revision": i, "published_at": END, "observed_at": END,
                      "payload_json": {"source": "东方财富", "scope": "重点概念池",
                                       "boards": {"concept-BK0989": {"code": "BK0989", "name": "储能",
                                                                     "net_inflow_cny": val}}}}
                for i, (day, val) in enumerate(((previous, 0), (DAY, -2100210432)))}

    monkeypatch.setattr(query, "_fund_archive", archive)
    rows = run({"type": "concept", "code": "BK0989", "catalog": "eastmoney_board"},
               ["main_net_inflow", "large_net_inflow"], output="series", start=previous, known_at=END)
    assert calls == [("concept", [previous, DAY], END)]
    assert [p["value"] for p in rows[0]["points"]] == [0, -2100210432]
    assert rows[1]["status"] == "unavailable"
    assert len(rows[1]["evidence"]["gaps"]) == 2


def test_dated_query_does_not_substitute_latest_disclosure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    code, previous = "300750.SZ", date(2026, 12, 4)

    def fetch(market: str, day: date) -> dict[str, dict[str, Any]]:
        calls.append(day)
        return {code: {"融资余额": 13826295970}} if day == previous else {}

    monkeypatch.setattr(query, "_margin_details", fetch)
    fixed, = run({"type": "stock", "code": code}, ["financing_balance"])
    assert fixed["status"] == "unavailable" and calls == [DAY]
    calls.clear()
    latest, = run({"type": "stock", "code": code}, ["financing_balance"], latest=True)
    assert calls == [DAY, previous]
    assert latest["points"][0]["as_of"].startswith(str(previous))


def test_margin_eligibility_is_field_specific_and_missing_stock_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    members_list = ["600519.SH", "600001.SH", "300750.SZ", "000001.SZ"]
    monkeypatch.setattr(members, "membership", lambda *a: (members_list, {"name": "行业"}, {}))
    monkeypatch.setattr(query, "_margin_details", lambda market, day: (
        {"600519.SH": {"融资余额": 20, "融券余量": 2}} if market == "SH" else {"300750.SZ": {"融资余额": 15, "融券余量": 1}}))
    monkeypatch.setattr(query, "_sz_eligible", lambda day: {"300750.SZ": {"融资标的": "Y", "融券标的": "N"},
                                                            "000001.SZ": {"融资标的": "N", "融券标的": "Y"}})
    balances, shorts = run(SECTOR, ["financing_balance", "short_balance_shares"])
    assert balances["status"] == shorts["status"] == "partial"
    assert balances["points"][0]["value"] == 35 and shorts["points"][0]["value"] == 2
    assert shorts["points"][0]["eligible_members"] == 2
    assert shorts["points"][0]["unknown_eligibility"] == 1
    assert shorts["points"][0]["valid_members"] == 1


@pytest.mark.parametrize("name,params", [("leaders", {"top_n": -1}), ("leaders", {"top_n": True}),
                                         ("above_ma_ratio", {"n": [20]}), ("advancers", {"top_n": 1}),
                                         ("financing_balance", {"n": 3})])
def test_invalid_params_stop_before_source(monkeypatch: pytest.MonkeyPatch, name: str, params: dict[str, Any]) -> None:
    monkeypatch.setattr(members, "daily_members", lambda *a: pytest.fail("不应读取行情"))
    monkeypatch.setattr(query, "_margin_day", lambda *a: pytest.fail("不应读取两融"))
    r, = query.read_special(SECTOR, [{"name": name, "params": params}], period="1d", start=None, end=END,
                            known_at=None, local_only=False, output="value", limit=None, latest=False)
    assert r["status"] == "invalid_request"


def test_margin_shares_exchange_day_within_one_public_request(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    code = "600519.SH"
    monkeypatch.setattr(members, "membership", lambda *a: ([code], {"name": "白酒Ⅱ"}, {}))

    def detail(market: str, day: date) -> dict[str, dict[str, int]]:
        calls.append((market, day))
        return {code: {"融资余额": 50}}

    monkeypatch.setattr(query, "_margin_details", detail)
    cache: dict[Any, Any] = {}
    stock, = run({"type": "stock", "code": code}, ["financing_balance"], shared=cache)
    board, = run(SECTOR, ["financing_balance"], shared=cache)
    restricted, = run({"type": "stock", "code": code}, ["financing_balance"], shared=cache, local_only=True)
    assert calls == [("SH", DAY)]
    assert stock["points"][0]["value"] == board["points"][0]["value"] == 50
    assert restricted["status"] == "unavailable"


def test_confirmed_all_day_suspensions_are_separate_from_missing_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    code = "000001.SZ"
    monkeypatch.setattr(members, "membership", lambda *a: ([code], {"name": "行业"}, {}))
    monkeypatch.setattr(members, "member_quotes", lambda *a: ({}, {"suspended": [code]}))
    result, = run(SECTOR, ["advancers"])
    assert result["status"] == "ok"
    assert result["points"][0]["value"] == 0 and result["points"][0]["suspended_members"] == 1


def test_local_close_uses_real_reference_limits_and_quote_time(monkeypatch: pytest.MonkeyPatch) -> None:
    good, absent = "000001.SZ", "600001.SH"
    market_at = members.close_at(DAY)
    observed = market_at + timedelta(minutes=12)

    def stored(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "captured_at<=%s" in sql and params[-1] == END.replace(tzinfo=None)
        return [{"stock_code": code, "as_of": market_at.replace(tzinfo=None), "captured_at": observed.replace(tzinfo=None),
                 "quote_json": {"source": "qmt_shared", "code": code, "trade_date": str(DAY), "last_price": 11,
                                "last_close": 11, "volume": 500, "up_stop": 11, "down_stop": 9,
                                **({"reference_close_observed": 10} if code == good else {})}} for code in (good, absent)]

    monkeypatch.setattr(members, "_archive_read", stored)
    quotes, proof = members.member_quotes([good, absent], DAY, market_at, END, True, True, {})
    assert set(quotes) == {good} and quotes[good]["state"] == "up"
    assert proof["first_source_time"] == market_at.isoformat()
    assert proof["first_archive_read"] == observed.isoformat()
