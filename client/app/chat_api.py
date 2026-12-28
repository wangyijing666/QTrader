"""
AI 对话 SSE 流式聊天 API

会话管理使用 Agently SessionExtension。Supervisor 将普通对话拆为子任务，
逐项输出结果、澄清状态或交易计划确认卡（见 106-SPEC）。

端点:
    POST   /api/agent/chat-stream    — SSE 流式对话
    POST   /api/agent/turns/cancel   — 停止匹配会话与轨迹的当前回合
    GET    /api/agent/sessions       — 列出会话
    POST   /api/agent/sessions       — 创建新会话
    DELETE /api/agent/sessions/<id>  — 删除会话
    POST   /api/agent/sessions/<id>/title — 更新标题
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import logging
import os
import re
import stat
import time
import threading
from pathlib import Path
from typing import Any, Generator, Iterable, List, NoReturn, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

from flask import Blueprint, Response, jsonify, request, stream_with_context
from werkzeug.exceptions import BadRequest, Forbidden, HTTPException, NotFound

from client.app import chat_access, supervisor
from client.app.chat_progress import ChatProgress
from client.services import chat_subtasks
from client.services.chat_attachment import (
    MAX_BYTES, MAX_IMAGES, ChatAttachment, current_images, delete_images, image_fields, load_image, message_images,
    image_request_space, model_images, prepare_attachment, save_images,
)

chat_bp = Blueprint("chat", __name__, url_prefix="/api/agent")

# 工具中文标签（供 SSE tool 事件使用）
TOOL_LABELS = {
    "query_trading_day": "A 股交易日历",
    "calculate_expression": "数值计算", "fin_base_stock_indicator_query": "个股基础指标", "read_benchmark_market": "基准指数行情",
    "fin_base_market_indicator_query": "股票、板块与指数指标查询",
    "fin_base_oper_indicator_query": "上市公司分部经营数据查询",
    "query_company_event_progress": "上市公司事项进展查询",
    "query_etf_holdings_comparison": "ETF 对比与持仓穿透",
    "query_stock_unlock_reduction": "个股解禁与股东减持查询",
    "query_company_ir_activity": "机构调研与管理层问答",
    "get_market_quote": "实时行情", "get_kline_data": "K线数据", "get_archived_daily_prices": "MySQL 日线归档",
    "get_archived_stock_candidates": "归档选股",
    "stock_select": "行情分析选股",
    "explain_stock_move": "个股涨跌解读",
    "get_5day_intraday": "5日分时", "get_intraday_data": "单日分时行情", "get_market_overview": "市场概览",
    "analyze_intraday": "分时走势分析", "get_intraday_tactics": "分时战术信号",
    "get_market_status": "市场状态", "get_stock_news": "个股新闻", "query_plan_disclosures": "公司公告索引",
    "scan_market_patterns": "形态雷达",
    "get_sector": "板块查询", "get_sector_list": "板块列表",
    "get_sector_rotation": "板块轮动",
    "get_sector_members": "板块成分股", "get_sector_sentiment": "板块情绪",
    "get_macro_indicators": "宏观指标", "get_financial_data": "财务数据",
    "get_report_data": "研报数据", "get_calendar_events": "财经日历",
    "get_catalyst_events": "催化剂事件",
    "get_portfolio": "账户持仓", "place_order": "下单告警",
    "get_today_orders": "今日委托", "get_today_deals": "今日成交",
    "cancel_order": "撤单告警", "generate_trade_plan": "生成交易计划",
    "get_trade_plan": "读取交易计划",
    "query_strategy": "策略查询",
    "get_strategy_list": "策略列表",
    "get_strategy_detail": "策略详情", "scan_strategy": "策略扫描",
    "backtest_strategy": "策略回测",
    "review_signal": "信号评审", "backtest_review": "回测评审",
    "list_stock_files": "个股文件", "read_stock_file": "读取文件",
    "write_stock_file": "写入文件", "web_search": "搜索",
    "search_deepseek_news": "联网搜索（DeepSeek）",
    "fetch_concept_history": "补查板块日线（DeepSeek）",
    "get_public_daily_closes": "补查同期收盘价",
    "get_public_stock_daily": "补查个股日 K（腾讯财经）",
    # spec 62：简报/体检类。**新增 Action 必须同步本表**，否则 tool 事件回落到
    # 英文原名（`:TOOL_LABELS.get(tool_name, tool_name)`），且前端会优先采用服务
    # 端 label、不再回落自己的中文映射 —— 回归守卫见
    # tests/test_action_registration.py::test_every_tool_has_server_label
    "get_morning_brief": "盘前晨报", "get_post_market_review": "盘后复盘", "get_news_sentiment": "新闻情绪",
    "get_factor_research_report": "因子研究报告",
    "get_data_health": "数据体检", "get_system_health": "系统体检",
    "get_similar_trades": "相似历史交易检索（Ump边裁）",
    "get_similar_history": "相似K线走势检索",
    # spec 89：研报知识库 RAG 混合检索（BM25 + 向量 + RRF + 重排）
    "search_research_kb": "研报知识库检索",
    # spec 43：Agent 记忆（用户自己的历史结论）
    "search_memory": "记忆检索", "save_memory": "保存记忆",
}

TOOL_STEPS = {
    "calculate_expression": "代入给定数值并核对公式与结果单位",
    "query_trading_day": "按已核验日历查询开休市及相邻交易日",
    "fin_base_stock_indicator_query": "核对所问股票、指标、时点及来源",
    "fin_base_market_indicator_query": "按所问周期核对指标、行情时间与样本覆盖",
    "fin_base_oper_indicator_query": "核对分项指标、正式披露版本和跨公司口径",
    "query_company_event_progress": "核对同一轮回购或分红的公告、进展和历史截至时间",
    "query_etf_holdings_comparison": "核对 ETF 报告、费率和共同披露的重仓",
    "query_stock_unlock_reduction": "按公开截止核对解禁安排、减持计划及实际成交",
    "query_company_ir_activity": "按公开截止核对活动、参与方和公司答复",
    "stock_select": "核对盘面、行业表现和个股入选依据",
    "explain_stock_move": "对齐个股、大盘及同行，核对公告和新闻时点",
    "generate_trade_plan": "核对持仓与日线 → 汇总策略和本地资料 → 查询公告 → 生成待确认计划",
    "get_market_quote": "查询实时行情",
    "get_kline_data": "获取K线数据",
    "get_5day_intraday": "查询5日分时",
    "analyze_intraday": "分析当日分时走势",
    "get_intraday_tactics": "计算分时多因子顺势信号",
    "get_market_overview": "获取市场概览",
    "get_market_status": "获取市场状态",
    "get_stock_news": "查询个股新闻",
    "scan_market_patterns": "扫描市场形态",
    "get_sector": "查询板块信息",
    "get_sector_rotation": "读取板块轮动证据",
    "get_sector_list": "获取板块列表",
    "get_sector_members": "获取板块成分股",
    "get_sector_sentiment": "获取板块情绪",
    "get_macro_indicators": "查询宏观指标",
    "get_financial_data": "获取财务数据",
    "get_report_data": "查询研报数据",
    "get_calendar_events": "获取财经日历",
    "get_catalyst_events": "查询催化剂事件",
    "get_portfolio": "获取账户持仓",
    "place_order": "生成下单告警（不会提交订单）",
    "cancel_order": "生成撤单告警（不会提交撤单）",
    "get_trade_plan": "读取当前生效的交易计划",
    "query_strategy": "查询已注册策略",
    "get_strategy_list": "获取策略列表",
    "get_strategy_detail": "获取策略详情",
    "scan_strategy": "扫描策略",
    "backtest_strategy": "执行策略回测",
    "review_signal": "执行信号评审",
    "backtest_review": "执行回测评审",
    "list_stock_files": "查询个股文件",
    "read_stock_file": "读取文件内容",
    "write_stock_file": "写入文件",
    "web_search": "执行网络搜索",
    "search_deepseek_news": "用 DeepSeek 官方搜索查找板块公开报道",
    "fetch_concept_history": "通过 DeepSeek 补查东方财富板块收盘日线",
    "get_public_daily_closes": "从腾讯财经读取同一日期区间的指数或已核实成分股日收盘价",
    "get_public_stock_daily": "从腾讯财经只读查询指定个股在所需日期内的前复权日 K",
    "get_morning_brief": "获取盘前晨报",
    "get_post_market_review": "读取盘后复盘证据",
    "get_factor_research_report": "读取因子检验报告",
    "get_news_sentiment": "查询新闻情绪与事件",
    "get_data_health": "检查采集数据完整性",
    "get_system_health": "检查系统组件健康",
}



# ── 持久化 ──
_SESSION_DIR = Path.home() / ".qtrader" / "users" / "default" / "live" / "agents" / "sessions"
_SESSION_TURNS_LOCK = threading.Lock()
_HEADER_WORKERS = 4
_HEADER_READERS = ThreadPoolExecutor(max_workers=_HEADER_WORKERS, thread_name_prefix="chat-header")

_TURN_STOPPED = "本轮已停止。"


class _ActiveTurn:
    """管理单轮执行的取消信号与计划发布边界。"""

    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        self.principal = chat_access.active.get().key
        self._lock = threading.Lock()
        self._cancelled = False
        self._sealed = False
        self._runner: tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def bind(self, task: asyncio.Task[Any]) -> None:
        """绑定本轮任务；若已收到取消则跳过启动。"""
        with self._lock:
            if self._cancelled:
                raise asyncio.CancelledError
            self._runner = (task.get_loop(), task)

    def cancel(self) -> bool:
        """接收主动取消，重复请求不打断已开始的清理。"""
        with self._lock:
            if self._cancelled:
                return True
            if self._sealed:
                return False
            self._cancelled = True
            if self._runner is not None:
                loop, task = self._runner
                loop.call_soon_threadsafe(task.cancel)
            return True

    def before_publish(self) -> None:
        """在计划确认门持久化前裁决取消与发布的竞争。"""
        with self._lock:
            if self._cancelled:
                raise asyncio.CancelledError
            self._sealed = True

    def finish(self) -> None:
        """结束任务绑定，停止接收新的取消请求。"""
        with self._lock:
            self._sealed = True
            self._runner = None


_ACTIVE_SESSION_TURNS: dict[str, _ActiveTurn] = {}


def _merge_assistant_tool_messages(messages: list[dict]) -> list[dict]:
    """合并assistant和tool消息

    当前格式：
    - user: {role: "user", content: "..."}
    - assistant: {role: "assistant", content: "...", tool_calls: [...]}
    - tool: {role: "tool", tool_call_id: "...", content: "..."}

    合并后格式：
    - user: {role: "user", content: "..."}
    - assistant: {role: "assistant", content: "...", tool_calls: [...], tool_results: [...]}

    这样加载历史时，assistant消息包含完整的工具调用信息。
    """
    merged = []
    i = 0
    while i < len(messages):
        msg = messages[i]

        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            # 收集后续的tool消息
            tool_results = []
            j = i + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                tool_results.append(messages[j])
                j += 1

            # 合并到assistant消息
            merged_msg = {**msg}
            if tool_results:
                merged_msg["tool_results"] = tool_results
            merged.append(merged_msg)
            i = j  # 跳过已合并的tool消息
        else:
            merged.append(msg)
            i += 1

    return merged


def _clean_text_for_storage(text: str) -> str:
    """清理文本中的特殊Unicode字符（emoji等），只保留中英文和常用标点"""
    if not text:
        return text
    # 只保留：ASCII字符、中文、常用标点
    # 过滤：emoji（0x1F000-0x1FFFF）、特殊符号（0x2600-0x26FF）等
    cleaned = []
    for char in text:
        code = ord(char)
        # 保留：ASCII (0-127)、中文 (0x4E00-0x9FFF)、常用标点
        if (code <= 127 or  # ASCII
            0x4E00 <= code <= 0x9FFF or  # 中文
            0x3000 <= code <= 0x303F or  # 中文标点
            0xFF00 <= code <= 0xFFEF or  # 全角字符
            code in (0x2014, 0x2018, 0x2019, 0x201C, 0x201D)):  # 常用标点
            cleaned.append(char)
        # 其他字符（emoji等）直接丢弃
    return ''.join(cleaned)


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _safe_session_path(session_id: str, *, create_directory: bool = False) -> Optional[Path]:
    """把 session_id 映射为会话目录内的安全路径；非法 id 返回 None

    六轮 D-C2（路径穿越）：`session_id` 来自请求体，且**飞书桥接直接把外部可控的
    chat_id 当 session_id 传进来**，而它此前只做 `.strip()` 就被拼进文件名 ——
    `..\\..\\x` 可让会话读写/删除落到 `_SESSION_DIR` 之外（任意 .jsonl 文件写/读/删）。
    此处按白名单校验字符集与长度，并用 resolve() 复核最终路径仍在会话目录内。
    """
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.match(sid):
        return None
    if create_directory:
        # Windows 并发首次保存时，缺失目录和已存在目录可能解析成不同的盘符前缀。
        _SESSION_DIR.mkdir(parents=True, exist_ok=True)
    try:
        base = _SESSION_DIR.resolve()
        path = (_SESSION_DIR / f"{sid}.jsonl").resolve()
        path.relative_to(base)          # 越界即抛 ValueError
    except (ValueError, OSError):
        return None
    return path


def _read_session_meta(session_id: str) -> dict[str, Any] | None:
    """仅读取已原子保存的会话头，避免加载模型、注册历史会话或解析消息。"""
    path = _safe_session_path(session_id)
    if path is None:
        return None
    return _read_header(path, session_id)


def _invalid_session_number(_: str) -> NoReturn:
    """拒绝浏览器无法解析的非有限 JSON 数值。"""
    raise ValueError("会话包含非有限数值")


def _session_header(line: bytes, session_id: str) -> dict[str, Any]:
    """文件名和持久化标识必须一致，旧会话允许只保留文件名。"""
    meta = json.loads(line.decode("utf-8"), parse_constant=_invalid_session_number)
    if not isinstance(meta, dict) or meta.get("key", session_id) != session_id:
        raise ValueError("会话摘要与文件标识不一致")
    return meta


def _read_header(path: Path, session_id: str, *, expected: os.stat_result | None = None) -> dict[str, Any] | None:
    """只读首行。枚举期间文件若被替换，不读取未核对的目标。"""
    try:
        with path.open("rb") as session:
            if expected is not None and not os.path.samestat(expected, os.fstat(session.fileno())):
                logger.info("跳过扫描时已更换的会话文件: %s", session_id)
                return None
            return _session_header(session.readline(), session_id)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("读取会话摘要失败: %s", session_id, exc_info=True)
        return None


def _scan_session_headers(paths: list[Path]) -> list[tuple[str, dict[str, Any] | None]]:
    """只读一批普通文件的首行，工作线程不参与身份判定。"""
    records: list[tuple[str, dict[str, Any] | None]] = []
    for path in paths:
        if not _SESSION_ID_RE.fullmatch(path.stem):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("无法核验会话文件: %s", path.stem, exc_info=True)
            records.append((path.stem, None))
            continue
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            continue
        records.append((path.stem, _read_header(path, path.stem, expected=info)))
    return records


def _owned_session_headers(*, unverified: list[str] | None = None) -> Generator[tuple[str, dict[str, Any]], None, None]:
    """每次扫描只解析一次根目录，当前请求逐个检查归属，不缓存会话或身份。"""
    base = _SESSION_DIR.resolve()
    try:
        paths = sorted(path for path in base.iterdir() if path.suffix.lower() == ".jsonl")
    except FileNotFoundError:
        return
    batches: Iterable[list[tuple[str, dict[str, Any] | None]]]
    if len(paths) < 32:
        batches = [_scan_session_headers(paths)]
    else:
        # 大目录按连续文件名分批，共享固定线程上限，保留相同更新时间的原有顺序。
        size = (len(paths) + _HEADER_WORKERS - 1) // _HEADER_WORKERS
        batches = _HEADER_READERS.map(_scan_session_headers, (paths[i:i + size] for i in range(0, len(paths), size)))
    for batch in batches:
        for sid, meta in batch:
            if meta is None:
                if unverified is not None:
                    unverified.append(sid)
            elif chat_access.owns(meta):
                yield sid, meta


def _new_session_meta(session_id: str, message: str) -> dict[str, Any]:
    """生成与 Agently 运行时无关的新会话摘要。"""
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    title = message[:30] + "..." if len(message) > 30 else message
    return {"key": session_id, "title": title or session_id[:12], "principal": chat_access.active.get().key,
            "created_at": now, "updated_at": now}


def _save_session_messages(session_id: str, meta: dict, messages: list[dict]) -> None:
    """将会话元数据 + 消息列表写入 JSONL 文件（增量追加模式）"""
    path = _safe_session_path(session_id, create_directory=True)
    if path is None:
        raise ValueError("会话 ID 无效")
    meta.setdefault("key", session_id)
    meta.setdefault("title", session_id[:12])
    meta.setdefault("created_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    meta.setdefault("updated_at", meta["created_at"])

    # 增量追加：加载已有消息，追加新消息
    previous, existing_msgs = _load_session_messages(session_id, strict=True)
    if previous is not None and not chat_access.owns(previous):
        raise PermissionError("会话不存在")
    if existing_msgs:
        # 已有消息 + 新消息
        all_msgs = existing_msgs + messages
    else:
        # 首次保存
        all_msgs = messages

    # 合并assistant和tool消息
    all_msgs = _merge_assistant_tool_messages(all_msgs)
    meta["msg_count"] = len(all_msgs)

    # 先写同目录临时文件，再原子替换，避免读取到半次会话。
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        lines = [json.dumps(row, ensure_ascii=True, allow_nan=False) for row in [meta, *all_msgs]]
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.replace(path)
        logger.debug("会话保存成功: %s, 消息数: %d", session_id, len(all_msgs))
    finally:
        temporary.unlink(missing_ok=True)


def _load_session_messages(session_id: str, *, strict: bool = False) -> tuple[dict | None, list[dict]]:
    """在同一文件句柄核对会话归属再读消息，损坏的记录不能冒充完整历史。"""
    from client.infra import execution_evidence as evidence

    path = _safe_session_path(session_id)
    if path is None:
        return None, []
    try:
        with path.open("rb") as session:
            meta = _session_header(session.readline(), session_id)
            if not chat_access.owns(meta):
                return meta, []
            msgs = []
            for line_number, line in enumerate(session, start=2):
                if not line.strip():
                    continue
                row = json.loads(line.decode("utf-8"), parse_constant=_invalid_session_number)
                if (not isinstance(row, dict) or not isinstance(row.get("role"), str) or not row["role"]
                        or (row.get("image") is not None and not isinstance(row["image"], dict))
                        or any(not isinstance(row[field], list) or not all(isinstance(item, dict) for item in row[field])
                               for field in ("images", "tool_calls", "tool_results") if row.get(field) is not None)):
                    raise ValueError(f"第 {line_number} 行的会话消息格式无效")
                msgs.append(row)
        if type(meta.get("msg_count")) is int and meta["msg_count"] != len(msgs):
            raise ValueError("会话摘要与实际消息数不一致")
        logger.debug("会话加载成功: %s, 消息数: %d", session_id, len(msgs))
        return meta, msgs
    except FileNotFoundError:
        return None, []
    except evidence.EvidenceError:
        raise
    except Exception as e:
        if strict:
            raise
        evidence.record("chat.session.read_failed", data={"session_id": session_id, "error_kind": type(e).__name__})
        logger.error("会话加载失败: %s", e)
        return None, []


def _remove_session_file(session_id: str) -> bool:
    """复查属主，有图片时先暂存原文。正文移除失败不动图片，图片库失败时恢复原文。"""
    path = _safe_session_path(session_id)
    if path is None or path.name != f"{session_id}.jsonl":
        return False
    temporary = None
    try:
        with path.open("rb") as session:
            meta = _session_header(session.readline(), session_id)
            if not chat_access.owns(meta):
                return False
            info = os.fstat(session.fileno())
            if meta.get("has_images"):
                temporary = path.with_name(f".{uuid4().hex}.restore")
                session.seek(0)
                temporary.write_bytes(session.read())
        if not os.path.samestat(info, path.lstat()):
            raise OSError("会话文件已更换，请重新核对")
        path.unlink()
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    if temporary is not None:
        try:
            delete_images(session_id)
        except Exception as exc:
            temporary.rename(path)
            raise OSError("图片未能删除，已恢复会话") from exc
        temporary.unlink()
    return True

# ── 辅助函数 ──

# ── 工具执行超时分级 ──
# 轻工具（行情/文件）秒级；重工具内部含 LLM 调用或全市场批量计算。
# 六轮 P1-4：原表只覆盖 3 个工具，其余一律 30s —— 而下列工具**结构上必然
# 超过 30s**（含 LLM 逐笔评审 / 全市场 CDL 扫描 / 全市场扫描），会被稳定误杀，
# 模型只收到"工具执行超时"，且被误杀的线程继续占用工具池。
TOOL_TIMEOUTS = {
    # 内部含多次 LLM 调用
    "generate_trade_plan": 180,
    "backtest_review": 300,     # 逐笔买入信号各调一次 LLM
    "review_signal": 120,       # 单次 LLM 结构化评审
    "analyze_intraday": 120,    # 分时走势解读：取数 + 单次 LLM（实测 30~60s）
    # 重计算（bt 回测 / 参数网格）
    "backtest_strategy": 120,
    # 全市场扫描
    "scan_market_patterns": 180,   # 全市场 61 个 CDL 形态
    "scan_strategy": 120,          # 全市场策略选股（实测 ~19s，留足余量）
    "get_market_overview": 90,
    "get_market_status": 90,
    # 采集类（未命中缓存时同步采集）
    "get_stock_news": 120,
    # spec 89：RAG 混合检索 —— 内含 1 次 embedding + 1 次重排（各约 0.6~1.5s）
    # 加 BM25 与向量路的 MySQL 读取，实测端到端 ~2s；留足余量到 60s
    "search_research_kb": 60,
}


def _tool_exec_timeout(tool_name: str) -> int:
    """工具执行超时（秒）：未列出的工具用默认 30s"""
    return TOOL_TIMEOUTS.get(tool_name, 30)


# ── 工具结果截断（六轮 P2-4）──
# 单个工具结果上限（字符）。全市场扫描类工具（形态雷达 / 涨跌停 / 板块成员）
# 的返回体可达数万字符，全量塞进 messages 会迅速吃满上下文，20 轮循环下
# 更是无界增长。截断时保留 JSON 头部并显式标注，让模型知道数据被裁剪。
# spec 59：上限从硬编码 8000 改为**可配预算**（默认 14400，env QTRADER_TOOL_RESULT_MAX_CHARS）
from client.app.chat_budget import DEFAULT_TOOL_RESULT_MAX_CHARS  # noqa: E402
from client.app.chat_budget import truncate_tool_result  # noqa: E402

TOOL_RESULT_MAX_CHARS = DEFAULT_TOOL_RESULT_MAX_CHARS


def _truncate_tool_result(text: str, limit: Optional[int] = None) -> str:
    """截断过长的工具结果，并在尾部标注截断信息

    spec 59：`limit` 缺省时**运行时**取 `tool_result_limit()`（env 可覆盖），
    因此部署可调；显式传 `limit` 仍可用于测试与特殊场景。

    截断逻辑与明细表存储共用 `chat_budget.truncate_tool_result`，避免两处口径漂移。
    """
    return truncate_tool_result(text, limit)


# ── SSE 事件封装 ──

def sse_event(event_type: str, data: dict) -> str:
    """格式化 SSE 事件（强制UTF-8编码）"""
    # 使用ensure_ascii=False保留Unicode字符，并确保UTF-8编码
    json_str = json.dumps(data, ensure_ascii=False)
    return f"event: {event_type}\ndata: {json_str}\n\n"


def _safe_error_msg(e: Exception) -> str:
    """安全地生成错误消息"""
    try:
        msg = f"请求失败: {str(e)[:200]}"
        # 使用ensure_ascii=True避免编码问题
        return json.dumps({"msg": msg}, ensure_ascii=True)[7:-2]  # 提取字符串值
    except Exception:
        return "请求失败（未知错误）"


def _skill_injection_mode() -> str:
    """技能注入模式（spec 48）：auto（默认）/ full（旧行为）/ catalog（只目录）

    环境变量 `SKILL_INJECTION` 控制；非法值回落 auto。
    """
    mode = (os.environ.get("SKILL_INJECTION") or "auto").strip().lower()
    return mode if mode in ("auto", "full", "catalog") else "auto"


def _build_system_prompt_with_skills(base_system_prompt: str, message: str = "",
                                     mode: str | None = None) -> str:
    """组装基础提示和技能，保留 48-SPEC 的渐进式加载契约。

    注入策略：
      - `auto`（默认）：**目录常驻**（name + description + 关键工具）+ 按当前用户消息
        命中的技能（`select_skills(message, limit=2)`）**全文**；无命中只给目录。
      - `full`：全部技能全文（等价 spec 48 之前的旧行为，回退开关）。
      - `catalog`：只给目录。

    为什么不用"模型自己 read_file 按需读"（参考项目 nanobot 的做法）：那需要新增工具，
    会牵动 31 个工具的计数契约、前端 ALL_TOOL_NAMES 与多份文档；确定性关键词路由
    更可测、无模型失败态，且目录常驻保证能力边界始终可见。
    """
    mode = mode or _skill_injection_mode()
    try:
        from client.prompts.loader import (list_skills, load_skill,
                                           select_skills, skills_catalog)
        skills = list_skills()
    except Exception:
        logger.exception("Skills 加载失败，使用空技能列表")
        return base_system_prompt

    if not skills:
        return base_system_prompt

    if mode == "full":
        from client.app.agent import _load_skills
        try:
            contents = _load_skills()
        except Exception:
            logger.exception("Skills 全文加载失败")
            contents = []
        if not contents:
            return base_system_prompt
        return base_system_prompt + "\n\n[技能]\n" + "\n\n---\n\n".join(contents)

    catalog = skills_catalog()
    parts: list[str] = []
    if catalog:
        parts.append("[技能目录]\n" + catalog)

    if mode == "auto":
        selected = select_skills(message) if message else []
        for name in selected:
            body = load_skill(name)
            if body:
                parts.append(f"[技能: {name}]\n{body}")

    if not parts:
        return _append_review_context(base_system_prompt)
    block = "\n\n---\n\n".join(parts)
    base = (base_system_prompt or "").rstrip()
    return _append_review_context(f"{base}\n\n{block}" if base else block)


def _append_review_context(prompt: str) -> str:
    """追加最近盘后复盘摘要（spec 55 §2.4）

    目的：AI 生成新交易计划时能看到"上次判断的质量"（是否触及、是否偏离）。
    **短**（限 5 条、单行截断）、**失败即忽略**、**空串不追加**——不能因复盘影响对话主流程，
    也不能让 prompt 体积反弹（spec 48 刚把提示压到 42%~64%）。
    """
    try:
        from client.services.plan_review import review_context_for_ai

        ctx = review_context_for_ai(limit=5)
    except Exception:  # noqa: BLE001 — 复盘注入失败绝不影响对话
        logger.warning("复盘上下文注入失败（忽略）", exc_info=True)
        return prompt
    if not ctx:
        return prompt
    base = (prompt or "").rstrip()
    return f"{base}\n\n{ctx}" if base else ctx


def _extract_order_proposal(tool_result_text: str, tool_name: str = "") -> dict | None:
    """提取交易告警卡数据，不执行任何交易。

    当前 `place_order` / `cancel_order` 返回 `status="alert_only"`，前端只展示
    告警和人工处理提示。为兼容既有会话，仍可识别历史 pending 提案，但卡片同样
    不渲染确认按钮。
    """
    try:
        r = json.loads(tool_result_text)
    except (json.JSONDecodeError, TypeError):
        return None
    d = r.get("data") if isinstance(r, dict) else None
    if not isinstance(d, dict):
        return None

    status = str(d.get("status") or "")
    if status == "alert_only":
        alert_type = str(d.get("alert_type") or "")
        if not alert_type:
            alert_type = "cancel" if tool_name == "cancel_order" else "order"
        if alert_type == "cancel":
            return {
                "alert_type": "cancel",
                "order_id": str(d.get("order_id") or ""),
                "status": "alert_only",
            }
        if alert_type != "order":
            return None
        try:
            return {
                "alert_type": "order",
                "stock_code": str(d.get("stock_code") or ""),
                "stock_name": str(d.get("stock_name") or ""),
                "side": str(d.get("side") or ""),
                "qty": int(d.get("qty") or 0),
                "price": float(d.get("price") or 0),
                "status": "alert_only",
            }
        except (TypeError, ValueError):
            return None

    if status != "pending" or not d.get("proposal_id"):
        return None
    try:
        return {
            "alert_type": "order",
            "proposal_id": int(d["proposal_id"]),
            "stock_code": str(d.get("stock_code") or ""),
            "stock_name": str(d.get("stock_name") or ""),
            "side": str(d.get("side") or ""),
            "qty": int(d.get("qty") or 0),
            "price": float(d.get("price") or 0),
            "status": "pending",
        }
    except (TypeError, ValueError):
        return None


# ── 对话执行：supervisor 多 Agent 编排（唯一轨道）──


def _iter_text_chunks(text: str, size: int = 60) -> Generator[str, None, None]:
    """把整段文本切成小块

    汇总改为流式（`summary_delta`）后，此函数仅作**兜底**：模型未逐块流出
    （如框架不产 `model.delta`）时，把整段结果切片下发，保留流式观感。
    """
    for i in range(0, len(text), size):
        yield text[i:i + size]


# ── spec 43 §3.7：对话上下文中的记忆向量注入 ──


def _memory_inject_config() -> dict:
    """读 `memory.inject` 配置；读不到按「启用 + 默认参数」处理"""
    defaults = {"enabled": True, "top_k": 3, "min_similarity": 0.45}
    try:
        from client.services.app_config import section

        cfg = (section("memory") or {}).get("inject") or {}
        if not isinstance(cfg, dict):
            return defaults
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "top_k": int(cfg.get("top_k", 3)),
            "min_similarity": float(cfg.get("min_similarity", 0.45)),
        }
    except Exception as e:  # noqa: BLE001 — 配置异常按默认处理，不阻断对话
        logger.debug("[memory] 读取 inject 配置失败: %s", e)
        return defaults


def _build_memory_context_if_enabled(message: str) -> str:
    """按配置检索记忆并构造注入文本；关闭 / 无命中 / 失败 → 空串

    保留既有的读失败行为，归档故障按统一派发门禁处理。
    """
    from client.infra import execution_evidence as evidence

    cfg = _memory_inject_config()
    if not cfg["enabled"]:
        evidence.record("memory.auto.not_triggered", data={"reason": "disabled"})
        return ""
    with evidence.span("memory_retrieval", "automatic_injection", inputs={
        "query": message, "top_k": cfg["top_k"], "min_similarity": cfg["min_similarity"],
    }, label="memory_query") as memory:
        try:
            from client.services.agent_memory import build_memory_context

            context = build_memory_context(message, top_k=cfg["top_k"], min_similarity=cfg["min_similarity"])
        except evidence.EvidenceError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[memory] 记忆注入失败，跳过: %s", e)
            if memory is not None:
                memory.finish(status="failed", error_code=type(e).__name__)
            return ""
        if memory is not None:
            memory.finish(context, label="actual_memory_context", data={"injected": bool(context)})
        return context


def _allowed_clarification(entry: dict[str, Any]) -> bool:
    """在提交续问和装配历史前，按当前权限核对计划任务及其关联子项。"""
    identity = chat_access.active.get()
    if identity.account and identity.plans:
        return True
    for task in (entry.get("task") or {}, *(entry.get("children") or []), *((entry.get("graph") or {}).get("nodes") or [])):
        if task.get("kind") == "plan" and not (identity.account and identity.plans):
            return False
        if task.get("kind") == "plan_read" and not identity.account:
            return False
    return True


def _generate_supervisor(
    session_id_str: str,
    session_memo: dict,
    user_role: str,
    message: str,
    is_new: bool = False,
    trace_id: str = "",
    can_confirm_plan: bool = True,
    clarification_id: str | None = None,
    control: _ActiveTurn | None = None,
    attachments: list[ChatAttachment] | None = None,
    image_receipts: list[dict[str, Any]] | None = None,
) -> Generator[str, None, None]:
    """对话执行：主 agent 调度角色子 agent 并汇总（**唯一轨道**）

    子 agent 的模型调用耗时可达数十秒，因此把调度进度透出为 `tool` /
    `tool_result` 事件——否则用户在整个过程中只看到空转。

    执行在后台线程以自己的事件循环运行（`asyncio.run`），进度经 `queue`
    投回同步的 SSE 生成器。
    """
    import queue as _queue

    from client.app.chat_evidence import private_history_scope, select_session_history
    from client.infra import execution_evidence as evidence

    # 多轮历史（只给 user/assistant 文本，工具消息由框架自管）
    history: List[dict] = []
    pending_tasks: list[dict] = []
    withheld_tasks: list[dict] = []
    previous_meta: dict | None = None
    if session_id_str and not is_new:
        try:
            previous_meta, past = _load_session_messages(session_id_str, strict=True)
            if previous_meta is not None and not chat_access.owns(previous_meta):
                raise PermissionError("会话不存在")
            if image_receipts:
                past = [row for row in past if row.get("trace_id") != trace_id]
            private, withheld = private_history_scope(past)
            history = select_session_history(session_id_str, past, private_rows=private)
            identity = chat_access.active.get()
            for entry in (previous_meta or {}).get("pending_tasks") or []:
                if not _allowed_clarification(entry) or entry.get("origin_trace_id") in withheld:
                    withheld_tasks.append(entry)
                else:
                    pending_tasks.append(entry)
            run = evidence.current_run()
            if run is not None:
                run.chat_references = [
                    ref for ref in (previous_meta or {}).get("references", [])[-6:]
                    if ref.get("trace_id") not in withheld and (identity.account or not ref.get("private"))
                ]
        except evidence.EvidenceError:
            raise
        except Exception:
            logger.exception("加载会话历史失败 (supervisor): session_id=%s", session_id_str)
            yield sse_event("error", {"message": "会话历史读取失败，请重试。"})
            yield sse_event("done", {"reason": "error"})
            return

    web_query = chat_subtasks.explicit_web_query(message) if not clarification_id else ""
    events: "_queue.Queue[dict]" = _queue.Queue()
    outcome: dict = {}

    async def prepare_context(question: str) -> str:
        """只在实际消费记忆的子项中，用补全后的独立问题检索。"""
        if clarification_id or web_query or not chat_access.active.get().operator:
            evidence.record("memory.auto.not_triggered", data={"reason": "scope_restricted"})
            return ""
        return await asyncio.to_thread(_build_memory_context_if_enabled, question)

    async def _run() -> dict:
        try:
            if control is not None:
                task = asyncio.current_task()
                assert task is not None
                control.bind(task)
            if attachments or any(message_images(row) for row in history[-6:]):
                context = await asyncio.to_thread(model_images, session_id_str, history, attachments or [])
                current_images.set(context)
            parts = [f"[以{user_role}角色回答]"] if user_role else []
            if not session_id_str and (memory := await prepare_context(message)):
                parts.append(memory)
            evidence.record("context.chat", {"role": user_role, "parts": parts}, label="chat_context")
            return await supervisor.run_supervisor(
                message, on_event=events.put, history=history,
                context="\n\n".join(parts),
                prepare_context=prepare_context if session_id_str else None,
                session_id=session_id_str, pending_tasks=pending_tasks, can_confirm_plan=can_confirm_plan,
                clarification_id=clarification_id, before_plan_publish=control.before_publish if control else None,
            )
        finally:
            if control is not None:
                control.finish()

    def _worker() -> None:
        from client.infra.agent_observability import begin_trace, current_trace, finish_trace

        # trace 必须在真正执行 supervisor 的线程里开启：事件 hook 通过
        # ContextVar 读取 session_id / trace_id，不能跨线程继承。
        begin_trace(session_id=session_id_str, trace_id=trace_id or None, is_new=is_new)
        try:
            captured_run = evidence.current_run()
            if captured_run is not None:
                captured_run.link_otel_context()
            outcome["result"] = asyncio.run(_run())
            if outcome["result"].get("error"):
                outcome["error"] = outcome["result"]["error"]
        except asyncio.CancelledError:
            outcome["cancelled"] = True
        except evidence.EvidenceError:
            outcome["error"] = "执行证据保存失败，已停止后续调用。"
        except Exception as e:
            from client.services.resilience import CircuitBreakerOpenError
            if isinstance(e, CircuitBreakerOpenError):
                outcome["circuit_break"] = True
                outcome["error"] = "AI 暂时不可用，请稍后重试"
                logger.warning("LLM 熔断器 OPEN，本次对话快速失败")
            else:
                logger.exception("supervisor 执行失败")
                outcome["error"] = _safe_error_msg(e)
        finally:
            try:
                task_result = outcome.get("result") or {}
                outcome["observed_tool_calls"] = (current_trace() or {}).get("tool_calls")
                statuses = {item["status"] for item in task_result.get("outcomes", [])}
                if control is not None and control.cancelled or outcome.get("cancelled"):
                    outcome["cancelled"] = True
                    terminal = "cancelled"
                elif "error" in outcome or statuses == {"failed"}:
                    terminal = "error"
                elif statuses & {"failed", "partial"}:
                    terminal = "partial"
                elif "waiting_clarification" in statuses:
                    terminal = "waiting_clarification"
                else:
                    terminal = "stop"
                finish_trace(final_text=_TURN_STOPPED if terminal == "cancelled" else str(task_result.get("final_text") or ""),
                             outcome=terminal)
            finally:
                events.put({"type": "_end", "data": {}})

    progress = ChatProgress()
    initial = progress.stage("scope", "running", "正在确认要查的对象、时间和问题范围。")
    yield sse_event("turn_progress", {"stage": "scope", "summary": initial["summary"], "progress": initial})
    worker_context = copy_context()
    threading.Thread(target=worker_context.run, args=(_worker,), daemon=True, name="supervisor-run").start()

    final_text = ""
    streamed = False
    tool_calls_count = 0
    persisted_tool_calls: List[dict] = []
    persisted_tool_results: List[dict] = []

    while True:
        evt = events.get()
        etype = evt.get("type")
        data = evt.get("data") or {}

        if etype == "_end":
            break
        if control is not None and control.cancelled:
            continue
        if etype in ("role_start", "role_done", "route", "direct_answer"):
            # 角色与调度是内部实现细节，不呈现给用户
            continue
        if etype == "analysis_step":
            stage = data["stage"]
            entry = progress.stage(stage, data["state"], data["summary"], data.get("task_id"))
            yield sse_event("turn_progress", {"stage": stage, "summary": entry["summary"], "progress": entry})
            continue
        if etype in {"plan_start", "plan_preview", "plan_error"}:
            # 计划确认卡仍由原工作流交付，执行过程只记录预览状态。
            name = "generate_trade_plan"
            label = TOOL_LABELS[name]
            payload = {"name": name, "task_id": data.get("task_id")}
            if etype == "plan_start":
                tool_calls_count += 1
                entry = progress.tool(name, label, "start", {**data, "kwargs": {"code": data.get("code")}})
                yield sse_event("tool", {**payload, "round": 0, "label": label,
                                         "call_id": entry["id"], "progress": entry})
            else:
                preview = etype == "plan_preview"
                entry = progress.tool(name, label, "result", {**data, "ok": preview, "waiting_confirmation": preview})
                payload.update(ok=preview, summary=entry["summary"], call_id=entry["id"], progress=entry)
                if preview:
                    payload["plan_confirmation"] = data
                else:
                    payload["summary"] = data.get("message", "生成交易计划失败")
                yield sse_event("tool_result", payload)
            continue
        if etype in {"tool_start", "tool_retry", "tool_result"}:
            from client.tools import manager as tool_manager

            name = data.get("tool", "")
            label = TOOL_LABELS.get(name, name)
            visible = name in chat_subtasks.HOST_READ_TOOLS or tool_manager.has(name)
            entry = progress.tool(name, label, etype.removeprefix("tool_"), data) if visible else None
            payload = {"name": name, "task_id": data.get("task_id")}
            if entry is not None:
                payload.update(call_id=entry["id"], progress=entry)
            if etype == "tool_start":
                if entry is not None:
                    tool_calls_count += 1
                    yield sse_event("tool", {**payload, "round": 0, "label": label, "args": data.get("kwargs") or {}})
                continue
            if etype == "tool_retry":
                if entry is not None:
                    yield sse_event("tool_progress", {**payload, "attempt": entry["tool"]["attempts"],
                                                       "step": "正在重试", "summary": entry["summary"],
                                                       "reason_code": data.get("reason_code")})
                continue
            ok = bool(data.get("ok", True))
            summary = data.get("summary") or ""
            payload.update(ok=ok, summary=summary)
            for field in ("duration_ms", "reason_code", "reused"):
                if data.get(field) is not None:
                    payload[field] = data[field]
            if entry is not None and entry["tool"].get("attempts"):
                payload["attempts"] = entry["tool"]["attempts"]
            # 交易告警只显示人工处理提示。
            if ok and name in ("place_order", "cancel_order"):
                try:
                    proposal = _extract_order_proposal(data.get("result_text") or "", name)
                    if proposal is not None:
                        payload["order_proposal"] = proposal
                except Exception:
                    logger.exception("交易告警卡提取失败 (Supervisor)")
            archive_id = payload.get("call_id") or f"arc_{len(persisted_tool_calls)}_{name}"
            persisted_tool_calls.append({
                "id": archive_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(data.get("kwargs") or {}, ensure_ascii=False)},
            })
            persisted_tool_results.append({
                "tool_call_id": archive_id, "content": summary, "success": ok,
                **{key: payload[key] for key in ("task_id", "duration_ms", "reused", "reason_code", "attempts")
                   if payload.get(key) is not None},
            })
            yield sse_event("tool_result", payload)
        elif etype == "summary_delta":
            # 汇总正文逐块流出（真流式）
            piece = data.get("text", "") or ""
            if piece:
                streamed = True
                yield sse_event("chunk", {"content": piece})
        elif etype == "clarify":
            # 意图模糊：把候选方向交给前端渲染成澄清卡，本轮不再产出正文
            yield sse_event("clarify", {
                "question": data.get("question", ""),
                "options": data.get("options") or [],
                "allow_free_input": bool(data.get("allow_free_input", True)),
            })
        elif etype == "final":
            final_text = data.get("text", "") or ""

    error = outcome.get("error")
    result = outcome.get("result") or {}

    def terminal(payload: dict[str, Any]) -> dict[str, Any]:
        """让 SSE、历史与同标识重放共享已结束的过程。"""
        return {**payload, "process": progress.finish(payload["reason"])}

    def persist_reply(content: str, *, stats: dict | None = None, done: dict | None = None,
                      execution_error: bool = False) -> None:
        """原子保存本轮对话及追踪标识；执行错误不进入后续模型上下文。"""
        updated_memo = {**(previous_meta or {}), **session_memo}
        if not execution_error and result.get("references"):
            updated_memo["references"] = [*(updated_memo.get("references") or []), *result["references"]][-6:]
        if not execution_error:
            updated_memo["pending_tasks"] = [*withheld_tasks, *(result.get("pending") or [])]
        updated_memo["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        assistant: dict[str, Any] = {
            "role": "assistant", "content": content, "trace_id": trace_id,
            "stats": stats, "execution_error": execution_error, "completion": done or {"reason": "stop"},
        }
        if isinstance(routing_text := result.get("routing_text"), str) and routing_text != content:
            assistant["routing_text"] = routing_text
            if result.get("analysis_summary"):
                assistant["analysis_summary"] = result["analysis_summary"]
        if not execution_error and (resumed := result.get("resumed_clarifications")):
            assistant["resumed_clarifications"] = resumed
        if persisted_tool_calls:
            assistant.update(tool_calls=persisted_tool_calls, tool_results=persisted_tool_results)
        user_message = {"role": "user", "content": message, "execution_error": execution_error}
        if image_receipts:
            user_message.update(images=image_receipts, trace_id=trace_id)
        if web_query:
            user_message["routing_text"] = "用户曾独立查询公开网页。"
        reply_payload = evidence.record("chat.reply.write_started", {
            "user_message": user_message, "assistant_message": assistant,
        }, label="session_messages_pending_save", data={"session_id": session_id_str})
        run = evidence.current_run()
        if run is not None and not execution_error:
            declared = run.rag.citations(content)
            if declared is not None:
                evidence.record("rag.answer.citations", declared, label="declared_research_citations",
                                data={"answer_payload_id": reply_payload})
        _save_session_messages(session_id_str, updated_memo, [assistant] if image_receipts else [user_message, assistant])
        evidence.record("chat.reply.saved", data={"session_id": session_id_str, "messages": 2})
        session_memo.update(updated_memo)

    if outcome.get("cancelled"):
        payload = terminal({"reason": "cancelled", "message": _TURN_STOPPED})
        try:
            persist_reply(_TURN_STOPPED, execution_error=True, done=payload)
        except Exception:
            logger.exception("取消回合持久化失败: session_id=%s trace_id=%s", session_id_str, trace_id)
            yield sse_event("error", {"message": "本轮已停止，但会话保存失败。"})
        yield sse_event("done", payload)
        return

    if error or outcome.get("circuit_break"):
        reason = "circuit_break" if outcome.get("circuit_break") else "error"
        message_text = ("AI 暂时不可用，LLM 连续失败后已触发熔断，请稍后重试" if reason == "circuit_break" else error)
        payload = terminal({"reason": reason})
        try:
            persist_reply("错误: " + (error or "AI 暂时不可用，请稍后重试"), execution_error=True, done=payload)
        except Exception:
            logger.exception("保存失败回合异常: session_id=%s trace_id=%s", session_id_str, trace_id)
        yield sse_event(reason, {"message": message_text})
        yield sse_event("done", payload)
        return
    if not final_text:
        final_text = result.get("final_text", "") or ""

    if not error and result.get("clarify"):
        # 澄清轮没有正文：clarify 事件已在流中下发，这里只补结束帧，
        # 不能落到下面「没有产生可返回的内容」的兜底文案
        stats = {"llm_calls": 1, "tool_calls": tool_calls_count}
        payload = terminal({"reason": "clarify", "stats": stats})
        try:
            persist_reply("", stats=stats, done=payload)
        except Exception:
            logger.exception("保存澄清回合失败: session_id=%s trace_id=%s", session_id_str, trace_id)
            yield sse_event("error", {"message": "会话保存失败，未更新澄清状态。"})
            yield sse_event("done", terminal({"reason": "error"}))
            return
        yield sse_event("done", payload)
        return

    if streamed:
        # 正文已逐块流出，不再重复整段
        pass
    elif final_text:
        for piece in _iter_text_chunks(final_text):
            yield sse_event("chunk", {"content": piece})
    else:
        final_text = "已完成调度，但没有产生可返回的内容。"
        yield sse_event("chunk", {"content": final_text})
    outcomes = result.get("outcomes") or []
    done_payload: dict[str, Any] = {
        "reason": "stop",
        "stats": {"tool_calls": tool_calls_count, "llm_calls": result.get("model_steps")},
        "outcomes": [
            {key: item[key] for key in ("task_id", "kind", "question", "status", "depends_on", "reason_code",
                                        "professional_review") if key in item}
            for item in outcomes
        ],
        "clarifications": chat_subtasks.clarification_cards(result.get("pending") or []),
    }
    observed_tool_calls = outcome.get("observed_tool_calls")
    if presentation := result.get("presentation"):
        done_payload["presentation"] = presentation
    if chart := result.get("chart"):
        done_payload["chart"] = chart
    if resumed := result.get("resumed_clarifications"):
        done_payload["resumed_clarifications"] = resumed
    if isinstance(observed_tool_calls, int) and observed_tool_calls > tool_calls_count:
        done_payload["stats"]["observed_tool_calls"] = observed_tool_calls

    done_payload = terminal(done_payload)
    try:
        persist_reply(final_text, stats=done_payload["stats"], done=done_payload)
    except Exception:
        logger.exception("会话持久化失败 (supervisor): session_id=%s", session_id_str)
        yield sse_event("error", {"message": "会话保存失败，未更新澄清状态。"})
        yield sse_event("done", terminal({"reason": "error"}))
        return
    yield sse_event("done", done_payload)


# ── 主端点：SSE 流式对话 ──

def _init_chat_session(
    session_id_input: str,
    message: str,
    *, new_id: str | None = None,
) -> tuple[str, dict[str, Any], str, bool]:
    """从持久化摘要选择会话，或为首次消息生成新会话。"""
    meta = _read_session_meta(session_id_input)
    if meta is not None:
        if not chat_access.owns(meta):
            raise PermissionError("会话不存在")
        return session_id_input, meta, meta.get("title") or session_id_input[:12], False
    session_id = new_id or uuid4().hex
    meta = _new_session_meta(session_id, message)
    return session_id, meta, meta["title"], True


# ── spec 43 §3.5：对话结束后的记忆归档钩子 ──

#: 防重入：同一时刻只允许一个归档在跑（归档含 LLM 调用，不能并发堆叠）
_ARCHIVE_LOCK = threading.Lock()


def _auto_archive_enabled() -> bool:
    """`memory.auto_archive` 开关（默认关闭：每次归档 = 1 次 LLM 调用）"""
    try:
        from client.services.app_config import section

        return bool((section("memory") or {}).get("auto_archive", False))
    except Exception as e:  # noqa: BLE001 — 配置读不到按关闭处理
        logger.debug("[memory] 读取 auto_archive 配置失败: %s", e)
        return False


def _auto_archive_async(origin_trace_id: str | None = None, session_id: str | None = None) -> None:
    """在独立的执行根中归档和向量化，来源关联由聊天入口提供。"""

    def _run() -> None:
        acquired = _ARCHIVE_LOCK.acquire(blocking=False)
        try:
            from client.infra import execution_evidence as evidence
            from client.services.agent_memory import (
                archive_sessions,
                embed_pending_knowledge,
                purge_expired_knowledge,
            )

            with evidence.execution("memory.archive.automatic", origin_trace_id=origin_trace_id, session_id=session_id) as run:
                if not acquired:
                    evidence.record("memory.archive.skipped", data={"reason": "archive_busy"})
                    run.finish(outcome="no_data")
                    logger.debug("[memory] 已有归档在执行，跳过本次")
                    return
                n = archive_sessions(limit=1, mode="auto")
                embedded = embed_pending_knowledge() if n else 0
                purged = purge_expired_knowledge()
                evidence.record("memory.archive.completed", data={
                    "archived": n, "embedded": embedded, "purged": purged})
                logger.info("[memory] 对话后归档完成（新增 %d 条，清理过期 %d 条）", n, purged)
        except Exception as e:  # noqa: BLE001 — 归档失败不得影响已完成的对话
            logger.warning("[memory] 对话后归档失败: %s", e)
        finally:
            if acquired:
                _ARCHIVE_LOCK.release()

    threading.Thread(target=_run, name="memory-archive", daemon=True).start()


# ── 对话端点 ──


def _chat_inputs() -> tuple[dict[str, Any], list[tuple[ChatAttachment, tuple[str, int] | None]]]:
    """按同一条消息中的选择顺序校验新图和本会话的历史引用。"""
    multipart = request.mimetype == "multipart/form-data"
    files = []
    if multipart:
        request.max_content_length = MAX_IMAGES * MAX_BYTES + 256 * 1024
        files = list(request.files.items(multi=True))
        if not 1 <= len(files) <= MAX_IMAGES or any(key != "attachment" for key, _ in files):
            raise BadRequest("每条消息可附 1 至 5 张图片。")
        data = request.form.to_dict()
        if "image_refs" in data:
            try:
                data["image_refs"] = json.loads(data["image_refs"])
            except ValueError as exc:
                raise BadRequest("图片顺序或引用无效。") from exc
    else:
        data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or any(key in data for key in ("attachment", "attachments", "images", "page")):
        raise BadRequest("新图片请通过上传提交。")
    if "image_ref" in data:
        if "image_refs" in data or files:
            raise BadRequest("图片引用格式不一致。")
        slots = [{"source_trace_id": data["image_ref"], "image_index": 1}]
    elif "image_refs" in data:
        slots = data["image_refs"]
    else:
        slots = [None] * len(files)
        if not slots:
            return data, []
    if (not isinstance(slots, list) or not 1 <= len(slots) <= MAX_IMAGES
            or slots.count(None) != len(files)):
        raise BadRequest("每条消息最多 5 张，图片顺序必须对应上传内容。")
    if data.get("surface") == "feishu" or data.get("clarification_id"):
        raise BadRequest("请从普通聊天发送图片。")
    sid = str(data.get("session_id") or "").strip()
    ordered = []
    private_sources: set[str] | None = None
    uploads = iter(files)
    for ref in slots:
        if ref is None:
            _, upload = next(uploads)
            ordered.append((prepare_attachment(upload.stream.read(MAX_BYTES + 1), upload.filename or ""), None))
            continue
        if not isinstance(ref, dict):
            raise BadRequest("历史图片引用无效。")
        trace, index = ref.get("source_trace_id"), ref.get("image_index", 1)
        if not sid or not isinstance(trace, str) or not re.fullmatch("[a-f0-9]{32}", trace) or type(index) is not int or not 1 <= index <= MAX_IMAGES:
            raise BadRequest("请选择当前会话中的历史原图。")
        meta = _read_session_meta(sid)
        if not meta or not chat_access.owns(meta) or not meta.get("has_images"):
            raise NotFound("当前会话中找不到这张图。")
        if not chat_access.active.get().operator:
            if private_sources is None:
                from client.app.chat_evidence import private_history_scope

                try:
                    owner, stored = _load_session_messages(sid, strict=True)
                    if not owner or not chat_access.owns(owner):
                        raise NotFound("当前会话中找不到这张图。")
                    _, private_sources = private_history_scope(stored)
                except (OSError, ValueError, TypeError) as exc:
                    raise BadRequest("无法核对图片来源，请检查会话历史。") from exc
            if trace in private_sources:
                raise Forbidden("当前没有权限在对话中引用这张图片。")
        img = load_image(sid, trace, index)
        if img is None:
            raise NotFound("当前会话中找不到这张图。")
        ordered.append((img, (trace, index)))
    image_request_space([img for img, _ in ordered])
    if files:
        descriptors = [img.descriptor() for img, _ in ordered]
        if len(descriptors) == 1:
            data["attachment"] = descriptors[0]
        else:
            data["attachments"] = descriptors
    return data, ordered


@chat_bp.route("/chat-stream", methods=["POST"])
def chat_stream() -> Response | tuple[Response, int]:
    """SSE 流式对话端点"""
    from flask import Response as FlaskResponse
    from client.app.chat_evidence import observe_turn
    from client.infra import execution_evidence as evidence
    from client.infra.metrics import record_agent_request, track_agent_duration

    try:
        data, selected_images = _chat_inputs()
    except HTTPException as exc:
        return jsonify({"error": exc.description}), exc.code or 400
    message = (data.get("message") or "").strip()
    session_id_input = (data.get("session_id") or "").strip()
    user_role = (data.get("role") or "").strip()
    can_confirm_plan = data.get("surface") != "feishu"
    clarification_id = data.get("clarification_id")
    origin_trace_id = None
    trace_id = uuid4().hex
    new_session_id = None
    existing = None

    if not message and not selected_images:
        return jsonify({"error": "message 不能为空"}), 400
    key = request.headers.get("Idempotency-Key")
    if key is not None:
        if not re.fullmatch("[a-f0-9]{32}", key):
            return jsonify({"error": "请求标识无效"}), 400
        existing = _read_session_meta(session_id_input)
        if existing is not None and not chat_access.owns(existing):
            return jsonify({"error": "会话不存在"}), 404
        new_session_id = uuid4().hex if existing is None else None
        try:
            prior = chat_access.claim_turn(key, data, new_session_id or session_id_input, trace_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        if prior:
            meta, history = _load_session_messages(prior["session_id"], strict=True)
            if meta and chat_access.owns(meta):
                reply = next((row for row in history if row.get("role") == "assistant"
                              and row.get("trace_id") == prior["trace_id"]), None)
                if reply:
                    completed = dict(reply.get("completion") or {
                        "reason": "error" if reply.get("execution_error") else "stop", "stats": reply.get("stats")})
                    if "clarifications" in completed:
                        completed["clarifications"] = chat_subtasks.clarification_cards(meta.get("pending_tasks") or [])
                    receipts = next((message_images(row) for row in history if row.get("role") == "user"
                                     and row.get("trace_id") == prior["trace_id"]), [])
                    frames = [sse_event("meta", {"session_id": prior["session_id"], "trace_id": prior["trace_id"],
                                                  "title": meta.get("title"), "replayed": True,
                                                  **image_fields(receipts)})]
                    if completed["reason"] in {"error", "circuit_break"}:
                        frames.append(sse_event(completed["reason"], {"message": reply["content"]}))
                    elif reply["content"]:
                        frames.append(sse_event("chunk", {"content": reply["content"]}))
                    frames.append(sse_event("done", {**completed, "replayed": True}))
                    return FlaskResponse(frames, mimetype="text/event-stream", headers={"Cache-Control": "no-store"})
            ended = prior["status"] in {"interrupted", "cancelled", "failed", "succeeded"} or (
                prior["status"] is None and prior["age_seconds"] >= 600)
            detail = "原回合已经结束或中断，请在原轨迹核对执行结果。" if ended else "原回合已受理，请按原会话查询进度和结果。"
            return jsonify({"error": detail, "session_id": prior["session_id"],
                            "trace_id": prior["trace_id"]}), 409
    def reject_before_dispatch(message: str, status: int) -> tuple[Response, int]:
        """参数或会话校验失败时没有发生业务派发。"""
        chat_access.release_undispatched(key, trace_id)
        return jsonify({"error": message}), status

    if clarification_id is not None and (
        not session_id_input or not isinstance(clarification_id, str)
        or re.fullmatch(r"[0-9a-f]{32}", clarification_id) is None
    ):
        return reject_before_dispatch("澄清请求标识无效", 400)
    if clarification_id:
        selected = _read_session_meta(session_id_input)
        if selected is None or not chat_access.owns(selected):
            return reject_before_dispatch("这项澄清已结束或不属于当前会话。", 409)
        pending = next((entry for entry in (selected.get("pending_tasks") or []) if entry["id"] == clarification_id), None)
        if pending is None or not _allowed_clarification(pending):
            return reject_before_dispatch("这项澄清已结束或不属于当前会话。", 409)
        saved_trace_id = pending.get("origin_trace_id", "")
        if isinstance(saved_trace_id, str) and re.fullmatch(r"[0-9a-f]{32}", saved_trace_id):
            origin_trace_id = saved_trace_id

    control = _ActiveTurn(trace_id)
    receipts: list[dict[str, Any]] = []
    try:
        with _SESSION_TURNS_LOCK:
            session_id_str, session_memo, session_title, is_new = _init_chat_session(
                session_id_input, message or (selected_images[0][0].filename if selected_images else ""),
                **({"new_id": new_session_id} if new_session_id else {}))
            if is_new and session_id_input and (any(ref for _, ref in selected_images) or clarification_id or existing is not None):
                return reject_before_dispatch("会话不存在", 404)
            busy = session_id_str in _ACTIVE_SESSION_TURNS
            if not busy:
                if is_new:
                    _save_session_messages(session_id_str, session_memo, [])
                _ACTIVE_SESSION_TURNS[session_id_str] = control
    except PermissionError:
        return reject_before_dispatch("会话不存在", 404)
    except Exception:
        logger.exception("初始化会话失败")
        return reject_before_dispatch("会话无法保存，请重试。", 500)

    def release_turn() -> None:
        """只释放本轮的会话占用，避免收尾误删已启动的下一轮。"""
        with _SESSION_TURNS_LOCK:
            if _ACTIVE_SESSION_TURNS.get(session_id_str) is control:
                del _ACTIVE_SESSION_TURNS[session_id_str]

    if selected_images and not busy:
        new = []
        for index, (img, ref) in enumerate(selected_images, 1):
            source, position = ref or (trace_id, index)
            receipts.append({**img.descriptor(), "session_id": session_id_str, "source_trace_id": source, "image_index": position})
            if ref is None:
                new.append((index, img))
        try:
            save_images(session_id_str, trace_id, new)
            session_memo["has_images"] = True
            try:
                _save_session_messages(session_id_str, session_memo, [
                    {"role": "user", "content": message, "trace_id": trace_id, "images": receipts},
                ])
            except Exception:
                if new:
                    delete_images(session_id_str, trace_id)
                raise
        except Exception:
            release_turn()
            logger.exception("图片原件或消息保存失败")
            return reject_before_dispatch("图片未能保存，请重新发送。", 500)

    archive_origin_recorded = False

    def frames() -> Generator[str, None, None]:
        nonlocal archive_origin_recorded
        archive_origin_recorded = True
        record_agent_request(session_type="new" if is_new else "continue")
        with track_agent_duration():
            meta_frame = sse_event("meta", {"session_id": session_id_str, "title": session_title,
                                    "is_new": is_new, "trace_id": trace_id, **image_fields(receipts)})
            if receipts and not message:
                answer = f"已收到图片《{receipts[0]['filename']}》。" if len(receipts) == 1 else f"已收到 {len(receipts)} 张图片。"
                stats = {"tool_calls": 0, "llm_calls": 0}
                done = {"reason": "stop", "stats": stats}
                assistant = {"role": "assistant", "content": answer, "trace_id": trace_id, "completion": done, "stats": stats}
                session_memo["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                evidence.record("chat.reply.write_started", {
                    "user_message": {"role": "user", "content": "", "images": receipts, "trace_id": trace_id},
                    "assistant_message": assistant,
                }, label="session_messages_pending_save", data={"session_id": session_id_str})
                _save_session_messages(session_id_str, session_memo, [assistant])
                evidence.record("chat.reply.saved", data={"session_id": session_id_str, "messages": 2})
                yield meta_frame
                yield sse_event("chunk", {"content": answer})
                yield sse_event("done", done)
                return
            turn = _generate_supervisor(
                session_id_str, session_memo, user_role, message, is_new, trace_id=trace_id,
                can_confirm_plan=can_confirm_plan, clarification_id=clarification_id, control=control,
                **({"attachments": [img for img, _ in selected_images], "image_receipts": receipts} if receipts else {}),
            )
            try:
                yield meta_frame
                for frame in turn:
                    yield frame
            finally:
                # 释放会话写入权前完成已启动的生产者收尾。
                for _ in turn:
                    pass

    def generate() -> Generator[str, None, None]:
        nonlocal archive_origin_recorded
        if busy:
            chat_access.release_undispatched(key, trace_id)
            yield sse_event("error", {"message": "当前会话正在回复，请稍后再试。"})
            yield sse_event("done", {"reason": "error"})
            return
        try:
            for frame in observe_turn(
                frames(), entrypoint="chat.web" if can_confirm_plan else "chat.feishu",
                trace_id=trace_id, session_id=session_id_str, origin_trace_id=origin_trace_id,
                inputs={
                    "original_message": data.get("message"), "message": message, "role": user_role,
                    "clarification_id": clarification_id, "continuation": not is_new,
                    **({"images": receipts} if receipts else {}),
                },
                cancel_work=control.cancel,
            ):
                if frame.startswith("event: done\n"):
                    # 业务答复已经保存。客户端收到结束事件后可以立即发送续问。
                    release_turn()
                yield frame
        except evidence.EvidenceError:
            archive_origin_recorded = False
            yield sse_event("error", {"message": "执行证据保存失败，已停止后续调用。", "code": evidence.PERSIST_FAILURE,
                                      "trace_id": trace_id, "session_id": session_id_str})
            yield sse_event("done", {"reason": "error"})
        except Exception as e:
            logger.exception("chat_stream 生成器异常")
            yield sse_event("error", {"message": _safe_error_msg(e)})
            yield sse_event("done", {"reason": "error"})
        finally:
            release_turn()
            # spec 43 §3.5：对话结束后异步归档（默认关闭，失败不影响对话）
            if message and archive_origin_recorded and chat_access.active.get().operator and _auto_archive_enabled():
                _auto_archive_async(trace_id, session_id_str)

    response = FlaskResponse(
        stream_with_context(chat_access.bind_stream(generate())),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "Content-Type": "text/event-stream; charset=utf-8",
            "Content-Encoding": "identity",  # 禁用压缩
        },
    )
    response.call_on_close(release_turn)
    return response


@chat_bp.post("/turns/cancel")
def cancel_turn() -> tuple[Response, int]:
    """只取消会话和轨迹均匹配的活跃回合。"""
    data = request.get_json(silent=True)
    session_id = data.get("session_id") if isinstance(data, dict) else None
    trace_id = data.get("trace_id") if isinstance(data, dict) else None
    if (not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id)
            or not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-f]{32}", trace_id)):
        return jsonify({"error": "回合标识无效。"}), 400
    with _SESSION_TURNS_LOCK:
        active = _ACTIVE_SESSION_TURNS.get(session_id)
        if active is None or active.principal != chat_access.active.get().key or active.trace_id != trace_id or not active.cancel():
            return jsonify({"error": "本轮已进入收尾或已结束，无法停止。"}), 409
    return jsonify({"status": "cancel_requested"}), 202


# ── 会话 REST API ──


def _get_session_info(session_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    """从会话头获取摘要；旧文件仅在入选列表时读取消息数。"""
    count = meta.get("msg_count")
    if not isinstance(count, int):
        _, messages = _load_session_messages(session_id)
        count = len(messages)
    return {
        "key": session_id,
        "title": meta.get("title") or session_id[:12],
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "msg_count": count,
    }


@chat_bp.route("/sessions", methods=["GET"])
def list_sessions() -> Response | tuple[Response, int]:
    """按上次活动时间选出最近五十项。旧会话无更新时间时采用创建时间。"""
    headers = []
    try:
        for sid, meta in _owned_session_headers():
            if any(meta.get(key) is not None and not isinstance(meta[key], str)
                   for key in ("created_at", "updated_at", "title")):
                logger.warning("会话摘要字段格式不正确: %s", sid)
                continue
            headers.append((sid, meta))
    except OSError:
        logger.exception("会话目录不可读")
        return jsonify({"code": 500, "error": "会话目录无法读取，请稍后重试。"}), 500
    headers.sort(key=lambda item: item[1].get("updated_at") or item[1].get("created_at") or "", reverse=True)
    return jsonify({"code": 200, "data": [_get_session_info(sid, meta) for sid, meta in headers[:50]]})


@chat_bp.route("/sessions/clear", methods=["POST"])
def clear_all_sessions() -> Response | tuple[Response, int]:
    """先核对全部归属与活动状态，再逐条处理，只报告已确认删除的本人会话。"""
    unverified: list[str] = []
    deleted: list[str] = []
    with _SESSION_TURNS_LOCK:
        try:
            owned = [sid for sid, _ in _owned_session_headers(unverified=unverified)]
        except OSError:
            logger.exception("会话目录不可读，未执行清空")
            return jsonify({"code": 500, "error": "会话目录无法读取，请稍后重试。",
                            "deletedKeys": [], "failedCount": 0}), 500
        if (any(sid in _ACTIVE_SESSION_TURNS for sid in owned)
                or any(sid in _ACTIVE_SESSION_TURNS and _ACTIVE_SESSION_TURNS[sid].principal == chat_access.active.get().key
                       for sid in unverified)):
            return jsonify({"code": 409, "error": "有会话正在回复，请稍后再试。",
                            "deletedKeys": [], "failedCount": len(owned) + len(unverified)}), 409
        for sid in owned:
            try:
                if _remove_session_file(sid):
                    deleted.append(sid)
            except (OSError, ValueError):
                logger.exception("清空时未能删除会话: %s", sid)
    failed = len(owned) - len(deleted) + len(unverified)
    if failed:
        return jsonify({"code": 500, "error": "部分会话未能核实或删除，请刷新列表后重试。",
                        "deletedKeys": deleted, "failedCount": failed}), 500
    return jsonify({"code": 200, "message": "已清空"})


@chat_bp.route("/sessions", methods=["POST"])
def create_session() -> Response:
    """创建并保存空会话。"""
    data = request.get_json(silent=True) or {}
    first_msg = (data.get("message") or "").strip()
    sid = uuid4().hex
    meta = _new_session_meta(sid, first_msg)
    with _SESSION_TURNS_LOCK:
        _save_session_messages(sid, meta, [])
    return jsonify({"code": 200, "data": _get_session_info(sid, meta)})


@chat_bp.route("/sessions/<session_id>", methods=["DELETE"])
def delete_session(session_id: str) -> Response | tuple[Response, int]:
    """删除会话。"""
    with _SESSION_TURNS_LOCK:
        meta = _read_session_meta(session_id)
        if meta is None or not chat_access.owns(meta):
            return jsonify({"code": 404, "error": "会话不存在"}), 404
        if session_id in _ACTIVE_SESSION_TURNS:
            return jsonify({"code": 409, "error": "当前会话正在回复，请稍后再试。"}), 409
        try:
            if not _remove_session_file(session_id):
                return jsonify({"code": 404, "error": "会话不存在"}), 404
        except (OSError, ValueError):
            logger.exception("未能删除会话: %s", session_id)
            return jsonify({"code": 500, "error": "会话未能删除，请刷新列表后重试。"}), 500
    return jsonify({"code": 200, "message": "已删除"})


@chat_bp.route("/sessions/<session_id>/title", methods=["POST"])
def update_title(session_id: str) -> Response | tuple[Response, int]:
    """更新已保存的会话标题。"""
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"code": 400, "error": "title 不能为空"}), 400
    with _SESSION_TURNS_LOCK:
        meta = _read_session_meta(session_id)
        if meta is None or not chat_access.owns(meta):
            return jsonify({"code": 404, "error": "会话不存在"}), 404
        if session_id in _ACTIVE_SESSION_TURNS:
            return jsonify({"code": 409, "error": "当前会话正在回复，请稍后再试。"}), 409
        _save_session_messages(session_id, {**meta, "title": title[:30],
                                          "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, [])
    return jsonify({"code": 200, "message": "已更新"})


@chat_bp.get("/sessions/<session_id>/images/<source_trace_id>")
@chat_bp.get("/sessions/<session_id>/images/<source_trace_id>/<int:index>")
def get_session_image(session_id: str, source_trace_id: str, index: int = 1) -> Response | tuple[Response, int]:
    """仅向有权读取原会话的人返回收到的原始字节。"""
    meta = _read_session_meta(session_id)
    if (meta is None or not chat_access.owns(meta) or not meta.get("has_images")
            or not re.fullmatch("[a-f0-9]{32}", source_trace_id)):
        return jsonify({"error": "当前会话中找不到这张图。"}), 404
    image = load_image(session_id, source_trace_id, index)
    if image is None:
        return jsonify({"error": "当前会话中找不到这张图。"}), 404
    return Response(image.pixels, mimetype=image.media_type,
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@chat_bp.route("/sessions/<session_id>/messages", methods=["GET"])
def get_session_messages(session_id: str) -> Response | tuple[Response, int]:
    """从已保存会话读取消息和待澄清事项。"""
    try:
        meta, msgs = _load_session_messages(session_id, strict=True)
        if meta is None or not chat_access.owns(meta):
            return jsonify({"code": 404, "error": "会话不存在"}), 404
        for row in msgs:
            if imgs := message_images(row):
                row.update(image_fields(imgs))
        cards = chat_subtasks.clarification_cards(meta.get("pending_tasks") or [])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logger.exception("会话历史读取失败: %s", session_id)
        return jsonify({"code": 500, "error": "会话历史无法完整读取，请检查文件后重试。"}), 500
    return jsonify({"code": 200, "data": msgs, "clarifications": cards})
