"""核对普通聊天图片的原件、顺序、会话归属与模型输入。"""

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from flask import Flask
from PIL import Image
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import BadRequest, Forbidden, RequestEntityTooLarge, UnsupportedMediaType

from client.services.chat_attachment import MAX_BYTES, prepare_attachment
from client.tools import manager


@pytest.mark.parametrize("old_receipt", [True, False])
def test_private_plan_images_and_their_references_stay_out_of_model_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_receipt: bool,
) -> None:
    """只用临时回执与标记核对原件、再次引用和授权，不能重发计划原图或派生结果。"""
    from client.app import chat_access, chat_api
    from client.app.chat_evidence import select_session_history
    from client.services.agent_memory import _session_text
    from client.services.chat_attachment import ChatAttachment

    marker = "private-image-reply"
    sid = "image-check"
    trace, duplicate, public = (uuid4().hex for _ in range(3))
    source = {"source_trace_id": trace, "image_index": 1}
    receipt = {"image": source} if old_receipt else {"images": [source]}
    stored = [
        {"role": "user", "trace_id": trace, "content": marker, **receipt},
        {"role": "assistant", "trace_id": trace, "content": marker, "completion": {"outcomes": [{"kind": "plan_read"}]}},
        {"role": "user", "trace_id": duplicate, "content": "解释图中的规则", **receipt},
        {"role": "assistant", "trace_id": duplicate, "content": marker, "completion": {"outcomes": [{"kind": "direct"}]}},
        {"role": "user", "trace_id": public, "content": "其他公开图片", "images": [{"source_trace_id": public}]},
        {"role": "assistant", "trace_id": public, "content": "公开答复"},
    ]
    if old_receipt:
        # 旧会话的消息本身可以没有追踪编号，图片回执仍指向原件。
        stored[0].pop("trace_id")
        stored[1].pop("trace_id")
    loaded: list[str] = []

    def load(_sid: str, source_id: str, _index: int) -> ChatAttachment:
        loaded.append(source_id)
        return ChatAttachment("隔离标记", "0" * 64, "image/png", b"isolated")

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "load_image", load)
    monkeypatch.setattr(chat_api, "image_request_space", lambda _: 1)
    chat_api._save_session_messages(sid, {"has_images": True}, stored)
    app = Flask(__name__)
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=False, plans=False))
    try:
        history = select_session_history(sid, stored)
        archive = _session_text({"messages": stored})
        with app.test_request_context(method="POST", json={"session_id": sid, "image_ref": trace}):
            with pytest.raises(Forbidden):
                chat_api._chat_inputs()
        with app.test_request_context(method="POST", json={"session_id": sid, "image_ref": public}):
            chat_api._chat_inputs()
    finally:
        chat_access.active.reset(token)
    with app.test_request_context(method="POST", json={"session_id": sid, "image_ref": trace}):
        chat_api._chat_inputs()

    assert loaded == [public, trace]
    assert len(history) == 2 and trace not in str(history) and marker not in str(history)
    assert marker not in archive and "公开答复" in archive


def test_public_image_first_uploaded_outside_plan_keeps_its_scope() -> None:
    """已上传的公共资料在计划中被使用一次，不应改变原消息和独立公开追问的权限。"""
    from client.app.chat_evidence import select_session_history

    source = {"source_trace_id": uuid4().hex, "image_index": 1}
    stored = [
        {"role": "user", "content": "公开资料", "images": [source]},
        {"role": "assistant", "content": "公开摘要"},
        {"role": "user", "content": "生成预览", "images": [source]},
        {"role": "assistant", "content": "计划标记", "completion": {"outcomes": [{"kind": "plan"}]}},
        {"role": "user", "content": "继续读公开资料", "images": [source]},
        {"role": "assistant", "content": "另一个公开摘要"},
    ]

    history = select_session_history("isolated", stored)

    assert history == [*stored[:2], *stored[4:]]


@pytest.mark.parametrize(("tool", "account", "allowed"), [
    ("get_portfolio", False, False), ("get_portfolio", True, True),
    ("get_today_deals", False, False), ("search_memory", True, False), ("read_stock_file", True, False),
    ("fin_base_stock_indicator_query", False, True),
])
def test_role_image_reference_respects_current_tool_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, account: bool, allowed: bool,
) -> None:
    """单有账户读取权限，不能再次把个人记忆或手写笔记关联的图片交给模型。"""
    from client.app import chat_access, chat_api
    from client.services.chat_attachment import ChatAttachment

    source = uuid4().hex
    marker = ChatAttachment("隔离标记", "0" * 64, "image/png", b"isolated")
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    monkeypatch.setattr(chat_api, "load_image", lambda *_args: marker)
    monkeypatch.setattr(chat_api, "image_request_space", lambda _items: 1)
    chat_api._save_session_messages("roles", {"has_images": True}, [
        {"role": "user", "content": "看这张图", "images": [{"source_trace_id": source}]},
        {"role": "assistant", "content": "角色标记", "completion": {"outcomes": [{"kind": "role"}]},
         "tool_calls": [{"function": {"name": "fin_base_stock_indicator_query"}}, {"function": {"name": tool}}]},
    ])
    token = chat_access.active.set(chat_access.Identity(chat_access.LOCAL.key, account=account, plans=False))
    try:
        with Flask(__name__).test_request_context(method="POST", json={"session_id": "roles", "image_ref": source}):
            if allowed:
                _, selected = chat_api._chat_inputs()
                assert selected == [(marker, (source, 1))]
            else:
                with pytest.raises(Forbidden):
                    chat_api._chat_inputs()
    finally:
        chat_access.active.reset(token)


@pytest.mark.parametrize(("format", "extension", "mime"), [
    ("JPEG", "jpg", "image/jpeg"), ("WEBP", "webp", "image/webp"), ("PNG", "png", "image/png"),
])
def test_image_bytes_and_receipt_are_identical(format: str, extension: str, mime: str) -> None:
    stream = BytesIO()
    Image.new("RGB", (18, 8)).save(stream, format)
    data = stream.getvalue()
    item = prepare_attachment(data, f"样本.{extension}")
    receipt = item.descriptor()
    assert item.pixels == data
    assert (receipt["sha256"], receipt["size_bytes"], receipt["media_type"]) == (sha256(data).hexdigest(), len(data), mime)
    with pytest.raises(UnsupportedMediaType):
        prepare_attachment(data, "伪装.pdf")


def test_only_static_images_can_be_submitted() -> None:
    for bad in (b"%PDF-1.7", b"corrupt PNG", b"PK"):
        with pytest.raises(UnsupportedMediaType):
            prepare_attachment(bad, "图.png")
    with pytest.raises(BadRequest):
        prepare_attachment(b"", "图.png")
    with pytest.raises(RequestEntityTooLarge):
        prepare_attachment(b"x" * (MAX_BYTES + 1), "图.png")
    stream = BytesIO()
    Image.new("RGB", (3, 3), "white").save(stream, "PNG", save_all=True, append_images=[Image.new("RGB", (3, 3))])
    with pytest.raises(UnsupportedMediaType):
        prepare_attachment(stream.getvalue(), "动图.png")
    with pytest.raises(KeyError):
        manager.call("image_call", attachment_id="other", question="能看见什么？")


def test_upload_receipt_replay_ownership_and_deletion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """仅上传不执行模型；回放、换图和越权读取都使用真实会话与测试库。"""
    from client.app import chat_access, chat_api
    from client.services.chat_attachment import load_image

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    stream = BytesIO()
    Image.new("RGB", (10, 5)).save(stream, "PNG")
    original = stream.getvalue()
    headers = {"Idempotency-Key": uuid4().hex}
    endpoint = "/api/agent/chat-stream"
    with app.test_client() as client:
        def submit(data: bytes, name: str = "收据.png") -> bytes:
            result = client.post(endpoint, headers=headers, data={"attachment": (BytesIO(data), name)})
            assert result.status_code == 200
            return result.data

        first = submit(original)
        meta = json.loads(first.partition(b"data: ")[2].splitlines()[0])
        sid = meta["session_id"]
        trace = meta["trace_id"]
        url = f"/api/agent/sessions/{sid}/images/{trace}"
        done = json.loads(first.split(b"event: done\ndata: ")[-1])
        assert done["stats"] == {"tool_calls": 0, "llm_calls": 0}
        assert meta["image"]["sha256"] == sha256(original).hexdigest()
        replay = json.loads(submit(original).partition(b"data: ")[2].splitlines()[0])
        assert replay["replayed"] and replay["image"] == meta["image"]
        assert len(client.get(f"/api/agent/sessions/{sid}/messages").json["data"]) == 2
        assert client.get(url).data == original
        other = BytesIO()
        Image.new("RGB", (11, 5)).save(other, "PNG")
        changed = client.post(endpoint, headers=headers, data={"attachment": (BytesIO(other.getvalue()), "收据.png")})
        assert changed.status_code == 409
        foreign = client.post("/api/agent/sessions", json={"message": "另一个会话"}).json["data"]["key"]
        assert client.get(f"/api/agent/sessions/{foreign}/images/{trace}").status_code == 404
        assert client.post(endpoint, json={"message": "读图", "image_ref": trace, "session_id": foreign}).status_code == 404
        token = chat_access.active.set(chat_access.Identity("other", False, False, False))
        try:
            assert client.get(url).status_code == 404
            assert client.post(endpoint, json={"message": "读图", "image_ref": trace, "session_id": sid}).status_code == 404
        finally:
            chat_access.active.reset(token)
        assert client.delete(f"/api/agent/sessions/{sid}").status_code == 200
        assert client.get(url).status_code == 404
        assert load_image(sid, trace) is None


def test_reject_invalid_multipart_before_creating_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """文档、超量和损坏图片在分配会话前整条拒绝。"""
    from client.app import chat_api

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    with app.test_client() as client:
        endpoint = "/api/agent/chat-stream"
        for content, name, status in ((b"x", "样本.md", 415), (b"%PDF", "样本.pdf", 415),
                                      (b"x", "损坏.png", 415), (b"", "空.png", 400),
                                      (b"x" * (MAX_BYTES + 1), "过大.png", 413)):
            resp = client.post(endpoint, data={"attachment": (BytesIO(content), name)})
            assert resp.status_code == status
            assert resp.get_json()["error"]
        multiple = MultiDict([("attachment", (BytesIO(b"x"), "a.png")) for _ in range(6)])
        assert client.post(endpoint, data=multiple).status_code == 400
        stream = BytesIO()
        Image.new("RGB", (8, 5)).save(stream, "PNG")
        mixed = MultiDict([("attachment", (BytesIO(stream.getvalue()), "好图.png")),
                           ("attachment", (BytesIO(b"broken"), "坏图.png"))])
        assert client.post(endpoint, data=mixed).status_code == 415
        assert not list(tmp_path.glob("*.jsonl"))


def test_five_images_are_numbered_per_turn_with_atomic_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """五张同名图按顺序入库，两轮额度独立，第六张整条拒绝。"""
    from client.app import chat_api

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    raw = []
    for width in range(10, 16):
        stream = BytesIO()
        Image.new("RGB", (width, 3)).save(stream, "PNG")
        raw.append(stream.getvalue())
    with app.test_client() as client:
        def send(images: list[bytes], key: str, session: str = "") -> Any:
            data = MultiDict([("attachment", (BytesIO(body), "同名.png")) for body in images])
            if session:
                data.add("session_id", session)
            return client.post("/api/agent/chat-stream", headers={"Idempotency-Key": key}, data=data)

        key = uuid4().hex
        assert send(raw, key).status_code == 400
        assert not list(tmp_path.glob("*.jsonl"))
        first = send(raw[:5], key)
        assert first.status_code == 200
        meta = json.loads(first.data.partition(b"data: ")[2].splitlines()[0])
        sid = meta["session_id"]
        assert [i["sha256"] for i in meta["images"]] == [sha256(data).hexdigest() for data in raw[:5]]
        for index, body in enumerate(raw[:5], 1):
            img = meta["images"][index-1]
            assert img["image_index"] == index
            assert client.get(f"/api/agent/sessions/{sid}/images/{img['source_trace_id']}/{index}").data == body
        again = send(raw[:5], key)
        replay = json.loads(again.data.partition(b"data: ")[2].splitlines()[0])
        assert replay["replayed"] and replay["images"] == meta["images"]
        assert send(list(reversed(raw[:5])), key).status_code == 409
        second = send(raw[1:], uuid4().hex, sid)
        assert second.status_code == 200 and len(json.loads(second.data.partition(b"data: ")[2].splitlines()[0])["images"]) == 5
        assert len(client.get(f"/api/agent/sessions/{sid}/messages").json["data"]) == 4
        refs = [{"source_trace_id": meta["trace_id"], "image_index": 5}, None,
                {"source_trace_id": meta["trace_id"], "image_index": 1}]
        mixed = client.post("/api/agent/chat-stream", data={
            "session_id": sid, "image_refs": json.dumps(refs), "attachment": (BytesIO(raw[5]), "同名.png"),
        })
        assert mixed.status_code == 200
        new = json.loads(mixed.data.partition(b"data: ")[2].splitlines()[0])
        assert [(im["source_trace_id"], im["image_index"]) for im in new["images"]] == [
            (meta["trace_id"], 5), (new["trace_id"], 2), (meta["trace_id"], 1),
        ]
        assert [im["sha256"] for im in new["images"]] == [sha256(raw[i]).hexdigest() for i in (4, 5, 0)]
        assert client.get(f"/api/agent/sessions/{sid}/images/{new['trace_id']}/1").status_code == 404
        assert client.delete(f"/api/agent/sessions/{sid}").status_code == 200


def test_legacy_image_only_turn_is_native_history_without_resending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧回执默认指向第一张图；无附件的追问可以看到该历史用户消息的原字节。"""
    from base64 import b64decode

    from client.app import chat_api
    from client.app.chat_evidence import select_session_history
    from client.services.chat_attachment import model_images

    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    stream = BytesIO()
    Image.new("RGB", (14, 6)).save(stream, "PNG")
    raw = stream.getvalue()
    with app.test_client() as client:
        sent = client.post("/api/agent/chat-stream", data={"attachment": (BytesIO(raw), "原图.png")})
        meta = json.loads(sent.data.partition(b"data: ")[2].splitlines()[0])
        sid = meta["session_id"]
        old = {k: v for k, v in meta["image"].items() if k != "image_index"}
        stored = [{"role": "user", "content": "", "image": old}, {"role": "assistant", "content": "已收到图片。"}]
        history = select_session_history(sid, stored)
        ctx = model_images(sid, history, [])
        assert ctx is not None and not ctx.current
        assert [row["role"] for row in ctx.history] == ["user", "assistant"]
        label, image = ctx.history[0]["content"]
        assert "最近一条附图消息（只发图片，共 1 张）" in label["text"] and "图片 1" in label["text"]
        assert image["type"] == "image_url"
        assert b64decode(image["image_url"]["url"].split(",", 1)[1]) == raw
        repeated = model_images(sid, history + history, [prepare_attachment(raw, "原图.png")])
        assert repeated is not None and "本条用户消息共 1 张" in repeated.current[0]["text"]
        assert "往前数第 2 条附图消息" in repeated.history[0]["content"][0]["text"]
        assert "最近一条附图消息" in repeated.history[2]["content"][0]["text"]
        assert model_images(sid, [], []) is None
        assert client.delete(f"/api/agent/sessions/{sid}").status_code == 200


def test_combined_image_size_rejects_upload_before_saving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """单图都能通过格式与大小校验，合计编码体积过大时整条拒绝。"""
    from dataclasses import replace

    from client.app import chat_api
    from client.infra import execution_evidence

    stream = BytesIO()
    Image.new("RGB", (10, 9)).save(stream, "PNG")
    body = stream.getvalue()
    capped = replace(execution_evidence.capture_config(), max_payload_bytes=2 * len(body))
    monkeypatch.setattr(execution_evidence, "capture_config", lambda: capped)
    monkeypatch.setattr(chat_api, "_SESSION_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(chat_api.chat_bp)
    with app.test_client() as client:
        response = client.post("/api/agent/chat-stream", data=MultiDict(
            [("attachment", (BytesIO(body), "一.png")), ("attachment", (BytesIO(body), "二.png"))]))
        assert response.status_code == 413 and "分条发送" in response.get_json()["error"]
        assert not list(tmp_path.glob("*.jsonl"))


def test_text_and_images_share_the_final_model_request_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """最终序列化的图文一起超限时，模型派发前返回可操作的原因。"""
    from dataclasses import replace

    import httpx

    from client.infra import execution_evidence as evidence
    from client.infra.model_evidence import start_http_attempt
    from client.services.chat_attachment import current_images, model_images
    from client.services.chat_limits import ChatLimitError

    cap = replace(evidence.capture_config(), max_payload_bytes=4096)
    monkeypatch.setattr(evidence, "capture_config", lambda: cap)
    stream = BytesIO()
    Image.new("RGB", (5, 5)).save(stream, "PNG")
    media = model_images(uuid4().hex, [], [prepare_attachment(stream.getvalue(), "原图.png")])
    assert media is not None
    req = httpx.Request("POST", "http://127.0.0.1/v1/chat/completions", json={"messages": [
        {"role": "user", "content": [{"type": "text", "text": "甲" * 1600}, *media.current]}]})
    token = current_images.set(media)
    try:
        with evidence.execution("chat.web") as run, evidence.span("model_processing", "图文请求") as phase:
            with pytest.raises(ChatLimitError, match="裁剪"):
                start_http_attempt(req, name="普通聊天", logical_request_id=uuid4().hex, owner="agently")
            assert phase is not None and "裁剪" in run.chat_limits.denials[phase.span_id]
    finally:
        current_images.reset(token)


def test_image_edge_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """限制极端长宽，读取历史附件时拒绝被替换的内容。"""
    from unittest.mock import Mock
    from client.services import chat_attachment as attachments

    buf = BytesIO()
    Image.new("RGB", (16385, 1)).save(buf, format="PNG")
    with pytest.raises(RequestEntityTooLarge):
        prepare_attachment(buf.getvalue(), "wide.png")
    buf = BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    db = Mock()
    row = dict(filename="a.png", media_type="image/png", sha256="0" * 64, content=buf.getvalue())
    db.execute.return_value = [row]
    monkeypatch.setattr(attachments, "get_db", lambda: db)
    with pytest.raises(BadRequest):
        attachments.load_image("session", "trace")
    row["sha256"] = sha256(row["content"]).hexdigest()
    assert attachments.load_image("session", "trace") == prepare_attachment(row["content"], "a.png")
