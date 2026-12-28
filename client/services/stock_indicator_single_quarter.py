"""从正式财报的分季度表提取原文单季值。"""
from __future__ import annotations

from decimal import Decimal
import re
from typing import Any
from unicodedata import normalize

_LABELS = {
    "营业收入": "revenue",
    "归属于上市公司股东的净利润": "parent_net_profit",
    "归属于母公司股东的净利润": "parent_net_profit",
    "归属于母公司所有者的净利润": "parent_net_profit",
    "经营活动产生的现金流量净额": "operating_cashflow",
    "经营活动现金流量净额": "operating_cashflow",
}
_SCALE = {"元": 1, "千元": 1000, "万元": 10000, "亿元": 100000000}
_SECTION_NUMBER = r"(?:[一二三四五六七八九十\d]+[、.]|\([一二三四五六七八九十\d]+\))"
_TABLE_TITLE = re.compile(rf"(?:{_SECTION_NUMBER})?分季度主要(?:财务指标|会计数据)")
_TABLE_END = re.compile(rf"^{_SECTION_NUMBER}|^第[一二三四五六七八九十\d]+节|^上述财务指标")
_OTHER_SCOPE = re.compile(r"^(?:母公司|本部)(?:口径|财务报表|利润表|现金流量表|数据|$)")
_COLUMNS = re.compile(r"(?:项目|指标)?第?一季度第?二季度(第?三季度第?四季度)?")
_UNIT = re.compile(r"(?:金额)?单位\s*:\s*(?:人民币)?(亿元|万元|千元|元)(?=\s|[,;]|币种|$)")
_CURRENCY = re.compile(r"币种\s*:\s*(\S+?)(?=\s|[,;]|单位|$)")
_MEASURE = re.compile(r"(" + "|".join(_LABELS) + r")(?:\((?:人民币)?(亿元|万元|千元|元)\))?")
_NUMBER = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_CELL = rf"(?:{_NUMBER}|[-—–]+|不适用)"
_ROW_START = re.compile(rf"^(.+?)\s+(?={_CELL}(?:\s|$))")
_PAGE_MARK = re.compile(r"(?:第)?\d+(?:页)?|.*(?:年度|半年度)报告(?:全文|摘要)?")


def _quarter_table_values(lines: list[tuple[int, str, str]], start: int, quarter: int) -> dict[str, dict[str, Any]]:
    """按已确认列序和币种读取该表，不跨入相邻统计区块。"""
    if start and lines[start - 1][0] == lines[start][0] and _OTHER_SCOPE.match(lines[start - 1][2]):
        return {}
    rows: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    width: int | None = None
    unit: str | None = None
    for index in range(start + 1, len(lines)):
        page, line, text = lines[index]
        if _TABLE_END.match(text) or _TABLE_TITLE.fullmatch(text):
            break
        if _OTHER_SCOPE.match(text):
            return {}
        if (currency := _CURRENCY.search(line)) and currency[1] not in {"人民币", "人民币元", "CNY"}:
            return {}
        if table_unit := _UNIT.search(line):
            unit = table_unit[1]
        if header := _COLUMNS.fullmatch(text):
            width = 4 if header[1] else 2
            if quarter > width:
                return {}
            continue
        if width is None or not (row := _ROW_START.match(line)):
            continue

        cells = line[row.end():].split()
        if len(cells) != width or not all(re.fullmatch(_CELL, value) for value in cells):
            continue
        cell = cells[quarter - 1]
        if not re.fullmatch(_NUMBER, cell):
            continue

        label = "".join(row[1].split())
        previous = lines[index - 1][2]
        following = lines[index + 1][2] if index + 1 < len(lines) else ""
        # 表格常在数值行前后另起一行接续指标名。页眉和页码已经剔除。
        candidates = (label, label + following, previous + label, previous + label + following)
        measure = next((match for name in candidates if (match := _MEASURE.fullmatch(name))), None)
        if measure is None or not (source_unit := measure[2] or unit):
            continue
        metric = _LABELS[measure[1]]
        current = Decimal(cell.replace(",", "")) * _SCALE[source_unit]
        if metric in rows and Decimal(rows[metric]["current"]) != current:
            conflicts.add(metric)
            del rows[metric]
        if metric not in rows and metric not in conflicts:
            rows[metric] = {
                "current": format(current, "f"), "label": measure[1], "page": page,
                "unit": "元", "source_unit": source_unit,
            }
    return rows


def extract_single_quarter_columns(pages: list[str], quarter: int) -> dict[str, dict[str, Any]]:
    """提取合并口径的显式单季列，证据页指向金额所在的原文页。"""
    if quarter not in {1, 2, 3, 4}:
        raise ValueError("查询季度须介于一季度和四季度之间")
    lines: list[tuple[int, str, str]] = []
    for page, content in enumerate(pages, 1):
        for raw in content.splitlines():
            line = normalize("NFKC", raw).replace("−", "-").strip()
            text = "".join(line.split())
            if text and not _PAGE_MARK.fullmatch(text):
                lines.append((page, line, text))
    for index, (_, _, text) in enumerate(lines):
        if _TABLE_TITLE.fullmatch(text) and (rows := _quarter_table_values(lines, index, quarter)):
            return rows
    return {}
