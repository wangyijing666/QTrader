"""模拟盘 AI 策略匹配 — 选股 → 从策略库推荐适合的策略（spec 67）

复用 feature_extractor.build_snapshot 取股票技术特征（趋势/量能/波动/形态/分位），
复用 signal_reviewer 的 LLM 调用范式（_default_llm_call），由 LLM 从内置策略库
（1d/1m）中挑出与该股当前特征最适配的策略。

设计：AI 定性判别（不做回测实证）；不落库、不回填挂载表单（仅展示）。
llm_call 可注入（默认 _default_llm_call 走 agent settings + httpx），测试注入 fake。
"""
from functools import partial
from typing import Any, Callable

from client.services.feature_extractor import build_snapshot
from client.services.signal_reviewer import _default_llm_call
from client.services.sim_engine import _normalize_code

# 模拟盘可挂载的周期（与 sim_engine._ALLOWED_TIMEFRAMES 口径一致）
_ALLOWED_TIMEFRAMES = ("1d", "1m")

MATCH_SYSTEM_PROMPT = """你是 A 股量化策略匹配专家。给定一只股票的技术特征快照与一份策略库清单，
请从清单中选出与该股当前特征最适配的策略。

匹配原则：
1. 趋势/突破类策略（如 donchian-channel / keltner-channel / ma-crossover / macd-cross / momentum）
   适配趋势明确（trend=up/down、ADX 高、均线多空排列）的股票
2. 摆动/回归类策略（如 rsi-14 / boll-band / bias / kdj / cci / williams-r）
   适配震荡（trend=sideways、ADX 低）或均值回归特征的股票
3. 形态/箱体类策略（macd-box / golden-pit / shadow-lure）按 K 线形态特征匹配
4. 每只策略给出评分（0-100 整数，越大越适配）与具体理由（须引用快照中的因子值与分位）

输出要求：必须返回一个 JSON 对象（不要输出任何多余文本），结构如下：
{"market_view": "对该股当前走势的一句话定性",
 "recommended": [{"strategy_key": "策略key（必须来自清单）", "score": 0到100整数, "reason": "适配理由"}]}"""


def _candidates() -> list:
    """候选策略 = 内置策略库中 1d/1m 的策略（与模拟盘可挂载口径一致）"""
    from client.services.strategy_loader import get_strategy_loader
    return [m for m in get_strategy_loader().list_strategies()
            if m.timeframe in _ALLOWED_TIMEFRAMES]


def _build_match_prompt(candidates: list, snapshot: dict, top_n: int) -> str:
    """构造匹配 user 提示词（策略库清单 + 股票特征快照）"""
    lines = ["【策略库（只可从中选择 strategy_key）】"]
    for m in candidates:
        lines.append(f"- {m.key}: {m.name}（{m.timeframe}）— {m.description}")
    lines.append("")
    lines.append(f"【股票特征】{snapshot.get('stock_code')} 收盘 {snapshot.get('close')}，"
                 f"当日 {snapshot.get('change_pct')}%，趋势 {snapshot.get('trend')}")
    env = snapshot.get("market_env") or {}
    if env:
        lines.append(f"【大盘环境】{env.get('label', '')}（趋势股占比 "
                     f"{env.get('trending_ratio')}，平均 ADX {env.get('avg_adx')}）")
    lines.append("【因子】")
    for k, v in (snapshot.get("factors") or {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("【近一年分位】")
    for k, v in (snapshot.get("percentiles") or {}).items():
        lines.append(f"- {k}: {v}%")
    if snapshot.get("patterns"):
        lines.append("【K线形态】" + "，".join(
            f"{k}({v})" for k, v in snapshot["patterns"].items()))
    lines.append(f"请从上述策略库中选出最多 {top_n} 个最适配的策略。")
    return "\n".join(lines)


def _normalize_recommendations(raw: dict, candidates_map: dict, top_n: int) -> list:
    """校验并归一化 LLM 推荐列表

    - strategy_key 不在候选集内 → 丢弃该条
    - score 非数 → 丢弃；越界 → 钳制到 0-100
    按 score 降序取 top_n，补中文 name。
    """
    out: list[dict] = []
    for item in (raw.get("recommended") or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("strategy_key", "")).strip()
        if key not in candidates_map:
            continue
        try:
            score = int(item.get("score"))
        except (TypeError, ValueError):
            continue
        score = max(0, min(100, score))
        out.append({
            "strategy_key": key,
            "name": candidates_map[key].name,
            "score": score,
            "reason": str(item.get("reason", "")).strip(),
        })
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:top_n]


def recommend_strategies(
    stock_code: str,
    *,
    top_n: int = 5,
    llm_call: Callable[[str, str], dict] | None = None,
) -> dict[str, Any]:
    """对选定股票用 AI 判别适合的内置策略

    Args:
        stock_code: 股票代码（6 位自动补后缀）
        top_n: 最多返回几个推荐
        llm_call: LLM 调用函数 (system, user) -> dict，可注入测试 fake；
            None 时用默认 _default_llm_call（max_tokens=8192, timeout=120——
            策略清单较长，reasoning 模型会把大量预算花在 reasoning_content（实测约
            1.6 万字符），过小会致 content 为空；且响应较慢需放宽超时）

    Returns:
        {"stock_code", "market_view", "recommendations": [
            {"strategy_key", "name", "score", "reason"}]}

    Raises:
        ValueError: 代码无法识别，或 K 线数据不足（build_snapshot），或 LLM 输出非 JSON
        RuntimeError: Agent 未初始化
    """
    code = _normalize_code(stock_code)
    snapshot = build_snapshot(code)
    candidates = _candidates()
    candidates_map = {m.key: m for m in candidates}
    if not candidates:
        return {"stock_code": code, "market_view": "", "recommendations": []}

    if llm_call is None:
        llm_call = partial(_default_llm_call, max_tokens=8192, timeout=120)
    user = _build_match_prompt(candidates, snapshot, top_n)
    raw = llm_call(MATCH_SYSTEM_PROMPT, user)
    if not isinstance(raw, dict):
        raise ValueError(f"LLM 输出非 JSON 对象: {raw!r}")
    return {
        "stock_code": code,
        "market_view": str(raw.get("market_view", "")).strip(),
        "recommendations": _normalize_recommendations(raw, candidates_map, top_n),
    }
