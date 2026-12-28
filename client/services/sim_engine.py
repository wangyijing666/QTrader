"""模拟盘 tick 引擎 — SimEngine（清单 CRUD + 分时/日线 tick 编排）

对应 spec 64（组合扩展）：
- 清单支持两种挂载项：
  - **独立**（group_key=''）：一个策略一仓，行为同初始实现。
  - **组合**（group_key 非空）：同股的一组策略共管一仓，组内信号按 or/and 合并。
- `run_cycle(timeframe, force_window)`：窗口门 → 结算 → 读启用挂载项 → 取实时价
  → 逐项评估（组合先合并）→ 去重 → SimLedger 撮合 → WS 广播。
- 分时 cycle（60s）处理 1m，日线 cycle 按配置的开盘或尾盘时段处理 1d 并记净值。
- 去重键含 position_key（独立=策略 key，组合=`g:{group_key}`）与 bar_tag；
  进程内集合 + sim_trade 唯一键双保险。
- 单条挂载项异常隔离，不中断其余条目。
"""
from __future__ import annotations

import logging
import math
import re
import threading
from bisect import bisect_left
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from functools import wraps
from itertools import groupby
from typing import Any, Callable, Concatenate, Optional, ParamSpec, TypeVar
from uuid import uuid4

from pymysql.err import IntegrityError

from client.domain.models import Route, Signal, SignalSide
from client.services.db_pool import transaction
from client.services.local_db import get_db
from client.services.market_quote_time import BEIJING, live_qmt_price, quote_is_live, trading_segment
from client.services.matching import is_suspended, limit_prices, pick_price, quote_limit_prices
from client.services.plan_conditions import positive_decimal
from client.services.portfolio_rules import (
    check_buy, load_rules, market_stoploss_triggered,
)
from client.services.sim_ledger import BUY_AMOUNT, SimLedger, get_ledger
from client.services.strategy_loader import get_strategy_loader

logger = logging.getLogger(__name__)

_ALLOWED_TIMEFRAMES = ("1d", "1m")
_TRADING_DAY_FMT = "%Y%m%d"


class SimConflictError(RuntimeError):
    """当前模拟盘状态不允许这次操作，保留原账本和挂载。"""


class ReplayBusyError(SimConflictError):
    """已有实时轮次或历史重演占用模拟账本。"""


class _ReplayValuationGap(ValueError):
    """已持仓证券缺少本轮的日线，须回滚此前已重演的交易日。"""

    def __init__(self, code: str, day: str) -> None:
        super().__init__(f"{day} 缺少持仓当日日线，无法核实估值，请检查行情归档。")
        self.detail = {"stock_code": code, "date": day, "error": str(self)}


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _mount_write(
    edit: Callable[Concatenate[SimEngine, _P], _R],
) -> Callable[Concatenate[SimEngine, _P], _R]:
    """与轮次互斥，重演取数阶段只检查运行标记，冲突立即返回。"""
    @wraps(edit)
    def guarded(engine: SimEngine, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        if not engine._replay_lock.acquire(blocking=False):
            raise SimConflictError("模拟盘正在执行实时轮次或修改挂载，请稍后重试。")
        try:
            if engine._replay_state.get("running"):
                raise SimConflictError("模拟盘正在历史重演，请在完成后再修改挂载。")
            return edit(engine, *args, **kwargs)
        finally:
            engine._replay_lock.release()
    return guarded


def _normalize_code(stock_code: str) -> str:
    """规范化股票代码：纯 6 位数字补交易所后缀，否则校验标准格式。

    Raises:
        ValueError: 空代码 / 无法识别的格式
    """
    if not isinstance(stock_code, str):
        raise ValueError("股票代码必须是字符串")
    code = stock_code.strip().upper()
    if not code:
        raise ValueError("股票代码不能为空")
    if re.fullmatch(r"\d{6}", code):
        if code.startswith("6"):
            return code + ".SH"
        if code.startswith(("0", "3")):
            return code + ".SZ"
        if code.startswith(("4", "8", "92")):
            return code + ".BJ"
        raise ValueError(f"无法识别股票代码 {stock_code} 的交易所（请用标准格式，如 600519.SH）")
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code):
        raise ValueError(f"股票代码格式无效：{stock_code}（应为 6 位代码 + 后缀）")
    return code


def _closing_auction(code: str, now: datetime) -> bool:
    """沪深收盘集合竞价期间的参考盘口不能按连续竞价即时撮合。"""
    local = now.astimezone(BEIJING) if now.tzinfo is not None else now
    return code.endswith((".SH", ".SZ")) and dtime(14, 57) <= local.time() < dtime(15)


def _missing_live_quote(code: str, now: datetime) -> str:
    """区分收盘集合竞价和实时行情异常。"""
    return f"{code} 已进入收盘集合竞价" if _closing_auction(code, now) else f"{code} 缺少可核验的实时行情"


def _ymd(v: Any) -> Optional[str]:
    """日期 → YYYYMMDD 字符串（date/datetime/str 皆可）；None 原样返回"""
    if v is None:
        return None
    if hasattr(v, "strftime"):
        return v.strftime("%Y%m%d")
    s = str(v).strip()
    return s.replace("-", "").replace("/", "")[:8] if s else None


def _bar_number(value: Any, *, volume: bool = False) -> float:
    """行情成交价必须为有限正数，成交量可以为零。"""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number) and (number > 0 or (volume and number == 0)):
            return number
    raise ValueError("成交量缺失或无效。" if volume else "行情价格缺失或无效。")


def _index_by_date(code: str, kline: Optional[dict]) -> dict[str, Any]:
    """按日期保存指数收盘点位，禁止同日覆盖或错位配对。"""
    if not kline or kline.get("code", code) != code:
        raise ValueError("缺少对应指数行情。")
    dates, closes = kline.get("dates"), kline.get("close")
    if (not isinstance(dates, (tuple, list)) or not isinstance(closes, (tuple, list))
            or not dates or len(dates) != len(closes)
            or any(not isinstance(d, str) or not re.fullmatch("[0-9]{8}", d) for d in dates)
            or list(dates) != sorted(set(dates))):
        raise ValueError("指数日期或收盘序列不完整。")
    return dict(zip(dates, closes))


def _index_window(closes: dict[str, Any], sessions: tuple[date, ...], day: date, lookback: int) -> list:
    """只允许使用当前交易日之前、与已核验日历逐日对齐的收盘点位。"""
    idx = bisect_left(sessions, day)
    if idx >= len(sessions) or sessions[idx] != day or idx < lookback + 1:
        raise ValueError("指数窗口超出已核验交易日历。")
    expected = [d.strftime(_TRADING_DAY_FMT) for d in sessions[idx - lookback - 1:idx]]
    if any(d not in closes for d in expected):
        raise ValueError("指数缺少已核验交易日的收盘点位。")
    return [closes[d] for d in expected]


def _risk_fields(priority: Any = 5, max_position_pct: Any = 0.15,
                 stop_loss_pct: Any = 0.08) -> tuple[int, float, float]:
    """校验并规范化路由风控参数。"""
    if any(isinstance(value, bool) for value in (priority, max_position_pct, stop_loss_pct)):
        raise ValueError("优先级和风控比例不能是布尔值")
    try:
        pri = int(priority)
        max_pct = float(max_position_pct)
        stop_pct = float(stop_loss_pct)
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError("priority / max_position_pct / stop_loss_pct 必须是数字") from e
    if not 0 <= pri <= 2147483647 or float(priority) != pri:
        raise ValueError("priority 必须为 0 至 2147483647 的整数")
    if not 0 < max_pct <= 1:
        raise ValueError("max_position_pct 必须在 (0, 1] 范围内")
    if not 0 < stop_pct <= 1:
        raise ValueError("stop_loss_pct 必须在 (0, 1] 范围内")
    if any(round(value, 4) == 0 or abs(value - round(value, 4)) > 1e-12 for value in (max_pct, stop_pct)):
        raise ValueError("仓位上限和止损比例最多保留四位小数")
    return pri, round(max_pct, 4), round(stop_pct, 4)


class SimEngine:
    """模拟盘引擎：清单管理 + tick 编排（撮合委托给 SimLedger）。"""

    def __init__(self, db: Any = None, ledger: Optional[SimLedger] = None,
                 runner: Any = None, market: Any = None, calendar: Any = None,
                 now: Any = None) -> None:
        self.db = db if db is not None else get_db("live")
        self.ledger = ledger if ledger is not None else get_ledger()
        self._runner = runner
        self._market = market
        self._calendar = calendar
        self._now = now or datetime.now
        self._fired: set[str] = set()
        self._fired_day: str = ""
        # 同向冷却：(position_key, code, side) -> 上次成交时刻。
        # 策略的 debounce_bars 存在**策略实例**上，而实时 tick 每轮都重建实例
        # （BacktraderEngine.run → cerebro.addstrategy），该状态必然丢失；故把
        # 同向冷却上移到引擎侧（2026-10-08 修复）。
        self._cooldown_at: dict[tuple[str, str, str], datetime] = {}
        self._rules: Optional[dict] = None
        self._sim_cfg: Optional[dict] = None
        self._replay_state: dict = {"running": False}   # 历史重演进度（供状态端点）
        # 带起始日的新增挂载须在同一临界区登记自动重演，允许当前线程嵌套进入。
        self._replay_lock = threading.RLock()
        self._replay_thread: Optional[threading.Thread] = None
        self._condition_cleanup: Optional[datetime] = None

    # ── 延迟依赖 ──

    @property
    def runner(self) -> Any:
        if self._runner is None:
            from client.services.signal_runner import SignalRunner
            return SignalRunner(market_service=self.market, now=self._now)
        return self._runner

    @property
    def market(self) -> Any:
        if self._market is None:
            from client.services.data_source import DataSourceManager
            # 管理器可在设置页重建数据源，模拟账本不随行情实例切换。
            return DataSourceManager().get_active()
        return self._market

    def _cal(self) -> Any:
        if self._calendar is None:
            from client.services.trading_calendar import get_calendar
            self._calendar = get_calendar()
        return self._calendar

    # ── 清单读取 + 聚合 ──

    def _load_rows(self) -> list[dict]:
        return self.db.execute(
            "SELECT t.id, t.stock_code, "
            "COALESCE(NULLIF(NULLIF(t.stock_name,''), t.stock_code), ts.stock_name, "
            "         t.stock_code) AS stock_name, "
            "t.strategy_key, t.group_key, t.combine, t.start_date, t.enabled, "
            "t.priority, t.max_position_pct, t.stop_loss_pct "
            "FROM sim_trading_strategy t "
            "LEFT JOIN trade_stock ts ON ts.stock_code = t.stock_code "
            "ORDER BY t.id")

    def list_routes(self, enabled_only: bool = False) -> list[dict]:
        """返回聚合后的挂载项（独立项 + 组合项）。

        独立项：mode='single'，strategies 长度 1，position_key=strategy_key。
        组合项：mode='combo'，strategies 长度 N，position_key=`g:{group_key}`。
        """
        loader = get_strategy_loader()
        items: list[dict] = []
        combos: dict[tuple[str, str], dict] = {}
        for r in self._load_rows():
            gk = r.get("group_key") or ""
            meta = loader.get_meta(r["strategy_key"])
            strat = {"key": r["strategy_key"], "name": meta.name if meta else "",
                     "timeframe": meta.timeframe if meta else ""}
            if not gk:
                items.append({
                    "id": r["id"], "position_key": r["strategy_key"],
                    "stock_code": r["stock_code"], "stock_name": r["stock_name"] or "",
                    "group_key": "", "combine": "or", "mode": "single",
                    "strategies": [strat], "timeframe": meta.timeframe if meta else "",
                    "start_date": _ymd(r.get("start_date")),
                    "enabled": bool(r["enabled"]),
                    "priority": int(r["priority"]) if r.get("priority") is not None else 5,
                    "max_position_pct": float(r.get("max_position_pct") or 0.15),
                    "stop_loss_pct": float(r.get("stop_loss_pct") or 0.08),
                })
            else:
                key = (r["stock_code"], gk)
                it = combos.get(key)
                if it is None:
                    it = {
                        "id": r["id"], "position_key": f"g:{gk}",
                        "stock_code": r["stock_code"], "stock_name": r["stock_name"] or "",
                        "group_key": gk, "combine": r.get("combine") or "or",
                        "mode": "combo", "strategies": [],
                        "timeframe": meta.timeframe if meta else "",
                        "start_date": _ymd(r.get("start_date")),
                        "enabled": bool(r["enabled"]),
                        "priority": int(r["priority"]) if r.get("priority") is not None else 5,
                        "max_position_pct": float(r.get("max_position_pct") or 0.15),
                        "stop_loss_pct": float(r.get("stop_loss_pct") or 0.08),
                    }
                    combos[key] = it
                    items.append(it)
                it["strategies"].append(strat)
                it["enabled"] = it["enabled"] and bool(r["enabled"])  # 全启用才算启用
        # 先聚合再过滤，避免部分停用的组合被缩减为仍可交易的单策略。
        return [it for it in items if it["enabled"]] if enabled_only else items

    # ── 清单 CRUD ──

    def _after_add(self, row: dict, auto_replay: bool) -> dict:
        """在释放挂载写锁前登记后台回放，未能启动时仍返回已保存的挂载。"""
        if auto_replay and row["start_date"]:
            row["replay_started"] = self.replay_async()
            if not row["replay_started"]:
                logger.warning("挂载项 %s 已保存，自动重演未启动", row["stock_code"])
        return row

    @_mount_write
    def add_route(self, stock_code: str, strategy_key: str,
                  stock_name: str = "",
                  start_date: Optional[str] = None,
                  priority: int = 5,
                  max_position_pct: float = 0.15,
                  stop_loss_pct: float = 0.08, *, auto_replay: bool = False) -> dict:
        """新增独立挂载项（股票 + 单策略）。

        Raises:
            ValueError: 代码非法 / 策略不存在或周期不支持 / 同股同策略已挂
        """
        code = _normalize_code(stock_code)
        pri, max_pct, stop_pct = _risk_fields(priority, max_position_pct, stop_loss_pct)
        sk = (strategy_key or "").strip()
        loader = get_strategy_loader()
        meta = loader.get_meta(sk)
        if meta is None:
            raise ValueError(f"策略 {sk} 不存在")
        if meta.timeframe not in _ALLOWED_TIMEFRAMES:
            raise ValueError(f"策略 {sk}（{meta.timeframe}）不支持挂载模拟盘（仅 1d/1m）")
        if self.db.execute(
                "SELECT id FROM sim_trading_strategy "
                "WHERE stock_code=%s AND strategy_key=%s", (code, sk)):
            raise ValueError(f"{code} 已配置 {sk}，无需重复添加")
        rid = self.db.execute_insert(
            "INSERT INTO sim_trading_strategy "
            "(stock_code, stock_name, strategy_key, group_key, combine, start_date, "
            " priority, max_position_pct, stop_loss_pct, created_at) "
            "VALUES (%s,%s,%s,'','or',%s,%s,%s,%s,NOW())",
            (code, (stock_name or "").strip(), sk, start_date or None,
             pri, max_pct, stop_pct))
        row = {"id": rid, "stock_code": code, "stock_name": stock_name or "",
               "strategy_key": sk, "strategy_name": meta.name,
               "timeframe": meta.timeframe, "start_date": _ymd(start_date),
               "enabled": True, "priority": pri,
               "max_position_pct": max_pct, "stop_loss_pct": stop_pct}
        return self._after_add(row, auto_replay)

    @_mount_write
    def add_combo(self, stock_code: str, strategy_keys: list[str],
                  combine: str = "or", stock_name: str = "",
                  start_date: Optional[str] = None,
                  priority: int = 5,
                  max_position_pct: float = 0.15,
                  stop_loss_pct: float = 0.08, *, auto_replay: bool = False) -> dict:
        """新增组合挂载项（股票 + 一组策略，共管一仓，按 or/and 合并）。

        Raises:
            ValueError: 代码非法 / 策略不存在或周期不支持 / 组合内策略重复 /
                        任一策略已挂在该股票上
        """
        code = _normalize_code(stock_code)
        pri, max_pct, stop_pct = _risk_fields(priority, max_position_pct, stop_loss_pct)
        keys = [str(k).strip() for k in (strategy_keys or []) if str(k or "").strip()]
        if not keys:
            raise ValueError("组合至少需要一个策略")
        if len(set(keys)) != len(keys):
            raise ValueError("组合内策略不能重复")
        if combine not in ("or", "and"):
            raise ValueError("combine 必须为 or/and")
        loader = get_strategy_loader()
        for k in keys:
            meta = loader.get_meta(k)
            if meta is None:
                raise ValueError(f"策略 {k} 不存在")
            if meta.timeframe not in _ALLOWED_TIMEFRAMES:
                raise ValueError(f"策略 {k}（{meta.timeframe}）不支持挂载模拟盘（仅 1d/1m）")
        # 允许同一组合混合日K(1d) + 分时(1m)：日K作方向门、分时作择时（同层内 or/and 合并）
        for k in keys:
            if self.db.execute(
                    "SELECT id FROM sim_trading_strategy "
                    "WHERE stock_code=%s AND strategy_key=%s", (code, k)):
                raise ValueError(f"{code} 已配置 {k}，无需重复添加")
        gk = uuid4().hex[:10]
        sql = ("INSERT INTO sim_trading_strategy "
               "(stock_code, stock_name, strategy_key, group_key, combine, start_date, "
               " priority, max_position_pct, stop_loss_pct, created_at) "
               "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())")
        try:
            self.db.execute_tx([
                (sql, (code, (stock_name or "").strip(), k, gk, combine, start_date or None,
                       pri, max_pct, stop_pct)) for k in keys])
        except IntegrityError as exc:
            if exc.args[0] != 1062:
                raise
            raise ValueError(f"{code} 已配置组合中的策略，请刷新清单后重试") from exc
        row = {"group_key": gk, "stock_code": code, "position_key": f"g:{gk}",
               "combine": combine, "strategies": keys, "start_date": _ymd(start_date),
               "enabled": True, "priority": pri,
               "max_position_pct": max_pct, "stop_loss_pct": stop_pct}
        return self._after_add(row, auto_replay)

    @_mount_write
    def set_route_enabled(self, route_id: int, enabled: bool) -> bool:
        n = self.db.execute_update(
            "UPDATE sim_trading_strategy SET enabled=%s WHERE id=%s AND group_key=''",
            (1 if enabled else 0, int(route_id)))
        return n > 0

    @_mount_write
    def set_combo_enabled(self, group_key: str, enabled: bool) -> bool:
        if not group_key.strip():
            return False
        n = self.db.execute_update(
            "UPDATE sim_trading_strategy SET enabled=%s WHERE group_key=%s",
            (1 if enabled else 0, group_key))
        return n > 0

    @_mount_write
    def remove_route(self, route_id: int) -> bool:
        return self._remove_mount("id=%s AND group_key=''", int(route_id))

    @_mount_write
    def remove_combo(self, group_key: str) -> bool:
        if not group_key.strip():
            return False
        return self._remove_mount("group_key=%s", group_key)

    def _remove_mount(self, where: str, value: int | str) -> bool:
        """先锁定待删除的挂载项，条件单过期和挂载删除必须同时提交。"""
        from client.services import sim_condition_orders as sco

        if not sco._ensure_table():
            raise RuntimeError("无法核验关联条件单，未卸载策略。")
        with transaction(self.db.get_conn()) as cur:
            cur.execute(f"SELECT id, group_key FROM sim_trading_strategy WHERE {where} FOR UPDATE", (value,))
            rows = cur.fetchall()
            if not rows:
                return False
            group = rows[0][1]
            if group:
                # 组合键随机生成，重新挂载不能接管旧仓。先核实数据库，再决定是否过期条件单。
                cur.execute("SELECT 1 FROM sim_position WHERE strategy_key=%s AND qty>0 LIMIT 1", (f"g:{group}",))
                if cur.fetchone():
                    raise SimConflictError("该组合仍有模拟持仓，删除后无法重新关联。可先暂停组合，"
                                           "待持仓清空后再删除。暂停期间策略和关联条件单均不执行。")
            ids = tuple(row[0] for row in rows)
            cur.execute("UPDATE trade_sim_condition_order SET status='expired' "
                        "WHERE mount_id IN %s AND status='pending'", (ids,))
            cur.execute("DELETE FROM sim_trading_strategy WHERE id IN %s", (ids,))
            return True

    @_mount_write
    def update_route(self, route_id: int, strategy_key: str) -> dict:
        """修改独立挂载项的策略（换用另一个策略，保留该挂载项记录）。

        Raises:
            LookupError: 挂载项不存在
            ValueError: 组合项应走组合接口 / 策略不存在或周期不支持 /
                        同股已挂该策略 / 该股在旧策略下有持仓（改后旧仓无法卖出）
        """
        rid = int(route_id)
        rows = self.db.execute(
            "SELECT id, stock_code, group_key, strategy_key "
            "FROM sim_trading_strategy WHERE id=%s", (rid,))
        if not rows:
            raise LookupError("挂载项不存在")
        r = rows[0]
        code = r["stock_code"]
        old = r["strategy_key"]
        sk = (strategy_key or "").strip()
        loader = get_strategy_loader()
        if r.get("group_key"):
            raise ValueError("组合项请通过组合接口修改")
        if sk == old:                              # 未变更，直接返回
            meta = loader.get_meta(old)
            return {"id": rid, "stock_code": code, "strategy_key": old,
                    "strategy_name": meta.name if meta else "",
                    "timeframe": meta.timeframe if meta else ""}
        meta = loader.get_meta(sk)
        if meta is None:
            raise ValueError(f"策略 {sk} 不存在")
        if meta.timeframe not in _ALLOWED_TIMEFRAMES:
            raise ValueError(f"策略 {sk}（{meta.timeframe}）不支持挂载模拟盘（仅 1d/1m）")
        if self.db.execute(
                "SELECT id FROM sim_trading_strategy "
                "WHERE stock_code=%s AND strategy_key=%s AND id<>%s",
                (code, sk, rid)):
            raise ValueError(f"{code} 已配置 {sk}，无需重复添加")
        if self.ledger.positions.get((old, code)):
            raise ValueError(
                f"{code} 在策略 {old} 下有持仓，改策略后该仓将无法卖出，请先删除或平仓")
        self.db.execute_update(
            "UPDATE sim_trading_strategy SET strategy_key=%s WHERE id=%s", (sk, rid))
        return {"id": rid, "stock_code": code, "strategy_key": sk,
                "strategy_name": meta.name, "timeframe": meta.timeframe}

    @_mount_write
    def update_combo(self, group_key: str, strategy_keys: list[str],
                     combine: str = "or") -> dict:
        """修改组合挂载项的策略集合与合并方式（保留 group_key，故持仓键不变）。

        Raises:
            LookupError: 组合不存在
            ValueError: 策略集合非法（空/重复/不存在/周期不支持）或与同股其他挂载项冲突
        """
        gk = (group_key or "").strip()
        if not gk:
            raise LookupError("组合不存在")
        rows = self.db.execute(
            "SELECT id, stock_code, stock_name, strategy_key, start_date, enabled, "
            "priority, max_position_pct, stop_loss_pct "
            "FROM sim_trading_strategy WHERE group_key=%s ORDER BY id", (gk,))
        if not rows:
            raise LookupError("组合不存在")
        code = rows[0]["stock_code"]
        name = rows[0]["stock_name"] or ""
        start_dt = rows[0].get("start_date")     # 新增行继承组合起始日
        keys = [str(k).strip() for k in (strategy_keys or []) if str(k or "").strip()]
        if not keys:
            raise ValueError("组合至少需要一个策略")
        if len(set(keys)) != len(keys):
            raise ValueError("组合内策略不能重复")
        if combine not in ("or", "and"):
            raise ValueError("combine 必须为 or/and")
        loader = get_strategy_loader()
        for k in keys:
            meta = loader.get_meta(k)
            if meta is None:
                raise ValueError(f"策略 {k} 不存在")
            if meta.timeframe not in _ALLOWED_TIMEFRAMES:
                raise ValueError(f"策略 {k}（{meta.timeframe}）不支持挂载模拟盘（仅 1d/1m）")
        for k in keys:
            if self.db.execute(
                    "SELECT id FROM sim_trading_strategy "
                    "WHERE stock_code=%s AND strategy_key=%s AND group_key<>%s",
                    (code, k, gk)):
                raise ValueError(f"{code} 已配置 {k}，无需重复添加")
        old_keys = [r["strategy_key"] for r in rows]
        # 条件单通过首行 id 绑定组合。替换首个策略也保留该 id，避免遗留悬空条件单。
        anchor = old_keys[0] if old_keys[0] in keys else next((k for k in keys if k not in old_keys), keys[0])
        stmts: list[tuple[str, tuple]] = []
        for k in [k for k in old_keys[1:] if k not in keys or k == anchor]:
            stmts.append((
                "DELETE FROM sim_trading_strategy "
                "WHERE stock_code=%s AND strategy_key=%s AND group_key=%s",
                (code, k, gk)))
        if anchor != old_keys[0]:
            stmts.append((
                "UPDATE sim_trading_strategy SET strategy_key=%s WHERE id=%s AND group_key=%s",
                (anchor, rows[0]["id"], gk)))
        for k in [k for k in keys if k not in old_keys and k != anchor]:
            stmts.append((
                "INSERT INTO sim_trading_strategy "
                "(stock_code, stock_name, strategy_key, group_key, combine, "
                " start_date, created_at) VALUES (%s,%s,%s,%s,%s,%s,NOW())",
                (code, name, k, gk, combine, start_dt)))
        stmts.append((
            "UPDATE sim_trading_strategy SET combine=%s, enabled=%s, priority=%s, "
            "max_position_pct=%s, stop_loss_pct=%s WHERE group_key=%s",
            (combine, int(all(r["enabled"] for r in rows)), rows[0]["priority"],
             rows[0]["max_position_pct"], rows[0]["stop_loss_pct"], gk)))
        self.db.execute_tx(stmts)
        return {"group_key": gk, "stock_code": code, "position_key": f"g:{gk}",
                "combine": combine, "strategies": keys}

    # ── tick 编排 ──

    def run_cycle(self, timeframe: str, force_window: bool = False) -> dict:
        """执行一轮：窗口门 → 结算 → 读挂载项 → 取价 → 评估合并 → 撮合。

        Args:
            timeframe: "1d" 或 "1m"（决定处理哪类挂载项与 bar_tag）
            force_window: 手动推进可跳过策略执行时段，仍须核验交易日和实时行情

        Returns:
            {"executed": [...], "errors": [...]}（可选 "skipped" 说明）
        """
        # 把先进入的实时轮次保护到最后一笔写入，日线与分时同时触发时顺序执行。
        with self._replay_lock:
            if self._replay_state.get("running"):
                return {"executed": [], "errors": [], "skipped": "replaying"}
            return self._run_cycle(timeframe, force_window)

    def _run_cycle(self, timeframe: str, force_window: bool) -> dict:
        """持有轮次锁后按当前时钟判断交易窗口并执行撮合。"""
        now = self._now()
        today = now.date()
        if not force_window and timeframe == "1m":
            cutoff = now.replace(hour=15, minute=10, second=0, microsecond=0)
            if self._condition_cleanup is None or self._condition_cleanup < cutoff <= now:
                try:
                    from client.services.sim_condition_orders import expire_due_orders
                    expire_due_orders(now)
                    self._condition_cleanup = now
                except Exception:
                    logger.exception("模拟盘检查过期条件单失败，将在下次轮次重试")
        try:
            sessions = self._cal().verified_days().days
        except ValueError:
            sessions = ()
        if not sessions or today < sessions[0] or today > sessions[-1]:
            return {"executed": [], "skipped": "calendar_unverified",
                    "errors": [{"error": "未核验当前交易日，请刷新交易日历。"}]}
        if today not in sessions:
            return {"executed": [], "errors": [], "skipped": "non_trading_day"}
        if not force_window:
            if trading_segment(now) is None:
                return {"executed": [], "errors": [], "skipped": "outside_hours"}
            if timeframe == "1d" and not self._daily_phase_ok(now):
                return {"executed": [], "errors": [], "skipped": "not_daily_phase"}
        self.ledger.settle(today)
        self._roll_day(today)
        errors: list[dict] = []
        try:
            market_blocked = market_stoploss_triggered(
                self._portfolio_rules(), self._index_closes, require_complete=True)
        except ValueError as exc:
            market_blocked = True
            errors.append({"error": f"{exc}，本轮已暂停买入，仍允许卖出。"})
        trading_day = today.strftime(_TRADING_DAY_FMT)
        items = [item for item in self.list_routes(enabled_only=True)
                 if not item.get("start_date") or item["start_date"] <= trading_day]
        # 高优先级先处理；同一优先级按挂载顺序稳定执行。总仓/单股上限在
        # _execute 内逐笔扣减预算，因此低优先级项自然被裁掉。
        items.sort(key=lambda item: (-item["priority"], item["id"]))
        held_codes = {code for _, code in self.ledger.positions}
        codes = dict.fromkeys([it["stock_code"] for it in items] + sorted(held_codes))
        price_map = self._fetch_prices(list(codes)) if codes else {}
        for code in codes:
            if code not in price_map:
                errors.append({"stock_code": code, "error": f"{_missing_live_quote(code, self._now())}，本轮不撮合该股。"})
        valuation_incomplete = not held_codes.issubset(price_map)
        if valuation_incomplete:
            market_blocked = True
            errors.append({"error": "持仓行情不完整，暂停买入及本轮净值更新。"})
        bar_tag = (today.strftime(_TRADING_DAY_FMT) if timeframe == "1d"
                   else now.strftime("%H%M"))
        executed: list[dict] = []
        for it in items:
            if it["stock_code"] not in price_map:
                continue
            try:
                positions = self._strategy_positions(it)
                if timeframe == "1d":
                    res = self._run_daily_item(it, positions, price_map, today,
                                               bar_tag, market_blocked, errors)
                else:
                    res = self._run_intraday_item(it, positions, price_map, today,
                                                  bar_tag, market_blocked, errors)
                if res:
                    executed.append(res)
            except Exception as e:  # noqa: BLE001 — 单条异常隔离，不中断其余
                logger.exception("模拟盘评估失败 %s/%s",
                                 it["stock_code"], it["position_key"])
                errors.append({"stock_code": it["stock_code"],
                               "position_key": it["position_key"], "error": str(e)})
        condition_errors: list[dict] = []
        try:
            executed.extend(self._check_condition_orders(price_map, today, timeframe, market_blocked=market_blocked,
                                                         routes=items, errors=condition_errors))
        except Exception as exc:
            logger.exception("条件单检查失败")
            condition_errors.append({"error": str(exc)})
        # 盘中只更新同一交易日的记录，覆盖开盘时点，且必须包含本轮条件单成交。
        if (executed or price_map) and not valuation_incomplete:
            try:
                required = {code for _, code in self.ledger.positions}
                if not required and not executed:
                    required = set(price_map)
                self._check_live_prices(price_map, today, required)
                self.ledger.record_nav(today)
            except ValueError as exc:
                errors.append({"error": f"{exc} 本轮不更新净值。"})
            except Exception:
                logger.exception("模拟盘记录净值失败")
                errors.append({"error": "模拟净值更新失败，请检查数据库后重试。"})
        result: dict[str, Any] = {"executed": executed, "errors": errors}
        if condition_errors:
            result["condition_errors"] = condition_errors
        elif not items and not executed and not errors:
            result["skipped"] = "no_routes"
        return result

    def _check_condition_orders(self, price_map: dict, today: date,
                                timeframe: str = "1m",
                                market_blocked: bool = False, routes: Optional[list[dict]] = None,
                                errors: Optional[list[dict]] = None) -> list[dict]:
        """77-SPEC 条件单检查：pending 单逐个判定触发 → _execute 撮合

        execute_fn 适配：把条件单参数包成 _execute 的 position_key/Signal；
        被拦截（T+1/涨跌停）返回 None → 条件单保持 pending。
        """
        from client.services import sim_condition_orders as sco

        mounted = {item["id"]: item for item in (routes if routes is not None else self.list_routes(enabled_only=True))}
        pending = sco.list_condition_orders(status="pending", now=self._now(), active_mount_ids=tuple(mounted))
        if not pending:
            return []
        extra = {od["stock_code"] for od in pending if od["mount_id"] is None and od["stock_code"] not in price_map}
        if extra:
            price_map.update(self._fetch_prices(sorted(extra)))
            if errors is not None:
                for code in sorted(extra - price_map.keys()):
                    errors.append({"stock_code": code, "error": f"{_missing_live_quote(code, self._now())}，条件单保持待触发。"})

        def _exec(mount_id: Optional[int], code: str, side: str, qty_pct: float,
                  reason: str, condition_id: int) -> Optional[dict]:
            item = mounted.get(mount_id) if mount_id is not None else None
            if mount_id is not None and (not item or item["stock_code"] != code):
                return None
            key = item["position_key"] if item else f"cond:{code}"
            quote = price_map[code]
            observed = float(quote.get("price") or quote.get("last"))
            sig = Signal(side=SignalSide.BUY if side == "buy" else SignalSide.SELL,
                         stock_code=code, price=observed, qty_pct=round(qty_pct * 100, 2),
                         reason=reason, strategy_key="condition-order")
            try:
                name = item["stock_name"] if item else quote.get("name") or code
                return self._execute(key, code, name, sig, price_map,
                                     today, bar_tag=f"cond:{condition_id}", route_risk=item, market_blocked=market_blocked,
                                     condition_id=condition_id)
            except Exception as exc:
                if errors is None:
                    raise
                logger.exception("条件单 %s 撮合失败", condition_id)
                errors.append({"condition_id": condition_id, "stock_code": code, "error": str(exc)})
                return None

        return sco.check_condition_orders(_exec, price_map, self._now(), pending=pending)

    def _split_item(self, item: dict) -> tuple[list[dict], list[dict]]:
        """把挂载项的策略按 timeframe 拆成 (日K策略, 分时策略)"""
        loader = get_strategy_loader()
        d1: list[dict] = []
        m1: list[dict] = []
        for s in item["strategies"]:
            meta = loader.get_meta(s["key"])
            (d1 if (meta and meta.timeframe == "1d") else m1).append(s)
        return d1, m1

    def _eval_group(self, item: dict, strategies: list[dict], positions: dict,
                    errors: list[dict] | None) -> Optional[Signal]:
        """无效信号记入本轮错误，按缺席参与组合计算，不污染其他成员。"""
        code = item["stock_code"]
        results: list[Signal | None] = []
        for strategy in strategies:
            try:
                vote = self._eval_strategy(code, item.get("stock_name") or "", strategy["key"],
                                           strategy["timeframe"], positions)
            except ValueError as exc:
                if errors is None:
                    raise
                errors.append({"stock_code": code, "position_key": item["position_key"], "error": str(exc)})
                vote = None
            results.append(vote)
        return self._combine(results, item.get("combine", "or"))

    def _sim_config(self) -> dict:
        if self._sim_cfg is None:
            try:
                from client.services.app_config import section
                self._sim_cfg = section("sim") or {}
            except Exception as e:  # noqa: BLE001
                logger.debug("读取 sim 配置失败: %s", e)
                self._sim_cfg = {}
        return self._sim_cfg

    def _daily_phase_ok(self, now: datetime) -> bool:
        """按配置筛选日线轮次，各标的还须核对所在市场的交易阶段。"""
        fill = str(self._sim_config().get("daily_fill_at") or "open").lower()
        t = now.time()
        if fill == "close":
            return dtime(14, 55) <= t <= dtime(15, 0)
        return dtime(9, 30) <= t <= dtime(9, 35)

    def _daily_fill_time(self) -> str:
        """历史日线采用开盘或收盘价，收盘价在 15:00 才可用于撮合。"""
        fill = str(self._sim_config().get("daily_fill_at") or "open").lower()
        return "15:00" if fill == "close" else "09:30"

    @staticmethod
    def _hhmm_from_dt(dt: Any) -> Optional[str]:
        """信号 dt（"YYYYMMDDHHMMSS"）→ "HH:MM"；格式不足返回 None"""
        s = str(dt or "")
        return f"{s[8:10]}:{s[10:12]}" if len(s) >= 12 else None

    def _fetch_prices(self, codes: list[str]) -> dict:
        """取实时价并压成 {code: {"buy": 卖一, "sell": 买一, "last": 最新}}"""
        price_map: dict[str, dict] = {}
        try:
            market = self.market
            quotes = market.get_realtime_quotes(codes) or {}
        except Exception as e:  # noqa: BLE001 — 取价异常在本轮表现为缺少有效行情
            logger.info("模拟盘取实时价失败: %s", e)
            quotes = {}
        now = self._now()
        for code in codes:
            if _closing_auction(code, now):
                continue
            q = quotes.get(code) if isinstance(quotes, dict) else None
            if not isinstance(q, dict):
                continue
            try:
                reading = live_qmt_price(code, q, now)
                if reading is None:
                    continue
                last = float(reading[1])
                prior = positive_decimal(q.get("reference_close_observed", q.get("last_close")))
                pre = float(prior) if prior is not None else None
                ask, bid = q.get("ask_prices") or [], q.get("bid_prices") or []
                ask1 = _bar_number(ask[0], volume=True) if ask else 0.0
                bid1 = _bar_number(bid[0], volume=True) if bid else 0.0
                volume = _bar_number(q.get("volume"), volume=True)
                # 只有同一有效报价内的原生上下限可用来双向验价，不把常规推算当作当日合约。
                up, down = quote_limit_prices(code, None, positive_decimal(q.get("up_stop")),
                                              positive_decimal(q.get("down_stop")))
                if volume > 0 and 0 < ask1 < bid1:
                    logger.warning("模拟盘 %s 买一高于卖一，本轮跳过。", code)
                    continue
                # 零量不使用盘口成交，仍需核对会写入持仓估值的最新价。
                observed = (last, ask1, bid1) if volume > 0 else (last,)
                if up and any(p and not down <= p <= up for p in observed):
                    logger.warning("模拟盘 %s 实时报价超出当日涨跌停区间，本轮跳过。", code)
                    continue
                if not up and pre:
                    up, down = limit_prices(pre, code)
                if not 0 < down < up:
                    continue
            except (KeyError, TypeError, ValueError, OverflowError):
                logger.warning("模拟盘 %s 行情结构或数值无效", code)
                continue
            price_map[code] = {"buy": ask1 if ask1 > 0 else last,
                               "sell": bid1 if bid1 > 0 else last, "last": last,
                               "up": up or None, "down": down or None,
                               "as_of": reading[0], "market": market, "name": q.get("name"),
                               "suspended": is_suspended(q.get("volume"))}
            if last > 0:
                self.ledger.mark_price(code, last)
        return price_map

    def _check_live_prices(self, price_map: dict, today: date, codes: set[str]) -> datetime:
        """评估或查询耗时后，按实际撮合时刻重新核验行情源和价格时效。"""
        market = self.market
        now = self._now()
        if now.date() != today or trading_segment(now) is None:
            raise ValueError("行情已跨交易日或交易时段。")
        for code in codes:
            if _closing_auction(code, now):
                raise ValueError(f"{code} 已进入收盘集合竞价，不能按实时盘口撮合。")
            quote = price_map.get(code) or {}
            stamp = quote.get("as_of")
            if (quote.get("market") is not market or not isinstance(stamp, datetime)
                    or not quote_is_live(stamp, now)):
                raise ValueError(f"{code} 行情已过期、缺失或数据源已切换。")
        return now

    def _strategy_positions(self, item: dict) -> dict:
        """独立挂载只读自身仓位，同一组合共享其组合仓位。总仓风控仍查全账本。"""
        code = item["stock_code"]
        pos = self.ledger.positions.get((item["position_key"], code))
        return {code: {"qty": pos["qty"], "cost": pos["avg_price"]}} if pos else {}

    def _eval_strategy(self, code: str, name: str, strategy_key: str,
                       timeframe: str, positions: dict) -> Optional[Signal]:
        """日线信号只在下一交易日有效，分钟信号只在同一交易段的下一分钟有效。"""
        evaluation = self.runner.evaluate(
            Route(stock_code=code, stock_name=name, strategy_key=strategy_key),
            positions)
        if evaluation.status in ("failed", "insufficient_data"):
            raise ValueError(f"{strategy_key} 策略评估失败或行情数据不足。")
        sig: Optional[Signal] = evaluation.signal
        if sig is None or sig.side is SignalSide.HOLD:
            return None
        observed = evaluation.observed_at
        now = self._now()
        if timeframe == "1d":
            sessions = self._cal().verified_days().days
            i = bisect_left(sessions, now.date())
            if (not 0 < i < len(sessions) or sessions[i] != now.date()
                    or observed != sessions[i - 1].strftime(_TRADING_DAY_FMT)):
                raise ValueError(f"{strategy_key} 日线信号未匹配上一交易日（来源 {observed or '未知'}）。")
        elif timeframe == "1m":
            previous = now - timedelta(minutes=1)
            expected = previous.strftime("%Y%m%d%H%M")
            if (trading_segment(now) is None or trading_segment(previous) != trading_segment(now)
                    or observed not in (expected, expected + "00")):
                raise ValueError(f"{strategy_key} 信号未匹配本交易时段上一分钟（来源 {observed or '未知'}）。")
        else:
            raise ValueError(f"{strategy_key} 策略周期不可用于模拟撮合。")
        return sig

    @staticmethod
    def _combine(results: list[Optional[Signal]], mode: str) -> Optional[Signal]:
        """合并组内各策略结果（含 hold=None）→ 单一信号（None=不动）。

        OR：任一 buy → buy；任一 sell → sell；同时出现时 **sell 优先**（保守）。
        AND：组内**全部**策略都 buy → buy，都 sell → sell；任一缺席（hold）→ 不动。
        """
        present = [s for s in results if s is not None]
        if not present:
            return None
        sides = [s.side for s in present]
        if mode == "and":
            if len(present) != len(results):       # 有策略未发信号（hold）
                return None
            if all(s is SignalSide.BUY for s in sides):
                target = SignalSide.BUY
            elif all(s is SignalSide.SELL for s in sides):
                target = SignalSide.SELL
            else:
                return None
        else:  # or
            if SignalSide.SELL in sides:
                target = SignalSide.SELL
            elif SignalSide.BUY in sides:
                target = SignalSide.BUY
            else:
                return None
        return next(s for s in present if s.side is target)

    def _cooldown_min(self, strategy_key: str) -> int:
        """1m 策略的同向冷却分钟数（= 策略 debounce_bars；1 bar 即 1 分钟）

        仅对分时策略生效：日K tick 每天一次、去重键已按交易日隔离，无需分钟冷却。
        未声明 debounce_bars 的策略返回 0（不冷却）。
        """
        meta = get_strategy_loader().get_meta(strategy_key)
        if meta is None or meta.timeframe != "1m" or not meta.default_params:
            return 0
        return int(meta.default_params.get("debounce_bars") or 0)

    def _execute(self, position_key: str, code: str, name: str, sig: Signal,
                 price_map: dict, today: date, bar_tag: str,
                 trade_date: Optional[date] = None,
                 broadcast: bool = True,
                 cooldown_min: int = 0,
                 trade_time: Optional[str] = None,
                 route_risk: Optional[dict] = None,
                 market_blocked: bool = False, condition_id: Optional[int] = None,
                 minute_signal: bool = False) -> Optional[dict]:
        """对（合并后的）信号撮合：去重 → 同向冷却 → SimLedger → WS 广播

        trade_date: 成交写入日期（默认今天；历史重演传逐日日期）
        broadcast: 是否广播/通知（历史重演关闭，避免刷屏）
        cooldown_min: 同向冷却分钟数（仅实时 1m tick 传；>0 时同 (挂载项,股票,方向)
            在此分钟数内不重复成交）
        trade_time: 成交日内时刻 "HH:MM"（缺省取当前时刻；历史重演由调用方按
            信号 bar 时间/成交规则传入）
        """
        dedup_key = (f"{today.strftime(_TRADING_DAY_FMT)}:{position_key}:{code}:"
                     f"{sig.side.value}:{bar_tag}")
        if condition_id is not None:
            dedup_key = f"cond:{condition_id}"
        if dedup_key in self._fired:
            return None
        cooldown_key = (position_key, code, sig.side.value)
        if trade_date is None and cooldown_min > 0:
            last = self._cooldown_at.get(cooldown_key)
            if last is not None and (self._now() - last).total_seconds() < cooldown_min * 60:
                return None
        pm = price_map.get(code) or {}
        if trade_date is None and not pm:
            return None
        if pm.get("suspended"):          # 停牌不成交
            return None

        def fill_time() -> str:
            """在风控查询之后、写入之前检查报价，历史重演只使用重演时间。"""
            if trade_date is not None:
                return trade_time or self._now().strftime("%H:%M")
            required = {code}
            if sig.side is SignalSide.BUY:
                required.update(symbol for _, symbol in self.ledger.positions)
            now = self._check_live_prices(price_map, today, required)
            if condition_id is None and bar_tag not in (now.strftime(_TRADING_DAY_FMT), now.strftime("%H%M")):
                raise ValueError("分时撮合已跨分钟，本轮信号失效。")
            if minute_signal and pm["as_of"].strftime("%H%M") != bar_tag:
                raise ValueError("盘口报价早于分钟信号形成时刻，本轮不撮合。")
            return now.strftime("%H:%M")

        if sig.side is SignalSide.BUY:
            price = pick_price("buy", pm, sig.price)
            up = pm.get("up")
            if price <= 0 or (up is not None and price >= up):   # 涨停买不进
                return None

            buy_amount = (float(Decimal(str(BUY_AMOUNT)) * Decimal(str(sig.qty_pct)) / 100)
                          if condition_id is not None else BUY_AMOUNT)
            rules = self._portfolio_rules()
            risk_capital = positive_decimal(rules.get("account_capital", 100000.0))
            if risk_capital is None or not math.isfinite(float(risk_capital)):
                raise ValueError("账户风险资本必须为有限正数。")
            capital = float(risk_capital)
            snap = self.ledger.snapshot()
            stock_value = sum(
                Decimal(str(p["market_value"]))
                for p in snap.get("positions", []) if p.get("stock_code") == code
            )
            if route_risk is not None:
                max_pct = float(route_risk.get("max_position_pct") or 0.15)
                if stock_value + Decimal(str(buy_amount)) > risk_capital * Decimal(str(max_pct)):
                    logger.info("单股仓位上限拦截 %s：当前 %.2f + 买入 %.2f > %.2f%%*%.2f",
                                code, stock_value, buy_amount, max_pct * 100, capital)
                    return None
            allowed, reason = check_buy(
                rules,
                position_value=float(snap.get("market_value") or 0),
                total_asset=capital,
                buy_amount=buy_amount,
                market_blocked=market_blocked,
                daily_loss_pct=self._daily_loss_pct(capital),
            )
            if not allowed:
                logger.info("组合风控拦截 %s：%s", code, reason)
                return None
            res = self.ledger.fill_buy(position_key, code, name, price,
                                       dedup_key=dedup_key, reason=sig.reason or "",
                                       trade_date=trade_date or today, trade_time=fill_time(), amount=buy_amount,
                                       condition_id=condition_id, trigger_price=sig.price, last_price=pm["last"])
        else:
            price = pick_price("sell", pm, sig.price)
            down = pm.get("down")
            if price <= 0 or (down is not None and price <= down):  # 跌停卖不出
                return None
            res = self.ledger.fill_sell(position_key, code, price,
                                        qty_pct=sig.qty_pct, dedup_key=dedup_key,
                                        reason=sig.reason or "", trade_date=trade_date or today,
                                        trade_time=fill_time(), condition_id=condition_id, trigger_price=sig.price,
                                        last_price=pm["last"])
        if res is None:
            return None
        res["reason"] = sig.reason or ""
        self._fired.add(dedup_key)
        if trade_date is None and cooldown_min > 0:
            self._cooldown_at[cooldown_key] = self._now()
        if broadcast:
            self._broadcast(res)
        return res

    def _portfolio_rules(self) -> dict:
        """组合级风控规则（懒加载并缓存）"""
        if self._rules is None:
            self._rules = load_rules()
        return self._rules

    def _daily_loss_pct(self, capital: float) -> float:
        """用上个交易日的净值计算当日亏损，查询失败交由轮次报告并阻止买入。"""
        prev = self.ledger.previous_pnl()
        if prev is None:
            return 0.0
        current = Decimal(str(self.ledger.snapshot()["total_pnl"]))
        loss = Decimal(str(prev)) - current
        return max(0.0, float(loss / Decimal(str(capital))))

    def _stop_loss_signal(self, item: dict, price_map: dict) -> Optional[Signal]:
        """路由止损：价格跌破成本价 × (1-stop_loss_pct) 时强制全平。"""
        code = item["stock_code"]
        pos = self.ledger.positions.get((item["position_key"], code))
        if not pos or pos.get("qty", 0) <= 0:
            return None
        stop_pct = float(item.get("stop_loss_pct") or 0.08)
        cost = float(pos.get("avg_price") or 0)
        pm = price_map.get(code) or {}
        price = pick_price("sell", pm, float(pm.get("last") or 0))
        if cost <= 0 or price <= 0 or Decimal(str(price)) > Decimal(str(cost)) * (1 - Decimal(str(stop_pct))):
            return None
        strategy_key = ((item.get("strategies") or [{}])[0].get("key") or "")
        return Signal(
            side=SignalSide.SELL, stock_code=code, price=price, qty_pct=100.0,
            reason=f"路由止损：现价{price:.2f}跌破成本{cost:.2f}的{stop_pct * 100:.1f}%",
            strategy_key=strategy_key,
        )

    def _index_closes(self, code: str, lookback: int) -> list:
        """指数当天的日线尚未收完，剔除后按交易日历验证窗口。"""
        k = self.market.get_kline(code, period="1d", count=lookback + 2)
        return _index_window(_index_by_date(code, k), self._cal().verified_days().days,
                             self._now().date(), lookback)

    def _run_daily_item(self, item: dict, positions: dict, price_map: dict,
                        today: date, bar_tag: str,
                        market_blocked: bool = False, errors: list[dict] | None = None) -> Optional[dict]:
        """只挂日K策略的项：日K信号在该时点（开盘/尾盘）成交；混合项交给分时 cycle"""
        d1, m1 = self._split_item(item)
        if not d1 or m1:
            return None
        sig = self._stop_loss_signal(item, price_map)
        if sig is None:
            sig = self._eval_group(item, d1, positions, errors)
        if sig is None:
            return None
        return self._execute(item["position_key"], item["stock_code"],
                             item.get("stock_name") or "", sig, price_map,
                             today, bar_tag, market_blocked=market_blocked,
                             route_risk=item)

    def _run_intraday_item(self, item: dict, positions: dict, price_map: dict,
                           today: date, bar_tag: str,
                           market_blocked: bool = False, errors: list[dict] | None = None) -> Optional[dict]:
        """含分时策略的项：日K策略作方向门（若有），分时策略择时成交"""
        d1, m1 = self._split_item(item)
        if not m1:
            return None
        code = item["stock_code"]
        name = item.get("stock_name") or ""
        timing = self._stop_loss_signal(item, price_map)
        minute_signal = timing is None
        if timing is None:
            timing = self._eval_group(item, m1, positions, errors)
        if timing is None:
            return None
        if minute_signal and d1:
            gate = self._eval_group(item, d1, positions, errors)
            if gate is None or gate.side is not timing.side:
                return None   # 日K门控：方向须一致
        return self._execute(item["position_key"], code, name, timing,
                             price_map, today, bar_tag,
                             cooldown_min=self._cooldown_min(timing.strategy_key),
                             market_blocked=market_blocked, route_risk=item, minute_signal=minute_signal)

    def _broadcast(self, trade: dict) -> None:
        try:
            from client.services.market_ws import broadcast
            broadcast({"topic": "sim_trade", "type": "trade", "data": trade})
        except Exception as e:  # noqa: BLE001 — 广播失败不影响撮合
            logger.debug("模拟盘 WS 广播失败: %s", e)
        try:
            from client.services.notification import create_notification
            side = "买入" if trade.get("side") == "buy" else "卖出"
            create_notification(
                "success", "模拟盘成交",
                f"{side} {trade.get('stock_code')} {trade.get('qty')} 股 @ {trade.get('price')}",
                source="sim")
        except Exception as e:  # noqa: BLE001 — 通知失败不影响撮合
            logger.debug("模拟盘通知写入失败: %s", e)

    def _roll_day(self, today: date) -> None:
        """跨自然日重置内存去重集合"""
        d = today.strftime(_TRADING_DAY_FMT)
        if d != self._fired_day:
            self._fired_day = d
            self._fired.clear()

    # ── 历史重演 ──

    def _begin_replay(self) -> bool:
        """置重演运行标志（同步/异步共用，防与实时 tick 并发写账本）"""
        if not self._replay_lock.acquire(blocking=False):
            return False
        try:
            if self._replay_state.get("running"):
                return False
            self._replay_state = {"running": True, "done": 0, "total": 0,
                                  "current": None, "error": None, "result": None}
            return True
        finally:
            self._replay_lock.release()

    def _end_replay(self) -> None:
        """释放重演标志，此后才允许实时轮次写入账本。"""
        with self._replay_lock:
            self._replay_state["running"] = False

    def replay(self, *, start_date: Optional[str] = None,
               end_date: Optional[str] = None, reset: bool = True) -> dict:
        """历史重演（同步，阻塞）：重置账本后逐交易日重放策略（类回测）

        与实时 tick 共用 SimLedger 与撮合口径（matching.py）。
        进行中再次调用（含与后台重演竞争）→ RuntimeError，由 API 层转 409。

        Args:
            start_date: 全局兜底/过滤起始日；各挂载项自带 start_date 优先，
                        本参数仅为缺省项兜底并全局过滤成交日
            end_date: 截止日（None=最新可得）
            reset: 是否先清空账本（默认 True）

        Returns:
            {"reset","days","started","ended","trades","errors"}
        """
        if not self._begin_replay():
            raise ReplayBusyError("模拟盘正在执行实时轮次或历史重演，请稍后重试")
        return self._run_replay(start_date, end_date, reset)

    def _run_replay(self, start_date: Optional[str], end_date: Optional[str], reset: bool) -> dict:
        """同步与后台重演发布相同的结果，拒绝或失败均不会伪装成完成。"""
        try:
            res = self._replay_impl(start_date=start_date, end_date=end_date, reset=reset)
            if res["days"]:
                self._replay_state["result"] = {
                    "days": res["days"], "trades": len(res["trades"]),
                    "errors": len(res["errors"]), "started": res["started"],
                    "ended": res["ended"]}
            else:
                self._replay_state["error"] = res["error"]
            return res
        except Exception:
            self._replay_state["error"] = "重演未完成，请检查行情与模拟账本写入日志。"
            raise
        finally:
            self._end_replay()

    def _replay_impl(self, *, start_date: Optional[str] = None,
                     end_date: Optional[str] = None, reset: bool = True) -> dict:
        """重演主体（调用前须已 _begin_replay）。

        口径（与实时 tick 对齐、消除前视）：
        - 日线：T 日收盘算出的信号 → T+1 交易日按开盘/收盘（`sim.daily_fill_at`）
          成交；首日无前置信号不成交，末日信号留待未来。
        - 分时：当日分钟 bar 信号按信号价成交；日K方向门用**前一交易日**信号
          （当日日K在盘中是不完整 bar，实时亦然，取前一日保守无前视）。
        - 每日收盘 mark_price 后再记净值，浮盈随行情走动。
        """
        from client.services.backtrader_engine import BacktraderEngine

        items = self.list_routes(enabled_only=True)
        items.sort(key=lambda item: (-item["priority"], item["id"]))
        loader = get_strategy_loader()
        errors: list[dict] = []
        if not items:
            errors.append({"error": "没有已启用的挂载项。"})
        plans: list[dict] = []
        intraday_plans: list[dict] = []
        all_dates: set[str] = set()
        start_ymd = _ymd(start_date)
        end_ymd = _ymd(end_date)
        now = self._now()
        try:
            sessions = self._cal().verified_days().days if items else ()
        except ValueError as exc:
            errors.append({"error": str(exc)})
            sessions = ()
            items = []

        for it in items:
            code = it["stock_code"]
            kline = self._replay_kline(code, end_date)
            if not kline or not kline.get("close"):
                errors.append({"stock_code": code, "error": "缺少通达信日 K 数据，请在数据中心核验归档。"})
                continue
            try:
                if kline.get("code", code) != code:
                    raise ValueError("日线股票代码不符。")
                bars = self._bars_index(kline)
            except ValueError as exc:
                errors.append({"stock_code": code, "error": str(exc)})
                continue
            item_start = max(_ymd(it.get("start_date")) or "", start_ymd or "") or None
            eligible = {d for d in bars if (not item_start or d >= item_start)
                        and (not end_ymd or d <= end_ymd)}
            if not eligible:
                errors.append({"stock_code": code, "error": "所选时段内没有可回放的交易日。"})
                continue
            prev_day: dict[str, str] = {}
            calendar_valid = True
            for d in sorted(eligible):
                day = date.fromisoformat(d)
                if day > now.date() or (day == now.date() and now.time() < dtime(15)):
                    errors.append({"stock_code": code, "date": d, "error": f"{d} 尚未收盘，不可用作历史重演。"})
                    calendar_valid = False
                    break
                idx = bisect_left(sessions, day)
                if idx >= len(sessions) or sessions[idx] != day:
                    errors.append({"stock_code": code, "date": d, "error": f"交易日历未核验 {d}。"})
                    calendar_valid = False
                    break
                prev = sessions[idx - 1].strftime(_TRADING_DAY_FMT) if idx else None
                if prev and prev in bars and bars[prev]["volume"] > 0:
                    prev_day[d] = prev
                    bars[d]["pre_close"] = bars[prev]["close"]
                else:
                    bars[d]["pre_close"] = None
                    if d != next(iter(bars)) and prev not in bars:
                        errors.append({"stock_code": code, "date": d, "skipped": True,
                                       "error": f"缺少前一交易日 {prev} 的日线，已跳过该日日线信号撮合。"})
            if not calendar_valid:
                continue
            d1, m1 = self._split_item(it)
            sig_by_key: dict[str, dict] = {}
            for s in d1:
                meta = loader.get_meta(s["key"])
                merged = dict(meta.default_params) if meta and meta.default_params else {}
                try:
                    r = BacktraderEngine().run(s["key"], code, kline=kline,
                                               params=merged, signal_only=True,
                                               record_signals=True)
                except Exception:
                    logger.exception("重演评估失败 %s/%s", code, s["key"])
                    errors.append({"stock_code": code, "strategy_key": s["key"],
                                   "error": "日线策略评估失败。"})
                    continue
                if r.get("error"):
                    errors.append({"stock_code": code, "strategy_key": s["key"], "error": r["error"]})
                    continue
                sig_by_key[s["key"]] = {x.get("date"): x
                                        for x in (r.get("signals") or [])}
            if len(sig_by_key) != len(d1):
                continue
            if d1 and not m1:                 # 混合挂载的日线只负责方向，不能另成交一笔
                plans.append({"item": it, "pk": it["position_key"], "code": code,
                              "name": it.get("stock_name") or "",
                              "start": item_start, "keys": [s["key"] for s in d1],
                              "sigs": sig_by_key, "mode": it.get("combine", "or"),
                              "bars": bars, "prev": prev_day})
                all_dates |= eligible
            if m1:                             # 分时策略项：逐日取分钟，按 bar 信号
                day_sigs, day_meta = self._build_intraday_sigs(
                    code, m1, bars, item_start, end_ymd, loader, errors,
                    it.get("combine", "or"))
                if day_meta:
                    intraday_plans.append({
                        "item": it, "pk": it["position_key"], "code": code,
                        "name": it.get("stock_name") or "", "start": item_start,
                        "d1": [s["key"] for s in d1], "gate": sig_by_key,
                        "day_sigs": day_sigs, "day_meta": day_meta,
                        "mode": it.get("combine", "or"),
                        "bars": bars, "prev": prev_day})
                    all_dates |= set(day_meta) & eligible
                else:
                    errors.append({"stock_code": code, "error": "所选时段内没有可用分时数据。"})

        dates = sorted(all_dates)
        blocking = next((e for e in errors if not e.get("skipped")), None)
        blocked_days: set[str] = set()
        if dates and not blocking:
            try:
                blocked_days = self._replay_market_stops(dates, sessions)
            except ValueError as exc:
                blocking = {"error": str(exc)}
                errors.append(blocking)

        def rejected(detail: dict) -> dict:
            """取数失败和交易中发现缺价均不能把部分账本报为成功。"""
            message = f"未重演，已保留原模拟账本。{detail.get('stock_code', '')} {detail['error']}"
            return {"reset": False, "days": 0, "started": None, "ended": None,
                    "trades": [], "errors": errors or [detail], "error": message}

        if blocking or not dates:
            return rejected(blocking or {"error": "所选时段内没有可用行情。"})

        # 准备行情和计算策略不占用账本事务。只有完整写入成功，才清除实时去重状态。
        previous_fired = self._fired
        self._fired = set()
        try:
            with self.ledger.replay_transaction(reset=reset):
                executed = self._apply_replay(dates, plans, intraday_plans, blocked_days, errors)
        except _ReplayValuationGap as exc:
            self._fired = previous_fired
            self._replay_state.update({"done": 0, "total": 0, "current": None})
            errors.append(exc.detail)
            return rejected(exc.detail)
        except BaseException:
            self._fired = previous_fired
            raise
        self._fired.clear()
        self._cooldown_at.clear()
        return {"reset": reset, "days": len(dates), "started": dates[0], "ended": dates[-1],
                "trades": executed, "errors": errors}

    def _replay_market_stops(self, dates: list[str], sessions: tuple[date, ...]) -> set[str]:
        """写账前一次读取指数，按各模拟交易日当时可见的收盘窗口判定止损。"""
        from client.services.qmt_fallback import kline_from_mysql

        rules = self._portfolio_rules()
        stop = rules.get("market_stoploss", {})
        if isinstance(stop, dict) and stop.get("enabled", False) is False:
            return set()

        index: dict[str, Any] = {}
        blocked: set[str] = set()
        first = bisect_left(sessions, date.fromisoformat(dates[0]))
        end = bisect_left(sessions, date.fromisoformat(dates[-1]))

        def window(code: str, lookback: int) -> list:
            if not index:
                kline = kline_from_mysql(code, "1d", count=end - first + lookback + 2,
                                         end_date=dates[-1], tdx_only=True)
                index.update(_index_by_date(code, kline))
            return _index_window(index, sessions, day, lookback)

        for d in dates:
            day = date.fromisoformat(d)
            try:
                if market_stoploss_triggered(rules, window, require_complete=True):
                    blocked.add(d)
            except ValueError as exc:
                raise ValueError(f"{d} 大盘止损校验失败，{exc}") from exc
        return blocked

    def _apply_replay(self, dates: list[str], plans: list[dict], intraday_plans: list[dict],
                      blocked_days: set[str], errors: list[dict]) -> list[dict]:
        """同日所有挂载项先按行情时刻排序，同刻按优先级和挂载顺序撮合。"""
        executed: list[dict] = []
        daily_time = self._daily_fill_time().replace(":", "") + "00"
        bars_by_code = {plan["code"]: plan["bars"] for plan in plans + intraday_plans}
        for i, d in enumerate(dates):
            # 账户日期是多个标的的并集。先核对已持仓证券，防止沿用昨日价格做今日风控和净值。
            for code in sorted({code for _, code in self.ledger.positions}):
                bar = bars_by_code.get(code, {}).get(d)
                if bar is None:
                    raise _ReplayValuationGap(code, d)
                if not bar["volume"]:
                    errors.append({"stock_code": code, "date": d, "skipped": True,
                                   "error": f"{d} 日线没有可核验的正成交量，跳过该股成交，按当日归档收盘价估值。"})
            day = date.fromisoformat(d)
            self.ledger.settle(day)
            events: list[tuple[str, dict, Optional[Signal], dict]] = []
            for plan in plans:
                bar = plan["bars"].get(d)
                if not bar or (plan["start"] and d < plan["start"]):
                    continue
                self.ledger.mark_price(plan["code"], bar["open"])
                sig_day = plan["prev"].get(d)
                if not sig_day or not bar["volume"]:
                    continue
                results = [self._dict_to_signal(plan["code"], k, plan["sigs"][k].get(sig_day))
                           for k in plan["keys"]]
                events.append((d + daily_time, plan, self._combine(results, plan["mode"]),
                               self._replay_price_map(plan["code"], bar)))
            for ip in intraday_plans:
                meta = ip["day_meta"].get(d)
                if not meta or not ip["bars"][d]["volume"]:
                    continue
                gate = None
                gate_day = ip["prev"].get(d)
                if ip["d1"] and gate_day:
                    gr = [self._dict_to_signal(ip["code"], k, ip["gate"][k].get(gate_day))
                          for k in ip["d1"]]
                    gate = self._combine(gr, ip["mode"])
                signals = dict(ip["day_sigs"].get(d, []))
                for dt, (price, volume) in meta["quotes"].items():
                    if volume <= 0:
                        continue
                    signal = signals.get(dt)
                    if signal and ip["d1"] and (gate is None or gate.side is not signal.side):
                        signal = None
                    pm = self._replay_intraday_price_map(ip["code"], meta, price, volume)
                    events.append((dt, ip, signal, pm))

            events.sort(key=lambda e: (e[0], -e[1]["item"]["priority"], e[1]["item"]["id"]))
            for dt, group in groupby(events, key=lambda e: e[0]):
                batch = list(group)
                # 在任何仓位检查前统一更新可见的价格，避免各挂载项先后次序改变估值。
                for _, plan, _, pm in batch:
                    self.ledger.mark_price(plan["code"], pm["last"])
                for _, plan, signal, pm in batch:
                    prices = {plan["code"]: pm}
                    sig = self._stop_loss_signal(plan["item"], prices) or signal
                    if sig is None:
                        continue
                    minute = "day_meta" in plan
                    res = self._execute(plan["pk"], plan["code"], plan["name"], sig, prices,
                                        day, dt if minute else "1d", trade_date=day, broadcast=False,
                                        trade_time=self._hhmm_from_dt(dt), route_risk=plan["item"],
                                        market_blocked=d in blocked_days)
                    if res:
                        trade = dict(res, trade_date=d)
                        if minute:
                            trade["dt"] = dt
                        executed.append(trade)
            for plan in plans + intraday_plans:
                bar = plan["bars"].get(d)
                if bar:
                    self.ledger.mark_price(plan["code"], bar["close"])
            self.ledger.record_nav(day)
            self._replay_state.update({"done": i + 1, "total": len(dates), "current": d})
        return executed

    def replay_async(self, *, start_date: Optional[str] = None,
                     end_date: Optional[str] = None) -> bool:
        """后台线程启动历史重演（重置账本）；已在运行返回 False

        回放期间 run_cycle 会跳过（避免与实时 tick 竞争账本）。
        """
        if not self._begin_replay():
            return False

        def _run() -> None:
            try:
                self._run_replay(start_date, end_date, True)
            except Exception:
                logger.exception("历史重演失败")

        t = threading.Thread(target=_run, daemon=True, name="sim-replay")
        self._replay_thread = t
        try:
            t.start()
        except RuntimeError:
            self._replay_state["error"] = "未能启动后台重演，请稍后重试。"
            self._end_replay()
            logger.exception("启动重演线程失败")
            return False
        return True

    def replay_status(self) -> dict:
        """历史重演进度（供前端轮询）"""
        st = self._replay_state
        return {"running": bool(st.get("running")), "done": st.get("done", 0),
                "total": st.get("total", 0), "current": st.get("current"),
                "result": st.get("result"), "error": st.get("error")}

    @staticmethod
    def _replay_kline(code: str, end_date: Optional[str] = None) -> Optional[dict]:
        """重演用日K：直接取库内历史（不走 QMT，保证可回溯；大 count 覆盖预热）"""
        from client.services.qmt_fallback import kline_from_mysql
        return kline_from_mysql(code, "1d", count=2000, end_date=end_date, tdx_only=True)

    def _build_intraday_sigs(self, code: str, m1: list[dict], bars: dict,
                             start: Optional[str], end_ymd: Optional[str],
                             loader: Any, errors: list[dict],
                             mode: str = "or") -> tuple[dict, dict]:
        """逐交易日取分钟、跑分时策略 → {day: [(dt, Signal)]}（组内按 mode 合并）

        分钟历史逐日 HTTP 取数较慢，窗口硬上限 `sim.replay_intraday_days`
        （默认 60 个交易日，超出截断为最近 N 日并记日志）；同 (code, day) 由
        `_replay_intraday` 提供（测试可 monkeypatch）。取不到数据的交易日跳过，
        不伪造。涨跌停基准取已核验的前日收盘，不借用当前日线收盘或实时盘口。
        """
        from client.services.backtrader_engine import BacktraderEngine
        day_sigs: dict[str, list] = {}
        day_meta: dict[str, dict] = {}
        days = [d for d in bars
                if (not start or d >= start) and (not end_ymd or d <= end_ymd)]
        limit = int(self._sim_config().get("replay_intraday_days") or 60)
        if limit > 0 and len(days) > limit:
            logger.info("分时重演窗口截断：%s 共 %d 日，仅回放最近 %d 日",
                        code, len(days), limit)
            days = days[-limit:]
        keys = {s["key"] for s in m1}
        needs_range = bool(keys & {"opening-range", "dual-thrust"})
        dual = "dual-thrust" in keys
        previous_minutes: Optional[dict] = None
        for d in sorted(days):
            # 缺失或不完整的一天会切断预热链，不能跨缺口借用更早的振幅。
            previous, previous_minutes = previous_minutes, None
            try:
                intraday = self._replay_intraday(code, d)
            except Exception:
                logger.exception("重演读取分时失败 %s/%s", code, d)
                errors.append({"stock_code": code, "date": d, "error": "读取分时行情失败。"})
                continue
            if not intraday:
                errors.append({"stock_code": code, "date": d, "error": "缺少分时数据，已跳过。", "skipped": True})
                continue
            try:
                mk = self._intraday_kline(code, d, intraday)
                if needs_range and (mk["high"][0] is None or mk["low"][0] is None):
                    raise ValueError("区间突破策略缺少分时最高价或最低价。")
                if dual and mk["open"][0] is None:
                    raise ValueError("双重推力缺少首分钟的实际开盘价。")
                if dual and (len(mk["dates"]) < 240 or mk["dates"][0][8:12] > "0931"
                             or not mk["dates"][-1].endswith("150000")):
                    errors.append({"stock_code": code, "date": d, "skipped": True,
                                   "error": "双重推力的分钟行情不完整，已跳过该日并中断前日区间预热。"})
                    continue
                pre = bars[d].get("pre_close")
                if pre is None:
                    # 通达信在无前日数据时可能给出当日开盘价，不能将其当成昨收。
                    if intraday.get("source") == "tdx_file":
                        raise ValueError("无法核验该日的通达信前收盘价。")
                    pre = _bar_number(intraday.get("pre_close"))
                if intraday.get("source") in ("qmt_shared", "tdx_file"):
                    if mk["dates"][-1].endswith("150000") and abs(mk["close"][-1] - bars[d]["close"]) > 0.0005:
                        raise ValueError("分时与日线收盘价不一致，请核对复权口径。")
                    if intraday.get("source") == "qmt_shared" and abs(_bar_number(intraday.get("pre_close")) - pre) > 0.0005:
                        raise ValueError("分时与日线前收盘价不一致，请核对除权或复权口径。")
            except ValueError as exc:
                errors.append({"stock_code": code, "date": d, "error": f"{d} {exc}"})
                continue
            quotes = dict(zip(mk["dates"], zip(mk["close"], mk["volume"])))
            if dual and bars[d]["volume"] > 0:
                previous_minutes = mk
            per_key: dict[str, dict] = {}
            for s in m1:
                meta = loader.get_meta(s["key"])
                merged = dict(meta.default_params) if meta and meta.default_params else {}
                frame = mk
                if s["key"] == "dual-thrust" and previous and bars[d]["pre_close"] is not None:
                    frame = {field: previous[field] + values for field, values in mk.items()}
                try:
                    r = BacktraderEngine().run(s["key"], code, kline=frame,
                                               params=merged, signal_only=True,
                                               record_signals=True)
                except Exception:
                    logger.exception("分时重演评估失败 %s/%s", code, s["key"])
                    errors.append({"stock_code": code, "strategy_key": s["key"],
                                   "date": d, "error": "分时策略评估失败。"})
                    continue
                if r.get("error"):
                    errors.append({"stock_code": code, "strategy_key": s["key"], "date": d, "error": r["error"]})
                    continue
                signals = {x.get("dt"): x for x in (r.get("signals") or [])}
                if any(t not in quotes for t in signals):
                    errors.append({"stock_code": code, "strategy_key": s["key"], "date": d,
                                   "error": "策略输出的分钟时间与行情不符。"})
                    continue
                per_key[s["key"]] = signals
            if len(per_key) != len(m1):
                continue
            dts = sorted(set().union(*(set(v.keys()) for v in per_key.values())))
            lst = []
            for dt in dts:
                results = [self._dict_to_signal(code, k, per_key[k].get(dt))
                           for k in per_key]
                sig = self._combine(results, mode)
                if sig is not None:
                    lst.append((dt, sig))
            if lst:
                day_sigs[d] = lst
            # 无信号与无行情有本质区别，前者仍须解冻持仓并记录日终估值。
            day_meta[d] = {"pre_close": pre, "quotes": quotes}
        return day_sigs, day_meta

    def _replay_intraday(self, code: str, date_ymd: str) -> Optional[dict]:
        """重演用历史分时（默认取 QMT 历史分钟；测试可 monkeypatch 注入）"""
        return self.market.get_intraday_by_date(code, date_ymd)

    @staticmethod
    def _intraday_kline(code: str, date_ymd: str, intraday: dict) -> dict:
        """按真实分钟、成交价和成交量构造输入，缺失的非必需开高低价保留为空。"""
        from client.services.intraday_cache import valid_minute_text

        if intraday.get("code", code) != code:
            raise ValueError("分时股票代码不符。")
        if intraday.get("trade_date") not in (date_ymd, date.fromisoformat(date_ymd).isoformat()):
            raise ValueError("分时交易日期缺失或与请求不符。")
        times = intraday.get("times")
        if not isinstance(times, list) or not times:
            raise ValueError("分时数据缺少行情时间。")
        dates: list[str] = []
        for value in times:
            minute = re.sub(r"^([0-9]{2}):([0-9]{2})$", r"\1\2", str(value))
            if not valid_minute_text(minute) or not ("0930" <= minute <= "1130" or "1300" <= minute <= "1500"):
                raise ValueError("分时行情时间无效或位于交易时段外。")
            dt = f"{date_ymd}{minute}00"
            if dates and dt <= dates[-1]:
                raise ValueError("分时行情时间重复或未按时间升序排列。")
            dates.append(dt)

        def column(name: str, required: bool = True) -> list:
            values = intraday.get(name)
            if not required and (values is None or values == []):
                return [None] * len(dates)
            if not isinstance(values, list) or len(values) != len(dates):
                raise ValueError(f"分时字段 {name} 缺失或与行情时间长度不符。")
            return [_bar_number(v, volume=name == "volumes") for v in values]

        opens, highs, lows = (column(name, False) for name in ("opens", "highs", "lows"))
        closes = column("prices")
        for o, h, low, c in zip(opens, highs, lows, closes):
            if (h is not None and h < max(o or c, c)) or (low is not None and low > min(o or c, c)):
                raise ValueError("分时开高低收价格不一致。")
        return {"dates": dates, "open": opens, "high": highs, "low": lows,
                "close": closes, "volume": column("volumes")}

    @staticmethod
    def _replay_intraday_price_map(code: str, day_meta: dict, price: float, volume: float) -> dict:
        """按当前分钟成交价与有效前收估算涨跌停，无量禁止成交。"""
        up, down = limit_prices(_bar_number(day_meta.get("pre_close")), code)
        return {"buy": price, "sell": price, "last": price,
                "up": up, "down": down, "suspended": volume <= 0}

    @staticmethod
    def _bars_index(kline: dict) -> dict[str, dict]:
        """核对日线排列和行情列，首日没有前收，开盘价不得用收盘价补齐。"""
        dates = kline.get("dates")
        if not isinstance(dates, list) or not dates:
            raise ValueError("日线缺少交易日。")
        for field in ("open", "high", "low", "close", "volume"):
            if not isinstance(kline.get(field), list) or len(kline[field]) != len(dates):
                raise ValueError(f"日线字段 {field} 缺失或与交易日长度不符。")
        out: dict[str, dict] = {}
        prev: Optional[float] = None
        for i, d in enumerate(dates):
            if not isinstance(d, str) or not re.fullmatch("[0-9]{8}", d) or (i and d <= dates[i - 1]):
                raise ValueError("日线日期无效、重复或未按时间升序排列。")
            try:
                date.fromisoformat(d)
            except ValueError as exc:
                raise ValueError(f"日线交易日 {d} 无效。") from exc
            o, h, low, close = (_bar_number(kline[key][i]) for key in ("open", "high", "low", "close"))
            if h < max(o, close) or low > min(o, close):
                raise ValueError(f"{d} 日线开高低收价格不一致。")
            volume = _bar_number(kline["volume"][i], volume=True)
            out[d] = {"open": o, "close": close, "pre_close": prev, "volume": volume}
            prev = close if volume > 0 else None
        return out

    def _replay_price_map(self, code: str, bar: dict) -> dict:
        """盘口和估值只使用指定时点已公开的价格。"""
        fill = str(self._sim_config().get("daily_fill_at") or "open").lower()
        price = _bar_number(bar.get("close" if fill == "close" else "open"))
        return self._replay_intraday_price_map(code, bar, price, _bar_number(bar.get("volume"), volume=True))

    @staticmethod
    def _dict_to_signal(code: str, strategy_key: str,
                        sd: Optional[dict]) -> Optional[Signal]:
        """重演信号 dict → Signal（无信号返回 None）"""
        if not sd:
            return None
        try:
            side = SignalSide(sd["signal"])
        except (KeyError, ValueError):
            return None
        return Signal(side=side, stock_code=code, price=sd.get("price", 0),
                      qty_pct=sd.get("qty_pct"), reason=sd.get("reason", ""),
                      strategy_key=strategy_key)


# ── 全局单例 ──

_engine: Optional[SimEngine] = None
_engine_lock = threading.Lock()


def get_engine() -> SimEngine:
    """获取全局引擎单例（清单/tick 调度入口）"""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = SimEngine()
        return _engine


def reset_engine() -> None:
    """释放单例（测试隔离用）"""
    global _engine
    _engine = None
