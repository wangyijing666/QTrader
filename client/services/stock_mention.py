"""
股票提及解析 — 识别对话文本中的股票代码/名称

用途:
    在 AI 对话中自动识别用户提到的股票（6 位代码 / 中文股名），
    供前端展示或附加实时行情上下文给 LLM（spec §3.3 股票提及自动解析）。
"""
from __future__ import annotations

import re
import threading
from typing import Any, Optional

# 无歧义高频简称 → 股票代码（避免与其它股票名构成子串冲突，如"平安"与"平安银行"）
_COMMON_ALIAS: dict[str, str] = {
    "茅台": "600519.SH",
    "招行": "600036.SH",
    "工行": "601398.SH",
    "浦发": "600000.SH",
    "建行": "601939.SH",
    "农行": "601288.SH",
    "长江电": "600900.SH",
    "紫金矿": "601899.SH",
    "五粮液": "000858.SZ",
    "宁德": "300750.SZ",
    "比亚迪": "002594.SZ",
    "隆基": "601012.SH",
    "格力": "000651.SZ",
    "美的": "000333.SZ",
    "万科": "000002.SZ",
    "中芯": "688981.SH",
    "恒瑞": "600276.SH",
}

# 名称索引: name → code（进程级缓存，惰性构建）
_name_index: Optional[dict[str, str]] = None
_index_lock = threading.Lock()

_CODE6_PATTERN = re.compile(r"(?<!\d)([0-9]{6})(?:\.(?:SH|SZ|BJ)(?![A-Z0-9]))?(?!\d)", re.I)
_SYMBOL_WIDTH = {ord(char) + 0xFEE0: char for char in "0123456789.ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"}


def symbol_key(text: str) -> str:
    """统一证券选择键的全半角及大小写，保持用户原话不变。"""
    return text.translate(_SYMBOL_WIDTH).strip().upper()


def _build_name_index() -> dict[str, str]:
    """构建全市场 股票名称→代码 索引

    优先读 MySQL trade_stock 字典表（不依赖本地数据源，通道离线也快）；
    表为空时回退当前激活数据源的批量名称查询。
    """
    try:
        from client.services.news_service import get_stock_name_map
        mapping = get_stock_name_map()
        if mapping:
            return {name: code for code, name in mapping.items() if name}
    except Exception:
        pass

    try:
        from client.services.data_source import DataSourceManager
        src = DataSourceManager().get_active()
        codes = src.get_all_stock_codes() or []
        if not codes:
            return {}
        names = src.get_stock_names(codes) or {}
        return {name: code for code, name in names.items() if name}
    except Exception:
        return {}


def _ensure_name_index() -> dict[str, str]:
    """确保名称索引已构建（进程级，首次构建约 2s，之后即时）"""
    global _name_index
    if _name_index is not None:
        return _name_index
    with _index_lock:
        if _name_index is None:
            try:
                _name_index = _build_name_index()
            except Exception:
                _name_index = {}
    return _name_index


def parse_stock_mentions(text: str) -> list[dict[str, str]]:
    """解析文本中的股票提及

    Args:
        text: 用户消息文本

    Returns:
        [{code, name, matched, type}, ...]（按出现顺序，同一股票去重）
        - code: 完整代码，如 600519.SH
        - name: 股票名称（代码识别时为空，可经 build_mentions_context 补齐）
        - matched: 匹配到的原文片段
        - type: code(6位代码) / name(全称) / alias(高频简称)
    """
    if not text:
        return []

    mentions: list[dict[str, str]] = []
    seen: set[str] = set()

    # 1. 6 位代码
    from client.services.data_source import normalize_stock_code
    for m in _CODE6_PATTERN.finditer(text.translate(_SYMBOL_WIDTH)):
        code = normalize_stock_code(m.group(0))
        if code and code not in seen:
            seen.add(code)
            mentions.append({"code": code, "name": "", "matched": text[m.start(1):m.end(1)], "type": "code"})

    # 2. 中文股名：先全称索引，再高频简称
    index = _ensure_name_index()
    searchable = text.translate(_SYMBOL_WIDTH)
    named = sorted(((match.start(), match.end(), name, code)
                    for name, code in index.items() if (key := name.translate(_SYMBOL_WIDTH)) in searchable
                    for match in re.finditer(re.escape(key), searchable)), key=lambda hit: (hit[0], -hit[1]))
    occupied: list[tuple[int, int]] = []
    for start, end, name, code in named:
        if any(start < right and end > left for left, right in occupied):
            continue
        occupied.append((start, end))
        if code not in seen:
            seen.add(code)
            mentions.append({"code": code, "name": name, "matched": text[start:end], "type": "name"})
    for alias, code in _COMMON_ALIAS.items():
        if alias == "工行" and not re.search(r"工行(?!业)", text):
            continue
        if (alias in text and code not in seen
                and any(not any(m.start() < right and m.end() > left for left, right in occupied)
                        for m in re.finditer(re.escape(alias), text))):
            seen.add(code)
            mentions.append({"code": code, "name": "", "matched": alias, "type": "alias"})

    return mentions


def build_mentions_context(mentions: list[dict[str, str]]) -> str:
    """拉取提及股票的实时行情，生成 Markdown 摘要（无行情时返回空串）

    走当前激活数据源（共享内存通道），保证数据源切换后仍可用。
    """
    from client.services.data_source import DataSourceManager

    src = DataSourceManager().get_active()
    lines: list[str] = []
    for m in mentions:
        try:
            q: Optional[dict[str, Any]] = src.get_realtime_quote(m["code"])
        except Exception:
            q = None
        if q:
            name = q.get("name") or m["name"] or ""
            lines.append(
                f"- {name}({m['code']}): 最新价 {q.get('last_price')}, "
                f"涨跌幅 {q.get('change_pct')}%, 成交量 {q.get('volume')}"
            )
    return "\n".join(lines)
