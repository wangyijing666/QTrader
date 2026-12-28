"""模拟盘条件触发单 / 本地停止单（77-SPEC）

vnpy cta_strategy「本地停止单」契约的 QTrader 融合版：
- 挂条件单（止损/停利/突破/跌破），引擎撮合循环**逐 tick/bar 检查**，
  触及即触发；触发后走 65-SPEC 既有 SimLedger 撮合（T+1/涨跌停/费用
  全部复用），被拦截（如 T+1 不足）→ 保持 pending 次日续查；
- 条件解析复用 29-SPEC `plan_monitor` 文本解析器（单一真源，不复制逻辑）；
- 状态机：pending → triggered / cancelled / expired（终态不可逆）。

表：MySQL `trade_sim_condition_order`（DDL 见 Mysql/QTrader.sql）。
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Optional
from uuid import UUID

from pymysql.cursors import Cursor
from pymysql.err import OperationalError

from client.services.db_pool import execute_query, execute_write, rows_as_dicts, transaction
from client.services.local_db import get_db
from client.services.matching import round_to_tick
from client.services.report_dates import BEIJING, POSTCLOSE_START, closed_trade_window

logger = logging.getLogger(__name__)

COND_TYPES = ("stop_loss", "stop_profit", "breakout", "breakdown")
SELL_TYPES = ("stop_loss", "stop_profit")   # 触发卖出
BUY_TYPES = ("breakout", "breakdown")       # 触发买入
_STATUSES = ("pending", "triggered", "cancelled", "expired")
_TABLE = "trade_sim_condition_order"
_TABLE_READY = False


class ConditionOrderConflict(ValueError):
    """请求编号与原单不符，或同一挂载已有相同的待触发单。"""


def _ensure_table() -> bool:
    global _TABLE_READY
    if _TABLE_READY:
        return True
    try:
        execute_write(
            f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
            " id INT AUTO_INCREMENT PRIMARY KEY,"
            " request_id CHAR(32) CHARACTER SET ascii UNIQUE NULL,"
            " stock_code VARCHAR(20) NOT NULL,"
            " mount_id INT NULL,"
            " side VARCHAR(8) NOT NULL,"
            " cond_type VARCHAR(16) NOT NULL,"
            " trigger_price DECIMAL(12,4) NOT NULL,"
            " qty_pct DECIMAL(6,4) NOT NULL DEFAULT 1.0,"
            " status VARCHAR(12) NOT NULL DEFAULT 'pending',"
            " triggered_at DATETIME NULL,"
            " triggered_price DECIMAL(12,4) NULL,"
            " order_ref VARCHAR(64) NULL,"
            " source VARCHAR(16) NOT NULL DEFAULT 'manual',"
            " expire_eod TINYINT NOT NULL DEFAULT 0,"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            f" KEY idx_cond_status (status, stock_code),"
            f" KEY idx_cond_mount (mount_id))")
        if not execute_query("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
                             "AND TABLE_NAME=%s AND COLUMN_NAME='request_id'", (_TABLE,)):
            try:
                execute_write(f"ALTER TABLE {_TABLE} ADD COLUMN request_id CHAR(32) CHARACTER SET ascii UNIQUE NULL")
            except OperationalError as exc:
                if exc.args[0] != 1060:
                    raise
        _TABLE_READY = True
        return True
    except Exception as e:
        logger.warning("[COND] 条件单建表失败: %s", e)
        return False


def _lock_mount(cur: Cursor, mount_id: int, stock_code: str, side: str, cond_type: str,
                price: float, request_id: str | None) -> None:
    """先锁定与卸载共用的挂载行，同一挂载的有效条件查重和新建串行执行。"""
    cur.execute("SELECT stock_code, group_key FROM sim_trading_strategy WHERE id=%s FOR UPDATE", (mount_id,))
    mount = cur.fetchone()
    valid = mount is not None and mount[0] == stock_code
    if mount and valid and mount[1]:
        cur.execute("SELECT MIN(id) FROM sim_trading_strategy WHERE stock_code=%s AND group_key=%s",
                    (stock_code, mount[1]))
        first = cur.fetchone()
        valid = first is not None and first[0] == mount_id
    if valid:
        cur.execute(f"SELECT expire_eod, created_at FROM {_TABLE} WHERE mount_id=%s AND stock_code=%s "
                    "AND side=%s AND cond_type=%s AND trigger_price=%s AND status='pending' FOR UPDATE",
                    (mount_id, stock_code, side, cond_type, price))
        matches = cur.fetchall()
        if not matches:
            return
        if all(row[0] for row in matches) and max(row[1] for row in matches) < _last_close(datetime.now(BEIJING)):
            return
    # 卸载或撤单重挂后，原请求仍须取得历史回执，后续按全部参数核验。
    if request_id is not None:
        cur.execute(f"SELECT id FROM {_TABLE} WHERE request_id=%s FOR UPDATE", (request_id,))
        if cur.fetchone():
            return
    if valid:
        raise ConditionOrderConflict("相同条件已有待触发单，请先撤销原单")
    raise ValueError("挂载项已不存在或与股票不匹配，请刷新模拟盘挂载清单")


def add_condition_order(stock_code: str, side: str, cond_type: str,
                        trigger_price: float, *, mount_id: Optional[int] = None,
                        qty_pct: Optional[float] = None, source: str = "manual",
                        expire_eod: bool = False, request_id: Optional[str] = None) -> dict:
    """挂条件单（price 按 pricetick 取整）

    Raises:
        ValueError: 参数非法（方向/类型/价格/状态字面量）
    """
    if not stock_code or not stock_code.strip():
        raise ValueError("证券代码不能为空")
    if mount_id is not None and (type(mount_id) is not int or mount_id <= 0):
        raise ValueError("mount_id 须为正整数")
    if isinstance(trigger_price, bool) or isinstance(qty_pct, bool):
        raise ValueError("触发价和下单比例不能是布尔值")
    if type(expire_eod) is not bool:
        raise ValueError("收盘过期标志须为布尔值")
    side = str(side).strip().lower()
    cond_type = str(cond_type).strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError(f"非法方向: {side!r}")
    if cond_type not in COND_TYPES:
        raise ValueError(f"非法条件类型: {cond_type!r}（可选 {COND_TYPES}）")
    if side == "sell" and cond_type not in SELL_TYPES:
        raise ValueError("卖出条件单类型须为 stop_loss/stop_profit")
    if side == "buy" and cond_type not in BUY_TYPES:
        raise ValueError("买入条件单类型须为 breakout/breakdown")
    if not math.isfinite(trigger_price):
        raise ValueError("触发价须为有限正数")
    price = round_to_tick(trigger_price)
    if price <= 0:
        raise ValueError(f"触发价非法: {trigger_price!r}")
    if qty_pct is None:
        qty_pct = 1.0 if side == "sell" else 0.1
    if request_id is not None:
        try:
            request_id = UUID(str(request_id)).hex
        except ValueError as exc:
            raise ValueError("request_id 须为有效 UUID") from exc
    if not 0 < qty_pct <= 1 or round(qty_pct, 4) == 0:
        raise ValueError("下单比例须大于 0 且不超过 1")
    if not _ensure_table():
        raise RuntimeError("条件单存储不可用（建表失败）")
    qty_pct = round(qty_pct, 4)
    values = (stock_code, mount_id, side, cond_type, price, qty_pct, source, int(expire_eod))
    status = "pending"
    with transaction(get_db("live").get_conn()) as cur:
        if mount_id is not None:
            _lock_mount(cur, mount_id, stock_code, side, cond_type, price, request_id)
        cur.execute(
            f"INSERT INTO {_TABLE} (stock_code,mount_id,side,cond_type,trigger_price,qty_pct,source,expire_eod,request_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)",
            (*values, request_id),
        )
        order_id = int(cur.lastrowid)
        if request_id is not None:
            cur.execute(f"SELECT stock_code,mount_id,side,cond_type,trigger_price,qty_pct,source,expire_eod,status,created_at "
                        f"FROM {_TABLE} WHERE id=%s", (order_id,))
            row = cur.fetchone()
            if (*row[:4], float(row[4]), float(row[5]), *row[6:8]) != values:
                raise ConditionOrderConflict("同一请求编号对应的条件单内容不一致")
            status = row[8]
            if status == "pending" and expire_eod and row[9] < _last_close(datetime.now(BEIJING)):
                status = "expired"
    return {"id": order_id, "stock_code": stock_code, "side": side, "cond_type": cond_type,
            "trigger_price": price, "qty_pct": qty_pct, "status": status, "source": source}


def from_text(text: str) -> Optional[dict]:
    """复用计划解析器识别单一绝对价格。仅接受明确、互不矛盾的操作。"""
    from client.services.plan_monitor import _DIRECTION_PRICE_RE, _parse_text

    if not isinstance(text, str):
        return None
    normalized = text.strip().replace("升破", "突破")
    match = _DIRECTION_PRICE_RE.search(normalized)
    if not match:
        return None
    direction, price = _parse_text(match.group())
    if not direction or not price:
        return None
    # 提醒可以摘取长句中的一个价格，自动成交必须核验剩余整句，不能忽略否定或数量。
    prefix = normalized[:match.start()].rstrip(" ：:，,")
    suffix = re.sub(r"^\s*元?\s*(?:时|后|则)?\s*[，,：:]?", "", normalized[match.end():]).strip(" 。")
    if prefix in ("股价", "现价"):
        prefix = ""
    if prefix and suffix:
        return None
    action = re.sub(r"\s+", "", prefix or suffix)
    below = direction == "below"
    if action in ("", "买", "买入", "加仓"):
        return {"side": "buy", "cond_type": "breakdown" if below else "breakout", "trigger_price": price}
    if (action in ("卖", "卖出")
            or below and action in ("止损", "止损卖出")
            or not below and action in ("止盈", "止盈卖出", "停利", "停利卖出")):
        return {"side": "sell", "cond_type": "stop_loss" if below else "stop_profit", "trigger_price": price}
    return None


def _last_close(now: datetime) -> datetime:
    """最近已结束的交易日收盘时点，按账本的北京时间 DATETIME 比较。"""
    local = now.astimezone(BEIJING) if now.tzinfo else now.replace(tzinfo=BEIJING)
    day, = closed_trade_window(local.date(), 1, now=local)
    return datetime.combine(day, POSTCLOSE_START)


def _order_cutoff(now: datetime | None) -> datetime | None:
    """日历未核验时拒绝判断有期限的挂单，不影响没有此类挂单的账本。"""
    try:
        return _last_close(now or datetime.now(BEIJING))
    except ValueError as exc:
        if execute_query(f"SELECT 1 FROM {_TABLE} WHERE status='pending' AND expire_eod=1 LIMIT 1"):
            raise RuntimeError("交易日历未核验，无法判定条件单有效期，请刷新交易日历") from exc
        return None


def cancel_condition_order(order_id: int, *, now: datetime | None = None) -> bool:
    """撤销 pending 条件单（终态不可逆；非 pending 返回 False）"""
    if not _ensure_table():
        raise RuntimeError("条件单存储不可用（建表失败）")
    affected = execute_write(
        f"UPDATE {_TABLE} SET status='cancelled' WHERE id=%s AND status='pending' "
        "AND (expire_eod=0 OR created_at >= %s)",
        (int(order_id), _order_cutoff(now)))
    return affected > 0


def list_condition_orders(status: str = "", mount_id: Optional[int] = None,
                          limit: int | None = None, *, now: datetime | None = None,
                          active_mount_ids: tuple[int, ...] | None = None) -> list[dict]:
    """撮合只读当前有效挂单。页面优先显示全部挂单，另附最近的终态历史。"""
    if not _ensure_table():
        raise RuntimeError("条件单存储不可用（建表失败）")
    columns = ("id, stock_code, mount_id, side, cond_type, trigger_price, qty_pct, "
               "triggered_at, triggered_price, order_ref, source, expire_eod, created_at")
    scope = ""
    params: list = [_order_cutoff(now)]
    if mount_id is not None:
        scope = " AND mount_id=%s"
        params.append(mount_id)
    if active_mount_ids:
        scope += " AND (mount_id IS NULL OR mount_id IN %s)"
        params.append(active_mount_ids)
    elif active_mount_ids is not None:
        scope += " AND mount_id IS NULL"
    # 高频轮次直接按原始状态走索引，排除停机期间错过收盘的当日单。
    pending_sql = (f"SELECT {columns}, status FROM {_TABLE} WHERE status='pending' "
                   f"AND (expire_eod=0 OR created_at >= %s){scope} ORDER BY id DESC")
    if status == "pending":
        if limit is not None:
            pending_sql += " LIMIT %s"
            params.append(int(limit))
        return execute_query(pending_sql, tuple(params))

    history_sql = (f"SELECT * FROM (SELECT {columns}, "
                   "CASE WHEN status='pending' AND expire_eod=1 AND created_at < %s THEN 'expired' ELSE status END AS status "
                   f"FROM {_TABLE} WHERE 1=1{scope}) AS orders WHERE ")
    count = 100 if limit is None else int(limit)
    if status:
        return execute_query(history_sql + "status=%s ORDER BY id DESC LIMIT %s", (*params, status, count))
    # 两次读取共享事务快照，避免撤销或成交恰好发生在查询之间，造成重复或遗漏。
    with transaction(get_db("live").get_conn()) as cur:
        cur.execute(pending_sql, tuple(params))
        pending = rows_as_dicts(cur)
        cur.execute(history_sql + "status<>'pending' ORDER BY id DESC LIMIT %s", (*params, count))
        return pending + rows_as_dicts(cur)


def expire_due_orders(now: datetime) -> int:
    """只结算在已核验收盘前创建的当日有效单，盘后新单不提前过期。"""
    if not _ensure_table():
        raise RuntimeError("条件单存储不可用（建表失败）")
    cutoff = _order_cutoff(now)
    if cutoff is None:
        return 0
    return execute_write(
        f"UPDATE {_TABLE} SET status='expired' WHERE status='pending' AND expire_eod=1 AND created_at < %s",
        (cutoff,))


def expire_pending_all() -> int:
    """显式强制终止所有当日有效挂单，自动轮次只调用 expire_due_orders。"""
    if not _ensure_table():
        raise RuntimeError("条件单存储不可用（建表失败）")
    return execute_write(f"UPDATE {_TABLE} SET status='expired' WHERE status='pending' AND expire_eod=1")


def check_condition_orders(execute_fn: Callable[..., Optional[dict]], price_map: dict, today: date,
                           *, pending: Optional[list[dict]] = None) -> list[dict]:
    """按轮次时钟复核有效期并逐单比较阈值。仅有日期的旧调用按盘前判断。"""
    at = today if isinstance(today, datetime) else datetime.combine(today, time.min)
    if pending is None:
        pending = list_condition_orders(status="pending", now=at)
    results = []
    cutoff = None
    # 先卖后买（abu 日循环纪律：防当日回转冲突）
    pending.sort(key=lambda o: 0 if o["side"] == "sell" else 1)
    for od in pending:
        if od.get("status") != "pending":
            continue
        pm = price_map.get(od["stock_code"]) or {}
        stamp, created = pm.get("as_of"), od.get("created_at")
        if (pm.get("suspended") or not isinstance(stamp, datetime) or stamp.tzinfo is None
                or not isinstance(created, datetime)):
            continue
        # MySQL 创建时间精确到秒。包含毫秒的同秒行情仍无法证明在挂单之后。
        if created.tzinfo is not None:
            created = created.astimezone(BEIJING).replace(tzinfo=None)
        if stamp.astimezone(BEIJING).replace(tzinfo=None, microsecond=0) <= created:
            continue
        if od.get("expire_eod"):
            if cutoff is None:
                cutoff = _last_close(at)
            if created < cutoff:
                continue
        price = float(pm.get("price") or pm.get("last") or 0)
        trigger = float(od["trigger_price"])
        below = od["cond_type"] in {"stop_loss", "breakdown"}
        hit = price > 0 and (price <= trigger if below else price >= trigger)
        if not hit:
            continue
        reason = (f"条件触发[{od['cond_type']}]：现价 {price:.2f} "
                  f"{'≤' if below else '≥'}触发价 {trigger:.2f}")
        res = execute_fn(od["mount_id"], od["stock_code"], od["side"],
                         float(od["qty_pct"]), reason,
                         od["id"])
        if res is None:
            continue  # 被拦截（T+1/涨跌停）→ 保持 pending
        results.append({"condition_id": od["id"], **res})
    return results
