"""探针：核对已安装的 MCP SDK 真实 API 形状（spec 88 §2.4 的四个符号 + 结果字段）

**为什么需要这个探针**：spec 88 §2.4 的原文按 `mcp` **1.x** 写，而实际装到的是
**2.3.0**，其中有四处照抄就会出错、且**单测用自造替身时发现不了**（详见 spec §5
「实现期勘误」）：

1. `mcp.client.streamable_http.streamablehttp_client` —— 2.3.0 里**不存在**，
   真名是 `streamable_http_client`（带下划线）；
2. `streamable_http_client` **不收 `headers`** —— 要经 `create_mcp_http_client(headers=...)`
   自建 `httpx2.AsyncClient` 并传 `http_client=`；
3. 它产出的是 **2 元组 `(read, write)`**（1.x 是三元组带 `get_session_id`）；
4. SDK 模型字段名是 **snake_case**（`Tool.input_schema`、`CallToolResult.is_error`
   / `structured_content`），camelCase 只是 pydantic **别名**，属性访问取不到。

**只读**：只用 `importlib` / `inspect` / `typing`，不发任何网络请求。
这份输出是 spec §2.4 更正的依据，也固化为
`tests/test_mcp_client.py::TestRealSdkShapes`（断言这些符号与签名不会再变）。
"""
import importlib
import inspect
import sys
import typing

SYMBOLS = [
    ("mcp", "ClientSession"),
    ("mcp.client.streamable_http", "streamable_http_client"),
    ("mcp.client.streamable_http", "create_mcp_http_client"),
    ("mcp.client.stdio", "stdio_client"),
    ("mcp.client.stdio", "StdioServerParameters"),
]

# spec 88 §2.4 原文写的名字（预期"不存在"，用来把勘误钉在输出里）
SPEC_LEGACY_NAMES = [("mcp.client.streamable_http", "streamablehttp_client")]


def main() -> int:
    print("python:", sys.version.split()[0])
    try:
        import importlib.metadata as md
        for pkg in ("mcp", "mcp-types", "httpx2", "httpcore2"):
            try:
                print(f"  {pkg}=={md.version(pkg)}")
            except Exception as e:  # noqa: BLE001
                print(f"  {pkg}: {type(e).__name__}")
    except Exception as e:  # noqa: BLE001
        print("metadata unavailable:", e)

    print("\n=== 1. spec §2.4 用到的符号是否存在 ===")
    for mod_name, attr in SYMBOLS:
        try:
            mod = importlib.import_module(mod_name)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL import {mod_name}: {type(e).__name__}: {e}")
            continue
        obj = getattr(mod, attr, None)
        if obj is None:
            print(f"MISSING {mod_name}.{attr}")
            print(f"    实际可用: {sorted(n for n in dir(mod) if not n.startswith('_'))}")
            continue
        print(f"OK {mod_name}.{attr}")
        try:
            print(f"    signature: {inspect.signature(obj)}")
        except (TypeError, ValueError) as e:  # pragma: no cover
            print(f"    signature unavailable: {e}")

    print("\n=== 2. spec §2.4 原文的名字（预期 MISSING，即勘误第 1 条）===")
    for mod_name, attr in SPEC_LEGACY_NAMES:
        mod = importlib.import_module(mod_name)
        print(f"  {mod_name}.{attr}: "
              f"{'存在' if hasattr(mod, attr) else 'MISSING ← 与 spec 原文不符'}")

    print("\n=== 3. HTTP 传输签名里有没有 headers（勘误第 2 条）===")
    http_mod = importlib.import_module("mcp.client.streamable_http")
    params = inspect.signature(http_mod.streamable_http_client).parameters
    print(f"  streamable_http_client 形参: {list(params)}")
    print(f"  含 'headers'? {'是' if 'headers' in params else '否 ← 必须走 http_client'}")
    print(f"  含 'http_client'? {'是' if 'http_client' in params else '否'}")
    print(f"  create_mcp_http_client 形参: "
          f"{list(inspect.signature(http_mod.create_mcp_http_client).parameters)}")

    print("\n=== 4. 产出结构（勘误第 3 条：应为 2 元组）===")
    streams = http_mod.TransportStreams
    print(f"  TransportStreams = {streams}")
    print(f"  origin = {typing.get_origin(streams)}，元素数 = {len(typing.get_args(streams))}")
    stdio_mod = importlib.import_module("mcp.client.stdio")
    print(f"  stdio_client 返回注解 = "
          f"{inspect.signature(stdio_mod.stdio_client).return_annotation}")

    print("\n=== 5. 会话方法名与返回值类型（§2.4）===")
    from mcp import ClientSession

    for name in ("initialize", "list_tools", "call_tool"):
        fn = getattr(ClientSession, name, None)
        print(f"  {name}{inspect.signature(fn)}" if fn else f"  MISSING {name}")
    call_params = list(inspect.signature(ClientSession.call_tool).parameters)
    print(f"  → call_tool 第 2 个位置参数 = {call_params[2]!r}（本实现按位置传参）")

    print("\n=== 6. 结果字段名（勘误第 4 条：snake_case vs camelCase 别名）===")
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

    for cls in (Tool, CallToolResult, ListToolsResult, TextContent):
        fields = getattr(cls, "model_fields", None) or {}
        aliases = {k: getattr(v, "alias", None) for k, v in fields.items()}
        interesting = {k: a for k, a in aliases.items() if a and a != k}
        print(f"  {cls.__name__}: fields={list(fields)}")
        if interesting:
            print(f"      别名（camelCase，属性访问取不到）: {interesting}")
    print("  → 故 `mcp_client._field()` 必须同时读字段名与别名。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
