"""
行情实时 WebSocket 推送（spec 21）— /ws/market

Phase 1：后端短轮询数据源 → WS 转发，替换前端 30s 轮询。
- 订阅：{action: subscribe, topic, codes:[...]} / {action: unsubscribe, topic}
- 推送：{topic, code, data, ts}（报价每 1 秒、分时与日线每 3 秒检查更新）
- 心跳：每 HEARTBEAT_INTERVAL 秒 {type: ping}，客户端回 {action: pong}
- scan 主题：形态/扫描任务完成时 broadcast 全局广播（前端按 topic 过滤）
HTTP 轮询端点保留（前端 WS 不可用时回退），本模块不删既有接口。

纯逻辑（parse/handle/build/push_snapshot）可 TDD；WS 连接循环薄封装。
"""
import json
import threading
import time
from datetime import datetime
from typing import Callable, Optional, TYPE_CHECKING

from client.services.market_quote_time import BEIJING
from client.services.qmt_utils import DIVIDEND_TYPE
from client.services.readonly_intraday import read_intraday
from client.services.readonly_quotes import missing_quote, quote_reader, refresh_quote_status

if TYPE_CHECKING:
    from client.services.data_source import DataSource
    from flask import Flask
    from simple_websocket import Server

# /ws/market 是否已挂载（供系统体检 spec 53 读取）
_WS_REGISTERED = False

PUSH_INTERVAL = 3.0        # 图表推送周期（秒）
QUOTE_PUSH_INTERVAL = 1.0  # 报价推送周期（秒）
HEARTBEAT_INTERVAL = 30.0  # 心跳周期（秒）
_TOPIC_INTERVALS = {"quote": QUOTE_PUSH_INTERVAL, "intraday": PUSH_INTERVAL, "kline": PUSH_INTERVAL}

_connections: set = set()
_lock = threading.Lock()


# ── 纯逻辑（可测） ────────────────────────────────────


def parse_message(raw: Optional[str]) -> dict:
    """解析客户端消息 JSON；非法返回空 dict"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def handle_subscribe(subs: dict, msg: dict) -> dict:
    """处理 subscribe/unsubscribe，原地更新订阅表并返回

    subs: {topic: [codes, ...]}；subscribe 覆盖该 topic 的 codes。
    """
    action = msg.get("action")
    if action == "subscribe":
        topic = msg.get("topic")
        if topic:
            subs[topic] = [c for c in (msg.get("codes") or []) if c]
    elif action == "unsubscribe":
        subs.pop(msg.get("topic"), None)
    return subs


def build_payload(topic: str, code: str, data) -> dict:
    """构造推送消息结构 {topic, code, data, ts}"""
    return {"topic": topic, "code": code, "data": data,
            "ts": time.strftime("%H:%M:%S")}


def push_snapshot(src, subs: dict) -> list[dict]:
    """Phase 1：按订阅从数据源拉一次数据，构造推送 payloads

    quote → get_realtime_quote；intraday → get_intraday；kline → get_kline。
    拉取失败（数据源不支持/返回 None）跳过该股。scan 主题不拉数据源。
    """
    payloads: list[dict] = []
    for topic, codes in subs.items():
        if topic not in ("quote", "intraday", "kline"):
            continue
        for code in codes:
            data = None
            if topic == "quote":
                data = src.get_realtime_quote(code)
            elif topic == "intraday":
                # 分时图消费者需要完整字段，禁止命中仅价格的降采样 DB 缓存
                data = src.get_intraday(code, use_db_cache=False)
            elif topic == "kline":
                data = src.get_kline(code, "1d", 240, dividend_type=DIVIDEND_TYPE)
            if data is not None:
                payloads.append(build_payload(topic, code, data))
    return payloads


# ── 跨连接共享拉取（性能优化：多页面/多连接合并为一次 QMT 调用） ──────────
# QMT HTTP 桥接为单线程 tornado（spec 27 #19）：连接级各自拉取 = N 连接 × M 股
# 重复请求同一行情，且全部压向单线程队列。共享缓存 + 批量端点把
# "每连接每 3s 逐股拉" 降为 "每 3s（窗口内）全局只拉一次并广播"。

_MAX_SNAPSHOT_ITEMS = 256


class SharedSnapshotCache:
    """跨连接共享行情快照，报价和图表分别按各自的周期过期。

    线程安全；纯逻辑可测（ttl 可注入）。
    """

    def __init__(self, ttl: float = PUSH_INTERVAL, *, quote_ttl: Optional[float] = None) -> None:
        self._ttl = ttl
        self._quote_ttl = ttl if quote_ttl is None else quote_ttl
        self._data: dict[tuple[str, str], tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _ttl_for(self, topic: str) -> float:
        return self._quote_ttl if topic == "quote" else self._ttl

    def get(self, topic: str, code: str) -> Optional[object]:
        now = time.monotonic()
        with self._lock:
            item = self._data.get((topic, code))
            if item and now - item[0] < self._ttl_for(topic):
                return item[1]
            return None

    def put(self, topic: str, code: str, data: object) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[(topic, code)] = (now, data)
            if len(self._data) > _MAX_SNAPSHOT_ITEMS:
                for k in [k for k, (ts, _) in self._data.items()
                          if now - ts >= self._ttl_for(k[0])]:
                    self._data.pop(k, None)


_pull_lock = threading.Lock()
_shared_snapshot_cache = SharedSnapshotCache(quote_ttl=QUOTE_PUSH_INTERVAL)


def pull_with_shared_cache(src: "DataSource", subs: dict, cache: SharedSnapshotCache, *,
                           read_quotes: Callable[[list[str]], dict] | None = None,
                           read_minutes: Callable[[str], dict | None] | None = None) -> list[dict]:
    """共享版快照拉取：构造 payloads（无指纹过滤，指纹去重仍在外层 filter_changed）

    - quote：未命中代码一次性批量拉（src.get_realtime_quotes，一次 full_tick），
      数据源无批量接口时回退逐只 get_realtime_quote（兼容 mock/旧实现）；
    - intraday/kline：缓存优先，未命中才单只拉；
    - 多连接同刻到期时先到者拉取、后到者复用同一主题的快照。
    """
    payloads: list[dict] = []
    with _pull_lock:
        quote_subs = subs.get("quote") or []
        missing = [c for c in quote_subs if cache.get("quote", c) is None]
        if missing:
            got: dict = {}
            try:
                got = (read_quotes(missing) if read_quotes else src.get_realtime_quotes(missing)) or {}
            except AttributeError:
                got = {}
                for c in missing:
                    try:
                        got[c] = src.get_realtime_quote(c)
                    except Exception:  # noqa: BLE001 — 单股失败跳过
                        got[c] = None
            for c in missing:
                if got.get(c) is not None:
                    cache.put("quote", c, got[c])
        for c in quote_subs:
            data = cache.get("quote", c)
            if data is not None:
                payloads.append(build_payload("quote", c, refresh_quote_status(data) if read_quotes else data))

        for topic in ("intraday", "kline"):
            for code in subs.get(topic) or []:
                data = cache.get(topic, code)
                if data is None:
                    try:
                        if topic == "intraday":
                            data = read_minutes(code) if read_minutes else src.get_intraday(code, use_db_cache=False)
                        else:
                            data = src.get_kline(code, "1d", 240,
                                                 dividend_type=DIVIDEND_TYPE)
                    except Exception:  # noqa: BLE001
                        data = None
                    if data is not None:
                        cache.put(topic, code, data)
                if data is not None:
                    payloads.append(build_payload(topic, code, data))
    return payloads


def _read_socket_quotes(source: "DataSource", codes: list[str]) -> dict:
    """将逐标的不可用状态和报价走同一推送入口。"""
    batch = quote_reader.read(source, codes)
    return {**batch["data"], **{code: missing_quote(batch, code) for code in batch["missing_codes"]}}


def _intraday_notice(code: str, quality: dict) -> dict:
    """只向订阅方传递分时取证状态，不用缓存日期或系统日期代填交易日。"""
    state = quality.get("status", "missing")
    sources = quality.get("sources") or {}
    primary = sources.get("qmt_shared") or {}
    if state == "suspended":
        status = reason = "suspended"
    elif state == "missing":
        reason = primary.get("reason_code") or next(
            (s["reason_code"] for s in sources.values() if s.get("reason_code")), "intraday_missing")
        status = "missing" if reason in {
            "intraday_missing", "intraday_cache_stale", "intraday_trade_date_mismatch", "intraday_placeholder",
        } else "source_unavailable"
    else:
        status, reason = "source_unavailable", state
    notice = {
        "code": code, "status": status, "reason_code": reason,
        "trade_date": quality.get("trade_date") if state in {"missing", "suspended"} else None,
        "checked_at": quality.get("checked_at") or datetime.now(BEIJING).isoformat(timespec="milliseconds"),
    }
    if primary.get("latest_available_date"):
        notice["qmt_latest_available_date"] = primary["latest_available_date"]
    return notice


def _read_socket_intraday(source: "DataSource", code: str) -> dict:
    """无曲线时也发状态，与正常曲线共用缓存和去重，恢复同价快照仍须重发。"""
    try:
        data, quality = read_intraday(source, code)
    except Exception as error:
        reason = "source_timeout" if isinstance(error, TimeoutError) else "source_unavailable"
        return _intraday_notice(code, {"status": reason})
    return data if data is not None else _intraday_notice(code, quality)


def snapshot_fingerprint(data: object) -> str:
    """数据指纹（排除动态 ts 字段）：JSON 序列化排序 key

    收盘后分时/行情数据不再变化 → 指纹不变 → 后端跳过推送，前端不重绘。
    """
    if isinstance(data, dict) and "checked_at" in data:
        data = {key: value for key, value in data.items() if key != "checked_at"}
    return json.dumps(data, ensure_ascii=False, default=str, sort_keys=True)


def filter_changed(payloads: list[dict], last_fp: dict) -> tuple[list[dict], dict]:
    """按数据指纹过滤：无变化的推送跳过（收盘后静止）

    Args:
        payloads: push_snapshot 产出的全量推送
        last_fp: {(topic, code): fingerprint} 上次指纹表

    Returns:
        (需推送的 payloads, 更新后的指纹表)
    """
    to_send: list[dict] = []
    new_fp = dict(last_fp)
    for p in payloads:
        key = (p["topic"], p["code"])
        fp = snapshot_fingerprint(p["data"])
        if new_fp.get(key) != fp:
            to_send.append(p)
            new_fp[key] = fp
    return to_send, new_fp


def broadcast(msg: dict) -> None:
    """向所有活跃 WS 连接广播（scan 完成事件等），单连接失败跳过"""
    text = json.dumps(msg, ensure_ascii=False)
    with _lock:
        conns = list(_connections)
    for ws in conns:
        try:
            ws.send(text)
        except Exception:  # noqa: BLE001 — 单连接关闭/异常不阻断广播
            pass


# ── WS 连接循环 ──────────────────────────────────────


def register_ws(app: "Flask") -> None:
    """注册 /ws/market 路由到 Flask app（flask-sock）"""
    from flask_sock import Sock

    global _WS_REGISTERED
    _WS_REGISTERED = True      # 供系统体检（spec 53）读取挂载状态
    sock = Sock(app)

    @sock.route("/ws/market")
    def ws_market(ws: "Server") -> None:
        subs: dict = {}
        with _lock:
            _connections.add(ws)
        last_push: dict[str, float] = {}
        last_hb = time.monotonic() - HEARTBEAT_INTERVAL
        last_fp: dict = {}
        try:
            while True:
                try:
                    msg = ws.receive(timeout=1.0)
                except Exception:  # noqa: BLE001 — 连接关闭/异常结束循环
                    break
                if msg:
                    event = parse_message(msg)
                    topic = event.get("topic")
                    old_codes = subs.get(topic)
                    handle_subscribe(subs, event)
                    new_codes = subs.get(topic)
                    if isinstance(topic, str) and old_codes != new_codes:
                        last_push.pop(topic, None)
                        last_fp = {key: fp for key, fp in last_fp.items()
                                   if key[0] != topic or key[1] in (new_codes or [])}

                now = time.monotonic()
                for topic, interval in _TOPIC_INTERVALS.items():
                    codes = subs.get(topic)
                    if not codes or (topic in last_push and now - last_push[topic] < interval):
                        continue
                    last_push[topic] = now
                    try:
                        from client.services.data_source import DataSourceManager
                        src = DataSourceManager().get_active()
                        # 报价先发出，再读取到期的图表。新订阅立即取首条快照。
                        frames = pull_with_shared_cache(
                            src, {topic: codes}, _shared_snapshot_cache,
                            read_quotes=lambda symbols: _read_socket_quotes(src, symbols),
                            read_minutes=lambda code: _read_socket_intraday(src, code))
                    except Exception:
                        if topic != "intraday":
                            continue
                        frames = [build_payload(topic, code, _intraday_notice(code, {"status": "source_unavailable"}))
                                  for code in codes]
                    try:
                        to_send, next_fp = filter_changed(frames, last_fp)
                        for payload in to_send:
                            ws.send(json.dumps(payload, ensure_ascii=False))
                        last_fp = next_fp
                    except Exception:  # 未成功送达不能更新指纹，下一轮仍须重发。
                        continue
                if now - last_hb >= HEARTBEAT_INTERVAL:
                    try:
                        ws.send(json.dumps({"type": "ping"}))
                    except Exception:  # noqa: BLE001
                        break
                    last_hb = now
        finally:
            with _lock:
                _connections.discard(ws)
