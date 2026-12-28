"""SPA 路由 ↔ Flask 路由 同名冲突守卫（回归测试，2026-10-16 立）

**为什么需要这个测试**：前端是 HTML5 history 模式的 SPA，Flask 用 `/<path>` 兜底把
未知路径交给 `index.html`。于是存在一个**只在真 HTTP 下才暴露**的陷阱：

    若某个前端页面路径与一条**具体的** Flask 路由同名，则「点侧边栏能进页面
    （客户端路由不发请求），但在该页按 F5 / 直接输 URL 会拿到 Flask 的响应」。

实测踩过的坑：spec 92 把指标看板的前端路由定为 `/metrics`，而
`client/app/server.py:160` 已有 `@app.route("/metrics")` 返回 **Prometheus 文本** ——
F5 后满屏 `# HELP python_gc_objects_collected_total ...`。

进程内 `test_client` 与 vitest 都测不出来（各自只覆盖一半），只有真跑服务才现形。
本测试把这条约束变成 CI 可判定的断言。

**不变量**：前端 router 里的**静态路径**（不含 `:` 参数、不含 catch-all）不得与
Flask 的具体路由（不含 `<...>` 转换器）同名；同时 `/metrics` 这个 Prometheus 端点
必须继续存在（防止有人用「删掉运维端点」的方式绕过冲突）。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
ROUTER_TS = ROOT / "client" / "ui" / "src" / "router" / "index.ts"

#: 这些 Flask 路由是 SPA/静态兜底，天然匹配一切，不算冲突
_FALLBACK_MARKERS = ("<path:", "<filename>")


def _frontend_static_paths() -> list[str]:
    """从 router/index.ts 抽出**静态**页面路径（去掉 params 与 catch-all）"""
    src = ROUTER_TS.read_text(encoding="utf-8")
    paths = re.findall(r"path:\s*'([^']+)'", src)
    return [p for p in paths if ":" not in p and p != "/"]


def _concrete_flask_paths(app) -> set[str]:
    """Flask 里**具体**的路由（排除 SPA 兜底与带转换器的动态路由）"""
    out: set[str] = set()
    for rule in app.url_map.iter_rules():
        path = str(rule)
        if any(m in path for m in _FALLBACK_MARKERS):
            continue
        if "<" in path:
            continue          # 动态路由不会与前端静态路径同名
        out.add(path)
    return out


@pytest.fixture(scope="module")
def flask_app():
    from client.app.server import create_app

    return create_app()


def test_no_frontend_route_shadows_a_flask_route(flask_app):
    """前端静态路由不得与 Flask 具体路由同名（否则 F5 拿到的是 Flask 的响应）"""
    flask_paths = _concrete_flask_paths(flask_app)
    collisions = sorted(p for p in _frontend_static_paths() if p in flask_paths)

    assert not collisions, (
        f"前端路由与 Flask 路由同名，将导致这些页面「点进去正常、按 F5 得到 Flask 响应」：{collisions}。"
        "改前端路径（见 client/ui/src/router/index.ts 注释），不要删 Flask 端点。"
    )


def test_frontend_routes_are_discoverable():
    """自检：解析器确实读到了前端路由（防止正则失效导致本测试变成永久空断言）"""
    paths = _frontend_static_paths()
    assert "/logs" in paths and "/settings" in paths, f"router 解析异常，读到：{paths}"


def test_prometheus_metrics_endpoint_still_exists(flask_app):
    """`/metrics`（Prometheus 文本）必须仍在 —— 冲突要靠改前端路径解决，不是删运维端点"""
    assert "/metrics" in _concrete_flask_paths(flask_app)


def test_metrics_board_page_route_is_not_shadowed(flask_app):
    """指标看板的页面路径必须能被 SPA 兜底接管（即不在 Flask 具体路由里）"""
    assert "/observability" in _frontend_static_paths()
    assert "/observability" not in _concrete_flask_paths(flask_app)
