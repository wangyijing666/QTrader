"""
个股文件 Action 工具集

LLM 可读取个股项目文件，可写入分析笔记；历史交易计划只读。

个股文件存储位置: ~/.qtrader/projects/stocks/<code>-<name>/
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Optional
from client.tools.deps import as_int, as_str, normalize_code_or_raw

PROJECTS_DIR = Path.home() / ".qtrader" / "projects" / "stocks"

ALLOWED_FILES = {"交易计划.md", "基本面分析.md", "技术面分析.md", "交易笔记.md", "产业逻辑.md"}
"""LLM 可读取的文件白名单"""
WRITABLE_FILES = ALLOWED_FILES - {"交易计划.md"}


def _resolve_stock_dir(code: str) -> Optional[Path]:
    """根据代码前缀匹配个股目录

    如 code="600519.SH" 匹配 ~/.qtrader/projects/stocks/600519.SH-*/
    安全检查：确保返回路径在 PROJECTS_DIR 内（防路径穿越）
    """
    if not PROJECTS_DIR.is_dir():
        return None
    for d in PROJECTS_DIR.iterdir():
        if d.is_dir() and d.name.startswith(code):
            # 路径穿越防护
            try:
                d.resolve().relative_to(PROJECTS_DIR.resolve())
            except ValueError:
                continue
            return d
    return None


def list_stock_files(
    code: Annotated[str, "股票代码（可选），如 600519.SH，不传则返回所有个股列表"] = "",
) -> dict:
    """列出个股项目目录下的所有文件，或不传 code 时列出所有个股"""
    code = normalize_code_or_raw(code)

    if not PROJECTS_DIR.is_dir():
        return {"data": [], "note": "个股目录尚不存在"}

    if code:
        stock_dir = _resolve_stock_dir(code)
        if not stock_dir:
            # 「还没建目录」是正常状态：该股尚未生成交易计划/基本面分析，
            # 不是工具失败。返回 error 会污染工具失败率与前端红叉。
            return {
                "data": [],
                "dir": None,
                "exists": False,
                "note": f"{code} 尚无个股目录（交易计划/基本面分析尚未创建）",
            }
        files = []
        for f in sorted(stock_dir.iterdir()):
            if f.is_file() and f.name in ALLOWED_FILES:
                files.append({
                    "name": f.name,
                    "size": f.stat().st_size,
                    "modified": f.stat().st_mtime,
                })
        return {"data": files, "dir": stock_dir.name}

    # 列出所有个股目录
    stocks = []
    for d in sorted(PROJECTS_DIR.iterdir()):
        if d.is_dir():
            stocks.append({"key": d.name, "path": str(d)})
    return {"data": stocks}


def read_stock_file(
    code: Annotated[str, "股票代码，如 600519.SH", "required"] = "",
    filename: Annotated[str, "文件名: 交易计划.md / 基本面分析.md / 技术面分析.md / 交易笔记.md / 产业逻辑.md", "required"] = "",
) -> dict:
    """读取个股项目中的指定骨架文件内容"""
    code = normalize_code_or_raw(code)
    filename = as_str(filename)

    if not code:
        return {"error": "缺少参数: code"}
    if not filename:
        return {"error": "缺少参数: filename"}
    if filename not in ALLOWED_FILES:
        return {"error": f"不允许读取的文件: {filename}，允许: {', '.join(sorted(ALLOWED_FILES))}"}

    stock_dir = _resolve_stock_dir(code)
    if not stock_dir:
        # 同上：目录未创建是正常状态，不是失败
        return {
            "data": {"filename": filename, "content": "", "size": 0, "exists": False},
            "note": f"{code} 尚无个股目录（交易计划/基本面分析尚未创建）",
        }

    file_path = stock_dir / filename
    if not file_path.is_file():
        return {
            "data": {"filename": filename, "content": "", "size": 0, "exists": False},
            "note": f"文件尚未创建：{filename}",
        }

    content = file_path.read_text(encoding="utf-8")
    return {"data": {"filename": filename, "content": content, "size": len(content)}}


def write_stock_file(
    code: Annotated[str, "股票代码，如 600519.SH", "required"] = "",
    filename: Annotated[str, "文件名: 基本面分析.md / 技术面分析.md / 交易笔记.md / 产业逻辑.md", "required"] = "",
    content: Annotated[str, "文件内容（Markdown 格式）", "required"] = "",
) -> dict:
    """写入个股分析笔记；交易计划必须在正式确认卡保存。"""
    code = normalize_code_or_raw(code)
    filename = as_str(filename)

    if not code:
        return {"error": "缺少参数: code"}
    if not filename:
        return {"error": "缺少参数: filename"}
    if filename not in WRITABLE_FILES:
        return {"error": f"不允许写入的文件: {filename}，允许: {', '.join(sorted(WRITABLE_FILES))}"}
    if not content:
        return {"error": "内容不能为空"}

    stock_dir = _resolve_stock_dir(code)
    if not stock_dir:
        # 尝试从 code 获取股票名称后创建目录（走当前激活数据源）
        from client.services.data_source import DataSourceManager
        name = DataSourceManager().get_active().get_stock_name(code) or code
        stock_dir = PROJECTS_DIR / f"{code}-{name}"
        # 路径穿越防护：确保创建的目录在 PROJECTS_DIR 内
        try:
            stock_dir.resolve().relative_to(PROJECTS_DIR.resolve())
        except ValueError:
            return {"error": "非法路径"}
        stock_dir.mkdir(parents=True, exist_ok=True)

    file_path = stock_dir / filename
    file_path.write_text(content, encoding="utf-8")
    return {
        "data": {
            "filename": filename,
            "path": str(file_path),
            "size": len(content),
        },
        "note": f"{filename} 写入成功",
    }


def register(manager: Any) -> int:
    """将本模块的 Action 注册到 ActionManager"""
    manager.register(list_stock_files, category="files_memory")
    manager.register(read_stock_file, category="files_memory")
    manager.register(write_stock_file, category="files_memory")
    return 3
