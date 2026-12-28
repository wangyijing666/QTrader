"""
MySQL 财务存储 — trade_stock_financial 表的读写封装

QMT 共享内存通道按原始报告期读取财报，经 parse_raw_financial_reports 解析，
再由 save_financial_records 幂等写入 MySQL；查询走 query_stock_financial。

字段为旧版 stock_financial 与 trade_stock_financial 合并：
  收入/利润/每股（Income + PershareIndex），资产/负债/现金流（Balance + CashFlow）。
"""
from __future__ import annotations

import re
import sys
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import get_connection, execute_query  # noqa: E402

logger = logging.getLogger(__name__)

# 报告期 MMdd → 季度类型
_REPORT_TYPE_MAP = {"0331": "Q1", "0630": "Q2", "0930": "Q3", "1231": "Q4"}


def _field(row: Optional[dict[str, Any]], names: list[str]) -> Any:
    """从记录里取第一个命名字段的值（None 跳过），返回原值；记录为 None 返回 None"""
    if not row:
        return None
    for n in names:
        if n in row and row[n] is not None:
            return row[n]
    return None


def _num(row: Optional[dict[str, Any]], names: list[str]) -> Optional[float]:
    """取数字字段，NaN/非法返回 None"""
    v = _field(row, names)
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _safe_divide(a: Optional[float], b: Optional[float], pct: bool = False) -> Optional[float]:
    """安全相除；None/除零返回 None，pct=True 时乘 100，钳位到 DECIMAL(10,4) 范围"""
    if a is None or b is None:
        return None
    b = float(b)
    if b == 0:
        return None
    result = float(a) / b
    if pct:
        result *= 100
    result = round(result, 4)
    if result > 999999.9999:
        return 999999.9999
    if result < -999999.9999:
        return -999999.9999
    return result


def _report_type(date_str: str) -> str:
    """报告期 YYYYMMDD → Q1/Q2/Q3/Q4"""
    return _REPORT_TYPE_MAP.get(date_str[4:8], "Q4")


# ── 共享解析 ──

def parse_financial_tables(tables: dict[str, Any]) -> list[dict[str, Any]]:
    """把财务数据 {表名: DataFrame|list[dict]} 解析为财务记录

    历史 miniQMT 直连返回 DataFrame，QMT HTTP 桥接返回 list[dict]，统一解析。
    报告期以 PershareIndex（每股指标）行数为准对齐，m_timetag(YYYYMMDD) 派生
    report_date / report_type；字段取短名（DataFrame）或带前缀名（ContextInfo）。

    Args:
        tables: {"Balance":..., "Income":..., "CashFlow":..., "PershareIndex":..., "Capital":...}

    Returns:
        [{"report_date": "2024-06-30", "report_type": "Q2",
          "revenue":..., "net_profit":..., "eps":..., "roe":..., "roa":...,
          "gross_margin":..., "net_margin":..., "debt_ratio":..., "current_ratio":...,
          "operating_cashflow":..., "total_assets":..., "total_equity":...,
          "bps":..., "ocfps":...}, ...]
    """

    def to_rows(tbl: Any) -> list[dict[str, Any]]:
        if tbl is None:
            return []
        if hasattr(tbl, "to_dict"):
            return tbl.to_dict(orient="records")
        return list(tbl)

    per_rows = to_rows(tables.get("PershareIndex"))
    inc_rows = to_rows(tables.get("Income"))
    bal_rows = to_rows(tables.get("Balance"))
    cash_rows = to_rows(tables.get("CashFlow"))

    source = per_rows or inc_rows
    if not source:
        return []

    records = []
    for i in range(len(source)):
        row_per = per_rows[i] if i < len(per_rows) else None
        row_inc = inc_rows[i] if i < len(inc_rows) else None
        row_bal = bal_rows[i] if i < len(bal_rows) else None
        row_cash = cash_rows[i] if i < len(cash_rows) else None

        timetag = str(_field(row_per, ["m_timetag"]) or _field(row_inc, ["m_timetag"]) or "")
        if not re.fullmatch(r"\d{8}", timetag):
            continue
        report_date = f"{timetag[:4]}-{timetag[4:6]}-{timetag[6:8]}"

        revenue = _num(row_inc, ["revenue", "ASHAREINCOME.revenue"])
        net_profit = _num(row_inc, [
            "net_profit_incl_min_int_inc", "ASHAREINCOME.net_profit_incl_min_int_inc",
            "net_profit_excl_min_int_inc", "ASHAREINCOME.net_profit_excl_min_int_inc",
        ])
        eps = _num(row_per, ["s_fa_eps_basic", "PERSHAREINDEX.s_fa_eps_basic"])
        roe = _num(row_per, ["du_return_on_equity", "PERSHAREINDEX.du_return_on_equity"])
        gross_margin = _num(row_per, ["gross_profit", "sales_gross_profit", "PERSHAREINDEX.sales_gross_profit"])
        debt_ratio = _num(row_per, ["gear_ratio", "PERSHAREINDEX.gear_ratio"])
        bps = _num(row_per, ["s_fa_bps", "PERSHAREINDEX.s_fa_bps"])
        ocfps = _num(row_per, ["s_fa_ocfps", "PERSHAREINDEX.s_fa_ocfps"])
        total_assets = _num(row_bal, ["tot_assets", "ASHAREBALANCESHEET.tot_assets"])
        total_liab = _num(row_bal, ["tot_liab", "ASHAREBALANCESHEET.tot_liab"])
        total_equity = _num(row_bal, ["total_equity", "ASHAREBALANCESHEET.total_equity"])
        current_assets = _num(row_bal, ["total_current_assets", "ASHAREBALANCESHEET.total_current_assets"])
        current_liab = _num(row_bal, ["total_current_liability", "ASHAREBALANCESHEET.total_current_liability"])
        operating_cashflow = _num(row_cash, ["net_cash_flows_oper_act", "ASHARECASHFLOW.net_cash_flows_oper_act"])

        # 派生指标（字段缺失时计算）
        roa = _safe_divide(net_profit, total_assets, pct=True)
        if roe is None and net_profit is not None and total_equity:
            roe = _safe_divide(net_profit, total_equity, pct=True)
        net_margin = _safe_divide(net_profit, revenue, pct=True)
        if debt_ratio is None:
            debt_ratio = _safe_divide(total_liab, total_assets, pct=True)
        current_ratio = _safe_divide(current_assets, current_liab)

        if all(x is None for x in (revenue, net_profit, eps, total_assets)):
            continue
        records.append({
            "report_date": report_date,
            "report_type": _report_type(timetag),
            "revenue": revenue,
            "net_profit": net_profit,
            "eps": eps,
            "roe": roe,
            "roa": roa,
            "gross_margin": gross_margin,
            "net_margin": net_margin,
            "debt_ratio": debt_ratio,
            "current_ratio": current_ratio,
            "operating_cashflow": operating_cashflow,
            "total_assets": total_assets,
            "total_equity": total_equity,
            "bps": bps,
            "ocfps": ocfps,
        })
    return records


# ── 写入 ──

_INSERT_SQL = """
    INSERT INTO trade_stock_financial
    (stock_code, report_date, report_type, revenue, net_profit, eps, roe, roa,
     gross_margin, net_margin, debt_ratio, current_ratio, operating_cashflow,
     total_assets, total_equity, bps, ocfps, data_source, fetched_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
    report_type=VALUES(report_type), revenue=VALUES(revenue), net_profit=VALUES(net_profit),
    eps=VALUES(eps), roe=VALUES(roe), roa=VALUES(roa), gross_margin=VALUES(gross_margin),
    net_margin=VALUES(net_margin), debt_ratio=VALUES(debt_ratio),
    current_ratio=VALUES(current_ratio), operating_cashflow=VALUES(operating_cashflow),
    total_assets=VALUES(total_assets), total_equity=VALUES(total_equity),
    bps=VALUES(bps), ocfps=VALUES(ocfps), data_source=VALUES(data_source),
    fetched_at=VALUES(fetched_at)
"""


def save_financial_records(code: str, records: list[dict[str, Any]], data_source: str = "qmt_shared") -> int:
    """事务提交单只股票的全部报告期，返回已写入或更新的报告期数。"""
    if not records:
        return 0
    save_financial_records_many([(code, records)], data_source=data_source)
    return len(records)


def save_financial_records_many(items: list[tuple[str, list[dict[str, Any]]]], data_source: str = "qmt_shared") -> dict[str, int]:
    """批量幂等写入财报；整批提交后返回股票数，写入失败回滚并抛出异常。"""
    if not items:
        return {"collected": 0, "failed": 0}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        (code, r["report_date"], r.get("report_type"),
         r.get("revenue"), r.get("net_profit"), r.get("eps"),
         r.get("roe"), r.get("roa"), r.get("gross_margin"),
         r.get("net_margin"), r.get("debt_ratio"), r.get("current_ratio"),
         r.get("operating_cashflow"), r.get("total_assets"), r.get("total_equity"),
         r.get("bps"), r.get("ocfps"), data_source, now)
        for code, records in items for r in records
    ]
    collected = sum(bool(records) for _, records in items)
    if not rows:
        return {"collected": 0, "failed": len(items)}
    db = get_connection()
    try:
        cur = db.cursor()
        try:
            cur.executemany(_INSERT_SQL, rows)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            cur.close()
    finally:
        db.close()
    return {"collected": collected, "failed": len(items) - collected}


def get_latest_report_dates(codes: list[str]) -> dict[str, str]:
    """查询每只股票 MySQL 中已有的最新报告期（断点续传用）

    Returns:
        {code: "YYYYMMDD"}
    """
    if not codes:
        return {}
    marks = ",".join("%s" for _ in codes)
    rows = execute_query(
        f"SELECT stock_code, MAX(report_date) AS d FROM trade_stock_financial "
        f"WHERE stock_code IN ({marks}) GROUP BY stock_code", tuple(codes))
    result = {}
    for r in rows:
        d = r.get("d")
        result[r["stock_code"]] = d.strftime("%Y%m%d") if d else ""
    return result


# ── 查询 ──

_QUERY_SQL = """
    SELECT stock_code, report_date, report_type, revenue, net_profit, roe, roa,
           gross_margin, net_margin, debt_ratio, current_ratio, operating_cashflow,
           total_assets, total_equity, eps, bps, ocfps
    FROM trade_stock_financial
    WHERE stock_code=%s
"""


def _to_float(v: Any) -> Optional[float]:
    """DECIMAL/None → float/None（前端可空展示）"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def query_stock_financial(code: str, report_type: str = "", *, report_period: str = "",
                          include_provenance: bool = False, recorded_by: datetime | None = None) -> dict[str, Any]:
    """查询单股财务数据（MySQL trade_stock_financial），字段对齐前端 FinancialData

    Args:
        code: 股票代码（含后缀）
        report_type: 可选 Q1/Q2/Q3/Q4，不传返回最近 10 期
        report_period: 可选的精确报告期末日，先匹配日期再限制行数
        include_provenance: 返回采集来源与版本时间
        recorded_by: 按北京时间限定已入库版本，先筛选可见行再限制期数

    Returns:
        {"total": int, "items": [dict, ...]}
        item 字段: stock_code/report_date/report_type/revenue/net_profit/roe/roa/
                   gross_margin/net_margin/debt_ratio/current_ratio/operating_cashflow/
                   total_assets/total_equity/eps/bps/ocfps
    """
    db = get_connection()
    cur = db.cursor()
    try:
        sql = _QUERY_SQL.replace("FROM trade_stock_financial", ", data_source, fetched_at FROM trade_stock_financial") if include_provenance else _QUERY_SQL
        params = [code]
        if report_type:
            sql += " AND report_type=%s"
            params.append(report_type)
        if report_period:
            sql += " AND report_date=%s"
            params.append(report_period)
        if recorded_by is not None:
            sql += " AND report_date<=%s AND fetched_at<=%s"
            params.extend((recorded_by.date(), recorded_by.replace(tzinfo=None)))
        cur.execute(sql + " ORDER BY report_date DESC LIMIT 10", tuple(params))
        rows = cur.fetchall()
    finally:
        cur.close()
        db.close()

    items = []
    for r in rows:
        items.append({
            "stock_code": r[0],
            "report_date": r[1].strftime("%Y-%m-%d") if r[1] else None,
            "report_type": r[2],
            "revenue": _to_float(r[3]),
            "net_profit": _to_float(r[4]),
            "roe": _to_float(r[5]),
            "roa": _to_float(r[6]),
            "gross_margin": _to_float(r[7]),
            "net_margin": _to_float(r[8]),
            "debt_ratio": _to_float(r[9]),
            "current_ratio": _to_float(r[10]),
            "operating_cashflow": _to_float(r[11]),
            "total_assets": _to_float(r[12]),
            "total_equity": _to_float(r[13]),
            "eps": _to_float(r[14]),
            "bps": _to_float(r[15]),
            "ocfps": _to_float(r[16]),
            **({"data_source": r[17], "fetched_at": r[18].isoformat() if r[18] else None} if include_provenance else {}),
        })
    return {"total": len(items), "items": items}


# ── ContextInfo 归集（共享内存源，大QMT 原生接口） ──────────────
# ContextInfo.get_financial_data 返回 {字段: {交易日: 值}} 逐日快照，
# 值在每个报告期季度末切换（更新为该报告期完整累计值）。归集为报告期记录：
#   1. 以营收字段按日期找值突变 → 值段（每段 = 一个报告期）
#   2. report_date = 值段开始日不晚于的最近标准季度末
#   3. 各字段取值段内最后一天快照，派生指标同 parse_financial_tables

# ContextInfo.get_financial_data 返回的字段键为去掉前缀的短名（请求用前缀名）
_CTX_FIELD_MAP = {
    "revenue": "revenue",
    "net_profit": "net_profit_incl_min_int_inc",
    "eps": "s_fa_eps_basic",
    "roe": "du_return_on_equity",
    "gross_margin": "sales_gross_profit",
    "debt_ratio": "gear_ratio",
    "bps": "s_fa_bps",
    "ocfps": "s_fa_ocfps",
    "total_assets": "tot_assets",
    "total_liab": "tot_liab",
    "total_equity": "total_equity",
    "current_assets": "total_current_assets",
    "current_liab": "total_current_liability",
    "operating_cashflow": "net_cash_flows_oper_act",
}

# 请求 ContextInfo 财务接口用的前缀字段名（QMT 返回时去前缀为短名）
CTX_FIELDS = [
    "ASHAREINCOME.revenue",
    "ASHAREINCOME.net_profit_incl_min_int_inc",
    "PERSHAREINDEX.s_fa_eps_basic",
    "PERSHAREINDEX.du_return_on_equity",
    "PERSHAREINDEX.sales_gross_profit",
    "PERSHAREINDEX.gear_ratio",
    "PERSHAREINDEX.s_fa_bps",
    "PERSHAREINDEX.s_fa_ocfps",
    "ASHAREBALANCESHEET.tot_assets",
    "ASHAREBALANCESHEET.tot_liab",
    "ASHAREBALANCESHEET.total_equity",
    "ASHAREBALANCESHEET.total_current_assets",
    "ASHAREBALANCESHEET.total_current_liability",
    "ASHARECASHFLOW.net_cash_flows_oper_act",
]


def _prev_quarter_end(date_str: str) -> str:
    """返回不晚于 date_str(YYYYMMDD) 的最近标准季度末 'YYYY-MM-DD'"""
    y, m, d = int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8])
    result = f"{y - 1}-12-31"
    for qm, qd in ((3, 31), (6, 30), (9, 30), (12, 31)):
        if (m, d) >= (qm, qd):
            result = f"{y}-{qm:02d}-{qd:02d}"
    return result


def _float_or_none(v: Any) -> Optional[float]:
    """单个财务值转 float，None/NaN/非法返回 None"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _parse_ctx_daily(data: dict[str, Any]) -> list[dict[str, Any]]:
    """旧版 ContextInfo 逐日财务快照归集为报告期记录（值突变切分）

    Args:
        data: 旧版接口返回的 {字段: {交易日: 值}}

    Returns:
        parse_financial_tables 同结构记录列表（report_date/report_type/全字段/派生指标）
    """
    if not data:
        return []
    rev = data.get(_CTX_FIELD_MAP["revenue"]) or data.get(_CTX_FIELD_MAP["net_profit"]) or {}
    if not rev:
        return []
    items = sorted(rev.items(), key=lambda x: str(x[0]))
    # 值段切分：主字段值突变 → 新报告期
    segments = []
    prev = prev_date = None
    start = None
    for d, v in items:
        d = str(d)
        if v != prev:
            if start is not None:
                segments.append((start, prev_date))
            start = d
        prev = v
        prev_date = d
    if start is not None:
        segments.append((start, prev_date))

    records = []
    for s, e in segments:
        report_date = _prev_quarter_end(s)
        fields: dict[str, Any] = {"report_date": report_date, "report_type": _report_type(report_date.replace("-", ""))}
        for std_name, ctx_name in _CTX_FIELD_MAP.items():
            series = data.get(ctx_name)
            if not series:
                continue
            e_str: str = e if e else ""
            dates = [str(dd) for dd in series if str(dd) <= e_str]
            if not dates:
                continue
            fields[std_name] = _float_or_none(series[max(dates)])
        # 派生指标（与 parse_financial_tables 一致）
        revenue, net_profit = fields.get("revenue"), fields.get("net_profit")
        total_assets, total_equity = fields.get("total_assets"), fields.get("total_equity")
        total_liab, current_assets, current_liab = fields.get("total_liab"), fields.get("current_assets"), fields.get("current_liab")
        fields["roa"] = _safe_divide(net_profit, total_assets, pct=True)
        if fields.get("roe") is None and net_profit is not None and total_equity:
            fields["roe"] = _safe_divide(net_profit, total_equity, pct=True)
        fields["net_margin"] = _safe_divide(net_profit, revenue, pct=True)
        if fields.get("debt_ratio") is None:
            fields["debt_ratio"] = _safe_divide(total_liab, total_assets, pct=True)
        fields["current_ratio"] = _safe_divide(current_assets, current_liab)
        # 只保留入库字段（去掉 total_liab/current_assets/current_liab 中间量）
        for k in ("total_liab", "current_assets", "current_liab"):
            fields.pop(k, None)
        if all(x is None for x in (revenue, net_profit, fields.get("eps"), total_assets)):
            continue
        records.append(fields)
    return records


def _parse_ctx_report_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    """新版 ContextInfo 财务：{股票: [{end_date, 字段短名: 值}, ...]} 报告期记录

    QMT 新版 FinancialDataHandler 用 get_raw_financial_data + _serialize_financial
    已按报告期组织（end_date 为报告期末日），无需逐日归集。
    """
    records = []
    for rows in data.values():
        if not rows:
            continue
        for rec in rows:
            end_date = str(rec.get("end_date", ""))
            if not re.fullmatch(r"\d{8}", end_date):
                continue
            report_date = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:8]}"
            fields: dict = {"report_date": report_date, "report_type": _report_type(end_date)}
            for std_name, short in _CTX_FIELD_MAP.items():
                if short in rec:
                    fields[std_name] = _float_or_none(rec.get(short))
            # 派生指标（同 parse_financial_tables）
            revenue, net_profit = fields.get("revenue"), fields.get("net_profit")
            total_assets, total_equity = fields.get("total_assets"), fields.get("total_equity")
            total_liab, current_assets, current_liab = fields.get("total_liab"), fields.get("current_assets"), fields.get("current_liab")
            fields["roa"] = _safe_divide(net_profit, total_assets, pct=True)
            if fields.get("roe") is None and net_profit is not None and total_equity:
                fields["roe"] = _safe_divide(net_profit, total_equity, pct=True)
            fields["net_margin"] = _safe_divide(net_profit, revenue, pct=True)
            if fields.get("debt_ratio") is None:
                fields["debt_ratio"] = _safe_divide(total_liab, total_assets, pct=True)
            fields["current_ratio"] = _safe_divide(current_assets, current_liab)
            for k in ("total_liab", "current_assets", "current_liab"):
                fields.pop(k, None)
            if all(x is None for x in (revenue, net_profit, fields.get("eps"), total_assets)):
                continue
            records.append(fields)
    return records


def parse_raw_financial_reports(stock_code: str, fields: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """将 QMT 的字段时间序列按北京时间报告期合并，不用指标变动推算季度。"""
    reports: dict[str, dict[str, Any]] = {}
    market_tz = timezone(timedelta(hours=8))
    for field, series in fields.items():
        short_name = field.rsplit(".", 1)[-1]
        for timestamp, value in series.items():
            period = datetime.fromtimestamp(int(timestamp) / 1000, market_tz).strftime("%Y%m%d")
            reports.setdefault(period, {"end_date": period})[short_name] = value
    return _parse_ctx_report_records({stock_code: [reports[period] for period in sorted(reports)]})


def parse_contextinfo_financial(data: dict[str, Any]) -> list[dict[str, Any]]:
    """解析 QMT ContextInfo 财务接口返回（兼容新旧两版结构）

    新版（get_raw_financial_data + _serialize_financial，报告期粒度）：
        data = {股票: [{end_date, 字段短名: 值}, ...]}
    旧版（get_financial_data 逐日快照，需值突变归集）：
        data = {字段: {交易日: 值}}

    以 data 首键的值为 list（记录列表）判断新版，dict（逐日序列）走旧版归集。
    """
    if not data:
        return []
    first_val = next(iter(data.values()), None)
    if isinstance(first_val, list):
        return _parse_ctx_report_records(data)
    return _parse_ctx_daily(data)
