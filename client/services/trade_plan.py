"""
交易计划服务（28-交易计划持续生效整改SPEC；初版设计见已归档的 22-spec）

逐股 AI 分析：真实持仓 + 因子快照 + 审核策略信号 + 大盘环境 → LLM 结构化操作建议。
复用 signal_reviewer 的 LLM 调用与落库模式（可注入 fake 测试）。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any, Optional
from urllib.parse import urlsplit

from pymysql.err import OperationalError, ProgrammingError

from client.services.app_config import trade_config
from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.db_pool import execute_query, get_connection, rows_as_dicts
from client.services.market_env import get_market_env
from client.services.feature_extractor import build_snapshot
from client.services.strategy_loader import get_strategy_loader
from client.services.signal_runner import SignalRunner
from client.domain.models import Route
from client.services.signal_reviewer import _default_llm_call, _parse_json
from client.services.trading_calendar import get_calendar

logger = logging.getLogger(__name__)

ACTIONS = ("add", "hold", "reduce", "stop_loss")

# 自动作废（reconcile）相关
PLAN_STATUS_REASON_MAX = 200      # status_reason 列上限
STATUS_REASON_AUTO = "系统自动作废"

# 已有表增量加列（幂等；已存在则忽略 1060 Duplicate column）
_ALTER_TABLE_SQLS = [
    "ALTER TABLE trade_plan ADD COLUMN status_reason VARCHAR(200) DEFAULT NULL "
    "COMMENT '状态流转原因（系统自动作废时写偏离详情）' AFTER status",
    "ALTER TABLE trade_plan ADD COLUMN confirmed_at DATETIME DEFAULT NULL COMMENT '确认时间（北京时间）'",
    "ALTER TABLE trade_plan ADD COLUMN expires_at DATETIME DEFAULT NULL COMMENT '计划到期时间（北京时间）'",
    "ALTER TABLE trade_plan ADD COLUMN plan_version_id BIGINT UNSIGNED DEFAULT NULL "
    "COMMENT '当前记录对应的确认版本；历史无版本时为空'",
]

_CREATE_VERSION_SQL = """
CREATE TABLE IF NOT EXISTS trade_plan_version (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    stock_code VARCHAR(20) NOT NULL,
    execution_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin DEFAULT NULL COMMENT '审批执行标识',
    trace_id VARCHAR(64) DEFAULT NULL COMMENT '生成链路标识',
    confirmed_at DATETIME(6) NOT NULL,
    expires_at DATETIME NOT NULL,
    effective_until DATETIME(6) NOT NULL COMMENT '有效区间的排他上界',
    end_reason VARCHAR(20) DEFAULT NULL COMMENT '提前结束原因；到期由时间判断',
    body JSON NOT NULL COMMENT '确认时的计划正文与证据快照',
    UNIQUE KEY idx_plan_version_execution (execution_id),
    KEY idx_plan_version_stock_time (stock_code, confirmed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='交易计划确认版本'
"""

_schema_ready = False
_schema_lock = Lock()
_account_lock = Lock()
_account_users = 0
_account_changing = False
_account_needs_reload = False


class PlanAccountBusy(ValueError):
    """计划仍依赖当前账户，或账户正在切换。"""


class PlanAccountCheckUnavailable(RuntimeError):
    """未能核实当前账户是否有尚未结束的交易计划。"""


class PlanVersionConflict(ValueError):
    """请求未标明所见计划，或该版本已被另一份计划替换。"""


@contextmanager
def using_plan_account() -> Iterator[None]:
    """登记计划采集、审批与核对，不在模型调用或数据库查询期间持锁。"""
    global _account_users
    with _account_lock:
        if _account_changing:
            raise PlanAccountBusy("账户正在切换，请稍后重新核对交易计划。")
        if _account_needs_reload:
            raise PlanAccountBusy("账户配置已保存，连接尚未重建，请先重新应用数据源设置。")
        _account_users += 1
    try:
        yield
    finally:
        with _account_lock:
            _account_users -= 1


def _has_open_plans() -> bool:
    """仅只读检查当前计划和确认门。首次使用前未建的表没有待处理项。"""
    now = plan_now()
    for sql in (
        "SELECT 1 FROM trade_plan WHERE status='active' AND (expires_at IS NULL OR expires_at>%s) LIMIT 1",
        "SELECT 1 FROM trade_plan_approval WHERE state='pending' AND expires_at>%s LIMIT 1",
    ):
        try:
            if execute_query(sql, (now,)):
                return True
        except ProgrammingError as error:
            if error.args[0] != 1146:
                raise
    return False


def _plan_alert_boundary() -> dict[str, Any]:
    """无监控写入时记录换户界线，自增序号区分 DATETIME 同秒或进位的提醒。"""
    try:
        rows = execute_query("SELECT id FROM plan_alert_log ORDER BY id DESC LIMIT 1")
    except ProgrammingError as error:
        if error.args[0] != 1146:
            raise
        rows = []
    return {"at": plan_now().isoformat(timespec="seconds"), "last_id": rows[0]["id"] if rows else 0}


def plan_account_needs_reload() -> bool:
    """检查当前进程是否有已保存但尚未成功接入的账户变更。"""
    with _account_lock:
        return _account_needs_reload


def plan_account_saved() -> None:
    """换户配置已写入。新数据源就绪前，禁止按旧实例生成或确认计划。"""
    global _account_needs_reload
    with _account_lock:
        _account_needs_reload = True


@contextmanager
def changing_plan_account() -> Iterator[dict[str, Any]]:
    """当前计划按股唯一，无账户归属。存在未完成工作时保留原账户与所有计划。"""
    global _account_changing, _account_needs_reload
    with _account_lock:
        if _account_changing or _account_users:
            raise PlanAccountBusy("当前账户有正在处理的交易计划，请稍后再切换账户。")
        _account_changing = True
    try:
        try:
            boundary = None if _has_open_plans() else _plan_alert_boundary()
        except Exception as exc:
            raise PlanAccountCheckUnavailable("无法核实当前账户的交易计划和提醒，请检查数据库后再切换账户。") from exc
        if boundary is None:
            raise PlanAccountBusy("当前账户有生效中或待确认的交易计划，请先处理或等待到期后再切换账户。")
        yield boundary
        with _account_lock:
            _account_needs_reload = False
    finally:
        with _account_lock:
            _account_changing = False


# ── plan 字段归一化 ──


def _normalize_plan_items(raw_list, required_keys=("condition", "action")):
    """将 plan 数组中的字符串元素归一化为 {condition, action} 对象。

    LLM 有时返回纯字符串数组 ["反弹至16.5元"]，
    有时返回对象数组 [{condition: "反弹至16.5元", action: "减仓"}]，
    有时返回字符串化的 JSON 数组字符串 '["..."]'。
    本函数统一处理为 [{condition, action}, ...] 格式。
    """
    if raw_list is None:
        return []
    # 如果整体是字符串（双重序列化），先解析
    if isinstance(raw_list, str):
        try:
            raw_list = json.loads(raw_list)
        except (json.JSONDecodeError, TypeError):
            return []
    if not isinstance(raw_list, list):
        return []

    result = []
    for item in raw_list:
        if isinstance(item, str):
            result.append({"condition": item, "action": ""})
        elif isinstance(item, dict):
            result.append(item)
        else:
            result.append({"condition": str(item), "action": ""})
    return result


# 动作关键词（从长到短匹配，避免短词误切），用于从 condition 末尾拆分出 action
_ACTION_KEYWORDS = [
    # 清仓系列（长→短）
    ("强制止损清仓", "清仓"),
    ("全部清仓", "清仓"),
    ("无条件清仓", "清仓"),
    ("坚决清仓", "清仓"),
    ("市价清仓", "清仓"),
    ("立即清仓", "清仓"),
    ("止损清仓", "清仓"),
    ("清仓止损", "止损"),
    ("全部止损离场", "止损离场"),
    ("暂时不加仓", "暂不加仓"),
    ("可考虑小幅加仓", "加仓"),
    ("可小仓试探", "加仓"),
    ("再减剩余仓位", "减仓"),
    ("减仓剩余仓位的50%", "减仓50%"),
    ("分批减仓", "减仓"),
    ("分批回补", "回补"),
    ("减仓50%", "减仓50%"),
    ("减仓至", "减仓"),
    ("止盈卖出50%", "止盈50%"),
    ("减仓", "减仓"),
    ("清仓", "清仓"),
    ("止损", "止损"),
    ("止盈", "止盈"),
    ("加仓", "加仓"),
    ("回补", "回补"),
    ("持有", "持有"),
    ("观望", "观望"),
    ("继续持有", "持有"),
    ("暂无加仓计划", "暂无加仓计划"),
]


def _postprocess_plan_items(items, item_type="take_profit"):
    """后处理 plan 数组：当 action 为空时，尝试从 condition 中拆分出 action。

    LLM 常把 action 文本混入 condition，如：
    - condition="反弹至15元减仓", action=""  →  condition="反弹至15元", action="减仓"
    - condition="跌破14元止损", action=""  →  condition="跌破14元", action="止损"
    """
    result = []
    for item in items:
        if not isinstance(item, dict):
            result.append(item)
            continue

        condition = (item.get("condition") or "").strip()
        action = (item.get("action") or "").strip()

        # action 已有值，跳过拆分
        if action:
            result.append(item)
            continue

        # 尝试从 condition 末尾拆分 action
        new_condition, new_action = _split_condition_action(condition)
        if new_action:
            item = {**item, "condition": new_condition, "action": new_action}

        result.append(item)
    return result


def _split_condition_action(text):
    """从 condition 文本末尾提取 action 关键词。

    Returns:
        (condition_without_action, action)
    """
    if not text:
        return text, ""

    for keyword, action_label in _ACTION_KEYWORDS:
        if text.endswith(keyword):
            candidate = text[: -len(keyword)].rstrip("，,、 ")
            # 拆分后 condition 不能太短（至少保留触发条件的核心描述）
            if len(candidate) >= 2:
                return candidate, action_label
    return text, ""

# 中文到英文的action映射
ACTION_MAP = {
    "加仓": "add",
    "持有": "hold",
    "减仓": "reduce",
    "止损": "stop_loss",
}

PLAN_SYSTEM_PROMPT = """你是 A 股持仓操作顾问。基于该股持仓成本/盈亏、talib 因子快照、大盘环境与内置策略信号，
给出加仓/持有/减仓/止损建议。须输出 JSON，无多余文本。

输出要求：必须返回一个 JSON 对象，结构如下：
{"action": "add"或"hold"或"reduce"或"stop_loss",
 "confidence": 0到100的整数（越大建议越确定）,
 "reason": "操作理由",
 "risk": "风险提示"}

约束：
- 大盘环境为"震荡市"时倾向 reduce/stop_loss，避免 add；
- 持仓亏损（profit_ratio < 0）且策略信号含 sell 时倾向 stop_loss；
- 若引用【分时资金特征】数据，必须使用"疑似主力/资金面迹象"措辞，并注明为分钟量价估算、非交易所精确大单数据；该特征缺失时不得提及；
- 仅输出 JSON，不要包含其他文本。"""

PLAN_PREVIEW_PROMPT = """你是 A 股持仓计划分析助手。先核对持仓与带交易日期的本地价量，再判断技术趋势、策略信号和市场环境是否一致，最后用财务、研报、新闻、披露线索复核风险。须输出 JSON，无多余文本。

输出要求：必须返回一个 JSON 对象，结构如下：
{"action": "add"或"hold"或"reduce"或"stop_loss",
 "confidence": 0到100的整数（越大建议越确定）,
 "reason": "操作理由",
 "risk": "风险提示",
 "plan": {
   "target_weight": "目标仓位占比（如 15%）",
   "take_profit": [{"kind": "price_threshold", "direction": "at_or_above", "price": "20.00", "action": "减仓"}],
   "stop_loss": [{"kind": "manual_check", "condition": "收盘跌破均线且放量", "action": "复核持仓"}],
   "add_plan": []
 }}

约束：
- 计划只覆盖本次预览的短期交易窗口。理由应说明本地价量与策略支持或冲突之处，风险应说明影响判断的证据缺失；空信号不是一致持有；
- 大盘环境和已审核的策略信号仅用于交叉验证；同族不重复计票，不据此单独决定加仓或止损；
- 公告、媒体仅提供索引统计，只能提示用户核查原文，不得据此推断事件、买卖方向或价位。机构评级和 EPS 是研报观点或预测，仅作背景，不得作为买卖或价位依据；
- 数值条件必须有本地价量或持仓成本依据，说明参考口径；账户现价缺失时不得把日线收盘价说成实时价；
- 条件必须明确 kind。只有盘中纯价格阈值才能用 price_threshold，只填 direction（at_or_above 或 at_or_below）、符合证券报价单位的正十进制字符串 price、action。
- 收盘价、百分比、指标、放量、公告或组合条件一律用 manual_check，只填 condition 原文和 action。加仓条目额外填 type；没有条件返回空数组。不编造数据；
- 若引用【分时资金特征】数据，必须使用"疑似主力/资金面迹象"措辞，并注明为分钟量价估算、非交易所精确大单数据；该特征缺失时不得提及；
- 仅输出 JSON，不要包含其他文本。"""


# ── 数据获取 ──


def _load_positions() -> list[dict]:
    """获取真实账户持仓（已过滤 volume=0，含 weight_pct）"""
    summary = DataSourceManager().get_active().get_portfolio_summary()
    return plan_positions(summary)


def plan_strategy_revision(strategy_key: str) -> str:
    """计算待审核版本，覆盖策略模块、本地策略基类、信号执行代码和默认参数。"""
    from client.domain.strategies import indicators
    from client.services.backtrader_engine import BacktraderEngine

    loader = get_strategy_loader()
    meta, strategy = loader.get_meta(strategy_key), loader.get_strategy(strategy_key)
    if meta is None or strategy is None:
        raise ValueError(f"未登记的计划策略：{strategy_key}")
    classes = [cls for cls in strategy.__mro__ if cls.__module__.startswith("client.domain.strategies.")]
    sources = sorted({Path(inspect.getfile(source))
                      for source in [*classes, indicators, SignalRunner, BacktraderEngine]})
    payload = {
        "key": strategy_key, "timeframe": meta.timeframe, "params": meta.default_params,
        "sources": {path.name: path.read_text(encoding="utf-8") for path in sources},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _collect_strategy_signals(stock_code: str, positions_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """仅运行计划准入名单中的匹配版本，保留每项状态与版本证据。"""
    approvals = trade_config().get("plan_strategy_approvals", {})
    if not isinstance(approvals, dict):
        raise ValueError("交易计划策略准入配置必须是映射")
    if not approvals:
        return []
    loader = get_strategy_loader()
    evidence: list[dict[str, Any]] = []
    runner = SignalRunner()
    for key, approval in approvals.items():
        if not isinstance(key, str) or not isinstance(approval, dict) or any(
            not isinstance(approval.get(field), str) or not approval[field].strip()
            for field in ("revision", "review_ref", "family")
        ) or re.fullmatch(r"[0-9a-f]{64}", approval["revision"]) is None:
            raise ValueError("策略准入条目必须包含有效的 revision、review_ref 和 family")
        row = {"strategy_key": key, **{field: approval[field] for field in ("review_ref", "family")},
               "approved_revision": approval["revision"]}
        evidence.append(row)
        meta = loader.get_meta(key)
        if meta is None:
            row["status"] = "unknown_strategy"
            continue
        revision = plan_strategy_revision(key)
        row["revision"] = revision
        if revision != approval["revision"]:
            row["status"] = "revision_mismatch"
            continue
        row.update({"params": dict(meta.default_params), "timeframe": meta.timeframe})
        route = Route(stock_code=stock_code, strategy_key=meta.key,
                      custom_params=dict(meta.default_params))
        try:
            evaluation = runner.evaluate(route, positions=positions_map)
        except Exception:
            logger.exception("已审核策略运行失败：%s", key)
            row["status"] = "failed"
            continue
        row.update({"status": evaluation.status, "observed_at": evaluation.observed_at})
        if evaluation.signal is not None:
            sig = evaluation.signal
            row.update({"side": sig.side.value, "price": sig.price, "reason": sig.reason})
    return evidence


# ── Prompt 与校验 ──


def _yi(value: Any) -> str:
    """金额转「亿元」展示；非法值给占位符，避免整行丢失"""
    try:
        return f"{float(value) / 1e8:.2f}亿"
    except (TypeError, ValueError):
        return "—"


def _collect_fundamentals(stock_code: str) -> dict:
    """采集本地研报、财务和近期新闻；未设置的字段代表对应来源读取失败。"""
    out: dict[str, Any] = {}
    try:
        from client.services.report_storage import query_stock_report

        report = query_stock_report(stock_code, page=1, page_size=5)
        out["reports"] = (report.get("items") or [])[:5]
        out["report_total"] = int(report.get("total") or 0)
        out["rating_dist"] = report.get("rating_dist") or []
    except Exception as e:  # noqa: BLE001 — 单项缺失不应阻断计划生成
        logger.warning("[trade_plan] 研报采集失败（忽略）: %s", e)

    try:
        from client.services.financial_storage import query_stock_financial

        out["financials"] = (query_stock_financial(stock_code).get("items") or [])[:4]
    except Exception as e:  # noqa: BLE001
        logger.warning("[trade_plan] 财务采集失败（忽略）: %s", e)

    try:
        from client.services.news_storage import query_stock_news

        news = query_stock_news(stock_code, page=1, page_size=8)
        out["news"] = (news.get("items") or [])[:8]
    except Exception as e:  # noqa: BLE001
        logger.warning("[trade_plan] 新闻采集失败（忽略）: %s", e)

    return out


def _evidence_date(value: Any) -> date | None:
    """校验数据源的日期，不把外部文本当作日期交给模型。"""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _media_index(rows: list[dict[str, Any]], as_of: date) -> list[dict[str, str]]:
    """提取 30 日内最多五条媒体索引，外部文字仅保留在确认依据中。"""
    since = as_of - timedelta(days=29)
    items = []
    for row in rows:
        published = _evidence_date(row.get("publish_time"))
        title = row.get("title")
        if not published or not since <= published <= as_of or not isinstance(title, str) or not title.strip():
            continue
        item = {"title": " ".join(title.split())[:160], "date": published.isoformat(),
                "source": " ".join(str(row.get("source") or "").split())[:60]}
        url = row.get("url")
        if isinstance(url, str) and not re.search(r"[\x00-\x20<>\\]", url):
            try:
                parsed = urlsplit(url)
            except ValueError:
                parsed = None
            if parsed and parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None:
                item["url"] = url
        items.append(item)
    return sorted(items, key=lambda item: item["date"], reverse=True)[:5]


def _finite_number(value: Any) -> bool:
    """仅接受已由存储层转换的有限数值。"""
    return type(value) in (int, float) and math.isfinite(value)


def _format_fundamentals(ctx: dict, media: list[dict[str, str]]) -> list[str]:
    """只把结构化数值、固定枚举和规范日期写入模型提示。"""
    lines: list[str] = []

    reports = ctx.get("reports") or []
    if reports:
        dist = "，".join(
            f"{d['label']}{d['count']}"
            for d in ctx.get("rating_dist") or []
            if d.get("label") in ("买入", "增持", "中性", "减持", "卖出")
            and type(d.get("count")) is int and d["count"] > 0
        )
        total = ctx.get("report_total")
        count_text = f"共{total}条记录" if type(total) is int and total >= len(reports) else f"样本{len(reports)}条"
        lines.append(
            f"【研报】{count_text}（机构观点）"
            + (f"；评级分布 {dist}" if dist else "")
        )
        eps = next((r.get("eps_forecast_current") for r in reports
                    if _finite_number(r.get("eps_forecast_current"))), None)
        if eps is not None:
            lines.append(f"【一致预期】EPS {eps}")

    financials = ctx.get("financials") or []
    if financials:
        parts = []
        for row in financials:
            period = _evidence_date(row.get("report_date"))
            if not period:
                continue
            values = [f"{label}{_yi(row[key]) if key != 'roe' else f'{row[key]}%'}"
                      for label, key in (("营收", "revenue"), ("净利", "net_profit"), ("ROE", "roe"))
                      if _finite_number(row.get(key))]
            if values:
                parts.append(f"{period.isoformat()} {' '.join(values)}")
        if parts:
            lines.append("【财务】" + "；".join(parts))

    if media:
        days = "、".join(dict.fromkeys(item["date"] for item in media))
        lines.append(f"【近期新闻】本地媒体索引样本 {len(media)} 条，日期：{days}。"
                     "正文未核实，仅供用户核查，不作为方向或价位依据。")

    return lines


def _build_plan_prompt(position: dict, snapshot: dict,
                       signals: list[dict], env: dict, *, fundamentals: dict | None = None,
                       evidence: dict | None = None) -> str:
    """构造逐股 LLM 分析 user prompt"""
    code = position.get("stock_code", "")
    name = position.get("stock_name", "")
    volume = position.get("volume")
    avg = position.get("avg_price") or "未知"
    last = position.get("last_price") or "未知"
    mv = position.get("market_value")
    pr = position.get("profit_ratio") if avg != "未知" else "未知"
    wt = position.get("weight_pct")
    lines = [
        f"【持仓】{name}({code}) 数量{volume}股/成本{avg}/现价{last}"
        f"/市值{mv}/盈亏率{pr}%/持仓市值占比{wt}%",
    ]
    env_label = env.get("label", "")
    if env_label:
        lines.append(
            f"【大盘环境】{env_label}（趋势股占比 {env.get('trending_ratio')}"
            f"，平均ADX {env.get('avg_adx')}）")
    fund_line = _build_fund_feature_line(code) if fundamentals is None else fundamentals.get("fund_line")
    if fund_line:
        lines.append(fund_line)
    triggered = [signal for signal in signals if signal.get("status") == "triggered"]
    if triggered:
        sig_dict = {s["strategy_key"]: {"side": s["side"], "price": s.get("price"),
                                         "reason": s["reason"], "family": s["family"],
                                         "revision": s["revision"], "observed_at": s["observed_at"]}
                    for s in triggered}
        lines.append(f"【策略信号】{json.dumps(sig_dict, ensure_ascii=False)}")
    else:
        lines.append("【策略信号】无可采纳的触发信号，无法据此判断持有或买卖方向。")
    if signals:
        labels = {"triggered": "已触发", "not_triggered": "未触发", "insufficient_data": "数据不足",
                  "failed": "评估失败", "unknown_strategy": "策略未登记", "revision_mismatch": "版本未获审核"}
        lines.append("【策略评估】" + "；".join(f"{row['strategy_key']}：{labels[row['status']]}" for row in signals))
    lines.append("同族策略属于相关证据，不能重复计票；只有已审核且实际触发的策略可作为方向证据。")
    lines.append(
        f"【因子快照】日线日期 {snapshot.get('date') or '未知'}，收盘 {snapshot.get('close')}，当日涨跌 "
        f"{snapshot.get('change_pct')}%，趋势 {snapshot.get('trend')}")
    for k, v in (snapshot.get("factors") or {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("【历史分位（近一年）】")
    for k, v in (snapshot.get("percentiles") or {}).items():
        lines.append(f"- {k}: {v}%")
    if snapshot.get("patterns"):
        lines.append("【K线形态】" + "，".join(
            f"{k}({v})" for k, v in snapshot["patterns"].items()))
    source_data = _collect_fundamentals(code) if fundamentals is None else fundamentals
    media = (evidence.get("media_news", []) if evidence is not None else
             _media_index(source_data.get("news", []), _evidence_date(snapshot.get("date")) or plan_now().date()))
    lines.extend(_format_fundamentals(source_data, media))
    if evidence is not None:
        status_labels = {"available": "有数据", "empty": "未查到记录", "unavailable": "不可用",
                         "unsupported": "该标的类型未接入披露检索", "not_approved": "无匹配审核版本",
                         "not_triggered": "审核策略未触发", "insufficient_data": "策略数据不足"}
        lines.append("【采集状态】" + "；".join(
            f"{name}：{status_labels[status]}" for name, status in evidence["statuses"].items()
        ))
        if evidence["disclosures"]:
            days = "、".join(sorted({item["date"] for item in evidence["disclosures"]}, reverse=True))
            lines.append(f"【公告索引】巨潮资讯返回 {len(evidence['disclosures'])} 条原文入口，日期：{days}。"
                         "正文未核实，仅提示用户在确认卡打开原文，不得据此判断事件、方向或交易价位。")
    return "\n".join(lines)


def _build_fund_feature_line(stock_code: str) -> str | None:
    """5日分时资金特征摘要行（30-SPEC；估算口径，失败/缺失静默降级）"""
    try:
        from client.services.intraday_fund_features import get_fund_features
        f = get_fund_features(stock_code)
    except Exception:
        return None
    if not f or not f.get("summary"):
        return None
    return f"【分时资金特征·估算】{f['summary']}"


def _validate_result(raw: dict, position: dict) -> dict:
    """校验并归一化 LLM 返回的交易建议"""
    action = str(raw.get("action", "")).strip()

    # 支持中文action：如果是中文，转换为英文
    if action in ACTION_MAP:
        action = ACTION_MAP[action]
    else:
        action = action.lower()

    if action not in ACTIONS:
        raise ValueError(f"非法 action: {action}，必须为 {ACTIONS}")
    try:
        confidence = int(raw.get("confidence"))
    except (TypeError, ValueError):
        raise ValueError(f"confidence 非数字: {raw.get('confidence')!r}")
    if not 0 <= confidence <= 100:
        raise ValueError(f"confidence 越界: {confidence}")
    reason = str(raw.get("reason", "")).strip()
    risk = str(raw.get("risk", "")).strip()
    if not reason:
        raise ValueError("reason 不能为空")

    # 提取plan字段并序列化为JSON字符串
    # 注意：LLM可能返回字符串格式的JSON数组，需要先解析
    plan = raw.get("plan", {})
    if not isinstance(plan, dict):
        plan = {}

    # 归一化 take_profit / stop_loss / add_plan：
    # LLM 可能返回纯字符串、字符串化数组、对象数组等混合格式
    # 统一为 [{condition, action}, ...] 对象数组
    for key in ["take_profit", "stop_loss"]:
        plan[key] = _postprocess_plan_items(_normalize_plan_items(plan.get(key)), key)
    # add_plan 额外需要 type 字段
    raw_add = plan.get("add_plan")
    normalized_add = _normalize_plan_items(raw_add, required_keys=("type", "condition", "action"))
    for item in normalized_add:
        if "type" not in item:
            item["type"] = ""
    plan["add_plan"] = _postprocess_plan_items(normalized_add, "add_plan")

    plan_json = json.dumps(plan, ensure_ascii=False)

    return {
        "stock_code": position.get("stock_code", ""),
        "stock_name": position.get("stock_name", ""),
        "action": action,
        "confidence": confidence,
        "reason": reason,
        "risk": risk,
        "volume": position.get("volume"),
        "avg_price": position.get("avg_price"),
        "last_price": position.get("last_price"),
        "market_value": position.get("market_value"),
        "profit_ratio": position.get("profit_ratio"),
        "position_ratio": position.get("weight_pct"),
        "plan_json": plan_json,
    }


# ── 逐股分析 ──


def analyze_position(
    position: dict,
    llm_call: Callable[[str, str], dict] = _default_llm_call,
    *,
    snapshot: Optional[dict] = None,
    signals: Optional[list] = None,
    env: Optional[dict] = None,
) -> dict:
    """为单只持仓股生成交易计划（快照 → 信号 → prompt → LLM → 校验）

    Args:
        position: 持仓 dict（stock_code/stock_name/volume/avg_price/last_price 等）
        llm_call: LLM 调用函数 (system, user) -> dict，可注入 fake
        snapshot: 可选的预先算好的因子快照（六轮 P2-3：编排层已算过时传入，
            避免每股重复计算 —— 原实现每股算 2 次快照、2 次 9 策略信号，
            即每股 18 次 K 线 HTTP）
        signals: 可选的预先算好的策略信号
        env: 可选的大盘环境

    Returns:
        校验后的建议 dict（action/confidence/reason/risk + 持仓标识字段）

    Raises:
        ValueError: 因子快照数据不足
        RuntimeError: LLM 调用失败
    """
    code = position["stock_code"]
    if snapshot is None:
        snapshot = build_snapshot(code, None)
    if signals is None:
        signals = _collect_strategy_signals(code, {})
    if env is None:
        env = get_market_env()
    prompt = _build_plan_prompt(position, snapshot, signals, env)
    raw = llm_call(PLAN_SYSTEM_PROMPT, prompt)
    return _validate_result(raw, position)


def build_plan_preview(
    position: dict,
    llm_call: Callable[[str, str], dict] = _default_llm_call,
) -> dict:
    """为单只持仓股生成交易计划预览（含完整 plan 明细，不落库）

    供 23-SPEC TriggerFlow 确认门使用：生成 action/confidence/reason/risk +
    plan 明细（目标仓位/止盈止损/加仓），用户确认或修改后由工作流落库。

    Args:
        position: 持仓 dict
        llm_call: LLM 调用函数 (system, user) -> dict

    Returns:
        校验后的预览 dict（action/confidence/reason/risk + plan 明细）

    Raises:
        ValueError: 因子快照数据不足或 LLM 输出非法
    """
    code = position["stock_code"]
    snapshot = build_snapshot(code, None)
    signals = _collect_strategy_signals(code, {})
    env = get_market_env()
    prompt = _build_plan_prompt(position, snapshot, signals, env)
    raw = llm_call(PLAN_PREVIEW_PROMPT, prompt)
    base = _validate_result(raw, position)
    plan = raw.get("plan")
    if not isinstance(plan, dict):
        plan = {}
    base["plan"] = plan
    return base


# ── 编排入口 ──


@using_plan_account()
def generate_plans(
    llm_call: Callable[[str, str], dict] = _default_llm_call,
    stock_code: str | None = None,
) -> dict:
    """为指定持仓股生成当日交易计划（不指定则全部持仓）

    Args:
        llm_call: LLM 调用函数
        stock_code: 指定股票代码，None 则生成全部

    Returns:
        {plan_date, market_env, total, plans, skipped, failed}

    Raises:
        ValueError: 无持仓
    """
    positions = _load_positions()
    if not positions:
        raise ValueError("暂无持仓，无法生成计划")
    if stock_code:
        positions = [p for p in positions if p.get("stock_code") == stock_code]
        if not positions:
            raise ValueError(f"持仓中未找到 {stock_code}")
    env = get_market_env()
    env_label = env.get("label", "")
    plan_date = date.today().isoformat()
    plans: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    for pos in positions:
        code = pos.get("stock_code", "")
        # 每股只采集一次快照与审核策略证据，再交给 analyze_position。
        try:
            snap = build_snapshot(code, None)
            signals = _collect_strategy_signals(code, {})
        except ValueError as e:
            skipped.append({"stock_code": code,
                            "reason": f"因子快照数据不足: {e}"})
            continue
        try:
            plan = analyze_position(pos, llm_call=llm_call,
                                    snapshot=snap, signals=signals, env=env)
        except (ValueError, RuntimeError) as e:
            failed.append({"stock_code": code, "error": str(e)})
            continue
        plan["plan_date"] = plan_date
        plan["market_env_label"] = env_label
        plan["strategy_signals_json"] = json.dumps(signals, ensure_ascii=False)
        plan["snapshot_json"] = json.dumps(
            {"close": snap.get("close"), "change_pct": snap.get("change_pct"),
             "trend": snap.get("trend")}, ensure_ascii=False)
        save_plan(plan)
        plans.append(plan)
    return {"plan_date": plan_date, "market_env": env,
            "total": len(positions), "plans": plans,
            "skipped": skipped, "failed": failed}


# ── 持久化 ──

def plan_now() -> datetime:
    """返回与计划 DATETIME 字段一致的北京时间。"""
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def plan_expiry(confirmed_on: date) -> datetime:
    """确认日不计入，取其后第 5 个实际交易日的收盘时间。"""
    return datetime.combine(get_calendar().nth_trading_day_after(confirmed_on, 5), time(15))


def _plan_json_value(value: Any) -> str:
    """精确保留数据库日期和十进制数，拒绝意外的正文类型。"""
    if isinstance(value, (date, datetime, Decimal)):
        return str(value)
    raise TypeError(f"计划正文不能序列化 {type(value).__name__}")


def write_plan_version(cur: Any, row: dict[str, Any], *, execution_id: str | None = None) -> int:
    """在调用方事务中保存不可变正文、结束旧版并切换当前版本。"""
    code = row["stock_code"]
    # 用每股唯一的当前行序列化写入，首次并发保存也有同一个锁。
    cur.execute(
        "INSERT INTO trade_plan (plan_date, stock_code, action, confidence) "
        "VALUES (CURRENT_DATE, %s, %s, %s) ON DUPLICATE KEY UPDATE id=id",
        (code, row["action"], row["confidence"]),
    )
    cur.execute("SELECT plan_version_id FROM trade_plan WHERE stock_code=%s FOR UPDATE", (code,))
    previous = cur.fetchone()
    previous_id = previous["plan_version_id"] if isinstance(previous, dict) else previous[0]
    confirmed_at = plan_now()
    expires_at = plan_expiry(confirmed_at.date())
    plan_date = row.get("plan_date") or confirmed_at.date().isoformat()
    if previous_id is not None:
        _close_plan_version(cur, previous_id, confirmed_at, "replaced")
    body = json.dumps({**row, "plan_date": plan_date}, ensure_ascii=False,
                      default=_plan_json_value, allow_nan=False)
    cur.execute(
        "INSERT INTO trade_plan_version "
        "(stock_code, execution_id, trace_id, confirmed_at, expires_at, effective_until, body) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (code, execution_id, row.get("trace_id"), confirmed_at, expires_at, expires_at, body),
    )
    version_id = int(cur.lastrowid)
    cur.execute(
        "UPDATE trade_plan SET plan_date=%s, stock_name=%s, volume=%s, avg_price=%s, last_price=%s, "
        "market_value=%s, profit_ratio=%s, position_ratio=%s, market_env_label=%s, action=%s, "
        "confidence=%s, reason=%s, risk=%s, strategy_signals_json=%s, snapshot_json=%s, plan_json=%s, "
        "confirmed_at=%s, expires_at=%s, plan_version_id=%s, status='active', status_reason=NULL "
        "WHERE stock_code=%s",
        (plan_date, row.get("stock_name", ""), row.get("volume"), row.get("avg_price"),
         row.get("last_price"), row.get("market_value"), row.get("profit_ratio"), row.get("position_ratio"),
         row.get("market_env_label"), row["action"], row["confidence"], row.get("reason", ""),
         row.get("risk", ""), row.get("strategy_signals_json", ""), row.get("snapshot_json", ""),
         row.get("plan_json", ""), confirmed_at, expires_at, version_id, code),
    )
    return version_id


def _close_plan_version(cur: Any, version_id: int, ended_at: datetime, reason: str) -> None:
    """仅缩短未结束的有效区间，不改变版本正文或已经发生的终止原因。"""
    cur.execute(
        "UPDATE trade_plan_version SET effective_until=GREATEST(confirmed_at,%s), end_reason=%s "
        "WHERE id=%s AND effective_until>%s AND end_reason IS NULL",
        (ended_at, reason, version_id, ended_at),
    )


def save_plan(row: dict[str, Any], *, execution_id: str | None = None) -> int:
    """保存计划版本和当前记录；任何异常都不留下单独一边的写入。"""
    ensure_plan_schema()
    conn = get_connection()
    try:
        conn.begin()
        with conn.cursor() as cur:
            version_id = write_plan_version(cur, row, execution_id=execution_id)
        conn.commit()
        return version_id
    finally:
        conn.close()


def ensure_plan_schema() -> None:
    """幂等补齐旧库字段及期限，保留计划内容、原时间戳与手工状态。"""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if not _schema_ready:
            _migrate_plan_schema()
            _schema_ready = True


def _migrate_plan_schema() -> None:
    """增量建表；旧记录保留空版本指针，不重建历史正文。"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for sql in _ALTER_TABLE_SQLS:
                try:
                    cur.execute(sql)
                except OperationalError as e:
                    if e.args[0] != 1060:
                        raise
            cur.execute(_CREATE_VERSION_SQL)
            # 旧库未单独存确认时间。生效计划最近更新时间即上次保存时间，
            # 已流转计划的更新时间是状态变更时间，只能用生成日估算。
            cur.execute(
                "SELECT id, CASE WHEN status='active' THEN COALESCE(updated_at, CAST(plan_date AS DATETIME))"
                " ELSE CAST(plan_date AS DATETIME) END AS confirmed_at FROM trade_plan WHERE expires_at IS NULL"
            )
            for row in rows_as_dicts(cur):
                confirmed_at = row["confirmed_at"]
                cur.execute(
                    "UPDATE trade_plan SET confirmed_at=%s, expires_at=%s, updated_at=updated_at "
                    "WHERE id=%s AND expires_at IS NULL",
                    [confirmed_at, plan_expiry(confirmed_at.date()), row["id"]],
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def expire_trade_plans() -> int:
    """把已到期限的生效计划置为过期，返回实际更新的行数。"""
    ensure_plan_schema()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trade_plan SET status='expired', status_reason='计划有效期已结束' "
                "WHERE status='active' AND expires_at <= %s", [plan_now()],
            )
            count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


def verified_holding_volumes(summary: Any) -> dict[str, int] | None:
    """核验完整持仓，汇总同一证券的分项数量。明确空清单才表示真空仓。"""
    if not isinstance(summary, dict) or summary.get("positions_ok", True) is not True:
        return None
    if ((summary.get("source") == "qmt_shared" or "positions_verified" in summary)
            and summary.get("positions_verified") is not True):
        return None
    positions = summary.get("positions")
    if not isinstance(positions, list):
        return None
    if "holding_count" in summary:
        count = summary["holding_count"]
        if type(count) is not int or count != len(positions):
            return None
    out: dict[str, int] = {}
    for item in positions:
        if not isinstance(item, dict):
            return None
        code, volume = item.get("stock_code"), item.get("volume")
        if (not isinstance(code, str) or not code.strip()
                or type(volume) is not int or volume < 0):
            return None
        normalized = normalize_stock_code(code)
        if summary.get("source") == "qmt_shared" and not normalized.endswith((".SH", ".SZ", ".BJ")):
            return None
        code = normalized or code.strip()
        out[code] = out.get(code, 0) + volume
    return out


def plan_positions(summary: Any) -> list[dict[str, Any]]:
    """计划生成需要唯一的成本与仓位基准，不能拿分项的第一行代表整只证券。"""
    holdings = verified_holding_volumes(summary)
    if holdings is None:
        raise ValueError("未取得可核验的账户持仓明细，请检查 QMT 账户与共享服务。")
    positions = summary["positions"]
    if len(positions) != len(holdings):
        raise ValueError("同一证券有多条持仓明细，无法核实统一成本，请核对后再生成交易计划。")
    return [item for item in positions if item["volume"] > 0]


def read_plan_volumes(source: Any) -> dict[str, int] | None:
    """预校验和审批只读所需数量，QMT 按账户及持仓完整性核实。"""
    from client.services.qmt_shared_source import QmtSharedSource

    if isinstance(source, QmtSharedSource):
        return source.get_position_volumes()
    return verified_holding_volumes({"positions": source.get_positions()})


def load_holdings() -> Optional[dict[str, int]]:
    """当前真实持仓 `{stock_code: volume}`（spec 28 §2.5 自动收敛的判定依据）

    **接口不可用返回 `None`**，与"真空仓 `{}`"严格区分——调用方据此决定是否敢改动数据。
    """
    try:
        summary = DataSourceManager().get_active().get_portfolio_summary()
    except Exception as e:  # noqa: BLE001
        logger.warning("[PLAN] 读取持仓失败: %s", e)
        return None
    holdings = verified_holding_volumes(summary)
    if holdings is None:
        logger.warning("[PLAN] 账户或持仓完整性不可核验，跳过计划核对")
    return holdings


def _deviation(plan_volume: Optional[int], held: Optional[int]) -> Optional[str]:
    """计划前提（生成时的持仓量）与当前持仓的偏离描述；未偏离返回 None

    规则（用户口径 2026-09-24）：**清仓 / 加仓 / 减仓都算偏离**——计划的止盈止损位是
    按当时的持仓量与成本设计的，持仓一变，"计划"就不再是那份计划了。

    刻意**不比对成本价**：`avg_price` 会被除权除息摊薄，用它判定会误杀有效计划。
    """
    if plan_volume is None:
        return None                     # 旧数据没有 volume 基线 → 不判定（宁可放过）
    if held is None or held <= 0:
        return f"持仓已清空（计划 {plan_volume} 股 → 0 股）"
    if int(plan_volume) != int(held):
        delta = int(held) - int(plan_volume)
        verb = "加仓" if delta > 0 else "减仓"
        return f"持仓已变动（{verb} {abs(delta)} 股：计划 {plan_volume} 股 → 现 {held} 股）"
    return None


@using_plan_account()
def reconcile_plan_status(summary: Optional[dict] = None,
                          query_fn: Optional[Callable] = None,
                          write_fn: Optional[Callable] = None,
                          dry_run: bool = False) -> dict:
    """持仓已偏离计划前提的 active 计划 → **自动作废**（spec 28 §2.5）

    背景（实测事故）：`trade_plan.status` 原本只能靠用户手动点「标记已执行/作废」流转，
    实测 7 条计划**全是 active**（executed/cancelled 各 0）——用户清仓 4 只后，这些
    "僵尸计划"仍被当作生效计划：盘后复盘复盘了已清仓的股票、盘中监控会对已无仓位的
    股票弹「触及止损」、晨报把它们列进"生效中的持仓计划"。

    Args:
        summary: 已取到的组合摘要（避免重复请求 QMT）；**None 时自行获取**；
                 仍未取到（接口不可用）→ **一条都不动** 并返回 `skipped=True`
        query_fn / write_fn: 注入点（测试用）
        dry_run: 只统计不改库

    Returns:
        {checked, cancelled: [...], kept, cancelled_count, skipped, reason, holdings}
    """
    q = query_fn or execute_query
    holdings = load_holdings() if summary is None else verified_holding_volumes(summary)
    if holdings is None:
        return {"checked": 0, "cancelled": [], "kept": 0, "cancelled_count": 0,
                "skipped": True, "holdings": None,
                "reason": "账户或持仓明细不可核验，未改动任何计划"}

    rows = q("SELECT stock_code, stock_name, volume, status, plan_version_id FROM trade_plan "
             "WHERE status='active' AND expires_at > %s", [plan_now()])
    cancelled: list[dict] = []
    kept = 0
    not_applied = 0
    for r in rows or []:
        code = str(r.get("stock_code") or "").strip()
        held = holdings.get(normalize_stock_code(code) or code)
        why = _deviation(r.get("volume"), held)
        if why is None:
            kept += 1
            continue
        if not dry_run and not _cancel_one(code, f"{STATUS_REASON_AUTO}：{why}", write_fn,
                                           checked_plan=r):
            not_applied += 1
            continue
        cancelled.append({"stock_code": code, "stock_name": r.get("stock_name") or "",
                          "plan_volume": r.get("volume"),
                          "current_volume": held if held is not None else 0,
                          "why": why})

    reason = f"{len(cancelled)} 份计划因持仓偏离{'将' if dry_run else '已'}作废" if cancelled else "全部计划与当前持仓一致"
    if not_applied:
        reason = f"已作废 {len(cancelled)} 份计划，另有 {not_applied} 份未应用本次核对结果"
    return {"checked": len(rows or []), "cancelled": cancelled, "kept": kept, "not_applied": not_applied,
            "cancelled_count": len(cancelled), "skipped": False,
            "holdings": holdings,
            "reason": reason}


def _cancel_one(code: str, reason: str, write_fn: Optional[Callable] = None, *,
                checked_plan: dict[str, Any] | None = None) -> bool:
    """把单只股票的 active 计划置为 cancelled 并记录原因（幂等：只动 active）"""
    reason = reason[:PLAN_STATUS_REASON_MAX]
    try:
        if write_fn is not None:
            return bool(write_fn(code, reason))
        if checked_plan is None:
            raise ValueError("自动作废缺少已核对的计划")
        return _end_current_plan(code, "cancelled", reason, plan_version_id=checked_plan["plan_version_id"])
    except PlanVersionConflict:
        return False
    except Exception as e:  # noqa: BLE001 — 单条失败不影响其它条
        logger.warning("[PLAN] 自动作废失败(%s): %s", code, e)
        return False


def query_plans(plan_date: str | None = None,
                limit: int = 50,
                status: str | None = None, *, stock_code: str | None = None) -> list[dict]:
    """查询交易计划列表，默认只返回尚未到期的生效计划。

    参数优先级：
    - plan_date=YYYY-MM-DD → 按生成日期过滤（兼容旧调用，不限状态）
    - status=active|executed|cancelled|expired → 按状态过滤；all 查询全部状态
    - 到期时立即按 expired 展示，不依赖定时任务落库
    - 指定 stock_code 时先按标的过滤，再应用 LIMIT
    """
    stock_filter = " AND stock_code=%s" if stock_code is not None else ""
    stock_params = [stock_code] if stock_code is not None else []
    now = plan_now()
    order = "updated_at DESC, created_at DESC"
    if plan_date is not None:
        where, params, order = "plan_date=%s", [plan_date], "created_at DESC"
    elif status in (None, "active"):
        where, params = "status='active' AND expires_at > %s", [now]
    elif status == "expired":
        where, params = "(status='expired' OR (status='active' AND expires_at <= %s))", [now]
    elif status in ("executed", "cancelled"):
        where, params = "status=%s", [status]
    elif status == "all":
        where, params = "1=1", []
    else:
        raise ValueError(f"非法 status: {status}")
    rows = execute_query(
        f"SELECT * FROM trade_plan WHERE {where}" + stock_filter + f" ORDER BY {order} LIMIT %s",
        [*params, *stock_params, limit],
    )
    for row in rows:
        if row.get("status") == "active" and row.get("expires_at") is not None and row["expires_at"] <= now:
            row["status"] = "expired"
            row["status_reason"] = "计划有效期已结束"
    return rows


def set_plan_status(stock_code: str, status: str, *, plan_version_id: int | None,
                    plan_id: int | None = None) -> bool:
    """手动结束用户所见版本，历史无版本计划须同时提供原行号。

    Returns:
        True：流转成功；False：该股无 active 计划（或不存在）
    """
    if status not in ("executed", "cancelled"):
        raise ValueError(f"status 必须为 executed 或 cancelled，收到: {status!r}")
    if plan_version_id is None and plan_id is None:
        raise PlanVersionConflict("缺少历史计划的记录编号，请刷新后重新选择。")
    for value in (plan_version_id, plan_id):
        if value is not None and (type(value) is not int or value <= 0):
            raise ValueError("计划版本号和记录编号须为正整数。")
    manual_reason = "用户手动标记已执行" if status == "executed" else "用户手动作废"
    return _end_current_plan(stock_code, status, manual_reason, plan_version_id=plan_version_id,
                             plan_id=plan_id)


def _end_current_plan(stock_code: str, status: str, reason: str, *,
                      plan_version_id: int | None, plan_id: int | None = None) -> bool:
    """与确认操作锁定同一行，取锁后再核对版本，状态和有效期在同一事务内更新。"""
    ensure_plan_schema()
    conn = get_connection()
    try:
        conn.begin()
        with conn.cursor() as cur:
            cur.execute("SELECT plan_version_id, id FROM trade_plan WHERE stock_code=%s FOR UPDATE", (stock_code,))
            previous = cur.fetchone()
            if previous is None:
                conn.rollback()
                return False
            if previous[0] != plan_version_id or (plan_id is not None and previous[1] != plan_id):
                raise PlanVersionConflict("当前交易计划已更新，请刷新后重新选择。")
            now = plan_now()
            cur.execute(
                "UPDATE trade_plan SET status=%s, status_reason=%s "
                "WHERE stock_code=%s AND status='active' AND expires_at > %s",
                (status, reason, stock_code, now),
            )
            ok = cur.rowcount > 0
            if ok and previous[0] is not None:
                _close_plan_version(cur, previous[0], now, status)
        conn.commit()
        return ok
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
