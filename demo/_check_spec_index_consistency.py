"""索引一致性体检（一次性，只读）

核对 spec/README.md 里列出的文件名与磁盘实际文件是否逐字一致，
避免「索引说有、磁盘没有」或「磁盘有、索引漏记」。
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
README = (ROOT / "spec" / "README.md").read_text(encoding="utf-8")
TICK = "`"


def listed(prefix: str) -> set[str]:
    pat = r"\| " + TICK + re.escape(prefix) + r"/([^" + TICK + r"]+)" + TICK
    return set(re.findall(pat, README))


def disk(rel: str) -> set[str]:
    return {p.name for p in (ROOT / "spec" / rel).glob("*.md")}


for label, prefix, rel in [
    ("planned", "planned (待实现)", "planned (待实现)"),
    ("implemented", "", "implemented (已实现)"),
]:
    got, have = listed(prefix) if prefix else set(
        re.findall(r"\| " + TICK + r"([0-9][^" + TICK + r"/]*\.md)" + TICK, README)
    ), disk(rel)
    print(f"[{label}] 索引 {len(got)} 条 / 磁盘 {len(have)} 个")
    only_doc = sorted(got - have)
    only_disk = sorted(have - got)
    print(f"  索引有磁盘无: {only_doc if only_doc else '无'}")
    print(f"  磁盘有索引漏: {only_disk if only_disk else '无'}")
    print()
