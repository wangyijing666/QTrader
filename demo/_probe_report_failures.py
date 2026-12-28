"""探针：采集失败的研报页到底长什么样（决定 2~3% 失败率是「可修复」还是「真没有」）

背景：全量采集里约 2~3% 的记录报 `抽取正文过短(0 字)` —— 页面 HTTP 200，
但 `#ctx-content` 抽不到内容。不是限流（无 403/429/验证码），所以要么
**老研报页面结构不同**（可修 extractor，能救回语料），要么**真没有摘要**。

本探针从 `client/logs/rag_collect.err.log` 里取失败的 URL，逐个打开：
  - 最终 URL（看是否被重定向到别处）
  - 页面标题
  - `#ctx-content` 是否存在
  - 其它候选容器是否存在、各有多少字
  - 整页正文有多少字（判断"页面本身是空的"还是"选择器没命中"）

**只读**：只发几次 GET，不写库。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

LOG = ROOT / "client" / "logs" / "rag_collect.err.log"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
CANDIDATES = ("#ctx-content", ".ctx-content", ".txtinfos", ".report-content",
              ".article-body", "article", "#ContentBody", ".newsContent")


def failing_urls(limit: int = 12) -> list[str]:
    text = LOG.read_text(encoding="utf-8", errors="replace")
    urls = re.findall(r"https://data\.eastmoney\.com/report/info/\S+?\.html", text)
    # 去重保序，并尽量覆盖不同年份
    seen: list[str] = []
    for u in urls:
        if u not in seen:
            seen.append(u)
    picked: list[str] = []
    for year in ("AP2026", "AP2025", "AP2024", "AP2023"):
        for u in seen:
            if year in u and u not in picked:
                picked.append(u)
                break
    for u in seen:
        if len(picked) >= limit:
            break
        if u not in picked:
            picked.append(u)
    return picked[:limit]


def probe(url: str) -> None:
    print(f"\n{'=' * 78}\n{url}")
    try:
        r = httpx.get(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                      timeout=25, follow_redirects=True)
    except Exception as e:  # noqa: BLE001
        print(f"  请求异常: {type(e).__name__}: {e}")
        return
    print(f"  status={r.status_code}  最终URL={r.url}")
    html = r.content.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.get_text(" ").strip() if soup.title else "")[:70]
    print(f"  <title> = {title}")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    body = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    print(f"  整页可见文字 = {len(body)} 字")
    for sel in CANDIDATES:
        node = soup.select_one(sel)
        if node is None:
            print(f"    {sel:18} 不存在")
        else:
            txt = re.sub(r"\s+", " ", node.get_text(" ")).strip()
            print(f"    {sel:18} 存在，{len(txt)} 字 | {txt[:60]}")
    print(f"  页面片段: {body[:180]}")


def main() -> int:
    urls = failing_urls()
    print(f"从 err 日志取到 {len(urls)} 个失败 URL，逐个探测：")
    for u in urls:
        probe(u)
    print("\n（只读探测，未写库）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
