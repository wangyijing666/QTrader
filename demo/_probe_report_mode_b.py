"""探针：模式 B（`#ctx-content` 存在但 0 字）的摘要到底在不在 HTML 里

失败模式 A = 被重定向到研报中心首页（研报已下架，救不回来）。
失败模式 B = 容器存在但为空（疑似 JS 渲染）—— 本探针查它的摘要是否藏在：
  1. `<meta name="description">`
  2. JSON-LD（`<script type="application/ld+json">`）
  3. 页面内联的 JS 变量 / JSON 字符串
  4. 任意 <script> 里的长中文片段
若都找不到 → 只能上 headless 浏览器（本 Phase 不做），失败率就是诚实的数据质量事实。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# 模式 B 的样例（title 正常但 #ctx-content 为空）
URL = "https://data.eastmoney.com/report/info/AP202512181803224451.html"
CN_RUN = re.compile(r"[\u4e00-\u9fff，。、；：（）%0-9A-Za-z]{25,}")


def main() -> int:
    r = httpx.get(URL, headers={"User-Agent": UA}, timeout=25, follow_redirects=True)
    html = r.content.decode("utf-8", errors="replace")
    print(f"status={r.status_code}  最终URL={r.url}  HTML={len(html)} 字节")
    soup = BeautifulSoup(html, "lxml")

    print("\n=== 1. meta description ===")
    for m in soup.find_all("meta"):
        name = (m.get("name") or m.get("property") or "").lower()
        if name in ("description", "og:description", "keywords"):
            print(f"  {name}: {str(m.get('content'))[:160]}")

    print("\n=== 2. JSON-LD ===")
    lds = soup.find_all("script", attrs={"type": "application/ld+json"})
    print(f"  找到 {len(lds)} 个")
    for ld in lds[:3]:
        print(f"    {str(ld.string)[:200]}")

    print("\n=== 3. 内联 script 里的长中文片段（可能是摘要/正文 JSON）===")
    found: list[str] = []
    for sc in soup.find_all("script"):
        body = sc.string or ""
        if not body:
            continue
        for m in CN_RUN.findall(body):
            if len(m) >= 40:
                found.append(m)
    print(f"  命中 {len(found)} 段（去重后展示前 6 段）")
    for s in list(dict.fromkeys(found))[:6]:
        print(f"    [{len(s)} 字] {s[:110]}")

    print("\n=== 4. 原始 HTML 里搜「投资要点 / 摘要 / 核心观点」等标记 ===")
    for kw in ("投资要点", "核心观点", "事件：", "风险提示", "摘要"):
        idx = html.find(kw)
        if idx >= 0:
            print(f"  '{kw}' 出现在偏移 {idx}: …{html[max(0, idx-40):idx+120]}…")
        else:
            print(f"  '{kw}' 未出现")

    print("\n=== 5. 是否有 PDF / 需登录 的提示 ===")
    for kw in ("pdf.dfcfw.com", "登录", "验证"):
        print(f"  '{kw}': {'有' if kw in html else '无'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
