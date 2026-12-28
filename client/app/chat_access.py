"""绑定 Web 身份、当前唯一的 QMT 账户授权与会话所有权。"""
from __future__ import annotations

from collections.abc import Generator, Iterator
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
import secrets
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request
from itsdangerous import URLSafeTimedSerializer
from pymysql.err import IntegrityError
from werkzeug.security import check_password_hash

from client.services.app_config import checked_section as section


def _key(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Identity:
    """主体只能访问自己的会话，账户查询和计划写入分别授权。"""

    key: str
    account: bool
    plans: bool
    operator: bool = False


LOCAL = Identity(_key(os.path.normcase(str((Path.home() / ".qtrader/users/default").resolve()))), True, True, True)
active: ContextVar[Identity] = ContextVar("qtrader_chat_identity", default=LOCAL)
_bridge_secret = secrets.token_urlsafe(48)


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(os.environ.get("QTRADER_BRIDGE_SECRET") or _bridge_secret, salt="qtrader-feishu-chat-v1")


def _digest(body: Any) -> str:
    return _key(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def sign_feishu(body: dict[str, Any], app_id: str, user: str, private: bool) -> str:
    """仅由接收飞书 SDK 事件的本地桥签发，绑定原消息和一次性随机数。"""
    if not user or not app_id:
        raise ValueError("飞书事件缺少应用或发送者身份")
    return _signer().dumps([app_id, user, private, _digest(body), secrets.token_hex(16)])


def owns(memo: dict[str, Any] | None) -> bool:
    """无归属字段的旧会话仅属于本机原用户。"""
    return (memo or {}).get("principal", LOCAL.key) == active.get().key


def claim_turn(key: str, body: dict[str, Any], session_id: str, trace_id: str) -> dict[str, Any] | None:
    """以数据库唯一键争用本次派发权；重连只能读取原轮。"""
    from client.services.local_db import get_db
    db = get_db()
    # 飞书重投同一消息时，桥接器可能已经收到服务端签发的会话编号。
    immutable = {k: v for k, v in body.items() if k != "session_id"} if body.get("surface") == "feishu" else body
    owner, digest = active.get().key, _digest(immutable)
    try:
        db.execute_update("INSERT INTO agent_chat_request (principal,request_id,input_digest,session_id,trace_id) "
                          "VALUES (%s,%s,%s,%s,%s)", (owner, key, digest, session_id, trace_id))
        return None
    except IntegrityError as exc:
        if exc.args[0] != 1062:
            raise
    [row] = db.execute("SELECT r.input_digest,r.session_id,r.trace_id,t.status,"
                       "TIMESTAMPDIFF(SECOND,r.created_at,CURRENT_TIMESTAMP) AS age_seconds FROM agent_chat_request r "
                       "LEFT JOIN agent_trace_run t ON t.principal=r.principal AND t.trace_id=r.trace_id "
                       "WHERE r.principal=%s AND r.request_id=%s",
                       (owner, key))
    if row["input_digest"] != digest:
        raise ValueError("同一请求标识不能用于不同消息")
    return row


def release_undispatched(key: str | None, trace_id: str) -> None:
    """校验或会话互斥拒绝时释放本次占位，仅允许删除自己尚未派发的尝试。"""
    if key:
        from client.services.local_db import get_db
        get_db().execute_update("DELETE FROM agent_chat_request WHERE principal=%s AND request_id=%s AND trace_id=%s",
                                (active.get().key, key, trace_id))


def approval_session(session_id: str) -> str:
    """以主体隔离审批存储键，保留既有本机会话的确认凭据。"""
    who = active.get()
    return session_id if who == LOCAL else _key(f"approval/{who.key}/{session_id}")[:48]


def bind_stream(source: Generator[str, None, None]) -> Iterator[str]:
    """在返回 Response 前绑定身份，每次 WSGI 拉取独立进入同一上下文。"""
    context = copy_context()

    def frames() -> Iterator[str]:
        try:
            while True:
                yield context.run(next, source)
        except StopIteration:
            return
        finally:
            context.run(source.close)

    return frames()


def _loopback() -> bool:
    try:
        return ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def install(app: Flask) -> None:
    """按 Web 凭据或真实回环绑定身份，拒绝已退役的飞书入口。"""
    @app.before_request
    def authenticate() -> Response | None:
        if not request.path.startswith("/api/"):
            return None
        try:
            cfg = section("chat_access")
            users = cfg.get("web_users", {})
            if not isinstance(users, dict) or any(not isinstance(grant, dict) for grant in users.values()):
                raise ValueError
        except ValueError:
            response = jsonify({"code": 503, "error": "身份授权配置无效，请检查服务端配置"})
            response.status_code = 503
            return response
        chat = request.blueprint == "chat"
        plan = request.blueprint == "plan_flow"
        trace = request.blueprint == "observability"
        body = request.get_json(silent=True) if request.method == "POST" and chat else None
        feishu = isinstance(body, dict) and body.get("surface") == "feishu"

        def reject(status: int, message: str) -> Response:
            response = jsonify({"code": status, "error": message})
            response.status_code = status
            if status == 401:
                response.headers["WWW-Authenticate"] = 'Basic realm="QTrader", charset="UTF-8"'
            return response

        if feishu or "X-QTrader-Feishu" in request.headers:
            from client.feishu import RETIRED_REASON
            return reject(410, RETIRED_REASON)
        if not users and not (chat or plan or trace):
            return None
        if users:
            auth = request.authorization
            if not _loopback() and not request.is_secure:
                return reject(403, "此入口需要本机连接或 HTTPS")
            name = auth.username if auth and auth.type == "basic" else None
            grant = users.get(name, {})
            digest = os.environ.get(grant.get("password_hash_env") or "")
            if not digest or not check_password_hash(digest, auth.password or ""):
                return reject(401, "请使用已配置的 QTrader 用户登录")
            who = Identity(_key("web/" + name), grant.get("account_read") is True,
                           grant.get("plan_write") is True, grant.get("operator") is True)
            if who.operator and not (who.account and who.plans):
                return reject(403, "本机管理员必须明确授予账户与计划权限")
        else:
            # 原本地单用户服务只向真实回环和本机 Host 发放账户权限。
            if not _loopback() or urlsplit(request.host_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
                return reject(403, "本地单用户模式只接受回环访问")
            who = LOCAL
        if plan and not (who.plans and who.account):
            return reject(403, "该用户未获交易计划权限")
        if not (chat or plan or trace or who.operator or request.path == "/api/health"):
            return reject(403, "该用户未获本机管理接口权限")
        g.qtrader_identity_token = active.set(who)
        return None

    @app.teardown_request
    def release(_: BaseException | None) -> None:
        token = g.pop("qtrader_identity_token", None)
        if token is not None:
            active.reset(token)
