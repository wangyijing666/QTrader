"""
AI 信号评审器 — 策略信号 → 因子快照 → LLM 结构化强弱判定

策略产生原始信号（MACD 金叉 / 九转低九 / 动量上穿…）后，评审器取该信号
发生时刻的因子快照（feature_extractor），交由 LLM 从趋势/量能/波动/形态
维度综合判断信号强弱（strong / weak / reject），并落库 + 支持回测对照。

设计（02-xx spec）：
  - 离线盘后批量评审：对回测每笔买入信号逐笔评审，验证"带评审 vs 不带评审"
    的胜率/盈亏比（证明 AI 评审价值的硬指标），不参与实时下单决策
  - llm_call 可注入（默认 _default_llm_call 走 agent settings + httpx），
    测试注入 fake，不连真实 LLM
  - 落库 MySQL `trade_signal_review`（ON DUPLICATE 幂等更新）
"""
import json
import math
import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Optional

from client.infra import execution_evidence as observe
from client.infra.model_evidence import direct_chat_json, take_chat_message

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT / "qmt_collect") not in sys.path:
    sys.path.insert(0, str(_ROOT / "qmt_collect"))
from client.services.db_pool import execute_query, get_connection  # noqa: E402

from client.services.feature_extractor import (  # noqa: E402
    build_snapshot, FACTOR_LOOKBACK, PERCENTILE_WINDOW,
)

VERDICTS = ("strong", "weak", "reject")
ReviewModel = Callable[[str, str], dict[str, Any]]

REVIEW_SYSTEM_PROMPT = """你是 A 股量化信号评审专家。策略已产生一个买卖信号，下面提供该信号发生时该股票的
talib 因子快照与历史分位。请综合判断该信号在当前时点的可信度与强弱。

评审维度：
1. 趋势共振：信号方向是否与当前趋势（trend/sma/ema/adx）一致
2. 量能配合：量能因子（mfi/volume_ratio/obv）是否支持该方向
3. 波动风险：波动率（atr_pct/stddev20）是否过大导致追单风险
4. 形态确认：K 线形态是否强化或否定该信号
5. 位置安全：关键指标分位（rsi/macd_hist/mfi）是否处于极端区

输出要求：必须返回一个 JSON 对象（不要输出任何多余文本），结构如下：
{"verdict": "strong"或"weak"或"reject",
 "score": 0到100的整数（越大信号越可信）,
 "evidence": ["证据1", "证据2", ...]，3到5条，必须引用具体因子值与分位,
 "summary": "一句话结论"}"""


# ── LLM 调用（可注入）──

def _default_llm_call(system: str, user: str, timeout: int = 60,
                      max_tokens: int = 4096) -> tuple[dict[str, Any], str | None]:
    """默认 LLM 调用：读 agent settings（plugins.ModelRequester 路径）+ httpx 直发

    Args:
        system: 系统提示词
        user: 用户内容（信号 + 因子快照）
        timeout: 请求超时秒数
        max_tokens: 输出 token 上限（reasoning 模型会把预算花在 reasoning_content，
            长 prompt 下需调大，否则 content 可能为空）

    Note:
        2026-10-21 实测：`max_tokens=2048` 会让模型写到第 3 条 evidence 时被截断
        （`Expecting ',' delimiter: line 1 column 430`），仪表盘显示
        `review_signal` 失败 13 次。提到 4096 并配合 `_parse_json` 的抢救式解析。
    """
    from client.app.agent import get_agent

    agent = get_agent()
    if agent is None:
        raise RuntimeError("Agent 未初始化，无法调用 LLM 评审")
    cfg = {
        "api_key": agent.settings.get("plugins.ModelRequester.OpenAICompatible.api_key", ""),
        "base_url": agent.settings.get("plugins.ModelRequester.OpenAICompatible.base_url", ""),
        "model_name": agent.settings.get("plugins.ModelRequester.OpenAICompatible.model", ""),
    }
    import httpx

    from client.services.llm_client import llm_headers

    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
    body = {
        "model": cfg["model_name"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "stream": False,
    }
    with httpx.Client(http2=False, trust_env=False, timeout=timeout) as client, direct_chat_json(
        client, url, body=body, headers=llm_headers(cfg["api_key"]), name="signal.review.model",
    ) as (payload, node, payload_id):
        message, message_id = take_chat_message(payload, node, payload_id)
        parser = {"source_payload_id": message_id, "parser": "signal_review.json.v1"}
        try:
            parsed = _parse_json(message.get("content", ""))
        except (AttributeError, ValueError) as error:
            node.record("signal.review.parse_failed", data={**parser, "error": type(error).__name__})
            raise
        parsed_id = node.finish(parsed, label="parsed_signal_review", data=parser)
        return parsed, parsed_id


def _parse_json(text: str) -> dict[str, Any]:
    """从 LLM 输出提取 JSON 对象（容错 markdown 围栏/前后杂文本/截断）

    Args:
        text: LLM 原始输出

    Returns:
        JSON 解析后的 dict（截断时返回可抢救的完整字段）

    Raises:
        ValueError: 输出中无 JSON 对象，或截断后仍无可救内容
    """
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0:
        raise ValueError("LLM 输出不含 JSON 对象")

    if end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass

    # 截断（服务端 max_tokens 用尽）或非法：抢救最后一个完整结构
    salvaged = _salvage_truncated_json(text[start:])
    if salvaged is None:
        raise ValueError("LLM 输出不是合法 JSON")
    observe.record("model.domain_parse.recovered", data={
        "parser": "signal_review.json.v1", "method": "last_complete_field", "fields": list(salvaged),
    })
    return salvaged


def _salvage_truncated_json(fragment: str) -> Optional[dict]:
    """从被截断的 JSON 片段里抢救完整字段

    做法：逐字符扫描跟踪括号深度与字符串状态，记录每个「值恰好结束」的位置，
    然后从后往前尝试在这些位置闭合，取第一个能解析的。这样
    `{"verdict":"weak","score":36,"evidence":["趋势…` 能救回 verdict 与 score，
    而不会返回一个半截的 evidence 数组。

    Args:
        fragment: 从首个 `{` 开始的片段（可能不含结尾 `}`）

    Returns:
        抢救出的 dict；无可救内容返回 None
    """
    in_string = False
    escaped = False
    depth = 0
    # 每个「值结束」处的 (闭合用的后缀, 截断位置)
    cut_points: list[tuple[str, int]] = []

    for i, ch in enumerate(fragment):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                cut_points.append(("", i + 1))
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch in ",:":
            continue
        elif ch.isdigit() or ch in "-+.eE":
            continue
        else:
            continue

    # 括号未闭合：按深度从后往前补
    for cut in range(len(fragment), 0, -1):
        head = fragment[:cut]
        repaired = _close_brackets(head)
        if repaired is None:
            continue
        try:
            obj = json.loads(repaired)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj:
            return obj
    return None


def _close_brackets(head: str) -> Optional[str]:
    """给截断片段补齐未闭合的引号与括号；括号顺序错乱时返回 None"""
    in_string = False
    escaped = False
    stack: list[str] = []
    for ch in head:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack.pop() != ch:
                return None

    suffix = ""
    if in_string:
        # 截断在字符串中：去掉末尾可能残缺的转义符再闭合引号
        stripped = head
        while stripped.endswith("\\"):
            stripped = stripped[:-1]
        head = stripped + '"'
    # 截断在键名或冒号后（如 `{"score":`）→ 该键无值，整体不可救
    tail = head.rstrip()
    if tail.endswith(":") or tail.endswith(","):
        head = tail[:-1] if tail.endswith(",") else head
        tail = head.rstrip()
        if tail.endswith(":"):
            return None
    suffix = "".join(reversed(stack))
    return head + suffix



# ── 评审主体 ──

def _build_prompt(signal_event: dict, snapshot: dict,
                  edge: Optional[dict] = None) -> str:
    """构造评审 user 提示词（信号事件 + 因子快照 + 分位 + 形态 + 74-SPEC 边裁证据）"""
    side_cn = "买入" if signal_event.get("signal") == "buy" else "卖出"
    lines = [
        f"【信号事件】策略 {signal_event.get('strategy_key', '')} 对 "
        f"{signal_event.get('stock_code', '')} 于 {signal_event.get('date', '')} "
        f"产生{side_cn}信号，价格 {signal_event.get('price', '')}",
        f"策略信号原因：{signal_event.get('reason', '')}",
        f"【因子快照】收盘 {snapshot.get('close')}，当日涨跌 "
        f"{snapshot.get('change_pct')}%，趋势 {snapshot.get('trend')}",
    ]
    env = snapshot.get("market_env") or {}
    if env:
        lines.append(
            f"【大盘环境】{env.get('label', '')}（趋势股占比 "
            f"{env.get('trending_ratio')}，平均 ADX {env.get('avg_adx')}）")
    for k, v in (snapshot.get("factors") or {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("【历史分位（近一年）】")
    for k, v in (snapshot.get("percentiles") or {}).items():
        lines.append(f"- {k}: {v}%")
    if snapshot.get("patterns"):
        lines.append("【K线形态】" + "，".join(
            f"{k}({v})" for k, v in snapshot["patterns"].items()))
    # 74-SPEC Ump 边裁证据（仅样本充足时注入；只作证据之一，不替代判断）
    if edge and edge.get("vote") != "neutral" and edge.get("evidence"):
        lines.append("【历史相似交易统计（Ump 边裁）】以下为证据之一，"
                     "请结合其它证据综合判断，勿单独据此下结论：")
        for e in edge["evidence"]:
            lines.append(f"- {e}")
    return "\n".join(lines)


def _validate_result(raw: dict[str, Any], signal_event: dict[str, Any]) -> dict[str, Any]:
    """校验并归一化 LLM 评审结果

    Args:
        raw: LLM 返回的 dict
        signal_event: 信号事件（用于回填标识字段）

    Returns:
        归一化评审 dict

    Raises:
        ValueError: verdict/score/evidence 任一不合法
    """
    verdict = str(raw.get("verdict", "")).strip().lower()
    if verdict not in VERDICTS:
        observe.record("signal.review.validation_failed", data={"field": "verdict", "rule": "allowed_verdict"})
        raise ValueError("非法 verdict")
    try:
        score = int(raw.get("score"))
    except (TypeError, ValueError):
        observe.record("signal.review.validation_failed", data={"field": "score", "rule": "parse_int"})
        raise ValueError("score 非数字")
    if not 0 <= score <= 100:
        observe.record("signal.review.validation_failed", data={"field": "score", "rule": "range_0_100"})
        raise ValueError(f"score 越界: {score}")
    evidence = raw.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        observe.record("signal.review.validation_failed", data={"field": "evidence", "rule": "nonempty_list"})
        raise ValueError("evidence 缺失或为空")
    return {
        "strategy_key": signal_event.get("strategy_key", ""),
        "stock_code": signal_event.get("stock_code", ""),
        "signal_date": signal_event.get("date", ""),
        "side": signal_event.get("signal", ""),
        "price": signal_event.get("price"),
        "reason": signal_event.get("reason", ""),
        "verdict": verdict,
        "score": score,
        "evidence": [str(e) for e in evidence[:6]],
        "summary": str(raw.get("summary", "")),
    }


def review_signal(signal_event: dict[str, Any], snapshot: dict[str, Any],
                  llm_call: ReviewModel | None = None,
                  edge: dict[str, Any] | None = None) -> dict[str, Any]:
    """评审单个信号

    Args:
        signal_event: {"strategy_key", "stock_code", "date", "signal"(buy/sell),
                       "price", "reason"}
        snapshot: feature_extractor.build_snapshot 输出
        llm_call: LLM 调用函数 (system, user) -> dict，可注入测试 fake
        edge: 74-SPEC Ump 边裁证据（edge_vote 输出）；None 时自动计算
            （订单库不可用/样本不足 → 中性，prompt 不注入），失败不阻断评审

    Returns:
        评审结果 dict（verdict/score/evidence/summary + 信号标识字段）

    Raises:
        ValueError: signal 方向非法，或 LLM 结果不合法
    """
    scope = observe.execution("signal.review") if observe.current_run() is None and llm_call is None else nullcontext()
    with scope, observe.span("signal_review", "signal.review", inputs={
        "signal": signal_event, "snapshot": snapshot, "provided_edge": edge,
    }, label="actual_signal_review_context"):
        side = (signal_event.get("signal") or "").strip().lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"非法信号方向: {side}")
        if edge is None:
            try:
                with observe.span("tool", "signal.edge_vote", inputs=snapshot) as vote:
                    from client.services.ump_edge import edge_vote as _edge_vote
                    edge = _edge_vote(snapshot)
                    if vote is not None:
                        vote.finish(edge, label="edge_vote_result")
            except observe.EvidenceError:
                raise
            except Exception:
                edge = None  # 沿用评审对边裁不可用的业务处理。
        user = _build_prompt(signal_event, snapshot, edge)
        if llm_call is None:
            raw, parsed_id = _default_llm_call(REVIEW_SYSTEM_PROMPT, user)
        else:
            raw, parsed_id = llm_call(REVIEW_SYSTEM_PROMPT, user), None
        with observe.span("model_validation", "signal.review.validate", inputs=raw, data={
            "source_payload_id": parsed_id, "schema": "signal_review.v1",
        }) as validation:
            result = _validate_result(raw, signal_event)
            result["edge_evidence"] = edge if (edge and edge.get("vote") != "neutral") else None
            if validation is not None:
                output_id = validation.finish(result, label="validated_signal_review")
                validation.record("signal.review.delivered", data={
                    "consumer": "review_signal.return", "source_payload_id": output_id,
                })
        return result


# ── 回测对照 ──

def _stats(pnl_pcts: list) -> dict:
    """成交统计：交易数/胜率/总盈亏/平均盈亏/盈亏比

    Args:
        pnl_pcts: 每笔交易的盈亏百分比列表

    Returns:
        统计 dict；profit_factor 无穷（无亏损且全赢）时为 None
    """
    n = len(pnl_pcts)
    wins = [p for p in pnl_pcts if p > 0]
    losses = [p for p in pnl_pcts if p <= 0]
    win_rate = len(wins) / n * 100 if n else 0.0
    total = sum(pnl_pcts)
    avg = total / n if n else 0.0
    if losses and sum(losses) != 0:
        pf = sum(wins) / abs(sum(losses))
    elif wins:
        pf = float("inf")
    else:
        pf = 0.0
    return {
        "trade_count": n,
        "win_rate": round(win_rate, 2),
        "total_pnl_pct": round(total, 2),
        "avg_pnl_pct": round(avg, 2),
        "profit_factor": round(pf, 2) if math.isfinite(pf) else None,
    }


def review_backtest(result: dict[str, Any], llm_call: ReviewModel | None = None, save: bool = True,
                    lookback: int = FACTOR_LOOKBACK,
                    percentile_window: int = PERCENTILE_WINDOW) -> dict[str, Any]:
    """对回测每笔买入信号做 AI 评审 + 落库 + 对照统计

    离线盘后批量评审：从回测 trades 的 entry 重建买入信号，逐笔取信号日
    因子快照 → LLM 评审。对照 = 全部交易（baseline）vs 仅 strong/weak
    交易（filtered），产出胜率/盈亏比对比，验证评审过滤价值。

    Args:
        result: Backtester.run() 返回的回测结果（含 trades）
        llm_call: LLM 调用函数，可注入测试 fake
        save: 是否落库 trade_signal_review
        lookback: 因子快照计算根数
        percentile_window: 因子快照分位数窗口

    Returns:
        {"strategy_key", "stock_code", "baseline", "filtered", "reviews"}
        reviews 每项含 trade_pnl_pct（该信号对应交易盈亏，对照用）
    """
    strategy_key = result.get("strategy_key", "")
    stock_code = result.get("stock_code", "")
    trades = result.get("trades", None) or []
    own_scope = observe.current_run() is None and llm_call is None
    scope = observe.execution("signal.review_backtest") if own_scope else nullcontext(None)
    with scope as run:
        with observe.span("signal_review", "signal.review_backtest", inputs={
            "strategy_key": strategy_key, "stock_code": stock_code, "trades": trades, "save": save,
            "lookback": lookback, "percentile_window": percentile_window,
        }, label="backtest_review_input") as node:
            reviews = _review_trades(trades, stock_code, strategy_key, llm_call, save, lookback, percentile_window)
            baseline = _stats([t.get("pnl_pct") or 0.0 for t in trades])
            accepted = [row for row in reviews if row["verdict"] in ("strong", "weak")]
            filtered = _stats([row["trade_pnl_pct"] or 0.0 for row in accepted])
            report = {"strategy_key": strategy_key, "stock_code": stock_code,
                      "baseline": baseline, "filtered": filtered, "reviews": reviews}
            if node is not None:
                node.finish(report, label="backtest_review_result",
                            data={"reviewed": len(reviews), "skipped": len(trades) - len(reviews)})
        if run is not None and not reviews:
            run.finish(outcome="no_data")
        return report


def _review_trades(
    trades: list[dict[str, Any]], stock_code: str, strategy_key: str, llm_call: ReviewModel | None,
    save: bool, lookback: int, percentile_window: int,
) -> list[dict[str, Any]]:
    """逐笔核对实际可用的因子快照，沿用无数据时跳过的评审规则。"""
    reviews = []
    for t in trades:
        date = str(t.get("entry_date", ""))
        try:
            with observe.span("tool", "signal.backtest_snapshot", inputs={
                "stock_code": stock_code, "signal_date": date, "lookback": lookback,
                "percentile_window": percentile_window,
            }) as snapshot:
                snap = build_snapshot(stock_code, date, lookback, percentile_window)
                if snapshot is not None:
                    snapshot.finish(snap, label="actual_backtest_factor_snapshot")
        except ValueError:
            observe.record("signal.backtest_trade.skipped", data={"signal_date": date, "reason": "snapshot_unavailable"})
            continue
        evt = {"strategy_key": strategy_key, "stock_code": stock_code,
               "date": date, "signal": "buy", "price": t.get("entry_price"),
               "reason": t.get("reason", "")}
        rev = review_signal(evt, snap, llm_call)
        rev["trade_pnl_pct"] = t.get("pnl_pct")
        rev["snapshot"] = snap
        if save:
            save_review(rev)
        reviews.append({k: v for k, v in rev.items() if k != "snapshot"})

    return reviews


# ── 持久化 ──

def save_review(row: dict[str, Any], source: str = "signal_review") -> None:
    """评审结果落库（幂等：同 策略+股票+日期+方向 更新而非重复插入）

    Args:
        row: review_signal 返回的评审 dict（可含 snapshot 用于存档）
        source: 来源标识——signal_review(02-15 信号评审) /
                candidate_analysis(02-16 候选池AI分析)
    """
    has_edge = row.get("edge_evidence") is not None
    cols = ("(strategy_key, stock_code, signal_date, side, price, reason, "
            " verdict, score, evidence, snapshot_json, source"
            + (", edge_evidence_json)" if has_edge else ")"))
    vals = ("%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s" + (",%s" if has_edge else ""))
    update = (" verdict=VALUES(verdict), score=VALUES(score), "
              " evidence=VALUES(evidence), snapshot_json=VALUES(snapshot_json)"
              + (", edge_evidence_json=VALUES(edge_evidence_json)" if has_edge else ""))
    args = [row["strategy_key"], row["stock_code"], row["signal_date"],
            row["side"], row.get("price"), row.get("reason"),
            row["verdict"], row["score"],
            json.dumps(row.get("evidence", []), ensure_ascii=False),
            json.dumps(row.get("snapshot", {}), ensure_ascii=False, default=str),
            source]
    if has_edge:
        args.append(json.dumps(row["edge_evidence"], ensure_ascii=False, default=str))
    key = {field: str(row[field]) for field in ("strategy_key", "stock_code", "signal_date", "side")}
    with observe.span("business_write", "signal.review.upsert", inputs={"key": key, "parameters": args}) as write:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                affected = cur.execute(
                    f"INSERT INTO trade_signal_review {cols} VALUES ({vals}) "
                    f"ON DUPLICATE KEY UPDATE {update}",
                    tuple(args),
                )
            try:
                conn.commit()
            except Exception as error:
                if write is not None:
                    write.note_effect(status="unknown", operation="signal.review.upsert", **key)
                    write.finish(status="failed", error_code=type(error).__name__, data={"effect_status": "unknown"})
                raise
        finally:
            conn.close()
        if write is not None:
            if affected:
                write.note_effect(status="committed", operation="signal.review.upsert", **key)
            write.finish(data={"effect_status": "committed" if affected else "unchanged",
                               "sql_affected_rows": affected})


def query_reviews(strategy_key: str | None = None, stock_code: str | None = None,
                  source: str | None = None, limit: int = 50) -> list:
    """查询评审记录（可按策略/股票/来源过滤，按信号日期倒序）

    Args:
        strategy_key: 策略标识过滤（可选）
        stock_code: 股票代码过滤（可选）
        source: 来源过滤——signal_review / candidate_analysis（可选）
        limit: 返回条数上限

    Returns:
        评审记录 dict 列表（含 evidence JSON 字符串）
    """
    sql = "SELECT * FROM trade_signal_review WHERE 1=1"
    params: list = []
    if strategy_key:
        sql += " AND strategy_key=%s"
        params.append(strategy_key)
    if stock_code:
        sql += " AND stock_code=%s"
        params.append(stock_code)
    if source:
        sql += " AND source=%s"
        params.append(source)
    sql += " ORDER BY signal_date DESC, id DESC LIMIT %s"
    params.append(limit)
    return execute_query(sql, params)
