"""探针：东财研报页的 PDF 链接到底能不能用（决定拿到「摘要」还是「全文」）

Gate G3-A 主探针发现：10/10 页面都有 1 个 PDF 链接，HEAD 返回
`200 application/pdf` 但 **content-length 只有 ~986 字节** —— 真研报 PDF 不可能这么小。
本探针 GET 一次，检查首字节是否 `%PDF`、以及实际是什么内容。

只读；只发 1 次 GET。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from client.services.local_db import get_db  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _pdf_url(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if ".pdf" in href.lower():
            if href.startswith("//"):
                return "https:" + href
            if href.startswith("/"):
                return "https://data.eastmoney.com" + href
            return href
    return None


def main() -> int:
    db = get_db("live")
    row = db.execute(
        "SELECT stock_code, broker, url FROM trade_report_consensus "
        "WHERE url IS NOT NULL AND url <> '' ORDER BY RAND() LIMIT 1")[0]
    print(f"样本: {row['stock_code']} {row['broker']}")
    print(f"页面: {row['url']}")

    with httpx.Client() as c:
        page = c.get(row["url"], headers={"User-Agent": UA}, timeout=25,
                     follow_redirects=True)
        pdf = _pdf_url(page.content.decode("utf-8", errors="replace"))
        if not pdf:
            print("页面里没有 PDF 链接")
            return 1
        print(f"PDF : {pdf}")

        h = c.head(pdf, headers={"User-Agent": UA, "Referer": row["url"]},
                   timeout=25, follow_redirects=True)
        print(f"\nHEAD: status={h.status_code} type={h.headers.get('content-type')} "
              f"len={h.headers.get('content-length')}"
              f" | location={h.headers.get('location')}")

        g = c.get(pdf, headers={"User-Agent": UA, "Referer": row["url"]},
                  timeout=40, follow_redirects=True)
        body = g.content
        head = body[:8]
        print(f"GET : status={g.status_code} 实收 {len(body)} 字节")
        print(f"      首 8 字节 = {head!r}  是否真 PDF: {head.startswith(b'%PDF')}")
        print(f"      最终 URL  = {g.url}")
        print(f"      content-type = {g.headers.get('content-type')}")
        if not head.startswith(b"%PDF"):
            print("\n  → 非 PDF。前 400 字节（判读它到底是什么）：")
            try:
                print("   ", body[:400].decode("utf-8", errors="replace").replace("\n", " ")[:400])
            except Exception:  # noqa: BLE001
                print("   ", head)
    return 0


if __name__ == "__main__":
    sys.exit(main())
