"""盘后复盘 API（Spec 55、61、112）。

统一归档：
- GET  /api/local/review/report?date=YYYY-MM-DD  只读该日归档
- GET  /api/local/review/report/dates            已生成的归档日
- POST /api/local/review/report/run?date=        首次归档或返回独立预览

计划层（spec 55）：
- POST /api/local/review/run?date=YYYY-MM-DD  保留旧结构，预览计划、市场及个股
- GET  /api/local/review/recent?limit=20      最近复盘记录（交易计划页卡片行用）
- GET  /api/local/review/list?date=&verdict=  某日复盘明细（独立页面用）
- GET  /api/local/review/dates?limit=30       有复盘的交易日 + 四态计数（日期切换/趋势）

市场层（spec 61 Phase 1 大盘 + 板块）：
- GET  /api/local/review/market?date=         读某日大盘+板块复盘（缺省最新）
- POST /api/local/review/market/run?date=&narrate=  预览市场层
- GET  /api/local/review/market/dates?limit=  有复盘日 + tone
"""
import logging
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from flask import Blueprint, Response, jsonify, request

from client.infra import execution_evidence as observe

logger = logging.getLogger(__name__)

review_bp = Blueprint("review", __name__)


@review_bp.errorhandler(observe.EvidenceError)
def _evidence_failed(error: observe.EvidenceError) -> tuple[Response, int]:
    """返回复盘证据故障及可核对的已提交写入。"""
    return jsonify({"code": 503, "msg": "复盘执行证据保存失败", "data": {
        "error_kind": observe.PERSIST_FAILURE, "trace_id": error.trace_id, "business_effects": error.effects,
    }}), 503


def _review_response(entrypoint: str, day: str | None, narrate: bool,
                     produce: Callable[[], dict[str, Any]]) -> Response:
    """用请求对应的执行关联各复盘阶段和实际响应正文。"""
    with observe.execution(entrypoint) as run:
        with observe.span("report", entrypoint, inputs={"date": day, "narrate": narrate},
                          label="review_request") as review:
            data = produce()
            assert review is not None
            review.finish(data, label="review_response_prepared")
        if data.get("error"):
            run.finish(status="failed", outcome="partial" if run.has_committed_effect() else "failed",
                       error_code="review_incomplete")
        elif data.get("status") in {"waiting", "unavailable"}:
            run.finish(status="succeeded", outcome="no_data", error_code="report_data_unavailable")
        response = jsonify({"code": 200, "data": data})
        response.headers["X-QTrader-Trace-Id"] = run.trace_id
        return response


def _report_day() -> date:
    """从用户选择的规范日期取得归档键。"""
    from client.services.report_dates import BEIJING

    value = request.args.get("date")
    if value is None:
        return datetime.now(BEIJING).date()
    result = date.fromisoformat(value)
    if str(result) != value:
        raise ValueError("复盘日期应为 YYYY-MM-DD")
    return result


@review_bp.get("/report")
def review_report() -> Response:
    """只读所选日期的公开归档或已核验的同日分项。"""
    from client.services.report_review import read_post_market_review

    try:
        data = read_post_market_review(trade_date=request.args.get("date", ""), full=True)
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400
    return jsonify({"code": 200, "data": data})


@review_bp.get("/report/dates")
def report_dates() -> Response:
    """列出按日冻结的公开市场复盘。"""
    from client.services.report_review_archive import review_archive_dates

    return jsonify({"code": 200, "data": {"dates": review_archive_dates(30)}})


@review_bp.post("/report/run")
def review_report_run() -> Response:
    """按正式或历史模式生成已收盘的复盘，存在归档时只返回预览。"""
    from client.services.report_review import generate_review_report

    try:
        day = _report_day()
        return _review_response("review.report", str(day), False, lambda: generate_review_report(day))
    except ValueError as error:
        return jsonify({"code": 400, "msg": str(error)}), 400


def _run_market_review(day: str | None, narrate: bool = False) -> dict[str, Any]:
    """市场复盘（spec 61）；**任何异常都降级为带 error 的字典**，不阻断计划复盘"""
    try:
        from client.services.market_review import review_market_day

        return review_market_day(day, save=False, narrate=narrate)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001 — 计划复盘不能因为市场复盘挂掉而失败
        logger.warning("[review] 大盘/板块复盘失败（降级）: %s", e)
        return {"error": str(e), "date": day}


def _run_stock_review(day: str | None, narrate: bool = False,
                      plan_review: dict[str, Any] | None = None) -> dict[str, Any]:
    """个股日K×分时复盘（spec 61 Phase 2）；异常同样降级不阻断"""
    try:
        from client.services.stock_review import review_stock_day

        return review_stock_day(day, save=False, narrate=narrate, plan_review=plan_review)
    except observe.EvidenceError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[review] 个股复盘失败（降级）: %s", e)
        return {"error": str(e), "date": day, "items": [], "warnings": []}


@review_bp.route("/run", methods=["POST"])
def review_run() -> Response:
    """按所选日期和实际生效版本复盘市场、个股与交易计划。"""
    day = (request.args.get("date") or "").strip() or None
    narrate = (request.args.get("narrate") or "").strip() in ("1", "true", "yes")
    return _review_response("review.run", day, narrate, lambda: _review_all_sections(day, narrate))


def _review_all_sections(day: str | None, narrate: bool) -> dict[str, Any]:
    """生成计划复盘，再将其结果交给市场和个股复盘。"""
    from client.services.plan_review import review_day

    data = review_day(day, save=False)
    data["plans_cancelled"] = 0
    if "error" in data:
        logger.info("[review] 复盘未完成: %s", data["error"])
        return data
    target = data.get("date") or day
    data["market"] = _run_market_review(target, narrate=narrate)
    data["stocks"] = _run_stock_review(target, narrate=narrate, plan_review=data)
    logger.info("[review] %s 复盘 %s 条（入库 %s）：%s｜大盘 %s（%s）｜个股 %s 只",
                data["date"], data["reviewed"], data["saved"], data["by_verdict"],
                data["market"].get("tone"), data["market"].get("date"), data["stocks"].get("reviewed"))
    return data


@review_bp.route("/recent", methods=["GET"])
def review_recent() -> Response:
    """最近复盘记录"""
    from client.services.plan_review import recent_reviews

    try:
        limit = int(request.args.get("limit", 20))
    except ValueError:
        limit = 20
    return jsonify({"code": 200, "data": {"reviews": recent_reviews(limit)}})


@review_bp.route("/list", methods=["GET"])
def review_list() -> Response:
    """某日复盘明细（spec 55 §2.6）；`date` 缺省取库内最新复盘日"""
    from client.services.plan_review import VERDICT_LABEL, list_reviews

    day = (request.args.get("date") or "").strip() or None
    verdict = (request.args.get("verdict") or "").strip() or None
    if verdict and verdict not in VERDICT_LABEL:
        return jsonify({"code": 400, "msg":
                        f"verdict 必须为 {'/'.join(VERDICT_LABEL)}"}), 400
    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200
    result = list_reviews(day, verdict=verdict, limit=limit)
    if day and not result.get("total"):
        from client.services.report_review_archive import read_legacy_plan_layer

        try:
            legacy = read_legacy_plan_layer(date.fromisoformat(day))
        except ValueError as error:
            return jsonify({"code": 400, "msg": str(error)}), 400
        if legacy:
            all_items = legacy["items"]
            items = [item for item in all_items if not verdict or item["verdict"] == verdict][:max(1, min(limit, 1000))]
            result = {**legacy, "items": items, "total": len(all_items), "filtered": len(items), "verdict_filter": verdict}
    return jsonify({"code": 200, "data": result})


@review_bp.route("/dates", methods=["GET"])
def review_dates() -> Response:
    """有复盘的交易日 + 四态计数（日期切换与历史趋势）"""
    from client.services.plan_review import review_dates as _dates

    try:
        limit = int(request.args.get("limit", 30))
    except ValueError:
        limit = 30
    return jsonify({"code": 200, "data": {"dates": _dates(limit)}})


# ── 大盘 + 板块复盘（spec 61 Phase 1） ─────────────────────────


@review_bp.route("/market", methods=["GET"])
def review_market() -> Response:
    """读某日大盘+板块复盘；`date` 缺省取库内最新复盘日；无数据返回空结构（不报错）"""
    from client.services.market_review import get_market_review

    day = (request.args.get("date") or "").strip() or None
    return jsonify({"code": 200, "data": get_market_review(day)})


@review_bp.route("/market/run", methods=["POST"])
def review_market_run() -> Response:
    """沿用旧版单层预览格式，正式归档从 report/run 入口写入。"""
    from client.services.market_review import review_market_day

    day = (request.args.get("date") or "").strip() or None
    narrate = (request.args.get("narrate") or "").strip() in ("1", "true", "yes")
    return _review_response("review.market", day, narrate, lambda: review_market_day(day, save=False, narrate=narrate))


@review_bp.route("/market/dates", methods=["GET"])
def review_market_dates() -> Response:
    """有复盘日 + tone（日期切换 / 历史趋势）"""
    from client.services.market_review import market_review_dates

    try:
        limit = int(request.args.get("limit", 30))
    except ValueError:
        limit = 30
    return jsonify({"code": 200, "data": {"dates": market_review_dates(limit)}})


# ── 个股「日K × 分时」复盘（spec 61 Phase 2） ─────────────────


@review_bp.route("/stocks", methods=["GET"])
def review_stocks() -> Response:
    """读某日个股复盘（`date` 缺省取库内最新；无数据返回空结构）"""
    from client.services.stock_review import get_stock_reviews

    day = (request.args.get("date") or "").strip() or None
    return jsonify({"code": 200, "data": get_stock_reviews(day)})


@review_bp.route("/stocks/run", methods=["POST"])
def review_stocks_run() -> Response:
    """预览旧版个股复盘，历史归档由统一的 report/run 入口保存。"""
    from client.services.stock_review import review_stock_day

    day = (request.args.get("date") or "").strip() or None
    narrate = (request.args.get("narrate") or "").strip() in ("1", "true", "yes")
    return _review_response("review.stocks", day, narrate, lambda: review_stock_day(day, save=False, narrate=narrate))
