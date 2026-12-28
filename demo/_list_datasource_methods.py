"""列出数据源门面下所有公开方法，标注哪些已熔断（一次性诊断，只读）

为什么要这个：`QmtHttpSource` 只覆盖了 4 个方法去查 `qmt_available()`。
写修复 spec 需要**权威的逐方法清单**，不能靠印象。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from client.services.qmt_data_api import QmtDataApi
from client.services.qmt_http_source import QmtHttpSource
from client.services.qmt_quote_api import QmtQuoteApi
from client.services.qmt_trade_api import QmtTradeApi

GATED = {"get_kline", "get_all_stock_codes", "get_stock_names", "get_intraday"}
OWN = {k for k in QmtHttpSource.__dict__ if not k.startswith("__")}


def main() -> None:
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cls in (QmtQuoteApi, QmtTradeApi, QmtDataApi):
        for name, fn in vars(cls).items():
            if name.startswith("_") or not callable(fn):
                continue
            if (cls.__name__, name) in seen:
                continue
            seen.add((cls.__name__, name))
            rows.append((cls.__name__, name))

    print(f"{'来源类':<16}{'方法':<36}{'熔断状态'}")
    print("-" * 70)
    ungated: list[str] = []
    for cls, name in sorted(rows):
        if name in GATED:
            mark = "✅ 已熔断"
        elif name in OWN:
            mark = "⚠️ 覆盖但未 gate"
        else:
            mark = "❌ 未覆盖（照发 HTTP）"
            ungated.append(name)
        print(f"{cls:<16}{name:<36}{mark}")

    print()
    print(f"QmtHttpSource 自身覆盖: {sorted(OWN)}")
    print()
    print(f"❌ 未熔断方法共 {len(ungated)} 个：")
    for n in sorted(ungated):
        print(f"    - {n}")


if __name__ == "__main__":
    main()
