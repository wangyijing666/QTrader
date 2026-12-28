"""交易计划盘中提醒：只执行有效版本的明确阈值；旧解析器保留供历史调用。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from pymysql.err import IntegrityError, OperationalError

from client.services.data_source import DataSourceManager
from client.services.db_pool import execute_query, get_connection
from client.services.market_quote_time import BEIJING as _BEIJING, LIVE_AGE as _MAX_AGE, live_qmt_price, trading_segment
from client.services.market_quote_time import TRADING_SESSIONS as TRADING_SESSIONS
from client.services.plan_conditions import PLAN_GROUP_LABELS, confirmed_conditions, price_matches
from client.services.trade_plan import ensure_plan_schema, plan_now, reconcile_plan_status, using_plan_account
from client.services.trading_calendar import get_calendar

logger = logging.getLogger(__name__)

# 持仓读数每轮核验；仅对账写入节流。
RECONCILE_INTERVAL_S = 300


# ── 类型定义 ──────────────────────────────────────────────────

class Trigger(TypedDict):
    """触发条件结构"""
    type: str
    label: str
    direction: str
    price: float
    text: str
    action: str
    has_indicator: bool


class PlanAlert(TypedDict):
    """交易计划触发告警"""
    alert_id: str
    stock_code: str
    stock_name: str
    trigger_type: str
    label: str
    trigger_text: str
    price: float
    last_price: float
    plan_action: str
    plan_version_id: int
    condition_id: str
    quote_evidence: list[dict[str, str]]
    fired_at: NotRequired[str]  # 写入成功后才有触发时间


# ── 触发条件解析 ──────────────────────────────────────────────

_ABOVE_WORDS = frozenset(("反弹至", "站上", "突破", "涨至", "上穿", "超过",
                          "达到", "站稳", "冲上", "回升至", "回到",
                          # 实测补充（55-SPEC 复盘时发现）：真实 AI 计划常用这些措辞，
                          # 缺了它们会导致 parse_plan_triggers 返回 0 个条件 →
                          # 价格触发监控（29-SPEC）对真实计划实际上是"盲"的
                          "反抽至", "反抽到", "反弹到", "涨到", "拉至", "冲至", "上摸",
                          "上行至", "反抽到"))
_BELOW_WORDS = frozenset(("跌破", "跌至", "跌到", "低于", "下穿", "回踩",
                          "破位", "失守", "触及", "回落至", "下行至",
                          "跌穿", "下破", "下探",
                          # 实测补充（同上）：如"低开破30.3"
                          "低开破", "开盘破", "有效破", "下破位"))
_INDICATOR_WORDS = (
    "EMA", "SMA", "MA5", "MA10", "MA20", "MA60", "MACD",
    "BOLL", "布林", "RSI", "KDJ", "金叉", "死叉",
    "阳包阴", "阴包阳", "放量", "缩量", "前高", "前低",
)

_DIRECTION_PRICE_RE = re.compile(
    r"(" + "|".join(sorted(_ABOVE_WORDS | _BELOW_WORDS, key=len, reverse=True))
    + r")\s*(\d+(?:\.\d+)?)")
_PRICE_YUAN_RE = re.compile(r"(?:即|约|到|至|在)\s*(\d+(?:\.\d+)?)\s*元")
_ANY_PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)")

MAX_PRICE = 3000.0  # A 股个股价格合理上界
# 实测修正（55-SPEC 复盘时发现）：原值 1000.0 会把**高价股**的触发条件整条过滤掉——
# 贵州茅台（约 1500 元）这类计划里的"跌破 1500 止损"会被判为"数字不合理"而丢弃，
# 于是价格触发监控对它实际上是哑的。A 股历史最高价约 2600 元，取 3000 仍能过滤
# "3 成仓位/300 股/15000" 之类的非价格数字。
_BLOCK_LABEL = (("take_profit", "止盈"), ("stop_loss", "止损"), ("add_plan", "加仓"))


def parse_plan_triggers(plan_json_text: str) -> list[Trigger]:
    """plan_json（28-spec 落库字段）→ list[Trigger]

    Trigger = {type, label, direction, price, text, action, has_indicator}
    """
    try:
        data = json.loads(plan_json_text or "")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    out = []
    for key, label in _BLOCK_LABEL:
        block = data.get(key)
        # LLM 可能把数组序列化为字符串，先尝试解析
        if isinstance(block, str):
            try:
                block = json.loads(block)
            except (json.JSONDecodeError, TypeError):
                block = None
        if not isinstance(block, list):
            continue
        for item in block:
            # 字符串元素归一化为 {condition: item} 对象
            if isinstance(item, str):
                item = {"condition": item, "action": ""}
            trig = _parse_item(key, label, item)
            if trig is not None:
                out.append(trig)
    return out


def _parse_item(ttype: str, label: str, item: Any) -> Trigger | None:
    if not isinstance(item, dict):
        return None
    text = str(item.get("condition") or "").strip()
    if not text:
        return None
    action = str(item.get("action") or "").strip()

    # 1) 结构化字段优先（LLM 输出 price/direction 时直接用）
    raw_price, direction = item.get("price"), item.get("direction")
    if isinstance(raw_price, (int, float)) and isinstance(direction, str) \
            and direction in ("above", "below"):
        price = float(raw_price)
        if 0 < price <= MAX_PRICE:
            return _make(ttype, label, direction, price, text, action)

    # 2) 文本解析（方向词 + 紧跟价格 → "即 X 元" → 通用数字兜底）
    direction, price = _parse_text(text)
    if direction is None or price is None:
        return None
    return _make(ttype, label, direction, price, text, action)


def _parse_text(text: str) -> tuple[str | None, float | None]:
    m = _DIRECTION_PRICE_RE.search(text)
    if m:
        word, price_s = m.group(1), m.group(2)
        price = float(price_s)
        if 0 < price <= MAX_PRICE:
            return ("above" if word in _ABOVE_WORDS else "below"), price
    m2 = _PRICE_YUAN_RE.search(text)
    if m2:
        price = float(m2.group(1))
        if 0 < price <= MAX_PRICE:
            return _infer_direction(text), price
    for num in _ANY_PRICE_RE.finditer(text):
        price = float(num.group(1))
        if not (0 < price <= MAX_PRICE):
            continue
        if "%" in text[num.start():num.end() + 1]:  # 紧邻 %（百分比）不取
            continue
        return _infer_direction(text), price
    return None, None


def _infer_direction(text: str) -> str | None:
    found = [w for w in _ABOVE_WORDS | _BELOW_WORDS if w in text]
    if not found:
        return None
    best = min(found, key=text.find)
    return "above" if best in _ABOVE_WORDS else "below"


def _make(ttype: str, label: str, direction: str, price: float,
          text: str, action: str) -> Trigger:
    return {
        "type": ttype, "label": label, "direction": direction,
        "price": round(price, 2), "text": text, "action": action,
        "has_indicator": any(w in text for w in _INDICATOR_WORDS),
    }


# ── 107-SPEC 盘中提醒 ──

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

_ALERT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS plan_alert_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    alert_id VARCHAR(80) NOT NULL,
    stock_code VARCHAR(20) NOT NULL,
    plan_date DATE NOT NULL,
    trigger_type VARCHAR(20) NOT NULL,
    trigger_text TEXT,
    trigger_price DECIMAL(10,2),
    last_price DECIMAL(10,2),
    plan_action VARCHAR(20),
    plan_confidence INT,
    fired_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    status VARCHAR(20) DEFAULT 'fired',
    UNIQUE KEY idx_alert_id (alert_id),
    KEY idx_alert_fired (fired_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划触发告警日志'
"""

_ALERT_COLUMNS = {
    "stock_name": "VARCHAR(50) DEFAULT ''",
    "plan_version_id": "BIGINT UNSIGNED DEFAULT NULL",
    "condition_id": "VARCHAR(32) DEFAULT NULL",
    "quote_evidence": "JSON DEFAULT NULL",
}


def ensure_alert_schema() -> None:
    """增量补齐版本与报价证据字段，保留原有提醒记录。"""
    global _SCHEMA_READY
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(_ALERT_TABLE_SQL)
                cur.execute("SHOW COLUMNS FROM plan_alert_log")
                columns = {row[0]: row for row in cur.fetchall()}
                for name, definition in _ALERT_COLUMNS.items():
                    if name not in columns:
                        try:
                            cur.execute(f"ALTER TABLE plan_alert_log ADD COLUMN {name} {definition}")
                        except OperationalError as exc:
                            if exc.args[0] != 1060:
                                raise
                if (columns["trigger_price"][1], columns["last_price"][1], columns["plan_action"][1]) != (
                    "decimal(17,8)", "decimal(17,8)", "text",
                ):
                    cur.execute("ALTER TABLE plan_alert_log MODIFY trigger_price DECIMAL(17,8),"
                                " MODIFY last_price DECIMAL(17,8), MODIFY plan_action TEXT")
            conn.commit()
            _SCHEMA_READY = True
        finally:
            conn.close()


def _calendar_status(now: datetime) -> str:
    """按交易日历判断是否可运行；不把工作日当交易日。"""
    calendar = get_calendar()
    if calendar.is_degraded(now.date()):
        return "calendar_unavailable"
    return "trading" if calendar.is_trading_day(now.date()) else "closed"


def _read_quote(code: str, quote: dict[str, Any], now: datetime) -> tuple[datetime, Decimal] | None:
    """核验源时间、标的和价格，统一到北京时间。"""
    reading = live_qmt_price(code, quote, now)
    return (reading[0].replace(tzinfo=None), reading[1]) if reading else None


class PlanTriggerMonitor:
    """每轮重读生效版本与实际持仓，连续两笔同侧有效报价才申请写提醒。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[datetime, Decimal]] = {}
        self._latest: dict[str, datetime] = {}
        self._scope: tuple[date, int] | None = None
        self._fired_day: date | None = None
        self._fired: set[str] = set()
        self._last_reconcile: float = -RECONCILE_INTERVAL_S
        self._stats: dict[str, Any] = {"watched": 0, "skipped": 0, "fired_today": 0,
                                      "errors": 0, "last_tick": "", "last_error": "",
                                      "state": "idle", "unavailable": {}, "legacy": []}

    def stats(self) -> dict[str, Any]:
        """读取最近一轮的监控状态与不可判定标的。"""
        return dict(self._stats)

    def reset_account(self) -> None:
        """清除旧账户挂起报价、已触发标记和监控状态，保留数据库中的历史记录。"""
        with self._lock:
            self._pending.clear()
            self._latest.clear()
            self._fired.clear()
            self._scope = self._fired_day = None
            self._last_reconcile = -RECONCILE_INTERVAL_S
            self._stats.update(watched=0, skipped=0, fired_today=0, errors=0, last_error="",
                               last_tick="", state="idle", unavailable={}, legacy=[])

    def _plans(self, now: datetime) -> list[dict[str, Any]]:
        """按版本主键关联并核对股票，统一新旧表的代码排序规则。"""
        ensure_plan_schema()
        rows = execute_query(
            "SELECT p.stock_code, p.stock_name, p.plan_date, p.volume, p.plan_version_id,"
            " v.confirmed_at, v.effective_until, JSON_EXTRACT(v.body,'$.plan_json') AS plan_body"
            " FROM trade_plan p LEFT JOIN trade_plan_version v ON v.id=p.plan_version_id"
            " AND v.stock_code COLLATE utf8mb4_unicode_ci=p.stock_code"
            " WHERE p.status='active' AND p.expires_at>%s",
            (now,),
        )
        return [{**row, "plan_json": json.loads(row["plan_body"]) if row.get("plan_body") else None}
                for row in rows]

    def check(self, force_trading: bool = False) -> list[PlanAlert]:
        """触发一次检查；手动请求也不能绕过真实交易时段。"""
        if not self._lock.acquire(blocking=False):
            return []
        try:
            now = plan_now()
            segment = trading_segment(now)
            calendar = _calendar_status(now) if segment is not None else "closed"
            if self._scope != segment or calendar != "trading":
                self._pending.clear()
                self._latest.clear()
                self._scope = segment if calendar == "trading" else None
            if self._fired_day != now.date():
                self._fired.clear()
                self._fired_day = now.date()
            self._stats.update(last_tick=now.isoformat(timespec="seconds"), last_error="",
                               state=calendar, unavailable={})
            if calendar != "trading":
                return []
            return self._run_check(now, force_trading)
        except Exception as exc:
            self._pending.clear()
            self._stats.update(state="unavailable", last_error=str(exc), errors=self._stats["errors"] + 1)
            logger.exception("交易计划监控检查失败")
            return []
        finally:
            self._stats["fired_today"] = len(self._fired)
            self._lock.release()

    @using_plan_account()
    def _run_check(self, now: datetime, force_sync: bool) -> list[PlanAlert]:
        day = now.strftime("%Y%m%d")
        plans = self._plans(now)
        subscriptions = {}
        legacy = []
        for plan in plans:
            conditions = confirmed_conditions(plan["plan_json"])
            if conditions is None:
                legacy.append(plan["stock_code"])
                continue
            automatic = [(group, item) for group, item in conditions if item["kind"] == "price_threshold"]
            if automatic and plan["confirmed_at"] <= now < plan["effective_until"]:
                subscriptions[plan["stock_code"]] = (plan, automatic)
        self._stats.update(watched=len(subscriptions), skipped=len(plans) - len(subscriptions), legacy=legacy)
        active_keys = {f"{day}:{plan['plan_version_id']}:{item['condition_id']}"
                       for plan, conditions in subscriptions.values() for _, item in conditions}
        self._pending = {key: value for key, value in self._pending.items() if key in active_keys}
        self._latest = {key: value for key, value in self._latest.items() if key in active_keys}
        if not plans:
            return []
        source = DataSourceManager().get_active()
        holdings = source.get_position_volumes()
        unavailable = self._stats["unavailable"]
        if holdings is None:
            self._pending.clear()
            self._stats["state"] = "holdings_unavailable"
            unavailable.update(dict.fromkeys(subscriptions, "持仓不可核验"))
            return []
        timestamp = time.monotonic()
        if force_sync or timestamp - self._last_reconcile >= RECONCILE_INTERVAL_S:
            summary = {"positions_ok": True, "positions": [
                {"stock_code": code, "volume": volume} for code, volume in holdings.items()
            ]}
            reconcile_plan_status(summary)
            self._last_reconcile = timestamp
        eligible = {code: (plan, items) for code, (plan, items) in subscriptions.items()
                    if plan["volume"] and holdings.get(code) == plan["volume"]}
        unavailable.update({code: "持仓基准缺失或持仓已变更" for code in subscriptions if code not in eligible})
        quotes = source.get_realtime_quotes(list(eligible)) if eligible else {}
        observed_at = plan_now()
        fired: list[PlanAlert] = []
        for code, (plan, items) in subscriptions.items():
            reading = _read_quote(code, quotes.get(code, {}), observed_at) if code in eligible else None
            if reading is None or not plan["confirmed_at"] <= reading[0] <= observed_at < plan["effective_until"]:
                if code in eligible:
                    unavailable[code] = "行情来源、时间或价格不可核验"
                for _, item in items:
                    self._pending.pop(f"{day}:{plan['plan_version_id']}:{item['condition_id']}", None)
                continue
            if trading_segment(observed_at) != self._scope:
                self._pending.clear()
                break
            for group, item in items:
                alert = self._evaluate(plan, group, item, reading, observed_at, day)
                if alert is not None:
                    fired.append(alert)
        return fired

    def _evaluate(self, plan: dict[str, Any], group: str, condition: dict[str, Any],
                  reading: tuple[datetime, Decimal], now: datetime, day: str) -> PlanAlert | None:
        key = f"{day}:{plan['plan_version_id']}:{condition['condition_id']}"
        if key in self._fired:
            return None
        stamp, price = reading
        previous = self._pending.get(key)
        if previous and now - previous[0] > _MAX_AGE:
            self._pending.pop(key)
            previous = None
        latest = self._latest.get(key)
        if latest is not None and stamp <= latest:
            if stamp < latest:
                self._pending.pop(key, None)
                self._stats["unavailable"][plan["stock_code"]] = "行情源时间逆序"
            return None
        self._latest[key] = stamp
        threshold = Decimal(condition["price"])
        if not price_matches(condition["direction"], price, threshold):
            self._pending.pop(key, None)
            return None
        self._pending[key] = reading
        if previous is None:
            return None
        self._pending.pop(key)
        alert: PlanAlert = {
            "alert_id": key, "stock_code": plan["stock_code"], "stock_name": plan["stock_name"] or "",
            "trigger_type": group, "label": PLAN_GROUP_LABELS[group], "trigger_text": condition["condition"],
            "price": float(threshold), "last_price": float(price), "plan_action": condition["action"],
            "plan_version_id": plan["plan_version_id"], "condition_id": condition["condition_id"],
            "quote_evidence": [{"source": "qmt_shared", "as_of": t.replace(tzinfo=_BEIJING).isoformat(),
                                "price": format(p, "f")} for t, p in (previous, reading)],
        }
        if not self._persist(alert, plan, previous[0], stamp, threshold):
            return None
        self._fired.add(key)
        self._broadcast(alert)
        return alert

    def _persist(self, alert: PlanAlert, plan: dict[str, Any], first: datetime,
                 second: datetime, threshold: Decimal) -> bool:
        """锁当前计划，复核有效区间；唯一记录提交成功后才允许推送。"""
        ensure_alert_schema()
        conn = get_connection()
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("SELECT plan_version_id, status FROM trade_plan WHERE stock_code=%s FOR UPDATE",
                            (alert["stock_code"],))
                current = cur.fetchone()
                if not current or current != (alert["plan_version_id"], "active"):
                    return False
                cur.execute("SELECT confirmed_at, effective_until FROM trade_plan_version WHERE id=%s FOR UPDATE",
                            (alert["plan_version_id"],))
                interval = cur.fetchone()
                now = plan_now()
                if (not interval or not interval[0] <= first < second <= now < interval[1]
                        or trading_segment(now) is None or trading_segment(now) != trading_segment(second)
                        or now - first > _MAX_AGE):
                    return False
                # DATETIME 精度为秒，显式截去小数，避免数据库进位后推送与补弹相差一秒。
                fired_at = now.replace(microsecond=0)
                cur.execute(
                    "INSERT INTO plan_alert_log (alert_id, stock_code, stock_name, plan_date, trigger_type,"
                    " trigger_text, trigger_price, last_price, plan_action, fired_at, plan_version_id, condition_id,"
                    " quote_evidence) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (alert["alert_id"], alert["stock_code"], alert["stock_name"], plan["plan_date"],
                     alert["trigger_type"], alert["trigger_text"], threshold,
                     alert["quote_evidence"][-1]["price"], alert["plan_action"], fired_at,
                     alert["plan_version_id"], alert["condition_id"], json.dumps(alert["quote_evidence"])),
                )
            conn.commit()
            alert["fired_at"] = fired_at.isoformat()
            return True
        except IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
            self._fired.add(alert["alert_id"])
            return False
        finally:
            conn.rollback()
            conn.close()

    def _broadcast(self, alert: PlanAlert) -> None:
        # WebSocket 广播（网页端）
        try:
            from client.services.market_ws import broadcast
            broadcast({"topic": "plan_alert", "type": "alert", "data": alert})
        except Exception as e:
            self._stats["errors"] += 1
            self._stats["last_error"] = f"broadcast: {e}"

        # 告警路由推送（spec 50）：统一分级 + 指纹去重 + 渠道失败可见
        # 原实现直连 feishu.broadcast_alert 且异常被 pass 吞掉——notify.py 缺
        # `import time` 导致 NameError，推送长期静默失效（spec 50 已修复）
        try:
            from client.services.alert_router import AlertLevel, alert as _alert

            content = (
                f"**股票**：{alert.get('stock_name', '')}（{alert.get('stock_code', '')}）\n"
                f"**触发**：{alert.get('trigger_text', '')}\n"
                f"**价格**：{alert.get('price', '')} → {alert.get('last_price', '')}\n"
                f"**建议**：{alert.get('plan_action', '')}"
            )
            _alert(AlertLevel.CRITICAL, "交易计划触发", content,
                   source="plan_monitor", key=f"plan_alert:{alert.get('alert_id')}")
        except Exception as e:
            # 告警失败不影响主流程，但必须留下痕迹（不再静默）
            self._stats["errors"] += 1
            self._stats["last_error"] = f"alert: {e}"


_MONITOR = PlanTriggerMonitor()


def get_monitor() -> PlanTriggerMonitor:
    """返回进程内监控器；跨进程去重由数据库唯一键保证。"""
    return _MONITOR
