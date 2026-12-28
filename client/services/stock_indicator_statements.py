"""从截止时点已披露的上市公司原始定期报告读取合并报表行与累计比较列。"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
import re
from typing import Any
from unicodedata import normalize

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pymysql import MySQLError

from client.services import db_pool
from client.services.market_disclosure_sources import disclosure_pdf
from client.services.market_read_budget import MarketReadError
from client.services.report_dates import BEIJING

_AMOUNT = re.compile(r"[-−]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.[0-9]{2}")
_SHEET = re.compile(r"^(?:[0-9一二三四五六七八九十]+[、.])?(合并|母公司)?(利润表|资产负债表|现金流量表)$")
_QUARTER_SHEET = re.compile(r"^(?:[0-9一二三四五六七八九十]+[、.])?(合并|母公司)(?:年初(?:到|至)报告期末)?(利润表|现金流量表)$")
_QUARTER_AMOUNT = re.compile(r"[-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")
_LABELS = {
    "利润表": {"net_profit": r"净利润(?:\(净亏损|$)", "parent_net_profit": r"归属于母公司(?:股东|所有者)的净利",
            "revenue": r"(?:其中:)?营业收入$"},
    "资产负债表": {"total_assets": r"资产总计$", "parent_equity": r"归属于母公司(?:所有者|股东)权益",
               "total_equity": r"(?:所有者|股东)权益(?:\(或股东权益\))?(?:合计|$)", "other_equity": r"其他权益工具$"},
    "现金流量表": {"operating_cashflow": r"经营活动产生的现金流量净额$"},
}


def statement_values(pages: Iterable[str], period: str, *, quarterly_flows: bool = False) -> dict[str, dict[str, Any]]:
    """按报表标题、年度、币种和列顺序取数。空单元格不能把上期数推到本期。"""
    end = date.fromisoformat(period)
    year, month = end.year, end.month
    data: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    sheet = ""
    scale = 1
    currency_page = None
    explicit_currency = False
    finished = False
    for page, content in enumerate(pages, 1):
        lines = [normalize("NFKC", line).strip() for line in content.splitlines() if line.strip()]
        compact = ["".join(line.split()) for line in lines]
        if not currency_page and re.search(r"(?:(?:以|采用)人民币(?:为|作为)(?:本公司|本集团|公司)?(?:的)?记账本位币|"
                                           r"记账本位币(?:为|是|:)?人民币|财务报表(?:采用|以)人民币(?:列报|编制)|金额单位为人民币元)", "".join(compact)):
            currency_page = page
        if finished:
            if currency_page:
                break
            continue
        for i, line in enumerate(lines):
            title = (_QUARTER_SHEET if quarterly_flows else _SHEET).fullmatch(compact[i])
            if title:
                name = title[2]
                if not quarterly_flows and name == "现金流量表" and "net_profit" in data:
                    finished = True
                    break
                sheet = ""
                header = "".join(compact[i+1:i+9])
                units = re.search(r"单位:(人民币)?(亿元|万元|千元|元)", header)
                if (title[1] != "合并" or name not in _LABELS or not units
                        or (name == "现金流量表" and not quarterly_flows)):
                    continue
                if re.search(r"币种:(?!人民币)", header):
                    continue
                explicit_currency = bool(quarterly_flows or units[1] or re.search(r"币种:人民币|人民币元", header))
                named_period = {3: "第一季度", 6: "半年度", 9: "前三季度", 12: "度"}[month]
                span = (rf"{year}年0?{month}月0?{end.day}日" if name == "资产负债表"
                        else rf"{year}年(?:{named_period}|1月?[—－–至~-]0?{month}月)")
                named_ytd = quarterly_flows and "年初" in title[0] and "本期发生额" in header
                if (not (named_ytd or re.search(span, header))
                        or not any(h in header for h in (str(year-1), "上期", "上年", "期初余额"))):
                    continue
                sheet, scale = name, {"元": 1, "千元": 1000, "万元": 10000, "亿元": 100000000}[units[2]]
                continue
            if (page <= 15 and month == 12 and compact[i].startswith("加权平均净资产收益率(%)")
                    and f"{year}年" in "".join(compact[:i])):
                rate = re.match(r"加权平均净资产收益率\(%\)\s+(-?\d+(?:\.\d+)?)\s", line.replace("（", "(").replace("）", ")"))
                if rate and "roe" not in data:
                    data["roe"] = {"current": rate[1], "page": page, "label": "加权平均净资产收益率", "unit": "%"}
            if not sheet:
                continue
            if quarterly_flows:
                line = re.sub(r"^(?:[一二三四五六七八九十]+、|\d+[.、])", "", line).lstrip()
            amounts = list((_QUARTER_AMOUNT if quarterly_flows else _AMOUNT).finditer(line))
            label = "".join(line[:amounts[0].start()].split()) if amounts else compact[i]
            label = re.sub(r"^(?:[一二三四五六七八九十]+、|\d+[.、])", "", label)
            label = re.sub(r"\d+$", "", label)
            if amounts and i + 1 < len(compact) and label.count("(") > label.count(")") and re.fullmatch(r"[^0-9]{1,12}\)合计", compact[i+1]):
                label += compact[i+1]
            item: dict[str, Any]
            for key, pattern in _LABELS[sheet].items():
                if key in conflicts or not re.match(pattern, label):
                    continue
                if key == "other_equity" and not amounts and label == "其他权益工具":
                    # 到下一科目须只有明确空白的子项，换页或有单列金额时不推定普通股口径。
                    children = compact[i+1:i+6]
                    stop = next((j for j, text in enumerate(children) if text.startswith("资本公积")), None)
                    if stop is None or any(text not in {"其中:优先股", "优先股", "永续债", "其他"} for text in children[:stop]):
                        continue
                    item = {"current": None, "prior": None, "blank_row": True}
                elif len(amounts) == 2 and not any(
                        line[max(0, a.start()-1):a.start()] == "(" or line[a.end():a.end()+1] == ")" for a in amounts):
                    values = [format(Decimal(a[0].replace(",", "").replace("−", "-")) * scale, "f") for a in amounts]
                    item = {"current": values[0], "prior": values[1]}
                else:
                    continue
                if key in data and any(data[key].get(k) != v for k, v in item.items()):
                    conflicts.add(key)
                    del data[key]
                elif key not in data:
                    data[key] = {**item, "page": page, "label": label, "unit": "元", "sheet": "合并" + sheet,
                                 "currency_page": page if explicit_currency else None}
        if finished and all(v.get("currency_page") or v["unit"] == "%" for v in data.values()):
            break
    return {k: {**v, "currency_page": v.get("currency_page") or currency_page} for k, v in data.items()
            if v["unit"] == "%" or v.get("currency_page") or currency_page}


@lru_cache(maxsize=80)
def _original(symbol: str, period: str, url: str) -> tuple[str, dict[str, dict[str, Any]]]:
    """仅按不可变的公告地址复用解析，查询日期与最新报告选择由调用方负责。"""
    raw = disclosure_pdf(url)
    reader = PdfReader(BytesIO(raw))
    first = reader.pages[0].extract_text(extraction_mode="layout")
    codes = re.findall(r"(?:股票|公司|证券)代码[：:\s]+([0-9]{6})", first)
    if codes and symbol[:6] not in codes:
        raise ValueError("定期报告证券代码不匹配")

    def pages() -> Iterable[str]:
        yield first
        for index in range(1, len(reader.pages)):
            yield reader.pages[index].extract_text(extraction_mode="layout")

    facts = statement_values(pages(), period)
    # 部分公司的合并报表以整数千元展示。使用同一份正式报告的明确同列指标补取缺项。
    missing = {"revenue", "parent_net_profit"} - facts.keys()
    if missing and period[5:] in {"06-30", "12-31"}:
        from client.services.stock_indicator_report_review import extract_review

        leading = [first] + [
            reader.pages[index].extract_text(extraction_mode="layout") for index in range(1, min(len(reader.pages), 17))
        ]
        summary, _ = extract_review(leading, date.fromisoformat(period))
        for key in missing & summary.keys():
            row = summary[key]
            facts[key] = {**row, "sheet": "主要会计数据和财务指标", "currency_page": row["page"]}
    return sha256(raw).hexdigest(), facts


def stored_filings(symbol: str, start: date, last: date, cutoff: datetime) -> list[dict[str, Any]]:
    """列出实际保存且已在本地可见的原文版本。"""
    return db_pool.execute_query("SELECT title,report_period,published_date AS date,url FROM stock_statement_evidence "
                                 "WHERE stock_code=%s AND published_date BETWEEN %s AND %s AND captured_at<=%s",
                                 (symbol, start, last, cutoff.astimezone(BEIJING).replace(tzinfo=None)))


def original_facts(symbol: str, period: str, filing: dict[str, Any], cutoff: datetime, local: bool) -> dict[str, Any]:
    """返回可定位到页码的原文事实，限定本地时只读取指定时刻以前留存的相同版本。"""
    url = filing.get("url")
    if not url or filing.get("conflict"):
        return {"error": "没有唯一可见的定期报告原文版本"}
    try:
        if local:
            rows = db_pool.execute_query("SELECT document_hash,facts_json FROM stock_statement_evidence WHERE stock_code=%s "
                                         "AND report_period=%s AND url=%s AND captured_at<=%s ORDER BY captured_at DESC LIMIT 1",
                                         (symbol, period, url, cutoff.astimezone(BEIJING).replace(tzinfo=None)))
            if len(rows) != 1:
                return {"error": "截至查询时点本地没有该报告版本的原文数据"}
            digest, facts = rows[0]["document_hash"], json.loads(rows[0]["facts_json"])
        else:
            digest, facts = _original(symbol, period, url)
            if facts:
                with db_pool.transaction(db_pool.get_conn()) as cursor:
                    cursor.execute("SELECT facts_json FROM stock_statement_evidence WHERE stock_code=%s AND report_period=%s "
                                   "AND document_hash=%s AND url=%s ORDER BY captured_at DESC LIMIT 1", (symbol, period, digest, url))
                    previous = cursor.fetchone()
                    if not previous or json.loads(previous[0]) != facts:
                        cursor.execute("INSERT INTO stock_statement_evidence "
                                       "(stock_code,report_period,published_date,url,title,document_hash,captured_at,facts_json) "
                                       "VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE document_hash=document_hash",
                                       (symbol, period, filing["date"], url, filing["title"], digest,
                                        datetime.now(BEIJING).replace(tzinfo=None), json.dumps(facts, ensure_ascii=False)))
    except (ValueError, PdfReadError, MarketReadError, OSError, MySQLError) as exc:
        return {"error": f"定期报告原文未核实（{exc}）"}
    return {key: {**value, "symbol": symbol, "report_period": period, "published_at": filing["date"],
                  "source": "定期报告原文", "evidence_ref": f"{url}#page={value['page']}", "document_hash": digest}
            for key, value in facts.items()}
