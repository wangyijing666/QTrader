"""
测试行情实时 WebSocket 推送纯逻辑（spec 21）— market_ws

契约：
- parse_message：客户端消息 JSON 解析，非法返回空 dict
- handle_subscribe：subscribe 更新订阅表 / unsubscribe 移除
- build_payload：{topic, code, data, ts} 结构
- push_snapshot：按订阅从数据源拉数据构造 payloads（quote/intraday/kline），
  返回 None 跳过，scan 主题不拉数据源
WS 主题调度使用可控时钟验证；网络传输由端到端验证。
"""
import pytest
pytestmark = pytest.mark.unit

import json
from datetime import datetime, timedelta
from typing import Any

from flask import Flask
from flask_sock import Sock
from unittest.mock import MagicMock, patch

from client.services import market_ws


class TestParseMessage:
    """客户端消息解析"""

    def test_valid_json(self):
        msg = json.dumps({"action": "subscribe", "topic": "quote", "codes": ["600519.SH"]})
        assert market_ws.parse_message(msg)["action"] == "subscribe"

    def test_invalid_json_returns_empty(self):
        assert market_ws.parse_message("not-json{{") == {}
        assert market_ws.parse_message("") == {}
        assert market_ws.parse_message(None) == {}

    def test_non_dict_returns_empty(self):
        assert market_ws.parse_message("[1,2,3]") == {}


class TestHandleSubscribe:
    """订阅表更新"""

    def test_subscribe_quote(self):
        subs = {}
        market_ws.handle_subscribe(subs, {"action": "subscribe", "topic": "quote",
                                          "codes": ["600519.SH", "601318.SH"]})
        assert subs == {"quote": ["600519.SH", "601318.SH"]}

    def test_subscribe_overwrites_same_topic(self):
        subs = {"intraday": ["600519.SH"]}
        market_ws.handle_subscribe(subs, {"action": "subscribe", "topic": "intraday",
                                          "codes": ["000001.SZ"]})
        assert subs["intraday"] == ["000001.SZ"]

    def test_subscribe_filters_empty_codes(self):
        subs = {}
        market_ws.handle_subscribe(subs, {"action": "subscribe", "topic": "quote", "codes": []})
        assert subs["quote"] == []

    def test_unsubscribe_removes_topic(self):
        subs = {"quote": ["600519.SH"], "intraday": ["000001.SZ"]}
        market_ws.handle_subscribe(subs, {"action": "unsubscribe", "topic": "quote"})
        assert subs == {"intraday": ["000001.SZ"]}

    def test_unknown_action_ignored(self):
        subs = {}
        market_ws.handle_subscribe(subs, {"action": "other"})
        assert subs == {}


class TestBuildPayload:
    """推送结构"""

    def test_structure(self):
        p = market_ws.build_payload("quote", "600519.SH", {"lastPrice": 1700.0})
        assert p["topic"] == "quote"
        assert p["code"] == "600519.SH"
        assert p["data"] == {"lastPrice": 1700.0}
        assert "ts" in p


class TestPushSnapshot:
    """按订阅拉数据源构造推送"""

    def _src(self):
        src = MagicMock()
        src.get_realtime_quote.return_value = {"lastPrice": 1700.0}
        src.get_intraday.return_value = {"code": "600519.SH", "times": [], "prices": []}
        src.get_kline.return_value = {"code": "600519.SH", "close": []}
        return src

    def test_quote_intraday_kline(self):
        src = self._src()
        subs = {"quote": ["600519.SH"], "intraday": ["000001.SZ"], "kline": ["601318.SH"]}
        payloads = market_ws.push_snapshot(src, subs)
        topics = [p["topic"] for p in payloads]
        assert topics == ["quote", "intraday", "kline"]

    def test_none_result_skipped(self):
        src = self._src()
        src.get_realtime_quote.return_value = None  # 数据源不支持
        payloads = market_ws.push_snapshot(src, {"quote": ["600519.SH"]})
        assert payloads == []

    def test_scan_topic_not_pulled(self):
        src = self._src()
        payloads = market_ws.push_snapshot(src, {"scan": ["__unused__"]})
        assert payloads == []
        src.get_realtime_quote.assert_not_called()

    def test_empty_subs(self):
        assert market_ws.push_snapshot(MagicMock(), {}) == []


class TestDedup:
    """数据指纹去重：无变化不推送（收盘后分时静止不重绘）"""

    def test_same_data_same_fingerprint(self):
        """相同数据指纹一致（data 层不含 ts 动态字段）"""
        d1 = {"pre_close": 1343.0, "prices": [1, 2, 3]}
        d2 = {"prices": [1, 2, 3], "pre_close": 1343.0}
        assert market_ws.snapshot_fingerprint(d1) == market_ws.snapshot_fingerprint(d2)

    def test_unchanged_skipped(self):
        """指纹相同 → 第二次不推送"""
        payloads = [{"topic": "intraday", "code": "600519.SH", "data": {"p": 1}}]
        to_send, fp = market_ws.filter_changed(payloads, {})
        assert len(to_send) == 1
        to_send2, _ = market_ws.filter_changed(payloads, fp)
        assert to_send2 == []

    def test_changed_sent_and_fp_updated(self):
        """数据变化 → 推送并更新指纹"""
        p1 = [{"topic": "intraday", "code": "600519.SH", "data": {"p": 1}}]
        _, fp = market_ws.filter_changed(p1, {})
        p2 = [{"topic": "intraday", "code": "600519.SH", "data": {"p": 2}}]
        to_send, fp2 = market_ws.filter_changed(p2, fp)
        assert len(to_send) == 1
        assert fp2[("intraday", "600519.SH")] != fp.get(("intraday", "600519.SH"))

    def test_new_code_always_sent(self):
        """新订阅的代码首次必推"""
        payloads = [
            {"topic": "quote", "code": "600519.SH", "data": {"p": 1}},
            {"topic": "quote", "code": "601318.SH", "data": {"p": 40}},
        ]
        to_send, fp = market_ws.filter_changed(payloads, {})
        assert len(to_send) == 2
        assert len(fp) == 2

    def test_mixed_send_skip(self):
        """混合：一个变化一个不变 → 只推变化的"""
        base = [
            {"topic": "intraday", "code": "600519.SH", "data": {"p": 1}},
            {"topic": "quote", "code": "000001.SZ", "data": {"p": 10}},
        ]
        _, fp = market_ws.filter_changed(base, {})
        changed = [
            {"topic": "intraday", "code": "600519.SH", "data": {"p": 1}},      # 不变
            {"topic": "quote", "code": "000001.SZ", "data": {"p": 10.5}},      # 变
        ]
        to_send, _ = market_ws.filter_changed(changed, fp)
        assert [p["code"] for p in to_send] == ["000001.SZ"]


class TestPullWithSharedCache:
    """共享快照拉取（性能优化：跨连接复用 + quote 批量）"""

    def _src_batch(self):
        src = MagicMock()
        src.get_realtime_quotes.return_value = {
            "600519.SH": {"lastPrice": 1700.0},
            "000001.SZ": {"lastPrice": 10.0},
        }
        return src

    def test_quote_uses_batch_once(self):
        """quote 多只代码 → get_realtime_quotes 一次批量调用；payload 全量构造"""
        src = self._src_batch()
        cache = market_ws.SharedSnapshotCache(ttl=60)
        subs = {"quote": ["600519.SH", "000001.SZ"]}
        payloads = market_ws.pull_with_shared_cache(src, subs, cache)
        assert [p["code"] for p in payloads] == ["600519.SH", "000001.SZ"]
        src.get_realtime_quotes.assert_called_once_with(["600519.SH", "000001.SZ"])
        # 缓存已填充 → 下一轮不再拉数据源
        src.reset_mock()
        market_ws.pull_with_shared_cache(src, subs, cache)
        src.get_realtime_quotes.assert_not_called()

    def test_cache_hit_skips_source(self):
        """预填缓存后再次拉取：不触发任何数据源调用"""
        src = self._src_batch()
        cache = market_ws.SharedSnapshotCache(ttl=60)
        cache.put("quote", "600519.SH", {"lastPrice": 1700.0})
        payloads = market_ws.pull_with_shared_cache(src, {"quote": ["600519.SH"]}, cache)
        assert len(payloads) == 1
        src.get_realtime_quotes.assert_not_called()
        src.get_realtime_quote.assert_not_called()

    def test_fallback_single_quote_when_no_batch_api(self):
        """数据源无 get_realtime_quotes（旧实现/mock）→ 回退逐只拉取"""
        src = MagicMock()
        del src.get_realtime_quotes  # 模拟旧数据源无批量端点
        src.get_realtime_quote.side_effect = lambda c: {"lastPrice": 1700.0}
        cache = market_ws.SharedSnapshotCache(ttl=60)
        payloads = market_ws.pull_with_shared_cache(src, {"quote": ["600519.SH"]}, cache)
        assert len(payloads) == 1
        src.get_realtime_quote.assert_called_once_with("600519.SH")

    def test_intraday_cached_preferred(self):
        """intraday 命中共享缓存 → 不调用数据源"""
        src = MagicMock()
        src.get_intraday.return_value = {"code": "600519.SH", "times": [], "prices": []}
        cache = market_ws.SharedSnapshotCache(ttl=60)
        cache.put("intraday", "600519.SH", {"code": "600519.SH", "p": 1})
        payloads = market_ws.pull_with_shared_cache(src, {"intraday": ["600519.SH"]}, cache)
        assert len(payloads) == 1
        src.get_intraday.assert_not_called()

    def test_ttl_expiry_repulls(self):
        """缓存过期 → 重新拉取"""
        src = self._src_batch()
        cache = market_ws.SharedSnapshotCache(ttl=0.01)
        market_ws.pull_with_shared_cache(src, {"quote": ["600519.SH"]}, cache)
        import time as _t
        _t.sleep(0.02)
        src.reset_mock()
        market_ws.pull_with_shared_cache(src, {"quote": ["600519.SH"]}, cache)
        src.get_realtime_quotes.assert_called_once()

    def test_scan_topic_not_pulled(self):
        """scan 主题不进共享拉取（无数据源调用）"""
        src = MagicMock()
        payloads = market_ws.pull_with_shared_cache(src, {"scan": ["__unused__"]},
                                                    market_ws.SharedSnapshotCache())
        assert payloads == []
        src.assert_not_called()


def test_quote_subscribes_immediately_and_sends_before_due_chart() -> None:
    code = "600519.SH"
    app = Flask(__name__)
    ws = MagicMock()
    ws.receive.side_effect = [
        json.dumps({"action": "subscribe", "topic": topic, "codes": [code]})
        for topic in ("intraday", "quote")
    ] + [None, None, ConnectionError()]
    calls: list[tuple[str, str]] = []

    def pull(src: object, subs: dict, cache: market_ws.SharedSnapshotCache, **callbacks: object) -> list[dict]:
        topic = next(iter(subs))
        calls.append(("pull", topic))
        return [market_ws.build_payload(topic, code, {"snapshot": len(calls)})]

    def send(raw: str) -> None:
        topic = json.loads(raw).get("topic")
        if topic:
            calls.append(("send", topic))

    ws.send.side_effect = send
    with patch.object(Sock, "route") as route:
        market_ws.register_ws(app)
        handler = route.return_value.call_args.args[0]

    with (patch("client.services.data_source.DataSourceManager"),
          patch.object(market_ws, "pull_with_shared_cache", side_effect=pull),
          patch.object(market_ws.time, "monotonic", side_effect=[100, 100, 100.05, 101.2, 103.2])):
        handler(ws)

    assert calls == [
        ("pull", "intraday"), ("send", "intraday"),
        ("pull", "quote"), ("send", "quote"),
        ("pull", "quote"), ("send", "quote"),
        ("pull", "quote"), ("send", "quote"),
        ("pull", "intraday"), ("send", "intraday"),
    ]


def _minute_frames(readings: list[Any], codes: tuple[str, ...] = ("600519.SH",),
                   source_error: Exception | None = None, *, fail_first_send: bool = False) -> list[dict[str, Any]]:
    """以隔离的时钟和行情源驱动真实订阅循环，不启动服务。"""
    ws = MagicMock()
    if fail_first_send:
        ws.send.side_effect = [ConnectionError("发送失败"), None, None, None]
    ws.receive.side_effect = [
        json.dumps({"action": "subscribe", "topic": "intraday", "codes": codes}),
        *([None] * (len(readings) // len(codes) - 1)), ConnectionError(),
    ]
    with patch.object(Sock, "route") as route:
        market_ws.register_ws(Flask(__name__))
        handler = route.return_value.call_args.args[0]
    clock = MagicMock()
    clock.monotonic.side_effect = (100 + i * 4 for i in range(100))
    clock.strftime.return_value = "10:00:00"
    with (patch("client.services.data_source.DataSourceManager", side_effect=source_error),
          patch.object(market_ws, "_shared_snapshot_cache", market_ws.SharedSnapshotCache(ttl=0)),
          patch.object(market_ws, "read_intraday", side_effect=readings),
          patch.object(market_ws, "time", clock)):
        handler(ws)
    messages = [json.loads(call.args[0]) for call in ws.send.call_args_list]
    return [message for message in messages if message.get("topic") == "intraday"]


def test_分时故障去重且原曲线恢复仍推送完整帧() -> None:
    code = "600519.SH"
    chart = {"code": code, "trade_date": "20261218", "times": ["0931"], "prices": [12.0],
             "volumes": [1], "avg_prices": [12.0], "amounts": [1200]}
    missing = {"status": "missing", "trade_date": "2026-12-18", "checked_at": "2026-12-18T09:32:00+08:00",
               "sources": {"qmt_shared": {"status": "source_unavailable", "reason_code": "source_timeout"}}}

    frames = _minute_frames([(chart, {}), (None, missing),
                             (None, {**missing, "checked_at": "2026-12-18T09:32:03+08:00"}),
                             (chart, {}), (chart, {})])

    assert len(frames) == 3 and all(item["code"] == code for item in frames)
    assert frames[0]["data"] == frames[2]["data"] == chart
    assert frames[1]["data"] == {"code": code, "trade_date": "2026-12-18", "status": "source_unavailable",
                                "reason_code": "source_timeout", "checked_at": missing["checked_at"]}


def test_分时缺失换日与确证停牌分别推送_不构造空曲线() -> None:
    first = {"status": "missing", "trade_date": "2026-12-17"}
    second = {**first, "trade_date": "2026-12-18"}
    halted = {**second, "status": "suspended"}

    frames = _minute_frames([(None, entry) for entry in (first, first, second, halted, halted)])

    assert [(m["data"]["trade_date"], m["data"]["status"], m["data"]["reason_code"]) for m in frames] == [
        ("2026-12-17", "missing", "intraday_missing"), ("2026-12-18", "missing", "intraday_missing"),
        ("2026-12-18", "suspended", "suspended"),
    ]
    for message in frames:
        data = message["data"]
        assert data["code"] == message["code"] and "times" not in data and "prices" not in data
        assert datetime.fromisoformat(data["checked_at"]).utcoffset() == timedelta(hours=8)


@pytest.mark.parametrize(("actual", "reason"), [
    ("2026-12-17", "intraday_cache_stale"), ("2026-12-21", "intraday_trade_date_mismatch"),
])
def test_分时只把缓存日期作为缺口说明(actual: str, reason: str) -> None:
    quality = {"status": "missing", "trade_date": "2026-12-18",
               "sources": {"qmt_shared": {"reason_code": reason, "latest_available_date": actual}}}

    frames = _minute_frames([(None, quality)])

    assert len(frames) == 1
    data = frames[0]["data"]
    assert data["status"] == "missing" and data["reason_code"] == reason
    assert data["trade_date"] == "2026-12-18" and data["qmt_latest_available_date"] == actual


def test_分时异常不泄露内部错误也不影响其他标的() -> None:
    codes = ("600519.SH", "000001.SZ")
    chart = {"code": codes[1], "trade_date": "20261218", "times": ["0931"], "prices": [12.0]}
    unknown = {"status": "calendar_unavailable", "trade_date": "2026-12-18"}

    frames = _minute_frames([TimeoutError("internal"), (chart, {}), (None, unknown), (chart, {})], codes)

    assert [item["code"] for item in frames] == [codes[0], codes[1], codes[0]]
    assert frames[1]["data"] == chart and "internal" not in str(frames)
    assert [frames[i]["data"]["reason_code"] for i in (0, 2)] == ["source_timeout", "calendar_unavailable"]
    assert all(frames[i]["data"]["trade_date"] is None and frames[i]["data"]["status"] == "source_unavailable"
               for i in (0, 2))


def test_取数入口失效仍给每只分时发送一次不可用状态() -> None:
    codes = ("600519.SH", "000001.SZ")

    frames = _minute_frames([None] * 4, codes, source_error=ConnectionError("internal"))

    assert [item["code"] for item in frames] == list(codes)
    assert all(item["data"]["status"] == "source_unavailable" and item["data"]["trade_date"] is None
               for item in frames)
    assert "internal" not in str(frames)


def test_分时状态发送失败后下轮重试_已送达后停止重复() -> None:
    missing = {"status": "missing", "trade_date": "2026-12-18", "sources": {
        "qmt_shared": {"status": "missing"}, "tencent": {"reason_code": "source_timeout"},
    }}

    attempts = _minute_frames([(None, missing)] * 3, fail_first_send=True)

    assert len(attempts) == 2
    assert all(frame["data"]["reason_code"] == "source_timeout" for frame in attempts)
    assert all(frame["data"]["status"] == "source_unavailable" for frame in attempts)


class TestBroadcastAndNotify:
    """广播与 scan 完成通知"""

    def test_broadcast_skips_closed_connection(self):
        ws = MagicMock()
        ws.send.side_effect = Exception("closed")
        with patch.object(market_ws, "_connections", new={ws}):
            # 不应抛异常
            market_ws.broadcast({"topic": "scan", "status": "done"})
        ws.send.assert_called_once()


class TestSharedSnapshotCache:
    def test_quote_expires_before_intraday_snapshot(self) -> None:
        code = "600519.SH"
        cache = market_ws.SharedSnapshotCache(ttl=3, quote_ttl=1)
        with patch.object(market_ws.time, "monotonic", return_value=10):
            cache.put("quote", code, {"last_price": 1402.3})
            cache.put("intraday", code, {"times": ["1500"]})

        with patch.object(market_ws.time, "monotonic", return_value=11.1):
            assert cache.get("quote", code) is None
            assert cache.get("intraday", code) == {"times": ["1500"]}

    """共享快照缓存单元测试"""

    def test_cache_basic_put_get(self):
        """缓存基础存取"""
        cache = market_ws.SharedSnapshotCache(ttl=60)
        cache.put("quote", "600519.SH", {"price": 100.0})
        data = cache.get("quote", "600519.SH")
        assert data == {"price": 100.0}

    def test_cache_miss_returns_none(self):
        """缓存未命中返回 None"""
        cache = market_ws.SharedSnapshotCache(ttl=60)
        assert cache.get("quote", "600519.SH") is None

    def test_cache_expires(self):
        """缓存过期后返回 None"""
        cache = market_ws.SharedSnapshotCache(ttl=0.01)
        cache.put("quote", "600519.SH", {"price": 100.0})
        import time as _t
        _t.sleep(0.02)
        assert cache.get("quote", "600519.SH") is None

    def test_cache_different_topics(self):
        """不同 topic 独立缓存"""
        cache = market_ws.SharedSnapshotCache(ttl=60)
        cache.put("quote", "600519.SH", {"price": 100.0})
        cache.put("intraday", "600519.SH", {"times": []})
        assert cache.get("quote", "600519.SH")["price"] == 100.0
        assert cache.get("intraday", "600519.SH")["times"] == []

    def test_cache_eviction(self):
        """缓存条目超限时清理过期条目"""
        cache = market_ws.SharedSnapshotCache(ttl=0.01)
        # 填充超过 _MAX_SNAPSHOT_ITEMS 限制
        for i in range(260):
            cache.put("quote", f"code{i}", {"price": float(i)})
        import time as _t
        _t.sleep(0.02)
        # 新增一个触发清理
        cache.put("quote", "new_code", {"price": 999.0})
        # 旧条目应已过期
        assert cache.get("quote", "code0") is None

    def test_cache_thread_safety(self):
        """多线程并发访问不崩溃"""
        import threading
        cache = market_ws.SharedSnapshotCache(ttl=60)
        errors = []

        def writer():
            try:
                for i in range(100):
                    cache.put("quote", f"code{i}", {"price": float(i)})
            except Exception as e:
                errors.append(e)

        def reader():
            try:
                for i in range(100):
                    cache.get("quote", f"code{i}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=writer) for _ in range(3)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
