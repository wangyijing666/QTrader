"""检索拒答与低置信度边界（spec 90 §2.1 ~ §2.4）

**为什么要有这个模块**：RAG 最大的失败模式不是"检索不到"，而是"检索不到却硬编一个答案"。
模型拿到 `items=[]` 不会自动说"不知道"，它倾向于用参数化记忆补一段看似合理的话 ——
而研报知识库的引用溯源（`source.url`）在这种情况下反而成了幻觉的背书，**比不接 RAG 更危险**。
所以「低了就拒答」不能只靠 prompt 提醒，必须落成**可测的代码契约**。

设计要点（都与 spec 逐条对应）：

- **决策链顺序写死**（§2.1）：① 空/低分 → ② 放宽重检 → ③ 仍低则拒答 → ④ 达标则作答。
  `top1 >= t_low` 的首次结果**直接作答**，不触发放宽（避免"答得出来的也被重检搅乱"）。
- **`t_floor` 是绝对下限**：放宽只允许把门槛降**到** `t_floor` 为止，不得更低。
- **拒答时 `items` 必为 `[]`**：宁可丢掉候选片段，也不把低分片段交给模型"自己看着办"。
- **拒答绝不生成新文本**：`note` 是固定常量，`reason` 取闭集，除它们之外不写任何自然语言。
- **`decide` 不做 IO**：放宽重检的检索由调用方注入（`retry`），所以本模块可纯单测。

`retry(attempt) -> evidence`：`evidence` 与首次检索同形状（`{"ok","items","trace"}`）。
`retry=None` 表示调用方不支持重检（例如单测或旧调用方）——此时②直接跳到③。
"""
from __future__ import annotations

from client.infra.execution_evidence import EvidenceError

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Sequence

logger = logging.getLogger(__name__)

# ── 返回契约常量（§2.4，`reason` 闭集，不得自造）─────────────────────────
REASON_EMPTY = "empty_results"
REASON_BELOW_LOW = "below_low"
REASON_BELOW_FLOOR = "below_floor"
REASON_DISABLED = "config_disabled"
REASONS = (REASON_EMPTY, REASON_BELOW_LOW, REASON_BELOW_FLOOR, REASON_DISABLED)
NOTE_ABSTAIN = "未找到足够依据，拒绝作答"

# 放宽策略名（§2.3；一次放宽里全部生效，`strategy` 记生效项的 `+` 连接）
STRATEGIES = ("strip_stopwords", "extract_entities", "lower_threshold", "widen_window")
WIDEN_MONTHS_PER_ROUND = 3          # 默认 3 个月/轮（按语料 published_at 分布取的保守值）
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


@dataclass(frozen=True)
class AbstentionConfig:
    """拒答配置（§2.2）

    默认值 = `client/settings.yaml` 的 `rag.abstention` 段，且**由评测扫描反推**，
    不是拍脑袋（定稿扫描表见 `docs/2026-10-17-RAG拒答实测报告.md`）。
    """
    enabled: bool = True
    t_low: float = 0.96
    t_floor: float = 0.95
    relax_rounds: int = 1
    relax_min_score_step: float = 0.10


DEFAULTS = AbstentionConfig()


# ══ 配置读取 + 护栏（§2.2；越界即夹取 + warning，**绝不抛**）══════════════

def _as_float(value: Any, default: float) -> float:
    """`float()` 兜底：模型/YAML 会给出 `"0.9"`、`None`、`""`、`"abc"` 这类值"""
    if isinstance(value, bool):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def load_abstention_config(raw: dict[str, Any] | None = None) -> AbstentionConfig:
    """读 `rag.abstention` 并**夹取**非法值（spec §2.2 护栏表）

    对齐 `client/app/chat_budget.py::_parse_int` 的降级风格：**越界夹取 + warning，不抛异常**。
    `t_floor` 必须严格小于 `t_low` —— 放宽容忍的下限高于触发条件时，决策链会退化成
    「要么直接作答、要么永远拒答」，这是必须被挡住的配置错误。
    """
    if raw is None:
        from client.services.rag.embedding import load_rag_config

        cfg_root = load_rag_config()
        raw = cfg_root.get("abstention") if isinstance(cfg_root.get("abstention"), dict) else {}
    ab = raw if isinstance(raw, dict) else {}

    enabled = _as_bool(ab.get("enabled"), DEFAULTS.enabled)
    t_low = _as_float(ab.get("t_low"), DEFAULTS.t_low)
    if not (0.0 < t_low <= 1.0):
        logger.warning("[RAG] rag.abstention.t_low=%r 越界（须 0<t_low<=1），夹取", t_low)
        t_low = min(1.0, max(0.01, t_low))

    t_floor = _as_float(ab.get("t_floor"), DEFAULTS.t_floor)
    if not (0.0 <= t_floor < t_low):
        logger.warning("[RAG] rag.abstention.t_floor=%r 越界（须 0<=t_floor<t_low=%s），夹取",
                       t_floor, t_low)
        t_floor = min(t_floor, t_low - 0.01)
        t_floor = max(0.0, t_floor)

    relax_rounds = _as_int(ab.get("relax_rounds"), DEFAULTS.relax_rounds)
    if not (0 <= relax_rounds <= 2):
        logger.warning("[RAG] rag.abstention.relax_rounds=%r 越界（须 0..2），夹取", relax_rounds)
        relax_rounds = min(2, max(0, relax_rounds))

    step = _as_float(ab.get("relax_min_score_step"), DEFAULTS.relax_min_score_step)
    if not (0.0 < step <= 0.2):
        logger.warning("[RAG] rag.abstention.relax_min_score_step=%r 越界（须 0<step<=0.2），夹取", step)
        step = min(0.2, max(0.001, step))

    return AbstentionConfig(enabled=enabled, t_low=t_low, t_floor=t_floor,
                            relax_rounds=relax_rounds, relax_min_score_step=step)


# ══ 分数读取（容忍 dict / 对象两种元素，容忍缺字段）════════════════════

MISSING = object()


def _item_score(item: Any) -> float | None:
    """取 `rerank_score`；**字段缺失返回 None**（§2.7-4：缺失即触发低分分支，不开绿灯）"""
    if isinstance(item, dict):
        raw = item.get("rerank_score", MISSING)
    else:
        raw = getattr(item, "rerank_score", MISSING)
    if raw is MISSING or raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _scores(items: Sequence[Any]) -> tuple[float | None, bool]:
    """返回 `(top1, missing_score)`；`top1=None` 表示无可用分数（含 items 为空）"""
    vals: list[float] = []
    missing = False
    for it in items or []:
        s = _item_score(it)
        if s is None:
            missing = True
        else:
            vals.append(s)
    return (max(vals) if vals else None), missing


# ══ 放宽重检（§2.3）═══════════════════════════════════════════════════

def _shift_months(day: str | None, months: int) -> str | None:
    """`YYYY-MM-DD` 往前推 `months` 个月；解析不了就返回 None（不猜日期）"""
    if not day:
        return None
    try:
        d = date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return None
    total = d.year * 12 + (d.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    if not (1 <= year <= 9999):
        return None
    try:
        return date(year, month, min(d.day, 28)).isoformat()
    except ValueError:
        return None


def _entities(query: str, vocab: Sequence[str] | None) -> list[str]:
    """抽 6 位股票代码（归一为 `600519.SH`）+ 语料词表内的公司名/行业名"""
    out: list[str] = []
    for code in _CODE_RE.findall(query or ""):
        try:
            from client.tools.deps import normalize_code

            norm = normalize_code(code)
        except Exception:  # noqa: BLE001 — 归一失败就原样用，不影响检索
            norm = code
        if norm and norm not in out:
            out.append(str(norm))
    for name in vocab or []:
        name = str(name).strip()
        if len(name) >= 2 and name in (query or "") and name not in out:
            out.append(name)
    return out


def relax_queries(query: str, stock_code: str | None, cfg: AbstentionConfig, *,
                  date_from: str | None = None,
                  vocab: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """产出 `relax_rounds` 个放宽尝试（§2.3）

    **四个策略在同一次放宽里全部生效**，所以每轮只产出一个 `RelaxAttempt` —— 不是四次串行检索：

    | 策略 | 本实现 |
    |---|---|
    | `strip_stopwords` | 复用 `retriever.tokenize`（jieba + 停用词/疑问词 + 子词去重） |
    | `extract_entities` | 6 位代码走 `deps.normalize_code` 归一 + 语料词表命中（词表由调用方注入，保持本函数不做 IO） |
    | `lower_threshold` | `min_score = max(t_floor, t_low - step × 轮次)`，**不得低于 `t_floor`** |
    | `widen_window` | `date_from` 前推 3 个月/轮（**仅当调用方给了日期**才有可放宽的窗口） |

    **等价即跳过**（spec 原文）：放宽后既没有新增实体、实词也没变化、窗口也没变 →
    返回 `[]`，调用方据此直接判拒答，**不为等价查询浪费一次检索**。

    注意 `strategy` 的写法：spec §2.3 既要求"四个策略全部生效"、又把 `strategy` 列成
    四个单值之一，两者字面冲突。本实现取**可执行**的那一种：`strategy` 是生效项的
    `+` 连接（如 `"strip_stopwords+extract_entities+lower_threshold"`），
    每个分量都在 §2.3 的闭集内（已在 §7 变更记录里留痕）。
    """
    from client.services.rag.retriever import tokenize          # 延迟导入避免循环

    base = tokenize(query)
    ents = _entities(query, vocab)
    if stock_code and str(stock_code) not in ents:
        ents.append(str(stock_code))
    words = ents + [w for w in base if w not in ents]

    attempts: list[dict[str, Any]] = []
    for rnd in range(1, max(0, int(cfg.relax_rounds)) + 1):
        used: list[str] = []
        if base:
            used.append("strip_stopwords")
        if ents:
            used.append("extract_entities")

        new_date = None
        if date_from:
            new_date = _shift_months(date_from, WIDEN_MONTHS_PER_ROUND * rnd)
            if new_date and new_date != date_from:
                used.append("widen_window")

        min_score = max(float(cfg.t_floor), float(cfg.t_low)
                        - float(cfg.relax_min_score_step) * rnd)
        used.append("lower_threshold")

        if not words:
            # 「等价即跳过」的落地口径（spec §2.3 末句）：把「等价」理解为**这次放宽与首次
            # 检索完全一样**。首次检索没有 `min_score` 过滤，而放宽轮的门槛是
            # `max(t_floor, t_low - step×r) < t_low`，两者必然不同 —— 所以唯一真正等价的情形是
            # 「放宽后连一个检索词都没有」（query 全是停用词、无实体、无窗口可放宽）：
            # 检索词相同 ⇒ 结果必然相同，不必浪费一次检索。
            continue
        attempts.append({
            "query": " ".join(words) if words else str(query or "").strip(),
            "min_score": round(min_score, 6),
            "date_from": new_date,
            "strategy": "+".join(used),
            "round": rnd,
        })
    return attempts


# ══ 决策链（§2.1，顺序写死四步）═══════════════════════════════════════

def _reranker_is_noop(trace: dict[str, Any]) -> bool:
    """实际生效的重排器是不是 NoOp（**量纲护栏**，spec 90 风险 #3）

    `NoOpReranker` 把 `rerank_score` 直接等于**融合分**（RRF 量级 0.016~0.033），
    与真实重排分的 `[0,1]` 分布**完全不同尺度**。此时拿 `t_low=0.9` 去卡会得到
    「**所有**查询都拒答」这一毫无意义的结论（2026-10-17 的拒答报告 §4.2 实测复现过）。

    所以：**重排器降级 → 分数门禁失效**（只保留"空召回即拒答"），并如实记进 trace。
    这也解释了为什么 `--reranker noop` 的对照轴不能用来定阈值 —— 定阈值必须用真实重排分。
    """
    name = str((trace or {}).get("reranker") or "").strip().lower()
    return name in ("noop", "noopreranker") or name.startswith(("noop_", "noop-", "noop "))


def decide(evidence: dict[str, Any], cfg: AbstentionConfig, *,
           query: str = "", stock_code: str = "", date_from: str = "",
           retry: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
           vocab: Sequence[str] | None = None) -> dict[str, Any]:
    """四步决策链 → §2.4 的 `Verdict`

    `evidence` = 首次检索结果（spec 89 形状，`items[i].rerank_score` 归一化到 `[0,1]`）。
    **纯函数**：唯一的副作用来源是注入的 `retry`（放宽重检的检索由调用方做）。
    """
    items = list(evidence.get("items") or [])
    top1, missing = _scores(items)
    trace = dict(evidence.get("trace") or {})
    scale_mismatch = _reranker_is_noop(trace)
    scale_warn = any((s or 0.0) > 1.0 for s in
                     [_item_score(i) for i in items] if s is not None)

    # ── 关闭即完全不介入（默认回退路径，§2.7-4）──
    if not cfg.enabled:
        return {**evidence, "ok": True, "verdict": "answer", "items": items,
                "note": "", "best_score": top1, "relaxed": False, "trace": trace}

    # ① 首次结果达标 → **直接作答**（§2.1 核心不变量：不触发放宽重检）
    #    量纲护栏：NoOp 下分数不可比，只要**有召回**就算达标（只保留"空召回即拒答"）。
    first_ok = bool(items) and (scale_mismatch or (top1 is not None and top1 >= cfg.t_low))
    if first_ok:
        return {"ok": True, "verdict": "answer", "items": items, "note": "",
                "best_score": top1, "relaxed": False,
                "score_scale_warning": scale_warn, "trace": trace}

    # ② 放宽重检（`relax_rounds=0` 或没有可放宽的内容 → 直接进 ③）
    attempts: list[dict[str, Any]] = []
    rounds_used = 0
    final_items, final_top = [], None
    from_retry = False          # 最终候选是否来自放宽重检（决定 below_floor 的判据）
    gate_met = False            # 是否有某一轮放宽**达到了该轮门槛**（决定能否作答）
    plan = relax_queries(query, stock_code or None, cfg,
                         date_from=date_from or None, vocab=vocab)
    if retry is not None and plan:
        for attempt in plan:
            rounds_used += 1
            try:
                ev2 = retry(attempt) or {}
            except EvidenceError:
                raise
            except Exception as e:  # noqa: BLE001 — 重检失败不改变语义：当作没重检到
                logger.warning("[RAG] 放宽重检异常，按未命中处理: %s: %s", type(e).__name__, e)
                ev2 = {}
            r_items = list(ev2.get("items") or [])
            r_top, r_missing = _scores(r_items)
            missing = missing or r_missing
            attempts.append({"strategy": attempt.get("strategy", ""),
                             "query": attempt.get("query", ""),
                             "min_score": attempt.get("min_score"),
                             "top1": r_top})
            scale_warn = scale_warn or any(
                (s or 0.0) > 1.0 for s in [_item_score(i) for i in r_items] if s is not None)
            # ★ 语义（§2.1 步骤②③）：**放宽之后只有放宽结果算数** —— 首轮低分、放宽又没捞到
            # 东西时，不能把首轮那条 <t_low 的结果"捡回来"当作答依据（否则 `t_low` 对判定
            # 毫无影响，"低分→拒答"这条验收就不成立）。
            final_items, final_top, from_retry = r_items, r_top, True
            if r_items and (scale_mismatch or (
                    r_top is not None and r_top >= float(attempt.get("min_score") or 0.0))):
                gate_met = True
                break

    abstain_trace = {
        "t_low": cfg.t_low, "t_floor": cfg.t_floor,
        "relax_rounds_used": rounds_used,
        "attempts": attempts,
        "missing_score": missing,
        "score_scale_warning": scale_warn,
        "scale_mismatch": scale_mismatch,
    }

    # ④ 放宽达标 → 作答
    if gate_met:
        relaxed = True
        return {"ok": True, "verdict": "answer", "items": final_items, "note": "",
                "best_score": final_top, "relaxed": relaxed,
                "score_scale_warning": scale_warn, "trace": trace}

    # ③ 拒答（空召回 / 放宽后仍空 / 仍低于 t_floor / 没有任何一轮达到放宽门槛）。
    # `reason` 口径（对 §2.4 闭集的落地读法）：
    #   - `below_floor`：放宽轮**捞到了**片段，但分数低于绝对下限 `t_floor`（严重信号）；
    #   - `below_low`  ：首轮就低分，而放宽后**仍未达到可作答的门槛**（含没捞到、或捞到但不够）；
    #   - `empty_results`：首轮为空且放宽后仍空。
    below_floor_score = bool(final_items and final_top is not None
                             and final_top < cfg.t_floor)
    if from_retry and below_floor_score:
        reason = REASON_BELOW_FLOOR
    elif not items:
        reason = REASON_EMPTY
    else:
        reason = REASON_BELOW_LOW
    trace["abstain"] = abstain_trace
    return {"ok": True, "verdict": "abstain", "items": [], "note": NOTE_ABSTAIN,
            "reason": reason, "best_score": final_top,
            # 拒答是"放宽之后"才下的结论 → 放宽发生过就记 True（过程细节在 trace.abstain）
            "relaxed": rounds_used > 0,
            "score_scale_warning": scale_warn, "trace": trace}


def best_score(items: Sequence[Any]) -> float:
    """兼容旧调用方：最高 `rerank_score`（无分可用时 0.0）"""
    top, _ = _scores(items)
    return float(top or 0.0)


__all__ = ["AbstentionConfig", "DEFAULTS", "NOTE_ABSTAIN", "REASONS", "REASON_BELOW_FLOOR",
           "REASON_BELOW_LOW", "REASON_DISABLED", "REASON_EMPTY", "STRATEGIES", "best_score",
           "decide", "load_abstention_config", "relax_queries"]
