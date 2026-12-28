"""大盘 + 板块日度复盘（spec 61 Phase 1）

为什么要有这个模块（诊断见 spec 61 §0）：
    55-SPEC 的"盘后复盘"实际只是**计划合规审计**（今天价格碰没碰到计划里写的止盈/止损位），
    无法回答"今天是市场拖累还是个股自身弱"。本模块把复盘的**第一、二层**补上：
    市场（指数 + 广度 + 情绪 + 量能）与板块（行业等权涨幅 + 上涨占比 + 龙头 + 5 日动量）。

三条硬约束（2026-09-24 实测得出，决定了本模块的取数方式）：
    1. **在线扫描不可回溯** —— `get_market_overview` / 情绪 / 板块排名走 `full_tick` 全市场实时
       快照，只有收盘后那一刻能算。故本模块**不复用**它们。
    2. **可回溯真源 = `trade_stock_daily`** —— 实测 5,633,563 行 / 904 交易日（2023-01-03 起）/
       6890 只 / 单日 6889 只 / amount>0 占 99.4%。大盘与板块一律**从全市场日K自算**，
       天然可回溯 3.5 年、可复现、可测试。
    3. **证券类型必须区分** —— 日线归档中也有基金和北交所指数。广度、情绪、行业与成交额
       只按沪深京 A 股计算。大盘指数从 `review_index_daily` 单独读取。

数字与叙述分离：
    - metrics 全部规则计算（本模块），可复现可测试；
    - `narrate_market` 只是可选的 LLM **叙述层**，prompt 内硬约束"不许改数字"，失败降级空串。

用法:
    from client.services.market_review import review_market_day, get_market_review
    review_market_day()                 # 生成 + 入库（幂等）
    get_market_review()                 # 读取最新一日
"""
from __future__ import annotations

import json
import logging
import math
import statistics
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

QueryFn = Callable[..., list[dict[str, Any]]]

# ── 常量（集中，便于调参与测试） ───────────────────────────────

INDEX_CODES: list[tuple[str, str]] = [
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"),
    ("000016.SH", "上证50"),
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
]
MAIN_INDEX = "000001.SH"          # 定调时优先看上证

DEFAULT_TOP_N = 10                # 板块排行榜取前/后 N
LOOKBACK = 5                      # 5 日动量
STREAK_DAYS = 8                   # 连板高度回看窗口（含前一交易日）
BIG_MOVE_PCT = 5.0                # |涨跌幅| ≥ 该值算大涨/大跌
BROAD_UP_RATIO = 0.7              # 普涨门槛（上涨家数占比）
BROAD_DOWN_RATIO = 0.3            # 普跌门槛
INDEX_DIVERGENCE_PCT = 1.0        # 指数与个股中位数差 ≥ 该值 → 指数失真
SHRINK_AMOUNT_RATIO = 0.8         # 成交额 < 5 日均值 80% → 缩量
QUIET_MEDIAN_PCT = 0.5            # |中位数涨跌幅| < 该值 → 平淡
UNCLASSIFIED = "未分类"           # industry 为空时的归类（trade_stock.industry 实测 100% 覆盖）

# 主板代码前缀（ST 5% 只适用于主板；创业板/科创板 ST 仍 20%、北交所 30%）
MAIN_BOARD_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
# 合法涨跌幅档位（封板判定用；精确匹配所以可以全列）
LIMIT_BANDS = (5.0, 10.0, 20.0, 30.0)
LIMIT_SEAL_TOL = 0.011            # 封板容差（±1 分，容忍前复权价缩放取整）

_TONE_LABELS = ("普涨", "普跌", "结构分化", "指数失真", "缩量整理", "未知")

# ── SQL（集中定义，测试按片段分发） ─────────────────────────────

SQL_LATEST_DAY = "SELECT MAX(trade_date) AS d FROM trade_stock_daily WHERE data_source='tdx'"
SQL_DAY_ROWS = ("SELECT d.stock_code, d.open_price, d.high_price, d.low_price, d.close_price, "
                "d.volume, d.amount, s.stock_name, s.industry "
                "FROM trade_stock_daily d LEFT JOIN trade_stock s ON s.stock_code = d.stock_code "
                "WHERE d.trade_date = %s AND d.data_source='tdx'")
SQL_PREV_CLOSES = "SELECT stock_code, close_price FROM trade_stock_daily WHERE trade_date = %s AND data_source='tdx'"
# 5 日动量 / 连板高度：**一次区间拉取再分组**，禁止在循环里逐日查全市场
SQL_CLOSE_RANGE = ("SELECT stock_code, trade_date, close_price, volume, amount, open_price, high_price, low_price "
                   "FROM trade_stock_daily "
                   "WHERE trade_date BETWEEN %s AND %s AND data_source='tdx'")
SQL_INDEX_READ = (
    "SELECT i.trade_date, i.index_code, i.index_name, i.open_price, i.high_price, i.low_price, "
    "i.close_price, i.volume, i.amount, i.data_source, p.close_price AS prev_close, "
    "p.trade_date AS prev_date FROM review_index_daily i "
    "LEFT JOIN review_index_daily p ON p.index_code = i.index_code AND p.data_source='tdx' AND p.trade_date = "
    "(SELECT MAX(trade_date) FROM review_index_daily WHERE trade_date < %s AND data_source='tdx') "
    "WHERE i.trade_date = %s AND i.data_source='tdx'")

SQL_MARKET_UPSERT = (
    "INSERT INTO review_market_daily (trade_date, indices_json, breadth_json, sentiment_json, "
    "sector_json, tone, tone_reason, narrative) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON DUPLICATE KEY UPDATE indices_json=VALUES(indices_json), breadth_json=VALUES(breadth_json), "
    "sentiment_json=VALUES(sentiment_json), sector_json=VALUES(sector_json), "
    "tone=VALUES(tone), tone_reason=VALUES(tone_reason), narrative=VALUES(narrative)")
SQL_MARKET_READ = ("SELECT trade_date, indices_json, breadth_json, sentiment_json, sector_json, "
                   "tone, tone_reason, narrative, created_at FROM review_market_daily "
                   "WHERE trade_date = %s")
SQL_MARKET_LATEST = "SELECT MAX(trade_date) AS d FROM review_market_daily"
SQL_MARKET_DATES = ("SELECT trade_date, tone FROM review_market_daily "
                    "ORDER BY trade_date DESC LIMIT %s")


# ── 小工具 ───────────────────────────────────────────────────


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _round2(x: float) -> float:
    """四舍五入到分（交易所涨跌停价口径；Python round 是银行家舍入，不能用）"""
    return math.floor(x * 100 + 0.5) / 100


def _norm_date(d: Any) -> str:
    """'20260923' / '2026-09-23' / date → '2026-09-23'"""
    s = str(d or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s[:10]


def _jload(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _default_query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    from client.services.db_pool import execute_query

    return execute_query(sql, params) or []


# ── 涨跌停口径（ST 5% / 北交所 30% 是 market_service.limit_pct 缺的特判） ──


def limit_pct_for(code: str, name: str = "") -> float:
    """该股涨跌停幅度（%）—— **只用于参考/展示**，封板判定见 `_sealed_at`（不看名字）

    口径（2026-09-24 实测修正）：
      - 北交所 30%；创业板(30)/科创板(688/689) **20%（ST 也仍 20%）**；其余主板 10%
      - **主板** ST/*ST → 5%
    ⚠️ 早期版本让 ST 优先于板块，把「创业板 ST」也判成 5% —— 错，注册制下创业板/科创板
    股票（含 ST）涨跌幅仍为 20%。实测后果：创业板/科创板 ST 股只要跌 5% 就被误判跌停
    （复盘跌停 20 家 vs 行情页 13 家，多出的 7 家里 3 只是创业板/科创板 ST）。
    """
    c = str(code or "").upper()
    if c.endswith(".BJ"):
        return 30.0
    if c.startswith(("30", "688", "689")):
        return 20.0
    n = str(name or "").upper().replace(" ", "")
    if (n.startswith("ST") or n.startswith("*ST")) and c.startswith(MAIN_BOARD_PREFIXES):
        return 5.0
    return 10.0


def limit_up_price(prev_close: float, code: str, name: str = "") -> float:
    return _round2(_f(prev_close) * (1 + limit_pct_for(code, name) / 100))


def limit_down_price(prev_close: float, code: str, name: str = "") -> float:
    return _round2(_f(prev_close) * (1 - limit_pct_for(code, name) / 100))


def _sealed_at(close: float, prev_close: float, code: str = "", name: str = "",
               direction: int = 1) -> bool:
    """收盘是否**恰好封在该股的合法涨停/跌停价**上（±1 分容差，容忍前复权价缩放取整）

    两段判定（2026-09-24 实测打磨，两个方向都不能放开）：

    ① **按名字定档**：`limit_pct_for(code, name)` 给出该股档位（主板 10 / 主板 ST 5 /
       创业板科创板 20 / 北交所 30），收盘恰好落档即封板。
    ② **只在"名字过期"方向兜底**：若名字报 ST（5%）但收盘**已越过** 5% 带，说明摘帽了，
       再用板块常规档判一次。实测 2026-09-23 有 5 只带 *ST/ST 名的股票当日 **+6.0%**
       （既非 5% 也非 10% 限幅），旧实现按名字套 5% → 复盘涨停 56 vs 行情页 51。

    为什么不做成"命中任一档位即封板"：那样主板非 ST 股恰好涨 5.00% 会被误判 ST 封板，
    创业板股恰好涨 10% 会被误判封板（两条都有回归测试锁住）。价格本身无法区分
    "主板非 ST 恰好 +5%" 与 "主板 ST 封 5% 板" —— 故以名字为先，只修过期方向；
    残余风险（**名字尚未更新为新戴帽 ST** 时漏判 1 只）已在 spec 记录。
    """
    if close <= 0 or prev_close <= 0:
        return False

    def hits(pct: float) -> bool:
        target = _round2(prev_close * (1 + direction * pct / 100))
        return abs(close - target) <= LIMIT_SEAL_TOL

    pct = limit_pct_for(code, name)
    if hits(pct):
        return True
    base = limit_pct_for(code, "")          # 去掉 ST 后的板块常规档
    if pct != base and hits(base):
        band = _round2(prev_close * (1 + direction * pct / 100))
        past = close > band + LIMIT_SEAL_TOL if direction > 0 else close < band - LIMIT_SEAL_TOL
        return bool(past)                   # 仅当已越过 ST 带才算"摘帽后按常规档封板"
    return False


def _hit_limit_up(close: float, prev_close: float, code: str = "", name: str = "") -> bool:
    """涨停判定**单一真源**（breadth 与 sentiment 必须共用）

    实测踩坑：`compute_sentiment` 的连板集合早期调用 `limit_up_price(p, code)` **没传 name**，
    于是与 `compute_breadth` 算出不同的数 → 同一天 56 vs 51，复盘页自己两个数字打架。
    抽成同一函数后此类漂移不可能再发生。
    """
    return _sealed_at(close, prev_close, code, name, 1)


def _hit_limit_down(close: float, prev_close: float, code: str = "", name: str = "") -> bool:
    return _sealed_at(close, prev_close, code, name, -1)


# ── 取数 ─────────────────────────────────────────────────────


def _latest_trade_date(q: QueryFn) -> Optional[str]:
    rows = q(SQL_LATEST_DAY)
    return str(rows[0]["d"]) if rows and rows[0].get("d") else None


def _review_dates(day: str, count: int) -> list[str]:
    """按独立交易日历取已收盘日期，行情缺失不能改变前收或五日窗口。"""
    from client.services.report_dates import BEIJING, closed_trade_window

    end = date.fromisoformat(day)
    days = closed_trade_window(end, count, now=datetime.now(BEIJING))
    if len(days) != count or days[-1] != end:
        raise ValueError(f"{day} 不是可核验的已收盘交易日")
    return [d.isoformat() for d in reversed(days)]


def _load_day_rows(q: QueryFn, day: str) -> list[dict[str, Any]]:
    return list(q(SQL_DAY_ROWS, (day,)) or [])


def _positive(value: Any) -> float:
    """排除缺失、非有限、非正及布尔值，零只作内部无效标记。"""
    number = _f(value)
    return number if not isinstance(value, bool) and math.isfinite(number) and number > 0 else 0.0


def _traded_close(row: dict[str, Any]) -> float | None:
    """大盘与个股复盘共用的成交日线条件，缺量或价格矛盾不得算收盘。"""
    close = _positive(row.get("close_price"))
    low = _positive(row.get("low_price"))
    high = _positive(row.get("high_price"))
    if (0 < low <= close <= high and low <= _positive(row.get("open_price")) <= high
            and _positive(row.get("volume"))):
        return close
    return None


@dataclass
class _ReviewWindow:
    """广度、情绪和行业共享同一批已核验的 A 股日线与有效前收样本。"""

    dates: list[str]
    samples: list[dict[str, Any]]
    closes: dict[str, dict[str, float]]
    amounts: dict[str, list[float]]
    excluded_non_stock: int
    stock_count: int

    def metadata(self) -> dict[str, Any]:
        """记录该次归档的日期、来源和可比样本数。"""
        return {"date": self.dates[0], "prev_date": self.dates[1], "source": "通达信日线归档",
                "universe": "沪深京A股", "sample_count": len(self.samples),
                "missing_dates": [d for d in self.dates if not self.closes[d]]}


def _load_window(q: QueryFn, day: str, *, rows: list[dict[str, Any]] | None = None,
                 prev: dict[str, float] | None = None, count: int = STREAK_DAYS) -> _ReviewWindow:
    """当日带行业查询一次，历史区间查询一次。各指标按自己的日期窗口取用。"""
    from client.services.tdx_file_parser import is_a_share

    dates = _review_dates(day, count)
    current = rows if rows is not None else _load_day_rows(q, day)
    if not current:
        raise ValueError(f"{day} 缺少通达信当日归档")
    closes: dict[str, dict[str, float]] = {d: {} for d in dates}
    amounts: dict[str, list[float]] = {d: [] for d in dates}
    excluded_non_stock = 0
    history = q(SQL_CLOSE_RANGE, (dates[-1], dates[1]))
    for entries, today in ((current, True), (history, False)):
        for row in entries:
            d = day if today else str(row["trade_date"])
            if d not in closes:
                continue
            code = str(row.get("stock_code") or "")
            digits, _, market = code.partition(".")
            if not is_a_share(digits, market.lower()):
                if today:
                    excluded_non_stock += 1
                continue
            close = _traded_close(row)
            if close is None:
                continue
            closes[d][code] = close
            if amount := _positive(row.get("amount")):
                amounts[d].append(amount)
    if prev is not None:
        closes[dates[1]] = {code: price for code, raw in prev.items() if (price := _positive(raw))}
    samples = [r for r in current if r["stock_code"] in closes[day] and r["stock_code"] in closes[dates[1]]]
    return _ReviewWindow(dates, samples, closes, amounts, excluded_non_stock, len(current) - excluded_non_stock)


def _amount_ma5(window: _ReviewWindow) -> float | None:
    """交易日历前五个开市日的成交额均值，缺日或有效金额覆盖不足不计算。"""
    from client.services.kline_probe import COVERAGE_MIN_RATIO

    dates = window.dates[:LOOKBACK + 1]
    baseline = max(len(window.closes[d]) for d in dates)
    if not baseline or any(len(window.amounts[d]) < baseline * COVERAGE_MIN_RATIO for d in dates[1:]):
        return None
    return math.fsum(math.fsum(window.amounts[d]) for d in dates[1:]) / LOOKBACK


# ── 通达信入库指数 ──────


def read_index_daily(day: str, query_fn: Optional[QueryFn] = None) -> list[dict[str, Any]]:
    """读某日指数（含相对**真实前一交易日**的涨跌幅）；异常/无数据 → []

    基准校验：SQL 里的 `prev_date` 只是"表内最近更早的一天"。若表里有空洞
    （例如只落过 09-18 与 09-23），拿 09-18 当 09-23 的前收算出来的涨跌幅是错的
    ——实测 09-23 因此显示 `+0.63%`（真实为 `-0.39%`）。因此与独立交易日历
    给出的前一交易日比对，不一致就返回 `None`（定调侧会忽略）。
    """
    q = query_fn or _default_query
    try:
        rows = q(SQL_INDEX_READ, (day, day)) or []
    except Exception as e:  # noqa: BLE001
        logger.warning("[MREVIEW] 读取指数失败: %s", e)
        return []
    try:
        expect_prev = _review_dates(day, 2)[1]
    except ValueError as error:
        logger.warning("[MREVIEW] %s 指数基准日无法核验: %s", day, error)
        expect_prev = None
    out = []
    for r in rows:
        close = _positive(r.get("close_price"))
        prev = _positive(r.get("prev_close"))
        prev_date = _norm_date(r.get("prev_date"))
        base_ok = prev > 0 and close > 0 and prev_date == expect_prev
        out.append({
            "code": str(r.get("index_code")), "name": str(r.get("index_name") or ""),
            "open": _f(r.get("open_price")), "high": _f(r.get("high_price")),
            "low": _f(r.get("low_price")), "close": close,
            "volume": _f(r.get("volume")), "amount": _f(r.get("amount")), "source": r.get("data_source"),
            "prev_date": prev_date or None,
            # 无前收 / 基准不是真实前一交易日 → **None 而不是 0.0**：0.00% 会被定调
            # 当成"指数平盘"，把方向性行情误判成「指数失真」（实测踩过）
            "change_pct": round((close / prev - 1) * 100, 2) if base_ok else None,
        })
    return out


# ── 广度 ─────────────────────────────────────────────────────


def compute_breadth(day: str, query_fn: Optional[QueryFn] = None,
                    rows: Optional[list[dict[str, Any]]] = None,
                    prev: Optional[dict[str, float]] = None, *,
                    window: _ReviewWindow | None = None) -> dict[str, Any]:
    """复盘广度用有真实前收的沪深京 A 股。成交额用当日有量及有效金额的 A 股。"""
    from client.services.kline_probe import COVERAGE_MIN_RATIO

    data = window or _load_window(query_fn or _default_query, day, rows=rows, prev=prev, count=LOOKBACK + 1)
    chgs: list[float] = []
    up = down = flat = 0
    gt5 = lt5 = 0
    limit_up = limit_down = 0
    for r in data.samples:
        code = str(r["stock_code"])
        close = data.closes[day][code]
        p = data.closes[data.dates[1]][code]
        chg = (close - p) * 100 / p
        chgs.append(chg)
        if chg > 0:
            up += 1
        elif chg < 0:
            down += 1
        else:
            flat += 1
        if chg >= BIG_MOVE_PCT:
            gt5 += 1
        if chg <= -BIG_MOVE_PCT:
            lt5 += 1
        name = str(r.get("stock_name") or "")
        if _hit_limit_up(close, p, code, name):
            limit_up += 1
        if _hit_limit_down(close, p, code, name):
            limit_down += 1

    total = len(chgs)
    ma5 = _amount_ma5(data)
    amounts = data.amounts[day]
    amount_total = math.fsum(amounts) if amounts else None
    baseline = max(len(data.closes[d]) for d in data.dates[:LOOKBACK + 1])
    comparable = len(amounts) >= baseline * COVERAGE_MIN_RATIO
    return {
        **data.metadata(), "total": total, "excluded": data.stock_count - total,
        "excluded_non_stock": data.excluded_non_stock,
        "up": up, "down": down, "flat": flat,
        "up_ratio": round(up / total, 4) if total else None,
        "gt5": gt5, "lt_minus5": lt5,
        "limit_up": limit_up if total else None, "limit_down": limit_down if total else None,
        "median_chg": round(statistics.median(chgs), 3) if total else None,
        "equal_weight_chg": round(math.fsum(chgs) / total, 3) if total else None,
        "amount_valid_count": len(amounts),
        "amount_total": round(amount_total, 2) if amount_total is not None else None,
        "amount_ma5_dates": data.dates[1:LOOKBACK + 1],
        "amount_ma5": round(ma5, 2) if ma5 else None,
        "amount_ratio": round(amount_total / ma5, 3) if comparable and amount_total and ma5 else None,
    }


def read_close_archive_overview(trade_date: str) -> dict[str, Any]:
    """用同一套归档还原指定日收盘，广度按有有效前收的 A 股，成交额按沪深 A 股。"""
    from client.services.market_aggregate import build_breadth
    from client.services.report_dates import BEIJING, closed_trade_window
    from client.services.tdx_file_parser import is_a_share

    requested = date.fromisoformat(trade_date)
    previous, actual = closed_trade_window(requested, 2, now=datetime.now(BEIJING))
    if actual != requested:
        return {"error": f"{trade_date} 没有可核验的已收盘交易。", "reason_code": "no_closed_session"}
    current = _load_day_rows(_default_query, trade_date)
    before = {str(row["stock_code"]): _f(row["close_price"])
              for row in _default_query(SQL_PREV_CLOSES, (previous.isoformat(),))}
    ticks = {}
    amounts = []
    for row in current:
        code = str(row["stock_code"])
        digits, _, market = code.partition(".")
        close, volume = _f(row["close_price"]), _f(row["volume"])
        if not is_a_share(digits, market.lower()) or min(close, volume) <= 0:
            continue
        if before.get(code, 0) > 0:
            ticks[code] = {"lastPrice": close, "lastClose": before[code]}
        if market.upper() in {"SH", "SZ"} and (amount := _f(row["amount"])) > 0:
            amounts.append(amount)
    indices = [{**row, "last_price": row["close"], "change_pct": row["change_pct"]
                if row["prev_date"] == previous.isoformat() else None}
               for row in read_index_daily(trade_date) if row["source"] == "tdx"]
    breadth = build_breadth(list(ticks), ticks)
    if not (indices or breadth or amounts):
        return {"error": f"{trade_date} 的通达信 A 股收盘归档没有有效记录。", "reason_code": "close_archive_unavailable"}
    overview = {"as_of": trade_date, "source": "通达信日线归档", "date_basis": "交易日历核对的收盘",
                "indices": indices, "breadth": breadth, "sh_sz_amount_cny": round(sum(amounts), 2) if amounts else None,
                "breadth_basis": "沪深京 A 股有有效前收的成交样本，按原始收盘比较",
                "amount_basis": "当日有成交额记录的沪深 A 股，不含北交所、基金和指数"}
    return {"data": {"overview": overview}}


# ── 情绪（涨停 / 跌停 / 炸板 / 连板高度，全部日K自算） ─────────


def _limit_up_sets(data: _ReviewWindow) -> dict[str, set[str]]:
    """只比较日历上相邻两日。同一缺口既不能续连板，也不能计成零家涨停。"""
    names = {str(r["stock_code"]): str(r.get("stock_name") or "") for r in data.samples}
    sets: dict[str, set[str]] = {}
    for d, yesterday in zip(data.dates, data.dates[1:]):
        cur, prev = data.closes[d], data.closes[yesterday]
        common = cur.keys() & prev.keys()
        if common:
            sets[d] = {code for code in common
                       if _hit_limit_up(cur[code], prev[code], code, names.get(code, ""))}
    return sets


def compute_sentiment(day: str, query_fn: Optional[QueryFn] = None,
                      rows: Optional[list[dict[str, Any]]] = None, *,
                      window: _ReviewWindow | None = None) -> dict[str, Any]:
    """涨停、跌停、炸板及连板高度仅使用可比的沪深京 A 股日线。"""
    data = window or _load_window(query_fn or _default_query, day, rows=rows)
    sets = _limit_up_sets(data)
    today_set = sets.get(day, set())
    prev_day = data.dates[1]
    broken = limit_down = 0
    for r in data.samples:
        code = str(r["stock_code"])
        p = data.closes[prev_day][code]
        name = str(r.get("stock_name") or "")
        high = _f(r.get("high_price"))
        if code not in today_set and high >= limit_up_price(p, code, name) - 0.005:
            broken += 1
        if _hit_limit_down(data.closes[day][code], p, code, name):
            limit_down += 1

    streak, streak_code = 0, ""
    truncated = False
    for code in sorted(today_set):
        n = 0
        for i, d in enumerate(data.dates):
            if i + 1 == len(data.dates) or code not in data.closes[data.dates[i + 1]]:
                truncated = True
                break
            if code not in sets[d]:
                break
            n += 1
        if n > streak:
            streak, streak_code = n, code

    limit_up = len(today_set) if data.samples else None
    prev_limit_up = len(sets[prev_day]) if prev_day in sets else None
    trend = None
    if limit_up is not None and prev_limit_up is not None:
        trend = "up" if limit_up > prev_limit_up else ("down" if limit_up < prev_limit_up else "flat")
    return {**data.metadata(), "limit_up": limit_up, "limit_down": limit_down if data.samples else None,
            "broken": broken if data.samples else None, "max_streak": streak if data.samples else None,
            "max_streak_code": streak_code, "streak_truncated": truncated,
            "prev_limit_up": prev_limit_up, "trend": trend}


# ── 板块（行业等权，自算可回溯） ───────────────────────────────


def compute_sectors(day: str, top_n: int = DEFAULT_TOP_N, lookback: int = LOOKBACK,
                    query_fn: Optional[QueryFn] = None, *, window: _ReviewWindow | None = None) -> dict[str, Any]:
    """按当前行业归组可比股票。动量须有完整的连续交易日窗口，缺失不补零。"""
    count = max(int(lookback), 1) + 1
    data = window or _load_window(query_fn or _default_query, day, count=count)
    dates = data.dates[:count]
    agg: dict[str, dict[str, Any]] = {}
    for r in data.samples:
        code = str(r["stock_code"])
        close = data.closes[day][code]
        p = data.closes[dates[1]][code]
        chg = (close - p) * 100 / p
        industry = str(r.get("industry") or "").strip() or UNCLASSIFIED
        a = agg.setdefault(industry, {"industry": industry, "n": 0, "chg_sum": 0.0, "up": 0,
                                      "mom_sum": 0.0, "mom_n": 0, "amount": 0.0, "amount_n": 0,
                                      "leader_code": "", "leader_name": "", "leader_chg": None})
        a["n"] += 1
        a["chg_sum"] += chg
        if chg > 0:
            a["up"] += 1
        if a["leader_chg"] is None or chg > a["leader_chg"]:
            a["leader_chg"] = chg
            a["leader_code"] = code
            a["leader_name"] = str(r.get("stock_name") or "")
        if amount := _positive(r.get("amount")):
            a["amount"] += amount
            a["amount_n"] += 1
        if len(dates) == count and all(code in data.closes[d] for d in dates):
            a["mom_sum"] += (close / data.closes[dates[-1]][code] - 1) * 100
            a["mom_n"] += 1

    ranking = []
    for a in agg.values():
        ranking.append({
            "industry": a["industry"], "n": a["n"],
            "chg": round(a["chg_sum"] / a["n"], 3),
            "up_ratio": round(a["up"] / a["n"], 4),
            "momentum_5d": round(a["mom_sum"] / a["mom_n"], 3) if a["mom_n"] else None,
            "momentum_count": a["mom_n"],
            "leader_code": a["leader_code"], "leader_name": a["leader_name"],
            "leader_chg": round(a["leader_chg"], 3),
            "amount": round(a["amount"], 2) if a["amount_n"] else None,
            "amount_valid_count": a["amount_n"],
        })
    ranking.sort(key=lambda x: x["chg"], reverse=True)
    k = max(int(top_n), 1)
    return {**data.metadata(), "n_industries": len(ranking), "ranking": ranking,
            "top": ranking[:k], "bottom": ranking[-k:] if len(ranking) > k else ranking[:]}


# ── 定调 ─────────────────────────────────────────────────────


def _index_chg(indices: Optional[list[dict[str, Any]]]) -> Optional[float]:
    """指数涨跌幅：优先上证（`MAIN_INDEX`）；**无前收（None）的指数一律忽略**

    忽略而非当 0 处理 —— 实测只落当天指数时 `change_pct` 会退化成 0.00%，
    于是"指数平盘 vs 个股中位数 +1.09%"被判成「指数失真」，结论完全反了。
    """
    idx = indices or []
    for it in idx:
        if str(it.get("code")) == MAIN_INDEX and it.get("change_pct") is not None:
            return _f(it.get("change_pct"))
    vals = [_f(it.get("change_pct")) for it in idx if it.get("change_pct") is not None]
    return sum(vals) / len(vals) if vals else None


def tone_of(breadth: Optional[dict[str, Any]], indices: Optional[list[dict[str, Any]]],
            sentiment: Optional[dict[str, Any]] = None) -> tuple[str, str]:
    """一句话定调（规则，可复现）。判定优先级：

    `指数失真` → `普涨/普跌` → `缩量整理` → `结构分化`
    顺序是有意的：指数与个股中位数背离时，"普涨/普跌"这类结论会误导。
    """
    b = breadth or {}
    if b.get("median_chg") is None or b.get("up_ratio") is None:
        return "未知", "缺少可核验的当日成交或前一交易日收盘样本"
    median = _f(b.get("median_chg"))
    up_ratio = _f(b.get("up_ratio"), 0.5)
    amt_ratio = _f(b.get("amount_ratio"))
    idx = _index_chg(indices)

    if idx is not None and (median > 0 > idx or median < 0 < idx
                            or abs(idx - median) >= INDEX_DIVERGENCE_PCT):
        return "指数失真", (f"指数 {idx:+.2f}% 与个股中位数 {median:+.2f}% 背离"
                            f"（上涨家数占比 {up_ratio * 100:.0f}%），指数不能代表大多数个股")
    if up_ratio >= BROAD_UP_RATIO and median > 0:
        return "普涨", (f"上涨家数占比 {up_ratio * 100:.0f}%、中位数 {median:+.2f}%，"
                        f"涨停 {int(_f((sentiment or {}).get('limit_up')))} 家，赚钱效应普遍")
    if up_ratio <= BROAD_DOWN_RATIO and median < 0:
        return "普跌", (f"上涨家数占比 {up_ratio * 100:.0f}%、中位数 {median:+.2f}%，"
                        f"跌停 {int(_f((sentiment or {}).get('limit_down')))} 家，普遍承压")
    if 0 < amt_ratio < SHRINK_AMOUNT_RATIO and abs(median) < QUIET_MEDIAN_PCT:
        return "缩量整理", (f"成交额为 5 日均值的 {amt_ratio * 100:.0f}%、"
                            f"中位数 {median:+.2f}%，缩量震荡无明确方向")
    amount_text = (f"成交额为 5 日均值的 {amt_ratio * 100:.0f}%" if amt_ratio > 0
                   else "五日成交额对比数据不足")
    return "结构分化", f"上涨家数占比 {up_ratio * 100:.0f}%、中位数 {median:+.2f}%、{amount_text}，个股分化"


# ── 组装 / 落库 / 读取 ───────────────────────────────────────


def review_market_day(day: Optional[str] = None, save: bool = True, narrate: bool = False,
                      query_fn: Optional[QueryFn] = None,
                      narrate_fn: Optional[Callable[[dict], str]] = None) -> dict[str, Any]:
    """大盘 + 板块复盘（spec 61 §2.2）

    **子项独立降级**：指数/广度/情绪/板块任一失败只记 `errors`，其余照常产出——
    复盘页不该因为一个子查询炸掉而整体空白。
    """
    q = query_fn or _default_query
    day = day or _latest_trade_date(q)
    if not day:
        return {"error": "找不到复盘交易日（trade_stock_daily 为空）"}

    errors: list[str] = []

    indices: list[dict[str, Any]] = []
    try:
        indices = read_index_daily(day, query_fn=q)
    except Exception as e:  # noqa: BLE001
        errors.append(f"index:{e}")
        logger.warning("[MREVIEW] %s 指数子项失败: %s", day, e)

    try:
        window = _load_window(q, day)
    except ValueError as error:
        return {"date": day, "error": str(error)}
    except observe.EvidenceError:
        raise
    except Exception as error:
        logger.warning("[MREVIEW] %s 日线区间读取失败: %s", day, error)
        return {**_empty_review(day), "indices": indices, "tone": "未知",
                "tone_reason": "日线区间读取失败，请检查归档后重试",
                "errors": [*errors, "rows:日线区间读取失败"]}

    breadth: dict[str, Any] = {}
    sentiment: dict[str, Any] = {}
    sectors: dict[str, Any] = {}
    try:
        breadth = compute_breadth(day, window=window)
    except Exception as e:  # noqa: BLE001
        errors.append(f"breadth:{e}")
        logger.warning("[MREVIEW] %s 广度计算失败: %s", day, e)
    try:
        sentiment = compute_sentiment(day, window=window)
    except Exception as e:  # noqa: BLE001
        errors.append(f"sentiment:{e}")
        logger.warning("[MREVIEW] %s 情绪计算失败: %s", day, e)
    try:
        sectors = compute_sectors(day, window=window)
    except Exception as e:  # noqa: BLE001
        errors.append(f"sectors:{e}")
        logger.warning("[MREVIEW] %s 板块计算失败: %s", day, e)

    tone, tone_reason = tone_of(breadth, indices, sentiment)
    result: dict[str, Any] = {
        "date": day, "trade_date": day, "indices": indices, "breadth": breadth,
        "sentiment": sentiment, "sectors": sectors, "tone": tone, "tone_reason": tone_reason,
        "narrative": "", "errors": errors,
        "note": ("通达信日线归档，广度、情绪、行业及成交额均采用沪深京 A 股。"
                 "行情页的沪深成交额不含北交所。行业按东财当前分类，历史成分可能变化。"),
    }

    if narrate:
        try:
            result["narrative"] = (narrate_fn or narrate_market)(result) or ""
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001 — 叙述失败不影响 metrics
            errors.append(f"narrative:{e}")
            result["narrative"] = ""
            logger.warning("[MREVIEW] %s 叙述生成失败: %s", day, e)

    if save:
        try:
            save_market_review(result)
        except observe.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001
            errors.append(f"save:{e}")
            logger.warning("[MREVIEW] %s 入库失败: %s", day, e)
    return result


def save_market_review(row: dict[str, Any], write_fn: Optional[Callable[..., Any]] = None) -> int:
    """写 `review_market_daily`（`trade_date` 主键，ON DUPLICATE KEY UPDATE → 幂等覆盖）"""
    if write_fn is None:
        from client.services.db_pool import execute_write as write_fn  # type: ignore[assignment]
    day = str(row.get("trade_date") or row.get("date") or "")
    if not day:
        return 0
    values = (
        day,
        json.dumps(row.get("indices") or [], ensure_ascii=False),
        json.dumps(row.get("breadth") or {}, ensure_ascii=False),
        json.dumps(row.get("sentiment") or {}, ensure_ascii=False),
        json.dumps(row.get("sectors") or {}, ensure_ascii=False),
        str(row.get("tone") or "")[:20], str(row.get("tone_reason") or "")[:500],
        str(row.get("narrative") or ""),
    )
    with observe.span("business_write", "review.market.upsert", inputs=values,
                      label="market_review_write_parameters") as write:
        try:
            affected = write_fn(SQL_MARKET_UPSERT, values)
        except observe.EvidenceError:
            raise
        except Exception as error:
            if write is not None:
                write.note_effect(status="unknown", operation="review.market.upsert", trade_date=day)
                write.finish(status="failed", error_code=type(error).__name__, data={"effect_status": "unknown"})
            raise
        if write is not None:
            if affected:
                write.note_effect(status="committed", operation="review.market.upsert", trade_date=day)
            write.finish(data={"effect_status": "committed" if affected else "unchanged", "sql_affected_rows": affected})
    return 1


def _empty_review(day: Optional[str] = None) -> dict[str, Any]:
    return {"date": day, "trade_date": day, "indices": [], "breadth": {}, "sentiment": {},
            "sectors": {}, "tone": "", "tone_reason": "", "narrative": "", "created_at": None}


def get_market_review(day: Optional[str] = None,
                      query_fn: Optional[QueryFn] = None) -> dict[str, Any]:
    """读某日大盘+板块复盘；`day` 缺省取库内最新复盘日；无数据/异常 → 空结构（不抛）"""
    q = query_fn or _default_query
    try:
        if not day:
            rows = q(SQL_MARKET_LATEST)
            day = str(rows[0]["d"]) if rows and rows[0].get("d") else None
        if not day:
            return _empty_review()
        rows = q(SQL_MARKET_READ, (str(day),)) or []
        if not rows:
            return _empty_review(str(day))
        r = rows[0]
        d = str(r.get("trade_date") or day)
        return {
            "date": d, "trade_date": d,
            "indices": _jload(r.get("indices_json"), []),
            "breadth": _jload(r.get("breadth_json"), {}),
            "sentiment": _jload(r.get("sentiment_json"), {}),
            "sectors": _jload(r.get("sector_json"), {}),
            "tone": str(r.get("tone") or ""), "tone_reason": str(r.get("tone_reason") or ""),
            "narrative": str(r.get("narrative") or ""),
            "created_at": str(r.get("created_at")) if r.get("created_at") is not None else None,
        }
    except Exception as e:  # noqa: BLE001 — 读失败不炸页面
        logger.warning("[MREVIEW] 读取大盘复盘失败: %s", e)
        return _empty_review(str(day) if day else None)


def market_review_dates(limit: int = 30,
                        query_fn: Optional[QueryFn] = None) -> list[dict[str, Any]]:
    """有复盘的交易日 + tone（日期切换与历史趋势）；异常 → []"""
    q = query_fn or _default_query
    try:
        rows = q(SQL_MARKET_DATES, (max(int(limit), 1),)) or []
        return [{"date": str(r["trade_date"]), "tone": str(r.get("tone") or "")}
                for r in rows if r.get("trade_date")]
    except Exception as e:  # noqa: BLE001
        logger.warning("[MREVIEW] 读取复盘日期失败: %s", e)
        return []


# ── 叙述层（LLM 只写人话，不许改数字） ────────────────────────

NARRATIVE_SYSTEM = (
    "你是 A 股盘后复盘助手。用户会给你一份**已经算好的**结构化数据（JSON）。"
    "你的唯一任务是把这些数字讲成人话：说明今天是普涨/普跌/结构分化、哪些行业强、"
    "资金在往哪里去、明天该盯什么。"
    "**硬约束**：不得编造或修改任何数字，不得引入数据中没有的数字、个股或事件；"
    "只能引用给定数据。若数据缺失就直说缺失。"
    "输出 3-5 句中文，不要 Markdown 标题，不要罗列 JSON。"
)


def _narrative_prompt(review: dict[str, Any]) -> str:
    payload = {
        "date": review.get("date"),
        "tone": review.get("tone"),
        "tone_reason": review.get("tone_reason"),
        "indices": review.get("indices"),
        "breadth": review.get("breadth"),
        "sentiment": review.get("sentiment"),
        "sectors": {
            "top": (review.get("sectors") or {}).get("top"),
            "bottom": (review.get("sectors") or {}).get("bottom"),
        },
    }
    return ("以下是今日大盘与板块的已算好数据，请据此写一段复盘（不得改动任何数字）：\n"
            + json.dumps(payload, ensure_ascii=False))


def narrate_market(review: dict[str, Any], llm: Optional[Callable[[str], str]] = None) -> str:
    """记录实际复盘依据、模型调度和交付给市场复盘的叙述。"""
    scope = observe.execution("review.market.narrative") if observe.current_run() is None and llm is None else nullcontext()
    with scope as run, observe.span("report_narrative", "review.market.narrative",
                                    inputs=review, label="market_narrative_context") as narrative:
        try:
            prompt = _narrative_prompt(review or {})
            fn = llm or _default_narrate_llm
            text = str(fn(prompt) or "").strip()
        except observe.EvidenceError:
            raise
        except Exception as error:
            if narrative is not None:
                narrative.finish(status="failed", error_code=type(error).__name__)
            if run is not None:
                run.finish(status="failed", outcome="failed", error_code=type(error).__name__)
            logger.warning("[MREVIEW] 叙述生成失败，错误类型 %s", type(error).__name__)
            text = ""
        else:
            if narrative is not None:
                narrative.finish(text, label="market_narrative_delivered")
            if run is not None and not text:
                run.finish(outcome="no_data")
    return text


def _default_narrate_llm(prompt: str) -> str:
    """默认叙述实现：走 supervisor 多 Agent 编排（4 角色并行 + 汇总）

    角色的工具可及性让复盘能补充当日资讯；`NARRATIVE_SYSTEM` 作为汇总硬约束
    重申「不得改动任何数字」。supervisor 不可用或产出为空时回落到单次受约束
    LLM 调用，再失败由 `narrate_market` 降级为空串（不阻断入库）。
    """
    import asyncio

    try:
        from client.app.role_agents import ROLE_SKILLS
        from client.app.supervisor import run_supervisor

        roles = list(ROLE_SKILLS)
        with observe.span("workflow", "review.market.supervisor", inputs={
            "message": prompt, "force_roles": roles, "summary_instruction": NARRATIVE_SYSTEM,
        }) as workflow:
            result = asyncio.run(run_supervisor(prompt, force_roles=roles, summary_instruction=NARRATIVE_SYSTEM))
            if workflow is not None:
                workflow.finish(result, label="market_supervisor_result")
        text = str((result or {}).get("final_text") or "").strip()
        if text:
            return text
        observe.record("review.market.supervisor_empty", data={"reason": "empty_narrative"})
        logger.warning("[MREVIEW] supervisor 叙述产出为空，回落单次调用")
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 编排失败不应阻断复盘
        observe.record("review.market.supervisor_failed", data={"error": type(e).__name__})
        logger.warning("[MREVIEW] supervisor 叙述失败，错误类型 %s", type(e).__name__)

    from client.services.llm_client import call_llm

    return call_llm(NARRATIVE_SYSTEM, prompt, max_tokens=600, temperature=0.3)
