"""spec 账本一致性校验（101-SPEC 的机制落地）

锁住三件事：
1. implemented/ 下的 spec 状态行不得仍是 planned；
2. spec/README.md 的清单与四个目录的文件一一对应；
3. README 顶部「规模」行的计数与目录实况一致。

这些校验不依赖数据库与服务，纯文件系统断言。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

SPEC_ROOT = Path(__file__).resolve().parent.parent / "spec"
README = SPEC_ROOT / "README.md"
PLANNED_DIR = SPEC_ROOT / "planned (待实现)"
IMPLEMENTED_DIR = SPEC_ROOT / "implemented (已实现)"
ARCHIVED_DIR = SPEC_ROOT / "archived (已归档)"
GOVERNANCE_DIR = SPEC_ROOT / "governance (治理)"


def _md_files(directory: Path) -> set[str]:
    """目录下的 spec 文件（排除目录自身的 README）。"""
    return {p.name for p in directory.rglob("*.md") if p.name != "README.md"}


def _readme_text() -> str:
    return README.read_text(encoding="utf-8")


def _readme_listed(prefix: str) -> set[str]:
    """README 表格中带指定目录前缀的条目文件名。"""
    pattern = re.compile(r"^\| `" + re.escape(prefix) + r"/([^`]+\.md)`", re.MULTILINE)
    return set(pattern.findall(_readme_text()))


def test_implemented_specs_are_not_marked_planned() -> None:
    """implemented/ 下的 spec 状态行不得写 planned/待实现。"""
    offenders: list[str] = []
    for path in IMPLEMENTED_DIR.glob("*.md"):
        head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:8])
        status_lines = [ln for ln in head.splitlines() if "状态" in ln or "状态**" in ln]
        if any(("planned" in ln.lower()) or ("待实现" in ln) for ln in status_lines):
            offenders.append(path.name)
    assert not offenders, (
        "以下 implemented spec 的状态行仍写 planned/待实现，迁移时未改状态：\n"
        + "\n".join(offenders)
    )


def test_readme_implemented_list_matches_directory() -> None:
    """README implemented 表与 implemented/ 目录一一对应。"""
    readme = _readme_text()
    implemented_section = readme.split("### implemented", 1)[1].split("### archived", 1)[0]
    listed = set(re.findall(r"^\| `([^`]+\.md)`", implemented_section, re.MULTILINE))
    actual = {p.name for p in IMPLEMENTED_DIR.glob("*.md")}
    assert listed == actual, (
        "README implemented 清单与目录不一致；"
        f"只列未建：{sorted(listed - actual)}；只建未列：{sorted(actual - listed)}"
    )


def test_readme_planned_list_matches_directory() -> None:
    """README planned 表与 planned/ 目录一一对应。"""
    listed = _readme_listed("planned (待实现)")
    actual = {p.name for p in PLANNED_DIR.glob("*.md")}
    assert listed == actual, (
        "README planned 清单与目录不一致；"
        f"只列未建：{sorted(listed - actual)}；只建未列：{sorted(actual - listed)}"
    )


def test_readme_archived_list_matches_directory() -> None:
    """README archived 表与 archived/ 目录一一对应（含 deprecated 与 deferred）。"""
    listed = _readme_listed("deprecated (废弃)") | _readme_listed("deferred (推迟)")
    actual = _md_files(ARCHIVED_DIR)
    assert listed == actual, (
        "README archived 清单与目录不一致；"
        f"只列未建：{sorted(listed - actual)}；只建未列：{sorted(actual - listed)}"
    )


@pytest.mark.parametrize(
    ("label", "directory"),
    [
        ("planned", PLANNED_DIR),
        ("implemented", IMPLEMENTED_DIR),
        ("archived", ARCHIVED_DIR),
        ("governance", GOVERNANCE_DIR),
    ],
)
def test_readme_scale_line_matches_reality(label: str, directory: Path) -> None:
    """README 顶部「规模」行的计数与目录实况一致。"""
    match = re.search(r"规模\*\*：[^\n]*?" + label + r" (\d+)", _readme_text())
    assert match, f"README 规模行缺少 {label} 计数"
    assert int(match.group(1)) == len(_md_files(directory)), (
        f"README 规模行的 {label} 计数为 {match.group(1)}，"
        f"实际 {len(_md_files(directory))} 份"
    )
