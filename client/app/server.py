"""
QTrader Flask 主入口
"""
import os
import sys

# 强制设置UTF-8编码（解决Windows GBK编码问题）
os.environ['PYTHONIOENCODING'] = 'utf-8'
if sys.platform == 'win32':
    # Windows系统默认使用GBK，强制改为UTF-8
    import codecs
    sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer)
    sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer)

import decimal
import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request, send_from_directory, render_template
from flask.json.provider import DefaultJSONProvider
from flask_compress import Compress

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 以 `python -m client.app.server` 启动时，本模块名是 `__main__`。登记规范模块名，
# 避免设置接口再导入 `client.app.server` 时得到另一份心跳状态。
if __name__ == "__main__":
    sys.modules.setdefault("client.app.server", sys.modules[__name__])

logger = logging.getLogger(__name__)

STATIC_DIR = ROOT / "client" / "static"
SETTINGS_PATH = ROOT / "client" / "settings.yaml"


class _QTraderJSONProvider(DefaultJSONProvider):
    """Flask JSON 序列化扩展：保持 MySQL 返回与原 SQLite 一致的取值类型
    - Decimal → float（原 SQLite REAL 读出 float）
    - datetime → "YYYY-MM-DD HH:MM:SS"（原 SQLite TEXT 存储格式，前端零改动）
    """

    def default(self, o: Any) -> Any:
        if isinstance(o, decimal.Decimal):
            return float(o)
        if isinstance(o, datetime):
            return o.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(o, date):
            return o.isoformat()
        return super().default(o)


# ── 连接心跳状态（独立模块，避免 __main__ 与包名双份状态） ──
from client.app.heartbeat_state import heartbeat_status as _heartbeat_status
from client.services.app_config import mask_secret

# ── 初始化数据源注册（必须模块级，确保子进程也生效） ──
import client.services.qmt_shared_source  # noqa: F401


def _heartbeat_loop() -> None:
    """后台心跳线程：每分钟检查一次当前数据源的连接状态"""
    while True:
        try:
            from client.services.data_source import DataSourceManager, _load_config

            mgr = DataSourceManager()
            active = mgr.active
            disabled = (_load_config().get("qmt_shared") or {}).get(
                "enabled", True) is False

            if disabled:
                _heartbeat_status["connected"] = False
                _heartbeat_status["disabled"] = True
                _heartbeat_status["account_id"] = ""
                _heartbeat_status["source"] = active
                _heartbeat_status["last_check"] = time.strftime("%H:%M:%S")
                _heartbeat_status["error"] = f"{active} 已手动停用"
                time.sleep(60)
                continue

            src = mgr.get_active()
            ok = src.check_connection()
            # 注（spec 95）：原先此处还有 `if not ok: ok = src.ensure_connected()`。
            # 对当前数据源，`ensure_connected` 与 `check_connection` 是同一实现，
            # 第二次调用属纯重复探测。只探一次。
            _heartbeat_status["connected"] = ok
            _heartbeat_status["disabled"] = False
            _heartbeat_status["source"] = mgr.active
            _heartbeat_status["account_id"] = mask_secret(getattr(src, '_account_id', ''))
            _heartbeat_status["last_check"] = time.strftime("%H:%M:%S")
            _heartbeat_status["error"] = "" if ok else f"{mgr.active} 未连接"
        except Exception as e:
            _heartbeat_status["connected"] = False
            _heartbeat_status["account_id"] = ""
            _heartbeat_status["error"] = f"心跳状态读取失败（{type(e).__name__}）"
        time.sleep(60)


def _start_heartbeat() -> None:
    """启动心跳守护线程（作为后台线程，不阻塞主线程）"""
    t = threading.Thread(target=_heartbeat_loop, daemon=True)
    t.start()


def _prewarm_scan_cache() -> None:
    """兼容入口：扫描缓存预热已迁入 task_scheduler._prewarm（spec 20 date job 驱动）"""
    from client.services.task_scheduler import start_scheduler
    start_scheduler()

    # 清理过期的分时图缓存和行情快照缓存（启动时执行一次）
    try:
        from client.services.intraday_cache import cleanup_expired_cache
        cleanup_expired_cache()
    except Exception as e:
        logger.warning("清理分时图缓存失败: %s", e)

    try:
        from client.services.market_cache import cleanup_expired_snapshots
        cleanup_expired_snapshots()
    except Exception as e:
        logger.warning("清理行情快照缓存失败: %s", e)

    # 启动后台预热线程（交易时段每 20s 自动刷新市场数据缓存）
    try:
        from client.services.scan_cache import start_prewarm
        start_prewarm()
    except Exception as e:
        logger.warning("启动市场数据预热线程失败: %s", e)


def _init_observability(app: Flask) -> None:
    """初始化可观测性（39-AI-Agent生产级优化SPEC Phase 1）

    - OpenTelemetry 追踪（降级安全：安装了就用，没安装不影响）
    - Prometheus 指标（降级安全：同上）
    - /metrics 端点
    """
    # 读取配置
    obs_cfg = {}
    try:
        import yaml
        settings_path = Path(__file__).resolve().parent.parent / "settings.yaml"
        if settings_path.is_file():
            with open(settings_path, encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            obs_cfg = cfg.get("observability", {})
    except Exception:
        pass

    # 初始化追踪
    tracing_cfg = obs_cfg.get("tracing", {})
    if tracing_cfg.get("enabled", False):
        try:
            from client.infra.tracing import setup_tracing
            setup_tracing(
                endpoint=tracing_cfg.get("endpoint"),
                sample_rate=float(tracing_cfg.get("sample_rate", 1.0)),
            )
            logger.info("[OBS] OpenTelemetry 追踪已启用")
        except Exception as e:
            logger.warning("[OBS] 追踪初始化失败: %s", e)
    else:
        logger.info("[OBS] 追踪未启用（observability.tracing.enabled=false）")

    # 初始化指标
    metrics_cfg = obs_cfg.get("metrics", {})
    if metrics_cfg.get("enabled", False):
        try:
            from client.infra.metrics import setup_metrics
            setup_metrics()
            logger.info("[OBS] Prometheus 指标已启用")
        except Exception as e:
            logger.warning("[OBS] 指标初始化失败: %s", e)
    else:
        logger.info("[OBS] 指标未启用（observability.metrics.enabled=false）")

    # Agent 运行时可观测：订阅 Agently 事件，写指标 / OTel / JSONL
    try:
        from client.infra.agent_observability import install as install_agent_observability
        install_agent_observability()
    except Exception as e:
        logger.warning("[OBS] Agent 事件采集初始化失败: %s", e)

    # /metrics 端点
    @app.route("/metrics")
    def metrics_endpoint():
        """Prometheus 指标采集端点（无需认证，仅内网可达）"""
        try:
            from client.infra.metrics import get_metrics_text
            return get_metrics_text(), 200, {"Content-Type": "text/plain; version=0.0.4; charset=utf-8"}
        except ImportError:
            return "# metrics unavailable (prometheus_client not installed)\n", 200, {"Content-Type": "text/plain"}

    # /api/local/agent/observability 端点 — 可观测性状态查询
    @app.route("/api/local/agent/observability")
    def observability_status():
        """返回可观测性各组件的启用状态和配置信息（直接读 settings.yaml，不依赖闭包）"""
        try:
            import yaml as _yaml
            cfg = {}
            if SETTINGS_PATH.exists():
                with open(SETTINGS_PATH, encoding="utf-8") as f:
                    cfg = _yaml.safe_load(f) or {}
        except Exception:
            cfg = {}

        obs = cfg.get("observability", {})
        t_cfg = obs.get("tracing", {})
        m_cfg = obs.get("metrics", {})

        try:
            from client.infra.tracing import _initialized as tracing_initialized
            from client.infra.metrics import is_available as metrics_available
            from client.infra.agent_observability import is_installed as agent_obs_installed
            from client.infra.agent_observability import stats as agent_obs_stats
            agent_events_stats = agent_obs_stats()
            agent_events_installed = agent_obs_installed()
        except ImportError:
            tracing_initialized = False
            metrics_available = lambda: False
            agent_events_stats = {}
            agent_events_installed = False

        return jsonify({
            "code": 200,
            "data": {
                "tracing": {
                    "enabled": t_cfg.get("enabled", False),
                    "initialized": tracing_initialized,
                    "endpoint": t_cfg.get("endpoint") or "console",
                    "sample_rate": t_cfg.get("sample_rate", 1.0),
                },
                "metrics": {
                    "enabled": m_cfg.get("enabled", False),
                    "available": metrics_available(),
                    "endpoint": "/metrics",
                },
                "agent_events": {
                    "enabled": (obs.get("agent_events", {}) or {}).get("enabled", True),
                    "installed": agent_events_installed,
                    "stats": agent_events_stats,
                },
            },
        })

    # PUT /api/local/agent/observability — 切换追踪/指标开关
    @app.route("/api/local/agent/observability", methods=["PUT"])
    def update_observability():
        """更新 settings.yaml 中的 observability 配置"""
        data = request.get_json(silent=True) or {}
        try:
            import yaml as _yaml
            cfg = {}
            if SETTINGS_PATH.exists():
                with open(SETTINGS_PATH, encoding="utf-8") as f:
                    cfg = _yaml.safe_load(f) or {}
        except Exception:
            return jsonify({"code": 500, "msg": "读取配置失败"}), 500

        obs = cfg.setdefault("observability", {})

        if "tracing_enabled" in data:
            obs.setdefault("tracing", {})["enabled"] = bool(data["tracing_enabled"])
        if "metrics_enabled" in data:
            obs.setdefault("metrics", {})["enabled"] = bool(data["metrics_enabled"])

        # 写回 settings.yaml
        try:
            tmp = SETTINGS_PATH.with_suffix(".yaml.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                _yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False)
            tmp.replace(SETTINGS_PATH)
        except Exception:
            return jsonify({"code": 500, "msg": "写入配置失败"}), 500

        logger.info(
            "[OBS] 配置已更新: tracing=%s metrics=%s（重启后生效）",
            obs.get("tracing", {}).get("enabled"),
            obs.get("metrics", {}).get("enabled"),
        )
        return jsonify({"code": 200, "msg": "配置已保存，重启后生效"})


def create_app() -> Flask:
    """创建 Flask 应用"""
    from client.infra.execution_evidence import build_revision
    from client.services.chat_prompts import chat_prompt_snapshot

    prompts = chat_prompt_snapshot()
    prompt_error = "。".join(dict.fromkeys(filter(None, (prompts.task_plan_error, prompts.analysis_error))))
    ai_analysis = {
        "status": "configuration_error" if prompt_error else "ready",
        "reason": prompt_error,
        "code_version": build_revision(),
        "prompt_sha256": prompts.prompt_sha256,
    }
    if prompt_error:
        logger.warning("AI 分析配置异常。%s，运行版本 %s", prompt_error, ai_analysis["code_version"])
    else:
        logger.info("AI 分析提示词已校验，运行版本 %s，提示词摘要 %s",
                    ai_analysis["code_version"], ai_analysis["prompt_sha256"])

    app = Flask(__name__,
                template_folder=str(ROOT / "client" / "templates"),
                # 静态资源由 vue_fallback 统一分发：Flask 内置 static 路由
                # /<path:filename> 会抢先匹配 /stock/xxx 等 SPA 路由 → 404
                static_folder=None)
    app.json = _QTraderJSONProvider(app)
    from client.app.chat_access import install as install_chat_access
    install_chat_access(app)

    # ── 启用响应压缩（性能优化 #8） ──
    # 排除 SSE 流式响应，避免缓冲导致流式输出失效
    Compress(app)
    app.config['COMPRESS_MIMETYPES'] = [
        'text/html', 'text/css', 'text/xml',
        'application/json', 'application/javascript',
        'application/xml', 'application/rss+xml',
        'application/atom+xml',
    ]

    # ── 缓存策略（生产模式优化） ──
    @app.after_request
    def no_cache(response) -> Response:
        """缓存策略：静态资源长期缓存，API 协商缓存"""
        # SSE 流式响应：不设置缓存头，保持 chat_api.py 设置的头
        if response.content_type and 'text/event-stream' in response.content_type:
            return response

        # 静态资源（JS/CSS/图片）- Vite 构建时已加内容哈希，可安全长期缓存
        if request.path.startswith('/assets/') or request.path.endswith(('.js', '.css', '.png', '.jpg', '.ico', '.svg')):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        # API 响应 - 使用协商缓存（浏览器缓存但每次验证）
        elif request.path.startswith('/api/'):
            if not response.cache_control.no_store:
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        # 其他页面 - 不缓存
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # ── CSRF 防护：写方法（POST/PUT/DELETE/PATCH）校验 Origin/Referer 为本机来源 ──
    @app.before_request
    def csrf_protect() -> Response:
        """阻止跨站请求伪造（governance/代码质量审查SPEC C2）

        浏览器跨站 <form method=POST> 属 simple request，不触发 CORS 预检，
        会携带恶意站点的 Origin 头。此处对写方法校验：
          - Origin 存在且非本机 → 拒绝
          - 无 Origin 但有 Referer 且非本机 → 拒绝
          - 无 Origin 且无 Referer（本地工具/curl）→ 放行
        本机来源判定：
          - 同源（request.scheme://request.host，浏览器同源策略保证）
          - 本机回环地址任意端口（127.0.0.1 / localhost / ::1）——本地开发
            前端（Vite 5173）跨端口经代理访问后端（Flask 5858）是合法场景，
            回环地址可排除远程跨站攻击。
        """
        def _is_local_origin(url: str) -> bool:
            """Origin/Referer 是否为本机回环来源（任意端口）"""
            from urllib.parse import urlparse

            try:
                hostname = urlparse(url).hostname or ""
            except ValueError:
                return False
            return hostname in ("127.0.0.1", "localhost", "::1", "0.0.0.0")

        if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
            return None
        own = f"{request.scheme}://{request.host}"
        origin = request.headers.get("Origin")
        if origin and origin != own and not _is_local_origin(origin):
            return jsonify({"code": 403, "msg": "跨站请求已拦截（Origin 校验失败）"}), 403
        if not origin:
            referer = request.headers.get("Referer")
            if referer and not (referer.startswith(own + "/") or _is_local_origin(referer)):
                return jsonify({"code": 403, "msg": "跨站请求已拦截（Referer 校验失败）"}), 403
        return None

    # ── 访问日志 + 异常兜底（25-日志系统SPEC） ──
    from client.app.access_log import register_access_log
    register_access_log(app)

    # ── 注册蓝图 ──
    from client.app.market_api import market_bp
    app.register_blueprint(market_bp, url_prefix="/api/local/market")
    from client.app.account_api import account_bp
    app.register_blueprint(account_bp, url_prefix="/api/local/account")
    from client.app.settings_api import settings_bp
    app.register_blueprint(settings_bp, url_prefix="/api/local/settings")
    from client.app.strategy_api import strategy_bp
    app.register_blueprint(strategy_bp, url_prefix="/api/local/strategy")
    from client.app.ui_bp import ui_bp
    app.register_blueprint(ui_bp)
    from client.app.chat_api import chat_bp
    app.register_blueprint(chat_bp)
    from client.app.plan_flow_api import plan_flow_bp
    app.register_blueprint(plan_flow_bp)
    from client.app.training_api import training_bp
    app.register_blueprint(training_bp, url_prefix="/api/local/training")
    from client.app.task_api import task_bp
    app.register_blueprint(task_bp, url_prefix="/api/local")
    from client.app.data_center_api import data_center_bp
    app.register_blueprint(data_center_bp, url_prefix="/api/local/data-center")
    from client.app.plans_api import plans_bp
    app.register_blueprint(plans_bp)
    from client.app.log_api import log_bp
    app.register_blueprint(log_bp, url_prefix="/api/local")
    from client.app.alert_api import alert_bp
    app.register_blueprint(alert_bp, url_prefix="/api/local")
    from client.app.attribution_api import attribution_bp
    app.register_blueprint(attribution_bp, url_prefix="/api/local/attribution")
    from client.app.system_api import system_bp
    app.register_blueprint(system_bp, url_prefix="/api/local/system")
    from client.app.brief_api import brief_bp
    app.register_blueprint(brief_bp, url_prefix="/api/local/brief")
    from client.app.review_api import review_bp
    app.register_blueprint(review_bp, url_prefix="/api/local/review")
    from client.app.news_event_api import news_event_bp
    app.register_blueprint(news_event_bp, url_prefix="/api/local/news")
    from client.app.performance_api import performance_bp
    app.register_blueprint(performance_bp, url_prefix="/api/local/performance")
    from client.app.metrics_api import metrics_bp
    app.register_blueprint(metrics_bp, url_prefix="/api/local/metrics")
    from client.app.observability_api import observability_bp
    _, local_port, frontend_port = _local_endpoints()
    app.config["EXECUTION_EVIDENCE_PORTS"] = (local_port, frontend_port)
    app.register_blueprint(observability_bp, url_prefix="/api/local/observability")
    from client.app.agent_health_api import agent_health_bp
    app.register_blueprint(agent_health_bp)
    from client.app.sim_api import sim_bp
    app.register_blueprint(sim_bp)
    from client.app.watchlist_api import watchlist_bp
    app.register_blueprint(watchlist_bp)
    from client.app.notification_api import notifications_bp
    app.register_blueprint(notifications_bp)
    from client.app.memory_api import memory_bp
    app.register_blueprint(memory_bp)
    # spec 89：研报知识库 RAG（检索 / 重建索引 / 统计）
    from client.app.kb_api import kb_bp
    app.register_blueprint(kb_bp)

    from client.feishu.api import feishu_bp
    app.register_blueprint(feishu_bp)

    # ── 行情实时 WebSocket 推送（spec 21）：/ws/market ──
    from client.services.market_ws import register_ws
    register_ws(app)

    # ── 可观测性初始化（39-AI-Agent生产级优化SPEC Phase 1）──
    _init_observability(app)

    # ── Vue SPA 主要入口 ──
    @app.route("/")
    def index() -> Response:
        # 优先提供 Vue 构建产物
        if STATIC_DIR.exists() and (STATIC_DIR / "index.html").exists():
            return send_from_directory(str(STATIC_DIR), "index.html")
        # 回退到 Jinja2 模板
        return render_template("layout.html")

    # ── Vue Router history 模式：非 API 路径回退到 index.html ──
    @app.route("/<path:path>")
    def vue_fallback(path: str) -> Response:
        # 未知 /api 路径直接返回 404 JSON，避免被 SPA 兜底掩盖 API 拼写错误
        if path.startswith("api/"):
            return jsonify({"error": "not found", "path": path}), 404
        if STATIC_DIR.exists():
            # 构建产物静态文件（/assets/*.js 等）直接返回
            candidate = STATIC_DIR / path
            if candidate.is_file():
                return send_from_directory(str(STATIC_DIR), path)
            # Vue history 路由回退到 index.html
            if (STATIC_DIR / "index.html").exists():
                return send_from_directory(str(STATIC_DIR), "index.html")
        return jsonify({"error": "not found"}), 404

    # ── 健康检查 ──
    @app.route("/api/health")
    def health() -> Response:
        """服务健康、数据源状态与 AI 分析配置状态。

        - `status` 语义是「**服务本身**是否健康」，**不因数据源断开而变 error** ——
          否则会把「QMT 没启动」误报成「服务故障」，导致容器健康检查/监控误判；
          降级信息单独放 `data_source.degraded`。
        - **本端点不查 MySQL 业务表、不触发 QMT 查询**；只读控制文件与 TDX 路径快照，可被前端定期轮询。
        - AI 分析配置状态来自启动快照，服务存活状态仍独立报告。
        - 既有 `status` / `python` 字段**保留不变**（`tests/test_access_log.py`、
          `tests/test_csrf.py` 只断言 200，新增字段不影响）。
        """
        data_source: dict[str, Any] = {}
        try:
            from client.services.data_source import DataSourceManager, _load_config
            from client.services.tdx_import_service import load_tdx_config

            mgr = DataSourceManager()
            now = time.strftime("%H:%M:%S")
            shared_cfg = _load_config().get("qmt_shared") or {}
            enabled = shared_cfg.get("enabled", True) is not False
            src = mgr.get_active()
            connected = bool(src.check_connection()) if enabled else False
            tdx_cfg = load_tdx_config()
            data_source = {
                "source": "qmt_shared",
                "connected": connected,
                "disabled": not enabled,
                "degraded": not connected,
                "reason": "" if connected else (
                    "qmt_shared 已手动停用" if not enabled
                    else "QMT 共享服务未就绪（确认 QMT 已挂载 qmt_shared_loader.py）"),
                "checked_at": now,
                "fallbacks": {"tdx": {
                    "enabled": tdx_cfg.enabled,
                    "available": (Path(tdx_cfg.tdx_path) / "vipdoc").is_dir(),
                    "detail_deferred": True,
                }},
            }
        except Exception as e:  # noqa: BLE001 — 健康端点自身绝不 500
            logger.warning("[健康] 读取数据源状态失败: %s", type(e).__name__)
            data_source = {"source": "", "connected": False, "disabled": False,
                           "degraded": True, "reason": "状态读取失败，请检查数据源配置与连接",
                           "checked_at": ""}

        return jsonify({
            "status": "ok",
            "python": sys.version,
            "data_source": data_source,
            "ai_analysis": ai_analysis,
        })

    # ── Agently 信息 ──
    @app.route("/api/agent/status")
    def agent_status() -> Response:
        from client.app.agent import get_agent, is_agent_ready
        ready = is_agent_ready()
        result = {"ready": ready, "framework": "Agently v4"}
        if ready:
            agent = get_agent()
            result["model"] = agent._active_model_key if hasattr(agent, '_active_model_key') else None
        return jsonify(result)

    return app


def _server_settings() -> dict[str, Any]:
    """读取本地服务配置。"""
    import yaml

    config = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8")) if SETTINGS_PATH.exists() else {}
    return (config or {}).get("server", {})


def _server_mode(settings: dict[str, Any]) -> str:
    """拒绝无法识别的启动模式，避免误启动写入服务。"""
    mode = settings.get("mode", "normal")
    if mode not in ("normal", "recovery_read_only"):
        raise ValueError("server.mode 必须是 normal 或 recovery_read_only")
    if (ROOT / "RECOVERY_ONLY").is_file() and mode != "recovery_read_only":
        raise ValueError("此产物只允许显式启动 recovery_read_only 模式")
    return mode


def _local_endpoints(settings: dict[str, Any] | None = None) -> tuple[str, int, int]:
    """读取并校验 Flask 和一键启动前端的回环监听配置。"""
    settings = _server_settings() if settings is None else settings
    host = settings.get("host", "127.0.0.1")
    port = settings.get("port", 5858)
    frontend_port = settings.get("frontend_port", 5173)
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("QTrader 本地服务只允许回环地址：127.0.0.1、::1 或 localhost")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("server.port 必须是 1 至 65535 的整数")
    if type(frontend_port) is not int or not 1 <= frontend_port <= 65535 or frontend_port == port:
        raise ValueError("server.frontend_port 必须是 1 至 65535 且不同于后端端口")
    return ("127.0.0.1" if host == "localhost" else host), port, frontend_port


def main() -> None:
    """校验本地监听配置后再初始化业务服务。"""
    settings = _server_settings()
    host, port, _ = _local_endpoints(settings)
    if _server_mode(settings) == "recovery_read_only":
        from client.app.recovery import create_recovery_app, recovery_data_dir

        app = create_recovery_app(recovery_data_dir())
        print(f"  QTrader 只读恢复 → http://{host}:{port}")
        app.run(host=host, port=port, debug=False, threaded=True)
        return

    from client.app.logging_setup import setup_logging

    # ── 初始化日志系统（最先执行，确保后续所有模块的 logger 生效） ──
    setup_logging()

    from client.infra.evidence_lifecycle import start_maintenance
    from client.infra.execution_evidence import capture_config

    start_maintenance(capture_config())

    # ── 初始化 Agently Agent ──
    from client.app.agent import get_agent
    agent = get_agent()
    agent_note = "Agently 就绪" if agent else "Agently 待配置（需设置 LLM_API_KEY）"

    # ── 数据源状态 ──
    from client.services.data_source import DataSourceManager
    active_source = DataSourceManager().active
    print(f"  数据源: {active_source}")

    # ── 启动心跳守护线程 ──
    _start_heartbeat()

    # ── 启动自检：收敛孤儿采集记录（须早于调度器启动，确保没有采集在跑）──
    # 上一个实例被强杀时，正在跑的采集不会写终态，历史表会留下 status=running 的
    # 永久"运行中"（前端与看板据此误报）。启动时统一收敛为 cancelled（幂等）。
    try:
        from client.services.task_history_storage import reconcile_orphan_runs

        n = reconcile_orphan_runs()
        if n:
            print(f"  孤儿采集记录清理: {n} 条 running → cancelled")
    except Exception as e:
        print(f"  孤儿采集记录清理失败（不影响主服务）: {e}")

    # ── 启动自检：刷新 A 股交易日历（定时任务的交易日判定）──
    # `TradingCalendar.refresh()` 此前**从未被生产代码调用**，`is_trading_day`
    # 长期退化为「工作日」判定 → 节假日仍触发采集。改为启动时后台刷新
    # （AkShare 官方日历，含未来交易日；不可用回落本地日K表）；后台线程避免阻塞启动。
    def _refresh_calendar() -> None:
        try:
            from client.services.trading_calendar import get_calendar

            ok = get_calendar().refresh()
            print(f"  交易日历刷新: {'成功' if ok else '失败（沿用工作日判定）'}")
        except Exception as e:
            print(f"  交易日历刷新失败（不影响主服务）: {e}")

    threading.Thread(target=_refresh_calendar, daemon=True, name="refresh-calendar").start()

    # ── 启动自检：持仓已偏离的交易计划自动作废（spec 28 §2.5）──
    # status 原本只能靠用户手动流转，实测 7 条计划全是 active（executed/cancelled 各 0）：
    # 用户清仓后这些"僵尸计划"仍被复盘、被盘中监控盯、被晨报当持仓计划列出。
    # 持仓接口不可用时 reconcile 内部会跳过，不会把接口抖动误判成清仓。
    try:
        from client.services.trade_plan import expire_trade_plans, reconcile_plan_status

        expired = expire_trade_plans()
        if expired:
            print(f"  交易计划到期: {expired} 份已标记过期")
        rec = reconcile_plan_status()
        if rec.get("cancelled_count"):
            codes = "、".join(c["stock_code"] for c in rec["cancelled"])
            print(f"  交易计划收敛: {rec['cancelled_count']} 份因持仓偏离自动作废（{codes}）")
        elif not rec.get("skipped"):
            print(f"  交易计划收敛: {rec['reason']}")
    except Exception as e:
        print(f"  交易计划迁移或状态更新失败: {e}")

    # ── 统一定时调度（spec 20）：采集 cron + 交易计划监控 + 缓存预热由 APScheduler 驱动 ──
    # 定时触发与手动触发共用 task_registry.run_task；心跳线程独立于调度器
    try:
        from client.services.task_scheduler import start_scheduler

        start_scheduler()
        print("  统一定时调度已启动（采集 cron + 交易计划监控 + 缓存预热，APScheduler）")
    except Exception as e:
        print(f"  统一定时调度启动失败: {e}")

    # ── 启动期维护：过期缓存清理 + 行情扫描预热线程 ──
    # 六轮 P1-1：`_prewarm_scan_cache()` 此前**全仓库无调用者**，导致
    #   ① 行情缓存预热线程从未启动 → 交易时段每次 TTL 过期都要由用户请求
    #      同步重算（实测 /market/limit-up-down 冷路径 20,172ms，热缓存 26ms）；
    #   ② 过期缓存清理也从未执行（该函数是它俩的唯一调用点）。
    # 现于启动时显式调用（start_scheduler 已幂等，重复调用无副作用）。
    try:
        _prewarm_scan_cache()
    except Exception as e:
        print(f"  启动期缓存维护失败（不影响主服务）: {e}")

    app = create_app()
    # Flask/Compress 初始化会重置根 logger handlers，需重新挂载
    setup_logging(force=True)
    from client.tools.mcp_runtime import start_discovery

    start_discovery()
    print(f"  QTrader 启动 → http://{host}:{port}")

    # 先部署催化剂来源字段，后续库存检查只读。
    try:
        from client.services.catalyst_storage import ensure_catalyst_table

        ensure_catalyst_table()
    except Exception as e:
        logger.error("催化剂库表更新失败：%s", e)

    # ── 启动自检：数据补充告警（spec 46）──
    # 软件关闭期间错过的定时采集不会自动补跑，启动时只读检测数据缺口。
    try:
        from client.services.data_gap_alert import startup_gap_report

        startup_gap_report()
    except Exception as e:
        print(f"  数据补充自检失败（不影响主服务）: {e}")

    # ── 启动期系统体检（spec 53）──
    # 逐项探测 MySQL/QMT/数据源/调度器/数据新鲜度/告警积压/LLM/日志/WS；
    # 结论只写日志和启动窗口，不自动推送飞书。永不抛异常。
    try:
        from client.services.system_health import startup_health_report

        hr = startup_health_report()
        print(f"  系统体检: 总体={hr.get('overall')} "
              f"{' '.join(f'{k}={v}' for k, v in (hr.get('summary') or {}).items())}")
    except Exception as e:
        print(f"  系统体检失败（不影响主服务）: {e}")
    print(f"  账户 API     → http://{host}:{port}/api/local/account/asset")
    print(f"  设置 API     → http://{host}:{port}/api/local/settings/data-source")
    print(f"  连接状态     → http://{host}:{port}/api/local/account/health")
    print(f"  AI 状态      → http://{host}:{port}/api/agent/status")
    print(f"  {agent_note}")
    print(f"  按 Ctrl+C 停止")
    # threaded=True：请求多线程并发处理，行情页并行请求不被串行阻塞（扫描类接口耗时 1~9s）
    # passthrough_errors=True：禁用错误响应缓冲，确保SSE流式响应立即发送
    app.run(host=host, port=port, debug=False, threaded=True, passthrough_errors=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-config"]:
        import json

        settings = _server_settings()
        host, port, frontend_port = _local_endpoints(settings)
        mode = _server_mode(settings)
        if mode == "recovery_read_only":
            from client.app.recovery import recovery_data_dir

            recovery_data_dir()
        print(json.dumps({"host": host, "port": port, "frontend_port": frontend_port, "mode": mode}))
    else:
        main()
