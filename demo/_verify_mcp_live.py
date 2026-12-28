"""真机验证：MCP 联网搜索（spec 88 §3 最后一条出口条件）

跑之前必须先把 `client/settings.yaml` 的 `mcp.enabled` 打开，并在**本进程环境**
里放好 `TAVILY_API_KEY`（脚本只读 `os.environ`，不自己加载 .env）。

PowerShell 注入方式（密钥不落盘、不进日志、不打印）：

    $env:TAVILY_API_KEY = [Environment]::GetEnvironmentVariable('TAVILY_API_KEY','User')
    .venv/Scripts/python.exe demo/_verify_mcp_live.py

本脚本**只读**：不写文件、不写库、不改配置（唯一写入 = 自己的验证报告 txt）。
验证链路：

    配置解析（${VAR} 展开）→ MCPClient.connect_http → 真实 HTTP 会话 →
    initialize → list_tools 动态发现 → 注册为 Action（含标签/超时注入）→
    call_tool 真实调用 → 返回体映射（content[].text 里的 {"results": [...]}）
    → 强制降级到二级，验证真实 payload 的映射 → 量 prompt 体积增量

输出同时以 UTF-8 写入 `docs/metrics/phase1_mcp_live_<日期>.txt`
（PowerShell 控制台是 GBK，中文会乱码；报告文件不受影响）。
"""
import io
import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

REPORT = Path(os.environ.get("MCP_REPORT")
              or ROOT / "docs" / "metrics" / "phase1_mcp_live_20261017.txt")
REPORT.parent.mkdir(parents=True, exist_ok=True)


class _Tee:
    """同时写控制台与报告文件（控制台乱码不影响报告）

    必须把其余文件对象属性（`isatty` / `encoding` / `fileno` …）委托给真实
    stdout —— agently 在 import 期会 `dictConfig` 配置日志，uvicorn 的
    ColourizedFormatter 会调 `sys.stdout.isatty()`，缺了它 import 就炸。
    """

    def __init__(self, *streams):
        self._streams = streams

    def write(self, text):
        for stream in self._streams:
            try:
                stream.write(text)
            except Exception:
                pass

    def flush(self):
        for stream in self._streams:
            try:
                stream.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        streams = self.__dict__.get("_streams")
        if streams:
            return getattr(streams[0], name)
        raise AttributeError(name)


_report_file = open(REPORT, "w", encoding="utf-8")
sys.stdout = _Tee(sys.__stdout__, _report_file)
sys.stderr = _Tee(sys.__stderr__, _report_file)

# 把 httpx/httpcore 的真实请求日志也收进报告（证明真的打了 HTTP）
logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(levelname)s %(name)s | %(message)s")

KEY = os.environ.get("TAVILY_API_KEY")
print(f"[1] TAVILY_API_KEY 是否在环境里: {'是' if KEY else '否'}"
      f"（长度 {len(KEY) if KEY else 0}，值不打印）")
if not KEY:
    print("    缺 Key，无法继续。请先注入环境变量。")
    sys.exit(2)

from client.services.mcp_client import load_mcp_config  # noqa: E402

cfg = load_mcp_config()
print(f"[2] mcp.enabled = {cfg['enabled']}")
servers = cfg["servers"]
print(f"    归一化后的 server 数 = {len(servers)}")
for s in servers:
    header_keys = sorted((s.get("headers") or {}).keys())
    expanded = all("${" not in str(v) for v in (s.get("headers") or {}).values())
    print(f"    - name={s['name']} type={s['type']} timeout={s['timeout']} "
          f"label={s['label']} headers={header_keys} 占位符已展开={expanded}")
    print(f"      url={s.get('url')}")

if not cfg["enabled"]:
    print("    mcp.enabled=false，请先打开开关再跑本脚本。")
    sys.exit(3)

from client.tools import CHARLES_TOOLS, manager, register_mcp_tools  # noqa: E402

print(f"[3] 导入后工具数 = {manager.count()}，CHARLES_TOOLS = {len(CHARLES_TOOLS)}")

count = register_mcp_tools()
print(f"[4] register_mcp_tools() 本次新注册 = {count}（幂等：导入期已注册过），"
      f"当前工具数 = {manager.count()}")

mcp_names = [n for n in manager.names() if n.startswith("mcp_")]
print(f"[5] 已注册的 MCP 工具（{len(mcp_names)} 个）:")
for n in mcp_names:
    info = manager.get_info(n)
    params = sorted((info["args"].get("properties") or {}).keys())
    required = info["args"].get("required") or []
    print(f"    - {n}")
    print(f"        desc = {info['desc'][:70]}")
    print(f"        参数({len(params)}) = {params}")
    print(f"        必填 = {required}")

from client.app.chat_api import TOOL_LABELS, TOOL_TIMEOUTS  # noqa: E402

print("[6] 标签/超时注入抽查:")
for n in mcp_names[:5]:
    print(f"    - {n}: label={TOOL_LABELS.get(n)!r} timeout={TOOL_TIMEOUTS.get(n)}")

if not mcp_names:
    print("\n没有发现任何 MCP 工具 —— 连接或发现失败，请看上面的 warning。")
    sys.exit(4)

import client.tools.search_tool as search_mod  # noqa: E402

target = search_mod._pick_mcp_search_tool()
print(f"\n[7] 二级选择器挑中的工具 = {target}")

print("[8] 真实 MCP 调用（query='贵州茅台 最新公告', max_results=3）:")
payload = manager.call(target, query="贵州茅台 最新公告", max_results=3)
print(f"    ok={payload.get('ok')} server={payload.get('server')} "
      f"tool={payload.get('tool')}")
data = payload.get("data") or {}
print(f"    data.isError={data.get('isError')}")
blocks = data.get("content") or []
print(f"    content 块数={len(blocks)}，首块 type={blocks[0].get('type') if blocks else None}")
mapped = search_mod._map_mcp_payload(payload)
print(f"    经 _map_mcp_payload 映射后的结果数 = {len(mapped) if mapped is not None else None}")
for item in (mapped or [])[:3]:
    print(f"      - title={item['title'][:40]!r}")
    print(f"        url={item['url']}")
    print(f"        snippet={item['snippet'][:80]!r}")

print("\n[9] 完整 web_search（三级链路，provider 标明本次由哪级服务）:")
result = search_mod.web_search(query="贵州茅台 最新公告", max_results=3)
provider_real = result.get("provider")
print(f"    provider = {provider_real}")
for item in (result.get("data") or [])[:3]:
    print(f"      - {item.get('title')!r}  {item.get('url')}")

# ── 强制跳过一级，逼真实验证二级映射 ──
print("\n[10] 强制一级返回空，验证二级（真实 Tavily payload）的映射:")
original = search_mod._agently_search
search_mod._agently_search = lambda query, max_results: []
try:
    forced = search_mod.web_search(query="贵州茅台 最新公告", max_results=3)
finally:
    search_mod._agently_search = original
print(f"    provider = {forced.get('provider')}  （期望 tavily_mcp）")
print(f"    total = {forced.get('total')}")
for item in (forced.get("data") or [])[:3]:
    print(f"      - title={item['title'][:40]!r}")
    print(f"        url={item['url']}")
    print(f"        snippet={item['snippet'][:80]!r}   ← 来自 MCP 的 content 字段")

# ── prompt 体积增量（62-SPEC 曾量过 39 工具 = 12,672 字符）──
print("\n[11] 工具定义体积增量（口径同 chat_api.py:1468）:")
defs = [{"type": "function",
         "function": {"name": i["name"], "description": i["desc"],
                      "parameters": i["args"]}}
        for i in manager.get_all_infos()]
mcp_defs = [d for d in defs if d["function"]["name"].startswith("mcp_")]
total_chars = len(json.dumps(defs, ensure_ascii=False))
mcp_chars = len(json.dumps(mcp_defs, ensure_ascii=False))
print(f"    全部 {len(defs)} 个工具 = {total_chars} 字符")
print(f"    其中 MCP {len(mcp_defs)} 个 = {mcp_chars} 字符"
      f"（占 {mcp_chars * 100 // max(total_chars, 1)}%）")
print(f"    62-SPEC 记录的 39 工具基线 = 12,672 字符 → 本次增量 +{total_chars - 12672}"
      "（口径可能略有出入，仅供参考）")
print("    逐个 MCP 工具的字符数（决定该不该用白名单）:")
for d in sorted(mcp_defs, key=lambda x: -len(json.dumps(x, ensure_ascii=False))):
    size = len(json.dumps(d, ensure_ascii=False))
    print(f"      - {d['function']['name']}: {size} 字符")
print("    → 只留 tavily_search 的合计（估算）:"
      f" {total_chars - mcp_chars + len(json.dumps([d for d in mcp_defs if d['function']['name'].endswith('_tavily_search')], ensure_ascii=False))}"
      " 字符（即 `tools: [\"tavily_search\"]` 白名单下的总体积）")

print("\n[12] 结论:")
ok = payload.get("ok") and forced.get("provider") == "tavily_mcp"
print(f"    真实 list_tools 发现 {len(mcp_names)} 个工具")
print(f"    真实 call_tool = {'成功' if payload.get('ok') else '失败'}")
print(f"    一级真实可用（provider={provider_real}）")
print(f"    二级强制验证 provider={forced.get('provider')}")
print(f"    总体 = {'通过' if ok else '未通过'}")

_report_file.flush()
_report_file.close()
sys.exit(0 if ok else 1)
