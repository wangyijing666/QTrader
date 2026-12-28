"""检查股票、发布方板块、宽基指数的真实读取边界及时间口径。"""
import json
from datetime import date, datetime, tzinfo
from pathlib import Path
from struct import pack
from typing import Any

import pandas as pd
import pytest

from client.services import market_indicator_sources as source
from client.services.market_quote_time import BEIJING
from client.services.market_read_budget import MarketReadError
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays


def local(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=BEIJING)


class ArchiveCalendar:
    """仅提供测试所用日期的冻结交易日集合。"""

    def verified_days(self) -> VerifiedTradingDays:
        days = tuple(ts.date() for ts in pd.bdate_range("2026-11-02", "2026-12-31"))
        return VerifiedTradingDays(VERIFIED_SOURCE, days)


@pytest.fixture(autouse=True)
def calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "get_calendar", ArchiveCalendar)

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise MarketReadError("source_unavailable", attempted=False)

    # 未显式设置备源的用例只检查其安排的输入。
    monkeypatch.setattr(source, "read_qmt_bars", unavailable, raising=False)
    monkeypatch.setattr(source, "read_stock_trends", unavailable, raising=False)
    monkeypatch.setattr(source, "read_security_klines", unavailable, raising=False)
    monkeypatch.setattr(source, "_local_minutes", unavailable)


def test_index_uses_index_archive_and_separates_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    queries = []

    def read(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "review_index_daily" in sql and "trade_stock_daily" not in sql
        assert args[0] == "000300.SH"
        queries.append(sql)
        return [{"trade_date": date(2026, 12, 7), "open_price": 3994.77, "high_price": 4007.48,
                 "low_price": 3968.62, "close_price": 3994.11, "amount": 426995056640,
                 "volume": 1762122, "available_at": datetime(2026, 12, 7, 17, 6)}]

    monkeypatch.setattr(source, "execute_query", read)
    frame, proof = source.read_bars({"type": "index", "code": "000300.SH"}, "1d", date(2026, 12, 4),
                                    local("2026-12-07T15:00"), price_basis="raw", local_only=True,
                                    known_at=None, include_partial=False)
    assert len(queries) == 1 and len(frame) == 2
    assert frame.index.tz is None and pd.isna(frame.iloc[0]["close"])
    assert frame.iloc[-1]["close"] == 3994.11 and pd.isna(frame.iloc[-1]["volume"])
    assert "review_index_daily" in str(proof)


def test_formation_uses_only_closed_children(monkeypatch: pytest.MonkeyPatch) -> None:
    def minute(code: str, step: int) -> pd.DataFrame:
        if step == 15:
            dates = ["2026-12-07 09:45", "2026-12-07 10:00"]
            closes = [205.00, 250.00]
        else:
            assert step == 1
            dates = ["2026-12-07 09:46", "2026-12-07 09:47", "2026-12-07 09:48"]
            closes = [205.01, 205.02, 251.00]
        return pd.DataFrame({"day": dates, "open": closes, "high": closes, "low": closes,
                             "close": closes, "volume": [1000] * len(dates), "amount": [205000] * len(dates)})

    monkeypatch.setattr(source, "_sina_bars", minute)
    frame, proof = source.read_bars({"type": "stock", "code": "300750.SZ"}, "15m", date(2026, 12, 7),
                                    local("2026-12-07T09:47:45"), price_basis="raw", local_only=False,
                                    known_at=None, include_partial=True)
    assert frame.index.tolist() == list(pd.to_datetime(["2026-12-07 09:45", "2026-12-07 10:00"]))
    assert frame.iloc[-1]["close"] == 205.02 and frame.iloc[-1]["volume"] == 2000
    assert pd.Timestamp(proof["forming_at"]) == frame.index[-1]
    assert proof["observed_at"] == "2026-12-07T09:47:00+08:00"


def test_failed_partial_input_preserves_closed_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    def minute(code: str, step: int) -> pd.DataFrame:
        if step == 1:
            raise MarketReadError("source_timeout")
        return pd.DataFrame([{"day": "2026-12-07 09:45", "open": 204, "high": 206, "low": 203,
                              "close": 205, "volume": 500, "amount": 102500}])

    monkeypatch.setattr(source, "_sina_bars", minute)
    frame, proof = source.read_bars({"type": "stock", "code": "300750.SZ"}, "15m", date(2026, 12, 7),
                                    local("2026-12-07T09:47:45"), price_basis="raw", local_only=False,
                                    known_at=None, include_partial=True)
    assert frame.iloc[0]["close"] == 205 and pd.isna(frame.iloc[1]["close"])
    assert proof["forming_source"]["source_attempts"][0]["reason"] == "source_timeout"


def test_stale_primary_uses_whole_qmt_window_without_splicing(monkeypatch: pytest.MonkeyPatch) -> None:
    days = (date(2026, 12, 7),)
    ends = pd.to_datetime(["2026-12-07 09:45", "2026-12-07 10:00"])
    stale = pd.DataFrame({"close": [205.00]}, index=ends[:1])
    fresh = pd.DataFrame({"open": [204.0, 206.0], "high": [206.0, 207.0], "low": [204.0, 206.0],
                          "close": [206.0, 207.0], "volume": [500, 500], "amount": [102900, 103100]},
                         index=ends)
    monkeypatch.setattr(source, "_published_minutes", lambda *a: (stale, {"source": "AkShare"}))
    monkeypatch.setattr(source, "read_qmt_bars", lambda *a: (fresh, {"source": "QMT", "qmt_requests": 1}))
    frame, evidence = source._minutes("stock", "300750.SZ", days, days[0], local("2026-12-07T10:00"), 15,
                                      False, None)
    assert frame.close.iloc[:2].tolist() == [206.0, 207.0]
    assert evidence["source"] == "QMT" and evidence["qmt_requests"] == 1
    assert evidence["fallback_from"] == "AkShare 新浪"
    assert [check["status"] for check in evidence["source_attempts"]] == ["insufficient", "used"]


def test_partial_minute_falls_through_to_complete_source(monkeypatch: pytest.MonkeyPatch) -> None:
    times = pd.to_datetime(["2026-12-07 09:46", "2026-12-07 09:47", "2026-12-07 09:48"])
    frame = pd.DataFrame({"open": [205.0, 205.1, 999.0], "high": [205.0, 205.1, 999.0],
                          "low": [205.0, 205.1, 999.0], "close": [205.0, 205.1, 999.0],
                          "volume": [100, 100, 100], "amount": [20500, 20510, 99900]}, index=times)
    monkeypatch.setattr(source, "_published_minutes", lambda *a: (frame.iloc[:1], {"source": "AkShare"}))
    monkeypatch.setattr(source, "read_stock_trends", lambda *a: (frame, {"source": "东方财富", "http_requests": 1}))
    values, evidence = source._partial_values("stock", "300750.SZ", local("2026-12-07T09:47:45"),
                                              False, None, times[:2])
    assert values["close"] == 205.1 and values["high"] == 205.1 and values["volume"] == 200
    assert evidence["latest_closed_child"] == "2026-12-07T09:47:00+08:00"
    assert evidence["source"] == "东方财富"
    assert evidence["fallback_from"] == "AkShare 新浪"


def test_preferred_source_short_circuits_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    day = date(2026, 12, 7)
    grid = pd.to_datetime(["2026-12-07 09:45"])
    frame = pd.DataFrame({"close": [205.0]}, index=grid)
    monkeypatch.setattr(source, "_published_minutes", lambda *a: (frame, {"source": "AkShare"}))

    def forbid(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("首选源满足所问时点时无需再读备源")

    monkeypatch.setattr(source, "read_qmt_bars", forbid, raising=False)
    _, evidence = source._minutes("stock", "300750.SZ", (day,), day, local("2026-12-07T09:46"), 15,
                                  False, None)
    assert evidence["source"] == "AkShare" and "fallback_from" not in evidence


def test_conflicting_index_quantities_leave_price_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    def minute(code: str, step: int) -> pd.DataFrame:
        return pd.DataFrame([{"day": "2026-12-07 15:00", "open": 10590, "high": 10600, "low": 10580,
                              "close": 10599.238, "volume": 18001000, "amount": 99550000}])

    monkeypatch.setattr(source, "_sina_bars", minute)
    frame, proof = source.read_bars({"type": "index", "code": "399001.SZ"}, "30m", date(2026, 12, 7),
                                    local("2026-12-07T15:00"), price_basis="raw", local_only=False,
                                    known_at=None, include_partial=False)
    assert frame.close.iloc[-1] == 10599.238
    assert pd.isna(frame.volume.iloc[-1]) and pd.isna(frame.amount.iloc[-1])
    assert {"volume", "amount"} == set(proof["field_notes"])


def test_archived_snapshot_requires_visible_version(monkeypatch: pytest.MonkeyPatch) -> None:
    def read(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "stock_daily_quote_snapshot" in sql and "captured_at<=%s" in sql
        assert args[-1] == datetime(2026, 12, 7, 16)
        return []

    monkeypatch.setattr(source, "execute_query", read)
    with pytest.raises(MarketReadError, match="留存快照"):
        source.read_snapshot({"type": "stock", "code": "300750.SZ"}, local("2026-12-07T15:00"),
                             local_only=True, known_at=local("2026-12-07T16:00"))


def test_closed_snapshot_uses_matching_archive_when_qmt_is_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services.qmt_shared_client import QmtSharedClient

    class ClosedClock(datetime):
        """固定在当日收盘以后，检查同日留存。"""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return local("2026-12-07T16:05").astimezone(tz or BEIJING)

    def offline(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("行情通道断开")

    token = json.dumps({"code": "300750.SZ", "last_price": 205.8, "reference_close_observed": 205.02})
    monkeypatch.setattr(source, "datetime", ClosedClock)
    monkeypatch.setattr(QmtSharedClient, "query", offline)
    monkeypatch.setattr(source, "execute_query", lambda sql, args: [
        {"as_of": datetime(2026, 12, 7, 15), "captured_at": datetime(2026, 12, 7, 15, 10), "quote_json": token},
    ])
    quote, proof = source.read_snapshot({"type": "stock", "code": "300750.SZ"},
                                        local("2026-12-07T16:00"), local_only=False, known_at=None)
    assert quote["last_price"] == 205.8 and quote["as_of"] == "2026-12-07T15:00:00+08:00"
    assert proof["source"] == "MySQL" and proof["fallback_from"] == "QMT"


def test_local_minute_duplicate_is_rejected_in_history(tmp_path: Path) -> None:
    path = tmp_path / "sz300750.lc1"
    trade_day = (2026 - 2004) * 2048 + 12 * 100 + 4
    bar = pack("<HHfffffII", trade_day, 575, 204.0, 206.0, 203.0, 205.0, 205000.0, 1000, 0)
    path.write_bytes(bar * 2)
    with pytest.raises(MarketReadError, match="重复"):
        source._file_minutes(path, date(2026, 12, 3), local("2026-12-07T10:00"), None)


def test_explicit_historical_visibility_cannot_use_public_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("历史当时可见查询不应走未留存发布时间的公开回查")

    monkeypatch.setattr(source, "_sina_bars", forbid)
    monkeypatch.setattr(source, "execute_query", lambda sql, params: [])
    with pytest.raises((MarketReadError, ValueError)):
        source.read_bars({"type": "stock", "code": "300750.SZ"}, "30m", date(2026, 12, 7),
                         local("2026-12-07T10:30"), price_basis="raw", local_only=False,
                         known_at=local("2026-12-07T10:30"), include_partial=False)


def test_zero_filled_day_is_a_gap_and_lunch_is_not_a_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    def minute(code: str, step: int) -> pd.DataFrame:
        return pd.DataFrame({"day": ["2026-12-07 10:00", "2026-12-07 10:30"], "open": [205.02] * 2,
                             "high": [205.02] * 2, "low": [205.02] * 2, "close": [205.02] * 2,
                             "volume": [0, 0], "amount": [0, 0]})

    monkeypatch.setattr(source, "_sina_bars", minute)
    frame, _ = source.read_bars({"type": "stock", "code": "300750.SZ"}, "30m", date(2026, 12, 7),
                                local("2026-12-07T15:00"), price_basis="raw", local_only=False,
                                known_at=None, include_partial=False)
    assert len(frame) == 8 and frame["close"].isna().all()
    assert pd.Timestamp("2026-12-07 12:00") not in frame.index


def test_board_index_never_substitutes_member_or_other_publisher() -> None:
    with pytest.raises(MarketReadError, match="verification_pending"):
        source.read_bars({"type": "industry", "catalog": "industry_archive", "code": "BK1036"}, "30m",
                         date(2026, 12, 4), local("2026-12-07T15:00"), price_basis="raw",
                         local_only=True, known_at=None, include_partial=False)
    with pytest.raises(MarketReadError, match="本地"):
        source.read_bars({"type": "industry", "catalog": "eastmoney_board", "code": "BK1036"}, "30m",
                         date(2026, 12, 4), local("2026-12-07T15:00"), price_basis="raw",
                         local_only=True, known_at=None, include_partial=False)


def test_board_uses_its_own_publisher_code_and_completed_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    from client.services import market_indicator_source_eastmoney as board

    def read(url: str, params: dict[str, Any]) -> dict[str, Any]:
        assert params["secid"] == "90.BK1036" and params["fqt"] == 0 and params["klt"] == 30
        return {"data": {"code": "BK1036", "name": "半导体", "market": 90, "klines": [
            "2026-12-07 14:30,2076.0,2072.8,2077.0,2066.8,3453800,21949000,1.14,0.38,7.91,0.37",
            "2026-12-07 15:00,2072.8,2080.79,2090.49,2066.80,3453834,21949278991,1.14,0.38,7.91,0.37"]}}

    monkeypatch.setattr(board, "_deepseek_history_json", read)
    frame, proof = source.read_bars({"type": "industry", "catalog": "eastmoney_board", "code": "BK1036"},
                                    "30m", date(2026, 12, 7), local("2026-12-07T14:31"), price_basis="raw",
                                    local_only=False, known_at=None, include_partial=False)
    assert frame.close.iloc[-1] == 2072.8 and frame.index[-1] == pd.Timestamp("2026-12-07 14:30")
    assert pd.isna(frame.amount.iloc[-1]) and pd.isna(frame.volume.iloc[-1])
    assert proof["publisher_code"] == "90.BK1036" and proof["http_requests"] == 1
    wrong_board = {"data": {"code": "BK0989", "name": "储能概念", "market": 90, "klines": []}}
    monkeypatch.setattr(board, "_deepseek_history_json", lambda *_: wrong_board)
    monkeypatch.setattr(board, "_json_get", lambda *_: wrong_board)
    with pytest.raises(MarketReadError, match="身份"):
        source.read_bars({"type": "industry", "catalog": "eastmoney_board", "code": "BK1036"},
                         "30m", date(2026, 12, 7), local("2026-12-07T15:00"), price_basis="raw",
                         local_only=False, known_at=None, include_partial=False)


def test_local_board_days_and_known_at_require_frozen_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    target = {"type": "concept", "catalog": "eastmoney_board", "code": "BK0989"}

    def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("受限板块读取不应调用发布方网络接口")

    def archive(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        assert "published_at<=%s" in sql and "sector_rotation_daily_archive" in sql
        return [{"revision": 9, "published_at": datetime(2026, 12, 7, 18), "code":"BK0989",
                 "closes": '{"2026-12-07":1791.80}', "amounts": '{"2026-12-07":137534603388}'}]

    monkeypatch.setattr(source, "read_publisher_bars", forbid)
    monkeypatch.setattr(source, "execute_query", archive)
    for local_only, known_at in ((True, None), (False, local("2026-12-07T20:00"))):
        frame, proof = source.read_bars(target, "1d", date(2026, 12, 7), local("2026-12-07T20:00"),
                                        price_basis="raw", local_only=local_only, known_at=known_at, include_partial=False)
        assert frame.close.iloc[-1] == 1791.8 and proof["http_requests"] == proof["qmt_requests"] == 0
        assert proof["revisions"] == [9]


def test_short_week_ends_at_last_actual_close() -> None:
    days = (date(2026, 9, 25), date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 9))
    idx = source.daily_grid(days[1:4])
    daily = pd.DataFrame({"open": [2670,2660,2650], "high": [2840,2700,2710], "low": [2620,2610,2640],
                          "close": [2660,2650,2663.91], "volume": [10,20,30], "amount": [100,200,300]}, index=idx)
    closed, forming = source._week_frame(daily, days, local("2026-09-30T15:00"), False)
    assert forming is None and closed.index[-1] == idx[-1]
    assert closed.iloc[-1].to_dict() == {"open":2670.0,"high":2840.0,"low":2610.0,"close":2663.91,"volume":60.0,"amount":600.0}


def test_publisher_week_queries_only_real_completed_week(monkeypatch: pytest.MonkeyPatch) -> None:
    days = (date(2026, 9, 25), date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 9))

    def read(kind: str, code: str, period: str, start: date, end: date, count: int) -> tuple[pd.DataFrame, dict[str, Any]]:
        assert period == "1w" and end == date(2026, 9, 30) and count == 2
        idx = pd.to_datetime(["2026-09-25 15:00","2026-09-30 15:00"])
        frame = pd.DataFrame({"open": [2790,2853.66], "high": [2880,2853.73], "low": [2760,2661.46],
                              "close": [2868.77,2663.91], "volume": [None,None], "amount": [None,None]}, index=idx)
        return frame, {"source":"原生发布方周线","http_requests":1}

    monkeypatch.setattr(source, "read_publisher_bars", read)
    frame, proof, forming, _ = source._publisher_weeks("industry","BK1036",days[:-1],days,
                                                       local("2026-10-01T12:00"),False)
    assert proof["http_requests"] == 1 and forming is None and frame.close.iloc[-1] == 2663.91
