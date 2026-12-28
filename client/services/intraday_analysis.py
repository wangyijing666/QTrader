"""分时走势分析（07-02-SPEC）

把当日分时 / 日K / 5 日资金特征 / 实时行情 / 个股新闻**先经规则提炼**
（复用 `stock_review.intraday_metrics`、`stock_review.daily_metrics`、
`intraday_fund_features.compute_fund_features`），再交给 LLM 写一段当日走势的
自然语言解读（四段 + 偏多偏空倾向）。

设计约束（见 07-02-SPEC）：
- **LLM 不接触原始序列**：240 点分时 / 90 根日K / 新闻全文都先压成数字
- **盘中不得称"当日尾盘"**（尚未发生），一律表述为"最近 30 分钟"；收盘后才可用"尾盘"
- **LLM 不可用 → available=False、text=''**，绝不抛异常影响页面
- 不落库，即用即弃
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from datetime import time as _time
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe
from client.services.market_quote_time import BEIJING, minute_as_of

logger = logging.getLogger(__name__)

VERDICTS = ("偏强", "偏弱", "中性")
NEWS_DAYS = 2        # 新闻窗口：最近 2 个交易日（自然日近似）
NEWS_LIMIT = 8       # 新闻条数硬上限（防止解读退化成"新闻摘要"）
KLINE_COUNT = 90     # 日K回看根数（≥60 才能算 MA60）

SYSTEM_PROMPT = """你是 A 股日内走势分析助手。下面给出某只股票**当日**的分时走势指标、日K背景、近5日资金特征（估算口径）、实时行情与近期新闻。请写一段当日走势解读。

输出格式（严格遵守）：
- 第一行固定为「倾向：偏强」或「倾向：偏弱」或「倾向：中性」三者之一，不要有任何前缀或标点变化。
- 之后为四段纯文本，小标题依次固定为：一、走势形态  二、量能特征  三、消息面  四、结论。

硬约束：
1. 只能引用下面给出的数字与事实，不得编造任何未提供的价格、指标、新闻或事件。
2. 新闻只在确与当日走势有逻辑关联时才引用；关联不明确时，第三段写「暂无有效消息面信息」，不得把数日前的旧消息硬扯成今日走势的原因。
3. 第四段结论须包含一句：「{disclaimer}」。
4. 不使用 markdown 标题符号（#），不使用 emoji。
5. 语言精简，全文不超过 400 字。"""


# ── 纯函数：解析 / 映射 / 过滤 ────────────────────────────


def _session_of(hhmm: Optional[str]) -> str:
    """分时最后一根时间（HHMM 或 HH:MM）→ 'intraday'（未收盘）/ 'closed'（15:00 后）"""
    if hhmm is None:
        return "intraday"
    s = str(hhmm).replace(":", "").strip()
    if len(s) < 4:
        return "intraday"
    return "closed" if s[:4] >= "1500" else "intraday"


def _parse_verdict(text: Optional[str]) -> Optional[str]:
    """从 LLM 输出首行「倾向：X」解析倾向；格式异常返回 None（不崩）"""
    if not text:
        return None
    lines = str(text).strip().splitlines()
    if not lines:
        return None
    first = lines[0]
    for v in VERDICTS:
        if f"倾向：{v}" in first or f"倾向:{v}" in first:
            return v
    return None


def _at(arr: Any, i: int) -> Any:
    try:
        return arr[i]
    except (IndexError, KeyError, TypeError):
        return None


def _to_daily_bars(k: Optional[dict]) -> list[dict]:
    """列式 K 线（`DataSource.get_kline`）→ `daily_metrics` 期望的行式 bars"""
    if not k:
        return []
    closes = k.get("close") or []
    opens = k.get("open") or []
    highs = k.get("high") or []
    lows = k.get("low") or []
    vols = k.get("volume") or []
    amts = k.get("amount") or []
    return [
        {"open_price": _at(opens, i), "high_price": _at(highs, i),
         "low_price": _at(lows, i), "close_price": _at(closes, i),
         "volume": _at(vols, i), "amount": _at(amts, i)}
        for i in range(len(closes))
    ]


def _parse_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return stamp.astimezone(BEIJING).replace(tzinfo=None) if stamp.tzinfo else stamp


def _select_news(items: Optional[list], today: Optional[date],
                 days: int = NEWS_DAYS, limit: int = NEWS_LIMIT) -> list:
    """新闻窗口：保留最近 days 天内的条目（自然日近似交易日），最多 limit 条；
    按发布时间降序；无时间的保留（视为未知，交 LLM 判断）"""
    if not items:
        return []
    cutoff = (datetime.combine(today - timedelta(days=days), _time.min)
              if today else None)
    kept = []
    for it in items:
        dt = _parse_dt(it.get("publish_time"))
        if dt is not None and cutoff is not None and dt < cutoff:
            continue
        kept.append(it)
    kept.sort(key=lambda it: _parse_dt(it.get("publish_time")) or datetime.min,
              reverse=True)
    return kept[:limit]


# ── 取数 / 组装 ────────────────────────────────────────


def _call(fn: Callable, *args: Any) -> Any:
    """取数容错：任一取数失败返回 None，不影响其余来源"""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        logger.info("[分时分析] 取数失败 %s: %s", getattr(fn, "__name__", fn), e)
        return None


def _normalize_code(code: str) -> str:
    if not code:
        return ""
    c = str(code).strip()
    from client.services.data_source import normalize_stock_code
    n = normalize_stock_code(c)
    if n:
        return n
    return c if c.endswith((".SH", ".SZ", ".BJ")) else ""


def _default_source() -> Any:
    try:
        from client.services.data_source import DataSourceManager
        return DataSourceManager().get_active()
    except Exception as e:  # noqa: BLE001
        logger.warning("[分时分析] 数据源不可用: %s", e)
        return None


def _default_llm(system: str, user: str) -> str:
    from client.services.llm_client import call_llm
    # 思考型模型：给足 token 容纳「思考 + 答案」，且禁用思考兜底 ——
    # 否则 content 被思考耗尽时会返回模型的英文内心独白（实测发生过）
    return call_llm(system, user, max_tokens=4096, temperature=0.3,
                    fallback_to_reasoning=False)


def _default_news(code: str) -> list:
    try:
        from client.services.news_storage import query_stock_news
        return (query_stock_news(code, page=1, page_size=20) or {}).get("items") or []
    except Exception as e:  # noqa: BLE001
        logger.info("[分时分析] 新闻取数失败: %s", e)
        return []


def _compute_fund5d(five_day: Optional[dict]) -> dict:
    if not five_day or not five_day.get("days"):
        return {}
    try:
        from client.services.intraday_fund_features import compute_fund_features
        return compute_fund_features(five_day["days"]) or {}
    except Exception as e:  # noqa: BLE001
        logger.info("[分时分析] 5日特征计算失败: %s", e)
        return {}


def _fmt_pct(v: Any) -> str:
    if v is None:
        return "无"
    try:
        return f"{float(v):+.2f}%"
    except (TypeError, ValueError):
        return "无"


def _build_prompt(code: str, name: str, session: str, as_of: str,
                  intra_m: dict, daily_m: dict, fund5d: dict,
                  quote: Optional[dict], news: list) -> tuple[str, str]:
    """组装 system / user；盘中一律用「最近 30 分钟」，收盘后才称「尾盘」"""
    is_closed = session == "closed"
    tail_label = "尾盘方向" if is_closed else "最近 30 分钟方向"
    tail_vol_label = "尾盘量能占比" if is_closed else "最近 30 分钟量能占比"

    lines = [f"股票：{code} {name or ''}".rstrip()]

    if quote:
        lines += ["", "【实时行情】",
                  f"现价 {quote.get('last_price')}（{_fmt_pct(quote.get('change_pct'))}），"
                  f"最高 {quote.get('high')} 最低 {quote.get('low')}，"
                  f"换手 {quote.get('turnover_rate')}%，成交额 {quote.get('amount')}"]

    lines += ["", f"【当日分时】（数据截至 {as_of}，"
                  f"{'已收盘，数据完整' if is_closed else '盘中，数据不完整'}）"]
    if intra_m and intra_m.get("path") not in (None, "无分时数据"):
        dz = intra_m.get("dense_zone") or [None, None]
        lines += [
            f"日内路径：{intra_m.get('path')}",
            f"开盘涨跌：{_fmt_pct(intra_m.get('open_chg'))}",
            f"最高：{intra_m.get('high')}（{intra_m.get('high_time')}，"
            f"{_fmt_pct(intra_m.get('high_chg'))}）",
            f"最低：{intra_m.get('low')}（{intra_m.get('low_time')}，"
            f"{_fmt_pct(intra_m.get('low_chg'))}）",
            f"收盘 vs 均价线：{_fmt_pct(intra_m.get('close_vs_vwap'))}",
            f"{tail_label}：{_fmt_pct(intra_m.get('tail_dir'))}",
            f"早盘量能占比：{intra_m.get('head_amt_ratio')}",
            f"{tail_vol_label}：{intra_m.get('tail_amt_ratio')}",
            f"成交密集区：{dz[0]} ~ {dz[1]}",
        ]
    else:
        lines.append("（无分时数据：可能停牌或数据源未取到，按日K与行情判断）")

    lines += ["", "【日K背景】（最近 90 个交易日）"]
    if daily_m and daily_m.get("ma_state") not in (None, "数据不足"):
        lines += [
            f"均线状态：{daily_m.get('ma_state')}；"
            f"收盘站上：{'/'.join(daily_m.get('above_ma') or []) or '无'}",
            f"60 日位置分位：{daily_m.get('pos_60d')}%",
            f"量比：{daily_m.get('vol_ratio')}（{daily_m.get('volume_pattern')}）",
            f"5 日趋势：{_fmt_pct(daily_m.get('trend_5d'))}；"
            f"20 日趋势：{_fmt_pct(daily_m.get('trend_20d'))}",
            f"振幅：{daily_m.get('amplitude')}%；"
            f"上影 {daily_m.get('upper_shadow_pct')}%；"
            f"下影 {daily_m.get('lower_shadow_pct')}%",
            f"缺口：{_fmt_pct(daily_m.get('gap_pct'))}",
        ]
    else:
        lines.append("（日K数据不足）")

    lines += ["", "【近 5 日资金特征（估算口径，含历史各交易日）】",
              fund5d.get("summary") if fund5d and fund5d.get("summary")
              else "（5 日分时数据不足，未评估）"]
    if fund5d and fund5d.get("summary"):
        lines.append("（注：其中的流入/流出方向按「净流入天数」判定，"
                     "与估算净额符号可能不一致，数值以净额为准）")

    lines += ["", f"【近期新闻】（本地收录，回看 {NEWS_DAYS} 个自然日，共 {len(news)} 条）"]
    if news:
        for i, n in enumerate(news, 1):
            senti = {"bullish": "利好", "bearish": "利空",
                     "neutral": "中性"}.get(n.get("sentiment"), "未知")
            lines.append(f"{i}. [{n.get('publish_time') or '时间未知'}] "
                         f"{n.get('title')}（{senti}）")
    else:
        lines.append("（本窗口内没有可引用的已收录新闻）")

    # 收盘后不该再说"盘中结论会变"（当日已定型）
    disclaimer = (f"截至 {as_of}（已收盘），仅供当日交易参考" if is_closed
                  else f"截至 {as_of}，盘中结论会变，仅供当日交易参考")
    return SYSTEM_PROMPT.format(disclaimer=disclaimer), "\n".join(lines)


# ── 主入口 ─────────────────────────────────────────────


def analyze_intraday(stock_code: str, *,
                     source: Any = None,
                     llm_call: Optional[Callable] = None,
                     news_loader: Optional[Callable] = None,
                     today: Optional[date] = None, verify_agent_inputs: bool = False) -> dict:
    """当日分时走势分析（07-02-SPEC）

    Args:
        stock_code: 股票代码（支持 6 位自动补全）
        source: 数据源（默认 DataSourceManager 活动源；测试可注入）
        llm_call: LLM 调用 `(system, user) -> str`（默认 `llm_client.call_llm`）
        news_loader: 新闻取数 `(code) -> list[dict]`（默认查 `trade_stock_news`）
        today: 基准日期（默认今天；测试可注入）

    Returns:
        {code, as_of, session, verdict, text, metrics, available}；
        代码非法 / 无数据源时返回 {"error": ...}
    """
    code = _normalize_code(stock_code)
    if not code:
        return {"error": f"非法股票代码: {stock_code}"}

    src = source or _default_source()
    if src is None:
        return {"error": "数据源不可用"}

    intra = _call(src.get_intraday, code)
    stamp = minute_as_of(intra or {})
    ref_day = today or (stamp.date() if stamp else datetime.now(BEIJING).date())
    kline = _call(src.get_kline, code, "1d", KLINE_COUNT)
    quote = _call(src.get_realtime_quote, code)
    five_day = _call(src.get_5day_intraday, code)

    if verify_agent_inputs:
        from client.tools.query_freshness import qualify
        checks = {name: qualify(name, {}, {"data": value or {}})["freshness"] for name, value in (
            ("get_intraday_data", intra), ("daily_bars", kline),
            ("quote_snapshot", quote), ("get_5day_intraday", five_day))}
        minute_state = checks["get_intraday_data"]
        if minute_state["status"] not in {"fresh", "session_snapshot"}:
            return {"error": minute_state["next_action"], "reason_code": f"tool_data_{minute_state['status']}",
                    "freshness": minute_state}
        if checks["quote_snapshot"]["status"] not in {"fresh", "session_snapshot"}:
            quote = None
        if checks["daily_bars"]["status"] != "fresh":
            kline = None
        if checks["get_5day_intraday"]["status"] not in {"fresh", "session_snapshot"}:
            five_day = None

    # 延迟导入：避免与 stock_review 形成循环依赖
    from client.services.stock_review import daily_metrics, intraday_metrics
    intra_m = intraday_metrics(intra)
    daily_m = daily_metrics(_to_daily_bars(kline))
    fund5d = _compute_fund5d(five_day)

    if news_loader is not None:
        items = _call(news_loader, code) or []
    else:
        items = _default_news(code)
    if verify_agent_inputs and stamp:
        # 解读当时走势时，只采用源分钟之前已经发表的报道。
        items = [item for item in items if (published := _parse_dt(item.get("publish_time"))) is not None
                 and published <= stamp.replace(tzinfo=None)
                 and (published.date() < stamp.date() or len(str(item["publish_time"])) > 10)]
    news = _select_news(items, ref_day)

    times = (intra or {}).get("times") or []
    last_hhmm = stamp.strftime("%H%M") if stamp else (times[-1] if times else None)
    session = _session_of(last_hhmm)
    as_of = stamp.isoformat(timespec="minutes") if stamp else "分时源时间未核实"

    name = (quote or {}).get("name") or ""
    system, user = _build_prompt(code, name, session, as_of,
                                 intra_m, daily_m, fund5d, quote, news)

    metrics = {"intraday": intra_m, "daily": daily_m, "fund5d": fund5d, "quote": quote}
    scope = observe.execution("market.intraday_analysis") if observe.current_run() is None and llm_call is None else nullcontext()
    with scope as run:
        with observe.span("model_consumer", "intraday.analysis", inputs={
            "code": code, "as_of": as_of, "session": session, "metrics": metrics, "selected_news": news,
        }, label="intraday_actual_context") as analysis:
            call = llm_call or _default_llm
            error_code = None
            try:
                text = call(system, user) or ""
            except observe.EvidenceError:
                raise
            except Exception as error:  # noqa: BLE001 — 保留既有不可用状态和指标展示。
                error_code = type(error).__name__
                logger.warning("[分时分析] LLM 调用失败，错误类型 %s", error_code)
                text = ""

            result = {
                "code": code, "as_of": as_of, "session": session, "verdict": _parse_verdict(text),
                "text": text, "metrics": metrics, "available": bool(text),
            }
            if analysis is not None:
                analysis.finish(result, label="intraday_analysis_delivered", status="failed" if error_code else "succeeded",
                                error_code=error_code)
        if run is not None and not result["available"]:
            run.finish(status="failed" if error_code else "succeeded", outcome="no_data", error_code=error_code)
        return result
