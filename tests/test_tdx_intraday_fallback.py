"""TDX 分钟表分时兜底测试（spec 103 Phase 2）

共享内存通道不可用或取数为空时，分时兜底链为：TDX 分钟表 → 分时缓存。
"""
from __future__ import annotations

from client.services.qmt_shared_source import QmtSharedSource


class _FakeClient:
    def __init__(self, bars=None):
        self.account_id = "TEST"
        self._bars = bars or {}

    def requests_ready(self) -> bool:
        return False

    def bars(self, code, period="1d", count=100, dividend_type="front"):
        return self._bars.get(period)

    def query(self, method, args=None, kwargs=None, timeout=None):
        return None

    def close(self):
        pass


def _source(bars=None) -> QmtSharedSource:
    source = QmtSharedSource.__new__(QmtSharedSource)
    source._client = _FakeClient(bars)
    source._name_cache = {}
    source._account_id = "TEST"
    source._available_cache = False
    source._available_at = 0.0
    source._tick_cache = {}
    source._tick_cached_at = 0.0
    return source


def test_get_intraday_by_date_reads_tdx_when_qmt_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        "client.services.tdx_import_service.read_tdx_intraday",
        lambda code, date: {"code": code, "source": "tdx_file", "as_of": date},
    )

    data = _source().get_intraday_by_date("600519.SH", "20261023")

    assert data == {"code": "600519.SH", "source": "tdx_file", "as_of": "20261023"}


def test_get_intraday_reads_latest_tdx_after_cache_miss(monkeypatch) -> None:
    monkeypatch.setattr(
        "client.services.tdx_import_service.ensure_latest_tdx_intraday",
        lambda code: {"code": code, "source": "tdx_file", "as_of": "20261023"},
    )

    data = _source().get_intraday("600519.SH", use_db_cache=False)

    assert data is not None
    assert data["source"] == "tdx_file"


def test_get_intraday_batch_mixes_tdx_and_cache(monkeypatch) -> None:
    def _latest(code: str):
        if code == "600519.SH":
            return {"code": code, "source": "tdx_file"}
        return None

    monkeypatch.setattr(
        "client.services.tdx_import_service.read_latest_tdx_intraday", _latest,
    )
    monkeypatch.setattr(
        "client.services.intraday_cache.get_cached_intraday",
        lambda code, day: ({"code": code, "source": "mysql"}
                           if code == "000001.SZ" else None),
    )

    data = _source().get_intraday_batch(
        ["600519.SH", "000001.SZ", "300750.SZ"], use_db_cache=True,
    )

    assert data["600519.SH"]["source"] == "tdx_file"
    assert data["000001.SZ"]["source"] == "mysql"
    assert "300750.SZ" not in data


def test_get_intraday_by_date_falls_back_when_channel_empty(monkeypatch) -> None:
    """通道可用但取数为空 → 仍走 TDX（不把空数据当可用）。"""
    monkeypatch.setattr(
        "client.services.qmt_shared_source.QmtSharedSource._available",
        lambda self: True,
    )
    monkeypatch.setattr(
        "client.services.tdx_import_service.read_tdx_intraday",
        lambda code, date: {"code": code, "source": "tdx_file", "as_of": date},
    )

    data = _source(bars={}).get_intraday_by_date("600519.SH", "20261023")

    assert data is not None
    assert data["source"] == "tdx_file"


def test_get_5day_intraday_reads_tdx_when_qmt_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        "client.services.tdx_import_service.read_tdx_5day_intraday",
        lambda code: {"code": code, "source": "tdx_file",
                      "days": [{"date": "1023"}]},
    )

    data = _source().get_5day_intraday("600519.SH")

    assert data is not None
    assert data["source"] == "tdx_file"
    assert data["days"][0]["date"] == "1023"


def test_get_intraday_does_not_return_price_only_cache_for_full_chart(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "client.services.tdx_import_service.ensure_latest_tdx_intraday",
        lambda code: None,
    )
    monkeypatch.setattr(
        "client.services.intraday_cache.get_cached_intraday",
        lambda code, day: {"code": code, "prices": [10.1], "pre_close": 10.0},
    )

    data = _source().get_intraday("600519.SH", use_db_cache=True)

    assert data is None
