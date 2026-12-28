"""前置 LLM 意图识别（supervisor 路由的升级点）

## 定位

关键词路由（`supervisor.classify_route`）负责**快路径**：能唯一定位角色且
置信度足够时直接返回，不产生额外模型调用。只有下面三种「关键词不够用」
的情况才交给本模块：

1. 一个关键词都没命中（`direct`）——可能是闲聊，也可能是没被 keywords 覆盖的问法；
2. 命中多个角色（问题确实跨域，或关键词互相干扰）；
3. 单一角色但置信度低于阈值（只擦到一个弱关键词）。

## 安全边界（对齐 spec 97 §2.3）

- 模型**只提议、不授权**：输出只决定派给哪些角色，不改变任何执行权限；
- 任何失败（超时 / 空响应 / 脏 JSON / 抛异常 / 角色名非法）一律回落到
  关键词路由的结果，并记 warning —— 降级路径必须有测试锁住；
- 模型说「需要澄清」但给不出候选选项时同样回落：没有可点的选项，
  澄清交互无法成立，直接按关键词结果继续更稳妥。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

#: 一次澄清最多给出的候选方向数
CLARIFY_MAX_OPTIONS = 4

#: 候选方向的文案上限（防止模型写成一段话）
_OPTION_LABEL_MAX = 20
_OPTION_COMMAND_MAX = 120

#: 低于该置信度视为「关键词只擦到弱信号」，交给模型复核
CONFIDENCE_THRESHOLD = 0.4

#: 意图识别这一跳的超时（秒）。识别失败会回落关键词，不能拖慢整体
LLM_TIMEOUT_SECONDS = 8

_SYSTEM = """你是 QTrader 的意图路由分类器。用户消息可能同时涉及多个方面，
你的任务是判断该由哪些处理者来回答，或者判断是否需要先向用户澄清。

可选处理者：
{roles}

判断规则：
1. 问题明确、能落到一个或多个处理者 → routes 给出处理者（按相关性排序，最多 3 个），ambiguous=false。
2. 问题含糊到无法判断用户想要哪一类结果（例如只有「看看情况」「分析一下」「怎么样」），
   且给出候选问法能显著改善回答 → ambiguous=true，question 用一句话问清，options 给 2~4 个候选方向。
3. 只有真正需要澄清时才 ambiguous=true；能从上下文合理推断就直接路由。
4. options 里的 command 必须是**用户口吻的完整问句**，用户点击后会原样发出，
   因此要能独立成问，不要出现「选项一」这类指代。

只输出 JSON，不要解释：
{{"routes": ["charles-data"], "confidence": 0.0到1.0, "ambiguous": false, "reason": "一句话"}}
或
{{"ambiguous": true, "question": "一句话", "options": [{{"label": "不超过20字", "command": "完整问句"}}]}}
"""

_ROLE_HINTS = (
    ("charles-data", "行情、K线、分时、新闻、财务、研报、宏观、日历、板块、大盘、情绪"),
    ("zoe-analysis", "策略、全市场扫描、回测、信号评审、技术形态"),
    ("ethan-plans", "账户与持仓、下单撤单、交易计划、个股档案"),
    ("kris-risk", "风险、仓位集中度、既定规则是否被违反"),
    ("direct", "闲聊，或不需要任何数据工具就能回答的问题"),
)


def _default_call(system: str, user_prompt: str, **kwargs: Any) -> str:
    """默认模型通道（惰性导入，便于测试替换）"""
    from client.services.llm_client import call_llm

    return call_llm(system, user_prompt, max_tokens=512, temperature=0.0,
                    timeout=LLM_TIMEOUT_SECONDS, **kwargs)


def _as_confidence(value: Any, default: float = 0.6) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, num))


def _parse_json(text: Any) -> Optional[dict]:
    """截取首个 `{` 到末个 `}` 解析；失败返回 None（不抛）"""
    if not isinstance(text, str):
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _valid_routes() -> set[str]:
    from client.app.role_agents import ROLE_SKILLS

    return set(ROLE_SKILLS) | {"direct"}


def _normalize_options(raw: Any) -> list[dict[str, str]]:
    """候选方向归一化：剔除空项、截断文案、去重"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        command = str(item.get("command") or "").strip()
        if not label or not command or command in seen:
            continue
        seen.add(command)
        out.append({"label": label[:_OPTION_LABEL_MAX],
                    "command": command[:_OPTION_COMMAND_MAX]})
        if len(out) >= CLARIFY_MAX_OPTIONS:
            break
    return out


def _keyword_payload(decisions: list[Any]) -> dict:
    """把关键词路由结果整理成本模块的统一返回形状"""
    return {
        "source": "keyword",
        "ambiguous": False,
        "question": "",
        "options": [],
        "decisions": [
            {
                "route": getattr(d, "route", ""),
                "reason": getattr(d, "reason", ""),
                "confidence": _as_confidence(getattr(d, "confidence", 0.0), 0.0),
                "requires_confirmation": bool(getattr(d, "requires_confirmation", False)),
            }
            for d in decisions
        ],
    }


def should_recognize(decisions: list[Any]) -> bool:
    """关键词结果是否「不够明确」，需要模型复核"""
    if not decisions:
        return True
    routes = [getattr(d, "route", "") for d in decisions]
    if routes == ["direct"]:
        return True
    if len(routes) > 1:
        return True
    return _as_confidence(getattr(decisions[0], "confidence", 0.0), 0.0) < CONFIDENCE_THRESHOLD


def _build_system() -> str:
    roles = "\n".join(f"- {name}：{hint}" for name, hint in _ROLE_HINTS)
    return _SYSTEM.format(roles=roles)


def recognize_intent(
    message: str,
    decisions: list[Any],
    *,
    call: Optional[Callable[..., str]] = None,
    timeout: float = LLM_TIMEOUT_SECONDS,
) -> dict:
    """判断意图；返回统一结构（见 `_keyword_payload`）

    Args:
        message: 用户原话
        decisions: 关键词路由的结果（`RouteDecision` 列表），作为回落基线
        call: 模型调用替身，签名 `(system, user_prompt, **kwargs) -> str`
        timeout: 模型调用超时（仅默认通道生效，替身自行处理）
    """
    fallback = _keyword_payload(decisions)
    keyword_id = observe.record("intent.keyword_candidates", fallback, label="keyword_intent_candidates")
    if not should_recognize(decisions):
        observe.record("intent.model.skipped", data={"reason": "keyword_confident", "source_payload_id": keyword_id})
        return fallback

    caller = call or _default_call
    try:
        raw = caller(_build_system(), message)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 识别失败必须回落，不能中断对话
        observe.record("intent.model.failed", data={"error": type(e).__name__, "source_payload_id": keyword_id})
        logger.warning("[intent] 意图识别调用失败，错误类型 %s", type(e).__name__)
        return fallback

    data = _parse_json(raw)
    if data is None:
        observe.record("intent.business_parse.failed", data={"parser": "intent.json.v1", "keyword_payload_id": keyword_id})
        logger.warning("[intent] 意图识别返回无法解析，使用关键词路由")
        return fallback

    candidate_id = observe.record("intent.business_parsed", data, label="parsed_intent_proposal",
                                  data={"parser": "intent.json.v1", "keyword_payload_id": keyword_id})
    # 澄清分支：必须带得出候选选项，否则交互无法成立
    if data.get("ambiguous") is True:
        options = _normalize_options(data.get("options"))
        question = str(data.get("question") or "").strip()
        if options:
            result = {
                "source": "llm",
                "ambiguous": True,
                "question": question or "你想了解哪方面？",
                "options": options,
                "decisions": [],
            }
            observe.record("intent.selected", result, label="accepted_intent", data={"source_payload_id": candidate_id})
            return result
        observe.record("intent.validation_failed", data={"field": "options", "source_payload_id": candidate_id})
        logger.warning("[intent] 模型判为模糊但未给出候选选项，回落关键词路由")
        return fallback

    valid = _valid_routes()
    candidate_routes = data.get("routes")
    routes = ([route for route in candidate_routes if isinstance(route, str) and route in valid]
              if isinstance(candidate_routes, list) else [])
    if not routes:
        observe.record("intent.validation_failed", data={"field": "routes", "source_payload_id": candidate_id})
        logger.warning("[intent] 意图识别未给出合法角色，使用关键词路由")
        return fallback

    confidence = _as_confidence(data.get("confidence"), 0.6)
    reason = str(data.get("reason") or "模型意图识别").strip()[:200]
    confirm = bool(getattr(decisions[0], "requires_confirmation", False)) if decisions else False
    result = {
        "source": "llm",
        "ambiguous": False,
        "question": "",
        "options": [],
        "decisions": [
            {"route": route, "reason": reason,
             "confidence": confidence, "requires_confirmation": confirm}
            for route in routes
        ],
    }
    observe.record("intent.selected", result, label="accepted_intent", data={"source_payload_id": candidate_id})
    return result
