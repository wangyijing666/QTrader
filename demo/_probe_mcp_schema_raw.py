"""探针：打印 Tavily MCP 工具的**原始** inputSchema（不经过任何归一化）

动机：真实对话里 Tavily 服务端报
`MCPError: Internal error: 1 validation error for call[tavily_search] / exact_match`。
需要看服务端声明的参数类型到底长什么样，才能判断是不是
`mcp_tools.normalize_schema` 的归一化改坏了形状。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from client.services.mcp_client import MCPClient, load_mcp_config  # noqa: E402

cfg = load_mcp_config()
if not cfg.get("enabled"):
    print("mcp.enabled=false，请先打开开关")
    sys.exit(3)

server = cfg["servers"][0]
client = MCPClient.connect_http(server["name"], server["url"],
                                headers=server.get("headers"),
                                timeout=server["timeout"])
tools = client.list_tools()
print(f"发现 {len(tools)} 个工具\n")

target = None
for tool in tools:
    if tool["name"] == "tavily_search":
        target = tool
if target is None:
    print(f"没找到 tavily_search，实际工具名: {[t['name'] for t in tools]}")
    sys.exit(4)

print(f"=== {target['name']} 的 inputSchema（原始）===")
print(json.dumps(target["inputSchema"], ensure_ascii=False, indent=2))

print("\n=== 逐参数：顶层 type 是否存在 / 是否有 anyOf|oneOf|enum ===")
props = target["inputSchema"].get("properties") or {}
for name, spec in props.items():
    keys = sorted(spec.keys())
    print(f"  {name:32} type={spec.get('type')!r:12} "
          f"anyOf={'有' if 'anyOf' in spec else '-'} "
          f"oneOf={'有' if 'oneOf' in spec else '-'} "
          f"enum={spec.get('enum')!r} keys={keys}")

print(f"\n=== required（原始）: {target['inputSchema'].get('required')}")

print("\n=== 走 mcp_tools.normalize_schema 之后（模型实际看到的）===")
from client.tools.mcp_tools import normalize_schema  # noqa: E402

normalized = normalize_schema(target["inputSchema"], "描述占位")
for name, spec in (normalized.get("properties") or {}).items():
    orig_type = (props.get(name) or {}).get("type")
    if orig_type != spec.get("type"):
        print(f"  ⚠️ {name}: 原始 type={orig_type!r} → 归一化后 type={spec.get('type')!r}")
print(f"  required: {normalized.get('required')}")
print("\n（探针结束）")
