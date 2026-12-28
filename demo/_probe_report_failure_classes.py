"""探针：把采集失败分成 A/B 两类并量化，同时试一下是否存在 JSON API

A 类：被重定向到 `data.eastmoney.com/report/`（研报已下架）→ 不可救
B 类：页面正常但 `#ctx-content` 为空（JS 壳、摘要异步取）→ 服务端 HTML 里没有

若存在 JSON API（如 `reportapi.eastmoney.com/...`），B 类可救且比 HTML 抓取更稳。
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


def failed_urls() -> list[str]:
    text = LOG.read_text(encoding="utf-8", errors="replace")
    return list(dict.fromkeys(
        re.findall(r"https://data\.eastmoney\.com/report/info/\S+?\.html", text)))


def classify(client: httpx.Client) -> dict:
    out = {"A_下架": 0, "B_JS壳": 0, "C_其它": 0, "异常": 0, "样本": []}
    for u in failed_urls():
        try:
            r = client.get(u, headers={"User-Agent": UA}, timeout=25, follow_redirects=True)
            final = str(r.url)
            if final.rstrip("/").endswith("data.eastmoney.com/report"):
                out["A_下架"] += 1
                if len(out["样本"]) < 3:
                    out["样本"].append(("A", u))
                continue
            html = r.content.decode("utf-8", errors="replace")
            soup = BeautifulSoup(html, "lxml")
            node = soup.select_one("#ctx-content")
            if node is not None and not node.get_text(strip=True):
                out["B_JS壳"] += 1
                if len(out["样本"]) < 6:
                    out["样本"].append(("B", u))
            else:
                out["C_其它"] += 1
                if len(out["样本"]) < 8:
                    out["样本"].append(("C", u))
        except Exception:  # noqa: BLE001
            out["异常"] += 1
    return out


def try_json_api(client: httpx.Client) -> None:
    code = "AP202512181803224451"
    cands = [
        f"https://reportapi.eastmoney.com/report/detail?infoCode={code}",
        f"https://reportapi.eastmoney.com/report/detail?infoCode={code}&pageNo=1",
        "https://reportapi.eastmoney.com/report/list?pageSize=1&pageNo=1&industryCode=*"
        "&fields=title,infoCode",
        f"https://np-anotice-stock.eastmoney.com/api/security/ann?sr=-1&page_size=1"
        f"&page_index=1&ann_type=A&client_source=web&stock_list=&f_node=0&s_node=0",
    ]
    print("\n=== JSON API 候选探测 ===")
    for url in cands:
        try:
            r = client.get(url, headers={"User-Agent": UA, "Referer":
                                         "https://data.eastmoney.com/report/"}, timeout=20)
            snippet = r.text[:160].replace("\n", " ")
            print(f"  [{r.status_code}] {url[:88]}…")
            print(f"        {snippet}")
        except Exception as e:  # noqa: BLE001
            print(f"  [ERR] {url[:88]}… → {type(e).__name__}: {e}")


def main() -> int:
    with httpx.Client() as c:
        urls = failed_urls()
        print(f"=== 失败 URL 去重后 {len(urls)} 个，逐个复核并分类 ===")
        res = classify(c)
        print(f"  A 类（研报已下架 / 重定向到研报中心）: {res['A_下架']}")
        print(f"  B 类（JS 壳，#ctx-content 为空）      : {res['B_JS壳']}")
        print(f"  C 类（其它，复核时又能抽到内容）      : {res['C_其它']}")
        print(f"  异常（网络等）                        : {res['异常']}")
        print("  样本:", res["样本"])
        try_json_api(c)
    print("\n（只读探测，未写库）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
