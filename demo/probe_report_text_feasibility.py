"""Gate G3-A 探针：东财研报正文采集可行性（spec 89 §2.1）

回答一个决定 Phase 3 语料路线的问题：**`trade_report_consensus.url` 指向的
研报页，能不能稳定拿到 >500 字的正文？** 若不能，路线 A 作废、转路线 B。

判定标准（spec 89 §2.1，写死）：
  1. `extracted_chars > 500` 的 **≥ 8 条 / 10 条**
  2. **无** `risk_control`（验证码 / 人机验证 / 访问频繁 / 403 / 412 / 429）
  3. **无** `redirect_to_login`（跳到登录/护照页）
四条全通过 → 路线 A；任一条不通过 → 路线 B。

**额外检测（本探针加的）**：东财研报页很可能**只放摘要**、全文在 PDF 里。
所以每条同时记录 `pdf_links`，并对第一个 PDF 做一次 HEAD 看 `content-type` /
`content-length` —— 否则会把「HTML 摘要 300 字」误判成「采集失败」。

**只读**：只发 GET/HEAD 请求 + 只查库，不写任何表。
输出：`docs/metrics/gate_g3a_probe_20261017.txt`（含 Markdown 表格，供报告直接引用）

用法：
    .venv/Scripts/python.exe demo/probe_report_text_feasibility.py
"""
from __future__ import annotations

import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from client.services.local_db import get_db  # noqa: E402

OUT = ROOT / "docs" / "metrics" / "gate_g3a_probe_20261017.txt"
SAMPLE_N = 10
TIMEOUT = 25
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

RISK_PAT = re.compile(
    r"验证码|人机验证|安全验证|访问过于频繁|访问频繁|请登录后|登录后查看|"
    r"captcha|Access Denied|Forbidden|blocked", re.I)
LOGIN_HINTS = ("login", "passport", "signin", "/sso/", "reg.eastmoney")
# 东财研报页正文/摘要的候选容器（按经验顺序，取命中最长的那个）
CANDIDATE_SELECTORS = (
    "#ctx-content", ".ctx-content", ".txtinfos", ".report-content",
    ".article-body", "#ContentBody", ".newsContent", "#newsContent",
    ".main-content", "article", "#content",
)


def _decode(resp: httpx.Response) -> str:
    """东财页面有 GBK 也有 UTF-8，按顺序兜底"""
    raw = resp.content
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean(text: str) -> str:
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def _best_body(soup: BeautifulSoup) -> tuple[str, str]:
    """返回 (正文, 命中的选择器)。找不到候选容器就退回 body 全量。"""
    for tag in soup(["script", "style", "noscript", "iframe", "nav", "footer", "header"]):
        tag.decompose()
    best, best_sel = "", ""
    for sel in CANDIDATE_SELECTORS:
        node = soup.select_one(sel)
        if node is None:
            continue
        text = _clean(node.get_text("\n"))
        if len(text) > len(best):
            best, best_sel = text, sel
    if not best:
        best, best_sel = _clean(soup.get_text("\n")), "(body 全量)"
    return best, best_sel


def _pdf_links(soup: BeautifulSoup, base: str) -> list[str]:
    out = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if ".pdf" in href.lower() or "pdf" in str(a.get_text()).lower():
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                href = "https://data.eastmoney.com" + href
            out.append(href)
    # 去重保序
    return list(dict.fromkeys(out))


def pick_urls(db) -> list[dict]:
    return db.execute(
        "SELECT stock_code, broker, report_date, title, url "
        "FROM trade_report_consensus "
        "WHERE url IS NOT NULL AND url <> '' "
        "ORDER BY RAND() LIMIT %s", (SAMPLE_N,))


def probe_one(client: httpx.Client, row: dict, lines: list[str]) -> dict:
    url = row["url"]
    rec: dict = {
        "url": url, "stock_code": row["stock_code"], "broker": row["broker"],
        "http_status": None, "final_url": url, "redirect_to_login": False,
        "risk_control": False, "content_type": "", "raw_len": 0,
        "extracted_chars": 0, "selector": "", "pdf_links": 0, "pdf_ok": None,
        "error": "",
    }
    try:
        t0 = time.time()
        resp = client.get(url, headers={"User-Agent": UA,
                                        "Accept-Language": "zh-CN,zh;q=0.9"},
                          timeout=TIMEOUT, follow_redirects=True)
        rec["http_status"] = resp.status_code
        rec["final_url"] = str(resp.url)
        rec["content_type"] = resp.headers.get("content-type", "")
        rec["raw_len"] = len(resp.content)
        rec["redirect_to_login"] = any(h in str(resp.url).lower() for h in LOGIN_HINTS)

        html = _decode(resp)
        if resp.status_code in (403, 412, 429) or RISK_PAT.search(html[:20000]):
            rec["risk_control"] = True

        soup = BeautifulSoup(html, "lxml")
        body, sel = _best_body(soup)
        rec["extracted_chars"] = len(body)
        rec["selector"] = sel
        pdfs = _pdf_links(soup, url)
        rec["pdf_links"] = len(pdfs)

        # 第一个 PDF 做 HEAD：判断全文通道是否可用
        if pdfs:
            try:
                h = client.head(pdfs[0], headers={"User-Agent": UA,
                                                 "Referer": url}, timeout=TIMEOUT,
                                follow_redirects=True)
                ctype = h.headers.get("content-type", "")
                clen = h.headers.get("content-length", "?")
                rec["pdf_ok"] = f"{h.status_code} {ctype} {clen}B"
            except Exception as e:  # noqa: BLE001
                rec["pdf_ok"] = f"{type(e).__name__}"

        lines.append(f"  [OK]  {row['stock_code']} {row['broker']} "
                     f"status={rec['http_status']} chars={rec['extracted_chars']} "
                     f"sel={sel} pdf={rec['pdf_links']} {time.time()-t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"
        lines.append(f"  [ERR] {row['stock_code']} {row['broker']} {rec['error']}")
    time.sleep(0.6)
    return rec


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    lines.append(f"Gate G3-A 探针 — 东财研报正文采集可行性")
    lines.append(f"执行时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"样本: 从 trade_report_consensus 随机取 {SAMPLE_N} 条有 url 的记录")
    lines.append("")

    db = get_db("live")
    rows = pick_urls(db)
    print(f"取到 {len(rows)} 条样本，开始探测…")
    lines.append(f"取到 {len(rows)} 条样本")
    lines.append("")

    results: list[dict] = []
    with httpx.Client() as client:
        for i, row in enumerate(rows, 1):
            print(f"  [{i}/{len(rows)}] {row['stock_code']} {row['broker']} …",
                  end=" ", flush=True)
            rec = probe_one(client, row, lines)
            results.append(rec)
            print(f"status={rec['http_status']} chars={rec['extracted_chars']}")

    # ── 汇总 ──
    n = len(results)
    ok_chars = sum(1 for r in results if r["extracted_chars"] > 500)
    risk = sum(1 for r in results if r["risk_control"])
    login = sum(1 for r in results if r["redirect_to_login"])
    http_ok = sum(1 for r in results if r["http_status"] == 200)
    with_pdf = sum(1 for r in results if r["pdf_links"] > 0)
    chars_list = sorted(r["extracted_chars"] for r in results)
    median = chars_list[n // 2] if n else 0

    lines.append("")
    lines.append("## 判定汇总")
    lines.append("")
    lines.append(f"- HTTP 200: **{http_ok}/{n}**")
    lines.append(f"- `extracted_chars > 500`: **{ok_chars}/{n}**（标准要求 ≥8）")
    lines.append(f"- `risk_control`（403/412/429 或风控词）: **{risk}/{n}**（标准要求 0）")
    lines.append(f"- `redirect_to_login`: **{login}/{n}**（标准要求 0）")
    lines.append(f"- 正文长度中位数: **{median}** 字；最大 {max(chars_list) if chars_list else 0}；"
                 f"最小 {min(chars_list) if chars_list else 0}")
    lines.append(f"- 页面含 PDF 链接的: **{with_pdf}/{n}**（额外观测，非判定项）")
    lines.append("")
    lines.append("## 逐条明细（Markdown，可整段粘进报告）")
    lines.append("")
    lines.append("| # | 股票 | 券商 | http | 正文/摘要字数 | 命中容器 | 登录跳转 | 风控 | PDF | 备注 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for i, r in enumerate(results, 1):
        note = r["error"] or (r["pdf_ok"] or "")
        lines.append(
            f"| {i} | {r['stock_code']} | {r['broker']} | {r['http_status']} "
            f"| {r['extracted_chars']} | `{r['selector']}` "
            f"| {'是' if r['redirect_to_login'] else '否'} "
            f"| {'是' if r['risk_control'] else '否'} "
            f"| {r['pdf_links']} | {str(note)[:60]} |")
    lines.append("")

    passed = (ok_chars >= 8 and risk == 0 and login == 0)
    verdict = "路线 A" if passed else "路线 B"
    lines.append(f"四条标准中：正文≥500字 {ok_chars}/{n}（需≥8）、风控 {risk}（需0）、"
                 f"登录跳转 {login}（需0）")
    lines.append("")
    lines.append(f"结论：{verdict}")
    lines.append("")

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print()
    print("\n".join(lines[len(lines) - 16:]))
    print(f"\n已写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
