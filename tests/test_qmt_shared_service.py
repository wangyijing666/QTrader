# -*- coding: utf-8 -*-
"""QMT 共享内存服务（v3）协议测试。

服务策略由客户端以源码形式注入，这里替换占位符后 exec 到独立命名空间，
验证结果共享内存写入、超限降级与序号单调等关键行为。
"""
from __future__ import annotations

import mmap
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from client.services.qmt_shared_client import (
    HEADER_STRUCT, REQUEST_MAGIC, RESULT_MEMORY_SIZE, SERVICE_VERSION, peek_sequence, read_packet,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE_PATH = ROOT / "qmt_collect" / "qmt_shared_service.py"


def _load_service(tmp_path: Path) -> dict:
    suffix = uuid.uuid4().hex
    source = SERVICE_PATH.read_text(encoding="utf-8")
    source = source.replace("__REQUEST_MEMORY__", repr("QmtSvcReq-%s" % suffix))
    source = source.replace("__RESULT_MEMORY__", repr("QmtSvcRes-%s" % suffix))
    source = source.replace("__DATA_PATH__", repr(str(tmp_path / "control.jsonl")))
    namespace: dict = {}
    exec(compile(source, "<qmt-service>", "exec"), namespace)
    return namespace


def _open_result(service: dict) -> mmap.mmap:
    return mmap.mmap(-1, RESULT_MEMORY_SIZE,
                     tagname=service["_RESULT_MEMORY"])


@pytest.mark.parametrize(("rows", "expected"), [
    ([], True),
    ([{"code": "600000.SH", "volume": 100}], True),
    ([{"volume": 100}], False),
    ([{"code": "600000.SH", "volume": "bad"}], False),
    ([{"code": "600000.SH", "volume": False}], False),
    ([{"code": "600000.SH", "volume": float("inf")}], False),
    ([{"code": "   ", "volume": 0}], False),
    ([{"code": "600000.SH", "volume": 100}, {"code": "000001.SZ", "volume": 0.5}], False),
])
def test_qmt_position_response_identifies_incomplete_lists(
    tmp_path: Path, rows: list[dict], expected: bool
) -> None:
    service = _load_service(tmp_path)
    result: list[dict] = []
    service["_emit_result"] = result.append
    service["get_trade_detail_data"] = lambda account, kind, field: (
        [{"m_strAccountID": "123", "m_dBalance": 0}] if field == "account" else rows
    )

    service["_serve_position"]({"account": "123"})

    assert result[0]["complete"] is expected
    assert result[0]["account_verified"] is True
    assert result[0]["count"] == len(result[0]["positions"])


@pytest.mark.parametrize("account_rows", [
    [], [{}], [{"m_dBalance": False}], [{"m_dBalance": float("nan")}],
    [{"m_strAccountID": "another", "m_dBalance": 100}],
    [{"m_dBalance": 10}, {"m_dBalance": 20}],
])
def test_position_needs_a_verified_account(tmp_path: Path, account_rows: list[dict]) -> None:
    """账户不可用或串户时不得将空列表声明为真实空仓。"""
    service = _load_service(tmp_path)
    results: list[dict] = []
    calls: list[str] = []

    def query(account: str, kind: str, field: str) -> list[dict]:
        calls.append(field)
        return account_rows if field == "account" else []

    service["get_trade_detail_data"] = query
    service["_emit_result"] = results.append
    service["_serve_position"]({"account": "test"})

    assert calls == ["account"]
    assert results[0]["error"] == "account_unavailable"
    assert results[0]["complete"] is False and results[0]["account_verified"] is False


def test_position_never_exposes_another_account(tmp_path: Path) -> None:
    """证券明细归属冲突时整批失效，不把其他账户持仓带出通道。"""
    service = _load_service(tmp_path)
    results: list[dict] = []
    service["_emit_result"] = results.append
    service["get_trade_detail_data"] = lambda account, kind, field: (
        [{"cash": 0}] if field == "account" else [
            {"m_strAccountID": "test", "code": "600000.SH", "volume": 300},
            {"m_strAccountID": "another", "code": "000001.SZ", "volume": 200},
        ]
    )

    service["_serve_position"]({"account": "test"})

    assert results[0]["error"] and not results[0]["complete"]
    assert results[0]["positions"] == [] and "another" not in str(results[0])


@pytest.mark.parametrize("rows", [[], [{"code": "600000.SH", "volume": 0}]])
def test_nonzero_account_market_value_disagrees_with_empty_positions(
    tmp_path: Path, rows: list[dict],
) -> None:
    """账户明确有证券市值却无任何正持仓时，不把清单当作已核实空仓。"""
    service = _load_service(tmp_path)
    results: list[dict] = []
    service["_emit_result"] = results.append
    service["get_trade_detail_data"] = lambda account, kind, field: (
        [{"cash": 0, "market_value": 1000}] if field == "account" else rows
    )

    service["_serve_position"]({"account": "test"})

    assert results[0]["error"] == "position_value_mismatch"
    assert results[0]["complete"] is False


@pytest.mark.parametrize("kind", ["account", "order", "deal"])
def test_crossed_account_rejects_all_account_reads(tmp_path: Path, kind: str) -> None:
    """账户响应明确属于另一账户时不得展示资产，也不继续读取委托或成交。"""
    service = _load_service(tmp_path)
    results: list[dict] = []
    service["_emit_result"] = results.append
    service["get_trade_detail_data"] = lambda account, category, field: (
        [{"m_strAccountID": "another", "m_dBalance": 123}] if field == "account" else []
    )
    reader = service["_serve_account" if kind == "account" else "_serve_trade_activity"]

    reader({"kind": kind, "account": "test", "trade_date": "2026-11-17"})

    assert results[0]["error"] == "account_unavailable"
    assert "another" not in str(results[0])


def test_zero_position_preserves_broker_pnl_separately_from_daily_float(tmp_path: Path) -> None:
    """清仓后仍保留券商累计盈亏和盈亏比例，同时保留当日浮盈亏原值。"""
    service = _load_service(tmp_path)
    result: list[dict] = []
    service["_emit_result"] = result.append
    service["get_trade_detail_data"] = lambda account, kind, field: [{"cash": 0}] if field == "account" else [
        {"m_strInstrumentID": "603533", "m_strExchangeID": "SH", "m_nVolume": 0,
         "m_dPositionProfit": -1135.46, "m_dProfitRate": -1.0, "m_dFloatProfit": -800.0},
        {"m_strInstrumentID": "603178", "m_strExchangeID": "SH", "m_nVolume": 700,
         "m_dFloatProfit": -392.0},
    ]

    service["_serve_position"]({"account": "test"})

    first, second = result[0]["positions"]
    assert first["volume"] == 0 and first["position_profit"] == -1135.46
    assert first["position_profit_rate"] == -1.0
    assert first["pnl"] == -800.0
    assert second["position_profit"] is None
    assert second["position_profit_rate"] is None


@pytest.mark.parametrize(("kind", "prefix", "volume_key", "price_key"), [
    ("order", "Insert", "m_nVolumeTotalOriginal", "m_dLimitPrice"),
    ("deal", "Trade", "m_nVolume", "m_dPrice"),
])
def test_activity_uses_the_requested_day_and_stock_side(
    tmp_path: Path, kind: str, prefix: str, volume_key: str, price_key: str,
) -> None:
    service = _load_service(tmp_path)
    collected: list[dict] = []
    calls: list[str] = []
    row = {"m_strInstrumentID": "600000", "m_strExchangeID": "SH", "m_strInstrumentName": "浦发银行",
           "m_nDirection": 48, "m_nOffsetFlag": 49, "m_nVolumeTraded": 100, "m_nOrderStatus": 56,
           "m_strRemark": "私有备注", "m_strAccountID": "test", volume_key: 100, price_key: 11.2,
           f"m_str{prefix}Date": "20261117", f"m_str{prefix}Time": "093640",
           "m_dTradeAmount": 1120.0, "m_dCommission": 7.44}

    def query(account: str, account_type: str, field: str) -> list[dict]:
        calls.append(field)
        return [{"m_dBalance": 0}] if field == "account" else [row, {**row, f"m_str{prefix}Date": "20261116"}]

    service["get_trade_detail_data"] = query
    service["_emit_result"] = collected.append
    service["_serve_trade_activity"]({"account": "test", "kind": kind, "trade_date": "2026-11-17"})

    result = collected[0]
    assert calls == ["account", kind]
    assert result["error"] is None and result["trade_date"] == "2026-11-17"
    assert len(result["rows"]) == 1
    item = result["rows"][0]
    assert (item["stock_code"], item["side"], item["time"], item["volume"], item["price"]) == (
        "600000.SH", "卖出", "09:36:40", 100, 11.2,
    )
    assert "test" not in str(item) and "私有备注" not in str(item)
    if kind == "order":
        assert item["traded"] == 100 and item["status"] == "已成" and item["is_done"] is True
        assert "sell_net_amount" not in item
    else:
        assert item["sell_net_amount"] == pytest.approx(1112.56)


@pytest.mark.parametrize(("account_ready", "rows", "expected"), [
    (True, [], None),
    (False, [], "account_unavailable"),
    (True, None, "activity_unavailable"),
    (True, [{"m_strTradeDate": ""}], "invalid_activity"),
])
def test_activity_distinguishes_verified_empty_from_failure(
    tmp_path: Path, account_ready: bool, rows: list[dict] | None, expected: str | None,
) -> None:
    service = _load_service(tmp_path)
    collected: list[dict] = []
    account = [{"m_dBalance": 0}] if account_ready else []
    service["get_trade_detail_data"] = lambda _id, _kind, field: account if field == "account" else rows
    service["_emit_result"] = collected.append

    service["_serve_trade_activity"]({"account": "test", "kind": "deal", "trade_date": "2026-11-17"})

    assert collected[0]["error"] == expected
    assert collected[0]["rows"] == ([] if expected is None else None)


def test_strict_minutes_only_mark_verified_same_day_suspension(tmp_path: Path) -> None:
    """仅在没有当天原生分钟且 QMT 确认当天停牌时写入停牌标记。"""
    service = _load_service(tmp_path)
    service["time"] = SimpleNamespace(strftime=lambda _format: "20261126")
    inferred = []

    class Context:
        def is_suspended_stock(self, code: str, mode: int) -> bool:
            inferred.append((code, mode))
            return code != "600519.SH"

        def get_instrumentdetail(self, code: str) -> dict[str, str | int]:
            symbol, venue = code.split(".")
            return {"InstrumentID": symbol, "ExchangeID": venue,
                    "TradingDay": 20261125 if code == "603398.SH" else 20261126}

    bars = {
        "600381.SH": {"index": ["20261125150000"]},
        "603398.SH": {"index": ["20261125150000"]},
        "600519.SH": {},
        "300670.SZ": {"index": ["20261126093100"]},
    }
    service["_read_current_suspensions"](Context(), list(bars), bars)

    assert inferred == [("600381.SH", 1), ("603398.SH", 1), ("600519.SH", 1)]
    assert {code: item["suspended_on"] for code, item in bars.items() if "suspended_on" in item} == {
        "600381.SH": "20261126",
    }


def test_batch_limit_query_rejects_same_number_from_wrong_market(tmp_path: Path) -> None:
    """批量限价以 QMT 原始证券代码、市场和交易日为准。"""
    service = _load_service(tmp_path)
    records: list[dict] = []
    service["_emit_result"] = records.append

    class Context:
        def get_instrumentdetail(self, code: str) -> dict:
            return {"InstrumentID": "000001", "ExchangeID": "SZ", "TradingDay": 20261126,
                    "UpStopPrice": 13.64, "DownStopPrice": 11.16}

    service["_serve_query"](Context(), {
        "method": "get_instrument_limits", "args": [["000001.SH", "000001.SZ"]],
    })

    assert service["_SERVICE_VERSION"] == SERVICE_VERSION
    assert records[0]["error"] is None
    assert records[0]["result"] == {
        "000001.SZ": {"TradingDay": 20261126, "UpStopPrice": 13.64, "DownStopPrice": 11.16},
    }


def test_float_volume_query_returns_only_positive_shares(tmp_path: Path) -> None:
    service = _load_service(tmp_path)
    records: list[dict] = []
    service["_emit_result"] = records.append

    class Context:
        def get_instrumentdetail(self, code: str) -> dict[str, int]:
            return {"FloatVolumn": 1234 if code == "920002.BJ" else 0, "TotalVolume": 9000}

    service["_serve_query"](Context(), {
        "method": "get_float_volumes", "args": [["920002.BJ", "600000.SH"]],
    })
    assert records[0]["error"] is None
    assert records[0]["result"] == {"920002.BJ": 1234}


def test_strict_bars_uses_unfilled_history_and_never_reads_one_by_one(tmp_path: Path) -> None:
    service = _load_service(tmp_path)
    calls: list[dict] = []
    records: list[dict] = []
    service["_emit_result"] = records.append

    class Context:
        def get_market_data_ex(self, *args: object, **kwargs: bool) -> dict:
            calls.append(kwargs)
            return {}

        def get_market_data(self, *args: object) -> None:
            pytest.fail("严格取数不得降级到单股接口")

    service["_serve_bars"](Context(), {"codes": ["000831.SZ"], "period": "1d", "strict": True})
    assert calls == [{"fill_data": False, "subscribe": False}]
    assert records[0]["bars_map"] == {} and records[0]["error"] is None


def test_intraday_request_owns_and_releases_only_its_live_subscription(tmp_path: Path) -> None:
    """同一合约续用原订阅号，历史或批量请求不占用名额。"""
    service = _load_service(tmp_path)
    moment = datetime(2026, 12, 21, 10, 30)
    clock = SimpleNamespace(strftime=moment.strftime, time=lambda: 100, monotonic=lambda: 100)
    service["time"] = clock
    service["_LIVE_MINUTE_LIMIT"] = 1
    service["_emit_result"] = lambda _record: None
    calls: list[tuple] = []

    class Context:
        def subscribe_quote(self, code: str, period: str, basis: str) -> int:
            calls.append(("subscribe", code, period, basis))
            return 7

        def unsubscribe_quote(self, subscription_id: int) -> None:
            calls.append(("unsubscribe", subscription_id))

        def get_market_data_ex(self, *args: object, **kwargs: bool) -> dict:
            assert kwargs == {"fill_data": False, "subscribe": False}
            return {}

    ctx = Context()
    request = {"codes": ["510300.SH"], "period": "1m", "dividend_type": "none", "strict": True}
    service["_serve_bars"](ctx, {**request, "live_day": "20261218"})
    service["_serve_bars"](ctx, {**request, "codes": ["510300.SH", "000300.SH"], "live_day": "20261221"})
    service["_serve_bars"](ctx, {**request, "live_day": "20261221"})
    service["_serve_bars"](ctx, {**request, "live_day": "20261221"})
    service["_serve_bars"](ctx, {**request, "codes": ["000300.SH"], "live_day": "20261221"})
    service["_release_live_minutes"](ctx, 100)
    assert calls == [("subscribe", "510300.SH", "1m", "none")]

    service["_release_live_minutes"](ctx, 1000)

    assert calls[-1] == ("unsubscribe", 7)
    assert not service["_STATE"]["live_minutes"]

    heartbeat: list[dict] = []
    service["_emit_control"] = heartbeat.append
    service["_read_request"] = lambda: None
    service["_native_gateway_tick"](ctx)

    assert heartbeat[-1]["minute_subscriptions"] == {
        "active": 0, "opened": 1, "released": 1, "at_limit": 1, "release_errors": 0, "idle_replaced": 0,
    }


def test_live_minute_cap_reclaims_only_idle_slots_and_lunch_releases_remaining(tmp_path: Path) -> None:
    """满额时保留正在刷新的页面，午休时释放仍在服务中的分钟订阅。"""
    service = _load_service(tmp_path)
    wall = datetime(2026, 12, 21, 11, 29)
    tick = 100.0
    service["time"] = SimpleNamespace(strftime=lambda fmt: wall.strftime(fmt), time=lambda: tick,
                                      monotonic=lambda: tick)
    service["_LIVE_MINUTE_LIMIT"] = 2
    service["_emit_control"] = lambda _row: None
    service["_read_request"] = lambda: None
    closed: list[int] = []
    opened: list[str] = []

    class Context:
        def subscribe_quote(self, code: str, period: str, basis: str) -> int:
            opened.append(code)
            return len(opened)

        def unsubscribe_quote(self, subscription: int) -> None:
            closed.append(subscription)

    ctx = Context()
    renew = service["_renew_live_minutes"]
    renew(ctx, "510300.SH", "20261221")
    renew(ctx, "000001.SZ", "20261221")
    tick = 112.0
    renew(ctx, "000001.SZ", "20261221")
    renew(ctx, "600036.SH", "20261221")

    assert opened == ["510300.SH", "000001.SZ", "600036.SH"]
    assert closed == [1]
    assert set(service["_STATE"]["live_minutes"]) == {"000001.SZ", "600036.SH"}

    wall = datetime(2026, 12, 21, 11, 30)
    service["_native_gateway_tick"](ctx)
    renew(ctx, "510300.SH", "20261221")
    assert closed == [1, 2, 3]
    assert not service["_STATE"]["live_minutes"]
    assert service["_STATE"]["live_minute_counts"]["idle_replaced"] == 1


def test_service_writes_result_packet(tmp_path):
    service = _load_service(tmp_path)
    service["init_loaded"](object())
    try:
        service["_write_result"]({"type": "query", "id": "1", "result": {"a": 1}})
        memory = _open_result(service)
        try:
            packet = read_packet(memory, RESULT_MEMORY_SIZE)
        finally:
            memory.close()
        assert packet == {"type": "query", "id": "1", "result": {"a": 1}}
    finally:
        service["stop"](None)


def test_service_rejects_oversize_result(tmp_path):
    service = _load_service(tmp_path)
    service["init_loaded"](object())
    try:
        service["_write_result"](
            {"type": "data", "id": "2", "data": "x" * (RESULT_MEMORY_SIZE + 1)})
        memory = _open_result(service)
        try:
            packet = read_packet(memory, RESULT_MEMORY_SIZE)
        finally:
            memory.close()
        assert packet is not None
        assert packet["type"] == "data"
        assert packet["id"] == "2"
        assert "缩小批次" in packet["error"]
    finally:
        service["stop"](None)


def test_service_keeps_result_sequence_monotonic(tmp_path):
    service = _load_service(tmp_path)
    memory = _open_result(service)
    try:
        # 模拟旧服务已发布一帧（序号 2），新服务应沿用而不是从 0 开始
        from client.services.qmt_shared_client import publish_body, HEADER_SIZE
        publish_body(memory, RESULT_MEMORY_SIZE,
                     b'{"type":"query","id":"old"}', 0)
        service["init_loaded"](object())
        try:
            service["_write_result"]({"type": "query", "id": "new", "result": {}})
            assert peek_sequence(memory, RESULT_MEMORY_SIZE) == 4
        finally:
            service["stop"](None)
    finally:
        memory.close()


def test_service_recovers_from_odd_result_header(tmp_path):
    service = _load_service(tmp_path)
    memory = _open_result(service)
    try:
        from client.services.qmt_shared_client import publish_body
        publish_body(memory, RESULT_MEMORY_SIZE,
                     b'{"type":"query","id":"old"}', 0)
        memory[:24] = HEADER_STRUCT.pack(REQUEST_MAGIC, 1, 3, 0, 0)
        service["init_loaded"](object())
        try:
            service["_write_result"]({"type": "query", "id": "new", "result": {}})
            assert peek_sequence(memory, RESULT_MEMORY_SIZE) == 4
        finally:
            service["stop"](None)
    finally:
        memory.close()


def test_ensure_output_retries_transient_failure(tmp_path):
    service = _load_service(tmp_path)
    real_open = open
    calls = {"count": 0}

    def flaky_open(path, mode="r", encoding=None):
        calls["count"] += 1
        if calls["count"] < 3:
            raise OSError("Foribdden FileIO")
        return real_open(path, mode, encoding=encoding)

    service["open"] = flaky_open
    try:
        assert service["_ensure_output"]() is True
        assert calls["count"] == 3
    finally:
        service["stop"](None)


def test_init_closes_mutex_when_output_fails(tmp_path: Path) -> None:
    service = _load_service(tmp_path)
    modes: list[str] = []

    def denied(path: str, mode: str, encoding: str) -> None:
        modes.append(mode)
        raise PermissionError("Foribdden FileIO")

    service["open"] = denied
    with pytest.raises(OSError, match="打开控制文件失败.*Foribdden FileIO"):
        service["init_loaded"](object())
    assert set(modes) == {"a"}
    assert service["_STATE"]["mutex"] is None
    assert service["_STATE"]["res_mem"] is None


def test_failed_ready_write_releases_service_resources(tmp_path: Path) -> None:
    service = _load_service(tmp_path)
    handle = (tmp_path / "control.jsonl").open("w", encoding="utf-8")
    handle.close()
    service["_STATE"]["data_fh"] = handle

    with pytest.raises(OSError, match="写控制文件失败"):
        service["init_loaded"](object())
    assert service["_STATE"]["data_fh"] is None
    assert service["_STATE"]["mutex"] is None
    assert service["_STATE"]["res_mem"] is None


def test_real_duplicate_instance_is_rejected_before_file_access(tmp_path: Path) -> None:
    """真实互斥量冲突仍然阻止第二个上下文启动。"""
    first = _load_service(tmp_path)
    second = _load_service(tmp_path)
    second["_REQUEST_MEMORY"] = first["_REQUEST_MEMORY"]
    first["init_loaded"](object())
    try:
        with pytest.raises(RuntimeError, match="已有实例在运行"):
            second["init_loaded"](object())
        assert second["_STATE"]["data_fh"] is None
        assert first["_STATE"]["mutex"] is not None
    finally:
        first["stop"](None)
