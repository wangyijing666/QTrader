"""
设置 API — /api/local/settings/*
"""
from contextlib import nullcontext
import hmac
from pathlib import Path
import secrets
from threading import TIMEOUT_MAX, Lock
from typing import Any, Dict
import yaml
from flask import Blueprint, Response, after_this_request, current_app, jsonify, request

from client.services.app_config import mask_secret as _mask

settings_bp = Blueprint("settings", __name__)


@settings_bp.route("/rotation-concepts", methods=["GET", "PUT"])
def rotation_concepts() -> Response | tuple[Response, int]:
    """读取公共概念池，或保存下一实际交易日的名单。"""
    from datetime import datetime
    from client.services.market_read_budget import MarketReadError
    from client.services.report_dates import BEIJING
    from client.services.sector_rotation_pool import PoolConflict, pool_settings, save_pool
    from client.services.trading_calendar import get_calendar

    try:
        if request.method == "GET":
            state = pool_settings(datetime.now(BEIJING).date(), get_calendar().verified_days())
        else:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise ValueError("需要概念名单和编辑版本")
            state = save_pool(body.get("codes"), body.get("effective_date"), body.get("revision"))
    except PoolConflict as exc:
        return jsonify(code=409, msg=str(exc)), 409
    except MarketReadError as exc:
        return jsonify(code=503, msg=f"东方财富概念目录不可用（{exc.reason}）"), 503
    except ValueError as exc:
        return jsonify(code=400, msg=str(exc)), 400
    return jsonify(code=200, data=state)


@settings_bp.get("/rotation-concepts/directory")
def rotation_concept_directory() -> Response | tuple[Response, int]:
    """按需读取已验证身份的概念候选，保留同名项的独立代码。"""
    from client.services.market_read_budget import MarketReadError
    from client.services.sector_rotation_fund_source import board_directory

    try:
        rows = board_directory("concept").values()
    except MarketReadError as exc:
        return jsonify(code=503, msg=f"东方财富概念目录不可用（{exc.reason}）"), 503
    return jsonify(code=200, data=[{"code": row["code"], "name": row["name"]} for row in rows])

ROOT = Path(__file__).resolve().parent.parent.parent
SETTINGS_PATH = ROOT / "client" / "settings.yaml"


def _load_config() -> Dict[str, Any]:
    """加载 settings.yaml"""
    if SETTINGS_PATH.exists():
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _save_config(config: Dict[str, Any]) -> None:
    """原子写入 settings.yaml"""
    tmp = SETTINGS_PATH.with_suffix(".yaml.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
    tmp.replace(SETTINGS_PATH)
    # 失效 app_config 的进程级配置缓存：否则 trade.max_order_qty / 费率 等
    # 使用 app_config 读取的模块在运行期内看不到本次修改（要重启才生效）。
    try:
        from client.services.app_config import reset_cache
        reset_cache()
    except Exception:  # noqa: BLE001 — 缓存失效失败不影响写入结果
        pass
    try:
        from client.services.data_source import reset_config_cache
        reset_config_cache()
    except Exception:  # noqa: BLE001 — 缓存失效失败不影响写入结果
        pass


def _keep_secret(incoming: Any, existing: Any) -> bool:
    """判断本次提交是否"未修改该凭据"（应保留库中已存值）

    契约：GET 只回**脱敏值**，PUT 收到空值或与脱敏值相同的值 = 用户没改它。
    这样"读出来直接存回"的前端不会把脱敏串写进配置（那会**清掉真实凭据**），
    也不需要前端做任何特殊处理。
    """
    val = str(incoming if incoming is not None else "").strip()
    if not val:
        return True
    return val == _mask(existing)


@settings_bp.get("/mcp")
def get_mcp_status() -> Response:
    """返回 MCP 服务状态，不暴露传输配置或凭据。"""
    from client.tools.mcp_runtime import get_status

    return jsonify({"code": 200, "data": get_status()})


@settings_bp.post("/mcp/retry")
def retry_mcp_server() -> tuple[Response, int]:
    """排队重试一个已启用的 MCP 服务。"""
    from client.tools.mcp_runtime import retry_server

    body = request.get_json(silent=True)
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not name.strip():
        return jsonify({"code": 400, "message": "需要指定 MCP 服务名称"}), 400
    state = retry_server(name)
    if state is None:
        return jsonify({"code": 404, "message": "此 MCP 服务未启用或不存在"}), 404
    if state["status"] == "failed":
        return jsonify({"code": 503, "message": state["message"]}), 503
    return jsonify({"code": 202, "data": state}), 202


# ── 数据源配置（qmt_shared） ─────────────────────

_AVAILABLE_SOURCES = ("qmt_shared",)
_SETTINGS_WRITE_LOCK = Lock()
_REVISION_KEY = secrets.token_bytes(32)

#: 允许通过设置接口修改的字段。`data_path` / `strategy_path` / 共享内存名
#: 只能在 settings.yaml 中维护（防止接口被滥用后读取/移动任意文件）。
_WRITABLE_SHARED_FIELDS = frozenset({
    "enabled", "auto_inject", "account_id", "account_type", "request_timeout",
})


def _normalize_active(value: Any) -> str:
    return value if value in _AVAILABLE_SOURCES else "qmt_shared"


def _source_revision(source: dict[str, Any]) -> str:
    """只按数据源段核对版本。进程内随机密钥避免暴露可离线猜测账号的摘要。"""
    content = yaml.safe_dump(source, sort_keys=True).encode("utf-8")
    return hmac.digest(_REVISION_KEY, content, "sha256").hex()


def _source_conflict() -> tuple[Response, int]:
    """禁止把旧版本或不匹配的脱敏账号存回配置。"""
    return jsonify({
        "code": 409, "msg": "数据源设置已变化或账号为脱敏值，请重新读取并核对后再保存。",
        "data": {"reason_code": "data_source_revision_conflict", "configuration_saved": False},
    }), 409


@settings_bp.route("/data-source", methods=["GET"])
def get_data_source() -> Response:
    """读取数据源配置 GET /api/local/settings/data-source

    **凭据只回脱敏值**（六轮 A-C1）：本端点无鉴权，明文返回桥接 token 与
    资金账号等于把"能直接下单的凭据"暴露给任何能访问本机的进程/页面
    （DNS rebinding 与本机脚本即可读取）。配合 PUT 的"脱敏值/空值 = 不修改"
    语义，读写往返不会破坏配置。
    """
    from client.app.account_api import account_source_revision

    cfg = _load_config()
    ds = cfg.get("data_source", {})
    qmt_shared_cfg = ds.get("qmt_shared", {})
    shared_account = qmt_shared_cfg.get("account_id", "")
    response = jsonify({
        "code": 200,
        "data": {
            "revision": _source_revision(ds),
            # 已保存的配置可能尚未应用到当前进程，和 QMT 是否在线独立判断。
            "reload_pending": account_source_revision() is None,
            "active": _normalize_active(ds.get("active")),
            "available": list(_AVAILABLE_SOURCES),
            "qmt_shared": {
                "enabled": qmt_shared_cfg.get("enabled", True) is not False,
                "auto_inject": qmt_shared_cfg.get("auto_inject", True) is not False,
                "loader_memory": qmt_shared_cfg.get(
                    "loader_memory", "SentinelQmtLoaderV1"),
                "request_memory": qmt_shared_cfg.get(
                    "request_memory", "QmtPickerReqV1"),
                "result_memory": qmt_shared_cfg.get(
                    "result_memory", "QmtPickerResV1"),
                "data_path": qmt_shared_cfg.get(
                    "data_path", "client/logs/qmt_shared_data.jsonl"),
                "request_timeout": qmt_shared_cfg.get("request_timeout", 15),
                "account_type": qmt_shared_cfg.get("account_type", "STOCK"),
                "account_id": _mask(shared_account),
                "account_id_set": bool(shared_account),
            },
        },
    })
    response.cache_control.no_store = True
    return response


@settings_bp.route("/data-source", methods=["PUT"])
def update_data_source() -> Response | tuple[Response, int]:
    """更新数据源配置 PUT /api/local/settings/data-source

    编辑时携带 GET 返回的 revision，旧客户端仍可增量更新。空对象仅重建连接。
    空值或当前脱敏账号保留原值，其他含星号的账号按冲突拒绝。
    """
    with _SETTINGS_WRITE_LOCK:
        return _apply_data_source()


def _notify_account_reload(response: Response) -> Response:
    """重建成功或失败都通知全部页面清除旧数据，发送时已释放设置和计划锁。"""
    try:
        from client.services.market_ws import broadcast
        broadcast({"topic": "account_changed", "type": "invalidate"})
    except Exception:
        current_app.logger.warning("账户失效通知发送失败，页面需要在下一次读取时核对版本。")
    return response


def _apply_data_source() -> Response | tuple[Response, int]:
    """同一次设置更新串行核对原账户、保存配置、重建数据源和失效缓存。"""
    from client.app.account_api import reloading_account_source
    from client.services.trade_plan import (
        PlanAccountBusy, PlanAccountCheckUnavailable, changing_plan_account,
        plan_account_needs_reload, plan_account_saved,
    )

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"code": 400, "msg": "数据源设置必须是对象"}), 400
    cfg = _load_config()
    cfg.setdefault("data_source", {})
    revision = _source_revision(cfg["data_source"])
    if "revision" in body and body["revision"] != revision:
        return _source_conflict()
    current_active = _normalize_active(cfg["data_source"].get("active"))

    requested = body.get("active")
    if requested is not None and requested not in _AVAILABLE_SOURCES:
        return jsonify({"code": 400, "msg": f"未知数据源: {requested}"})
    active = _normalize_active(requested) if requested else current_active
    cfg["data_source"]["active"] = active

    account_changed = False
    if "qmt_shared" in body:
        incoming = body["qmt_shared"]
        if not isinstance(incoming, dict):
            return jsonify({"code": 400, "msg": "qmt_shared 必须是对象"}), 400
        for key in ("enabled", "auto_inject"):
            if key in incoming and not isinstance(incoming.get(key), bool):
                return jsonify({"code": 400, "msg": f"qmt_shared.{key} 必须是布尔值"}), 400
        dropped = sorted(set(incoming) - _WRITABLE_SHARED_FIELDS)
        if dropped:
            import logging
            logging.getLogger(__name__).warning("忽略只读数据源字段: %s", dropped)
            incoming = {k: v for k, v in incoming.items()
                        if k in _WRITABLE_SHARED_FIELDS}
        cfg["data_source"].setdefault("qmt_shared", {})
        current = cfg["data_source"]["qmt_shared"]
        if "account_id" in incoming and _keep_secret(
                incoming.get("account_id"), current.get("account_id")):
            incoming = {k: v for k, v in incoming.items() if k != "account_id"}
        if "request_timeout" in incoming:
            timeout = incoming["request_timeout"]
            if type(timeout) not in (int, float) or not 0 < timeout <= TIMEOUT_MAX:
                return jsonify({"code": 400, "msg": "请求超时必须是有效的正数秒数"}), 400
        for key in ("account_id", "account_type"):
            if key in incoming:
                if not isinstance(incoming[key], str):
                    return jsonify({"code": 400, "msg": f"qmt_shared.{key} 必须是文本"}), 400
                incoming[key] = incoming[key].strip()
        if "*" in incoming.get("account_id", ""):
            return _source_conflict()
        if "account_type" in incoming:
            if not incoming["account_type"]:
                return jsonify({"code": 400, "msg": "账户类型不能为空"}), 400
            incoming["account_type"] = incoming["account_type"].upper()
        account_changed = (
            "account_id" in incoming and incoming["account_id"] != str(current.get("account_id") or "").strip()
            or "account_type" in incoming
            and incoming["account_type"] != str(current.get("account_type") or "STOCK").strip().upper()
        )
        cfg["data_source"]["qmt_shared"].update(incoming)

    saved = False
    changing = account_changed or plan_account_needs_reload()
    try:
        from client.services.data_source import DataSourceManager
        import time
        guard = changing_plan_account() if changing else nullcontext()
        with guard as boundary:
            if account_changed:
                cfg["data_source"]["plan_alert_boundary"] = boundary
            if body.keys() - {"revision"}:
                revision = _source_revision(cfg["data_source"])
                _save_config(cfg)
            saved = True
            after_this_request(_notify_account_reload)
            with reloading_account_source():
                if changing:
                    from client.services.plan_monitor import get_monitor
                    plan_account_saved()
                    get_monitor().reset_account()
                mgr = DataSourceManager()
                mgr.switch(active)
                # 停用时绝不探测；启用时才立即检查一次
                enabled = cfg.get("data_source", {}).get(active, {}).get("enabled", True) is not False
                src = mgr.get_active()
                ok = src.ensure_connected() if enabled else False
        try:
            from client.app.heartbeat_state import heartbeat_status as _heartbeat_status
            _heartbeat_status["connected"] = ok
            _heartbeat_status["disabled"] = not enabled
            _heartbeat_status["source"] = mgr.active
            _heartbeat_status["account_id"] = _mask(getattr(src, '_account_id', ''))
            _heartbeat_status["last_check"] = time.strftime("%H:%M:%S")
            _heartbeat_status["error"] = (
                "数据源已手动停用" if not enabled
                else ("" if ok else f"{mgr.active} 连接失败")
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("心跳状态同步跳过（非服务环境）: %s", e)  # 非服务环境（测试等）跳过心跳状态同步

        return jsonify({
            "code": 200,
            "msg": "数据源已手动停用" if not enabled else f"数据源配置已更新（{active}）",
            "data": {"active": active, "connected": ok, "disabled": not enabled,
                     "account_changed": changing, "revision": revision},
        })
    except PlanAccountBusy as exc:
        return jsonify({"code": 409, "msg": str(exc), "data": {"reason_code": "plan_account_in_use"}}), 409
    except PlanAccountCheckUnavailable as exc:
        return jsonify({"code": 503, "msg": str(exc),
                        "data": {"reason_code": "plan_account_check_unavailable"}}), 503
    except Exception:
        return jsonify({
            "code": 500,
            "msg": ("配置已保存，但数据源重建失败，请重新应用设置。" if saved
                    else "数据源配置保存失败，请检查设置文件后重试。"),
            "data": {"reason_code": "data_source_reload_failed" if saved else "data_source_save_failed",
                     "configuration_saved": saved, "account_changed": saved and changing},
        })


# ── 模型与成本（页面配置，写入 settings.yaml）──────────────────

import re  # noqa: E402  （仅本段使用）

_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_PRICE_FIELDS = (
    "input_cache_hit_per_1m",
    "input_cache_miss_per_1m",
    "output_per_1m",
    "input_per_1k",
    "output_per_1k",
)


def _valid_clock(value: Any) -> bool:
    match = _CLOCK_RE.match(str(value or "").strip())
    if not match:
        return False
    hour, minute = int(match.group(1)), int(match.group(2))
    return 0 <= hour <= 23 and 0 <= minute <= 59


def _non_negative_price(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是非负数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} 必须是非负数字")
    if number < 0 or number != number or number == float("inf"):
        raise ValueError(f"{label} 必须是非负数字")
    return number


def _normalize_price_block(block: dict, model_name: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for field in _PRICE_FIELDS:
        if field in block:
            out[field] = _non_negative_price(
                block.get(field), f"{model_name}.{field}")
    return out


def _normalize_pricing(raw: Any) -> Dict[str, Any]:
    """校验并归一化页面提交的 pricing；非法值抛 ValueError"""
    if not isinstance(raw, dict):
        raise ValueError("pricing 必须是对象")
    normalized: Dict[str, Any] = {}
    for raw_name, raw_entry in raw.items():
        name = str(raw_name).strip()
        if not name:
            raise ValueError("模型名不能为空")
        if not isinstance(raw_entry, dict):
            raise ValueError(f"{name}: 配置必须是对象")

        entry: Dict[str, Any] = {}
        if "timezone" in raw_entry:
            entry["timezone"] = str(raw_entry.get("timezone") or "Asia/Shanghai")
        if "peak_days" in raw_entry:
            days = raw_entry.get("peak_days")
            if not isinstance(days, list):
                raise ValueError(f"{name}.peak_days 必须是数组")
            parsed_days: list[int] = []
            for day in days:
                try:
                    value = int(day)
                except (TypeError, ValueError):
                    raise ValueError(f"{name}.peak_days 必须是 0-6 的整数")
                if not 0 <= value <= 6:
                    raise ValueError(f"{name}.peak_days 必须是 0-6 的整数")
                parsed_days.append(value)
            entry["peak_days"] = sorted(set(parsed_days))

        if "peak_periods" in raw_entry:
            periods = raw_entry.get("peak_periods")
            if not isinstance(periods, list):
                raise ValueError(f"{name}.peak_periods 必须是数组")
            parsed_periods: list[dict] = []
            for period in periods:
                if not isinstance(period, dict):
                    raise ValueError(f"{name}.peak_periods 元素必须是对象")
                start = str(period.get("start") or "").strip()
                end = str(period.get("end") or "").strip()
                if not _valid_clock(start) or not _valid_clock(end):
                    raise ValueError(f"{name}.peak_periods 时间必须是 HH:MM")
                if start == end:
                    raise ValueError(f"{name}.peak_periods 起止时间不能相同")
                parsed_periods.append({"start": start, "end": end})
            entry["peak_periods"] = parsed_periods

        if "holidays" in raw_entry:
            holidays = raw_entry.get("holidays")
            if not isinstance(holidays, list):
                raise ValueError(f"{name}.holidays 必须是数组")
            entry["holidays"] = [str(item) for item in holidays]

        if "peak" in raw_entry or "off_peak" in raw_entry:
            for block_name in ("peak", "off_peak"):
                if block_name not in raw_entry:
                    continue
                block = raw_entry.get(block_name)
                if not isinstance(block, dict):
                    raise ValueError(f"{name}.{block_name} 必须是对象")
                entry[block_name] = _normalize_price_block(block, name)
        else:
            entry.update(_normalize_price_block(raw_entry, name))

        normalized[name] = entry
    return normalized


def _model_pricing_payload(cfg: Dict[str, Any], *,
                           restart_required: bool = False) -> Dict[str, Any]:
    model_cfg = cfg.get("model", {}) or {}
    api_key = str(model_cfg.get("api_key") or "")
    return {
        "model": {
            "provider": model_cfg.get("provider", ""),
            "base_url": model_cfg.get("base_url", ""),
            "model_name": model_cfg.get("model_name", ""),
            "api_key": _mask(api_key),
            "api_key_set": bool(api_key),
        },
        "pricing_currency": "CNY",
        "currency_options": ["CNY"],
        "pricing": model_cfg.get("pricing") or {},
        "restart_required": restart_required,
    }


@settings_bp.route("/model-pricing", methods=["GET"])
def get_model_pricing() -> Response:
    """读取模型本体与价格表（API Key 只回脱敏值）"""
    cfg = _load_config()
    return jsonify({"code": 200, "data": _model_pricing_payload(cfg)})


# ── 模型清单与价格自动获取（spec 102）────────────────────────
#
# 两个只读端点，都用**已保存**的 base_url / api_key 去问外部服务：
#   - /models          → 上游 OpenAI 兼容 `/models`（只给 id，列表的唯一真源）
#   - /models/pricing  → models.dev registry（有价格，但单位是美元，换算成 CNY）
#
# 语义约定：外部失败一律 `code=200` + `data.ok=false` + `reason`。
# 这不是服务器错误，而是「这次没获取到」，前端原样展示并回退手填。

@settings_bp.route("/models", methods=["GET"])
def list_available_models() -> Response:
    """代理上游模型列表 GET /api/local/settings/models

    响应**不含** API Key（即便上游回显也不透传）。
    """
    from client.services.model_catalog import list_upstream_models

    cfg = _load_config()
    model_cfg = cfg.get("model", {}) or {}
    result = list_upstream_models(str(model_cfg.get("base_url") or ""),
                                  str(model_cfg.get("api_key") or ""))
    return jsonify({"code": 200, "data": {
        "ok": result.ok,
        "models": result.models,
        "reason": result.reason,
    }})


@settings_bp.route("/models/pricing", methods=["GET"])
def list_model_prices() -> Response:
    """registry 价格换算成 CNY 统一价条目 GET /api/local/settings/models/pricing?rate=

    `rate` 为 USD→CNY 汇率，非法或缺失时回落默认值。
    """
    from client.services.model_catalog import (
        DEFAULT_USD_CNY_RATE,
        build_pricing_entry,
        fetch_registry_prices,
    )

    raw_rate = request.args.get("rate")
    rate = DEFAULT_USD_CNY_RATE
    if raw_rate not in (None, ""):
        try:
            parsed = float(raw_rate)
            if parsed > 0 and parsed == parsed:  # 排除 NaN
                rate = parsed
        except (TypeError, ValueError):
            pass

    registry = fetch_registry_prices()
    models = {name: build_pricing_entry(price, rate)
              for name, price in (registry.models or {}).items()}
    return jsonify({"code": 200, "data": {
        "ok": registry.ok,
        "currency": "CNY",
        "source_currency": "USD",
        "rate": rate,
        "models": models,
        "reason": registry.reason,
    }})


@settings_bp.route("/model-pricing", methods=["PUT"])
def update_model_pricing() -> Response | tuple[Response, int]:
    """更新模型本体与价格表；价格立即生效，模型本体需重启后端"""
    with _SETTINGS_WRITE_LOCK:
        return _apply_model_pricing()


def _apply_model_pricing() -> Response | tuple[Response, int]:
    """与账户设置共用文件写锁，读取最新配置后仅更新模型字段。"""
    body = request.get_json(silent=True) or {}
    cfg = _load_config()
    old_model = dict(cfg.get("model", {}) or {})
    cfg.setdefault("model", {})
    current = cfg["model"]

    incoming_model = body.get("model")
    if incoming_model is not None and not isinstance(incoming_model, dict):
        return jsonify({"code": 400, "msg": "model 必须是对象"}), 400

    if isinstance(incoming_model, dict):
        for key in ("provider", "base_url", "model_name"):
            if key not in incoming_model:
                continue
            value = str(incoming_model.get(key) or "").strip()
            if key == "model_name" and not value:
                return jsonify({"code": 400, "msg": "model_name 不能为空"}), 400
            if key == "base_url" and value and not value.startswith(("http://", "https://")):
                return jsonify({"code": 400, "msg": "base_url 必须以 http:// 或 https:// 开头"}), 400
            current[key] = value
        if "api_key" in incoming_model:
            value = str(incoming_model.get("api_key") or "")
            if not _keep_secret(value, current.get("api_key")):
                current["api_key"] = value

    currency = str(body.get("pricing_currency") or "CNY").strip().upper()
    if currency != "CNY":
        return jsonify({"code": 400, "msg": "货币统一为 CNY"}), 400
    current["pricing_currency"] = "CNY"

    if "pricing" in body:
        try:
            current["pricing"] = _normalize_pricing(body.get("pricing"))
        except ValueError as e:
            return jsonify({"code": 400, "msg": str(e)}), 400

    # 模型本体变化需要重启（agent 单例在进程内缓存）
    restart_required = any(
        str(old_model.get(key) or "") != str(current.get(key) or "")
        for key in ("provider", "base_url", "model_name", "api_key")
    )

    _save_config(cfg)

    # 价格无需重启：llm_cost.load_pricing 每次查询重新读盘
    try:
        from client.services import llm_cost

        llm_cost.load_pricing()
    except Exception:  # noqa: BLE001 — 校验已通过，读盘失败不影响保存
        pass

    return jsonify({
        "code": 200,
        "msg": "已保存；价格刷新看板生效，模型本体需重启后端",
        "data": _model_pricing_payload(cfg, restart_required=restart_required),
    })
