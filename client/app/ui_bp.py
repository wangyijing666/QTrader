"""
静态页面路由 — 旧版模板路由（过渡期保留）
"""
from pathlib import Path
from flask import Blueprint, redirect, jsonify, Response

ROOT = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = ROOT / "client" / "static"

ui_bp = Blueprint("ui", __name__)


@ui_bp.route("/dashboard")
def dashboard() -> Response:
    """旧版数据看板 — 已由 Vue SPA 替代"""
    return redirect("/")


@ui_bp.route("/holdings")
def holdings() -> Response:
    """旧版持仓页 — 已由 Vue SPA 替代"""
    return redirect("/")
