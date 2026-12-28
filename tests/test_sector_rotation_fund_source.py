"""核对板块资金流的官方目录、收盘时点和带方向的人民币净额。"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest

from client.services import sector_rotation_fund_source as source
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING
from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays

pytestmark = pytest.mark.unit

_DAYS = (date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1))
_CALENDAR = VerifiedTradingDays(VERIFIED_SOURCE, _DAYS)


def test_fund_directory_requires_all_official_pages_and_uses_stable_board_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        [{"f12": "BK1036", "f14": "半导体"}, {"f12": "BK0459", "f14": "元件"}],
        {"0": {"f12": "BK1241", "f14": "黑色家电"}},
    ]
    queries: list[int] = []

    def read(url: str, params: dict[str, Any]) -> dict[str, Any]:
        assert url.endswith("/clist/get") and params["fs"] == "m:90 s:4"
        queries.append(params["pn"])
        return {"data": {"total": 3, "diff": pages[params["pn"] - 1]}}

    monkeypatch.setattr(source, "_json_get", read)

    boards = source.fund_boards("industry")
    concepts = source.fund_boards("concept")

    assert queries == [1, 2]
    assert boards["industry-BK0459"] == {"board_id": "industry-BK0459", "name": "元件", "code": "BK0459"}
    assert len(concepts) == 10 and concepts["concept-BK1128"]["name"] == "CPO概念"


def test_fund_directory_rejects_duplicates_instead_of_accepting_partial_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_json_get", lambda *args: {"data": {
        "total": 2, "diff": [{"f12": "BK1036", "f14": "半导体"}],
    }})

    with pytest.raises(MarketReadError, match="fund_directory_changed"):
        source.fund_boards("industry")


def test_fund_source_filters_calendar_dates_and_preserves_signed_amount_and_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        "2026-11-25,99,1,98",
        "2026-11-26,12.51,3,9.51",
        "2026-11-27,-,1,2",
        "2026-11-28,100,20,80",
        "2026-11-30,0,2,-2",
        "2026-12-01,-15.25,-10,-5.25",
    ]

    def read(url: str, params: dict[str, Any]) -> dict[str, Any]:
        assert url.endswith("/fflow/daykline/get")
        assert params["secid"] == "90.BK1128" and params["fields2"] == "f51,f52,f55,f56"
        return {"data": {"code": "BK1128", "name": "CPO概念", "market": 90, "klines": rows}}

    monkeypatch.setattr(source, "_deepseek_history_json", read)

    funds = source.fetch_board_funds("BK1128", "CPO概念", _DAYS[0], _DAYS[-1], limit=25, calendar=_CALENDAR,
                                     now=datetime(2026, 12, 1, 16, 5, tzinfo=BEIJING))

    assert funds == {_DAYS[0]: Decimal("12.51"), _DAYS[2]: Decimal(0), _DAYS[3]: Decimal("-15.25")}


@pytest.mark.parametrize(("patch", "reason"), [
    ({"code": "BK0989"}, "fund_history_board_mismatch"),
    ({"market": 0}, "fund_history_board_mismatch"),
    ({"klines": ["2026-11-26,125,3,100"]}, "fund_history_amount_mismatch"),
    ({"klines": ["2026-11-26,NaN,3,97"]}, "fund_history_amount_invalid"),
    ({"klines": ["2026-11-26,100,3,97"] * 2}, "fund_history_duplicate_date"),
])
def test_fund_source_rejects_invalid_identity_and_net_amount(patch: dict[str, Any], reason: str) -> None:
    data = {"code": "BK1128", "name": "CPO概念", "market": 90, **patch}

    with pytest.raises(MarketReadError, match=reason):
        source._read_historical_funds(data, "BK1128", "CPO概念", set(_DAYS))


def test_fund_source_waits_for_provider_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    def read(*args: Any) -> Any:
        pytest.fail("当日盘后资金发布前不能读取未确认数据")

    monkeypatch.setattr(source, "_deepseek_history_json", read)

    with pytest.raises(MarketReadError, match="fund_history_not_ready") as issue:
        source.fetch_board_funds("BK1128", "CPO概念", _DAYS[0], _DAYS[-1], limit=25, calendar=_CALENDAR,
                                now=datetime(2026, 12, 1, 16, 4, 59, tzinfo=BEIJING))

    assert not issue.value.attempted
