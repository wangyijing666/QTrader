"""分级告警路由（spec 50）— 统一告警分级 / 渠道 / 聚合 / 去重抑制 / 统计

背景：各处各写各的告警（data_gap_alert 自己 print、task_registry 只 logger、
plan_monitor 直连飞书），且 `feishu.notify.broadcast_alert` 因缺 `import time`
抛 NameError 被调用点 `except: pass` 静默吞掉——「交易计划触发」的飞书推送
自上线起一直没发出去，却无人察觉。

本模块把告警收敛为一条链路：

    alert(level, title, message, source, key)
        → 指纹去重/抑制（同 key 在窗口内只推一次，累加次数）
        → 分级路由（INFO 攒批 / WARN+ 实时 / CRITICAL+ 升级 / FATAL 重试 3 次）
        → 通道（默认控制台，可显式注入外部通道）
        → 统计与最近记录（get_stats / recent）

设计取舍：**不做后台线程**。INFO 聚合由"下一次 alert 调用或显式 flush_info()"
触发（Flask 进程内已有调度器，后续可挂到健康检查）；这样行为确定、可测。

用法:
    from client.services.alert_router import AlertLevel, alert, flush_info
    alert(AlertLevel.WARN, "数据补充告警", "日K缺 2 个交易日", source="data_gap_alert",
          key="gap:2026-09-23")
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import deque
from datetime import datetime
from enum import IntEnum
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# 同指纹抑制窗口（秒）：与飞书既有通知 TTL 保持一致
DEDUP_WINDOW = 300.0
# INFO 聚合触发间隔（秒）：缓冲内最早一条超过该时长即触发汇总
INFO_FLUSH_INTERVAL = 1800.0
# FATAL 通道失败重试次数
FATAL_RETRIES = 3
# 最近告警保留条数
RECENT_MAX = 200
# 单条消息长度上限（防超长 webhook 被拒）
MESSAGE_MAX_CHARS = 1500
# 外部渠道投递失败后的待重推队列：TTL 与容量
# 场景：启动期告警比飞书通道就绪早约 1 秒（实测），此时推送必然落空——
# 入库待重推队列后，由 retry_pending()（服务启动完成后 / API 手动 / INFO 汇总时）补发。
PENDING_TTL = 600.0
PENDING_MAX = 20


class AlertLevel(IntEnum):
    """告警级别（数值越大越严重）"""

    INFO = 0
    WARN = 1
    CRITICAL = 2
    FATAL = 3

    @classmethod
    def parse(cls, value: Any) -> "AlertLevel":
        """宽松解析：接受 AlertLevel / int / 字符串（大小写不敏感）；非法回落 INFO"""
        if isinstance(value, AlertLevel):
            return value
        if isinstance(value, int):
            try:
                return cls(value)
            except ValueError:
                return cls.INFO
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                return cls.INFO
        return cls.INFO


# ── 状态（进程内，线程安全）──────────────────────────────────────

_state: dict[str, Any] = {
    "stats": {},          # 指纹 → {"level","title","count","first_ts","last_ts","pushed"}
    "recent": deque(maxlen=RECENT_MAX),
    "info_buffer": deque(),
    "pending": deque(maxlen=PENDING_MAX),   # 外部渠道投递失败的待重推
    "counters": {"sent": 0, "suppressed": 0, "failed": 0, "failed_total": 0,
                 "by_level": {}},
    "sinks": None,
}
_lock = threading.Lock()


def _blank_counters() -> dict[str, Any]:
    """counters 语义（务必区分两个 failed）：

    - `failed`       **当前**外部渠道投递失败、尚未成功重推的条数（= 积压）
    - `failed_total` 累计投递失败次数（只增，审计用）

    原实现只有一个只增不减的 `failed`，却被 system_health 当作"当前积压"：
    启动早期（飞书通道就绪前）的缺口告警必然失败一次 → 之后即使重推成功，
    体检仍永久 overall=error 并在每次重启推一条假 CRITICAL。
    """
    return {"sent": 0, "suppressed": 0, "failed": 0, "failed_total": 0, "retried": 0,
            "by_level": {lv.name.lower(): 0 for lv in AlertLevel}}


_state["counters"] = _blank_counters()


def reset() -> None:
    """清空全部状态（测试隔离用）"""
    with _lock:
        _state["stats"] = {}
        _state["recent"] = deque(maxlen=RECENT_MAX)
        _state["info_buffer"] = deque()
        _state["pending"] = deque(maxlen=PENDING_MAX)
        _state["counters"] = _blank_counters()


def _state_sinks() -> Optional[list]:
    with _lock:
        return _state.get("sinks")


def set_sinks(sinks: Optional[list[Callable[[str, str, AlertLevel], bool]]] = None) -> None:
    """注入**外部渠道**实现（测试用）；传 None 恢复仅本机记录

    注意：控制台/日志通道不在此列表内——它始终直接输出，不可被替换，
    以保证"无论外部渠道如何配置，告警都会留下日志"。
    """
    with _lock:
        _state["sinks"] = list(sinks) if sinks is not None else None


# ── 通道 ────────────────────────────────────────────────────────


def _log_console(title: str, message: str, level: AlertLevel) -> None:
    """控制台/日志通道（始终可用、不可替换）"""
    text = f"[ALERT:{level.name}] {title} | {message}"
    if level >= AlertLevel.CRITICAL:
        logger.error(text)
    elif level == AlertLevel.WARN:
        logger.warning(text)
    else:
        logger.info(text)


def _external_sinks() -> list[tuple[str, Callable[[str, str, AlertLevel], bool]]]:
    """返回显式注册的外部通道。默认只在本机记录。"""
    return [(f"sink{i}", fn) for i, fn in enumerate(_state_sinks() or [])]


def _truncate(text: str, limit: int = MESSAGE_MAX_CHARS) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（已截断，原 {len(text)} 字符）"


def _fingerprint(title: str, message: str, key: Optional[str]) -> str:
    if key:
        return hashlib.sha1(f"key:{key}".encode()).hexdigest()[:12]
    return hashlib.sha1(f"{title}|{message}".encode()).hexdigest()[:12]


def _now(now: Optional[float]) -> float:
    return time.time() if now is None else float(now)


# ── 路由 ────────────────────────────────────────────────────────


def _send(title: str, message: str, level: AlertLevel,
          force: bool = False) -> dict[str, bool]:
    """推送到外部渠道；`force=True` 时忽略级别门槛（INFO 汇总用）

    WARN+ 才实时推；FATAL 失败重试 FATAL_RETRIES 次。
    """
    text = _truncate(message)
    results: dict[str, bool] = {}
    if not force and level < AlertLevel.WARN:
        return results
    for name, sink in _external_sinks():
        attempts = FATAL_RETRIES if level >= AlertLevel.FATAL else 1
        ok = False
        for _ in range(attempts):
            try:
                ok = bool(sink(title, text, level))
            except Exception:  # noqa: BLE001
                logger.exception("[ALERT] 通道异常: %s", name)
                ok = False
            if ok:
                break
        results[name] = ok
    return results


def alert(level: Any, title: str, message: str = "", source: str = "",
          key: Optional[str] = None, now: Optional[float] = None) -> dict[str, Any]:
    """发出一条告警（分级路由 + 去重抑制 + 统计）；**绝不抛异常**

    Args:
        level: AlertLevel / 字符串 / int
        title: 标题（简短，用于日志与告警列表）
        message: 详情
        source: 产生来源（如 "data_gap_alert"/"task_registry"）
        key: 去重指纹；缺省用 title|message 的哈希
        now: 注入当前时间戳（测试用）

    Returns:
        {"level","title","source","fingerprint","sent","suppressed",
         "suppressed_count","channels"}
    """
    lv = AlertLevel.parse(level)
    ts = _now(now)
    fp = _fingerprint(title, message, key)

    with _lock:
        entry = _state["stats"].get(fp)
        if entry is None:
            entry = {"level": lv.name.lower(), "title": title, "source": source,
                     "count": 1, "first_ts": ts, "last_ts": ts,
                     "pushed": False, "last_push_ts": 0.0}
            _state["stats"][fp] = entry
            suppressed = False
        else:
            entry["count"] += 1
            entry["last_ts"] = ts
            last_push = entry.get("last_push_ts") or 0.0
            # 抑制窗口自**上次真正推送**起算
            suppressed = bool(entry["pushed"]) and (ts - last_push) < DEDUP_WINDOW
        entry_count = entry["count"]

    if suppressed:
        with _lock:
            c = _state["counters"]
            c["suppressed"] += 1
            c["by_level"][lv.name.lower()] = c["by_level"].get(lv.name.lower(), 0) + 1
            _state["recent"].append({
                "ts": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "level": lv.name.lower(), "title": title, "source": source,
                "fingerprint": fp, "suppressed": True, "count": entry_count,
            })
        return {"level": lv.name.lower(), "title": title, "source": source,
                "fingerprint": fp, "sent": False, "suppressed": True,
                "suppressed_count": entry_count, "channels": {}}

    if lv == AlertLevel.INFO:
        with _lock:
            _state["info_buffer"].append({
                "ts": ts, "title": title, "message": _truncate(message), "source": source,
            })
            c = _state["counters"]
            c["sent"] += 1
            c["by_level"]["info"] = c["by_level"].get("info", 0) + 1
            _state["recent"].append({
                "ts": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "level": "info", "title": title, "source": source,
                "fingerprint": fp, "suppressed": False, "count": entry_count,
            })
            _state["stats"][fp]["pushed"] = True
            _state["stats"][fp]["last_push_ts"] = ts
        # 控制台照打（INFO 也留在日志里），**不推外部渠道**
        _log_console(title, message, lv)
        with _lock:
            _state["stats"][fp]["pushed"] = True
            _state["stats"][fp]["last_push_ts"] = ts
        return {"level": "info", "title": title, "source": source, "fingerprint": fp,
                "sent": True, "suppressed": False, "suppressed_count": 0,
                "channels": {"console": True}}

    # 发 WARN+ 之前顺带把到期的 INFO 缓冲冲掉
    _maybe_flush_info(ts)

    _log_console(title, message, lv)
    channels = _send(title, message, lv)
    ok = not channels or any(channels.values())  # 仅本机运行时，写日志即完成本次告警
    channels["console"] = True           # 但返回值里标明控制台已输出
    if not ok:
        # 外部渠道失败 → 入待重推队列（启动早期通道未就绪的告警不会丢）
        with _lock:
            _state["pending"].append({
                "ts": ts, "title": title, "message": message, "level": lv, "fingerprint": fp,
            })
    with _lock:
        c = _state["counters"]
        if ok:
            c["sent"] += 1
            _state["stats"][fp]["pushed"] = True
            _state["stats"][fp]["last_push_ts"] = ts
        else:
            c["failed"] += 1
            c["failed_total"] = c.get("failed_total", 0) + 1
        c["by_level"][lv.name.lower()] = c["by_level"].get(lv.name.lower(), 0) + 1
        _state["recent"].append({
            "ts": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            "level": lv.name.lower(), "title": title, "source": source,
            "fingerprint": fp, "suppressed": False, "count": entry_count,
        })
    return {"level": lv.name.lower(), "title": title, "source": source,
            "fingerprint": fp, "sent": ok, "suppressed": False,
            "suppressed_count": 0, "channels": channels}


# ── INFO 聚合 ───────────────────────────────────────────────────


def _maybe_flush_info(now_ts: float) -> None:
    """缓冲最早一条超过 INFO_FLUSH_INTERVAL 时触发汇总（由 alert 顺带调用）"""
    with _lock:
        buf = _state["info_buffer"]
        if not buf:
            return
        oldest = buf[0]["ts"]
    if now_ts - oldest >= INFO_FLUSH_INTERVAL:
        flush_info(now=now_ts)


def flush_info(now: Optional[float] = None) -> dict[str, Any]:
    """把 INFO 缓冲汇总成一条推送并清空；无内容时不推送"""
    ts = _now(now)
    with _lock:
        items = list(_state["info_buffer"])
        _state["info_buffer"] = deque()
        suppressed_map = {fp: e["count"] for fp, e in _state["stats"].items()
                          if e["count"] > 0 and e["level"] == "info"}
    if not items:
        return {"flushed": 0, "sent": False}

    lines = []
    for it in items[-20:]:
        lines.append(f"- [{it['source'] or 'alert'}] {it['title']}")
    body = "\n".join(lines)
    if len(items) > 20:
        body += f"\n…（共 {len(items)} 条，此处只列最近 20 条）"
    extra = sum(suppressed_map.values())
    if extra:
        body += f"\n（另有 {extra} 条同指纹告警在抑制窗口内被合并）"

    channels = _send(f"INFO 汇总（{len(items)} 条）", body, AlertLevel.INFO, force=True)
    ok = not channels or any(channels.values())
    channels["console"] = True
    _log_console(f"INFO 汇总（{len(items)} 条）", body, AlertLevel.INFO)
    with _lock:
        _state["counters"]["sent"] += 1
        _state["recent"].append({
            "ts": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            "level": "info", "title": f"INFO 汇总（{len(items)} 条）", "source": "alert_router",
            "fingerprint": "-", "suppressed": False, "count": len(items),
        })
    return {"flushed": len(items), "sent": ok, "channels": channels}


# ── 查询 ────────────────────────────────────────────────────────


def retry_pending(now: Optional[float] = None) -> dict[str, Any]:
    """重推此前外部渠道投递失败的告警（TTL 内）

    调用时机：`POST /api/local/alerts/retry` /
    INFO 汇总前。过期条目直接丢弃并计数。

    Returns:
        {"retried": 尝试条数, "sent": 成功条数, "dropped": 过期丢弃条数}
    """
    ts = _now(now)
    with _lock:
        items = list(_state["pending"])
        _state["pending"] = deque(maxlen=PENDING_MAX)
    fresh, expired = [], []
    for it in items:
        (fresh if ts - it["ts"] <= PENDING_TTL else expired).append(it)

    sent = 0
    for it in fresh:
        channels = _send(it["title"], it["message"], it["level"])
        if any(channels.values()):
            sent += 1
            with _lock:
                e = _state["stats"].get(it["fingerprint"])
                if e is not None:
                    e["pushed"] = True
                    e["last_push_ts"] = ts
        else:
            with _lock:      # 仍失败 → 留在队列里下次再试
                _state["pending"].append(it)
    with _lock:
        c = _state["counters"]
        c["retried"] = c.get("retried", 0) + len(fresh)
        c["sent"] += sent
        # 重推成功 → 积压回补（`failed` 是"当前积压"而非累计值；累计看 failed_total）。
        # 不回补的话，一次启动期失败会让体检永久 error（见 _blank_counters 注释）。
        if sent:
            c["failed"] = max(0, int(c.get("failed") or 0) - sent)
        if expired:
            c["failed"] += 0     # 过期不再计失败（已在上次失败时计过）
    return {"retried": len(fresh), "sent": sent, "dropped": len(expired)}


def get_stats() -> dict[str, Any]:
    """统计：计数 + INFO 缓冲 + 指纹表摘要"""
    with _lock:
        counters = {k: (dict(v) if isinstance(v, dict) else v)
                    for k, v in _state["counters"].items()}
        buf_len = len(_state["info_buffer"])
        fps = [{"fingerprint": fp, "level": e["level"], "title": e["title"],
                "count": e["count"], "pushed": e["pushed"]}
               for fp, e in _state["stats"].items()]
        fps.sort(key=lambda x: -x["count"])
        pending = [{"ts": datetime.fromtimestamp(it["ts"]).strftime("%Y-%m-%d %H:%M:%S"),
                    "level": it["level"].name.lower(), "title": it["title"]}
                   for it in _state["pending"]]
    return {"counters": counters, "info_buffer": buf_len,
            "pending": pending, "fingerprints": fps[:50]}


def recent(limit: int = 50) -> list[dict[str, Any]]:
    """最近告警（倒序）"""
    with _lock:
        items = list(_state["recent"])
    if limit <= 0:
        return []
    return list(reversed(items))[:limit]
