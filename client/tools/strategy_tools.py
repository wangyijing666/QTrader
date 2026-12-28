"""
策略类 Action 工具集

LLM 可通过这些工具查询已注册的策略列表、策略详情，以及执行批量策略选股扫描。
"""
from __future__ import annotations

import time
from typing import Annotated, Any, Optional
from client.domain.models import StrategyMeta
from client.infra import execution_evidence as observe
from client.services.strategy_loader import get_strategy_loader
from client.tools.deps import as_str, normalize_code_or_raw


def query_strategy(
    strategy_key: Annotated[str, "查详情时填原话里的策略名称或已确认的正式键。只有查整份目录时省略。"] = "",
) -> dict[str, Any]:
    """读取 QTrader 已注册策略的清单或单个策略的配置。

    适用：问平台有哪些策略时省略 strategy_key。点名策略并询问参数、周期、版本时，直接传原话里的名称或正式键，例如神奇九转或 macd-box-v2。
    常见中文名称可直接查询。重名时请确认回执中的候选键。
    用回执中的策略描述和参数回答。寻找近期策略买点用 scan_strategy，查询单股历史绩效用 backtest_strategy。
    """
    identity = as_str(strategy_key)
    loader = get_strategy_loader()
    if identity:
        meta = loader.get_meta(identity)
        if meta is None:
            matches = [item for item in loader.list_strategies() if item.name.casefold() == identity.casefold()]
            if not matches:
                return {"error": f"未找到策略: {identity}"}
            if len(matches) > 1:
                return {"error": f"策略名称有多个匹配项: {identity}", "reason_code": "ambiguous_strategy",
                        "candidates": [{"key": item.key, "name": item.name} for item in matches]}
            meta = matches[0]
        return {"data": {**_strategy_info(meta, loader.is_builtin(meta.key)), "version": meta.version}}
    result = [_strategy_info(meta, loader.is_builtin(meta.key)) for meta in loader.list_strategies()]
    return {"data": result, "total": len(result)}


def _strategy_info(meta: StrategyMeta, is_builtin: bool) -> dict[str, Any]:
    """列表和详情共享同一组策略元数据。"""
    return {
        "key": meta.key,
        "name": meta.name,
        "description": meta.description,
        "timeframe": meta.timeframe,
        "kind": meta.kind,
        "is_builtin": is_builtin,
        "default_params": meta.default_params,
    }


# 返回给 LLM 的信号条数上限（全市场可能命中上百只，避免撑爆上下文）
_SCAN_MAX_HITS = 30


def scan_strategy(
    strategy_key: Annotated[str, "指定策略键，从工具描述列出的扫描策略中选择", "required"] = "",
    lookback_days: Annotated[int, "回看最近几日内出现的买入信号，默认5"] = 5,
    bar_days: Annotated[int, "读取的历史K线天数（形态判定窗口），默认150"] = 150,
    params: Annotated[Optional[dict[str, Any]], "策略参数覆盖，如 {ma_period: 20}"] = None,
    codes: Annotated[Optional[list[str]], "限定股票代码列表（不传=全市场）"] = None,
) -> dict:
    """按已指定的策略扫描近期买入信号，未限定股票池时扫描全市场。

    适用：用黄金坑、MACD 箱体等具体策略找股票。扫描通用 K 线形态用形态雷达，结合大盘和行业选股走普通聊天的行情分析选股。
    返回实际命中数量及覆盖；单股历史策略绩效用 backtest_strategy。
    """
    strategy_key = as_str(strategy_key)
    if not strategy_key:
        return {"error": "缺少参数: strategy_key"}

    from client.services.strategy_scanner import scan_market

    result = scan_market(
        strategy_key,
        lookback_days=int(lookback_days),
        bar_days=int(bar_days),
        params=params,
        codes=codes,
    )
    # 不支持选股的策略 / 扫描异常 → 顶层 error（chat_api 的 tool_ok 只看顶层 error 键，
    # 否则会把故障当成「市场没有信号」这一事实告诉模型）
    if "error" in result:
        return {"error": result["error"], "supported": result.get("supported", [])}

    hits = result.get("hits", [])
    return {
        "strategy_key": strategy_key,
        "hit_count": result.get("hit_count", len(hits)),
        "scanned": result.get("scanned", 0),
        "as_of": result.get("as_of"),
        "elapsed_ms": result.get("elapsed_ms", 0),
        "hits": [
            {
                "code": h.get("code", ""),
                "name": h.get("name", ""),
                "date": h.get("date", ""),
                "price": h.get("price", 0),
                "reason": h.get("reason", ""),
            }
            for h in hits[:_SCAN_MAX_HITS]
        ],
    }


# 返回给 LLM 的数组上限（避免超大 JSON 撑爆上下文）
_BACKTEST_MAX_SIGNALS = 50


def backtest_strategy(
    strategy_key: Annotated[str, "策略key，如 macd-cross/rsi-14/ma-crossover", "required"] = "",
    stock_code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
    count: Annotated[int, "回测K线根数，默认240（约一年）"] = 240,
    cash: Annotated[float, "初始资金，默认100000"] = 100000.0,
    params: Annotated[Optional[dict[str, Any]], "策略参数覆盖，如 {macd_fast: 12}"] = None,
) -> dict:
    """回测指定股票上的指定策略，返回历史绩效和信号摘要。

    适用：明确问回测、历史胜率或最大回撤。查当前指标或是否刚金叉时用市场指标查询。
    要比较 AI 信号评审过滤前后的绩效时直接用 backtest_review，该工具包含回测。
    """
    strategy_key = as_str(strategy_key)
    stock_code = normalize_code_or_raw(stock_code)

    if not strategy_key:
        return {"error": "缺少参数: strategy_key"}
    if not stock_code:
        return {"error": "缺少参数: stock_code"}

    from client.services.backtester import Backtester

    result = Backtester().run(strategy_key, stock_code, count=count,
                              cash=cash, params=params)
    if "error" in result:
        return {"error": result["error"]}

    # 精简输出：nav/trades/图表叠加等大数组不返回 LLM，只留指标与信号摘要
    return {
        "strategy_key": strategy_key,
        "stock_code": stock_code,
        "period": result.get("period"),
        "params": result.get("params", {}),
        "metrics": result.get("metrics", {}),
        "signals": result.get("signals", [])[:_BACKTEST_MAX_SIGNALS],
        "trade_count": len(result.get("trades", [])),
    }


def review_signal(
    stock_code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
    strategy_key: Annotated[str, "策略key，如 macd-cross/rsi-14", "required"] = "",
    signal: Annotated[str, "信号方向：buy/sell", "required"] = "",
    date: Annotated[str, "信号日期 YYYY-MM-DD，默认最新"] = "",
    price: Annotated[float, "信号价格（可选）"] = 0.0,
    reason: Annotated[str, "策略信号原因（可选）"] = "",
) -> dict:
    """评审一只股票的一个策略信号，返回强弱、评分和证据。

    适用：给定策略和买卖方向，问这一次信号的质量。填写 stock_code、strategy_key 和 signal。
    问是否出现信号先查对应的指标状态。问整段回测过滤前后对照时用 backtest_review。
    """
    stock_code = normalize_code_or_raw(stock_code)
    strategy_key = as_str(strategy_key)
    signal = as_str(signal).lower()
    date_value: Optional[str] = as_str(date) or None

    if not stock_code:
        return {"error": "缺少参数: stock_code"}
    if not strategy_key:
        return {"error": "缺少参数: strategy_key"}
    if signal not in ("buy", "sell"):
        return {"error": f"signal 仅支持 buy/sell，收到: {signal}"}

    from client.services.feature_extractor import build_snapshot
    from client.services.signal_reviewer import review_signal as _review

    try:
        snap = build_snapshot(stock_code, date_value)
    except Exception as e:
        return {"error": f"因子快照计算失败: {e}"}

    from client.tools.query_freshness import qualify
    verified = qualify("review_signal", {"date": date_value}, {"data": {"date": snap["date"]}})
    if verified.get("error"):
        return verified
    evt = {"strategy_key": strategy_key, "stock_code": stock_code,
           "date": snap["date"], "signal": signal,
           "price": price if price > 0 else None, "reason": reason}
    try:
        r = _review(evt, snap)
    except observe.EvidenceError:
        raise
    except Exception as e:
        return {"error": f"信号评审失败: {e}"}

    return {"data": {**{k: v for k, v in r.items() if k != "snapshot"}, "date": snap["date"]}}


def backtest_review(
    strategy_key: Annotated[str, "策略key，如 macd-cross/rsi-14", "required"] = "",
    stock_code: Annotated[str, "股票代码，支持6位自动识别", "required"] = "",
    count: Annotated[int, "回测K线根数，默认240"] = 240,
    cash: Annotated[float, "初始资金，默认100000"] = 100000.0,
) -> dict:
    """回测指定股票和策略，并比较 AI 信号评审过滤前后的绩效。

    适用：明确要对比信号过滤前后胜率、盈亏等。一次调用完成回测、逐笔评审和对照。
    仅做普通回测用 backtest_strategy，评审某一个信号用 review_signal。
    """
    strategy_key = as_str(strategy_key)
    stock_code = normalize_code_or_raw(stock_code)

    if not strategy_key:
        return {"error": "缺少参数: strategy_key"}
    if not stock_code:
        return {"error": "缺少参数: stock_code"}

    from client.services.backtester import Backtester
    from client.services.signal_reviewer import review_backtest

    result = Backtester().run(strategy_key, stock_code, count=count, cash=cash)
    if "error" in result:
        return {"error": result["error"]}

    try:
        r = review_backtest(result, save=False)
    except observe.EvidenceError:
        raise
    except Exception as e:
        return {"error": f"回测评审失败: {e}"}
    return {
        "strategy_key": r["strategy_key"],
        "stock_code": r["stock_code"],
        "baseline": r["baseline"],       # 全部交易统计
        "filtered": r["filtered"],       # 仅 strong/weak 交易统计
        "reviews": r["reviews"][:30],    # 每笔评审摘要（含 trade_pnl_pct）
    }


def register(manager: Any) -> int:
    """将本模块的 Action 注册到 ActionManager

    2026-09-24：`optimize_strategy`（参数优化）与 `check_strategy_health`（策略体检）
    随"参数优化 + 验证"整体下线（用户决定从 0 重构策略模块），工具数 36 → 34。

    2026-09-28：`scan_strategy` **恢复注册**。选股器已于 2026-09-24 重新设计
    （`strategy_scanner.scan_market` 直读 MySQL 日K + `@register_scanner` 注册
    策略自带的纯函数扫描入口，与回测共用同一判定函数），旧的
    `evaluate_signal` 批量快通道退役问题不复存在。此前 AI 工具层未跟着恢复，
    导致 AI 被 SKILL 误导"选股已下线"而放弃可用能力（表扬 review 发现）。
    """
    from client.services.strategy_scanner import supported_strategies

    manager.register(query_strategy, category="strategy_research")
    manager.register(scan_strategy, category="stock_selection",
                     desc=f"{scan_strategy.__doc__ or ''}\n支持的策略键：{'、'.join(supported_strategies())}。")
    manager.register(backtest_strategy, category="strategy_research")
    manager.register(review_signal, category="strategy_research")
    manager.register(backtest_review, category="strategy_research")
    return 5
