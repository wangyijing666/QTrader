"""模拟盘撮合账本 — SimLedger（无现金池，固定约 1 万元/笔，T+1）

对应 spec 64 契约：
- **无初始资金/现金池**：账户只记持仓与累计已实现盈亏 realized_pnl。
- **固定约 1 万元买入**：qty = floor(10000 / 价 / 100) × 100；不足 1 手则跳过。
- **允许加仓**：同 (策略, 股票) 反复买入即累加，均价加权（含买入佣金）。
- **T+1**：当日买入计入 qty 不计入 can_use_qty，settle() 次一交易日解冻。
- **手续费**：委托统一撮合模块读取佣金、过户费及卖出印花税。
- 持仓按 (strategy_key, stock_code) 独立记账；纯逻辑不碰网络，落库写穿 MySQL。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from client.services.db_pool import rows_as_dicts, transaction
from client.services.local_db import get_db
from client.services.matching import calc_fees, resolve_qty, QTY_MODE_AMOUNT

logger = logging.getLogger(__name__)

BUY_AMOUNT = 10000.0        # 每笔买入固定约 1 万元市值
NAV_QUERY = (
    "SELECT trade_date, market_value, total_asset, realized_pnl, "
    "unrealized_pnl FROM sim_daily_nav ORDER BY trade_date DESC LIMIT %s"
)


def trade_query(limit: int, stock_code: str = "") -> tuple[str, tuple]:
    """快照和按股票回看共用相同成交字段及排序。"""
    sql = ("SELECT trade_date, traded_at, trade_time, strategy_key, stock_code, "
           "stock_name, side, price, qty, amount, fees, reason FROM sim_trade ")
    if stock_code:
        sql += "WHERE stock_code=%s "
    return sql + "ORDER BY id DESC LIMIT %s", (stock_code, limit) if stock_code else (limit,)


class SimLedger:
    """模拟盘撮合账本（内存状态 + 写穿 MySQL sim_account/sim_position/sim_trade）。

    成交读取锁定的 MySQL 账户与持仓，提交后同步内存；`load()` 可从持久账本恢复。
    """

    def __init__(self, db: Any = None) -> None:
        self.db = db if db is not None else get_db("live")
        # (strategy_key, stock_code) -> {stock_name, qty, can_use_qty, avg_price, last_price}
        self.positions: dict[tuple[str, str], dict[str, Any]] = {}
        self._pending_marks: set[tuple[str, str]] = set()
        self._nav_save_error: Optional[date] = None
        self.realized_pnl: float = 0.0
        self._last_settle_date: Optional[date] = None
        self._lock = threading.RLock()
        self._replay_cursor: Any = None

    def _transaction(self) -> AbstractContextManager[Any]:
        """持锁时复用重演事务，实时撮合仍按笔独立提交。"""
        if self._replay_cursor is not None:
            return nullcontext(self._replay_cursor)
        return transaction(self.db.get_conn())

    @contextmanager
    def replay_transaction(self, *, reset: bool) -> Iterator[None]:
        """一次提交重演的重置、逐日结算、成交和净值，失败时同步恢复内存。"""
        with self._lock:
            positions = {key: dict(pos) for key, pos in self.positions.items()}
            pending_marks = self._pending_marks.copy()
            nav_error = self._nav_save_error
            pnl, settled = self.realized_pnl, self._last_settle_date
            try:
                with transaction(self.db.get_conn()) as cur:
                    self._replay_cursor = cur
                    if reset:
                        self.reset_all()
                    yield
                    # 历史回放只写最终持仓的收盘估值，不逐分钟或逐日回写。
                    self._write_marks(cur)
                self._pending_marks.clear()
            except BaseException:
                self.positions = positions
                self._pending_marks = pending_marks
                self._nav_save_error = nav_error
                self.realized_pnl, self._last_settle_date = pnl, settled
                raise
            finally:
                self._replay_cursor = None

    # ── 载入 / 持久化 ──

    def load(self) -> None:
        """从 MySQL 恢复账户（持仓 + 已实现盈亏 + 结算标记）"""
        with self._lock:
            rows = self.db.execute(
                "SELECT realized_pnl, last_settle_date FROM sim_account "
                "ORDER BY id DESC LIMIT 1")
            if rows:
                self.realized_pnl = float(rows[0]["realized_pnl"] or 0)
                self._last_settle_date = rows[0]["last_settle_date"]
            else:
                self.db.execute_update(
                    "INSERT INTO sim_account (cash, realized_pnl) VALUES (0, 0)")
                self.realized_pnl = 0.0
                self._last_settle_date = None
            self.positions = {}
            self._pending_marks.clear()
            for r in self.db.execute("SELECT * FROM sim_position WHERE qty > 0"):
                avg = float(r["avg_price"] or 0)
                last = r["last_price"]
                self.positions[(r["strategy_key"], r["stock_code"])] = {
                    "stock_name": r["stock_name"] or "",
                    "qty": int(r["qty"] or 0),
                    "can_use_qty": int(r["can_use_qty"] or 0),
                    "avg_price": avg,
                    "last_price": float(last) if last is not None else avg,
                }

    @staticmethod
    def _account(cur: Any) -> tuple[int, float, Optional[date]]:
        """锁定现有账户行，兼容主键不是 1 的旧账本。"""
        cur.execute("SELECT id,realized_pnl,last_settle_date FROM sim_account ORDER BY id DESC LIMIT 1 FOR UPDATE")
        row = cur.fetchone()
        if row is None:
            cur.execute("INSERT INTO sim_account (id,cash,realized_pnl) VALUES (1,0,0)")
            return 1, 0.0, None
        return int(row[0]), float(row[1]), row[2]

    def _save_account(self) -> None:
        with transaction(self.db.get_conn()) as cur:
            account_id, _, _ = self._account(cur)
            cur.execute("UPDATE sim_account SET realized_pnl=%s,last_settle_date=%s,updated_at=NOW() WHERE id=%s",
                        (self.realized_pnl, self._last_settle_date, account_id))

    @staticmethod
    def _write_position(cur: Any, key: tuple[str, str], pos: dict[str, Any]) -> None:
        if not pos["qty"]:
            cur.execute("DELETE FROM sim_position WHERE strategy_key=%s AND stock_code=%s", key)
            return
        cur.execute(
            "INSERT INTO sim_position (strategy_key,stock_code,stock_name,qty,can_use_qty,avg_price,last_price) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE stock_name=VALUES(stock_name),qty=VALUES(qty),"
            "can_use_qty=VALUES(can_use_qty),avg_price=VALUES(avg_price),last_price=VALUES(last_price),updated_at=NOW()",
            (*key, pos["stock_name"], pos["qty"], pos["can_use_qty"], pos["avg_price"], pos["last_price"]),
        )

    def fill_buy(self, strategy_key: str, stock_code: str, stock_name: str,
                 price: float, dedup_key: Optional[str] = None, reason: str = "",
                 trade_date: Optional[date] = None, trade_time: Optional[str] = None, *,
                 amount: float = BUY_AMOUNT, condition_id: Optional[int] = None,
                 trigger_price: Optional[float] = None, last_price: Optional[float] = None) -> Optional[dict]:
        """按买入预算取整手，默认一万元；不足一手或重复则跳过。"""
        qty = resolve_qty(QTY_MODE_AMOUNT, price, amount=amount) if price > 0 else 0
        if qty < 100:
            return None
        return self._fill((strategy_key, stock_code), stock_name, price, qty, None, dedup_key,
                          reason, trade_date, trade_time, condition_id, trigger_price, last_price)

    def fill_sell(self, strategy_key: str, stock_code: str, price: float,
                  qty_pct: Optional[float] = None, dedup_key: Optional[str] = None,
                  reason: str = "", trade_date: Optional[date] = None, trade_time: Optional[str] = None, *,
                  condition_id: Optional[int] = None, trigger_price: Optional[float] = None,
                  last_price: Optional[float] = None) -> Optional[dict]:
        """按可卖仓的百分比卖出；缺省清仓，遵守 T+1 和成交去重。"""
        if qty_pct is not None and (isinstance(qty_pct, bool) or not 0 < qty_pct <= 100):
            raise ValueError("卖出比例必须大于 0 且不超过 100")
        if price <= 0:
            return None
        return self._fill((strategy_key, stock_code), "", price, 0, qty_pct, dedup_key,
                          reason, trade_date, trade_time, condition_id, trigger_price, last_price)

    def _fill(self, key: tuple[str, str], name: str, price: float, buy_qty: int, sell_pct: Optional[float],
              dedup_key: Optional[str], reason: str, trade_date: Optional[date], trade_time: Optional[str],
              condition_id: Optional[int], trigger_price: Optional[float], last_price: Optional[float]) -> Optional[dict]:
        """以锁定的账户和持仓计算成交，提交成交、持仓、盈亏和条件单后才发布内存状态。"""
        sell = buy_qty == 0
        side = "sell" if sell else "buy"
        with self._lock:
            with self._transaction() as cur:
                if condition_id is not None:
                    cur.execute("SELECT id FROM trade_sim_condition_order WHERE id=%s AND status='pending' FOR UPDATE",
                                (condition_id,))
                    if cur.fetchone() is None:
                        return None
                account_id, pnl, settled = self._account(cur)
                if dedup_key:
                    cur.execute("SELECT id FROM sim_trade WHERE dedup_key=%s FOR UPDATE", (dedup_key,))
                    if cur.fetchone():
                        return None
                cur.execute("SELECT stock_name,qty,can_use_qty,avg_price FROM sim_position "
                            "WHERE strategy_key=%s AND stock_code=%s FOR UPDATE", key)
                row = cur.fetchone()
                old_name, held, available, avg = row or ("", 0, 0, 0)
                avg = float(avg)
                if sell:
                    if not available:
                        return None
                    qty = (available if sell_pct is None or sell_pct == 100
                           else int(available * Decimal(str(sell_pct)) // 10000) * 100)
                    if not qty:
                        return None
                else:
                    qty = buy_qty
                amount = round(price * qty, 4)
                fee = calc_fees(price, qty, is_sell=sell)
                realized = amount - fee - qty * avg if sell else 0.0
                remaining = held - qty if sell else held + qty
                # 成交费用和成本用实际成交价，余仓以相同报价时点的最新价估值。
                pos = {"stock_name": name or old_name or "", "qty": remaining,
                       "can_use_qty": available - qty if sell else available,
                       "last_price": price if last_price is None else last_price,
                       "avg_price": avg if sell else round((avg * held + amount + fee) / remaining, 4)}
                cur.execute(
                    "INSERT INTO sim_trade (trade_date,trade_time,strategy_key,stock_code,stock_name,side,price,qty,"
                    "amount,fees,reason,dedup_key) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (trade_date or date.today(), trade_time, *key, pos["stock_name"], side, price, qty,
                     amount, fee, reason, dedup_key),
                )
                trade_id = int(cur.lastrowid)
                self._write_position(cur, key, pos)
                pnl = round(pnl + realized, 4)
                if sell:
                    cur.execute("UPDATE sim_account SET realized_pnl=%s,updated_at=NOW() WHERE id=%s", (pnl, account_id))
                if condition_id is not None:
                    cur.execute("UPDATE trade_sim_condition_order SET status='triggered',triggered_at=NOW(),"
                                "triggered_price=%s,order_ref=%s WHERE id=%s", (trigger_price, str(trade_id), condition_id))
            if remaining:
                self.positions[key] = pos
            else:
                self.positions.pop(key, None)
            self._pending_marks.discard(key)
            self.realized_pnl, self._last_settle_date = pnl, settled
            return {"strategy_key": key[0], "stock_code": key[1], "side": side, "price": price, "qty": qty,
                    "amount": amount, "fees": fee, "trade_id": trade_id,
                    **({"realized_pnl": round(realized, 2)} if sell else {})}

    def mark_price(self, code: str, last_price: float) -> None:
        """更新同股各策略仓位，变价随下次有效净值或成交一并提交。"""
        if last_price <= 0:
            return
        with self._lock:
            for key, pos in self.positions.items():
                if key[1] == code and pos["last_price"] != last_price:
                    pos["last_price"] = last_price
                    self._pending_marks.add(key)

    def _write_marks(self, cur: Any) -> None:
        """只回写发生价格变化且未通过成交更新的持仓，失败时保留待写集合。"""
        if self._pending_marks:
            cur.executemany(
                "UPDATE sim_position SET last_price=%s WHERE strategy_key=%s AND stock_code=%s",
                [(self.positions[key]["last_price"], *key) for key in sorted(self._pending_marks)])

    def settle(self, today: date) -> None:
        """T+1 结算：把全部持仓解冻为可卖（当 today > last_settle_date 时幂等执行）

        仅持久化 can_use_qty 实际变化的持仓（历史重演逐日调用时的写放大优化：
        未新买入的持仓解冻态不变，无需每日重写）。
        """
        with self._lock:
            if self._last_settle_date is not None and today <= self._last_settle_date:
                return
            with self._transaction() as cur:
                account_id, pnl, settled = self._account(cur)
                if settled is not None and today <= settled:
                    return
                cur.execute("UPDATE sim_position SET can_use_qty=qty,updated_at=NOW() WHERE can_use_qty<>qty")
                cur.execute("UPDATE sim_account SET last_settle_date=%s,updated_at=NOW() WHERE id=%s", (today, account_id))
            for pos in self.positions.values():
                pos["can_use_qty"] = pos["qty"]
            self.realized_pnl, self._last_settle_date = pnl, today

    def reset_all(self) -> None:
        """清空整个模拟盘账本（历史重演前重置，不可逆）

        删 sim_trade / sim_position / sim_daily_nav，账户已实现盈亏归零并清
        结算标记，内存持仓/盈亏一并清空。
        """
        with self._lock:
            logger.warning("[ALERT] 模拟盘账本重置：开始清空模拟成交、持仓及净值并归零账户")
            with self._transaction() as cur:
                # 与逐笔成交保持相同锁序，先锁账户再改流水与持仓。
                cur.execute("UPDATE sim_account SET realized_pnl=0, last_settle_date=NULL, updated_at=NOW()")
                cur.execute("DELETE FROM sim_trade")
                cur.execute("DELETE FROM sim_position")
                cur.execute("DELETE FROM sim_daily_nav")
            self.positions = {}
            self._pending_marks.clear()
            self._nav_save_error = None
            self.realized_pnl = 0.0
            self._last_settle_date = None

    # ── 查询 ──

    def snapshot(self) -> dict:
        """账户快照：市值/成本/浮动盈亏/已实现/总盈亏 + 持仓明细列表"""
        with self._lock:
            mv = cost = 0.0
            rows: list[dict] = []
            for (sk, code), pos in self.positions.items():
                qty = pos["qty"]
                m = qty * pos["last_price"]
                c = qty * pos["avg_price"]
                mv += m
                cost += c
                pnl = m - c
                rows.append({
                    "strategy_key": sk, "stock_code": code,
                    "stock_name": pos["stock_name"], "qty": qty,
                    "can_use_qty": pos["can_use_qty"],
                    "avg_price": round(pos["avg_price"], 4),
                    "last_price": round(pos["last_price"], 4),
                    "market_value": round(m, 2), "cost": round(c, 2),
                    "pnl": round(pnl, 2),
                    "pnl_pct": round(pnl / c * 100, 2) if c else 0.0,
                })
            unreal = mv - cost
            return {
                "market_value": round(mv, 2), "cost": round(cost, 2),
                "unrealized_pnl": round(unreal, 2),
                "realized_pnl": round(self.realized_pnl, 2),
                "total_pnl": round(self.realized_pnl + unreal, 2),
                "position_count": len(self.positions), "positions": rows,
            }

    def snapshot_with_history(self) -> dict:
        """同一写锁内读取账户、持仓、最近 50 笔成交和 60 天净值，避免跨重演拼接。"""
        with self._lock, self._transaction() as cur:
            account = self.snapshot()
            positions = account.pop("positions")
            cur.execute(*trade_query(50))
            trades = rows_as_dicts(cur)
            cur.execute(NAV_QUERY, (60,))
            data = {"account": account, "positions": positions, "trades": trades, "nav": rows_as_dicts(cur)}
            if self._nav_save_error is not None:
                data["nav_save_error"] = {"trade_date": self._nav_save_error.isoformat(),
                                          "pending_prices": bool(self._pending_marks)}
            return data

    def record_nav(self, trade_date: date) -> None:
        """记录当日净值（trade_date 唯一，重复覆盖）"""
        with self._lock:
            snap = self.snapshot()
            try:
                with self._transaction() as cur:
                    if self._replay_cursor is None:
                        self._write_marks(cur)
                    cur.execute(
                        "INSERT INTO sim_daily_nav (trade_date, cash, market_value, "
                        "total_asset, realized_pnl, unrealized_pnl, updated_at) "
                        "VALUES (%s,0,%s,%s,%s,%s,NOW()) ON DUPLICATE KEY UPDATE "
                        "market_value=VALUES(market_value), total_asset=VALUES(total_asset), "
                        "realized_pnl=VALUES(realized_pnl), "
                        "unrealized_pnl=VALUES(unrealized_pnl), updated_at=NOW()",
                        (trade_date, snap["market_value"], snap["total_pnl"],
                         snap["realized_pnl"], snap["unrealized_pnl"]))
            except Exception:
                # 成交逐笔独立提交，净值写入失败时可能恰好没有待保存的持仓变价。
                self._nav_save_error = trade_date
                raise
            self._nav_save_error = None
            if self._replay_cursor is None:
                self._pending_marks.clear()

    def previous_pnl(self) -> Optional[float]:
        """读取结算日前最后一份净值，重演时只读本次事务中的历史。"""
        with self._lock, self._transaction() as cur:
            cur.execute("SELECT total_asset FROM sim_daily_nav WHERE trade_date < %s "
                        "ORDER BY trade_date DESC LIMIT 1", (self._last_settle_date,))
            row = cur.fetchone()
            return float(row[0]) if row else None


# ── 全局单例 ──

_ledger: Optional[SimLedger] = None


def get_ledger() -> SimLedger:
    """获取全局撮合账本单例（首次调用从 MySQL 恢复）"""
    global _ledger
    if _ledger is None:
        _ledger = SimLedger()
        _ledger.load()
    return _ledger


def reset_ledger() -> None:
    """释放单例（测试隔离用）"""
    global _ledger
    _ledger = None
