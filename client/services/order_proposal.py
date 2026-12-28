"""AI 下单提案 — 人工确认后执行

当 settings.yaml 的 trade.ai_order_mode=confirm（默认）时，AI 的 place_order 工具
先生成提案（MySQL order_proposals，状态 pending），由用户确认后才真正调用数据源
下单，避免 LLM 直接触达实盘账户；mode=direct 时保持直接下单。

用法:
    from client.services.order_proposal import create_proposal, confirm_proposal
    pid = create_proposal("600519.SH", "buy", 100)
    result = confirm_proposal(pid)
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

from client.services.local_db import get_db

logger = logging.getLogger(__name__)


def _now() -> str:
    """当前时间字符串"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _settings_path() -> Path:
    """定位 settings.yaml 路径（独立函数便于测试替换）"""
    return Path(__file__).resolve().parent.parent.parent / "client" / "settings.yaml"


def ai_order_confirm_enabled() -> bool:
    """trade.ai_order_mode == confirm 时启用人工确认门（默认开启）"""
    try:
        import yaml
        cfg_path = _settings_path()
        if cfg_path.exists():
            with open(cfg_path, encoding="utf-8") as f:
                cfg: dict[str, Any] = yaml.safe_load(f) or {}
            return cfg.get("trade", {}).get("ai_order_mode", "confirm") == "confirm"
    except Exception:
        pass
    return True


def create_proposal(stock_code: str, side: str, qty: int, price: float = 0.0,
                    stock_name: str = "", reason: str = "") -> int:
    """创建待确认的下单提案，返回提案 ID

    六轮 P0-3：与 AI 工具路径共用 `client.services.order_validation` 的校验，
    避免只堵住 AI 工具却漏掉 REST 提案入口。参数非法时抛 `ValueError`。
    """
    from client.services.order_validation import validate_order

    v = validate_order(stock_code, side, qty, price)
    if not v.get("ok"):
        raise ValueError(v["error"])

    db = get_db()
    # 用 lastrowid 而非 `SELECT id ORDER BY id DESC LIMIT 1`：后者在并发下会取到
    # 另一个请求刚插入的行，用户确认时就会下错标的/方向（资金风险）。
    new_id = db.execute_insert(
        "INSERT INTO order_proposals (stock_code, stock_name, side, qty, price, reason, status, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,'pending',%s)",
        (v["stock_code"], stock_name, v["side"], v["qty"],
         v["price"] if v["price"] > 0 else None, reason, _now()),
    )
    return new_id


def get_proposal(proposal_id: int) -> Optional[dict[str, Any]]:
    """查询单条提案"""
    db = get_db()
    rows = db.execute(
        "SELECT id, stock_code, stock_name, side, qty, price, reason, status, created_at, decided_at "
        "FROM order_proposals WHERE id=%s",
        (proposal_id,),
    )
    return dict(rows[0]) if rows else None


def list_proposals(status: str = "") -> list[dict[str, Any]]:
    """列出提案（status 为空返回全部，按创建倒序）"""
    db = get_db()
    sql = ("SELECT id, stock_code, stock_name, side, qty, price, reason, status, created_at, decided_at "
           "FROM order_proposals {where} ORDER BY id DESC")
    if status:
        rows = db.execute(sql.format(where="WHERE status=%s"), (status,))
    else:
        rows = db.execute(sql.format(where=""), ())
    return [dict(r) for r in rows]


def cancel_proposal(proposal_id: int) -> bool:
    """撤销提案（仅 pending 状态可撤销），返回是否成功"""
    db = get_db()
    return db.execute_update(
        "UPDATE order_proposals SET status='canceled', decided_at=%s WHERE id=%s AND status='pending'",
        (_now(), proposal_id),
    ) > 0


def confirm_proposal(proposal_id: int) -> dict[str, Any]:
    """确认提案并执行下单；返回 {"ok": bool, "msg": str, "order_id"?: str}

    先原子认领（仅 pending → confirmed 且 affected=1 才拥有该提案），再执行下单；
    下单失败回滚为 pending 允许重试。避免并发对同一提案双下单（H13 TOCTOU）。
    """
    from client.services.data_source import DataSourceManager

    src = DataSourceManager().get_active()
    if not getattr(src, "supports_trading", False):
        return {"ok": False,
                "msg": "当前数据源不支持实盘交易（QMT 共享内存通道只读），下单未提交"}

    db = get_db()
    claimed = db.execute_update(
        "UPDATE order_proposals SET status='confirmed', decided_at=%s "
        "WHERE id=%s AND status='pending'",
        (_now(), proposal_id),
    )
    if claimed == 0:
        p = get_proposal(proposal_id)
        if not p:
            return {"ok": False, "msg": f"提案不存在: {proposal_id}"}
        return {"ok": False, "msg": f"提案状态为 {p['status']}，不可确认"}

    p = get_proposal(proposal_id)
    if not p:
        return {"ok": False, "msg": f"提案不存在: {proposal_id}"}

    from client.services.order_validation import check_order_feasibility

    # 执行前最后一道校验（六轮 P0-3）：提案可能在创建后搁置较久，期间资金/
    # 持仓已变化。能确定不足则回滚为 pending 并拒绝执行（校验在数据源异常时
    # 不拦截，最终仍由券商裁决）。
    feas = check_order_feasibility(src, p["stock_code"], p["side"], p["qty"],
                                   float(p.get("price") or 0.0))
    if not feas.get("ok"):
        db.execute_update(
            "UPDATE order_proposals SET status='pending', decided_at=NULL WHERE id=%s",
            (proposal_id,),
        )
        return {"ok": False, "msg": feas["error"]}

    try:
        result: Optional[dict[str, Any]] = src.place_order(
            p["stock_code"], p["side"], p["qty"],
            p.get("price") or 0.0, p.get("stock_name") or "",
        )
    except Exception as e:  # noqa: BLE001 — 提交结果未知，绝不能回滚成"可再确认"
        logger.exception("[下单提案] place_order 抛出异常: proposal=%s", proposal_id)
        # 关键：此地已把提案置 confirmed，随后下单请求可能**已经送达券商**（超时/
        # 连接被中断时无法区分）。若回滚为 pending，用户再点一次确认就是**重复下单**。
        # 故落到终态 failed，由人工到券商端核对后决定是否新建提案。
        db.execute_update(
            "UPDATE order_proposals SET status='failed' WHERE id=%s",
            (proposal_id,),
        )
        return {"ok": False,
                "msg": f"下单请求异常（{type(e).__name__}），提交结果未知，"
                       f"请到券商端核对成交后再决定是否重新下单"}

    if result is None:
        # 同上的理由：_api_post 把连接失败/超时/5xx 统一吞成 None，无法区分
        # "没发出去" 与 "发出去了但没收到回执"，回滚 pending 会诱导重复下单。
        logger.warning("[下单提案] place_order 返回 None（提交结果未知）: proposal=%s", proposal_id)
        db.execute_update(
            "UPDATE order_proposals SET status='failed' WHERE id=%s",
            (proposal_id,),
        )
        return {"ok": False,
                "msg": "下单未返回确认（可能未成交、也可能已成交），"
                       "请到券商端核对后再决定是否重新下单"}

    return {
        "ok": True,
        "msg": "下单成功",
        "order_id": result.get("order_id"),
        "proposal_id": proposal_id,
        "stock_code": p["stock_code"],
        "side": p["side"],
        "qty": p["qty"],
    }
